import json
import os
import re
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx
import openai
import psycopg
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.branch_check import run_git
from app.config import REPO_ROOT, Settings
from app.db import utcnow
from app.main import create_app
from app.models_gateway import ModelCall, ModelsGateway, ProviderReply
from app.registry import StageRefused, access_unavailable
from app.render import render_client
from app.roles import SUPERVISOR_API
from app.runner import Checkpoints, Runner
from app.sandbox import COMPAT_COMMANDS, E2EResult, SandboxCancelled, suite_steps
from app.schemas import ApiError, CheckReport, CheckResult, ReleaseCandidate, ReleaseKind
from app.tasks import IntakeOutcome, TaskStore
from app.workspace import CLONE_NAME, Workspace

PG_URL = os.environ.get("FACTORY_TEST_POSTGRES_URL")
BASE_URL = "https://testserver"
CONTRACT = Path(__file__).resolve().parents[2] / "contracts" / "api.md"
PRODUCT = Path(os.environ.get("VIBE_CHAT_APP_DIR", REPO_ROOT.parents[2] / "vibe-chat-app")).resolve()
VIBE_STUDIO = REPO_ROOT.parents[1]
PASSWORD_EXAMPLES = json.loads(
    (VIBE_STUDIO / "access" / "contracts" / "password-examples.json").read_text(encoding="utf-8")
)
TEST_PASSWORD = PASSWORD_EXAMPLES["verify"][0]["password"]
TEST_HASH = PASSWORD_EXAMPLES["verify"][0]["hash"]
OTHER_PASSWORD = PASSWORD_EXAMPLES["verify"][1]["password"]
OTHER_HASH = PASSWORD_EXAMPLES["verify"][1]["hash"]
UI_TASK = "Добавить под каждым ответом ассистента кнопку копирования текста ответа в буфер обмена."


ORIGIN_FILES = {
    "apps/chat/web/src/App.tsx": "export function App() {\n  return null\n}\n",
    "apps/chat/web/src/App.test.tsx": "import { test } from 'vitest'\n\ntest('app', () => {})\n",
    "apps/chat/web/src/test/setup.ts": "export {}\n",
    "apps/chat/web/package.json": '{"name": "web"}\n',
    "apps/chat/web/package-lock.json": '{"name": "web", "lockfileVersion": 3}\n',
    "apps/chat/web/index.html": "<title>vibe-chat</title>\n",
    "apps/chat/api/main.py": "app = None\n",
    "apps/chat/api/pyproject.toml": '[project]\nname = "vibe-chat-api"\ndependencies = []\n',
    "apps/chat/api/uv.lock": "version = 1\n",
    "apps/chat/api/tests/conftest.py": "import pytest\n",
    "apps/chat/contracts/api.md": "# API\n",
    "apps/factory/policies/paths.yaml": "deny: []\n",
    "apps/factory/web/src/Panel.test.tsx": "export {}\n",
    ".github/workflows/ci.yml": "name: CI\n",
    "README.md": "# vibe-chat-app\n",
}


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@localhost", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def product_file(path: str) -> bytes:
    return run_git("cat-file", "blob", f"refs/heads/main:{path}", cwd=PRODUCT)


@pytest.fixture
def product_origin(tmp_path):
    origin = tmp_path / "product.git"
    git(tmp_path, "clone", "--bare", "--single-branch", "--branch", "main", PRODUCT.as_uri(), str(origin))
    return origin.as_uri()


