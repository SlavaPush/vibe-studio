from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PositiveInt, field_validator


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


Environment = Literal["stage", "prod"]
Sha = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Scenario = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")]
NONBLANK = r"^[^\x00]*[^\s\x00][^\x00]*$"
Text = Annotated[str, Field(min_length=1, max_length=4000, pattern=NONBLANK)]
TaskId = Annotated[str, Field(pattern=r"^tsk_[A-Za-z0-9_-]{1,64}$")]
RunId = Annotated[str, Field(pattern=r"^run_[A-Za-z0-9_-]{1,64}$")]
TestId = Annotated[str, Field(pattern=r"^tst_[A-Za-z0-9_-]{1,64}$")]
FileId = Annotated[str, Field(pattern=r"^fil_[A-Za-z0-9_-]{1,64}$")]
AttemptId = Annotated[str, Field(pattern=r"^att_[A-Za-z0-9_-]{1,64}$")]
AgentRunId = Annotated[str, Field(pattern=r"^agr_[A-Za-z0-9_-]{1,64}$")]
PublicationId =Annotated[str, Field(pattern=r"^pub_[A-Za-z0-9_-]{1,64}$")]


class Login(Model):
    login: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class Action(Model):
    idempotency_key: str = Field(min_length=8, max_length=64, pattern=NONBLANK)


class Selection(Action):
    environment: Environment
    version_no: PositiveInt


class SavedTask(Selection):
    kind: Literal["saved"]
    scenario_ids: list[Scenario] = Field(min_length=1)
    test_sha: Sha

    @field_validator("scenario_ids")
    @classmethod
    def allowed_set(cls, scenario_ids):
        if len(set(scenario_ids)) != len(scenario_ids):
            raise ValueError("Сценарии набора не должны повторяться.")
        if "chat-reply" in scenario_ids and set(scenario_ids) - {"smoke", "chat-reply"}:
            raise ValueError("Сценарий chat-reply запускается отдельно от набора.")
        return scenario_ids


class TextTask(Selection):
    kind: Literal["text"]
    text: Text


CreateTask = Annotated[SavedTask | TextTask, Field(discriminator="kind")]


class Decision(Action):
    expected_version: PositiveInt


class Answer(Decision):
    action: Literal["answer"]
    text: Text


class Approve(Decision):
    action: Literal["approve"]
    plan_version: PositiveInt


class Revise(Decision):
    action: Literal["revise"]
    plan_version: PositiveInt
    text: Text


class StepDecision(Decision):
    action: Literal["retry", "reconcile", "cancel"]


TaskDecision = Annotated[Answer | Approve | Revise | StepDecision, Field(discriminator="action")]
CancelRun = RetryPublication = Decision


class RepeatRun(Selection):
    expected_version: PositiveInt


class ConfirmPublication(Decision):
    base_sha: Sha
    file_sha256: Digest
    diff_sha256: Digest


class Actor(Model):
    id: str = Field(pattern=r"^prt_[A-Za-z0-9_-]{1,64}$")
    display_name: str = Field(min_length=1, max_length=64)


class Participant(Actor):
    expires_at: AwareDatetime


class Target(Model):
    environment: Environment
    version_no: PositiveInt
    commit_sha: Sha
    base_sha: Sha | None
    release_ref: Annotated[str, Field(pattern=r"^rel_[A-Za-z0-9]{1,60}$")] | None


class Cancellation(Model):
    actor: Actor | None
    at: AwareDatetime
    reason: Literal["user_cancelled", "access_suspended", "access_revoked"]


class Edit(Model):
    action: Literal["answer", "revise"]
    text: Text
    actor: Actor
    at: AwareDatetime = Field(strict=False)
    question: str | None = None
    plan_version: PositiveInt | None = None


class Task(Model):
    id: TaskId
    author: Actor
    created_at: AwareDatetime
    updated_at: AwareDatetime
    version: PositiveInt
    kind: Literal["saved", "text"]
    text: Text | None
    scenario_ids: list[Scenario] | None
    target: Target
    mode: Literal["none", "live", "mock"]
    status: Literal["planning", "needs_input", "awaiting_approval", "generating", "ready", "failed", "cancelled"]
    step: Literal["plan", "research", "generate", "verify", "start"] | None
    question: str | None
    reason: str | None
    plan_version: PositiveInt | None
    test_id: TestId | None
    first_run_id: RunId | None
    cancel: Cancellation | None
    history: list[Edit]


class Criterion(Model):
    id: str
    source: Literal["text", "answer", "catalog"]
    requirement: str
    precondition: str
    action: str
    expected: str
    scope: str


