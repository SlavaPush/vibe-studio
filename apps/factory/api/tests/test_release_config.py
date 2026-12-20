import httpx
import pytest
from conftest import git

from app.release import ReleaseWorker
from app.required_checks import load_required_checks
from app.schemas import ReleaseStatus


@pytest.fixture(autouse=True)
def no_worker(monkeypatch):
    monkeypatch.setattr(ReleaseWorker, "start", lambda self: None)


def disabled(factory, setup, reason):
    app = factory.new_app(**setup.settings)
    assert app.state.release is None
    assert app.state.runner.materials.github is None
    assert app.state.runner.materials.render is None
    admin, me = factory.login("Администратор", admin=True, app=app)
    queue = admin.get("/api/release-queue").json()
    assert not queue["configured"]
    assert reason in queue["configuration_error"]
    assert "render-test-key" not in str(queue)
    task = factory.queued_task(me["id"])
    release = factory.add_candidate(task, status=ReleaseStatus.released, is_published=True)
    response = admin.post(f"/api/releases/{release.id}/decisions", json={
        "decision": "rollback", "expected_version": 1, "idempotency_key": "disabled-rollback",
    })
    assert response.status_code == 409
    assert reason in response.json()["message"]
    assert len(app.state.store.list_releases()) == 1


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("target_repo_url", "https://github.com/SlavaPush/vibe-studio.git", "TARGET_REPO_URL"),
    ("target_repo_url", "https://github.com.example.org/SlavaPush/vibe-chat-app", "TARGET_REPO_URL"),
    ("github_repo", "other/vibe-chat-app", "FACTORY_GITHUB_REPO"),
    ("github_repo", "", "FACTORY_GITHUB_REPO"),
    ("github_push_url", "https://github.com/other/vibe-chat-app.git", "FACTORY_GITHUB_REPO"),
    ("owner_login", "", "FACTORY_OWNER_LOGIN"),
    ("service_url", "", "FACTORY_SERVICE_URL"),
    ("service_url", "https://stage.example.org/path", "FACTORY_SERVICE_URL"),
    ("service_url", "https://stage.example.org@other.example.org", "FACTORY_SERVICE_URL"),
    ("render_service_id", "", "RENDER_SERVICE_ID"),
    ("render_api_key", "", "RENDER_API_KEY"),
    ("render_api_key", " ", "RENDER_API_KEY"),
])
def test_invalid_settings_disable_release_before_render(factory, release_setup, field, value, reason):
    release_setup.settings[field] = value
    disabled(factory, release_setup, reason)
    assert not release_setup.requests


@pytest.mark.parametrize("key", ["remote.origin.url", "remote.origin.pushurl"])
def test_foreign_origin_kept_untouched(factory, release_setup, origin, key):
    git(release_setup.clone, "config", key, origin.url)
    disabled(factory, release_setup, "origin")
    assert not release_setup.requests
    assert git(release_setup.clone, "config", key) == origin.url


@pytest.mark.parametrize(("changes", "reason"), [
    ({"id": "srv-other"}, "RENDER_SERVICE_ID"),
    ({"repo": "https://github.com/other/vibe-chat-app"}, "main"),
    ({"repo": None}, "main"),
    ({"branch": "feature"}, "main"),
    ({"serviceDetails": {}}, "FACTORY_SERVICE_URL"),
    ({"serviceDetails": {"url": "https://other.example.org"}}, "FACTORY_SERVICE_URL"),
])
def test_wrong_service_disables_release(factory, release_setup, changes, reason):
    release_setup.service.update(changes)
    release_setup.domains.append({"customDomain": {"name": "stage.example.org", "verificationStatus": "pending"}})
    disabled(factory, release_setup, reason)
    assert release_setup.requests


def test_unavailable_render_disables_release(factory, release_setup, monkeypatch):
    def unavailable(*args, **kwargs):
        raise httpx.ConnectError("render-test-key")

    with monkeypatch.context() as patch:
        patch.setattr(httpx.Client, "request", unavailable)
        app = factory.new_app(**release_setup.settings)
    client, _ = factory.login(app=app)
    error = client.get("/api/release-queue").json()["configuration_error"]
    assert app.state.release is None
    assert "Render" in error and "render-test-key" not in error


def test_verified_domain_and_ssh_origin_match_https_repository(factory, release_setup):
    release_setup.settings.update(service_url="https://chat.example.org/", target_repo_url="git@github.com:slavapush/vibe-chat-app.git")
    release_setup.domains.append({"customDomain": {"name": "chat.example.org", "verificationStatus": "verified"}})
    app = factory.new_app(**release_setup.settings)
    assert app.state.release is not None
    assert len(release_setup.requests) == 2


def test_worktree_rules_are_ignored(factory, release_setup):
    clone = release_setup.clone
    git(clone, "checkout", "-qb", "factory/untrusted")
    (clone / ".github/rulesets/main.json").write_text("{}")
    (clone / ".github/workflows/ci.yml").unlink()
    git(clone, "commit", "-qam", "untrusted")
    assert {check.name for check in load_required_checks(clone)} == {
        "chat-api", "chat-web", "chat-containers", "factory-paths",
    }
    git(clone, "branch", "-f", "main", "HEAD")
    assert factory.new_app(**release_setup.settings).state.release is not None


def test_invalid_rules_on_origin_main_disable_release(factory, release_setup, tmp_path):
    clone = release_setup.clone
    git(clone, "checkout", "-qb", "factory/bad-rules")
    (clone / ".github/rulesets/main.json").write_text("{}")
    git(clone, "commit", "-qam", "bad rules")
    origin = tmp_path / "product.git"
    git(origin, "fetch", "-q", clone.as_uri(), "HEAD:refs/heads/main")
    disabled(factory, release_setup, "проверки из main")
    assert not release_setup.requests
