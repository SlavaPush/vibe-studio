import asyncio
import hashlib
import json
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import psycopg
import pytest

from access.tests import test_registry as registry
from apps.qa.changes.reader import CHAT, TESTS
from app import planner, publisher
from app.db import one
from conftest import ORIGIN, ROOT
from fake_github import Crash, FakeGitHub
from test_generation import dsn
from test_publications import (PATH, PUBLISHING, TESTS_URL, advance_base, committed_at, confirm, events, permanent,
                               prepare, preview_of, raw_file, ready, repos, run_git, source_untouched, text_git)

API = Path(__file__).resolve().parents[1]
CHANGE = ("diff_sha256", "diff", "commit_sha", "commit_message", "pr_title", "pr_body")
CONFIRMED = "Публикация подтверждена."


@pytest.fixture
def hub(tmp_path, repos):
    return FakeGitHub.create(tmp_path / "github", repos["tests"])


def context(repos, hub=None):
    return planner.Context(dsn(), repos["repositories"], None, None, PUBLISHING, hub)


def work(ctx, passes=1):
    for _ in range(passes):
        asyncio.run(planner.publications(ctx))


def confirmed(db, user, repos, case="model"):
    task, run_id = ready(db, user, repos, case)
    prepare(repos)
    preview = preview_of(user, run_id)
    key = secrets.token_hex(8)
    return task, run_id, preview, confirm(user, run_id, preview, key=key), key


def current(user, publication):
    return user.request("GET", f"/api/publications/{publication['id']}")


def state(user, publication):
    item = current(user, publication)
    return item["status"], item["reason"], item["version"]


def status(db, publication):
    return db.execute("SELECT status FROM qa.publications WHERE id = %s", (publication["id"],)).fetchone()[0]


def operations(db, publication):
    return db.execute("""
        SELECT attempt, step, outcome, reason, pr_number FROM qa.publication_operations
        WHERE publication_id = %s ORDER BY attempt
    """, (publication["id"],)).fetchall()


def retry(user, publication, *, version, status=200, error=None, key=None):
    return user.request("POST", f"/api/publications/{publication['id']}/retry",
                        {"expected_version": version, "idempotency_key": key or secrets.token_hex(8)},
                        status=status, error=error)


def history(db, task_id):
    return [row[1:] for row in events(db, task_id) if row[0] == "publication_changed"]


def kept(user, db, run_id):
    return (user.request("GET", f"/api/runs/{run_id}"), user.request("GET", f"/api/runs/{run_id}/report"),
            permanent(db))


def names(hub):
    return [call[0] for call in hub.calls()]


def worker(repos, hub, log):
    paths = repos["repositories"]._paths
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": os.pathsep.join([str(API), str(ROOT)]), "DATABASE_URL": dsn(),
           "QA_ORIGIN": ORIGIN, "VIBE_CHAT_E2E_URL": TESTS_URL, "QA_FAKE_GITHUB": str(hub.root),
           "QA_CHAT_REPOSITORY": str(paths[CHAT]), "QA_TESTS_REPOSITORY": str(paths[TESTS])}
    with log.open("ab") as stream:
        return subprocess.Popen([sys.executable, "-B", str(API / "tests/publication_worker.py")], cwd=API, env=env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stream)


def wait_until(check, timeout=60):
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline
        time.sleep(0.2)


def existing(run_id, preview, url):
    return {"run_id": run_id, "base_sha": preview["base_sha"], "file_sha256": preview["file_sha256"], "path": PATH,
            **dict.fromkeys(CHANGE), "existing_url": url}


def stage_branch(db, repos, hub, publication, preview, run_id):
    async def load():
        async with await planner.connect(dsn()) as conn:
            return await one(conn, publisher.SOURCE, (preview["base_sha"], run_id))
    source = asyncio.run(load())
    with tempfile.TemporaryDirectory() as directory:
        built = publisher.build(context(repos), source, directory, committed_at(db, run_id, preview["base_sha"]))
        assert built["commit_sha"] == preview["commit_sha"]
        run_git(Path(directory) / "repository", "push", "--quiet", str(hub.origin),
                f"{preview['commit_sha']}:refs/heads/{publication['branch']}")


