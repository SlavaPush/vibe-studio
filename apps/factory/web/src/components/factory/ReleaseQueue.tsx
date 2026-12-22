import { useId, useState } from 'react'
import { decideRelease, type Run } from '@/api/client'
import type {
  DecisionRecord,
  MergeQueueState,
  Participant,
  ReleaseCandidate,
  ReleaseDecision,
  ReleaseQueueState,
  ReleaseStatus,
  Task,
  VerifyResult,
} from '@/api/types'
import { ConfirmButton, DecisionMessage, StaleConfirmation, useConfirmation } from '@/components/factory/DecisionControls'
import { AuthorTime, RecordedDecision, ReleaseOrigin } from '@/components/factory/DecisionHistory'
import { Icon } from '@/components/factory/Icon'
import { MergeQueueSummary } from '@/components/factory/MergeQueue'
import { confirmedSha, focusWhenUnavailable, qaBuildUrl, stageHolder, stageReleasing, taskUrl, verifiedSha } from '@/lib/factory-state'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Textarea } from '@/components/ui/textarea'
import {
  DECISION_LABELS,
  RELEASE_ORIGIN_LABELS,
  RELEASE_STATUS_LABELS,
  STAGE_RELEASING,
  STAGE_STATE_LABELS,
  formatDateTime,
  shortTime,
} from '@/lib/labels'
import { RELEASE_ADMIN_ONLY, canAct } from '@/lib/permissions'
import { newDecision, useDecision } from '@/lib/use-decision'

const QUEUE_STATUSES: readonly ReleaseStatus[] = ['pending', 'deploying', 'verifying', 'rolling_back']
const FIX_SHA = /^[0-9a-f]{40}$/
const REASON_LIMIT = 500
const RELEASE_SLOW = 'Решение записано, обновляем выпуск…'

function pendingReleases(releases: ReleaseCandidate[], queue: ReleaseQueueState | null) {
  const active = queue?.active_release_id
  return releases.filter((release) => QUEUE_STATUSES.includes(release.status))
    .sort((a, b) => Number(b.id === active) - Number(a.id === active))
}

interface ReleaseQueueProps {
  releases: ReleaseCandidate[]
  tasks: Task[]
  queue: ReleaseQueueState | null
  participant: Participant
  run: Run
  onRefresh: (release: ReleaseCandidate) => void
  onOpenTask: (id: string) => void
  readOnly?: boolean
  qa?: string | null
}

interface ReleaseItemProps {
  release: ReleaseCandidate
  task: Task | undefined
  tasks: Task[]
  qa: string | null
  queue: ReleaseQueueState | null
  releases: ReleaseCandidate[]
  participant: Participant
  run: Run
  onRefresh: (release: ReleaseCandidate) => void
  onOpenTask: (id: string) => void
  readOnly?: boolean
}

function useReleaseDecision(
  form: string,
  release: ReleaseCandidate,
  run: Run,
  onRefresh: (release: ReleaseCandidate) => void,
  settled?: (decisionId: string | null) => boolean,
) {
  return useDecision<ReleaseDecision>(
    `release:${release.id}:${form}`,
    (body) => run(() => decideRelease(release.id, body)),
    () => onRefresh(release),
    release.version,
    { slowText: RELEASE_SLOW, settled },
  )
}

function rollbackQueued(release: ReleaseCandidate, releases: ReleaseCandidate[]): boolean {
  return releases.some(
    (other) =>
      other.kind === 'rollback' &&
      other.commit_sha === release.expected_previous_sha &&
      other.expected_previous_sha === release.commit_sha &&
      QUEUE_STATUSES.includes(other.status),
  )
}

function verifyText(verify: VerifyResult, sha: string): string {
  if (verify.ok && verifiedSha(verify, sha)) return `пройдена (попыток: ${verify.attempts})`
  if (verify.ok) {
    const other = verify.expected_sha === sha ? '' : ', проверка относится к другому commit'
    return `${verify.health ? 'сервис отвечает' : 'нет ответа /healthz'}, совпадение сборки с commit не подтверждено${other}. ` +
      `Ожидался ${verify.expected_sha}, /api/version: ${verify.version ?? 'нет данных'}, страница: ${verify.page_version ?? 'нет данных'}`
  }
  const fault = verify.fault ? 'управляемый сбой FACTORY_VERIFY_FAULT; ' : ''
  return `не пройдена: ${fault}${verify.error ?? 'нет данных'}`
}

