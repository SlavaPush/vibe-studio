import { useLayoutEffect, useRef, useState, type MouseEvent, type ReactNode } from 'react'
import type { Comparison, Overview, Run } from '@/api/types'
import { Icon } from '@/components/Icon'
import { PlanStatus, ScenarioDetails, ScenarioTitle } from '@/components/Readiness'
import { BuildLink, Conclusion, type HistoryData } from '@/components/RunHistory'
import { ReportStatus } from '@/components/RunReport'
import { Dialog } from '@/components/Workspace'
import { compareRuns, type ComparisonKind, type ComparisonSide } from '@/lib/comparison'
import { showTarget } from '@/lib/focus'
import { comparisonPath, outcome, outcomes, runPath } from '@/lib/history'
import { CRITERION_SOURCE, formatTime, shortSha } from '@/lib/labels'
import { matchesEnvironment, observedSha, observedShas } from '@/lib/readiness'
import { useRunPlans, useRunReport } from '@/lib/use-report'

interface Runs {
  data: HistoryData
  name: (run: Run) => string
}

interface ChooseProps extends Runs {
  comparison: Comparison | null
  close: () => void
}

export function ChoosePair({ data, name, comparison, close }: ChooseProps) {
  const runs = data.runs.filter((run) => run.status === 'finished')
  const [left, setLeft] = useState(comparison?.left_run_id ?? runs[1]?.id)
  const [right, setRight] = useState(comparison?.right_run_id ?? runs[0]?.id)
  const choose = (label: string, id: string | undefined, change: (id: string) => void) => {
    const selected = runs.find((run) => run.id === id)
    return (
      <div>
        <label className="control">
          <span className="caption">{label}</span>
          <span className="select">
            <Icon name="branch" />
            <select aria-label={label} value={selected?.id ?? ''} onChange={(event) => change(event.target.value)}>
              <option value="" disabled>Выберите запуск</option>
              {runs.map((run) => (
                <option key={run.id} value={run.id}>
                  {run.target.environment} · {observedShas(run).map(shortSha).join(' / ') || 'Без замера'} · {formatTime(run.created_at)} · {outcomes[outcome(run)]} · {name(run)}
                </option>
              ))}
            </select>
            <Icon name="down" />
          </span>
        </label>
        {selected && <p className="meta mt-2">{name(selected)} · Инициатор · {selected.initiator.display_name}</p>}
      </div>
    )
  }
  return (
    <Dialog title="Сравнение запусков" open onClose={close} wide>
      {runs.length < 2 ? <p>Нужны два разных завершённых запуска.</p> : (
        <>
          <p>Доступны завершённые запуски из всей загруженной истории. Изменения считаются от A к B.</p>
          {choose('Запуск A', left, setLeft)}
          {choose('Запуск B', right, setRight)}
          {left === right && <p role="alert">Выберите два разных запуска.</p>}
          <button className="btn solid" disabled={left === right || ![left, right].every((id) => runs.some((run) => run.id === id))}
            onClick={(event) => {
              event.currentTarget.closest('dialog')?.close()
              window.location.hash = comparisonPath({ left_run_id: left!, right_run_id: right! })
            }}>Сравнить</button>
        </>
      )}
    </Dialog>
  )
}

function warning(overview: Overview, run: Run) {
  const name = run.target.environment
  const env = overview.environments.find((item) => item.environment === name)
  if (!env || env.status !== 'ready' || !env.checked_at) return `Текущая сборка на ${name} не подтверждена.`
  if (!observedSha(run)) return `В запуске на ${name} нет подтверждённой сборки.`
  if (!matchesEnvironment(run, env)) return `На ${name} изменилась сборка или экземпляр приложения.`
}

