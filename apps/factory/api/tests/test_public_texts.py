import json
import time
from dataclasses import replace

import pytest
from conftest import (
    PRODUCT,
    classification,
    git,
    pr_review_answer,
    qa_answer,
    spec_answer,
    wait_for,
)
from test_end_to_end import SERVER_TASK, e2e
from test_owner_review import server_task, summary_writes
from test_release_queue import blocked, drive_revert, q
from test_release_worker import decide, drive, opened, setup
from test_server_graph import server_answer

from app import release as release_module
from app import workspace as workspace_module
from app.branch_check import WorkspaceError
from app.config import Settings
from app.release import ReleaseWorker
from app.rework import HIDDEN, secrets_of
from app.schemas import TaskStatus
from app.secret_scan import KNOWN, find_secret, scan_range
from app.workspace import PushResult

APP = "apps/chat/web/src/App.tsx"
EXTRA = "apps/chat/web/src/Extra.ts"
MARK = "synthetic-anthropic-marker-7f3a"
SHORT = "qa" + "REF" + "37" + "vp"
TAIL = "Q7xR3k" * 6
SAMPLES = {
    "ключ Anthropic": "sk-" + "ant-" + "api03-" + TAIL,
    "ключ OpenAI": "sk-" + "proj-" + TAIL,
    "токен GitHub": "gh" + "p_" + "A1" * 18,
    "ключ Supabase": "sb_" + "secret_" + TAIL,
    "ключ Render": "rnd" + "_" + TAIL,
    "ключ AWS": "AK" + "IA" + "Q7XR3K" * 2 + "Q7XR",
    "ключ Google": "AI" + "za" + TAIL[:35],
    "токен Slack": "xo" + "xb-" + "1234567890-" + TAIL,
    "ключ Stripe": "sk" + "_live_" + TAIL,
    "закрытый ключ": "-----BEGIN " + "OPENSSH PRIVATE KEY-----",
    "JWT": "ey" + "J" + "a" * 10 + ".ey" + "J" + "b" * 10 + "." + "c" * 10,
    "пароль в адресе": "postgresql://admin:" + TAIL + "@db.company.org:5432/prod",
}
SAFE = (
    "postgresql://vibe:vibe@127.0.0.1:5432/vibe",
    "postgresql://user:secret-db-value@pooler.test,LOCALHOST:5432/postgres",
    "postgresql://vibe:vibe@host.docker.internal:5432/vibe",
    "postgresql://postgres:$POSTGRES_PASSWORD@db.company.org:5432/chat",
    "const url = `postgresql://${user}:${password}@${host}/db`",
    'const token = localStorage.getItem("token")',
    "ключ модели " + "sk-" + "test-anthropic-value-123",
    'PATTERN = r"(?:sk-ant-|sk-proj-|sk-|sb_secret_|sb_publishable_)[A-Za-z0-9_\\-]{16,}"',
    "mask-image: linear-gradient(black, transparent); --sk-color-primary-dark-mode-v2: #000;",
    "Задача фабрики tsk_0123456789ab (#12)",
    "Отмена слияния 0123456\n\nThis reverts commit " + "0123456789abcdef" * 2 + "01234567.",
)
CONTROL = {
    "text": "Контроль-текста-участника-5521",
    "title": "Контроль-заголовка-4412",
    "summary": "Контроль-требований-7310",
    "criterion": "Контроль-критерия-8820",
    "plan": "Контроль-плана-9931",
    "developer": "Контроль-сводки-разработчика-1205",
    "qa": "Контроль-сводки-QA-3307",
    "critic": "Контроль-замечания-критика-6608",
    "reasons": "Контроль-обоснования-ревью-7709",
    "owner": "Контроль-сводки-владельцу-2210",
}


@pytest.mark.parametrize("rule", list(SAMPLES))
def test_secret_rules_find_synthetic_values(rule):
    assert find_secret(f"export const value = '{SAMPLES[rule]}'\n") == rule


@pytest.mark.parametrize("text", SAFE)
def test_safe_lines_are_not_secrets(text):
    assert find_secret(text) is None


