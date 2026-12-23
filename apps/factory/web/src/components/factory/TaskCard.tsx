import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type MouseEvent } from 'react'
import {
  apiUrl,
  asApiError,
  decideTask,
  isStale,
  me,
  taskChecks,
  taskDiff,
  type ApiRequestError,
  type Run,
} from '@/api/client'
import {
  type CheckReport,
  type MergeQueueState,
  type Participant,
  type PullRequestCheck,
  type PullRequestReview,
  type ReleaseCandidate,
  type ReleaseQueueState,
  type Task,
  type TaskDecision,
  type TaskEvent,
  type TaskStatus,
} from '@/api/types'
import { ConfirmButton, DecisionMessage, StaleConfirmation, useConfirmation } from '@/components/factory/DecisionControls'
import { TaskHistoryDialog } from '@/components/factory/DecisionHistory'
import { EventFeed, NowLine, PipelineBoard } from '@/components/factory/PipelineBoard'
import { ChangesSummary, ChecksSummary, Versions } from '@/components/factory/TaskSummary'
import { Icon } from '@/components/factory/Icon'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { openTaskEvents, type StreamState } from '@/lib/events'
import { focusSection, focusWhenUnavailable, mergeEntry } from '@/lib/factory-state'
import {
  CHECKLIST_LABELS,
  CHECK_STATUS_LABELS,
  CONTOUR_LABELS,
  DECISION_LABELS,
  REVIEW_VERDICT_LABELS,
  RELEASE_STATUS_LABELS,
  needsOwner,
  needsSpec,
  shortTime,
  stageLabel,
  failureLabel,
  formatDateTime,
  mergeLine,
} from '@/lib/labels'
import { TASK_DECISION_STATUSES, canAct, hasRelease, reviewAccess } from '@/lib/permissions'
import { buildPipeline, currentActivity, isLive } from '@/lib/pipeline'
import { newDecision, useDecision } from '@/lib/use-decision'

interface TaskCardProps {
  task: Task
  participant: Participant
  run: Run
  onRefresh: () => void
  verifySession?: () => Promise<unknown>
  lastEventId?: number
  releases?: ReleaseCandidate[]
  queue?: ReleaseQueueState | null
  mergeQueue?: MergeQueueState | null
  onOpenQueue?: (event: MouseEvent<HTMLElement>) => void
  onProd?: boolean | null
  readOnly?: boolean
}

const ACTIVE_STATUSES: readonly TaskStatus[] = [
  'developing',
  'reviewing',
  'awaiting_integration',
  'awaiting_release',
  'deploying',
]

const NO_RELEASES: ReleaseCandidate[] = []

function isActive(task: Task): boolean {
  return ACTIVE_STATUSES.includes(task.status) || (task.status === 'awaiting_spec_approval' && task.spec === null)
}

type Loadable<T> =
  | { state: 'loading' }
  | { state: 'ready'; value: T }
  | { state: 'error'; error: ApiRequestError }

const panelClass = 'rounded-md focus-visible:ring-[3px] focus-visible:ring-ring/50'
const MISSING = 'нет данных'
const LOADING = 'Загрузка…'

const JOURNAL_LABELS: Record<StreamState, string> = {
  connecting: 'Подключение к журналу…',
  open: '',
  reconnecting: 'Журнал переподключается…',
}

function failed<T>(error: unknown): Loadable<T> | null {
  if (isStale(error)) return null
  return { state: 'error', error: asApiError(error) }
}

