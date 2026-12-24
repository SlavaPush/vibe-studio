import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from apps.qa.changes.reader import CATALOG, COVERAGE, PRODUCT
from apps.qa.runner import attempt, catalog, checks, registry, sandbox, worker
from infra.local import run_attempt

FILES = {"tests/smoke.spec.ts": "b" * 64}
GIT_ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_NAME": "QA", "GIT_AUTHOR_EMAIL": "qa@example.invalid",
    "GIT_COMMITTER_NAME": "QA", "GIT_COMMITTER_EMAIL": "qa@example.invalid",
}
DOCUMENTS = {
    COVERAGE: json.dumps({"format": 1, "repository": "vibe-chat-app", "areas": [
        {"id": "models", "title": "Модели", "effect": "scenarios", "scenarios": ["alpha"], "paths": ["app/*"]},
    ]}),
    CATALOG: json.dumps({"format": 1, "scenarios": [{
        "scenario_id": "alpha", "title": "Название", "criterion": "Критерий", "required": True, "permanent": True,
        "trigger": "rules", "users": 1, "areas": ["models"], "preconditions": ["Пользователь"], "test_file": None,
        "status": "no_test",
    }]}),
    PRODUCT: "Описание",
}


def connection():
    conn = MagicMock(autocommit=True)
    conn.__enter__.return_value = conn
    conn.cursor.return_value.execute.return_value.fetchone.return_value = ("qa_runner", "qa_runner")
    return conn


def command(conn, *args):
    output, errors = io.StringIO(), io.StringIO()
    with patch.object(run_attempt.psycopg, "connect", return_value=conn), patch.object(run_attempt.signal, "signal"), \
            patch.object(sys, "argv", ["run_attempt.py", *args]), \
            patch.dict(os.environ, DATABASE_URL="", QA_RUNNER_PASSWORD="secret-value"), \
            patch.object(sandbox, "find_image", return_value=("image", FILES)), \
            contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
        code = run_attempt.main()
    return code, output.getvalue(), errors.getvalue()


class Catalog(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.tests = self.root / "vibe-chat-e2e"
        self.tests.mkdir()
        self.git("init", "-q")
        self.enterContext(patch.dict(os.environ, VIBE_CHAT_APP_DIR=str(self.root / "missing"),
                                     VIBE_CHAT_E2E_DIR=str(self.tests)))

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.tests, env=GIT_ENV, text=True).strip()

    def commit(self, documents):
        for name in DOCUMENTS:
            (self.tests / name).unlink(missing_ok=True)
        for name, text in documents.items():
            (self.tests / name).parent.mkdir(exist_ok=True)
            (self.tests / name).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "Тесты")
        return self.git("rev-parse", "HEAD")

    def queries(self, conn):
        return [" ".join(call.args[0].split()) for call in conn.execute.call_args_list]

    def test_recorded_without_chat_copy(self):
        conn = connection()
        sha = self.commit(DOCUMENTS)
        code, output, _ = command(conn, "catalog", "--test-sha", sha)
        self.assertEqual((code, output), (0, "Каталог обновлён, сценариев: 1\n"))
        self.assertTrue(self.queries(conn)[0].startswith("INSERT INTO qa.catalog"))
        self.assertEqual(conn.execute.call_args_list[0].args[1], (sha, ["alpha"]))

    def test_commit_before_catalog(self):
        conn = connection()
        code, output, _ = command(conn, "catalog", "--test-sha", self.commit({}))
        self.assertEqual((code, output), (0, "В commit тестов нет каталога, запись каталога удалена\n"))
        self.assertEqual(self.queries(conn)[0], "DELETE FROM qa.catalog")

    def test_unread_catalog_keeps_record(self):
        cases = {
            "commit отсутствует": "a" * 40,
            "неверный JSON": self.commit(DOCUMENTS | {CATALOG: "{"}),
            f"нет {COVERAGE}": self.commit({name: DOCUMENTS[name] for name in (CATALOG, PRODUCT)}),
            f"нет {PRODUCT}": self.commit({name: DOCUMENTS[name] for name in (CATALOG, COVERAGE)}),
        }
        for reason, sha in cases.items():
            with self.subTest(reason):
                self.assert_refused(reason, sha)

    def test_missing_copy_keeps_record(self):
        with patch.dict(os.environ, VIBE_CHAT_E2E_DIR=str(self.root / "missing")):
            self.assert_refused("копия vibe-chat-e2e", "a" * 40)

    def assert_refused(self, reason, sha):
        conn = connection()
        code, output, errors = command(conn, "catalog", "--test-sha", sha)
        self.assertEqual((code, output), (1, ""))
        self.assertIn("каталог не прочитан, запись не изменена", errors)
        self.assertIn(reason, errors)
        self.assertNotIn("secret-value", errors)
        conn.execute.assert_not_called()


def version(environment, **changes):
    host = sandbox.ENVIRONMENTS[environment].host
    return {"environment": environment, "version_no": 2, "url": f"https://{host}", "commit_sha": "c" * 40,
            "measured": "c" * 40, "checked_at": datetime(2026, 12, 23, tzinfo=timezone.utc), "confirmed": True} | changes