export function Sample({ data, name }: Runs) {
  const { overview, runs } = data
  const pair = overview.comparison
  if (!pair) return null
  const left = runs.find((run) => run.id === pair.left_run_id)
  const right = runs.find((run) => run.id === pair.right_run_id)
  const notices = left && right && left !== right
    ? [warning(overview, left), warning(overview, right)].filter(Boolean)
    : ['В загруженной истории нет двух запусков образца.']
  return (
    <section className="panel pad sample" aria-labelledby="sample-title">
      <h2 id="sample-title">Сравнение A и B</h2>
      <div className="meta">Сохранённый образец{left && right && left.task_id === right.task_id && ` · ${name(left)}`}</div>
      {[left, right].map((run, index) => run && (
        <div key={index} className="pair-line">
          <span className="letter">{index ? 'B' : 'A'}</span>
          <strong>{run.target.environment}</strong>
          <code>{shortSha(observedSha(run))}</code>
          <Conclusion run={run} />
        </div>
      ))}
      {notices.length > 0 && <p className="note warn">{notices.join(' ')}</p>}
      <a href={comparisonPath(pair)} className="textlink">Открыть сравнение<Icon name="arrow" /></a>
    </section>
  )
}

function Conditions({ left, right, reasons }: { left: ComparisonSide; right: ComparisonSide; reasons: string[] }) {
  const rows: [string, (side: ComparisonSide) => ReactNode][] = [
    ['Версия тестов', ({ run }) => <code>{run.test_sha}</code>],
    ['SHA-256 файла теста', ({ run }) => <code>{run.file_sha256}</code>],
    ['Версия правил', ({ plan }) => <code>{plan.rules_sha}</code>],
    ['Критерии', ({ plan }) => plan.criteria.map((item) => (
      <p key={item.id}>{item.id} · Источник · {CRITERION_SOURCE[item.source]}. {item.requirement} {item.precondition} {item.action} {item.expected} {item.scope}</p>
    ))],
    ['Обязательные сценарии', ({ plan }) => plan.checks.filter((item) => item.selection === 'required')
      .map((item) => item.scenario_id).join(', ') || 'Нет данных'],
    ['Отсутствие теста блокирует заключение', ({ plan }) => plan.blocks_if_missing.join(', ') || 'Нет'],
    ['Исключены из плана', ({ plan }) => plan.checks.filter((item) => item.selection === 'excluded')
      .map((item) => item.scenario_id).join(', ') || 'Нет'],
    ['Исходные данные', ({ plan }) => Object.entries(plan.data).map(([key, value]) => `${key} · ${value}`).join(', ') || 'Не заданы'],
    ['Образ исполнителя', ({ run }) => <code>{run.image ?? 'Нет данных'}</code>],
    ['Playwright', ({ run }) => run.playwright ?? 'Нет данных'],
    ['Chromium', ({ run }) => run.chromium ?? 'Нет данных'],
  ]
  return (
    <section className="panel pad">
      <details>
        <summary>
          <Icon name={reasons.length ? 'alert' : 'good'} />
          {reasons.length ? 'Условия и ограничения сравнения' : 'Условия проверки совпадают'}
        </summary>
        <table className="data-table conditions">
          <thead><tr><th scope="col">Условие</th><th scope="col">A</th><th scope="col">B</th></tr></thead>
          <tbody>{rows.map(([label, value]) => (
            <tr key={label}><th scope="row">{label}</th><td data-label="A">{value(left)}</td><td data-label="B">{value(right)}</td></tr>
          ))}</tbody>
        </table>
      </details>
      {reasons.length > 0 && <p className="hint">{reasons.join(' ')}</p>}
    </section>
  )
}

const kinds = { new: 'Новые ошибки', fixed: 'Исправлено', unchanged: 'Без изменений', incomparable: 'Несопоставимо' }
const colors = { new: 'bad', fixed: 'good', unchanged: 'neutral', incomparable: 'warn' }
type Group = ComparisonKind | 'changes' | 'all'

export interface ComparisonView {
  pair: string
  report: string
  version: number
  key: string
  group: Group
  scenario?: string
  expanded: string[]
  conditions: boolean
  top: number
}

export interface ComparisonNavigation {
  restore?: ComparisonView
  open: (view: ComparisonView) => void
}

type OpenReport = (event: MouseEvent<HTMLAnchorElement>, run: Run) => void

interface Pair {
  left: Run
  right: Run
  overview: Overview
  navigation: ComparisonNavigation
  pairKey: string
  children: (open: OpenReport) => ReactNode
}