export function TaskCard({
  task,
  participant,
  run,
  onRefresh,
  verifySession,
  lastEventId = 0,
  releases = NO_RELEASES,
  queue,
  mergeQueue,
  onOpenQueue,
  onProd = null,
  readOnly = false,
}: TaskCardProps) {
  const merge = mergeEntry(mergeQueue, task.id)
  const [tab, setTab] = useState('spec')
  const [seen, setSeen] = useState(lastEventId)
  const [events, setEvents] = useState<TaskEvent[]>([])
  const [journal, setJournal] = useState<StreamState>('connecting')
  const decision = useDecision<TaskDecision>(
    `task:${task.id}`,
    (body) => run(() => decideTask(task.id, body)),
    onRefresh,
    task.version,
  )

  const streaming = tab === 'events' || isLive(task.status)

  useEffect(() => {
    if (!streaming) return
    let check: Promise<unknown> | undefined
    return openTaskEvents(task.id, {
      onEvent: (event) =>
        setEvents((current) =>
          current.some((item) => item.event_id === event.event_id)
            ? current
            : [...current, event].sort((a, b) => a.seq - b.seq),
        ),
      onState: (state) => {
        setJournal(state)
        if (state === 'reconnecting') check = verifySession?.()
      },
      onBroken: () => check ?? run(me),
    })
  }, [streaming, task.id, run, verifySession])

  const owner = needsOwner(task)
  const spec = needsSpec(task)
  const release = hasRelease(task, releases)
  const stopped = task.status === 'needs_attention' || task.status === 'failed'
  const cancel = canAct(participant, task, 'cancel')
  const retry = canAct(participant, task, 'retry')
  const roleCanRetry = participant.id === task.owner_id || retry.allowed
  const showCancel = !readOnly && task.owner_id === participant.id && TASK_DECISION_STATUSES.cancel.includes(task.status)
  const cancelConfirm = useConfirmation(
    showCancel && cancel.allowed,
    readOnly ? 'Связь с Factory потеряна.' : cancel.allowed ? '' : cancel.reason,
    'task-decision',
  )
  const changes = task.changed_files.length > 0 || task.branch || task.head_sha || task.merge_sha
  const checks = task.head_sha || task.merge_sha || task.checks || task.pr_review
  const activeRelease = releases.find((item) => item.id === queue?.active_release_id)
  const awaitingRelease = task.status === 'awaiting_release' || task.status === 'deploying' || release
  const candidate = activeRelease ?? releases.find((item) => item.commit_sha === task.merge_sha && item.status !== 'revoked')
  const start = (action: TaskDecision) => void decision.submit(newDecision(action, task.version))
  const pipeline = useMemo(
    () => (tab === 'events' && events.length > 0 ? buildPipeline(events, task, releases) : null),
    [tab, events, task, releases],
  )
  const activity = useMemo(() => currentActivity(events, task), [events, task])
  const fresh = tab !== 'events' && lastEventId > seen
  const changeTab = (value: string) => {
    if (value === 'events' || tab === 'events') setSeen(lastEventId)
    setTab(value)
  }

  const showTab = (value: string) => {
    changeTab(value)
    focusSection('task-tabs-heading')
  }

  const pendingFocus = useRef<string | null>(null)
  const tabHeading = (node: HTMLHeadingElement | null) => {
    if (!node || pendingFocus.current !== node.id) return
    pendingFocus.current = null
    focusSection(node.id)
  }
  const openSection = (value: string, heading: string) => {
    if (tab === value) {
      focusSection(heading)
      return
    }
    pendingFocus.current = heading
    changeTab(value)
  }
  const openDiff = () => openSection('diff', 'task-diff-heading')

  return (
    <>
      <div className="topline detail-title">
        <div>
          <h1 id="task-heading" tabIndex={-1}>{task.title}</h1>
          <div className="meta">
            <Icon name="user" /><span>Заказчик — <bdi>{task.owner_name}</bdi></span>
            <span>Поставлена <time dateTime={task.created_at}>{formatDateTime(task.created_at)}</time></span>
            <TaskHistoryDialog task={task} releases={releases} />
          </div>
        </div>
      </div>
      <div className="board detail">
        <div className="column">
          <section id="task-decision" tabIndex={-1} className={`panel attention${owner || spec || stopped ? '' : ' quiet'}`}>
            {owner ? (
              <>
                <h2 className="flag"><Icon name="pending" />Нужно решение владельца</h2>
                <h3>PR{task.pr_number && ` №${task.pr_number}`} ждёт одобрения на GitHub</h3>
                <p>Для слияния изменений владелец репозитория должен одобрить версию <code>{task.head_sha?.slice(0, 7)}</code>.</p>
                <p>{reviewAccess(participant, task, readOnly)}</p>
                <button ref={focusWhenUnavailable('task-decision')} className="textlink" type="button" onClick={() => focusSection('task-reviews-heading')}>
                  Как проходит проверка PR<Icon name="arrow" />
                </button>
              </>
            ) : spec ? (
              <>
                <h2 className="flag"><Icon name="pending" />Нужно решение заказчика</h2>
                <h3>Требования готовы к утверждению</h3>
                <button ref={focusWhenUnavailable('task-decision')} type="button" className="textlink" onClick={() => showTab('spec')}>
                  К требованиям<Icon name="arrow" />
                </button>
              </>
            ) : (
              <>
                <h2 className="flag"><Icon name={awaitingRelease ? 'box' : stopped ? 'alert' : 'pending'} />
                  {awaitingRelease ? 'Очередь выпусков на stage' : stageLabel(task)}
                </h2>
                {task.status === 'released' && (
                  <>
                    <p>На prod: {onProd ? 'выпущена' : onProd === false ? 'ещё не выпущена' : 'нет данных о версии этой задачи'}</p>
                    {!onProd && (
                      <a id="task-prod" href="#prod" className="textlink" onClick={onOpenQueue}>Перейти к выпуску на prod<Icon name="arrow" /></a>
                    )}
                  </>
                )}
                {awaitingRelease && (
                  <>
                    {candidate
                      ? <h3>{candidate.blocked_reason && (activeRelease || candidate.status === 'pending') ? 'Остановлен' : RELEASE_STATUS_LABELS[candidate.status]} · <code>{candidate.commit_sha.slice(0, 7)}</code></h3>
                      : <p>Сведений о выпуске пока нет.</p>}
                    {queue && !queue.configured && <p>Выпуск не настроен. {queue.configuration_error}</p>}
                    {candidate?.blocked_reason && <p>{candidate.blocked_reason}</p>}
                    {queue?.release_blocked_by && <p>Очередь заблокирована. {queue.blocked_reason}</p>}
                    {candidate?.status === 'pending' && !candidate.blocked_reason && queue?.configured &&
                      !queue.release_blocked_by && queue.active_release_id && !activeRelease && (
                        <p>Сейчас Factory выполняет другой выпуск. Дождитесь своей очереди.</p>
                      )}
                    {queue?.published_sha && <p>Вне Factory опубликована версия <code>{queue.published_sha.slice(0, 7)}</code>.</p>}
                    <a id="task-releases" href="#releases" className="textlink" onClick={onOpenQueue}>Очередь и история выпусков<Icon name="arrow" /></a>
                  </>
                )}
                {task.status === 'queued' && <p>Задача принята и ждёт свободного слота.</p>}
                {activity && !awaitingRelease && task.status !== 'queued' && task.status !== 'awaiting_integration' && (
                  <div className="mt-3"><NowLine activity={activity} /></div>
                )}
                {task.status === 'awaiting_integration' && (
                  <p>{task.merge_sha ? 'Factory проверяет версию после слияния.'
                    : task.merge_pending ? 'Идёт слияние PR или уточняется его результат.'
                    : task.pr_url ? 'Factory сверяет проверки и решения по текущей редакции PR.'
                    : 'Factory готовит ветку и PR.'}</p>
                )}
                {merge && (
                  <p>Очередь слияний: {mergeLine(merge)}.{merge.wait_reason && ` ${merge.wait_reason}`}</p>
                )}
                {task.status === 'awaiting_integration' && mergeQueue?.release_blocked_by && (
                  <p>Слияния ждут проверки revert-PR после отката {mergeQueue.release_blocked_by}.</p>
                )}
                {task.status === 'failed' && task.failure_kind && (
                  <p className="text-sm text-destructive">Причина ошибки: {failureLabel(task)}</p>
                )}
                {stopped && task.halt_reason && (
                  <HaltPanel task={task} participant={participant} readOnly={readOnly} release={release} />
                )}
                {release && <p>Выпуск возобновляет администратор в Factory.</p>}
                {stopped && !release && !readOnly && roleCanRetry && (
                  <>
                    <Button
                      ref={focusWhenUnavailable('task-decision')}
                      type="button"
                      className="mt-3"
                      disabled={!retry.allowed || decision.pending}
                      aria-describedby={retry.allowed ? undefined : 'retry-reason'}
                      onClick={() => start('retry')}
                    >
                      {DECISION_LABELS.retry}
                    </Button>
                    {!retry.allowed && <p id="retry-reason" className="mt-2">{retry.reason}</p>}
                  </>
                )}
                {task.status === 'needs_attention' && !roleCanRetry && !release && (
                  <p>Решение в Factory принимает заказчик {task.owner_name}{task.integration_started && ' или администратор при повторе интеграции'}.</p>
                )}
                {task.status === 'rejected' && <p>{task.rejection_reason}</p>}
              </>
            )}
            {(task.rework_count > 0 || task.rework_reason) && <ReworkPanel task={task} />}
            <StaleConfirmation text={cancelConfirm.stale} />
            <DecisionMessage
              notice={decision.notice}
              pending={decision.pending}
              readOnly={readOnly}
              onRetry={(body) => void decision.submit(body)}
            />
          </section>
          {changes && <ChangesSummary task={task} onOpen={openDiff} />}
          {checks && <ChecksSummary task={task} onOpen={() => openSection('checks', 'task-report-heading')} />}
          <section className="panel pad" id="task-tabs">
            <div className="sectionhead mb-3">
              <h2 id="task-tabs-heading" tabIndex={-1}>{tab === 'spec' ? 'Требования' : 'Подробности задачи'}</h2>
              {tab === 'spec' && task.spec && <span className="summary">Версия {task.spec.version}</span>}
            </div>
            <Tabs value={tab} onValueChange={changeTab}>
              <TabsList className="flex h-auto w-full flex-wrap">
                <TabsTrigger value="spec">Требования</TabsTrigger>
                <TabsTrigger value="events">
                  Ход работы
                  {fresh && (
                    <>
                      <span
                        aria-hidden="true"
                        className={`size-2 rounded-full bg-destructive ${
                          isActive(task) ? 'animate-pulse motion-reduce:animate-none' : ''
                        }`}
                      />
                      <span className="sr-only">, есть новые события</span>
                    </>
                  )}
                </TabsTrigger>
                <TabsTrigger value="diff">Изменения</TabsTrigger>
                <TabsTrigger value="checks">Проверки</TabsTrigger>
                <TabsTrigger value="usage">Расход</TabsTrigger>
              </TabsList>

              <TabsContent value="spec" className={panelClass}>
                <SpecPanel task={task} />
                {spec && (
                  <div className="mt-4 grid gap-3 border-t pt-4 text-sm">
                    <p id="spec-decision">Заказчик в Factory — {task.owner_name}. После утверждения требований начнётся разработка.</p>
                    {!readOnly && canAct(participant, task, 'approve_spec').allowed
                      ? <button
                          ref={focusWhenUnavailable('task-tabs-heading')}
                          type="button"
                          className="btn solid"
                          aria-describedby="spec-decision"
                          disabled={decision.pending}
                          onClick={() => {
                            focusSection('task-decision')
                            start('approve_spec')
                          }}
                        >
                          {DECISION_LABELS.approve_spec}
                        </button>
                      : <p>Вам доступен только просмотр.</p>}
                  </div>
                )}
              </TabsContent>

              <TabsContent value="events" className={`grid gap-3 ${panelClass}`}>
                <p role="status" className="text-sm text-muted-foreground empty:hidden">
                  {JOURNAL_LABELS[journal]}
                </p>
                {pipeline === null ? (
                  journal === 'open' && <p className="text-sm text-muted-foreground">Событий пока нет.</p>
                ) : (
                  <>
                    <PipelineBoard pipeline={pipeline} />
                    <EventFeed events={events} decisions={[...task.decisions, ...releases.flatMap((item) => item.decisions)]} />
                  </>
                )}
              </TabsContent>

              <TabsContent value="diff" className={`grid gap-3 ${panelClass}`}>
                <section aria-labelledby="task-diff-heading" className="grid gap-3">
                  <h3 id="task-diff-heading" ref={tabHeading} tabIndex={-1}>Diff рабочей копии</h3>
                  <p className="muted">
                    Источник: рабочая копия задачи в Factory относительно{' '}
                    {task.base_sha ? <code title={task.base_sha}>{task.base_sha.slice(0, 7)}</code> : 'исходной версии'}, включая изменения после последнего commit.
                    {task.pr_url
                      ? <> Версия в PR может отличаться: <a className="underline" href={task.pr_url} target="_blank" rel="noopener noreferrer">PR{task.pr_number && ` №${task.pr_number}`} на GitHub</a>.</>
                      : ' PR ещё не открыт.'}
                  </p>
                  <DiffView key={task.base_sha} task={task} run={run} />
                  {changes && (
                    <button type="button" className="textlink justify-self-start" onClick={() => focusSection('task-changes-heading')}>
                      К сводке изменений<Icon name="next" />
                    </button>
                  )}
                </section>
              </TabsContent>

              <TabsContent value="checks" className={`grid gap-3 ${panelClass}`}>
                <h3 id="task-report-heading" ref={tabHeading} tabIndex={-1}>Локальные проверки и артефакты</h3>
                <ReportView key={`${task.merge_sha || task.head_sha}:${task.spec?.spec_hash}`} task={task} run={run} />
              </TabsContent>

              <TabsContent value="usage" className={panelClass}>
                <dl className="grid grid-cols-1 gap-x-3 gap-y-1 text-sm sm:grid-cols-[auto_minmax(0,1fr)]">
                  <dt className="text-muted-foreground">Обращения к моделям</dt>
                  <dd>
                    {task.usage.model_calls} из {task.usage.model_calls_limit}
                  </dd>
                  <dt className="text-muted-foreground">Оценка стоимости</dt>
                  <dd>${task.usage.cost_usd.toFixed(4)}</dd>
                  <dt className="text-muted-foreground">Входные токены</dt>
                  <dd>{task.usage.input_tokens.toLocaleString('ru-RU')}</dd>
                  <dt className="text-muted-foreground">Выходные токены</dt>
                  <dd>{task.usage.output_tokens.toLocaleString('ru-RU')}</dd>
                  <dt className="text-muted-foreground">Циклы исправления</dt>
                  <dd>{task.fix_cycles} из 2</dd>
                </dl>
              </TabsContent>
            </Tabs>
          </section>
          <div className="panel pad"><TaskDescription text={task.text} /></div>
          {(task.pr_url || checks || task.owner_review) && (
            <section id="task-reviews" className="panel pad grid gap-4">
              <h2 id="task-reviews-heading" tabIndex={-1}>Проверка PR</h2>
              {owner && <p>Решение по текущей редакции PR принимает владелец репозитория на GitHub.</p>}
              <PullRequestPanel task={task} />
              {task.pr_review && <ReviewPanel review={task.pr_review} current={task.pr_review.head_sha === task.head_sha} />}
              {task.owner_review && <OwnerReviewPanel task={task} />}
            </section>
          )}
        </div>
        <aside className="panel pad facts">
          <div className="sectionhead"><h2>О задаче</h2></div>
          <dl>
            <div><dt>Этап</dt><dd>{stageLabel(task)}</dd></div>
            <div><dt>Заказчик</dt><dd>{task.owner_name}</dd></div>
            <div><dt>Изменена</dt><dd>
              <time dateTime={task.updated_at} title={formatDateTime(task.updated_at)}>{shortTime(task.updated_at)} UTC</time>
            </dd></div>
            <div><dt>Версия задачи</dt><dd>{task.version}</dd></div>
            {task.contour && <div><dt>Контур</dt><dd>{CONTOUR_LABELS[task.contour]}</dd></div>}
          </dl>
          {(task.pr_url || task.head_sha || task.branch || task.merge_sha) && (
            <dl>
              {task.pr_url && (
                <div>
                  <dt>Запрос на слияние</dt>
                  <dd>
                    <a className="tap-target underline" href={task.pr_url} target="_blank" rel="noopener noreferrer">
                      PR{task.pr_number && ` №${task.pr_number}`} на GitHub
                    </a>
                  </dd>
                </div>
              )}
              {task.branch && <div><dt>Ветка</dt><dd><code>{task.branch}</code></dd></div>}
              {task.head_sha && <div><dt>SHA ветки</dt><dd><code>{task.head_sha.slice(0, 7)}</code></dd></div>}
              {task.merge_sha && <div><dt>После слияния</dt><dd><code>{task.merge_sha.slice(0, 7)}</code></dd></div>}
            </dl>
          )}
          <Versions task={task} />
          <button className="textlink" type="button" onClick={() => showTab('events')}>
            История задачи<Icon name="next" />
          </button>
          {releases.length > 0 && !awaitingRelease && (
            <a id="task-releases" href="#releases" className="textlink" onClick={onOpenQueue}>Очередь и история выпусков<Icon name="arrow" /></a>
          )}
          {(task.head_sha || task.merge_sha) && (
            <div className="no-link">
              <h3><Icon name="qa" />QA Studio</h3>
              <p>Нет данных о проверке этой сборки.</p>
            </div>
          )}
          {showCancel && (
            <div className="cancel">
              <ConfirmButton
                open={cancelConfirm.open}
                onOpenChange={cancelConfirm.onOpenChange}
                label={DECISION_LABELS.cancel}
                title="Отменить задачу?"
                description={
                  task.pr_url
                    ? 'Отмена необратима: работа над задачей останавливается, фабрика закрывает PR задачи.'
                    : 'Отмена необратима: работа над задачей останавливается, слот освобождается.'
                }
                disabled={!cancel.allowed || decision.pending}
                describedBy={cancel.allowed ? undefined : 'cancel-reason'}
                focusOnConfirm="task-decision"
                onConfirm={() => start('cancel')}
              />
              {!cancel.allowed && <p id="cancel-reason" className="hint">{cancel.reason}</p>}
            </div>
          )}
          {!readOnly && !roleCanRetry && !owner && !spec && TASK_DECISION_STATUSES.cancel.includes(task.status) && (
            <p className="hint">Решения по задаче принимает только её заказчик.</p>
          )}
          {releases.length > 0 && participant.role !== 'admin' && (
            <p className="hint">Управлять выпуском может только администратор.</p>
          )}
        </aside>
      </div>
    </>
  )
}

