import base64
import json
import os
import secrets
import zipfile
from datetime import datetime

import psycopg
import pytest
from psycopg.rows import dict_row

from access import passwords
from access.tests import test_registry as registry
from apps.qa.runner import attempt, catalog, checks, queue, results, sandbox, verdict, worker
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


def execute(control, monkeypatch, work, report, *, change=None, exit_code=0, credentials=(), instance="one",
            commit=STAGE_SHA, registry_changed=False, stopping=False, versions=None):
    def perform(conn, data, directory, lease, users, generated=None):
        users.extend(credentials)
        if registry_changed:
            data["registry_changed"] = True
            return
        data["versions"] = [{"time": checks.now(), "phase": phase, "instance": item, "commit": sha}
                            for phase, sha, item in versions or (("before", commit, instance), ("after", commit, instance))]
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
    return queue.complete(control, work, data, stopping=stopping)


def failed_report(assertion="title", message="Error: expect(received).toBe(expected)\nExpected: 1\nReceived: 2"):
    test = playwright_test("failed", notes=[("assertion_id", assertion)] if assertion else [], message=message)
    return playwright_report(test, commit=STAGE_SHA)


LOCATOR = "Error: Locator: button «Войти»\nОжидался один элемент, element(s) not found."
FIXTURE = "Error: Не удалось создать контексты тестовых пользователей."


def stored(db, run_id):
    return db.execute("""
        SELECT scenario_id, number, status, result, lease_no FROM qa.attempts WHERE run_id = %s ORDER BY lease_no
    """, (run_id,)).fetchall()


def endpoint(user, scenario="smoke"):
    return "/api/runs/" + user.create(scenario_ids=[scenario])["first_run_id"]


def lookup(user, base, kind):
    report = user.request("GET", base + "/report")
    return next(file for file in report["files"] if file["kind"] == kind)


def advance(db, control):
    db.execute("UPDATE qa.attempts SET finished_at = now() - interval '20 seconds', started_at = now() - interval '21 seconds'")
    results.maintain(control, attempt.ATTEMPTS)


