import { describe, expect, it } from 'vitest'
import {
  CONCLUSIONS,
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
  type CreateSavedTask,
  type EnvironmentState,
  type Overview,
  type Participant,
  type QaEvent,
  type RepeatRun,
  type Run,
  type StageRequest,
  type Target,
  type Task,
} from '@/api/types'
import { examples } from '@/test/fake-api'

type Keys<T> = { [K in keyof Required<T>]: true }

const ACTOR: Keys<Actor> = { id: true, display_name: true }
const PARTICIPANT: Keys<Participant> = { ...ACTOR, expires_at: true }
const TARGET: Keys<Target> = { environment: true, version_no: true, commit_sha: true, base_sha: true, release_ref: true }
const TASK: Keys<Task> = {
  id: true, author: true, created_at: true, updated_at: true, version: true, kind: true, text: true,
  scenario_id: true, target: true, mode: true, status: true, step: true, question: true, reason: true,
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
const EVENT: Keys<QaEvent> = {
  event_id: true, seq: true, task_id: true, at: true, type: true, object_id: true, status: true, actor: true, detail: true,
}
const API_ERROR: Keys<ApiError> = { code: true, message: true, retryable: true, operation_id: true }
const KEYED = { idempotency_key: true }
const CREATE_SAVED: Keys<CreateSavedTask> = { kind: true, environment: true, version_no: true, scenario_id: true, test_sha: true }
const REPEAT: Keys<RepeatRun> = { expected_version: true, environment: true, version_no: true }
const CANCEL: Keys<CancelRun> = { expected_version: true }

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
    }
  })

  it('Event', () => {
    const events = all('Event') as QaEvent[]
    expect(new Set(events.map((event) => event.type))).toEqual(new Set(EVENT_TYPES))
    for (const event of events) {
      expectKeys(event, EVENT)
      expectActor(event.actor)
    }
  })

  it('ApiError', () => {
    for (const item of all('ApiError')) expectKeys(item, API_ERROR)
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
