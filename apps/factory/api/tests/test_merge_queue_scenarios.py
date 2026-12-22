from datetime import timedelta
from functools import partial

import pytest
from conftest import CI_JOBS, git, pr_review_answer
from test_merge_queue import (  # noqa: F401
    SUMMARY, add_task, events, green, has_runs, main_line, merge_title, owner_push, pr_of, queue, run, task,
)
from test_release_worker import Crash, setup  # noqa: F401
from test_suspension_release import login_of

from app.decisions import decide_release
from app.release import PR_REVIEW, ReleaseWorker
from app.sandbox import suite_steps
from app.schemas import MergeQueueState, Participant, ReleaseDecisionRequest, TaskEventType, TaskStatus
from app.secret_scan import scan_range
from app.workspace import WorkspaceError

pytestmark = pytest.mark.pg

S = TaskStatus
COPY = "apps/chat/web/src/Copy.tsx"
APP = "apps/chat/web/src/App.tsx"
SCHEMA_PATH = "apps/chat/api/app/schema.sql"
BASE_SCHEMA = "CREATE TABLE IF NOT EXISTS chats (\n    id uuid PRIMARY KEY\n);\n\n\n\n\n\nCREATE INDEX IF NOT EXISTS chats_id ON chats (id);\n"
TOKEN = "ghp_" + "K7l8M9n0" * 5


def puts(setup, number=None):
    return [
        path for method, path in setup.fake.mutations()
        if method == "PUT" and path.endswith("/merge") and (number is None or path.endswith(f"/pulls/{number}/merge"))
    ]


def merge_ops(setup, task_id):
    with setup.store.db.connection() as conn:
        rows = conn.fetchall("SELECT * FROM operations WHERE task_id = :id ORDER BY started_at", {"id": task_id})
    return [row["status"] for row in rows if row["kind"] == "merge_pr"]


def parents(setup, sha):
    return git(setup.origin.bare, "rev-list", "--parents", "-n1", sha).split()[1:]


def queue_state(setup):
    body = setup.client.get("/api/merge-queue").json()
    MergeQueueState.model_validate(body)
    return body


def retry(setup, task_id, key):
    current = task(setup, task_id)
    return setup.client.post(
        f"/api/tasks/{task_id}/decisions",
        json={"decision": "retry", "expected_version": current.version, "idempotency_key": key},
    )


def trace(setup, monkeypatch):
    log = []
    real_suite = setup.suite.run_suite
    real_merge = setup.github.merge_pr
    real_verify = setup.workspace.verify_branch
    real_scan = setup.workspace.scan_branch
    real_update = setup.workspace.update_branch

    def suite(task_id, app_sha, qa_sha, **kwargs):
        log.append(("suite", task_id, app_sha, kwargs.get("diff_base")))
        return real_suite(task_id, app_sha, qa_sha, **kwargs)

    def merge(number, *args):
        log.append(("merge", number, args[0]))
        return real_merge(number, *args)

    def verify(tree, base_sha=None, change_class=None):
        base = base_sha or setup.store.get_task(tree.split("-r")[0]).base_sha
        log.append(("verify", tree, base, setup.workspace.head(tree)))
        return real_verify(tree, base_sha, change_class)

    def scan(tree, base, head, known):
        log.append(("scan", tree, base, head))
        return real_scan(tree, base, head, known)

    def update(tree, start, main):
        head = real_update(tree, start, main)
        log.append(("update", tree, start, main, head))
        return head

    monkeypatch.setattr(setup.suite, "run_suite", suite)
    monkeypatch.setattr(setup.github, "merge_pr", merge)
    monkeypatch.setattr(setup.workspace, "verify_branch", verify)
    monkeypatch.setattr(setup.workspace, "scan_branch", scan)
    monkeypatch.setattr(setup.workspace, "update_branch", update)
    return log


def where(log, *prefix):
    return [index for index, item in enumerate(log) if item[: len(prefix)] == prefix]


def updates(log, task_id):
    return [item for item in log if item[0] == "update" and item[1] == task_id]


def settle(setup, rounds=20):
    for _ in range(rounds):
        worker = setup.worker()
        green(setup)
        steps = [worker.slot_step, *(lambda task_id=task_id: worker.step(task_id) for task_id in worker.candidates())]
        for step in (*steps, worker.revert_step):
            try:
                step()
            except Crash:
                pass


def approve_server(setup, task_id):
    setup.fake.review(pr_of(setup, task_id), "SlavaPush", "APPROVED", task(setup, task_id).head_sha)


def test_second_task_is_checked_by_diff_from_new_base(queue, monkeypatch):
    log = trace(queue, monkeypatch)
    owner = owner_push(queue, "apps/chat/api/app/owner_note.py", "NOTE = 1\n")
    second, second_head = add_task(queue, {COPY: "export const copy = true\n"})
    run(queue, 16)
    first, other = task(queue, queue.task_id), task(queue, second)
    assert (first.status, other.status) == (S.awaiting_release, S.awaiting_release)
    assert len(puts(queue, 1)) == len(puts(queue, 2)) == 1
    assert first.base_sha == owner and parents(queue, first.head_sha) == [queue.head, owner]
    assert other.base_sha == first.merge_sha and parents(queue, other.head_sha) == [second_head, first.merge_sha]
    assert "copy button" in git(queue.origin.bare, "show", f"{other.head_sha}:{APP}")
    for task_id, current, files in ((queue.task_id, first, [APP]), (second, other, [COPY])):
        [index] = where(log, "suite", task_id, current.head_sha)
        assert log[index][3] == current.base_sha
        assert queue.workspace.changed_between(log[index][3], current.head_sha) == files
        steps = queue.suite.steps[[call[1] for call in queue.suite.calls].index(current.head_sha)]
        assert steps == suite_steps(files, current.change_class, True)
        assert "api-test" not in steps
        assert index < where(log, "merge", pr_of(queue, task_id))[0]
        verified = [item for item in log if item[0] == "verify" and item[1] == task_id and item[3] == current.head_sha]
        assert verified and {item[2] for item in verified} == {current.base_sha}
        scanned = [item for item in log if item[0] == "scan" and item[1] == task_id and item[3] == current.head_sha]
        assert scanned and {item[2] for item in scanned} == {current.base_sha}


@pytest.mark.parametrize("owner_line", [5, 12])
def test_review_moves_to_updated_head_only_when_task_change_is_the_same(queue, owner_line):
    queue.factory.set_task(queue.task_id, status="cancelled")
    rel = "apps/chat/web/src/Long.tsx"
    lines = [f"export const line{number} = {number}" for number in range(1, 15)]
    owner_push(queue, rel, "\n".join(lines) + "\n")
    changed = list(lines)
    changed[2] = "export const line3 = 'task'"
    second, head = add_task(queue, {rel: "\n".join(changed) + "\n"})
    pushed = []

    def review(call):
        if not pushed:
            owner = list(lines)
            owner[owner_line - 1] = f"export const line{owner_line} = 'owner'"
            pushed.append(owner_push(queue, rel, "\n".join(owner) + "\n"))
        return pr_review_answer()

    queue.gateway.handlers["pr_reviewer"] = review
    run(queue, 14)
    other = task(queue, second)
    assert other.status == S.awaiting_release and other.base_sha == pushed[0] and len(puts(queue)) == 1
    reviewed = [event.payload["head_sha"] for event in events(queue, second, TaskEventType.pr_review)]
    assert reviewed == [head, other.head_sha]
    assert len(queue.gateway.role_calls("pr_reviewer", second)) == (2 if owner_line == 5 else 1)


