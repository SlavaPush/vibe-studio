import contextlib
import http.server
import io
import json
import os
import pty
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import test_registry as registry
from test_registry import PASSWORDS, ROOT, account, connect, create_test_record, events_after, finish, last_event_id, run

sys.path.insert(0, str(ROOT / "access" / "admin"))
import admin
from access import passwords

ADMIN = ROOT / "access" / "admin" / "admin.py"
PASSWORD_LINE = rf"[{passwords.ALPHABET}]{{{passwords.PASSWORD_LENGTH}}}"
ALLOWED_FUNCTIONS = {
    "access.admin_list",
    "access.admin_create",
    "access.admin_reset",
    "access.admin_set_state",
    "access.admin_log",
    "access.admin_set_paid",
    "access.paid_operations_allowed",
    "environments.current",
    "environments.register",
}
TABLES = r"(access\.(accounts|applications|events|settings|migrations)|environments\.versions)\b"


def setUpModule():
    registry.setUpModule()


def admin_url(password=None, port=None):
    password = password or PASSWORDS["registry_admin"]
    return f"postgresql://registry_admin:{password}@127.0.0.1:{port or registry.STAND['port']}/vibe"


def child_env(url=None, extra=None):
    return {**os.environ, "REGISTRY_ADMIN_URL": url or admin_url(), "PYTHONUTF8": "1", **(extra or {})}


def account_id(login):
    rows = run("registry_owner", "SELECT id FROM access.accounts WHERE login = %s", (login,))
    return rows[0][0] if rows else None


def stored_hash(login):
    return run("registry_owner", "SELECT password_hash FROM access.accounts WHERE login = %s", (login,))[0][0]


def versions_count():
    return run("registry_owner", "SELECT count(*) FROM environments.versions")[0][0]


def free_port():
    with socket.create_server(("127.0.0.1", 0)) as free:
        return free.getsockname()[1]


class AdminCase(unittest.TestCase):
    def assertHidden(self, text, url):
        for secret in (PASSWORDS["registry_admin"], "postgresql://", "$scrypt$", url):
            self.assertNotIn(secret, text)

    def admin(self, *args, code=0, input="", url=None, extra=None, command=None):
        url = url or admin_url()
        done = subprocess.run(
            command or [sys.executable, str(ADMIN), *args],
            input=input,
            capture_output=True,
            text=True,
            env=child_env(url, extra),
            timeout=60,
        )
        self.assertHidden(done.stdout + done.stderr, url)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done

    def admin_tty(self, *args):
        master, replica = pty.openpty()
        process = subprocess.Popen(
            [sys.executable, str(ADMIN), *args],
            stdin=subprocess.DEVNULL,
            stdout=replica,
            stderr=subprocess.PIPE,
            env=child_env(),
        )
        os.close(replica)
        chunks = []
        while True:
            try:
                chunk = os.read(master, 4096)
            except OSError:
                break
            if not chunk:
                break
            chunks.append(chunk)
        os.close(master)
        stderr = process.stderr.read().decode()
        process.stderr.close()
        self.assertEqual(process.wait(timeout=60), 0, stderr)
        stdout = b"".join(chunks).decode().replace("\r\n", "\n")
        self.assertHidden(stdout + stderr, admin_url())
        return stdout, stderr


