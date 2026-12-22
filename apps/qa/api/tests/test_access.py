import hashlib
import json
import re
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import copy

import psycopg
import pytest

from access import passwords
from access.tests import test_registry as registry
from app.auth import Counter
from app.errors import Error
from test_contract import OPERATIONS


def test_all_routes_guarded(clients):
    client = clients()
    for operation in sorted(OPERATIONS):
        method, path = operation.split()
        path = path.replace("{id}", "tsk_1").replace("{file_id}", "fil_1")
        if path != "/api/session":
            client.request(method, path, status=401, error="unauthorized")
        client.request(method, path, Host="stage.test", status=403, error="forbidden_origin")
        if method != "GET":
            for origin in (None, "null", "https://stage.test", "http://qa.test", "https://qa.test:8443"):
                client.request(method, path, Origin=origin, status=403, error="forbidden_origin")


def test_unsupported_method(user):
    user.request("PUT", "/api/tasks", status=404, error="not_found")
    user.request("PUT", "/api/tasks", Origin=None, status=403, error="forbidden_origin")


def test_login_removes_only_own_expired_sessions(clients, db):
    client = clients()
    active = copy(client)
    client.login()
    other = clients().login()
    db.execute("UPDATE qa.sessions SET expires_at = now()")
    client.cookie = None
    db.execute("REVOKE INSERT ON qa.sessions FROM qa_api")
    try:
        client.request("POST", "/api/session", client.credentials, status=503, error="access_unavailable")
        assert db.execute("SELECT count(*) FROM qa.sessions").fetchone() == (2,)
    finally:
        db.execute("GRANT INSERT ON qa.sessions TO qa_api")
    active.login()
    client.login()
    assert active.request("GET", "/api/me") == active.me
    assert client.request("GET", "/api/me") == client.me
    assert db.execute("""
        SELECT p.id FROM qa.sessions s JOIN qa.profiles p USING (account_id) WHERE s.expires_at <= now()
    """).fetchall() == [(other.me["id"],)]


def test_login_and_logout(clients, db):
    client = clients()
    other = copy(client)
    with ThreadPoolExecutor(2) as workers:
        first, second = list(workers.map(lambda c: c.login(), [client, other]))
    assert first.me["id"] == second.me["id"]
    assert first.cookie != second.cookie
    assert db.execute("SELECT count(*) FROM qa.profiles").fetchone() == (1,)
    assert db.execute("SELECT count(*) FROM qa.sessions").fetchone() == (2,)
    digest = hashlib.sha256(first.cookie.split("=")[1].encode()).digest()
    assert db.execute("SELECT count(*) FROM qa.sessions WHERE token_hash = %s", (digest,)).fetchone() == (1,)
    assert first.request("GET", "/api/me") == first.me
    with first.connect("POST", "/api/session", first.credentials) as response:
        assert response.status == 200
        header = response.getheader("Set-Cookie")
        assert header.startswith("__Host-qa_session=") and "Domain=" not in header
        for flag in ("HttpOnly", "Secure", "Path=/", "SameSite=lax", "Max-Age=604800"):
            assert flag in header
    first.request("GET", "/api/me", status=401, error="unauthorized")
    assert second.request("GET", "/api/me") == second.me
    with second.connect("DELETE", "/api/session") as response:
        assert response.status == 204 and response.read() == b""
        assert "Max-Age=0" in response.getheader("Set-Cookie")
    second.request("GET", "/api/me", status=401, error="unauthorized")
    second.request("DELETE", "/api/session", status=204)
    clients().request("DELETE", "/api/session", status=204)
    assert db.execute("SELECT count(*) FROM access.events WHERE app = 'qa' AND event = 'logout'").fetchone() == (1,)


