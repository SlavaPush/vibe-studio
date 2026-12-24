import { useState } from 'react'
import { flushSync } from 'react-dom'
import type { Attempt, Participant, Report, Run, TestRecord } from '@/api/types'
import { HealReport } from '@/components/AgentRuns'
import { ScenarioSignal } from '@/components/common'
import { Proofs } from '@/components/Evidence'
import { Icon } from '@/components/Icon'
import { Recordings } from '@/components/Recordings'
import { RunCancel, RunRepeat } from '@/components/RunActions'
import { Conclusion } from '@/components/RunHistory'
import { useRunReport } from '@/lib/use-report'
import { AttemptSteps, ReportBody, ReportExplanation, ReportStatus } from '@/components/RunReport'
import type { CardData } from '@/components/TaskCard'
import { TestPublication } from '@/components/TestPublication'
import { CopyLine, Dialog, PageTitle } from '@/components/Workspace'
import { attemptFailure, reasonText, waitingReason } from '@/lib/describe'
import { runPath, taskPath, taskTitle, utcTime } from '@/lib/history'
import {
  ATTEMPT_CATEGORY, ATTEMPT_RESULT, ATTEMPT_STATUS, CONCLUSION, OBSERVATION_PHASE, RUN_STATUS, SCENARIO_RESULT,
  SCENARIO_CATEGORY, TASK_STATUS, formatDuration, formatTime, shortSha,
} from '@/lib/labels'
import { canRepeat, runActive } from '@/lib/permissions'

interface RunProps {
  data: CardData
  run: Run
  me: Participant
  writable: boolean
  tick: number
  onChanged: (message: string, created?: Run) => void
  onReport: (report: Report) => void
}

interface Details {
  report: Report
  test?: TestRecord
  onStale: () => void
}

function VersionDialog({ run }: { run: Run }) {
  const [open, setOpen] = useState(false)
  const observed = run.observations.at(-1)
  return (
    <>
      <button className="textlink" onClick={() => setOpen(true)}>Версии и идентификаторы<Icon name="next" /></button>
      {open && (
        <Dialog title="Версия проверки" open onClose={() => setOpen(false)} wide>
          <p>{run.target.environment}, версия {run.target.version_no} · План версии {run.plan_version}</p>
          <CopyLine label="Ожидаемый SHA" value={run.target.commit_sha} />
          {run.target.base_sha && <CopyLine label="Базовый SHA" value={run.target.base_sha} />}
          {observed && (
            <>
              <CopyLine label="Последний замер SHA" value={observed.commit} />
              <CopyLine label="Экземпляр приложения" value={observed.instance} />
              <details className="fold">
                <summary>Замеры сборки ({run.observations.length})</summary>
                <ol>{run.observations.map((item, index) => (
                  <li className="mt-3" key={index}>
                    <h3>{formatTime(item.at)} · {OBSERVATION_PHASE[item.phase]}</h3>
                    {item.error && <p>{item.error}</p>}
                    <CopyLine label="Измеренный SHA" value={item.commit} />
                    <CopyLine label="Экземпляр" value={item.instance} />
                  </li>
                ))}</ol>
              </details>
            </>
          )}
          <CopyLine label="SHA тестов" value={run.test_sha} />
          <CopyLine label="SHA-256 файла теста" value={run.file_sha256} />
          <CopyLine label="ID запуска" value={run.id} />
          <CopyLine label="ID задачи" value={run.task_id} />
          <CopyLine label="ID теста" value={run.test_id} />
          {run.target.release_ref && <CopyLine label="ID выпуска" value={run.target.release_ref} />}
          {run.image && <CopyLine label="Образ тестов" value={run.image} />}
          <p>Playwright {run.playwright ?? 'неизвестен'} · Chromium {run.chromium ?? 'неизвестен'}</p>
        </Dialog>
      )}
    </>
  )
}

const observedText = (value: string | null) => value === null ? 'Нет данных' : value === '' ? 'Пустая строка' : value