def test_confirmed_publication_opens_one_draft_pr(user, clients, db, repos, hub, monkeypatch):
    monkeypatch.setattr(publisher, "REFRESH_SECONDS", 0)
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    before = kept(user, db, run_id)
    ctx = context(repos, hub)
    work(ctx)
    opened = current(user, publication)
    url = f"{TESTS_URL}/pull/1"
    assert opened == publication | {"version": 2, "updated_at": opened["updated_at"], "status": "opened",
                                    "pr_url": url, "pr_status": "draft", "ci_status": None}
    assert hub.stored() == [{"number": 1, "branch": publication["branch"], "base": "main",
                             "head": preview["commit_sha"], "state": "open", "draft": True, "merged": False,
                             "title": preview["pr_title"], "body": preview["pr_body"]}]
    assert text_git(hub.origin, "rev-parse", "refs/heads/" + publication["branch"]) == preview["commit_sha"]
    assert text_git(hub.origin, "diff-tree", "-r", "--name-status", "--no-renames", preview["base_sha"],
                    preview["commit_sha"]) == f"A\t{PATH}"
    assert run_git(hub.origin, "cat-file", "blob", f"{preview['commit_sha']}:{PATH}") == raw_file(user, task["test_id"])
    assert run_git(hub.origin, "cat-file", "commit", preview["commit_sha"]).decode().split("\n\n", 1)[1] \
        == preview["commit_message"]
    assert names(hub) == ["on_main", "branch", "push", "branch", "pulls", "on_main", "branch", "create_pull"]
    assert operations(db, publication) == [(1, "done", "opened", None, 1)]

    work(ctx)
    assert (current(user, publication)["ci_status"], current(user, publication)["version"]) == ("pending", 3)
    hub.set_ci(preview["commit_sha"], "passed")
    work(ctx)
    assert (current(user, publication)["ci_status"], current(user, publication)["version"]) == ("passed", 4)
    hub.change(1, state="closed", merged=True)
    work(ctx)
    final = current(user, publication)
    assert (final["status"], final["pr_status"], final["ci_status"], final["version"]) == ("opened", "merged", "passed", 5)
    calls = len(hub.calls())
    work(ctx)
    assert len(hub.calls()) == calls and current(user, publication) == final
    assert kept(user, db, run_id) == before and before[0]["conclusion"] == "fail"
    assert history(db, task["id"]) == [
        (publication["id"], "requested", True, CONFIRMED),
        (publication["id"], "opened", False, "Открыт черновик PR."),
        *[(publication["id"], "opened", False, "Обновлено состояние PR или CI.")] * 3,
    ]

    assert preview_of(user, run_id) == existing(run_id, preview, url)
    other = clients().login()
    second, second_run = ready(db, other, repos)
    prepare(repos)
    assert preview_of(other, second_run) == existing(second_run, preview, url)
    confirm(other, second_run, preview, status=409, error="decision_not_allowed")
    confirm(user, run_id, preview, status=409, error="decision_not_allowed")
    assert len(hub.stored()) == 1


def test_lost_pr_response_is_reconciled_without_second_pr(user, db, repos, hub):
    task, run_id, preview, publication, key = confirmed(db, user, repos)
    before = kept(user, db, run_id)
    hub.fault("create_pull", "lost")
    ctx = context(repos, hub)
    work(ctx)
    lost = current(user, publication)
    assert (lost["status"], lost["version"], lost["pr_url"]) == ("unknown", 2, None)
    assert operations(db, publication) == [(1, "pull", None, None, None)]
    retry(user, lost, version=2, status=409, error="outcome_unknown")
    assert confirm(user, run_id, preview, key=key) == publication
    confirm(user, run_id, preview, status=409, error="decision_not_allowed")
    work(ctx)
    found = current(user, publication)
    assert (found["status"], found["version"], found["pr_url"], found["pr_status"]) == (
        "opened", 3, f"{TESTS_URL}/pull/1", "draft")
    assert len(hub.stored()) == 1 and len(hub.calls("create_pull")) == 1
    assert operations(db, publication) == [(1, "done", "opened", None, 1)]
    assert history(db, task["id"]) == [
        (publication["id"], "requested", True, CONFIRMED),
        (publication["id"], "unknown", False, "Проверяем результат отправки."),
        (publication["id"], "opened", False, "Найден черновик PR."),
    ]
    assert kept(user, db, run_id) == before