function unconfirmedReason(release: ReleaseCandidate): string {
  if (release.verify?.ok) return 'Сервис отвечает, но совпадение сборки с этим commit не подтверждено.'
  if (release.verify) return 'Проверка после деплоя не подтвердила эту версию.'
  if (release.status === 'superseded') return `Отдельно не публиковался: вошёл в ${release.superseded_by ?? 'новый выпуск'}.`
  if (release.status === 'revoked') return 'Кандидат отозван до деплоя.'
  if (!release.deploy) return 'Деплоя этой версии не было.'
  return 'Версия ещё не подтверждена проверкой после деплоя.'
}

function QaBuildLink({ qa, sha, label = 'Проверки этой сборки' }: { qa: string | null; sha: string; label?: string }) {
  const href = qaBuildUrl(qa, sha)
  if (!href) return <span className="text-muted-foreground">{qa ? 'Полный SHA неизвестен.' : 'Адрес QA Studio не настроен.'}</span>
  return (
    <a className="tap-target underline" href={href} referrerPolicy="no-referrer" title={sha}>
      {label} <code>{sha.slice(0, 7)}</code>
    </a>
  )
}

function QaChecks({ release, qa }: { release: ReleaseCandidate; qa: string | null }) {
  const sha = confirmedSha(release)
  const restored = release.rollback ? verifiedSha(release.rollback.verify, release.rollback.target_sha) : null
  return (
    <>
      <dt className="text-muted-foreground">Проверки в QA Studio</dt>
      <dd className="grid gap-1">
        {sha ? <QaBuildLink qa={qa} sha={sha} /> : <span className="text-muted-foreground">Ссылки нет. {unconfirmedReason(release)}</span>}
        {restored && <QaBuildLink qa={qa} sha={restored} label="Версия после отката" />}
      </dd>
    </>
  )
}

function stageLabel(release: ReleaseCandidate): string | null {
  if (!release.stage_state) return null
  return stageReleasing(release) ? STAGE_RELEASING : STAGE_STATE_LABELS[release.stage_state]
}

function StageAccess({ release }: { release: ReleaseCandidate }) {
  const label = stageLabel(release)
  if (!label) return null
  const releasing = stageReleasing(release)
  return (
    <>
      <dt className="text-muted-foreground">Доступ к stage</dt>
      <dd className="grid gap-1">
        <span>
          {label}
          {release.stage_initiator && <>, инициатор <bdi>{release.stage_initiator}</bdi></>}
        </span>
        {release.stage_wait && <span className={releasing ? 'text-muted-foreground' : undefined}>{release.stage_wait}</span>}
        {releasing && (
          <span className="text-muted-foreground">
            Фабрика повторит освобождение. Очередь этого обращения не ждёт, действующего держателя показывает реестр сред.
          </span>
        )}
      </dd>
    </>
  )
}

function Composition({ release, releases, tasks, onOpenTask }: Pick<ReleaseItemProps, 'release' | 'releases' | 'onOpenTask'> & { tasks: Task[] }) {
  const included = releases.filter((other) => other.superseded_by === release.id)
  if (included.length === 0) return null
  return (
    <>
      <dt className="text-muted-foreground">Состав версии</dt>
      <dd>
        <ul className="grid gap-1">
          {[release, ...included].map((item) => {
            const task = tasks.find((entry) => entry.id === item.task_id)
            return (
              <li key={item.id}>
                <span className="font-mono">{item.id}</span>
                {' · '}
                {task ? (
                  <button type="button" className="tap-target text-left underline" onClick={() => onOpenTask(task.id)}>
                    {task.title}
                  </button>
                ) : `задача ${item.task_id}`}
              </li>
            )
          })}
        </ul>
      </dd>
    </>
  )
}

function prLabel(url: string): string {
  const number = /\/pull\/(\d+)/.exec(url)?.[1]
  return number ? `PR #${number}` : 'PR'
}

function Decisions({ title, records }: { title: string; records: DecisionRecord[] }) {
  if (records.length === 0) return null
  return (
    <>
      <dt className="text-muted-foreground">{title}</dt>
      <dd>
        <ol className="grid gap-1">
          {records.map((record) => <li key={record.decision_id}><RecordedDecision record={record} /></li>)}
        </ol>
      </dd>
    </>
  )
}

