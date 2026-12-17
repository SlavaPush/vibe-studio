import http.client
import json
import os
import socket
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import run_attempt

SHA_A = "a" * 40
SHA_B = "b" * 40


def version(commit=SHA_A, instance="one"):
    return {"commit": commit, "instance": instance}


def playwright_test(*statuses, notes=(), message="Error: expect(received).toBe(expected)"):
    results = [
        {"status": status} | ({"error": {"message": message}} if status == "failed" else {}) for status in statuses
    ]
    return {"annotations": [{"type": kind, "description": text} for kind, text in notes], "results": results}


def playwright_report(*tests, errors=(), commit=SHA_A, instance="one"):
    smoke = playwright_test(
        "passed", notes=(("commit", commit), ("instance", instance), ("chromium", "156.0"))
    )
    specs = [
        {"title": f"тест {number}", "file": "smoke.spec.ts", "line": number, "tests": [test]}
        for number, test in enumerate((smoke, *tests))
    ]
    return {
        "config": {"version": "1.64.1"},
        "errors": [{"message": text} for text in errors],
        "suites": [{"title": "smoke.spec.ts", "specs": [], "suites": [{"title": "группа", "specs": specs}]}],
    }


def verdict(versions=None, report=None, problems=(), exit_code=0):
    parsed = run_attempt.parse_report(report or playwright_report())
    result, reasons = run_attempt.judge(SHA_A, versions or [version()] * 3, list(problems), parsed, exit_code)
    return result, [reason["result"] for reason in reasons]


class JudgeTest(unittest.TestCase):
    def test_passed(self):
        self.assertEqual(verdict(), ("passed", []))

    def test_stale(self):
        cases = {
            "другой commit": {"versions": [version(SHA_B)]},
            "смена версии туда и обратно": {"versions": [version(), version(SHA_B), version()]},
            "перезапуск": {"versions": [version(), version(instance="two")]},
            "тест видел другой commit": {"report": playwright_report(commit=SHA_B)},
            "тест видел другой instance": {"report": playwright_report(instance="two")},
        }
        for name, case in cases.items():
            with self.subTest(name):
                self.assertEqual(verdict(**case), ("stale", ["stale"]))

    def test_blocked(self):
        cases = {
            "commit равен null": {"versions": [version(None)]},
            "версия не прочитана": {"versions": [version(), {"error": "отказ"}, version()]},
            "тест пропущен": {"report": playwright_report(playwright_test("skipped"))},
            "тест прерван": {"report": playwright_report(playwright_test("interrupted"))},
            "тест не запускался": {"report": playwright_report(playwright_test())},
            "разные результаты повторов": {"report": playwright_report(playwright_test("failed", "passed"))},
            "ошибка запуска": {"report": playwright_report(errors=["нет файла"])},
            "тест не записал версию": {"report": playwright_report(commit={}, instance=None)},
            "предел времени": {"problems": ["истекло время"]},
            "код выхода без ошибок тестов": {"exit_code": 1},
        }
        for name, case in cases.items():
            with self.subTest(name):
                self.assertEqual(verdict(**case), ("blocked", ["blocked"]))

    def test_empty_report(self):
        report = playwright_report() | {"suites": []}
        self.assertEqual(verdict(report=report)[0], "blocked")

    def test_missing_report(self):
        self.assertEqual(run_attempt.judge(SHA_A, [version()], [], None, 0)[0], "blocked")

    def test_failed(self):
        report = playwright_report(playwright_test("failed"))
        self.assertEqual(verdict(report=report, exit_code=1), ("failed", ["failed"]))

    def test_expected_failure_is_not_passed(self):
        report = playwright_report(playwright_test("failed", notes=(("fail", None),)))
        self.assertEqual(verdict(report=report), ("failed", ["failed"]))

    def test_order_keeps_all_reasons(self):
        report = playwright_report(playwright_test("failed"), playwright_test("skipped"))
        self.assertEqual(verdict(report=report, exit_code=1), ("blocked", ["blocked", "failed"]))
        self.assertEqual(
            verdict(versions=[version(), version(instance="two")], report=report, exit_code=1),
            ("stale", ["stale", "blocked", "failed"]),
        )


