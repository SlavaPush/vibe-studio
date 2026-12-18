import type {
  Conclusion,
  EnvironmentStatus,
  EventType,
  QueueKind,
  RunStatus,
  RunnerState,
  TaskStatus,
  TaskStep,
} from '@/api/types'

export const ENVIRONMENT_STATUS: Record<EnvironmentStatus, string> = {
  ready: 'Готова',
  unregistered: 'Версия не зарегистрирована',
  mismatch: 'Сборка отличается от реестра',
  unavailable: 'Версия не подтверждена',
}

export const RUNNER: Record<RunnerState, string> = {
  idle: 'Свободен',
  busy: 'Выполняет работу',
  offline: 'Не подключён',
}

export const QUEUE_KIND: Record<QueueKind, string> = {
  research: 'Исследование',
  run: 'Запуск',
  release: 'Выпуск',
  rollback: 'Откат',
}

export const TASK_STATUS: Record<TaskStatus, string> = {
  planning: 'Составление плана',
  needs_input: 'Нужен ответ автора',
  awaiting_approval: 'Ждёт подтверждения плана',
  generating: 'Создание теста',
  ready: 'Тест готов',
  failed: 'Ошибка',
  cancelled: 'Отменена',
}

export const TASK_STEP: Record<TaskStep, string> = {
  plan: 'план',
  research: 'исследование',
  generate: 'создание файла',
  verify: 'сверка',
  start: 'создание запуска',
}

export const RUN_STATUS: Record<RunStatus, string> = {
  queued: 'В очереди',
  waiting_environment: 'Ждёт доступа к stage',
  running: 'Выполняется',
  finished: 'Завершён',
  cancelled: 'Отменён',
}

export const CONCLUSION: Record<Conclusion, string> = {
  stale: 'Версия изменилась',
  blocked: 'Нет достоверного результата',
  fail: 'Не пройден',
  pass: 'Пройден',
}

export const EVENT_TYPE: Record<EventType, string> = {
  task_created: 'Задача создана',
  task_changed: 'Задача изменена',
  plan_changed: 'План изменён',
  test_changed: 'Тест изменён',
  run_created: 'Запуск создан',
  run_changed: 'Запуск изменён',
  cancel_requested: 'Запрошена отмена',
  attempt_changed: 'Попытка изменена',
  file_changed: 'Файл изменён',
  report_updated: 'Отчёт обновлён',
  preview_changed: 'Просмотр публикации изменён',
  publication_changed: 'Публикация изменена',
}

export const CANCEL_REASON: Record<string, string> = {
  user_cancelled: 'отменено участником',
  access_suspended: 'доступ участника приостановлен',
  access_revoked: 'доступ участника отозван',
}

export const UNKNOWN = 'неизвестно'

export const shortSha = (sha: string | null) => (sha ? sha.slice(0, 7) : UNKNOWN)

const timeFormat = new Intl.DateTimeFormat('ru-RU', {
  day: '2-digit',
  month: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  timeZone: 'UTC',
})

export function formatTime(value: string | null): string {
  if (!value) return UNKNOWN
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : `${timeFormat.format(date)} UTC`
}
