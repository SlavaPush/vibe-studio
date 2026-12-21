import json
from dataclasses import replace
from functools import partial

import anthropic
import httpx
import httpx2
import openai
import pytest
from conftest import FakeAnthropic, FakeOpenAI, Factory, PgAdmin, lost, pr_review_answer, refused, wait_for
from test_graph import decide, spec_required, wait_status
from test_pr_review import checked, reviews
from test_release_queue import blocked, drive_revert, q  # noqa: F401
from test_release_worker import drive, setup  # noqa: F401

from app.intake import UNAVAILABLE
from app.models_gateway import ModelsGateway, OutcomeUnknown, ProviderError, ProviderReply, provider_failure
from app.registry import Registry
from app.release import REVIEW_PAID, REVIEW_UNKNOWN
from app.roles import Turn
from app.runner import PAID_HALT, UNKNOWN_HALT
from app.schemas import AgentRole, TaskStatus
from app.work_access import AccessWatch, PaidStopped

pytestmark = pytest.mark.pg

TURN = {
    "actions": [{"kind": "read_file", "path": "web/src/App.tsx", "content": None, "step": None}],
    "done": False,
    "summary": "Читаю файл",
}
UNKNOWN_ERRORS = {
    "timeout": lambda: lost("anthropic", timeout=True),
    "connection": lambda: lost("anthropic"),
    "500": lambda: refused("anthropic", 500),
    "502": lambda: refused("anthropic", 502),
    "503": lambda: refused("anthropic", 503),
    "504": lambda: refused("anthropic", 504),
    "529_api_error": lambda: refused("anthropic", 529, "api_error"),
}
REFUSED_CODES = [400, 401, 402, 403, 404, 413, 422, 429, 529]
UI_TEXT = "Добавить кнопку копирования"
UI_TASK_TEXT = "Добавить под каждым ответом ассистента кнопку копирования текста ответа в буфер обмена."


class Crash(BaseException):
    pass


@pytest.fixture(params=["fake", "postgres"])
def access(request, database_url, tmp_path):
    if request.param == "fake":
        instance = Factory(database_url, tmp_path)
    else:
        stand = request.getfixturevalue("registry_stand")
        instance = Factory(database_url, tmp_path, registry=Registry(stand.url), admin=PgAdmin(stand.stand))
    yield instance
    instance.admin.set_paid(True)
    instance.close()


def login_of(factory, participant_id):
    with factory.store.db.connection() as conn:
        account_id = conn.fetchone("SELECT account_id FROM participants WHERE id = :id", {"id": participant_id})["account_id"]
    return factory.registry.accounts[account_id]["login"]


def calls_of(store, task_id):
    with store.db.connection() as conn:
        return conn.fetchall(
            "SELECT role, model, status FROM model_calls WHERE task_id = :id ORDER BY started_at, id", {"id": task_id}
        )


def test_new_task_is_refused_while_paid_operations_are_stopped(access):
    client, _ = access.login()
    assert access.admin.set_paid(False) is True
    for text in [UI_TASK_TEXT] * 6 + ["1234567890 " * 3]:
        response = access.post_task(client, text)
        assert response.status_code == 503
        assert response.json() | {"operation_id": "op"} == {
            "code": "paid_operations_stopped", "message": "Новые платные операции остановлены владельцем.",
            "retryable": False, "operation_id": "op",
        }
    assert access.store.list_tasks() == []
    assert access.openai.moderation_calls == [] and access.anthropic.calls == []
    access.admin.set_paid(True)
    for _ in range(5):
        assert access.post_task(client).status_code == 201
    assert access.post_task(client).status_code == 429
    access.admin.set_paid(False)
    assert access.post_task(client).status_code == 503


@pytest.mark.parametrize("moment", ["moderation", "classifier"])
def test_paid_stop_during_intake_stops_next_call(access, moment):
    client, _ = access.login()
    if moment == "moderation":
        moderate = access.openai.moderations.create

        def stopping(**kwargs):
            access.admin.set_paid(False)
            return moderate(**kwargs)

        access.openai.moderations.create = stopping
    else:
        access.anthropic.error = refused("anthropic")
        create = access.anthropic.messages.create

        def stopping(**kwargs):
            access.admin.set_paid(False)
            return create(**kwargs)

        access.anthropic.messages.create = stopping
    response = access.post_task(client)
    assert (response.status_code, response.json()["code"]) == (503, "paid_operations_stopped")
    assert access.store.list_tasks() == []
    assert len(access.anthropic.calls) == (0 if moment == "moderation" else 1)
    assert access.openai.calls == []