@pytest.mark.parametrize("method,fault,step", [
    ("push", "kill_before", "push"), ("push", "kill", "push"), ("create_pull", "kill", "pull"),
])
def test_killed_worker_recovers_at_send_boundary(user, db, repos, hub, tmp_path, method, fault, step):
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    before = kept(user, db, run_id)
    hub.fault(method, fault)
    log = tmp_path / "worker.log"
    first = worker(repos, hub, log)
    assert first.wait(timeout=60) == -signal.SIGKILL, log.read_text()
    assert status(db, publication) == "requested"
    assert operations(db, publication) == [(1, step, None, None, None)]
    pushed = hub.tip(publication["branch"])
    assert pushed == (None if fault == "kill_before" else preview["commit_sha"])
    assert len(hub.stored()) == (method == "create_pull")
    second = worker(repos, hub, log)
    try:
        wait_until(lambda: status(db, publication) == "opened")
    finally:
        second.terminate()
        assert second.wait(timeout=30) == 0, log.read_text()
    assert len(hub.stored()) == 1 and len(hub.calls("create_pull")) == 1
    assert len(hub.calls("push")) == (2 if fault == "kill_before" else 1)
    assert hub.tip(publication["branch"]) == preview["commit_sha"]
    assert operations(db, publication) == [(1, "done", "opened", None, 1)]
    tail = [(publication["id"], "unknown", False, "Проверяем результат отправки."),
            (publication["id"], "opened", False, "Найден черновик PR.")] if method == "create_pull" else [
            (publication["id"], "opened", False, "Открыт черновик PR.")]
    recorded = history(db, task["id"])
    refreshed = (publication["id"], "opened", False, publisher.NOTES["refreshed"])
    assert [row for row in recorded if row != refreshed] == [(publication["id"], "requested", True, CONFIRMED), *tail]
    assert recorded.count(refreshed) <= 1
    assert kept(user, db, run_id) == before


def test_ambiguous_reconciliation_keeps_unknown(user, db, repos, hub):
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    hub.fault("create_pull", "lost")
    ctx = context(repos, hub)
    work(ctx)
    moved = hub.commit(preview["commit_sha"], "Чужое изменение ветки")
    hub.set_branch(publication["branch"], moved)
    work(ctx, 2)
    assert state(user, publication) == ("unknown", None, 2)
    assert operations(db, publication) == [(1, "pull", None, "ambiguous", None)]
    retry(user, publication, version=2, status=409, error="outcome_unknown")
    assert len(hub.calls("create_pull")) == 1 and len(hub.stored()) == 1
    assert history(db, task["id"])[-1] == (publication["id"], "unknown", False, publisher.NOTES["ambiguous"])
    assert [row[3] for row in history(db, task["id"])].count(publisher.NOTES["ambiguous"]) == 1
    hub.set_branch(publication["branch"], preview["commit_sha"])
    work(ctx)
    assert state(user, publication) == ("opened", None, 3)
    assert len(hub.calls("create_pull")) == 1 and len(hub.stored()) == 1


def test_closed_pr_is_kept_after_lost_response(user, db, repos, hub):
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    hub.fault("create_pull", "lost")
    ctx = context(repos, hub)
    work(ctx)
    hub.change(1, state="closed")
    work(ctx)
    found = current(user, publication)
    assert (found["status"], found["pr_status"], found["pr_url"]) == ("opened", "closed", f"{TESTS_URL}/pull/1")
    assert history(db, task["id"])[-1] == (publication["id"], "opened", False, "Найден PR публикации.")
    assert len(hub.stored()) == 1 and len(hub.calls("create_pull")) == 1
    assert preview_of(user, run_id) == existing(run_id, preview, found["pr_url"])
    confirm(user, run_id, preview, status=409, error="decision_not_allowed")


def test_existing_pr_of_branch_is_saved_without_new_request(user, db, repos, hub):
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    stage_branch(db, repos, hub, publication, preview, run_id)
    hub.add_pull(publication["branch"], preview["commit_sha"])
    work(context(repos, hub))
    found = current(user, publication)
    assert (found["status"], found["pr_status"], found["pr_url"]) == ("opened", "open", f"{TESTS_URL}/pull/1")
    assert names(hub) == ["on_main", "branch", "pulls"]
    assert operations(db, publication) == [(1, "done", "opened", None, 1)]