class Create(AdminCase):
    def test_password_shown_once(self):
        login = registry.new_login()
        stdout, stderr = self.admin_tty("create", login.upper())
        self.assertRegex(stdout, rf"\A{PASSWORD_LINE}\n\Z")
        password = stdout.strip()
        self.assertEqual((stdout + stderr).count(password), 1)
        self.assertIn("База: локальная, 127.0.0.1", stderr)
        [(found_id, found_hash, version)] = run("chat_stage", "SELECT * FROM access.login_lookup(%s)", (login,))
        self.assertTrue(passwords.verify_password(password, found_hash))
        self.assertEqual(version, 1)
        self.assertEqual(finish("factory", found_id, 1, True)[0][-1], login)

    def test_name_and_redirect(self):
        login = registry.new_login()
        done = self.admin("create", login, "--name", "Мария Иванова", "--allow-redirect")
        self.assertRegex(done.stdout, rf"\A{PASSWORD_LINE}\n\Z")
        self.assertNotIn(done.stdout.strip(), done.stderr)
        [(found_id, found_hash, _)] = run("factory", "SELECT * FROM access.login_lookup(%s)", (login,))
        self.assertTrue(passwords.verify_password(done.stdout.strip(), found_hash))
        self.assertEqual(finish("factory", found_id, 1, True)[0][-1], "Мария Иванова")

    def test_refusals(self):
        taken, _ = registry.create_participant()
        last = last_event_id()
        cases = [
            (("create", taken, "--allow-redirect"), 5, taken),
            (("create", "A!", "--allow-redirect"), 2, "a!"),
            (("create", "test-0123456789abcdef", "--allow-redirect"), 2, "test-0123456789abcdef"),
            (("create", registry.new_login(), "--name", "я" * 65, "--allow-redirect"), 2, None),
            (("create", registry.new_login(), "--name", "", "--allow-redirect"), 2, None),
            (("create", registry.new_login()), 9, None),
        ]
        for args, code, login in cases:
            with self.subTest(args):
                done = self.admin(*args, code=code)
                self.assertEqual(done.stdout, "")
                self.assertRegex(done.stderr, "[А-Яа-я]")
                self.assertNotRegex(done.stderr, PASSWORD_LINE)
                if login is None:
                    self.assertIsNone(account_id(args[1]))
        self.assertEqual(events_after(last), [])


class Reset(AdminCase):
    def test_reset(self):
        login, participant = registry.create_participant()
        stdout, stderr = self.admin_tty("reset", login)
        password = stdout.strip()
        self.assertRegex(stdout, rf"\A{PASSWORD_LINE}\n\Z")
        self.assertEqual((stdout + stderr).count(password), 1)
        self.assertEqual(account(participant), ("active", 2, 0))
        new_hash = stored_hash(login)
        self.assertTrue(passwords.verify_password(password, new_hash))
        self.assertFalse(passwords.verify_password(registry.EXAMPLES["verify"][0]["password"], new_hash))
        last = last_event_id()
        done = self.admin("reset", login, "--allow-redirect")
        self.assertRegex(done.stdout, rf"\A{PASSWORD_LINE}\n\Z")
        self.assertFalse(passwords.verify_password(password, stored_hash(login)))
        self.assertEqual(account(participant), ("active", 3, 0))
        self.assertEqual(events_after(last), [("admin", None, "reset", participant, "ok", None)])

    def test_reset_suspended(self):
        login, participant = registry.create_participant()
        registry.set_state(login, "suspend")
        last = last_event_id()
        password = self.admin("reset", login, "--allow-redirect").stdout.strip()
        self.assertTrue(passwords.verify_password(password, stored_hash(login)))
        self.assertEqual(account(participant), ("suspended", 3, 1))
        self.assertEqual(events_after(last), [("admin", None, "reset", participant, "ok", None)])

    def test_refusals(self):
        login, participant = registry.create_participant()
        before = stored_hash(login)
        last = last_event_id()
        self.admin("reset", login, code=9)
        self.admin("reset", "nobody-here", "--allow-redirect", code=3)
        self.admin("reset", "!!", "--allow-redirect", code=2)
        self.assertEqual(stored_hash(login), before)
        self.assertEqual(account(participant), ("active", 1, 0))
        self.assertEqual(events_after(last), [])
        registry.set_state(login, "revoke")
        done = self.admin("reset", login, "--allow-redirect", code=4)
        self.assertEqual(done.stdout, "")
        self.assertEqual(stored_hash(login), before)