def test_build_of_updated_tree_finds_incompatibility_before_merge(queue, monkeypatch):
    queue.factory.set_task(queue.task_id, status="cancelled")
    first, _ = add_task(queue, {APP: "export function Root() {\n  return null\n}\n"})
    second, second_head = add_task(queue, {COPY: "import { App } from './App'\nexport const copy = App\n"})
    log = trace(queue, monkeypatch)
    builds = []

    def build(task_id, app, qa, e2e):
        copy = queue.workspace.file_at(app, COPY)
        app_file = queue.workspace.file_at(app, APP) or b""
        broken = copy is not None and b"import { App }" in copy and b"export function App" not in app_file
        builds.append((task_id, app, broken))
        return {"build": 1} if broken else {}

    queue.suite.exits = build
    run(queue, 16)
    other = task(queue, second)
    assert task(queue, first).status == S.awaiting_release
    assert (other.status, other.rework_count) == (S.developing, 1)
    assert puts(queue, 2) == [] and queue.fake.prs[2]["merged"] is False and queue.fake.prs[2]["state"] == "closed"
    broken = [item for item in builds if item[2]]
    assert len(broken) == 1 and broken[0][0] == second
    assert broken[0][1] == updates(log, second)[-1][4] and parents(queue, broken[0][1])[0] == second_head
    assert git(queue.origin.bare, "ls-tree", "--name-only", "main", COPY) == ""
    context = queue.store.rework_context(second)
    assert (context["base_sha"], context["head_sha"]) == (queue.published, second_head)


@pytest.mark.parametrize("main_change", ["schema", "readme"])
def test_schema_task_gets_compatibility_check_against_new_main(queue, monkeypatch, main_change):
    queue.factory.set_task(queue.task_id, status="cancelled")
    queue.origin.push(SCHEMA_PATH, BASE_SCHEMA)
    log = trace(queue, monkeypatch)
    second, _ = add_task(
        queue, {SCHEMA_PATH: BASE_SCHEMA + "\nCREATE TABLE IF NOT EXISTS notes (\n    id uuid PRIMARY KEY\n);\n"}, backend=True,
    )
    queue.gateway.handlers["pr_reviewer"] = lambda call: pr_review_answer(summary=SUMMARY)
    run(queue, 4)
    approve_server(queue, second)
    if main_change == "schema":
        owner = owner_push(queue, SCHEMA_PATH, "CREATE TABLE IF NOT EXISTS owners (\n    id uuid PRIMARY KEY\n);\n\n" + BASE_SCHEMA)
    else:
        owner = owner_push(queue, "README.md", "# owner\n")
    run(queue, 6)
    assert puts(queue) == []
    approve_server(queue, second)
    run(queue, 6)
    other = task(queue, second)
    assert other.merge_sha is not None and len(puts(queue, 1)) == 1
    assert other.base_sha == owner
    [index] = where(log, "suite", second, other.head_sha)
    assert log[index][3] == owner
    assert "api-compat" in queue.suite.steps[[call[1] for call in queue.suite.calls].index(other.head_sha)]
    assert index < where(log, "merge", 1)[0]
    if main_change == "schema":
        assert b"owners" in queue.workspace.file_at(owner, SCHEMA_PATH)


def test_conflict_before_first_checks_returns_without_update_or_review(queue, monkeypatch):
    log = trace(queue, monkeypatch)
    second, second_head = add_task(queue, {APP: "export function App() {\n  return 'other'\n}\n"})
    run(queue, 6, skip=(2,))
    assert task(queue, second).status == S.developing
    assert puts(queue, 2) == []
    assert updates(log, second) == []
    assert queue.gateway.role_calls("pr_reviewer", second) == []
    context = queue.store.rework_context(second)
    assert (context["source"], context["base_sha"], context["head_sha"]) == ("merge_queue", queue.published, second_head)


def test_conflict_while_waiting_for_slot_returns_before_first_is_verified(queue):
    second, _ = add_task(queue, {APP: "export function App() {\n  return 'other'\n}\n"})
    run(queue, 4, push=False)
    other, first = task(queue, second), task(queue, queue.task_id)
    assert first.merge_sha is not None and first.status == S.awaiting_integration
    assert (other.status, other.rework_count) == (S.developing, 1)
    assert len(queue.gateway.role_calls("pr_reviewer", second)) == 1
    assert puts(queue, 2) == []
    queue.fake.add_push_runs(first.merge_sha)
    run(queue, 4)
    assert task(queue, queue.task_id).status == S.awaiting_release


def test_transient_update_error_does_not_take_rework(queue, monkeypatch):
    second, _ = add_task(queue, {COPY: "export const copy = true\n"})
    real = queue.workspace.update_branch
    failed = []

    def flaky(tree, start, main):
        if tree == second and not failed:
            failed.append(tree)
            raise WorkspaceError("git fetch не выполнен: сеть недоступна")
        return real(tree, start, main)

    monkeypatch.setattr(queue.workspace, "update_branch", flaky)
    run(queue, 10)
    other = task(queue, second)
    assert (other.status, other.rework_count) == (S.needs_attention, 0)
    assert events(queue, second, TaskEventType.rework_started) == []
    assert queue.fake.prs[2]["state"] == "open"
    assert retry(queue, second, "transient-update").status_code == 200
    run(queue, 10)
    other = task(queue, second)
    assert (other.status, other.rework_count) == (S.awaiting_release, 0)
    assert len(puts(queue, 2)) == 1


def checks_of_updated(setup, second, second_head, **conclusions):
    def checks():
        head = setup.fake.ref(f"factory/{second}")
        if head and len(setup.fake.prs) >= 2 and not [item for item in setup.fake.runs if item["head_sha"] == head]:
            setup.fake.add_pr_runs(head, 2, **({} if head == second_head else conclusions))

    return checks


@pytest.mark.parametrize(
    "conclusions", [{"chat_web": "failure"}, {"chat_web": "cancelled", "chat_api": "failure"}], ids=["failure", "mixed"]
)
def test_failed_checks_of_updated_branch_return_task(queue, conclusions):
    second, second_head = add_task(queue, {COPY: "export const copy = true\n"})
    run(queue, 16, skip=(2,), hooks=[checks_of_updated(queue, second, second_head, **conclusions)])
    other = task(queue, second)
    assert puts(queue, 2) == []
    assert (other.status, other.rework_count) == (S.developing, 1)
    assert "(failure)" in other.rework_reason
    assert queue.fake.prs[2]["state"] == "closed"


@pytest.mark.parametrize("conclusion", ["cancelled", "timed_out", "skipped"])
def test_cancelled_checks_of_updated_branch_need_retry_without_rework(queue, conclusion):
    second, second_head = add_task(queue, {COPY: "export const copy = true\n"})
    run(queue, 16, skip=(2,), hooks=[checks_of_updated(queue, second, second_head, chat_web=conclusion)])
    other = task(queue, second)
    assert (other.status, other.rework_count, other.failure_kind) == (S.needs_attention, 0, None)
    assert f"chat-web ({conclusion})" in other.halt_reason and "«Повторить»" in other.halt_reason
    assert queue.fake.prs[2]["state"] == "open" and puts(queue, 2) == []
    assert not events(queue, second, TaskEventType.rework_started)
    assert queue_state(queue)["slot_task_id"] is None
    third, _ = add_task(queue, {"apps/chat/web/src/Third.tsx": "export const third = true\n"})
    run(queue, 10)
    assert task(queue, third).status == S.awaiting_release and task(queue, second).status == S.needs_attention
    queue.fake.add_run(
        "ci.yml", "pull_request", other.head_sha, [2], {name: "success" for name in CI_JOBS}, run_attempt=2
    )
    answer = retry(queue, second, f"retry-{conclusion}")
    assert answer.status_code == 200, answer.text
    run(queue, 16)
    other = task(queue, second)
    assert (other.status, other.rework_count) == (S.awaiting_release, 0)
    assert other.base_sha == task(queue, third).merge_sha
    assert queue.fake.prs[2]["merged"] is True and len(puts(queue, 2)) == 1
    assert main_line(queue)[:2] == [merge_title(queue, second, 2), merge_title(queue, third, 3)]


