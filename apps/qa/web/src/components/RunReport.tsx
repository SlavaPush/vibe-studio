import { useEffect, useRef, useState, type MouseEvent, type ReactNode } from 'react'
import { ApiRequestError, apiUrl, asApiError, downloadFile, fileUrl } from '@/api/client'
import type { Attempt, Evidence, Report, Run, ScenarioResult } from '@/api/types'
import { HealReport } from '@/components/AgentRuns'
import { Button, Muted } from '@/components/ui'
import { attemptFailure, reasonText } from '@/lib/describe'
import {
  ATTEMPT_CATEGORY,
  ATTEMPT_RESULT,
  ATTEMPT_STATUS,
  CALL_OUTCOME,
  DOWNLOAD_ERROR,
  EVIDENCE_KIND,
  EVIDENCE_STATUS,
  OBSERVATION_PHASE,
  RUN_STATUS,
  SCENARIO_CATEGORY,
  SCENARIO_RESULT,
  UNKNOWN,
  formatCost,
  formatCount,
  formatDuration,
  formatSize,
  formatTime,
} from '@/lib/labels'
import { useRunReport, type ReportProps } from '@/lib/use-report'
import { runActive } from '@/lib/permissions'

const cell = 'border-b px-2 py-2 text-left align-top'
const NOT_SET = 'не указано'

function Field({ name, children }: { name: string; children: ReactNode }) {
  return (
    <div className="grid gap-1 sm:grid-cols-[minmax(8rem,12rem)_1fr] sm:gap-2">
      <dt className="font-medium">{name}</dt>
      <dd className="min-w-0 break-words">{children}</dd>
    </div>
  )
}

function Reasons({ reasons }: { reasons: string[] }) {
  if (reasons.length === 0) return <>нет</>
  return <>{reasons.map(reasonText).join('; ')}</>
}

const text = (value: string | null) => (value === null ? NOT_SET : value === '' ? 'пустая строка' : value)

