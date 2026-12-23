import http.client
import io
import json
import os
import socket
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from apps.qa.runner import checks as run_attempt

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

    def test_special_files_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "results"
            root.mkdir()
            secret = Path(directory) / "secret"
            secret.write_text("secret")
            for name, kind in (("report.json", tarfile.SYMTYPE), ("artifacts/home", tarfile.LNKTYPE),
                               ("pipe", tarfile.FIFOTYPE), ("../secret", tarfile.REGTYPE),
                               (str(secret), tarfile.REGTYPE)):
                with self.subTest(name):
                    data = io.BytesIO()
                    with tarfile.open(fileobj=data, mode="w") as archive:
                        entry = tarfile.TarInfo(name)
                        entry.type = kind
                        entry.linkname = str(secret)
                        archive.addfile(entry)
                    data.seek(0)
                    with self.assertRaises(run_attempt.Blocked):
                        run_attempt.unpack_results(data, root, [])
                    self.assertEqual(list(root.iterdir()), [])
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
        body = json.dumps(bodies.get(self.path)).encode()
        self.send_response(200)
        self.send_header("content-length", str(len(body) + (self.path == "/cut")))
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
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.certificate, other = (cls.create_certificate(Path(directory.name) / name) for name in ("server", "other"))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cls.certificate, cls.certificate.with_suffix(".key"))
        cls.server.socket = context.wrap_socket(cls.server.socket, server_side=True)
        cls.opener, cls.other_opener = run_attempt.make_opener(cls.certificate), run_attempt.make_opener(other)

    @staticmethod
    def create_certificate(path):
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=test",
                "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", path.with_suffix(".key"), "-out", path,
            ],
            check=True,
            capture_output=True,
        )
        return path

    def read(self, path, opener=None):
        return run_attempt.read_version(opener or self.opener, f"https://{self.target}{path}", "before")

    def test_certificate_is_checked(self):
        self.assertIn("CERTIFICATE_VERIFY_FAILED", self.read("/version", self.other_opener)["error"])
        with self.assertRaisesRegex(run_attempt.Blocked, "create-certs.sh"):
            run_attempt.make_opener(self.certificate.with_name("missing"))

    def test_system_certificates(self):
        self.assertIn("CERTIFICATE_VERIFY_FAILED", self.read("/version", run_attempt.make_opener(None))["error"])
        with patch.dict(os.environ, SSL_CERT_FILE=str(self.certificate)):
            opener = run_attempt.make_opener(None)
        self.assertEqual(self.read("/version", opener)["commit"], SHA_A)

    def test_read(self):
        self.assertEqual(self.read("/version") | {"time": ""}, version() | {"phase": "before", "time": ""})
        self.assertIsNone(self.read("/null")["commit"])

    def test_errors(self):
        for path in ("/old", "/redirect", "/cut"):
            with self.subTest(path):
                self.assertIn("error", self.read(path))
        self.assertIn("error", run_attempt.read_version(self.opener, "https://127.0.0.1:1/version", "before"))


class ProxyTest(ServerTest):
    host = "stage.test"
    denied = ("prod.test", "example.com")

    def setUp(self):
        with socket.create_server(("127.0.0.1", 0)) as free:
            self.port = free.getsockname()[1]
        process = subprocess.Popen(
            ["node", str(run_attempt.HERE / "proxy.mjs")],
            env={
                "PATH": os.environ["PATH"],
                "TARGET": f"{self.host}:443",
                "UPSTREAM": self.target,
                "PORT": str(self.port),
            },
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        self.assertEqual(process.stdout.readline(), "ready\n")

    def connect(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(connection.close)
        return connection

    def test_without_tunnel_denied(self):
        for url in (f"http://{self.host}/", f"http://{self.host}:443/", f"https://{self.host}/", f"http://{self.target}/", "/"):
            with self.subTest(url):
                connection = self.connect()
                connection.request("GET", url)
                self.assertEqual(connection.getresponse().status, 403)

    def test_connect(self):
        connection = self.connect()
        connection.set_tunnel(self.host, 443)
        connection.request("GET", "/version")
        self.assertEqual(json.loads(connection.getresponse().read()), version())

    def test_connect_denied(self):
        host, port = self.target.split(":")
        for address in (*((name, 443) for name in self.denied), (self.host, 80), (host, int(port))):
            with self.subTest(address):
                connection = self.connect()
                connection.set_tunnel(*address)
                with self.assertRaisesRegex(OSError, "403"):
                    connection.request("GET", "/")


class HostedProxyTest(ProxyTest):
    host = "vibe-chat-stage.onrender.com"
    denied = (
        "vibe-chat-prod.onrender.com", "other.onrender.com", "x.vibe-chat-stage.onrender.com", "vibe-studio.tw1.ru",
        "host.docker.internal", "127.0.0.1", "169.254.169.254", "stage.test", "example.com",
    )


if __name__ == "__main__":
    unittest.main()