function checkVariant(check: PullRequestCheck): 'secondary' | 'destructive' | 'outline' {
  if (check.status !== 'completed') return 'outline'
  return check.conclusion === 'success' ? 'secondary' : 'destructive'
}

function checkLabel(check: PullRequestCheck): string {
  if (check.status === 'completed') return check.conclusion ?? MISSING
  return CHECK_STATUS_LABELS[check.status] ?? check.status
}

function commitUrl(task: Task, sha: string): string | null {
  if (!task.pr_url || !/\/pull\/\d+$/.test(task.pr_url)) return null
  return task.pr_url.replace(/\/pull\/\d+$/, `/commit/${sha}`)
}

function HaltPanel({ task, participant, readOnly, release }: { task: Task; participant: Participant; readOnly: boolean; release: boolean }) {
  const hints: string[] = []
  if (!readOnly && !release && canAct(participant, task, 'retry').allowed) {
    hints.push(
      task.status === 'needs_attention' && task.integration_started
        ? `«${DECISION_LABELS.retry}» продолжает слияние и выпуск текущей версии.`
        : `«${DECISION_LABELS.retry}» запускает задачу заново с текущими требованиями.`,
    )
  }
  if (!readOnly && canAct(participant, task, 'cancel').allowed) {
    hints.push(`«${DECISION_LABELS.cancel}» завершает задачу.`)
  }
  if (
    task.status === 'failed' &&
    task.merge_sha !== null &&
    (task.failure_kind === 'checks_failed' ||
      task.failure_kind === 'verify_failed' ||
      task.failure_kind === 'rolled_back')
  ) {
    hints.push(
      task.rework_count < task.rework_limit
        ? `Код задачи отменён revert-PR. После публикации отката фабрика сама начнёт доработку (попытка ${task.rework_count + 1} из ${task.rework_limit}) с причиной отката; «${DECISION_LABELS.retry}» не требуется.`
        : 'Лимит доработки исчерпан: поставьте новую задачу с учётом причины.',
    )
  }
  return (
    <section aria-labelledby="task-halt-heading" className="grid gap-1 text-sm">
      <h3 id="task-halt-heading" className="font-medium">
        Причина остановки
      </h3>
      <p className="break-words whitespace-pre-wrap">{task.halt_reason}</p>
      {hints.length > 0 && <p className="text-muted-foreground">{hints.join(' ')}</p>}
    </section>
  )
}