def decide(setup, task_id, decision, key):
    current = task(setup, task_id)
    return setup.client.post(
        f"/api/tasks/{task_id}/decisions",
        json={"decision": decision, "expected_version": current.version, "idempotency_key": key},
    )


def before_merge(setup, monkeypatch, number, action, times=1):
    real_merge = setup.github.merge_pr
    done = []

    def merge(pr_number, *args):
        if pr_number == number and len(done) < times:
            done.append(action(len(done)))
            try:
                return real_merge(pr_number, *args)
            finally:
                setup.fake.status.pop(("PUT", f"/repos/SlavaPush/vibe-chat-app/pulls/{number}/merge"), None)
        return real_merge(pr_number, *args)

    monkeypatch.setattr(setup.github, "merge_pr", merge)
    return done


def refuse_once(setup, number, status):
    setup.fake.status[("PUT", f"/repos/SlavaPush/vibe-chat-app/pulls/{number}/merge")] = status


LONG = "apps/chat/web/src/Long.tsx"
LONG_LINES = [f"export const line{number} = {number}" for number in range(1, 15)]


def edited(**lines):
    result = list(LONG_LINES)
    for name, value in lines.items():
        result[int(name[4:]) - 1] = f"export const {name} = {value!r}"
    return "\n".join(result) + "\n"


def cancelled_after_review_limit(setup, monkeypatch, race):
    answer = decide(setup, setup.task_id, "cancel", "cancel-first")
    assert answer.status_code == 200, answer.text
    owner_push(setup, LONG, edited())
    second, _ = add_task(setup, {LONG: edited(line3="task")})
    pushed = []

    def review(call):
        if not pushed:
            pushed.append(owner_push(setup, LONG, edited(line5="owner")))
        return pr_review_answer()

    setup.gateway.handlers["pr_reviewer"] = review
    before_merge(setup, monkeypatch, 1, lambda _: race())
    heads = []

    def checks():
        head = setup.fake.ref(f"factory/{second}")
        if head and setup.fake.prs and not [item for item in setup.fake.runs if item["head_sha"] == head]:
            heads.append(head)
            setup.fake.add_pr_runs(head, 1, **({"chat_web": "cancelled"} if len(heads) == 3 else {}))

    run(setup, 24, skip=(1,), hooks=[checks])
    other = task(setup, second)
    assert len(heads) == 3 and len(setup.gateway.role_calls("pr_reviewer", second)) == 2
    assert (other.status, other.rework_count, other.head_sha) == (S.needs_attention, 0, heads[-1])
    assert "«Повторить»" in other.halt_reason
    setup.fake.add_run("ci.yml", "pull_request", other.head_sha, [1], {n: "success" for n in CI_JOBS}, run_attempt=2)
    answer = retry(setup, second, "retry-review-limit")
    assert answer.status_code == 200, answer.text
    return second


def test_retry_after_cancelled_checks_is_allowed_when_review_limit_is_used_up(queue, monkeypatch):
    second = cancelled_after_review_limit(queue, monkeypatch, lambda: owner_push(queue, "README.md", "# race\n"))
    run(queue, 16)
    other = task(queue, second)
    assert (other.status, other.rework_count) == (S.awaiting_release, 0)
    assert len(queue.gateway.role_calls("pr_reviewer", second)) == 2
    assert queue.fake.prs[1]["merged"] is True and len(puts(queue, 1)) == 2


def test_retry_after_cancelled_checks_never_calls_reviewer_past_limit(queue, monkeypatch):
    second = cancelled_after_review_limit(
        queue, monkeypatch, lambda: owner_push(queue, LONG, edited(line1="race", line5="owner"))
    )
    run(queue, 16)
    other = task(queue, second)
    limit = queue.store.pr_review_calls
    assert len(queue.gateway.role_calls("pr_reviewer", second)) == limit == 2
    assert (other.status, other.rework_count) == (S.needs_attention, 0)
    assert f"Исчерпан предел обращений агента ревью PR: {limit}." in other.halt_reason
    assert queue.fake.prs[1]["merged"] is False and len(puts(queue, 1)) == 1
    answer = retry(queue, second, "retry-past-limit")
    assert answer.status_code == 409 and answer.json()["code"] == "decision_not_allowed"
    assert "Предел обращений агента ревью PR исчерпан" in answer.text
    run(queue, 8)
    assert len(queue.gateway.role_calls("pr_reviewer", second)) == limit


def test_review_started_marker_matches_only_this_task_and_head(queue):
    worker = queue.worker()
    other, _ = add_task(queue, {"apps/chat/web/src/Other.tsx": "export const other = true\n"})
    head = "a" * 40
    worker.ops.begin(PR_REVIEW, f"{PR_REVIEW}:{other}:{head}", other, None)
    worker.ops.begin(PR_REVIEW, f"{PR_REVIEW}:{queue.task_id}:{'b' * 40}", queue.task_id, None)
    worker.ops.begin(PR_REVIEW, f"{PR_REVIEW}:rel-1:{'c' * 40}", queue.task_id, "rel-1")
    worker.ops.begin("merge_pr", f"merge_pr:{queue.task_id}:{'d' * 40}", queue.task_id, None)
    with queue.store.db.connection() as conn:
        def started(task_id, sha):
            return queue.store.pr_review_started(conn, task_id, sha)

        assert started(other, head) and not started(queue.task_id, head)
        assert started(queue.task_id, "b" * 40) and not started(queue.task_id, "b" * 39)
        assert not started(queue.task_id, "c" * 40) and not started(queue.task_id, "d" * 40)
        assert not started(queue.task_id, None)


def test_owner_wait_frees_slot_and_keeps_ready_order(queue):
    queue.factory.set_task(queue.task_id, status="cancelled")
    server, _ = add_task(queue, {"apps/chat/api/app/notes.py": "NOTES = []\n"}, backend=True)
    queue.gateway.handlers["pr_reviewer"] = lambda call: (
        pr_review_answer(summary=SUMMARY) if call.task_id == server else pr_review_answer()
    )
    run(queue, 3)
    approve_server(queue, server)
    owner_push(queue, "README.md", "# owner\n")
    run(queue, 3)
    waiting = task(queue, server)
    assert waiting.owner_review.state == "requested" and waiting.owner_review.head_sha == waiting.head_sha
    with queue.store.db.connection() as conn:
        ready = conn.fetchone("SELECT merge_ready_at FROM tasks WHERE id = :id", {"id": server})["merge_ready_at"]
    assert ready is not None
    ui, _ = add_task(queue, {COPY: "export const copy = true\n"})
    late, _ = add_task(queue, {"apps/chat/web/src/Late.tsx": "export const late = true\n"})
    run(queue, 4, push=False)
    state = queue_state(queue)
    assert state["slot_task_id"] == ui
    assert [(e["task_id"], e["state"]) for e in state["entries"]] == [
        (ui, "verifying"), (late, "waiting"), (server, "awaiting_owner"),
    ]
    approve_server(queue, server)
    run(queue, 1, push=False)
    assert [(e["task_id"], e["state"], e["position"]) for e in queue_state(queue)["entries"]] == [
        (ui, "verifying", None), (server, "waiting", 1), (late, "waiting", 2),
    ]
    with queue.store.db.connection() as conn:
        assert conn.fetchone("SELECT merge_ready_at FROM tasks WHERE id = :id", {"id": server})["merge_ready_at"] == ready


