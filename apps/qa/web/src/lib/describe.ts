import type { EnvironmentName, EnvironmentState, Overview, Run, StageRequest } from '@/api/types'
import { CANCEL_REASON, ENVIRONMENT_STATUS, QUEUE_KIND, shortSha } from '@/lib/labels'

export function environmentLabel(state: EnvironmentState): string {
  const version = state.target ? `версия ${state.target.version_no}, ${shortSha(state.target.commit_sha)}` : 'версия не зарегистрирована'
  return `${state.environment}: ${version}. ${ENVIRONMENT_STATUS[state.status]}`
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

export function waitingReason(run: Run, overview: Overview | null): string | null {
  if (run.status !== 'queued' && run.status !== 'waiting_environment') return null
  const index = overview?.queue.findIndex((item) => item.kind === 'run' && item.object_id === run.id) ?? -1
  const position = index >= 0 ? ` Место в очереди: ${index + 1}.` : ''
  const holder = overview?.stage_holder
  if (run.status === 'waiting_environment' || overview?.queue[index]?.waiting_for === 'stage') {
    return holder
      ? `Ждёт доступа к stage. Сейчас stage занят: ${describeRequest(holder)}.${position}`
      : `Ждёт доступа к stage.${position}`
  }
  return `Ждёт свободный браузер.${position}`
}

export function cancelReason(reason: string): string {
  return CANCEL_REASON[reason] ?? reason
}
