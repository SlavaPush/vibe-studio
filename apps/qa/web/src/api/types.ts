export const ENVIRONMENTS = ['stage', 'prod'] as const
export type EnvironmentName = (typeof ENVIRONMENTS)[number]

export const ENVIRONMENT_STATUSES = ['ready', 'unregistered', 'mismatch', 'unavailable'] as const
export type EnvironmentStatus = (typeof ENVIRONMENT_STATUSES)[number]

export const RUNNER_STATES = ['idle', 'busy', 'offline'] as const
export type RunnerState = (typeof RUNNER_STATES)[number]

export const QUEUE_KINDS = ['research', 'run', 'release', 'rollback'] as const
export type QueueKind = (typeof QUEUE_KINDS)[number]

export const TASK_STATUSES = [
  'planning',
  'needs_input',
  'awaiting_approval',
  'generating',
  'ready',
  'failed',
  'cancelled',
] as const
export type TaskStatus = (typeof TASK_STATUSES)[number]

export const TASK_STEPS = ['plan', 'research', 'generate', 'verify', 'start'] as const
export type TaskStep = (typeof TASK_STEPS)[number]

export const RUN_STATUSES = ['queued', 'waiting_environment', 'running', 'finished', 'cancelled'] as const
export type RunStatus = (typeof RUN_STATUSES)[number]

export const CONCLUSIONS = ['stale', 'blocked', 'fail', 'pass'] as const
export type Conclusion = (typeof CONCLUSIONS)[number]

export const EVENT_TYPES = [
  'task_created',
  'task_changed',
  'plan_changed',
  'test_changed',
  'agent_changed',
  'run_created',
  'run_changed',
  'cancel_requested',
  'attempt_changed',
  'file_changed',
  'report_updated',
  'preview_changed',
  'publication_changed',
] as const
export type EventType = (typeof EVENT_TYPES)[number]

export const TASK_ACTIONS = ['answer', 'revise', 'approve', 'retry', 'reconcile', 'cancel'] as const
export type TaskAction = (typeof TASK_ACTIONS)[number]

export interface Actor {
  id: string
  display_name: string
}

export interface Participant extends Actor {
  expires_at: string
}

export interface SessionRequest {
  login: string
  password: string
}

export interface Target {
  environment: EnvironmentName
  version_no: number
  commit_sha: string
  base_sha: string | null
  release_ref: string | null
}

export interface Cancellation {
  actor: Actor | null
  at: string
  reason: string
}

export interface HistoryEntry {
  action: 'answer' | 'revise'
  text: string
  actor: Actor
  at: string
  question: string | null
  plan_version: number | null
}

export interface Task {
  id: string
  author: Actor
  created_at: string
  updated_at: string
  version: number
  kind: 'text' | 'saved'
  text: string | null
  scenario_ids: string[] | null
  target: Target
  mode: 'live' | 'mock' | 'none'
  status: TaskStatus
  step: TaskStep | null
  question: string | null
  reason: string | null
  plan_version: number | null
  test_id: string | null
  first_run_id: string | null
  cancel: Cancellation | null
  history: HistoryEntry[]
}

export interface Observation {
  at: string
  phase: 'before' | 'during' | 'after'
  commit: string | null
  instance: string | null
  error: string | null
}

export interface Run {
  id: string
  task_id: string
  test_id: string
  plan_version: number
  source_run_id: string | null
  initiator: Actor
  created_at: string
  started_at: string | null
  finished_at: string | null
  version: number
  status: RunStatus
  cancel: Cancellation | null
  target: Target
  test_sha: string
  file_sha256: string
  image: string | null
  playwright: string | null
  chromium: string | null
  observations: Observation[]
  conclusion: Conclusion | null
  reasons: string[]
}

export interface EnvironmentState {
  environment: EnvironmentName
  target: Target | null
  commit: string | null
  instance: string | null
  checked_at: string | null
  status: EnvironmentStatus
}

export interface StageRequest {
  kind: QueueKind
  object_id: string
  initiator: string
  waiting_for: 'browser' | 'stage' | null
}

export interface Check {
  scenario_id: string
  selection: 'required' | 'excluded'
  reason: string
  has_test: boolean
}

export interface LatestResult {
  environment: EnvironmentName
  task_id: string
  run_id: string
  finished_at: string
  result: ScenarioResultValue
}

export interface SavedScenario {
  scenario_id: string
  title: string
  test_sha: string
  file_sha256: string
  checks: Check[]
  latest: LatestResult[]
}

export interface TaskExample {
  text: string
  environment: EnvironmentName
}

export interface Comparison {
  left_run_id: string
  right_run_id: string
}

