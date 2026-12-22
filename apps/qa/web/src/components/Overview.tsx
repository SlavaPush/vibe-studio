import { useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { ENVIRONMENTS, type EnvironmentName, type EnvironmentState, type Overview, type Run, type StageRequest, type Task } from '@/api/types'
import { Icon, type IconName } from '@/components/Icon'
import { BuildLink, type HistoryData } from '@/components/RunHistory'
import { CopyLine, Dialog } from '@/components/Workspace'
import { describeRequest, reasonText, stageBusy } from '@/lib/describe'
import { showTarget } from '@/lib/focus'
import { runPath, taskPath, taskTitle, utcTime } from '@/lib/history'
import { CONCLUSION, ENVIRONMENT_STATUS, QUEUE_KIND, RUNNER, RUN_STATUS, TASK_STATUS, formatTime, shortSha } from '@/lib/labels'

interface OverviewProps {
  data: HistoryData
  name: (run: Run) => string
}

function runIssue(run: Run, name: string) {
  const retry = run.conclusion === 'blocked' && run.reasons.includes('retry_missing')
  const details = run.reasons.filter((item) => run.conclusion !== 'fail' || item !== 'Тест не пройден.')
  const reason = retry
    ? 'Первая попытка не прошла. Для заключения нужна вторая попытка.'
    : [run.conclusion && CONCLUSION[run.conclusion], ...details.map(reasonText)].filter(Boolean).join(' · ')
  return {
    path: runPath(run), target: run.target, at: run.finished_at ?? run.created_at, title: name, reason,
    action: run.conclusion === 'fail' ? 'Открыть отчёт о сбое' : 'Открыть отчёт',
  }
}

function taskIssue(task: Task, overview: Overview) {
  const reason = task.reason ? reasonText(task.reason) : TASK_STATUS[task.status]
  return {
    path: taskPath(task.id), target: task.target, at: task.updated_at, title: taskTitle(task, overview),
    reason: `${reason} · Автор задачи — ${task.author.display_name}`,
    action: task.status === 'awaiting_approval' ? 'Открыть план' : 'Открыть задачу',
  }
}

export function Attention({ data, name }: OverviewProps) {
  const { runs, tasks, overview, now } = data
  const latest = new Set<string>()
  const issues = runs.filter((run) => {
    const key = `${run.task_id}/${run.target.environment}/${run.target.version_no}`
    if (latest.has(key)) return false
    if (run.status === 'finished') latest.add(key)
    return run.conclusion && run.conclusion !== 'pass'
  }).map((run) => runIssue(run, name(run)))
  for (const task of tasks) {
    if (!task.cancel && ['needs_input', 'awaiting_approval', 'failed'].includes(task.status)) issues.push(taskIssue(task, overview))
  }
  const [first, ...more] = issues.sort((a, b) => Date.parse(b.at) - Date.parse(a.at))
  if (!first) return (
    <section className="panel attention quiet focus">
      <h2 className="flag"><Icon name="inbox" />Требует внимания</h2>
      <h3>{tasks.length || runs.length ? 'Нет проверок для разбора' : 'Пока нет проверок'}</h3>
      <p>{tasks.length || runs.length ? 'Среди загруженных задач нет вопросов и ошибок подготовки. В последних запусках по сборкам нет проблемных результатов.' : 'Создайте задачу по тексту или запустите сохранённый сценарий.'}</p>
    </section>
  )
  return (
    <section className="panel attention focus">
      <div className="flagrow">
        <h2 className="flag"><Icon name="warning" />Требует внимания {more.length > 0 && <span className="tally">{issues.length}</span>}</h2>
        <span className="meta">
          {first.target.environment} · <code>{shortSha(first.target.commit_sha)}</code> · {utcTime(first.at, now)} UTC
        </span>
      </div>
      <h3><a href={first.path}>{first.title}</a></h3>
      <p>{first.reason}</p>
      <a className="textlink" href={first.path}>{first.action}<Icon name="arrow" /></a>
      {more.length > 0 && (
        <details className="mt-2">
          <summary>Ещё {more.length}</summary>
          <ul>{more.map((item) => (
            <li key={item.path} className="py-2">
              <a href={item.path} className="font-semibold underline">{item.title}</a>
              <p>{item.target.environment} · {shortSha(item.target.commit_sha)} · {formatTime(item.at)}</p>
              <p>{item.reason}</p>
            </li>
          ))}</ul>
        </details>
      )}
    </section>
  )
}

function availability(item: EnvironmentState, overview: Overview, outdated: boolean): { kind: string; icon: IconName; label: string; reason?: string } {
  const busy = stageBusy(overview)
  if (outdated || overview.runner === 'offline') return {
    kind: 'neutral', icon: 'inbox', label: 'Данные устарели',
    reason: outdated ? 'Нет связи с сервером. Дождитесь восстановления.' : 'Исполнитель не подключён, замеры среды не обновляются.',
  }
  if (item.status !== 'ready') return { kind: 'warn', icon: 'alert', label: ENVIRONMENT_STATUS[item.status] }
  if (item.environment === 'stage' && busy) return { kind: 'warn', icon: 'pending', label: 'Занят', reason: `Занимает: ${busy}` }
  return { kind: 'good', icon: 'good', label: ENVIRONMENT_STATUS.ready }
}

export function Environments({ data, outdated, onFilter }: { data: HistoryData; outdated: boolean; onFilter: (name: EnvironmentName) => void }) {
  const [selected, setSelected] = useState<EnvironmentName>()
  const state = (item: EnvironmentState) => availability(item, data.overview, outdated)
  const environments = data.overview.environments.toSorted((a, b) => ENVIRONMENTS.indexOf(a.environment) - ENVIRONMENTS.indexOf(b.environment))
  const active = environments.find((env) => env.environment === selected)
  const checked = environments[0]?.checked_at
  const common = checked && environments.every((env) => env.checked_at &&
    Math.floor(Date.parse(env.checked_at) / 60_000) === Math.floor(Date.parse(checked) / 60_000))
  return (
    <section className="panel pad environments" aria-labelledby="environments-title">
      <div className="sectionhead">
        <h2 id="environments-title">Среды</h2>
        {common && <span className="summary">Проверены в {utcTime(checked, data.now)} UTC</span>}
      </div>
      {environments.length === 0 && <p>Нет данных о средах.</p>}
      {environments.map((item) => (
        <button className="env" key={item.environment} onClick={() => setSelected(item.environment)}>
          <span className="tile"><Icon name="database" /></span>
          <span className="envname">
            <strong>{item.environment}</strong>
            {item.target && (
              <span>
                Версия {item.target.version_no} · <code>{shortSha(item.target.commit_sha)}</code>
                {item.status === 'mismatch' && <> · Получен <code>{shortSha(item.commit)}</code></>}
              </span>
            )}
            {!common && <span>{item.checked_at ? `${utcTime(item.checked_at, data.now)} UTC` : 'Нет замера'}</span>}
            {state(item).reason && <span>{state(item).reason}</span>}
          </span>
          <span className={`signal ${state(item).kind}`}>
            <Icon name={state(item).icon} />{state(item).label}
          </span>
          <Icon name="next" />
        </button>
      ))}
      {active && (
        <Dialog title={`Среда ${active.environment}`} open onClose={() => setSelected(undefined)}>
          <p>{state(active).label} · {active.target && `Версия ${active.target.version_no} · `}{formatTime(active.checked_at)}</p>
          {state(active).reason && <p>{state(active).reason}</p>}
          <CopyLine label="Ожидаемый SHA" value={active.target?.commit_sha ?? null} />
          {active.target?.release_ref && <CopyLine label="ID выпуска" value={active.target.release_ref} />}
          <CopyLine label="Фактический SHA" value={active.commit} />
          {active.commit && <p>Все запуски сборки <BuildLink sha={active.commit} /></p>}
          <CopyLine label="Экземпляр приложения" value={active.instance} />
          <button className="textlink" onClick={(event) => {
            event.currentTarget.closest('dialog')?.close()
            onFilter(active.environment)
          }}>
            Показать запуски в этой среде<Icon name="arrow" />
          </button>
        </Dialog>
      )}
    </section>
  )
}

export function BuildRecord({ data, sha, outdated }: { data: HistoryData; sha: string; outdated: boolean }) {
  const environments = data.overview.environments.toSorted((a, b) => ENVIRONMENTS.indexOf(a.environment) - ENVIRONMENTS.indexOf(b.environment))
  const matched = environments.filter((env) => env.target?.commit_sha === sha)
  const kind = outdated ? 'outdated' : matched.length ? 'matched' : 'missing'
  const shown = useRef<string>(undefined)
  useLayoutEffect(() => {
    if (shown.current === sha && document.activeElement !== document.body) return
    shown.current = sha
    showTarget(document.getElementById('build-record'))
  }, [sha, kind])
  if (outdated) return (
    <div className="note warn" role="status" id="build-record" tabIndex={-1}>
      <div><strong>Нет актуальных данных о средах</strong>
        <p>Сборка <code>{sha}</code> будет сверена с реестром после восстановления связи.</p></div>
    </div>
  )
  if (!matched.length) return (
    <div className="note warn" role="status" id="build-record" tabIndex={-1}>
      <div>
        <strong>Сборки нет в текущих записях сред</strong>
        <p>SHA <code>{sha}</code>. Ниже только сохранённые результаты этой сборки.</p>
        {environments.map((env) => env.target && (
          <p key={env.environment}>Сейчас в {env.environment}: версия {env.target.version_no} · <BuildLink sha={env.target.commit_sha} /></p>
        ))}
      </div>
      <a className="textlink" href="#/">Открыть общий обзор<Icon name="arrow" /></a>
    </div>
  )
  return matched.map((env, index) => {
    const confirmed = env.status === 'ready' && env.commit === sha && env.checked_at
    return (
      <div key={env.environment} className={`note ${confirmed ? '' : 'warn'}`} role="status"
        id={index ? undefined : 'build-record'} tabIndex={index ? undefined : -1}>
        <div>
          <strong>{confirmed ? `Текущая сборка ${env.environment}` : `Сборка ${env.environment} не подтверждена`}</strong>
          <p>
            Версия {env.target!.version_no} · SHA <code>{sha}</code>
            {env.target!.release_ref && <> · ID выпуска <code>{env.target!.release_ref}</code></>}
            {confirmed ? ` · Подтверждена в ${utcTime(env.checked_at!, data.now)} UTC` : ` · ${ENVIRONMENT_STATUS[env.status]}`}
          </p>
          {!confirmed && <p>{env.commit ? <>Последний замер <BuildLink sha={env.commit} />. </> : 'Нет замера. '}
            Результаты ниже не подтверждены текущим замером среды.</p>}
        </div>
      </div>
    )
  })
}

function queueEntry(request: StageRequest, data: HistoryData, name: OverviewProps['name'], place?: number | 'holder') {
  const run = request.kind === 'run' && data.runs.find((item) => item.id === request.object_id)
  const task = request.kind === 'research' && data.tasks.find((item) => item.id === request.object_id)
  const status = request.waiting_for === 'stage' ? 'Ждёт доступа к stage' : request.waiting_for === 'browser' ? 'Ждёт браузер'
    : place === 'holder' ? 'Занимает stage' : run ? RUN_STATUS[run.status] : 'Выполняется'
  const time = run && (run.started_at ?? run.created_at)
  const path = run ? runPath(run) : task ? taskPath(task.id) : null
  const label = run ? name(run) : task ? taskTitle(task, data.overview) : `${QUEUE_KIND[request.kind]} ${request.object_id}`
  return (
    <li key={`${request.kind}-${request.object_id}`}>
      <div className={`track ${request.waiting_for ? '' : 'active'}`}><Icon name={request.waiting_for ? 'pending' : 'run'} /></div>
      <div>
        <div className={`line-meta ${request.waiting_for ? '' : 'running'}`}>
          {typeof place === 'number' && `${place}. `}{status} · {QUEUE_KIND[request.kind]}
        </div>
        {path ? <a href={path} className="rowlink">{label}</a> : <strong>{label}</strong>}
        <div className="muted">
          {run && time && <>{run.target.environment} · {run.started_at ? 'с' : 'в очереди с'} {utcTime(time, data.now)} UTC · </>}
          {request.initiator}
        </div>
      </div>
      {path && <Icon name="next" />}
    </li>
  )
}

export function Runner({ data, name, children }: OverviewProps & { children: ReactNode }) {
  const { runner, stage_holder, queue } = data.overview
  const active = data.runs.filter((run) => run.status === 'running' && !(stage_holder?.kind === 'run' && stage_holder.object_id === run.id))
  return (
    <aside className="panel side" aria-labelledby="runner-title">
      <div className="sectionhead">
        <h2 id="runner-title">Очередь</h2>
        <span className="summary">Исполнитель {runner === 'busy' ? 'занят' : RUNNER[runner].toLowerCase()}</span>
      </div>
      <ol className="queue">
        {stage_holder && queueEntry(stage_holder, data, name, 'holder')}
        {active.map((run) => queueEntry({ kind: 'run', object_id: run.id, waiting_for: null, initiator: run.initiator.display_name }, data, name))}
        {queue.map((item, index) => queueEntry(item, data, name, index + 1))}
      </ol>
      {!queue.length && <p className="muted">Очередь пуста.</p>}
      {!stage_holder && <p className="muted">Среда stage свободна.</p>}
      {(stage_holder || queue.length > 0) && (
        <details className="fold">
          <summary>Данные очереди</summary>
          {stage_holder && <><h3>Держатель stage</h3><p>{describeRequest(stage_holder)}</p></>}
          {!!queue.length && <ol>{queue.map((entry) => <li key={entry.kind + entry.object_id}>{describeRequest(entry)}</li>)}</ol>}
        </details>
      )}
      <details className="fold"><summary>Доступные лимиты</summary>{children}</details>
    </aside>
  )
}