def test_denials_and_login_limits(clients, password, db, monkeypatch):
    client = clients()
    login = client.credentials["login"]
    test_login = "test-" + secrets.token_hex(8)
    db.execute("""
        INSERT INTO access.accounts (login, display_name, kind, password_hash, environment, expires_at,
                                     messages_allowed, created_by)
        VALUES (%s, %s, 'test', %s, 'stage', now() + interval '30 minutes', 0, 'qa_runner')
    """, (test_login, test_login, password[1]))
    verify = passwords.verify_password
    calls = []

    def count(*args):
        calls.append(1)
        return verify(*args)

    monkeypatch.setattr(passwords, "verify_password", count)
    denied = []
    for name in (registry.new_login(), login, "\0", test_login):
        body = {"login": name, "password": passwords.generate_password() if name == login else password[0]}
        with client.connect("POST", "/api/session", body) as response:
            assert response.status == 401 and response.getheader("Set-Cookie") is None
            error = json.loads(response.read())
            assert re.fullmatch(r"op_[0-9a-f]{32}", error.pop("operation_id"))
            denied.append(error)
    assert len(calls) == 4
    assert denied == [{"code": "invalid_credentials", "message": "Неверный логин или пароль.", "retryable": False}] * 4
    assert db.execute("SELECT reason FROM access.events WHERE event = 'login_denied' ORDER BY id").fetchall() == [
        ("unknown_login",), ("wrong_password",), ("unknown_login",), ("unknown_login",),
    ]
    wrong = {"login": f"  {login.upper()} ", "password": passwords.generate_password()}
    with ThreadPoolExecutor(8) as workers:
        def attempt(index):
            headers = {"X-Forwarded-For": f"192.0.2.{index}, {client.address}"}
            with client.connect("POST", "/api/session", wrong, **headers) as response:
                if response.status == 429:
                    assert int(response.getheader("Retry-After")) >= 1
                return response.status
        assert sorted(workers.map(attempt, range(8))) == [401] * 4 + [429] * 4
    assert len(calls) == 8
    client.request("POST", "/api/session", client.credentials, status=429, error="rate_limited")
    client.request("POST", "/api/session", client.credentials, **{"X-Forwarded-For": "192.0.2.1"})


def test_counter_window():
    counter = Counter(pending=30)
    with pytest.raises(Error) as busy:
        counter.check(30, 0)
    assert busy.value.retry_after == 1
    counter.pending = 0
    counter.failures.extend(range(30))
    with pytest.raises(Error) as limited:
        counter.check(30, 30.1)
    assert limited.value.retry_after == 870
    counter.check(30, 900)
    assert len(counter.failures) == 29


def test_login_validation(clients):
    client = clients()
    for changes in ({"login": ""}, {"login": "a" * 65}, {"password": "b" * 129}, {"password": 1}, {"admin": True}):
        client.request("POST", "/api/session", client.credentials | changes, status=422, error="validation_error")


def test_access_changes_close_streams(clients):
    with ExitStack() as stack:
        users = [clients().login() for _ in range(3)]
        streams = [stack.enter_context(u.connect("GET", "/api/events")) for u in users]
        assert all(s.status == 200 for s in streams)
        start = time.monotonic()
        for user, action in zip(users, ["suspend", "suspend", "revoke"]):
            registry.set_state(user.credentials["login"], action)
        registry.set_state(users[1].credentials["login"], "resume")
        for stream in streams:
            assert stream.read() == b""
        assert time.monotonic() - start < 7
        for user in users:
            user.request("GET", "/api/me", status=401, error="unauthorized")
            user.request("GET", "/api/events", status=401, error="unauthorized")
        for user in (users[0], users[2]):
            user.request("POST", "/api/session", user.credentials, status=401, error="invalid_credentials")
        users[1].login()
        assert users[1].request("GET", "/api/me") == users[1].me