function Table({ caption, head, children }: { caption: string; head: string[]; children: ReactNode }) {
  return (
    <div className="min-w-0">
      <table className="data-table w-full text-sm">
        <caption className="mb-1 text-left font-medium">{caption}</caption>
        <thead>
          <tr>
            {head.map((name) => (
              <th key={name} scope="col" className={cell}>
                {name}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>{children}</tbody>
      </table>
    </div>
  )
}

function Version({ run }: { run: Run }) {
  return (
    <div className="grid gap-2">
      <h5 className="font-medium">Проверяемая версия</h5>
      <dl className="grid gap-1 text-sm">
        <Field name="Среда">{run.target.environment}</Field>
        <Field name="Номер версии">{run.target.version_no}</Field>
        <Field name="Ожидаемый SHA">
          <span className="font-mono break-all">{run.target.commit_sha}</span>
        </Field>
        <Field name="Версия тестов">
          <span className="font-mono break-all">{run.test_sha}</span>
        </Field>
        <Field name="Образ тестов">
          {run.image ? <span className="font-mono break-all">{run.image}</span> : UNKNOWN}
        </Field>
        <Field name="Playwright">{run.playwright ?? UNKNOWN}</Field>
        <Field name="Chromium">{run.chromium ?? UNKNOWN}</Field>
      </dl>
      {run.observations.length === 0 ? (
        <Muted>Измерений версии пока нет.</Muted>
      ) : (
        <Table caption={`Измерения версии запуска ${run.id}`} head={['Время', 'Фаза', 'Commit', 'Instance', 'Ошибка']}>
          {run.observations.map((item, index) => (
            <tr key={`${item.at}-${index}`}>
              <td data-label="Время" className={cell}>{formatTime(item.at)}</td>
              <td data-label="Фаза" className={cell}>{OBSERVATION_PHASE[item.phase] ?? item.phase}</td>
              <td data-label="Commit" className={`${cell} font-mono break-all`}>{item.commit ?? UNKNOWN}</td>
              <td data-label="Instance" className={cell}>{item.instance ?? UNKNOWN}</td>
              <td data-label="Ошибка" className={cell}>{item.error ?? 'нет'}</td>
            </tr>
          ))}
        </Table>
      )}
    </div>
  )
}

function Results({ run, results }: { run: Run; results: ScenarioResult[] }) {
  return (
    <div className="grid gap-2">
      <h5 className="font-medium">Результаты сценариев</h5>
      {results.length === 0 ? (
        <Muted>
          {run.status === 'finished' ? 'Результатов сценариев нет.' : 'Результатов пока нет: запуск не завершён.'}
        </Muted>
      ) : (
        <Table caption={`Результаты сценариев запуска ${run.id}`} head={['Сценарий', 'Итог', 'Категория', 'Нестабильный', 'Причины']}>
          {results.map((item) => (
            <tr key={item.scenario_id}>
              <th scope="row" data-label="Сценарий" className={`${cell} font-mono`}>
                {item.scenario_id}
              </th>
              <td data-label="Итог" className={cell}>{SCENARIO_RESULT[item.result] ?? item.result}</td>
              <td data-label="Категория" className={cell}>{item.category ? (SCENARIO_CATEGORY[item.category] ?? item.category) : NOT_SET}</td>
              <td data-label="Нестабильный" className={cell}>{item.flaky ? 'да' : 'нет'}</td>
              <td data-label="Причины" className={cell}>
                <Reasons reasons={item.reasons} />
              </td>
            </tr>
          ))}
        </Table>
      )}
    </div>
  )
}

function attemptOutcome(attempt: Attempt): string {
  if (attempt.result) return ATTEMPT_RESULT[attempt.result] ?? attempt.result
  if (attempt.status === 'cancelled') return 'итога нет, отменена раньше результата'
  return 'итог ещё не получен'
}

export function FileAction({ file, onStale }: { file: Evidence; onStale: () => void }) {
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState<{ kind: 'error' | 'done'; text: string } | null>(null)
  const note = useRef<HTMLParagraphElement>(null)

  useEffect(() => {
    if (message?.kind === 'error') note.current?.focus()
  }, [message])

  const save = async (event: MouseEvent<HTMLAnchorElement>) => {
    event.preventDefault()
    if (busy) return
    setBusy(true)
    setMessage(null)
    try {
      const { blob, name } = await downloadFile(file.run_id, file.id)
      const url = URL.createObjectURL(blob)
      const link = document.createElement('a')
      link.href = url
      link.download = `${file.id}-${name ?? file.kind}`
      document.body.append(link)
      link.click()
      link.remove()
      setTimeout(() => URL.revokeObjectURL(url), 10_000)
      setMessage({ kind: 'done', text: `Файл ${file.id} скачан.` })
    } catch (error) {
      const failure: ApiRequestError = asApiError(error)
      setMessage({ kind: 'error', text: DOWNLOAD_ERROR[failure.code] ?? failure.message })
      if (failure.status !== 401) onStale()
    } finally {
      setBusy(false)
    }
  }

  let action: ReactNode
  if (file.status === 'available') {
    action = (
      <a
        href={apiUrl(fileUrl(file.run_id, file.id))}
        download
        className="underline"
        aria-label={`Скачать файл ${file.id}: ${EVIDENCE_KIND[file.kind] ?? file.kind}`}
        aria-disabled={busy || undefined}
        onClick={(event) => void save(event)}
      >
        {busy ? 'Скачиваем…' : 'Скачать'}
      </a>
    )
  } else if (file.status === 'pending') {
    action = file.available_at
      ? `Ссылки пока нет. Станет доступен ${formatTime(file.available_at)}`
      : 'Ссылки пока нет. Время доступности ещё не определено'
  } else {
    action = `Ссылки нет: ${file.reason ? reasonText(file.reason) : EVIDENCE_STATUS[file.status].toLowerCase()}`
  }

  return (
    <div className="grid gap-1">
      <span>{action}</span>
      {message && (
        <p
          ref={note}
          tabIndex={-1}
          role={message.kind === 'error' ? 'alert' : 'status'}
          className={message.kind === 'error' ? 'text-destructive' : 'text-muted-foreground'}
        >
          {message.text}
        </p>
      )}
    </div>
  )
}

function Files({ caption, files, onStale }: { caption: string; files: Evidence[]; onStale: () => void }) {
  if (files.length === 0) return <Muted>Файлов нет.</Muted>
  return (
    <Table caption={caption} head={['Файл', 'Размер', 'Состояние', 'Доступен с', 'Хранится до', 'Скачивание']}>
      {files.map((file) => (
        <tr key={file.id}>
          <th scope="row" data-label="Файл" className={cell}>
            {EVIDENCE_KIND[file.kind] ?? file.kind}{file.title && ` · ${file.title}`} <span className="font-mono text-xs">{file.id}</span>
          </th>
          <td data-label="Размер" className={cell}>{formatSize(file.size_bytes)}</td>
          <td data-label="Состояние" className={cell}>
            {EVIDENCE_STATUS[file.status] ?? file.status}
            {file.reason && `. Причина: ${reasonText(file.reason)}`}
          </td>
          <td data-label="Доступен с" className={cell}>
            {file.available_at ? formatTime(file.available_at) : file.status === 'pending' ? 'ещё не определено' : NOT_SET}
          </td>
          <td data-label="Хранится до" className={cell}>{file.expires_at ? formatTime(file.expires_at) : 'без срока, образец сравнения'}</td>
          <td data-label="Скачивание" className={cell}>
            <FileAction file={file} onStale={onStale} />
          </td>
        </tr>
      ))}
    </Table>
  )
}

export function AttemptSteps({ attempt, step }: { attempt: Attempt; step?: number | null }) {
  if (!attempt.steps.length) return <>Шаги не записаны.</>
  const numbered = attempt.steps.every((line) => /^\d+\. /.test(line))
  return (
    <ol className={numbered ? 'numbered-steps' : 'list-decimal pl-5'} aria-label={`Шаги: сценарий ${attempt.scenario_id}, попытка ${attempt.number}`}>
      {attempt.steps.map((line, index) => (
        <li key={index}>{index + 1 === step ? <strong>{line} · Проверенное утверждение</strong> : line}</li>
      ))}
    </ol>
  )
}

function AttemptItem({ attempt, report, onStale }: { attempt: Attempt; report: Report; onStale: () => void }) {
  const failure = attemptFailure(report, attempt)
  const files = report.files.filter((file) => file.attempt_id === attempt.id)
  const showCheck = attempt.result !== 'passed' || attempt.assertion_id !== null || attempt.expected !== null || attempt.actual !== null
  const title = `Сценарий ${attempt.scenario_id}, попытка ${attempt.number}`
  return (
    <li className="grid gap-2 rounded-md border p-3">
      <h6 className="font-medium">
        {title}: {ATTEMPT_STATUS[attempt.status] ?? attempt.status}, {attemptOutcome(attempt)}
      </h6>
      <dl className="grid gap-1 text-sm">
        <Field name="Начата">{formatTime(attempt.started_at)}</Field>
        <Field name="Завершена">
          {attempt.finished_at ? formatTime(attempt.finished_at) : attempt.status === 'running' ? 'ещё выполняется' : UNKNOWN}
        </Field>
        <Field name="Длительность">{formatDuration(attempt.duration_ms)}</Field>
        {showCheck && (
          <>
            <Field name="Нарушенное утверждение">
              <span className="font-mono">{text(attempt.assertion_id)}</span>
            </Field>
            <Field name="Ожидание">{text(attempt.expected)}</Field>
            <Field name="Наблюдение">{text(attempt.actual)}</Field>
          </>
        )}
        <Field name="Категория">{attempt.category ? (ATTEMPT_CATEGORY[attempt.category] ?? attempt.category) : NOT_SET}</Field>
        {failure?.cause && <Field name="Причина по сценарию">{SCENARIO_CATEGORY[failure.cause]}</Field>}
        <Field name="Причины">
          <Reasons reasons={attempt.reasons} />
        </Field>
        <Field name="Шаги">
          <AttemptSteps attempt={attempt} step={failure?.step} />
        </Field>
      </dl>
      <Files caption={`Файлы: ${title.toLowerCase()}`} files={files} onStale={onStale} />
    </li>
  )
}

function Attempts({ report, run, onStale }: { report: Report; run: Run; onStale: () => void }) {
  const ids = new Set(report.attempts.map((item) => item.id))
  const orphans = report.files.filter((file) => !ids.has(file.attempt_id))
  return (
    <div className="grid gap-2">
      <h5 className="font-medium">Попытки и файлы</h5>
      {report.attempts.length === 0 ? (
        <Muted>
          {run.status === 'finished'
            ? 'Попыток нет: запуск завершён до начала тестов.'
            : run.status === 'cancelled'
              ? 'Попыток нет: запуск отменён до начала тестов.'
              : 'Попыток пока нет.'}
        </Muted>
      ) : (
        <ol className="grid gap-3" aria-label={`Попытки запуска ${run.id}`}>
          {report.attempts.map((attempt) => (
            <AttemptItem
              key={attempt.id}
              attempt={attempt}
              report={report}
              onStale={onStale}
            />
          ))}
        </ol>
      )}
      {orphans.length > 0 && <Files caption={`Файлы без попытки в отчёте запуска ${run.id}`} files={orphans} onStale={onStale} />}
    </div>
  )
}

function Timing({ report }: { report: Report }) {
  const value = (ms: number | null) => (ms === null ? 'не измерено' : formatDuration(ms))
  return (
    <div className="grid gap-2">
      <h5 className="font-medium">Времена</h5>
      <dl className="grid gap-1 text-sm">
        <Field name="Ожидание в очереди">{value(report.timing.queue_ms)}</Field>
        <Field name="Выполнение">{value(report.timing.execution_ms)}</Field>
        <Field name="Создание теста">{value(report.timing.generation_ms)}</Field>
        <Field name="Ожидание человека">{value(report.timing.human_wait_ms)}</Field>
      </dl>
    </div>
  )
}

function Usage({ report, run }: { report: Report; run: Run }) {
  const { usage } = report
  return (
    <div className="grid gap-2">
      <h5 className="font-medium">Расходы</h5>
      <dl className="grid gap-1 text-sm">
        <Field name="Общая стоимость">
          {usage.cost_usd === null ? 'Стоимость неизвестна: цена части обращений не определена' : formatCost(usage.cost_usd)}
        </Field>
        <Field name="Обращений к модели QA">{usage.calls.length}</Field>
      </dl>
      {usage.calls.length > 0 && (
        <Table
          caption={`Обращения к модели QA, запуск ${run.id}`}
          head={['№', 'Модель', 'Входные токены', 'Выходные токены', 'Стоимость', 'Исход']}
        >
          {usage.calls.map((call, index) => (
            <tr key={index}>
              <th scope="row" data-label="№" className={cell}>
                {index + 1}
              </th>
              <td data-label="Модель" className={cell}>{call.model}</td>
              <td data-label="Входные токены" className={cell}>{formatCount(call.input_tokens)}</td>
              <td data-label="Выходные токены" className={cell}>{formatCount(call.output_tokens)}</td>
              <td data-label="Стоимость" className={cell}>{formatCost(call.cost_usd)}</td>
              <td data-label="Исход" className={cell}>{CALL_OUTCOME[call.outcome] ?? call.outcome}</td>
            </tr>
          ))}
        </Table>
      )}
      {usage.chat !== null &&
        (usage.chat.length === 0 ? (
          <Muted>Обращений чата пока нет.</Muted>
        ) : (
          <Table caption={`Обращения чата, запуск ${run.id}`} head={['Попытка', 'Модель', 'Отправлено сообщений', 'Время ответа', 'Стоимость']}>
            {usage.chat.map((call) => (
              <tr key={call.attempt_id}>
                <th scope="row" data-label="Попытка" className={`${cell} font-mono`}>
                  {call.attempt_id}
                </th>
                <td data-label="Модель" className={cell}>{call.model ?? UNKNOWN}</td>
                <td data-label="Отправлено сообщений" className={cell}>{call.sent === null ? 'исход отправки неизвестен' : call.sent}</td>
                <td data-label="Время ответа" className={cell}>{call.response_ms === null ? UNKNOWN : formatDuration(call.response_ms)}</td>
                <td data-label="Стоимость" className={cell}>{formatCost(call.cost_usd)}</td>
              </tr>
            ))}
          </Table>
        ))}
    </div>
  )
}

function Completeness({ run, report }: { run: Run; report: Report }) {
  if (runActive(run)) {
    return <p className="text-sm font-medium">Отчёт неполный: запуск в состоянии «{RUN_STATUS[run.status]}». Данные дополняются по ходу выполнения.</p>
  }
  if (run.status === 'cancelled') {
    return <p className="text-sm font-medium">Запуск отменён. В отчёте только попытки, начатые до отмены. Заключения нет.</p>
  }
  if (report.attempts.some((item) => item.status === 'running')) {
    return <p className="text-sm font-medium">Отчёт неполный: есть незавершённые попытки.</p>
  }
  return null
}

export function ReportStatus({ report, error, reload }: ReturnType<typeof useRunReport>) {
  return (
    <>
      {error && (
        <div role="alert" className="flex flex-wrap items-center gap-3 rounded-md border border-destructive/40 p-3 text-sm">
          <span>
            {report ? 'Не удалось обновить отчёт.' : 'Отчёт не загружен.'} {error.message}
          </span>
          <Button variant="outline" onClick={reload}>
            Загрузить отчёт снова
          </Button>
        </div>
      )}
      {report === null ? (
        !error && (
          <p role="status" className="text-sm">
            Загрузка отчёта…
          </p>
        )
      ) : null}
    </>
  )
}

const EXPLANATION_REASON: Record<string, string> = {
  invalid_response: 'ответ модели не прошёл проверку',
  result_not_saved: 'ответ получен, но не сохранён',
  interrupted: 'обработка пояснения прервана',
  access_unavailable: 'не удалось проверить доступ автора',
  decision_not_allowed: 'условия для обращения к модели изменились',
}

export function ReportExplanation({ report }: { report: Report }) {
  const analysis = report.analysis
  if (!analysis || (!analysis.human_review && analysis.explanation_state === 'none')) return null
  const { explanation_state: state, explanation_reason: reason } = analysis
  return (
    <div role="status" className="panel pad grid gap-2 text-sm">
      {analysis.human_review && (
        <p><strong>Нужен разбор человеком.</strong> Причина не установлена. Проверьте попытки и доказательства по сценарию.</p>
      )}
      {state === 'pending' && <p>Пояснение модели ещё не готово. Результаты проверки уже доступны.</p>}
      {state === 'ready' && report.explanation && (
        <div>
          <strong>Пояснение модели</strong>
          <p className="mt-1 whitespace-pre-line">{report.explanation}</p>
          <Muted>Заключение основано на результатах проверки. Модель может ошибаться.</Muted>
        </div>
      )}
      {state === 'failed' && (
        <p>Пояснение модели недоступно{reason && ` · ${EXPLANATION_REASON[reason] ?? reasonText(reason)}`}. Результаты проверки сохранены.</p>
      )}
    </div>
  )
}

export function ReportBody({ run, report, reload }: { run: Run; report: Report; reload: () => void }) {
  return (
    <>
      <Completeness run={run} report={report} />
      <Version run={run} />
      <Results run={run} results={report.results} />
      <Attempts report={report} run={run} onStale={reload} />
      <Timing report={report} />
      <Usage report={report} run={run} />
    </>
  )
}

export function RunReport(props: ReportProps) {
  const state = useRunReport(props)
  const { run } = props
  const id = `report-${run.id}`
  return (
    <section aria-labelledby={id} className="grid gap-4 border-t pt-3">
      <h4 id={id} className="font-semibold">
        Отчёт запуска {run.id}
      </h4>
      <ReportStatus {...state} />
      {state.report && <ReportExplanation report={state.report} />}
      {state.report && <HealReport heal={state.report.heal} nested />}
      {state.report && <ReportBody run={run} report={state.report} reload={state.reload} />}
    </section>
  )
}
