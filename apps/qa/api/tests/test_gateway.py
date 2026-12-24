import asyncio
import hashlib
import json
import secrets
import socket
import threading
import time
from decimal import Decimal

import httpx
import psycopg
import pytest
import uvicorn
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb
from starlette.testclient import TestClient

from access.tests import test_registry as registry
from app import gateway, providers
from test_model_calls import TARGET, create

KEY = "sk-ant-gateway-secret"
OPENAI_KEY = "sk-openai-gateway-secret"
START = {"input_tokens": 100, "cache_read_input_tokens": 2000, "cache_creation_input_tokens": 400,
         "cache_creation": {"ephemeral_5m_input_tokens": 400, "ephemeral_1h_input_tokens": 0}, "output_tokens": 1}
REQUEST = {"model": "claude-opus-5-6", "max_tokens": 64000, "stream": True,
           "messages": [{"role": "user", "content": "Составь план"}]}


def sse(*events):
    return "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events).encode()


BEGIN = sse({"type": "message_start", "message": {"usage": START}})
END = sse({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 50}},
          {"type": "message_stop"})


def stream(*chunks):
    async def body():
        for chunk in chunks:
            if isinstance(chunk, bytes):
                yield chunk
            else:
                await chunk()
    return httpx.Response(200, headers={"content-type": "text/event-stream", "request-id": "req_1"}, content=body())


class Upstream:
    def __init__(self):
        self.requests = []
        self.answer = lambda request: stream(BEGIN[:40], BEGIN[40:], END)

    async def __call__(self, request):
        self.requests.append(request)
        return self.answer(request)


@pytest.fixture(scope="module")
def upstream():
    return Upstream()


@pytest.fixture(scope="module")
def service(postgres, upstream):
    with pytest.MonkeyPatch.context() as patch, socket.create_server(("127.0.0.1", 0)) as sock:
        patch.setenv("QA_ANTHROPIC_API_KEY", KEY)
        patch.setenv("QA_OPENAI_API_KEY", OPENAI_KEY)
        patch.setenv("DATABASE_URL", make_conninfo(
            postgres, user="qa_runner", password=registry.PASSWORDS["qa_runner"]))
        app = gateway.create_app(httpx.MockTransport(upstream))
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=2))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline
            time.sleep(0.02)
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        server.should_exit = True
        thread.join(timeout=10)
        assert not thread.is_alive()


@pytest.fixture
def run(db, user, upstream):
    upstream.requests.clear()
    upstream.answer = Upstream().answer
    task = create(db, user, mode="live")
    db.execute("""
        INSERT INTO qa.plans (task_id, version, status, target, test_sha, rules_sha, diff_known, criteria, checks, data)
        VALUES (%s, 1, 'approved', %s, %s, %s, false, '[{}]', '[{}]', '{}')
    """, (task, Jsonb(TARGET), "c" * 40, "c" * 40))
    token, ident = secrets.token_urlsafe(32), "agr_" + secrets.token_hex(12)
    db.execute("""
        INSERT INTO qa.agent_runs (id, task_id, plan_version, kind, provider, model, status, started_at, token_sha256)
        VALUES (%s, %s, 1, 'planner', 'anthropic', 'claude-sonnet-5-6', 'running', now(), %s)
    """, (ident, task, hashlib.sha256(token.encode()).hexdigest()))
    return {"id": ident, "task": task, "token": token}


def post(service, token, body=REQUEST, path="/v1/messages?beta=true", method="POST", **headers):
    content = body if isinstance(body, bytes) else json.dumps(body).encode()
    return httpx.request(method, service + path, content=content, timeout=10,
                         headers={"authorization": f"Bearer {token}", "anthropic-version": "2026-10-21"} | headers)


def records(db):
    return db.execute("""
        SELECT state, reason, input_tokens, cached_tokens, cache_write_tokens, output_tokens, cost_usd
        FROM qa.model_calls ORDER BY id
    """).fetchall()


def wait_records(db, count=1):
    deadline = time.monotonic() + 5
    while len(found := records(db)) < count:
        assert time.monotonic() < deadline
        time.sleep(0.05)
    return found


