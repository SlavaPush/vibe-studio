import json
from datetime import timedelta

import pytest
from conftest import CI_JOBS, FakeSuite, git, pr_review_answer
from test_release_worker import SPEC, Crash, drive, setup  # noqa: F401

from app.schemas import MergeQueueState, TaskEventType, TaskStatus
from app.secret_scan import scan_range

pytestmark = pytest.mark.pg

SCHEMA = "CREATE TABLE IF NOT EXISTS chats (\n    id uuid PRIMARY KEY\n);\n\n\n\n\n\nCREATE INDEX IF NOT EXISTS chats_id ON chats (id);\n"
SUMMARY = "Схема БД дополнена таблицей notes. Рекомендация: одобрить."


@pytest.fixture
def queue(setup):
    setup.suite = FakeSuite(setup.store, setup.workspace)
    setup.fake.strict = True
    return setup


def add_task(setup, files, *, backend=False, owner=None):
    [task_id] = setup.factory.start_tasks(setup.app, owner or setup.me["id"])
    if backend:
        setup.factory.set_task(task_id, change_class="backend_api")
    tree = setup.workspace.worktree_path(task_id)
    for rel, content in files.items():
        (tree / rel).parent.mkdir(parents=True, exist_ok=True)
        (tree / rel).write_text(content, encoding="utf-8")
    head = setup.workspace.commit(task_id, f"Изменения {task_id}")
    assert head is not None
    setup.factory.set_task(task_id, status="awaiting_integration", spec=json.dumps(SPEC))
    return task_id, head


def has_runs(setup, sha, event):
    return any(run["head_sha"] == sha and run["event"] == event for run in setup.fake.runs)


def green(setup, skip=(), push=True):
    for number, pr in list(setup.fake.prs.items()):
        if pr["state"] == "open" and number not in skip:
            head = setup.fake.ref(pr["head"]["ref"])
            if head and not has_runs(setup, head, "pull_request"):
                setup.fake.add_pr_runs(head, number)
        sha = pr.get("merge_commit_sha")
        if push and sha and not has_runs(setup, sha, "push"):
            setup.fake.add_push_runs(sha)


def merge_first(setup, second):
    worker = setup.worker()
    for _ in range(4):
        green(setup, push=False)
        drive(worker, setup.task_id)
        drive(worker, second)
    assert task(setup, setup.task_id).merge_sha is not None
    return worker


def run(setup, rounds=10, *, skip=(), restart=False, push=True, hooks=()):
    for _ in range(rounds):
        worker = setup.worker() if restart or setup.current is None else setup.current
        green(setup, skip, push=push)
        for hook in hooks:
            hook()
        worker.run_once()
    return setup.current


def owner_push(setup, rel, content):
    git(setup.origin.work, "fetch", "-q", str(setup.origin.bare), "main")
    git(setup.origin.work, "reset", "-q", "--hard", "FETCH_HEAD")
    return setup.origin.push(rel, content)


def task(setup, task_id):
    return setup.store.get_task(task_id)


def events(setup, task_id, kind=None, step=None):
    found = setup.store.events_after(task_id, 0, 1000)
    return [
        event for event in found
        if (kind is None or event.type == kind) and (step is None or event.payload.get("step") == step)
    ]


def main_line(setup):
    return git(setup.origin.bare, "log", "--first-parent", "--format=%s", "main").splitlines()


def merge_title(setup, task_id, number):
    return f"Задача фабрики {task_id}{', доработка 1' if task(setup, task_id).rework_count else ''} (#{number})"


def pr_of(setup, task_id):
    return next(number for number, pr in setup.fake.prs.items() if task_id in pr["head"]["ref"])