@pytest.fixture
def release_setup(tmp_path, product_origin, app_key, monkeypatch):
    workspace = tmp_path / "ws"
    clone = workspace / CLONE_NAME
    git(tmp_path, "clone", "-q", "--no-checkout", product_origin, str(clone))
    url = "https://github.com/SlavaPush/vibe-chat-app.git"
    settings = dict(workspace=True, runner=True, target_repo_url=url, workspace_dir=workspace,
                    github_app_id="1", github_app_installation_id="2", github_app_private_key_path=app_key.path,
                    render_api_key="render-test-key", render_service_id="srv-test")
    service = {"id": "srv-test", "repo": url, "branch": "main", "serviceDetails": {"url": "https://stage.example.org"}}
    requests = []
    domains = []
    real_git = Workspace.git

    def local_git(self, *args, **kwargs):
        result = real_git(self, *args, **kwargs)
        return url if args[:2] == ("remote", "get-url") and result == product_origin else result

    def handler(request):
        requests.append(request)
        assert request.method == "GET"
        if request.url.path == "/v1/services/srv-test/custom-domains":
            return httpx.Response(200, json=domains)
        if request.url.path == "/v1/services/srv-prod/custom-domains":
            return httpx.Response(200, json=[])
        if request.url.path == "/v1/services/srv-prod":
            details = {"url": "https://prod.example.org"}
            return httpx.Response(200, json=service | {"id": "srv-prod", "serviceDetails": details})
        assert request.url.path == "/v1/services/srv-test"
        return httpx.Response(200, json=service)

    def client(*args, **kwargs):
        return render_client(*args, **kwargs, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(Workspace, "git", local_git)
    monkeypatch.setattr("app.release_config.render_client", client)
    return SimpleNamespace(settings=settings, clone=clone, service=service, requests=requests, domains=domains)


class Origin:
    def __init__(self, root: Path) -> None:
        self.work = root / "origin-src"
        self.bare = root / "origin.git"
        self.work.mkdir()
        git(self.work, "init", "-q", "-b", "main")
        for rel, content in ORIGIN_FILES.items():
            self.write(rel, content)
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", "init")
        git(root, "clone", "-q", "--bare", str(self.work), str(self.bare))
        self.url = self.bare.as_uri()

    def write(self, rel: str, content: str) -> None:
        path = self.work / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def push(self, rel: str, content: str) -> str:
        self.write(rel, content)
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", f"update {rel}")
        git(self.work, "push", "-q", str(self.bare), "main")
        return self.main()

    def main(self) -> str:
        return git(self.bare, "rev-parse", "main")


def contract_error_codes() -> dict[str, int]:
    text = CONTRACT.read_text(encoding="utf-8")
    return {code: int(status) for status, code in re.findall(r"^\| (\d{3}) \| `(\w+)` \|", text, re.MULTILINE)}


CONTRACT_CODES = contract_error_codes()


MODEL_TITLE = "Кнопка копирования ответа ассистента"


def classification(
    related: bool = True, change_class: str = "frontend_ui", reason: str = "ok", title: str = MODEL_TITLE
) -> str:
    return json.dumps(
        {"related_to_vibe_chat": related, "change_class": change_class, "reason": reason, "title": title},
        ensure_ascii=False,
    )


def refused(provider: str, status: int | None = None, kind: str = "overloaded_error") -> Exception:
    status = status or (529 if provider == "anthropic" else 429)
    request = httpx.Request("POST", f"https://api.{provider}.com/v1")
    body = {"type": "error", "error": {"type": kind, "message": "Refused"}}
    response = httpx.Response(status, request=request, json=body)
    module = anthropic if provider == "anthropic" else openai
    return module.APIStatusError("Refused", response=response, body=body)


def lost(provider: str, timeout: bool = False) -> Exception:
    request = httpx.Request("POST", f"https://api.{provider}.com/v1")
    module = anthropic if provider == "anthropic" else openai
    return module.APITimeoutError(request=request) if timeout else module.APIConnectionError(request=request)


class FakeAnthropic:
    def __init__(self) -> None:
        self.answer = classification()
        self.stop_reason = "end_turn"
        self.error: Exception | None = None
        self.delay = 0.0
        self.calls: list[dict[str, Any]] = []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.delay:
            time.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(
            stop_reason=self.stop_reason,
            content=[SimpleNamespace(type="text", text=self.answer)],
            usage=SimpleNamespace(input_tokens=120, output_tokens=30),
        )


class FakeOpenAI:
    def __init__(self) -> None:
        self.flagged = False
        self.moderation_error: Exception | None = None
        self.moderation_delay = 0.0
        self.answer = classification()
        self.status = "completed"
        self.incomplete_details: Any = None
        self.error: Exception | None = None
        self.delay = 0.0
        self.moderation_calls: list[dict[str, Any]] = []
        self.calls: list[dict[str, Any]] = []
        self.moderations = SimpleNamespace(create=self._moderate)
        self.responses = SimpleNamespace(create=self._respond)

    def _moderate(self, **kwargs: Any) -> Any:
        self.moderation_calls.append(kwargs)
        if self.moderation_delay:
            time.sleep(self.moderation_delay)
        if self.moderation_error is not None:
            raise self.moderation_error
        return SimpleNamespace(results=[SimpleNamespace(flagged=self.flagged)])

    def _respond(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.delay:
            time.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(
            status=self.status,
            incomplete_details=self.incomplete_details,
            output_text=self.answer,
            usage=SimpleNamespace(input_tokens=200, output_tokens=40),
        )


QA_FILE = re.compile(r"apps/chat/web/e2e/factory/tsk_[0-9a-f]+\.pw\.ts|apps/chat/api/tests/factory/test_tsk_[0-9a-f]+\.py")
QA_TEST = 'import { test, expect } from "@playwright/test";\n\ntest("feature", async ({ page }) => {\n  await page.goto("/");\n});\n'
QA_PYTEST = "def test_feature(client):\n    assert client.get('/api/version').status_code == 200\n"
SPEC_ANSWER = {
    "summary": "Под ответом ассистента появляется кнопка копирования.",
    "acceptance_criteria": ["Кнопка копирования видна под ответом.", "Нажатие копирует текст ответа."],
    "plan": ["apps/chat/web/src/App.tsx: добавить кнопку копирования под ответом ассистента."],
    "needs_research": False,
    "research_questions": [],
}


def spec_answer(call: ModelCall, server_change: bool = True) -> dict[str, Any]:
    if call.system == SUPERVISOR_API:
        return SPEC_ANSWER | {"server_change": server_change}
    return SPEC_ANSWER


def developer_answer(content: str, path: str = "apps/chat/web/src/App.tsx", done: bool = True) -> dict[str, Any]:
    return {
        "actions": [{"kind": "write_file", "path": path, "content": content, "step": None}],
        "done": done,
        "summary": "Кнопка копирования ответа",
    }


CHECKLIST_ITEMS = (
    "paths", "network", "external_navigation", "inputs", "system_messages", "sent_text", "third_party_code", "models"
)


def pr_review_answer(verdict: str = "approve", changes: list[str] | None = None, summary: str = "") -> dict[str, Any]:
    return {
        "owner_summary": summary,
        "verdict": verdict,
        "checklist": [
            {"item": item, "ok": verdict == "approve" or item != "network", "note": "проверено"}
            for item in CHECKLIST_ITEMS
        ],
        "reasons": "Изменение выполняет критерии приёмки." if verdict == "approve" else "Добавлен внешний запрос.",
        "required_changes": changes if changes is not None else ([] if verdict == "approve" else ["Убрать fetch."]),
    }


def qa_answer(call: ModelCall, criteria: list[int] | None = None, findings: list | None = None) -> dict[str, Any]:
    path = QA_FILE.search(call.user).group(0)
    content = QA_PYTEST if path.endswith(".py") else QA_TEST
    return {
        "actions": [{"kind": "write_file", "path": path, "content": content, "step": None}],
        "done": True,
        "summary": "Тест кнопки копирования",
        "criteria_covered": [1] if criteria is None else criteria,
        "findings": findings or [],
    }


class ScriptedGateway(ModelsGateway):
    def __init__(self, settings: Settings) -> None:
        super().__init__(settings, anthropic_client=FakeAnthropic(), openai_client=FakeOpenAI())
        self.calls: list[ModelCall] = []
        self.lock = threading.Lock()
        self.versions = 0
        self.handlers: dict[str, Callable[[ModelCall], Any]] = {
            "supervisor": spec_answer,
            "researcher": lambda call: {"urls": []},
            "developer": self.next_version,
            "qa": qa_answer,
            "critic": lambda call: {"verdict": "pass", "findings": []},
            "pr_reviewer": lambda call: pr_review_answer(),
        }

    def next_version(self, call: ModelCall) -> dict[str, Any]:
        with self.lock:
            self.versions += 1
            number = self.versions
        return developer_answer(f"export function App() {{\n  return 'v{number}'\n}}\n")

    def call_provider(self, call: ModelCall) -> ProviderReply:
        with self.lock:
            self.calls.append(call)
        answer = self.handlers[call.role.value](call)
        if isinstance(answer, ProviderReply):
            return answer
        return ProviderReply(json.dumps(answer, ensure_ascii=False), 100, 20, True)

    def role_calls(self, role: str, task_id: str | None = None) -> list[ModelCall]:
        with self.lock:
            return [
                call for call in self.calls
                if call.role.value == role and (task_id is None or call.task_id == task_id)
            ]


SUITE_COMMANDS = {
    "lint": "npm run lint",
    "test": "npm run test",
    "build": "npm run build",
    "e2e": "playwright test --config /factory-e2e/playwright.config.ts",
    "api-test": "python -m pytest -p no:cacheprovider",
}


class FakeLock:
    def __init__(self, rel: str, command: str) -> None:
        self.rel = rel
        self.command = command
        self.calls: list[str] = []
        self.exit_code = 0
        self.content: str | None = None

    def __call__(self, task_id: str, root: Path) -> CheckResult:
        self.calls.append(task_id)
        if self.exit_code == 0:
            target = root / self.rel if self.rel.startswith("apps/") else root / "api" / self.rel
            target.write_text(self.content or target.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        return CheckResult(command=self.command, exit_code=self.exit_code, duration_ms=1, artifact_urls=[])


class FakeSuite:
    def __init__(self, store: TaskStore, workspace: Any = None) -> None:
        self.store = store
        self.workspace = workspace
        self.lock_node = FakeLock("apps/chat/web/package-lock.json", "npm install --package-lock-only")
        self.python = SimpleNamespace(lock=FakeLock("uv.lock", "uv lock"))
        self.steps: list[list[str]] = []
        self.calls: list[tuple[str, str, str, bool]] = []
        self.reuses: list[bool] = []
        self.exits: Callable[[str, str, str, bool], dict[str, int]] = lambda task_id, app, qa, e2e: {}
        self.e2e: Callable[[str, str, str], E2EResult] = self.default_e2e
        self.others: Callable[[str, str, str], list[dict[str, str]]] = lambda task_id, app_sha, test_file: []
        self.on_suite: Callable[[str, str, str, bool], None] | None = None
        self.cancelled: set[str] = set()
        self.stale_removed = 0
        self.tests_only = True
        self.lock = threading.Lock()

    def remove_stale(self) -> None:
        self.stale_removed += 1

    def default_e2e(self, task_id: str, app_sha: str, test_file: str) -> E2EResult:
        if app_sha == self.store.get_task(task_id).base_sha:
            return E2EResult("failed", line=4, message="expect(locator).toBeVisible() failed")
        return E2EResult("passed")

    def check_cancelled(self, task_id: str) -> None:
        if task_id in self.cancelled:
            raise SandboxCancelled("cancelled")

    def run_suite(
        self, task_id: str, app_sha: str, qa_sha: str, *, require_e2e: bool = False, diff_base: str | None = None,
        change_class: Any = None, reuse: bool = True, record: bool = True,
    ) -> CheckReport:
        self.check_cancelled(task_id)
        with self.lock:
            self.calls.append((task_id, app_sha, qa_sha, require_e2e))
            self.reuses.append(reuse)
        if self.on_suite is not None:
            self.on_suite(task_id, app_sha, qa_sha, require_e2e)
        exits = self.exits(task_id, app_sha, qa_sha, require_e2e)
        task = self.store.get_task(task_id)
        changed: list[str] = []
        if self.workspace is not None:
            changed = self.workspace.changed_between(diff_base or task.base_sha or app_sha, app_sha)
        steps = suite_steps(changed, change_class, require_e2e and change_class != "backend_api")
        self.steps.append(steps)
        report = CheckReport(
            task_id=task_id,
            commit_sha=app_sha,
            spec_hash=task.spec.spec_hash if task.spec else None,
            suite_hash="sha256:fake",
            checks=[
                CheckResult(command=command, exit_code=exits.get(step, 0), duration_ms=1, artifact_urls=[])
                for step in steps
                for command in ([SUITE_COMMANDS[step]] if step in SUITE_COMMANDS else COMPAT_COMMANDS)
            ],
        )
        if record:
            self.store.add_check_report(report)
        return report

    def only_test_failures(self, task_id: str, report: CheckReport) -> bool:
        return self.tests_only

    def e2e_result(self, task_id: str, report: CheckReport, test_file: str) -> E2EResult:
        return self.e2e(task_id, report.commit_sha, test_file)

    def other_failures(self, task_id: str, report: CheckReport, test_file: str) -> list[dict[str, str]]:
        return self.others(task_id, report.commit_sha, test_file)

    def run_step(self, task_id: str, step: str, role: Any) -> CheckResult:
        self.check_cancelled(task_id)
        return CheckResult(command=SUITE_COMMANDS.get(step, step), exit_code=0, duration_ms=1, artifact_urls=[])

    def cancel_task(self, task_id: str) -> None:
        self.cancelled.add(task_id)

    def reset_task(self, task_id: str) -> None:
        self.cancelled.discard(task_id)

    def has_containers(self, task_id: str) -> bool:
        return False


def wait_for(predicate: Callable[[], Any], timeout: float = 30.0, message: str = "condition") -> Any:
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"timeout waiting for {message}")
        time.sleep(0.02)


def check_error_body(response: Any) -> None:
    if response.status_code >= 400:
        response.read()
        error = ApiError.model_validate(response.json())
        assert error.code in CONTRACT_CODES, error.code
        assert error.operation_id.startswith("op_")
        if response.status_code == 429:
            assert int(response.headers["Retry-After"]) >= 1


def new_login(prefix: str = "user") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


class FakeRegistry:
    TRANSITIONS = {
        "suspend": ({"active"}, "suspended", 1, 1),
        "resume": ({"suspended"}, "active", 0, 0),
        "revoke": ({"active", "suspended"}, "revoked", 1, 1),
    }

    def __init__(self) -> None:
        self.accounts: dict[str, dict[str, Any]] = {}
        self.sessions: dict[bytes, dict[str, Any]] = {}
        self.attempts: dict[str, dict[str, Any]] = {}
        self.journal: list[dict[str, Any]] = []
        self.calls: list[str] = []
        self.lock = threading.Lock()
        self.down = False
        self.closed = False
        self.paid = True
        self.before_finish: Callable[[], None] | None = None
        self.stage: list[dict[str, Any]] = []
        self.versions: list[dict[str, Any]] = []
        self.prod: list[dict[str, Any]] = []

    def _stage_call(self) -> None:
        if self.down:
            raise access_unavailable()

    def request_stage(self, kind: str, release_id: str, initiator: str) -> int:
        self._stage_call()
        with self.lock:
            for row in self.stage:
                if row["kind"] in ("release", "rollback") and row["object_id"] == release_id and row["state"] != "released":
                    if (row["kind"], row["initiator"]) != (kind, initiator):
                        raise StageRefused("22023", "параметры обращения изменились")
                    return row["request_no"]
            if any(version["release_ref"] == release_id for version in self.versions):
                raise StageRefused("55006", "результат выпуска уже зарегистрирован")
            row = {
                "request_no": len(self.stage) + 1, "kind": kind, "object_id": release_id, "initiator": initiator,
                "state": "waiting",
            }
            self.stage.append(row)
            return row["request_no"]

    def take_stage(self, request_no: int) -> bool:
        self._stage_call()
        with self.lock:
            waiting = [row for row in self.stage if row["state"] == "waiting"]
            held = [row for row in self.stage if row["state"] == "held"]
            if not held and waiting and waiting[0]["request_no"] == request_no:
                waiting[0]["state"] = "held"
            return any(row["request_no"] == request_no and row["state"] == "held" for row in self.stage)

    def release_stage(self, request_no: int) -> bool:
        self._stage_call()
        with self.lock:
            for row in self.stage:
                if row["request_no"] == request_no and row["state"] != "released":
                    row["state"] = "released"
                    return True
            return False

    def stage_queue(self) -> list[dict[str, Any]]:
        self._stage_call()
        with self.lock:
            return [dict(row) for row in self.stage if row["state"] != "released"]

    def register_stage(self, url: str, commit_sha: str, change: str, release_id: str) -> int:
        self._stage_call()
        with self.lock:
            for version in self.versions:
                if version["release_ref"] == release_id:
                    if (version["url"], version["commit_sha"], version["change"]) != (url, commit_sha, change):
                        raise StageRefused("22023", "данные регистрации изменились")
                    return version["version_no"]
            if not any(
                row["state"] == "held" and row["object_id"] == release_id
                and (row["kind"] == "release" or row["kind"] == change == "rollback")
                for row in self.stage
            ):
                raise StageRefused("55006", "у выпуска нет доступа к stage")
            version = {
                "version_no": len(self.versions) + 1, "url": url, "commit_sha": commit_sha, "change": change,
                "release_ref": release_id,
            }
            self.versions.append(version)
            return version["version_no"]

    def current(self, environment: str) -> dict[str, Any] | None:
        self._stage_call()
        versions = {"stage": self.versions, "prod": self.prod}[environment]
        return versions[-1] if versions else None

    def register_prod(self, url: str, commit_sha: str, change: str, release_id: str) -> int:
        self._stage_call()
        version = {"url": url, "commit_sha": commit_sha, "change": change, "release_ref": release_id}
        for number, known in enumerate(self.prod, 1):
            if known["release_ref"] == release_id:
                if known != version:
                    raise StageRefused("22023", "данные регистрации изменились")
                return number
        if not self.prod or self.prod[-1]["url"] != url:
            raise StageRefused("22023", "нет текущей версии или адрес отличается")
        self.prod.append(version)
        return len(self.prod)

    def _enter(self, name: str) -> None:
        self.calls.append(name)
        if self.down:
            raise access_unavailable()

    def _event(self, event: str, account_id: str | None, reason: str | None = None) -> None:
        result = "denied" if reason else "ok"
        self.journal.append({"app": "factory", "event": event, "account_id": account_id, "result": result, "reason": reason})

    def _visible(self, account_id: str | None) -> dict[str, Any] | None:
        account = self.accounts.get(account_id) if account_id else None
        return account if account is not None and account["kind"] == "participant" else None

    def _by_login(self, login: str) -> dict[str, Any]:
        return next(account for account in self.accounts.values() if account["login"] == login)

    def create(
        self, login: str | None = None, display_name: str | None = None, password_hash: str = TEST_HASH
    ) -> tuple[str, str]:
        login = login or new_login()
        account_id = str(uuid.uuid4())
        with self.lock:
            self.accounts[account_id] = {
                "id": account_id, "login": login, "display_name": display_name or login, "kind": "participant",
                "state": "active", "access_version": 1, "suspension_seq": 0, "password_hash": password_hash,
            }
            self.journal.append({"app": "admin", "event": "create", "account_id": account_id, "result": "ok", "reason": None})
        return login, account_id

    def create_test_record(self) -> str:
        login, account_id = self.create(f"test-{uuid.uuid4().hex[:16]}")
        self.accounts[account_id]["kind"] = "test"
        return login

    def set_state(self, login: str, action: str) -> str:
        allowed, state, version, seq = self.TRANSITIONS[action]
        with self.lock:
            account = self._by_login(login)
            if account["state"] not in allowed:
                return "invalid_state"
            account["state"] = state
            account["access_version"] += version
            account["suspension_seq"] += seq
            self.journal.append({"app": "admin", "event": action, "account_id": account["id"], "result": "ok", "reason": None})
        return "ok"

    def reset(self, login: str, password_hash: str) -> str:
        with self.lock:
            account = self._by_login(login)
            if account["state"] not in ("active", "suspended"):
                return "invalid_state"
            account["password_hash"] = password_hash
            account["access_version"] += 1
            self.journal.append({"app": "admin", "event": "reset", "account_id": account["id"], "result": "ok", "reason": None})
        return "ok"

    def events(self, account_id: str | None = None) -> list[dict[str, Any]]:
        return [event for event in self.journal if account_id is None or event["account_id"] == account_id]

    def login_begin(self, source_hash: bytes, pair_hash: bytes) -> dict[str, Any]:
        self._enter("login_begin")
        with self.lock:
            now = utcnow()
            for key, value, limit in (("source", source_hash, 30), ("pair", pair_hash, 5)):
                rows = [row for row in self.attempts.values() if row[key] == value and row["at"] > now - timedelta(minutes=15)]
                if len(rows) >= limit:
                    ends = [row["at"] + timedelta(minutes=15) - now for row in rows if not row["pending"]]
                    return {"attempt_id": None, "retry_after": int(min(ends).total_seconds()) + 1 if ends else 1}
            attempt_id = str(uuid.uuid4())
            self.attempts[attempt_id] = {"source": source_hash, "pair": pair_hash, "pending": True, "at": now}
            return {"attempt_id": attempt_id, "retry_after": None}

    def login_end(self, attempt_id: str, outcome: str) -> None:
        self._enter("login_end")
        with self.lock:
            if outcome == "denied":
                self.attempts[attempt_id].update(pending=False, at=utcnow())
                return
            pair = self.attempts.pop(attempt_id)["pair"]
            for row in self.attempts.values():
                if outcome == "ok" and row["pair"] == pair and not row["pending"]:
                    row["pair"] = None

    def lookup(self, login: str) -> dict[str, Any] | None:
        self._enter("lookup")
        with self.lock:
            account = next(
                (item for item in self.accounts.values() if login and item["login"] == login and item["kind"] == "participant"),
                None,
            )
            if account is None:
                return None
            return {"account_id": account["id"], "password_hash": account["password_hash"],
                    "access_version": account["access_version"]}

    def finish(self, account_id: str | None, access_version: int | None, password_ok: bool) -> dict[str, Any] | None:
        self._enter("finish")
        if self.before_finish is not None:
            self.before_finish()
        with self.lock:
            account = self._visible(account_id)
            if account is None:
                self._event("login_denied", None, "unknown_login")
                return None
            reason = (
                "wrong_password" if not password_ok
                else account["state"] if account["state"] in ("suspended", "revoked")
                else "changed" if access_version != account["access_version"]
                else None
            )
            if reason:
                self._event("login_denied", account["id"], reason)
                return None
            self._event("login", account["id"])
            return self._status(account) | {"display_name": account["display_name"]}

    def _status(self, account: dict[str, Any]) -> dict[str, Any]:
        return {
            "account_id": account["id"], "state": account["state"], "access_version": account["access_version"],
            "suspension_seq": account["suspension_seq"], "is_test": False,
        }

    def session_open(
        self, token_hash: bytes, account_id: str, access_version: int, previous_hash: bytes | None
    ) -> datetime | None:
        self._enter("session_open")
        with self.lock:
            account = self._visible(account_id)
            if account is None or account["state"] != "active" or account["access_version"] != access_version:
                return None
            self.sessions.pop(previous_hash, None)
            expires_at = utcnow() + timedelta(days=7)
            self.sessions[token_hash] = {
                "account_id": account_id, "session_version": access_version, "expires_at": expires_at,
            }
            return expires_at

    def session_status(self, token_hash: bytes) -> dict[str, Any] | None:
        self._enter("session_status")
        with self.lock:
            session = self.sessions.get(token_hash)
            if session is None or session["expires_at"] <= utcnow():
                return None
            account = self.accounts[session["account_id"]]
            return self._status(account) | session | {"display_name": account["display_name"]}

    def session_close(self, token_hash: bytes) -> str | None:
        self._enter("session_close")
        with self.lock:
            return self.sessions.pop(token_hash, {}).get("account_id")

    def expire_sessions(self, account_id: str) -> None:
        with self.lock:
            for session in self.sessions.values():
                if session["account_id"] == account_id:
                    session["expires_at"] = utcnow()

    def record_logout(self, account_id: str) -> None:
        self._enter("record_logout")
        with self.lock:
            if self._visible(account_id) is not None:
                self._event("logout", account_id)

    def set_paid(self, allowed: bool) -> bool:
        with self.lock:
            changed = self.paid != allowed
            self.paid = allowed
        return changed

    def paid_allowed(self) -> bool:
        self._enter("paid_allowed")
        return self.paid

    def work_status(self, account_id: str) -> tuple[bool, dict[str, Any] | None]:
        self._enter("work_status")
        with self.lock:
            account = self._visible(account_id)
            return self.paid, None if account is None else self._status(account)

    def statuses(self, account_ids: list[str]) -> dict[str, dict[str, Any] | None]:
        self._enter("statuses")
        with self.lock:
            return {
                account_id: None if (account := self._visible(account_id)) is None else self._status(account)
                for account_id in account_ids
            }

    def seq(self, account_id: str) -> int | None:
        account = self.accounts.get(account_id)
        return None if account is None else account["suspension_seq"]

    def close(self) -> None:
        self.closed = True


class Factory:
    def __init__(
        self, database_url: str, tmp_path: Path, registry: Any = None, admin: Any = None
    ) -> None:
        self.anthropic = FakeAnthropic()
        self.openai = FakeOpenAI()
        self.registry = registry if registry is not None else FakeRegistry()
        self.admin = admin if admin is not None else self.registry
        self.settings = Settings(
            database_url=database_url,
            github_repo="SlavaPush/vibe-chat-app",
            service_url="https://stage.example.org",
            owner_login="SlavaPush",
            trusted_github_logins=("SlavaPush",),
            allowed_hosts=("testserver",),
            allowed_origins=(BASE_URL,),
            artifacts_dir=tmp_path / "artifacts",
            sse_ping_seconds=15.0,
            sse_poll_seconds=0.2,
        )
        self.apps: list[FastAPI] = []
        self.app = self.new_app()

    def new_app(
        self,
        *,
        workspace: bool = False,
        runner: bool = False,
        gateway: ModelsGateway | None = None,
        **overrides: Any,
    ) -> FastAPI:
        settings = replace(self.settings, **overrides)
        if gateway is None:
            gateway = ModelsGateway(settings, anthropic_client=self.anthropic, openai_client=self.openai)
        app = create_app(settings, gateway=gateway, workspace=workspace, runner=runner, registry=self.registry)
        self.apps.append(app)
        return app

    @property
    def store(self) -> TaskStore:
        return self.app.state.store

    def client(self, app: FastAPI | None = None, **kwargs: Any) -> TestClient:
        client = TestClient(app or self.app, base_url=BASE_URL, headers={"Origin": BASE_URL}, **kwargs)
        client.event_hooks["response"] = [check_error_body]
        return client

    def account(self, name: str = "Мария") -> str:
        login, _ = self.admin.create(display_name=name)
        return login

    def sign_in(
        self, login: str, password: str = TEST_PASSWORD, *, app: FastAPI | None = None
    ) -> tuple[TestClient, dict]:
        client = self.client(app)
        response = client.post("/api/factory-session", json={"login": login, "password": password})
        assert response.status_code == 200, response.text
        return client, response.json()

    def login(self, name: str = "Мария", *, app: FastAPI | None = None) -> tuple[TestClient, dict]:
        return self.sign_in(self.account(name), app=app)

    def post_task(self, client: TestClient, text: str = UI_TASK) -> Any:
        return client.post("/api/tasks", json={"text": text})

    def seq_of(self, owner_id: str) -> int | None:
        with self.store.db.connection() as conn:
            row = conn.fetchone("SELECT account_id FROM participants WHERE id = :id", {"id": owner_id})
        if row is None or row["account_id"] is None:
            return None
        if isinstance(self.registry, FakeRegistry):
            return self.registry.seq(row["account_id"])
        _, status = self.registry.work_status(row["account_id"])
        return None if status is None else status["suspension_seq"]

    def queued_task(self, owner_id: str, text: str = UI_TASK) -> str:
        task = self.store.create_task(owner_id, text, IntakeOutcome(True, None), suspension_seq=self.seq_of(owner_id))
        return task.id

    def add_candidate(self, task_id: str, **overrides: Any) -> ReleaseCandidate:
        fields: dict[str, Any] = {
            "task_id": task_id,
            "kind": ReleaseKind.release,
            "commit_sha": "c" * 40,
            "expected_previous_sha": "a" * 40,
            "spec_hash": "sha256:spec",
            "suite_hash": "sha256:suite",
            "ci_run_ids": ["101"],
            "pr_url": "https://github.com/SlavaPush/vibe-chat-app/pull/1",
        } | overrides
        with self.store.db.locked_transaction() as conn:
            return self.store.create_candidate(conn, **fields)

    def set_task(self, task_id: str, **fields: Any) -> None:
        assignments = ", ".join(f"{name} = :{name}" for name in fields)
        with self.store.db.transaction() as conn:
            conn.execute(f"UPDATE tasks SET {assignments} WHERE id = :id", fields | {"id": task_id})

    def workspace_app(self, origin: "Origin", tmp_path: Path) -> FastAPI:
        return self.new_app(workspace=True, target_repo_url=origin.url, workspace_dir=tmp_path / "workspace")

    def graph_app(
        self,
        origin: "Origin",
        tmp_path: Path,
        *,
        gateway: ScriptedGateway | None = None,
        suite: Any = None,
        **overrides: Any,
    ) -> FastAPI:
        app = self.new_app(
            workspace=True, target_repo_url=origin.url, workspace_dir=tmp_path / "workspace", **overrides
        )
        settings = app.state.settings
        app.state.gateway = gateway or ScriptedGateway(settings)
        app.state.suite = suite or FakeSuite(app.state.store, app.state.workspace)
        app.state.runner = Runner(
            settings,
            app.state.store,
            app.state.workspace,
            app.state.suite,
            app.state.gateway,
            Checkpoints(settings.database_url),
        )
        app.state.runner.recover()
        return app

    def stop_app(self, app: FastAPI, timeout: float = 10) -> None:
        app.state.runner.shutdown(timeout=timeout)
        app.state.workspace.shutdown()

    def start_tasks(self, app: FastAPI, owner_id: str, count: int = 1) -> list[str]:
        store: TaskStore = app.state.store
        seq = self.seq_of(owner_id)
        ids = [
            store.create_task(owner_id, UI_TASK, IntakeOutcome(True, None, title=MODEL_TITLE), suspension_seq=seq).id
            for _ in range(count)
        ]
        store.promote_queue()
        app.state.workspace.wait_idle()
        return ids

    def close(self) -> None:
        for app in self.apps:
            if getattr(app.state, "release", None) is not None:
                app.state.release.shutdown(timeout=10)
            if app.state.runner is not None:
                app.state.runner.shutdown(timeout=10)
            if app.state.workspace is not None:
                app.state.workspace.shutdown()
            app.state.store.db.close()
        self.registry.close()


REPO_PATH = "/repos/SlavaPush/vibe-chat-app"
CI_JOBS = ("chat-api", "chat-web", "chat-containers")


class FakeGitHub:
    def __init__(self, bare: Path, token: str) -> None:
        self.bare = bare
        self.token = token
        self.prs: dict[int, dict[str, Any]] = {}
        self.runs: list[dict[str, Any]] = []
        self.jobs: dict[int, list[dict[str, Any]]] = {}
        self.suites: dict[int, int] = {}
        self.requests: list[httpx.Request] = []
        self.down = False
        self.lose_create = False
        self.lose_merge = False
        self.hang_merge = False
        self.garble_merge = False
        self.strict = True
        self.status: dict[tuple[str, str], int] = {}
        self.jwts: list[str] = []
        self.lock = threading.Lock()
        self.merged_by = "vibe-factory[bot]"
        self.commit_prs: dict[str, list[dict[str, Any]]] = {}
        self.activity: list[dict[str, Any]] = []
        self.reviews: dict[int, list[dict[str, Any]]] = {}

    def review(self, number: int, login: str, state: str, sha: str, body: str = "") -> None:
        items = self.reviews.setdefault(number, [])
        items.append(
            {
                "id": 9000 + len(items), "user": {"login": login}, "state": state, "commit_id": sha, "body": body,
                "submitted_at": f"2026-10-25T12:{len(items):02d}:00Z",
            }
        )

    def pushed(self, before: str, after: str, login: str = "SlavaPush") -> None:
        self.activity.insert(
            0, {"before": before, "after": after, "ref": "refs/heads/main", "activity_type": "push",
                "actor": {"login": login}},
        )

    def mutations(self) -> list[tuple[str, str]]:
        return [
            (request.method, request.url.path) for request in self.requests
            if request.method in ("POST", "PATCH", "PUT") and request.url.path.startswith(REPO_PATH)
        ]

    def merges(self) -> int:
        return sum(1 for method, path in self.mutations() if method == "PUT" and path.endswith("/merge"))

    def git(self, *args: str) -> str:
        return git(self.bare, *args)

    def squash(self, pr: dict[str, Any], sha: str) -> str:
        tree = self.git("rev-parse", f"{sha}^{{tree}}")
        parent = self.ref("main")
        merged = self.git("commit-tree", tree, "-p", parent, "-m", f"{pr['title']} (#{pr['number']})")
        self.git("update-ref", "refs/heads/main", merged, parent)
        pr.update(
            state="closed", merged=True, merge_commit_sha=merged, merged_at="2026-10-24T12:00:00Z",
            merged_by={"login": self.merged_by},
        )
        return merged

    def compare(self, base: str, head: str) -> dict[str, Any]:
        base, head = self.git("rev-parse", base), self.git("rev-parse", head)
        ahead = int(self.git("rev-list", "--count", f"{base}..{head}"))
        behind = int(self.git("rev-list", "--count", f"{head}..{base}"))
        status = "identical" if base == head else "ahead" if not behind else "behind" if not ahead else "diverged"
        listed = self.git("rev-list", "--reverse", "--parents", f"{base}..{head}") if ahead else ""
        commits = [
            {"sha": line.split()[0], "parents": [{"sha": parent} for parent in line.split()[1:]]}
            for line in listed.splitlines()
        ]
        return {
            "status": status, "ahead_by": ahead, "behind_by": behind, "total_commits": ahead, "commits": commits,
        }

    def ref(self, branch: str) -> str | None:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", "-q", f"refs/heads/{branch}"], cwd=self.bare, capture_output=True, text=True
        )
        return result.stdout.strip() if result.returncode == 0 else None

    def pr(self, number: int) -> dict[str, Any]:
        pr = self.prs[number]
        if pr["state"] == "open":
            pr["head"]["sha"] = self.ref(pr["head"]["ref"])
        return pr

    def handler(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            self.requests.append(request)
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        method, path = request.method, request.url.path
        for (status_method, prefix), code in self.status.items():
            if method == status_method and path.startswith(prefix):
                return httpx.Response(code, json={"message": "error"})
        if path.startswith("/app/installations/"):
            self.jwts.append(request.headers["Authorization"].removeprefix("Bearer "))
            return httpx.Response(201, json={"token": self.token, "expires_at": "2099-01-01T00:00:00Z"})
        rel = path.removeprefix(REPO_PATH)
        body = json.loads(request.content) if request.content else {}
        if rel == "/pulls" and method == "GET":
            head = request.url.params["head"].split(":", 1)[1]
            state = request.url.params["state"]
            found = [
                self.pr(number) for number, pr in self.prs.items()
                if pr["head"]["ref"] == head and state in ("all", pr["state"])
            ]
            return httpx.Response(200, json=found)
        if rel == "/pulls" and method == "POST":
            number = len(self.prs) + 1
            pr = {
                "number": number,
                "html_url": f"https://github.com/SlavaPush/vibe-chat-app/pull/{number}",
                "state": "open",
                "head": {"ref": body["head"]},
                "base": {"ref": body["base"]},
                "title": body["title"],
                "body": body["body"],
                "merged": False,
                "merge_commit_sha": None,
            }
            self.prs[number] = pr
            if self.lose_create:
                raise httpx.ReadTimeout("timed out", request=request)
            return httpx.Response(201, json=self.pr(number))
        match = re.fullmatch(r"/pulls/(\d+)/merge", rel)
        if match and method == "PUT":
            number = int(match.group(1))
            pr = self.pr(number)
            if pr["state"] != "open":
                return httpx.Response(405, json={"message": "Pull Request is not mergeable"})
            if pr["head"]["sha"] != body["sha"]:
                return httpx.Response(409, json={"message": "Head branch was modified"})
            if self.strict and self.compare(self.ref("main"), body["sha"])["behind_by"]:
                return httpx.Response(405, json={"message": "Head branch is out of date"})
            pr["merge_title"] = body["commit_title"]
            pr["merge_method"] = body["merge_method"]
            if self.hang_merge:
                raise httpx.ReadTimeout("timed out", request=request)
            if self.garble_merge:
                return httpx.Response(200, content=b"<html>proxy error</html>")
            merged = self.squash(pr, body["sha"])
            if self.lose_merge:
                raise httpx.ReadTimeout("timed out", request=request)
            return httpx.Response(200, json={"sha": merged, "merged": True, "message": "Pull Request successfully merged"})
        match = re.fullmatch(r"/commits/([0-9a-f]+)", rel)
        if match:
            try:
                return httpx.Response(200, json={"sha": self.git("rev-parse", "--verify", f"{match.group(1)}^{{commit}}")})
            except subprocess.CalledProcessError:
                return httpx.Response(404, json={"message": "Not Found"})
        match = re.fullmatch(r"/commits/([0-9a-f]{40})/pulls", rel)
        if match:
            sha = match.group(1)
            found = self.commit_prs.get(sha) or [pr for pr in self.prs.values() if pr.get("merge_commit_sha") == sha]
            return httpx.Response(200, json=found)
        if rel == "/activity":
            start = int(request.url.params.get("after", 0))
            size = int(request.url.params["per_page"])
            page = self.activity[start:start + size]
            headers = {}
            if start + size < len(self.activity):
                link = f"https://api.github.com{REPO_PATH}/activity?per_page={size}&after={start + size}"
                headers["Link"] = f'<{link}>; rel="next"'
            return httpx.Response(200, json=page, headers=headers)
        match = re.fullmatch(r"/compare/([0-9a-f]+)\.\.\.(\w+)", rel)
        if match:
            try:
                return httpx.Response(200, json=self.compare(match.group(1), match.group(2)))
            except subprocess.CalledProcessError:
                return httpx.Response(404, json={"message": "Not Found"})
        match = re.fullmatch(r"/pulls/(\d+)/reviews", rel)
        if match:
            items = self.reviews.get(int(match.group(1)), [])
            page = int(request.url.params.get("page", 1))
            size = int(request.url.params["per_page"])
            headers = {}
            if page * size < len(items):
                link = f"https://api.github.com{REPO_PATH}{rel}?per_page={size}&page={page + 1}"
                headers["Link"] = f'<{link}>; rel="next"'
            return httpx.Response(200, json=items[(page - 1) * size:page * size], headers=headers)
        match = re.fullmatch(r"/pulls/(\d+)", rel)
        if match:
            number = int(match.group(1))
            if number not in self.prs:
                return httpx.Response(404, json={"message": "Not Found"})
            pr = self.pr(number)
            if method == "PATCH":
                pr.update({key: body[key] for key in ("state", "body") if key in body})
            return httpx.Response(200, json=pr)
        match = re.fullmatch(r"/git/ref/heads/(.+)", rel)
        if match:
            sha = self.ref(match.group(1))
            if sha is None:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"object": {"sha": sha}})
        if rel == "/actions/runs":
            sha = request.url.params["head_sha"]
            return httpx.Response(200, json={"workflow_runs": [run for run in self.runs if run["head_sha"] == sha]})
        match = re.fullmatch(r"/actions/runs/(\d+)/jobs", rel)
        if match:
            return httpx.Response(200, json={"jobs": self.jobs.get(int(match.group(1)), [])})
        match = re.fullmatch(r"/check-suites/(\d+)", rel)
        if match:
            return httpx.Response(200, json={"app": {"id": self.suites.get(int(match.group(1)), 15368)}})
        return httpx.Response(404, json={"message": "Not Found"})

    def add_run(
        self,
        workflow: str,
        event: str,
        sha: str,
        pr_numbers: list[int],
        jobs: dict[str, str | None],
        *,
        run_number: int = 1,
        run_attempt: int = 1,
        app_id: int = 15368,
        head_branch: str | None = None,
    ) -> int:
        run_id = 1000 + len(self.runs)
        self.runs.append(
            {
                "id": run_id,
                "path": f".github/workflows/{workflow}",
                "event": event,
                "head_sha": sha,
                "head_branch": head_branch,
                "run_number": run_number,
                "run_attempt": run_attempt,
                "status": "completed" if all(jobs.values()) else "in_progress",
                "check_suite_id": 5000 + run_id,
                "pull_requests": [{"number": number} for number in pr_numbers],
                "html_url": f"https://github.com/SlavaPush/vibe-chat-app/actions/runs/{run_id}",
            }
        )
        self.suites[5000 + run_id] = app_id
        self.jobs[run_id] = [
            {
                "id": index,
                "name": name,
                "status": "completed" if conclusion else "in_progress",
                "conclusion": conclusion,
                "html_url": f"https://github.com/SlavaPush/vibe-chat-app/actions/runs/{run_id}/job/{index}",
            }
            for index, (name, conclusion) in enumerate(jobs.items())
        ]
        return run_id

    def add_pr_runs(self, sha: str, number: int, conclusion: str | None = "success", **overrides: str | None) -> None:
        jobs = {name: overrides.get(name.replace("-", "_"), conclusion) for name in CI_JOBS}
        self.add_run("ci.yml", "pull_request", sha, [number], jobs)
        self.add_run(
            "factory-paths.yml", "pull_request_target", sha, [number],
            {"factory-paths": overrides.get("factory_paths", conclusion)},
        )

    def add_push_runs(self, sha: str, conclusion: str | None = "success", **overrides: str | None) -> int:
        jobs = {name: overrides.get(name.replace("-", "_"), conclusion) for name in CI_JOBS}
        return self.add_run("ci.yml", "push", sha, [], jobs, head_branch="main")


