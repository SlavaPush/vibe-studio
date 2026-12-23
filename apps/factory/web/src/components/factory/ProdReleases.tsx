import { useState, type ReactNode } from 'react'
import { createProdRelease, type Run } from '@/api/client'
import type { ProdRelease, ProdReleaseState, ReleaseCandidate, Task } from '@/api/types'
import { ConfirmButton, DecisionMessage, StaleConfirmation, useConfirmation } from '@/components/factory/DecisionControls'
import { AuthorTime } from '@/components/factory/DecisionHistory'
import { Icon } from '@/components/factory/Icon'
import { QaBuildLink } from '@/components/factory/ReleaseQueue'
import { taskUrl } from '@/lib/factory-state'
import { formatDateTime, prodReleaseView, unverifiedProd } from '@/lib/labels'
import { newDecision, useDecision } from '@/lib/use-decision'
import type { ProdReading } from '@/lib/use-prod-releases'

const HEADING = 'prod-heading'
const HISTORY_LIMIT = 5

interface ProdReleasesProps {
  reading: ProdReading
  releases: ReleaseCandidate[]
  tasks: Task[]
  run: Run
  onRefresh: () => void
  readOnly: boolean
}

function TaskLink({ task }: { task: Task | undefined }) {
  return task && <a className="tap-target underline" href={taskUrl(task.id)}>{task.title}</a>
}

interface VersionProps {
  name: string
  sha: string | null
  unverified?: string | null
  children?: ReactNode
}

function Version({ name, sha, unverified, children }: VersionProps) {
  return (
    <div>
      <dt>{name}</dt>
      <dd>
        {!sha ? <span className="muted">Нет данных</span>
          : unverified ? <span className="signal warn mt-1">{unverified}</span>
          : <code title={sha}>{sha.slice(0, 7)}</code>}
        {sha && <span className="summary">{children}<QaBuildLink sha={sha} label="Проверки в QA Studio" /></span>}
      </dd>
    </div>
  )
}

function ReleaseEntry({ release, tasks, live }: { release: ProdRelease; tasks: Task[]; live?: boolean }) {
  const view = prodReleaseView(release)
  return (
    <div className="prod-release">
      <div role={live ? 'status' : undefined}>
        <span className={`signal ${view.tone}`}><Icon name={view.icon} />{view.label}</span>
        <p>{view.text}</p>
        {release.reason && <p>{release.reason}</p>}
      </div>
      <p className="summary">
        <code title={release.commit_sha}>{release.commit_sha.slice(0, 7)}</code>
        {' · выпуск подтвердил участник '}
        <AuthorTime name={release.participant_name} at={release.created_at} />
        {release.finished_at && (
          <> · завершён <time dateTime={release.finished_at}>{formatDateTime(release.finished_at)}</time></>
        )}
      </p>
      <p className="summary"><TaskLink task={tasks.find((task) => task.id === release.task_id)} /></p>
    </div>
  )
}