def test_long_tokens_are_scanned_in_linear_time():
    started = time.monotonic()
    assert find_secret("a." * 200_000) is None
    assert time.monotonic() - started < 5


def test_known_values_follow_settings_secrets():
    known = secrets_of(replace(Settings(), anthropic_api_key=SHORT, openai_api_key="seven77"))
    assert SHORT in known and "seven77" not in known
    assert find_secret(f"export const label = '{SHORT}'", known) == KNOWN
    assert find_secret("export const label = 'seven77'", known) is None


def test_scan_reads_whole_new_version_of_file(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a.ts").write_text(f"export const a = '{MARK}'\nexport const b = 1\n", encoding="utf-8")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "base")
    base = git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "a.ts").write_text(f"export const a = '{MARK}'\nexport const b = 2\n", encoding="utf-8")
    git(tmp_path, "commit", "-q", "-am", "change")
    head = git(tmp_path, "rev-parse", "HEAD")
    lines = git(tmp_path, "diff", "-U0", base, head).splitlines()
    assert [line for line in lines if line.startswith("+") and not line.startswith("+++")] == ["+export const b = 2"]
    leak = scan_range(tmp_path, base, head, [MARK])
    assert (leak.rule, leak.place) == (KNOWN, f"файле a.ts в commit {head[:7]}")
    assert scan_range(tmp_path, base, head, []) is None


def test_product_sources_have_no_findings():
    names = git(PRODUCT, "ls-tree", "-r", "--name-only", "refs/heads/main").splitlines()
    found = [
        name for name in names
        if find_secret(name) or find_secret(git(PRODUCT, "cat-file", "blob", f"refs/heads/main:{name}"))
    ]
    assert len(names) > 100 and found == []


def marked(setup):
    setup.settings = replace(setup.settings, anthropic_api_key=MARK)


def private(setup, value):
    texts = [setup.task().halt_reason or ""]
    texts += [json.dumps(event.payload, ensure_ascii=False) for event in setup.events()]
    texts += [json.dumps(row, ensure_ascii=False, default=str) for row in setup.ops()]
    return any(value in text for text in texts)


def requests(setup):
    return [(request.method, request.url.path) for request in setup.fake.requests]


def write(setup, content, message, rel=APP):
    path = setup.workspace.worktree_path(setup.task_id)
    (path / rel).parent.mkdir(parents=True, exist_ok=True)
    (path / rel).write_text(content, encoding="utf-8")
    return setup.workspace.commit(setup.task_id, message)


@pytest.mark.parametrize("place", ["message", "file", "name", "known", "new"])
def test_secret_in_any_branch_commit_stops_push_before_github(setup, place):
    setup.settings = replace(setup.settings, anthropic_api_key=SHORT if place == "known" else MARK)
    path = setup.workspace.worktree_path(setup.task_id)
    original = (path / APP).read_text(encoding="utf-8")
    value, rule = {
        "message": (MARK, KNOWN), "file": (SAMPLES["токен GitHub"], "токен GitHub"), "name": (MARK, KNOWN),
        "known": (SHORT, KNOWN), "new": (SAMPLES["ключ Render"], "ключ Render"),
    }[place]
    if place == "message":
        first = write(setup, f"{original}\nexport const label = 'visible'\n", f"Проверка формы\n\n{value}")
        where = f"в сообщении commit {first[:7]}"
    elif place == "name":
        first = write(setup, "export {}\n", "Новый файл", f"apps/chat/web/src/{value}.ts")
        where = f"в имени файла в commit {first[:7]}"
    elif place == "new":
        first = write(setup, f"export const value = '{value}'\n", "Новый файл", EXTRA)
        (path / EXTRA).unlink()
        where = f"в файле {EXTRA} в commit {first[:7]}"
    else:
        first = write(setup, f"{original}\nexport const label = '{value}'\n", "Проверка поля")
        where = f"в файле {APP} в commit {first[:7]}"
    last = write(setup, original, "Восстановление текста")
    if place != "name":
        assert value not in git(path, "diff", setup.task().base_sha, last)
    drive(setup.worker(), setup.task_id)
    task = setup.task()
    assert (task.status, task.head_sha) == (TaskStatus.needs_attention, None)
    assert (requests(setup), setup.pushes, setup.remote()) == ([], [], None)
    assert task.halt_reason == (
        f"Отправка ветки factory/{setup.task_id} остановлена: {where} найдено значение, похожее на секрет ({rule}). "
        "Ветка не отправлена в GitHub."
    )
    assert setup.client.get(f"/api/tasks/{setup.task_id}").json()["halt_reason"] == task.halt_reason
    assert not private(setup, value)


