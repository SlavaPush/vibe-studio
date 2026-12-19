import base64
import json
import os
import secrets
import zipfile
from datetime import datetime

import pytest
from psycopg.rows import dict_row

from access import passwords
from access.tests import test_registry as registry
from apps.qa.runner import attempt, checks, queue, results, sandbox, worker
from conftest import STAGE_SHA, add_scenario
from infra.local.test_run_attempt import playwright_report, playwright_test


@pytest.fixture
def control(db, monkeypatch, tmp_path):
    monkeypatch.setattr(attempt, "ATTEMPTS", tmp_path)
    monkeypatch.setattr(sandbox, "cleanup", lambda ident: [])
    db.execute("TRUNCATE environments.stage_requests, qa.attempt_users")
    with registry.connect("qa_runner") as conn:
        conn.row_factory = dict_row
        yield conn


def execute(control, monkeypatch, work, report, *, change=None, exit_code=0, credentials=()):
    def perform(conn, data, directory, lease, users, generated=None):
        users.extend(credentials)
        data["versions"] = [{"time": checks.now(), "phase": phase, "instance": "one", "commit": STAGE_SHA}
                            for phase in ("before", "after")]
        data["exit_code"] = exit_code
        (directory / "results").mkdir()
        path = directory / "results/report.json"
        if report is not None:
            path.write_bytes(report if isinstance(report, bytes) else json.dumps(report).encode())
        if change:
            change(directory)

    monkeypatch.setattr(attempt, "perform", perform)
    with registry.connect("qa_runner") as conn:
        data = worker.execute(conn, work)
    return queue.complete(control, work, data)


def failed_report():
    test = playwright_test("failed", notes=[("assertion_id", "title")],
                           message="Error: expect(received).toBe(expected)\nExpected: 1\nReceived: 2")
    return playwright_report(test, commit=STAGE_SHA)


def endpoint(user, scenario="smoke"):
    return "/api/runs/" + user.create(scenario_id=scenario)["first_run_id"]


def lookup(user, base, kind):
    report = user.request("GET", base + "/report")
    return next(file for file in report["files"] if file["kind"] == kind)


def advance(db, control):
    db.execute("UPDATE qa.attempts SET finished_at = now() - interval '20 seconds', started_at = now() - interval '21 seconds'")
    results.maintain(control, attempt.ATTEMPTS)


def test_regression_continues_after_assertion_failure(control, user, db, monkeypatch):
    add_scenario(db, "login")
    base = endpoint(user, "login")
    login = execute(control, monkeypatch, queue.claim(control), failed_report(), exit_code=1)
    assert login is not None and login.scenario == "login"
    assert "retry_missing" in user.request("GET", base)["reasons"]
    execute(control, monkeypatch, login, playwright_report(commit=STAGE_SHA))
    run = user.request("GET", base)
    assert run["conclusion"] == "blocked" and run["reasons"].count("retry_missing") == 1
    report = user.request("GET", base + "/report")
    assert [(item["scenario_id"], item["result"]) for item in report["attempts"]] == [("smoke", "failed"), ("login", "passed")]


def test_attempts_and_scenarios(control, user, db, monkeypatch):
    add_scenario(db, "login")
    base = endpoint(user, "login")
    smoke = queue.claim(control)
    running = user.request("GET", base + "/report")
    assert running["attempts"][0]["status"] == "running" and running["results"] == [] and running["files"] == []
    login = execute(control, monkeypatch, smoke, playwright_report(commit=STAGE_SHA))
    partial = user.request("GET", base + "/report")
    assert [item["result"] for item in partial["results"]] == ["passed"]
    assert [item["status"] for item in partial["attempts"]] == ["finished", "running"]
    execute(control, monkeypatch, login, failed_report(), exit_code=1)
    report = user.request("GET", base + "/report")
    assert [item["scenario_id"] for item in report["results"]] == ["smoke", "login"]
    first, second = report["attempts"]
    assert first["result"] == "passed" and first["category"] is None
    assert second["result"] == "failed" and second["category"] == "assertion"
    assert (second["assertion_id"], second["expected"], second["actual"]) == ("title", "1", "2")
    assert second["steps"] and second["duration_ms"] >= 0
    assert report["timing"]["execution_ms"] >= 0 and report["timing"]["queue_ms"] >= 0
    assert report["results"][1]["result"] == "blocked" and not report["results"][1]["flaky"]
    assert "retry_missing" in report["results"][1]["reasons"]
    assert "retry_missing" in user.request("GET", base)["reasons"]
    assert all("at" in item and "time" not in item for item in user.request("GET", base)["observations"])


