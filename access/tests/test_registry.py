import json
import secrets
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import psycopg
from psycopg import sql

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = json.loads((ROOT / "access" / "contracts" / "password-examples.json").read_text(encoding="utf-8"))
HASH = EXAMPLES["verify"][0]["hash"]
OTHER_HASH = EXAMPLES["verify"][1]["hash"]
APP_ROLES = ("chat_stage", "chat_prod", "factory", "qa_api", "qa_runner", "registry_admin")
PASSWORDS = {role: secrets.token_hex(16) for role in ("postgres", "registry_owner", *APP_ROLES)}
RESTRICT_KEY = secrets.token_hex(16)
PROD = "prod"
APP_OF = {
    "chat_stage": ("chat", "stage"),
    "chat_prod": ("chat", "prod"),
    "factory": ("factory", None),
    "qa_api": ("qa", None),
}
USED_LOGINS = set()
STAND = {}


def docker(*args):
    done = subprocess.run(["docker", *args], capture_output=True, text=True)
    if done.returncode:
        raise RuntimeError(f"команда docker {args[0]} завершилась с кодом {done.returncode}: {done.stderr.strip()}")
    return done.stdout.strip()


def remove_container(container_id):
    subprocess.run(["docker", "rm", "-f", container_id], capture_output=True)
    deadline = time.monotonic() + 30
    while docker("ps", "-aq", "--no-trunc", "--filter", f"id={container_id}"):
        if time.monotonic() > deadline:
            raise RuntimeError(f"контейнер {container_id} не удалён")
        time.sleep(0.5)


def connect(role, password=None, dbname="vibe", autocommit=True):
    return psycopg.connect(
        host="127.0.0.1",
        port=STAND["port"],
        dbname=dbname,
        user=role,
        password=PASSWORDS[role] if password is None else password,
        autocommit=autocommit,
        connect_timeout=5,
    )


def run(role, query, params=None, dbname="vibe"):
    with connect(role, dbname=dbname) as conn:
        cursor = conn.execute(query, params)
        return cursor.fetchall() if cursor.description else None


def prepare(admin_password=None, dbname="vibe", script="/prepare-db.sql", factory_password=""):
    env = {
        "PGPASSWORD": PASSWORDS["postgres"],
        "CHAT_STAGE_PASSWORD": PASSWORDS["chat_stage"],
        "CHAT_PROD_PASSWORD": PASSWORDS["chat_prod"],
        "REGISTRY_ADMIN_PASSWORD": admin_password or PASSWORDS["registry_admin"],
        "FACTORY_DB_PASSWORD": factory_password,
    }
    options = [item for name, value in env.items() for item in ("-e", f"{name}={value}")]
    docker(
        "exec", *options, STAND["id"],
        "psql", "-X", "-q", "-h", "127.0.0.1", "-U", "postgres", "-d", dbname, "-f", script,
    )


def grant_logins():
    with connect("postgres") as conn:
        for role in ("registry_owner", "factory", "qa_api", "qa_runner"):
            conn.execute(
                sql.SQL("ALTER ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(role), sql.Literal(PASSWORDS[role]))
            )


def setUpModule():
    STAND["id"] = docker(
        "run", "-d", "--rm", "--pull", "never",
        "--label", "vibe.access.test", "--label", "codex.qa-2-6",
        "-p", "127.0.0.1::5432",
        "--tmpfs", "/var/lib/postgresql/data",
        "-e", f"POSTGRES_PASSWORD={PASSWORDS['postgres']}",
        "-e", "POSTGRES_DB=vibe",
        "-v", f"{ROOT / 'infra' / 'local' / 'prepare-db.sql'}:/prepare-db.sql:ro",
        "-v", f"{ROOT / 'access' / 'migrations'}:/migrations:ro",
        "postgres:17-alpine",
    )
    unittest.addModuleCleanup(remove_container, STAND["id"])
    STAND["port"] = int(docker("port", STAND["id"], "5432/tcp").splitlines()[0].rsplit(":", 1)[1])
    deadline = time.monotonic() + 60
    while True:
        try:
            connect("postgres").close()
            break
        except psycopg.OperationalError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.5)
    prepare()
    grant_logins()


def new_login(prefix="user"):
    login = f"{prefix}-{secrets.token_hex(4)}"
    USED_LOGINS.add(login)
    return login


def sha():
    return secrets.token_hex(20)


def create_participant(login=None, display_name=None):
    login = login or new_login()
    rows = run("registry_admin", "SELECT access.admin_create(%s, %s, %s)", (login, display_name, HASH))
    return login, rows[0][0]


def create_test_record(environment, expired=False):
    account_id, login, _ = run(
        "qa_runner", "SELECT * FROM access.create_test_user(%s, 0, %s)", (environment, HASH)
    )[0]
    USED_LOGINS.add(login)
    if expired:
        run("registry_owner", "UPDATE access.accounts SET expires_at = now() WHERE id = %s", (account_id,))
    return login, account_id


def revoke_test_record(account_id):
    return run("qa_runner", "SELECT access.revoke_test_user(%s)", (account_id,))[0][0]


def last_event_id():
    return run("registry_owner", "SELECT coalesce(max(id), 0) FROM access.events")[0][0]


def events_after(event_id):
    return run(
        "registry_owner",
        "SELECT app, environment, event, account_id, result, reason FROM access.events WHERE id > %s ORDER BY id",
        (event_id,),
    )


def account(account_id):
    return run(
        "registry_owner",
        "SELECT state, access_version, suspension_seq FROM access.accounts WHERE id = %s",
        (account_id,),
    )[0]


def finish(role, account_id, version, password_ok):
    return run(role, "SELECT * FROM access.login_finish(%s, %s, %s)", (account_id, version, password_ok))


def set_state(login, action):
    return run("registry_admin", "SELECT access.admin_set_state(%s, %s)", (login, action))[0][0]


def reset(login, password_hash=OTHER_HASH):
    return run("registry_admin", "SELECT access.admin_reset(%s, %s)", (login, password_hash))[0][0]


def register(role, environment, url, commit_sha, base_sha=None, change="register", release_ref=None):
    return run(
        role,
        "SELECT environments.register(%s, %s, %s, %s, %s, %s)",
        (environment, url, commit_sha, base_sha, change, release_ref),
    )[0][0]


def request_release(ref, kind="release", name="Участник"):
    return run("factory", "SELECT environments.request_factory_stage(%s, %s, %s)", (kind, ref, name))[0][0]


def take_release(request):
    return run("factory", "SELECT environments.take_factory_stage(%s)", (request,))[0][0]


def finish_release(request):
    return run("factory", "SELECT environments.release_factory_stage(%s)", (request,))[0][0]


class RegistryCase(unittest.TestCase):
    def assertSqlstate(self, sqlstate, role, query, params=None, dbname="vibe"):
        with self.assertRaises(psycopg.Error) as caught:
            run(role, query, params, dbname=dbname)
        self.assertEqual(caught.exception.sqlstate, sqlstate)

    def assertDenied(self, role, args, account_id, reason):
        last = last_event_id()
        self.assertEqual(finish(role, *args), [])
        app, environment = APP_OF[role]
        self.assertEqual(events_after(last), [(app, environment, "login_denied", account_id, "denied", reason)])


class Preparation(RegistryCase):
    def snapshot(self):
        common = ("-h", "127.0.0.1", "-U", "postgres", f"--restrict-key={RESTRICT_KEY}")
        env = ("-e", f"PGPASSWORD={PASSWORDS['postgres']}")
        return {
            "dump": docker("exec", *env, STAND["id"], "pg_dump", *common, "-d", "vibe", "-n", "access", "-n", "environments"),
            "roles": docker("exec", *env, STAND["id"], "pg_dumpall", *common, "--roles-only", "--no-role-passwords"),
            "default_acl": run(
                "postgres",
                "SELECT defaclrole::regrole::text, defaclnamespace, defaclobjtype, defaclacl::text"
                " FROM pg_default_acl ORDER BY 1, 2, 3",
            ),
            "pg_roles": run("postgres", "SELECT * FROM pg_roles ORDER BY rolname"),
        }

    def test_repeat_keeps_state(self):
        try:
            self.assertTrue(run("qa_runner", "SELECT environments.take_stage('run_repeat', 'QA')")[0][0])
            request_release("rel_repeat")
            prepare()
            login, account_id = create_participant()
            self.assertEqual(len(finish("chat_stage", account_id, 1, True)), 1)
            register("registry_admin", "prod", "https://prod.test", sha(), sha())
            before = self.snapshot()
            prepare()
            after = self.snapshot()
            logins = dict(run("postgres", "SELECT rolname, rolcanlogin FROM pg_roles"))
        finally:
            grant_logins()
            run("registry_owner", "UPDATE environments.stage_requests SET state = 'released', lease_until = NULL"
                                  " WHERE state <> 'released'")
        self.assertIn("0007_stage_factory", before["dump"])
        self.assertIn("run_repeat", after["dump"])
        self.assertIn("rel_repeat", after["dump"])
        for part in before:
            with self.subTest(part):
                self.assertEqual(before[part], after[part])
        self.assertIn("CREATE SCHEMA access", before["dump"])
        self.assertIn("CREATE ROLE registry_owner", before["roles"])
        self.assertEqual(
            {role: logins[role] for role in ("registry_owner", *APP_ROLES)},
            {
                "registry_owner": False,
                "registry_admin": True,
                "chat_stage": True,
                "chat_prod": True,
                "factory": False,
                "qa_api": False,
                "qa_runner": False,
            },
        )

    def test_applications(self):
        self.assertEqual(
            run("registry_owner", "SELECT role_name, app, environment FROM access.applications ORDER BY role_name"),
            [
                ("chat_prod", "chat", "prod"),
                ("chat_stage", "chat", "stage"),
                ("factory", "factory", None),
                ("qa_api", "qa", None),
                ("qa_runner", "qa_runner", None),
                ("registry_admin", "admin", None),
            ],
        )

    def test_role_passwords(self):
        new_password = secrets.token_hex(16)
        try:
            prepare()
            for role in ("chat_stage", "chat_prod", "registry_admin"):
                connect(role).close()
            prepare(admin_password=new_password)
            connect("registry_admin", new_password).close()
            with self.assertRaises(psycopg.OperationalError):
                connect("registry_admin").close()
            with self.assertRaises(psycopg.OperationalError):
                connect("factory").close()
            prepare(factory_password=new_password)
            connect("factory", new_password).close()
        finally:
            prepare()
            grant_logins()
        connect("registry_admin").close()