def test_lost_access_during_intake_stops_calls(factory):
    login, _ = factory.admin.create()
    client, _ = factory.sign_in(login)
    moderate = factory.openai.moderations.create

    def changed(**kwargs):
        factory.admin.set_state(login, "suspend")
        factory.admin.set_state(login, "resume")
        return moderate(**kwargs)

    factory.openai.moderations.create = changed
    response = factory.post_task(client)
    assert (response.status_code, response.json()["code"]) == (401, "unauthorized")
    assert factory.anthropic.calls == [] and factory.store.list_tasks() == []


def test_unknown_access_during_intake_is_503_without_call(factory):
    client, _ = factory.login()
    moderate = factory.openai.moderations.create

    def down(**kwargs):
        factory.registry.down = True
        return moderate(**kwargs)

    factory.openai.moderations.create = down
    response = factory.post_task(client)
    factory.registry.down = False
    factory.openai.moderations.create = moderate
    assert (response.status_code, response.json()["code"]) == (503, "access_unavailable")
    assert factory.anthropic.calls == [] and factory.store.list_tasks() == []
    assert factory.post_task(client).status_code == 201


@pytest.mark.parametrize("kind", ["timeout", "connection"])
def test_intake_classifier_without_answer_has_no_fallback(factory, kind):
    client, _ = factory.login()
    factory.anthropic.error = lost("anthropic", timeout=kind == "timeout")
    task = factory.post_task(client).json()
    assert (task["status"], task["rejection_reason"]) == ("rejected", UNAVAILABLE)
    assert task["usage"]["model_calls"] == 2
    assert len(factory.anthropic.calls) == 1 and factory.openai.calls == []


def gateway_setup(factory):
    _, me = factory.login()
    task_id = factory.queued_task(me["id"])
    claude, gpt = FakeAnthropic(), FakeOpenAI()
    gateway = ModelsGateway(factory.settings, anthropic_client=claude, openai_client=gpt)
    return factory.store, task_id, claude, gpt, gateway


@pytest.mark.parametrize("kind", list(UNKNOWN_ERRORS))
def test_unknown_outcome_is_spent_without_repeat_or_fallback(factory, kind):
    store, task_id, claude, gpt, gateway = gateway_setup(factory)
    claude.error = UNKNOWN_ERRORS[kind]()
    gpt.answer = json.dumps(TURN)
    with pytest.raises(OutcomeUnknown):
        gateway.structured(store, task_id, AgentRole.developer, "implement", "S", "U", Turn)
    assert len(claude.calls) == 1 and gpt.calls == []
    task = store.get_task(task_id)
    assert (task.usage.model_calls, task.usage.input_tokens, task.usage.cost_usd) == (1, 0, 0)
    assert calls_of(store, task_id) == [{"role": "developer", "model": "anthropic/claude-sonnet-5-5", "status": "unknown"}]


@pytest.mark.parametrize("status", REFUSED_CODES)
def test_confirmed_refusal_allows_fallback_with_new_check(factory, status):
    store, task_id, claude, gpt, gateway = gateway_setup(factory)
    claude.error = refused("anthropic", status)
    gpt.answer = json.dumps(TURN)
    permits = []
    check = store.access.permit
    store.access.permit = lambda *args, **kwargs: permits.append(args) or check(*args, **kwargs)
    reply = gateway.structured(store, task_id, AgentRole.developer, "implement", "S", "U", Turn)
    assert reply.summary == TURN["summary"]
    assert len(claude.calls) == 1 and len(gpt.calls) == 1
    assert len(permits) == 2
    assert [row["status"] for row in calls_of(store, task_id)] == ["refused", "succeeded"]
    assert store.get_task(task_id).usage.model_calls == 2