def test_regression_continues_after_confirmed_failure(control, user, db, monkeypatch):
    add_scenario(db, "login")
    base = endpoint(user, "login")
    first = queue.claim(control)
    retry = execute(control, monkeypatch, first, failed_report(), exit_code=1)
    assert retry.scenario == "smoke" and retry.remaining == ["login"]
    assert retry.lease.attempt_id != first.lease.attempt_id and retry.lease.number != first.lease.number
    assert (retry.lease.image, retry.lease.file_sha256, retry.generated) == (first.lease.image, None, None)
    assert "retry_missing" not in user.request("GET", base)["reasons"]
    pending = user.request("GET", base + "/report")
    assert pending["results"] == []
    assert [(item["number"], item["status"]) for item in pending["attempts"]] == [(1, "finished"), (2, "running")]
    login = execute(control, monkeypatch, retry, failed_report(), exit_code=1)
    assert login.scenario == "login" and login.remaining == []
    assert execute(control, monkeypatch, login, playwright_report(commit=STAGE_SHA)) is None
    run = user.request("GET", base)
    assert run["conclusion"] == "fail" and "retry_missing" not in run["reasons"]
    assert "Утверждение title нарушено в двух попытках." in run["reasons"]
    report = user.request("GET", base + "/report")
    assert [(item["scenario_id"], item["number"], item["result"]) for item in report["attempts"]] == [
        ("smoke", 1, "failed"), ("smoke", 2, "failed"), ("login", 1, "passed"),
    ]
    smoke, passed = report["results"]
    assert (smoke["result"], smoke["category"], smoke["flaky"]) == ("failed", "product", False)
    assert smoke["reasons"] == ["Тест не пройден.", "Утверждение title нарушено в двух попытках."]
    assert (passed["scenario_id"], passed["result"]) == ("login", "passed")
    rows = stored(db, run["id"])
    assert [row[:2] for row in rows] == [("smoke", 1), ("smoke", 2), ("login", 1)] and len({row[4] for row in rows}) == 3
    events = db.execute("""
        SELECT type, status, object_id FROM qa.events WHERE task_id = %s AND type IN ('attempt_changed', 'run_changed')
        ORDER BY seq
    """, (run["task_id"],)).fetchall()
    ids = [item["id"] for item in report["attempts"]]
    assert [item for item in events if item[0] == "attempt_changed"] == [
        ("attempt_changed", "running", ids[0]), ("attempt_changed", "finished", ids[0]),
        ("attempt_changed", "running", ids[1]), ("attempt_changed", "finished", ids[1]),
        ("attempt_changed", "running", ids[2]), ("attempt_changed", "finished", ids[2]),
    ]
    assert events[-1] == ("run_changed", "finished", run["id"])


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
    retry = execute(control, monkeypatch, login, failed_report(), exit_code=1)
    assert retry.scenario == "login" and retry.lease.attempt_id != login.lease.attempt_id
    waiting = user.request("GET", base + "/report")
    assert [item["scenario_id"] for item in waiting["results"]] == ["smoke"]
    assert "retry_missing" not in json.dumps(waiting) and "retry_missing" not in user.request("GET", base)["reasons"]
    assert execute(control, monkeypatch, retry, playwright_report(commit=STAGE_SHA)) is None
    report = user.request("GET", base + "/report")
    assert [item["scenario_id"] for item in report["results"]] == ["smoke", "login"]
    first, second, third = report["attempts"]
    assert first["result"] == "passed" and first["category"] is None
    assert second["result"] == "failed" and second["category"] == "assertion" and second["number"] == 1
    assert (second["assertion_id"], second["expected"], second["actual"]) == ("title", "1", "2")
    assert second["steps"] and second["duration_ms"] >= 0
    assert (third["scenario_id"], third["number"], third["result"]) == ("login", 2, "passed")
    assert datetime.fromisoformat(third["started_at"]) >= datetime.fromisoformat(second["finished_at"])
    assert report["timing"]["execution_ms"] >= 0 and report["timing"]["queue_ms"] >= 0
    login_result = report["results"][1]
    assert (login_result["result"], login_result["category"], login_result["flaky"]) == ("blocked", "unknown", True)
    assert login_result["reasons"] == ["Тест не пройден.", "Попытки дали разные результаты."]
    run = user.request("GET", base)
    assert run["conclusion"] == "blocked" and "retry_missing" not in run["reasons"]
    assert all("at" in item and "time" not in item for item in run["observations"])
    files = {(file["attempt_id"], file["kind"]) for file in report["files"]}
    assert files == {(item["id"], kind) for item in report["attempts"] for kind in ("attempt", "report")} | {
        (second["id"], "trace")}
    assert lookup(user, base, "trace")["reason"] == "missing"


@pytest.mark.parametrize("report,reason,scenario", [
    (None, "missing", "missing"), (b"{", "corrupt", "blocked"), (b"{}", "corrupt", "blocked"),
    (playwright_report(playwright_test("skipped"), commit=STAGE_SHA), None, "skipped"),
    (playwright_report(playwright_test("timedOut"), commit=STAGE_SHA), None, "blocked"),
])
def test_incomplete(control, user, db, monkeypatch, report, reason, scenario):
    add_scenario(db, "login")
    base = endpoint(user, "login")
    retry = execute(control, monkeypatch, queue.claim(control), report)
    assert retry.scenario == "smoke"
    assert user.request("GET", base + "/report")["results"] == []
    login = execute(control, monkeypatch, retry, report)
    assert login.scenario == "login"
    execute(control, monkeypatch, login, playwright_report(commit=STAGE_SHA))
    assert user.request("GET", base)["conclusion"] == "blocked"
    state = user.request("GET", base + "/report")
    assert [item["result"] for item in state["results"]] == [scenario, "passed"]
    assert not state["results"][0]["flaky"] and "retry_missing" not in state["results"][0]["reasons"]
    assert lookup(user, base, "report")["reason"] == reason
    assert state["attempts"][0]["reasons"] and state["attempts"][0]["reasons"] == state["attempts"][1]["reasons"]
    assert [item["number"] for item in state["attempts"]] == [1, 2, 1]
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

    retry = execute(control, monkeypatch, queue.claim(control), report, change=change, exit_code=1,
                    credentials=credentials)
    assert execute(control, monkeypatch, retry, playwright_report(commit=STAGE_SHA)) is None
    advance(db, control)
    file = lookup(user, base, "trace" if in_trace else "report")
    assert file["status"] == "withheld" and file["reason"] == "unsafe"
    assert file["size_bytes"] > 0 and len(file["sha256"]) == 64
    assert value not in json.dumps(user.request("GET", base + "/report"))
    user.request("GET", base + "/files/" + file["id"], status=403, error="file_withheld")
    screenshot, = [f for f in user.request("GET", base + "/report")["files"] if f["kind"] == "screenshot"]
    with user.connect("GET", base + "/files/" + screenshot["id"]) as response:
        assert response.status == 200 and response.read() == image