def test_stream_model_key_and_usage(db, user, service, upstream, run):
    response = post(service, run["token"], **{"anthropic-beta": "one,two", "x-api-key": "чужой".encode().hex(),
                                               "cookie": "a=b"})
    assert response.status_code == 200 and response.content == BEGIN + END
    assert response.headers["content-type"] == "text/event-stream" and response.headers["request-id"] == "req_1"
    sent, = upstream.requests
    assert str(sent.url) == providers.ENDPOINTS["anthropic"] + "?beta=true"
    assert sent.headers["x-api-key"] == KEY and sent.headers["anthropic-beta"] == "one,two"
    assert sent.headers["anthropic-version"] == "2026-10-21"
    assert not {"authorization", "cookie"} & set(sent.headers)
    assert json.loads(sent.content) == REQUEST | {"model": "claude-sonnet-5-6", "max_tokens": 16000}
    cost = (100 * Decimal("2") + 2000 * Decimal("0.1") + 400 * Decimal("2.5") + 50 * Decimal("10")) / 1000000
    assert records(db) == [("ok", None, 2500, 2000, 400, 50, cost)]
    assert db.execute("""
        SELECT agent_run_id, task_id, participant_id, purpose, model, request_id, finished_at >= created_at
        FROM qa.model_calls
    """).fetchone() == (run["id"], run["task"], user.me["id"], "planner", "claude-sonnet-5-6", "req_1", True)
    saved = str(db.execute("SELECT * FROM qa.model_calls").fetchall())
    assert KEY not in saved and run["token"] not in saved and "Составь" not in saved


def test_ninth_call_and_plain_answer(db, service, upstream, run):
    upstream.answer = lambda request: httpx.Response(200, json={
        "type": "message", "usage": {"input_tokens": 10, "output_tokens": 5}})
    for _ in range(9):
        assert post(service, run["token"], REQUEST | {"max_tokens": 100}).status_code == 200
    assert json.loads(upstream.requests[0].content)["max_tokens"] == 100
    assert records(db) == [("ok", None, 10, 0, 0, 5, Decimal("0.00007"))] * 9


@pytest.mark.parametrize("change", [
    "UPDATE qa.agent_runs SET status = 'finished', outcome = 'done', finished_at = now(), lease_until = NULL, token_sha256 = NULL",
    "UPDATE qa.agent_runs SET lease_until = clock_timestamp()",
    "UPDATE qa.agent_runs SET provider = 'openai'",
    "UPDATE access.settings SET paid_allowed = false",
    "INSERT INTO qa.cancellations (task_id, actor, reason) SELECT id, '{\"id\": \"prt_x\"}', 'user_cancelled' FROM qa.tasks",
])
def test_inactive_run_and_paid_stop(db, service, upstream, run, change):
    assert post(service, run["token"]).status_code == 200
    db.execute(change)
    response = post(service, run["token"])
    assert response.status_code == 403 and response.json()["error"]["type"] == "permission_error"
    assert len(upstream.requests) == 1 and len(records(db)) == 1


@pytest.mark.parametrize("method,path,token", [
    ("POST", "/v1/messages", "x" * 43), ("POST", "/v1/messages", "x"),("GET", "/v1/messages", None),
    ("POST", "/v1/messages/count_tokens", None), ("POST", "/v1/responses", None), ("GET", "/v1/models", None),
    ("HEAD", "/", None), ("POST", "/v1/messages/", None), ("POST", "/v1/files", None),
])
def test_other_paths_and_tokens(db, service, upstream, run, method, path, token):
    assert post(service, run["token"] if token is None else token, path=path, method=method).status_code == 403
    assert upstream.requests == [] and records(db) == []


def test_bad_bodies(db, service, upstream, run, monkeypatch):
    for body in (b"{", b"[]"):
        assert post(service, run["token"], body).status_code == 400
    monkeypatch.setattr(gateway, "BODY_LIMIT", 10)
    assert post(service, run["token"]).status_code == 413
    assert upstream.requests == [] and records(db) == []


@pytest.mark.parametrize("status,error,reason,tokens", [
    (529, {"type": "overloaded_error", "message": "Overloaded"}, "overloaded", 0),
    (429, {"type": "rate_limit_error", "message": "x"}, "rate_limited", 0),
    (400, {"type": "invalid_request_error", "message": "Your credit balance is too low to run"}, "provider_limit", 0),
    (401, {"type": "authentication_error", "message": "x"}, "authorization", 0),
    (500, {"type": "api_error", "message": "x"}, "provider_error", None),
])
def test_provider_refusals(db, service, upstream, run, status, error, reason, tokens):
    upstream.answer = lambda request: httpx.Response(status, headers={"retry-after": "3"}, json={
        "type": "error", "error": error})
    response = post(service, run["token"])
    assert response.status_code == status and response.json()["error"] == error
    assert response.headers["retry-after"] == "3"
    (state, saved, inputs, _, _, outputs, cost), = records(db)
    assert (state, saved, inputs, outputs, cost) == ("failed", reason, tokens, tokens, tokens)
    assert db.execute("SELECT detail FROM qa.model_calls").fetchone() == (f"HTTP {status}: {error['type']}",)