function ReleaseItem({
  release,
  task,
  tasks,
  qa,
  queue,
  releases,
  participant,
  run,
  onRefresh,
  onOpenTask,
  readOnly,
}: ReleaseItemProps) {
  const action: ReleaseDecision = QUEUE_STATUSES.includes(release.status) ? 'resume_releases' : 'rollback'
  const queued = action === 'rollback' && rollbackQueued(release, releases)
  const created = (decisionId: string | null) =>
    decisionId !== null && releases.some((other) => other.origin_decision_id === decisionId)
  const decision = useReleaseDecision(action, release, run, onRefresh, action === 'rollback' ? created : undefined)
  const reasonId = useId()
  const [reason, setReason] = useState('')
  const start = () => {
    const body = newDecision(action, release.version)
    const text = reason.trim()
    void decision.submit(action === 'rollback' && text ? { ...body, reason: text } : body)
  }
  const active = queue?.active_release_id === release.id
  const halted = action === 'resume_releases' && !!release.blocked_reason
  const statusId = `release-status-${release.id}`
  const permission = canAct(participant, release, action, queue)
  const confirmation = useConfirmation(
    !readOnly && permission.allowed && !queued,
    readOnly ? 'Связь с Factory потеряна.' : !permission.allowed ? permission.reason : 'Откат этого выпуска уже в очереди.',
    statusId,
  )

  return (
    <li className="grid gap-2 rounded-md border p-3 text-sm">
      <div id={statusId} tabIndex={-1} className="release-status flex flex-wrap items-center gap-2">
        <span className="font-medium">{release.id}</span>
        <Badge variant={release.status === 'failed' ? 'destructive' : 'secondary'}>
          {halted ? 'Остановлен' : RELEASE_STATUS_LABELS[release.status]}
        </Badge>
        {release.kind === 'rollback' && <Badge variant="outline">Откат</Badge>}
        {release.origin !== 'task' && release.kind === 'release' && (
          <Badge variant="outline">{RELEASE_ORIGIN_LABELS[release.origin]}</Badge>
        )}
        {release.is_published && <Badge variant="outline">Опубликован сейчас</Badge>}
        {active && !halted && <Badge variant="outline">Выполняется</Badge>}
        {task ? (
          <button
            type="button"
            className="tap-target min-w-0 text-left underline"
            aria-label={`Открыть задачу «${task.title}»`}
            title={task.title}
            onClick={() => onOpenTask(task.id)}
          >
            <span className="line-clamp-2">{task.title}</span>
          </button>
        ) : (
          <span className="text-muted-foreground">Задача {release.task_id}</span>
        )}
        {release.pr_url && (
          <a className="tap-target min-w-10 justify-center underline" href={release.pr_url} target="_blank" rel="noreferrer">
            {prLabel(release.pr_url)}
          </a>
        )}
      </div>
      <StaleConfirmation text={confirmation.stale} />
      <DecisionMessage
        notice={decision.notice}
        readOnly={readOnly}
        pending={decision.pending}
        onRetry={(body) => void decision.submit(body)}
      />
      <dl className="grid grid-cols-1 gap-x-3 gap-y-1 sm:grid-cols-[auto_minmax(0,1fr)]">
        <dt className="text-muted-foreground">Заказчик</dt>
        <dd>{task ? <AuthorTime name={task.owner_name} at={task.created_at} /> : 'Нет данных о заказчике.'}</dd>
        {task && <Decisions title="Решения по задаче" records={task.decisions} />}
        {release.origin !== 'task' && (
          <>
            <dt className="text-muted-foreground">Основание выпуска</dt>
            <dd><ReleaseOrigin release={release} releases={releases} /></dd>
          </>
        )}
        <Decisions title="Решения по выпуску" records={release.decisions} />
        <dt className="text-muted-foreground">Commit</dt>
        <dd className="font-mono break-all">{release.commit_sha}</dd>
        <dt className="text-muted-foreground">Предыдущая версия</dt>
        <dd className="font-mono break-all">{release.expected_previous_sha}</dd>
        <dt className="text-muted-foreground">Проверки CI</dt>
        <dd className="font-mono">{release.ci_run_ids.join(', ') || 'нет'}</dd>
        <dt className="text-muted-foreground">Создан</dt>
        <dd>
          <time dateTime={release.created_at}>{formatDateTime(release.created_at)}</time>
        </dd>
        {release.superseded_by && (
          <>
            <dt className="text-muted-foreground">В составе</dt>
            <dd className="font-mono">{release.superseded_by}</dd>
          </>
        )}
        <Composition release={release} releases={releases} tasks={tasks} onOpenTask={onOpenTask} />
        <QaChecks release={release} qa={qa} />
        {release.deploy && (
          <>
            <dt className="text-muted-foreground">Деплой Render</dt>
            <dd>
              <span className="font-mono">{release.deploy.render_status}</span>
              {release.deploy.finished_at && (
                <>
                  {', завершён '}
                  <time dateTime={release.deploy.finished_at}>
                    {formatDateTime(release.deploy.finished_at)}
                  </time>
                </>
              )}
              {release.deploy.error && (
                <span className="text-destructive">, {release.deploy.error}</span>
              )}
            </dd>
          </>
        )}
        {release.verify && (
          <>
            <dt className="text-muted-foreground">Проверка после деплоя</dt>
            <dd className={release.verify.ok ? 'break-all' : 'break-all text-destructive'}>
              {verifyText(release.verify, release.commit_sha)}
            </dd>
          </>
        )}
        <StageAccess release={release} />
        {release.rollback && (
          <>
            <dt className="text-muted-foreground">Автоматический откат</dt>
            <dd><AuthorTime name="Factory" at={release.rollback.started_at} /></dd>
            <dt className="text-muted-foreground">Состояние отката</dt>
            <dd>
              {'к '}
              <span className="font-mono">{release.rollback.target_sha.slice(0, 7)}</span>
              {`, Render: ${release.rollback.render_status ?? 'запрос'}`}
              {release.rollback.verify && `, проверка ${verifyText(release.rollback.verify, release.rollback.target_sha)}`}
            </dd>
          </>
        )}
        {release.blocked_reason && (
          <>
            <dt className="text-muted-foreground">Причина остановки</dt>
            <dd className="text-destructive">{release.blocked_reason}</dd>
          </>
        )}
        {release.reason && (
          <>
            <dt className="text-muted-foreground">Причина отката</dt>
            <dd>{release.reason}</dd>
          </>
        )}
      </dl>
      {!readOnly && permission.allowed && (
        <div className="grid gap-2">
          {action === 'rollback' && (
            <>
              <Label htmlFor={reasonId}>Причина отката (необязательно, до {REASON_LIMIT} символов)</Label>
              <Textarea
                id={reasonId}
                className="max-w-md"
                maxLength={REASON_LIMIT}
                value={reason}
                onChange={(event) => setReason(event.target.value)}
              />
            </>
          )}
          <div>
            <ConfirmButton
              open={confirmation.open}
              onOpenChange={confirmation.onOpenChange}
              label={DECISION_LABELS[action]}
              title={action === 'rollback' ? `Откатить выпуск ${release.id}?` : `Возобновить выпуск ${release.id}?`}
              description={
                action === 'rollback'
                  ? `В очередь встанет кандидат отката на версию ${release.expected_previous_sha}.`
                  : release.status === 'pending'
                    ? 'Factory вернёт выпуск в очередь.'
                    : 'Фабрика сверит Render и опубликованную версию и освободит очередь. Если деплой ещё идёт, решение будет отклонено.'
              }
              disabled={decision.pending || queued}
              focusOnConfirm={statusId}
              onConfirm={start}
            />
          </div>
        </div>
      )}
    </li>
  )
}

