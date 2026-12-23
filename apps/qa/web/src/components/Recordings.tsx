import { useEffect, useId, useRef, useState, type KeyboardEvent } from 'react'
import { ApiRequestError, asApiError, downloadFile } from '@/api/client'
import type { Attempt, Evidence, Report, Run } from '@/api/types'
import { LoadError, Preview, type FileProps } from '@/components/Evidence'
import { Icon, type IconName } from '@/components/Icon'
import { reasonText } from '@/lib/describe'
import { ATTEMPT_RESULT, ATTEMPT_STATUS, DOWNLOAD_ERROR, formatTime } from '@/lib/labels'
import { runActive } from '@/lib/permissions'

const TABS = [['video', 'Видео'], ['trace', 'Трейс']] as const
const VIEWER_URL = `${import.meta.env.BASE_URL}trace/index.html`
const VIEWER_TIMEOUT_MS = 30_000

function Trace({ file, onStale }: FileProps) {
  const frame = useRef<HTMLIFrameElement>(null)
  const [loaded, setLoaded] = useState(false)
  const [error, setError] = useState<string>()
  const [again, setAgain] = useState(0)
  const { run_id, id } = file

  useEffect(() => {
    const listener = new AbortController()
    let timer: ReturnType<typeof setTimeout> | undefined
    const ready = new Promise<void>((resolve, reject) => {
      timer = setTimeout(() => reject(new ApiRequestError(0, 'viewer_unavailable', 'Trace Viewer не загрузился. Повторите загрузку.')), VIEWER_TIMEOUT_MS)
      window.addEventListener('message', (event) => {
        if (event.origin !== window.location.origin || event.source !== frame.current?.contentWindow) return
        if (event.data?.method !== 'ready') return
        clearTimeout(timer)
        resolve()
      }, { signal: listener.signal })
    })
    Promise.all([downloadFile(run_id, id), ready]).then(([{ blob }]) => {
      const viewer = frame.current?.contentWindow
      if (listener.signal.aborted || !viewer) return
      viewer.history.pushState = viewer.history.replaceState
      viewer.postMessage({ method: 'load', params: { trace: blob } }, window.location.origin)
      setLoaded(true)
    }).catch((failure: unknown) => {
      const problem = asApiError(failure)
      if (listener.signal.aborted || problem.status === 401) return
      setError(DOWNLOAD_ERROR[problem.code] ?? problem.message)
      onStale()
    })
    return () => {
      listener.abort()
      clearTimeout(timer)
    }
  }, [run_id, id, again, onStale])

  if (error) return <LoadError message={error} onRetry={() => { setError(undefined); setAgain(again + 1) }} />
  return (
    <>
      {!loaded && <p role="status">Загрузка трейса…</p>}
      <iframe ref={frame} src={VIEWER_URL} title="Playwright Trace Viewer" className={loaded ? '' : 'invisible'} />
    </>
  )
}

function Recording({ kind, file, attempt, run, onStale }: {
  kind: Evidence['kind']; file?: Evidence; attempt?: Attempt; run: Run; onStale: () => void
}) {
  const record = kind === 'video' ? 'Видео' : 'Трейс'
  if (!attempt) {
    return <p>{runActive(run) ? `Запуск ещё выполняется. ${record} появится после завершения попытки.` : 'Записи нет: у сценария нет попыток.'}</p>
  }
  if (attempt.status === 'running') return <p>Попытка ещё выполняется. {record} появится после её завершения.</p>
  if (!file) {
    return <p>Записи нет. Файл не сохранён для этой попытки, или запуск создан до появления записи.</p>
  }
  if (file.status === 'pending') {
    return <p>{record} ожидает выдачи. {file.available_at ? `Время доступности: ${formatTime(file.available_at)}.` : 'Время доступности ещё не определено.'}</p>
  }
  if (file.status === 'withheld') return <p>{record} не выдаётся{file.reason && `: ${reasonText(file.reason)}`}.</p>
  if (file.status === 'expired') return <p>Срок хранения истёк{file.expires_at && ` ${formatTime(file.expires_at)}`}.</p>
  return kind === 'video'
    ? <Preview key={file.id} file={file} onStale={onStale} />
    : <Trace key={file.id} file={file} onStale={onStale} />
}

