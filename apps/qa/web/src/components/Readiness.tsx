import { useState, type ReactNode } from 'react'
import { ENVIRONMENTS, type EnvironmentName, type EnvironmentState, type Overview, type Plan, type Report, type Run } from '@/api/types'
import { LoadProblem } from '@/components/common'
import { Icon } from '@/components/Icon'
import { AttemptDetails } from '@/components/RunDetails'
import { BuildLink, Conclusion, type FilterProps, type HistoryData } from '@/components/RunHistory'
import { ReportStatus } from '@/components/RunReport'
import { Dialog } from '@/components/Workspace'
import { attemptFailure, reasonText } from '@/lib/describe'
import { showAfter } from '@/lib/focus'
import { periods, runPath, utcTime, type Filters } from '@/lib/history'
import { formatTime, RUN_STATUS, shortSha } from '@/lib/labels'
import {
  matchesEnvironment, observedSha, selectReadinessRun, summarizePlan,
  type PlanSummary, type ScenarioRow, type Segment,
} from '@/lib/readiness'
import { useRunPlans, useRunReport } from '@/lib/use-report'

const labels = {
  passed: 'Прошли', failed: 'Упали', unreliable: 'Нет достоверного результата',
  pending: 'Ещё не проверены', excluded: 'Исключено из плана',
}
const icons = { passed: 'good', failed: 'bad', unreliable: 'alert', pending: 'pending' } as const
const segments: Segment[] = ['passed', 'failed', 'unreliable', 'pending']

export function PlanStatus({ loading, error, reload }: ReturnType<ReturnType<typeof useRunPlans>>) {
  if (loading) return <p role="status">Загрузка плана…</p>
  return <LoadProblem error={error} hasData={false} onRetry={reload} />
}

export function ScenarioTitle({ id, overview }: { id: string; overview: Overview }) {
  const name = overview.saved.find((item) => item.scenario_id === id)?.title
    ?? (id === 'model-reload' ? 'Сохранение выбранной модели' : id === 'chat-reply' ? 'Проверка ответа чата' : null)
  return (
    <span>
      {name && <>{name} · </>}
      {id.startsWith('tsk_') ? 'Сценарий задачи' : <code>{id}</code>}
    </span>
  )
}

interface ScenarioProps {
  row: ScenarioRow
  report: Report
  reload: () => void
}

export function ScenarioDetails({ row, report, reload }: ScenarioProps) {
  return (
    <>
      <p className="meta">{row.check.reason}</p>
      <p>{row.reason}</p>
      {row.attempts.length === 0 && <p className="muted">Попыток нет.</p>}
      {row.attempts.map((attempt) => (
        <AttemptDetails key={attempt.id} attempt={attempt} report={report} onStale={reload} />
      ))}
    </>
  )
}

interface SelectedRun {
  run: Run
  overview: Overview
  title: string
  filters: Filters
  now: number
}

interface ChartProps extends SelectedRun {
  report: Report
  summary: PlanSummary
  reload: () => void
}

