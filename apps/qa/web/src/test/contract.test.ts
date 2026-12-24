import { describe, expect, it } from 'vitest'
import {
  AGENT_KINDS,
  AGENT_OUTCOMES,
  AGENT_STATUSES,
  type AgentRun,
  ATTEMPT_CATEGORIES,
  ATTEMPT_RESULTS,
  ATTEMPT_STATUSES,
  CALL_OUTCOMES,
  CONCLUSIONS,
  EVIDENCE_KINDS,
  EVIDENCE_REASONS,
  EVIDENCE_STATUSES,
  SCENARIO_CATEGORIES,
  SCENARIO_RESULTS,
  EXPLANATION_STATES,
  type Analysis,
  type Attempt,
  type ChatCall,
  type Evidence,
  type Failure,
  type ModelCall,
  type Report,
  type ScenarioResult,
  type Timing,
  type Usage,
  ENVIRONMENTS,
  ENVIRONMENT_STATUSES,
  EVENT_TYPES,
  QUEUE_KINDS,
  RUNNER_STATES,
  RUN_STATUSES,
  TASK_ACTIONS,
  TASK_STATUSES,
  TASK_STEPS,
  type Actor,
  type ApiError,
  type CancelRun,
  type ConfirmPublication,
  type CreateSavedTask,
  type EnvironmentState,
  type LatestResult,
  type Overview,
  type Participant,
  type Preview,
  type Publication,
  type QaEvent,
  type RepeatRun,
  type Run,
  type SavedScenario,
  type StageRequest,
  type Target,
  type Task,
} from '@/api/types'
import { examples } from '@/test/fake-api'
import { sampleAgents } from '../../scripts/mock-agents.ts'
import { emptyReport, sampleReport } from '../../scripts/mock-reports.ts'

type Keys<T> = { [K in keyof Required<T>]: true }

