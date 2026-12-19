import { useId, useRef, useState, type FormEvent } from 'react'
import { createTask, getOverview, listRuns, listTasks } from '@/api/client'
import type { CreateSavedTask, CreateTextTask, EnvironmentName, Overview, Remaining, Run, Task, TaskExample } from '@/api/types'
import { EnvironmentSelect, LoadProblem, StreamStatus } from '@/components/common'
import { Icon } from '@/components/Icon'
import { Attention, Environments, Runner } from '@/components/Overview'
import { RunHistory, TaskHistory, type FilterProps, type HistoryData } from '@/components/RunHistory'
import { Dialog, PageTitle } from '@/components/Workspace'
import { ActionAlert, Button, Muted, Section, fieldClass } from '@/components/ui'
import { readyTarget } from '@/lib/describe'
import { defaultFilters, taskTitle, updatedAt } from '@/lib/history'
import { formatTime, shortSha } from '@/lib/labels'
import type { StreamMemory, StreamState } from '@/lib/stream'
import { useAction } from '@/lib/use-action'
import { useLive } from '@/lib/use-live'

async function loadDashboard(): Promise<HistoryData> {
  const [overview, tasks, response] = await Promise.all([getOverview(), listTasks(), listRuns()])
  const runs = [...new Map(response.map((run) => [run.id, run])).values()]
  runs.sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at))
  return { overview, tasks, runs, now: Date.now() }
}

function remaining(value: Remaining) {
  return `у вас ${value.participant_remaining}, всего ${value.total_remaining}`
}

function Limits({ overview }: { overview: Overview }) {
  const { limits } = overview
  return (
    <div className="grid gap-2">
      {limits === null ? (
        <Muted>Данные о лимитах недоступны. Остаток неизвестен.</Muted>
      ) : (
        <ul className="grid gap-1 text-sm">
          <li>Задачи по тексту: {remaining(limits.tasks)}.</li>
          <li>Проверки ответа чата: {remaining(limits.chat_reply)}.</li>
          <li>Сброс: {formatTime(limits.resets_at)}.</li>
          <li>{limits.paid_allowed ? 'Платные операции разрешены.' : 'Новые платные операции остановлены владельцем.'}</li>
        </ul>
      )}
      <h3 className="mt-3 text-sm font-medium">Покрытие каталога</h3>
      {overview.coverage === null ? (
        <Muted>Покрытие неизвестно: каталог сценариев не записан или пуст.</Muted>
      ) : (
        <p className="text-sm">
          Проверенный тест есть у {overview.coverage.verified} из {overview.coverage.total} сценариев каталога{' '}
          <span className="font-mono">{shortSha(overview.coverage.catalog_sha)}</span>.
        </p>
      )}
    </div>
  )
}

function taskLimit(overview: Overview): string {
  const { limits } = overview
  if (limits === null) return 'Остаток задач по тексту на сутки неизвестен: данные о лимитах недоступны.'
  const left = `Осталось задач по тексту на сутки UTC: ${remaining(limits.tasks)}. Сброс: ${formatTime(limits.resets_at)}.`
  return limits.paid_allowed ? left : `${left} Новые платные операции остановлены владельцем, задача не будет принята.`
}

function TextForm({ overview, onCreated, onRefresh }: { overview: Overview; onCreated: (task: Task) => void; onRefresh: () => void }) {
  const textId = useId()
  const field = useRef<HTMLTextAreaElement>(null)
  const [environment, setEnvironment] = useState<EnvironmentName | ''>('')
  const [text, setText] = useState('')
  const [invalid, setInvalid] = useState<string | null>(null)
  const action = useAction<CreateTextTask, Task>('create-text', createTask, onCreated)
  const locked = action.sending || action.awaiting

  const choose = (sample: TaskExample) => {
    setText(sample.text)
    setEnvironment(sample.environment)
    setInvalid(null)
    field.current?.focus()
  }

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    const target = readyTarget(overview.environments, environment)
    if (!target || !text.trim()) {
      setInvalid('Выберите готовую среду и опишите задачу.')
      return
    }
    setInvalid(null)
    action.submit({ kind: 'text', environment: target.environment, version_no: target.version_no, text })
  }

  return (
    <Section id="text-title" title="Новая задача по тексту">
      <form className="grid gap-3" onSubmit={submit} aria-busy={action.sending} noValidate>
        {overview.examples.length > 0 && (
          <details className="examples">
            <summary>Образцы задач</summary>
            <p className="text-sm">Выберите образец, при необходимости измените текст и среду, затем отправьте.</p>
            <ul className="flex flex-wrap gap-2">
              {overview.examples.map((sample) => (
                <li key={`${sample.environment}-${sample.text}`}>
                  <Button variant="outline" disabled={locked} onClick={() => choose(sample)} className="h-auto text-left">
                    {sample.text} ({sample.environment})
                  </Button>
                </li>
              ))}
            </ul>
          </details>
        )}
        <EnvironmentSelect
          environments={overview.environments}
          value={environment}
          onChange={setEnvironment}
          label="Среда задачи"
          disabled={locked}
        />
        <div className="grid gap-1">
          <label htmlFor={textId} className="text-sm font-medium">
            Текст задачи
          </label>
          <textarea
            id={textId}
            ref={field}
            rows={4}
            maxLength={4000}
            className={fieldClass}
            value={text}
            disabled={locked}
            aria-describedby={`${textId}-limit`}
            onChange={(event) => setText(event.target.value)}
          />
          <p id={`${textId}-limit`} className="text-xs text-muted-foreground">
            {taskLimit(overview)}
          </p>
        </div>
        {invalid && (
          <p role="alert" className="text-sm text-destructive">
            {invalid}
          </p>
        )}
        <ActionAlert
          notice={action.notice}
          sending={action.sending}
          onRetry={action.retry}
          onRefresh={onRefresh}
          onDismiss={action.dismiss}
        />
        <Button type="submit" disabled={locked} className="justify-self-start">
          {action.sending ? 'Ставим задачу…' : 'Поставить задачу'}
        </Button>
      </form>
    </Section>
  )
}

