import asyncio
import hashlib
import json
import os
import secrets
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC
from threading import Barrier

import psycopg
import pytest

from access.tests import test_registry as registry
from apps.qa.changes.reader import CHAT, TESTS, Repositories
from apps.qa.runner import files as safety
from app import actions, planner, publisher
from conftest import ORIGIN
from test_flow import advance, agent_test, waiting
from test_generation import ACCEPT, CASES, E2E, Model, dsn, make_task

TESTS_URL = "https://github.com/example/vibe-chat-e2e"
PUBLISHING = publisher.Publishing(ORIGIN, TESTS_URL)
PATH = "tests/model-reload.generated.users.ts"
TITLE = "Выбранная модель после обновления вкладки"
GIT_ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C",
    "GIT_AUTHOR_NAME": "QA", "GIT_AUTHOR_EMAIL": "qa@example.invalid",
    "GIT_COMMITTER_NAME": "QA", "GIT_COMMITTER_EMAIL": "qa@example.invalid",
}


def run_git(path, *args, env=None, data=None):
    return subprocess.run(["git", "-C", str(path), *args], env=GIT_ENV | (env or {}), input=data, check=True,
                          capture_output=True).stdout


def text_git(path, *args):
    return run_git(path, *args).decode().strip()


def snapshot(path):
    entries = sorted((item.name, item.stat().st_size, item.stat().st_mtime_ns) for item in (path / ".git").iterdir())
    return (text_git(path, "rev-parse", "HEAD"), text_git(path, "for-each-ref", "--format=%(refname) %(objectname)"),
            text_git(path, "status", "--porcelain=v1", "--untracked-files=all"), entries)


@pytest.fixture(scope="module", autouse=True)
def source_untouched():
    before = snapshot(E2E)
    yield
    assert snapshot(E2E) == before


@pytest.fixture
def repos(tmp_path, db):
    tests = tmp_path / TESTS
    run_git(tmp_path, "clone", "--quiet", "--no-hardlinks", str(E2E), str(tests))
    chat = tmp_path / CHAT
    chat.mkdir()
    run_git(chat, "init", "--quiet", "-b", "main")
    (chat / "README.md").write_bytes(b"chat\n")
    run_git(chat, "add", "-A")
    run_git(chat, "commit", "--quiet", "-m", "chat")
    sha = text_git(tests, "rev-parse", "refs/heads/main")
    scenarios = [item["scenario_id"] for item in json.loads((tests / "specs/scenarios.json").read_bytes())["scenarios"]]
    db.execute("DELETE FROM qa.catalog")
    db.execute("INSERT INTO qa.catalog (catalog_sha, scenario_ids) VALUES (%s, %s)", (sha, scenarios))
    yield {"repositories": Repositories({CHAT: str(chat), TESTS: str(tests)}), "sha": sha, "tests": tests,
           "root": tmp_path}
    db.execute("DELETE FROM qa.catalog")


def ready(db, user, repos, case="model", text=None):
    task_id = make_task(db, user, case, test_sha=repos["sha"])
    if text:
        db.execute("UPDATE qa.tasks SET text = %s WHERE id = %s", (text, task_id))
    assert advance(repos, task_id, Model(ACCEPT))[:2] == ("ready", None)
    task = user.request("GET", f"/api/tasks/{task_id}")
    db.execute("""
        UPDATE qa.runs SET status = 'finished', conclusion = 'fail', reasons = '{"Нарушено утверждение a6."}',
                           started_at = now(), finished_at = now(), version = 3 WHERE id = %s
    """, (task["first_run_id"],))
    return task, task["first_run_id"]


def prepare(repos, publishing=PUBLISHING):
    asyncio.run(planner.previews(planner.Context(dsn(), repos["repositories"], None, None, publishing)))


def advance_base(db, repos, files, message):
    for name, content in files.items():
        target = repos["tests"] / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    run_git(repos["tests"], "add", "-A")
    run_git(repos["tests"], "commit", "--quiet", "-m", message)
    sha = text_git(repos["tests"], "rev-parse", "refs/heads/main")
    db.execute("UPDATE qa.catalog SET catalog_sha = %s", (sha,))
    return sha


def confirm(user, run, preview, *, status=201, error=None, key=None, version=3, **changes):
    body = {"expected_version": version, "base_sha": preview["base_sha"], "file_sha256": preview["file_sha256"],
            "diff_sha256": preview["diff_sha256"] or "0" * 64, "idempotency_key": key or secrets.token_hex(8)}
    return user.request("POST", f"/api/runs/{run}/publications", body | changes, status=status, error=error)


def preview_of(user, run_id, **expected):
    return user.request("GET", f"/api/runs/{run_id}/publication-preview", **expected)


def raw_file(user, test_id):
    with user.connect("GET", f"/api/tests/{test_id}/file") as response:
        assert response.status == 200
        return response.read()


def added(diff):
    return "".join(line[1:] for line in diff.split("@@\n", 1)[1].splitlines(keepends=True))