def test_merge_commit_scan_skips_files_taken_from_main(tmp_path):
    token = "ghp_" + "A1b2C3d4" * 5
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "base")
    base = git(tmp_path, "rev-parse", "HEAD")
    git(tmp_path, "checkout", "-q", "-b", "task")
    (tmp_path / "a.txt").write_text("task\n", encoding="utf-8")
    git(tmp_path, "commit", "-qam", "task")
    git(tmp_path, "checkout", "-q", "main")
    (tmp_path / "b.txt").write_text(f"{token}\n", encoding="utf-8")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "owner")
    main = git(tmp_path, "rev-parse", "HEAD")
    git(tmp_path, "checkout", "-q", "task")
    git(tmp_path, "merge", "-q", "--no-ff", "--no-edit", "main")
    assert scan_range(tmp_path, main, "HEAD") is None
    assert scan_range(tmp_path, base, "HEAD").place.endswith(f"commit {main[:7]}")
    (tmp_path / "a.txt").write_text(f"{token}\n", encoding="utf-8")
    git(tmp_path, "commit", "-q", "--amend", "-a", "--no-edit")
    leak = scan_range(tmp_path, main, "HEAD")
    assert leak.place.startswith("файле a.txt")


def test_two_tasks_merge_in_turn_and_second_is_checked_with_first(queue):
    second, second_head = add_task(queue, {"apps/chat/web/src/Copy.tsx": "export const copy = true\n"})
    merge_first(queue, second)
    assert task(queue, second).merge_sha is None
    state = queue.client.get("/api/merge-queue").json()
    MergeQueueState.model_validate(state)
    assert state["slot_task_id"] == queue.task_id
    assert [(entry["task_id"], entry["state"]) for entry in state["entries"]] == [
        (queue.task_id, "verifying"), (second, "waiting"),
    ]
    assert state["entries"][1]["wait_reason"] == f"Место слияния занято задачей {queue.task_id}."
    first_merge = task(queue, queue.task_id).merge_sha
    run(queue)
    first, other = task(queue, queue.task_id), task(queue, second)
    assert (first.status, other.status) == (TaskStatus.awaiting_release, TaskStatus.awaiting_release)
    assert queue.fake.merges() == 2
    assert main_line(queue)[:2] == [merge_title(queue, second, 2), merge_title(queue, queue.task_id, 1)]
    assert other.base_sha == first_merge and other.head_sha != second_head
    assert git(queue.origin.bare, "rev-list", "--parents", "-n1", other.head_sha).split()[1:] == [second_head, first_merge]
    tree = git(queue.origin.bare, "ls-tree", "-r", "--name-only", other.merge_sha).splitlines()
    assert {"apps/chat/web/src/Copy.tsx", "apps/chat/web/src/App.tsx"} <= set(tree)
    assert "copy button" in git(queue.origin.bare, "show", f"{other.merge_sha}:apps/chat/web/src/App.tsx")
    updated = [call for call in queue.suite.calls if call[0] == second and call[1] == other.head_sha]
    assert updated == [(second, other.head_sha, other.head_sha, True)]
    assert queue.suite.calls.index(updated[0]) < queue.suite.calls.index((second, other.merge_sha, other.merge_sha, True))
    assert len(queue.gateway.role_calls("pr_reviewer", second)) == 1
    assert [event.payload["head_sha"] for event in events(queue, second, TaskEventType.pr_review)] == [
        second_head, other.head_sha,
    ]
    assert [args[3] for args in queue.pushes if args[0] == second] == [second_head, other.head_sha]
    assert queue.client.get("/api/merge-queue").json() == {"slot_task_id": None, "release_blocked_by": None, "entries": []}


def test_incompatible_change_without_text_conflict_is_found_before_merge(queue):
    second, _ = add_task(queue, {"apps/chat/web/src/Copy.tsx": "import { App } from './App'\nexport const copy = App\n"})
    calls = []

    def broken(task_id, app, qa, e2e):
        current = task(queue, task_id)
        if task_id == second and current.merge_sha is None and app == current.head_sha and current.base_sha != app:
            calls.append(app)
            return {"build": 1}
        return {}

    queue.suite.exits = broken
    run(queue)
    other = task(queue, second)
    assert queue.fake.merges() == 1
    assert len(calls) == 1
    assert (other.status, other.rework_count) == (TaskStatus.developing, 1)
    assert queue.fake.prs[2]["state"] == "closed" and queue.fake.prs[2]["merged"] is False
    assert "Критический E2E обновлённой ветки" in other.rework_reason
    started = events(queue, second, TaskEventType.rework_started)
    assert [(event.payload["source"], event.payload["attempt"]) for event in started] == [("merge_queue", 1)]
    context = queue.store.rework_context(second)
    assert (context["base_sha"], context["source"]) == (queue.published, "merge_queue")
    assert queue.workspace.git("rev-parse", f"{context['merge_sha']}^") == queue.published


