import hashlib
import json
import os
import secrets
import shutil
import subprocess
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import psycopg

from access.tests import test_registry as db
from apps.qa.runner import attempt, catalog, checks, registry, sandbox

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parents[3]
CHAT_SHA = secrets.token_hex(20)
LABEL = "codex.qa-2-7"
HISTORICAL = "2c04549"
GIT_ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_NAME": "QA", "GIT_AUTHOR_EMAIL": "qa@example.invalid",
    "GIT_COMMITTER_NAME": "QA", "GIT_COMMITTER_EMAIL": "qa@example.invalid",
}
docker = sandbox.docker


def tagged(*args, **kwargs):
    if args[0] == "create":
        args = (*args[:1], "--label", LABEL, *args[1:])
    if args[:2] in (("network", "create"), ("volume", "create")):
        args = (*args[:2], "--label", LABEL, *args[2:])
    return docker(*args, **kwargs)


def port(container, number):
    value = int(docker("port", container, f"{number}/tcp").split(":")[-1])
    assert value != 5432
    return value


def waker(addresses):
    return lambda opener, url, tick: checks.wake(
        opener, addresses[f"{url}/api/version"].removesuffix("/api/version"), tick)


class Asleep:
    def __init__(self, opener, seconds):
        self.opener = opener
        self.ready_at = time.monotonic() + seconds

    def open(self, url, timeout):
        left = self.ready_at - time.monotonic()
        if left > 0:
            time.sleep(min(timeout, left))
            raise TimeoutError("timed out")
        return self.opener.open(url, timeout=timeout)


