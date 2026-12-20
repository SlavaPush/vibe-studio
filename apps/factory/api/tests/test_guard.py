import pytest

from conftest import BASE_URL, TEST_PASSWORD, UI_TASK


def assert_forbidden_origin(response):
    assert response.status_code == 403
    assert response.json()["code"] == "forbidden_origin"


def test_foreign_host_is_rejected(factory):
    client = factory.client()
    assert_forbidden_origin(client.get("/api/health", headers={"Host": "evil.example"}))


def test_foreign_host_is_rejected_on_sse(factory):
    client, _ = factory.login()
    assert_forbidden_origin(client.get("/api/events", headers={"Host": "evil.example"}))


@pytest.mark.parametrize("origin", ["https://evil.example", "https://sub.testserver", "http://testserver", "null", None])
def test_mutating_request_with_bad_origin_is_rejected(factory, origin):
    client, _ = factory.login()
    headers = {"Origin": origin} if origin else {}
    if origin is None:
        client.headers.pop("Origin")
    login = {"login": factory.account("Ира"), "password": TEST_PASSWORD}
    calls = len(factory.registry.calls)
    assert_forbidden_origin(client.post("/api/factory-session", json=login, headers=headers))
    assert len(factory.registry.calls) == calls
    assert_forbidden_origin(client.post("/api/tasks", json={"text": UI_TASK}, headers=headers))
    assert factory.openai.moderation_calls == []


@pytest.mark.parametrize("name", ["Origin", "Host"])
def test_repeated_origin_or_host_is_rejected(factory, name):
    client = factory.client()
    client.headers.pop("Origin")
    value = BASE_URL if name == "Origin" else "testserver"
    headers = [("Origin", BASE_URL)] if name == "Host" else []
    headers += [(name, value), (name, "https://evil.example" if name == "Origin" else "evil.example")]
    login = {"login": factory.account(), "password": TEST_PASSWORD}
    assert_forbidden_origin(client.post("/api/factory-session", json=login, headers=headers))
    assert factory.registry.calls == []


def test_allowed_host_and_origin_pass(factory):
    client = factory.client()
    login = {"login": factory.account("Мария"), "password": TEST_PASSWORD}
    assert client.post("/api/factory-session", json=login, headers={"Origin": BASE_URL}).status_code == 200
    assert client.get("/api/me").status_code == 200


def test_get_without_origin_passes(factory):
    client, _ = factory.login()
    client.headers.pop("Origin")
    assert client.get("/api/me").status_code == 200
