from typing import Any

import pytest
from test_contract import examples_of
from test_release_queue import admit, published, q  # noqa: F401
from test_stage_queue import OtherRelease, factory, freed_once, local, new_release, requests  # noqa: F401

from app import schemas
from app.schemas import ReleaseKind

pytestmark = pytest.mark.pg

STAGE_FIELDS = ("stage_state", "stage_wait", "stage_initiator")


def api(q, release_id: str, client: Any = None) -> dict[str, Any]:
    response = (client or q.admin).get("/api/releases")
    assert response.status_code == 200
    [item] = [item for item in response.json() if item["id"] == release_id]
    return item


def stage(q, release_id: str, client: Any = None) -> dict[str, Any]:
    item = api(q, release_id, client)
    assert "stage_request" not in item
    return {name: item[name] for name in STAGE_FIELDS}


def stored(q, release_id: str) -> dict[str, Any]:
    row = local(q, release_id)
    return {name: row[name] for name in STAGE_FIELDS}


def test_candidate_without_request_has_null_stage_fields(q):
    release, _ = new_release(q)
    assert stage(q, release.id) == dict.fromkeys(STAGE_FIELDS)


def test_stage_fields_follow_waiting_held_and_released(q):
    holder = OtherRelease(q, "release")
    assert holder.take() is True
    release, sha = new_release(q)
    worker = q.worker()
    q.settle(worker)
    waiting = stage(q, release.id)
    assert waiting == stored(q, release.id)
    assert waiting["stage_state"] == "waiting"
    assert waiting["stage_initiator"] == "Vibe Factory"
    assert waiting["stage_wait"].startswith("stage удерживает обращение №")
    assert f"release {holder.object_id}, Мария" in waiting["stage_wait"]
    assert api(q, release.id)["status"] == "pending" and api(q, release.id)["blocked_reason"] is None
    holder.release()
    q.settle(worker)
    assert stage(q, release.id) == {"stage_state": "held", "stage_wait": None, "stage_initiator": "Vibe Factory"}
    assert api(q, release.id)["status"] == "deploying"
    q.render.set("dep-2", "live")
    q.settle(worker)
    freed_once(q, release.id, [("release", sha)])
    assert stage(q, release.id) == {"stage_state": "released", "stage_wait": None, "stage_initiator": "Vibe Factory"}


def test_unavailable_registry_reason_is_returned(q):
    q.factory.registry.down.add("request_stage")
    release, _ = new_release(q)
    q.settle(q.worker())
    assert stage(q, release.id) == {
        "stage_state": "requesting",
        "stage_wait": "Реестр сред недоступен: доступ к stage не получен, деплой не начат.",
        "stage_initiator": "Vibe Factory",
    }
    q.factory.registry.down.clear()


def test_manual_rollback_initiator_matches_decision_author(q):
    release, sha = new_release(q)
    admit(q, sha, task_id=release.task_id)
    worker = published(q, release)
    assert q.decide(release.id, "rollback", "stage-fields", reason="Кнопка ломает вход").status_code == 200
    [rollback] = [item for item in q.store.list_releases() if item.kind == ReleaseKind.rollback]
    q.settle(worker)
    [decision] = api(q, release.id)["decisions"]
    assert stage(q, rollback.id) == {
        "stage_state": "held", "stage_wait": None, "stage_initiator": decision["participant_name"],
    }
    assert decision["participant_name"] == "Вячеслав"
    assert requests(q, rollback.id)[0]["initiator"] == "Вячеслав"


def test_lost_release_of_orphan_keeps_stale_wait_until_next_release_finishes(q):
    registry = q.factory.registry
    holder = OtherRelease(q, "release")
    assert holder.take() is True
    orphan, _ = new_release(q)
    worker = q.worker()
    q.settle(worker)
    assert stage(q, orphan.id)["stage_state"] == "waiting"
    follower, sha = new_release(q, "export const a = 2\n")
    holder.release()
    registry.lose.add("release_stage")
    q.settle(worker)
    registry.lose.clear()
    assert [row["state"] for row in requests(q, orphan.id)] == ["released"]
    assert stage(q, follower.id)["stage_state"] == "held"
    stale = stage(q, orphan.id)
    assert stale["stage_state"] == "waiting"
    assert stale["stage_wait"] == (
        "Реестр сред недоступен, шаг «освобождение доступа» не выполнен: доступ к stage удерживается."
    )
    assert api(q, orphan.id)["status"] == "superseded"
    q.settle(q.worker())
    assert stage(q, orphan.id) == stale
    q.render.set("dep-2", "live")
    q.settle(q.current)
    q.settle(q.current)
    freed_once(q, follower.id, [("release", sha)])
    assert stage(q, orphan.id) == {"stage_state": "released", "stage_wait": None, "stage_initiator": "Vibe Factory"}


def test_stage_fields_need_session_and_are_same_for_every_participant(q):
    holder = OtherRelease(q, "release")
    assert holder.take() is True
    release, _ = new_release(q)
    q.settle(q.worker())
    other, _ = q.factory.login("Пётр", app=q.app)
    assert stage(q, release.id, other) == stage(q, release.id)
    assert q.factory.client(q.app).get("/api/releases").status_code == 401
    holder.release()


def test_contract_examples_show_stage_fields():
    examples = [item for batch in examples_of("ReleaseCandidate[]") for item in batch] + examples_of("ReleaseCandidate")
    assert examples
    for item in examples:
        assert set(STAGE_FIELDS) <= item.keys()
        assert "stage_request" not in item
        schemas.ReleaseCandidate.model_validate(item)
    assert {item["stage_state"] for item in examples} >= {"waiting", "released"}