CHAT = {"chat_stage", "chat_prod"}
PANELS = {"factory", "qa_api"}
READERS = CHAT | PANELS
ADMIN = {"registry_admin"}
INTERNAL = {
    "access.caller(text[])",
    "access.visible(access.accounts,access.applications)",
    "access.state_of(access.accounts)",
    "environments.check_stage_registration()",
}


def permission_calls():
    return {
        "access.login_lookup(text)": ("SELECT * FROM access.login_lookup(%s)", ("",), READERS),
        "access.login_finish(uuid,integer,boolean)": (
            "SELECT * FROM access.login_finish(NULL, NULL, false)", None, READERS,
        ),
        "access.record_logout(uuid)": ("SELECT access.record_logout(%s)", (uuid.uuid4(),), READERS),
        "access.account_status(uuid)": (
            "SELECT * FROM access.account_status(%s)", (uuid.uuid4(),), READERS | {"qa_runner"},
        ),
        "access.session_open(bytea,uuid,integer,bytea)": (
            "SELECT access.session_open(%s, %s, 1, NULL)", (secrets.token_bytes(32), uuid.uuid4()), PANELS,
        ),
        "access.session_status(bytea)": (
            "SELECT * FROM access.session_status(%s)", (secrets.token_bytes(32),), PANELS,
        ),
        "access.session_close(bytea)": ("SELECT access.session_close(%s)", (secrets.token_bytes(32),), PANELS),
        "access.login_begin(bytea,bytea)": (
            "SELECT * FROM access.login_begin(%s, %s)", (secrets.token_bytes(32), secrets.token_bytes(32)), PANELS,
        ),
        "access.login_end(uuid,text)": ("SELECT access.login_end(%s, 'denied')", (uuid.uuid4(),), PANELS),
        "access.paid_operations_allowed()": ("SELECT access.paid_operations_allowed()", None, set(APP_ROLES)),
        "access.create_test_user(text,integer,text)": (
            "SELECT * FROM access.create_test_user('stage', 1, %s)", (HASH,), {"qa_runner"},
        ),
        "access.revoke_test_user(uuid)": ("SELECT access.revoke_test_user(%s)", (uuid.uuid4(),), {"qa_runner"}),
        "access.admin_create(text,text,text)": (
            "SELECT access.admin_create(%s, NULL, %s)", (new_login(), HASH), ADMIN,
        ),
        "access.admin_reset(text,text)": ("SELECT access.admin_reset(%s, %s)", ("nobody", HASH), ADMIN),
        "access.admin_set_state(text,text)": ("SELECT access.admin_set_state('nobody', 'suspend')", None, ADMIN),
        "access.admin_list()": ("SELECT * FROM access.admin_list()", None, ADMIN),
        "access.admin_log(text,boolean,integer)": ("SELECT * FROM access.admin_log(NULL, true, 1)", None, ADMIN),
        "access.admin_set_paid(boolean)": ("SELECT access.admin_set_paid(true)", None, ADMIN),
        "environments.current()": (
            "SELECT * FROM environments.current()", None, {"factory", "qa_api", "qa_runner", "registry_admin"},
        ),
        "environments.stage_queue()": (
            "SELECT * FROM environments.stage_queue()", None, {"qa_api", "qa_runner", "factory"},
        ),
        "environments.request_factory_stage(text,text,text)": (
            "SELECT environments.request_factory_stage('release', 'rel_test', 'Участник')", None, {"factory"},
        ),
        "environments.take_factory_stage(bigint)": ("SELECT environments.take_factory_stage(0)", None, {"factory"}),
        "environments.release_factory_stage(bigint)": ("SELECT environments.release_factory_stage(0)", None, {"factory"}),
        "environments.take_stage(text,text)": (
            "SELECT environments.take_stage('run_test', 'Участник')", None, {"qa_runner"},
        ),
        "environments.renew_stage(text)": ("SELECT environments.renew_stage('run_test')", None, {"qa_runner"}),
        "environments.release_stage(text)": ("SELECT environments.release_stage('run_test')", None, {"qa_runner"}),
        "environments.request_research(text,text)": (
            "SELECT environments.request_research('tsk_test', 'Участник')", None, {"qa_runner"},
        ),
        "environments.take_research(bigint)": ("SELECT environments.take_research(0)", None, {"qa_runner"}),
        "environments.renew_research(bigint)": ("SELECT environments.renew_research(0)", None, {"qa_runner"}),
        "environments.release_research(bigint)": ("SELECT environments.release_research(0)", None, {"qa_runner"}),
        "environments.register(text,text,text,text,text,text)": (
            "SELECT environments.register('prod', 'https://prod.test', %s, %s, 'register', NULL)",
            (sha(), sha()),
            {"factory", "registry_admin"},
        ),
    }


EXPECTED_ERRORS = {("environments.register(text,text,text,text,text,text)", "factory"): "22023"}


def call_in_rollback(role, query, params):
    with connect(role) as conn:
        with conn.transaction(force_rollback=True):
            conn.execute(query, params)


class Permissions(RegistryCase):
    def test_role_and_function(self):
        for function, (query, params, allowed) in permission_calls().items():
            for role in (*APP_ROLES, "registry_owner", "postgres"):
                with self.subTest(function=function, role=role):
                    expected = EXPECTED_ERRORS.get((function, role)) if role in allowed else "42501"
                    if expected is None:
                        call_in_rollback(role, query, params)
                        continue
                    with self.assertRaises(psycopg.Error) as caught:
                        call_in_rollback(role, query, params)
                    self.assertEqual(caught.exception.sqlstate, expected)

    def test_catalog(self):
        calls = permission_calls()
        functions = run(
            "postgres",
            "SELECT p.oid::regprocedure::text, pg_get_userbyid(p.proowner)::text, p.prosecdef, p.proconfig,"
            " has_function_privilege('public', p.oid, 'EXECUTE')"
            " FROM pg_proc AS p WHERE p.pronamespace IN ('access'::regnamespace, 'environments'::regnamespace)",
        )
        self.assertEqual({row[0] for row in functions}, set(calls) | INTERNAL)
        for name, owner, definer, config, public in functions:
            with self.subTest(name):
                self.assertEqual(owner, "registry_owner")
                self.assertEqual(config, ["search_path=pg_catalog, pg_temp"])
                self.assertFalse(public)
                self.assertEqual(definer, name not in INTERNAL)
                allowed = set() if name in INTERNAL else calls[name][2]
                for role in APP_ROLES:
                    granted = run("postgres", "SELECT has_function_privilege(%s, %s::regprocedure, 'EXECUTE')", (role, name))
                    self.assertEqual(granted[0][0], role in allowed, role)
        for role in APP_ROLES:
            with self.subTest(role=role):
                rows = run(
                    "postgres",
                    "SELECT has_schema_privilege(%s, 'access', 'USAGE'), has_schema_privilege(%s, 'environments', 'USAGE'),"
                    " has_schema_privilege(%s, 'access', 'CREATE'), has_schema_privilege(%s, 'environments', 'CREATE')",
                    (role, role, role, role),
                )
                self.assertEqual(rows, [(True, role not in CHAT, False, False)])

    def test_tables_closed(self):
        relations = run(
            "postgres",
            "SELECT n.nspname, c.relname, c.relkind FROM pg_class AS c JOIN pg_namespace AS n ON n.oid = c.relnamespace"
            " WHERE n.nspname IN ('access', 'environments') AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')",
        )
        tables = {(schema, name) for schema, name, kind in relations if kind != "S"}
        sequences = {f"{schema}.{name}" for schema, name, kind in relations if kind == "S"}
        self.assertEqual(
            tables,
            {
                ("access", "accounts"),
                ("access", "applications"),
                ("access", "events"),
                ("access", "login_attempts"),
                ("access", "sessions"),
                ("access", "settings"),
                ("access", "migrations"),
                ("environments", "versions"),
                ("environments", "stage_requests"),
            },
        )
        self.assertEqual(sequences, {"access.events_id_seq", "environments.stage_requests_request_no_seq"})
        for role in APP_ROLES:
            with connect(role) as conn:
                for table in sorted(tables):
                    with self.subTest(role=role, table=table):
                        with self.assertRaises(psycopg.Error) as caught:
                            conn.execute(sql.SQL("SELECT FROM {}").format(sql.Identifier(*table)))
                        self.assertEqual(caught.exception.sqlstate, "42501")
            for sequence in sequences:
                with self.subTest(role=role, sequence=sequence):
                    rows = run("postgres", "SELECT has_sequence_privilege(%s, %s, 'USAGE, SELECT, UPDATE')", (role, sequence))
                    self.assertEqual(rows, [(False,)])


class Visibility(RegistryCase):
    def test_session_user_sets_app(self):
        login, account_id = create_participant()
        last = last_event_id()
        for role in APP_OF:
            rows = run(role, "SELECT account_id, state FROM access.login_finish(%s, 1, true)", (account_id,))
            self.assertEqual(rows, [(account_id, "active")], role)
        self.assertEqual(
            events_after(last),
            [(app, environment, "login", account_id, "ok", None) for app, environment in APP_OF.values()],
        )

    def test_test_record_of_other_environment(self):
        login, account_id = create_test_record("prod")
        for role in ("chat_stage", "factory", "qa_api"):
            with self.subTest(role):
                self.assertEqual(run(role, "SELECT * FROM access.login_lookup(%s)", (login,)), [])
                self.assertEqual(run(role, "SELECT * FROM access.account_status(%s)", (account_id,)), [])
                self.assertDenied(role, (account_id, 1, True), None, "unknown_login")
                last = last_event_id()
                run(role, "SELECT access.record_logout(%s)", (account_id,))
                self.assertEqual(events_after(last), [])
        self.assertEqual(run("chat_prod", "SELECT * FROM access.login_lookup(%s)", (login,)), [(account_id, HASH, 1)])
        for role in ("chat_prod", "qa_runner"):
            rows = run(role, "SELECT account_id, state, is_test, environment, messages_allowed FROM access.account_status(%s)", (account_id,))
            self.assertEqual(rows, [(account_id, "active", True, "prod", 0)], role)
        last = last_event_id()
        self.assertEqual(len(finish("chat_prod", account_id, 1, True)), 1)
        run("chat_prod", "SELECT access.record_logout(%s)", (account_id,))
        self.assertEqual(
            events_after(last),
            [
                ("chat", "prod", "login", account_id, "ok", None),
                ("chat", "prod", "logout", account_id, "ok", None),
            ],
        )

    def test_invisible_record_not_locked(self):
        login, account_id = create_test_record("prod")
        with connect("chat_stage") as conn, conn.transaction(force_rollback=True):
            self.assertEqual(conn.execute("SELECT * FROM access.login_finish(%s, 1, true)", (account_id,)).fetchall(), [])
            rows = run("registry_owner", "SELECT id FROM access.accounts WHERE id = %s FOR UPDATE NOWAIT", (account_id,))
            self.assertEqual(rows, [(account_id,)])

    def test_expired_test_record(self):
        login, account_id = create_test_record("stage", expired=True)
        rows = run("qa_runner", "SELECT state FROM access.account_status(%s)", (account_id,))
        self.assertEqual(rows, [("expired",)])
        self.assertEqual(run("chat_stage", "SELECT access_version FROM access.login_lookup(%s)", (login,)), [(1,)])
        self.assertDenied("chat_stage", (account_id, 1, True), account_id, "expired")