def test_schema_change_update_runs_schema_compatibility_before_merge(queue):
    queue.factory.set_task(queue.task_id, status="cancelled")
    queue.origin.push("apps/chat/api/app/schema.sql", SCHEMA)
    second, head = add_task(
        queue, {"apps/chat/api/app/schema.sql": SCHEMA + "\nCREATE TABLE IF NOT EXISTS notes (\n    id uuid PRIMARY KEY\n);\n"},
        backend=True,
    )
    queue.gateway.handlers["pr_reviewer"] = lambda call: pr_review_answer(summary=SUMMARY)
    run(queue, 4)
    assert task(queue, second).owner_review.state == "requested"
    queue.fake.review(1, "SlavaPush", "APPROVED", head)
    owner = queue.origin.push(
        "apps/chat/api/app/schema.sql", "CREATE TABLE IF NOT EXISTS owners (\n    id uuid PRIMARY KEY\n);\n\n" + SCHEMA
    )
    run(queue, 6)
    other = task(queue, second)
    assert other.base_sha == owner and other.head_sha != head
    assert (other.owner_review.state, other.owner_review.head_sha) == ("requested", other.head_sha)
    assert queue.fake.merges() == 0
    assert [call for call in queue.suite.calls if call[0] == second] == []
    queue.fake.review(1, "SlavaPush", "APPROVED", other.head_sha)
    run(queue, 4)
    other = task(queue, second)
    assert queue.fake.merges() == 1 and other.merge_sha is not None
    index = queue.suite.calls.index((second, other.head_sha, other.head_sha, True))
    assert "api-compat" in queue.suite.steps[index]
    assert len(queue.gateway.role_calls("pr_reviewer", second)) == 1
    schema = git(queue.origin.bare, "show", f"{other.merge_sha}:apps/chat/api/app/schema.sql")
    assert "owners" in schema and "notes" in schema


def test_conflict_before_first_checks_returns_once_then_needs_attention(queue):
    second, _ = add_task(queue, {"apps/chat/web/src/App.tsx": "export function App() {\n  return 'other'\n}\n"})
    run(queue, 4, skip=(2,))
    other = task(queue, second)
    assert queue.fake.merges() == 1
    assert not [run for run in queue.fake.runs if 2 in [pr["number"] for pr in run["pull_requests"]]]
    assert (other.status, other.rework_count) == (TaskStatus.developing, 1)
    assert queue.fake.prs[2]["state"] == "closed"
    assert "конфликт в файлах apps/chat/web/src/App.tsx" in other.rework_reason
    assert len(events(queue, second, TaskEventType.rework_started)) == 1

    tree = queue.workspace.worktree_path(second)
    (tree / "apps/chat/web/src/App.tsx").write_text("export function App() {\n  return 'again'\n}\n", encoding="utf-8")
    assert queue.workspace.commit(second, "Доработка") is not None
    queue.factory.set_task(second, status="awaiting_integration")
    owner_push(queue, "apps/chat/web/src/App.tsx", "export function App() {\n  return 'owner'\n}\n")
    run(queue, 4, skip=(3,))
    other = task(queue, second)
    assert (other.status, other.rework_count) == (TaskStatus.needs_attention, 1)
    assert "Лимит доработки исчерпан" in other.halt_reason and "«Повторить» начнёт с обновления" in other.halt_reason
    assert queue.fake.prs[3]["state"] == "open"
    assert len(events(queue, second, TaskEventType.rework_started)) == 1
    retry = queue.client.post(
        f"/api/tasks/{second}/decisions",
        json={"decision": "retry", "expected_version": other.version, "idempotency_key": "retry-conflict"},
    )
    assert retry.status_code == 200
    pushes = len(queue.pushes)
    run(queue, 2, skip=(3,))
    other = task(queue, second)
    assert other.status == TaskStatus.needs_attention
    assert len(queue.pushes) == pushes
    assert len(events(queue, second, step="merge_queue")) >= 2
    assert queue.fake.merges() == 1
    assert len(events(queue, second, TaskEventType.rework_started)) == 1
    owner_push(queue, "apps/chat/web/src/App.tsx", "export function App() {\n  return 'copy button'\n}\n")
    retry = queue.client.post(
        f"/api/tasks/{second}/decisions",
        json={"decision": "retry", "expected_version": other.version, "idempotency_key": "retry-conflict-resolved"},
    )
    assert retry.status_code == 200
    run(queue, 10)
    other = task(queue, second)
    assert (other.status, other.rework_count) == (TaskStatus.awaiting_release, 1)
    assert queue.fake.merges() == 2 and queue.fake.prs[3]["merged"] is True
    assert git(queue.origin.bare, "show", "main:apps/chat/web/src/App.tsx") == "export function App() {\n  return 'again'\n}"