def events(db, task_id):
    return db.execute("""
        SELECT type, object_id, status, actor IS NOT NULL, detail FROM qa.events
        WHERE task_id = %s AND type IN ('preview_changed', 'publication_changed') ORDER BY seq
    """, (task_id,)).fetchall()


def committed_at(db, run_id, base):
    return db.execute("SELECT committed_at FROM qa.previews WHERE run_id = %s AND base_sha = %s",
                      (run_id, base)).fetchone()[0]


def reproduce(repos, preview, stamp):
    copy = repos["root"] / ("check-" + secrets.token_hex(4))
    run_git(repos["root"], "clone", "--quiet", "--no-hardlinks", str(repos["tests"]), str(copy))
    run_git(copy, "checkout", "--quiet", "--detach", preview["base_sha"])
    patch = repos["root"] / (copy.name + ".diff")
    patch.write_bytes(preview["diff"].encode())
    run_git(copy, "apply", "--check", "--index", str(patch))
    run_git(copy, "apply", "--index", str(patch))
    changes = text_git(copy, "diff", "--cached", "--name-status", "--no-renames")
    tree = text_git(copy, "write-tree")
    when = f"@{int(stamp.astimezone(UTC).timestamp())} +0000"
    identity = {"GIT_AUTHOR_NAME": publisher.AUTHOR[0], "GIT_AUTHOR_EMAIL": publisher.AUTHOR[1],
                "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_NAME": publisher.AUTHOR[0],
                "GIT_COMMITTER_EMAIL": publisher.AUTHOR[1], "GIT_COMMITTER_DATE": when}
    commit = run_git(copy, "commit-tree", tree, "-p", preview["base_sha"], "-F", "-", env=identity,
                     data=preview["commit_message"].encode()).decode().strip()
    return changes, (copy / preview["path"]).read_bytes(), commit


def permanent(db):
    return (db.execute("SELECT * FROM qa.saved_scenarios ORDER BY scenario_id").fetchall(),
            db.execute("SELECT catalog_sha, scenario_ids FROM qa.catalog").fetchall())