def test_fallback_is_not_called_after_paid_stop(access):
    store, task_id, claude, gpt, gateway = gateway_setup(access)
    claude.error = refused("anthropic")
    create = claude.messages.create

    def stopping(**kwargs):
        access.admin.set_paid(False)
        return create(**kwargs)

    claude.messages.create = stopping
    with pytest.raises(PaidStopped):
        gateway.structured(store, task_id, AgentRole.developer, "implement", "S", "U", Turn)
    assert gpt.calls == [] and store.get_task(task_id).usage.model_calls == 1


def test_overload_is_refusal_only_with_provider_code():
    request = httpx.Request("POST", "https://api.openai.com/v1")
    body = {"code": "server_is_overloaded", "message": "Slow down", "type": "server_error"}
    response = httpx.Response(503, request=request, json={"error": body})
    overloaded = openai.APIStatusError("Slow down", response=response, body=body)
    assert isinstance(provider_failure("openai", overloaded), ProviderError)
    assert isinstance(provider_failure("openai", refused("openai", 503)), OutcomeUnknown)
    assert isinstance(provider_failure("openai", refused("openai", 529)), OutcomeUnknown)
    assert isinstance(provider_failure("anthropic", refused("anthropic", 529)), ProviderError)
    assert isinstance(provider_failure("anthropic", refused("anthropic", 529, "api_error")), OutcomeUnknown)
    validation = anthropic.APIResponseValidationError(httpx.Response(200, request=request), None)
    assert isinstance(provider_failure("anthropic", validation), OutcomeUnknown)


@pytest.mark.parametrize("status", [500, 529])
def test_provider_error_text_does_not_reach_errors_or_events(factory, status):
    key = "sk-" + "ant-" + "qa54synthetic0000000000"
    store, task_id, claude, gpt, _ = gateway_setup(factory)
    gateway = ModelsGateway(
        replace(factory.settings, anthropic_api_key=key, openai_api_key=key), anthropic_client=claude, openai_client=gpt
    )
    request = httpx.Request("POST", "https://api.anthropic.com/v1", headers={"x-api-key": key})
    kind = "overloaded_error" if status == 529 else "api_error"
    body = {"error": {"type": kind, "message": f"bad key {key} for {UI_TEXT}"}}
    response = httpx.Response(status, request=request, json=body)
    claude.error = anthropic.APIStatusError(f"bad key {key} for {UI_TEXT}", response=response, body=body)
    gpt.error = refused("openai")
    with pytest.raises(ProviderError if status == 529 else OutcomeUnknown) as error:
        gateway.structured(store, task_id, AgentRole.qa, "qa", "S", "U", Turn)
    assert key not in str(error.value) and UI_TEXT not in str(error.value)
    with store.db.connection() as conn:
        rows = [
            conn.fetchall(f"SELECT * FROM {table} WHERE task_id = :id", {"id": task_id})
            for table in ("task_events", "model_calls", "operations")
        ]
        rows.append(conn.fetchall("SELECT * FROM tasks WHERE id = :id", {"id": task_id}))
    text = json.dumps(rows, default=str, ensure_ascii=False)
    assert key not in text and "bad key" not in text


def test_sdk_clients_do_not_retry_on_their_own(factory):
    settings = replace(factory.settings, anthropic_api_key="test-anthropic-key", openai_api_key="test-openai-key")
    gateway = ModelsGateway(settings)
    assert gateway.anthropic_client().max_retries == 0
    assert gateway.openai_client().max_retries == 0


def graph_task(factory, app):
    login, _ = factory.admin.create(display_name="Мария")
    client, me = factory.sign_in(login, app=app)
    task_id = factory.queued_task(me["id"])
    return client, task_id