class States(AdminCase):
    def revoke(self, login, code=0, answer=None):
        return self.admin("revoke", login, input=(login if answer is None else answer) + "\n", code=code)

    def test_transitions(self):
        login, participant = registry.create_participant()
        last = last_event_id()
        self.admin("suspend", login)
        self.assertEqual(account(participant), ("suspended", 2, 1))
        self.admin("suspend", login, code=4)
        self.admin("resume", login)
        self.assertEqual(account(participant), ("active", 2, 1))
        self.admin("resume", login, code=4)
        self.revoke(login)
        self.assertEqual(account(participant), ("revoked", 3, 2))
        for action in ("suspend", "resume"):
            self.admin(action, login, code=4)
        self.revoke(login, code=4)
        self.assertEqual(account(participant), ("revoked", 3, 2))
        self.assertEqual(
            events_after(last),
            [("admin", None, event, participant, "ok", None) for event in ("suspend", "resume", "revoke")],
        )

    def test_revoke_suspended(self):
        login, participant = registry.create_participant()
        self.admin("suspend", login)
        done = self.revoke(login, answer="  " + login + "  ")
        self.assertIn("Повторите логин:", done.stderr)
        self.assertEqual(account(participant), ("revoked", 3, 2))

    def test_revoke_confirmation(self):
        login, participant = registry.create_participant()
        last = last_event_id()
        closed = ["/bin/sh", "-c", 'exec "$@" <&-', "sh", sys.executable, str(ADMIN), "revoke", login]
        cases = {
            "empty": dict(input="\n"),
            "end of input": dict(input=""),
            "closed": dict(command=closed),
            "other": dict(input=login + "x\n"),
        }
        for name, options in cases.items():
            with self.subTest(name):
                done = self.admin("revoke", login, code=6, **options)
                self.assertNotIn("База:", done.stderr)
        self.assertEqual(account(participant), ("active", 1, 0))
        self.assertEqual(events_after(last), [])

    def test_not_found(self):
        test_login, test_id = create_test_record("stage")
        last = last_event_id()
        for login in ("nobody-here", test_login):
            for action in ("suspend", "resume"):
                with self.subTest(login=login, action=action):
                    self.admin(action, login, code=3)
            self.revoke(login, code=3)
            self.admin("reset", login, "--allow-redirect", code=3)
        self.assertEqual(account(test_id), ("active", 1, 0))
        self.assertEqual(events_after(last), [])


def rows_of(text):
    return [re.split(r" {2,}", line) for line in text.splitlines()[1:]]


def set_event_time(after, at):
    run("registry_owner", "UPDATE access.events SET at = %s WHERE id > %s", (at, after))