def test_preview_and_confirmation_on_local_git(user, clients, db, repos):
    task, run_id = ready(db, user, repos)
    other = clients().login()
    run_before = user.request("GET", f"/api/runs/{run_id}")
    report_before = user.request("GET", f"/api/runs/{run_id}/report")
    stored = permanent(db)
    refs = text_git(repos["tests"], "for-each-ref", "--format=%(refname) %(objectname)")
    preview_of(user, run_id, status=409, error="preview_pending")
    prepare(repos)
    preview = preview_of(user, run_id)
    assert preview_of(other, run_id) == preview
    content = raw_file(user, task["test_id"])
    blob = run_git(repos["tests"], "hash-object", "--stdin", data=content).decode().strip()
    assert preview["run_id"] == run_id and preview["base_sha"] == repos["sha"] and preview["path"] == PATH
    assert preview["file_sha256"] == hashlib.sha256(content).hexdigest() == run_before["file_sha256"]
    assert preview["diff_sha256"] == hashlib.sha256(preview["diff"].encode()).hexdigest()
    assert preview["existing_url"] is None
    assert preview["diff"].startswith(
        f"diff --git a/{PATH} b/{PATH}\nnew file mode 100644\nindex {'0' * 40}..{blob}\n--- /dev/null\n+++ b/{PATH}\n@@ "
    )
    assert preview["diff"].count("diff --git ") == 1 and added(preview["diff"]).encode() == content
    changes, data, commit = reproduce(repos, preview, committed_at(db, run_id, repos["sha"]))
    assert (changes, data, commit) == (f"A\t{PATH}", content, preview["commit_sha"])
    report_url = f"{ORIGIN}/qa/#/tasks/{task['id']}/runs/{run_id}"
    assert preview["pr_title"] == f"QA {task['id']}: {TITLE}"
    assert preview["commit_message"] == (f"{preview['pr_title']}\n\nСценарий: model-reload\nФайл: {PATH}\n"
                                         f"SHA-256 файла: {preview['file_sha256']}\n")
    assert f"- Отчёт: {report_url}\n" in preview["pr_body"] and f"`{repos['sha']}`" in preview["pr_body"]
    public = [preview[key] for key in ("diff", "commit_message", "pr_title", "pr_body")]
    for value in public:
        safety.scan(value.encode())
        for private in ("Секретный текст задачи", user.me["display_name"], user.credentials["login"],
                        "test-0123456789abcdef", "Неверное имя", "rsh_", "Нарушено утверждение"):
            assert private not in value
    for value in public[1:]:
        assert "Claude Haiku" not in value and "После обновления вкладки выбранная" not in value

    for field, value in (("path", "tests/x.ts"), ("content", "x"), ("command", "git push"), ("author", "prt_x"),
                         ("repository", "https://example.com/x.git"), ("branch", "main"), ("run_id", run_id)):
        confirm(user, run_id, preview, status=422, error="validation_error", **{field: value})
    confirm(other, run_id, preview, status=403, error="forbidden_not_owner")
    confirm(user, run_id, preview, version=2, status=409, error="version_mismatch")
    for field in ("base_sha", "file_sha256", "diff_sha256"):
        confirm(user, run_id, preview, status=409, error="version_mismatch",
                **{field: "f" * (40 if field == "base_sha" else 64)})
    key = secrets.token_hex(8)
    publication = confirm(user, run_id, preview, key=key)
    assert publication == {
        "id": publication["id"], "version": 1, "task_id": task["id"], "run_id": run_id,
        "initiator": {"id": user.me["id"], "display_name": user.me["display_name"]},
        "created_at": publication["created_at"], "updated_at": publication["created_at"], "status": "requested",
        "preview": preview, "branch": "qa/" + publication["id"], "report_url": report_url, "pr_url": None,
        "pr_status": None, "ci_status": None, "reason": None,
    }
    run_git(repos["tests"], "check-ref-format", "refs/heads/" + publication["branch"])
    assert confirm(user, run_id, preview, key=key) == publication
    confirm(user, run_id, preview, key=key, status=409, error="idempotency_conflict", expected_version=2)
    confirm(user, run_id, preview, status=409, error="decision_not_allowed")
    for client in (user, other):
        assert client.request("GET", f"/api/tasks/{task['id']}/publications") == [publication]
        assert client.request("GET", f"/api/publications/{publication['id']}") == publication
    retry = f"/api/publications/{publication['id']}/retry"
    other.request("POST", retry, {"expected_version": 1, "idempotency_key": secrets.token_hex(8)},
                  status=403, error="forbidden_not_owner")
    user.request("POST", retry, {"expected_version": 2, "idempotency_key": secrets.token_hex(8)},
                 status=409, error="version_mismatch")
    user.request("POST", retry, {"expected_version": 1, "idempotency_key": secrets.token_hex(8)},
                 status=409, error="decision_not_allowed")

    seq = registry.run("qa_runner", """
        SELECT s.suspension_seq FROM qa.profiles p, access.account_status(p.account_id) s WHERE p.id = %s
    """, (user.me["id"],))[0][0]
    assert db.execute("SELECT suspension_seq, preview_id IS NOT NULL FROM qa.publications").fetchall() == [(seq, True)]
    assert user.request("GET", f"/api/runs/{run_id}") == run_before
    assert user.request("GET", f"/api/runs/{run_id}/report") == report_before
    assert permanent(db) == stored
    assert text_git(repos["tests"], "for-each-ref", "--format=%(refname) %(objectname)") == refs
    assert text_git(repos["tests"], "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert events(db, task["id"]) == [
        ("preview_changed", run_id, None, False, "Подготовлен diff."),
        ("publication_changed", publication["id"], "requested", True, "Публикация подтверждена."),
    ]
    prepare(repos)
    assert db.execute("SELECT count(*) FROM qa.previews").fetchone() == (1,)


def test_change_after_confirmation_requires_new_decision(user, db, repos):
    task, run_id = ready(db, user, repos)
    content = raw_file(user, task["test_id"])
    prepare(repos)
    first = preview_of(user, run_id)
    old = confirm(user, run_id, first)
    second_base = advance_base(db, repos, {"README.md": b"vibe-chat-e2e\n"}, "Новая версия описания")
    preview_of(user, run_id, status=409, error="preview_pending")
    confirm(user, run_id, first, status=409, error="preview_pending")
    prepare(repos)
    second = preview_of(user, run_id)
    assert second["base_sha"] == second_base and second["diff"] == first["diff"]
    assert second["commit_sha"] != first["commit_sha"]
    failed = user.request("GET", f"/api/publications/{old['id']}")
    assert (failed["status"], failed["reason"], failed["version"]) == ("failed", "diff_changed", 2)
    assert failed["preview"] == first
    user.request("POST", f"/api/publications/{old['id']}/retry", {
        "expected_version": 2, "idempotency_key": secrets.token_hex(8)}, status=409, error="decision_not_allowed")
    confirm(user, run_id, first, status=409, error="version_mismatch")
    renewed = confirm(user, run_id, second)
    assert renewed["id"] != old["id"] and renewed["branch"] == "qa/" + renewed["id"]

    third_base = advance_base(db, repos, {PATH: content}, "Созданный тест")
    prepare(repos)
    existing = preview_of(user, run_id)
    assert existing == {
        "run_id": run_id, "base_sha": third_base, "file_sha256": first["file_sha256"], "path": PATH,
        "diff_sha256": None, "diff": None, "commit_sha": None, "commit_message": None, "pr_title": None,
        "pr_body": None, "existing_url": f"{TESTS_URL}/blob/{third_base}/{PATH}",
    }
    replaced = user.request("GET", f"/api/publications/{renewed['id']}")
    assert (replaced["status"], replaced["reason"]) == ("failed", "already_exists")
    confirm(user, run_id, existing, status=409, error="decision_not_allowed")

    edited = content.replace(b"Claude Haiku 5.5", b"Claude Haiku 5.6")
    fourth_base = advance_base(db, repos, {PATH: edited}, "Правка созданного теста")
    prepare(repos)
    modified = preview_of(user, run_id)
    old_blob = run_git(repos["tests"], "hash-object", "--stdin", data=edited).decode().strip()
    new_blob = run_git(repos["tests"], "hash-object", "--stdin", data=content).decode().strip()
    assert modified["base_sha"] == fourth_base and modified["diff"].startswith(
        f"diff --git a/{PATH} b/{PATH}\nindex {old_blob}..{new_blob} 100644\n--- a/{PATH}\n+++ b/{PATH}\n@@ "
    )
    changes, data, commit = reproduce(repos, modified, committed_at(db, run_id, fourth_base))
    assert (changes, data, commit) == (f"M\t{PATH}", content, modified["commit_sha"])
    assert confirm(user, run_id, modified)["status"] == "requested"
    assert [row[1:] for row in events(db, task["id"]) if row[0] == "preview_changed"] == [
        (run_id, None, False, "Подготовлен diff."),
        (run_id, None, False, "Подготовлен новый diff: изменилась версия репозитория тестов."),
        (run_id, None, False, "Такой же файл уже есть в репозитории тестов."),
        (run_id, None, False, "Подготовлен новый diff: изменилась версия репозитория тестов."),
    ]
    assert [row[1:] for row in events(db, task["id"]) if row[0] == "publication_changed" and row[2] == "failed"] == [
        (old["id"], "failed", False, publisher.STALE["diff_changed"]),
        (renewed["id"], "failed", False, publisher.STALE["already_exists"]),
    ]
    assert user.request("GET", f"/api/runs/{run_id}")["version"] == 3