def test_foreign_branch_is_not_overwritten_and_author_retries(user, clients, db, repos, hub):
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    before = kept(user, db, run_id)
    foreign = hub.commit(preview["base_sha"], "Чужая ветка")
    hub.set_branch(publication["branch"], foreign)
    ctx = context(repos, hub)
    work(ctx)
    failed = current(user, publication)
    assert state(user, publication) == ("failed", "branch_conflict", 2)
    assert hub.tip(publication["branch"]) == foreign and not hub.calls("push") and not hub.stored()
    other = clients().login()
    retry(other, failed, version=2, status=403, error="forbidden_not_owner")
    retry(user, failed, version=1, status=409, error="version_mismatch")
    hub.set_branch(publication["branch"], None)

    barrier, key = Barrier(2), secrets.token_hex(8)

    def send(chosen):
        barrier.wait(timeout=10)
        with user.connect("POST", f"/api/publications/{publication['id']}/retry",
                          {"expected_version": 2, "idempotency_key": chosen}) as response:
            return response.status, json.loads(response.read())

    with ThreadPoolExecutor(2) as workers:
        same = list(workers.map(send, [key, key]))
    assert [code for code, _ in same] == [200, 200] and same[0][1] == same[1][1]
    assert (same[0][1]["status"], same[0][1]["version"], same[0][1]["reason"]) == ("requested", 3, None)
    retry(user, failed, version=2, key=key, status=200)
    retry(user, failed, version=1, key=key, status=409, error="idempotency_conflict")
    retry(user, failed, version=3, status=409, error="decision_not_allowed")
    work(ctx)
    assert state(user, publication)[0] == "opened"
    assert operations(db, publication) == [(1, "done", "failed", "branch_conflict", None), (2, "done", "opened", None, 1)]
    assert [row[1:] for row in history(db, task["id"])] == [
        ("requested", True, CONFIRMED), ("failed", False, publisher.NOTES["branch_conflict"]),
        ("requested", True, "Публикация повторена."), ("opened", False, "Открыт черновик PR."),
    ]
    assert kept(user, db, run_id) == before


def test_concurrent_retries_with_different_keys(user, db, repos, hub):
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    hub.fault("create_pull", "rejected")
    work(context(repos, hub))
    barrier = Barrier(2)

    def send(_):
        barrier.wait(timeout=10)
        with user.connect("POST", f"/api/publications/{publication['id']}/retry",
                          {"expected_version": 2, "idempotency_key": secrets.token_hex(8)}) as response:
            return response.status, json.loads(response.read())

    with ThreadPoolExecutor(2) as workers:
        results = list(workers.map(send, range(2)))
    assert sorted(code for code, _ in results) == [200, 409]
    assert next(body for code, body in results if code == 409)["code"] == "version_mismatch"
    assert state(user, publication) == ("requested", None, 3)


@pytest.mark.parametrize("method", ["push", "create_pull"])
def test_rejected_request_allows_unchanged_retry(user, db, repos, hub, method):
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    before = kept(user, db, run_id)
    hub.fault(method, "rejected")
    ctx = context(repos, hub)
    work(ctx)
    assert state(user, publication) == ("failed", "github_rejected", 2)
    assert hub.tip(publication["branch"]) == (preview["commit_sha"] if method == "create_pull" else None)
    assert not hub.stored()
    assert kept(user, db, run_id) == before
    assert retry(user, publication, version=2)["status"] == "requested"
    work(ctx)
    assert state(user, publication) == ("opened", None, 4)
    assert len(hub.stored()) == 1 and len(hub.calls("push")) == (2 if method == "push" else 1)
    assert operations(db, publication) == [(1, "done", "failed", "github_rejected", None),
                                           (2, "done", "opened", None, 1)]
    assert kept(user, db, run_id) == before


@pytest.mark.parametrize("field", ["pr_body", "commit_message", "commit_sha", "content"])
def test_mismatch_before_sending_stops_publication(user, db, repos, hub, field):
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    before = kept(user, db, run_id)
    with db.transaction():
        db.execute("SET LOCAL session_replication_role = replica")
        if field == "content":
            db.execute("""
                UPDATE qa.tests SET content = content || '\\x0a'::bytea,
                       file_sha256 = encode(sha256(content || '\\x0a'::bytea), 'hex') WHERE id = %s
            """, (task["test_id"],))
        else:
            value = "e" * 40 if field == "commit_sha" else preview[field] + "Добавлено после подтверждения.\n"
            db.execute(f"UPDATE qa.previews SET {field} = %s WHERE run_id = %s", (value, run_id))
    work(context(repos, hub))
    assert state(user, publication) == ("failed", "check_failed", 2)
    assert hub.calls() == [] and hub.tip(publication["branch"]) is None
    retry(user, publication, version=2, status=409, error="decision_not_allowed")
    assert kept(user, db, run_id) == before