function Choice({ icon, label, value, options, onChange }: {
  icon: IconName; label: string; value?: string; options: [string, string][]; onChange: (value: string) => void
}) {
  return (
    <span className="select">
      <Icon name={icon} />
      <select aria-label={label} value={value} onChange={(event) => onChange(event.target.value)}>
        {options.map(([id, caption]) => <option key={id} value={id}>{caption}</option>)}
      </select>
      <Icon name="down" />
    </span>
  )
}

export function Recordings({ scenarios, run, report, onStale }: {
  scenarios: { id: string; name: string }[]; run: Run; report: Report; onStale: () => void
}) {
  const id = useId()
  const tabs = useRef<HTMLDivElement>(null)
  const [tab, setTab] = useState<(typeof TABS)[number][0]>('video')
  const [picked, setPicked] = useState<{ scenario: string; attempt?: string; file?: Evidence }>()

  const attemptsOf = (scenario?: string) => report.attempts.filter((item) => item.scenario_id === scenario)
  const unsuccessful = (item: Attempt) => item.result !== null && item.result !== 'passed'
  const scenario = scenarios.find((item) => item.id === picked?.scenario)
    ?? scenarios.find((item) => {
      const result = report.results.find((entry) => entry.scenario_id === item.id)
      return result ? result.result !== 'passed' : attemptsOf(item.id).some(unsuccessful)
    })
    ?? scenarios[0]
  const attempts = attemptsOf(scenario?.id)
  const attempt = attempts.find((item) => item.id === picked?.attempt) ?? attempts.find(unsuccessful) ?? attempts[0]
  const files = report.files.filter((item) => item.attempt_id === attempt?.id && item.kind === tab)
  const file = files.find((item) => item.id === picked?.file?.id)
    ?? files.find((item) => item.title === picked?.file?.title)
    ?? files[0]
  if (!scenario) return null
  if (!picked && file?.status === 'available') setPicked({ scenario: scenario.id, attempt: attempt?.id, file })

  const move = (event: KeyboardEvent) => {
    const index = TABS.findIndex(([key]) => key === tab)
    const next = { ArrowRight: index + 1, ArrowLeft: index - 1, Home: 0, End: TABS.length - 1 }[event.key]
    if (next === undefined) return
    event.preventDefault()
    const target = (next + TABS.length) % TABS.length
    setTab(TABS[target][0])
    tabs.current?.querySelectorAll('button')[target].focus()
  }

  return (
    <section className="panel pad recordings">
      <div className="sectionhead">
        <h2 id={`${id}-title`}>Запись</h2>
        <div ref={tabs} className="tabs" role="tablist" aria-labelledby={`${id}-title`} onKeyDown={move}>
          {TABS.map(([key, label]) => (
            <button key={key} id={`${id}-${key}`} role="tab" aria-selected={tab === key} aria-controls={`${id}-panel`}
              tabIndex={tab === key ? 0 : -1} onClick={() => setTab(key)}>{label}</button>
          ))}
        </div>
      </div>
      <div className="choices">
        <Choice icon="report" label="Сценарий записи" value={scenario.id} options={scenarios.map((item) => [item.id, item.name])}
          onChange={(value) => setPicked({ scenario: value })} />
        {attempts.length > 1 && (
          <Choice icon="retry" label="Попытка" value={attempt?.id}
            options={attempts.map((item) => [item.id,
              `Попытка ${item.number} · ${(item.result ? ATTEMPT_RESULT[item.result] : ATTEMPT_STATUS[item.status]).toLowerCase()}`])}
            onChange={(value) => setPicked({ scenario: scenario.id, attempt: value })} />
        )}
        {files.length > 1 && (
          <Choice icon="file" label="Файл" value={file?.id}
            options={files.map((item, index) => [item.id, `${index + 1}. ${item.title ?? 'Без названия'}`])}
            onChange={(value) => setPicked({ scenario: scenario.id, attempt: attempt?.id, file: files.find((item) => item.id === value) })} />
        )}
      </div>
      <div id={`${id}-panel`} role="tabpanel" aria-labelledby={`${id}-${tab}`} tabIndex={0}>
        <Recording kind={tab} file={file} attempt={attempt} run={run} onStale={onStale} />
      </div>
    </section>
  )
}