export function AttemptDetails({ attempt, report, test, onStale }: Details & { attempt: Attempt }) {
  const failure = attemptFailure(report, attempt)
  const step = failure?.step
  const checked = step && attempt.steps[step - 1] ? step : null
  const assertion = test?.scenario_id === attempt.scenario_id
    ? test.assertions.find((item) => item.assertion_id === attempt.assertion_id)
    : null
  const failed = attempt.result === 'failed'
  const passed = attempt.result === 'passed'
  const status = attempt.result ? ATTEMPT_RESULT[attempt.result] : ATTEMPT_STATUS[attempt.status]
  const category = attempt.category && attempt.category !== failure?.cause && ATTEMPT_CATEGORY[attempt.category]
  const files = report.files.filter((file) => file.attempt_id === attempt.id)
  const discrepancy = failed && (attempt.category === 'assertion' || attempt.assertion_id)
  return (
    <section className="panel discrepancy">
      <div className="flagrow">
        <h2>
          {discrepancy ? 'Расхождение' : 'Результат попытки'}
          {checked && ` на шаге ${checked}`}
          {attempt.assertion_id && <> <code>{attempt.assertion_id}</code></>}
        </h2>
        <span className={`signal ${failed ? 'bad' : passed ? 'good' : 'warn'}`}>
          <Icon name={failed ? 'bad' : passed ? 'good' : 'alert'} />Попытка {attempt.number} {status.toLowerCase()}
        </span>
      </div>
      <p>
        {failure?.cause && <strong className="block">Итог сценария · {SCENARIO_CATEGORY[failure.cause]}</strong>}
        {assertion ? `Критерий · ${assertion.condition}` : [category, ...attempt.reasons.map(reasonText)].filter(Boolean).join(' · ')}
        {discrepancy && !checked && ' Номер шага не установлен.'}
      </p>
      {(failed || attempt.expected !== null || attempt.actual !== null) && (
        <div className="comparison">
          <div><span>Ожидалось</span><strong>{observedText(attempt.expected)}</strong></div><Icon name="arrow" />
          <div><span>Получено</span><strong className={failed ? 'failure' : ''}>{observedText(attempt.actual)}</strong></div>
        </div>
      )}
      <details className="fold steps">
        <summary>{failure ? 'Шаги воспроизведения' : 'Шаги попытки'} · {formatDuration(attempt.duration_ms)}</summary>
        <p>Сценарий {attempt.scenario_id} · {ATTEMPT_STATUS[attempt.status]}</p>
        <AttemptSteps attempt={attempt} step={checked} />
        {assertion && attempt.reasons.length > 0 && <p>{attempt.reasons.map(reasonText).join(' · ')}</p>}
        <CopyLine label="ID попытки" value={attempt.id} />
      </details>
      <Proofs files={files} number={attempt.number} onStale={onStale} />
    </section>
  )
}

function listScenarios(data: CardData, run: Run, report: Report, test?: TestRecord) {
  const plan = data.plans.find((item) => item.version === run.plan_version)
  const ids = new Set([
    ...(plan?.checks.filter((item) => item.selection === 'required') ?? []), ...report.results, ...report.attempts,
  ].map((item) => item.scenario_id))
  return [...ids].map((id) => ({
    id,
    name: id === test?.scenario_id
      ? taskTitle(data.task, data.overview)
      : data.overview.saved.find((entry) => entry.scenario_id === id)?.title ?? id,
  }))
}

function Scenarios({ scenarios, run, ...details }: Details & { scenarios: ReturnType<typeof listScenarios>; run: Run }) {
  const [selected, setSelected] = useState<string>()
  const { report } = details
  const active = ['queued', 'waiting_environment', 'running'].includes(run.status)
  const passed = report.results.filter((item) => item.result === 'passed').length
  const attempts = report.attempts.filter((item) => item.scenario_id === selected)
  const result = report.results.find((item) => item.scenario_id === selected)
  if (!scenarios.length) return null

  return (
    <section className="panel pad scenarios">
      <div className="sectionhead">
        <h2>Сценарии</h2>
        <span className="summary">{run.status === 'finished' && !report.attempts.some((a) => a.status === 'running')
          ? `Пройдено ${passed} из ${scenarios.length}` : 'Неполный отчёт'}</span>
      </div>
      <ul>{scenarios.map(({ id, name }) => {
        const value = report.results.find((item) => item.scenario_id === id)?.result
        return (
          <li key={id}>
            <button onClick={() => setSelected(id)}>
              <span>{name}</span>
              <ScenarioSignal value={value} state={report.attempts.some((item) => item.scenario_id === id && item.status === 'running')
                ? 'running' : active ? 'waiting' : undefined} />
              <Icon name="next" />
            </button>
          </li>
        )
      })}</ul>
      {selected && (
        <Dialog title={scenarios.find((item) => item.id === selected)?.name ?? selected} open onClose={() => setSelected(undefined)} wide>
          {result && <p>{[SCENARIO_RESULT[result.result], ...(result.flaky ? ['Нестабильный результат'] : []), ...result.reasons.map(reasonText)].join(' · ')}</p>}
          {attempts.length ? attempts.map((attempt) => (
            <AttemptDetails key={attempt.id} attempt={attempt} {...details} />
          )) : <p>Попыток нет.</p>}
        </Dialog>
      )}
    </section>
  )
}