def test_unavailable_registry_neither_sends_nor_cancels(user, db, repos, hub):
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    ctx = context(repos, hub)
    with registry.connect("postgres") as holder, holder.transaction():
        holder.execute("LOCK TABLE access.accounts IN ACCESS EXCLUSIVE MODE")
        started = time.monotonic()
        work(ctx)
        assert time.monotonic() - started < 10
    assert state(user, publication) == ("requested", None, 1)
    assert operations(db, publication) == [] and hub.calls() == []
    work(ctx)
    assert state(user, publication)[0] == "opened"


@pytest.mark.parametrize("change", ["revoke", "suspend_resume", "failed_suspend"])
def test_lost_access_before_sending_cancels(user, db, repos, hub, change):
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    before = kept(user, db, run_id)
    ctx = context(repos, hub)
    login = user.credentials["login"]
    if change == "failed_suspend":
        hub.fault("create_pull", "rejected")
        work(ctx)
        assert state(user, publication) == ("failed", "github_rejected", 2)
    calls = len(hub.calls())
    if change == "revoke":
        registry.set_state(login, "revoke")
    else:
        registry.set_state(login, "suspend")
        registry.set_state(login, "resume")
    if change == "failed_suspend":
        user.login()
        retry(user, publication, version=2, status=409, error="decision_not_allowed")
    work(ctx)
    reason = "access_revoked" if change == "revoke" else "access_suspended"
    cancelled = db.execute("SELECT status, reason, version FROM qa.publications WHERE id = %s",
                           (publication["id"],)).fetchone()
    assert cancelled == ("cancelled", reason, 3 if change == "failed_suspend" else 2)
    assert len(hub.calls()) == calls and not hub.stored()
    assert history(db, task["id"])[-1] == (publication["id"], "cancelled", False, publisher.NOTES[reason])
    if change == "revoke":
        return
    user.login()
    retry(user, publication, version=cancelled[2], status=409, error="decision_not_allowed")
    renewed = confirm(user, run_id, preview_of(user, run_id))
    work(ctx)
    assert (current(user, renewed)["status"], status(db, publication)) == ("opened", "cancelled")
    assert len(hub.stored()) == 1
    assert kept(user, db, run_id) == before


@pytest.mark.parametrize("fault,outcome", [("lost", ("opened", None)), ("unavailable", ("cancelled", "access_revoked"))])
def test_lost_access_after_sending_allows_only_reconciliation(user, db, repos, hub, fault, outcome):
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    hub.fault("create_pull", fault)
    ctx = context(repos, hub)
    work(ctx)
    assert state(user, publication) == ("unknown", None, 2)
    registry.set_state(user.credentials["login"], "revoke")
    work(ctx)
    saved = db.execute("SELECT status, reason, pr_url FROM qa.publications WHERE id = %s",
                       (publication["id"],)).fetchone()
    assert saved[:2] == outcome
    assert saved[2] == (f"{TESTS_URL}/pull/1" if fault == "lost" else None)
    assert len(hub.calls("create_pull")) == 1 and len(hub.stored()) == (fault == "lost")
    assert operations(db, publication) == [
        (1, "done", outcome[0], outcome[1], 1 if fault == "lost" else None)]


@pytest.mark.parametrize("method", ["push", "create_pull"])
def test_catalog_change_during_sending_keeps_reconciliation(user, db, repos, hub, method):
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    hub.fault(method, "crash")
    ctx = context(repos, hub)
    with pytest.raises(Crash):
        work(ctx)
    assert operations(db, publication) == [(1, "push" if method == "push" else "pull", None, None, None)]
    advance_base(db, repos, {"README.md": b"vibe-chat-e2e next\n"}, "Новая база каталога")
    prepare(repos)
    prepare(repos)
    if method == "push":
        assert state(user, publication) == ("failed", "diff_changed", 2)
        assert operations(db, publication) == [(1, "done", "failed", "diff_changed", None)]
        work(ctx)
        assert not hub.stored() and not hub.calls("create_pull")
        return
    assert status(db, publication) == "requested"
    assert preview_of(user, run_id)["base_sha"] != preview["base_sha"]
    work(ctx)
    found = current(user, publication)
    assert (found["status"], found["version"], found["preview"]) == ("opened", 3, preview)
    assert len(hub.stored()) == 1 and len(hub.calls("create_pull")) == 1
    assert preview_of(user, run_id)["existing_url"] == found["pr_url"]