VIDEO = b"\x1a\x45\xdf\xa3" + b"\0" * 64


def recorded(report, *names):
    for name in names:
        kind = "trace" if name.endswith(".zip") else "video"
        report["suites"][0]["suites"][0]["specs"][-1]["tests"][0]["results"][0].setdefault("attachments", []).append(
            {"name": kind, "contentType": results.files.TYPES[kind], "path": f"/e2e/results/artifacts/test/{name}"})
    return report


def write_trace(path, data=b"{}"):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("test.trace", json.dumps({"type": "context-options"}))
        archive.writestr("test.network", data)


def test_recordings_of_attempt_with_users(control, user, db, monkeypatch):
    add_scenario(db, "login")
    base = endpoint(user, "login")
    login = execute(control, monkeypatch, queue.claim(control), playwright_report(commit=STAGE_SHA))
    credentials = [{"login": "test-" + secrets.token_hex(8), "password": passwords.generate_password()}]

    def change(directory):
        root = directory / "results/artifacts/test"
        root.mkdir(parents=True)
        write_trace(root / "trace.zip", b"__Host-vc_session=" + secrets.token_hex(16).encode())
        (root / "video.webm").write_bytes(VIDEO)
        (root / "video-1.webm").write_bytes(VIDEO + credentials[0]["login"].encode())

    report = recorded(playwright_report(commit=STAGE_SHA), "trace.zip", "video.webm", "video-1.webm")
    assert execute(control, monkeypatch, login, report, change=change, credentials=credentials) is None
    advance(db, control)
    run, state, rows = summary(user, base)
    assert run["conclusion"] == "pass"
    files = [file for file in state["files"] if file["attempt_id"] == login.lease.attempt_id]
    assert sorted((file["kind"], file["title"], file["status"], file["reason"]) for file in files if file["title"]) == [
        ("trace", "тест 0", "available", None), ("video", "тест 0", "available", None), ("video", "тест 0", "withheld", "unsafe"),
    ]
    assert {file["kind"] for file in files if not file["title"]} == {"attempt", "report"}
    video = next(file for file in files if file["kind"] == "video" and file["status"] == "available")
    with user.connect("GET", base + "/files/" + video["id"]) as response:
        assert response.status == 200 and response.read() == VIDEO
        assert response.getheader("Content-Type") == "video/webm"
        assert response.getheader("Content-Disposition") == 'attachment; filename="video.webm"'


@pytest.mark.parametrize("name,content,reason", [
    ("video.webm", None, "missing"), ("video.webm", b"not a video", "corrupt"), ("video.webm", 50 * 1024 * 1024 + 1, "too_large"),
    ("trace.zip", None, "missing"), ("trace.zip", b"not a zip", "corrupt"), ("trace.zip", 50 * 1024 * 1024 + 1, "too_large"),
])
def test_recording_does_not_change_result(control, user, db, monkeypatch, name, content, reason):
    base = endpoint(user)

    def change(directory):
        root = directory / "results/artifacts/test"
        root.mkdir(parents=True)
        if isinstance(content, int):
            with (root / name).open("wb") as file:
                file.truncate(content)
        elif content is not None:
            (root / name).write_bytes(content)

    report = recorded(playwright_report(commit=STAGE_SHA), name)
    assert execute(control, monkeypatch, queue.claim(control), report, change=change) is None
    advance(db, control)
    run, state, _ = summary(user, base)
    assert run["conclusion"] == "pass" and state["attempts"][0]["reasons"] == []
    kind = "trace" if name.endswith(".zip") else "video"
    assert {file["kind"]: (file["status"], file["reason"]) for file in state["files"]} == {
        "attempt": ("available", None), "report": ("available", None), kind: ("withheld", reason),
    }