function Status({ run, data }: { run: Run; data: CardData }) {
  const waiting = waitingReason(run, data.overview)
  return (
    <section className="panel pad">
      <h2>Состояние запуска</h2>
      {runActive(run) && <p>{waiting} Отчёт неполный. Данные обновляются по мере выполнения.</p>}
      {run.status === 'cancelled' && <p>Запуск отменён. Заключения нет.</p>}
      {run.cancel && <p>{run.status === 'cancelled' ? 'Отмена' : 'Отмена в процессе'} · {run.cancel.actor?.display_name ?? 'Система'} · {formatTime(run.cancel.at)}</p>}
      {run.conclusion && <p>{CONCLUSION[run.conclusion]}</p>}
      {run.reasons.map((item, index) => <p key={index}>{reasonText(item)}</p>)}
    </section>
  )
}

export function RunDetails({ run, data, tick, me, onChanged, onReport, writable }: RunProps) {
  const [repeat, setRepeat] = useState(false)
  const { report, error, reload } = useRunReport({ run, tick, onLoaded: onReport })
  const { task, overview, runs, tests } = data
  const test = tests.find((item) => item.id === run.test_id && item.task_id === task.id
    && item.plan_version === run.plan_version && item.file_sha256 === run.file_sha256)
  const publishable = run.status === 'finished' && task.kind === 'text' && task.status === 'ready' && task.test_id === run.test_id
    && test?.status === 'verified' && test.structure_ok && test.review_ok && /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(test.scenario_id)
    && test.path === `tests/${test.scenario_id}.generated.users.ts` && task.plan_version === run.plan_version
    && data.plans.some((plan) => plan.task_id === task.id && plan.version === run.plan_version && plan.status === 'approved'
      && plan.test_sha === run.test_sha)
  const scenarios = report ? listScenarios(data, run, report, test) : []
  const problem = report?.attempts.find((item) => item.result === 'failed')
    ?? report?.attempts.find((item) => item.result === 'blocked' || item.result === 'stale')
  const unavailable = run.conclusion === 'blocked' || run.conclusion === 'stale' ? run.conclusion : null
  const retryMissing = run.reasons.includes('retry_missing') || report?.results.some((item) => item.reasons.includes('retry_missing'))
  const canStart = writable && canRepeat(run) && overview.environments.some((item) => item.status === 'ready' && item.target)
  const observed = run.observations.at(-1)
  const time = (value: string) => utcTime(value, Date.parse(run.created_at), true)
  const related = runs.filter((item) => item.id === run.source_run_id || item.source_run_id === run.id)
  const title = taskTitle(task, overview)
  const next = canStart ? (
    <>Любой участник QA может <button className="inline-action" onClick={() => setRepeat(true)}>создать новый запуск</button> с отдельным отчётом.</>
  ) : writable ? 'Для нового запуска нужна готовая среда.' : 'Доступен только просмотр. Новый запуск временно недоступен.'

  return (
    <>
      <div className="topline detail-title">
        <div>
          <PageTitle title={title} />
          <div className="meta">
            <Icon name="database" />{run.target.environment} · Версия {run.target.version_no} · Ожидаемый SHA <code>{shortSha(run.target.commit_sha)}</code> ·
            <span>{utcTime(run.created_at)} UTC</span>
          </div>
        </div>
      </div>
      {unavailable && (
        <div className="note warn verdict">
          <Icon name="alert" />
          <div>
            <strong>{CONCLUSION[unavailable]}. </strong>
            {retryMissing ? 'Второй попытки не было.' : run.reasons.map(reasonText).join(' · ')}
            <span>{next} {retryMissing && 'Новый запуск не добавит вторую попытку.'}</span>
          </div>
        </div>
      )}
      {problem && run.status !== 'finished' && (
        <p className="note">
          {run.status === 'cancelled' ? 'Запуск отменён. Заключения нет.' : 'Отчёт неполный. Данные обновляются по мере выполнения.'}
          {run.cancel && runActive(run) && ' Отмена в процессе.'}
        </p>
      )}
      <ReportStatus report={report} error={error} reload={reload} />
      <div className="board detail">
        <div className="column qa-report">
          {problem && report
            ? <AttemptDetails attempt={problem} report={report} test={test} onStale={reload} />
            : <Status run={run} data={data} />}
          {report && <ReportExplanation report={report} />}
          {report && <HealReport heal={report.heal} />}
          {report && <Recordings key={run.id} scenarios={scenarios} run={run} report={report} onStale={reload} />}
          {report && <Scenarios scenarios={scenarios} run={run} report={report} test={test} onStale={reload} />}
          {publishable && (
            <TestPublication key={`${run.id}:${test.file_sha256}:${me.id}`} run={run} task={task} test={test} me={me}
              writable={writable && !!report && !error} />
          )}
        </div>
        <aside className="panel pad about">
          <h2>О проверке</h2>
          <dl>
            <div><dt>Задача</dt><dd>{TASK_STATUS[task.status]}</dd></div>
            <div><dt>Запуск</dt><dd>{RUN_STATUS[run.status]}</dd></div>
            <div><dt>Результат</dt><dd><Conclusion run={run} /></dd></div>
          </dl>
          <dl>
            <div><dt>Инициатор</dt><dd>{run.initiator.display_name}</dd></div>
            <div><dt>Создан</dt><dd>{time(run.created_at)} UTC</dd></div>
            {run.finished_at && <div><dt>Завершён</dt><dd>{time(run.finished_at)} UTC</dd></div>}
          </dl>
          <h3>Сборка</h3>
          <dl>
            <div><dt>Ожидалась</dt><dd><code>{shortSha(run.target.commit_sha)}</code></dd></div>
            <div><dt>Последний замер</dt><dd>{observed?.commit ? <code>{shortSha(observed.commit)}</code> : 'Нет данных'}</dd></div>
          </dl>
          <VersionDialog run={run} />
          <a href={taskPath(task.id)} className="textlink" onClick={(event) => {
            if (event.button || event.ctrlKey || event.altKey || event.shiftKey || event.metaKey) return
            event.preventDefault()
            window.location.hash = taskPath(task.id)
            window.history.replaceState({ ...window.history.state, section: 'runs' }, '')
          }}>Задача и все запуски<Icon name="next" /></a>
          {related.map((item) => (
            <a href={runPath(item)} className="textlink" key={item.id}>
              {item.id === run.source_run_id ? 'Исходный запуск' : 'Повтор'} · {formatTime(item.created_at)}<Icon name="next" />
            </a>
          ))}
          {!unavailable && canRepeat(run) && (
            <div className="restart">
              <p>Новый запуск создаст отдельный отчёт. Число попыток в этом отчёте не изменится.</p>
              {canStart
                ? <button className="btn solid" onClick={() => setRepeat(true)}><Icon name="retry" />Новый запуск</button>
                : <p>{next}</p>}
            </div>
          )}
          {writable && (
            <RunCancel run={run} me={me} compact onRefresh={() => onChanged('')}
              onDone={() => {
                flushSync(() => onChanged('Отмена запуска принята.'))
                document.documentElement.scrollTop = 0
                document.querySelector('h1')?.focus({ preventScroll: true })
              }} />
          )}
        </aside>
      </div>
      {report && (
        <details className="panel pad full-report">
          <summary>Полный отчёт, замеры и расходы</summary>
          <div className="mt-3 grid gap-4">
            {run.started_at && <p>Начат {formatTime(run.started_at)}</p>}
            {run.cancel && <p>Отмена · {run.cancel.actor?.display_name ?? 'Система'} · {formatTime(run.cancel.at)} · {reasonText(run.cancel.reason)}</p>}
            {run.reasons.length > 0 && <p>Основания · {run.reasons.map(reasonText).join(' · ')}</p>}
            <ReportBody run={run} report={report} reload={reload} />
          </div>
        </details>
      )}
      {canRepeat(run) && (
        <Dialog title="Новый запуск" open={repeat} onClose={() => setRepeat(false)}>
          <p>{title}. Выберите среду для отдельного запуска. Предыдущий отчёт не изменится.</p>
          {!writable && <p role="alert">Дождитесь восстановления связи.</p>}
          <fieldset disabled={!writable}>
            <RunRepeat run={run} overview={overview} writable={writable} compact onRefresh={() => onChanged('')} onDone={(created) => {
              setRepeat(false)
              onChanged('Создан отдельный запуск.', created)
              window.location.hash = runPath(created)
            }} />
          </fieldset>
        </Dialog>
      )}
    </>
  )
}
