import type { Attempt, EnvironmentName, EnvironmentState, Overview, QueueKind, Report, Run, StageRequest, Task } from '@/api/types'
import { ENVIRONMENT_STATUS, REASON, QUEUE_KIND, shortSha } from '@/lib/labels'

export function environmentLabel(state: EnvironmentState): string {
  const version = state.target ? `версия ${state.target.version_no}, ${shortSha(state.target.commit_sha)}` : 'версия не зарегистрирована'
  const detail = state.status === 'ready' ? version : ENVIRONMENT_STATUS[state.status]
  return `${state.environment}: ${detail}`
}

export function readyTarget(environments: EnvironmentState[], name: EnvironmentName | '') {
  const state = environments.find((item) => item.environment === name)
  return state?.status === 'ready' ? state.target : null
}

export function describeRequest(request: StageRequest): string {
  const waiting =
    request.waiting_for === 'stage' ? ', ждёт доступа к stage' : request.waiting_for === 'browser' ? ', ждёт браузер' : ''
  return `${QUEUE_KIND[request.kind]} ${request.object_id}, ${request.initiator}${waiting}`
}

const REQUESTS: Record<string, string> = { one: 'обращение', few: 'обращения', many: 'обращений', other: 'обращения' }
const SCENARIOS: Record<string, string> = { one: 'сценарий', few: 'сценария', many: 'сценариев', other: 'сценария' }
const rules = new Intl.PluralRules('ru-RU')

export const scenarioCount = (count: number) => `${count} ${SCENARIOS[rules.select(count)]}`

export function stageBusy(overview: Pick<Overview, 'stage_holder' | 'queue'>): string | null {
  const { stage_holder, queue } = overview
  if (!stage_holder) return null
  return `${describeRequest(stage_holder)}. В очереди ${queue.length} ${REQUESTS[rules.select(queue.length)]}. Новая проверка встанет в очередь.`
}

function stageWait(overview: Overview | null, kind: QueueKind, id: string, stage: boolean, subject: string): string {
  const index = overview?.queue.findIndex((item) => item.kind === kind && item.object_id === id) ?? -1
  const position = index >= 0 ? ` Место в очереди: ${index + 1}.` : ''
  const holder = overview?.stage_holder
  if (stage || overview?.queue[index]?.waiting_for === 'stage') {
    return holder
      ? `${subject} доступа к stage. Сейчас stage занят: ${describeRequest(holder)}.${position}`
      : `${subject} доступа к stage.${position}`
  }
  return `${subject} свободный браузер.${position}`
}

export function waitingReason(run: Run, overview: Overview | null): string | null {
  if (run.status !== 'queued' && run.status !== 'waiting_environment') return null
  return stageWait(overview, 'run', run.id, run.status === 'waiting_environment', 'Ждёт')
}

export function researchWaiting(task: Task, overview: Overview | null): string | null {
  if (task.status !== 'generating' || task.cancel || task.target.environment !== 'stage') return null
  if (task.step !== 'research' && task.step !== 'generate') return null
  if (!overview?.queue.some((item) => item.kind === 'research' && item.object_id === task.id)) return null
  return stageWait(overview, 'research', task.id, false, task.step === 'research' ? 'Исследование ждёт' : 'Создание файла ждёт')
}

export function reasonText(reason: string): string {
  return REASON[reason] ?? reason
}

export function attemptFailure(report: Report, attempt: Attempt) {
  return report.analysis?.failures.find((item) => item.attempt_id === attempt.id
    && item.scenario_id === attempt.scenario_id && item.number === attempt.number)
}
