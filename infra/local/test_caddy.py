import http.client
import json
import re
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
IMAGE = re.search(r"image: (caddy:\S+)", (HERE / "compose.yaml").read_text())[1]
LABEL = "codex.qa-2-9"
NAMES = ("stage.test", "prod.test", "vibe.test")
PANEL = b"<!doctype html><title>QA Studio</title>"


class Upstream(BaseHTTPRequestHandler):
    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def respond(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.seen.append({
            "method": self.command, "path": self.path, "body": body.decode(),
            "host": self.headers.get_all("Host"), "origin": self.headers.get_all("Origin"),
            "forwarded_for": self.headers.get_all("X-Forwarded-For"),
            "proto": self.headers.get_all("X-Forwarded-Proto"),
        })
        if self.path.startswith("/api/events"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b"id: 1\nevent: qa_event\ndata: {}\n\n")
            self.wfile.flush()
            self.server.release.wait(10)
            self.close_connection = True
            return
        data = json.dumps({"app": self.server.app, "path": self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_DELETE = respond

    def log_message(self, *args):
        pass


def docker(*args):
    return subprocess.run(["docker", *args], check=True, capture_output=True, text=True).stdout.strip()


class Caddy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(cls.enterClassContext(tempfile.TemporaryDirectory(dir=HERE)))
        (root / "certs").mkdir()
        (root / "site").mkdir()
        (root / "site" / "index.html").write_bytes(PANEL)
        cls.ca = root / "ca.pem"
        key = root / "key.pem"
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=vibe.test",
            "-addext", "subjectAltName=" + ",".join(f"DNS:{name}" for name in NAMES),
            "-keyout", key, "-out", cls.ca,
        ], check=True, capture_output=True)
        for name in NAMES:
            (root / "certs" / f"{name}.pem").write_bytes(cls.ca.read_bytes())
            (root / "certs" / f"{name}-key.pem").write_bytes(key.read_bytes())
        for path in root.rglob("*"):
            path.chmod(0o755 if path.is_dir() else 0o644)
        root.chmod(0o755)

        cls.seen = []
        cls.release = threading.Event()
        ports = {}
        for app in ("qa", "factory"):
            upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
            upstream.daemon_threads = True
            upstream.app, upstream.seen, upstream.release = app, cls.seen, cls.release
            threading.Thread(target=upstream.serve_forever, daemon=True).start()
            cls.addClassCleanup(upstream.server_close)
            cls.addClassCleanup(upstream.shutdown)
            ports[app] = upstream.server_address[1]
        cls.addClassCleanup(cls.release.set)

        cls.container = docker(
            "run", "-d", "--pull", "never", "--label", LABEL,
            "-p", "127.0.0.1::443", "-p", "127.0.0.1::8443", "-p", "127.0.0.1::8444",
            "-e", f"QA_API_PORT={ports['qa']}", "-e", f"FACTORY_API_PORT={ports['factory']}",
            "-v", f"{HERE / 'Caddyfile'}:/etc/caddy/Caddyfile:ro",
            "-v", f"{root / 'certs'}:/certs:ro", "-v", f"{root / 'site'}:/srv/qa:ro",
            IMAGE,
        )
        cls.addClassCleanup(docker, "rm", "--force", cls.container)
        cls.ports = {
            number: int(docker("port", cls.container, f"{number}/tcp").rsplit(":", 1)[1])
            for number in (443, 8443, 8444)
        }
        deadline = time.monotonic() + 15
        while True:
            try:
                cls.request("GET", "/")
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.2)

    def setUp(self):
        self.seen.clear()

    @classmethod
    def connect(cls, sni="vibe.test", port=443):
        context = ssl.create_default_context(cafile=cls.ca)
        sock = socket.create_connection(("127.0.0.1", cls.ports[port]), timeout=5)
        connection = http.client.HTTPConnection(sni, timeout=5)
        connection.sock = context.wrap_socket(sock, server_hostname=sni)
        return connection

    @classmethod
    def request(cls, method, path, *, sni="vibe.test", host=None, port=443, headers=None, body=None):
        connection = cls.connect(sni, port)
        connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        connection.putheader("Host", host or sni)
        for name, value in (headers or {}).items():
            connection.putheader(name, value)
        if body is not None:
            connection.putheader("Content-Type", "application/json")
            connection.putheader("Content-Length", str(len(body)))
        connection.endheaders(body.encode() if body is not None else None)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response, data

    def test_panel_from_build(self):
        response, data = self.request("GET", "/qa/")
        self.assertEqual((response.status, data), (200, PANEL))
        for path in ("/qa/missing.js", "/index.html", "/api/me", "/qaz/"):
            with self.subTest(path=path):
                response, _ = self.request("GET", path)
                self.assertEqual(response.status, 404)
        self.assertEqual(self.seen, [])

    def test_panel_address_without_slash(self):
        for path, location in (("/", "/factory/"), ("/qa", "/qa/"), ("/factory", "/factory/")):
            with self.subTest(path=path):
                response, _ = self.request("GET", path)
                self.assertEqual((response.status, response.getheader("Location")), (302, location))
        self.assertEqual(self.seen, [])

    def test_api_gets_path_without_prefix(self):
        body = '{"login":"a","password":"b"}'
        for app in ("qa", "factory"):
            with self.subTest(app=app):
                self.seen.clear()
                response, data = self.request("POST", f"/{app}/api/session?x=1", body=body, headers={
                    "Origin": "https://vibe.test", "X-Forwarded-For": "203.0.113.9", "X-Forwarded-Proto": "http",
                })
                self.assertEqual((response.status, json.loads(data)), (200, {"app": app, "path": "/api/session?x=1"}))
                [seen] = self.seen
                self.assertEqual(seen["method"], "POST")
                self.assertEqual(seen["body"], body)
                self.assertEqual(seen["host"], ["vibe.test"])
                self.assertEqual(seen["origin"], ["https://vibe.test"])
                self.assertEqual(seen["proto"], ["https"])
                [address] = seen["forwarded_for"]
                self.assertNotIn("203.0.113.9", address)
                self.assertNotIn(",", address)

    def test_factory_serves_its_panel(self):
        for path in ("/", "/assets/index.js"):
            with self.subTest(path=path):
                response, data = self.request("GET", f"/factory{path}")
                self.assertEqual((response.status, json.loads(data)), (200, {"app": "factory", "path": path}))

    def test_events_are_not_buffered(self):
        for app in ("qa", "factory"):
            with self.subTest(app=app):
                self.release.clear()
                connection = self.connect()
                try:
                    connection.request("GET", f"/{app}/api/events", headers={"Accept": "text/event-stream"})
                    started = time.monotonic()
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.getheader("Content-Type"), "text/event-stream")
                    self.assertEqual(response.readline(), b"id: 1\n")
                    self.assertLess(time.monotonic() - started, 3)
                finally:
                    self.release.set()
                    connection.close()

    def test_name_and_host_must_match(self):
        for sni, host in (("vibe.test", "stage.test"), ("stage.test", "vibe.test"), ("vibe.test", "qa.test")):
            with self.subTest(sni=sni, host=host):
                response, _ = self.request("GET", "/qa/api/me", sni=sni, host=host)
                self.assertEqual(response.status, 421)
        self.assertEqual(self.seen, [])

    def test_chat_ports_do_not_serve_panel(self):
        for port in (8443, 8444):
            with self.subTest(port=port):
                try:
                    response, data = self.request("GET", "/qa/api/me", port=port)
                except (ssl.SSLError, ConnectionError):
                    continue
                self.assertEqual(data, b"")
        self.assertEqual(self.seen, [])


if __name__ == "__main__":
    unittest.main()
