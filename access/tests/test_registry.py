import json
import secrets
import subprocess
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
APP_ROLES = ("chat_stage", "chat_demo_a", "factory", "qa_api", "qa_runner", "registry_admin")
PASSWORDS = {role: secrets.token_hex(16) for role in ("postgres", "registry_owner", *APP_ROLES)}
RESTRICT_KEY = secrets.token_hex(16)
APP_OF = {
    "chat_stage": ("chat", "stage"),
    "chat_demo_a": ("chat", "demo-a"),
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


def connect(role, password=None):
    return psycopg.connect(
        host="127.0.0.1",
        port=STAND["port"],
        dbname="vibe",
        user=role,
        password=PASSWORDS[role] if password is None else password,
        autocommit=True,
        connect_timeout=5,
    )


def run(role, query, params=None):
    with connect(role) as conn:
        cursor = conn.execute(query, params)
        return cursor.fetchall() if cursor.description else None


def prepare(admin_password=None):
    env = {
        "PGPASSWORD": PASSWORDS["postgres"],
        "CHAT_STAGE_PASSWORD": PASSWORDS["chat_stage"],
        "CHAT_DEMO_A_PASSWORD": PASSWORDS["chat_demo_a"],
        "REGISTRY_ADMIN_PASSWORD": admin_password or PASSWORDS["registry_admin"],
    }
    options = [item for name, value in env.items() for item in ("-e", f"{name}={value}")]
    docker(
        "exec", *options, STAND["id"],
        "psql", "-X", "-q", "-h", "127.0.0.1", "-U", "postgres", "-d", "vibe", "-f", "/prepare-db.sql",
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


class RegistryCase(unittest.TestCase):
    def assertSqlstate(self, sqlstate, role, query, params=None):
        with self.assertRaises(psycopg.Error) as caught:
            run(role, query, params)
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
            prepare()
            login, account_id = create_participant()
            self.assertEqual(len(finish("chat_stage", account_id, 1, True)), 1)
            register("registry_admin", "demo-a", "https://demo-a.test", sha(), sha())
            before = self.snapshot()
            prepare()
            after = self.snapshot()
            logins = dict(run("postgres", "SELECT rolname, rolcanlogin FROM pg_roles"))
        finally:
            grant_logins()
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
                "chat_demo_a": True,
                "factory": False,
                "qa_api": False,
                "qa_runner": False,
            },
        )

    def test_applications(self):
        self.assertEqual(
            run("registry_owner", "SELECT role_name, app, environment FROM access.applications ORDER BY role_name"),
            [
                ("chat_demo_a", "chat", "demo-a"),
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
            for role in ("chat_stage", "chat_demo_a", "registry_admin"):
                connect(role).close()
            prepare(admin_password=new_password)
            connect("registry_admin", new_password).close()
            with self.assertRaises(psycopg.OperationalError):
                connect("registry_admin").close()
        finally:
            prepare()
            grant_logins()
        connect("registry_admin").close()


CHAT = {"chat_stage", "chat_demo_a"}
READERS = CHAT | {"factory", "qa_api"}
ADMIN = {"registry_admin"}
INTERNAL = {
    "access.caller(text[])",
    "access.visible(access.accounts,access.applications)",
    "access.state_of(access.accounts)",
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
        "environments.stage_queue()": ("SELECT * FROM environments.stage_queue()", None, {"qa_api", "qa_runner"}),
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
            "SELECT environments.register('demo-a', 'https://demo-a.test', %s, %s, 'register', NULL)",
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
        login, account_id = create_test_record("demo-a")
        for role in ("chat_stage", "factory", "qa_api"):
            with self.subTest(role):
                self.assertEqual(run(role, "SELECT * FROM access.login_lookup(%s)", (login,)), [])
                self.assertEqual(run(role, "SELECT * FROM access.account_status(%s)", (account_id,)), [])
                self.assertDenied(role, (account_id, 1, True), None, "unknown_login")
                last = last_event_id()
                run(role, "SELECT access.record_logout(%s)", (account_id,))
                self.assertEqual(events_after(last), [])
        self.assertEqual(run("chat_demo_a", "SELECT * FROM access.login_lookup(%s)", (login,)), [(account_id, HASH, 1)])
        for role in ("chat_demo_a", "qa_runner"):
            rows = run(role, "SELECT account_id, state, is_test, environment, messages_allowed FROM access.account_status(%s)", (account_id,))
            self.assertEqual(rows, [(account_id, "active", True, "demo-a", 0)], role)
        last = last_event_id()
        self.assertEqual(len(finish("chat_demo_a", account_id, 1, True)), 1)
        run("chat_demo_a", "SELECT access.record_logout(%s)", (account_id,))
        self.assertEqual(
            events_after(last),
            [
                ("chat", "demo-a", "login", account_id, "ok", None),
                ("chat", "demo-a", "logout", account_id, "ok", None),
            ],
        )

    def test_invisible_record_not_locked(self):
        login, account_id = create_test_record("demo-a")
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
        invalid = [(None, 0, HASH), ("prod", 0, HASH), ("stage", None, HASH), ("stage", -1, HASH),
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
            return create_test_record("demo-a")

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
            ("qa_runner", "demo-a", "create", record_id, "ok", None) for _, record_id in records
        ] + [("qa_runner", "demo-a", "revoke", account_id, "ok", None)])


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
        self.assertDenied("chat_demo_a", (account_id, 2, True), account_id, "changed")
        set_state(login, "revoke")
        self.assertDenied("chat_demo_a", (account_id, 4, True), account_id, "revoked")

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
        url, other_url, demo_url = "https://stage.test", "https://stage2.test:8443", "https://demo-a.test"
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
        self.assertInvalid("registry_admin", "demo-a", demo_url, a)
        self.assertInvalid("registry_admin", "demo-a", demo_url, a, a)
        self.assertInvalid("registry_admin", "stage", url, a, change="release")
        self.assertInvalid("registry_admin", "stage", url, a, release_ref="rel_x")
        self.assertInvalid("registry_admin", "stage", "http://stage.test", a)
        self.assertInvalid("registry_admin", "stage", url + "/path", a)
        self.assertInvalid("registry_admin", "stage", url, a.upper())
        self.assertInvalid("registry_admin", "prod", url, a)

        self.assertEqual(register("factory", "stage", url, d, change="release", release_ref="rel_one"), 6)
        self.assertEqual(self.version("stage", 6), (d, c, "release", "rel_one", "factory"))
        self.assertEqual(register("factory", "stage", url, d, change="release", release_ref="rel_one"), 6)
        self.assertEqual(self.count("stage"), 6)
        self.assertInvalid("factory", "stage", other_url, d, change="release", release_ref="rel_one")
        self.assertInvalid("factory", "stage", url, a, change="release", release_ref="rel_one")
        self.assertInvalid("factory", "stage", url, d, change="rollback", release_ref="rel_one")

        self.assertInvalid("factory", "stage", other_url, a, change="release", release_ref="rel_two")
        self.assertInvalid("factory", "demo-a", demo_url, a, b, change="release", release_ref="rel_two")
        self.assertInvalid("factory", "stage", url, a, b, change="release", release_ref="rel_two")
        self.assertInvalid("factory", "stage", url, a, change="register", release_ref="rel_two")
        self.assertInvalid("factory", "stage", url, a, change="release")
        self.assertInvalid("factory", "stage", url, a, change="release", release_ref="two")
        self.assertEqual(self.count("stage"), 6)

        self.assertEqual(register("factory", "stage", url, c, change="rollback", release_ref="rel_two"), 7)
        self.assertEqual(self.version("stage", 7), (c, d, "rollback", "rel_two", "factory"))
        self.assertEqual(register("registry_admin", "stage", other_url, a), 8)
        self.assertEqual(self.version("stage", 8)[:2], (a, c))
        self.assertEqual(register("factory", "stage", url, d, change="release", release_ref="rel_one"), 6)
        self.assertEqual(self.count("stage"), 8)

        demo_version = register("registry_admin", "demo-a", demo_url, a, b)
        self.assertEqual(self.version("demo-a", demo_version), (a, b, "register", None, "admin"))
        current = run("qa_api", "SELECT environment, version_no, url, commit_sha, base_sha FROM environments.current() ORDER BY 1")
        self.assertEqual(current, [("demo-a", demo_version, demo_url, a, b), ("stage", 8, other_url, a, c)])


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
            self.assertIn(environment, {None, "stage", "demo-a"})
            self.assertIn(result, {"ok", "denied"})
            if reason == "unknown_login":
                self.assertIsNone(event_account)
            text = " ".join(str(value) for value in row)
            for value in forbidden:
                self.assertNotIn(value, text)


if __name__ == "__main__":
    unittest.main()