def test_recordings_over_total_limit(control, user, db, monkeypatch):
    monkeypatch.setattr(results.files, "TOTAL_LIMIT", 5 * results.files.MIB)
    base = endpoint(user)
    names = ["video.webm"] + [f"video-{number}.webm" for number in range(1, 5)]

    def change(directory):
        root = directory / "results/artifacts/test"
        root.mkdir(parents=True)
        for name in names:
            with (root / name).open("wb") as file:
                file.write(VIDEO)
                file.truncate(1100 * 1024)

    report = recorded(playwright_report(commit=STAGE_SHA), *names)
    assert execute(control, monkeypatch, queue.claim(control), report, change=change) is None
    run, state, _ = summary(user, base)
    assert run["conclusion"] == "pass"
    assert sorted(file["reason"] or "" for file in state["files"] if file["kind"] == "video") == ["", "", "", "", "too_large"]
    assert all(file["reason"] is None for file in state["files"] if file["kind"] != "video")


def test_invalid_attachments(control, user, monkeypatch):
    for path, reason in (("/e2e/results/artifacts/../trace.zip", "unsafe"), (["trace.zip"], "corrupt")):
        base = endpoint(user)
        report = failed_report()
        result = report["suites"][0]["suites"][0]["specs"][-1]["tests"][0]["results"][0]
        result["attachments"] = [{"name": "trace", "contentType": "application/zip", "path": path}]
        retry = execute(control, monkeypatch, queue.claim(control), report, exit_code=1)
        assert execute(control, monkeypatch, retry, report, exit_code=1) is None
        file = lookup(user, base, "trace" if reason == "unsafe" else "report")
        assert file["status"] == "withheld" and file["reason"] == reason
        assert len([item for item in user.request("GET", base + "/report")["files"] if item["kind"] == file["kind"]]) == 2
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


def summary(user, base):
    run = user.request("GET", base)
    report = user.request("GET", base + "/report")
    return run, report, [(item["scenario_id"], item["result"], item["category"], item["flaky"]) for item in report["results"]]


@pytest.mark.parametrize("second,expected", [
    ({"report": failed_report(), "exit_code": 1}, ("failed", "product", False, "fail")),
    ({"report": failed_report("other"), "exit_code": 1}, ("blocked", "unknown", True, "blocked")),
    ({"report": failed_report(None, LOCATOR), "exit_code": 1}, ("blocked", "unknown", True, "blocked")),
    ({"report": playwright_report(commit=STAGE_SHA)}, ("blocked", "unknown", True, "blocked")),
    ({"report": None}, ("blocked", "unknown", True, "blocked")),
    ({"report": b"{"}, ("blocked", "unknown", True, "blocked")),
])
def test_second_attempt(control, user, monkeypatch, second, expected):
    base = endpoint(user)
    first = queue.claim(control)
    retry = execute(control, monkeypatch, first, failed_report(), exit_code=1)
    assert (retry.scenario, retry.remaining) == ("smoke", [])
    assert execute(control, monkeypatch, retry, **second) is None
    run, report, rows = summary(user, base)
    assert rows == [("smoke", *expected[:3])] and run["conclusion"] == expected[3]
    first_attempt, second_attempt = report["attempts"]
    assert (first_attempt["id"], second_attempt["id"]) == (first.lease.attempt_id, retry.lease.attempt_id)
    assert (first_attempt["number"], second_attempt["number"]) == (1, 2)
    assert first_attempt["assertion_id"] == "title" and first_attempt["steps"]
    assert {file["attempt_id"] for file in report["files"]} == {first.lease.attempt_id, retry.lease.attempt_id}
    assert set(report["results"][0]["reasons"]) <= set(run["reasons"]) and "retry_missing" not in run["reasons"]