class Measurements(unittest.TestCase):
    def test_check(self):
        absent = {"measured": None, "checked_at": None, "confirmed": False}
        for catalog_row, versions, expected, text in (
            (("d" * 40, 6), [version("stage"), version("prod")], 0, "замер подтверждён 2026-12-23 00:00:00 UTC"),
            (None, [version("stage"), version("prod")], 1, "Каталог: не записан"),
            (("d" * 40, 6), [version("stage", **absent), version("prod")], 1, "замера нет"),
            (("d" * 40, 6), [version("stage"), version("prod", measured="e" * 40, confirmed=False)], 1,
             "получен commit " + "e" * 40),
            (("d" * 40, 6), [version("stage", measured=None, confirmed=False), version("prod")], 1,
             "получен commit неизвестен"),
            (("d" * 40, 6), [version("prod")], 1, "stage: не зарегистрирована"),
        ):
            conn = connection()
            conn.execute.return_value.fetchone.return_value = catalog_row
            with self.subTest(text), patch.object(registry, "versions", return_value=versions):
                code, output, _ = command(conn, "check")
                self.assertEqual(code, expected)
                self.assertIn(text, output)

    def test_only_unconfirmed_measured(self):
        stage = version("stage", confirmed=False)
        rows = [stage, version("prod"), version("prod", confirmed=False, url="https://other.test")]
        record = {"time": "now", "commit": "c" * 40, "instance": "one"}
        with patch.object(registry, "versions", return_value=rows), patch.object(attempt, "make_opener"), \
                patch.object(attempt, "read_version", return_value=record) as read, \
                patch.object(registry, "measure") as measure:
            attempt.measure_unconfirmed("conn")
        self.assertEqual([call.args[1] for call in read.call_args_list], [stage["url"] + "/api/version"])
        measure.assert_called_once_with("conn", stage, record)

    def test_idle_queue_measures_before_next_claim(self):
        shutdown, started, resume = threading.Event(), threading.Event(), threading.Event()
        claims, calls = [], []

        def measure(conn):
            calls.append(len(claims))
            started.set()
            resume.wait(5)
            raise checks.Blocked("нет ответа")

        def claim(conn):
            claims.append(started.is_set())
            if resume.is_set():
                shutdown.set()

        errors = io.StringIO()
        with patch.object(attempt, "measure_unconfirmed", measure), patch.object(worker.queue, "claim", claim), \
                patch.object(worker.queue, "check_pending"), patch.object(worker.research, "recover"), \
                patch.object(worker.agent, "recover"), \
                patch.object(worker.results, "maintain"), patch.object(worker, "claim_research", return_value=None), \
                contextlib.redirect_stderr(errors), ThreadPoolExecutor(2) as pool:
            running = pool.submit(worker.process, Mock(), Mock(), shutdown, pool)
            self.assertTrue(started.wait(5))
            shutdown.wait(1.2)
            self.assertEqual(claims, [False])
            resume.set()
            running.result(timeout=10)
        self.assertEqual((claims, calls), ([False, True], [1]))
        self.assertEqual(errors.getvalue(), "Среды не измерены: Blocked\n")

    def test_measurement_and_attempts_never_overlap(self):
        shutdown = threading.Event()
        conn, browser, first, second = Mock(name="conn"), Mock(name="browser"), Mock(), Mock()
        pending, following = [first], {first: second, second: None}
        active, overlaps, log = [], [], []

        def use(name, connection, seconds):
            active.append(name)
            overlaps.extend([tuple(active)] if len(active) > 1 else [])
            log.append((name, connection))
            shutdown.wait(seconds)
            overlaps.extend([tuple(active)] if len(active) > 1 else [])
            active.remove(name)

        def measure(connection):
            use("measure", connection, 0.7)
            if sum(name == "measure" for name, _ in log) == 2:
                shutdown.set()

        def complete(connection, owned, work, future, stopping):
            self.assertEqual(active, [])
            return following[work]

        with patch.object(worker, "MEASURE_INTERVAL", 0), patch.object(attempt, "measure_unconfirmed", measure), \
                patch.object(worker, "execute", lambda connection, work: use("attempt", connection, 0.6)), \
                patch.object(worker, "complete", complete), patch.object(worker.queue, "renew", return_value=True), \
                patch.object(worker.queue, "claim", lambda connection: pending.pop() if pending and log else None), \
                patch.object(worker.queue, "check_pending"), patch.object(worker.research, "recover"), \
                patch.object(worker.agent, "recover"), \
                patch.object(worker.results, "maintain"), patch.object(worker, "claim_research", return_value=None), \
                ThreadPoolExecutor(1) as control, ThreadPoolExecutor(3) as pool:
            control.submit(worker.process, conn, browser, shutdown, pool).result(timeout=10)
        self.assertEqual([name for name, _ in log], ["measure", "attempt", "attempt", "measure"])
        self.assertTrue(all(connection is browser for _, connection in log))
        self.assertEqual(overlaps, [])


if __name__ == "__main__":
    unittest.main()