class Check(Model):
    scenario_id: Scenario
    selection: Literal["required", "excluded"]
    reason: str
    has_test: bool


class Checks(Model):
    checks: list[Check]

    @field_validator("checks")
    @classmethod
    def unique_scenarios(cls, checks):
        if len({item.scenario_id for item in checks}) != len(checks):
            raise ValueError("Сценарии плана не должны повторяться.")
        return checks


class Plan(Checks):
    task_id: TaskId
    version: PositiveInt
    created_at: AwareDatetime
    status: Literal["proposed", "approved", "superseded"]
    approved_by: Actor | None
    approved_at: AwareDatetime | None
    target: Target
    test_sha: Sha
    rules_sha: Sha
    diff_known: bool
    criteria: list[Criterion] = Field(min_length=1)
    data: dict[str, str]
    blocks_if_missing: list[Scenario]
    answer_quality_caveat: str | None


class Assertion(Model):
    assertion_id: str
    criterion_id: str
    step: PositiveInt
    condition: str


Value = str | bool | list[str] | None


class Discrepancy(Model):
    step: PositiveInt
    assertion_id: str
    criterion_id: str | None
    expected_source: Literal["plan", "criterion", "api"] | None
    expected: Value
    observed: Value
    truncated: bool


class Test(Model):
    id: TestId
    task_id: TaskId
    plan_version: PositiveInt
    scenario_id: Scenario
    created_at: AwareDatetime
    status: Literal["generated", "verified", "rejected"]
    path: str
    file_sha256: Digest
    assertions: list[Assertion]
    observations: list[Discrepancy]
    structure_ok: bool | None
    review_ok: bool | None
    review_reason: str | None
    checked_at: AwareDatetime | None


class Observation(Model):
    at: AwareDatetime = Field(strict=False)
    phase: Literal["before", "during", "after"]
    commit: Sha | None
    instance: str | None
    error: str | None


class Run(Model):
    id: RunId
    task_id: TaskId
    test_id: TestId
    plan_version: PositiveInt
    source_run_id: RunId | None
    initiator: Actor
    created_at: AwareDatetime
    started_at: AwareDatetime | None
    finished_at: AwareDatetime | None
    version: PositiveInt
    status: Literal["queued", "waiting_environment", "running", "finished", "cancelled"]
    cancel: Cancellation | None
    target: Target
    test_sha: Sha
    file_sha256: Digest
    image: str | None
    playwright: str | None
    chromium: str | None
    observations: list[Observation]
    conclusion: Literal["stale", "blocked", "fail", "pass"] | None
    reasons: list[str]


class Attempt(Model):
    id: AttemptId
    run_id: RunId
    scenario_id: Scenario
    number: Literal[1, 2]
    status: Literal["running", "finished", "cancelled"]
    result: Literal["stale", "blocked", "failed", "passed"] | None
    started_at: AwareDatetime
    finished_at: AwareDatetime | None
    duration_ms: int | None
    assertion_id: str | None
    expected: str | None
    actual: str | None
    category: Literal["assertion", "environment", "test", "unknown"] | None
    reasons: list[str]
    steps: list[str]


ScenarioOutcome = Literal["passed", "failed", "blocked", "stale", "skipped", "missing"]


class ScenarioResult(Model):
    scenario_id: Scenario
    result: ScenarioOutcome
    category: Literal["product", "test", "environment", "unknown"] | None
    flaky: bool
    reasons: list[str]


class Evidence(Model):
    id: FileId
    run_id: RunId
    attempt_id: AttemptId
    kind: Literal["attempt", "report", "screenshot", "trace", "video"]
    title: str | None
    size_bytes: int | None
    sha256: Digest | None
    created_at: AwareDatetime
    available_at: AwareDatetime | None
    expires_at: AwareDatetime | None
    status: Literal["pending", "available", "withheld", "expired"]
    reason: Literal["missing", "corrupt", "unsafe", "too_large", "expired"] | None


class Call(Model):
    model: str
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: float | None
    outcome: Literal["ok", "failed", "unknown"]


class ChatCall(Model):
    attempt_id: AttemptId
    model: str | None
    sent: Literal[0, 1] | None
    response_ms: int | None
    cost_usd: float | None


class Usage(Model):
    calls: list[Call]
    cost_usd: float | None
    chat: list[ChatCall] | None


class Timing(Model):
    queue_ms: int | None
    generation_ms: int | None
    execution_ms: int | None
    human_wait_ms: int | None


