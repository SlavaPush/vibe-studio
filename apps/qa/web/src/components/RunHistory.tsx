import { useRef } from 'react'
import { ENVIRONMENTS, type Overview, type Run, type Task, type RunStatus } from '@/api/types'
import { Icon, type IconName } from '@/components/Icon'
import { defaultFilters, outcome, outcomes, periods, range, runPath, runSelection, taskPath, taskTitle, utcTime, type Filters } from '@/lib/history'
import { RUN_STATUS, TASK_STATUS, formatTime, shortSha } from '@/lib/labels'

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
        <table className="records">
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
        </table>
      )}
    </section>
  )
}

const statuses: Record<RunStatus, string> = { ...RUN_STATUS, waiting_environment: 'Ждёт среду' }

export interface FilterProps {
  filters: Filters
  setFilters: (filters: Filters) => void
}

interface RunsProps extends FilterProps {
  data: HistoryData
  name: (run: Run) => string
}

export function RunHistory({ data, filters, setFilters, name }: RunsProps) {
  const { runs, now } = data
  const { scope, shown, start, end } = runSelection(runs, filters, now)
  const controls = useRef<HTMLDivElement>(null)
  const counts = useRef<HTMLDivElement>(null)
  const changed = (key: keyof Filters, value: string) => setFilters({ ...filters, [key]: value })
  const filter = (key: keyof Filters, icon: IconName, label: string, options: Record<string, string>) => (
    <label className="control">
      <span className="caption">{label}</span>
      <span className="select">
        <Icon name={icon} />
        <select aria-label={label} name={key} value={filters[key]} onChange={(event) => changed(key, event.target.value)}>
          {Object.entries(options).map(([value, caption]) => <option value={value} key={value}>{caption}</option>)}
        </select>
        <Icon name="down" />
      </span>
    </label>
  )
  const reset = () => {
    setFilters(defaultFilters)
    controls.current?.querySelector('select')?.focus()
  }
  const first = runs.at(-1)
  const last = runs[0]
  const loaded = first && last ? range(Date.parse(first.created_at), Date.parse(last.created_at)) : null

  return (
    <section className="panel listing runs" aria-labelledby="runs-title">
      <div className="sectionhead">
        <h2 id="runs-title">Последние запуски</h2>
        {loaded && <span className="summary" role="status">Показано {shown.length} из {scope.length}</span>}
      </div>
      <div className="sample-range">
        <span>Период создания <span id="range">{filters.period === 'all' ? 'вся загруженная история' : range(start, end, true)}</span></span>
        {loaded && <span>Загружено {runs.length} · {loaded}</span>}
      </div>
      <div className="filters" role="group" aria-label="Фильтры" ref={controls}>
        {filter('period', 'calendar', 'Период', periods)}
        {filter('env', 'database', 'Среда', { '': 'Все среды', ...Object.fromEntries(ENVIRONMENTS.map((env) => [env, env])) })}
        {filter('status', 'filter', 'Состояние запуска', { '': 'Все', ...statuses })}
        {filter('result', 'report', 'Результат', { '': 'Все', ...outcomes })}
        <button className="textlink" onClick={reset} disabled={!filters.env && !filters.status && !filters.result && filters.period === 'day'}>
          Сбросить фильтры
        </button>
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
                  changed('result', active ? '' : key)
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
      <div id="rows">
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
                    <a className="rowlink" href={runPath(run)} title={`${run.initiator.display_name} · ${shortSha(run.target.commit_sha)} · ${formatTime(run.created_at)}`}>
                      {name(run)}
                    </a>
                  </th>
                  <td data-label="Среда">{run.target.environment}</td>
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
    </section>
  )
}