class DockerCase(unittest.TestCase):
    login_delay = 0
    broken_heading = False
    broken_session = False
    server_script = "environments.mjs"
    @classmethod
    def setUpClass(cls):
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory(dir=TESTS)))
        suffix = secrets.token_hex(6)
        cls.network = f"codex-qa-2-7-{suffix}"
        cls.label = f"{LABEL}.runner.{suffix}"
        cls.enterClassContext(patch.multiple(
            sandbox, docker=tagged, EGRESS_NETWORK=cls.network, LABEL=cls.label,
            ROOT_CA=cls.root / "cert.pem", IMAGE_REPOSITORY=cls.network,
        ))
        cls.enterClassContext(patch.object(catalog, "HERE", cls.root))
        cls.enterClassContext(patch.object(attempt, "ATTEMPTS", cls.root / "attempts"))
        cls.build_image()
        tagged("network", "create", cls.network)
        cls.addClassCleanup(docker, "network", "rm", cls.network)
        cls.init_database()
        cls.start_servers()
        cls.addClassCleanup(attempt.recover, cls.conn)

    @classmethod
    def build_image(cls):
        repo = Path(os.environ.get("VIBE_CHAT_E2E_DIR", ROOT.parent / "vibe-chat-e2e"))
        (cls.root / "images").mkdir()
        working = cls.root / "working"
        names = subprocess.check_output(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=repo,
        ).decode().split("\0")
        for name in filter(None, names):
            if (repo / name).is_file():
                (working / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(repo / name, working / name)
        commands = (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "Рабочая копия"])
        for command in commands:
            subprocess.run(["git", *command], cwd=working, env=GIT_ENV, check=True)
        cls.sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=working, text=True).strip()
        cls.image = cls.build(working, cls.sha)
        cls.old_sha = subprocess.check_output(["git", "rev-parse", f"{HISTORICAL}^{{commit}}"], cwd=repo, text=True).strip()
        subprocess.run(["git", "fetch", "-q", str(repo.resolve()), cls.old_sha], cwd=working, env=GIT_ENV, check=True)
        cls.enterClassContext(patch.dict(os.environ, VIBE_CHAT_E2E_DIR=str(working.resolve())))
        archive = cls.root / "historical.tar"
        subprocess.run(["git", "archive", "-o", archive, cls.old_sha], cwd=repo, check=True)
        historical = cls.root / "historical"
        with tarfile.open(archive) as tar:
            tar.extractall(historical, filter="data")
        cls.old_image = cls.build(historical, cls.old_sha)

    @classmethod
    def build(cls, source, sha):
        base = "vibe-chat-e2e:b51462dc932afd69cdea45f36126672e963abea4"
        docker("image", "inspect", "--format", "{{.Id}}", base)
        research = sorted(path for path in catalog.RESEARCH_FILES if (source / path).is_file())
        recipe = f"""FROM {base}
COPY entrypoint.sh playwright.config.ts playwright.users.config.ts ./
COPY tests ./tests
{f"COPY {' '.join(research)} ./research/" if research else ""}
ENV TEST_SHA={sha}
"""
        name = f"{cls.network}:{sha}"
        subprocess.run([
            "docker", "build", "--iidfile", cls.root / "image.id", "--network=none", "--pull=false", "--quiet", "-t", name, "-f", "-", source,
        ], input=recipe, text=True, check=True, stdout=subprocess.DEVNULL)
        cls.addClassCleanup(docker, "image", "rm", name)
        iid = (cls.root / "image.id").read_text().strip()
        image = docker("image", "inspect", "--format", "{{.Id}}", iid)
        lines = [image]
        for path in [scenario.path for scenario in catalog.SCENARIOS.values()] + research:
            if (source / path).is_file():
                lines.append(hashlib.sha256((source / path).read_bytes()).hexdigest() + "  " + path)
        (cls.root / "images" / sha).write_text("\n".join(lines))
        return image

    @classmethod
    def start(cls, *args):
        container = docker("run", "-d", "--rm", "--pull", "never", "--label", LABEL, "--network", cls.network, *args)
        cls.addClassCleanup(db.remove_container, container)
        return container

    @classmethod
    def init_database(cls):
        pg = cls.start(
            "--network-alias", "postgres", "-p", "127.0.0.1::5432", "--tmpfs", "/var/lib/postgresql/data",
            "-e", "POSTGRES_DB=vibe", "-e", f"POSTGRES_PASSWORD={db.PASSWORDS['postgres']}",
            "-v", f"{ROOT}/infra/local/prepare-db.sql:/prepare-db.sql:ro",
            "-v", f"{ROOT}/infra/local/prepare-qa.sql:/prepare-qa.sql:ro",
            "-v", f"{ROOT}/access/migrations:/migrations:ro",
            "-v", f"{ROOT}/apps/qa/api/migrations:/qa:ro", "postgres:17-alpine",
        )
        cls.pg = pg
        cls.enterClassContext(patch.dict(db.STAND, id=pg, port=port(pg, 5432)))
        deadline = time.monotonic() + 30
        while True:
            try:
                db.connect("postgres").close()
                break
            except psycopg.OperationalError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.2)
        db.prepare()
        cls.disabled = db.run("postgres", "SELECT rolcanlogin FROM pg_roles WHERE rolname = 'qa_runner'")[0][0]
        options = [part for role in ("chat_stage", "chat_prod", "registry_admin", "qa_runner")
                   for part in ("-e", f"{role.upper()}_PASSWORD={db.PASSWORDS[role]}")]
        db.docker("exec", *options, pg, "psql", "-X", "-q", "-U", "postgres", "-d", "vibe",
                  "-f", "/prepare-db.sql", "-f", "/prepare-qa.sql")
        cls.conn = cls.enterClassContext(db.connect("qa_runner"))
        stage, prod = (f"https://{sandbox.ENVIRONMENTS[key].host}" for key in ("stage", "prod"))
        db.register("registry_admin", "stage", stage, CHAT_SHA)
        db.register("registry_admin", "prod", prod, CHAT_SHA, db.sha())

    @classmethod
    def start_servers(cls):
        key = cls.root / "key.pem"
        stage, prod = (sandbox.ENVIRONMENTS[name].host for name in ("stage", "prod"))
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=stage.test",
            "-addext", f"subjectAltName=DNS:{stage},DNS:{prod},IP:127.0.0.1",
            "-keyout", key, "-out", sandbox.ROOT_CA,
        ], check=True, capture_output=True)
        cls.server = cls.start(
            "--network-alias", stage, "--network-alias", prod, "-e", f"STAGE_HOST={stage}", "-e", f"PROD_HOST={prod}",
            "-p", "127.0.0.1::8443", "-p", "127.0.0.1::8444",
            "-v", f"{key}:/key.pem:ro", "-v", f"{sandbox.ROOT_CA}:/cert.pem:ro",
            "-v", f"{TESTS}/{cls.server_script}:/server.mjs:ro",
            "-e", f"CHAT_SHA={CHAT_SHA}", "-e", f"LOGIN_DELAY={cls.login_delay}",
            "-e", f"BROKEN_HEADING={int(cls.broken_heading)}", "-e", f"BROKEN_SESSION={int(cls.broken_session)}",
            "node:24-alpine", "node", "/server.mjs",
        )
        addresses = {f"https://{env.host}/api/version": f"https://127.0.0.1:{port(cls.server, env.port)}/api/version"
                     for env in sandbox.ENVIRONMENTS.values()}

        cls.addresses = addresses

        def read(opener, url, phase):
            return checks.read_version(opener, addresses[url], phase)

        cls.enterClassContext(patch.multiple(attempt, read_version=read, wake=waker(addresses)))
        for url in addresses:
            deadline = time.monotonic() + 5
            while (record := read(checks.make_opener(sandbox.ROOT_CA), url, "before")).get("commit") != CHAT_SHA:
                if time.monotonic() > deadline:
                    raise RuntimeError(record)
                time.sleep(0.1)

    def run_one(self, scenario="smoke", count=0, environment="stage", test_sha=None):
        target, _ = registry.current(self.conn, environment)
        result, path = attempt.run_attempt(
            self.conn, target=target, scenario_id=scenario, user_count=count, test_sha=test_sha or self.sha,
        )
        self.assertEqual(json.loads((path / "attempt.json").read_bytes()), result)
        self.assertEqual(result["cleanup_errors"], [])
        self.assert_clean()
        return result, path

    def probe(self, ident, env, code, *args):
        sandbox.start_proxy(ident, self.image, env)
        created = sandbox.test_args(ident, self.image, env, catalog.SCENARIOS["smoke"])
        name = tagged(*created[:created.index(self.image)], "--entrypoint", "node", self.image,
                      "--input-type=module", "-e", code, "probe", *args)
        output = docker("start", "-a", name)
        self.assertEqual(docker("inspect", "-f", "{{.State.ExitCode}}", name), "0")
        return output

    def check_network(self):
        def address(container):
            return docker("inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", container)

        for key, env in sandbox.ENVIRONMENTS.items():
            with self.subTest(environment=key):
                ident = secrets.token_hex(8)
                other = sandbox.ENVIRONMENTS["prod" if key == "stage" else "stage"]
                try:
                    self.assertEqual(self.probe(
                        ident, env, (TESTS / "network.mjs").read_text(), other.host,
                        f"{address(self.server)}:{other.port}", f"{address(self.pg)}:5432",
                    ), "ok")
                finally:
                    self.assertEqual(sandbox.cleanup(ident), [])
                self.assert_clean()

    def assert_clean(self):
        for command in (("ps", "-a"), ("volume", "ls"), ("network", "ls")):
            self.assertEqual(docker(*command, "-q", "--filter", f"label={self.label}"), "")
        self.assertEqual(db.run("postgres", "SELECT count(*) FROM access.accounts WHERE state = 'active'"), [(0,)])