def test_same_file_in_catalog_is_shown_instead_of_new_pr(user, db, repos, hub):
    task, run_id = ready(db, user, repos)
    content = raw_file(user, task["test_id"])
    moved = "tests/model-reload.users.ts"
    base = advance_base(db, repos, {moved: content}, "Тест в постоянном наборе")
    prepare(repos)
    assert preview_of(user, run_id) == existing(run_id, {"base_sha": base, "file_sha256": hashed(content)},
                                                f"{TESTS_URL}/blob/{base}/{moved}")
    confirm(user, run_id, {"base_sha": base, "file_sha256": hashed(content), "diff_sha256": None},
            status=409, error="decision_not_allowed")

    other_task, other_run, preview, publication, _ = confirmed(db, user, repos, "draft")
    draft = raw_file(user, other_task["test_id"])
    newest = advance_base(db, repos, {"tests/draft.users.ts": draft}, "Такой же тест слит")
    ctx = context(repos, hub)
    work(ctx)
    assert state(user, publication) == ("requested", None, 1) and hub.calls() == []
    prepare(repos)
    assert state(user, publication) == ("failed", "already_exists", 2)
    assert preview_of(user, other_run)["existing_url"] == f"{TESTS_URL}/blob/{newest}/tests/draft.users.ts"
    work(ctx)
    assert hub.calls() == [] and operations(db, publication) == []
    retry(user, publication, version=2, status=409, error="decision_not_allowed")


@pytest.mark.parametrize("change,reason", [("main", "diff_changed"), ("branch", "branch_conflict")])
def test_remote_is_rechecked_before_pr_request(user, db, repos, hub, monkeypatch, change, reason):
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    before = kept(user, db, run_id)
    parent = text_git(hub.origin, "rev-parse", preview["base_sha"] + "~1")
    real = hub.pulls

    def pulls(branch):
        found = real(branch)
        if change == "main":
            hub.set_branch("main", parent)
        else:
            hub.set_branch(branch, hub.commit(preview["commit_sha"], "Чужое изменение ветки"))
        return found

    monkeypatch.setattr(hub, "pulls", pulls)
    work(context(repos, hub))
    assert state(user, publication) == ("failed", reason, 2)
    assert names(hub) == ["on_main", "branch", "push", "branch", "pulls", "on_main", *(["branch"] * (change == "branch"))]
    assert not hub.stored() and operations(db, publication) == [(1, "done", "failed", reason, None)]
    assert kept(user, db, run_id) == before


@pytest.mark.parametrize("merged,final", [(True, "passed"), (False, "failed")])
def test_ci_is_read_until_final_after_close(user, db, repos, hub, monkeypatch, merged, final):
    monkeypatch.setattr(publisher, "REFRESH_SECONDS", 0)
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    ctx = context(repos, hub)
    work(ctx)
    hub.change(1, state="closed", merged=merged)
    work(ctx)
    status_name = "merged" if merged else "closed"
    item = current(user, publication)
    assert (item["pr_status"], item["ci_status"], item["version"]) == (status_name, "pending", 3)
    hub.set_ci(preview["commit_sha"], final)
    work(ctx)
    item = current(user, publication)
    assert (item["pr_status"], item["ci_status"], item["version"]) == (status_name, final, 4)
    calls = len(hub.calls())
    work(ctx)
    assert len(hub.calls()) == calls and current(user, publication) == item


@pytest.mark.parametrize("field", ["head", "base"])
def test_changed_pr_is_not_attributed_to_publication(user, db, repos, hub, monkeypatch, field):
    monkeypatch.setattr(publisher, "REFRESH_SECONDS", 0)
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    ctx = context(repos, hub)
    work(ctx)
    value = hub.commit(preview["commit_sha"], "Другое содержимое PR") if field == "head" else "release"
    hub.change(1, state="closed", merged=True, **{field: value})
    hub.set_ci(preview["commit_sha"], "passed")
    work(ctx, 2)
    item = current(user, publication)
    assert (item["status"], item["pr_status"], item["ci_status"], item["version"]) == ("opened", "draft", None, 2)
    assert names(hub).count("push") == 1 and names(hub).count("create_pull") == 1 and "ci" not in names(hub)


