import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from apps.qa.runner import attempt, catalog, checks, registry, research, sandbox, worker
from infra.local import run_attempt

ROOT = Path(__file__).resolve().parents[4]
LOCAL = ROOT / "infra" / "local"
HOSTS = {"QA_STAGE_HOST": "vibe-chat-stage.onrender.com", "QA_PROD_HOST": "vibe-chat-prod.onrender.com"}
SETTINGS = {*HOSTS, "QA_ROOT_CA", "QA_EGRESS_NETWORK", "QA_DATA_DIR", "DATABASE_URL", "QA_RUNNER_PASSWORD"}
URL = "postgresql://qa_runner.abcdefghijklmnopqrst:secret-value@pooler.example.com:5432/postgres"
PROGRAM = """
import json
from apps.qa.runner import attempt, research, sandbox
scenario = sandbox.Scenario("tests/smoke.spec.ts", (0,), "", "", "")
print(json.dumps({
    "environments": {key: [env.host, env.port] for key, env in sandbox.ENVIRONMENTS.items()},
    "root_ca": sandbox.ROOT_CA and str(sandbox.ROOT_CA), "network": sandbox.EGRESS_NETWORK,
    "attempts": str(attempt.ATTEMPTS), "researches": str(research.RESEARCHES), "mode": attempt.DIRECTORY_MODE,
    "proxy": sandbox.proxy_args("id", "image", sandbox.ENVIRONMENTS["stage"]),
    "test": sandbox.test_args("id", "image", sandbox.ENVIRONMENTS["stage"], scenario),
    "research": sandbox.research_args("id", "image", sandbox.ENVIRONMENTS["stage"]),
}))
"""


def launch(*args, **settings):
    env = {key: value for key, value in os.environ.items() if key not in SETTINGS}
    return subprocess.run([sys.executable, "-B", *args], cwd=ROOT, env=env | settings, capture_output=True, text=True)


def load(**settings):
    done = launch("-c", PROGRAM, **settings)
    if done.returncode:
        raise AssertionError(done.stderr)
    return json.loads(done.stdout)


class Settings(unittest.TestCase):
    def test_defaults(self):
        empty = dict.fromkeys(SETTINGS, "")
        for settings in ({}, empty):
            values = load(**settings)
            self.assertEqual(values["environments"], {"stage": ["stage.test", 8443], "prod": ["prod.test", 8444]})
            self.assertEqual(values["root_ca"], str(LOCAL / "certs" / "rootCA.pem"))
            self.assertEqual(values["network"], "qa-stand_default")
            self.assertEqual((values["attempts"], values["researches"]), (str(LOCAL / "attempts"), str(LOCAL / "researches")))
            self.assertEqual(values["mode"], 0o700)
            self.assertIn("UPSTREAM=stage.test:8443", values["proxy"])

    def test_hosted(self):
        values = load(**HOSTS, QA_EGRESS_NETWORK="qa-egress", QA_DATA_DIR="/var/lib/vibe/qa")
        self.assertEqual(values["environments"], {
            "stage": ["vibe-chat-stage.onrender.com", 443], "prod": ["vibe-chat-prod.onrender.com", 443],
        })
        self.assertEqual((values["root_ca"], values["network"]), (None, "qa-egress"))
        self.assertEqual((values["attempts"], values["researches"]),
                         ("/var/lib/vibe/qa/attempts", "/var/lib/vibe/qa/researches"))
        self.assertEqual(values["mode"], 0o750)
        self.assertEqual([item for item in values["proxy"] if item.startswith(("TARGET=", "UPSTREAM="))],
                         ["TARGET=vibe-chat-stage.onrender.com:443", "UPSTREAM=vibe-chat-stage.onrender.com:443"])
        for args in (values["test"], values["research"]):
            self.assertIn("BASE_URL=https://vibe-chat-stage.onrender.com", args)
            self.assertFalse([item for item in args if "NODE_EXTRA_CA_CERTS" in item or "rootCA" in item])
        self.assertFalse([item for args in (values["proxy"], values["test"], values["research"])
                          for item in args if "prod" in item])

    def test_own_certificate(self):
        for hosts in ({}, HOSTS):
            values = load(**hosts, QA_ROOT_CA="/etc/vibe/ca.pem")
            self.assertEqual(values["root_ca"], "/etc/vibe/ca.pem")
            for args in (values["test"], values["research"]):
                self.assertIn("type=bind,source=/etc/vibe/ca.pem,target=/rootCA.pem,readonly", args)

    def test_agent_settings(self):
        for name, value in (("QA_TEST_AUTHOR", "agent"), ("QA_GATEWAY", "http://host:8005"), ("QA_GATEWAY", "../socket")):
            with self.subTest(value):
                done = launch("-c", PROGRAM, **{name: value})
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(name, done.stderr)
        for settings in ({"QA_TEST_AUTHOR": "agents", "QA_GATEWAY": "/run/qa-gateway/gateway.sock"},
                         {"QA_TEST_AUTHOR": "", "QA_GATEWAY": "host.docker.internal:8005"}):
            load(**settings)

    def test_invalid_hosts(self):
        for stage, prod in (
            ("a.example.com", ""), ("", "a.example.com"), ("a.example.com", "a.example.com"),
            ("https://a.example.com", "b.example.com"), ("a.example.com:8443", "b.example.com"),
            ("a.example.com/", "b.example.com"), ("user@a.example.com", "b.example.com"),
            ("A.example.com", "b.example.com"), ("a.example.com\n", "b.example.com"), ("a.example.com.", "b.example.com"),
            ("localhost", "b.example.com"), ("127.0.0.1", "b.example.com"), ("[::1]", "b.example.com"),
        ):
            with self.subTest(stage=stage, prod=prod):
                done = launch("-c", PROGRAM, QA_STAGE_HOST=stage, QA_PROD_HOST=prod)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("QA_STAGE_HOST и QA_PROD_HOST", done.stderr)