def test_concurrent_confirmations(user, db, repos):
    task, run_id = ready(db, user, repos)
    draft, draft_run = ready(db, user, repos, "draft")
    prepare(repos)
    preview, other = preview_of(user, run_id), preview_of(user, draft_run)
    barrier = Barrier(2)

    def send(item):
        barrier.wait(timeout=10)
        run, body, key = item
        with user.connect("POST", f"/api/runs/{run}/publications", {
            "expected_version": 3, "base_sha": body["base_sha"], "file_sha256": body["file_sha256"],
            "diff_sha256": body["diff_sha256"], "idempotency_key": key,
        }) as response:
            return response.status, json.loads(response.read())

    with ThreadPoolExecutor(2) as workers:
        results = list(workers.map(send, [(run_id, preview, secrets.token_hex(8)) for _ in range(2)]))
    assert sorted(status for status, _ in results) == [201, 409]
    assert next(body for status, body in results if status == 409)["code"] == "decision_not_allowed"
    barrier.reset()
    key = secrets.token_hex(8)
    with ThreadPoolExecutor(2) as workers:
        same = list(workers.map(send, [(draft_run, other, key) for _ in range(2)]))
    assert [status for status, _ in same] == [201, 201] and same[0][1] == same[1][1]
    rows = db.execute("SELECT task_id, status FROM qa.publications ORDER BY task_id").fetchall()
    assert sorted(rows) == sorted([(task["id"], "requested"), (draft["id"], "requested")])


def test_previous_base_returns_and_expires_confirmation(user, db, repos):
    task, run_id = ready(db, user, repos)
    prepare(repos)
    first = preview_of(user, run_id)
    second_base = advance_base(db, repos, {"README.md": b"version two\n"}, "Вторая версия")
    prepare(repos)
    second = preview_of(user, run_id)
    assert second["base_sha"] == second_base != first["base_sha"]
    old = confirm(user, run_id, second)
    run_git(repos["tests"], "switch", "-q", "-c", "second")
    run_git(repos["tests"], "branch", "-f", "main", first["base_sha"])
    run_git(repos["tests"], "switch", "-q", "main")
    db.execute("UPDATE qa.catalog SET catalog_sha = %s", (first["base_sha"],))
    confirm(user, run_id, first, status=409, error="decision_not_allowed")
    prepare(repos)
    prepare(repos)
    assert preview_of(user, run_id) == first
    expired = user.request("GET", f"/api/publications/{old['id']}")
    assert (expired["status"], expired["reason"], expired["version"]) == ("failed", "diff_changed", 2)
    assert expired["preview"] == second
    renewed = confirm(user, run_id, first)
    assert renewed["id"] != old["id"]
    db.execute("UPDATE qa.publications SET status = 'unknown', version = 2 WHERE id = %s", (renewed["id"],))
    db.execute("UPDATE qa.catalog SET catalog_sha = %s", (second_base,))
    prepare(repos)
    unknown = user.request("GET", f"/api/publications/{renewed['id']}")
    assert (unknown["status"], unknown["reason"], unknown["version"]) == ("unknown", None, 2)
    confirm(user, run_id, second, status=409, error="decision_not_allowed")
    assert [row[1:] for row in events(db, task["id"]) if row[0] == "publication_changed"] == [
        (old["id"], "requested", True, "Публикация подтверждена."),
        (old["id"], "failed", False, publisher.STALE["diff_changed"]),
        (renewed["id"], "requested", True, "Публикация подтверждена."),
    ]
    assert db.execute("SELECT count(*) FROM qa.previews").fetchone() == (2,)