class ListAndLog(AdminCase):
    def test_list(self):
        first, first_id = registry.create_participant(registry.new_login("aaa"), "Первый")
        second, second_id = registry.create_participant(registry.new_login("zzz"))
        test_login, test_id = create_test_record("stage")
        run("registry_owner", "UPDATE access.accounts SET created_at = '2025-06-01 08:00:00+00' WHERE id = %s", (first_id,))
        expected = []
        for number, role in enumerate(("chat_stage", "chat_demo_a", "factory", "qa_api"), 1):
            for at in (f"2026-01-01 10:0{number}:0{number}+00", "2025-12-31 09:00:00+00"):
                last = last_event_id()
                finish(role, first_id, 1, True)
                set_event_time(last, at)
            expected.append(f"2026-01-01 10:0{number}:0{number}")
        last = last_event_id()
        finish("factory", first_id, 1, False)
        set_event_time(last, "2027-01-01 00:00:00+00")
        finish("qa_api", second_id, 1, False)
        finish("chat_stage", test_id, 1, True)
        registry.set_state(second, "suspend")
        done = self.admin("list")
        self.assertEqual(done.stdout.splitlines()[0].split(), [
            "логин", "имя", "состояние", "создана", "chat", "stage", "chat", "demo-a", "factory", "qa",
        ])
        listed = {row[0]: row for row in rows_of(done.stdout)}
        self.assertNotIn(test_login, listed)
        self.assertEqual(list(listed), sorted(listed))
        self.assertEqual(listed[first], [first, "Первый", "active", "2025-06-01 08:00:00", *expected])
        self.assertEqual(listed[second][1:3], [second, "suspended"])
        self.assertEqual(listed[second][4:], ["—"] * 4)

    def test_log(self):
        login, participant = registry.create_participant()
        finish("chat_stage", participant, 1, True)
        finish("factory", participant, 1, False)
        run("chat_stage", "SELECT access.record_logout(%s)", (participant,))
        rows = rows_of(self.admin("log", login).stdout)
        self.assertEqual(
            [row[2:] for row in rows],
            [
                ["chat", "stage", "logout", login, "ok", "—"],
                ["factory", "—", "login_denied", login, "denied", "wrong_password"],
                ["chat", "stage", "login", login, "ok", "—"],
                ["admin", "—", "create", login, "ok", "—"],
            ],
        )
        ids = [int(row[0]) for row in rows]
        self.assertEqual(ids, sorted(ids, reverse=True))
        test_login, test_id = create_test_record("stage")
        finish("chat_stage", test_id, 1, True)
        self.assertEqual(rows_of(self.admin("log", test_login).stdout), [])
        self.assertEqual(
            [row[4:6] for row in rows_of(self.admin("log", test_login, "--tests").stdout)],
            [["login", test_login], ["create", test_login]],
        )
        latest = rows_of(self.admin("log", "--tests", "--limit", "1").stdout)
        self.assertEqual([int(row[0]) for row in latest], [last_event_id()])
        self.assertNotIn(test_login, self.admin("log", "--limit", "1000").stdout)
        for value in ("0", "1001", "2147483648", "-1", "x"):
            with self.subTest(value):
                done = self.admin("log", "--limit", value, code=2)
                self.assertNotIn("База:", done.stderr)
        self.admin("log", "!!", code=2)


class Paid(AdminCase):
    def test_paid(self):
        run("registry_admin", "SELECT access.admin_set_paid(true)")
        last = last_event_id()
        self.assertEqual(self.admin("paid").stdout, "Платные операции разрешены.\n")
        self.assertIn("остановлены", self.admin("paid", "stop").stderr)
        self.assertIn("уже были остановлены", self.admin("paid", "stop").stderr)
        self.assertEqual(self.admin("paid").stdout, "Платные операции остановлены.\n")
        self.assertEqual(run("qa_runner", "SELECT access.paid_operations_allowed()"), [(False,)])
        self.assertIn("разрешены", self.admin("paid", "allow").stderr)
        self.admin("paid", "pause", code=2)
        self.assertEqual(
            events_after(last), [("admin", None, event, None, "ok", None) for event in ("paid_stop", "paid_allow")]
        )


class VersionHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.paths.append(self.path)
        status, body, headers = self.server.replies.get(self.path, (404, b"", {}))
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Env(AdminCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.ca_file = Path(directory.name) / "cert.pem"
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=test",
                "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", cls.ca_file.with_suffix(".key"), "-out", cls.ca_file,
            ],
            check=True,
            capture_output=True,
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cls.ca_file, cls.ca_file.with_suffix(".key"))
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), VersionHandler)
        cls.server.socket = context.wrap_socket(cls.server.socket, server_side=True)
        cls.url = f"https://127.0.0.1:{cls.server.server_address[1]}"
        thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.server.shutdown)

    def reply(self, commit, status=200, body=None, headers=None, path="/api/version", others=None):
        body = body or json.dumps({"version": "x", "commit": commit, "instance": "i"}).encode()
        self.server.replies = {path: (status, body, headers or {}), **(others or {})}
        self.server.paths = []

    def env(self, *args, code=0):
        return self.admin("env", *args, "--ca-file", str(self.ca_file), code=code)

    def test_register(self):
        sha, base = registry.sha(), registry.sha()
        self.reply(sha)
        done = self.env("stage", self.url, sha)
        self.assertRegex(done.stdout, r"\Astage: версия [0-9]+\n\Z")
        version = int(done.stdout.split()[-1])
        done = self.env("demo-a", self.url, sha, "--base", base)
        demo_version = int(done.stdout.split()[-1])
        current = self.admin("env").stdout
        self.assertRegex(current, rf"stage +{version} +{re.escape(self.url)} +{sha} ")
        self.assertRegex(current, rf"demo-a +{demo_version} +{re.escape(self.url)} +{sha} +{base} +register ")
        rows = run(
            "registry_owner",
            "SELECT environment, url, commit_sha, base_sha, change, source FROM environments.versions"
            " WHERE commit_sha = %s ORDER BY environment",
            (sha,),
        )
        self.assertEqual(rows[0], ("demo-a", self.url, sha, base, "register", "admin"))
        self.assertEqual(rows[1][:3], ("stage", self.url, sha))

    def test_factory_waits_for_stage(self):
        sha = registry.sha()
        self.reply(sha)
        request = registry.request_release("rel_busy")
        try:
            done = self.env("stage", self.url, sha, code=4)
            self.assertIn("Фабрика", done.stderr)
            self.assertIn("stage", done.stderr)
            self.assertNotIn(sha, self.admin("env").stdout)
        finally:
            registry.finish_release(request)
        self.env("stage", self.url, sha)

    def test_refusals(self):
        sha = registry.sha()
        before = versions_count()
        self.reply(registry.sha())
        done = self.env("stage", self.url, sha, code=7)
        self.assertIn("ожидался", done.stderr)
        self.reply(None)
        self.assertIn("null", self.env("stage", self.url, sha, code=7).stderr)
        self.reply(sha, body=b"<html>")
        self.env("stage", self.url, sha, code=7)
        self.reply("\x1b[31m", body=json.dumps({"commit": "\x1b[31m"}).encode())
        self.assertNotIn("\x1b", self.env("stage", self.url, sha, code=7).stderr)
        moved = (200, json.dumps({"commit": sha}).encode(), {})
        self.reply(sha, status=302, headers={"Location": "/moved"}, others={"/moved": moved})
        self.env("stage", self.url, sha, code=7)
        self.assertEqual(self.server.paths, ["/api/version"])
        self.reply(sha, path="/other")
        self.env("stage", self.url, sha, code=7)
        self.reply(None, body=json.dumps({"commit": sha}).encode().ljust(64 * 1024) + b"x")
        self.assertIn("64 КиБ", self.env("stage", self.url, sha, code=7).stderr)
        self.reply(sha, status=500)
        self.env("stage", self.url, sha, code=7)
        self.reply(sha)
        self.env("stage", f"https://127.0.0.1:{free_port()}", sha, code=7)
        done = self.admin("env", "stage", self.url, sha, code=7)
        self.assertIn("TLS", done.stderr)
        for args in (
            ("demo-a", self.url, sha),
            ("stage", self.url.replace("https", "http"), sha),
            ("stage", self.url + "/path", sha),
            ("stage", self.url, sha.upper()),
            ("stage", self.url, sha[:7]),
            ("stage", self.url, sha, "--base", sha),
            ("prod", self.url, sha),
            ("stage", self.url),
        ):
            with self.subTest(args):
                done = self.env(*args, code=2)
                self.assertNotIn("База:", done.stderr)
        self.admin("env", "stage", self.url, sha, "--ca-file", str(self.ca_file.with_name("missing.pem")), code=2)
        self.assertEqual(versions_count(), before)