def test_task_waiting_for_owner_does_not_hold_the_queue(queue):
    queue.factory.set_task(queue.task_id, status="cancelled")
    server, head = add_task(queue, {"apps/chat/api/app/notes.py": "NOTES = []\n"}, backend=True)
    queue.gateway.handlers["pr_reviewer"] = lambda call: pr_review_answer(summary=SUMMARY)
    run(queue, 3)
    queue.fake.review(1, "SlavaPush", "APPROVED", head)
    queue.origin.push("README.md", "# owner\n")
    ui, _ = add_task(queue, {"apps/chat/web/src/Copy.tsx": "export const copy = true\n"})
    queue.gateway.handlers["pr_reviewer"] = lambda call: (
        pr_review_answer(summary=SUMMARY) if call.task_id == server else pr_review_answer()
    )
    run(queue, 6)
    waiting = task(queue, server)
    assert waiting.merge_sha is None and waiting.owner_review.state == "requested"
    assert waiting.owner_review.head_sha == waiting.head_sha != head
    assert task(queue, ui).status == TaskStatus.awaiting_release
    assert queue.fake.merges() == 1
    entries = queue.client.get("/api/merge-queue").json()["entries"]
    assert [(entry["task_id"], entry["state"]) for entry in entries] == [(server, "awaiting_owner")]


def test_confirmed_failure_lets_revert_merge_first(queue):
    second, _ = add_task(queue, {"apps/chat/web/src/Copy.tsx": "export const copy = true\n"})
    merge_first(queue, second)
    sha = task(queue, queue.task_id).merge_sha
    queue.fake.add_push_runs(sha, chat_web="failure")
    run(queue, 12)
    assert task(queue, queue.task_id).status == TaskStatus.failed
    titles = main_line(queue)
    assert titles[0] == merge_title(queue, second, 2)
    assert titles[1].startswith("Revert: выпуск") and titles[2] == merge_title(queue, queue.task_id, 1)
    assert task(queue, second).status == TaskStatus.awaiting_release


def test_cancelled_final_check_holds_slot_until_retry(queue):
    second, _ = add_task(queue, {"apps/chat/web/src/Copy.tsx": "export const copy = true\n"})
    merge_first(queue, second)
    first = task(queue, queue.task_id)
    queue.fake.add_push_runs(first.merge_sha, chat_web="cancelled")
    run(queue, 4)
    first = task(queue, queue.task_id)
    assert (first.status, first.failure_kind) == (TaskStatus.needs_attention, None)
    assert queue.fake.merges() == 1
    assert task(queue, second).merge_sha is None
    entries = queue.client.get("/api/merge-queue").json()["entries"]
    assert [(entry["task_id"], entry["state"]) for entry in entries] == [
        (queue.task_id, "verifying"), (second, "waiting"),
    ]
    retry = queue.client.post(
        f"/api/tasks/{queue.task_id}/decisions",
        json={"decision": "retry", "expected_version": first.version, "idempotency_key": "retry-cancelled"},
    )
    assert retry.status_code == 200
    queue.fake.add_run(
        "ci.yml", "push", first.merge_sha, [], {name: "success" for name in CI_JOBS}, run_attempt=2, head_branch="main"
    )
    run(queue)
    assert task(queue, queue.task_id).status == TaskStatus.awaiting_release
    assert task(queue, second).status == TaskStatus.awaiting_release
    assert queue.fake.merges() == 2