class Containers(DockerCase):
    def test_catalog_and_permissions(self):
        self.assertFalse(self.disabled)
        for query in ("SELECT login FROM access.accounts", "SELECT * FROM access.login_lookup('a')",
                      "DELETE FROM qa.sessions", "DELETE FROM qa.accepted_actions", "DELETE FROM qa.profiles"):
            with self.subTest(query), self.assertRaises(psycopg.errors.InsufficientPrivilege):
                self.conn.execute(query)
        listed = {sha: [item["scenario_id"] for item in json.loads((self.root / name / "specs/scenarios.json").read_text())["scenarios"]]
                  for sha, name in ((self.sha, "working"), (self.old_sha, "historical"))}
        for sha, keys in ((self.sha, set(catalog.SCENARIOS)), (self.sha, set(catalog.SCENARIOS)),
                          (self.old_sha, set(catalog.BASE)), (self.sha, set(catalog.SCENARIOS))):
            files = sandbox.find_image(sha)[1]
            catalog.publish_catalog(self.conn, sha, files)
            recorded = self.conn.execute("SELECT catalog_sha, scenario_ids FROM qa.catalog").fetchall()
            self.assertEqual(recorded, [(sha, listed[sha])])
            saved = self.conn.execute("""
                SELECT scenario_id, title, test_sha, path, file_sha256, checks, criteria FROM qa.saved_scenarios
            """).fetchall()
            self.assertEqual({row[0] for row in saved}, keys)
            for key, title, test_sha, path, digest, checks_, criteria in saved:
                scenario = catalog.SCENARIOS[key]
                self.assertEqual((title, test_sha, path, digest), (scenario.title, sha, scenario.path, files[scenario.path]))
                self.assertEqual([(c["scenario_id"], c["selection"], c["has_test"]) for c in checks_],
                                 [("smoke", "required", True)] + ([] if key == "smoke" else [(key, "required", True)]))
                self.assertEqual(criteria[0]["expected"], scenario.expected)

    def test_new_scenario_on_historical_image(self):
        for key in set(catalog.SCENARIOS) - set(catalog.BASE):
            with self.subTest(key), patch.object(sandbox, "start_proxy") as start:
                result, _ = self.run_one(key, catalog.SCENARIOS[key].users[0], test_sha=self.old_sha)
                start.assert_not_called()
                self.assertEqual(result["result"], "blocked")
                self.assertIn("в образе тестов нет файла выбранного сценария", [r["reason"] for r in result["reasons"]])
                self.assertNotIn("file_sha256", result)

    def test_version_mismatch_and_unavailable(self):
        for observation, expected in (({"commit": db.sha(), "instance": "changed"}, "stale"),
                                      ({"error": "нет ответа"}, "blocked")):
            def read(opener, url, phase):
                return {"time": checks.now(), "phase": phase, **observation}

            with self.subTest(expected), patch.object(attempt, "read_version", read), \
                    patch.object(attempt, "RECOVERY_LIMIT", 0), patch.object(sandbox, "start_proxy") as start:
                result, _ = self.run_one()
                start.assert_not_called()
                self.assertEqual(result["result"], expected)
                self.assertEqual([v["phase"] for v in result["versions"]], ["before", "after"])
                actual = self.conn.execute("""
                    SELECT commit_sha, instance, checked_at = %s::timestamptz
                    FROM qa.measurements WHERE environment = 'stage'
                """, (result["versions"][-1]["time"],)).fetchone()
                self.assertEqual(actual, (observation.get("commit"), observation.get("instance"), True))

    def test_smoke(self):
        result, path = self.run_one()
        self.assertEqual(result["result"], "passed", result["reasons"])
        self.assertTrue(result["chromium"])
        self.assertTrue((path / "results" / "report.json").exists())
        self.assertEqual(self.conn.execute("""
            SELECT version_no, commit_sha, instance FROM qa.measurements WHERE environment = 'stage'
        """).fetchone(), (1, CHAT_SHA, "stage"))
        self.assertTrue(list(path.glob("results/artifacts/*/video.webm")))

    def test_full_recordings_volume(self):
        def small(*args, **kwargs):
            return tagged(*(arg.replace(f"size={checks.ARTIFACTS_MB}m", "size=4k") for arg in args), **kwargs)

        with patch.object(sandbox, "docker", small):
            result, path = self.run_one("login", 1)
        self.assertTrue(json.loads((path / "results" / "report.json").read_bytes())["suites"])
        self.assertEqual(result["playwright"], "1.64.1")

    def test_users(self):
        for count in (1, 2):
            with self.subTest(count):
                seen = []
                start = sandbox.run_test

                def inspect(name, output, watch, users):
                    saved = json.loads((output.parent / "users.json").read_bytes())
                    self.assertEqual(len(saved["accounts"]), count)
                    self.assertIsNone(saved["revoked_at"])
                    rows = db.run("qa_runner", """
                        SELECT account_id::text FROM qa.attempt_users WHERE attempt_id = %s AND revoked_at IS NULL
                    """, (output.parent.name,))
                    self.assertEqual({r[0] for r in rows}, {a["account_id"] for a in saved["accounts"]})
                    for user, account in zip(users, saved["accounts"]):
                        login, state, quota = db.run("postgres", """
                            SELECT login, state, messages_allowed FROM access.accounts WHERE id = %s
                        """, (account["account_id"],))[0]
                        self.assertTrue(user["login"] == login)
                        self.assertEqual((state, quota), ("active", 0))
                    seen.extend(value.encode() for user in users for value in user.values())
                    self.assertFalse(any(value in docker("inspect", name).encode() for value in seen))

                    def observe(phase):
                        watch(phase)
                        if not sockets:
                            try:
                                sockets.append(docker("exec", name, "sh", "-c",
                                                     "test -S /tmp/qa-login-*/sessions && stat -f -c %T /tmp"))
                            except checks.Blocked:
                                pass

                    return start(name, output, observe, users)

                sockets = []
                with patch.object(sandbox, "run_test", inspect):
                    result, path = self.run_one("login", count, "prod")
                self.assertEqual(result["result"], "passed", result["reasons"])
                self.assertEqual(sockets, ["tmpfs"])
                self.assertEqual(sorted(p.name for p in path.glob("results/artifacts/*/*")),
                                 ["trace.zip", *["video-1.webm"] * (count - 1), "video.webm"])
                self.assertTrue(seen)
                self.assertTrue(json.loads((path / "users.json").read_bytes())["revoked_at"])
                files = [p.read_bytes() for p in path.rglob("*") if p.is_file()]
                self.assertFalse(any(value in data for data in files for value in seen))

    def test_network(self):
        self.check_network()

    def test_connection_role(self):
        with patch.object(psycopg.ConnectionInfo, "user", "qa_runner.abcdefghijklmnopqrst"):
            registry.check_role(self.conn)
        with db.connect("postgres") as conn:
            conn.execute("GRANT qa_runner TO registry_admin")
        try:
            for role, statement in (("registry_admin", "SELECT 1"), ("registry_admin", "SET ROLE qa_runner"),
                                    ("postgres", "SET ROLE qa_runner")):
                with self.subTest(role, statement=statement), db.connect(role) as conn, \
                        patch.object(psycopg.ConnectionInfo, "user", "qa_runner"):
                    conn.execute(statement)
                    with self.assertRaisesRegex(checks.Blocked, "нужно подключение qa_runner"):
                        registry.check_role(conn)
        finally:
            db.run("postgres", "REVOKE qa_runner FROM registry_admin")
        with db.connect("qa_runner", autocommit=False) as conn, self.assertRaises(checks.Blocked):
            registry.check_role(conn)
        conn = db.connect("qa_runner")
        conn.close()
        with self.assertRaisesRegex(checks.Blocked, "не удалось проверить роль"):
            registry.check_role(conn)

    def test_evidence_readable_by_group(self):
        def owned(entry):
            entry.uid, entry.gid = 2001, 3001
            return entry

        with patch.object(attempt, "DIRECTORY_MODE", 0o750):
            result, path = self.run_one("login", 1)
        self.assertEqual(result["result"], "passed", result["reasons"])
        data = self.root / "evidence.tar"
        with tarfile.open(data, "w") as archive:
            archive.add(path, "attempt", filter=owned)
        reader = self.start("node:24-alpine", "sleep", "600")
        with data.open("rb") as file:
            subprocess.run(["docker", "cp", "-", f"{reader}:/srv"], stdin=file, check=True, capture_output=True)

        def allowed(user, name):
            return subprocess.run(["docker", "exec", "--user", user, reader, "cat", f"/srv/attempt/{name}"],
                                  capture_output=True).returncode == 0

        for user, name, expected in (
            ("2002:3001", "attempt.json", True), ("2002:3001", "results/report.json", True),
            ("2002:3001", "users.json", False), ("2001:3001", "users.json", True),
            ("2002:2002", "attempt.json", False), ("2002:2002", "results/report.json", False),
        ):
            with self.subTest(user=user, name=name):
                self.assertEqual(allowed(user, name), expected)

    def test_timeout(self):
        with patch.object(sandbox, "TIME_LIMIT", 1):
            result, path = self.run_one("login", 1)
        self.assertEqual(result["result"], "blocked")
        self.assertIn("истекло время", result["reasons"][0]["reason"])
        self.assertTrue(json.loads((path / "users.json").read_bytes())["revoked_at"])

    def test_partial_setup(self):
        for operation in (("network", "create"), ("volume", "create"), ("create", "--name"),
                          ("network", "connect"), ("start",), ("logs",), ("create", "-i")):
            with self.subTest(operation):
                def fail(*args, **kwargs):
                    value = tagged(*args, **kwargs)
                    if args[:len(operation)] == operation:
                        raise checks.Blocked("ошибка после команды Docker")
                    return value

                with patch.object(sandbox, "docker", fail):
                    result, _ = self.run_one()
                self.assertEqual(result["result"], "blocked")
                self.assertIn("после команды Docker", result["reasons"][0]["reason"])

    def test_unsaved_accounts(self):
        save = registry.save

        def fail(path, data):
            if path.name == "users.json":
                raise OSError
            save(path, data)

        with patch.object(registry, "save", fail), patch.object(sandbox, "run_test") as start:
            result, _ = self.run_one("login", 1)
            start.assert_not_called()
        self.assertEqual(result["result"], "blocked")
        self.assertEqual(db.run("qa_runner", "SELECT count(*) FROM qa.attempt_users WHERE revoked_at IS NULL"), [(0,)])

    def test_unlinked_account_expires(self):
        db.run("postgres", "REVOKE INSERT ON qa.attempt_users FROM qa_runner")
        try:
            with patch.object(sandbox, "run_test") as start:
                result, _ = self.run_one("login", 1)
                self.assertEqual(result["result"], "blocked")
                start.assert_not_called()
        finally:
            db.run("postgres", "GRANT INSERT ON qa.attempt_users TO qa_runner")
        _, account = db.create_test_record("stage")
        try:
            self.assertEqual(db.run("postgres", """
                SELECT expires_at - created_at = interval '30 minutes'
                FROM access.accounts WHERE id = %s
            """, (account,)), [(True,)])
            self.assertEqual(db.run("qa_runner", "SELECT account_id FROM qa.attempt_users WHERE account_id = %s", (account,)), [])
            db.run("postgres", "UPDATE access.accounts SET expires_at = now() WHERE id = %s", (account,))
            self.assertEqual(db.run("qa_runner", "SELECT state FROM access.account_status(%s)", (account,)), [("expired",)])
        finally:
            db.revoke_test_record(account)

    def test_error_after_creation(self):
        with patch.object(sandbox, "run_test", side_effect=OSError):
            result, path = self.run_one("login", 2)
        self.assertEqual(result["result"], "blocked")
        self.assertTrue(json.loads((path / "users.json").read_bytes())["revoked_at"])

    def test_recover(self):
        ident = secrets.token_hex(12)
        path = attempt.ATTEMPTS / ident
        path.mkdir(parents=True)
        registry.create_users(self.conn, path, "prod", 2)
        sandbox.start_proxy(ident, self.image, sandbox.ENVIRONMENTS["stage"])
        for _ in range(2):
            self.assertEqual(attempt.recover(self.conn), [])
        self.assert_clean()
        for container in (self.pg, self.server):
            self.assertEqual(docker("inspect", "-f", "{{.State.Running}}", container), "true")