type Confirmation = ReturnType<typeof useConfirmation>

interface BlockedProps {
  readOnly?: boolean
  blocked: ReleaseCandidate | undefined
  queue: ReleaseQueueState
  participant: Participant
  run: Run
  onRefresh: (release: ReleaseCandidate) => void
  retryConfirm: Confirmation
  onDraft: (filled: boolean) => void
}

function needsRetry(revert: ReleaseCandidate['revert']) {
  return revert?.status === 'needs_attention' && !(revert.source === 'auto' && revert.fix_sha)
}

function ResumeForm({ release, run, onRefresh, readOnly, retryConfirm, onDraft }: Pick<BlockedProps, 'run' | 'onRefresh' | 'readOnly' | 'retryConfirm' | 'onDraft'> & { release: ReleaseCandidate }) {
  const id = useId()
  const [fixSha, setFixSha] = useState('')
  const decision = useReleaseDecision('fix', release, run, onRefresh)
  const valid = FIX_SHA.test(fixSha)
  const retry = needsRetry(release.revert)
  return (
    <form
      hidden={readOnly}
      className="grid gap-2"
      onSubmit={(event) => {
        event.preventDefault()
        if (!valid || decision.pending || readOnly) return
        onDraft(false)
        void decision.submit({ ...newDecision('resume_releases', release.version), fix_sha: fixSha })
      }}
    >
      <Label htmlFor={id}>Исправляющий commit в main (fix_sha, 40 символов)</Label>
      <div className="flex flex-wrap gap-2">
        <Input
          readOnly={readOnly}
          id={id}
          className="max-w-md font-mono"
          value={fixSha}
          onChange={(event) => {
            const value = event.target.value.trim().toLowerCase()
            setFixSha(value)
            onDraft(value !== '')
          }}
          aria-invalid={fixSha !== '' && !valid}
        />
        <Button ref={focusWhenUnavailable('release-blocked-heading')} type="submit" disabled={readOnly || !valid || decision.pending}>
          {DECISION_LABELS.resume_releases}
        </Button>
        {!readOnly && retry && (
          <ConfirmButton
            open={retryConfirm.open}
            onOpenChange={retryConfirm.onOpenChange}
            label="Повторить revert-PR"
            title={`Повторить revert-PR выпуска ${release.id}?`}
            description="Фабрика закроет прежний revert-PR, если он открыт, заново создаст revert слияний фабрики от текущего main и откроет новый PR. Блокировка сохраняется до публикации исправления."
            disabled={decision.pending}
            focusOnConfirm="release-blocked-heading"
            onConfirm={() => void decision.submit(newDecision('resume_releases', release.version))}
          />
        )}
      </div>
      <DecisionMessage
        notice={decision.notice}
        readOnly={readOnly}
        pending={decision.pending}
        onRetry={(body) => void decision.submit(body)}
      />
    </form>
  )
}