class FakeService:
    def __init__(self, version: str) -> None:
        self.version = version
        self.broken: set[str] = set()
        self.down = False
        self.on_version: Callable[[], Any] | None = None
        self.on_request: Callable[[httpx.Request], Any] | None = None
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.on_request is not None:
            self.on_request(request)
        if request.url.path == "/api/version" and self.on_version is not None:
            hook, self.on_version = self.on_version, None
            hook()
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        healthy = self.version not in self.broken
        if request.url.path == "/healthz":
            return httpx.Response(200 if healthy else 503, json={"status": "ok" if healthy else "error"})
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": self.version})
        page = f'<html><head><meta name="app-version" content="{self.version}" /></head></html>'
        return httpx.Response(200, text=page)


RENDER_PATH = "/v1/services/srv-test"


class FakeRender:
    def __init__(self, service: FakeService, live_sha: str) -> None:
        self.service = service
        self.deploys: list[dict[str, Any]] = []
        self.requests: list[httpx.Request] = []
        self.down = False
        self.lose_post = False
        self.hide_new = False
        self.post_status: int | None = None
        self.moment = time.time() - 3600
        self.add(live_sha, "live", trigger="api", past=True)

    def stamp(self, past: bool = False) -> str:
        self.moment = self.moment + 1 if past else max(self.moment + 1, time.time())
        return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(self.moment)) + ".000000Z"

    def add(self, sha: str, status: str, trigger: str = "api", past: bool = False) -> dict[str, Any]:
        deploy = {
            "id": f"dep-{len(self.deploys) + 1}", "commit": {"id": sha, "message": "commit"}, "status": status,
            "trigger": trigger, "createdAt": self.stamp(past), "updatedAt": None, "finishedAt": None,
        }
        self.deploys.insert(0, deploy)
        if status == "live":
            self.set(deploy["id"], "live")
        return deploy

    def find(self, deploy_id: str) -> dict[str, Any]:
        return next(deploy for deploy in self.deploys if deploy["id"] == deploy_id)

    def set(self, deploy_id: str, status: str) -> None:
        deploy = self.find(deploy_id)
        if status == "live":
            for other in self.deploys:
                if other["status"] == "live" and other is not deploy:
                    other["status"] = "deactivated"
            self.service.version = deploy["commit"]["id"][:7]
        deploy["status"] = status

    def posts(self) -> list[tuple[str, dict[str, Any]]]:
        return [
            (request.url.path.removeprefix(RENDER_PATH), json.loads(request.content))
            for request in self.requests if request.method == "POST"
        ]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.headers["Authorization"] == "Bearer render-test-key"
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        rel = request.url.path.removeprefix(RENDER_PATH)
        if request.method == "POST":
            if self.post_status is not None:
                return httpx.Response(self.post_status, json={"message": "error"})
            body = json.loads(request.content)
            if rel == "/rollback":
                target = self.find(body["deployId"])
                deploy = self.add(target["commit"]["id"], "update_in_progress", trigger="rollback")
            else:
                deploy = self.add(body["commitId"], "build_in_progress")
            deploy["hidden"] = self.hide_new
            if self.lose_post:
                raise httpx.ReadTimeout("timed out", request=request)
            return httpx.Response(201, json={key: value for key, value in deploy.items() if key != "hidden"})
        if rel == "/deploys":
            listed = [
                {"deploy": {key: value for key, value in deploy.items() if key != "hidden"}, "cursor": deploy["id"]}
                for deploy in self.deploys if not deploy.get("hidden")
            ]
            return httpx.Response(200, json=listed[: int(request.url.params.get("limit", 20))])
        deploy_id = rel.removeprefix("/deploys/")
        found = [deploy for deploy in self.deploys if deploy["id"] == deploy_id]
        if not found:
            return httpx.Response(404, json={"message": "not found"})
        return httpx.Response(200, json={key: value for key, value in found[0].items() if key != "hidden"})