class Hosted(DockerCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(patch.object(sandbox, "ENVIRONMENTS", {
            "stage": sandbox.Environment("vibe-chat-stage.onrender.com", 8443),
            "prod": sandbox.Environment("vibe-chat-prod.onrender.com", 8444),
        }))
        super().setUpClass()

    def test_attempt(self):
        for scenario, count, environment in (("smoke", 0, "stage"), ("login", 1, "prod")):
            with self.subTest(scenario):
                result, _ = self.run_one(scenario, count, environment)
                self.assertEqual(result["result"], "passed", result["reasons"])

    def test_network(self):
        self.check_network()

    def test_system_certificates(self):
        code = """
            import assert from 'node:assert/strict'
            import { existsSync } from 'node:fs'
            import { chromium, request } from '@playwright/test'
            assert.equal(existsSync('/rootCA.pem'), false)
            assert.equal(process.env.NODE_EXTRA_CA_CERTS, undefined)
            const proxy = { server: process.env.PROXY_SERVER }
            const client = await request.newContext({ proxy })
            await assert.rejects(client.get(process.env.BASE_URL), /self-signed certificate/)
            const browser = await chromium.launch({ chromiumSandbox: true, proxy })
            await assert.rejects((await browser.newPage()).goto(process.env.BASE_URL), /ERR_CERT_AUTHORITY_INVALID/)
            await browser.close()
            console.log('ok')
        """
        ident = secrets.token_hex(8)
        try:
            with patch.object(sandbox, "ROOT_CA", None):
                self.assertEqual(self.probe(ident, sandbox.ENVIRONMENTS["stage"], code), "ok")
        finally:
            self.assertEqual(sandbox.cleanup(ident), [])
        self.assert_clean()