@pytest.mark.parametrize("failure", ["lose", "garble", "crash_update", "crash_merge"])
def test_restart_on_every_step_does_not_merge_twice(queue, monkeypatch, failure):
    second, _ = add_task(queue, {"apps/chat/web/src/Copy.tsx": "export const copy = true\n"})
    real_update = queue.workspace.update_branch
    real_merge = queue.github.merge_pr
    crashed = []

    def update_then_crash(*args):
        head = real_update(*args)
        if failure == "crash_update" and not crashed:
            crashed.append(head)
            raise Crash()
        return head

    def merge_then_crash(number, *args):
        broken = number == 2 and failure in ("lose", "garble")
        if broken:
            setattr(queue.fake, f"{failure}_merge", True)
        try:
            result = real_merge(number, *args)
        finally:
            if broken:
                setattr(queue.fake, f"{failure}_merge", False)
            if broken and failure == "garble":
                queue.fake.squash(queue.fake.prs[number], args[0])
        if failure == "crash_merge" and number == 2 and not crashed:
            crashed.append(number)
            raise Crash()
        return result

    monkeypatch.setattr(queue.workspace, "update_branch", update_then_crash)
    monkeypatch.setattr(queue.github, "merge_pr", merge_then_crash)
    for _ in range(30):
        worker = queue.worker()
        green(queue)
        for task_id in worker.candidates():
            try:
                worker.step(task_id)
            except Crash:
                pass
        worker.slot_step()
    assert queue.fake.merges() == 2
    assert [pr["merged"] for pr in queue.fake.prs.values()] == [True, True]
    assert task(queue, second).status == TaskStatus.awaiting_release
    heads = [args[3] for args in queue.pushes if args[0].startswith(second)]
    assert len(heads) == len(set(heads)) == 2
    assert main_line(queue)[0] == merge_title(queue, second, 2)


def test_stop_between_merge_record_and_request_continues_after_owner_closes_pr(queue, monkeypatch):
    second, _ = add_task(queue, {"apps/chat/web/src/Copy.tsx": "export const copy = true\n"})

    def stop(*args):
        raise Crash()

    monkeypatch.setattr(queue.github, "merge_pr", stop)
    worker = queue.worker()
    with pytest.raises(Crash):
        for _ in range(8):
            green(queue)
            worker.step(queue.task_id)
    monkeypatch.undo()
    assert queue.fake.merges() == 0
    ops = [row for row in queue.ops() if row["kind"] == "merge_pr"]
    assert [row["status"] for row in ops] == ["started"]
    run(queue, 3, restart=True)
    assert task(queue, second).merge_sha is None
    queue.clock.offset = timedelta(minutes=31)
    run(queue, 2, restart=True)
    first = task(queue, queue.task_id)
    assert first.status == TaskStatus.needs_attention and first.merge_pending
    assert task(queue, second).merge_sha is None
    assert queue.fake.merges() == 0
    queue.fake.prs[1]["state"] = "closed"
    queue.clock.offset = timedelta()
    run(queue, 6, restart=True)
    assert task(queue, queue.task_id).merge_pending is False
    assert [row["status"] for row in queue.ops() if row["kind"] == "merge_pr"] == ["failed"]
    assert task(queue, second).status == TaskStatus.awaiting_release
    assert queue.fake.merges() == 1
    assert queue.fake.prs[1]["merged"] is False