def test_unfinished_secret_check_stops_push_without_detail(setup, monkeypatch):
    marked(setup)

    def broken(*args):
        raise WorkspaceError(f"git cat-file завершился с кодом 128. fatal: {MARK}")

    monkeypatch.setattr(workspace_module, "scan_range", broken)
    drive(setup.worker(), setup.task_id)
    task = setup.task()
    assert task.status == TaskStatus.needs_attention and requests(setup) == [] and setup.pushes == []
    assert task.halt_reason == (
        f"Отправка ветки factory/{setup.task_id} остановлена: проверка на секреты не завершена "
        f"(git cat-file завершился с кодом 128. fatal: {HIDDEN}). Ветка не отправлена в GitHub."
    )
    assert not private(setup, MARK)


def test_push_retry_checks_branch_again(setup, monkeypatch):
    scans = []
    failures = [PushResult.error, PushResult.error]
    real_scan = setup.workspace.scan_branch
    real_push = setup.workspace.push

    def flaky(*args, **kwargs):
        return failures.pop(0) if failures else real_push(*args, **kwargs)

    monkeypatch.setattr(setup.workspace, "scan_branch", lambda *args: scans.append(args[2]) or real_scan(*args))
    monkeypatch.setattr(setup.workspace, "push", flaky)
    worker = setup.worker()
    drive(worker, setup.task_id)
    assert setup.remote() is None and scans == [setup.head]
    drive(worker, setup.task_id)
    assert setup.remote() is None and scans == [setup.head] * 2
    drive(worker, setup.task_id)
    assert setup.remote() == setup.head and scans == [setup.head] * 3
    assert setup.task().pr_number == 1


@pytest.mark.parametrize("place", ["заголовке PR", "описании PR"])
def test_secret_in_pr_text_stops_creation_until_text_is_safe(setup, monkeypatch, place):
    marked(setup)
    with monkeypatch.context() as patch:
        if place == "заголовке PR":
            patch.setattr(release_module, "public_title", lambda task: f"Задача {MARK}")
        else:
            patch.setattr(ReleaseWorker, "_body", lambda self, c: f"Описание {MARK}\n")
        worker = setup.worker()
        drive(worker, setup.task_id)
        task = setup.task()
        assert (task.status, task.head_sha, task.pr_number) == (TaskStatus.needs_attention, setup.head, None)
        assert requests(setup) == [("POST", "/app/installations/174735588/access_tokens")] and setup.fake.prs == {}
        assert task.halt_reason == (
            f"Создание PR ветки factory/{setup.task_id} остановлено: в {place} найдено значение, похожее на секрет "
            f"({KNOWN}). Запрос в GitHub не отправлен."
        )
        assert decide(setup, "retry", f"retry-{place}").status_code == 200
        drive(worker, setup.task_id)
        assert setup.task().status == TaskStatus.needs_attention and len(setup.fake.requests) == 1
    assert decide(setup, "retry", f"safe-{place}").status_code == 200
    drive(worker, setup.task_id)
    task = setup.task()
    assert (task.status, task.pr_number) == (TaskStatus.awaiting_integration, 1)
    assert setup.fake.prs[1]["title"] == f"Задача фабрики {setup.task_id}" and MARK not in setup.fake.prs[1]["body"]
    assert len(setup.pushes) == 1 and not private(setup, MARK)