function PairResults({ left, right, overview, navigation, pairKey, children }: Pair) {
  const restore = navigation.restore?.key === pairKey ? navigation.restore : undefined
  const [group, setGroup] = useState<Group>(restore?.group ?? 'changes')
  const restored = useRef(false)
  const planFor = useRunPlans(left, right)
  const firstPlan = planFor(left)
  const secondPlan = planFor(right)
  const planA = firstPlan.plan
  const planB = secondPlan.plan
  const a = useRunReport({ run: left, tick: overview.last_event_id })
  const b = useRunReport({ run: right, tick: overview.last_event_id })
  const ready = !!(planA && planB && a.report && b.report && !a.error && !b.error)
  useLayoutEffect(() => {
    if (!restore || restored.current || !ready) return
    restored.current = true
    const links = document.querySelectorAll<HTMLAnchorElement>('#comparison a.textlink')
    const link = [...links].find((item) => item.hash === restore.report &&
      item.closest<HTMLDetailsElement>('details.case')?.dataset.scenario === restore.scenario)
    if (!link) {
      showTarget(document.getElementById('results-title'))
      return
    }
    const conditions = document.querySelector('.conditions')?.closest('details')
    if (conditions) conditions.open = restore.conditions
    for (const row of document.querySelectorAll<HTMLDetailsElement>('#comparison details.case')) {
      row.open = restore.expanded.includes(row.dataset.scenario!)
    }
    link.focus({ preventScroll: true })
    const top = Math.max(0, Math.min(restore.top, window.innerHeight - link.offsetHeight))
    document.documentElement.scrollTop += link.getBoundingClientRect().top - top
  }, [restore, ready])
  const openReport: OpenReport = (event, run) => {
    if (event.button || event.ctrlKey || event.altKey || event.shiftKey || event.metaKey || event.defaultPrevented) return
    const link = event.currentTarget
    event.preventDefault()
    const expanded = document.querySelectorAll<HTMLDetailsElement>('#comparison details.case[open]')
    navigation.open({
      pair: window.location.hash, report: runPath(run), version: run.version, key: pairKey, group,
      scenario: link.closest<HTMLDetailsElement>('details.case')?.dataset.scenario,
      expanded: [...expanded].map((item) => item.dataset.scenario!),
      conditions: !!document.querySelector('.conditions')?.closest('details')?.open,
      top: link.getBoundingClientRect().top,
    })
  }
  const cards = <div className="pair" key="cards">{children(openReport)}</div>
  if (!planA || !planB) return <>{cards}<PlanStatus {...(!planA ? firstPlan : secondPlan)} /></>
  if (!a.report || !b.report || a.error || b.error) return (
    <>
      {cards}
      <div className="pair">
        <div>Отчёт A<ReportStatus {...a} /></div>
        <div>Отчёт B<ReportStatus {...b} /></div>
      </div>
    </>
  )
  const first = { run: left, plan: planA, report: a.report }
  const second = { run: right, plan: planB, report: b.report }
  const { rows, reasons } = compareRuns(first, second)
  const shown = rows.filter((row) => group === 'all' || (group === 'changes' ? row.kind !== 'unchanged' : row.kind === group))
  const counts = (Object.keys(kinds) as ComparisonKind[]).map((key) => ({ key, count: rows.filter((row) => row.kind === key).length }))
  const summary = counts.filter(({ count }) => count).map(({ key, count }) => `${kinds[key]} ${count}`).join(' · ')
  return (
    <>
      {summary && <button className="textlink jump" aria-controls="results-title" onClick={() => {
        const title = document.getElementById('results-title')
        showTarget(title)
        title?.scrollIntoView?.({ block: 'start' })
      }}>{summary}<Icon name="down" /></button>}
      {cards}
      <Conditions left={first} right={second} reasons={reasons} />
      <section className="panel pad compare-results" aria-labelledby="results-title">
        <div className="sectionhead">
          <h2 id="results-title" tabIndex={-1}>Результаты по сценариям</h2>
          <div className="changes" role="group" aria-label="Набор сценариев">
            <button aria-pressed={group === 'changes'} onClick={() => setGroup('changes')}>Изменения</button>
            <button aria-pressed={group === 'all'} onClick={() => setGroup('all')}>Все сценарии</button>
          </div>
        </div>
        {rows.length === 0 ? <p>Нет данных об обязательных сценариях.</p> : (
          <>
            <div className="outcomes" role="group" aria-label="Тип изменения">
              {counts.map(({ key, count }) => (
                <button key={key} aria-pressed={group === key} onClick={() => setGroup(group === key ? 'changes' : key)}>
                  {kinds[key]} <strong>{count}</strong>
                </button>
              ))}
            </div>
            <div className="summary" role="status">Показано {shown.length} из {rows.length} · Исключено из плана
              {' '}A · {planA.checks.filter((check) => check.selection === 'excluded').length},
              {' '}B · {planB.checks.filter((check) => check.selection === 'excluded').length}
            </div>
            {shown.length === 0 && <p className="hint">Нет сценариев в этой группе. Выберите «Все сценарии».</p>}
            {shown.map((row, index) => (
              <details className="case" key={row.scenario_id} data-scenario={row.scenario_id} open={index === 0 && row.kind !== 'unchanged'}>
                <summary>
                  <ScenarioTitle id={row.scenario_id} overview={overview} />
                  <span className={`signal ${colors[row.kind]}`}>{row.kind === 'new' ? 'Новая ошибка' : kinds[row.kind]}</span>
                </summary>
                <p>{row.reason}</p>
                <div className="pair">
                  {[first, second].map(({ run, report }, side) => {
                    const label = side ? 'B' : 'A'
                    const result = side ? row.right : row.left
                    return (
                      <section key={label}>
                        <div className="sectionhead">
                          <h3 className="pair-line"><span className="letter">{label}</span>{run.target.environment}</h3>
                          <a className="textlink" href={runPath(run)} onClick={(event) => openReport(event, run)}>Отчёт {label}<Icon name="arrow" /></a>
                        </div>
                        {result ? <ScenarioDetails row={result} report={report} reload={side ? b.reload : a.reload} />
                          : <p>Нет в обязательном наборе.</p>}
                      </section>
                    )
                  })}
                </div>
              </details>
            ))}
          </>
        )}
      </section>
    </>
  )
}