const ACTOR: Keys<Actor> = { id: true, display_name: true }
const PARTICIPANT: Keys<Participant> = { ...ACTOR, expires_at: true }
const TARGET: Keys<Target> = { environment: true, version_no: true, commit_sha: true, base_sha: true, release_ref: true }
const TASK: Keys<Task> = {
  id: true, author: true, created_at: true, updated_at: true, version: true, kind: true, text: true,
  scenario_ids: true, target: true, mode: true, status: true, step: true, question: true, reason: true,
  plan_version: true, test_id: true, first_run_id: true, cancel: true, history: true,
}
const RUN: Keys<Run> = {
  id: true, task_id: true, test_id: true, plan_version: true, source_run_id: true, initiator: true,
  created_at: true, started_at: true, finished_at: true, version: true, status: true, cancel: true,
  target: true, test_sha: true, file_sha256: true, image: true, playwright: true, chromium: true,
  observations: true, conclusion: true, reasons: true,
}
const ENVIRONMENT: Keys<EnvironmentState> = {
  environment: true, target: true, commit: true, instance: true, checked_at: true, status: true,
}
const REQUEST: Keys<StageRequest> = { kind: true, object_id: true, initiator: true, waiting_for: true }
const OVERVIEW: Keys<Overview> = {
  last_event_id: true, environments: true, runner: true, queue: true, stage_holder: true, saved: true, examples: true,
  comparison: true, coverage: true, limits: true,
}
const SAVED: Keys<SavedScenario> = {
  scenario_id: true, title: true, test_sha: true, file_sha256: true, checks: true, latest: true,
}
const LATEST: Keys<LatestResult> = { environment: true, task_id: true, run_id: true, finished_at: true, result: true }
const EVENT: Keys<QaEvent> = {
  event_id: true, seq: true, task_id: true, at: true, type: true, object_id: true, status: true, actor: true, detail: true,
}
const ATTEMPT: Keys<Attempt> = {
  id: true, run_id: true, scenario_id: true, number: true, status: true, result: true, started_at: true,
  finished_at: true, duration_ms: true, assertion_id: true, expected: true, actual: true, category: true,
  reasons: true, steps: true,
}
const SCENARIO_RESULT: Keys<ScenarioResult> = { scenario_id: true, result: true, category: true, flaky: true, reasons: true }
const EVIDENCE: Keys<Evidence> = {
  id: true, run_id: true, attempt_id: true, kind: true, title: true, size_bytes: true, sha256: true, created_at: true,
  available_at: true, expires_at: true, status: true, reason: true,
}
const CALL: Keys<ModelCall> = { model: true, input_tokens: true, output_tokens: true, cost_usd: true, outcome: true }
const CHAT: Keys<ChatCall> = { attempt_id: true, model: true, sent: true, response_ms: true, cost_usd: true }
const USAGE: Keys<Usage> = { calls: true, cost_usd: true, chat: true }
const TIMING: Keys<Timing> = { queue_ms: true, generation_ms: true, execution_ms: true, human_wait_ms: true }
const FAILURE: Keys<Failure> = { scenario_id: true, attempt_id: true, number: true, cause: true, step: true }
const ANALYSIS: Keys<Analysis> = { human_review: true, failures: true, explanation_state: true, explanation_reason: true }
const REPORT: Keys<Report> = {
  run_id: true, attempts: true, results: true, files: true, explanation: true, analysis: true, usage: true, timing: true,
  heal: true,
}
const AGENT_RUN: Keys<AgentRun> = {
  id: true, task_id: true, plan_version: true, run_id: true, kind: true, provider: true, model: true, fallback_of: true,
  status: true, outcome: true, reason: true, created_at: true, started_at: true, finished_at: true, turns: true, cost_usd: true,
  plan_md: true, test_id: true, diff: true, summary: true, next_run_id: true,
}
const API_ERROR: Keys<ApiError> = { code: true, message: true, retryable: true, operation_id: true }
const KEYED = { idempotency_key: true }
const CREATE_SAVED: Keys<CreateSavedTask> = { kind: true, environment: true, version_no: true, scenario_ids: true, test_sha: true }
const REPEAT: Keys<RepeatRun> = { expected_version: true, environment: true, version_no: true }
const CANCEL: Keys<CancelRun> = { expected_version: true }
const PREVIEW: Keys<Preview> = {
  run_id: true, base_sha: true, file_sha256: true, path: true, diff_sha256: true, diff: true, commit_sha: true,
  commit_message: true, pr_title: true, pr_body: true, existing_url: true,
}
const PUBLICATION: Keys<Publication> = {
  id: true, version: true, task_id: true, run_id: true, initiator: true, created_at: true, updated_at: true,
  status: true, preview: true, branch: true, report_url: true, pr_url: true, pr_status: true, ci_status: true, reason: true,
}
const CONFIRM: Keys<ConfirmPublication> = { expected_version: true, base_sha: true, file_sha256: true, diff_sha256: true }

const keysOf = (value: object) => Object.keys(value).sort()
const expectKeys = (value: object, keys: object) => expect(keysOf(value)).toEqual(keysOf(keys))
const all = (name: string) => [...(examples[name] ?? []), ...(examples[`${name}[]`] ?? []).flat()]

function expectTarget(target: Target) {
  expectKeys(target, TARGET)
  expect(ENVIRONMENTS).toContain(target.environment)
}

function expectActor(actor: Actor | null) {
  if (actor) expectKeys(actor, ACTOR)
}

