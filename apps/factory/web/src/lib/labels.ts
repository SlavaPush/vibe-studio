import type {
  AgentRole,
  Contour,
  FailureKind,
  MergeQueueEntry,
  MergeQueueEntryState,
  ProdRelease,
  ProdReleaseState,
  ReleaseDecision,
  ReleaseOrigin,
  ReleaseStatus,
  StageState,
  Task,
  TaskDecision,
  TaskEventType,
  TaskStatus,
} from '@/api/types'

export const STATUS_LABELS: Record<TaskStatus, string> = {
  rejected: 'Отклонена',
  queued: 'В очереди',
  awaiting_spec_approval: 'Ждёт утверждения требований',
  developing: 'Разработка',
  reviewing: 'Проверка',
  awaiting_integration: 'Ждёт слияния PR',
  awaiting_release: 'Ждёт выпуска',
  deploying: 'Деплой',
  released: 'Выпущена',
  failed: 'Ошибка',
  cancelled: 'Отменена',
  needs_attention: 'Требует внимания',
}

export const RELEASE_STATUS_LABELS: Record<ReleaseStatus, string> = {
  pending: 'Ждёт очереди',
  deploying: 'Деплой',
  verifying: 'Проверка после деплоя',
  rolling_back: 'Откат',
  released: 'Опубликован',
  failed: 'Ошибка',
  superseded: 'В составе нового выпуска',
  revoked: 'Отозван',
  rolled_back: 'Откачен',
}

export function prodReleaseView(release: ProdRelease) {
  const previous = release.previous_sha ? `прежней версии ${release.previous_sha.slice(0, 7)}` : 'прежней версии'
  switch (release.status) {
    case 'deploying':
      return {
        label: 'Деплой', tone: 'info', icon: 'run',
        text: release.deploy
          ? 'Render публикует новую версию. Пока на prod работает прежняя.'
          : 'Выпуск подтверждён, деплой ждёт запуска. Пока на prod работает прежняя версия.',
      } as const
    case 'verifying':
      return {
        label: 'Проверка после деплоя', tone: 'info', icon: 'run',
        text: `Новая версия опубликована, Factory её проверяет. Если проверка не пройдёт, prod вернётся к ${previous}.`,
      } as const
    case 'rolling_back':
      return {
        label: 'Автоматический откат', tone: 'warn', icon: 'back',
        text: `Новая версия не прошла проверку. Factory возвращает prod к ${previous}. Ветка main и задача не меняются.`,
      } as const
    case 'released':
      return {
        label: 'Выпущен', tone: 'good', icon: 'good',
        text: 'Проверка после деплоя пройдена, версия записана в реестр сред.',
      } as const
    case 'failed':
      return release.rollback
        ? {
          label: 'Выполнен автоматический откат', tone: 'warn', icon: 'back',
          text: `Новая версия не прошла проверку, поэтому prod вернулся к ${previous}. Ветка main и задача не менялись.`,
        } as const
        : {
          label: 'Не выпущен', tone: 'bad', icon: 'bad',
          text: 'Новая версия не опубликована, на prod осталась прежняя.',
        } as const
    case 'stopped':
      return {
        label: 'Остановлен', tone: 'bad', icon: 'stop',
        text: 'Factory не смогла установить, какая версия работает на prod. Проверьте prod вручную.',
      } as const
  }
}

const PROD_NOT_CHECKED = 'Render недоступен: состояние prod не проверено.'
const PROD_IS_STAGE = 'Версия stage уже работает на prod.'

export function unverifiedProd(state: ProdReleaseState, error: string | null) {
  const reason = state.unavailable_reason
  if (error || !state.configured || reason === PROD_NOT_CHECKED) return 'Рабочая версия не проверена'
  const changed = state.releases.find((release) => release.status !== 'failed' || release.rollback)
  const confirmed = changed?.status === 'deploying' || reason === PROD_IS_STAGE
    || (state.can_release && changed?.status !== 'stopped')
  return confirmed ? null : 'Рабочая версия не подтверждена'
}

export const MERGE_STATE_LABELS:Record<MergeQueueEntryState, string> = {
  active: 'Обновление и проверка ветки',
  merging: 'Слияние PR',
  verifying: 'Проверка после слияния',
  waiting: 'Ждёт места',
  awaiting_owner: 'Ждёт владельца',
}

export const STAGE_STATE_LABELS: Record<StageState, string> = {
  requesting: 'Запрашивает доступ',
  waiting: 'Ждёт доступа',
  held: 'Держит stage',
  released: 'Доступ освобождён',
}

export const STAGE_RELEASING = 'Освобождение доступа не подтверждено'

export function mergeLine(entry: MergeQueueEntry): string {
  return (entry.position ? `№${entry.position} · ` : '') + MERGE_STATE_LABELS[entry.state]
}

export const RELEASE_ORIGIN_LABELS: Record<ReleaseOrigin, string> = {
  task: 'Задача',
  auto_revert: 'Revert после отката',
  resume: 'Исправление по SHA',
  manual_rollback: 'Ручной откат',
}

export const DECISION_LABELS: Record<TaskDecision | ReleaseDecision, string> = {
  approve_spec: 'Утвердить требования',
  cancel: 'Отменить задачу',
  retry: 'Повторить',
  rollback: 'Откатить',
  resume_releases: 'Возобновить выпуск',
}

export const RECORDED_LABELS: Record<TaskDecision | ReleaseDecision, string> = {
  approve_spec: 'Требования утверждены',
  cancel: 'Задача отменена',
  retry: 'Запрошен повтор',
  rollback: 'Запрошен откат',
  resume_releases: 'Запрошено возобновление выпуска',
}