@pytest.mark.parametrize("report,reason,scenario", [
    (None, "missing", "missing"), (b"{", "corrupt", "blocked"), (b"{}", "corrupt", "blocked"),
    (playwright_report(playwright_test("skipped"), commit=STAGE_SHA), None, "skipped"),
    (playwright_report(playwright_test("timedOut"), commit=STAGE_SHA), None, "blocked"),
])
def test_incomplete(control, user, db, monkeypatch, report, reason, scenario):
    add_scenario(db, "login")
    base = endpoint(user, "login")
    execute(control, monkeypatch, queue.claim(control), report)
    assert user.request("GET", base)["conclusion"] == "blocked"
    state = user.request("GET", base + "/report")
    assert [item["result"] for item in state["results"]] == [scenario, "missing"]
    assert lookup(user, base, "report")["reason"] == reason
    assert state["attempts"][0]["reasons"]
    if reason:
        assert state["attempts"][0]["result"] == "blocked"


def test_after_all_users(control, user, clients, db, monkeypatch):
    base = endpoint(user)
    work = queue.claim(control)
    db.execute("""
        INSERT INTO qa.attempt_users (account_id, attempt_id, environment, expires_at, revoked_at)
        VALUES (gen_random_uuid(), %s, 'stage', now() + interval '1 hour', now() - interval '1 minute'),
               (gen_random_uuid(), %s, 'stage', now() + interval '1 hour', NULL),
               (gen_random_uuid(), %s, 'stage', now() - interval '1 minute', NULL)
    """, (work.lease.attempt_id,) * 3)
    execute(control, monkeypatch, work, playwright_report(commit=STAGE_SHA))
    advance(db, control)
    file = lookup(user, base, "attempt")
    assert file["status"] == "pending" and file["available_at"] is None
    assert (datetime.fromisoformat(file["expires_at"]) - datetime.fromisoformat(file["created_at"])).days == 14
    url = base + "/files/" + file["id"]
    clients().request("GET", url, status=401, error="unauthorized")
    other = clients().login()
    other.request("GET", url, status=409, error="file_pending")
    db.execute("UPDATE qa.attempt_users SET revoked_at = now() WHERE expires_at > now() AND revoked_at IS NULL")
    results.maintain(control, attempt.ATTEMPTS)
    other.request("GET", url, status=409, error="file_pending")
    db.execute("UPDATE qa.attempt_users SET revoked_at = now() - interval '11 seconds' WHERE expires_at > now()")
    results.maintain(control, attempt.ATTEMPTS)
    public = other.request("GET", url)
    assert public["id"] == file["attempt_id"] and public["versions"][0]["at"].endswith("Z")
    assert not {"user_count", "cleanup_errors", "exit_code", "attachments", "target", "failures"} & public.keys()
    other.request("GET", endpoint(user) + "/files/" + file["id"], status=404, error="not_found")
    for name in ("users.json", "output.log", "proxy.log", "error-context.md", "fil_.."):
        other.request("GET", base + "/files/" + name, status=422, error="validation_error")
    other.request("GET", base + "/files/fil_..%2fusers.json", status=404, error="not_found")
    assert registry.set_state(other.credentials["login"], "suspend") == "ok"
    other.request("GET", url, status=401, error="unauthorized")
    assert db.execute("SELECT status FROM qa.events WHERE type = 'file_changed' AND object_id = %s ORDER BY seq",
                      (file["id"],)).fetchall() == [("pending",), ("available",)]


@pytest.mark.parametrize("tamper,reason", [
    ("rewrite", "corrupt"), ("symlink", "unsafe"), ("delete", "missing"), ("fifo", "unsafe"), ("parent", "unsafe"),
])
def test_tampering(control, user, db, monkeypatch, tamper, reason):
    base = endpoint(user)
    work = queue.claim(control)
    execute(control, monkeypatch, work, playwright_report(commit=STAGE_SHA))
    advance(db, control)
    file = lookup(user, base, "report")
    path = attempt.ATTEMPTS / work.lease.attempt_id / "results/report.json"
    old = path.read_bytes()
    path.unlink()
    if tamper == "rewrite":
        path.write_bytes(old.replace(b"smoke", b"other"))
    elif tamper == "symlink":
        path.symlink_to("../attempt.json")
    elif tamper == "fifo":
        os.mkfifo(path)
    elif tamper == "parent":
        path.parent.rename(path.parent.with_name("copy"))
        path.parent.symlink_to("copy")
        path.write_bytes(old)
    url = base + "/files/" + file["id"]
    user.request("GET", url, status=403, error="file_withheld")
    assert lookup(user, base, "report")["reason"] == reason