def test_error_and_break_inside_stream(db, service, upstream, run):
    async def broken():
        raise httpx.ReadError("обрыв")

    upstream.answer = lambda request: stream(BEGIN, sse({"type": "error", "error": {"type": "overloaded_error"}}))
    assert post(service, run["token"]).status_code == 200
    upstream.answer = lambda request: stream(BEGIN, broken)
    with pytest.raises(httpx.HTTPError):
        post(service, run["token"])
    upstream.answer = lambda request: stream(BEGIN)
    post(service, run["token"])
    assert wait_records(db, 3) == [
        ("failed", "overloaded", 2500, 2000, 400, None, None),
        ("failed", "connection_failed", 2500, 2000, 400, None, None),
        ("failed", "stream_interrupted", 2500, 2000, 400, None, None),
    ]


@pytest.mark.parametrize("error,tokens", [(httpx.ConnectError, 0), (httpx.ReadTimeout, None)])
def test_provider_does_not_answer(db, service, upstream, run, error, tokens):
    def fail(request):
        raise error("нет ответа")

    upstream.answer = fail
    response = post(service, run["token"])
    assert response.status_code == 502 and response.json()["error"]["type"] == "api_error"
    (state, reason, inputs, _, _, _, cost), = wait_records(db)
    assert (state, reason, inputs, cost) == ("failed", "connection_failed", tokens, tokens)


def test_client_disconnect_stops_provider_and_saves_usage(db, service, upstream, run):
    closed = threading.Event()

    async def wait():
        try:
            await asyncio.sleep(30)
        finally:
            closed.set()

    upstream.answer = lambda request: stream(BEGIN, wait, END)
    with httpx.stream("POST", service + "/v1/messages", json=REQUEST, timeout=10,
                      headers={"authorization": f"Bearer {run['token']}"}) as response:
        assert next(response.iter_bytes()) == BEGIN
    assert wait_records(db) == [("failed", "stream_interrupted", 2500, 2000, 400, None, None)]
    assert closed.wait(5)


def test_hour_cache_has_unknown_cost(db, service, upstream, run):
    usage = START | {"cache_creation": {"ephemeral_1h_input_tokens": 400}}
    upstream.answer = lambda request: stream(sse({"type": "message_start", "message": {"usage": usage}}), END)
    post(service, run["token"])
    assert records(db) == [("ok", None, None, None, None, 50, None)]


def test_agent_call_requires_run_and_purpose(db, user, run):
    query = """
        INSERT INTO qa.model_calls (task_id, task_version, participant_id, purpose, agent_run_id, provider, model,
                                    price_version, input_price, cached_price, output_price, state, finished_at, reason)
        VALUES (%s, 1, %s, %s, %s, 'anthropic', 'm', 'x', 1, 1, 1, %s, now(), 'x')
    """
    for purpose, ident, state in (("planner", None, "failed"), ("plan", run["id"], "failed"),
                                  ("planner", run["id"], "unknown")):
        with pytest.raises(psycopg.errors.CheckViolation):
            db.execute(query, (run["task"], user.me["id"], purpose, ident, state))


@pytest.fixture
def fallback(db, run):
    db.execute("UPDATE qa.agent_runs SET provider = 'openai', model = 'gpt-6.2-sol'")
    return run


def openai_stream(*events):
    return httpx.Response(200, headers={"content-type": "text/event-stream", "x-request-id": "req_2"}, content=sse(*events))


OPENAI_USAGE = {"input_tokens": 2500, "input_tokens_details": {"cached_tokens": 2000, "cache_write_tokens": 400},
                "output_tokens": 50}
OPENAI_REQUEST = {"instructions": "Инструкция", "input": [{"role": "user", "content": "Составь план"}], "stream": True,
                  "reasoning": {"effort": "medium"}, "tools": [{"type": "function", "name": "Read"}]}