def test_task_waits_for_revert_and_is_rechecked_on_it(queue, monkeypatch):
    log = trace(queue, monkeypatch)
    second, _ = add_task(queue, {COPY: "export const copy = true\n"})
    run(queue, 4, push=False)
    queue.fake.add_push_runs(task(queue, queue.task_id).merge_sha, chat_web="failure")
    seen = []

    def blocked():
        state = queue_state(queue)
        if state["release_blocked_by"]:
            seen.append([e["wait_reason"] for e in state["entries"] if e["task_id"] == second])

    run(queue, 14, hooks=[blocked])
    assert any(reasons and reasons[0].startswith("Слияния остановлены до проверки revert-PR") for reasons in seen)
    revert_sha = git(queue.origin.bare, "rev-parse", "main~1")
    assert git(queue.origin.bare, "log", "-1", "--format=%s", revert_sha).startswith("Revert: выпуск")
    other = task(queue, second)
    assert other.status == S.awaiting_release and other.base_sha == revert_sha
    [index] = where(log, "suite", second, other.head_sha)
    assert log[index][3] == revert_sha
    assert len(puts(queue, 2)) == 1


POINTS = [
    "after_request_update", "before_update", "after_update", "after_apply_update", "before_push", "after_push",
    "after_merge", "lose", "garble", "recovery_crash", "hang_then_merged", "hang_then_merged_recovery_crash",
]


@pytest.mark.parametrize("point", POINTS)
def test_interrupt_at_each_point_sends_one_merge_request(queue, monkeypatch, point):
    second, _ = add_task(queue, {COPY: "export const copy = true\n"})
    done = []

    def once(name):
        if name.split(":")[0] == point and name not in done:
            done.append(name)
            return True
        return False

    def crash_around(name, after=True):
        real = getattr(ReleaseWorker, name)

        def wrapper(self, c, *args):
            if not after and c.task_id == second and once(point):
                raise Crash()
            result = real(self, c, *args)
            if after and c.task_id == second and once(point):
                raise Crash()
            return result

        monkeypatch.setattr(ReleaseWorker, name, wrapper)

    if point == "after_request_update":
        crash_around("_request_update")
    if point == "after_apply_update":
        crash_around("_apply_update")
    if point in ("before_update", "after_update"):
        real_update = queue.workspace.update_branch

        def update(tree, start, main):
            if tree == second and point == "before_update" and once(point):
                raise Crash()
            head = real_update(tree, start, main)
            if tree == second and point == "after_update" and once(point):
                raise Crash()
            return head

        monkeypatch.setattr(queue.workspace, "update_branch", update)
    if point in ("before_push", "after_push"):
        real_push = queue.workspace.push

        def push(tree, url, token, head):
            merge = len(git(queue.workspace.clone, "rev-list", "--parents", "-n1", head).split()) > 2
            if tree == second and merge and point == "before_push" and once(point):
                raise Crash()
            result = real_push(tree, url, token, head)
            if tree == second and merge and point == "after_push" and once(point):
                raise Crash()
            return result

        monkeypatch.setattr(queue.workspace, "push", push)
    real_merge = queue.github.merge_pr

    def merge(number, *args):
        if number != 2:
            return real_merge(number, *args)
        if point in ("lose", "garble", "recovery_crash") and once(f"{point}:merge"):
            setattr(queue.fake, "lose_merge" if point == "recovery_crash" else f"{point}_merge", True)
            try:
                return real_merge(number, *args)
            finally:
                queue.fake.lose_merge = queue.fake.garble_merge = False
                if point == "garble":
                    queue.fake.squash(queue.fake.prs[number], args[0])
        if point.startswith("hang_then_merged") and once(f"{point}:merge"):
            queue.fake.hang_merge = True
            try:
                return real_merge(number, *args)
            finally:
                queue.fake.hang_merge = False
        result = real_merge(number, *args)
        if point == "after_merge" and once(point):
            raise Crash()
        return result

    monkeypatch.setattr(queue.github, "merge_pr", merge)
    if point in ("recovery_crash", "hang_then_merged_recovery_crash"):
        real_apply = ReleaseWorker._apply_merge

        def apply(self, operation, c, sha):
            if c.task_id == second and once(f"{point}:apply"):
                raise Crash()
            return real_apply(self, operation, c, sha)

        monkeypatch.setattr(ReleaseWorker, "_apply_merge", apply)
    settle(queue, 12)
    if point.startswith("hang_then_merged"):
        assert puts(queue, 2) and task(queue, second).merge_sha is None
        queue.clock.offset = timedelta(minutes=31)
        settle(queue, 2)
        hung = task(queue, second)
        assert hung.status == S.needs_attention and hung.merge_pending
        queue.clock.offset = timedelta()
        settle(queue, 3)
        assert task(queue, second).merge_sha is None and len(puts(queue, 2)) == 1
        queue.fake.squash(queue.fake.prs[2], queue.fake.prs[2]["head"]["sha"])
    settle(queue, 12)
    assert task(queue, second).status == S.awaiting_release
    assert len(puts(queue, 1)) == 1 and len(puts(queue, 2)) == 1
    assert [pr["merged"] for pr in queue.fake.prs.values()] == [True, True]
    assert main_line(queue).count(merge_title(queue, second, 2)) == 1
    assert merge_ops(queue, second) == ["succeeded"]
    assert point in done or f"{point}:merge" in done


@pytest.mark.parametrize("outcome", ["closed", "closed_early", "open", "merged_by_owner"])
def test_stop_between_merge_record_and_request(queue, monkeypatch, outcome):
    second, _ = add_task(queue, {COPY: "export const copy = true\n"})
    real_merge = queue.github.merge_pr
    stopped = []

    def merge(number, *args):
        if number == 1 and not stopped:
            stopped.append(number)
            raise Crash()
        return real_merge(number, *args)

    monkeypatch.setattr(queue.github, "merge_pr", merge)
    settle(queue, 6)
    assert stopped and puts(queue) == []
    assert merge_ops(queue, queue.task_id) == ["started"]
    assert queue_state(queue)["entries"][0]["state"] == "merging"
    if outcome == "closed_early":
        queue.fake.prs[1]["state"] = "closed"
        settle(queue, 14)
        first, other = task(queue, queue.task_id), task(queue, second)
        assert puts(queue, 1) == [] and first.status == S.needs_attention and first.merge_pending is False
        assert merge_ops(queue, queue.task_id) == ["failed"]
        assert other.status == S.awaiting_release and len(puts(queue, 2)) == 1
        return
    queue.clock.offset = timedelta(minutes=31)
    settle(queue, 3)
    first = task(queue, queue.task_id)
    assert first.status == S.needs_attention and first.merge_pending
    queue.clock.offset = timedelta()
    if outcome == "closed":
        queue.fake.prs[1]["state"] = "closed"
    elif outcome == "merged_by_owner":
        queue.fake.squash(queue.fake.prs[1], queue.fake.prs[1]["head"]["sha"])
    settle(queue, 14)
    first, other = task(queue, queue.task_id), task(queue, second)
    assert puts(queue, 1) == []
    if outcome == "open":
        assert (first.status, first.merge_pending) == (S.needs_attention, True)
        assert other.merge_sha is None and puts(queue, 2) == []
        assert queue_state(queue)["slot_task_id"] == queue.task_id
        return
    if outcome == "closed":
        assert first.status == S.needs_attention and first.merge_pending is False and first.merge_sha is None
        assert merge_ops(queue, queue.task_id) == ["failed"]
        assert any(e.type == TaskEventType.pr_closed for e in events(queue, queue.task_id))
        if retry(queue, queue.task_id, "stop-retry").status_code == 200:
            settle(queue, 4)
        assert puts(queue, 1) == []
    else:
        assert first.status == S.awaiting_release and first.merge_sha == queue.fake.prs[1]["merge_commit_sha"]
    assert other.status == S.awaiting_release and len(puts(queue, 2)) == 1