@pytest.mark.parametrize("assertion,message,category,note", [
    ("title", LOCATOR, "test", verdict.REPEATED),
    (None, FIXTURE, "unknown", verdict.REPEATED),
    (None, "Error: expect(received).toBe(expected)", "unknown", verdict.NO_ASSERTION),
])
def test_repeated_error_is_not_product_defect(control, user, monkeypatch, assertion, message, category, note):
    base = endpoint(user)
    report = failed_report(assertion, message)
    retry = execute(control, monkeypatch, queue.claim(control), report, exit_code=1)
    assert execute(control, monkeypatch, retry, report, exit_code=1) is None
    run, state, rows = summary(user, base)
    assert rows == [("smoke", "blocked", category, False)] and run["conclusion"] == "blocked"
    assert note in state["results"][0]["reasons"] and note in run["reasons"]
    assert [item["category"] for item in state["attempts"]] == ["test" if message == LOCATOR else
                                                               "assertion" if note == verdict.NO_ASSERTION else "unknown"] * 2


@pytest.mark.parametrize("by_agent,first,second,expected", [
    (True, ("smoke.spec.ts", 7), ("smoke.spec.ts", 7), (["L7", "L7"], "failed", "product", "fail")),
    (True, ("smoke.spec.ts", 7), ("smoke.spec.ts", 9), (["L7", "L9"], "blocked", "unknown", "blocked")),
    (True, ("fixtures.ts", 7), ("fixtures.ts", 7), ([None, None], "blocked", "unknown", "blocked")),
    (False, ("smoke.spec.ts", 7), ("smoke.spec.ts", 7), ([None, None], "blocked", "unknown", "blocked")),
])
def test_agent_assertion_is_line_of_file(control, user, monkeypatch, by_agent, first, second, expected):
    base = endpoint(user)
    monkeypatch.setattr(queue, "RUN", queue.RUN.replace("t.content IS NOT NULL AND t.research_id IS NULL", str(by_agent)))
    work = queue.claim(control)
    for file, line in (first, second):
        report = failed_report(None)
        failed = report["suites"][0]["suites"][0]["specs"][1]["tests"][0]["results"][0]
        failed["error"]["location"] = {"file": f"/e2e/tests/{file}", "line": line, "column": 3}
        work = execute(control, monkeypatch, work, report, exit_code=1)
    assert work is None
    run, state, rows = summary(user, base)
    assert [item["assertion_id"] for item in state["attempts"]] == expected[0]
    assert rows == [("smoke", *expected[1:3], False if by_agent and first == second or expected[0] == [None, None] else True)]
    assert run["conclusion"] == expected[3]


@pytest.mark.parametrize("change,reason", [
    ({"instance": "two"}, verdict.INSTANCE_CHANGED),
    ({"commit": "e" * 40}, verdict.COMMIT_CHANGED),
    ({"versions": (("before", "e" * 40, "two"), ("after", STAGE_SHA, "one"))}, verdict.COMMIT_CHANGED),
    ({"registry_changed": True}, verdict.REGISTRY_CHANGED),
])
def test_version_change_between_attempts(control, user, db, monkeypatch, change, reason):
    add_scenario(db, "login")
    base = endpoint(user, "login")
    retry = execute(control, monkeypatch, queue.claim(control), failed_report(), exit_code=1)
    assert execute(control, monkeypatch, retry, failed_report(), exit_code=1, **change) is None
    run, report, rows = summary(user, base)
    assert run["conclusion"] == "stale" and rows == [("smoke", "stale", "environment", True),
                                                     ("login", "missing", None, False)]
    assert [(item["scenario_id"], item["number"], item["result"]) for item in report["attempts"]] == [
        ("smoke", 1, "failed"), ("smoke", 2, "stale"),
    ]
    assert {reason, "Тест не пройден.", "missing"} <= set(run["reasons"])
    assert db.execute("SELECT count(*) FROM environments.stage_requests WHERE state <> 'released'").fetchone() == (0,)