def test_base_missing_on_main_is_not_sent(user, db, repos, hub):
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    hub.set_branch("main", text_git(hub.origin, "rev-parse", preview["base_sha"] + "~1"))
    work(context(repos, hub))
    assert state(user, publication) == ("failed", "diff_changed", 2)
    assert names(hub) == ["on_main"] and hub.tip(publication["branch"]) is None


def test_publication_in_work_elsewhere_is_skipped(user, db, repos, hub):
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    ctx = context(repos, hub)
    with registry.connect("qa_runner") as holder:
        holder.execute(f"SELECT pg_advisory_lock({publisher.WORKER})", (publication["id"],))
        work(ctx)
        assert hub.calls() == [] and operations(db, publication) == []
        holder.execute(f"SELECT pg_advisory_unlock({publisher.WORKER})", (publication["id"],))
    work(ctx)
    assert state(user, publication)[0] == "opened" and len(hub.stored()) == 1


def test_without_github_client_nothing_is_sent(user, db, repos):
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    ctx = context(repos)
    work(ctx, 2)
    assert state(user, publication) == ("requested", None, 1) and operations(db, publication) == []
    registry.set_state(user.credentials["login"], "suspend")
    work(ctx)
    assert db.execute("SELECT status, reason FROM qa.publications WHERE id = %s",
                      (publication["id"],)).fetchone() == ("cancelled", "access_suspended")


def test_roles_and_rules_of_operation_journal(user, db, repos, hub):
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    hub.fault("create_pull", "rejected")
    work(context(repos, hub))
    target = publication["id"]
    for role, query in (
        ("qa_api", "SELECT * FROM qa.publication_operations"),
        ("qa_api", "INSERT INTO qa.publication_operations (publication_id, attempt, branch, commit_sha) "
                   f"VALUES ('{target}', 2, 'qa/{target}', '{'a' * 40}')"),
        ("qa_api", "UPDATE qa.publications SET pr_url = NULL"),
        ("qa_api", f"UPDATE qa.publications SET status = 'cancelled', reason = 'access_revoked', "
                   f"version = version + 1 WHERE id = '{target}'"),
        ("qa_runner", "DELETE FROM qa.publication_operations"),
        ("qa_runner", "UPDATE qa.publication_operations SET commit_sha = commit_sha"),
        ("qa_runner", "UPDATE qa.publication_operations SET step = 'pull'"),
        ("qa_runner", f"UPDATE qa.publications SET status = 'requested', reason = NULL, version = version + 1 "
                      f"WHERE id = '{target}'"),
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            registry.run(role, query)
    retry(user, publication, version=2)
    insert = """
        INSERT INTO qa.publication_operations (publication_id, attempt, branch, commit_sha) VALUES (%s, %s, %s, %s)
    """
    for attempt, commit in ((2, "f" * 40), (3, preview["commit_sha"]), (1, preview["commit_sha"])):
        with pytest.raises(psycopg.errors.CheckViolation):
            registry.run("qa_runner", insert, (target, attempt, publication["branch"], commit))
    registry.run("qa_runner", insert, (target, 2, publication["branch"], preview["commit_sha"]))
    with pytest.raises(psycopg.errors.UniqueViolation):
        registry.run("qa_runner", insert, (target, 3, publication["branch"], preview["commit_sha"]))
    registry.run("qa_runner", "UPDATE qa.publication_operations SET step = 'pull' WHERE publication_id = %s AND attempt = 2",
                 (target,))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        registry.run("qa_runner", "UPDATE qa.publication_operations SET step = 'push' WHERE publication_id = %s "
                                  "AND attempt = 2", (target,))
    with pytest.raises(psycopg.errors.CheckViolation):
        registry.run("qa_runner", "UPDATE qa.publication_operations SET step = 'done' WHERE publication_id = %s "
                                  "AND attempt = 2", (target,))
    for url in ("https://evil.test/pull/1", None):
        with pytest.raises(psycopg.errors.CheckViolation):
            registry.run("qa_runner", """
                UPDATE qa.publications SET status = 'opened', pr_url = %s, pr_status = 'draft', version = version + 1
                WHERE id = %s
            """, (url, target))
    assert db.execute("SELECT key FROM qa.publication_operations WHERE publication_id = %s ORDER BY attempt",
                      (target,)).fetchall() == [(f"{target}/1",), (f"{target}/2",)]


def hashed(content):
    return hashlib.sha256(content).hexdigest()