def test_deferred_run_does_not_block_other_runs(user, db, repos, monkeypatch):
    _, blocked = ready(db, user, repos)
    _, latest = ready(db, user, repos, case="draft")
    real = publisher.build_preview

    def build(context, item):
        if item["run_id"] == blocked:
            raise publisher.Deferred("check_unavailable")
        return real(context, item)

    def count(run_id):
        return db.execute("SELECT count(*) FROM qa.previews WHERE run_id = %s", (run_id,)).fetchone()[0]
    monkeypatch.setattr(publisher, "LIMIT", 1)
    monkeypatch.setattr(publisher, "build_preview", build)
    context = planner.Context(dsn(), repos["repositories"], None, None, PUBLISHING)
    asyncio.run(planner.previews(context))
    assert (count(blocked), count(latest), list(context.deferred)) == (0, 0, [blocked])
    asyncio.run(planner.previews(context))
    assert (count(blocked), count(latest), list(context.deferred)) == (0, 1, [blocked])
    monkeypatch.setattr(publisher, "build_preview", real)
    asyncio.run(planner.previews(context))
    assert (count(blocked), count(latest)) == (0, 1)
    context.deferred[blocked] = 0
    asyncio.run(planner.previews(context))
    assert (count(blocked), count(latest), context.deferred) == (1, 1, {})


def test_planner_loop_keeps_deferred_runs_between_passes(user, db, repos, monkeypatch):
    _, blocked = ready(db, user, repos)
    _, latest = ready(db, user, repos, case="draft")
    real = publisher.build_preview

    def build(context, item):
        if item["run_id"] == blocked:
            raise publisher.Deferred("check_unavailable")
        return real(context, item)
    monkeypatch.setattr(publisher, "LIMIT", 1)
    monkeypatch.setattr(publisher, "build_preview", build)
    context = planner.Context(dsn(), repos["repositories"], None, None, PUBLISHING)

    async def main():
        stop = asyncio.Event()
        server = asyncio.create_task(planner.serve(context, stop))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 30
        while not db.execute("SELECT 1 FROM qa.previews WHERE run_id = %s", (latest,)).fetchone():
            assert loop.time() < deadline and not server.done()
            await asyncio.sleep(0.2)
        stop.set()
        await server
    asyncio.run(main())
    assert db.execute("SELECT count(*) FROM qa.previews WHERE run_id = %s", (blocked,)).fetchone() == (0,)
    assert list(context.deferred) == [blocked]


def test_confirmation_waits_for_new_preview_without_deadlock(user, db, repos):
    task, run_id = ready(db, user, repos)
    prepare(repos)
    first = preview_of(user, run_id)
    second_base = advance_base(db, repos, {"README.md": b"vibe-chat-e2e\n"}, "Новая версия описания")

    async def candidate():
        async with await planner.connect(dsn()) as conn:
            return await publisher.claim(conn, [])
    item = asyncio.run(candidate())
    assert (item["run_id"], item["base_sha"]) == (run_id, second_base)
    result = publisher.build_preview(planner.Context(dsn(), repos["repositories"], None, None, PUBLISHING), item)
    fields = ("status", "diff", "diff_sha256", "commit_sha", "committed_at", "commit_message", "pr_title", "pr_body",
              "report_url")
    box = {}
    with registry.connect("qa_runner") as holder, holder.transaction():
        holder.execute(actions.PUBLICATION_LOCK, (item["file_sha256"],))
        thread = threading.Thread(target=lambda: box.update(answer=confirm(
            user, run_id, first, status=409, error="version_mismatch")))
        thread.start()
        deadline = time.monotonic() + 10
        while not waiting(1) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert waiting(1)
        holder.execute(f"""
            INSERT INTO qa.previews (run_id, task_id, test_id, base_sha, file_sha256, path, {', '.join(fields)})
            VALUES ({', '.join(['%s'] * (6 + len(fields)))})
        """, (run_id, task["id"], task["test_id"], second_base, item["file_sha256"], PATH,
              *(result[field] for field in fields)))
    thread.join(30)
    assert box["answer"]["code"] == "version_mismatch"
    assert preview_of(user, run_id)["base_sha"] == second_base
    assert db.execute("SELECT count(*) FROM qa.publications").fetchone() == (0,)