@pytest.fixture(scope="session")
def app_key(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path_factory.mktemp("github-app") / "app.pem"
    path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return SimpleNamespace(path=path, public=key.public_key())


def split_full(values: list[Any], *fast: Any) -> list[Any]:
    return [value if value in fast else pytest.param(value, marks=pytest.mark.full) for value in values]


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "pg: тест прогоняется и на PostgreSQL")
    config.addinivalue_line("markers", "full: вариант входит только в полный набор")


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if "database_url" in metafunc.fixturenames:
        params = ["sqlite", "postgres"] if metafunc.definition.get_closest_marker("pg") else ["sqlite"]
        metafunc.parametrize("database_url", params, indirect=True)


@pytest.fixture
def database_url(request: pytest.FixtureRequest, tmp_path: Path):
    if request.param == "sqlite":
        yield f"sqlite:///{tmp_path / 'factory.sqlite'}"
        return
    if not PG_URL:
        pytest.skip("FACTORY_TEST_POSTGRES_URL не задан")
    schema = f"t_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(PG_URL, autocommit=True) as conn:
        conn.execute(f"CREATE SCHEMA {schema}")
    separator = "&" if "?" in PG_URL else "?"
    yield f"{PG_URL}{separator}options=-csearch_path%3D{schema}"
    with psycopg.connect(PG_URL, autocommit=True) as conn:
        conn.execute(f"DROP SCHEMA {schema} CASCADE")