def test_unconfirmed_playwright_version_stops_run(control, user, db, monkeypatch):
    add_scenario(db, "login")
    base = endpoint(user, "login")
    first = queue.claim(control)
    assert execute(control, monkeypatch, first, playwright_report(commit=None)) is None
    run, report, rows = summary(user, base)
    assert run["conclusion"] == "blocked" and verdict.UNCONFIRMED in run["reasons"]
    assert "retry_missing" not in run["reasons"]
    assert rows == [("smoke", "blocked", "environment", False), ("login", "missing", None, False)]
    assert len(report["attempts"]) == 1


def test_cancel_between_attempts(control, user, monkeypatch):
    base = endpoint(user)
    retry = execute(control, monkeypatch, queue.claim(control), failed_report(), exit_code=1)
    run = user.request("GET", base)
    cancelled = user.request("POST", base + "/cancel", {"expected_version": run["version"],
                                                         "idempotency_key": secrets.token_hex(8)})
    assert cancelled["status"] == "running" and cancelled["cancel"]["reason"] == "user_cancelled"
    assert not queue.renew(control, retry)
    with pytest.raises(queue.LostLease):
        execute(control, monkeypatch, retry, failed_report(), exit_code=1)
    assert queue.cancel_cleaned(control, retry)
    run, report, rows = summary(user, base)
    assert (run["status"], run["conclusion"], run["reasons"], rows) == ("cancelled", None, ["user_cancelled"], [])
    assert [(item["number"], item["status"], item["result"]) for item in report["attempts"]] == [
        (1, "finished", "failed"), (2, "cancelled", None),
    ]
    assert queue.claim(control) is None


def test_stopping_runner_keeps_missing_retry(control, user, monkeypatch):
    base = endpoint(user)
    assert execute(control, monkeypatch, queue.claim(control), failed_report(), exit_code=1, stopping=True) is None
    run, report, rows = summary(user, base)
    assert run["conclusion"] == "blocked" and rows == [("smoke", "blocked", "environment", False)]
    assert run["reasons"] == report["results"][0]["reasons"] == ["Тест не пройден.", "interrupted", "retry_missing"]


def test_attempt_numbers_are_not_reused(control, user, db, monkeypatch):
    base = endpoint(user)
    retry = execute(control, monkeypatch, queue.claim(control), failed_report(), exit_code=1)
    assert execute(control, monkeypatch, retry, failed_report(), exit_code=1) is None
    run_id = user.request("GET", base)["id"]
    assert [row[:4] for row in stored(db, run_id)] == [("smoke", 1, "finished", "failed"), ("smoke", 2, "finished", "failed")]
    for number, error in ((3, psycopg.errors.CheckViolation), (2, psycopg.errors.UniqueViolation),
                          (1, psycopg.errors.UniqueViolation)):
        with pytest.raises(error):
            registry.run("qa_runner", "INSERT INTO qa.attempts (id, run_id, scenario_id, number) VALUES (%s, %s, 'smoke', %s)",
                         ("att_" + secrets.token_hex(12), run_id, number))


def test_chat_reply_retry_only_after_violation(control, user, db, monkeypatch):
    monkeypatch.setitem(catalog.SCENARIOS, "chat-reply", catalog.Scenario("tests/chat-reply.users.ts", (1,), "", "", ""))
    add_scenario(db, "chat-reply")
    blocked = endpoint(user, "chat-reply")
    chat = execute(control, monkeypatch, queue.claim(control), playwright_report(commit=STAGE_SHA))
    assert chat.scenario == "chat-reply"
    assert execute(control, monkeypatch, chat, None) is None
    run, report, rows = summary(user, blocked)
    assert [(item["scenario_id"], item["number"]) for item in report["attempts"]] == [("smoke", 1), ("chat-reply", 1)]
    assert rows[1] == ("chat-reply", "missing", "environment", False) and run["conclusion"] == "blocked"
    assert verdict.NO_CHAT_RETRY in run["reasons"] and "retry_missing" not in run["reasons"]
    unidentified = endpoint(user, "chat-reply")
    chat = execute(control, monkeypatch, queue.claim(control), playwright_report(commit=STAGE_SHA))
    assert execute(control, monkeypatch, chat, failed_report(None), exit_code=1) is None
    run, report, rows = summary(user, unidentified)
    assert run["conclusion"] == "blocked" and verdict.NO_CHAT_RETRY in run["reasons"]
    assert [item["number"] for item in report["attempts"]] == [1, 1]
    violated = endpoint(user, "chat-reply")
    chat = execute(control, monkeypatch, queue.claim(control), playwright_report(commit=STAGE_SHA))
    retry = execute(control, monkeypatch, chat, failed_report(), exit_code=1)
    assert retry.scenario == "chat-reply"
    assert execute(control, monkeypatch, retry, failed_report(), exit_code=1) is None
    run, report, rows = summary(user, violated)
    assert rows[1] == ("chat-reply", "failed", "product", False) and run["conclusion"] == "fail"
    assert [item["number"] for item in report["attempts"]] == [1, 1, 2]