@pytest.mark.parametrize("moment", ["first", "correction", "fallback"])
def test_paid_stop_halts_graph_before_next_attempt(access, origin, tmp_path, monkeypatch, moment):
    monkeypatch.setattr(AccessWatch, "start", lambda self: None)
    app = access.graph_app(origin, tmp_path, access_check_seconds=0.1)
    gateway = app.state.gateway
    client, task_id = graph_task(access, app)
    if moment == "first":
        access.admin.set_paid(False)
    else:
        def stopping(call):
            access.admin.set_paid(False)
            if moment == "fallback":
                raise ProviderError("refused")
            return ProviderReply("не JSON", 10, 2, True)

        gateway.handlers["supervisor"] = stopping
    app.state.store.promote_queue()
    wait_status(app, task_id, TaskStatus.needs_attention)
    task = app.state.store.get_task(task_id)
    assert task.halt_reason == PAID_HALT
    expected = 0 if moment == "first" else 1
    assert len(gateway.role_calls("supervisor", task_id)) == expected
    assert task.usage.model_calls == expected
    access.admin.set_paid(True)
    gateway.handlers["supervisor"] = lambda call: {
        "summary": "s", "acceptance_criteria": ["c"], "plan": ["p"], "needs_research": False, "research_questions": [],
    }
    decide(client, app, task_id, "retry")
    spec_required(app, task_id)
    assert app.state.store.get_task(task_id).status == TaskStatus.awaiting_spec_approval


def test_unknown_outcome_in_graph_needs_attention_without_second_call(factory, origin, tmp_path):
    app = factory.graph_app(origin, tmp_path)
    gateway = app.state.gateway

    def lost_answer(call):
        raise OutcomeUnknown("anthropic outcome unknown: APITimeoutError")

    gateway.handlers["supervisor"] = lost_answer
    _, task_id = graph_task(factory, app)
    app.state.store.promote_queue()
    wait_status(app, task_id, TaskStatus.needs_attention)
    task = app.state.store.get_task(task_id)
    assert task.halt_reason == UNKNOWN_HALT
    assert len(gateway.role_calls("supervisor", task_id)) == 1
    assert task.usage.model_calls == 1
    assert [row["status"] for row in calls_of(app.state.store, task_id)] == ["unknown"]


def test_review_is_not_called_while_paid_operations_are_stopped(setup):
    worker = checked(setup)
    setup.factory.registry.set_paid(False)
    drive(worker, setup.task_id)
    task = setup.task()
    assert (task.status, task.halt_reason) == (TaskStatus.needs_attention, REVIEW_PAID)
    assert reviews(setup) == []
    assert [row for row in setup.ops() if row["kind"] == "pr_review"] == []
    with setup.store.db.connection() as conn:
        assert conn.fetchone("SELECT pr_review_calls FROM tasks WHERE id = :id", {"id": setup.task_id})["pr_review_calls"] == 0
    setup.factory.registry.set_paid(True)
    response = setup.client.post(
        f"/api/tasks/{setup.task_id}/decisions",
        json={"decision": "retry", "expected_version": task.version, "idempotency_key": "retry-after-paid"},
    )
    assert response.status_code == 200
    drive(worker, setup.task_id)
    assert len(reviews(setup)) == 1 and setup.task().merge_sha is not None


def test_lost_review_answer_is_not_repeated_until_retry(setup):
    def lost_answer(call):
        raise OutcomeUnknown("anthropic outcome unknown: APIConnectionError")

    setup.gateway.handlers["pr_reviewer"] = lost_answer
    worker = checked(setup)
    drive(worker, setup.task_id)
    task = setup.task()
    assert (task.status, task.halt_reason) == (TaskStatus.needs_attention, REVIEW_UNKNOWN)
    assert len(reviews(setup)) == 1
    assert [row["status"] for row in setup.ops() if row["kind"] == "pr_review"] == ["unknown"]
    assert setup.fake.merges() == 0
    drive(setup.worker(), setup.task_id)
    assert len(reviews(setup)) == 1
    setup.gateway.handlers["pr_reviewer"] = lambda call: pr_review_answer()
    response = setup.client.post(
        f"/api/tasks/{setup.task_id}/decisions",
        json={"decision": "retry", "expected_version": task.version, "idempotency_key": "retry-after-unknown"},
    )
    assert response.status_code == 200
    drive(setup.current, setup.task_id)
    assert len(reviews(setup)) == 2 and setup.task().merge_sha is not None