function revertNeedsOwner(revert: ReleaseCandidate['revert']) {
  return revert?.status === 'active' && !!revert.head_sha &&
    revert.owner_review?.state === 'requested' && revert.owner_review.head_sha === revert.head_sha
}

function BlockedNotice({ blocked, queue, participant, run, onRefresh, readOnly, retryConfirm, onDraft }: BlockedProps) {
  const revert = blocked?.revert
  return (
    <section aria-labelledby="release-blocked-heading" className="grid gap-2 rounded-md border border-destructive p-3 text-sm">
      <h3 id="release-blocked-heading" tabIndex={-1} className="font-medium text-destructive">
        Выпуск заблокирован после отката {queue.release_blocked_by}
      </h3>
      <p>{queue.blocked_reason}</p>
      <p className="text-muted-foreground">
        До публикации исправления деплоятся только откаты и кандидаты, содержащие исправление.
      </p>
      {revert && (
        <p>
          {revert.source === 'auto' ? 'Revert-PR' : RELEASE_ORIGIN_LABELS.resume}
          {revert.pr_url && (
            <>
              {': '}
              <a className="tap-target min-w-10 justify-center underline" href={revert.pr_url} target="_blank" rel="noreferrer">
                PR #{revert.pr_number}
              </a>
            </>
          )}
          {revert.fix_sha && (
            <>
              {', commit '}
              <span className="font-mono">{revert.fix_sha.slice(0, 7)}</span>
            </>
          )}
          {`, состояние: ${REVERT_LABELS[revert.status]}`}
          {revertNeedsOwner(revert) && (
            <span>. Серверный контур: ждёт одобрения владельца на GitHub</span>
          )}
          {revert.reason && <span className="text-destructive">. {revert.reason}</span>}
        </p>
      )}
      {blocked && canAct(participant, blocked, 'resume_releases', queue).allowed && (
        <ResumeForm key={blocked.id} readOnly={readOnly} release={blocked} run={run} onRefresh={onRefresh} retryConfirm={retryConfirm} onDraft={onDraft} />
      )}
    </section>
  )
}