def test_other_task_with_same_file_waits_for_active_publication(user, clients, db, repos):
    task, run_id = ready(db, user, repos)
    other = clients().login()
    second, second_run = ready(db, other, repos)
    prepare(repos)
    first, duplicate = preview_of(user, run_id), preview_of(other, second_run)
    assert first["file_sha256"] == duplicate["file_sha256"] and first["diff"] == duplicate["diff"]
    confirm(user, run_id, first)
    confirm(other, second_run, duplicate, status=409, error="decision_not_allowed")
    confirm(user, second_run, duplicate, status=403, error="forbidden_not_owner")


def test_participant_text_and_unsafe_files_are_withheld(user, db, repos):
    requirement = CASES["model"]["criteria"][0]["requirement"]
    task, run_id = ready(db, user, repos, text=requirement)
    prepare(repos)
    preview_of(user, run_id, status=403, error="file_withheld")
    confirm(user, run_id, {"base_sha": repos["sha"], "file_sha256": "0" * 64, "diff_sha256": None},
            status=403, error="file_withheld")
    assert db.execute("""
        SELECT status, reason, num_nonnulls(diff, commit_sha, commit_message, pr_title, pr_body) FROM qa.previews
    """).fetchone() == ("withheld", "source_text", 0)
    assert events(db, task["id"]) == [("preview_changed", run_id, None, False, "Публикация запрещена проверкой файла.")]
    assert db.execute("SELECT count(*) FROM qa.publications").fetchone() == (0,)

    db.execute("UPDATE qa.tasks SET text = 'Короткий текст' WHERE id = %s", (task["id"],))

    async def candidate():
        db.execute("DELETE FROM qa.previews")
        async with await planner.connect(dsn()) as conn:
            return await publisher.claim(conn, [])
    item = asyncio.run(candidate())
    context = planner.Context(dsn(), repos["repositories"], None, None, PUBLISHING)

    def outcome(**changes):
        changed = item | changes
        if "content" in changes:
            changed["file_sha256"] = hashlib.sha256(changes["content"]).hexdigest()
        result = publisher.build_preview(context, changed)
        return result["status"], result.get("reason")

    question = f"После какого действия проверять?\n\nВарианты ответа:\n- {requirement}"
    option = {"action": "answer", "text": requirement, "question": question, "actor": None, "at": None,
              "plan_version": None}
    assert outcome() == ("ready", None)
    assert outcome(text=requirement.upper()) == ("withheld", "source_text")
    assert outcome(text="Сначала открой чат. " + requirement + "\nПотом проверь ещё раз.") == ("withheld", "source_text")
    assert outcome(history=[option | {"question": None}]) == ("withheld", "source_text")
    assert outcome(history=[option]) == ("ready", None)
    assert outcome(text="Проверь, что после обновления вкладки модель остаётся выбранной.") == ("ready", None)
    content = item["content"]
    short = "После обновления модель та же."
    titled = content.replace(requirement.encode(), short.encode())
    assert titled != content
    for text, history in (
        (short, []), ("после обновления, МОДЕЛЬ та же!", []), ("модель та же", []),
        ("Короткий текст", [option | {"text": short, "question": None}]),
        ("Короткий текст", [option | {"action": "revise", "text": short, "question": None, "plan_version": 1}]),
    ):
        assert outcome(content=titled, text=text, history=history) == ("withheld", "source_text"), text
    for text, history in (
        ("Короткий текст", [option | {"text": short, "question": f"Вопрос?\n\nВарианты ответа:\n- {short}"}]),
        (TITLE, []), ("Модель", []), ("Claude Haiku 5.5", []), ("Файл", []), ("Сценарий", []), ("а", []),
        ("Короткий текст", [option | {"text": "1", "question": None}]),
        ("Короткий текст", [option | {"text": "10", "question": None}]),
        ("Модель тоже", []), ("та же модель", []),
    ):
        assert outcome(content=titled, text=text, history=history) == ("ready", None), text
    assert outcome(content=content.replace(b"Claude Haiku 5.5", b"sk-" + b"a" * 24)) == ("withheld", "unsafe")
    assert outcome(content=content.replace(b"Claude Haiku 5.5", b"/Users/qa/secret")) == ("withheld", "unsafe")
    assert outcome(content=content + b"// comment\n") == ("withheld", "check_failed")
    assert outcome(content=content.replace(b"await chat.reload()\n", b"")) == ("withheld", "check_failed")
    assert outcome(path="tests/other.generated.users.ts") == ("withheld", "composition")
    assert outcome(file_sha256="0" * 64) == ("withheld", "composition")
    with pytest.raises(publisher.Deferred):
        publisher.build_preview(context, item | {"base_sha": "9" * 40})