class PgAdmin:
    def __init__(self, stand: Any) -> None:
        self.stand = stand
        stand.run("registry_owner", "DELETE FROM access.login_attempts")

    def create(
        self, login: str | None = None, display_name: str | None = None, password_hash: str = TEST_HASH
    ) -> tuple[str, str]:
        login = login or new_login()
        rows = self.stand.run(
            "registry_admin", "SELECT access.admin_create(%s, %s, %s)::text", (login, display_name, password_hash)
        )
        return login, rows[0][0]

    def create_test_record(self) -> str:
        login = new_login("test")
        self.stand.run(
            "registry_owner",
            "INSERT INTO access.accounts"
            " (login, display_name, kind, password_hash, environment, expires_at, messages_allowed, created_by)"
            " VALUES (%s, %s, 'test', %s, 'stage', now() + interval '30 minutes', 0, 'qa_runner')",
            (login, login, TEST_HASH),
        )
        return login

    def set_state(self, login: str, action: str) -> str:
        return self.stand.run("registry_admin", "SELECT access.admin_set_state(%s, %s)", (login, action))[0][0]

    def set_paid(self, allowed: bool) -> bool:
        return self.stand.run("registry_admin", "SELECT access.admin_set_paid(%s)", (allowed,))[0][0]

    def reset(self, login: str, password_hash: str) -> str:
        return self.stand.run("registry_admin", "SELECT access.admin_reset(%s, %s)", (login, password_hash))[0][0]

    def events(self, account_id: str | None = None) -> list[dict[str, Any]]:
        rows = self.stand.run(
            "registry_owner",
            "SELECT app, event, account_id::text, result, reason FROM access.events "
            "WHERE %s::uuid IS NULL OR account_id = %s::uuid ORDER BY id",
            (account_id, account_id),
        )
        return [dict(zip(("app", "event", "account_id", "result", "reason"), row)) for row in rows]