class PanelSessions(RegistryCase):
    def open(self, role, account_id, version=1, previous=None):
        token = secrets.token_bytes(32)
        expires_at = run(role, "SELECT access.session_open(%s, %s, %s, %s)", (token, account_id, version, previous))[0][0]
        return token, expires_at

    def status(self, role, token):
        rows = run(
            role, "SELECT account_id, state, session_version, access_version FROM access.session_status(%s)", (token,)
        )
        return rows[0] if rows else None

    def test_session_is_shared_by_panels(self):
        _, account_id = create_participant()
        for opener, closer in (("factory", "qa_api"), ("qa_api", "factory")):
            with self.subTest(opener):
                token, expires_at = self.open(opener, account_id)
                self.assertIsNotNone(expires_at)
                for role in PANELS:
                    self.assertEqual(self.status(role, token), (account_id, "active", 1, 1))
                self.assertEqual(run(closer, "SELECT access.session_close(%s)", (token,)), [(account_id,)])
                self.assertEqual(run(opener, "SELECT access.session_close(%s)", (token,)), [(None,)])
                for role in PANELS:
                    self.assertIsNone(self.status(role, token))

    def test_state_changes_are_visible_and_block_opening(self):
        login, account_id = create_participant()
        token, _ = self.open("factory", account_id)
        reset(login)
        self.assertEqual(self.status("qa_api", token), (account_id, "active", 1, 2))
        self.assertIsNone(self.open("qa_api", account_id)[1])
        set_state(login, "suspend")
        self.assertEqual(self.status("qa_api", token), (account_id, "suspended", 1, 3))
        self.assertIsNone(self.open("qa_api", account_id, 3)[1])
        set_state(login, "resume")
        token, _ = self.open("factory", account_id, 3)
        set_state(login, "revoke")
        self.assertEqual(self.status("qa_api", token), (account_id, "revoked", 3, 4))
        self.assertIsNone(self.open("qa_api", account_id, 4)[1])

    def test_test_record_has_no_session(self):
        _, account_id = create_test_record("stage")
        for role in PANELS:
            token, expires_at = self.open(role, account_id)
            self.assertIsNone(expires_at)
            self.assertIsNone(self.status(role, token))

    def test_opening_removes_previous_and_own_expired_sessions(self):
        _, account_id = create_participant()
        _, other_id = create_participant()
        expired, _ = self.open("factory", account_id)
        foreign, _ = self.open("factory", other_id)
        run("registry_owner", "UPDATE access.sessions SET expires_at = now() WHERE token_hash IN (%s, %s)", (expired, foreign))
        self.assertIsNone(self.status("qa_api", expired))
        kept, _ = self.open("factory", account_id)
        previous, _ = self.open("factory", account_id)
        current, _ = self.open("qa_api", account_id, previous=previous)
        rows = run("registry_owner", "SELECT token_hash FROM access.sessions WHERE account_id IN (%s, %s)", (account_id, other_id))
        self.assertEqual({row[0] for row in rows}, {foreign, kept, current})


class LoginAttempts(RegistryCase):
    def setUp(self):
        self.source = secrets.token_bytes(32)
        self.pair = secrets.token_bytes(32)

    def begin(self, role, pair=None):
        return run(role, "SELECT * FROM access.login_begin(%s, %s)", (self.source, pair or self.pair))[0]

    def end(self, role, attempt_id, outcome):
        run(role, "SELECT access.login_end(%s, %s)", (attempt_id, outcome))

    def deny(self, role, pair=None):
        attempt_id, retry_after = self.begin(role, pair)
        self.assertIsNone(retry_after)
        self.end(role, attempt_id, "denied")

    def assertLimited(self, pair=None):
        for role in PANELS:
            attempt_id, retry_after = self.begin(role, pair)
            self.assertIsNone(attempt_id)
            self.assertTrue(1 <= retry_after <= 900)

    def test_panels_share_pair_limit(self):
        for role in ("factory", "qa_api", "factory", "factory", "qa_api"):
            self.deny(role)
        self.assertLimited()
        self.assertIsNotNone(self.begin("qa_api", secrets.token_bytes(32))[0])
        run("registry_owner", "UPDATE access.login_attempts SET at = at - interval '15 minutes' WHERE pair_hash = %s",
            (self.pair,))
        self.assertIsNotNone(self.begin("factory")[0])

    def test_panels_share_source_limit(self):
        for index in range(30):
            self.deny(("factory", "qa_api")[index % 2], secrets.token_bytes(32))
        self.assertLimited(secrets.token_bytes(32))

    def test_success_clears_pair_but_not_source(self):
        for _ in range(4):
            self.deny("factory")
        self.end("qa_api", self.begin("qa_api")[0], "ok")
        for _ in range(5):
            self.deny("factory")
        self.assertLimited()
        for _ in range(21):
            self.deny("qa_api", secrets.token_bytes(32))
        self.assertLimited(secrets.token_bytes(32))

    def test_success_keeps_failures_of_other_login(self):
        for _ in range(4):
            self.deny("factory")
        self.end("qa_api", self.begin("qa_api", secrets.token_bytes(32))[0], "ok")
        self.deny("factory")
        self.assertLimited()

    def test_simultaneous_attempts_take_places(self):
        with ThreadPoolExecutor(8) as workers:
            rows = list(workers.map(self.begin, ["factory", "qa_api"] * 4))
        held = [row[0] for row in rows if row[0]]
        self.assertEqual(len(held), 5)
        self.assertEqual([row[1] for row in rows if not row[0]], [1] * 3)
        self.end("factory", held[0], "released")
        self.assertIsNotNone(self.begin("qa_api")[0])


class TestUsers(RegistryCase):
    def test_creation_and_revocation(self):
        last = last_event_id()
        account_id, login, expires = run(
            "qa_runner", "SELECT * FROM access.create_test_user('stage', 1, %s)", (HASH,)
        )[0]
        USED_LOGINS.add(login)
        self.assertRegex(login, r"^test-[0-9a-f]{16}$")
        self.assertEqual(
            run("registry_owner", "SELECT login, display_name, kind, password_hash, environment, messages_allowed,"
                " created_by, expires_at, expires_at - created_at FROM access.accounts WHERE id = %s", (account_id,)),
            [(login, login, "test", HASH, "stage", 1, "qa_runner", expires, timedelta(minutes=30))],
        )
        self.assertEqual(account(account_id), ("active", 1, 0))
        self.assertTrue(revoke_test_record(account_id))
        self.assertFalse(revoke_test_record(account_id))
        self.assertEqual(account(account_id), ("revoked", 2, 1))
        self.assertEqual(events_after(last), [
            ("qa_runner", "stage", event, account_id, "ok", None) for event in ("create", "revoke")
        ])

    def test_participant_and_unknown(self):
        _, participant = create_participant()
        last = last_event_id()
        self.assertFalse(revoke_test_record(participant))
        self.assertFalse(revoke_test_record(uuid.uuid4()))
        self.assertEqual(events_after(last), [])
        self.assertEqual(run("qa_runner", "SELECT * FROM access.account_status(%s)", (participant,)),
                         [(participant, "active", 1, 0, False, None, None, None)])
        self.assertSqlstate("42501", "qa_runner", "INSERT INTO access.accounts DEFAULT VALUES")

    def test_invalid_arguments(self):
        last = last_event_id()
        invalid = [(None, 0, HASH), ("production", 0, HASH), ("stage", None, HASH), ("stage", -1, HASH),
                   ("stage", 2, HASH), ("stage", 0, None)]
        invalid.extend(("stage", 0, example["hash"]) for example in EXAMPLES["rejected_hashes"])
        for args in invalid:
            self.assertSqlstate("22023", "qa_runner", "SELECT * FROM access.create_test_user(%s, %s, %s)", args)
        self.assertSqlstate("22023", "qa_runner", "SELECT access.revoke_test_user(NULL)")
        self.assertEqual(events_after(last), [])

    def test_parallel_creation_and_revocation(self):
        barrier = threading.Barrier(8)

        def create(_):
            barrier.wait(timeout=5)
            return create_test_record("prod")

        def revoke(account_id):
            barrier.wait(timeout=5)
            return revoke_test_record(account_id)

        last = last_event_id()
        with ThreadPoolExecutor(8) as pool:
            records = list(pool.map(create, range(8)))
            self.assertEqual(len({login for login, _ in records}), 8)
            account_id = records[0][1]
            results = list(pool.map(revoke, [account_id] * 8))
        self.assertEqual(sorted(results), [False] * 7 + [True])
        self.assertEqual(account(account_id), ("revoked", 2, 1))
        self.assertCountEqual(events_after(last), [
            ("qa_runner", "prod", "create", record_id, "ok", None) for _, record_id in records
        ] + [("qa_runner", "prod", "revoke", account_id, "ok", None)])


