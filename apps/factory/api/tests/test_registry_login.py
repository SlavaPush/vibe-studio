import socket
import threading
import time

import psycopg
import pytest

from app.errors import FactoryError
from app.registry import Registry
from app.sessions import token_hash
from conftest import OTHER_HASH, OTHER_PASSWORD, TEST_PASSWORD, Factory, PgAdmin, new_login

pytestmark = pytest.mark.pg

COOKIE = "__Host-vibe_session"


@pytest.fixture(params=["fake", "postgres"])
def access(request, database_url, tmp_path):
    if request.param == "fake":
        instance = Factory(database_url, tmp_path)
    else:
        stand = request.getfixturevalue("registry_stand")
        instance = Factory(database_url, tmp_path, registry=Registry(stand.url), admin=PgAdmin(stand.stand))
    yield instance
    instance.close()


def login_with(factory, login, password=TEST_PASSWORD):
    return factory.client().post("/api/factory-session", json={"login": login, "password": password})


def factory_events(factory, account_id=None, since=0):
    return [
        (event["event"], event["reason"], event["account_id"])
        for event in factory.admin.events(account_id)[since:]
        if event["app"] == "factory"
    ]


def test_login_and_logout_follow_registry(access):
    login, account_id = access.admin.create(display_name="Мария")
    client, me = access.sign_in(login)
    second, again = access.sign_in(login)
    assert (me["display_name"], me["role"], again["id"]) == ("Мария", "admin", me["id"])
    assert client.delete("/api/factory-session").status_code == 204
    assert second.get("/api/me").json()["id"] == me["id"]
    assert factory_events(access, account_id) == [
        ("login", None, account_id), ("login", None, account_id), ("logout", None, account_id),
    ]


def test_refusals_are_identical_and_recorded(access):
    known, known_id = access.admin.create()
    suspended, suspended_id = access.admin.create()
    revoked, revoked_id = access.admin.create()
    access.admin.set_state(suspended, "suspend")
    access.admin.set_state(revoked, "revoke")
    test_login = access.admin.create_test_record()
    before = len(access.admin.events())
    responses = [
        login_with(access, new_login()),
        login_with(access, "Ivan+1"),
        login_with(access, known, "wrong-password"),
        login_with(access, suspended),
        login_with(access, revoked),
        login_with(access, test_login),
    ]
    assert {(response.status_code, response.json()["code"]) for response in responses} == {(401, "invalid_credentials")}
    assert all("set-cookie" not in response.headers for response in responses)
    assert factory_events(access, since=before) == [
        ("login_denied", "unknown_login", None),
        ("login_denied", "unknown_login", None),
        ("login_denied", "wrong_password", known_id),
        ("login_denied", "suspended", suspended_id),
        ("login_denied", "revoked", revoked_id),
        ("login_denied", "unknown_login", None),
    ]