def test_registry_unavailable(user, db):
    db.execute("REVOKE EXECUTE ON FUNCTION access.account_status(uuid), access.login_lookup(text), access.record_logout(uuid) FROM qa_api")
    try:
        with user.connect("GET", "/api/events") as stream:
            assert stream.status == 200
            assert user.request("GET", "/api/me") == user.me
            user.request("POST", "/api/session", user.credentials, status=503, error="access_unavailable")
            assert stream.read() == b""
        for path in ("/api/events", "/api/me"):
            err = user.request("GET", path, status=503, error="access_unavailable")
            assert err["retryable"]
        user.request("DELETE", "/api/session", status=204)
        user.request("GET", "/api/me", status=401, error="unauthorized")
    finally:
        db.execute("GRANT EXECUTE ON FUNCTION access.account_status(uuid), access.login_lookup(text), access.record_logout(uuid) TO qa_api")


def test_session_storage_failure(user, db):
    db.execute("REVOKE DELETE ON qa.sessions FROM qa_api")
    try:
        user.request("DELETE", "/api/session", status=503, error="access_unavailable")
        user.request("POST", "/api/session", user.credentials, status=503, error="access_unavailable")
        assert user.request("GET", "/api/me") == user.me
        assert db.execute("SELECT count(*) FROM access.events WHERE event='login'").fetchone() == (2,)
    finally:
        db.execute("GRANT DELETE ON qa.sessions TO qa_api")


def test_expiry_and_registry_timeout(user, db):
    db.execute("UPDATE qa.sessions SET expires_at = now()")
    user.request("GET", "/api/me", status=401, error="unauthorized")
    with db.transaction():
        db.execute("LOCK TABLE access.accounts IN ACCESS EXCLUSIVE MODE")
        started = time.monotonic()
        user.request("POST", "/api/session", user.credentials, status=503, error="access_unavailable")
        assert time.monotonic() - started < 2.5
    user.login()
    assert user.request("GET", "/api/me") == user.me