function SavedForm({ overview, onCreated, onRefresh }: { overview: Overview; onCreated: (task: Task) => void; onRefresh: () => void }) {
  const scenarioId = useId()
  const [environment, setEnvironment] = useState<EnvironmentName | ''>('')
  const [scenario, setScenario] = useState('')
  const saved = overview.saved.find((item) => item.scenario_id === scenario)
  const [invalid, setInvalid] = useState<string | null>(null)
  const action = useAction<CreateSavedTask, Task>('create-saved', createTask, onCreated)
  const locked = action.sending || action.awaiting

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    const target = readyTarget(overview.environments, environment)
    if (!target || !saved) {
      setInvalid('Выберите готовую среду и сценарий.')
      return
    }
    setInvalid(null)
    action.submit({
      kind: 'saved',
      environment: target.environment,
      version_no: target.version_no,
      scenario_id: saved.scenario_id,
      test_sha: saved.test_sha,
    })
  }

  return (
    <Section id="saved-title" title="Запустить сохранённый сценарий">
      {overview.saved.length === 0 ? (
        <Muted>Сохранённых сценариев нет.</Muted>
      ) : (
        <form className="grid gap-3" onSubmit={submit} aria-busy={action.sending} noValidate>
          <EnvironmentSelect
            environments={overview.environments}
            value={environment}
            onChange={setEnvironment}
            label="Среда сценария"
            disabled={locked}
          />
          <div className="grid gap-1">
            <label htmlFor={scenarioId} className="text-sm font-medium">
              Сценарий
            </label>
            <select
              id={scenarioId}
              className={fieldClass}
              value={scenario}
              disabled={locked}
              onChange={(event) => setScenario(event.target.value)}
            >
              <option value="">Выберите сценарий</option>
              {overview.saved.map((item) => (
                <option key={item.scenario_id} value={item.scenario_id}>
                  {item.title} ({item.scenario_id})
                </option>
              ))}
            </select>
            {saved && <Muted>{saved.title} · {saved.scenario_id}</Muted>}
          </div>
          {invalid && (
            <p role="alert" className="text-sm text-destructive">
              {invalid}
            </p>
          )}
          <ActionAlert
            notice={action.notice}
            sending={action.sending}
            onRetry={action.retry}
            onRefresh={onRefresh}
            onDismiss={action.dismiss}
          />
          <Button type="submit" disabled={locked} className="justify-self-start">
            {action.sending ? 'Ставим задачу…' : 'Запустить проверку'}
          </Button>
        </form>
      )}
    </Section>
  )
}

const lastEventId = async () => (await getOverview()).last_event_id

interface DashboardProps extends FilterProps {
  memory: StreamMemory
  stream: StreamState
  onState: (state: StreamState) => void
  onOpenTask: (task: Task) => void
}

export function Dashboard({ memory, stream, onState, onOpenTask, filters, setFilters }: DashboardProps) {
  const live = useLive(loadDashboard, { path: '/api/events', memory, start: lastEventId, onState })
  const [creating, setCreating] = useState(false)
  const { data } = live
  const names = new Map(data?.tasks.map((task) => [task.id, taskTitle(task, data.overview)]))
  const name = (run: Run) => names.get(run.task_id) ?? `Проверка в ${run.target.environment} · ${shortSha(run.target.commit_sha)}`
  const writable = stream === 'open' && !live.error

  return (
    <>
      <StreamStatus state={stream} />
      <div className="topline">
        <div>
          <PageTitle title="Проверки" />
          {data && <div className="stamp">Обновлено · {updatedAt(data.now)}</div>}
        </div>
        {data && writable && (
          <button className="btn solid" onClick={() => setCreating(true)}><Icon name="plus" />Новая проверка</button>
        )}
      </div>
      <LoadProblem error={live.error} hasData={data !== null} onRetry={live.refresh} />
      {data === null ? (
        !live.error && <p role="status" className="panel loading">Загрузка обзора…</p>
      ) : (
        <>
          <div className="board">
            <Attention data={data} name={name} />
            <Environments data={data} onFilter={(env) => {
              setFilters({ ...defaultFilters, env })
              document.querySelector<HTMLSelectElement>('.runs select[name="env"]')?.focus()
            }} />
            <RunHistory data={data} filters={filters} setFilters={setFilters} name={name} />
            <Runner data={data} name={name}><Limits overview={data.overview} /></Runner>
          </div>
          <TaskHistory {...data} />
          <Dialog title="Новая проверка" open={creating} onClose={() => setCreating(false)} wide>
            {!writable && <p role="alert">Нет актуальных данных. Дождитесь восстановления связи.</p>}
            <fieldset className="create-form grid gap-3" disabled={!writable}>
              <TextForm overview={data.overview} onCreated={onOpenTask} onRefresh={live.refresh} />
              <SavedForm overview={data.overview} onCreated={onOpenTask} onRefresh={live.refresh} />
            </fieldset>
          </Dialog>
        </>
      )}
    </>
  )
}
