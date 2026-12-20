import json

import yaml
from conftest import PRODUCT, git, product_file

from app.config import REPO_ROOT
from app.required_checks import PR_EVENTS, _events
from app.roles import QA_API_FILES, QA_PYTEST_FILES

GITHUB_ACTIONS = 15368
ADMIN_ROLE = 5


def load_ruleset() -> dict:
    return json.loads(product_file(".github/rulesets/main.json"))


def test_product_is_separate_and_prompt_files_exist():
    assert git(PRODUCT, "rev-parse", "--show-toplevel") == str(PRODUCT)
    apps = git(PRODUCT, "ls-tree", "--name-only", "refs/heads/main:apps").splitlines()
    assert "chat" in apps and "factory" not in apps and "qa" not in apps
    for path in set(QA_API_FILES + QA_PYTEST_FILES):
        assert product_file(path), path


def test_chat_migrations_match_registry():
    directory = "apps/chat/api/tests/migrations"
    copies = git(PRODUCT, "ls-tree", "--name-only", f"refs/heads/main:{directory}").splitlines()
    assert {"0001_access.sql", "0002_environments.sql", "0003_test_users.sql"} <= set(copies)
    for name in copies:
        if name.endswith(".sql"):
            assert product_file(f"{directory}/{name}") == (REPO_ROOT.parents[1] / "access/migrations" / name).read_bytes()


def rule(ruleset: dict, kind: str) -> dict:
    matches = [item for item in ruleset["rules"] if item["type"] == kind]
    assert len(matches) == 1, kind
    return matches[0].get("parameters", {})


def workflow_jobs() -> set[str]:
    jobs: set[str] = set()
    files = git(PRODUCT, "ls-tree", "--name-only", "refs/heads/main:.github/workflows").splitlines()
    assert files
    for path in files:
        if not path.endswith((".yml", ".yaml")):
            continue
        workflow = yaml.safe_load(product_file(f".github/workflows/{path}"))
        if any(event in PR_EVENTS for event in _events(workflow)):
            jobs.update(workflow["jobs"])
    return jobs


def test_ruleset_targets_default_branch():
    ruleset = load_ruleset()
    assert ruleset["target"] == "branch"
    assert ruleset["enforcement"] == "active"
    assert ruleset["conditions"]["ref_name"]["include"] == ["~DEFAULT_BRANCH"]
    rule(ruleset, "deletion")
    rule(ruleset, "non_fast_forward")


def test_required_checks_match_workflow_jobs():
    checks = rule(load_ruleset(), "required_status_checks")
    contexts = [item["context"] for item in checks["required_status_checks"]]
    assert len(contexts) == len(set(contexts))
    assert set(contexts) == workflow_jobs()
    assert all(item.get("integration_id") == GITHUB_ACTIONS for item in checks["required_status_checks"])
    assert checks["strict_required_status_checks_policy"] is False


def test_only_repository_admin_bypasses():
    actors = load_ruleset()["bypass_actors"]
    assert actors == [{"actor_id": ADMIN_ROLE, "actor_type": "RepositoryRole", "bypass_mode": "always"}]
    assert all(actor["actor_type"] != "Integration" for actor in actors)


def test_pull_request_requires_code_owner_review():
    params = rule(load_ruleset(), "pull_request")
    assert params["required_approving_review_count"] == 0
    assert params["require_code_owner_review"] is True
    assert params["dismiss_stale_reviews_on_push"] is True