def test_three_tasks_merge_in_ready_order(queue, monkeypatch):
    log = trace(queue, monkeypatch)
    second, _ = add_task(queue, {COPY: "export const copy = true\n"})
    third, _ = add_task(queue, {"apps/chat/web/src/Third.tsx": "export const third = true\n"})
    run(queue, 24)
    tasks = [task(queue, task_id) for task_id in (queue.task_id, second, third)]
    assert [item.status for item in tasks] == [S.awaiting_release] * 3
    assert [len(puts(queue, number)) for number in (1, 2, 3)] == [1, 1, 1]
    assert main_line(queue)[:3] == [
        merge_title(queue, third, 3), merge_title(queue, second, 2), merge_title(queue, queue.task_id, 1),
    ]
    assert tasks[1].base_sha == tasks[0].merge_sha and tasks[2].base_sha == tasks[1].merge_sha
    assert [item[1] for item in log if item[0] == "merge"] == [1, 2, 3]


def test_owner_change_of_main_after_update_updates_branch_again(queue, monkeypatch):
    log = trace(queue, monkeypatch)
    second, _ = add_task(queue, {COPY: "export const copy = true\n"})
    owner = []

    def on_suite(task_id, app, qa, e2e):
        if task_id == second and task(queue, task_id).merge_sha is None and not owner:
            owner.append(owner_push(queue, "README.md", "# owner\n"))

    queue.suite.on_suite = on_suite
    run(queue, 20)
    other = task(queue, second)
    assert other.status == S.awaiting_release and len(puts(queue, 2)) == 1
    assert len(updates(log, second)) == 2 and updates(log, second)[-1][3] == owner[0]
    assert other.base_sha == owner[0]
    [index] = where(log, "suite", second, other.head_sha)
    assert log[index][3] == owner[0]


def race_main(setup, monkeypatch, times=1):
    real_merge = setup.github.merge_pr
    raced = []

    def merge(number, *args):
        if number == 2 and len(raced) < times:
            raced.append(owner_push(setup, "README.md", f"# race {len(raced)}\n"))
        return real_merge(number, *args)

    monkeypatch.setattr(setup.github, "merge_pr", merge)
    return raced


def statuses(setup, task_id):
    return [event.payload["to"] for event in events(setup, task_id, TaskEventType.status_changed)]


@pytest.mark.parametrize("race", ["once", "twice", "during_update"])
def test_owner_change_of_main_between_read_and_merge_request_updates_branch_again(queue, monkeypatch, race):
    log = trace(queue, monkeypatch)
    second, _ = add_task(queue, {COPY: "export const copy = true\n"})
    raced = race_main(queue, monkeypatch, 2 if race == "twice" else 1)

    def on_suite(task_id, app, qa, e2e):
        if race == "during_update" and task_id == second and len(updates(log, second)) == 2 and len(raced) == 1:
            raced.append(owner_push(queue, "README.md", "# owner\n"))

    queue.suite.on_suite = on_suite
    run(queue, 28)
    other = task(queue, second)
    refused = 1 if race == "during_update" else len(raced)
    assert len(raced) == 2 or race == "once"
    assert (other.status, other.rework_count) == (S.awaiting_release, 0)
    assert S.needs_attention not in statuses(queue, second)
    assert len(puts(queue, 2)) == refused + 1 and queue.fake.prs[2]["merged"] is True
    assert merge_ops(queue, second) == ["failed"] * refused + ["succeeded"]
    assert len(updates(log, second)) == len(raced) + 1 and updates(log, second)[-1][3] == raced[-1]
    assert other.base_sha == raced[-1]
    [index] = where(log, "suite", second, other.head_sha)
    assert log[index][3] == raced[-1]
    assert main_line(queue).count(merge_title(queue, second, 2)) == 1


@pytest.mark.parametrize("status,changed", [(405, False), (409, True), (422, True)])
def test_refused_merge_needs_retry_unless_main_changed(queue, monkeypatch, status, changed):
    log = trace(queue, monkeypatch)
    second, _ = add_task(queue, {COPY: "export const copy = true\n"})
    raced = race_main(queue, monkeypatch, 1 if changed else 0)
    merge = ("PUT", "/repos/SlavaPush/vibe-chat-app/pulls/2/merge")
    queue.fake.status[merge] = status
    run(queue, 16)
    other = task(queue, second)
    assert other.status == S.needs_attention and f"HTTP {status}" in other.halt_reason
    assert len(puts(queue, 2)) == 1 and merge_ops(queue, second) == ["failed"]
    assert len(updates(log, second)) == 1 and queue.fake.prs[2]["merged"] is False
    assert queue_state(queue)["slot_task_id"] is None
    del queue.fake.status[merge]
    answer = retry(queue, second, f"retry-{status}")
    assert answer.status_code == 200, answer.text
    run(queue, 16)
    other = task(queue, second)
    assert (other.status, other.rework_count) == (S.awaiting_release, 0)
    assert len(updates(log, second)) == (2 if changed else 1)
    assert other.base_sha == (raced[0] if changed else task(queue, queue.task_id).merge_sha)
    assert len(puts(queue, 2)) == 2 and queue.fake.prs[2]["merged"] is True


def test_refused_merge_after_head_changed_outside_factory_does_not_update(queue, monkeypatch):
    log = trace(queue, monkeypatch)
    second, _ = add_task(queue, {COPY: "export const copy = true\n"})
    foreign = []

    def push_branch(_):
        owner_push(queue, "README.md", "# race\n")
        branch = f"refs/heads/factory/{second}"
        head = git(queue.origin.bare, "rev-parse", branch)
        tree = git(queue.origin.bare, "rev-parse", f"{head}^{{tree}}")
        sha = git(queue.origin.bare, "commit-tree", tree, "-p", head, "-m", "outside")
        git(queue.origin.bare, "update-ref", branch, sha)
        foreign.append(sha)
        refuse_once(queue, 2, 405)

    before_merge(queue, monkeypatch, 2, push_branch)
    run(queue, 16)
    other = task(queue, second)
    assert other.status == S.needs_attention and "изменился после решения агента ревью" in other.halt_reason
    assert len(updates(log, second)) == 1 and len(puts(queue, 2)) == 1
    assert merge_ops(queue, second) == ["failed"]
    assert queue.fake.ref(f"factory/{second}") == foreign[0]


def test_refused_merge_of_pr_closed_by_owner_does_not_update(queue, monkeypatch):
    log = trace(queue, monkeypatch)
    second, _ = add_task(queue, {COPY: "export const copy = true\n"})

    def close(_):
        owner_push(queue, "README.md", "# race\n")
        queue.fake.prs[2]["state"] = "closed"

    before_merge(queue, monkeypatch, 2, close)
    run(queue, 16)
    other = task(queue, second)
    assert other.status == S.needs_attention and "HTTP 405" in other.halt_reason
    assert len(updates(log, second)) == 1 and len(puts(queue, 2)) == 1
    assert merge_ops(queue, second) == ["failed"] and other.rework_count == 0
    assert queue_state(queue)["slot_task_id"] is None