class Connection(unittest.TestCase):
    def test_options(self):
        common = {"autocommit": True, "connect_timeout": 5}
        self.assertEqual(run_attempt.connection_options(None, "secret"), common | {
            "host": "127.0.0.1", "port": 5432, "dbname": "vibe", "user": "qa_runner", "password": "secret",
        })
        url = URL + "?sslmode=verify-full&sslrootcert=/etc/vibe/prod-ca-2021.crt"
        self.assertEqual(run_attempt.connection_options(url, None), common | {"conninfo": url})

    def test_unverified_connection_refused(self):
        for url in (URL, URL + "?sslmode=require", URL + "?sslmode=verify-ca", URL + "?sslmode=disable", "secret-value"):
            done = launch("infra/local/run_attempt.py", "recover", DATABASE_URL=url)
            self.assertEqual(done.returncode, 1)
            self.assertIn("sslmode=verify-full", done.stderr)
            self.assertNotIn("secret-value", done.stdout + done.stderr)

    def test_transaction_pooler_refused(self):
        for port in (":6543", ":5432,other.example.com:6543"):
            url = URL.replace(":5432", port) + "?sslmode=verify-full"
            with self.subTest(port):
                done = launch("infra/local/run_attempt.py", "recover", DATABASE_URL=url)
                self.assertEqual(done.returncode, 1)
                self.assertIn("порт 6543 (transaction pooler)", done.stderr)
                self.assertNotIn("secret-value", done.stdout + done.stderr)

    def test_research_role(self):
        conn = MagicMock(autocommit=True)
        conn.cursor.return_value.execute.return_value.fetchone.return_value = ("postgres", "qa_runner")
        with self.assertRaisesRegex(checks.Blocked, "нужно подключение qa_runner"):
            research.begin(conn, "tsk_x")
        conn.transaction.assert_not_called()
        conn.execute.assert_not_called()

    def test_one_source(self):
        for settings in ({}, {"DATABASE_URL": URL, "QA_RUNNER_PASSWORD": "secret-value"}):
            done = launch("infra/local/run_attempt.py", "recover", **settings)
            self.assertEqual(done.returncode, 2)
            self.assertNotIn("secret-value", done.stdout + done.stderr)

    def test_role_checked_for_every_command(self):
        sha = "a" * 40
        for args in (["queue"], ["recover"], ["catalog", "--test-sha", sha], ["stage", "--test-sha", sha],
                     ["research", "--task", "tsk_x", "--operations", "missing"]):
            conn = MagicMock(autocommit=True)
            conn.__enter__.return_value = conn
            conn.cursor.return_value.execute.return_value.fetchone.return_value = ("postgres", "qa_runner")
            with self.subTest(args[0]), patch.object(run_attempt.psycopg, "connect", return_value=conn), \
                    patch.object(run_attempt.signal, "signal"), patch.object(sys, "argv", ["run_attempt.py", *args]), \
                    patch.dict(os.environ, DATABASE_URL="", QA_RUNNER_PASSWORD="secret"), \
                    patch.object(sys, "stderr", Mock()), patch.object(worker, "serve") as serve, \
                    patch.object(sandbox, "docker") as docker:
                self.assertEqual(run_attempt.main(), 1)
                self.assertNotIn("QA_RUNNER_PASSWORD", os.environ)
                self.assertNotIn("DATABASE_URL", os.environ)
                conn.execute.assert_not_called()
                serve.assert_not_called()
                docker.assert_not_called()


class Files(unittest.TestCase):
    def test_modes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for _ in range(2):
                registry.save(root / "attempt.json", {})
                registry.save(root / "users.json", {})
                modes = {path.name: stat.S_IMODE(path.stat().st_mode) for path in root.iterdir()}
                self.assertEqual(modes["attempt.json"] & 0o040, 0o040)
                self.assertEqual(modes["users.json"], 0o600)

    def test_attempt_directory(self):
        conn = Mock(autocommit=True)
        conn.cursor.return_value.execute.return_value.fetchone.return_value = ("qa_runner", "qa_runner")
        target = {"environment": "stage", "version_no": 1, "commit_sha": "a" * 40, "base_sha": None, "release_ref": None}
        for mode in (0o700, 0o750):
            with tempfile.TemporaryDirectory() as root, patch.object(attempt, "ATTEMPTS", Path(root) / "attempts"), \
                    patch.object(attempt, "DIRECTORY_MODE", mode), patch.object(sandbox, "cleanup", return_value=[]), \
                    patch.object(registry, "current", return_value=({}, "")):
                _, path = attempt.run_attempt(conn, target=target, test_sha="a" * 40, scenario_id="smoke", user_count=0)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)

    def test_rules_from_copy_of_another_owner(self):
        conn = MagicMock()
        with patch.dict(os.environ, GIT_TEST_ASSUME_DIFFERENT_OWNER="1"), \
                patch.object(catalog, "catalog_ids", return_value=["smoke"]):
            catalog.publish_catalog(conn, "a" * 40, {"tests/smoke.spec.ts": "b" * 64})
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=checks.HERE, text=True).strip()
        self.assertIn(head, conn.execute.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