describe('типы панели и примеры contracts/api.md', () => {
  it('Participant', () => {
    for (const item of all('Participant')) expectKeys(item, PARTICIPANT)
  })

  it('Task', () => {
    const tasks = all('Task') as Task[]
    expect(tasks.length).toBeGreaterThan(0)
    for (const task of tasks) {
      expectKeys(task, TASK)
      expectActor(task.author)
      expectTarget(task.target)
      expect(TASK_STATUSES).toContain(task.status)
      if (task.step !== null) expect(TASK_STEPS).toContain(task.step)
    }
  })

  it('Run', () => {
    const runs = all('Run') as Run[]
    expect(runs.length).toBeGreaterThan(0)
    for (const run of runs) {
      expectKeys(run, RUN)
      expectActor(run.initiator)
      expectActor(run.cancel?.actor ?? null)
      expectTarget(run.target)
      expect(RUN_STATUSES).toContain(run.status)
      if (run.conclusion !== null) expect(CONCLUSIONS).toContain(run.conclusion)
    }
  })

  it('Overview', () => {
    for (const overview of all('Overview') as Overview[]) {
      expectKeys(overview, OVERVIEW)
      expect(RUNNER_STATES).toContain(overview.runner)
      for (const item of overview.environments) {
        expectKeys(item, ENVIRONMENT)
        expect(ENVIRONMENT_STATUSES).toContain(item.status)
        if (item.target) expectTarget(item.target)
      }
      for (const item of [...overview.queue, ...(overview.stage_holder ? [overview.stage_holder] : [])]) {
        expectKeys(item, REQUEST)
        expect(QUEUE_KINDS).toContain(item.kind)
      }
      for (const item of overview.saved) expectKeys(item, SAVED)
    }
    const latest = all('LatestResult') as LatestResult[]
    expect(latest.length).toBeGreaterThan(0)
    for (const item of latest) {
      expectKeys(item, LATEST)
      expect(ENVIRONMENTS).toContain(item.environment)
      expect(SCENARIO_RESULTS).toContain(item.result)
    }
  })

  it('Event', () => {
    const events = all('Event') as QaEvent[]
    expect(new Set(['agent_changed', ...events.map((event) => event.type)])).toEqual(new Set(EVENT_TYPES))
    for (const event of events) {
      expectKeys(event, EVENT)
      expectActor(event.actor)
    }
  })

  it('связывает разбор с записанной попыткой и шагом, различает все состояния пояснения', () => {
    const reports = [...all('Report'), sampleReport(examples), emptyReport('run_9')] as Report[]
    const analyses = [...all('Analysis'), ...reports.map((report) => report.analysis)] as Analysis[]
    expect(new Set(analyses.map((entry) => entry.explanation_state))).toEqual(new Set(EXPLANATION_STATES))
    for (const analysis of analyses) {
      expectKeys(analysis, ANALYSIS)
      expect(analysis.explanation_reason !== null).toBe(analysis.explanation_state === 'failed')
      for (const failure of analysis.failures) {
        expectKeys(failure, FAILURE)
        if (failure.cause !== null) expect(SCENARIO_CATEGORIES).toContain(failure.cause)
      }
    }
    for (const report of reports) {
      expect(report.explanation !== null).toBe(report.analysis.explanation_state === 'ready')
      for (const failure of report.analysis.failures) {
        const attempt = report.attempts.find((item) => item.id === failure.attempt_id)
        expect(attempt).toMatchObject({ scenario_id: failure.scenario_id, number: failure.number })
        if (failure.step !== null) expect(attempt?.steps[failure.step - 1]).toContain(` ${attempt?.assertion_id} `)
      }
    }
  })

  it('Report, Attempt, ScenarioResult, Evidence', () => {
    const reports = all('Report') as Report[]
    expect(reports.length).toBeGreaterThan(0)
    const attempts = [...all('Attempt'), ...reports.flatMap((report) => report.attempts)] as Attempt[]
    const results = [...all('ScenarioResult'), ...reports.flatMap((report) => report.results)] as ScenarioResult[]
    const files = [...all('Evidence'), ...reports.flatMap((report) => report.files)] as Evidence[]
    expect(attempts.length).toBeGreaterThan(5)
    expect(results.length).toBeGreaterThan(1)
    expect(files.length).toBeGreaterThan(1)
    for (const report of reports) {
      expectKeys({ heal: null, ...report }, REPORT)
      expectKeys(report.usage, USAGE)
      expectKeys(report.timing, TIMING)
      for (const call of report.usage.calls) {
        expectKeys(call, CALL)
        expect(CALL_OUTCOMES).toContain(call.outcome)
      }
      for (const call of report.usage.chat ?? []) expectKeys(call, CHAT)
    }
    for (const attempt of attempts) {
      expectKeys(attempt, ATTEMPT)
      expect(ATTEMPT_STATUSES).toContain(attempt.status)
      if (attempt.result !== null) expect(ATTEMPT_RESULTS).toContain(attempt.result)
      if (attempt.category !== null) expect(ATTEMPT_CATEGORIES).toContain(attempt.category)
    }
    for (const result of results) {
      expectKeys(result, SCENARIO_RESULT)
      expect(SCENARIO_RESULTS).toContain(result.result)
      if (result.category !== null) expect(SCENARIO_CATEGORIES).toContain(result.category)
    }
    for (const file of files) {
      expectKeys(file, EVIDENCE)
      expect(EVIDENCE_KINDS).toContain(file.kind)
      expect(EVIDENCE_STATUSES).toContain(file.status)
      if (file.reason !== null) expect(EVIDENCE_REASONS).toContain(file.reason)
    }
  })

  it('отчёты подменённого API имеют ту же форму', () => {
    for (const report of [sampleReport(examples), emptyReport('run_9')] as Report[]) {
      expectKeys(report, REPORT)
      expectKeys(report.usage, USAGE)
      expectKeys(report.timing, TIMING)
      for (const attempt of report.attempts) expectKeys(attempt, ATTEMPT)
      for (const result of report.results) expectKeys(result, SCENARIO_RESULT)
      for (const file of report.files) {
        expectKeys(file, EVIDENCE)
        expect(EVIDENCE_STATUSES).toContain(file.status)
      }
      for (const call of report.usage.calls) expectKeys(call, CALL)
    }
  })

  it('запуски агентов подменённого API имеют форму AgentRun', () => {
    const { agents, reports } = sampleAgents(examples)
    expect(agents.length).toBeGreaterThan(0)
    for (const run of agents as AgentRun[]) {
      expectKeys(run, AGENT_RUN)
      expect(AGENT_KINDS).toContain(run.kind)
      expect(AGENT_STATUSES).toContain(run.status)
      expect(run.outcome !== null).toBe(run.status === 'finished')
      if (run.outcome !== null) expect(AGENT_OUTCOMES).toContain(run.outcome)
      expect(run.plan_md !== null).toBe(run.kind === 'planner' && run.outcome === 'done')
      expect(run.next_run_id !== null).toBe(run.kind === 'healer' && run.outcome === 'done')
    }
    for (const report of reports.values()) expectKeys(report, REPORT)
  })

  it('ApiError', () => {
    for (const item of all('ApiError')) expectKeys(item, API_ERROR)
  })

  it('Preview, Publication и ConfirmPublication', () => {
    for (const item of all('Preview')) expectKeys(item, PREVIEW)
    for (const item of all('Publication') as Publication[]) {
      expectKeys(item, PUBLICATION)
      expectKeys(item.preview, PREVIEW)
      expectActor(item.initiator)
    }
    for (const item of all('ConfirmPublication')) expectKeys(item, { ...CONFIRM, ...KEYED })
  })

  it('тела запросов панели', () => {
    const saved = all('CreateTask').filter((item) => item.kind === 'saved')
    expect(saved.length).toBeGreaterThan(0)
    for (const item of saved) expectKeys(item, { ...CREATE_SAVED, ...KEYED })
    for (const item of all('RepeatRun')) expectKeys(item, { ...REPEAT, ...KEYED })
    for (const item of all('CancelRun')) expectKeys(item, { ...CANCEL, ...KEYED })
    const cancel = all('TaskDecision').filter((item) => item.action === 'cancel')
    expect(cancel.length).toBe(1)
    for (const item of cancel) expectKeys(item, { action: true, expected_version: true, ...KEYED })
    for (const item of all('TaskDecision')) expect(TASK_ACTIONS).toContain(item.action)
  })
})

describe('рабочий код панели', () => {
  it('не импортирует тестовые данные', () => {
    const sources = import.meta.glob<string>(['../**/*.{ts,tsx}', '!../test/**', '!../mocks/**'], {
      query: '?raw',
      import: 'default',
      eager: true,
    })
    expect(Object.keys(sources)).toContain('../App.tsx')
    const offenders = Object.entries(sources)
      .filter(([, source]) => /mocks|contract-examples/.test(source))
      .map(([path]) => path)
    expect(offenders).toEqual([])
  })
})