def test_short_task_text_stays_private(user, db, repos, monkeypatch):
    message = "После обновления модель та же."
    monkeypatch.setitem(CASES["model"]["criteria"][0], "requirement", message)
    task, run_id = ready(db, user, repos, text=message)
    assert message.encode() in raw_file(user, task["test_id"])
    prepare(repos)
    assert db.execute("""
        SELECT status, reason, num_nonnulls(diff, commit_sha, commit_message, pr_title, pr_body, existing_url)
        FROM qa.previews WHERE run_id = %s
    """, (run_id,)).fetchone() == ("withheld", "source_text", 0)
    preview_of(user, run_id, status=403, error="file_withheld")
    confirm(user, run_id, {"base_sha": repos["sha"], "file_sha256": "0" * 64, "diff_sha256": None},
            status=403, error="file_withheld")
    assert db.execute("SELECT count(*) FROM qa.publications").fetchone() == (0,)
    for row in db.execute("SELECT detail FROM qa.events WHERE task_id = %s", (task["id"],)).fetchall():
        assert message not in row[0]


def test_settings():
    assert publisher.settings({}) is None and publisher.settings({"QA_ORIGIN": ORIGIN}) is None
    assert publisher.settings({"QA_ORIGIN": ORIGIN, "VIBE_CHAT_E2E_URL": TESTS_URL}) == PUBLISHING
    for origin, url in (
        (None, TESTS_URL), (ORIGIN + "/", TESTS_URL), ("https://user:x@qa.test", TESTS_URL), ("ftp://qa.test", TESTS_URL),
        (ORIGIN, "http://github.com/example/vibe-chat-e2e"), (ORIGIN, TESTS_URL + "/"), (ORIGIN, TESTS_URL + "?x=1"),
        (ORIGIN, "https://github.com/example"), (ORIGIN, "https://:token@github.com/example/vibe-chat-e2e"),
        (ORIGIN, "https://github.com/example/vibe-chat-e2e#main"), (ORIGIN, "file:///Users/qa/vibe-chat-e2e"),
        (ORIGIN, "https://github.com/../vibe-chat-e2e"),
    ):
        with pytest.raises(ValueError):
            publisher.settings({"VIBE_CHAT_E2E_URL": url} | ({"QA_ORIGIN": origin} if origin else {}))


def test_agent_test_is_published_with_plan(user, db, repos):
    content = "import { test, expect } from './fixtures'\n\ntest('Поле', async ({ page }) => {})".encode()
    task_id = make_task(db, user, "model", test_sha=repos["sha"], step="start", research=False)
    db.execute("UPDATE qa.tasks SET test_id = %s WHERE id = %s",
               (agent_test(db, task_id, "verified", "agent_check", "model-reload", content), task_id))
    assert advance(repos, task_id)[:2] == ("ready", None)
    run_id = user.request("GET", f"/api/tasks/{task_id}")["first_run_id"]
    db.execute("""
        UPDATE qa.runs SET status = 'finished', conclusion = 'pass', started_at = now(), finished_at = now(), version = 3
        WHERE id = %s
    """, (run_id,))
    prepare(repos)
    preview_of(user, run_id, status=403, error="file_withheld")
    assert db.execute("SELECT reason FROM qa.previews WHERE run_id = %s", (run_id,)).fetchone() == ("composition",)
    db.execute("DELETE FROM qa.previews")
    db.execute("""
        INSERT INTO qa.agent_runs (id, task_id, plan_version, kind, provider, model, status, outcome, started_at,
                                   finished_at, lease_until, plan_md)
        VALUES (%s, %s, 1, 'planner', 'anthropic', 'claude-sonnet-5-6', 'finished', 'done', now(), now(), NULL, %s)
    """, ("agr_" + secrets.token_hex(12), task_id, "# План\n\n1. Открыть чат.\n"))
    prepare(repos)
    preview = preview_of(user, run_id)
    assert preview["path"] == PATH
    changes, data, commit = reproduce(repos, preview, committed_at(db, run_id, repos["sha"]))
    assert changes == f"A\tspecs/model-reload.plan.md\nA\t{PATH}"
    assert (data, commit) == (content, preview["commit_sha"])
    headers = [line for line in preview["diff"].split("\n") if line.startswith("diff --git ")]
    assert headers == ["diff --git a/specs/model-reload.plan.md b/specs/model-reload.plan.md", f"diff --git a/{PATH} b/{PATH}"]
    assert "+1. Открыть чат." in preview["diff"] and "агентами Playwright" in preview["pr_body"]
    assert "- План: `specs/model-reload.plan.md`" in preview["pr_body"]
    confirm(user, run_id, preview)


def test_planner_loop_prepares_preview(user, db, repos):
    task, run_id = ready(db, user, repos)
    context = planner.Context(dsn(), repos["repositories"], None, None, PUBLISHING)

    async def main():
        stop = asyncio.Event()
        server = asyncio.create_task(planner.serve(context, stop))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 30
        while not db.execute("SELECT 1 FROM qa.previews WHERE run_id = %s", (run_id,)).fetchone():
            assert loop.time() < deadline and not server.done()
            await asyncio.sleep(0.2)
        stop.set()
        await server
    asyncio.run(main())
    assert preview_of(user, run_id)["base_sha"] == repos["sha"]
    assert events(db, task["id"]) == [("preview_changed", run_id, None, False, "Подготовлен diff.")]