export interface Coverage {
  catalog_sha: string
  verified: number
  total: number
}

export interface Remaining {
  participant_remaining: number
  total_remaining: number
}

export interface Limits {
  paid_allowed: boolean
  resets_at: string
  chat_reply: Remaining
}

export interface Overview {
  last_event_id: number
  environments: EnvironmentState[]
  runner: RunnerState
  queue: StageRequest[]
  stage_holder: StageRequest | null
  saved: SavedScenario[]
  examples: TaskExample[]
  comparison: Comparison | null
  coverage: Coverage | null
  limits: Limits | null
}

export interface QaEvent {
  event_id: number
  seq: number
  task_id: string
  at: string
  type: EventType
  object_id: string
  status: string | null
  actor: Actor | null
  detail: string
}

export const ATTEMPT_STATUSES = ['running', 'finished', 'cancelled'] as const
export type AttemptStatus = (typeof ATTEMPT_STATUSES)[number]

export const ATTEMPT_RESULTS = ['stale', 'blocked', 'failed', 'passed'] as const
export type AttemptResult = (typeof ATTEMPT_RESULTS)[number]

export const ATTEMPT_CATEGORIES = ['assertion', 'environment', 'test', 'unknown'] as const
export type AttemptCategory = (typeof ATTEMPT_CATEGORIES)[number]

export const SCENARIO_RESULTS = ['passed', 'failed', 'blocked', 'stale', 'skipped', 'missing'] as const
export type ScenarioResultValue = (typeof SCENARIO_RESULTS)[number]

export const SCENARIO_CATEGORIES = ['product', 'test', 'environment', 'unknown'] as const
export type ScenarioCategory = (typeof SCENARIO_CATEGORIES)[number]

export const EVIDENCE_KINDS = ['attempt', 'report', 'screenshot', 'trace', 'video'] as const
export type EvidenceKind = (typeof EVIDENCE_KINDS)[number]

export const EVIDENCE_STATUSES = ['pending', 'available', 'withheld', 'expired'] as const
export type EvidenceStatus = (typeof EVIDENCE_STATUSES)[number]

export const EVIDENCE_REASONS = ['missing', 'corrupt', 'unsafe', 'too_large', 'expired'] as const
export type EvidenceReason = (typeof EVIDENCE_REASONS)[number]

export const CALL_OUTCOMES = ['ok', 'failed', 'unknown'] as const
export type CallOutcome = (typeof CALL_OUTCOMES)[number]

export interface Attempt {
  id: string
  run_id: string
  scenario_id: string
  number: 1 | 2
  status: AttemptStatus
  result: AttemptResult | null
  started_at: string
  finished_at: string | null
  duration_ms: number | null
  assertion_id: string | null
  expected: string | null
  actual: string | null
  category: AttemptCategory | null
  reasons: string[]
  steps: string[]
}

export interface ScenarioResult {
  scenario_id: string
  result: ScenarioResultValue
  category: ScenarioCategory | null
  flaky: boolean
  reasons: string[]
}

export interface Evidence {
  id: string
  run_id: string
  attempt_id: string
  kind: EvidenceKind
  title: string | null
  size_bytes: number | null
  sha256: string | null
  created_at: string
  available_at: string | null
  expires_at: string | null
  status: EvidenceStatus
  reason: EvidenceReason | null
}

export interface ModelCall {
  model: string
  input_tokens: number | null
  output_tokens: number | null
  cost_usd: number | null
  outcome: CallOutcome
}

export interface ChatCall {
  attempt_id: string
  model: string | null
  sent: 0 | 1 | null
  response_ms: number | null
  cost_usd: number | null
}

export interface Usage {
  calls: ModelCall[]
  cost_usd: number | null
  chat: ChatCall[] | null
}

export interface Timing {
  queue_ms: number | null
  generation_ms: number | null
  execution_ms: number | null
  human_wait_ms: number | null
}

export const EXPLANATION_STATES = ['none', 'pending', 'ready', 'failed'] as const

export interface Failure {
  scenario_id: string
  attempt_id: string
  number: Attempt['number']
  cause: ScenarioCategory | null
  step: number | null
}

export interface Analysis {
  human_review: boolean
  failures: Failure[]
  explanation_state: (typeof EXPLANATION_STATES)[number]
  explanation_reason: string | null
}

export const AGENT_KINDS = ['planner', 'generator', 'healer'] as const
export type AgentKind = (typeof AGENT_KINDS)[number]

export const AGENT_STATUSES = ['waiting', 'running', 'finished', 'cancelled'] as const
export type AgentStatus = (typeof AGENT_STATUSES)[number]