def test_parallel_first_logins_give_one_profile(access):
    login, account_id = access.admin.create(display_name="Мария")
    barrier = threading.Barrier(4)
    results = []

    def attempt():
        client = access.client()
        barrier.wait()
        response = client.post("/api/factory-session", json={"login": login, "password": TEST_PASSWORD})
        results.append((response.status_code, response.json()["id"], client.get("/api/me").status_code))

    threads = [threading.Thread(target=attempt) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    with access.store.db.connection() as conn:
        profiles = conn.fetchall("SELECT id FROM participants WHERE account_id = :account", {"account": account_id})
    assert len(profiles) == 1
    assert results == [(200, profiles[0]["id"], 200)] * 4


def test_session_opened_in_registry_works_in_factory(database_url, tmp_path, registry_stand):
    stand = registry_stand.stand
    factory = Factory(database_url, tmp_path, registry=Registry(registry_stand.url), admin=PgAdmin(stand))
    try:
        _, account_id = factory.admin.create(display_name="Мария")
        stand.run("factory", "SELECT access.session_open(%s, %s, 1, NULL)", (token_hash("from-registry"), account_id))
        client = factory.client(cookies={COOKIE: "from-registry"})
        me = client.get("/api/me").json()
        assert me["display_name"] == "Мария"
        assert factory.post_task(client).json()["owner_id"] == me["id"]
        assert client.delete("/api/factory-session").status_code == 204
        assert stand.run("factory", "SELECT * FROM access.session_status(%s)", (token_hash("from-registry"),)) == []
    finally:
        factory.close()


def test_failures_in_registry_spend_factory_limit(database_url, tmp_path, registry_stand):
    stand = registry_stand.stand
    factory = Factory(database_url, tmp_path, registry=Registry(registry_stand.url), admin=PgAdmin(stand))

    def begin_in_registry(login):
        return stand.run(
            "factory", "SELECT * FROM access.login_begin(%s, %s)",
            (token_hash("192.0.2.7"), token_hash(f"192.0.2.7\n{login}")),
        )[0]

    def fail_in_registry(login):
        stand.run("factory", "SELECT access.login_end(%s, 'denied')", (begin_in_registry(login)[0],))

    try:
        client = factory.client(factory.new_app(trust_proxy_headers=True, proxy_hops=1))

        def attempt(login, password=TEST_PASSWORD, forwarded="192.0.2.7"):
            return client.post(
                "/api/factory-session", json={"login": login, "password": password}, headers={"X-Forwarded-For": forwarded}
            ).status_code

        login, _ = factory.admin.create()
        for _ in range(4):
            fail_in_registry(login)
        assert attempt(f" {login.upper()} ", "wrong-password") == 401
        assert attempt(login) == 429
        assert begin_in_registry(login)[0] is None
        assert attempt(login, forwarded="192.0.2.8") == 200
        for _ in range(25):
            fail_in_registry(new_login())
        assert attempt(factory.admin.create()[0]) == 429
        assert attempt(factory.admin.create()[0], forwarded="192.0.2.7, 192.0.2.8") == 200
    finally:
        factory.close()


def test_status_changes_close_sessions(access):
    login, account_id = access.admin.create()
    client, me = access.sign_in(login)
    first = access.post_task(client).json()
    assert access.admin.set_state(login, "suspend") == "ok"
    assert client.get("/api/me").status_code == 401
    assert access.admin.set_state(login, "resume") == "ok"
    assert client.get("/api/me").status_code == 401
    resumed, again = access.sign_in(login)
    second = access.post_task(resumed).json()
    assert again["id"] == me["id"]
    assert access.admin.reset(login, OTHER_HASH) == "ok"
    assert resumed.get("/api/me").status_code == 401
    assert login_with(access, login).status_code == 401
    current, _ = access.sign_in(login, OTHER_PASSWORD)
    assert access.admin.set_state(login, "revoke") == "ok"
    assert current.get("/api/tasks").status_code == 401
    assert login_with(access, login, OTHER_PASSWORD).status_code == 401
    with access.store.db.connection() as conn:
        seqs = {row["id"]: row["suspension_seq"] for row in conn.fetchall("SELECT id, suspension_seq FROM tasks")}
    assert seqs == {first["id"]: 0, second["id"]: 1}
    reasons = [reason for event, reason, _ in factory_events(access, account_id) if event == "login_denied"]
    assert reasons == ["wrong_password", "revoked"]


def test_change_between_lookup_and_finish_is_refused(access):
    login, account_id = access.admin.create()
    registry = access.app.state.sessions.registry
    finish = registry.finish

    def changed_finish(*args):
        access.admin.reset(login, OTHER_HASH)
        return finish(*args)

    registry.finish = changed_finish
    try:
        response = login_with(access, login)
    finally:
        registry.finish = finish
    assert (response.status_code, response.json()["code"]) == (401, "invalid_credentials")
    assert factory_events(access, account_id) == [("login_denied", "changed", account_id)]


def test_factory_role_reads_registry_only_through_functions(registry_stand):
    with registry_stand.stand.connect("factory") as conn:
        assert conn.execute("SELECT session_user").fetchone()[0] == "factory"
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT login FROM access.accounts")


def black_hole():
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(16)
    held = []

    def accept():
        while True:
            try:
                connection, _ = server.accept()
            except OSError:
                return
            held.append(connection)

    threading.Thread(target=accept, daemon=True).start()
    return server, held


def closed_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.mark.parametrize("target", ["hung", "refused"])
def test_registry_calls_are_limited_to_two_seconds(target):
    server, held = black_hole() if target == "hung" else (None, [])
    port = server.getsockname()[1] if server else closed_port()
    registry = Registry(f"postgresql://factory:secret@127.0.0.1:{port}/vibe")
    try:
        for call in (lambda: registry.lookup("maria"), lambda: registry.session_status(token_hash("token"))):
            started = time.monotonic()
            with pytest.raises(FactoryError) as error:
                call()
            assert time.monotonic() - started < 2.5
            assert (error.value.status, error.value.code, error.value.retryable) == (503, "access_unavailable", True)
            assert "secret" not in error.value.message
    finally:
        registry.close()
        if server:
            server.close()
        for connection in held:
            connection.close()


def test_registry_url_is_checked():
    with pytest.raises(ValueError):
        Registry("sqlite:///registry.sqlite")
    with pytest.raises(FactoryError) as error:
        Registry("").session_status(token_hash("token"))
    assert error.value.code == "access_unavailable"