def test_secret_in_owner_request_keeps_pr_description(setup, monkeypatch):
    marked(setup)
    monkeypatch.setattr(ReleaseWorker, "_owner_facts", lambda self, c: [f"Факт {MARK}"])
    worker = server_task(setup)
    body = setup.fake.prs[1]["body"]
    drive(worker, setup.task_id)
    task = setup.task()
    assert task.status == TaskStatus.needs_attention and task.owner_review is None
    assert summary_writes(setup) == [] and setup.fake.prs[1]["body"] == body and setup.fake.merges() == 0
    assert task.halt_reason == (
        f"Запрос владельцу в PR #1 остановлен: в описании PR найдено значение, похожее на секрет ({KNOWN}). "
        "Запрос в GitHub не отправлен."
    )
    assert not private(setup, MARK)


def test_secret_in_merge_title_stops_merge(setup, monkeypatch):
    marked(setup)
    worker = opened(setup)
    setup.fake.add_pr_runs(setup.head, 1)
    monkeypatch.setattr(release_module, "public_title", lambda task: f"Задача {MARK}")
    drive(worker, setup.task_id)
    task = setup.task()
    assert (task.status, task.merge_sha, setup.fake.merges()) == (TaskStatus.needs_attention, None, 0)
    assert task.halt_reason == (
        f"Слияние PR #1 остановлено: в заголовке commit слияния найдено значение, похожее на секрет ({KNOWN}). "
        "Запрос в GitHub не отправлен."
    )
    assert not private(setup, MARK)


def test_secret_in_revert_pr_stops_creation_and_shows_reason(q, monkeypatch):
    _, release, _ = blocked(q)
    worker = q.worker(anthropic_api_key=MARK)
    monkeypatch.setattr(ReleaseWorker, "_body", lambda self, c: f"Revert {MARK}\n")
    drive_revert(q, worker)
    revert = q.release(release.id).revert
    assert (revert.status, revert.pr_number) == ("needs_attention", None) and q.fake.prs == {}
    assert revert.head_sha and q.fake.ref(f"factory/revert-{release.id}") == revert.head_sha
    assert revert.reason == (
        f"Создание PR ветки factory/revert-{release.id} остановлено: в описании PR найдено значение, похожее на "
        f"секрет ({KNOWN}). Запрос в GitHub не отправлен."
    )
    [shown] = [item for item in q.admin.get("/api/releases").json() if item["id"] == release.id]
    assert shown["revert"]["reason"] == revert.reason
    events = [json.dumps(event.payload, ensure_ascii=False) for event in q.store.events_after(release.task_id, 0, 1000)]
    assert not any(MARK in text for text in events)


def published(e2e):
    parts = [
        json.dumps(json.loads(request.content), ensure_ascii=False) for request in e2e.fake.requests if request.content
    ]
    parts.append(git(e2e.origin.bare, "for-each-ref", "--format=%(refname)"))
    parts.append(git(e2e.origin.bare, "log", "--all", "-p", "--no-color", "--format=%H%n%an <%ae>%n%B"))
    return "\n".join(parts)


def counters(e2e, pushes):
    found = [(request.method, request.url.path, request.content) for request in e2e.fake.requests]
    return {
        "push": len(pushes),
        "token": sum(1 for method, path, _ in found if path.startswith("/app/installations/")),
        "create_pr": sum(1 for method, path, _ in found if (method, path.rsplit("/", 1)[-1]) == ("POST", "pulls")),
        "pr_body": sum(1 for method, _, body in found if method == "PATCH" and b'"body"' in body),
        "close_pr": sum(1 for method, _, body in found if method == "PATCH" and b'"state"' in body),
        "merge": e2e.fake.merges(),
    }


def owner_approves(e2e, number, head):
    e2e.settle()
    e2e.fake.review(number, "SlavaPush", "APPROVED", head)
    e2e.settle()