@pytest.mark.parametrize("where", ["report", "trace", "login", "password", "trace_login", "trace_password"])
def test_unsafe(control, user, db, monkeypatch, where):
    base = endpoint(user)
    value = "sk-" + "proj-" + secrets.token_hex(24)
    credentials = []
    if where in ("login", "trace_login"):
        value = "test-" + secrets.token_hex(8)
    if where in ("password", "trace_password"):
        value = passwords.generate_password()
        credentials = [{"login": "test-" + secrets.token_hex(8), "password": value}]
    in_trace = where.startswith("trace")
    report = failed_report()
    item = report["suites"][0]["suites"][0]["specs"][-1]["tests"][0]["results"][0]
    if in_trace:
        item["attachments"] = [{"name": "trace", "contentType": "application/zip",
                                "path": "/e2e/results/artifacts/test/trace.zip"}]
    else:
        item["error"]["message"] = "Error: expect()\nReceived: " + value
    item.setdefault("attachments", []).extend([
        {"name": "screenshot", "contentType": "image/png", "path": "/e2e/results/artifacts/test/test-failed-1.png"},
        {"name": "extra", "contentType": "image/png", "path": "/e2e/results/artifacts/test/test-failed-2.png"},
    ])
    image = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")

    def change(directory):
        root = directory / "results/artifacts/test"
        root.mkdir(parents=True)
        (root / "test-failed-1.png").write_bytes(image)
        (root / "test-failed-2.png").write_bytes(image)
        if in_trace:
            with zipfile.ZipFile(root / "trace.zip", "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("test.trace", json.dumps({"type": "context-options"}))
                archive.writestr("resources/data", value)

    execute(control, monkeypatch, queue.claim(control), report, change=change, exit_code=1, credentials=credentials)
    advance(db, control)
    file = lookup(user, base, "trace" if in_trace else "report")
    assert file["status"] == "withheld" and file["reason"] == "unsafe"
    assert file["size_bytes"] > 0 and len(file["sha256"]) == 64
    assert value not in json.dumps(user.request("GET", base + "/report"))
    user.request("GET", base + "/files/" + file["id"], status=403, error="file_withheld")
    screenshot, = [f for f in user.request("GET", base + "/report")["files"] if f["kind"] == "screenshot"]
    with user.connect("GET", base + "/files/" + screenshot["id"]) as response:
        assert response.status == 200 and response.read() == image


def test_invalid_attachments(control, user, monkeypatch):
    for path, reason in (("/e2e/results/artifacts/../trace.zip", "unsafe"), (["trace.zip"], "corrupt")):
        base = endpoint(user)
        report = failed_report()
        result = report["suites"][0]["suites"][0]["specs"][-1]["tests"][0]["results"][0]
        result["attachments"] = [{"name": "trace", "contentType": "application/zip", "path": path}]
        execute(control, monkeypatch, queue.claim(control), report, exit_code=1)
        file = lookup(user, base, "trace" if reason == "unsafe" else "report")
        assert file["status"] == "withheld" and file["reason"] == reason
    base = endpoint(user)
    execute(control, monkeypatch, queue.claim(control), playwright_report(commit=STAGE_SHA))
    assert user.request("GET", base)["conclusion"] == "pass"


def test_expiry(control, user, db, monkeypatch):
    base = endpoint(user)
    work = queue.claim(control)
    execute(control, monkeypatch, work, playwright_report(commit=STAGE_SHA))
    advance(db, control)
    db.execute("UPDATE qa.evidence SET is_sample = kind = 'attempt', expires_at = now() - interval '1 hour'")
    sample = lookup(user, base, "attempt")
    assert sample["status"] == "available" and sample["expires_at"] is None
    file = lookup(user, base, "report")
    assert file["status"] == file["reason"] == "expired"
    user.request("GET", base + "/files/" + file["id"], status=410, error="file_expired")
    root = attempt.ATTEMPTS / work.lease.attempt_id
    assert (root / "results/report.json").exists()
    (root / "output.log").write_text("test")
    results.maintain(control, attempt.ATTEMPTS)
    assert not (root / "results/report.json").exists()
    assert not (root / "output.log").exists()
    assert user.request("GET", base + "/files/" + sample["id"])["id"] == root.name
    db.execute("UPDATE qa.evidence SET is_sample = false")
    user.request("GET", base + "/files/" + sample["id"], status=410, error="file_expired")
    results.maintain(control, attempt.ATTEMPTS)
    assert not root.exists()
    assert all(item["reason"] == "expired" for item in user.request("GET", base + "/report")["files"])
    assert user.request("GET", base)["conclusion"] == "pass"
