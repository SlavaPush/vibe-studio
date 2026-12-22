import re
import threading
from datetime import datetime, timedelta
from unittest import mock

import pytest
from fastapi.testclient import TestClient

from app import passwords, sessions as sessions_module
from app.db import Database, to_text, utcnow
from app.schemas import FactorySessionRequest
from app.sessions import token_hash
from conftest import OTHER_HASH, OTHER_PASSWORD, PASSWORD_EXAMPLES, TEST_PASSWORD, check_error_body, new_login

COOKIE = "__Host-factory_session"
PAST = "2020-01-01T00:00:00.000000Z"
PROTECTED = [
    ("get", "/api/me"),
    ("get", "/api/tasks"),
    ("post", "/api/tasks"),
    ("get", "/api/tasks/tsk_x"),
    ("get", "/api/tasks/tsk_x/events"),
    ("get", "/api/events"),
    ("get", "/api/tasks/tsk_x/checks"),
    ("get", "/api/tasks/tsk_x/artifacts/build.log"),
    ("post", "/api/tasks/tsk_x/decisions"),
    ("get", "/api/releases"),
    ("post", "/api/releases/rel_x/decisions"),
    ("get", "/api/release-queue"),
    ("get", "/api/slots"),
]
BODIES = {
    "/api/tasks": {"text": "Добавить кнопку копирования ответа в чате vibe-chat."},
    "/api/tasks/tsk_x/decisions": {"decision": "cancel", "expected_version": 1, "idempotency_key": "key-0001"},
    "/api/releases/rel_x/decisions": {"decision": "rollback", "expected_version": 1, "idempotency_key": "key-0002"},
}


def login_with(client, login, password=TEST_PASSWORD, **kwargs):
    return client.post("/api/factory-session", json={"login": login, "password": password}, **kwargs)


def with_token(token):
    return {"Cookie": f"{COOKIE}={token}"}


def call(client, method, path, task_id="tsk_x", **kwargs):
    if method == "post":
        kwargs["json"] = BODIES[path]
    return getattr(client, method)(path.replace("tsk_x", task_id), **kwargs)


def session_hashes(factory):
    with factory.store.db.connection() as conn:
        return {row["token_hash"] for row in conn.fetchall("SELECT token_hash FROM sessions")}


def expire_cache(factory, app=None, seconds=5.0):
    store = (app or factory.app).state.sessions
    now = store.clock()
    store.clock = lambda: now + seconds


def journal(factory, account_id=None):
    return [(event["event"], event["reason"]) for event in factory.admin.events(account_id) if event["app"] == "factory"]


def assert_cookie_removed(response):
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f'{COOKIE}="";')
    for attribute in ("Max-Age=0", "Path=/", "HttpOnly", "Secure"):
        assert attribute in cookie
    assert "samesite=lax" in cookie.lower()


def test_login_sets_cookie_and_stores_only_hash(factory):
    login, account_id = factory.admin.create(display_name="Мария")
    client = factory.client()
    response = login_with(client, login)
    assert response.status_code == 200
    body = response.json()
    assert body["role"] == "admin"
    assert body["display_name"] == "Мария"
    assert re.fullmatch(r"prt_[0-9a-f]{12}", body["id"])
    assert login not in response.text and account_id not in response.text
    lifetime = datetime.fromisoformat(body["expires_at"]) - utcnow()
    assert timedelta(hours=167) < lifetime <= timedelta(hours=168)
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{COOKIE}=")
    assert all(attribute in cookie for attribute in ("HttpOnly", "Secure", "Path=/"))
    assert "samesite=lax" in cookie.lower() and "domain" not in cookie.lower()
    token = client.cookies[COOKIE]
    with factory.store.db.connection() as conn:
        rows = conn.fetchall("SELECT token_hash, account_id, access_version FROM sessions")
        profile = conn.fetchone("SELECT role, account_id FROM participants WHERE id = :id", {"id": body["id"]})
    assert rows == [{"token_hash": token_hash(token), "account_id": account_id, "access_version": 1}]
    assert profile == {"role": "admin", "account_id": account_id}
    assert client.get("/api/me").json() == body
    assert journal(factory, account_id) == [("login", None)]


