export const ROLES = ['participant', 'admin'] as const
export type Role = (typeof ROLES)[number]

export const TASK_STATUSES = [
  'rejected',
  'queued',
  'awaiting_spec_approval',
  'developing',
  'reviewing',
  'awaiting_integration',
  'awaiting_release',
  'deploying',
  'released',
  'failed',
  'cancelled',
  'needs_attention',
] as const
export type TaskStatus = (typeof TASK_STATUSES)[number]

export const SLOT_STATUSES: readonly TaskStatus[] = ['awaiting_spec_approval', 'developing', 'reviewing']

export const FAILURE_KINDS = [
  'checks_failed',
  'pr_rejected',
  'deploy_failed',
  'verify_failed',
  'rolled_back',
  'owner_rejected',
] as const
export type FailureKind = (typeof FAILURE_KINDS)[number]

export const CHANGE_CLASSES = ['frontend_ui', 'backend_api'] as const
export type ChangeClass = (typeof CHANGE_CLASSES)[number]

export const CONTOURS = ['ui', 'server'] as const
export type Contour = (typeof CONTOURS)[number]

export const SLOTS_TOTAL = 3

export const AGENT_ROLES = ['supervisor', 'researcher', 'developer', 'qa', 'critic', 'pr_reviewer'] as const
export type AgentRole = (typeof AGENT_ROLES)[number]

export const TASK_EVENT_TYPES = [
  'task_created',
  'task_rejected',
  'status_changed',
  'role_started',
  'role_finished',
  'tool_called',
  'artifact_ready',
  'decision_required',
  'decision_recorded',
  'check_result',
  'release_candidate',
  'deploy_status',
  'pr_opened',
  'checks_status',
  'pr_closed',
  'operation_unknown',
  'pr_review',
  'merge_started',
  'pr_merged',
  'rollback_status',
  'release_blocked',
  'release_unblocked',
  'external_publish',
  'rework_started',
  'owner_review_requested',
  'owner_review',
  'prod_status',
] as const
export type TaskEventType = (typeof TASK_EVENT_TYPES)[number]

export const TASK_DECISIONS = ['approve_spec', 'cancel', 'retry'] as const
export type TaskDecision = (typeof TASK_DECISIONS)[number]

export const RELEASE_DECISIONS = ['rollback', 'resume_releases'] as const
export type ReleaseDecision = (typeof RELEASE_DECISIONS)[number]

export const RELEASE_KINDS = ['release', 'rollback'] as const
export type ReleaseKind = (typeof RELEASE_KINDS)[number]

export const RELEASE_STATUSES = [
  'pending',
  'deploying',
  'verifying',
  'rolling_back',
  'released',
  'failed',
  'superseded',
  'revoked',
  'rolled_back',
] as const
export type ReleaseStatus = (typeof RELEASE_STATUSES)[number]

export type ProdReleaseStatus = 'deploying' | 'verifying' | 'rolling_back' | 'released' | 'failed' | 'stopped'

export interface ProdRelease {
  id: string
  stage_release_id: string
  task_id: string
  status: ProdReleaseStatus
  commit_sha: string
  previous_sha: string | null
  participant_id: string
  participant_name: string
  created_at: string
  finished_at: string | null
  deploy: DeployResult | null
  verify: VerifyResult | null
  rollback: RollbackResult | null
  reason: string | null
}

export type ProdUnavailableCode =
  | 'not_configured'
  | 'registry_unavailable'
  | 'prod_not_registered'
  | 'prod_url_mismatch'
  | 'prod_release_active'
  | 'stage_release_active'
  | 'stage_release_blocked'
  | 'stage_not_verified'
  | 'render_unavailable'
  | 'render_deploy_active'
  | 'live_deploy_not_found'
  | 'prod_version_mismatch'
  | 'already_released'
  | 'rollback_deploy_not_found'

export interface ProdReleaseState {
  configured: boolean
  configuration_error: string | null
  stage_sha: string | null
  stage_release_id: string | null
  prod_sha: string | null
  live_sha: string | null
  can_release: boolean
  unavailable_code: ProdUnavailableCode | null
  unavailable_reason: string | null
  releases: ProdRelease[]
}

export interface ProdReleaseRequest {
  commit_sha: string
  idempotency_key: string
}

export const RELEASE_ORIGINS = ['task', 'auto_revert', 'resume', 'manual_rollback'] as const
export type ReleaseOrigin = (typeof RELEASE_ORIGINS)[number]

export interface FactorySessionRequest {
  login: string
  password: string
}

export interface Participant {
  id: string
  display_name: string
  role: Role
  expires_at: string
}

export interface SpecSource {
  title: string
  url: string
}

export interface Spec {
  version: number
  spec_hash: string
  summary: string
  acceptance_criteria: string[]
  sources: SpecSource[]
  plan: string[]
}

export interface Usage {
  model_calls: number
  model_calls_limit: number
  input_tokens: number
  output_tokens: number
  cost_usd: number
}

export interface TaskCreate {
  text: string
}

export interface PullRequestCheck {
  name: string
  status: string
  conclusion: string | null
  url: string | null
}

export interface PullRequestChecks {
  head_sha: string
  checks: PullRequestCheck[]
}

export interface PullRequestReviewItem {
  item: string
  ok: boolean
  note: string
}

export interface PullRequestReview {
  id: string
  head_sha: string
  verdict: 'approve' | 'reject'
  reasons: string
  required_changes: string[]
  checklist: PullRequestReviewItem[]
  created_at: string
  owner_summary: string | null
}

