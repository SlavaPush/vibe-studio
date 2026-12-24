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


class TLSServerTest(ServerTest):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.certificate = cls.create_certificate(Path(directory.name) / "server")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cls.certificate, cls.certificate.with_suffix(".key"))
        cls.server.socket = context.wrap_socket(cls.server.socket, server_side=True)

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


class VersionTest(TLSServerTest):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        other = cls.create_certificate(cls.certificate.with_name("other"))
        cls.opener, cls.other_opener = run_attempt.make_opener(cls.certificate), run_attempt.make_opener(other)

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


def vector(data, size=2):
    return len(data).to_bytes(size, "big") + data


def server_name(*names, kind=0):
    return b"\0\0" + vector(vector(b"".join(bytes([kind]) + vector(name.encode()) for name in names)))


def client_hello(*extensions):
    body = b"\3\3" + bytes(32) + vector(bytes(32), 1) + vector(b"\x13\1") + vector(b"\0", 1) + vector(b"".join(extensions))
    return b"\1" + vector(body, 3)


def records(message, size=16384):
    return b"".join(b"\x16\3\1" + vector(message[i:i + size]) for i in range(0, len(message), size))


class ProxyTest(TLSServerTest):
    host = "stage.test"
    denied = ("prod.test", "example.com")

    def setUp(self):
        self.start_proxy(self.target)

    def start_proxy(self, upstream, **env):
        with socket.create_server(("127.0.0.1", 0)) as free:
            self.port = free.getsockname()[1]
        process = subprocess.Popen(
            ["node", str(run_attempt.HERE / "proxy.mjs")],
            env={
                "PATH": os.environ["PATH"],
                "TARGET": f"{self.host}:443",
                "UPSTREAM": upstream,
                "PORT": str(self.port),
                **env,
            },
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        timer = threading.Timer(30, process.kill)
        self.addCleanup(timer.cancel)
        timer.start()
        self.assertEqual(process.stdout.readline(), "ready\n")
        self.log = process.stdout

    def capture(self, *parts, close=False):
        with socket.create_server(("127.0.0.1", 0)) as server:
            server.settimeout(5)
            self.start_proxy(f"127.0.0.1:{server.getsockname()[1]}")
            with socket.create_connection(("127.0.0.1", self.port), timeout=20) as client:
                client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                client.sendall(f"CONNECT {self.host}:443 HTTP/1.1\r\nHost: {self.host}:443\r\n\r\n".encode())
                with server.accept()[0] as upstream, client.makefile("rb") as answer:
                    upstream.settimeout(20)
                    self.assertEqual(answer.readline(), b"HTTP/1.1 200 Connection Established\r\n")
                    self.assertEqual(answer.readline(), b"\r\n")
                    for part in parts:
                        client.sendall(part)
                    if close:
                        client.shutdown(socket.SHUT_WR)
                    self.assertTrue(json.loads(self.log.readline())["allowed"])
                    entry = json.loads(self.log.readline())
                    if entry["allowed"]:
                        client.shutdown(socket.SHUT_WR)
                    received = b""
                    while chunk := upstream.recv(65536):
                        received += chunk
                    if not entry["allowed"]:
                        try:
                            self.assertEqual(answer.read(), b"")
                        except ConnectionResetError:
                            pass
                    return entry["allowed"], entry["servername"], received

    def test_gateway(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as root, socket.create_server(("127.0.0.1", 0)) as tcp, \
                socket.socket(socket.AF_UNIX) as unix:
            unix.bind(f"{root}/gateway.sock")
            unix.listen()
            for server, address in ((tcp, f"127.0.0.1:{tcp.getsockname()[1]}"), (unix, f"{root}/gateway.sock")):
                with self.subTest(address), socket.create_server(("127.0.0.1", 0)) as free:
                    port = free.getsockname()[1]
                    free.close()
                    server.settimeout(5)
                    self.start_proxy(self.target, GATEWAY=address, GATEWAY_PORT=str(port))
                    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
                        client.sendall(b"POST /v1/messages")
                        with server.accept()[0] as upstream:
                            self.assertEqual(upstream.recv(100), b"POST /v1/messages")
                            upstream.sendall(b"HTTP/1.1 200 OK")
                        self.assertEqual(client.recv(100), b"HTTP/1.1 200 OK")
                        self.assertEqual(client.recv(100), b"")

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
        connection = self.tunnel(self.host)
        connection.request("GET", "/version")
        self.assertEqual(json.loads(connection.getresponse().read()), version())

    def tunnel(self, servername):
        context = ssl.create_default_context(cafile=self.certificate)
        context.check_hostname = False
        connection = self.connect()
        connection.set_tunnel(self.host, 443)
        connection.connect()
        connection.sock = context.wrap_socket(connection.sock, server_hostname=servername)
        return connection

    def test_tls_client_denied(self):
        for servername in (*self.denied, None):
            with self.subTest(servername), self.assertRaises(OSError):
                self.tunnel(servername)

    def test_servername_allowed(self):
        hello = client_hello(b"\x0a\x0a" + vector(b""), server_name(self.host), b"\0\x15" + vector(bytes(1500)))
        whole = records(hello)
        for name, parts in {
            "целиком": [whole],
            "с данными после ClientHello": [whole + b"\x14\3\3\0\1\1"],
            "по одному байту": [whole[i:i + 1] for i in range(200)] + [whole[200:]],
            "несколько записей TLS": [records(hello, 100)],
            "записи по одному байту": [records(hello[:300], 1) + records(hello[300:])],
        }.items():
            with self.subTest(name):
                self.assertEqual(self.capture(*parts), (True, self.host, b"".join(parts)))
        upper = records(client_hello(server_name(self.host.upper())))
        self.assertEqual(self.capture(upper), (True, self.host, upper))

    def test_servername_denied(self):
        for name in (*self.denied, f"{self.host}.", f"x.{self.host}", f"{self.host}.example.com", f"{self.host}\0", ""):
            for size in (16384, 50):
                with self.subTest(name, size=size):
                    self.assertEqual(self.capture(records(client_hello(server_name(name)), size)), (False, name, b""))

    def test_damaged_hello_denied(self):
        own, other = server_name(self.host), server_name(self.denied[0])
        hello = client_hello(own)
        whole = records(hello)
        for name, data in {
            "нет SNI": records(client_hello(b"\x0a\x0a" + vector(b""))),
            "нет расширений": records(b"\1" + vector(hello[4:-len(own) - 2], 3)),
            "два расширения SNI": records(client_hello(own, other)),
            "два расширения SNI, своё последнее": records(client_hello(other, own)),
            "два имени": records(client_hello(server_name(self.host, self.denied[0]))),
            "другой тип имени": records(client_hello(server_name(self.host, kind=1))),
            "пустой список имён": records(client_hello(b"\0\0" + vector(vector(b"")))),
            "лишний байт в расширении": records(client_hello(b"\0\0" + vector(own[4:] + b"\0"))),
            "лишний байт после расширений": records(b"\1" + vector(hello[4:] + b"\0", 3)),
            "лишний байт после ClientHello": records(hello + b"\0"),
            "длина имени больше данных": whole[:-len(self.host) - 1] + b"\xff" + whole[-len(self.host):],
            "другое сообщение TLS": records(b"\2" + hello[1:]),
            "другой тип записи": b"\x17" + whole[1:],
            "запись нулевой длины": b"\x16\3\1\0\0" + whole,
            "ClientHello больше предела": records(client_hello(own, b"\0\x15" + vector(bytes(20000)))),
            "HTTP": f"GET /version HTTP/1.1\r\nHost: {self.host}\r\n\r\n".encode(),
            "SSH": b"SSH-2.0-test\r\n",
        }.items():
            with self.subTest(name):
                self.assertEqual(self.capture(data), (False, None, b""))

    def test_incomplete_hello_denied(self):
        whole = records(client_hello(server_name(self.host)))
        for name, parts, close in (("закрыто клиентом", [whole[:-1]], True), ("нет данных", [], True),
                                   ("истекло время", [whole[:-1]], False)):
            with self.subTest(name):
                self.assertEqual(self.capture(*parts, close=close), (False, None, b""))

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
        "vibe-chat-prod.onrender.com", "other.onrender.com", "x.vibe-chat-stage.onrender.com", "vibe-studio.twc1.net",
        "host.docker.internal", "127.0.0.1", "169.254.169.254", "stage.test", "example.com",
    )


if __name__ == "__main__":
    unittest.main()