const REVERT_LABELS: Record<NonNullable<ReleaseCandidate['revert']>['status'], string> = {
  pending: 'ждёт начала',
  active: 'выполняется',
  needs_attention: 'требует внимания',
  merged: 'кандидат исправления создан',
}

export function ReleaseQueue({ releases, tasks, queue, participant, run, onRefresh, onOpenTask, readOnly, qa = null }: ReleaseQueueProps) {
  const pending = pendingReleases(releases, queue)
  const history = releases.filter((release) => !QUEUE_STATUSES.includes(release.status))
  const isAdmin = participant.role === 'admin'
  const blocked = queue?.release_blocked_by ? releases.find((release) => release.id === queue.release_blocked_by) : undefined
  const resumable = !!blocked && canAct(participant, blocked, 'resume_releases', queue).allowed
  const reason = readOnly ? 'Связь с Factory потеряна.'
    : !queue?.release_blocked_by ? 'Блокировка выпусков снята.'
    : !resumable ? 'Возобновление выпуска недоступно.'
    : `Повтор revert-PR больше не требуется: ${blocked?.revert ? REVERT_LABELS[blocked.revert.status] : 'revert-PR нет'}.`
  const retryConfirm = useConfirmation(!readOnly && resumable && needsRetry(blocked?.revert), reason, 'releases-heading')
  const draft = useConfirmation(resumable, reason, 'releases-heading')
  const item = (release: ReleaseCandidate) => (
    <ReleaseItem
      key={release.id}
      release={release}
      task={tasks.find((task) => task.id === release.task_id)}
      tasks={tasks}
      qa={qa}
      queue={queue}
      releases={releases}
      participant={participant}
      run={run}
      onRefresh={onRefresh}
      onOpenTask={onOpenTask}
      readOnly={readOnly}
    />
  )

  return (
    <Card>
      <CardHeader>
        <CardTitle>
          <h2 id="releases-heading" tabIndex={-1} className="text-lg">Выпуски vibe-chat</h2>
        </CardTitle>
      </CardHeader>
      <CardContent className="grid gap-4">
        {queue && !queue.configured && (
          <p role="status" className="text-sm text-destructive">
            Выпуск не настроен. {queue.configuration_error}
          </p>
        )}
        {!isAdmin && <p className="text-sm text-muted-foreground">{RELEASE_ADMIN_ONLY}</p>}
        {queue?.release_blocked_by && (
          <BlockedNotice
            readOnly={readOnly}
            blocked={blocked}
            queue={queue}
            participant={participant}
            run={run}
            onRefresh={onRefresh}
            retryConfirm={retryConfirm}
            onDraft={draft.onOpenChange}
          />
        )}
        <StaleConfirmation text={retryConfirm.stale ?? draft.stale} />
        {queue?.published_sha && (
          <p className="text-sm">
            {'Опубликована версия вне фабрики: '}
            <span className="font-mono">{queue.published_sha}</span>
          </p>
        )}
        <section aria-labelledby="release-queue-heading" className="grid gap-2">
          <h3 id="release-queue-heading" className="font-medium">
            Очередь выпуска
          </h3>
          {pending.length === 0 ? (
            <p className="text-sm text-muted-foreground">Очередь пуста.</p>
          ) : (
            <ul className="grid gap-2">{pending.map(item)}</ul>
          )}
        </section>
        <section aria-labelledby="release-history-heading" className="grid gap-2">
          <h3 id="release-history-heading" className="font-medium">
            История выпусков
          </h3>
          {history.length === 0 ? (
            <p className="text-sm text-muted-foreground">Выпусков ещё не было.</p>
          ) : (
            <ul className="grid gap-2">{history.map(item)}</ul>
          )}
        </section>
      </CardContent>
    </Card>
  )
}

interface ReleaseSummaryProps extends Pick<ReleaseQueueProps, 'releases' | 'tasks' | 'queue'> {
  updatedAt: string
  mergeQueue?: MergeQueueState | null
  qa?: string | null
}

