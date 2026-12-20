import type {
  Participant,
  ReleaseCandidate,
  ReleaseDecision,
  ReleaseQueueState,
  Task,
  TaskDecision,
  TaskStatus,
} from '@/api/types'
import { STATUS_LABELS, failureLabel } from '@/lib/labels'

export type Permission = { allowed: true } | { allowed: false; reason: string }

export const TASK_DECISION_STATUSES: Record<TaskDecision, readonly TaskStatus[]> = {
  approve_spec: ['awaiting_spec_approval'],
  cancel: [
    'queued',
    'awaiting_spec_approval',
    'developing',
    'reviewing',
    'awaiting_integration',
    'needs_attention',
  ],
  retry: ['failed', 'needs_attention'],
}

const ALLOWED: Permission = { allowed: true }

export const RELEASE_ADMIN_ONLY = 'Откат и возобновление выпуска доступны только администратору.'

export function canAct(participant: Participant, target: Task, action: TaskDecision): Permission
export function canAct(
  participant: Participant,
  target: ReleaseCandidate,
  action: ReleaseDecision,
  queue?: ReleaseQueueState | null,
): Permission
export function canAct(
  participant: Participant,
  target: Task | ReleaseCandidate,
  action: TaskDecision | ReleaseDecision,
  queue?: ReleaseQueueState | null,
): Permission {
  if ('owner_id' in target) {
    const adminRetry =
      action === 'retry' &&
      participant.role === 'admin' &&
      target.status === 'needs_attention' &&
      target.integration_started
    if (participant.id !== target.owner_id && !adminRetry) {
      return { allowed: false, reason: 'Решения по задаче принимает только её заказчик.' }
    }
    if (!TASK_DECISION_STATUSES[action as TaskDecision].includes(target.status)) {
      return { allowed: false, reason: `Недоступно в статусе «${STATUS_LABELS[target.status]}».` }
    }
    if (action === 'approve_spec' && target.spec === null) {
      return { allowed: false, reason: 'Требования ещё не подготовлены.' }
    }
    if (action === 'cancel' && target.merge_sha !== null) {
      return { allowed: false, reason: 'PR задачи уже слит в main: отмена недоступна.' }
    }
    if (action === 'cancel' && target.merge_pending) {
      return { allowed: false, reason: 'Выполняется слияние PR задачи: отмена недоступна.' }
    }
    if (action === 'retry' && target.status === 'failed' && target.failure_kind !== null) {
      return {
        allowed: false,
        reason: `${failureLabel(target)} Повтор недоступен: поставьте новую задачу.`,
      }
    }
    const integration = target.status === 'needs_attention' && target.integration_started
    if (
      action === 'retry' &&
      !integration &&
      target.usage.model_calls >= target.usage.model_calls_limit
    ) {
      return { allowed: false, reason: 'Бюджет обращений к моделям исчерпан. Повтор недоступен.' }
    }
    return ALLOWED
  }

  if (participant.role !== 'admin') {
    return { allowed: false, reason: RELEASE_ADMIN_ONLY }
  }
  if (queue?.configuration_error) {
    return { allowed: false, reason: queue.configuration_error }
  }
  if (
    action === 'rollback' &&
    !(target.status === 'released' && target.is_published && target.kind === 'release')
  ) {
    return { allowed: false, reason: 'Откатить можно только опубликованный сейчас выпуск.' }
  }
  if (action === 'resume_releases') {
    if (!queue?.configured) {
      return { allowed: false, reason: 'Выпуск не настроен.' }
    }
    const halted =
      target.blocked_reason !== null &&
      (target.status === 'pending' || queue.active_release_id === target.id)
    if (queue.release_blocked_by !== target.id && !halted) {
      return { allowed: false, reason: 'Возобновить можно только остановленный выпуск.' }
    }
  }
  return ALLOWED
}

export function hasRelease(task: Task, releases: ReleaseCandidate[]): boolean {
  return task.status === 'needs_attention' && task.integration_started && !!task.merge_sha &&
    releases.some((release) => release.task_id === task.id && release.kind === 'release' && release.status !== 'revoked')
}

export function reviewAccess(participant: Participant, task: Task, readOnly: boolean): string {
  return !readOnly && canAct(participant, task, 'cancel').allowed
    ? 'Вы можете посмотреть изменения и отменить задачу.'
    : 'Вам доступен только просмотр изменений и проверок.'
}
