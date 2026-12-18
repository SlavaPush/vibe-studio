import json
import re

import pytest
from pydantic import TypeAdapter, ValidationError

from app import schemas
from app.errors import ERRORS
from app.main import create_app
from conftest import ORIGIN, ROOT

CONTRACT = (ROOT / "apps/qa/contracts/api.md").read_text()
EXAMPLES = re.findall(r"^<!-- example: (\S+) -->\n```json\n(.*?)^```$", CONTRACT, re.M | re.S)
OPERATIONS = set(re.findall(r"`((?:GET|POST|DELETE) /api/[^ `]+)`", "\n".join(
    line for line in CONTRACT.split("## Примеры")[0].splitlines() if line.startswith("| ")
)))


def test_all_markers():
    assert len(EXAMPLES) == CONTRACT.count("<!-- example:") == CONTRACT.count("```json") > 0


@pytest.mark.parametrize("name,raw", EXAMPLES, ids=[name for name, _ in EXAMPLES])
def test_examples(name, raw):
    model = getattr(schemas, name.removesuffix("[]"))
    adapter = TypeAdapter(list[model] if name.endswith("[]") else model)
    result = adapter.validate_json(raw)
    assert adapter.dump_python(result, mode="json") == json.loads(raw)
    items = json.loads(raw) if name.endswith("[]") else [json.loads(raw)]
    for item in items:
        with pytest.raises(ValidationError):
            TypeAdapter(model).validate_json(json.dumps(item | {"unknown": None}))


def test_routes(monkeypatch):
    monkeypatch.setenv("QA_ORIGIN", ORIGIN)
    app = create_app()
    actual = {f"{method} {route.path}": route.status_code or 200 for route in app.routes for method in route.methods}
    assert actual.keys() == OPERATIONS
    for operation, status in actual.items():
        row = next(line for line in CONTRACT.splitlines() if line.startswith("| ") and f"`{operation}`" in line)
        expected = re.search(r"`(2\d\d)\b", row)
        assert status == (int(expected[1]) if expected else 200)


def test_errors():
    codes = {
        code: (int(status), retry == "true")
        for status, code, retry in re.findall(r"^\| (\d+) \| `(\w+)` \| `(true|false)`", CONTRACT, re.M)
    }
    assert codes == {key: value[:2] for key, value in ERRORS.items()}
    for name, raw in EXAMPLES:
        if name == "ApiError":
            error = json.loads(raw)
            assert codes[error["code"]][1] == error["retryable"]


def test_empty_overview_example(user, db):
    db.execute("TRUNCATE qa.measurements, qa.saved_scenarios")
    db.execute("DELETE FROM environments.versions WHERE environment = 'demo-a'")
    example, = [json.loads(raw) for name, raw in EXAMPLES if name == "Overview" and '"offline"' in raw]
    overview = user.request("GET", "/api/overview")
    assert overview["limits"]["paid_allowed"] is True
    assert overview["limits"]["tasks"] == {"participant_remaining": 5, "total_remaining": 20}
    assert overview | {"limits": None} == example
    db.execute("DELETE FROM access.settings")
    try:
        assert user.request("GET", "/api/overview") == example
    finally:
        db.execute("INSERT INTO access.settings DEFAULT VALUES")


def test_saved_example(user):
    body = next(json.loads(raw) for name, raw in EXAMPLES if name == "CreateTask")
    task = user.request("POST", "/api/tasks", body, status=201)
    example = next(json.loads(raw) for name, raw in EXAMPLES if name == "Task")
    schemas.Task.model_validate_json(json.dumps(task))
    for key in example.keys() - {"id", "author", "created_at", "updated_at", "test_id", "first_run_id"}:
        assert task[key] == example[key]
    assert user.request("GET", "/api/tasks") == [task]
    assert user.request("GET", "/api/overview")["saved"] == next(
        json.loads(raw)["saved"] for name, raw in EXAMPLES if name == "Overview"
    )
