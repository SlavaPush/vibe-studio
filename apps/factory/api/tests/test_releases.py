import pytest

from app.db import utcnow
from app.errors import FactoryError
from app.permissions import require_admin
from app.schemas import Participant, ReleaseKind, ReleaseOrigin, ReleaseStatus

pytestmark = pytest.mark.pg


def decide(client, release_id, decision, version, key, **extra):
    return client.post(
        f"/api/releases/{release_id}/decisions",
        json={"decision": decision, "expected_version": version, "idempotency_key": key} | extra,
    )


@pytest.fixture
def setup(factory):
    owner, me = factory.login("Мария")
    admin, admin_me = factory.login("Вячеслав")
    task_id = factory.queued_task(me["id"])
    return owner, admin, admin_me, task_id


def test_any_participant_decides_on_foreign_release(factory, setup):
    _, other, other_me, task_id = setup
    pending = factory.add_candidate(task_id)
    published = factory.add_candidate(
        task_id, commit_sha="d" * 40, status=ReleaseStatus.released, is_published=True
    )
    rollback = decide(other, published.id, "rollback", 1, "rollback-foreign")
    assert rollback.status_code == 200
    assert (rollback.json()["participant_id"], rollback.json()["participant_name"]) == (other_me["id"], "Вячеслав")
    resume = decide(other, pending.id, "resume_releases", 1, "resume-foreign")
    assert (resume.status_code, resume.json()["code"]) == (409, "decision_not_allowed")
    releases = {release["id"]: release for release in other.get("/api/releases").json()}
    recorded = releases[published.id]["decisions"]
    assert [(item["decision"], item["participant_id"], item["participant_name"]) for item in recorded] == [
        ("rollback", other_me["id"], "Вячеслав"),
    ]
    assert recorded[0]["decision_id"] == rollback.json()["decision_id"]
    assert recorded[0]["recorded_at"] == rollback.json()["recorded_at"]
    created = next(release for release in releases.values() if release["origin"] == "manual_rollback")
    assert created["origin_decision_id"] == rollback.json()["decision_id"] and created["decisions"] == []
    assert releases[pending.id]["decisions"] == []


def test_profile_without_admin_role_is_refused():
    participant = Participant(id="prt_old", display_name="Мария", role="participant", expires_at=utcnow())
    with pytest.raises(FactoryError) as error:
        require_admin(participant)
    assert (error.value.status, error.value.code) == (403, "forbidden_role")


def test_approve_release_is_removed(factory, setup):
    _, admin, _, task_id = setup
    candidate = factory.add_candidate(task_id)
    response = decide(admin, candidate.id, "approve_release", 1, "approve-rel-1")
    assert response.status_code == 422
    assert response.json()["code"] == "validation_error"
    release = admin.get("/api/releases").json()[0]
    assert "approved_by" not in release and "approved_at" not in release
    assert release["status"] == "pending"


def test_resume_without_release_worker_is_not_allowed(factory, setup):
    _, admin, _, task_id = setup
    candidate = factory.add_candidate(task_id)
    response = decide(admin, candidate.id, "resume_releases", 1, "resume-no-worker")
    assert response.status_code == 409
    assert response.json()["code"] == "decision_not_allowed"
    bad = decide(admin, candidate.id, "resume_releases", 1, "resume-bad-sha", fix_sha="abc")
    assert bad.status_code == 422


def test_rollback_creates_rollback_candidate(factory, setup):
    _, admin, _, task_id = setup
    previous = factory.add_candidate(
        task_id, commit_sha="a" * 40, expected_previous_sha="9" * 40, status=ReleaseStatus.rolled_back,
        spec_hash="sha256:old-spec", suite_hash="sha256:old-suite", ci_run_ids=["77"],
    )
    published = factory.add_candidate(task_id, status=ReleaseStatus.released, is_published=True)
    response = decide(admin, published.id, "rollback", 1, "rollback-key")
    assert response.status_code == 200
    decision = response.json()
    assert (decision["release_id"], decision["task_id"]) == (published.id, None)
    releases = factory.store.list_releases()
    rollback = next(release for release in releases if release.kind == ReleaseKind.rollback)
    assert rollback.status == ReleaseStatus.pending
    assert (rollback.origin, rollback.origin_decision_id) == (ReleaseOrigin.manual_rollback, decision["decision_id"])
    assert rollback.commit_sha == published.expected_previous_sha == previous.commit_sha
    assert rollback.expected_previous_sha == published.commit_sha
    assert (rollback.spec_hash, rollback.suite_hash, rollback.ci_run_ids) == (
        "sha256:old-spec",
        "sha256:old-suite",
        ["77"],
    )
    assert rollback.pr_url is None
    assert factory.store.events_after(task_id, 0)[-1].type == "release_candidate"
    again = decide(admin, published.id, "rollback", 1, "rollback-key")
    assert again.status_code == 200
    assert again.json() == decision

    duplicate = decide(admin, published.id, "rollback", 1, "rollback-key-2")
    assert duplicate.status_code == 409
    assert duplicate.json()["code"] == "decision_not_allowed"
    with_fix = decide(admin, published.id, "rollback", 1, "rollback-key-fix", fix_sha="b" * 40)
    assert with_fix.json()["code"] == "decision_not_allowed"

    with factory.store.db.transaction() as conn:
        conn.execute("UPDATE release_candidates SET status = 'failed' WHERE id = :id", {"id": rollback.id})
    again = decide(admin, published.id, "rollback", 1, "rollback-key-3")
    assert again.status_code == 200
    rollbacks = [release for release in factory.store.list_releases() if release.kind == ReleaseKind.rollback]
    assert [release.commit_sha for release in rollbacks] == [previous.commit_sha] * 2


def test_rollback_of_unpublished_candidate_is_not_allowed(factory, setup):
    _, admin, _, task_id = setup
    candidate = factory.add_candidate(task_id)
    response = decide(admin, candidate.id, "rollback", 1, "rollback-pending")
    assert response.status_code == 409
    assert response.json()["code"] == "decision_not_allowed"


def test_release_key_conflicts_across_objects(factory, setup):
    _, admin, _, task_id = setup
    first = factory.add_candidate(task_id, commit_sha="d" * 40, status=ReleaseStatus.released, is_published=True)
    second = factory.add_candidate(task_id, commit_sha="e" * 40, status=ReleaseStatus.released, is_published=True)
    assert decide(admin, first.id, "rollback", 1, "release-shared").status_code == 200
    response = decide(admin, second.id, "rollback", 1, "release-shared")
    assert response.status_code == 409
    assert response.json()["code"] == "idempotency_conflict"


def test_missing_candidate_is_not_found(factory, setup):
    _, admin, _, _ = setup
    assert decide(admin, "rel_missing", "rollback", 1, "missing-rel").status_code == 404


def test_release_queue_state_without_render(factory, setup):
    owner, _, _, _ = setup
    assert owner.get("/api/release-queue").json() == {
        "configured": False, "active_release_id": None, "release_blocked_by": None, "blocked_reason": None,
        "published_sha": None, "configuration_error": None,
    }