function ReworkPanel({ task }: { task: Task }) {
  return (
    <section aria-labelledby="task-rework-heading" className="grid gap-1 text-sm">
      <h3 id="task-rework-heading" className="font-medium">
        {task.rework_count > 0
          ? `Доработка: попытка ${task.rework_count} из ${task.rework_limit}`
          : 'Выпуск задачи остановлен'}
      </h3>
      {task.rework_reason && <p>Причина: {task.rework_reason}</p>}
    </section>
  )
}

function PullRequestPanel({ task }: { task: Task }) {
  const mergeUrl = task.merge_sha ? commitUrl(task, task.merge_sha) : null
  const mergeChecks = task.checks !== null && task.checks.head_sha === task.merge_sha
  const checksLabel = mergeChecks ? 'Обязательные проверки итогового commit' : 'Обязательные проверки PR'
  return (
    <section aria-labelledby="task-pr-heading" className="grid gap-2 text-sm">
      <h3 id="task-pr-heading" className="font-medium">
        Pull request
      </h3>
      {task.pr_url ? (
        <a
          href={task.pr_url}
          target="_blank"
          rel="noopener noreferrer"
          className="tap-target w-fit underline underline-offset-4"
        >
          PR #{task.pr_number}
        </a>
      ) : (
        <p className="text-muted-foreground">PR ещё не открыт.</p>
      )}
      {task.merge_sha && (
        <p>
          PR слит в main, итоговый commit{' '}
          {mergeUrl ? (
            <a
              href={mergeUrl}
              target="_blank"
              rel="noopener noreferrer"
              aria-label={`Итоговый commit ${task.merge_sha.slice(0, 7)}`}
              className="tap-target font-mono underline underline-offset-4"
            >
              {task.merge_sha.slice(0, 7)}
            </a>
          ) : (
            <code className="font-mono">{task.merge_sha.slice(0, 7)}</code>
          )}
        </p>
      )}
      {task.checks && (
        <div className="grid gap-1">
          <p className="text-muted-foreground">
            {checksLabel} для <code className="font-mono">{task.checks.head_sha.slice(0, 7)}</code>
          </p>
          <ul aria-label={checksLabel} className="grid gap-1">
            {task.checks.checks.map((check) => (
              <li key={check.name} className="flex flex-wrap items-center gap-2">
                <code className="font-mono">{check.name}</code>
                <Badge variant={checkVariant(check)}>{checkLabel(check)}</Badge>
                {check.url && (
                  <a
                    href={check.url}
                    target="_blank"
                    rel="noopener noreferrer"
                    aria-label={`Журнал проверки ${check.name}`}
                    className="tap-target underline underline-offset-4"
                  >
                    Журнал
                  </a>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  )
}

function ReviewPanel({ review, current }: { review: PullRequestReview; current: boolean }) {
  return (
    <section aria-labelledby="task-review-heading" className="grid gap-2 text-sm">
      <h3 id="task-review-heading" className="flex flex-wrap items-center gap-2 font-medium">
        Решение агента ревью PR
        <Badge variant={review.verdict === 'approve' ? 'secondary' : 'destructive'}>
          {REVIEW_VERDICT_LABELS[review.verdict]}
        </Badge>
      </h3>
      <p className="text-muted-foreground">
        {!current && 'Решение относится к другой редакции PR. '}Для head <code className="font-mono">{review.head_sha.slice(0, 7)}</code>,{' '}
        <time dateTime={review.created_at}>{formatDateTime(review.created_at)}</time>
      </p>
      <p>{review.reasons}</p>
      {review.owner_summary && (
        <div className="grid gap-1">
          <h4 className="font-medium">Сводка для владельца</h4>
          <p className="whitespace-pre-wrap">{review.owner_summary}</p>
        </div>
      )}
      {review.required_changes.length > 0 && (
        <div className="grid gap-1">
          <h4 className="font-medium">Что изменить</h4>
          <ul aria-label="Что изменить" className="list-disc pl-5">
            {review.required_changes.map((change) => (
              <li key={change}>{change}</li>
            ))}
          </ul>
        </div>
      )}
      <div className="grid gap-1">
        <h4 className="font-medium">Чек-лист</h4>
        <ul aria-label="Чек-лист агента ревью" className="grid gap-1">
          {review.checklist.map((item) => (
            <li key={item.item} className="flex flex-wrap items-center gap-2">
              <Badge variant={item.ok ? 'secondary' : 'destructive'}>{item.ok ? 'В порядке' : 'Замечание'}</Badge>
              <span>{CHECKLIST_LABELS[item.item] ?? item.item}</span>
              {item.note && <span className="text-muted-foreground">{item.note}</span>}
            </li>
          ))}
        </ul>
      </div>
    </section>
  )
}

function OwnerReviewPanel({ task }: { task: Task }) {
  const owner = task.owner_review
  if (!owner) return null
  if (owner.head_sha !== task.head_sha) {
    return <p className="muted">Отзыв владельца относится к другой редакции PR <code>{owner.head_sha.slice(0, 7)}</code>.</p>
  }
  if (owner.state === 'requested' && !needsOwner(task)) return null
  const link = task.pr_url ? (
    <a href={task.pr_url} target="_blank" rel="noreferrer" className="underline">
      PR #{task.pr_number}
    </a>
  ) : 'PR'
  const requested = owner.state === 'requested'
  const rejected = owner.state === 'changes_requested'
  return (
    <section aria-labelledby="task-owner-heading" className="grid gap-1 text-sm">
      <h3 id="task-owner-heading" className="font-medium">
        Одобрение владельца
      </h3>
      <p role="status" className={rejected ? 'text-destructive' : undefined}>
        {link}.{' '}
        {requested ? 'Ждёт одобрения владельца на GitHub. Слияние возможно только после одобрения.'
          : rejected ? <>Владелец {owner.login} отклонил изменения. PR закрыт.</>
          : <>Владелец {owner.login} одобрил версию <code className="font-mono">{owner.head_sha.slice(0, 7)}</code>.</>}
      </p>
      {rejected && <p>Комментарий владельца: {owner.comment || 'не указан'}</p>}
    </section>
  )
}

function DiffView({ task, run }: Pick<TaskCardProps, 'task' | 'run'>) {
  const [diff, setDiff] = useState<Loadable<string>>({ state: 'loading' })
  useEffect(() => {
    let active = true
    run(() => taskDiff(task.id)).then(
      (value) => active && setDiff({ state: 'ready', value }),
      (error: unknown) => {
        const result = failed<string>(error)
        if (active && result) setDiff(result)
      },
    )
    return () => {
      active = false
    }
  }, [task.id, task.version, run])
  const files = task.changed_files.length
  if (diff.state === 'loading') return <p role="status" className="text-sm text-muted-foreground">Загружаем diff…</p>
  if (diff.state === 'error') {
    const { error } = diff
    if (error.status === 404 || error.status === 413) {
      return (
        <p className="text-sm text-muted-foreground">
          Недоступно. {error.status === 404 ? 'Рабочая копия задачи не найдена в Factory.' : error.message}
          {files > 0 && ` Список изменённых файлов есть в сводке «Изменения» (файлов: ${files}).`}
        </p>
      )
    }
    return (
      <p role="alert" className="text-sm text-destructive">
        Ошибка загрузки diff. {error.message}
      </p>
    )
  }
  if (diff.value === '') {
    return (
      <p className="text-sm text-muted-foreground">
        Пусто: рабочая копия совпадает с исходной версией.
        {files > 0 && ` При этом в сводке изменённых файлов: ${files}. Список записан при последнем commit задачи, а diff строится по рабочей копии от текущей исходной версии, поэтому источники могут расходиться. Версию в PR смотрите на GitHub.`}
      </p>
    )
  }
  return <DiffText text={diff.value} />
}

function DiffText({ text }: { text: string }) {
  const [full, setFull] = useState(false)
  const toggle = useRef<HTMLButtonElement>(null)
  const collapsed = useRef(false)
  const id = useId()
  const lines = text.replace(/\n$/, '').split('\n').length
  useLayoutEffect(() => {
    if (!collapsed.current) return
    collapsed.current = false
    toggle.current?.scrollIntoView?.({ block: 'nearest' })
  }, [full])
  return (
    <>
      <p className="text-sm text-muted-foreground">Строк в diff: {lines}.</p>
      <pre
        id={id}
        tabIndex={0}
        aria-label="Unified diff"
        className={`${full ? '' : 'max-h-96 '}overflow-auto rounded-md bg-muted p-3 font-mono text-xs whitespace-pre-wrap`}
      >
        {text}
      </pre>
      <button ref={toggle} type="button" className="textlink justify-self-start" aria-controls={id} aria-expanded={full} onClick={() => {
        collapsed.current = full
        setFull(!full)
      }}>
        {full ? 'Свернуть diff' : 'Показать diff полностью'}
      </button>
    </>
  )
}

function ReportView({ task, run }: Pick<TaskCardProps, 'task' | 'run'>) {
  const [report, setReport] = useState<Loadable<CheckReport>>({ state: 'loading' })
  useEffect(() => {
    let active = true
    run(() => taskChecks(task.id)).then(
      (value) => active && setReport({ state: 'ready', value }),
      (error: unknown) => {
        const result = failed<CheckReport>(error)
        if (active && result) setReport(result)
      },
    )
    return () => {
      active = false
    }
  }, [task.id, task.version, run])
  if (report.state === 'loading') return <p className="text-sm text-muted-foreground">{LOADING}</p>
  if (report.state === 'error') {
    return (
      <p role="alert" className="text-sm text-destructive">
        {report.error.message}
      </p>
    )
  }
  const { value } = report
  if (value.task_id !== task.id) return <p role="alert">Отчёт относится к другой задаче.</p>
  const commit = task.merge_sha || task.head_sha
  if (value.checks.length === 0) {
    return <p className="text-sm text-muted-foreground">Проверки ещё не запускались.</p>
  }
  return (
    <>
      {!commit || !value.commit_sha ? <p className="muted">Версия отчёта не подтверждена.</p>
        : commit !== value.commit_sha && (
          <p className="note warn">Отчёт относится к другой редакции. Текущая версия <code>{commit.slice(0, 7)}</code>.</p>
        )}
      {task.spec && value.spec_hash && value.spec_hash !== task.spec.spec_hash && (
        <p className="note warn">Отчёт относится к другой версии требований.</p>
      )}
      <dl className="grid grid-cols-1 gap-x-3 gap-y-1 text-sm sm:grid-cols-[auto_minmax(0,1fr)]">
        <dt className="text-muted-foreground">Commit</dt>
        <dd className="font-mono break-all">{value.commit_sha ?? MISSING}</dd>
        <dt className="text-muted-foreground">Хеш требований</dt>
        <dd className="font-mono">{value.spec_hash ?? MISSING}</dd>
        <dt className="text-muted-foreground">Хеш проверок</dt>
        <dd className="font-mono">{value.suite_hash ?? MISSING}</dd>
      </dl>
      <div className="overflow-x-auto">
        <table className="local-checks w-full text-left text-sm">
          <caption className="sr-only">Результаты проверок</caption>
          <thead className="text-muted-foreground">
            <tr>
              <th scope="col" className="py-1 pr-3 font-medium">Команда</th>
              <th scope="col" className="py-1 pr-3 font-medium">Exit code</th>
              <th scope="col" className="py-1 pr-3 font-medium">Длительность</th>
              <th scope="col" className="py-1 font-medium">Артефакты</th>
            </tr>
          </thead>
          <tbody>
            {value.checks.map((check, index) => (
              <tr key={`${index}:${check.command}`} className="border-t align-top">
                <td data-label="Команда" className="py-2 pr-3 font-mono">{check.command}</td>
                <td data-label="Код выхода" className="py-2 pr-3">
                  <Badge variant={check.exit_code === 0 ? 'secondary' : 'destructive'}>
                    {check.exit_code}
                  </Badge>
                </td>
                <td data-label="Длительность" className="py-2 pr-3">{(check.duration_ms / 1000).toFixed(1)} с</td>
                <td data-label="Артефакты" className="py-2 font-mono text-xs">
                  {check.artifact_urls.length === 0 && 'Файлов нет'}
                  {check.artifact_urls.map((url) => (
                    <div key={url}>
                      <a
                        href={apiUrl(url)}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="tap-target underline underline-offset-4"
                      >
                        {url.split('/').pop()}
                      </a>
                    </div>
                  ))}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  )
}

function TaskDescription({ text }: { text: string }) {
  const ref = useRef<HTMLParagraphElement>(null)
  const [expanded, setExpanded] = useState(false)
  const [overflows, setOverflows] = useState(false)

  useLayoutEffect(() => {
    if (expanded) return
    const measure = () => {
      const node = ref.current
      if (node) setOverflows(node.scrollHeight > node.clientHeight + 1)
    }
    measure()
    window.addEventListener('resize', measure)
    return () => window.removeEventListener('resize', measure)
  }, [text, expanded])

  return (
    <section aria-labelledby="task-description-heading" className="grid gap-1 text-sm">
      <h3 id="task-description-heading" className="font-medium">
        Описание
      </h3>
      <p id="task-description" ref={ref} className={expanded ? 'whitespace-pre-wrap' : 'line-clamp-4 whitespace-pre-wrap'}>
        {text}
      </p>
      {(overflows || expanded) && (
        <Button
          type="button"
          variant="link"
          size="sm"
          className="w-fit px-0"
          aria-expanded={expanded}
          aria-controls="task-description"
          onClick={() => setExpanded((value) => !value)}
        >
          {expanded ? 'Свернуть' : 'Показать полностью'}
        </Button>
      )}
    </section>
  )
}

function SpecPanel({ task }: { task: Task }) {
  if (task.rejection_reason) {
    return (
      <div className="grid gap-2 text-sm">
        <p className="font-medium text-destructive">Задача отклонена фильтром приёма</p>
        <p>{task.rejection_reason}</p>
      </div>
    )
  }
  if (!task.spec) {
    return <p className="text-sm text-muted-foreground">Требования ещё не подготовлены.</p>
  }
  return (
    <div className="grid gap-3 text-sm">
      <p className="text-muted-foreground">
        Версия требований {task.spec.version}, <code className="font-mono">{task.spec.spec_hash}</code>
      </p>
      <p>{task.spec.summary}</p>
      <div className="grid gap-1">
        <h3 className="font-medium">Критерии приёмки</h3>
        <ul className="list-disc pl-5">
          {task.spec.acceptance_criteria.map((criterion) => (
            <li key={criterion}>{criterion}</li>
          ))}
        </ul>
      </div>
      {task.spec.plan.length > 0 && (
        <div className="grid gap-1">
          <h3 className="font-medium">План реализации</h3>
          <ol className="list-decimal pl-5">
            {task.spec.plan.map((step, index) => (
              <li key={index}>{step}</li>
            ))}
          </ol>
        </div>
      )}
      {task.spec.sources.length > 0 && (
        <div className="grid gap-1">
          <h3 className="font-medium">Источники</h3>
          <ul className="list-disc pl-5">
            {task.spec.sources.map((source) => (
              <li key={source.url}>
                <a
                  href={source.url}
                  target="_blank"
                  rel="noreferrer"
                  className="tap-target underline underline-offset-4"
                >
                  {source.title}
                </a>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  )
}