export const AGENT_ROLE_LABELS: Record<AgentRole, string> = {
  supervisor: 'Supervisor',
  researcher: 'Исследователь',
  developer: 'Разработчик',
  qa: 'QA',
  critic: 'Критик',
  pr_reviewer: 'Агент ревью PR',
}

export const EVENT_TYPE_LABELS: Record<TaskEventType, string> = {
  task_created: 'Задача создана',
  task_rejected: 'Задача отклонена',
  status_changed: 'Смена статуса',
  role_started: 'Роль начала работу',
  role_finished: 'Роль завершила работу',
  tool_called: 'Вызов инструмента',
  artifact_ready: 'Артефакт готов',
  decision_required: 'Требуется решение',
  decision_recorded: 'Решение записано',
  check_result: 'Результат проверки',
  release_candidate: 'Кандидат выпуска',
  deploy_status: 'Статус деплоя',
  pr_opened: 'PR открыт',
  checks_status: 'Проверки PR',
  pr_closed: 'PR закрыт',
  operation_unknown: 'Исход операции неизвестен',
  pr_review: 'Решение агента ревью PR',
  merge_started: 'Слияние PR начато',
  pr_merged: 'PR слит',
  rollback_status: 'Статус отката',
  release_blocked: 'Выпуск заблокирован',
  release_unblocked: 'Блокировка снята',
  external_publish: 'Публикация вне фабрики',
  rework_started: 'Доработка после отката',
  owner_review_requested: 'Ждёт одобрения владельца',
  owner_review: 'Отзыв владельца',
  prod_status: 'Выпуск на prod',
}

export function eventTypeLabel(type: string): string {
  return (EVENT_TYPE_LABELS as Record<string, string | undefined>)[type] ?? type
}

export const RENDER_STATUS_LABELS: Record<string, string> = {
  requested: 'запрошен',
  created: 'создан',
  build_in_progress: 'сборка',
  update_in_progress: 'обновление',
  live: 'опубликован',
  build_failed: 'ошибка сборки',
  update_failed: 'ошибка обновления',
  canceled: 'отменён',
  deactivated: 'деактивирован',
}

export const FAILURE_KIND_LABELS: Record<FailureKind, string> = {
  checks_failed: 'Обязательные проверки PR не пройдены, PR закрыт.',
  pr_rejected: 'Агент ревью отклонил PR.',
  deploy_failed: 'Деплой выпуска на Render не выполнен.',
  verify_failed: 'Проверка после деплоя не пройдена, выпуск откатан.',
  rolled_back: 'Выпуск откатан администратором.',
  owner_rejected: 'Владелец отклонил PR, PR закрыт.',
}

export const CONTOUR_LABELS: Record<Contour, string> = {
  ui: 'Интерфейс',
  server: 'Сервер',
}

export function failureLabel(task: Task): string | null {
  if (task.failure_kind === null) return null
  if (task.failure_kind === 'checks_failed' && task.merge_sha !== null) {
    return 'Обязательные проверки или критический E2E итогового commit не пройдены.'
  }
  return FAILURE_KIND_LABELS[task.failure_kind]
}

export const REVIEW_VERDICT_LABELS: Record<'approve' | 'reject', string> = {
  approve: 'Принят',
  reject: 'Отклонён',
}

export const CHECKLIST_LABELS: Record<string, string> = {
  paths: 'Изменённые пути',
  network: 'Новые сетевые вызовы',
  external_navigation: 'Навигация на внешние URL',
  inputs: 'Новые поля ввода',
  system_messages: 'Скрытие системных сообщений',
  sent_text: 'Изменение отправляемого текста',
  third_party_code: 'Скопированный сторонний код',
  models: 'Выбор моделей, маршрутизация, уровни усилий, лимиты',
}

export const CHECK_STATUS_LABELS: Record<string, string> = {
  missing: 'Нет запуска',
  queued: 'В очереди',
  in_progress: 'Выполняется',
  completed: 'Завершена',
}

export function needsOwner(task: Task): boolean {
  return task.status === 'awaiting_integration' && !task.merge_sha && !task.merge_pending &&
    !!task.head_sha && task.owner_review?.state === 'requested' && task.owner_review.head_sha === task.head_sha
}

export function needsSpec(task: Task): boolean {
  return task.status === 'awaiting_spec_approval' && task.spec !== null
}

export function stageLabel(task: Task): string {
  switch (task.status) {
    case 'awaiting_spec_approval':
      return task.spec ? 'Требования' : 'Готовим требования'
    case 'awaiting_integration':
      if (task.merge_sha) return 'Проверка после слияния'
      return task.merge_pending ? 'Слияние PR' : 'Ждёт слияния'
    case 'deploying':
      return 'Публикация'
    default:
      return STATUS_LABELS[task.status]
  }
}

const dateTime = new Intl.DateTimeFormat('ru-RU', {
  timeZone: 'UTC', day: 'numeric', month: 'long', year: 'numeric', hour: '2-digit', minute: '2-digit',
})
const shortDate = new Intl.DateTimeFormat('ru-RU', {
  timeZone: 'UTC', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit',
})

export function formatDateTime(value: string): string {
  return dateTime.format(new Date(value)).replace(' г.', '').replace(' в ', ', ') + ' UTC'
}

export function shortTime(value: string, today?: string): string {
  const date = new Date(value)
  if (today && date.toISOString().slice(0, 10) === today.slice(0, 10)) return date.toISOString().slice(11, 16)
  if (today && date.getUTCFullYear() !== new Date(today).getUTCFullYear()) {
    return formatDateTime(value).replace(' UTC', '')
  }
  return shortDate.format(date)
}