export const AGENT_OUTCOMES = ['done', 'unchanged', 'rejected', 'failed', 'provider_error', 'timeout', 'interrupted'] as const
export type AgentOutcome = (typeof AGENT_OUTCOMES)[number]

export interface AgentRun {
  id: string
  task_id: string
  plan_version: number
  run_id: string | null
  kind: AgentKind
  provider: 'anthropic' | 'openai'
  model: string
  fallback_of: string | null
  status: AgentStatus
  outcome: AgentOutcome | null
  reason: string | null
  created_at: string
  started_at: string | null
  finished_at: string | null
  turns: number | null
  cost_usd: number | null
  plan_md: string | null
  test_id: string | null
  diff: string | null
  summary: string | null
  next_run_id: string | null
}

export interface Report {
  run_id: string
  heal?: AgentRun | null
  attempts: Attempt[]
  results: ScenarioResult[]
  files: Evidence[]
  explanation: string | null
  analysis: Analysis
  usage: Usage
  timing: Timing
}

export interface ApiError {
  code: string
  message: string
  retryable: boolean
  operation_id: string
}

export interface CreateSavedTask {
  kind: 'saved'
  environment: EnvironmentName
  version_no: number
  scenario_ids: string[]
  test_sha: string
}

export interface RepeatRun {
  expected_version: number
  environment: EnvironmentName
  version_no: number
}

export interface CancelRun {
  expected_version: number
}

export interface Preview {
  run_id: string
  base_sha: string
  file_sha256: string
  path: string
  diff_sha256: string | null
  diff: string | null
  commit_sha: string | null
  commit_message: string | null
  pr_title: string | null
  pr_body: string | null
  existing_url: string | null
}

export interface Publication {
  id: string
  version: number
  task_id: string
  run_id: string
  initiator: Actor
  created_at: string
  updated_at: string
  status: 'requested' | 'opened' | 'failed' | 'unknown' | 'cancelled'
  preview: Preview
  branch: string
  report_url: string
  pr_url: string | null
  pr_status: 'draft' | 'open' | 'closed' | 'merged' | null
  ci_status: 'pending' | 'passed' | 'failed' | null
  reason: string | null
}

export interface RetryPublication {
  expected_version: number
}

export interface ConfirmPublication extends RetryPublication {
  base_sha: string
  file_sha256: string
  diff_sha256: string
}

export interface CancelTask {
  action: 'cancel'
  expected_version: number
}

export interface CreateTextTask {
  kind: 'text'
  environment: EnvironmentName
  version_no: number
  text: string
}

export type CreateTask = CreateSavedTask | CreateTextTask

export type TaskDecision =
  | CancelTask
  | { action: 'retry' | 'reconcile'; expected_version: number }
  | { action: 'answer'; expected_version: number; text: string }
  | { action: 'approve'; expected_version: number; plan_version: number }
  | { action: 'revise'; expected_version: number; plan_version: number; text: string }

export const PLAN_STATUSES = ['proposed', 'approved', 'superseded'] as const
export type PlanStatus = (typeof PLAN_STATUSES)[number]

export const CRITERION_SOURCES = ['text', 'answer', 'catalog'] as const
export type CriterionSource = (typeof CRITERION_SOURCES)[number]

export interface Criterion {
  id: string
  source: CriterionSource
  requirement: string
  precondition: string
  action: string
  expected: string
  scope: string
}

export interface Plan {
  task_id: string
  version: number
  created_at: string
  status: PlanStatus
  approved_by: Actor | null
  approved_at: string | null
  target: Target
  test_sha: string
  rules_sha: string
  diff_known: boolean
  criteria: Criterion[]
  checks: Check[]
  data: Record<string, string>
  blocks_if_missing: string[]
  answer_quality_caveat: string | null
}

export type TestStatus = 'generated' | 'verified' | 'rejected'
export type ObservedValue = string | boolean | string[] | null

export interface TestAssertion {
  assertion_id: string
  criterion_id: string
  step: number
  condition: string
}

export interface TestObservation {
  step: number
  assertion_id: string
  criterion_id: string | null
  expected_source: 'plan' | 'criterion' | 'api' | null
  expected: ObservedValue
  observed: ObservedValue
  truncated: boolean
}

export interface TestRecord {
  id: string
  task_id: string
  plan_version: number
  scenario_id: string
  created_at: string
  status: TestStatus
  path: string
  file_sha256: string
  assertions: TestAssertion[]
  observations: TestObservation[]
  structure_ok: boolean | null
  review_ok: boolean | null
  review_reason: string | null
  checked_at: string | null
}

export type Keyed<T> = T & { idempotency_key: string }