@pytest.fixture(scope="session")
def registry_stand():
    from access.tests import test_registry as stand

    container = stand.docker(
        "run", "-d", "--rm", "--pull", "never", "--label", "vibe.factory.test", "--label", "codex.qa-5-3",
        "-p", "127.0.0.1::5432", "--tmpfs", "/var/lib/postgresql/data",
        "-e", "POSTGRES_DB=vibe", "-e", f"POSTGRES_PASSWORD={stand.PASSWORDS['postgres']}",
        "-v", f"{VIBE_STUDIO / 'infra' / 'local' / 'prepare-db.sql'}:/prepare-db.sql:ro",
        "-v", f"{VIBE_STUDIO / 'access' / 'migrations'}:/migrations:ro",
        "postgres:17-alpine",
    )
    try:
        port = int(stand.docker("port", container, "5432/tcp").splitlines()[0].rsplit(":", 1)[1])
        stand.STAND.update(id=container, port=port)
        deadline = time.monotonic() + 60
        while True:
            try:
                stand.connect("postgres").close()
                break
            except psycopg.OperationalError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.25)
        stand.prepare()
        stand.grant_logins()
        url = f"postgresql://factory:{stand.PASSWORDS['factory']}@127.0.0.1:{port}/vibe"
        yield SimpleNamespace(stand=stand, container=container, url=url)
    finally:
        stand.remove_container(container)


@pytest.fixture
def factory(database_url: str, tmp_path: Path):
    instance = Factory(database_url, tmp_path)
    yield instance
    instance.close()


@pytest.fixture
def origin(tmp_path: Path) -> Origin:
    return Origin(tmp_path)