export function RunComparison({ comparison, data, name, navigation }: Runs & { comparison: Comparison; navigation: ComparisonNavigation }) {
  const { runs, overview, tasks } = data
  const left = runs.find((run) => run.id === comparison.left_run_id)
  const right = runs.find((run) => run.id === comparison.right_run_id)
  if (!left || !right || left === right) return (
    <p role="alert" className="note warn">{left === right && left ? 'Нужны два разных запуска.' : 'Запуск отсутствует в загруженной истории.'} Выберите другую пару.</p>
  )
  const sample = overview.comparison?.left_run_id === left.id && overview.comparison.right_run_id === right.id
  const pairKey = `${runPath(left)}:${left.version}:${runPath(right)}:${right.version}`
  return (
    <div className="column" id="comparison">
      <PairResults key={pairKey} pairKey={pairKey} navigation={navigation} left={left} right={right} overview={overview}>
        {(openReport) => [left, right].map((run, index) => {
          const label = index ? 'B' : 'A'
          const author = tasks.find((item) => item.id === run.task_id)?.author
          const sha = observedSha(run)
          const notice = warning(overview, run)
          return (
            <section key={label} className="panel pad compared">
              <div className="sectionhead">
                <h2 className="pair-line"><span className="letter">{label}</span>{run.target.environment} ·
                  {sha ? <BuildLink sha={sha} /> : 'SHA не подтверждён'}
                </h2>
                <Conclusion run={run} />
              </div>
              <h3>{name(run)}</h3>
              <div className="meta">Автор задачи · {author?.display_name ?? 'Нет данных'}</div>
              <div className="meta">{formatTime(run.created_at)} · Инициатор · {run.initiator.display_name}</div>
              <div className="meta">План {run.plan_version} · Тесты <code>{shortSha(run.test_sha)}</code> · Файл <code>{run.file_sha256.slice(0, 8)}</code></div>
              {notice && <p className="hint">{notice} Показан сохранённый отчёт{sample && ' образца'}.</p>}
              <a className="textlink" href={runPath(run)} onClick={(event) => openReport(event, run)}>Открыть отчёт {label}<Icon name="arrow" /></a>
            </section>
          )
        })}
      </PairResults>
    </div>
  )
}
