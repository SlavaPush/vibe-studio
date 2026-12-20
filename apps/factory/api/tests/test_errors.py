def test_unknown_field_is_validation_error(factory):
    client, _ = factory.login()
    response = client.post("/api/tasks", json={"text": "x" * 30, "role": "admin"})
    assert response.status_code == 422
    assert response.json()["code"] == "validation_error"
    assert response.json()["retryable"] is False


def test_text_length_is_validated(factory):
    client, _ = factory.login()
    for text in ("коротко", "я" * 4001):
        response = client.post("/api/tasks", json={"text": text})
        assert response.status_code == 422
        assert response.json()["message"] == "Текст задачи должен содержать от 20 до 4000 символов."


def test_unknown_route_is_not_found(factory):
    client, _ = factory.login()
    response = client.get("/api/unknown")
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


def test_internal_error_hides_details(factory, monkeypatch):
    client, _ = factory.login()

    def broken():
        raise RuntimeError("secret internal path /Users/factory")

    monkeypatch.setattr(factory.store, "list_tasks", broken)
    name = factory.app.state.sessions.cookie
    cookie = {"Cookie": f"{name}={client.cookies[name]}"}
    response = factory.client(raise_server_exceptions=False).get("/api/tasks", headers=cookie)
    assert response.status_code == 500
    body = response.json()
    assert body["code"] == "internal_error"
    assert "secret" not in body["message"]
    assert body["operation_id"].startswith("op_")