class Connection(AdminCase):
    def run_main(self, args, environ, env_file):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict(os.environ, environ, clear=True),
            mock.patch.object(admin, "ENV_FILE", env_file),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = admin.main(args)
        self.assertHidden(stdout.getvalue() + stderr.getvalue(), admin_url())
        return code, stdout.getvalue(), stderr.getvalue()

    def test_setting_sources(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env_file = Path(directory.name) / ".env"
        code, stdout, stderr = self.run_main(["paid"], {}, env_file)
        self.assertEqual((code, stdout), (8, ""))
        self.assertIn(str(env_file), stderr)
        env_file.write_text(f"OTHER=1\nREGISTRY_ADMIN_URL={admin_url()}\n")
        self.assertEqual(self.run_main(["paid"], {}, env_file)[0], 0)
        wrong = admin_url(password=secrets.token_hex(8))
        self.assertEqual(self.run_main(["paid"], {"REGISTRY_ADMIN_URL": wrong}, env_file)[0], 8)
        env_file.write_text(f"REGISTRY_ADMIN_URL={wrong}\n")
        self.assertEqual(self.run_main(["paid"], {"REGISTRY_ADMIN_URL": admin_url()}, env_file)[0], 0)
        env_file.write_text(f"REGISTRY_ADMIN_URL={admin_url()}\n")
        code, stdout, stderr = self.run_main(["paid"], {"REGISTRY_ADMIN_URL": ""}, env_file)
        self.assertEqual((code, stdout), (8, ""))
        self.assertNotIn("База:", stderr)

    def test_failures(self):
        wrong = secrets.token_hex(8)
        parts = ["x" + secrets.token_hex(4) for _ in range(3)]
        cases = {
            "wrong password": admin_url(password=wrong),
            "closed port": admin_url(port=free_port()),
            "not parsed": f"host=127.0.0.1 password={wrong} port",
            "service": f"service=vibe host=127.0.0.1 password={wrong}",
            "no host": f"hostaddr=127.0.0.1 password={wrong}",
            "unescaped": f"postgresql://registry_admin:{parts[0]}/{parts[1]}@{parts[2]}@127.0.0.1:1/vibe",
            "external without TLS": (
                f"host=db.example.test hostaddr=127.0.0.1 port={registry.STAND['port']}"
                f" dbname=vibe user=registry_admin password={PASSWORDS['registry_admin']}"
            ),
        }
        for name, url in cases.items():
            with self.subTest(name):
                done = self.admin("list", url=url, code=8)
                text = done.stdout + done.stderr
                for secret in (wrong, *parts):
                    self.assertNotIn(secret, text)
                self.assertEqual(done.stdout, "")
                self.assertRegex(done.stderr, "[А-Яа-я]")
        self.assertIn("База: внешняя, TLS с проверкой сертификата", done.stderr)

    def test_other_role(self):
        for role in ("chat_stage", "qa_runner"):
            with self.subTest(role):
                url = f"postgresql://{role}:{PASSWORDS[role]}@127.0.0.1:{registry.STAND['port']}/vibe"
                done = self.admin("paid", url=url, code=8)
                self.assertEqual(done.stdout, "")
                self.assertNotIn(PASSWORDS[role], done.stderr)
                self.assertIn("registry_admin", done.stderr)

    def test_libpq_environment_ignored(self):
        done = self.admin("list", extra={"PGHOSTADDR": "192.0.2.1", "PGSSLMODE": "require", "PGPORT": "1"})
        self.assertIn("База: локальная, 127.0.0.1", done.stderr)

    def test_params(self):
        params, local = admin.connection_params("postgresql://registry_admin:p@localhost:5/vibe?sslmode=require")
        self.assertTrue(local)
        self.assertEqual((params["hostaddr"], params["sslmode"]), ("127.0.0.1", "disable"))
        self.assertEqual(admin.connection_params("host=::1 user=registry_admin")[0]["hostaddr"], "::1")
        for url in (
            "host=localhost hostaddr=192.0.2.1",
            "host=127.0.0.1,localhost",
            "host=db.example.test",
            "host=db.example.test sslmode=verify-full sslrootcert=/ca.pem",
            "host=db.example.test gssencmode=prefer",
            "host=db.example.test gssencmode=require",
        ):
            with self.subTest(url):
                params, local = admin.connection_params(url + " user=registry_admin")
                self.assertFalse(local)
                self.assertEqual((params["sslmode"], params["gssencmode"]), ("verify-full", "disable"))
                self.assertEqual(params["sslrootcert"], "/ca.pem" if "ca.pem" in url else "system")
                self.assertEqual((params["connect_timeout"], params["application_name"]), ("10", "vibe-admin"))
        params, local = admin.connection_params("host=pooler.example.test user=registry_admin.abcdef")
        self.assertEqual(params["user"], "registry_admin.abcdef")
        for url in (
            "host=db.example.test sslmode=disable user=registry_admin",
            "host=db.example.test sslmode=require user=registry_admin",
            "host=localhost service=x user=registry_admin",
            "host=localhost",
            "host=localhost user=chat_stage",
            "host=localhost user=registry_admin_x",
            "host=localhost user=registry_admin.abcdef",
            "host=pooler.example.test user=qa_runner.abcdef",
            "host=pooler.example.test user=registry_admin.",
            "host=pooler.example.test user=registry_admin.abc.def",
            "host=pooler.example.test user=registry_admin.ABC",
        ):
            with self.subTest(url):
                with self.assertRaises(admin.Fail) as caught:
                    admin.connection_params(url)
                self.assertEqual(caught.exception.code, 8)


class Process(AdminCase):
    def test_no_listening_socket(self):
        login, participant = registry.create_participant()
        with connect("registry_owner") as conn, conn.transaction():
            conn.execute("SELECT 1 FROM access.accounts WHERE id = %s FOR UPDATE", (participant,))
            process = subprocess.Popen(
                [sys.executable, str(ADMIN), "suspend", login],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=child_env(),
            )
            self.addCleanup(process.kill)
            deadline = time.monotonic() + 30
            while not run(
                "postgres",
                "SELECT 1 FROM pg_stat_activity WHERE application_name = 'vibe-admin' AND wait_event_type = 'Lock'",
            ):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.1)
            lsof = shutil.which("lsof") or "/usr/sbin/lsof"
            listening = subprocess.run(
                [lsof, "-a", "-p", str(process.pid), "-iTCP", "-sTCP:LISTEN", "-n", "-P"], capture_output=True, text=True
            )
            connected = subprocess.run(
                [lsof, "-a", "-p", str(process.pid), "-iTCP", "-sTCP:ESTABLISHED", "-n", "-P"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(listening.stdout, "")
            self.assertEqual(connected.stdout.count(f"->127.0.0.1:{registry.STAND['port']}"), 1, connected.stdout)
        stdout, stderr = process.communicate(timeout=30)
        self.assertEqual(process.returncode, 0, stderr)
        self.assertEqual(account(participant), ("suspended", 2, 1))

    def test_only_registry_functions(self):
        for name, query in admin.QUERIES.items():
            with self.subTest(name):
                self.assertTrue(set(re.findall(r"\b[a-z_]+\.[a-z_]+(?=\()", query)) <= ALLOWED_FUNCTIONS, query)
                self.assertRegex(query, r"\b(access|environments)\.[a-z_]+\(")
                self.assertNotRegex(query, TABLES)

    def test_lock_file(self):
        done = subprocess.run(
            ["uv", "lock", "--script", str(ADMIN), "--check", "--offline"], capture_output=True, text=True
        )
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_journal_has_no_secrets(self):
        login = registry.new_login()
        created = self.admin("create", login, "--allow-redirect").stdout.strip()
        changed = self.admin("reset", login, "--allow-redirect").stdout.strip()
        rows = run("registry_owner", "SELECT * FROM access.events")
        text = " ".join(str(value) for row in rows for value in row)
        for secret in (created, changed, stored_hash(login), "$scrypt$", PASSWORDS["registry_admin"]):
            self.assertNotIn(secret, text)


if __name__ == "__main__":
    unittest.main()