export function ReleaseSummary({ releases, tasks, queue, updatedAt, mergeQueue = null, qa = null }: ReleaseSummaryProps) {
  const pending = pendingReleases(releases, queue)
  const active = pending.find((item) => item.id === queue?.active_release_id)
  const published = releases.find((item) => item.is_published)
  const blocked = releases.find((item) => item.id === queue?.release_blocked_by)
  const holder = stageHolder(releases)

  return (
    <aside className="panel context" aria-labelledby="queue-heading">
      <div className="sectionhead">
        <h2 id="queue-heading">Очередь выпусков</h2>
        <a href="#releases" className="history-link">История</a>
      </div>
      {queue && !queue.configured && <p className="hint">Выпуск не настроен. {queue.configuration_error}</p>}
      {queue?.release_blocked_by && (
        <p className="hint">
          Очередь заблокирована. {queue.blocked_reason}{' '}
          {blocked && revertNeedsOwner(blocked.revert)
            ? 'Исправление ждёт одобрения владельца на GitHub. '
            : queue.configured && blocked?.revert?.status === 'needs_attention' && 'Выпуск возобновляет администратор в Factory. '}
          <a className="underline" href="#releases">Подробнее об исправлении</a>
        </p>
      )}
      {holder && !pending.includes(holder) && (
        <p className="hint">
          stage держит выпуск {holder.id}
          {holder.stage_initiator && <>, инициатор <bdi>{holder.stage_initiator}</bdi></>}.
          {holder.stage_wait && ` ${holder.stage_wait}`}
        </p>
      )}
      {queue?.active_release_id && !active && <p className="hint">Обновляем сведения об активном выпуске.</p>}
      {pending.length === 0 && !queue?.active_release_id && <p className="muted">Очередь пуста.</p>}
      <ol className="queue">
        {pending.map((release) => {
          const task = tasks.find((item) => item.id === release.task_id)
          const started = release.deploy?.started_at ?? release.created_at
          const running = release === active && !release.blocked_reason
          const status = release.blocked_reason ? 'Остановлен'
            : release.status === 'deploying' ? 'Публикуется'
            : release.status === 'verifying' ? 'Проверка после публикации'
            : release.status === 'pending' && release.kind === 'release' ? 'Ждёт выпуска'
            : RELEASE_STATUS_LABELS[release.status]
          return (
            <li key={release.id}>
              <span className={running ? 'track active' : 'track'}>
                <Icon name={running ? 'run' : 'pending'} />
              </span>
              <div>
                <p className={running ? 'line-meta running' : 'line-meta'}>
                  {release.kind === 'rollback' && release.status !== 'rolling_back' && 'Откат · '}
                  {status}
                </p>
                {task
                  ? <a className="rowlink" href={taskUrl(task.id)}>{task.title}</a>
                  : <span>Задача {release.task_id}</span>}
                <span className="summary">
                  <code title={release.commit_sha}>{release.commit_sha.slice(0, 7)}</code> · с{' '}
                  <time dateTime={started} title={formatDateTime(started)}>{shortTime(started, updatedAt)} UTC</time>
                </span>
                {release.origin !== 'task' && (
                  <p className="mt-1 text-sm"><ReleaseOrigin release={release} releases={releases} /></p>
                )}
                {release.blocked_reason && (
                  <p className="text-destructive">
                    {release.blocked_reason}
                    {queue?.configured && (release.status === 'pending' || release === active) &&
                      ' Выпуск возобновляет администратор в Factory.'}
                  </p>
                )}
                {release.stage_state && release.stage_state !== 'released' && (
                  <p className={stageReleasing(release) ? 'summary' : undefined}>
                    {stageLabel(release)}.{release.stage_wait && ` ${release.stage_wait}`}
                  </p>
                )}
              </div>
              {task && <Icon name="next" />}
            </li>
          )
        })}
      </ol>
      {queue?.published_sha && (
        <div className="external">
          Опубликовано вне Factory <code title={queue.published_sha}>{queue.published_sha.slice(0, 7)}</code>
        </div>
      )}
      {published && (
        <div className="external">
          Опубликовано сейчас <code title={published.commit_sha}>{published.commit_sha.slice(0, 7)}</code>
          {confirmedSha(published)
            ? qaBuildUrl(qa, published.commit_sha) && <QaBuildLink qa={qa} sha={published.commit_sha} label="Проверки в QA Studio" />
            : published.verify && <span>Сборка не подтверждена проверкой</span>}
        </div>
      )}
      <MergeQueueSummary queue={mergeQueue} tasks={tasks} updatedAt={updatedAt} />
    </aside>
  )
}