function PlanChart({ run, report, overview, summary, title, filters, reload }: ChartProps) {
  const [group, setGroup] = useState<keyof typeof labels>()
  const { counts, total, rows, excluded, skipped, flaky } = summary
  const attempts = rows.reduce((count, row) => count + row.attempts.length, 0)
  const selected = rows.filter((row) => row.segment === group)
  return (
    <div className="plan">
      <div className="sectionhead">
        <h3>Обязательный набор</h3>
        {total > 0 && <span className="summary">Сценариев {total} · Попыток {attempts}</span>}
      </div>
      {total === 0 ? <p>Нет данных об обязательных сценариях.</p> : (
        <div className="segments" role="group" aria-label="Сценарии по результату">
          {segments.map((key, index) => {
            const count = counts[key]
            const start = segments.slice(0, index).reduce((sum, previous) => sum + counts[previous], 0)
            return (
              <button key={key} data-segment={key} disabled={!count} onClick={() => setGroup(key)}
                aria-haspopup="dialog" aria-label={`${labels[key]}, ${count}`}>
                {count > 0 && <span className="bar" style={{ left: `${start / total * 100}%`, width: `${count / total * 100}%` }} />}
                <Icon name={icons[key]} /><span>{labels[key]}</span><strong>{count}</strong>
              </button>
            )
          })}
        </div>
      )}
      <div className="meta">
        <button className="inline-action" disabled={!excluded.length} onClick={() => setGroup('excluded')} aria-haspopup="dialog">
          Исключено {excluded.length}
        </button>
        {total > 0 && <><span>Пропущено {skipped}</span><span>Нестабильных {flaky}</span></>}
      </div>
      {group && (
        <Dialog title={labels[group]} open onClose={() => setGroup(undefined)} wide fallbackFocus="readiness">
          <div>
            <p>{title}</p>
            <p className="meta">{run.target.environment} · {shortSha(observedSha(run))} · {formatTime(run.created_at)} · План {run.plan_version}</p>
            <p className="meta">Период · {periods[filters.period]} UTC</p>
          </div>
          {group === 'excluded' ? excluded.map((check) => (
            <div key={check.scenario_id}>
              <h3><ScenarioTitle id={check.scenario_id} overview={overview} /></h3>
              <p>{check.reason}</p>
            </div>
          )) : selected.map((row, index) => (
            <details className="case" key={row.scenario_id} open={index === 0 && group !== 'passed'}>
              <summary><ScenarioTitle id={row.scenario_id} overview={overview} /></summary>
              <ScenarioDetails row={row} report={report} reload={reload} />
            </details>
          ))}
          <a className="textlink" href={runPath(run)}>Открыть отчёт<Icon name="arrow" /></a>
        </Dialog>
      )}
    </div>
  )
}

function Metrics({ overview, summary }: { overview: Overview; summary?: PlanSummary }) {
  const { coverage } = overview
  const known = coverage && Number.isInteger(coverage.total) && coverage.total > 0 && Number.isInteger(coverage.verified)
    && coverage.verified >= 0 && coverage.verified <= coverage.total && coverage.catalog_sha
  return (
    <div className="metrics">
      <div>
        <h3>Выполнение плана <strong>{summary?.total ? `${summary.completed} из ${summary.total}` : 'Нет данных'}</strong></h3>
        <p>Сценарии с достоверным результатом</p>
      </div>
      <div>
        <h3>Покрытие каталога <strong>{known ? `${coverage.verified} из ${coverage.total}` : 'Нет данных'}</strong></h3>
        {known && <p>Есть проверенный тест · <code title={coverage.catalog_sha}>{shortSha(coverage.catalog_sha)}</code></p>}
      </div>
    </div>
  )
}

function explanation(run: Run, summary: PlanSummary, report: Report, compact = false) {
  if (run.cancel || run.status === 'cancelled') return 'Отмена запуска. Достоверного заключения нет.'
  if (run.status !== 'finished') return `${RUN_STATUS[run.status]}. Отчёт пока неполный.`
  if (!summary.complete && (run.conclusion === 'pass' || run.conclusion === 'fail')) {
    return 'Данные отчёта неполны или расходятся с планом. Проверьте сохранённое заключение.'
  }
  if (run.conclusion === 'pass') return compact
    ? `Пройдено обязательных сценариев · ${summary.completed} из ${summary.total}.`
    : 'Проверки пройдены. Заключение относится только к набору этого плана.'
  const failed = summary.rows.find((row) => row.segment === 'failed')
  if (failed && run.conclusion === 'fail') {
    const [first, second] = failed.attempts
    const step = attemptFailure(report, first)?.step
    if (step && first.steps[step - 1] && second.steps[step - 1] && step === attemptFailure(report, second)?.step) {
      const facts = !compact && first.expected && first.actual && first.expected === second.expected && first.actual === second.actual
        ? ` Ожидалось ${first.expected}, получено ${first.actual}.` : ''
      return `Шаг ${step} не пройден в обеих попытках.${facts}`
    }
  }
  return run.reasons.map(reasonText).join(' · ') || 'Нет достоверного результата.'
}

const heading = <h2 id="readiness-title">Что известно о готовности сборки</h2>

interface RowProps {
  id: EnvironmentName
  environment?: EnvironmentState
  run: Run | null
  now: number
  filters: Filters
  open: () => void
  status: ReactNode
  children: ReactNode
  outdated?: boolean
}