def test_author_without_access_gets_no_review_and_pr_is_closed(setup):
    worker = checked(setup)
    setup.factory.admin.set_state(login_of(setup.factory, setup.me["id"]), "revoke")
    drive(worker, setup.task_id)
    task = setup.task()
    assert task.status == TaskStatus.cancelled
    assert task.halt_reason == "Задача отменена до начала слияния: доступ автора задачи отозван."
    assert reviews(setup) == [] and setup.fake.merges() == 0
    assert setup.fake.prs[1]["state"] == "closed"


def test_revert_review_checks_paid_stop_without_author(q):
    worker, release, _ = blocked(q)
    q.factory.admin.set_state(login_of(q.factory, q.me["id"]), "revoke")
    drive_revert(q, worker)
    current = q.release(release.id)
    assert current.revert.status == "active" and current.revert.pr_number == 1
    q.factory.registry.set_paid(False)
    q.fake.add_pr_runs(current.revert.head_sha, 1)
    drive_revert(q, worker)
    current = q.release(release.id)
    assert (current.revert.status, current.revert.reason) == ("needs_attention", REVIEW_PAID)
    assert q.gateway.role_calls("pr_reviewer", release.task_id) == []
    q.factory.registry.set_paid(True)


def test_unknown_call_is_not_repeated_after_restart(factory, origin, tmp_path):
    app = factory.graph_app(origin, tmp_path)
    client, task_id = graph_task(factory, app)
    app.state.store.promote_queue()
    spec_required(app, task_id)
    entered = []

    def hanging(call):
        entered.append(call)
        raise Crash()

    app.state.gateway.handlers["developer"] = hanging
    decide(client, app, task_id, "approve_spec", app.state.store.get_task(task_id).version)
    wait_for(lambda: entered, 30, "developer call")
    wait_for(lambda: not app.state.runner.active(task_id), 30, "stopped run")
    factory.stop_app(app)
    second = factory.graph_app(origin, tmp_path)
    wait_status(second, task_id, TaskStatus.needs_attention)
    task = second.state.store.get_task(task_id)
    assert "работа прервалась до ответа" in task.halt_reason and "developer" in task.halt_reason
    assert second.state.gateway.role_calls("developer") == []
    assert [row["status"] for row in calls_of(second.state.store, task_id)] == ["succeeded", "unknown"]


UNEXPECTED = {
    "200_not_json": lambda: httpx2.Response(200, content=b"<html>proxy error</html>"),
    "200_wrong_shape": lambda: httpx2.Response(200, json={"unexpected": True}),
}
BROKEN = [(provider, case) for provider in ("anthropic", "openai") for case in UNEXPECTED]
MODERATION = {
    "id": "modr-test", "model": "omni-moderation-latest",
    "results": [{"flagged": False, "categories": {}, "category_scores": {}}],
}


class Providers:
    def __init__(self, broken: str, case: str) -> None:
        self.broken = broken
        self.case = case
        self.seen = {"anthropic": 0, "openai": 0, "moderation": 0}
        self.anthropic = anthropic.Anthropic(
            api_key="test-key", base_url="http://anthropic.test", max_retries=0,
            http_client=httpx2.Client(transport=httpx2.MockTransport(partial(self.answer, "anthropic"))),
        )
        self.openai = openai.OpenAI(
            api_key="test-key", base_url="http://openai.test/v1", max_retries=0,
            http_client=httpx2.Client(transport=httpx2.MockTransport(partial(self.answer, "openai"))),
        )

    def answer(self, provider, request):
        if request.url.path.endswith("/moderations"):
            provider = "moderation"
        self.seen[provider] += 1
        if provider == self.broken:
            return UNEXPECTED[self.case]()
        if provider == "moderation":
            return httpx2.Response(200, json=MODERATION)
        return httpx2.Response(400, json={"type": "error", "error": {"type": "invalid_request_error", "message": "x"}})

    def gateway(self, settings):
        return ModelsGateway(settings, anthropic_client=self.anthropic, openai_client=self.openai)

    def expected(self):
        return {"anthropic": 0, "openai": 0, "moderation": 0} | {self.broken: 1}


def route_to(gateway, provider):
    if provider == "openai":
        for route in gateway.models["roles"].values():
            primary = f"{route['provider']}/{route['model']}"
            route["provider"], route["model"] = route["fallback"].split("/", 1)
            route["fallback"] = primary
    assert gateway.targets(AgentRole.developer)[0].provider == provider
    return gateway