class ReportTest(unittest.TestCase):
    def test_failure_details(self):
        test = playwright_test("failed", message=f"\x1b[31mError:\x1b[39m ожидалось{chr(0x202E)} 1\x07\nполучено 2")
        failure = run_attempt.parse_report(playwright_report(test))["failures"][0]
        self.assertEqual(failure["test"], "smoke.spec.ts › группа › тест 1")
        self.assertEqual(failure["location"], "smoke.spec.ts:1")
        self.assertEqual(failure["error"], "Error: ожидалось 1\nполучено 2")

    def test_damaged_report(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.json"
            for text in ("", "[]", "{}", '{"config": {"version": "1"}, "errors": [], "suites": [1]}', "[" * 200_000):
                with self.subTest(text[:20]):
                    path.write_text(text)
                    with self.assertRaises(run_attempt.Blocked):
                        run_attempt.read_report(path)

    def test_special_files_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "results"
            (root / "artifacts").mkdir(parents=True)
            (root / "artifacts" / "trace.zip").write_text("trace")
            secret = Path(directory) / "secret"
            secret.write_text("secret")
            (root / "report.json").symlink_to(secret)
            (root / "artifacts" / "home").symlink_to(directory)
            os.mkfifo(root / "pipe")
            removed = run_attempt.remove_special_files(root)
            self.assertEqual(sorted(removed), ["artifacts/home", "pipe", "report.json"])
            self.assertEqual([path.name for path in root.rglob("*")], ["artifacts", "trace.zip"])
            self.assertEqual(secret.read_text(), "secret")


class Upstream(BaseHTTPRequestHandler):
    def do_GET(self):
        bodies = {
            "/version": {"commit": SHA_A, "instance": "one"},
            "/null": {"commit": None, "instance": "one"},
            "/old": {"version": "dev"},
        }
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("location", "/version")
            self.send_header("content-length", "0")
            self.end_headers()
            return
        body = json.dumps(bodies.get(self.path, {"path": self.path, "host": self.headers["host"]})).encode()
        self.send_response(200)
        self.send_header("content-length", str(len(body) + (self.path == "/cut")))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = self.rfile.read(int(self.headers["content-length"]))
        self.send_response(201)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.port = cls.server.server_address[1]
        cls.target = f"127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()


class VersionTest(ServerTest):
    def read(self, path):
        return run_attempt.read_version(f"http://{self.target}{path}", "before")

    def test_read(self):
        self.assertEqual(self.read("/version") | {"time": ""}, version() | {"phase": "before", "time": ""})
        self.assertIsNone(self.read("/null")["commit"])

    def test_errors(self):
        for path in ("/old", "/redirect", "/cut"):
            with self.subTest(path):
                self.assertIn("error", self.read(path))
        self.assertIn("error", run_attempt.read_version("http://127.0.0.1:1/version", "before"))


class ProxyTest(ServerTest):
    def setUp(self):
        with socket.create_server(("127.0.0.1", 0)) as free:
            self.port = free.getsockname()[1]
        process = subprocess.Popen(
            ["node", str(run_attempt.HERE / "proxy.mjs")],
            env={"PATH": os.environ["PATH"], "TARGET": self.target, "PORT": str(self.port)},
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        self.assertEqual(process.stdout.readline(), "ready\n")

    def request(self, method, url, body=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(connection.close)
        connection.request(method, url, body)
        response = connection.getresponse()
        return response.status, response.read()

    def test_target_allowed(self):
        status, body = self.request("GET", f"http://{self.target}/page?a=1")
        self.assertEqual((status, json.loads(body)), (200, {"path": "/page?a=1", "host": self.target}))
        self.assertEqual(self.request("POST", f"http://{self.target}/", b"data"), (201, b"data"))

    def test_other_addresses_denied(self):
        host, port = self.target.split(":")
        for url in (
            "http://example.com/",
            f"http://{host}:1/",
            f"http://{host}/",
            f"http://localhost:{port}/",
            f"http://{self.target}@example.com/",
            f"https://{self.target}/",
            "/",
        ):
            with self.subTest(url):
                self.assertEqual(self.request("GET", url)[0], 403)

    def test_redirect_is_returned_to_client(self):
        self.assertEqual(self.request("GET", f"http://{self.target}/redirect")[0], 302)

    def test_connect(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(connection.close)
        host, port = self.target.split(":")
        connection.set_tunnel(host, int(port))
        connection.request("GET", "/version")
        self.assertEqual(json.loads(connection.getresponse().read()), version())

    def test_connect_denied(self):
        for host, port in (("example.com", 443), ("127.0.0.1", 1), ("localhost", int(self.target.split(":")[1]))):
            with self.subTest(host):
                connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
                self.addCleanup(connection.close)
                connection.set_tunnel(host, port)
                with self.assertRaisesRegex(OSError, "403"):
                    connection.request("GET", "/")


if __name__ == "__main__":
    unittest.main()