def test_local_http_cookie_has_no_secure_prefix(factory):
    app = factory.new_app(allowed_origins=("http://testserver",))
    client = TestClient(app, base_url="http://testserver", headers={"Origin": "http://testserver"})
    client.event_hooks["response"] = [check_error_body]
    response = login_with(client, factory.account())
    assert response.status_code == 200
    cookie = response.headers["set-cookie"]
    assert cookie.startswith("factory_session=") and "Secure" not in cookie and "HttpOnly" in cookie
    assert client.get("/api/me").status_code == 200
    removed = client.delete("/api/factory-session").headers["set-cookie"]
    assert removed.startswith('factory_session="";') and "Secure" not in removed


@pytest.mark.parametrize(
    "body",
    [
        {"login": "maria"},
        {"password": TEST_PASSWORD},
        {"login": "", "password": TEST_PASSWORD},
        {"login": "m" * 65, "password": TEST_PASSWORD},
        {"login": "maria", "password": ""},
        {"login": "maria", "password": "p" * 129},
        {"login": 12345, "password": TEST_PASSWORD},
        {"login": "maria", "password": TEST_PASSWORD, "display_name": "Другое имя"},
        {"access_code": "abcd-efgh-jkmn"},
    ],
)
def test_login_body_is_checked_before_registry(factory, body):
    client = factory.client()
    for _ in range(6):
        response = client.post("/api/factory-session", json=body)
        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"
        assert "set-cookie" not in response.headers
    assert factory.registry.calls == []
    assert login_with(client, factory.account()).status_code == 200