def test_preview_requires_finished_generated_run(user, db, repos):
    saved = user.create()
    preview_of(user, saved["first_run_id"], status=409, error="decision_not_allowed")
    task_id = make_task(db, user, "model", test_sha=repos["sha"])
    assert advance(repos, task_id, Model(ACCEPT))[:2] == ("ready", None)
    run_id = user.request("GET", f"/api/tasks/{task_id}")["first_run_id"]
    prepare(repos)
    preview_of(user, run_id, status=409, error="decision_not_allowed")
    confirm(user, run_id, {"base_sha": repos["sha"], "file_sha256": "0" * 64, "diff_sha256": None},
            version=1, status=409, error="decision_not_allowed")
    db.execute("UPDATE qa.runs SET status = 'cancelled', finished_at = now(), version = 2 WHERE id = %s", (run_id,))
    prepare(repos)
    preview_of(user, run_id, status=409, error="decision_not_allowed")
    preview_of(user, "run_missing", status=404, error="not_found")
    user.request("GET", f"/api/runs/{run_id}/publication-preview?base_sha={repos['sha']}",
                 status=422, error="validation_error")
    db.execute("UPDATE qa.runs SET status = 'finished', conclusion = 'pass', version = 3 WHERE id = %s", (run_id,))
    db.execute("DELETE FROM qa.catalog")
    prepare(repos)
    preview_of(user, run_id, status=409, error="preview_pending")
    assert db.execute("SELECT count(*) FROM qa.previews").fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM qa.events WHERE type = 'preview_changed'").fetchone() == (0,)


def test_roles_and_rules_of_publication_tables(user, clients, db, repos):
    task, run_id = ready(db, user, repos)
    prepare(repos)
    publication = confirm(user, run_id, preview_of(user, run_id))
    other = clients().login()
    for role, query in (
        ("qa_api", "INSERT INTO qa.previews (run_id) VALUES ('run_x')"), ("qa_api", "DELETE FROM qa.previews"),
        ("qa_api", "UPDATE qa.previews SET diff = 'x'"), ("qa_api", "UPDATE qa.publications SET status = 'opened'"),
        ("qa_api", "DELETE FROM qa.publications"), ("qa_runner", "DELETE FROM qa.previews"),
        ("qa_runner", "UPDATE qa.previews SET diff = 'x'"), ("qa_runner", "DELETE FROM qa.publications"),
        ("qa_runner", "INSERT INTO qa.publications (id) VALUES ('pub_x')"),
        ("qa_runner", "UPDATE qa.publications SET branch = 'qa/x'"),
        ("qa_runner", "UPDATE qa.publications SET initiator_id = 'prt_x'"),
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            registry.run(role, query)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        registry.run("qa_runner", "UPDATE qa.publications SET status = 'opened' WHERE id = %s", (publication["id"],))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        registry.run("qa_runner", "UPDATE qa.publications SET status = 'requested', version = version + 1")
    with pytest.raises(psycopg.errors.CheckViolation):
        registry.run("qa_api", """
            INSERT INTO qa.publications (id, task_id, run_id, preview_id, file_sha256, initiator_id, initiator_name,
                                         suspension_seq, branch)
            SELECT 'pub_foreign', task_id, run_id, id, file_sha256, %s, 'Участник', 1, 'qa/pub_foreign'
            FROM qa.previews
        """, (other.me["id"],))
    db.execute("UPDATE qa.publications SET status = 'failed', reason = 'diff_changed', version = 2")
    with pytest.raises(psycopg.errors.UniqueViolation):
        db.execute("""
            INSERT INTO qa.publications (id, task_id, run_id, preview_id, file_sha256, initiator_id, initiator_name,
                                         suspension_seq, branch)
            SELECT p, task_id, run_id, preview_id, file_sha256, initiator_id, initiator_name, suspension_seq, 'qa/' || p
            FROM qa.publications, unnest(ARRAY['pub_one', 'pub_two']) AS p
        """)
    with pytest.raises(psycopg.errors.CheckViolation):
        registry.run("qa_runner", """
            INSERT INTO qa.previews (run_id, task_id, test_id, base_sha, file_sha256, path, status, reason)
            SELECT r.id, r.task_id, r.test_id, %s, r.file_sha256, %s, 'withheld', 'unsafe' FROM qa.runs r
        """, ("1" * 40, "tests/other.generated.users.ts"))
    copy = """
        INSERT INTO qa.previews (run_id, task_id, test_id, base_sha, file_sha256, path, status, diff, diff_sha256,
                                 commit_sha, committed_at, commit_message, pr_title, pr_body, report_url)
        SELECT run_id, task_id, test_id, %s, file_sha256, path, 'ready', {}, diff_sha256, commit_sha, committed_at,
               commit_message, pr_title, pr_body, report_url FROM qa.previews
    """
    for diff in ("diff || ' '", "NULL"):
        with pytest.raises(psycopg.errors.CheckViolation):
            db.execute(copy.format(diff), ("2" * 40,))