def test_public_texts_keep_private_data_in_factory(e2e, factory, monkeypatch):
    factory.anthropic.answer = classification(change_class="backend_api", title=f"Заметки {CONTROL['title']}")
    e2e.start()
    pushes = []
    real_push = e2e.app.state.workspace.push
    monkeypatch.setattr(e2e.app.state.workspace, "push", lambda *args: pushes.append(args) or real_push(*args))
    spec = {
        "summary": f"Заметки на сервере {CONTROL['summary']}",
        "acceptance_criteria": [f"Заметка сохраняется {CONTROL['criterion']}"],
        "plan": [f"apps/chat/api/app/notes.py: модуль заметок {CONTROL['plan']}"],
    }
    finding = {
        "blocking": False, "criterion": None, "file": None, "line": None, "text": CONTROL["critic"], "reproduction": None,
    }
    e2e.gateway.handlers.update(
        supervisor=lambda call: spec_answer(call) | spec,
        developer=lambda call: server_answer(call) | {"summary": CONTROL["developer"]},
        qa=lambda call: qa_answer(call) | {"summary": CONTROL["qa"]},
        critic=lambda call: {"verdict": "pass", "findings": [finding]},
        pr_reviewer=lambda call: pr_review_answer(summary=CONTROL["owner"]) | {"reasons": CONTROL["reasons"]},
    )
    task_id = e2e.post(f"{SERVER_TASK} {CONTROL['text']}")
    number = e2e.open_pr(task_id)
    head = e2e.task(task_id).head_sha
    e2e.fake.add_pr_runs(head, number)
    owner_approves(e2e, number, head)
    merge_sha = e2e.merge(task_id)
    [release] = e2e.candidates(task_id)
    e2e.service.broken.add(merge_sha[:7])
    e2e.deploy(release.id)
    e2e.render.set(e2e.store.get_candidate(release.id).rollback.render_deploy_id, "live")
    e2e.settle()
    rolled = e2e.store.get_candidate(release.id)
    reasons = [rolled.blocked_reason, e2e.store.get_task(task_id).rework_reason]
    revert = rolled.revert
    e2e.fake.add_pr_runs(revert.head_sha, revert.pr_number)
    owner_approves(e2e, revert.pr_number, revert.head_sha)
    fix = e2e.store.get_candidate(release.id).revert.fix_sha
    e2e.fake.add_push_runs(fix)
    e2e.settle()
    [candidate] = [item for item in e2e.candidates(task_id) if item.commit_sha == fix]
    e2e.deploy(candidate.id)
    wait_for(
        lambda: (lambda task: task.rework_count == 1 and task.status == TaskStatus.awaiting_integration)(
            e2e.store.get_task(task_id)
        ),
        60, "rework",
    )
    e2e.settle()
    rework, rework_head = e2e.task(task_id).pr_number, e2e.task(task_id).head_sha
    assert (rework, rework_head) == (3, e2e.fake.ref(f"factory/{task_id}-r1"))
    e2e.fake.add_pr_runs(rework_head, rework)
    owner_approves(e2e, rework, rework_head)
    rework_merge = e2e.merge(task_id)
    [final] = [item for item in e2e.candidates(task_id) if item.commit_sha == rework_merge]
    e2e.deploy(final.id)
    assert e2e.task(task_id).status == TaskStatus.released

    text = published(e2e)
    hidden = [*CONTROL.values(), *filter(None, reasons), "SlavaPush", e2e.me["display_name"]]
    assert [value for value in hidden if value in text] == []
    assert counters(e2e, pushes) == {"push": 3, "token": 1, "create_pr": 3, "pr_body": 3, "close_pr": 0, "merge": 3}
    titles = [e2e.fake.prs[key]["title"] for key in sorted(e2e.fake.prs)]
    assert titles == [
        f"Задача фабрики {task_id}", f"Revert: выпуск {release.id}", f"Задача фабрики {task_id}, доработка 1",
    ]
    subjects = git(e2e.origin.bare, "log", "--all", "--format=%s").splitlines()
    assert f"Отмена слияния {merge_sha[:7]}" in subjects and f"Задача {task_id}: изменения разработчика" in subjects
    assert f"Задача {task_id}: тест QA" in subjects
    shown = e2e.client.get(f"/api/tasks/{task_id}").json()
    assert CONTROL["title"] in shown["title"] and CONTROL["text"] in shown["text"]
    assert CONTROL["summary"] in shown["spec"]["summary"] and CONTROL["owner"] in shown["pr_review"]["owner_summary"]
    assert (shown["status"], shown["halt_reason"]) == ("released", None)