@pytest.mark.parametrize(("provider", "case"), BROKEN)
def test_unexpected_answer_is_unknown_without_repeat_or_fallback(factory, provider, case):
    providers = Providers(provider, case)
    gateway = route_to(providers.gateway(factory.settings), provider)
    _, me = factory.login()
    task_id = factory.queued_task(me["id"])
    with pytest.raises(OutcomeUnknown):
        gateway.structured(factory.store, task_id, AgentRole.developer, "implement", "S", "U", Turn)
    assert providers.seen == providers.expected()
    task = factory.store.get_task(task_id)
    assert (task.usage.model_calls, task.usage.input_tokens, task.usage.cost_usd) == (1, 0, 0)
    assert [row["status"] for row in calls_of(factory.store, task_id)] == ["unknown"]


@pytest.mark.parametrize(("provider", "case"), BROKEN)
def test_unexpected_answer_in_graph_needs_attention_without_second_call(factory, origin, tmp_path, provider, case):
    providers = Providers(provider, case)
    app = factory.graph_app(origin, tmp_path)
    gateway = route_to(app.state.gateway, provider)
    gateway.handlers["supervisor"] = providers.gateway(factory.settings).call_provider
    _, task_id = graph_task(factory, app)
    app.state.store.promote_queue()
    wait_status(app, task_id, TaskStatus.needs_attention)
    task = app.state.store.get_task(task_id)
    assert task.halt_reason == UNKNOWN_HALT
    assert providers.seen == providers.expected()
    assert len(gateway.role_calls("supervisor", task_id)) == 1
    assert task.usage.model_calls == 1
    assert [row["status"] for row in calls_of(app.state.store, task_id)] == ["unknown"]
    factory.stop_app(app)
    second = factory.graph_app(origin, tmp_path)
    route_to(second.state.gateway, provider).handlers["supervisor"] = providers.gateway(factory.settings).call_provider
    second.state.store.promote_queue()
    task = second.state.store.get_task(task_id)
    assert (task.status, task.halt_reason) == (TaskStatus.needs_attention, UNKNOWN_HALT)
    assert second.state.gateway.role_calls("supervisor") == []
    assert providers.seen == providers.expected()


@pytest.mark.parametrize(("provider", "case"), BROKEN)
def test_unexpected_review_answer_is_not_repeated_until_retry(setup, provider, case):
    providers = Providers(provider, case)
    route_to(setup.gateway, provider).handlers["pr_reviewer"] = providers.gateway(setup.settings).call_provider
    worker = checked(setup)
    drive(worker, setup.task_id)
    task = setup.task()
    assert (task.status, task.halt_reason) == (TaskStatus.needs_attention, REVIEW_UNKNOWN)
    assert providers.seen == providers.expected()
    assert len(reviews(setup)) == 1
    assert [row["status"] for row in setup.ops() if row["kind"] == "pr_review"] == ["unknown"]
    assert [row["status"] for row in calls_of(setup.store, setup.task_id) if row["role"] == "pr_reviewer"] == ["unknown"]
    assert setup.fake.merges() == 0
    drive(setup.worker(), setup.task_id)
    assert len(reviews(setup)) == 1
    assert providers.seen == providers.expected()


@pytest.mark.parametrize(("provider", "case"), [("moderation", case) for case in UNEXPECTED] + BROKEN)
def test_unexpected_intake_answer_rejects_without_fallback(factory, provider, case):
    providers = Providers(provider, case)
    gateway = route_to(providers.gateway(factory.settings), "anthropic" if provider == "moderation" else provider)
    client, _ = factory.login(app=factory.new_app(gateway=gateway))
    task = factory.post_task(client).json()
    assert (task["status"], task["rejection_reason"]) == ("rejected", UNAVAILABLE)
    assert task["usage"]["model_calls"] == (1 if provider == "moderation" else 2)
    assert (task["usage"]["input_tokens"], task["usage"]["output_tokens"]) == (0, 0)
    assert providers.seen == {"anthropic": 0, "openai": 0, "moderation": 1} | {provider: 1}
