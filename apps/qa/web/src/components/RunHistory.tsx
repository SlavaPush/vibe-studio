import { useLayoutEffect, useRef, useState, type MouseEvent } from 'react'
import { ENVIRONMENTS, type Overview, type Run, type Task, type RunStatus } from '@/api/types'
import { Icon, type IconName } from '@/components/Icon'
import { showAfter, showTarget } from '@/lib/focus'
import { buildPath, defaultFilters, outcome, outcomes, periods, range, runPath, runSelection, taskPath, taskTitle, utcTime, type Filters } from '@/lib/history'
import { RUN_STATUS, TASK_STATUS, formatTime, shortSha } from '@/lib/labels'
import { observedShas } from '@/lib/readiness'

export function BuildLink({ sha }: { sha: string }) {
  const href = buildPath(sha)
  return (
    <a href={href} className="inline-action" title={sha} aria-label={`Все запуски сборки ${shortSha(sha)}`}
      onClick={(event) => {
        event.currentTarget.closest('dialog')?.close()
        if (window.location.hash === href) showTarget(document.getElementById('build-record'))
      }}>
      <code>{shortSha(sha)}</code>
    </a>
  )
}

export function Conclusion({ run }: { run: Run }) {
  const key = outcome(run)
  if (key === 'none' || key === 'pending') return <span className="muted">{key === 'none' ? 'Без результата' : outcomes[key]}</span>
  const kind = key === 'pass' ? 'good' : key === 'fail' ? 'bad' : 'warn'
  return (
    <span className={`signal ${kind}`} title={key === 'blocked' ? 'Нет достоверного результата' : undefined}>
      <Icon name={kind === 'warn' ? 'alert' : kind} />{outcomes[key]}
    </span>
  )
}

export interface HistoryData {
  overview: Overview
  tasks: Task[]
  runs: Run[]
  now: number
}

export function TaskHistory({ tasks, overview }: HistoryData) {
  return (
    <section aria-labelledby="tasks-title" className="panel listing history">
      <div className="sectionhead"><h2 id="tasks-title">История задач</h2><span className="summary">Загружено {tasks.length}</span></div>
      {tasks.length === 0 ? (
        <p className="empty">Задач пока нет. Поставьте задачу по тексту или запустите сохранённый сценарий.</p>
      ) : (
        <div className="rows"><table className="records">
          <thead>
            <tr>
              <th scope="col">Задача</th>
              <th scope="col">Автор</th>
              <th scope="col">Среда</th>
              <th scope="col">Состояние</th>
              <th scope="col">Создана</th>
            </tr>
          </thead>
          <tbody>
            {tasks.map((task) => (
              <tr key={task.id}>
                <th scope="row"><a className="rowlink" href={taskPath(task.id)}>{taskTitle(task, overview)}</a></th>
                <td data-label="Автор">{task.author.display_name}</td>
                <td data-label="Среда">{task.target.environment}</td>
                <td data-label="Состояние">{task.cancel && task.status !== 'cancelled' ? 'Отмена в процессе' : TASK_STATUS[task.status]}</td>
                <td data-label="Создана">{formatTime(task.created_at)}<Icon name="next" /></td>
              </tr>
            ))}
          </tbody>
        </table></div>
      )}
    </section>
  )
}

const statuses: Record<RunStatus, string> = { ...RUN_STATUS, waiting_environment: 'Ждёт среду' }

export interface FilterProps {
  filters: Filters
  setFilters: (filters: Filters) => void
}

interface FilterControlProps extends FilterProps {
  field: keyof Filters
  icon: IconName
  label: string
  options: Record<string, string>
}

function Filter({ filters, setFilters, field, icon, label, options }: FilterControlProps) {
  return (
    <label className="control">
      <span className="select">
        <Icon name={icon} />
        <select aria-label={label} name={field} value={filters[field]} onChange={(event) => {
          setFilters({ ...filters, [field]: event.target.value })
        }}>
          {Object.entries(options).map(([value, caption]) => <option value={value} key={value}>{caption}</option>)}
        </select>
        <Icon name="down" />
      </span>
    </label>
  )
}

function Reset({ filters, setFilters, focus }: FilterProps & { focus: keyof Filters }) {
  const active = filters.env || filters.sha || filters.status || filters.result || filters.period !== 'day'
  return (
    <button className="textlink" disabled={!active} onClick={() => {
      showAfter(() => document.querySelector<HTMLSelectElement>(`select[name="${focus}"]`), () => setFilters(defaultFilters))
    }}>Сбросить фильтры</button>
  )
}

interface Controls extends FilterProps {
  data: HistoryData
  choose: () => void
}

export function OverviewFilters({ data, choose, create, ...props }: Controls & { create?: () => void }) {
  const { env, sha } = props.filters
  const shas = new Set(data.runs.filter((run) => !env || run.target.environment === env).flatMap(observedShas))
  if (sha) shas.add(sha)
  const versions = Object.fromEntries([...shas].map((value) => [value, shortSha(value)]))
  return (
    <div className="toolbar">
      <div className="filterbar" role="group" aria-label="Фильтры обзора и запусков">
        <Filter {...props} field="env" icon="database" label="Среда"
          options={{ '': 'Все среды', ...Object.fromEntries(ENVIRONMENTS.map((item) => [item, item])) }} />
        <Filter {...props} field="sha" icon="branch" label="Наблюдавшаяся сборка" options={{ '': 'Все сборки', ...versions }} />
        <Filter {...props} field="period" icon="calendar" label="Период" options={periods} />
        <Reset {...props} focus="period" />
      </div>
      <div className="actions">
        <button className="btn" onClick={choose}><Icon name="compare" />Сравнить запуски</button>
        {create && <button className="btn solid" onClick={create}><Icon name="plus" />Новая проверка</button>}
      </div>
    </div>
  )
}

