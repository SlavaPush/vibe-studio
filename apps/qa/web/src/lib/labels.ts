import type {
  AgentKind,
  AgentOutcome,
  AgentStatus,
  AttemptCategory,
  AttemptResult,
  AttemptStatus,
  CallOutcome,
  Conclusion,
  CriterionSource,
  EvidenceKind,
  EvidenceStatus,
  Observation,
  PlanStatus,
  ScenarioCategory,
  ScenarioResultValue,
  EnvironmentStatus,
  EventType,
  QueueKind,
  RunStatus,
  RunnerState,
  TaskStatus,
  TaskStep,
} from '@/api/types'

export const ENVIRONMENT_STATUS: Record<EnvironmentStatus, string> = {
  ready: 'Можно запускать',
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
  release: 'Выпуск Factory',
  rollback: 'Откат Factory',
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
  verify: 'проверка файла',
  start: 'создание запуска',
}

export const AGENT_KIND: Record<AgentKind, string> = {
  planner: 'Planner, план теста',
  generator: 'Generator, файл теста',
  healer: 'Healer, исправление теста',
}

export const AGENT_STATUS: Record<AgentStatus, string> = {
  waiting: 'Ждёт запуска',
  running: 'Работает',
  finished: 'Завершён',
  cancelled: 'Отменён',
}

export const AGENT_OUTCOME: Record<AgentOutcome, string> = {
  done: 'Готово',
  unchanged: 'Тест не изменён',
  rejected: 'Результат отклонён',
  failed: 'Нет результата',
  provider_error: 'Модель недоступна',
  timeout: 'Истекло время шага',
  interrupted: 'Работа прервана',
}

export const HEAL_RESULT: Record<AgentStatus | AgentOutcome, string> = {
  waiting: 'Healer ждёт запуска. Он проверит, можно ли исправить тест.',
  running: 'Healer разбирает ошибку теста. Результаты запуска уже доступны.',
  finished: 'Работа healer завершена.',
  cancelled: 'Исправление отменено. Тест не изменён.',
  done: 'Тест исправлен, создан новый запуск. Заключение этого запуска не изменилось.',
  unchanged: 'Healer не изменил тест. Заключение запуска не изменилось.',
  rejected: 'Исправление отклонено проверкой файла. Тест не изменён.',
  failed: 'Healer не выдал результат. Тест не изменён.',
  provider_error: 'Модель недоступна. Тест не изменён.',
  timeout: 'Истекло время работы healer. Тест не изменён.',
  interrupted: 'Работа healer прервана. Тест не изменён.',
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
  agent_changed: 'Запуск агента изменён',
  run_created: 'Запуск создан',
  run_changed: 'Запуск изменён',
  cancel_requested: 'Запрошена отмена',
  attempt_changed: 'Попытка изменена',
  file_changed: 'Файл изменён',
  report_updated: 'Отчёт обновлён',
  preview_changed: 'Просмотр публикации изменён',
  publication_changed: 'Публикация изменена',
}

export const REASON: Record<string, string> = {
  user_cancelled: 'отменено участником',
  access_suspended: 'доступ участника приостановлен',
  access_revoked: 'доступ участника отозван',
  missing: 'результат или файл не найден',
  retry_missing: 'обязательная повторная попытка не выполнена',
  interrupted: 'попытка прервана без отмены',
  skipped: 'тест пропущен',
  corrupt: 'файл повреждён',
  unsafe: 'файл не прошёл проверку безопасности',
  too_large: 'файл больше допустимого размера',
  expired: 'истёк срок хранения',
  commit_missing: 'нужного commit нет в локальной копии репозитория чата',
  not_commit: 'SHA среды не указывает на commit',
  invalid_sha: 'неверный SHA',
  invalid_target: 'неверная запись среды в реестре',
  catalog_missing: 'каталог сценариев не найден',
  catalog_invalid: 'каталог сценариев повреждён',
  catalog_duplicate: 'в каталоге сценариев есть повторы',
  git_failed: 'не удалось прочитать репозиторий Git',
  repository_invalid: 'локальная копия репозитория недоступна',
  repository_not_registered: 'репозиторий не зарегистрирован',
  environment_unavailable: 'среда не зарегистрирована в реестре',
  paid_operations_stopped: 'новые платные операции остановлены владельцем',
  provider_limit: 'исчерпан лимит расходов у провайдера',
  model_configuration: 'модель не настроена: нет ключа, цены или подменённых ответов',
  model_unavailable: 'провайдер отклонил обращение к модели',
  invalid_response: 'ответ модели не прошёл проверку после повтора',
  outcome_unknown: 'исход обращения к модели неизвестен; перед повтором выполните сверку',
  outcome_reconciled: 'исход прежнего обращения к модели не установлен; сверка завершена, шаг можно повторить',
  internal_error: 'внутренняя ошибка обработчика',
  result_not_saved: 'ответ модели получен, но результат шага не сохранён; повтор шага создаст новое обращение',
  plan_not_approved: 'текущая редакция плана не подтверждена',
  research_missing: 'нет успешного исследования для текущей редакции плана',
  research_failed: 'исследование не выполнило последовательность операций; повтор начнётся с нового предложения',
  research_blocked: 'исследование не дало достоверного результата: среда, браузер или страница недоступны',
  research_interrupted: 'исследование трижды прервано сбоем исполнителя',
  quota_exceeded: 'исчерпан суточный лимит запусков; повтор создаст только запуск',
  generation_failed: 'операции исследования нельзя записать в файл теста',
  unsafe_content: 'файл теста содержит данные, похожие на ключ или учётные данные; тест не создан',
  test_invalid: 'байты файла теста не совпадают с записью',
  check_unavailable: 'скрипт проверки файла недоступен или завершился сбоем; допуска нет',
  test_rejected: 'файл теста отклонён проверкой; повтор создаст файл заново',
  agent_failed: 'агент не выдал результат',
  agent_timeout: 'истекло предельное время шага',
  agent_interrupted: 'работа агента прервана',
}

