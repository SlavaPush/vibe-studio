import json
import re

import pytest
from conftest import FakeSuite, git
from test_release_worker import SPEC, setup  # noqa: F401

from app.schemas import TaskStatus
from app.workspace import WorkspaceError

pytestmark = pytest.mark.pg

APP = "apps/chat/web/src/App.tsx"
COPY = "apps/chat/web/src/Copy.tsx"
OTHER = "apps/chat/web/src/Other.tsx"
APP_TEXT = "export function App() {\n  return 'shared'\n}\n"
COPY_TEXT = "export const copy = true\n"


@pytest.fixture
def queue(setup):
    setup.suite = FakeSuite(setup.store, setup.workspace)
    setup.factory.set_task(setup.task_id, status="cancelled")
    return setup


def add_task(setup, files):
    [task_id] = setup.factory.start_tasks(setup.app, setup.me["id"])
    tree = setup.workspace.worktree_path(task_id)
    for rel, content in files.items():
        (tree / rel).write_text(content, encoding="utf-8")
    assert setup.workspace.commit(task_id, f"Изменения {task_id}") is not None
    setup.factory.set_task(task_id, status="awaiting_integration", spec=json.dumps(SPEC))
    return task_id


def owner_push(setup, rel, content):
    git(setup.origin.work, "fetch", "-q", str(setup.origin.bare), "main")
    git(setup.origin.work, "reset", "-q", "--hard", "FETCH_HEAD")
    return setup.origin.push(rel, content)


def green(setup):
    for number, pr in list(setup.fake.prs.items()):
        head = setup.fake.ref(pr["head"]["ref"])
        if pr["state"] == "open" and head and not any(
            run["head_sha"] == head and run["event"] == "pull_request" for run in setup.fake.runs
        ):
            setup.fake.add_pr_runs(head, number)


def run_until(setup, done, rounds=20):
    worker = setup.current or setup.worker()
    for _ in range(rounds):
        green(setup)
        worker.run_once()
        if done():
            return
    raise AssertionError("worker does not reach the expected state")


def updated_to(setup, task_id, main):
    return lambda: setup.store.get_task(task_id).base_sha == main


def diff_files(setup, task_id):
    answer = setup.client.get(f"/api/tasks/{task_id}/diff")
    assert answer.status_code == 200
    return sorted(re.findall(r"^diff --git a/(\S+) b/", answer.text, re.M))


def assert_consistent(setup, task_id, expected):
    task = setup.store.get_task(task_id)
    assert task.changed_files == expected
    assert diff_files(setup, task_id) == expected
    answer = setup.client.get(f"/api/tasks/{task_id}").json()
    assert answer["changed_files"] == expected


def test_main_with_same_edit_drops_file_from_list(queue):
    task_id = add_task(queue, {APP: APP_TEXT, COPY: COPY_TEXT})
    assert_consistent(queue, task_id, [APP, COPY])
    main = owner_push(queue, APP, APP_TEXT)
    run_until(queue, updated_to(queue, task_id, main))
    assert_consistent(queue, task_id, [COPY])


def test_update_without_remaining_changes_gives_empty_list(queue):
    task_id = add_task(queue, {COPY: COPY_TEXT})
    main = owner_push(queue, COPY, COPY_TEXT)
    run_until(queue, updated_to(queue, task_id, main))
    assert_consistent(queue, task_id, [])
    assert queue.client.get(f"/api/tasks/{task_id}/diff").text == ""


def test_unrelated_main_change_keeps_list(queue):
    task_id = add_task(queue, {COPY: COPY_TEXT})
    before = queue.store.get_task(task_id).base_sha
    main = owner_push(queue, OTHER, "export const other = 1\n")
    run_until(queue, updated_to(queue, task_id, main))
    task = queue.store.get_task(task_id)
    assert task.base_sha != before and task.head_sha != task.base_sha
    assert_consistent(queue, task_id, [COPY])


def test_second_update_recomputes_list_again(queue):
    task_id = add_task(queue, {APP: APP_TEXT, COPY: COPY_TEXT})
    first = owner_push(queue, OTHER, "export const other = 1\n")
    run_until(queue, updated_to(queue, task_id, first))
    assert_consistent(queue, task_id, [APP, COPY])
    second = owner_push(queue, APP, APP_TEXT)
    run_until(queue, updated_to(queue, task_id, second))
    assert_consistent(queue, task_id, [COPY])


def test_retry_after_failed_update_recomputes_list(queue, monkeypatch):
    task_id = add_task(queue, {APP: APP_TEXT, COPY: COPY_TEXT})
    base = queue.store.get_task(task_id).base_sha
    real = queue.workspace.update_branch
    failed = []

    def flaky(tree, start, main):
        if tree == task_id and not failed:
            failed.append(tree)
            raise WorkspaceError("git fetch не выполнен: сеть недоступна")
        return real(tree, start, main)

    monkeypatch.setattr(queue.workspace, "update_branch", flaky)
    main = owner_push(queue, APP, APP_TEXT)
    run_until(queue, lambda: queue.store.get_task(task_id).status == TaskStatus.needs_attention)
    assert queue.store.get_task(task_id).base_sha == base
    assert_consistent(queue, task_id, [APP, COPY])
    current = queue.store.get_task(task_id)
    answer = queue.client.post(
        f"/api/tasks/{task_id}/decisions",
        json={"decision": "retry", "expected_version": current.version, "idempotency_key": "retry-update"},
    )
    assert answer.status_code == 200
    run_until(queue, updated_to(queue, task_id, main))
    assert_consistent(queue, task_id, [COPY])


def test_list_is_kept_when_base_does_not_change(queue):
    task_id = add_task(queue, {APP: APP_TEXT, COPY: COPY_TEXT})
    base = queue.store.get_task(task_id).base_sha
    assert_consistent(queue, task_id, [APP, COPY])
    run_until(queue, lambda: queue.store.get_task(task_id).merge_sha is not None)
    task = queue.store.get_task(task_id)
    assert task.base_sha == base
    assert task.changed_files == [APP, COPY]