class Failure(Model):
    scenario_id: Scenario
    attempt_id: AttemptId
    number: Literal[1, 2]
    cause: Literal["product", "test", "environment", "unknown"] | None
    step: PositiveInt | None


class Analysis(Model):
    human_review: bool
    failures: list[Failure]
    explanation_state: Literal["none", "pending", "ready", "failed"]
    explanation_reason: Annotated[str, Field(pattern=r"^[a-z][a-z_]{0,63}$")] | None


class AgentRun(Model):
    id: AgentRunId
    task_id: TaskId
    plan_version: PositiveInt
    run_id: RunId | None
    kind: Literal["planner", "generator", "healer"]
    provider: Literal["anthropic", "openai"]
    model: str
    fallback_of: AgentRunId | None
    status: Literal["waiting", "running", "finished", "cancelled"]
    outcome: Literal["done", "unchanged", "rejected", "failed", "provider_error", "timeout", "interrupted"] | None
    reason: str | None
    created_at: AwareDatetime
    started_at: AwareDatetime | None
    finished_at: AwareDatetime | None
    turns: int | None
    cost_usd: float | None
    plan_md: str | None
    test_id: TestId | None
    diff: str | None
    summary: str | None
    next_run_id: RunId | None


class Report(Model):
    run_id: RunId
    heal: AgentRun | None
    attempts: list[Attempt]
    results: list[ScenarioResult]
    files: list[Evidence]
    explanation: Annotated[str, Field(min_length=1, max_length=500)] | None
    analysis: Analysis
    usage: Usage
    timing: Timing


class Preview(Model):
    run_id: RunId
    base_sha: Sha
    file_sha256: Digest
    path: str
    diff_sha256: Digest | None
    diff: str | None
    commit_sha: Sha | None
    commit_message: str | None
    pr_title: str | None
    pr_body: str | None
    existing_url: str | None


class Publication(Model):
    id: PublicationId
    version: PositiveInt
    task_id: TaskId
    run_id: RunId
    initiator: Actor
    created_at: AwareDatetime
    updated_at: AwareDatetime
    status: Literal["requested", "opened", "failed", "unknown", "cancelled"]
    preview: Preview
    branch: str
    report_url: str
    pr_url: str | None
    pr_status: Literal["draft", "open", "closed", "merged"] | None
    ci_status: Literal["pending", "passed", "failed"] | None
    reason: str | None


class EnvironmentStatus(Model):
    environment: Environment
    target: Target | None
    commit: Sha | None
    instance: str | None
    checked_at: AwareDatetime | None
    status: Literal["ready", "unregistered", "mismatch", "unavailable"]


class QueueItem(Model):
    kind: Literal["research", "run", "release", "rollback"]
    object_id: str
    initiator: str
    waiting_for: Literal["browser", "stage"]


class Holder(QueueItem):
    waiting_for: None


class LatestResult(Model):
    environment: Environment
    task_id: TaskId
    run_id: RunId
    finished_at: AwareDatetime = Field(strict=False)
    result: ScenarioOutcome


class Saved(Checks):
    scenario_id: Scenario
    title: str
    test_sha: Sha
    file_sha256: Digest
    latest: list[LatestResult]


class Example(Model):
    text: Text
    environment: Environment


class Comparison(Model):
    left_run_id: RunId
    right_run_id: RunId


class Coverage(Model):
    catalog_sha: Sha
    verified: int
    total: int


class Remaining(Model):
    participant_remaining: int | None
    total_remaining: int | None


class Limits(Model):
    paid_allowed: bool
    resets_at: AwareDatetime
    tasks: Remaining
    chat_reply: Remaining


class Overview(Model):
    last_event_id: int = Field(ge=0)
    environments: list[EnvironmentStatus]
    runner: Literal["idle", "busy", "offline"]
    queue: list[QueueItem]
    stage_holder: Holder | None
    saved: list[Saved]
    examples: list[Example]
    comparison: Comparison | None
    coverage: Coverage | None
    limits: Limits | None


class Event(Model):
    event_id: PositiveInt
    seq: PositiveInt
    task_id: TaskId
    at: AwareDatetime
    type: Literal[
        "task_created", "task_changed", "plan_changed", "test_changed", "run_created", "run_changed",
        "cancel_requested", "attempt_changed", "file_changed", "report_updated", "preview_changed",
        "publication_changed", "agent_changed",
    ]
    object_id: str
    status: str | None
    actor: Actor | None
    detail: str


class ApiError(Model):
    code: str
    message: str
    retryable: bool
    operation_id: str = Field(pattern=r"^op_[0-9a-f]{32}$")