function EnvironmentRow({ id, environment, run, now, filters, status, children, open, outdated }: RowProps) {
  const sha = run && observedSha(run)
  const saved = run && sha && environment && !matchesEnvironment(run, environment)
  const at = saved ? run.observations.at(-1)?.at : environment?.checked_at
  const current = !outdated && environment?.status === 'ready' && environment.commit && environment.instance && at
    && environment.target?.commit_sha === environment.commit
  return (
    <article className="environment-run" data-environment={id} aria-labelledby={`ready-${id}`}>
      <h3 id={`ready-${id}`}><Icon name="database" />{id}</h3>
      <div className="commit">
        {saved ? <>В отчёте <BuildLink sha={sha} /></>
          : environment?.commit ? <>{current ? 'Сейчас' : 'Замер'} <BuildLink sha={environment.commit} /></>
          : environment?.target ? <>Ожидается <code>{shortSha(environment.target.commit_sha)}</code></> : 'SHA неизвестен'}
        <span>{at ? `${saved || current ? 'Подтверждён' : 'Проверка среды'} · ${utcTime(at, now)} UTC` : 'Нет замера'}</span>
      </div>
      <div className="result" role="status" aria-atomic="true"><span className="sr-only">{id}. </span>{status}</div>
      <div className="reason">
        {saved && <p className="muted">Сохранённый результат. Текущая версия или экземпляр среды отличаются либо не подтверждены.</p>}
        {run && !sha && <p className="muted">SHA запуска не подтверждён.</p>}
        {children}
      </div>
      <div className="summary">{run ? `${utcTime(run.created_at, now)} UTC · План ${run.plan_version}` : `${periods[filters.period]} · UTC`}</div>
      <button className="textlink" aria-label={`Подробнее о проверке в ${id}`} onClick={open}>Подробнее<Icon name="arrow" /></button>
    </article>
  )
}

function RunSummary({ plan, environment, open, ...props }: SelectedRun & { plan: Plan; environment: EnvironmentState; open?: () => void }) {
  const { run, overview, title, filters, now } = props
  const state = useRunReport({ run, tick: overview.last_event_id })
  const { report, error, reload } = state
  const summary = report && !error ? summarizePlan(run, plan, report) : undefined
  const current = matchesEnvironment(run, environment)
  const sha = observedSha(run)
  const result = summary && (summary.complete || !run.conclusion || run.conclusion === 'stale' || run.conclusion === 'blocked'
    ? <Conclusion run={run} /> : <span className="signal warn">Нет заключения</span>)
  if (open) return (
    <EnvironmentRow id={environment.environment} environment={environment} run={run} now={now} filters={filters} open={open}
      status={result || (error ? 'Ошибка отчёта' : 'Загрузка…')}>
      <strong>{title}</strong>
      {summary && report ? <p>{explanation(run, summary, report, true)}</p> : error && <ReportStatus {...state} />}
    </EnvironmentRow>
  )
  return (
    <>
      <div className="sectionhead">
        {heading}
        {result}
      </div>
      <div className="meta">
        <Icon name="database" /><strong>{run.target.environment}</strong> ·
        {sha ? <><BuildLink sha={sha} /> <span>Подтверждён в {utcTime(current ? environment.checked_at! : run.observations.at(-1)!.at, now)} UTC</span></>
          : 'SHA запуска не подтверждён'}
      </div>
      {!current && sha && <p className="hint">Сохранённый результат. Текущая версия или экземпляр среды отличаются либо не подтверждены.</p>}
      <div className="selection">
        <div className="meta">Последний запуск · {utcTime(run.created_at, now, true)} UTC · План {run.plan_version} · {periods[filters.period]}</div>
        <h3>{title}</h3>
        <ReportStatus {...state} />
        {summary && report && <p role="status">{explanation(run, summary, report)}</p>}
        {plan.answer_quality_caveat && <p className="muted">{plan.answer_quality_caveat}</p>}
      </div>
      <a className="textlink" href={runPath(run)}>Открыть отчёт<Icon name="arrow" /></a>
      {summary && report && <PlanChart {...props} summary={summary} report={report} reload={reload} />}
      <Metrics overview={overview} summary={summary} />
    </>
  )
}

interface ReadinessProps extends FilterProps {
  data: HistoryData
  selected: Run[]
  name: (run: Run) => string
  outdated: boolean
}