def test_openai_model_key_and_usage(db, service, upstream, fallback):
    events = [{"type": "response.created"}, {"type": "response.completed", "response": {"usage": OPENAI_USAGE}}]
    upstream.answer = lambda request: openai_stream(*events)
    response = post(service, fallback["token"], path="/v1/responses",
                    body=OPENAI_REQUEST | {"model": "gpt-other", "store": True, "max_output_tokens": 64000, "background": True})
    assert response.status_code == 200 and response.content == sse(*events)
    sent, = upstream.requests
    assert str(sent.url) == providers.ENDPOINTS["openai"]
    assert sent.headers["authorization"] == f"Bearer {OPENAI_KEY}"
    assert not {"x-api-key", "anthropic-version"} & set(sent.headers)
    assert json.loads(sent.content) == OPENAI_REQUEST | {"model": "gpt-6.2-sol", "store": False, "max_output_tokens": 16000}
    cost = (100 * Decimal("2") + 2000 * Decimal("0.1") + 400 * Decimal("2.5") + 50 * Decimal("10")) / 1000000
    assert records(db) == [("ok", None, 2500, 2000, 400, 50, cost)]
    assert db.execute("SELECT provider, model, purpose, request_id FROM qa.model_calls").fetchone() == (
        "openai", "gpt-6.2-sol", "planner", "req_2")


def test_openai_token_and_tools_are_limited(db, service, upstream, fallback):
    assert post(service, fallback["token"]).status_code == 403
    for tools in ([{"type": "web_search"}], [{"type": "mcp", "server_url": "https://example.com"}], ["Read"], {}):
        assert post(service, fallback["token"], OPENAI_REQUEST | {"tools": tools}, "/v1/responses").status_code == 400
    assert upstream.requests == [] and records(db) == []


@pytest.mark.parametrize("answer,reason,detail,tokens", [
    (lambda: httpx.Response(429, json={"error": {"type": "insufficient_quota", "code": "insufficient_quota"}}),
     "provider_limit", "HTTP 429: insufficient_quota", 0),
    (lambda: httpx.Response(400, json={"error": {"type": "invalid_request_error", "code": None}}),
     "request_rejected", "HTTP 400: invalid_request_error", 0),
    (lambda: openai_stream({"type": "response.failed", "response": {"error": {"code": "server_error"}}}),
     "provider_error", "HTTP 200: server_error", None),
    (lambda: openai_stream({"type": "error", "code": "invalid_prompt"}), "request_rejected", "HTTP 200: invalid_prompt", None),
    (lambda: openai_stream({"type": "response.created"}), "stream_interrupted", None, None),
])
def test_openai_refusals(db, service, upstream, fallback, answer, reason, detail, tokens):
    upstream.answer = lambda request: answer()
    post(service, fallback["token"], OPENAI_REQUEST, "/v1/responses")
    (state, saved, inputs, _, _, _, cost), = records(db)
    assert (state, saved, inputs, cost) == ("failed", reason, tokens, tokens)
    assert db.execute("SELECT detail FROM qa.model_calls").fetchone() == (detail,)


@pytest.mark.parametrize("status,reason", [(529, "overloaded"), (401, "authorization"), (400, "request_rejected")])
def test_simulated_failure(db, postgres, upstream, run, monkeypatch, status, reason):
    monkeypatch.setenv("QA_ANTHROPIC_API_KEY", KEY)
    monkeypatch.setenv("QA_OPENAI_API_KEY", OPENAI_KEY)
    monkeypatch.setenv("QA_GATEWAY_ANTHROPIC_FAILURE", str(status))
    monkeypatch.setenv("DATABASE_URL", make_conninfo(
        postgres, user="qa_runner", password=registry.PASSWORDS["qa_runner"]))
    upstream.answer = lambda request: openai_stream({"type": "response.completed", "response": {"usage": OPENAI_USAGE}})
    headers = {"authorization": f"Bearer {run['token']}"}
    with TestClient(gateway.create_app(httpx.MockTransport(upstream))) as client:
        assert client.post("/v1/messages", json=REQUEST, headers=headers).status_code == status
        assert upstream.requests == [] and records(db) == [("failed", reason, 0, 0, 0, 0, 0)]
        db.execute("UPDATE qa.agent_runs SET provider = 'openai'")
        assert client.post("/v1/responses", json=OPENAI_REQUEST, headers=headers).status_code == 200
    assert len(upstream.requests) == 1


@pytest.mark.parametrize("missing", ["QA_ANTHROPIC_API_KEY", "QA_OPENAI_API_KEY"])
def test_key_is_required(monkeypatch, missing):
    monkeypatch.setenv("QA_ANTHROPIC_API_KEY", KEY)
    monkeypatch.setenv("QA_OPENAI_API_KEY", OPENAI_KEY)
    monkeypatch.delenv(missing)
    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/none")
    with pytest.raises(gateway.Error):
        gateway.create_app()