def test_crash_inside_refusal_transaction_keeps_both_records_unchanged(queue, monkeypatch):
    second, _ = add_task(queue, {COPY: "export const copy = true\n"})
    seen = []
    real_in = ReleaseWorker._request_update_in

    def request_in(self, conn, c, main, summary):
        result = real_in(self, conn, c, main, summary)
        if "ещё раз" in summary and not seen:
            seen.append(main)
            raise Crash()
        return result

    monkeypatch.setattr(ReleaseWorker, "_request_update_in", request_in)
    before_merge(queue, monkeypatch, 2, lambda _: owner_push(queue, "README.md", "# race\n"))
    settle(queue, 16)
    assert seen
    with queue.store.db.connection() as conn:
        row = conn.fetchone("SELECT merge_check FROM tasks WHERE id = :id", {"id": second})
    assert merge_ops(queue, second)[0] == "started"
    assert '"head_sha": null' not in row["merge_check"]
    assert len(puts(queue, 2)) == 1 and queue.fake.prs[2]["merged"] is False


def revert_number(setup):
    return next((n for n, pr in setup.fake.prs.items() if pr["head"]["ref"].startswith("factory/revert-")), None)


def revert_of(setup, number):
    release_id = setup.fake.prs[number]["head"]["ref"].removeprefix("factory/revert-")
    return release_id, setup.store.get_candidate(release_id).revert


def revert_merges(setup, release_id):
    with setup.store.db.connection() as conn:
        rows = conn.fetchall(
            "SELECT status FROM operations WHERE release_id = :id AND kind = 'merge_pr' ORDER BY started_at, id",
            {"id": release_id},
        )
    return [row["status"] for row in rows]


def revert_commit(setup):
    for sha in git(setup.origin.bare, "rev-list", "--first-parent", "main").split():
        if git(setup.origin.bare, "log", "-1", "--format=%s", sha).startswith("Revert: выпуск"):
            return sha
    return None


def show(setup, sha, path):
    return git(setup.origin.bare, "show", f"{sha}:{path}")


def failed_first(queue):
    before = show(queue, "main", APP)
    second, _ = add_task(queue, {COPY: "export const copy = true\n"})
    run(queue, 4, push=False)
    first = task(queue, queue.task_id)
    assert first.merge_sha is not None and show(queue, first.merge_sha, APP) != before
    queue.fake.add_push_runs(first.merge_sha, chat_web="failure")
    return second, before


def owner_after_revert_pr(queue, pushed, rel="README.md", content="# owner\n"):
    def hook():
        number = revert_number(queue)
        if number is not None and not pushed:
            pushed.append((number, queue.fake.prs[number]["head"]["sha"], owner_push(queue, rel, content)))

    return hook


def assert_reverted_on(queue, second, before, owner, readme):
    commit = revert_commit(queue)
    assert commit is not None and git(queue.origin.bare, "merge-base", "--is-ancestor", owner, commit) == ""
    assert show(queue, commit, APP) == before
    assert show(queue, commit, "README.md") == readme
    assert show(queue, "main", "README.md") == readme and show(queue, "main", APP) == before
    other = task(queue, second)
    assert other.status == S.awaiting_release
    assert main_line(queue)[:2] == [merge_title(queue, second, 2), git(queue.origin.bare, "log", "-1", "--format=%s", commit)]
    assert queue_state(queue)["release_blocked_by"] is None


def test_revert_pr_is_updated_to_main_changed_before_merge(queue, monkeypatch):
    log = trace(queue, monkeypatch)
    second, before = failed_first(queue)
    pushed = []
    run(queue, 18, hooks=[owner_after_revert_pr(queue, pushed)])
    [(number, old_head, owner)] = pushed
    release_id, revert = revert_of(queue, number)
    assert revert.status == "merged" and revert.base_sha == owner
    assert parents(queue, revert.head_sha) == [old_head, owner]
    tree = f"revert-{release_id}"
    assert [item[2:] for item in updates(log, tree)] == [(old_head, owner, revert.head_sha)]
    assert has_runs(queue, revert.head_sha, "pull_request")
    verified = [item for item in log if item[0] == "verify" and item[1] == tree and item[3] == revert.head_sha]
    assert verified and {item[2] for item in verified} == {owner}
    assert where(log, "update", tree)[0] < where(log, "merge", number)[0]
    assert len(puts(queue, number)) == 1 and revert_merges(queue, release_id) == ["succeeded"]
    assert queue.fake.prs[number]["merged"] and queue.fake.prs[number]["head"]["sha"] == revert.head_sha
    assert_reverted_on(queue, second, before, owner, "# owner")


def test_refused_revert_pr_on_changed_main_is_updated_and_merged_once(queue, monkeypatch):
    log = trace(queue, monkeypatch)
    second, before = failed_first(queue)
    raced = []
    real_merge = queue.github.merge_pr

    def merge(number, *args):
        if number not in (1, 2) and not raced:
            raced.append((number, args[0], owner_push(queue, "README.md", "# race\n")))
        return real_merge(number, *args)

    monkeypatch.setattr(queue.github, "merge_pr", merge)
    run(queue, 18)
    [(number, old_head, owner)] = raced
    release_id, revert = revert_of(queue, number)
    assert revert.status == "merged" and revert.base_sha == owner
    assert len(puts(queue, number)) == 2 and revert_merges(queue, release_id) == ["failed", "succeeded"]
    assert [item[2:4] for item in updates(log, f"revert-{release_id}")] == [(old_head, owner)]
    assert parents(queue, revert.head_sha) == [old_head, owner]
    assert has_runs(queue, revert.head_sha, "pull_request")
    assert_reverted_on(queue, second, before, owner, "# race")


def test_refused_revert_pr_on_unchanged_main_is_not_retried(queue, monkeypatch):
    log = trace(queue, monkeypatch)
    second, _ = failed_first(queue)
    real_merge = queue.github.merge_pr
    refused = []

    def merge(number, *args):
        if number not in (1, 2):
            refused.append(number)
            queue.fake.status[("PUT", f"/repos/SlavaPush/vibe-chat-app/pulls/{number}/merge")] = 405
        return real_merge(number, *args)

    monkeypatch.setattr(queue.github, "merge_pr", merge)
    run(queue, 14)
    number = refused[0]
    release_id, revert = revert_of(queue, number)
    assert revert.status == "needs_attention" and "HTTP 405" in revert.reason
    assert len(puts(queue, number)) == 1 and revert_merges(queue, release_id) == ["failed"]
    assert updates(log, f"revert-{release_id}") == []
    assert task(queue, second).merge_sha is None and queue_state(queue)["release_blocked_by"] == release_id


def test_refused_revert_pr_after_head_changed_outside_factory_does_not_update(queue, monkeypatch):
    log = trace(queue, monkeypatch)
    second, _ = failed_first(queue)
    real_merge = queue.github.merge_pr
    foreign = []

    def merge(number, *args):
        if number not in (1, 2) and not foreign:
            owner_push(queue, "README.md", "# race\n")
            branch = f"refs/heads/{queue.fake.prs[number]['head']['ref']}"
            head = git(queue.origin.bare, "rev-parse", branch)
            tree = git(queue.origin.bare, "rev-parse", f"{head}^{{tree}}")
            sha = git(queue.origin.bare, "commit-tree", tree, "-p", head, "-m", "outside")
            git(queue.origin.bare, "update-ref", branch, sha)
            foreign.append((number, sha))
            refuse_once(queue, number, 405)
            try:
                return real_merge(number, *args)
            finally:
                queue.fake.status.clear()
        return real_merge(number, *args)

    monkeypatch.setattr(queue.github, "merge_pr", merge)
    run(queue, 14)
    [(number, sha)] = foreign
    release_id, revert = revert_of(queue, number)
    assert revert.status == "needs_attention" and "изменился после решения агента ревью" in revert.reason
    assert updates(log, f"revert-{release_id}") == []
    assert len(puts(queue, number)) == 1 and revert_merges(queue, release_id) == ["failed"]
    assert queue.fake.ref(queue.fake.prs[number]["head"]["ref"]) == sha
    assert task(queue, second).merge_sha is None and queue_state(queue)["release_blocked_by"] == release_id