export function Readiness({ data, selected, filters, setFilters, name, outdated }: ReadinessProps) {
  const { overview, now } = data
  const rows = ENVIRONMENTS.filter((id) => !filters.env || filters.env === id).map((id) => {
    const env = overview.environments.find((item) => item.environment === id)
    const latest = selected.find((item) => item.target.environment === id)
    const run = env && !outdated ? selectReadinessRun(selected, env, filters.sha) : null
    return { id, env, latest, run }
  })
  const planFor = useRunPlans(rows[0]?.run, rows[1]?.run)
  const choose = (env: Filters['env']) => {
    showAfter(() => document.getElementById('readiness-title'), () => setFilters({ ...filters, env }),
      () => document.getElementById('readiness'))
  }
  return (
    <section className="panel pad readiness" id="readiness" aria-labelledby="readiness-title" tabIndex={-1}>
      {filters.env ? <button className="textlink back-to-all" onClick={() => choose('')}><Icon name="back" />Все среды</button> : (
        <>
          {heading}
          <div className="meta">Последний запуск в каждой среде · {periods[filters.period]}, UTC</div>
        </>
      )}
      {rows.map(({ id, env, latest, run }) => {
        const state = run && planFor(run)
        const open = () => choose(id)
        if (run && env && state?.plan) return (
          <RunSummary key={`${run.id}:${run.version}`} run={run} title={name(run)} plan={state.plan} environment={env}
            overview={overview} filters={filters} now={now} open={filters.env ? undefined : open} />
        )
        const unavailable = outdated || !env || env.status !== 'ready' || !env.commit || !env.checked_at || !env.instance
          || env.target?.commit_sha !== env.commit
        const [title, reason] = outdated ? ['Нет актуальных данных', 'Данные обзора могли устареть. Дождитесь восстановления связи.']
          : !latest ? [data.runs.length ? 'Нет подходящих запусков' : 'Пока нет запусков',
            filters.sha ? `За выбранный период нет запусков сборки ${shortSha(filters.sha)}.` : 'В этой среде за выбранный период нет запусков.']
          : unavailable ? ['Сборка не подтверждена', `На ${id} нет замера, совпадающего с записью в реестре.`]
          : !observedSha(latest) ? ['Сборка запуска не подтверждена', 'Замеры в отчёте не подтверждают SHA запуска.']
          : ['Сборка или экземпляр среды изменились', 'Нет подтверждённого результата для этой версии.']
        if (!filters.env) {
          const status = state ? state.error ? 'Ошибка плана' : 'Загрузка…'
            : outdated || latest ? <span className="signal warn"><Icon name="alert" />{outdated ? 'Устарело' : 'Нет заключения'}</span>
            : <span className="signal neutral"><Icon name="inbox" />Нет данных</span>
          return (
            <EnvironmentRow key={id} id={id} environment={env} run={run} now={now} filters={filters} open={open} status={status} outdated={outdated}>
              {state ? <PlanStatus {...state} /> : <p>{latest && !outdated && `${title}. `}{reason}</p>}
            </EnvironmentRow>
          )
        }
        return (
          <div className="unavailable" key={id}>
            {heading}
            {filters.sha && <div className="meta">Выбранная сборка <BuildLink sha={filters.sha} /> · {periods[filters.period]} UTC</div>}
            {env && <div className="meta">
              <Icon name="database" />{outdated ? 'Последние данные среды' : 'Сейчас в среде'} <strong>{env.environment}</strong>
              {env.commit ? <BuildLink sha={env.commit} /> : env.target && <>Ожидаемый SHA <code>{shortSha(env.target.commit_sha)}</code></>}
              {env.checked_at ? `${unavailable ? 'Последний замер' : 'Подтверждён'} · ${formatTime(env.checked_at)}` : 'Нет замера'}
            </div>}
            {state ? <PlanStatus {...state} /> : <div className="selection" role="status">
              <h3>{title}</h3><p>{reason}</p>
              {latest && <a className="textlink" href={runPath(latest)}>Открыть сохранённый отчёт<Icon name="arrow" /></a>}
            </div>}
            <Metrics overview={overview} />
          </div>
        )
      })}
    </section>
  )
}
