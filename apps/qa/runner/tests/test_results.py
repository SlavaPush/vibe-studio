import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path

from apps.qa.runner import checks, files
from infra.local.test_run_attempt import SHA_A, playwright_report, playwright_test, version


class Reports(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "report.json"

    def test_valid_reports(self):
        self.path.write_text(json.dumps(playwright_report()))
        smoke = checks.read_report(self.path)
        self.assertEqual((smoke["playwright"], smoke["chromium"], smoke["versions"]), ("1.64.1", "156.0", [version()]))
        self.assertEqual(checks.judge(SHA_A, [version()], [], smoke, 0), ("passed", []))
        login = playwright_report()
        spec = login["suites"][0]["suites"][0]["specs"][0]
        spec.update(file="login.users.ts", tests=[playwright_test("passed")])
        self.path.write_text(json.dumps(login))
        parsed = checks.read_report(self.path, require_version=False)
        self.assertEqual(checks.judge(SHA_A, [version()], [], parsed, 0), ("passed", []))
        self.assertIsNone(parsed["chromium"])

    def test_failure_and_omissions(self):
        failed = playwright_test("failed", notes=[("assertion_id", "heading")],
                                 message="Error: expect(received).toBe(expected)\nExpected: 1\nReceived: 2")
        failed["results"][0]["steps"] = [{"title": "Открыть чат", "steps": [{"title": "Проверить заголовок"}]}]
        details = checks.parse_report(playwright_report(failed))
        self.assertEqual(details["details"], {"category": "assertion", "assertion_id": "heading", "expected": "1", "actual": "2"})
        self.assertEqual(details["steps"][-2:], ["Открыть чат", "Проверить заголовок"])
        timeout = checks.parse_report(playwright_report(playwright_test("timedOut")))
        self.assertEqual(timeout["details"], {"category": "test"})
        self.assertEqual(checks.judge(SHA_A, [version()], [], timeout, 1)[0], "failed")
        skipped = checks.parse_report(playwright_report(playwright_test("skipped")))
        self.assertTrue(skipped["skipped"])
        self.assertEqual(checks.judge(SHA_A, [version()], [], skipped, 0)[0], "blocked")

    def test_bad_report(self):
        for bad in (b"", b"{", b"{}", b"\xff", b"[" * 20000, b'{"errors":[],"errors":[]}',
                    json.dumps(playwright_report() | {"config": {"version": 1}}).encode(),
                    json.dumps(playwright_report() | {"suites": []}).encode(),
                    json.dumps(playwright_report(playwright_test("unknown"))).encode()):
            with self.subTest(bad[:60]), self.assertRaises(checks.ReportError) as caught:
                self.path.write_bytes(bad)
                checks.read_report(self.path)
            self.assertEqual(caught.exception.reason, "corrupt")
        with self.path.open("wb") as handle:
            handle.truncate(checks.REPORT_LIMIT + 1)
        with self.assertRaises(checks.ReportError) as caught:
            checks.read_report(self.path)
        self.assertEqual(caught.exception.reason, "too_large")
        self.path.unlink()
        with self.assertRaises(checks.ReportError) as caught:
            checks.read_report(self.path)
        self.assertEqual(caught.exception.reason, "missing")

    def test_files(self):
        directory = self.root / "att_1"
        directory.mkdir()
        self.path.write_bytes(b"{}")
        link = directory / "symlink"
        link.symlink_to(self.path)
        (directory / "parent").symlink_to(self.root)
        os.mkfifo(directory / "fifo")
        (directory / "hardlink").hardlink_to(self.path)
        for path in ("symlink", "fifo", "hardlink", "../report.json", "parent/report.json", str(self.path)):
            with self.subTest(path), self.assertRaisesRegex(files.Refused, "unsafe"):
                files.read(directory, Path(path), files.MIB)
        for kind, limit in files.LIMITS.items():
            with (directory / kind).open("wb") as handle:
                handle.truncate(limit + 1)
            with self.assertRaisesRegex(files.Refused, "too_large"):
                files.read(directory, Path(kind), limit)
        with (directory / "output.log").open("wb") as handle:
            handle.truncate(16 * files.MIB)
        with self.assertRaisesRegex(files.Refused, "too_large"):
            files.check_total(self.root, directory.name)

    def test_exact_credentials(self):
        code = b"addEventListener identifierPrefix"
        files.scan(code)
        files.scan(code, [{"password": "a" * 16}])
        for value in (code, rb"identifier\u0050refix"):
            with self.assertRaisesRegex(files.Refused, "unsafe"):
                files.scan(value, [{"password": "identifierPrefix"}])

    def test_trace_checks(self):
        for name, data, reason in (("../test.trace", b"{}", "unsafe"), ("other", b"{}", "corrupt"),
                                   ("test.trace", b"PK\x03\x04", "unsafe"), ("test.trace", b"sk-" + b"a" * 32, "unsafe")):
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr(name, data)
            with self.subTest(name), self.assertRaisesRegex(files.Refused, reason):
                files.check_trace(stream.getvalue())
        with self.assertRaisesRegex(files.Refused, "corrupt"):
            files.check_trace(b"not a zip")
        with self.assertRaisesRegex(files.Refused, "corrupt"):
            files.check_png(b"\x89PNG\r\n\x1a\n")