@pytest.mark.parametrize("field", ["login", "password"])
def test_unencodable_text_is_validation_error(factory, field, caplog):
    values = {"login": '"maria"', "password": f'"{TEST_PASSWORD}"'} | {field: '"x\\ud800y"'}
    content = '{"login": %s, "password": %s}' % (values["login"], values["password"])
    response = factory.client().post(
        "/api/factory-session", content=content, headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 422
    assert response.json()["code"] == "validation_error"
    assert factory.registry.calls == []
    assert "\ud800" not in caplog.text and "ud800" not in caplog.text


def test_password_is_hidden_in_request_repr():
    request = FactorySessionRequest(login="maria", password=TEST_PASSWORD)
    assert TEST_PASSWORD not in repr(request) and TEST_PASSWORD not in str(request)


def test_refusals_look_identical(factory):
    known, _ = factory.admin.create(display_name="Мария")
    suspended, suspended_id = factory.admin.create()
    revoked, revoked_id = factory.admin.create()
    factory.admin.set_state(suspended, "suspend")
    factory.admin.set_state(revoked, "revoke")
    attempts = [
        (new_login(), TEST_PASSWORD),
        ("Ivan+1", TEST_PASSWORD),
        (f"  {known.upper()} ", TEST_PASSWORD + "x"),
        (suspended, TEST_PASSWORD),
        (revoked, TEST_PASSWORD),
        (factory.admin.create_test_record(), TEST_PASSWORD),
    ]
    responses = []
    with mock.patch.object(passwords, "_derive", wraps=passwords._derive) as derive:
        for login, password in attempts:
            before = len(factory.registry.calls)
            response = login_with(factory.client(), login, password)
            assert factory.registry.calls[before:] == ["lookup", "finish"]
            responses.append(response)
    assert derive.call_count == len(attempts)
    for response in responses:
        assert response.status_code == 401
        body = response.json()
        assert (body["code"], body["message"], body["retryable"]) == (
            "invalid_credentials", "Неверный логин или пароль.", False,
        )
        assert "set-cookie" not in response.headers
        assert dict(response.headers) == dict(responses[0].headers)
    reasons = [reason for event, reason in journal(factory) if event == "login_denied"]
    assert reasons == ["unknown_login", "unknown_login", "wrong_password", "suspended", "revoked", "unknown_login"]
    assert session_hashes(factory) == set()
    assert factory.admin.events(suspended_id)[-1]["reason"] == "suspended"
    assert factory.admin.events(revoked_id)[-1]["reason"] == "revoked"


def test_login_uses_normalized_login(factory):
    login, _ = factory.admin.create(display_name="Мария")
    response = login_with(factory.client(), f"\t{login.upper()}  ")
    assert response.status_code == 200
    assert response.json()["display_name"] == "Мария"


def test_wrong_passwords_hit_limit_of_login_and_source(factory):
    login = factory.account()
    client = factory.client()
    for _ in range(5):
        assert login_with(client, login, "wrong-password").status_code == 401
    calls = len(factory.registry.calls)
    response = login_with(client, login)
    assert response.status_code == 429
    assert response.json()["code"] == "rate_limited"
    assert response.json()["message"] == "Слишком много попыток входа. Повторите позже."
    assert response.json()["retryable"] is True
    assert 1 <= int(response.headers["Retry-After"]) <= 900
    assert len(factory.registry.calls) == calls
    assert login_with(client, factory.account()).status_code == 200
    store = factory.app.state.sessions
    now = store.limiter.clock()
    store.limiter.clock = lambda: now + 900
    assert login_with(client, login).status_code == 200


def test_successful_logins_do_not_spend_limit(factory):
    login = factory.account()
    client = factory.client()
    for _ in range(4):
        assert login_with(client, login, "wrong-password").status_code == 401
    assert login_with(client, login).status_code == 200
    for _ in range(4):
        assert login_with(client, login, "wrong-password").status_code == 401
    assert login_with(client, login).status_code == 200
    for _ in range(31):
        assert login_with(factory.client(), factory.account()).status_code == 200


@pytest.mark.pg
def test_parallel_wrong_passwords_respect_limit(factory):
    login = factory.account()
    client = factory.client()
    for _ in range(4):
        login_with(client, login, "wrong-password")
    barrier = threading.Barrier(6)
    statuses = []

    def attempt():
        barrier.wait()
        response = login_with(client, login, "wrong-password")
        statuses.append((response.status_code, response.json()["code"]))

    threads = [threading.Thread(target=attempt) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(statuses) == [(401, "invalid_credentials")] + [(429, "rate_limited")] * 5


def test_source_limit_covers_all_logins(factory):
    client = factory.client()
    for _ in range(30):
        assert login_with(client, new_login(), "wrong-password").status_code == 401
    response = login_with(client, factory.account())
    assert response.status_code == 429
    assert 1 <= int(response.headers["Retry-After"]) <= 900


def test_trusted_proxy_hop_separates_sources(factory):
    app = factory.new_app(trust_proxy_headers=True, proxy_hops=1)
    login = factory.account()
    client = factory.client(app)
    for _ in range(5):
        response = login_with(client, login, "wrong-password", headers={"X-Forwarded-For": "1.1.1.1"})
        assert response.status_code == 401
    spoofed = login_with(client, login, headers={"X-Forwarded-For": "2.2.2.2, 1.1.1.1"})
    assert spoofed.status_code == 429
    assert login_with(client, login, headers={"X-Forwarded-For": "1.1.1.1, 2.2.2.2"}).status_code == 200
    plain = factory.client()
    for _ in range(5):
        login_with(plain, login, "wrong-password", headers={"X-Forwarded-For": "3.3.3.3"})
    assert login_with(plain, login, headers={"X-Forwarded-For": "4.4.4.4"}).status_code == 429


def test_proxy_settings_are_validated(monkeypatch):
    from app.config import Settings

    monkeypatch.setenv("PROXY_HOPS", "0")
    with pytest.raises(ValueError):
        Settings.from_env()
    monkeypatch.setenv("PROXY_HOPS", "1")
    monkeypatch.setenv("CLIENT_IP_SOURCE", "forwarded")
    with pytest.raises(ValueError):
        Settings.from_env()
    monkeypatch.setenv("CLIENT_IP_SOURCE", "X-Real-IP")
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    settings = Settings.from_env()
    assert (settings.trust_proxy_headers, settings.proxy_hops, settings.client_ip_source) == (True, 1, "x-real-ip")
    for name in ("TRUST_PROXY_HEADERS", "PROXY_HOPS", "CLIENT_IP_SOURCE"):
        monkeypatch.setenv(name, "")
    settings = Settings.from_env()
    assert (settings.trust_proxy_headers, settings.proxy_hops, settings.client_ip_source) == (False, 1, "xff_from_end")


def test_second_device_gets_same_profile_and_logout_closes_one_session(factory):
    login, account_id = factory.admin.create(display_name="Мария")
    first, me = factory.sign_in(login)
    second, again = factory.sign_in(login)
    assert again["id"] == me["id"]
    token = first.cookies[COOKIE]
    assert len(session_hashes(factory)) == 2
    task_id = factory.queued_task(me["id"])

    response = first.delete("/api/factory-session")
    assert response.status_code == 204
    assert response.content == b""
    assert_cookie_removed(response)
    assert token_hash(token) not in session_hashes(factory)
    stale = factory.client()
    for method, path in PROTECTED:
        response = call(stale, method, path, task_id, headers=with_token(token))
        assert (path, response.status_code, response.json()["code"]) == (path, 401, "unauthorized")
    assert second.get("/api/me").json()["id"] == me["id"]
    assert [task["owner_name"] for task in second.get("/api/tasks").json()] == ["Мария"]
    assert journal(factory, account_id) == [("login", None), ("login", None), ("logout", None)]


@pytest.mark.pg
def test_parallel_first_logins_give_one_profile(factory):
    login, account_id = factory.admin.create(display_name="Мария")
    barrier = threading.Barrier(4)
    results = []

    def attempt():
        client = factory.client()
        barrier.wait()
        response = login_with(client, login)
        results.append((response.status_code, response.json()["id"]))

    threads = [threading.Thread(target=attempt) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert [status for status, _ in results] == [200] * 4
    assert len({participant for _, participant in results}) == 1
    with factory.store.db.connection() as conn:
        profiles = conn.fetchall("SELECT id FROM participants WHERE account_id = :account", {"account": account_id})
        count = conn.fetchone("SELECT count(*) AS n FROM sessions WHERE account_id = :account", {"account": account_id})
    assert profiles == [{"id": results[0][1]}]
    assert count["n"] == 4


def test_login_with_cookie_replaces_current_session(factory):
    client, me = factory.login("Мария")
    old_token = client.cookies[COOKIE]
    other = factory.account("Ира")
    response = login_with(client, other)
    assert response.status_code == 200
    assert response.json()["id"] != me["id"]
    assert response.json()["display_name"] == "Ира"
    assert client.cookies[COOKIE] != old_token
    assert token_hash(old_token) not in session_hashes(factory)
    assert factory.client().get("/api/me", headers=with_token(old_token)).status_code == 401


def test_failed_login_keeps_current_session(factory):
    client, me = factory.login("Мария")
    token = client.cookies[COOKIE]
    assert login_with(client, new_login()).status_code == 401
    assert token_hash(token) in session_hashes(factory)
    assert client.get("/api/me").json()["id"] == me["id"]


def test_login_copies_display_name_into_profile(factory):
    login, account_id = factory.admin.create(display_name="Мария")
    client, me = factory.sign_in(login)
    task = factory.post_task(client).json()
    factory.registry.accounts[account_id]["display_name"] = "Мария Петрова"
    client, again = factory.sign_in(login)
    assert (again["id"], again["display_name"]) == (me["id"], "Мария Петрова")
    assert client.get(f"/api/tasks/{task['id']}").json()["owner_name"] == "Мария Петрова"


def test_same_name_gives_independent_profiles(factory):
    first, me = factory.login("Мария")
    second, other = factory.login("Мария")
    assert me["id"] != other["id"]
    task = factory.post_task(first).json()
    response = second.post(
        f"/api/tasks/{task['id']}/decisions",
        json={"decision": "cancel", "expected_version": task["version"], "idempotency_key": "foreign-cancel"},
    )
    assert response.status_code == 403
    assert response.json()["code"] == "forbidden_not_owner"


def test_logout_is_idempotent(factory):
    client, _ = factory.login()
    token = client.cookies[COOKIE]
    assert client.delete("/api/factory-session").status_code == 204
    anonymous = factory.client()
    for headers in ({}, with_token(token), with_token("unknown-token")):
        response = anonymous.delete("/api/factory-session", headers=headers)
        assert response.status_code == 204
        assert_cookie_removed(response)
    assert [event for event, _ in journal(factory)].count("logout") == 1


def test_logout_with_expired_session(factory):
    client, _ = factory.login()
    token = client.cookies[COOKIE]
    with factory.store.db.transaction() as conn:
        conn.execute("UPDATE sessions SET expires_at = :past", {"past": PAST})
    assert client.get("/api/me").status_code == 401
    response = client.delete("/api/factory-session")
    assert response.status_code == 204
    assert_cookie_removed(response)
    assert token_hash(token) not in session_hashes(factory)


@pytest.mark.parametrize("origin", ["https://evil.example", "https://sub.testserver", "null"])
def test_logout_checks_origin(factory, origin):
    client, me = factory.login()
    response = client.delete("/api/factory-session", headers={"Origin": origin})
    assert response.status_code == 403
    assert response.json()["code"] == "forbidden_origin"
    assert "set-cookie" not in response.headers
    assert client.get("/api/me").json()["id"] == me["id"]


def test_logout_without_registry_still_removes_session(factory):
    client, me = factory.login()
    token = client.cookies[COOKIE]
    factory.registry.down = True
    response = client.delete("/api/factory-session")
    assert response.status_code == 204
    assert_cookie_removed(response)
    assert token_hash(token) not in session_hashes(factory)
    factory.registry.down = False
    assert [event for event, _ in journal(factory)].count("logout") == 0


def broken_database(tmp_path):
    return Database(f"sqlite:///{tmp_path / 'missing' / 'factory.sqlite'}")


def test_session_storage_failure_is_temporary(factory, tmp_path):
    client, me = factory.login()
    token = client.cookies[COOKIE]
    store = factory.app.state.sessions
    working, store.db = store.db, broken_database(tmp_path)
    try:
        for response in (client.get("/api/me"), client.delete("/api/factory-session"), login_with(client, factory.account())):
            assert response.status_code == 503
            assert response.json()["code"] == "access_unavailable"
            assert response.json()["retryable"] is True
            assert "set-cookie" not in response.headers
    finally:
        store.db = working
    assert token_hash(token) in session_hashes(factory)
    assert client.get("/api/me").json()["id"] == me["id"]
    assert client.delete("/api/factory-session").status_code == 204


def test_registry_outage_does_not_open_or_close_access(factory):
    client, me = factory.login("Мария")
    token = client.cookies[COOKIE]
    login = factory.account("Ира")
    factory.registry.down = True
    anonymous = factory.client()
    for _ in range(7):
        response = login_with(anonymous, login)
        assert response.status_code == 503
        assert response.json()["code"] == "access_unavailable"
        assert response.json()["message"] == "Проверка доступа временно недоступна. Повторите позже."
        assert "set-cookie" not in response.headers
    assert client.get("/api/me").json()["id"] == me["id"]
    expire_cache(factory)
    for method, path in PROTECTED:
        response = call(client, method, path)
        assert (path, response.status_code, response.json()["code"]) == (path, 503, "access_unavailable")
    assert factory.store.list_tasks() == []
    assert factory.openai.moderation_calls == []
    assert token_hash(token) in session_hashes(factory)
    factory.registry.down = False
    assert client.get("/api/me").json()["id"] == me["id"]
    assert login_with(anonymous, login).status_code == 200


def test_unconfigured_registry_fails_closed(factory):
    from app.registry import Registry

    client, _ = factory.login()
    app = factory.new_app()
    app.state.sessions.registry = Registry("")
    stale = factory.client(app, cookies={COOKIE: client.cookies[COOKIE]})
    assert login_with(factory.client(app), factory.account()).json()["code"] == "access_unavailable"
    assert stale.get("/api/me").json()["code"] == "access_unavailable"
    assert stale.get("/api/health").status_code == 200


def test_cached_status_lasts_less_than_five_seconds(factory):
    login, account_id = factory.admin.create()
    client, me = factory.sign_in(login)
    factory.admin.set_state(login, "suspend")
    expire_cache(factory, seconds=4.0)
    assert client.get("/api/me").json()["id"] == me["id"]
    expire_cache(factory, seconds=5.0)
    for method, path in PROTECTED:
        response = call(client, method, path)
        assert (path, response.status_code, response.json()["code"]) == (path, 401, "unauthorized")
    assert login_with(factory.client(), login).status_code == 401
    factory.admin.set_state(login, "resume")
    assert client.get("/api/me").status_code == 401
    fresh, again = factory.sign_in(login)
    assert again["id"] == me["id"]
    assert fresh.get("/api/me").status_code == 200
    assert [reason for event, reason in journal(factory, account_id) if event == "login_denied"] == ["suspended"]


def test_reset_closes_sessions_and_old_password(factory):
    login, _ = factory.admin.create()
    client, me = factory.sign_in(login)
    task_id = factory.queued_task(me["id"])
    factory.admin.reset(login, OTHER_HASH)
    expire_cache(factory)
    assert client.get("/api/me").status_code == 401
    assert login_with(factory.client(), login).status_code == 401
    fresh, again = factory.sign_in(login, OTHER_PASSWORD)
    assert again["id"] == me["id"]
    assert fresh.get(f"/api/tasks/{task_id}").json()["status"] == "queued"


def test_revoke_closes_access_for_good(factory):
    login, account_id = factory.admin.create()
    client, _ = factory.sign_in(login)
    factory.admin.set_state(login, "revoke")
    expire_cache(factory)
    assert client.get("/api/tasks").status_code == 401
    assert login_with(factory.client(), login).json()["code"] == "invalid_credentials"
    assert journal(factory, account_id)[-1] == ("login_denied", "revoked")


def test_fast_suspend_and_resume_need_new_login_and_new_snapshot(factory):
    login, _ = factory.admin.create()
    client, me = factory.sign_in(login)
    first = factory.post_task(client).json()
    factory.admin.set_state(login, "suspend")
    factory.admin.set_state(login, "resume")
    expire_cache(factory)
    assert client.get("/api/me").status_code == 401
    fresh, again = factory.sign_in(login)
    second = factory.post_task(fresh).json()
    with factory.store.db.connection() as conn:
        rows = conn.fetchall("SELECT id, suspension_seq FROM tasks ORDER BY created_at")
    assert rows == [{"id": first["id"], "suspension_seq": 0}, {"id": second["id"], "suspension_seq": 1}]
    assert "suspension_seq" not in second


def test_change_during_login_is_refused(factory):
    login, account_id = factory.admin.create()
    factory.registry.before_finish = lambda: factory.admin.reset(login, OTHER_HASH)
    response = login_with(factory.client(), login)
    factory.registry.before_finish = None
    assert response.status_code == 401
    assert response.json()["code"] == "invalid_credentials"
    assert journal(factory, account_id) == [("login_denied", "changed")]


def test_password_slots_are_limited(factory, monkeypatch):
    monkeypatch.setattr(sessions_module, "PASSWORD_WAIT", 0.2)
    store = factory.app.state.sessions
    login = factory.account()
    for _ in range(2):
        assert store.password_slots.acquire(timeout=1)
    try:
        response = login_with(factory.client(), login)
        assert response.status_code == 503
        assert response.json()["code"] == "access_unavailable"
    finally:
        store.password_slots.release()
        store.password_slots.release()
    assert login_with(factory.client(), login).status_code == 200


def add_code_participant(factory, participant_id, name):
    with factory.store.db.transaction() as conn:
        conn.execute(
            "INSERT INTO participants (id, display_name, role, created_at) VALUES (:id, :name, 'admin', :now)",
            {"id": participant_id, "name": name, "now": to_text(utcnow())},
        )
        conn.execute(
            "INSERT INTO sessions (token_hash, participant_id, created_at, expires_at) "
            "VALUES (:hash, :participant, :now, :expires)",
            {
                "hash": token_hash(f"code-session-{participant_id}"),
                "participant": participant_id,
                "now": to_text(utcnow()),
                "expires": to_text(utcnow() + timedelta(hours=1)),
            },
        )


def test_code_sessions_stop_working_and_old_history_stays(factory):
    add_code_participant(factory, "prt_old", "Мария")
    task_id = factory.queued_task("prt_old")
    factory.store.promote_queue()
    stale = factory.client().get("/api/me", headers=with_token("code-session-prt_old"))
    assert (stale.status_code, stale.json()["code"]) == (401, "unauthorized")
    client, me = factory.login("Мария")
    assert me["id"] != "prt_old"
    task = client.get(f"/api/tasks/{task_id}").json()
    assert (task["owner_id"], task["owner_name"]) == ("prt_old", "Мария")
    body = {"decision": "cancel", "expected_version": task["version"], "idempotency_key": "move-key-1"}
    assert client.post(f"/api/tasks/{task_id}/decisions", json=body).status_code == 403


@pytest.mark.parametrize(("method", "path"), PROTECTED)
def test_protected_routes_require_session(factory, method, path):
    response = call(factory.client(), method, path)
    assert response.status_code == 401
    assert response.json()["code"] == "unauthorized"
    assert response.json()["message"] == "Сеанс не найден или истёк. Войдите по логину и паролю."


def test_health_and_login_do_not_require_session(factory):
    client = factory.client()
    assert client.get("/api/health").status_code == 200
    assert login_with(client, factory.account()).status_code == 200


def test_expired_session_is_rejected(factory):
    client, _ = factory.login()
    with factory.store.db.transaction() as conn:
        conn.execute("UPDATE sessions SET expires_at = :past", {"past": PAST})
    assert client.get("/api/me").status_code == 401


def test_password_check_matches_shared_examples():
    assert passwords.SCRYPT == PASSWORD_EXAMPLES["scrypt"]
    assert passwords.HASH_PATTERN == PASSWORD_EXAMPLES["hash_pattern"]
    assert passwords.LOGIN_PATTERN == PASSWORD_EXAMPLES["login_pattern"]
    for example in PASSWORD_EXAMPLES["verify"]:
        assert passwords.verify_password(example["password"], example["hash"]) == example["valid"], example["name"]
    with mock.patch.object(passwords.hashlib, "scrypt") as scrypt:
        for example in PASSWORD_EXAMPLES["rejected_hashes"]:
            assert not passwords.verify_password(TEST_PASSWORD, example["hash"]), example["name"]
        scrypt.assert_not_called()
    for example in PASSWORD_EXAMPLES["logins"]:
        assert passwords.normalize_login(example["input"]) == example["lookup"], example["name"]
    stored = passwords.hash_password(TEST_PASSWORD)
    assert re.fullmatch(PASSWORD_EXAMPLES["hash_pattern"], stored)
    assert passwords.verify_password(TEST_PASSWORD, stored)
    assert re.fullmatch(PASSWORD_EXAMPLES["hash_pattern"], sessions_module.DUMMY_HASH)