def test_chat_reply_outcome_and_usage(control, user, db, monkeypatch):
    monkeypatch.setitem(catalog.SCENARIOS, "chat-reply", catalog.Scenario("tests/chat-reply.users.ts", (1,), "", "", ""))
    add_scenario(db, "chat-reply")
    credentials = [{"login": "test-" + secrets.token_hex(8), "password": "abcdefghijkmnpqr"}]
    reason = "Исход запроса на создание задания чата неизвестен."
    for status, notes, conclusion, usage in (
        ("passed", [("chat_sent", "1"), ("chat_model", "claude-haiku-5-5"), ("chat_response_ms", "1500")], "pass",
         {"model": "claude-haiku-5-5", "sent": 1, "response_ms": 1500, "cost_usd": None}),
        ("failed", [("blocked", reason), ("chat_sent", "unknown")], "blocked",
         {"model": None, "sent": None, "response_ms": None, "cost_usd": None}),
    ):
        base = endpoint(user, "chat-reply")
        chat = execute(control, monkeypatch, queue.claim(control), playwright_report(commit=STAGE_SHA))
        result = playwright_report(playwright_test(status, notes=notes), commit=STAGE_SHA)
        assert execute(control, monkeypatch, chat, result, exit_code=int(status == "failed"), credentials=credentials) is None
        run, report, rows = summary(user, base)
        assert run["conclusion"] == conclusion
        assert report["usage"]["chat"] == [{"attempt_id": chat.lease.attempt_id} | usage]
    assert reason in run["reasons"] and verdict.NO_CHAT_RETRY in run["reasons"]


def test_reports_before_retry(control, user, db):
    add_scenario(db, "login")
    runs = []
    for attempts in (
        [("smoke", "failed", "assertion", "title", ["Тест не пройден."]), ("login", "passed", None, None, [])],
        [("smoke", "blocked", "environment", None, ["report.json: corrupt"])],
    ):
        base = endpoint(user, "login")
        run_id = base.rsplit("/", 1)[1]
        db.execute("""
            UPDATE qa.runs SET status = 'finished', started_at = now(), finished_at = now(), version = 3,
                   conclusion = 'blocked', reasons = %s WHERE id = %s
        """, (attempts[0][4] + ["retry_missing"] * (attempts[0][1] == "failed"), run_id))
        for scenario, result, category, assertion, reasons in attempts:
            db.execute("""
                INSERT INTO qa.attempts (id, run_id, scenario_id, number, status, result, finished_at, lease_until,
                                         category, assertion_id, reasons)
                VALUES (%s, %s, %s, 1, 'finished', %s, now(), NULL, %s, %s, %s)
            """, ("att_" + secrets.token_hex(12), run_id, scenario, result, category, assertion, reasons))
        runs.append(base)
    stored_runs = [user.request("GET", base) for base in runs]
    first, second = (summary(user, base) for base in runs)
    assert first[2] == [("smoke", "blocked", "unknown", False), ("login", "passed", None, False)]
    assert first[1]["results"][0]["reasons"] == ["Тест не пройден.", "retry_missing"]
    assert second[2] == [("smoke", "blocked", "environment", False), ("login", "missing", None, False)]
    assert second[1]["results"][0]["reasons"] == ["report.json: corrupt", "retry_missing"]
    assert [user.request("GET", base) for base in runs] == stored_runs
    assert [item[0]["conclusion"] for item in (first, second)] == ["blocked", "blocked"]