export const TEST_STATUS: Record<string, string> = {
  generated: 'создан, ждёт проверки',
  verified: 'прошёл проверку',
  rejected: 'отклонён, запуск запрещён',
}

export const PLAN_STATUS: Record<PlanStatus, string> = {
  proposed: 'Ждёт подтверждения',
  approved: 'Подтверждён',
  superseded: 'Заменён',
}

export const CRITERION_SOURCE: Record<CriterionSource, string> = {
  text: 'текст задачи',
  answer: 'ответ автора',
  catalog: 'каталог сценариев',
}

export const HISTORY_ACTION = { answer: 'Ответ', revise: 'Правка' } as const

export const ATTEMPT_STATUS: Record<AttemptStatus, string> = {
  running: 'Выполняется',
  finished: 'Завершена',
  cancelled: 'Отменена',
}

export const ATTEMPT_RESULT: Record<AttemptResult, string> = {
  stale: 'Версия изменилась',
  blocked: 'Нет достоверного результата',
  failed: 'Не пройдена',
  passed: 'Пройдена',
}

export const ATTEMPT_CATEGORY: Record<AttemptCategory, string> = {
  assertion: 'нарушено утверждение',
  environment: 'ошибка среды',
  test: 'ошибка теста',
  unknown: 'причина неизвестна',
}

export const SCENARIO_RESULT: Record<ScenarioResultValue, string> = {
  passed: 'Пройден',
  failed: 'Не пройден',
  blocked: 'Нет достоверного результата',
  stale: 'Версия изменилась',
  skipped: 'Пропущен',
  missing: 'Результат не найден',
}

export const SCENARIO_CATEGORY: Record<ScenarioCategory, string> = {
  product: 'дефект продукта',
  test: 'ошибка теста',
  environment: 'ошибка среды',
  unknown: 'причина неизвестна',
}

export const EVIDENCE_KIND: Record<EvidenceKind, string> = {
  attempt: 'Сведения о попытке',
  report: 'Отчёт Playwright',
  screenshot: 'Снимок экрана',
  trace: 'Trace Playwright',
  video: 'Видео',
}

export const EVIDENCE_STATUS: Record<EvidenceStatus, string> = {
  pending: 'Ожидает выдачи',
  available: 'Доступен',
  withheld: 'Выдача запрещена',
  expired: 'Срок хранения истёк',
}

export const CALL_OUTCOME: Record<CallOutcome, string> = {
  ok: 'успешно',
  failed: 'ошибка',
  unknown: 'исход неизвестен',
}

export const OBSERVATION_PHASE: Record<Observation['phase'], string> = {
  before: 'до попытки',
  during: 'во время',
  after: 'после попытки',
}

export const DOWNLOAD_ERROR: Record<string, string> = {
  file_pending: 'Файл ещё не выдаётся: идёт проверка или ожидание после отзыва тестовых пользователей. Повторите после времени доступности.',
  file_withheld: 'Выдача файла запрещена проверкой. Причина указана в отчёте.',
  file_expired: 'Срок хранения файла истёк. Сведения о файле остаются в отчёте.',
  unauthorized: 'Сеанс не найден или истёк. Войдите снова, чтобы скачать файл.',
  not_found: 'Файл не найден в этом запуске. Отчёт обновлён.',
}

export const UNKNOWN = 'неизвестно'

export function formatDuration(ms: number | null): string {
  if (ms === null) return UNKNOWN
  if (ms < 60_000) return `${(ms / 1000).toLocaleString('ru-RU', { maximumFractionDigits: 1 })} с`
  const seconds = Math.round(ms / 1000)
  return `${Math.floor(seconds / 60)} мин ${seconds % 60} с`
}

const money = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', minimumFractionDigits: 2, maximumFractionDigits: 4 })

export const formatCost = (value: number | null) => (value === null ? 'стоимость неизвестна' : money.format(value))

export function formatSize(bytes: number | null): string {
  if (bytes === null) return 'размер неизвестен'
  if (bytes < 1024) return `${bytes} Б`
  if (bytes < 1_048_576) return `${(bytes / 1024).toLocaleString('ru-RU', { maximumFractionDigits: 1 })} КиБ`
  return `${(bytes / 1_048_576).toLocaleString('ru-RU', { maximumFractionDigits: 1 })} МиБ`
}

export const formatCount = (value: number | null) => (value === null ? UNKNOWN : value.toLocaleString('ru-RU'))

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