def test_permissions_and_migration(db):
    assert db.execute("SELECT name FROM qa.migrations ORDER BY name").fetchall() == [
        ("0001_qa",), ("0002_queue",), ("0003_results",), ("0004_model_calls",), ("0005_research",),
        ("0006_planning",), ("0007_tests",), ("0008_flow",), ("0009_explanations",), ("0010_publications",),
        ("0011_publication_operations",), ("0012_rejection_detail",), ("0013_chat_reply",),
    ]
    assert db.execute("SELECT rolcanlogin FROM pg_roles WHERE rolname = 'qa_owner'").fetchone() == (False,)
    assert db.execute("""
        SELECT has_table_privilege('qa_api', 'qa.evidence_access', 'SELECT'),
               has_table_privilege('qa_api', 'qa.evidence_access', 'UPDATE')
    """).fetchone() == (True, False)
    for schema in ("chat_stage", "chat_demo_a"):
        db.execute(f"CREATE TABLE IF NOT EXISTS {schema}.private (id int)")
    for role in ("qa_api", "qa_runner"):
        with registry.connect(role) as conn:
            for table in (
                "access.accounts", "access.events", "access.settings", "access.applications", "access.migrations",
                "environments.versions", "environments.stage_requests", "chat_stage.private", "chat_demo_a.private",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(f"SELECT * FROM {table}")
            for command in ("DELETE FROM qa.events", "UPDATE qa.events SET seq = 1", "INSERT INTO qa.events DEFAULT VALUES"):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(command)
    for role, query in (
        ("qa_api", "DELETE FROM qa.saved_scenarios"), ("qa_api", "DELETE FROM qa.measurements"),
        ("qa_api", "UPDATE qa.runner SET heartbeat = now()"), ("qa_api", "DELETE FROM qa.attempt_users"),
        ("qa_api", "UPDATE qa.attempts SET lease_until = NULL"), ("qa_api", "SELECT * FROM qa.attempt_users"),
        ("qa_api", "SELECT lease_no FROM qa.attempts"), ("qa_api", "UPDATE qa.attempts SET actual = NULL"),
        ("qa_api", "INSERT INTO qa.evidence DEFAULT VALUES"), ("qa_api", "DELETE FROM qa.evidence"),
        ("qa_api", "UPDATE qa.evidence SET status = 'available'"),
        ("qa_runner", "UPDATE qa.evidence SET sha256 = NULL"), ("qa_runner", "DELETE FROM qa.evidence"),
        ("qa_api", "SELECT environments.take_stage('run_test', 'Участник')"),
        ("qa_runner", "UPDATE qa.runs SET target = '{}'"), ("qa_runner", "DELETE FROM qa.profiles"),
        ("qa_runner", "UPDATE qa.runs SET suspension_seq = 0"), ("qa_runner", "SELECT login FROM access.accounts"),
        ("qa_runner", "SELECT * FROM qa.sessions"), ("qa_runner", "SELECT * FROM qa.accepted_actions"),
        ("qa_api", "SELECT request_id FROM qa.model_calls"), ("qa_api", "INSERT INTO qa.model_calls DEFAULT VALUES"),
        ("qa_api", "UPDATE qa.model_calls SET state = 'ok'"), ("qa_api", "DELETE FROM qa.model_calls"),
        ("qa_runner", "UPDATE qa.model_calls SET input_price = 1"), ("qa_runner", "DELETE FROM qa.model_calls"),
        ("qa_runner", "UPDATE qa.model_calls SET reconciled_at = now()"),
        ("qa_api", "SELECT * FROM qa.researches"), ("qa_api", "DELETE FROM qa.researches"),
        ("qa_api", "SELECT environments.request_research('tsk_test', 'Участник')"),
        ("qa_runner", "DELETE FROM qa.researches"), ("qa_runner", "UPDATE qa.researches SET target = '{}'"),
        ("qa_runner", "UPDATE qa.researches SET plan_version = 2"),
        ("qa_runner", "UPDATE qa.researches SET task_id = 'tsk_x'"),
        ("qa_api", "UPDATE qa.tasks SET lease_until = NULL"), ("qa_api", "UPDATE qa.tasks SET target = '{}'"),
        ("qa_api", "INSERT INTO qa.catalog DEFAULT VALUES"), ("qa_api", "DELETE FROM qa.catalog"),
        ("qa_api", "UPDATE qa.plans SET checks = '[]'"), ("qa_api", "UPDATE qa.plans SET blocks_if_missing = '{}'"),
        ("qa_api", "SELECT nextval('qa.task_leases')"), ("qa_runner", "UPDATE qa.tasks SET history = '[]'"),
        ("qa_runner", "UPDATE qa.tasks SET suspension_seq = 0"), ("qa_runner", "UPDATE qa.tasks SET text = 'x'"),
        ("qa_runner", "UPDATE qa.plans SET approved_by = NULL"), ("qa_runner", "UPDATE qa.plans SET criteria = '[]'"),
        ("qa_runner", "UPDATE qa.plans SET blocks_if_missing = '{}'"),
        ("qa_api", "INSERT INTO qa.explanations (run_id, task_id) VALUES ('run_x', 'tsk_x')"),
        ("qa_api", "UPDATE qa.explanations SET status = 'skipped'"), ("qa_api", "DELETE FROM qa.explanations"),
        ("qa_runner", "DELETE FROM qa.explanations"), ("qa_runner", "UPDATE qa.explanations SET created_at = now()"),
        ("qa_runner", "UPDATE qa.explanations SET run_id = 'run_x'"),
        ("qa_runner", "INSERT INTO qa.explanations (run_id, task_id, status) VALUES ('run_x', 'tsk_x', 'accepted')"),
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            registry.run(role, query)
    for role in ("factory", "chat_stage", "chat_demo_a", "registry_admin"):
        assert db.execute("""
            SELECT has_any_column_privilege(%s, 'qa.model_calls', 'SELECT,INSERT,UPDATE,REFERENCES')
        """, (role,)).fetchone() == (False,)