def test_revert_update_conflict_needs_attention_and_resume_starts_new_attempt(queue, monkeypatch):
    second, _ = failed_first(queue)
    pushed = []
    real_update = queue.workspace.update_branch
    calls = []

    def update(tree, start, main):
        calls.append(tree)
        return real_update(tree, start, main)

    monkeypatch.setattr(queue.workspace, "update_branch", update)
    hook = owner_after_revert_pr(queue, pushed, APP, "export const App = () => null\n")
    run(queue, 14, hooks=[hook])
    [(number, old_head, owner)] = pushed
    release_id, revert = revert_of(queue, number)
    assert revert.status == "needs_attention" and revert.head_sha == old_head and revert.base_sha == owner
    assert f"Revert-ветка factory/revert-{release_id} не обновлена до main {owner[:7]}" in revert.reason
    assert APP in revert.reason
    assert calls.count(f"revert-{release_id}") == 1
    assert puts(queue, number) == [] and queue.fake.prs[number]["state"] == "open"
    assert task(queue, second).merge_sha is None and queue_state(queue)["release_blocked_by"] == release_id
    assert show(queue, "main", APP) == "export const App = () => null"
    run(queue, 3)
    assert calls.count(f"revert-{release_id}") == 1 and puts(queue, number) == []
    _, admin = queue.factory.login("Вячеслав", app=queue.app)
    release = queue.store.get_candidate(release_id)
    request = ReleaseDecisionRequest(
        decision="resume_releases", expected_version=release.version, idempotency_key="resume-conflict"
    )
    with queue.store.db.connection() as conn:
        assert queue.store.queue_state(conn)["active_release_id"] != release_id
    resume = partial(queue.current.queue.resume_in, None)
    decide_release(queue.store, Participant.model_validate(admin), release_id, request, resume)
    assert queue.store.get_candidate(release_id).revert.attempt == 2
    run(queue, 3)
    assert queue.fake.prs[number]["state"] == "closed" and puts(queue, number) == []
    assert task(queue, second).merge_sha is None and queue_state(queue)["release_blocked_by"] == release_id


REVERT_POINTS = [
    "before_update", "after_update", "push", "lose_merge", "garble_merge", "after_merge", "race_refusal",
]


@pytest.mark.parametrize("point", REVERT_POINTS)
def test_restart_on_every_step_of_revert_update_merges_once(queue, monkeypatch, point):
    second, before = failed_first(queue)
    done = []

    def once(name):
        if name == point and name not in done:
            done.append(name)
            return True
        return False

    real_update = queue.workspace.update_branch
    calls = []

    def update(tree, start, main):
        if tree.startswith("revert-") and once("before_update"):
            raise Crash()
        head = real_update(tree, start, main)
        if tree.startswith("revert-"):
            calls.append(head)
            if once("after_update"):
                raise Crash()
        return head

    real_push = queue.workspace.push

    def push(tree, *args):
        if tree.startswith("revert-") and calls and once("push"):
            raise Crash()
        return real_push(tree, *args)

    real_refused = ReleaseWorker._merge_refused

    def refused(self, c, *args):
        result = real_refused(self, c, *args)
        if c.release_id is not None and once("race_refusal"):
            raise Crash()
        return result

    real_merge = queue.github.merge_pr
    raced = []

    def merge(number, *args):
        if number in (1, 2):
            return real_merge(number, *args)
        if point == "race_refusal" and not raced:
            raced.append(owner_push(queue, "README.md", "# owner\n"))
            return real_merge(number, *args)
        if point in ("lose_merge", "garble_merge") and once(point):
            setattr(queue.fake, point, True)
            try:
                return real_merge(number, *args)
            finally:
                queue.fake.lose_merge = queue.fake.garble_merge = False
                if point == "garble_merge":
                    queue.fake.squash(queue.fake.prs[number], args[0])
        result = real_merge(number, *args)
        if once("after_merge"):
            raise Crash()
        return result

    monkeypatch.setattr(queue.workspace, "update_branch", update)
    monkeypatch.setattr(queue.workspace, "push", push)
    monkeypatch.setattr(ReleaseWorker, "_merge_refused", refused)
    monkeypatch.setattr(queue.github, "merge_pr", merge)
    pushed = raced if point == "race_refusal" else []
    hook = (lambda: None) if point == "race_refusal" else owner_after_revert_pr(queue, pushed)
    for _ in range(30):
        hook()
        settle(queue, 1)
    assert point in done
    owner = pushed[0] if point == "race_refusal" else pushed[0][2]
    number = revert_number(queue)
    release_id, revert = revert_of(queue, number)
    assert (revert.status, revert.base_sha) == ("merged", owner), revert.reason
    assert len(calls) == 1 and parents(queue, revert.head_sha)[1] == owner
    heads = [args[3] for args in queue.pushes if args[0].startswith("revert-")]
    assert set(heads) == {parents(queue, revert.head_sha)[0], revert.head_sha}
    merges = 2 if point == "race_refusal" else 1
    assert len(puts(queue, number)) == merges
    assert revert_merges(queue, release_id)[-1] == "succeeded"
    assert main_line(queue).count(git(queue.origin.bare, "log", "-1", "--format=%s", revert_commit(queue))) == 1
    assert_reverted_on(queue, second, before, owner, "# owner")


RACE_POINTS = [
    "before_refusal_record", "after_refusal_record", "before_second_update", "after_second_update", "after_second_merge",
    "lose_second", "garble_second",
]


@pytest.mark.parametrize("point", RACE_POINTS)
def test_interrupt_on_repeated_update_sends_one_successful_merge_request(queue, monkeypatch, point):
    second, _ = add_task(queue, {COPY: "export const copy = true\n"})
    done = []

    def once(name):
        if name == point and name not in done:
            done.append(name)
            return True
        return False

    real_refused = ReleaseWorker._merge_refused

    def refused(self, c, *args):
        if c.task_id == second and point == "before_refusal_record" and once(point):
            raise Crash()
        result = real_refused(self, c, *args)
        if c.task_id == second and point == "after_refusal_record" and once(point):
            raise Crash()
        return result

    monkeypatch.setattr(ReleaseWorker, "_merge_refused", refused)
    real_update = queue.workspace.update_branch
    calls = []

    def update(tree, start, main):
        second_call = tree == second and len(calls) == 1
        if second_call and point == "before_second_update" and once(point):
            raise Crash()
        head = real_update(tree, start, main)
        if second_call and point == "after_second_update" and once(point):
            raise Crash()
        if tree == second:
            calls.append(head)
        return head

    monkeypatch.setattr(queue.workspace, "update_branch", update)
    real_merge = queue.github.merge_pr
    raced = []

    def merge(number, *args):
        if number != 2:
            return real_merge(number, *args)
        if not raced:
            raced.append(owner_push(queue, "README.md", "# race\n"))
            return real_merge(number, *args)
        if point in ("lose_second", "garble_second") and once(point):
            setattr(queue.fake, f"{point.split('_')[0]}_merge", True)
            try:
                return real_merge(number, *args)
            finally:
                queue.fake.lose_merge = queue.fake.garble_merge = False
                if point == "garble_second":
                    queue.fake.squash(queue.fake.prs[number], args[0])
        result = real_merge(number, *args)
        if point == "after_second_merge" and once(point):
            raise Crash()
        return result

    monkeypatch.setattr(queue.github, "merge_pr", merge)
    settle(queue, 24)
    assert point in done
    if point == "before_refusal_record":
        assert merge_ops(queue, second) == ["started"] and len(puts(queue, 2)) == 1
        queue.clock.offset = timedelta(minutes=31)
        settle(queue, 3)
        held = task(queue, second)
        assert held.status == S.needs_attention and held.merge_pending
        assert queue_state(queue)["slot_task_id"] == second
        queue.clock.offset = timedelta()
        settle(queue, 4)
        assert len(puts(queue, 2)) == 1 and queue.fake.prs[2]["merged"] is False
        return
    other = task(queue, second)
    assert other.status == S.awaiting_release and other.base_sha == raced[0]
    assert len(puts(queue, 2)) == 2 and merge_ops(queue, second) == ["failed", "succeeded"]
    assert main_line(queue).count(merge_title(queue, second, 2)) == 1


