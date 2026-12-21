import json
import os
import subprocess
import uuid

import pytest
from conftest import UI_TASK, Factory, ScriptedGateway, developer_answer, wait_for

from app.runner import Checkpoints, Runner
from app.sandbox import Sandbox
from app.schemas import TaskStatus
from app.tasks import IntakeOutcome

UNMOCKED_TEST = """import { test, expect } from "@playwright/test";

test("заголовок новой версии", async ({ page }) => {
  await page.goto("/");
  await expect(page.getByRole("heading", { name: "vibe-chat factory" })).toBeVisible();
});
"""
TITLE_TEST = """import { test, expect } from "@playwright/test";

test("заголовок новой версии", async ({ page }) => {
  await page.route("**/api/**", (route) =>
    route.fulfill({
      status: 401,
      contentType: "application/json",
      body: JSON.stringify({ code: "unauthorized", message: "Нет сеанса.", retryable: false, operation_id: "op_test" }),
    }),
  );
  await page.goto("/");
  await expect(page.getByRole("heading", { name: "vibe-chat factory" })).toBeVisible();
});
"""

pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(not os.environ.get("FACTORY_TEST_DOCKER"), reason="FACTORY_TEST_DOCKER не задан"),
]


@pytest.fixture
def real(tmp_path, product_origin):
    factory = Factory(f"sqlite:///{tmp_path / 'factory.sqlite'}", tmp_path)
    app = factory.new_app(workspace=True, target_repo_url=product_origin, workspace_dir=tmp_path / "workspace")
    prefix = f"factory-nm-test-{uuid.uuid4().hex[:8]}-"
    settings = app.state.settings
    sandbox = Sandbox(settings, app.state.store, app.state.workspace, volume_prefix=prefix)
    gateway = ScriptedGateway(settings)
    app.state.runner = Runner(
        settings, app.state.store, app.state.workspace, sandbox, gateway, Checkpoints(settings.database_url)
    )
    yield factory, app, gateway
    factory.close()
    listed = subprocess.run(
        ["docker", "volume", "ls", "-q", "--filter", f"name={prefix}"], capture_output=True, text=True, check=True
    )
    for volume in listed.stdout.split():
        subprocess.run(["docker", "volume", "rm", "-f", volume], capture_output=True, check=False)


def test_graph_with_real_sandbox_produces_qa_evidence(real):
    factory, app, gateway = real
    store = app.state.store
    workspace = app.state.workspace
    sandbox = app.state.runner.sandbox
    stale = f"factory-stale-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        ["docker", "create", "--pull", "never", "--network", "none", "--label", sandbox.label,
         "--name", stale, sandbox.image, "true"],
        capture_output=True, check=True,
    )
    app.state.runner.recover()
    found = subprocess.run(["docker", "ps", "-aq", "--filter", f"name={stale}"], capture_output=True, text=True, check=True)
    assert found.stdout.strip() == ""

    def developer(call):
        page = (workspace.worktree_path(call.task_id) / "apps/chat/web/index.html").read_text()
        return developer_answer(
            page.replace("<body>", "<body><h1>vibe-chat factory</h1>"), "apps/chat/web/index.html"
        )

    tests = iter([UNMOCKED_TEST, TITLE_TEST])

    def qa(call):
        path = f"apps/chat/web/e2e/factory/{call.task_id}.pw.ts"
        return {
            "actions": [{"kind": "write_file", "path": path, "content": next(tests), "step": None}],
            "done": True,
            "summary": "Тест заголовка",
            "criteria_covered": [1],
            "findings": [],
        }

    gateway.handlers["developer"] = developer
    gateway.handlers["qa"] = qa
    client, me = factory.login(app=app)
    task_id = store.create_task(me["id"], UI_TASK, IntakeOutcome(True, None), suspension_seq=0).id
    store.promote_queue()
    expected = wait_for(
        lambda: [event for event in store.events_after(task_id, 0, 1000) if event.type == "decision_required"], 120, "spec"
    )[-1].payload["expected_version"]
    response = client.post(
        f"/api/tasks/{task_id}/decisions",
        json={"decision": "approve_spec", "expected_version": expected, "idempotency_key": "approve-docker"},
    )
    assert response.status_code == 200, response.text
    wait_for(
        lambda: store.get_task(task_id).status in (TaskStatus.awaiting_integration, TaskStatus.failed, TaskStatus.needs_attention),
        1500,
        "graph",
    )
    task = store.get_task(task_id)
    finished = [event.payload for event in store.events_after(task_id, 0, 10000) if event.type == "role_finished"]
    assert task.status == TaskStatus.awaiting_integration, finished

    with store.db.connection() as conn:
        rows = conn.fetchall("SELECT commit_sha, checks FROM check_reports WHERE task_id = :id ORDER BY created_at", {"id": task_id})
    command = "playwright test --config /factory-e2e/playwright.config.ts"
    e2e = [(row["commit_sha"], check["exit_code"]) for row in rows for check in json.loads(row["checks"]) if check["command"] == command]
    head = workspace.head(task_id)
    assert e2e == [(task.base_sha, 1), (task.base_sha, 1), (head, 0)]
    artifacts = app.state.settings.artifacts_dir / task_id
    [unmocked] = artifacts.glob("e2e-*-unmocked-api.txt")
    assert unmocked.name.startswith("e2e-1-") and "GET /api/" in unmocked.read_text()
    qa_calls = gateway.role_calls("qa", task_id)
    assert len(qa_calls) == 2
    assert "Тест QA обратился к API vibe-chat без подмены: GET /api/" in qa_calls[1].user
    assert "apps/chat/contracts/api.md\napps/chat/web/src/api/client.ts" in qa_calls[0].user
    assert not (workspace.worktree_path(task_id) / "apps/factory").exists()
    assert len(gateway.role_calls("developer", task_id)) == 1
    reports = sorted(artifacts.glob("e2e-*-playwright-report.json"), key=lambda path: int(path.name.split("-")[1]))
    assert len(reports) == 3
    before = json.loads(reports[1].read_text())
    assert before["errors"] == []
    [spec] = [
        spec
        for suite in before["suites"]
        for child in [suite, *suite.get("suites", [])]
        for spec in child.get("specs", [])
        if spec["file"].endswith(f"{task_id}.pw.ts")
    ]
    assert spec["tests"][0]["results"][-1]["status"] == "failed"
    qa_review = json.loads((artifacts / "review-0-qa.json").read_text())
    assert qa_review["qa_sha"] == head and qa_review["findings"] == []
    leftovers = subprocess.run(
        ["docker", "ps", "-aq", "--filter", f"name=factory-{task_id}"], capture_output=True, text=True, check=True
    )
    assert leftovers.stdout.strip() == ""
