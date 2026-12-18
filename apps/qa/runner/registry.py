import json
import os
from pathlib import Path

import psycopg

from access import passwords
from .checks import Blocked, now


def current(conn, environment: str) -> tuple[dict, str]:
    row = conn.execute("""
        SELECT environment, version_no, commit_sha, base_sha, release_ref, url
        FROM environments.current() WHERE environment = %s
    """, (environment,)).fetchone()
    if row is None:
        raise Blocked("среда не зарегистрирована")
    return dict(zip(("environment", "version_no", "commit_sha", "base_sha", "release_ref"), row[:-1])), row[-1]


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
    with temporary.open("w") as file:
        json.dump(record, file, ensure_ascii=False, indent=2)
        file.write("\n")
        file.flush()
        os.fsync(file.fileno())
    temporary.replace(path)


def create_users(conn, directory: Path, environment: str, count: int) -> list[dict]:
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
                            "SELECT * FROM access.create_test_user(%s, 0, %s)", (environment, digest)
                        ).fetchone()
                    break
                except psycopg.errors.UniqueViolation:
                    continue
            accounts.append({"account_id": str(account), "expires_at": expires.isoformat()})
            users.append({"login": login, "password": password})
        save(directory / "users.json", {
            "attempt_id": directory.name, "environment": environment, "accounts": accounts, "revoked_at": None,
        })
    return users


def revoke_users(conn, path: Path) -> list[str]:
    if not path.exists():
        return []
    try:
        record = json.loads(path.read_bytes())
        if record["revoked_at"] is None:
            with conn.transaction():
                for account in record["accounts"]:
                    conn.execute("SELECT access.revoke_test_user(%s)", (account["account_id"],))
            record["revoked_at"] = now()
            save(path, record)
    except (OSError, ValueError, TypeError, KeyError, psycopg.Error):
        return [f"не удалось подтвердить отзыв пользователей попытки {path.parent.name}"]
    return []