@pytest.mark.parametrize("moment", ["_request_update", "_apply_update"])
def test_author_suspended_during_update_frees_slot(queue, monkeypatch, moment):
    _, other_me = queue.factory.login("Ольга", app=queue.app)
    second, _ = add_task(queue, {COPY: "export const copy = true\n"}, owner=other_me["id"])
    owner_push(queue, "README.md", "# owner\n")
    real = getattr(ReleaseWorker, moment)
    suspended = []

    def suspend(self, c, *args):
        result = real(self, c, *args)
        if c.task_id == queue.task_id and not suspended:
            suspended.append(queue.factory.admin.set_state(login_of(queue.factory, queue.me["id"]), "suspend"))
        return result

    monkeypatch.setattr(ReleaseWorker, moment, suspend)
    run(queue, 16)
    assert suspended == ["ok"]
    first, other = task(queue, queue.task_id), task(queue, second)
    assert first.status == S.cancelled and first.merge_sha is None
    assert puts(queue, 1) == [] and queue.fake.prs[1]["state"] == "closed"
    assert other.status == S.awaiting_release and len(puts(queue, 2)) == 1


def test_author_suspended_after_merge_keeps_final_checks(queue):
    _, other_me = queue.factory.login("Ольга", app=queue.app)
    second, _ = add_task(queue, {COPY: "export const copy = true\n"}, owner=other_me["id"])
    run(queue, 4, push=False)
    assert task(queue, queue.task_id).merge_sha is not None
    queue.factory.admin.set_state(login_of(queue.factory, queue.me["id"]), "suspend")
    run(queue, 2, push=False)
    assert task(queue, second).merge_sha is None
    run(queue, 12)
    assert task(queue, queue.task_id).status == S.awaiting_release
    assert task(queue, second).status == S.awaiting_release and len(puts(queue, 2)) == 1


def test_token_from_main_does_not_block_push_of_updated_branch(queue):
    owner_push(queue, "README.md", f"# owner {'ghp_' + 'Z9y8X7w6' * 5}\n")
    run(queue, 10)
    assert task(queue, queue.task_id).status == S.awaiting_release and len(puts(queue, 1)) == 1


def test_token_in_task_commit_blocks_push_of_updated_branch(queue):
    second, _ = add_task(queue, {COPY: f"export const copy = '{'ghp_' + 'Q1w2E3r4' * 5}'\n"})
    run(queue, 10)
    other = task(queue, second)
    assert other.status == S.needs_attention and "секрет" in other.halt_reason
    assert other.pr_number is None and puts(queue, 2) == []


def commit_all(repo, message):
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def write(repo, rel, content):
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(content, encoding="utf-8")


def amend_merge(repo, rel, content):
    write(repo, rel, content)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--amend", "--no-edit")
    assert len(git(repo, "rev-list", "--parents", "-n1", "HEAD").split()) == 3


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    write(tmp_path, "a.txt", "a\n")
    write(tmp_path, "shared.txt", "one\ntwo\nthree\nfour\nfive\n")
    return tmp_path, commit_all(tmp_path, "base")


def merge_main_into_task(repo, base, task_files, main_files):
    git(repo, "checkout", "-q", "-b", "task", base)
    for rel, content in task_files.items():
        write(repo, rel, content)
    commit_all(repo, "task")
    git(repo, "checkout", "-q", "main")
    for rel, content in main_files.items():
        write(repo, rel, content)
    main = commit_all(repo, "owner")
    git(repo, "checkout", "-q", "task")
    git(repo, "merge", "-q", "--no-ff", "--no-edit", "main")
    return main


def test_scan_finds_secret_of_task_commit_from_new_base(repo):
    path, base = repo
    main = merge_main_into_task(path, base, {"t.txt": f"{TOKEN}\n"}, {"m.txt": "m\n"})
    leak = scan_range(path, main, "HEAD")
    assert leak is not None and "t.txt" in leak.place


def test_scan_finds_secret_added_by_merge_commit(repo):
    path, base = repo
    main = merge_main_into_task(path, base, {"t.txt": "t\n"}, {"m.txt": "m\n"})
    amend_merge(path, "evil.txt", f"{TOKEN}\n")
    leak = scan_range(path, main, "HEAD")
    assert leak is not None and "evil.txt" in leak.place


def test_scan_finds_secret_in_file_name_added_by_merge_commit(repo):
    path, base = repo
    main = merge_main_into_task(path, base, {"t.txt": "t\n"}, {"m.txt": "m\n"})
    amend_merge(path, f"{TOKEN}.txt", "x\n")
    leak = scan_range(path, main, "HEAD")
    assert leak is not None and "имени файла" in leak.place


def test_scan_finds_secret_in_merge_resolution_of_file_changed_on_both_sides(repo):
    path, base = repo
    main = merge_main_into_task(
        path, base, {"shared.txt": "ONE\ntwo\nthree\nfour\nfive\n"}, {"shared.txt": "one\ntwo\nthree\nfour\nFIVE\n"},
    )
    amend_merge(path, "shared.txt", f"ONE\ntwo\n{TOKEN}\nfour\nFIVE\n")
    leak = scan_range(path, main, "HEAD")
    assert leak is not None and "shared.txt" in leak.place


@pytest.mark.parametrize("octopus", [False, True])
def test_scan_finds_secret_of_side_branch_merged_by_task(repo, octopus):
    path, base = repo
    git(path, "checkout", "-q", "-b", "side", base)
    write(path, "side.txt", f"{TOKEN}\n")
    commit_all(path, "side")
    git(path, "checkout", "-q", "-b", "task", base)
    write(path, "t.txt", "t\n")
    commit_all(path, "task")
    if not octopus:
        git(path, "merge", "-q", "--no-ff", "--no-edit", "side")
    git(path, "checkout", "-q", "main")
    write(path, "m.txt", "m\n")
    main = commit_all(path, "owner")
    git(path, "checkout", "-q", "task")
    git(path, "merge", "-q", "--no-ff", "--no-edit", *(("side", "main") if octopus else ("main",)))
    if octopus:
        assert len(git(path, "rev-list", "--parents", "-n1", "HEAD").split()) == 4
    leak = scan_range(path, main, "HEAD")
    assert leak is not None and "side.txt" in leak.place


def test_scan_finds_secret_removed_by_later_ordinary_commit(repo):
    path, base = repo
    write(path, "x.txt", f"{TOKEN}\n")
    commit_all(path, "plain")
    write(path, "x.txt", "clean\n")
    commit_all(path, "clean")
    leak = scan_range(path, base, "HEAD")
    assert leak is not None and "x.txt" in leak.place
