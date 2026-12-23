import json
import os
from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg.rows import dict_row, tuple_row

from access import passwords
from .checks import Blocked, now


@dataclass(frozen=True)
class Lease:
    run_id: str
    attempt_id: str
    number: int
    image: str | None
    file_sha256: str | None

    def lock(self, conn) -> bool:
        return conn.execute("""
            SELECT 1 FROM qa.runs r JOIN qa.attempts a ON a.run_id = r.id
            WHERE r.id = %s AND r.status = 'running' AND a.id = %s AND a.status = 'running'
              AND a.lease_no = %s AND a.lease_until > clock_timestamp()
              AND NOT EXISTS (SELECT FROM qa.cancellations WHERE run_id = r.id)
            FOR UPDATE OF r, a
        """, (self.run_id, self.attempt_id, self.number)).fetchone() is not None

    def check(self, conn):
        if not self.lock(conn):
            raise Blocked("аренда попытки отозвана или истекла")


def check_role(conn) -> None:
    try:
        roles = conn.autocommit and conn.cursor(row_factory=tuple_row).execute(
            "SELECT session_user::text, current_user::text"
        ).fetchone()
    except psycopg.Error as error:
        raise Blocked("не удалось проверить роль подключения") from error
    if roles != ("qa_runner", "qa_runner"):
        raise Blocked("нужно подключение qa_runner с autocommit")


def current(conn, environment: str) -> tuple[dict, str]:
    row = conn.execute("""
        SELECT environment, version_no, commit_sha, base_sha, release_ref, url
        FROM environments.current() WHERE environment = %s
    """, (environment,)).fetchone()
    if row is None:
        raise Blocked("среда не зарегистрирована")
    return dict(zip(("environment", "version_no", "commit_sha", "base_sha", "release_ref"), row[:-1])), row[-1]


def versions(conn) -> list[dict]:
    return conn.cursor(row_factory=dict_row).execute("""
        SELECT v.environment, v.version_no, v.url, v.commit_sha, m.commit_sha AS measured, m.checked_at,
               coalesce(m.commit_sha = v.commit_sha AND m.instance IS NOT NULL, false) AS confirmed
        FROM environments.current() v
        LEFT JOIN qa.measurements m ON m.environment = v.environment AND m.version_no = v.version_no
    """).fetchall()


def readiness(conn, environments) -> tuple[bool, list[str]]:
    catalog = conn.execute("SELECT catalog_sha, cardinality(scenario_ids) FROM qa.catalog").fetchone()
    lines = [f"Каталог: {catalog[0]}, сценариев: {catalog[1]}" if catalog else "Каталог: не записан"]
    ready = bool(catalog)
    current = {row["environment"]: row for row in versions(conn)}
    for name in environments:
        row = current.get(name)
        ready = ready and bool(row and row["confirmed"])
        if row is None:
            lines.append(f"{name}: не зарегистрирована")
            continue
        if row["confirmed"]:
            state = f"замер подтверждён {row['checked_at']:%Y-%m-%d %H:%M:%S %Z}"
        elif row["checked_at"] is None:
            state = "замера нет"
        else:
            state = f"замер не подтверждён, получен commit {row['measured'] or 'неизвестен'}"
        lines.append(f"{name}: версия {row['version_no']}, commit {row['commit_sha']}, {state}")
    return ready, lines


def measure(conn, target: dict, record: dict) -> None:
    conn.execute("""
        INSERT INTO qa.measurements (environment, version_no, commit_sha, instance, checked_at)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (environment) DO UPDATE SET
            version_no = excluded.version_no, commit_sha = excluded.commit_sha,
            instance = excluded.instance, checked_at = excluded.checked_at
        WHERE (qa.measurements.version_no, qa.measurements.checked_at) <= (excluded.version_no, excluded.checked_at)
    """, (target["environment"], target["version_no"], record.get("commit"), record.get("instance"), record["time"]))


def save(path: Path, record: dict) -> None:
    temporary = path.with_suffix(".tmp")
    mode = 0o600 if path.name == "users.json" else 0o666
    with open(temporary, "w", opener=lambda name, flags: os.open(name, flags, mode)) as file:
        json.dump(record, file, ensure_ascii=False, indent=2)
        file.write("\n")
        file.flush()
        os.fsync(file.fileno())
    temporary.replace(path)


def create_users(conn, directory: Path, environment: str, count: int, lease: Lease | None = None,
                 *, messages: int = 0) -> list[dict]:
    if not count:
        return []
    users, accounts = [], []
    with conn.transaction():
        for _ in range(count):
            password = passwords.generate_password()
            digest = passwords.hash_password(password)
            while True:
                try:
                    with conn.transaction():
                        account, login, expires = conn.execute(
                            "SELECT * FROM access.create_test_user(%s, %s, %s)", (environment, messages, digest)
                        ).fetchone()
                    break
                except psycopg.errors.UniqueViolation:
                    continue
            conn.execute("""
                INSERT INTO qa.attempt_users (account_id, attempt_id, environment, expires_at)
                VALUES (%s, %s, %s, %s)
            """, (account, directory.name, environment, expires))
            accounts.append({"account_id": str(account), "expires_at": expires.isoformat()})
            users.append({"login": login, "password": password})
        if lease:
            lease.check(conn)
        save(directory / "users.json", {
            "attempt_id": directory.name, "environment": environment, "accounts": accounts, "revoked_at": None,
        })
    return users


def revoke_pending(conn, attempt_id: str | None = None) -> None:
    with conn.transaction(), conn.cursor(row_factory=tuple_row) as cursor:
        rows = cursor.execute("""
            SELECT account_id FROM qa.attempt_users
            WHERE revoked_at IS NULL AND (%s::text IS NULL OR attempt_id = %s) FOR UPDATE
        """, (attempt_id, attempt_id)).fetchall()
        for (account,) in rows:
            conn.execute("SELECT access.revoke_test_user(%s)", (account,))
            conn.execute("UPDATE qa.attempt_users SET revoked_at = clock_timestamp() WHERE account_id = %s", (account,))


def revoke_users(conn, path: Path) -> list[str]:
    try:
        revoke_pending(conn, path.parent.name)
    except psycopg.Error:
        return [f"не удалось подтвердить отзыв пользователей попытки {path.parent.name}"]
    return update_copy(conn, path)


def update_copy(conn, path: Path) -> list[str]:
    if not path.exists():
        return []
    try:
        record = json.loads(path.read_bytes())
        if record["revoked_at"] is None:
            for account in record["accounts"]:
                conn.execute("""
                    SELECT access.revoke_test_user(%s)
                    WHERE NOT EXISTS (SELECT FROM qa.attempt_users WHERE account_id = %s)
                """, (account["account_id"], account["account_id"]))
            record["revoked_at"] = now()
            save(path, record)
    except (OSError, ValueError, TypeError, KeyError, psycopg.Error):
        return [f"не удалось подтвердить отзыв пользователей попытки {path.parent.name}"]
    return []