class Constraints(RegistryCase):
    def test_rejected_hashes(self):
        for example in EXAMPLES["rejected_hashes"]:
            with self.subTest(example["name"]):
                self.assertSqlstate(
                    "23514",
                    "registry_owner",
                    "INSERT INTO access.accounts (login, display_name, kind, password_hash, created_by)"
                    " VALUES (%s, 'x', 'participant', %s, 'admin')",
                    (new_login(), example["hash"]),
                )
                self.assertSqlstate(
                    "22023", "registry_admin", "SELECT access.admin_create(%s, NULL, %s)", (new_login(), example["hash"])
                )

    def test_valid_hashes(self):
        for stored in {example["hash"] for example in EXAMPLES["verify"]}:
            with self.subTest(stored):
                login, account_id = create_participant()
                self.assertEqual(reset(login, stored), "ok")

    def test_event_combinations(self):
        login, account_id = create_participant()
        rejected = [
            ("chat", "stage", "login_denied", account_id, "denied", "unknown_login"),
            ("factory", None, "login_denied", None, "denied", "wrong_password"),
            ("factory", None, "login", account_id, "ok", "changed"),
            ("factory", "stage", "login", account_id, "ok", None),
            ("chat", None, "login", account_id, "ok", None),
            ("admin", None, "paid_stop", account_id, "ok", None),
            ("qa_runner", "stage", "reset", account_id, "ok", None),
        ]
        for row in rejected:
            with self.subTest(row):
                self.assertSqlstate(
                    "23514",
                    "registry_owner",
                    "INSERT INTO access.events (app, environment, event, account_id, result, reason)"
                    " VALUES (%s, %s, %s, %s, %s, %s)",
                    row,
                )

    def test_parallel_create(self):
        login = new_login()
        creates = "SELECT count(*) FROM access.events WHERE event = 'create'"
        before = run("registry_owner", creates)[0][0]
        connections = [connect("registry_admin") for _ in range(8)]
        barrier = threading.Barrier(len(connections))
        results = [None] * len(connections)

        def create(index):
            barrier.wait()
            try:
                results[index] = connections[index].execute(
                    "SELECT access.admin_create(%s, NULL, %s)", (login, HASH)
                ).fetchone()[0]
            except psycopg.Error as error:
                results[index] = error.sqlstate

        threads = [threading.Thread(target=create, args=(index,)) for index in range(len(connections))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        for conn in connections:
            conn.close()
        ids = [result for result in results if isinstance(result, uuid.UUID)]
        self.assertEqual(len(ids), 1, results)
        self.assertEqual(results.count("23505"), 7, results)
        self.assertEqual(run("registry_owner", "SELECT id FROM access.accounts WHERE login = %s", (login,)), [(ids[0],)])
        self.assertEqual(run("registry_owner", creates)[0][0], before + 1)
        self.assertEqual(
            run("registry_owner", "SELECT count(*) FROM access.events WHERE account_id = %s", (ids[0],)), [(1,)]
        )


class Transitions(RegistryCase):
    def test_contract_example(self):
        login, account_id = create_participant()
        self.assertEqual(account(account_id), ("active", 1, 0))
        last = last_event_id()
        self.assertEqual(set_state(login, "suspend"), "ok")
        self.assertEqual(account(account_id), ("suspended", 2, 1))
        self.assertEqual(set_state(login, "resume"), "ok")
        self.assertEqual(account(account_id), ("active", 2, 1))
        self.assertEqual(set_state(login, "resume"), "invalid_state")
        rows = run("chat_stage", "SELECT * FROM access.account_status(%s)", (account_id,))
        self.assertEqual(rows, [(account_id, "active", 2, 1, False, None, None, None)])
        self.assertEqual(set_state(login, "revoke"), "ok")
        self.assertEqual(account(account_id), ("revoked", 3, 2))
        for action in ("resume", "suspend", "revoke"):
            self.assertEqual(set_state(login, action), "invalid_state", action)
        self.assertEqual(reset(login), "invalid_state")
        self.assertEqual(account(account_id), ("revoked", 3, 2))
        self.assertEqual(run("chat_stage", "SELECT access_version FROM access.login_lookup(%s)", (login,)), [(3,)])
        self.assertSqlstate("23505", "registry_admin", "SELECT access.admin_create(%s, NULL, %s)", (login, OTHER_HASH))
        self.assertEqual(
            events_after(last),
            [("admin", None, event, account_id, "ok", None) for event in ("suspend", "resume", "revoke")],
        )

    def test_reset(self):
        login, account_id = create_participant()
        last = last_event_id()
        self.assertEqual(reset(login), "ok")
        self.assertEqual(account(account_id), ("active", 2, 0))
        self.assertEqual(
            run("registry_owner", "SELECT password_hash FROM access.accounts WHERE id = %s", (account_id,)),
            [(OTHER_HASH,)],
        )
        self.assertEqual(set_state(login, "suspend"), "ok")
        self.assertEqual(reset(login, HASH), "ok")
        self.assertEqual(account(account_id), ("suspended", 4, 1))
        self.assertEqual(set_state(login, "suspend"), "invalid_state")
        self.assertEqual(set_state(login, "revoke"), "ok")
        self.assertEqual(account(account_id), ("revoked", 5, 2))
        self.assertEqual(
            events_after(last),
            [("admin", None, event, account_id, "ok", None) for event in ("reset", "suspend", "reset", "revoke")],
        )

    def test_not_found(self):
        test_login, test_id = create_test_record("stage")
        last = last_event_id()
        for login in ("nobody", test_login, "Maria", ""):
            with self.subTest(login):
                self.assertEqual(reset(login), "not_found")
                for action in ("suspend", "resume", "revoke"):
                    self.assertEqual(set_state(login, action), "not_found")
        self.assertEqual(account(test_id), ("active", 1, 0))
        self.assertEqual(events_after(last), [])

    def test_invalid_arguments(self):
        login, account_id = create_participant()
        calls = [
            ("chat_stage", "SELECT * FROM access.login_lookup(NULL)", None),
            ("chat_stage", "SELECT * FROM access.login_finish(%s, 1, NULL)", (account_id,)),
            ("chat_stage", "SELECT access.record_logout(NULL)", None),
            ("chat_stage", "SELECT * FROM access.account_status(NULL)", None),
            ("registry_admin", "SELECT access.admin_create(NULL, NULL, %s)", (HASH,)),
            ("registry_admin", "SELECT access.admin_create('Maria', NULL, %s)", (HASH,)),
            ("registry_admin", "SELECT access.admin_create('test-0123456789abcdef', NULL, %s)", (HASH,)),
            ("registry_admin", "SELECT access.admin_create('ab', NULL, %s)", (HASH,)),
            ("registry_admin", "SELECT access.admin_create(%s, '', %s)", (new_login(), HASH)),
            ("registry_admin", "SELECT access.admin_create(%s, %s, %s)", (new_login(), "я" * 65, HASH)),
            ("registry_admin", "SELECT access.admin_create(%s, NULL, NULL)", (new_login(),)),
            ("registry_admin", "SELECT access.admin_reset(NULL, %s)", (HASH,)),
            ("registry_admin", "SELECT access.admin_reset(%s, NULL)", (login,)),
            ("registry_admin", "SELECT access.admin_set_state(NULL, 'suspend')", None),
            ("registry_admin", "SELECT access.admin_set_state(%s, NULL)", (login,)),
            ("registry_admin", "SELECT access.admin_set_state(%s, 'delete')", (login,)),
            ("registry_admin", "SELECT * FROM access.admin_log(NULL, NULL, 10)", None),
            ("registry_admin", "SELECT * FROM access.admin_log(NULL, true, NULL)", None),
            ("registry_admin", "SELECT * FROM access.admin_log(NULL, true, 0)", None),
            ("registry_admin", "SELECT * FROM access.admin_log(NULL, true, 1001)", None),
            ("registry_admin", "SELECT access.admin_set_paid(NULL)", None),
        ]
        last = last_event_id()
        for role, query, params in calls:
            with self.subTest(query):
                self.assertSqlstate("22023", role, query, params)
        self.assertEqual(events_after(last), [])
        self.assertEqual(account(account_id), ("active", 1, 0))


class LoginFinish(RegistryCase):
    def test_success(self):
        login, account_id = create_participant(display_name="Мария")
        self.assertEqual(run("factory", "SELECT * FROM access.login_lookup(%s)", (login,)), [(account_id, HASH, 1)])
        last = last_event_id()
        self.assertEqual(
            finish("factory", account_id, 1, True),
            [(account_id, "active", 1, 0, False, None, None, None, "Мария")],
        )
        self.assertEqual(events_after(last), [("factory", None, "login", account_id, "ok", None)])

    def test_unknown(self):
        self.assertEqual(run("chat_stage", "SELECT * FROM access.login_lookup('')"), [])
        self.assertDenied("chat_stage", (None, None, False), None, "unknown_login")
        self.assertDenied("factory", (uuid.uuid4(), 1, True), None, "unknown_login")

    def test_denials(self):
        login, account_id = create_participant()
        self.assertDenied("qa_api", (account_id, 1, False), account_id, "wrong_password")
        self.assertDenied("qa_api", (account_id, None, True), account_id, "changed")
        set_state(login, "suspend")
        self.assertDenied("chat_stage", (account_id, 2, False), account_id, "wrong_password")
        self.assertDenied("chat_stage", (account_id, 1, True), account_id, "suspended")
        set_state(login, "resume")
        self.assertDenied("chat_stage", (account_id, 1, True), account_id, "changed")
        self.assertEqual(len(finish("chat_stage", account_id, 2, True)), 1)
        reset(login)
        self.assertDenied("chat_prod", (account_id, 2, True), account_id, "changed")
        set_state(login, "revoke")
        self.assertDenied("chat_prod", (account_id, 4, True), account_id, "revoked")

    def test_revoked_expired_test_record(self):
        login, account_id = create_test_record("stage", expired=True)
        self.assertTrue(revoke_test_record(account_id))
        self.assertEqual(run("qa_runner", "SELECT state FROM access.account_status(%s)", (account_id,)), [("revoked",)])
        self.assertDenied("chat_stage", (account_id, 1, True), account_id, "revoked")

    def test_null_password_flag(self):
        login, account_id = create_participant()
        last = last_event_id()
        self.assertSqlstate("22023", "chat_stage", "SELECT * FROM access.login_finish(%s, 1, NULL)", (account_id,))
        self.assertEqual(events_after(last), [])

    def test_logout(self):
        login, account_id = create_participant()
        set_state(login, "revoke")
        last = last_event_id()
        run("qa_api", "SELECT access.record_logout(%s)", (account_id,))
        run("qa_api", "SELECT access.record_logout(%s)", (uuid.uuid4(),))
        self.assertEqual(events_after(last), [("qa", None, "logout", account_id, "ok", None)])


class Admin(RegistryCase):
    def test_list(self):
        first, first_id = create_participant(new_login("aaa"), "Первый")
        second, second_id = create_participant(new_login("zzz"))
        test_login, test_id = create_test_record("stage")
        for role in ("chat_stage", "factory"):
            finish(role, first_id, 1, True)
        finish("qa_api", first_id, 1, False)
        finish("chat_stage", test_id, 1, True)
        set_state(second, "revoke")
        rows = run("registry_admin", "SELECT * FROM access.admin_list()")
        logins = [row[0] for row in rows]
        self.assertEqual(logins, sorted(logins))
        self.assertNotIn(test_login, logins)
        listed = {row[0]: row for row in rows}
        last_login = dict(
            run(
                "registry_owner",
                "SELECT app, max(at) FROM access.events WHERE account_id = %s AND event = 'login' GROUP BY app",
                (first_id,),
            )
        )
        created = run("registry_owner", "SELECT created_at FROM access.accounts WHERE id = %s", (first_id,))[0][0]
        self.assertEqual(
            listed[first], (first, "Первый", "active", created, last_login["chat"], None, last_login["factory"], None)
        )
        self.assertEqual(listed[second][1:3], (second, "revoked"))
        self.assertEqual(listed[second][4:], (None, None, None, None))

    def test_log(self):
        login, account_id = create_participant()
        finish("chat_stage", account_id, 1, True)
        run("chat_stage", "SELECT access.record_logout(%s)", (account_id,))
        rows = run("registry_admin", "SELECT * FROM access.admin_log(%s, false, 1000)", (login,))
        self.assertEqual([(row[4], row[5]) for row in rows], [("logout", login), ("login", login), ("create", login)])
        self.assertEqual([row[0] for row in rows], sorted((row[0] for row in rows), reverse=True))
        self.assertEqual(run("registry_admin", "SELECT * FROM access.admin_log('nobody', true, 1000)"), [])
        test_login, test_id = create_test_record("stage")
        finish("chat_stage", test_id, 1, True)
        self.assertEqual(run("registry_admin", "SELECT * FROM access.admin_log(%s, false, 1000)", (test_login,)), [])
        rows = run("registry_admin", "SELECT event, login FROM access.admin_log(%s, true, 1000)", (test_login,))
        self.assertEqual(rows, [("login", test_login), ("create", test_login)])
        rows = run("registry_admin", "SELECT id FROM access.admin_log(NULL, true, 1)")
        self.assertEqual(rows, [(last_event_id(),)])

    def test_paid(self):
        run("registry_admin", "SELECT access.admin_set_paid(true)")
        changed_at = "SELECT paid_changed_at FROM access.settings"
        before = run("registry_owner", changed_at)
        last = last_event_id()
        self.assertEqual(run("registry_admin", "SELECT access.admin_set_paid(false)"), [(True,)])
        self.assertEqual(run("registry_admin", "SELECT access.admin_set_paid(false)"), [(False,)])
        self.assertNotEqual(run("registry_owner", changed_at), before)
        for role in APP_ROLES:
            self.assertEqual(run(role, "SELECT access.paid_operations_allowed()"), [(False,)], role)
        rows = run("registry_admin", "SELECT event, login FROM access.admin_log(NULL, true, 1)")
        self.assertEqual(rows, [("paid_stop", None)])
        self.assertEqual(run("registry_admin", "SELECT access.admin_set_paid(true)"), [(True,)])
        self.assertEqual(run("registry_admin", "SELECT access.admin_set_paid(true)"), [(False,)])
        self.assertEqual(run("qa_runner", "SELECT access.paid_operations_allowed()"), [(True,)])
        self.assertEqual(
            events_after(last),
            [("admin", None, event, None, "ok", None) for event in ("paid_stop", "paid_allow")],
        )


class Environments(RegistryCase):
    def version(self, environment, version_no):
        return run(
            "registry_owner",
            "SELECT commit_sha, base_sha, change, release_ref, source FROM environments.versions"
            " WHERE environment = %s AND version_no = %s",
            (environment, version_no),
        )[0]

    def count(self, environment):
        return run("registry_owner", "SELECT count(*) FROM environments.versions WHERE environment = %s", (environment,))[0][0]

    def assertInvalid(self, role, *args, **kwargs):
        with self.assertRaises(psycopg.Error) as caught:
            register(role, *args, **kwargs)
        self.assertEqual(caught.exception.sqlstate, "22023")

    def test_register(self):
        url, other_url, prod_url = "https://stage.test", "https://stage2.test:8443", "https://prod.test"
        a, b, c, d = sha(), sha(), sha(), sha()
        self.assertEqual(self.count("stage"), 0)
        self.assertInvalid("factory", "stage", url, a, change="release", release_ref="rel_first")

        self.assertEqual(register("registry_admin", "stage", url, a), 1)
        self.assertEqual(self.version("stage", 1), (a, None, "register", None, "admin"))
        self.assertEqual(register("registry_admin", "stage", url, a), 2)
        self.assertEqual(self.version("stage", 2)[:2], (a, None))
        self.assertEqual(register("registry_admin", "stage", url, b), 3)
        self.assertEqual(self.version("stage", 3)[:2], (b, a))
        self.assertEqual(register("registry_admin", "stage", url, b), 4)
        self.assertEqual(self.version("stage", 4)[:2], (b, a))
        self.assertEqual(register("registry_admin", "stage", url, c, d), 5)
        self.assertEqual(self.version("stage", 5)[:2], (c, d))

        self.assertInvalid("registry_admin", "stage", url, a, a)
        self.assertInvalid("registry_admin", "prod", prod_url, a, a)
        self.assertInvalid("registry_admin", "stage", url, a, change="release")
        self.assertInvalid("registry_admin", "stage", url, a, release_ref="rel_x")
        self.assertInvalid("registry_admin", "stage", "http://stage.test", a)
        self.assertInvalid("registry_admin", "stage", url + "/path", a)
        self.assertInvalid("registry_admin", "stage", url, a.upper())
        self.assertInvalid("registry_admin", "production", url, a)

        first = request_release("rel_one")
        self.assertTrue(take_release(first))
        self.assertEqual(register("factory", "stage", url, d, change="release", release_ref="rel_one"), 6)
        self.assertEqual(self.version("stage", 6), (d, c, "release", "rel_one", "factory"))
        self.assertEqual(register("factory", "stage", url, d, change="release", release_ref="rel_one"), 6)
        self.assertEqual(self.count("stage"), 6)
        self.assertInvalid("factory", "stage", other_url, d, change="release", release_ref="rel_one")
        self.assertInvalid("factory", "stage", url, a, change="release", release_ref="rel_one")
        self.assertInvalid("factory", "stage", url, d, change="rollback", release_ref="rel_one")

        self.assertInvalid("factory", "stage", other_url, a, change="release", release_ref="rel_two")
        self.assertInvalid("factory", "prod", prod_url, a, b, change="release", release_ref="rel_two")
        self.assertInvalid("factory", "stage", url, a, b, change="release", release_ref="rel_two")
        self.assertInvalid("factory", "stage", url, a, change="register", release_ref="rel_two")
        self.assertInvalid("factory", "stage", url, a, change="release")
        self.assertInvalid("factory", "stage", url, a, change="release", release_ref="two")
        self.assertEqual(self.count("stage"), 6)

        self.assertTrue(finish_release(first))
        second = request_release("rel_two", "rollback")
        self.assertTrue(take_release(second))
        self.assertEqual(register("factory", "stage", url, c, change="rollback", release_ref="rel_two"), 7)
        self.assertEqual(self.version("stage", 7), (c, d, "rollback", "rel_two", "factory"))
        self.assertTrue(finish_release(second))
        self.assertEqual(register("registry_admin", "stage", other_url, a), 8)
        self.assertEqual(self.version("stage", 8)[:2], (a, c))
        self.assertEqual(register("factory", "stage", url, d, change="release", release_ref="rel_one"), 6)
        self.assertEqual(self.count("stage"), 8)

        self.assertEqual(self.count("prod"), 0)
        self.assertEqual(register("registry_admin", "prod", prod_url, a), 1)
        self.assertEqual(self.version("prod", 1), (a, None, "register", None, "admin"))
        current = run("qa_api", "SELECT environment, version_no, url, commit_sha, base_sha FROM environments.current() ORDER BY 1")
        self.assertEqual(current, [("prod", 1, prod_url, a, None), ("stage", 8, other_url, a, c)])


class ProdRegistration(RegistryCase):
    def test_factory_registers_prod(self):
        query = "SELECT environments.register(%s, %s, %s, NULL, %s, %s)"
        url, commit = "https://prod-factory.test", sha()
        first = register("registry_admin", PROD, url, sha(), sha())
        release = (PROD, url, commit, "release", "rel_prod")
        self.assertSqlstate("22023", "factory", query, (PROD, "https://other.test", commit, "release", "rel_prod"))
        self.assertEqual(run("factory", query, release)[0][0], first + 1)
        self.assertEqual(run("factory", query, release)[0][0], first + 1)
        self.assertSqlstate("22023", "factory", query, (PROD, url, sha(), "release", "rel_prod"))
        self.assertEqual(run("factory", query, (PROD, url, sha(), "rollback", "rel_prodback"))[0][0], first + 2)
        self.assertSqlstate("55006", "factory", query, ("stage", *self.stage(), "release", "rel_nostage"))

    def stage(self):
        url = "https://stage.test"
        register("registry_admin", "stage", url, sha())
        return url, sha()


class StageResearch(RegistryCase):
    def call(self, query, params=None):
        return run("qa_runner", query, params)[0][0]

    def queue(self):
        return run("qa_runner", "SELECT kind, object_id, state FROM environments.stage_queue()")

    def lease(self, request):
        return run("registry_owner", "SELECT state, lease_until > clock_timestamp() FROM environments.stage_requests"
                                     " WHERE request_no = %s", (request,))[0]

    def tearDown(self):
        run("registry_owner", "UPDATE environments.stage_requests SET state = 'released', lease_until = NULL"
                              " WHERE state <> 'released'")

    def test_order_with_runs(self):
        self.assertTrue(self.call("SELECT environments.take_stage('run_first', 'Участник')"))
        research = self.call("SELECT environments.request_research('tsk_one', 'Автор')")
        self.assertFalse(self.call("SELECT environments.take_research(%s)", (research,)))
        self.assertFalse(self.call("SELECT environments.take_stage('run_second', 'Участник')"))
        run("qa_runner", "SELECT environments.release_stage('run_first')")
        self.assertFalse(self.call("SELECT environments.take_stage('run_second', 'Участник')"))
        self.assertTrue(self.call("SELECT environments.take_research(%s)", (research,)))
        self.assertFalse(self.call("SELECT environments.take_research(%s)", (research,)))
        self.assertEqual(self.queue(), [("research", "tsk_one", "held"), ("run", "run_second", "waiting")])
        self.assertTrue(self.call("SELECT environments.renew_research(%s)", (research,)))
        self.assertTrue(self.call("SELECT environments.release_research(%s)", (research,)))
        self.assertFalse(self.call("SELECT environments.release_research(%s)", (research,)))
        self.assertTrue(self.call("SELECT environments.take_stage('run_second', 'Участник')"))

    def test_single_request_and_owner(self):
        first = self.call("SELECT environments.request_research('tsk_two', 'Автор')")
        self.assertSqlstate("55006", "qa_runner", "SELECT environments.request_research('tsk_two', 'Автор')")
        other = self.call("SELECT environments.request_research('tsk_three', 'Автор')")
        self.assertFalse(self.call("SELECT environments.take_research(%s)", (other,)))
        self.assertTrue(self.call("SELECT environments.take_research(%s)", (first,)))
        self.assertFalse(self.call("SELECT environments.renew_research(%s)", (other,)))
        self.assertFalse(self.call("SELECT environments.take_stage('run_waiting', 'Участник')"))
        waiting = run("registry_owner", "SELECT request_no FROM environments.stage_requests"
                                        " WHERE kind = 'run' AND object_id = 'run_waiting'")[0][0]
        self.assertFalse(self.call("SELECT environments.release_research(%s)", (waiting,)))
        self.assertEqual(self.queue()[-1], ("run", "run_waiting", "waiting"))
        self.assertEqual(self.lease(first), ("held", True))
        self.assertTrue(self.call("SELECT environments.release_research(%s)", (other,)))
        self.assertEqual(self.lease(first), ("held", True))
        self.assertTrue(self.call("SELECT environments.release_research(%s)", (first,)))
        again = self.call("SELECT environments.request_research('tsk_two', 'Автор')")
        self.assertNotEqual(again, first)
        self.assertFalse(self.call("SELECT environments.renew_research(%s)", (first,)))
        self.assertFalse(self.call("SELECT environments.take_research(%s)", (again,)))
        run("qa_runner", "SELECT environments.release_stage('run_waiting')")
        self.assertTrue(self.call("SELECT environments.take_research(%s)", (again,)))

    def test_expired_lease_not_renewed_or_taken(self):
        request = self.call("SELECT environments.request_research('tsk_four', 'Автор')")
        self.assertTrue(self.call("SELECT environments.take_research(%s)", (request,)))
        run("registry_owner", "UPDATE environments.stage_requests SET lease_until = clock_timestamp()"
                              " WHERE request_no = %s", (request,))
        self.assertFalse(self.call("SELECT environments.renew_research(%s)", (request,)))
        self.assertFalse(self.call("SELECT environments.take_research(%s)", (request,)))
        self.assertFalse(self.call("SELECT environments.take_stage('run_late', 'Участник')"))
        self.assertEqual(self.lease(request), ("held", False))

    def test_invalid_arguments(self):
        for query in ("SELECT environments.request_research(NULL, 'Автор')",
                      "SELECT environments.request_research('run_one', 'Автор')",
                      "SELECT environments.request_research('tsk_one', '')",
                      "SELECT environments.request_research('tsk_one', NULL)",
                      "SELECT environments.take_research(NULL)"):
            with self.subTest(query):
                self.assertSqlstate("22023", "qa_runner", query)
        self.assertEqual(self.queue(), [])


class StageFactory(RegistryCase):
    def tearDown(self):
        run("registry_owner", "UPDATE environments.stage_requests SET state = 'released', lease_until = NULL"
                              " WHERE state <> 'released'")

    def test_four_kinds_and_expired_browser(self):
        self.assertTrue(run("qa_runner", "SELECT environments.take_stage('run_one', 'QA')")[0][0])
        first = request_release("rel_first")
        research = run("qa_runner", "SELECT environments.request_research('tsk_research', 'QA')")[0][0]
        last = request_release("rel_last", "rollback")
        self.assertEqual(request_release("rel_first"), first)
        self.assertFalse(take_release(first))
        self.assertFalse(finish_release(research))
        self.assertFalse(take_release(research))
        run("registry_owner", "UPDATE environments.stage_requests SET lease_until = clock_timestamp() WHERE state = 'held'")
        self.assertFalse(take_release(first))
        query = "SELECT kind, state FROM environments.stage_queue()"
        self.assertEqual(run("factory", query), [
            ("run", "held"), ("release", "waiting"), ("research", "waiting"), ("rollback", "waiting"),
        ])
        run("qa_runner", "SELECT environments.release_stage('run_one')")
        self.assertFalse(take_release(last))
        self.assertTrue(take_release(first))
        self.assertEqual(request_release("rel_first"), first)
        self.assertTrue(take_release(first))
        self.assertFalse(take_release(last))
        self.assertFalse(run("qa_runner", "SELECT environments.release_research(%s)", (first,))[0][0])
        run("qa_runner", "SELECT environments.release_stage(%s)", ("rel_first",))
        self.assertEqual(run("registry_owner", "SELECT request_no, lease_until FROM environments.stage_requests"
                                              " WHERE state = 'held'"), [(first, None)])
        self.assertTrue(finish_release(first))
        self.assertFalse(take_release(last))
        self.assertTrue(run("qa_runner", "SELECT environments.take_research(%s)", (research,))[0][0])
        self.assertTrue(run("qa_runner", "SELECT environments.release_research(%s)", (research,))[0][0])
        self.assertTrue(take_release(last))
        self.assertFalse(run("qa_runner", "SELECT environments.take_stage('run_next', 'QA')")[0][0])
        self.assertEqual(run("qa_api", query), [("rollback", "held"), ("run", "waiting")])

    def test_one_grant_and_stale_request(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, other = pool.map(request_release, ["rel_repeated"] * 2)
            self.assertEqual(first, other)
            self.assertTrue(finish_release(first))
            current = request_release("rel_repeated")
            self.assertNotEqual(current, first)
            later = request_release("rel_later", "rollback")
            self.assertEqual(list(pool.map(take_release, [later, current])), [False, True])
            self.assertEqual(list(pool.map(take_release, [current] * 2)), [True, True])
        self.assertFalse(finish_release(first))
        self.assertFalse(take_release(first))
        self.assertEqual(run("factory", "SELECT request_no, state FROM environments.stage_queue()"),
                         [(current, "held"), (later, "waiting")])
        self.assertTrue(finish_release(later))
        self.assertFalse(finish_release(later))
        self.assertFalse(take_release(later))
        self.assertTrue(finish_release(current))
        self.assertFalse(take_release(current))
        self.assertEqual(run("factory", "SELECT * FROM environments.stage_queue()"), [])

    def test_registration_and_automatic_rollback(self):
        url = "https://stage.test"
        commit = sha()
        register("registry_admin", "stage", url, commit)
        publish = "SELECT environments.register('stage', %s, %s, NULL, %s, %s)"
        manual = ("SELECT environments.register('stage', %s, %s, NULL, 'register', NULL)", (url, sha()))
        self.assertSqlstate("55006", "factory", publish, (url, commit, "release", "rel_auto"))
        release = request_release("rel_auto")
        self.assertSqlstate("55006", "registry_admin", *manual)
        self.assertSqlstate("55006", "factory", publish, (url, commit, "release", "rel_auto"))
        self.assertTrue(take_release(release))
        self.assertSqlstate("55006", "registry_admin", *manual)
        self.assertSqlstate("55006", "factory", publish, (url, commit, "release", "rel_other"))
        register("registry_admin", "prod", "https://prod.test", sha(), commit)
        rollback = register("factory", "stage", url, commit, change="rollback", release_ref="rel_auto")
        before = run("registry_owner", "SELECT count(*) FROM environments.versions")
        self.assertSqlstate("22023", "factory", publish, (url, sha(), "release", "rel_auto"))
        self.assertSqlstate("22023", "factory", publish, (url, commit, "release", "rel_auto"))
        self.assertEqual(run("registry_owner", "SELECT count(*) FROM environments.versions"), before)
        self.assertFalse(run("qa_runner", "SELECT environments.take_stage('run_after_rollback', 'QA')")[0][0])
        self.assertEqual(run("factory", "SELECT request_no, kind, state FROM environments.stage_queue()")[0],
                         (release, "release", "held"))
        self.assertEqual(run("factory", "SELECT kind, state FROM environments.stage_queue()")[1:],
                         [("run", "waiting")])
        run("qa_runner", "SELECT environments.release_stage('run_after_rollback')")
        self.assertSqlstate("55006", "registry_admin", *manual)
        self.assertTrue(finish_release(release))
        self.assertEqual(register("factory", "stage", url, commit, change="rollback", release_ref="rel_auto"), rollback)
        self.assertEqual(run("registry_admin", *manual)[0][0], rollback + 1)
        self.assertSqlstate("55006", "factory", "SELECT environments.request_factory_stage('release', 'rel_auto', 'QA')")
        manual_rollback = request_release("rel_manual", "rollback")
        self.assertTrue(take_release(manual_rollback))
        self.assertSqlstate("55006", "factory", publish, (url, commit, "release", "rel_manual"))

    def test_invalid_and_conflicting_requests(self):
        query = "SELECT environments.request_factory_stage(%s, %s, %s)"
        for args in [(None, "rel_a", "QA"), ("run", "rel_a", "QA"), ("release", None, "QA"),
                     ("release", "rel_a_b", "QA"), ("release", "rel_a", ""), ("rollback", "rel_a", None),
                     ("release", "rel_a", "x" * 65)]:
            with self.subTest(args=args):
                self.assertSqlstate("22023", "factory", query, args)
        first = request_release("rel_a")
        self.assertSqlstate("22023", "factory", query, ("release", "rel_a", "Другой"))
        self.assertSqlstate("22023", "factory", query, ("rollback", "rel_a", "Участник"))
        self.assertSqlstate("22023", "factory", "SELECT environments.take_factory_stage(NULL)")
        self.assertSqlstate("22023", "factory", "SELECT environments.release_factory_stage(NULL)")
        self.assertEqual(run("factory", "SELECT request_no FROM environments.stage_queue()"), [(first,)])

    def test_other_isolation_refused(self):
        register("registry_admin", "stage", "https://stage.test", sha())
        first = request_release("rel_isolation")
        calls = [
            ("factory", "SELECT environments.request_factory_stage('release', 'rel_isolationtwo', 'QA')"),
            ("factory", f"SELECT environments.take_factory_stage({first})"),
            ("registry_admin", f"SELECT environments.register('stage', 'https://stage.test', '{sha()}', NULL, 'register', NULL)"),
        ]
        for level in ("REPEATABLE READ", "SERIALIZABLE"):
            for role, query in calls:
                with self.subTest(level=level, query=query), connect(role) as conn:
                    with self.assertRaises(psycopg.Error) as caught, conn.transaction():
                        conn.execute(f"SET TRANSACTION ISOLATION LEVEL {level}")
                        conn.execute(query)
                    self.assertEqual(caught.exception.sqlstate, "25000")
        self.assertEqual(run("factory", "SELECT request_no, state FROM environments.stage_queue()"), [(first, "waiting")])


def waits_for_lock(pid, future):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not future.done():
        rows = run("postgres", "SELECT wait_event_type, wait_event FROM pg_stat_activity WHERE pid = %s", (pid,))
        if rows == [("Lock", "advisory")]:
            return not future.done()
        time.sleep(0.05)
    return False


def race(first, second, dbname="vibe"):
    with connect(first[0], dbname=dbname, autocommit=False) as holder, connect(second[0], dbname=dbname) as waiter:
        held = holder.execute(*first[1:]).fetchone()[0]
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(lambda: waiter.execute(*second[1:]).fetchone()[0])
            blocked = waits_for_lock(waiter.info.backend_pid, future)
            holder.commit()
            future.exception(timeout=10)
    return held, blocked, future


class StageConcurrency(RegistryCase):
    def tearDown(self):
        run("registry_owner", "UPDATE environments.stage_requests SET state = 'released', lease_until = NULL"
                              " WHERE state <> 'released'")

    def race(self, first, second):
        return race(first, second)

    def queue(self):
        return run("factory", "SELECT kind, object_id, state FROM environments.stage_queue()")

    def test_research_request_blocks_run_grant(self):
        research, blocked, future = self.race(
            ("qa_runner", "SELECT environments.request_research('tsk_race', 'QA')", None),
            ("qa_runner", "SELECT environments.take_stage('run_race', 'QA')", None),
        )
        self.assertTrue(blocked)
        self.assertFalse(future.result(timeout=10))
        self.assertEqual(self.queue(), [("research", "tsk_race", "waiting"), ("run", "run_race", "waiting")])
        self.assertTrue(run("qa_runner", "SELECT environments.take_research(%s)", (research,))[0][0])

    def test_factory_request_blocks_run_grant(self):
        release, blocked, future = self.race(
            ("factory", "SELECT environments.request_factory_stage('release', 'rel_race', 'QA')", None),
            ("qa_runner", "SELECT environments.take_stage('run_race_two', 'QA')", None),
        )
        self.assertTrue(blocked)
        self.assertFalse(future.result(timeout=10))
        self.assertEqual(self.queue(), [("release", "rel_race", "waiting"), ("run", "run_race_two", "waiting")])
        self.assertTrue(take_release(release))

    def test_run_grant_blocks_factory_request(self):
        granted, blocked, future = self.race(
            ("qa_runner", "SELECT environments.take_stage('run_race_three', 'QA')", None),
            ("factory", "SELECT environments.request_factory_stage('rollback', 'rel_racethree', 'QA')", None),
        )
        self.assertTrue(granted)
        self.assertTrue(blocked)
        release = future.result(timeout=10)
        self.assertFalse(take_release(release))
        run("qa_runner", "SELECT environments.release_stage('run_race_three')")
        self.assertTrue(take_release(release))

    def test_factory_request_blocks_manual_registration(self):
        url = "https://stage.test"
        register("registry_admin", "stage", url, sha())
        _, blocked, future = self.race(
            ("factory", "SELECT environments.request_factory_stage('release', 'rel_raceadmin', 'QA')", None),
            ("registry_admin", "SELECT environments.register('stage', %s, %s, NULL, 'register', NULL)", (url, sha())),
        )
        self.assertTrue(blocked)
        with self.assertRaises(psycopg.Error) as caught:
            future.result(timeout=10)
        self.assertEqual(caught.exception.sqlstate, "55006")

    def test_manual_registration_blocks_factory_request(self):
        url = "https://stage.test"
        version, blocked, future = self.race(
            ("registry_admin", "SELECT environments.register('stage', %s, %s, NULL, 'register', NULL)", (url, sha())),
            ("factory", "SELECT environments.request_factory_stage('release', 'rel_afteradmin', 'QA')", None),
        )
        self.assertTrue(blocked)
        release = future.result(timeout=10)
        self.assertEqual(run("factory", "SELECT version_no FROM environments.current() WHERE environment = 'stage'"),
                         [(version,)])
        self.assertTrue(take_release(release))

    def test_order_under_load(self):
        blocker = request_release("rel_blocker")
        self.assertTrue(take_release(blocker))
        callers = []
        for index in range(4):
            callers.append(("factory", "SELECT environments.request_factory_stage(%s, %s, 'QA')",
                            ("release" if index % 2 else "rollback", f"rel_load{index}")))
            callers.append(("qa_runner", "SELECT environments.request_research(%s, 'QA')", (f"tsk_load{index}",)))
            callers.append(("qa_runner", "SELECT environments.take_stage(%s, 'QA')", (f"run_load{index}",)))
        start = threading.Barrier(len(callers))

        def enqueue(caller):
            role, query, params = caller
            with connect(role) as conn:
                start.wait()
                return conn.execute(query, params).fetchone()[0]

        with ThreadPoolExecutor(max_workers=len(callers)) as pool:
            results = list(pool.map(enqueue, callers))
        self.assertNotIn(True, [result for (role, query, _), result in zip(callers, results) if "take_stage" in query])
        waiting = run("registry_owner", "SELECT request_no, kind, object_id FROM environments.stage_requests"
                                        " WHERE state = 'waiting' ORDER BY request_no")
        self.assertEqual(len(waiting), len(callers))
        self.assertTrue(finish_release(blocker))

        take = {
            "release": ("factory", "SELECT environments.take_factory_stage(%s)"),
            "rollback": ("factory", "SELECT environments.take_factory_stage(%s)"),
            "research": ("qa_runner", "SELECT environments.take_research(%s)"),
        }
        release = {
            "release": ("factory", "SELECT environments.release_factory_stage(%s)"),
            "rollback": ("factory", "SELECT environments.release_factory_stage(%s)"),
            "research": ("qa_runner", "SELECT environments.release_research(%s)"),
        }
        granted = []
        guard = threading.Lock()
        holders = []

        def work(request):
            number, kind, object_id = request
            role = "qa_runner" if kind == "run" else take[kind][0]
            with connect(role) as conn:
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline:
                    if kind == "run":
                        ok = conn.execute("SELECT environments.take_stage(%s, 'QA')", (object_id,)).fetchone()[0]
                    else:
                        ok = conn.execute(take[kind][1], (number,)).fetchone()[0]
                    if ok:
                        holders.append(run("postgres", "SELECT count(*) FROM environments.stage_requests"
                                                       " WHERE state = 'held'", dbname="vibe")[0][0])
                        with guard:
                            granted.append(number)
                        if kind == "run":
                            conn.execute("SELECT environments.release_stage(%s)", (object_id,))
                        else:
                            conn.execute(release[kind][1], (number,))
                        return
                    time.sleep(0.01)
                raise AssertionError(f"обращение {number} не получило доступ")

        with ThreadPoolExecutor(max_workers=len(waiting)) as pool:
            list(pool.map(work, waiting))
        self.assertEqual(granted, [number for number, _, _ in waiting])
        self.assertEqual(holders, [1] * len(waiting))
        self.assertEqual(self.queue(), [])


class Upgrade(RegistryCase):
    DB = "vibe_upgrade"

    def tearDown(self):
        grant_logins()
        run("postgres", f"DROP DATABASE IF EXISTS {self.DB} WITH (FORCE)")

    def catalog(self, dbname):
        return {
            "functions": run(
                "postgres",
                "SELECT p.oid::regprocedure::text, pg_get_userbyid(p.proowner)::text, p.prosecdef, p.proconfig,"
                " p.proacl::text, md5(p.prosrc), pg_get_function_result(p.oid) FROM pg_proc AS p"
                " WHERE p.pronamespace IN ('access'::regnamespace, 'environments'::regnamespace) ORDER BY 1",
                dbname=dbname,
            ),
            "relations": run(
                "postgres",
                "SELECT n.nspname, c.relname, c.relkind, c.relacl::text FROM pg_class AS c"
                " JOIN pg_namespace AS n ON n.oid = c.relnamespace"
                " WHERE n.nspname IN ('access', 'environments') ORDER BY 1, 2",
                dbname=dbname,
            ),
            "constraints": run(
                "postgres",
                "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) FROM pg_constraint"
                " WHERE connamespace IN ('access'::regnamespace, 'environments'::regnamespace) ORDER BY 1, 2",
                dbname=dbname,
            ),
            "triggers": run(
                "postgres",
                "SELECT tgrelid::regclass::text, tgname, pg_get_triggerdef(oid) FROM pg_trigger"
                " WHERE NOT tgisinternal ORDER BY 1, 2",
                dbname=dbname,
            ),
            "schemas": run(
                "postgres",
                "SELECT nspname, nspacl::text FROM pg_namespace WHERE nspname IN ('access', 'environments') ORDER BY 1",
                dbname=dbname,
            ),
        }

    def data(self):
        queries = {
            "requests": "SELECT request_no, kind, object_id, initiator, requested_at, state, lease_until"
                        " FROM environments.stage_requests ORDER BY request_no",
            "versions": "SELECT * FROM environments.versions ORDER BY environment, version_no",
            "accounts": "SELECT id, login, state, access_version, environment FROM access.accounts ORDER BY login",
            "events": "SELECT * FROM access.events ORDER BY id",
            "applications": "SELECT * FROM access.applications ORDER BY role_name",
        }
        return {name: run("registry_owner", query, dbname=self.DB) for name, query in queries.items()}

    def migrations(self, dbname=DB):
        return [row[0] for row in run("registry_owner", "SELECT name FROM access.migrations ORDER BY name", dbname=dbname)]

    def dump(self):
        return docker(
            "exec", "-e", f"PGPASSWORD={PASSWORDS['postgres']}", STAND["id"], "pg_dump", "-h", "127.0.0.1",
            "-U", "postgres", f"--restrict-key={RESTRICT_KEY}", "-d", self.DB, "-n", "access", "-n", "environments",
        )

    def test_previous_database(self):
        old = docker(
            "exec", STAND["id"], "sh", "-c",
            "rm -rf /tmp/v6 && mkdir /tmp/v6 && cp /migrations/000[1-6]_*.sql /tmp/v6/"
            " && sed '/0007_stage_factory/,$d' /migrations/migrate.sql > /tmp/v6/migrate.sql"
            " && sed 's#/migrations/migrate.sql#/tmp/v6/migrate.sql#' /prepare-db.sql > /tmp/v6/prepare-db.sql"
            " && ls /tmp/v6 && grep -c 0007 /tmp/v6/migrate.sql /tmp/v6/prepare-db.sql || true",
        )
        self.assertIn("/tmp/v6/migrate.sql:0", old)
        run("postgres", f"DROP DATABASE IF EXISTS {self.DB} WITH (FORCE)")
        run("postgres", f"CREATE DATABASE {self.DB}")
        try:
            prepare(dbname=self.DB, script="/tmp/v6/prepare-db.sql")
        finally:
            grant_logins()
        self.assertEqual(self.migrations(), [
            "0001_access", "0002_environments", "0003_test_users", "0004_stage_requests",
            "0005_stage_research", "0006_factory_rename",
        ])

        url = "https://stage.test"
        login = new_login()
        run("registry_admin", "SELECT access.admin_create(%s, NULL, %s)", (login, HASH), dbname=self.DB)
        run("registry_admin", "SELECT environments.register('stage', %s, %s, NULL, 'register', NULL)",
            (url, sha()), dbname=self.DB)
        run("factory", "SELECT environments.register('stage', %s, %s, NULL, 'release', 'rel_old')",
            (url, sha()), dbname=self.DB)
        research, blocked, future = race(
            ("qa_runner", "SELECT environments.request_research('tsk_old', 'QA')", None),
            ("qa_runner", "SELECT environments.take_stage('run_old', 'QA')", None),
            dbname=self.DB,
        )
        self.assertFalse(blocked)
        self.assertTrue(future.result())
        open_requests = run("registry_owner", "SELECT request_no, kind, state FROM environments.stage_requests"
                                              " ORDER BY request_no", dbname=self.DB)
        self.assertEqual([row[1:] for row in open_requests], [("research", "waiting"), ("run", "held")])
        self.assertEqual(open_requests[0][0], research)
        before = self.data()

        try:
            prepare(dbname=self.DB)
        finally:
            grant_logins()
        self.assertEqual(
            self.migrations()[-4:],
            ["0007_stage_factory", "0008_panel_sessions", "0009_prod_rename", "0010_prod_factory"],
        )
        self.assertEqual(self.migrations(), self.migrations("vibe"))
        self.assertEqual(self.data(), before)
        self.assertEqual(self.catalog(self.DB), self.catalog("vibe"))
        dump = self.dump()
        try:
            prepare(dbname=self.DB)
        finally:
            grant_logins()
        self.assertEqual(self.dump(), dump)
        self.assertEqual(self.data(), before)

        for role in APP_ROLES:
            with connect(role, dbname=self.DB) as conn:
                for table in ("stage_requests", "versions"):
                    with self.subTest(role=role, table=table):
                        with self.assertRaises(psycopg.Error) as caught:
                            conn.execute(sql.SQL("SELECT FROM {}").format(sql.Identifier("environments", table)))
                        self.assertEqual(caught.exception.sqlstate, "42501")

        release = run("factory", "SELECT environments.request_factory_stage('release', 'rel_new', 'QA')",
                      dbname=self.DB)[0][0]
        take = "SELECT environments.take_factory_stage(%s)"
        self.assertFalse(run("factory", take, (release,), dbname=self.DB)[0][0])
        self.assertSqlstate("55006", "registry_admin", "SELECT environments.register('stage', %s, %s, NULL, 'register', NULL)",
                            (url, sha()), dbname=self.DB)
        run("qa_runner", "SELECT environments.release_stage('run_old')", dbname=self.DB)
        self.assertFalse(run("factory", take, (release,), dbname=self.DB)[0][0])
        self.assertTrue(run("qa_runner", "SELECT environments.take_research(%s)", (research,), dbname=self.DB)[0][0])
        self.assertTrue(run("qa_runner", "SELECT environments.release_research(%s)", (research,), dbname=self.DB)[0][0])
        self.assertTrue(run("factory", take, (release,), dbname=self.DB)[0][0])
        self.assertEqual(
            run("factory", "SELECT environments.register('stage', %s, %s, NULL, 'release', 'rel_new')",
                (url, sha()), dbname=self.DB)[0][0],
            3,
        )

    def restore_role(self):
        if run("postgres", "SELECT FROM pg_roles WHERE rolname = 'chat_demo_a'"):
            run("postgres", "ALTER ROLE chat_demo_a RENAME TO chat_prod")

    def write_previous(self, folder):
        migrations = ROOT / "access" / "migrations"
        for path in migrations.glob("*.sql"):
            text = path.read_text(encoding="utf-8")
            if path.name.startswith(("0001", "0002", "0003")):
                text = text.replace("'prod'", "'demo-a'").replace("chat_prod", "chat_demo_a")
            if path.name.startswith("0002"):
                for line, extra in (
                    ("    OR source = 'factory' AND environment = 'stage' AND change IN ('release', 'rollback')"
                     " AND release_ref IS NOT NULL\n  )",
                     ",\n  CHECK (environment <> 'demo-a' OR base_sha IS NOT NULL)"),
                    ("      p_change IS DISTINCT FROM 'register' OR p_release_ref IS NOT NULL",
                     "\n      OR p_environment = 'demo-a' AND p_base_sha IS NULL"),
                ):
                    self.assertEqual(text.count(line), 1)
                    text = text.replace(line, line + extra)
            if path.name == "migrate.sql":
                text = text[:text.index("SELECT NOT EXISTS (SELECT FROM access.migrations WHERE name = '0009_prod_rename')")]
            (folder / path.name).write_text(text, encoding="utf-8")
        script = (ROOT / "infra" / "local" / "prepare-db.sql").read_text(encoding="utf-8")
        (folder / "prepare-db.sql").write_text(
            script.replace("chat_prod", "chat_demo_a").replace("'prod'", "'demo-a'").replace("/migrations/", "/tmp/v8/"),
            encoding="utf-8",
        )

    def test_prod_rename(self):
        with tempfile.TemporaryDirectory() as folder:
            self.write_previous(Path(folder))
            docker("cp", folder, f"{STAND['id']}:/tmp/v8")
        docker("exec", STAND["id"], "chmod", "-R", "a+rX", "/tmp/v8")
        run("postgres", f"DROP DATABASE IF EXISTS {self.DB} WITH (FORCE)")
        run("postgres", f"CREATE DATABASE {self.DB}")
        self.addCleanup(self.restore_role)
        run("postgres", "ALTER ROLE chat_prod RENAME TO chat_demo_a")
        try:
            prepare(dbname=self.DB, script="/tmp/v8/prepare-db.sql")
        finally:
            grant_logins()

        login, commit, base = new_login(), sha(), sha()
        [(account_id,)] = run("registry_admin", "SELECT access.admin_create(%s, NULL, %s)", (login, HASH), dbname=self.DB)
        run("qa_runner", "SELECT access.create_test_user('demo-a', 0, %s)", (HASH,), dbname=self.DB)
        register_query = "SELECT environments.register(%s, %s, %s, %s, 'register', NULL)"
        self.assertSqlstate("22023", "registry_admin", register_query,
                            ("demo-a", "https://demo-a.test", commit, None), dbname=self.DB)
        run("registry_admin", register_query, ("demo-a", "https://demo-a.test", commit, base), dbname=self.DB)
        with connect("chat_demo_a", PASSWORDS["chat_prod"], dbname=self.DB) as conn:
            conn.execute("SELECT access.login_finish(%s, 1, true)", (account_id,))
            conn.execute("CREATE TABLE kept AS SELECT 1 AS id")
        before = self.data()
        self.assertIn("demo-a", str(before))

        try:
            prepare(dbname=self.DB)
        finally:
            grant_logins()
        expected = {
            name: [tuple({"demo-a": "prod", "chat_demo_a": "chat_prod"}.get(value, value) for value in row) for row in rows]
            for name, rows in before.items()
        }
        self.assertEqual(self.data(), expected)
        self.assertEqual(self.migrations(), self.migrations("vibe"))
        self.assertEqual(self.catalog(self.DB), self.catalog("vibe"))
        self.assertEqual(run("chat_prod", "SELECT id FROM kept", dbname=self.DB), [(1,)])
        self.assertEqual(run("postgres", "SELECT nspname FROM pg_namespace WHERE nspname LIKE 'chat_%' ORDER BY 1",
                             dbname=self.DB), [("chat_prod",), ("chat_stage",)])
        [participant] = run("registry_admin", "SELECT last_login_chat_prod IS NOT NULL FROM access.admin_list()",
                            dbname=self.DB)
        self.assertEqual(participant, (True,))
        self.assertEqual(
            run("registry_admin", register_query, ("prod", "https://prod.test", base, None), dbname=self.DB), [(2,)],
        )


class Journal(RegistryCase):
    def test_no_secrets(self):
        login, account_id = create_participant()
        ghost = new_login("ghost")
        for role in APP_OF:
            run(role, "SELECT * FROM access.login_lookup(%s)", (ghost,))
            finish(role, None, None, False)
            finish(role, account_id, 1, False)
        finish("chat_stage", account_id, 1, True)
        run("chat_stage", "SELECT access.record_logout(%s)", (account_id,))
        reset(login)
        finish("factory", account_id, 1, True)
        set_state(login, "suspend")
        finish("factory", account_id, 2, True)
        set_state(login, "resume")
        set_state(login, "revoke")
        finish("qa_api", account_id, 3, True)
        test_login, test_id = create_test_record("stage", expired=True)
        finish("chat_stage", test_id, 1, True)
        self.assertTrue(revoke_test_record(test_id))
        run("registry_admin", "SELECT access.admin_set_paid(false)")
        run("registry_admin", "SELECT access.admin_set_paid(true)")

        columns = run(
            "registry_owner",
            "SELECT column_name, data_type FROM information_schema.columns"
            " WHERE table_schema = 'access' AND table_name = 'events' ORDER BY ordinal_position",
        )
        self.assertEqual(
            columns,
            [
                ("id", "bigint"),
                ("at", "timestamp with time zone"),
                ("app", "text"),
                ("environment", "text"),
                ("event", "text"),
                ("account_id", "uuid"),
                ("result", "text"),
                ("reason", "text"),
            ],
        )
        rows = run("registry_owner", "SELECT app, environment, event, account_id, result, reason FROM access.events")
        self.assertEqual(
            {row[2] for row in rows},
            {
                "login", "login_denied", "logout", "create", "reset",
                "suspend", "resume", "revoke", "paid_stop", "paid_allow",
            },
        )
        self.assertEqual(
            {row[5] for row in rows} - {None},
            {"unknown_login", "wrong_password", "suspended", "revoked", "expired", "changed"},
        )
        forbidden = (
            USED_LOGINS
            | {example["password"] for example in EXAMPLES["verify"]}
            | {example["hash"] for example in EXAMPLES["verify"] + EXAMPLES["rejected_hashes"] if example["hash"]}
            | set(PASSWORDS.values())
        )
        for row in rows:
            app, environment, event, event_account, result, reason = row
            self.assertIn(app, {"chat", "factory", "qa", "qa_runner", "admin"})
            self.assertIn(environment, {None, "stage", "prod"})
            self.assertIn(result, {"ok", "denied"})
            if reason == "unknown_login":
                self.assertIsNone(event_account)
            text = " ".join(str(value) for value in row)
            for value in forbidden:
                self.assertNotIn(value, text)


if __name__ == "__main__":
    unittest.main()