export interface OwnerReview {
  state: 'requested' | 'approved' | 'changes_requested'
  head_sha: string
  login: string | null
  comment: string | null
}

export interface Task {
  id: string
  title: string
  text: string
  status: TaskStatus
  owner_id: string
  owner_name: string
  version: number
  created_at: string
  updated_at: string
  rejection_reason: string | null
  spec: Spec | null
  branch: string | null
  base_sha: string | null
  pr_url: string | null
  pr_number: number | null
  head_sha: string | null
  failure_kind: FailureKind | null
  halt_reason: string | null
  checks: PullRequestChecks | null
  pr_review: PullRequestReview | null
  merge_sha: string | null
  merge_pending: boolean
  integration_started: boolean
  changed_files: string[]
  notes: string[]
  fix_cycles: number
  usage: Usage
  rework_count: number
  rework_limit: number
  rework_reason: string | null
  change_class: ChangeClass
  contour: Contour | null
  owner_review: OwnerReview | null
  decisions: DecisionRecord[]
}

export interface TaskEvent {
  event_id: number
  task_id: string
  seq: number
  type: TaskEventType | (string & Record<never, never>)
  timestamp: string
  role: AgentRole | null
  tool: string | null
  artifact: string | null
  payload: Record<string, unknown>
}

export interface CheckResult {
  command: string
  exit_code: number
  duration_ms: number
  artifact_urls: string[]
}

export interface CheckReport {
  task_id: string
  commit_sha: string | null
  spec_hash: string | null
  suite_hash: string | null
  checks: CheckResult[]
}

export interface TaskDecisionRequest {
  decision: TaskDecision
  expected_version: number
  idempotency_key: string
}

export interface ReleaseDecisionRequest {
  decision: ReleaseDecision
  expected_version: number
  idempotency_key: string
  fix_sha?: string
  reason?: string
}

export interface DecisionRecord {
  decision_id: string
  decision: TaskDecision | ReleaseDecision
  participant_id: string
  participant_name: string
  recorded_at: string
}

export interface Decision extends DecisionRecord {
  task_id: string | null
  release_id: string | null
  expected_version: number
  idempotency_key: string
}

export interface DeployResult {
  render_deploy_id: string
  render_status: string
  started_at: string
  finished_at: string | null
  published_sha: string | null
  error: string | null
}

export interface VerifyResult {
  expected_sha: string
  ok: boolean
  fault: boolean
  attempts: number
  health: boolean
  version: string | null
  page_version: string | null
  error: string | null
  checked_at: string
}

export interface RollbackResult {
  target_sha: string
  target_deploy_id: string
  render_deploy_id: string | null
  render_status: string | null
  started_at: string
  finished_at: string | null
  verify: VerifyResult | null
  error: string | null
}

export interface RevertResult {
  status: 'pending' | 'active' | 'needs_attention' | 'merged'
  source: 'auto' | 'resume'
  base_sha: string | null
  head_sha: string | null
  pr_number: number | null
  pr_url: string | null
  checks: PullRequestChecks | null
  fix_sha: string | null
  decision_id: string | null
  candidate_id: string | null
  reason: string | null
  attempt: number
  tree: string | null
  targets?: RevertTarget[]
  contour?: Contour | null
  owner_review?: OwnerReview | null
}

export interface RevertTarget {
  release_id: string
  source: 'verify_failed' | 'rolled_back' | 'checks_failed'
  base_sha: string
  head_sha: string
  merges: string[] | null
  attempt: number | null
  fixed_by: string | null
  resumed: boolean
}

export interface ReleaseQueueState {
  configured: boolean
  configuration_error: string | null
  active_release_id: string | null
  release_blocked_by: string | null
  blocked_reason: string | null
  published_sha: string | null
}

export const MERGE_QUEUE_STATES = ['active', 'merging', 'verifying', 'waiting', 'awaiting_owner'] as const
export type MergeQueueEntryState = (typeof MERGE_QUEUE_STATES)[number]

export interface MergeQueueEntry {
  task_id: string
  state: MergeQueueEntryState
  position: number | null
  wait_reason: string | null
  ready_at: string | null
  base_sha: string | null
  head_sha: string | null
  merge_sha: string | null
}

export interface MergeQueueState {
  slot_task_id: string | null
  release_blocked_by: string | null
  entries: MergeQueueEntry[]
}

export interface ReleaseCandidate {
  id: string
  task_id: string
  kind: ReleaseKind
  status: ReleaseStatus
  version: number
  commit_sha: string
  expected_previous_sha: string
  spec_hash: string
  suite_hash: string
  ci_run_ids: string[]
  pr_url: string | null
  created_at: string
  is_published: boolean
  deploy: DeployResult | null
  pr_review_id: string | null
  e2e: CheckReport | null
  origin: ReleaseOrigin
  origin_decision_id: string | null
  superseded_by: string | null
  blocked_reason: string | null
  verify: VerifyResult | null
  rollback: RollbackResult | null
  revert: RevertResult | null
  reason?: string | null
  decisions: DecisionRecord[]
  stage_state?: StageState | null
  stage_wait?: string | null
  stage_initiator?: string | null
}

export const STAGE_STATES = ['requesting', 'waiting', 'held', 'released'] as const
export type StageState = (typeof STAGE_STATES)[number]

export interface Slots {
  used: number
  total: number
}

export interface ApiError {
  code: string
  message: string
  retryable: boolean
  operation_id: string
}