export function ProdReleases({ reading, releases, tasks, run, onRefresh, readOnly }: ProdReleasesProps) {
  const { state, loading, error } = reading
  const [offered, setOffered] = useState<string | null>(null)
  const stageSha = state?.stage_sha ?? null
  const prodSha = state?.prod_sha ?? null
  const changed = offered !== stageSha
  const confirmation = useConfirmation(
    !readOnly && !!state?.can_release && !changed,
    readOnly ? 'Связь с Factory потеряна.'
      : changed ? `На stage теперь версия ${stageSha?.slice(0, 7) ?? 'без данных'}. Проверьте её и подтвердите выпуск заново.`
      : 'Состояние выпуска изменилось. Проверьте версии stage и prod и подтвердите выпуск заново.',
    HEADING,
  )
  const decision = useDecision<'release_prod'>(
    'prod',
    ({ commit_sha = '', idempotency_key }) =>
      run(() => createProdRelease({ commit_sha, idempotency_key })).then((release) => ({ decision_id: release.id })),
    onRefresh,
    0,
    {
      slowText: 'Решение записано, обновляем состояние prod…',
      settled: (id) => !!state?.releases.some((release) => release.id === id),
    },
  )
  const [latest, ...previous] = state?.releases ?? []
  const stopped = latest?.status === 'stopped'
  const unverified = state && unverifiedProd(state, error)
  const [refreshedFrom, setRefreshedFrom] = useState<ProdReleaseState | null>(null)
  if (refreshedFrom && state !== refreshedFrom) {
    setRefreshedFrom(null)
    decision.dismiss()
    confirmation.dismiss()
  }
  const refresh = () => {
    if (!decision.pending) setRefreshedFrom(state)
    onRefresh()
  }
  const taskOf = (sha: string | null) => {
    const release = releases.find((item) => item.kind === 'release' && item.commit_sha === sha)
    return tasks.find((task) => task.id === release?.task_id)
  }

  return (
    <section id="prod" aria-labelledby={HEADING} className="panel pad prod">
      <div className="sectionhead">
        <h2 id={HEADING} tabIndex={-1}>Выпуск на prod</h2>
        <div className="flex items-center gap-3">
          <span role="status" className="summary">{loading && state && 'Обновляем…'}</span>
          <button type="button" className="textlink" onClick={refresh}>Обновить</button>
        </div>
      </div>
      {error && (
        <p role="alert" className="mt-3 text-sm text-destructive">
          Не удалось получить состояние prod. {error}{state && ' Показаны прежние данные.'}
        </p>
      )}
      {!state && !error && (
        <p role="status" className="muted mt-3">Проверяем версии stage и prod. Это может занять до 30 секунд.</p>
      )}
      {state && (
        <>
          <dl className="versions">
            <Version name="stage" sha={stageSha}>
              {!state.configured && <span>Последняя зарегистрированная версия</span>}
              <TaskLink task={taskOf(stageSha)} />
            </Version>
            <Icon name="arrow" />
            <Version name="prod" sha={prodSha} unverified={unverified}>
              <span>
                Последняя зарегистрированная версия{unverified && <>: <code title={prodSha ?? undefined}>{prodSha?.slice(0, 7)}</code></>}
              </span>
              {!error && state.live_sha && state.live_sha !== prodSha && (
                <span>Фактическая версия в Render: <code title={state.live_sha}>{state.live_sha.slice(0, 7)}</code></span>
              )}
              <TaskLink task={taskOf(prodSha)} />
            </Version>
          </dl>
          <div className="release-action">
            <ConfirmButton
              open={confirmation.open}
              onOpenChange={(open) => {
                if (open) setOffered(stageSha)
                confirmation.onOpenChange(open)
              }}
              label="Выпустить на prod"
              title="Выпустить версию stage на prod?"
              description={
                <>
                  <span className="block">Новая версия: <code>{offered}</code></span>
                  <span className="mt-2 block">
                    {unverified ? `${unverified}. Последняя зарегистрированная версия: ` : 'Сейчас на prod: '}<code>{prodSha}</code>
                  </span>
                  <span className="mt-2 block">
                    После деплоя Factory проверит новую версию. Если проверка не пройдёт, Factory автоматически вернёт prod к прежней версии.
                  </span>
                </>
              }
              disabled={readOnly || !state.can_release || decision.pending}
              describedBy={state.unavailable_reason ? 'prod-unavailable' : stopped ? 'prod-stopped' : undefined}
              focusOnConfirm={HEADING}
              onConfirm={() => {
                setRefreshedFrom(null)
                void decision.submit({ ...newDecision('release_prod', 0), commit_sha: offered ?? '' })
              }}
            />
            {state.unavailable_reason && <p id="prod-unavailable">{state.unavailable_reason}</p>}
          </div>
          {stopped && (
            <p id="prod-stopped" className="summary">
              Предыдущий выпуск остановлен. Сначала проверьте prod вручную. Повторный выпуск доступен, только когда в Render работает
              версия из реестра сред или версия, которую опубликовала сама Factory.
            </p>
          )}
          <StaleConfirmation text={confirmation.stale} />
          <DecisionMessage
            notice={decision.pending || decision.notice?.tone === 'error' ? decision.notice : null}
            readOnly={readOnly}
            pending={decision.pending}
            onRetry={(body) => void decision.submit(body)}
          />
          {latest
            ? <ReleaseEntry release={latest} tasks={tasks} live />
            : state.configured && <p className="muted mt-3">Выпусков на prod ещё не было.</p>}
          {previous.length > 0 && (
            <details>
              <summary>Предыдущие выпуски на prod</summary>
              <ol>
                {previous.slice(0, HISTORY_LIMIT).map((release) => (
                  <li key={release.id}><ReleaseEntry release={release} tasks={tasks} /></li>
                ))}
              </ol>
            </details>
          )}
        </>
      )}
    </section>
  )
}