interface RunsProps extends Controls {
  name: (run: Run) => string
  selection: ReturnType<typeof runSelection>
}

interface RowReturn {
  href: string
  top: number
}

function rememberRow(event: MouseEvent<HTMLAnchorElement>) {
  if (event.button || event.ctrlKey || event.altKey || event.shiftKey || event.metaKey) return
  const row: RowReturn = { href: event.currentTarget.getAttribute('href')!, top: event.currentTarget.getBoundingClientRect().top }
  window.history.replaceState({ ...window.history.state, row }, '')
}

export function RunHistory({ data, name, choose, selection, ...props }: RunsProps) {
  const { filters, setFilters } = props
  const { runs, now } = data
  const { scope, shown, start, end } = selection
  const title = useRef<HTMLHeadingElement>(null)
  const counts = useRef<HTMLDivElement>(null)
  const [back] = useState<RowReturn | undefined>(() => window.history.state?.row)
  const [origin] = useState(filters)
  const lost = !!back && origin === filters && !shown.some((run) => runPath(run) === back.href)
  useLayoutEffect(() => {
    if (!back) return
    window.history.replaceState({ ...window.history.state, row: undefined }, '')
    const link = [...document.querySelectorAll<HTMLAnchorElement>('#rows a.rowlink')].find((item) => item.getAttribute('href') === back.href)
    if (!link) {
      showTarget(title.current)
      return
    }
    showTarget(link)
    document.documentElement.scrollTop += link.getBoundingClientRect().top - back.top
  }, [back])
  const first = runs.at(-1)
  const last = runs[0]
  const loaded = first && last ? range(Date.parse(first.created_at), Date.parse(last.created_at)) : null

  return (
    <section className="panel listing runs" aria-labelledby="runs-title">
      <div className="sectionhead">
        <h2 ref={title} tabIndex={-1} id="runs-title">Последние запуски</h2>
        {loaded && <span className="summary" role="status">Показано {shown.length} из {scope.length}</span>}
      </div>
      <div className="sample-range">
        <span>{filters.env || 'Все среды'} · {filters.sha ? shortSha(filters.sha) : 'Все сборки'} · <span id="range">
          {filters.period === 'all' ? 'Вся загруженная история' : range(start, end, true)}
        </span></span>
        {loaded && <span>Загружено {runs.length} · {loaded}</span>}
      </div>
      {lost && <p className="hint" role="status">Запуска, который вы открывали, нет в списке: он не подходит под фильтры или больше не загружен.</p>}
      <div className="filters" role="group" aria-label="Фильтры истории">
        <Filter {...props} field="status" icon="filter" label="Состояние запуска" options={{ '': 'Все состояния', ...statuses }} />
        <Filter {...props} field="result" icon="report" label="Результат" options={{ '': 'Все результаты', ...outcomes }} />
        <Reset {...props} focus="status" />
      </div>
      {loaded && (
        <div ref={counts} className="outcomes" role="group" aria-label="Результаты за выбранный период с учётом среды и состояния запуска">
          {Object.entries(outcomes).map(([key, label]) => {
            const count = scope.filter((run) => outcome(run) === key).length
            const active = filters.result === key
            return (
              <button
                key={key}
                data-outcome={key}
                aria-controls="rows"
                aria-pressed={active}
                aria-label={key === 'blocked' ? `Нет заключения, ${count}. Нет достоверного результата` : undefined}
                onClick={() => {
                  setFilters({ ...filters, result: active ? '' : key as Filters['result'] })
                  if (counts.current && counts.current.getBoundingClientRect().bottom + 140 > window.innerHeight) {
                    counts.current.scrollIntoView({ block: 'start' })
                  }
                }}
              >
                {key === 'none' ? 'Отменено' : label} <strong>{count}</strong>
              </button>
            )
          })}
        </div>
      )}
      <div id="rows" className="rows">
        {shown.length === 0 ? (
          <div className="empty">
            <Icon name="inbox" />
            {loaded ? <><h3>Совпадений нет</h3><p>Измените фильтры или выберите всю историю.</p></> : <p>Запусков пока нет.</p>}
          </div>
        ) : (
          <table className="records">
            <caption className="sr-only">Запуски по убыванию времени создания</caption>
            <thead>
              <tr><th scope="col">Проверка</th><th scope="col">Среда</th><th scope="col">Запуск</th><th scope="col">Результат</th><th scope="col">Создан, UTC</th></tr>
            </thead>
            <tbody>
              {shown.map((run) => (
                <tr key={run.id}>
                  <th scope="row">
                    <a className="rowlink" href={runPath(run)} onClick={rememberRow} title={`${run.initiator.display_name} · ${shortSha(run.target.commit_sha)} · ${formatTime(run.created_at)}`}>
                      {name(run)}
                    </a>
                  </th>
                  <td data-label="Среда">
                    {run.target.environment}
                    <span className="summary block">{observedShas(run).map(shortSha).join(' · ') || 'Без замера'}</span>
                  </td>
                  <td data-label="Запуск">
                    <span className={run.status}>{RUN_STATUS[run.status]}</span>
                    {run.cancel && run.status !== 'cancelled' && <span className="block muted">Отмена в процессе</span>}
                  </td>
                  <td data-label="Результат"><Conclusion run={run} /></td>
                  <td data-label="Создан, UTC">
                    <time dateTime={run.created_at} title={formatTime(run.created_at)}>{utcTime(run.created_at, now)}</time>
                    <Icon name="next" />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
      <button className="textlink compare-link" onClick={choose}>Сравнить запуски<Icon name="arrow" /></button>
    </section>
  )
}
