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
NAMES = ("stage.test", "demo-a.test", "qa.test")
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
        data = json.dumps({"path": self.path}).encode()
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
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=qa.test",
            "-addext", "subjectAltName=" + ",".join(f"DNS:{name}" for name in NAMES),
            "-keyout", key, "-out", cls.ca,
        ], check=True, capture_output=True)
        for name in NAMES:
            (root / "certs" / f"{name}.pem").write_bytes(cls.ca.read_bytes())
            (root / "certs" / f"{name}-key.pem").write_bytes(key.read_bytes())
        for path in root.rglob("*"):
            path.chmod(0o755 if path.is_dir() else 0o644)
        root.chmod(0o755)

        cls.upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        cls.upstream.daemon_threads = True
        cls.upstream.seen = []
        cls.upstream.release = threading.Event()
        threading.Thread(target=cls.upstream.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.upstream.server_close)
        cls.addClassCleanup(cls.upstream.shutdown)
        cls.addClassCleanup(cls.upstream.release.set)

        cls.container = docker(
            "run", "-d", "--pull", "never", "--label", LABEL,
            "-p", "127.0.0.1::443", "-p", "127.0.0.1::8443", "-p", "127.0.0.1::8444",
            "-e", f"QA_API_PORT={cls.upstream.server_address[1]}",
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
        self.upstream.seen.clear()

    @classmethod
    def connect(cls, sni="qa.test", port=443):
        context = ssl.create_default_context(cafile=cls.ca)
        sock = socket.create_connection(("127.0.0.1", cls.ports[port]), timeout=5)
        connection = http.client.HTTPConnection(sni, timeout=5)
        connection.sock = context.wrap_socket(sock, server_hostname=sni)
        return connection

    @classmethod
    def request(cls, method, path, *, sni="qa.test", host=None, port=443, headers=None, body=None):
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
        response, data = self.request("GET", "/")
        self.assertEqual((response.status, data), (200, PANEL))
        response, _ = self.request("GET", "/missing.js")
        self.assertEqual(response.status, 404)
        self.assertEqual(self.upstream.seen, [])

    def test_api_keeps_path_host_and_origin(self):
        body = '{"login":"a","password":"b"}'
        response, data = self.request("POST", "/api/session?x=1", body=body, headers={
            "Origin": "https://qa.test", "X-Forwarded-For": "203.0.113.9", "X-Forwarded-Proto": "http",
        })
        self.assertEqual((response.status, json.loads(data)), (200, {"path": "/api/session?x=1"}))
        [seen] = self.upstream.seen
        self.assertEqual(seen["method"], "POST")
        self.assertEqual(seen["body"], body)
        self.assertEqual(seen["host"], ["qa.test"])
        self.assertEqual(seen["origin"], ["https://qa.test"])
        self.assertEqual(seen["proto"], ["https"])
        [address] = seen["forwarded_for"]
        self.assertNotIn("203.0.113.9", address)
        self.assertNotIn(",", address)

    def test_events_are_not_buffered(self):
        self.upstream.release.clear()
        connection = self.connect()
        try:
            connection.request("GET", "/api/events", headers={"Accept": "text/event-stream"})
            started = time.monotonic()
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Content-Type"), "text/event-stream")
            self.assertEqual(response.readline(), b"id: 1\n")
            self.assertLess(time.monotonic() - started, 3)
        finally:
            self.upstream.release.set()
            connection.close()

    def test_name_and_host_must_match(self):
        for sni, host in (("qa.test", "stage.test"), ("stage.test", "qa.test"), ("qa.test", "factory.test")):
            with self.subTest(sni=sni, host=host):
                response, _ = self.request("GET", "/api/me", sni=sni, host=host)
                self.assertEqual(response.status, 421)
        self.assertEqual(self.upstream.seen, [])

    def test_chat_ports_do_not_serve_panel(self):
        for port in (8443, 8444):
            with self.subTest(port=port):
                try:
                    response, data = self.request("GET", "/api/me", port=port)
                except (ssl.SSLError, ConnectionError):
                    continue
                self.assertEqual(data, b"")
        self.assertEqual(self.upstream.seen, [])


if __name__ == "__main__":
    unittest.main()
