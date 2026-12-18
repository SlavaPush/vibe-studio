import http.client
import json
import secrets
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pytest
import uvicorn
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from access import passwords
from access.tests import test_registry as registry
from app.main import create_app

ROOT = Path(__file__).resolve().parents[4]
ORIGIN = "https://qa.test"
STAGE_SHA = "b" * 40
DEMO_SHA = "a" * 40
TEST_SHA = "c" * 40
FILE_SHA = "d" * 64


@pytest.fixture(scope="session")
def postgres():
    container = registry.docker(
        "run", "-d", "--rm", "--pull", "never", "--label", "codex.qa-2-2",
        "-p", "127.0.0.1::5432", "--tmpfs", "/var/lib/postgresql/data",
        "-e", "POSTGRES_DB=vibe", "-e", f"POSTGRES_PASSWORD={registry.PASSWORDS['postgres']}",
        "-v", f"{ROOT}/infra/local/prepare-db.sql:/prepare-db.sql:ro",
        "-v", f"{ROOT}/access/migrations:/migrations:ro",
        "-v", f"{ROOT}/apps/qa/api/migrations:/qa:ro", "postgres:17-alpine",
    )
    try:
        port = int(registry.docker("port", container, "5432/tcp").splitlines()[0].rsplit(":", 1)[1])
        assert port != 5432
        registry.STAND.update(id=container, port=port)
        deadline = time.monotonic() + 60
        while True:
            try:
                registry.connect("postgres").close()
                break
            except psycopg.OperationalError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.25)
        registry.prepare()
        with registry.connect("postgres") as conn:
            for role in ("qa_api", "qa_runner"):
                conn.execute(sql.SQL("ALTER ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(registry.PASSWORDS[role]),
                ))
            conn.execute("CREATE ROLE qa_owner NOLOGIN")
            conn.execute("CREATE SCHEMA qa AUTHORIZATION qa_owner")
        for _ in range(2):
            registry.docker(
                "exec", container, "psql", "-X", "-U", "postgres", "-d", "vibe", "-v", "ON_ERROR_STOP=1",
                "-1", "-c", "SET LOCAL ROLE qa_owner", "-f", "/qa/migrate.sql",
            )
        yield make_conninfo(
            host="127.0.0.1", port=port, dbname="vibe", user="qa_api", password=registry.PASSWORDS["qa_api"],
        )
    finally:
        registry.remove_container(container)


@pytest.fixture(scope="session")
def server(postgres):
    with pytest.MonkeyPatch.context() as patch, socket.create_server(("127.0.0.1", 0)) as sock:
        patch.setenv("QA_ORIGIN", ORIGIN)
        patch.setenv("DATABASE_URL", postgres)
        patch.setenv("TRUST_PROXY_HEADERS", "true")
        patch.setenv("PROXY_HOPS", "1")
        patch.setenv("CLIENT_IP_SOURCE", "xff_from_end")
        app = create_app()
        service = uvicorn.Server(uvicorn.Config(app, proxy_headers=False, log_level="warning", timeout_graceful_shutdown=2))
        thread = threading.Thread(target=service.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not service.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.02)
            yield app, sock.getsockname()[1]
        finally:
            service.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()


def add_scenario(db, scenario="smoke"):
    checks = [
        {"scenario_id": name, "selection": "required", "has_test": True, "reason": "Обязательный минимум"}
        for name in dict.fromkeys(["smoke", scenario])
    ]
    criteria = [{
        "id": "c1", "source": "catalog", "requirement": "Версия доступна.", "precondition": "Открыт чат.",
        "action": "Запросить версию.", "expected": "Версия совпадает.", "scope": "Текущая сборка.",
    }]
    assertions = [{"assertion_id": "version", "criterion_id": "c1", "step": 1, "condition": "Версия совпадает."}]
    db.execute("""
        INSERT INTO qa.saved_scenarios (
            scenario_id, title, test_sha, file_sha256, path, rules_sha, diff_known, criteria, checks, data, assertions
        ) VALUES (%s, 'Экран входа, API и версия', %s, %s, 'tests/smoke.spec.ts', %s, true, %s, %s, '{}', %s)
    """, (scenario, TEST_SHA, FILE_SHA, TEST_SHA, Jsonb(criteria), Jsonb(checks), Jsonb(assertions)))


@pytest.fixture
def db(postgres):
    with registry.connect("postgres") as conn:
        conn.execute("""
            TRUNCATE qa.profiles, qa.saved_scenarios, qa.measurements, environments.versions,
                     access.accounts, access.events CASCADE
        """)
        conn.execute("UPDATE access.settings SET paid_allowed = true")
        registry.register("registry_admin", "stage", "https://stage.test", STAGE_SHA)
        registry.register("registry_admin", "stage", "https://stage.test", STAGE_SHA)
        registry.register("registry_admin", "demo-a", "https://demo-a.test", DEMO_SHA, STAGE_SHA)
        conn.execute("""
            INSERT INTO qa.measurements (environment, version_no, commit_sha, instance)
            VALUES ('stage', 2, %s, 'process-1'), ('demo-a', 1, %s, 'process-2')
        """, (STAGE_SHA, DEMO_SHA))
        add_scenario(conn)
        yield conn


@pytest.fixture(scope="session")
def password():
    value = passwords.generate_password()
    return value, passwords.hash_password(value)


class Client:
    def __init__(self, port, credentials, address):
        self.port = port
        self.credentials = credentials
        self.address = address
        self.cookie = None

    @contextmanager
    def connect(self, method, path, body=None, **headers):
        defaults = {"Host": "qa.test", "Origin": ORIGIN, "X-Forwarded-For": self.address}
        if self.cookie:
            defaults["Cookie"] = self.cookie
        if body is not None:
            defaults["Content-Type"] = "application/json"
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
        merged = {k: v for k, v in (defaults | headers).items() if v is not None}
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=12)
        try:
            conn.request(method, path, body, merged)
            response = conn.getresponse()
            assert response.getheader("Cache-Control") == "no-store"
            yield response
        finally:
            conn.close()

    def request(self, method, path, body=None, *, status=200, error=None, **headers):
        with self.connect(method, path, body, **headers) as response:
            raw = response.read()
            assert response.status == status, (method, path, response.status, raw[:300])
            if status == 204:
                assert not raw
                return None
            data = json.loads(raw)
            if error:
                assert data["code"] == error
                assert set(data) == {"code", "message", "retryable", "operation_id"}
            return data

    def login(self):
        with self.connect("POST", "/api/session", self.credentials) as response:
            assert response.status == 200
            self.cookie = response.getheader("Set-Cookie").split(";")[0]
            self.me = json.loads(response.read())
        return self

    def create(self, **changes):
        body = {
            "kind": "saved", "scenario_id": "smoke", "test_sha": TEST_SHA, "environment": "stage",
            "version_no": 2, "idempotency_key": secrets.token_hex(8),
        }
        return self.request("POST", "/api/tasks", body | changes, status=201)


@pytest.fixture
def clients(server, db, password):
    def make():
        login = registry.new_login()
        registry.run("registry_admin", "SELECT access.admin_create(%s, %s, %s)", (login, login, password[1]))
        address = "2001:db8::" + secrets.token_hex(2)
        return Client(server[1], {"login": login, "password": password[0]}, address)
    return make


@pytest.fixture
def user(clients):
    return clients().login()
