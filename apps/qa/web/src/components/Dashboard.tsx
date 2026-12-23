import { useEffect, useId, useRef, useState, type FormEvent } from 'react'
import { flushSync } from 'react-dom'
import { createTask, getOverview, listRuns, listTasks } from '@/api/client'
import type { Comparison, CreateSavedTask, CreateTextTask, Overview, Remaining, Run, Task, TaskExample } from '@/api/types'
import { CheckTarget } from '@/components/CheckTarget'
import { EnvironmentSelect, LoadProblem, StreamStatus } from '@/components/common'
import { Icon } from '@/components/Icon'
import { Attention, BuildRecord, Environments, Runner } from '@/components/Overview'
import { Readiness } from '@/components/Readiness'
import { ChoosePair, RunComparison, Sample, type ComparisonNavigation } from '@/components/RunComparison'
import { OverviewFilters, RunHistory, TaskHistory, type FilterProps, type HistoryData } from '@/components/RunHistory'
import { BackLink, Dialog, PageTitle } from '@/components/Workspace'
import { ActionAlert, Button, Muted, Section, fieldClass } from '@/components/ui'
import { stageBusy } from '@/lib/describe'
import { showTarget } from '@/lib/focus'
import { comparisonPath, defaultFilters, runSelection, taskTitle, updatedAt } from '@/lib/history'
import { formatTime, shortSha } from '@/lib/labels'
import type { StreamSession, StreamState } from '@/lib/stream'
import { useAction } from '@/lib/use-action'
import { useCheckTarget } from '@/lib/use-check-target'
import { useLive } from '@/lib/use-live'

async function loadDashboard(): Promise<HistoryData> {
  const overview = await getOverview()
  const [tasks, response] = await Promise.all([listTasks(), listRuns()])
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
    </div>
  )
}

function taskLimit(overview: Overview): string {
  const { limits } = overview
  if (limits === null) return 'Остаток задач по тексту на сутки неизвестен: данные о лимитах недоступны.'
  const left = `Осталось задач по тексту на сутки UTC: ${remaining(limits.tasks)}. Сброс: ${formatTime(limits.resets_at)}.`
  return limits.paid_allowed ? left : `${left} Новые платные операции остановлены владельцем, задача не будет принята.`
}

interface FormProps {
  overview: Overview
  onCreated: (task: Task) => void
  onRefresh: () => void
  writable: boolean
}

function CreateNotice({ action, onRefresh }: {
  action: Pick<ReturnType<typeof useAction>, 'notice' | 'sending' | 'retry' | 'dismiss'>
  onRefresh: () => void
}) {
  const alert = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const active = document.activeElement
    if (action.notice && (active === document.body || active?.matches(':disabled'))) alert.current?.focus()
  }, [action.notice])
  if (!action.notice) return null
  return (
    <div ref={alert} tabIndex={-1}>
      <ActionAlert notice={action.notice} sending={action.sending} onRetry={action.retry} onRefresh={onRefresh} onDismiss={action.dismiss} />
    </div>
  )
}

function TextForm({ overview, onCreated, onRefresh, writable }: FormProps) {
  const textId = useId()
  const field = useRef<HTMLTextAreaElement>(null)
  const choice = useCheckTarget(overview, writable)
  const [text, setText] = useState('')
  const [invalid, setInvalid] = useState<string | null>(null)
  const action = useAction<CreateTextTask, Task>('create-text', createTask, onCreated)
  const locked = action.sending || action.awaiting

  const choose = (sample: TaskExample) => {
    setText(sample.text)
    choice.chooseEnvironment(sample.environment)
    setInvalid(null)
    field.current?.focus()
  }

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!writable || locked || choice.changed) return
    const { target } = choice
    if (!target || !text.trim()) {
      setInvalid('Выберите доступную среду и опишите задачу.')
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
            <p className="text-sm">Образец заменит текст и среду задачи. Перед отправкой их можно изменить.</p>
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
          busy={stageBusy(overview)}
          value={choice.environment}
          onChange={(value) => { choice.chooseEnvironment(value); setInvalid(null) }}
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
            onChange={(event) => { setText(event.target.value); setInvalid(null) }}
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
        <CreateNotice action={action} onRefresh={onRefresh} />
        <CheckTarget choice={choice} locked={locked} />
        <Button type="submit" disabled={locked || choice.changed} className="justify-self-start">
          {action.sending ? 'Ставим задачу…' : 'Поставить задачу'}
        </Button>
      </form>
    </Section>
  )
}

function SavedForm({ overview, onCreated, onRefresh, writable }: FormProps) {
  const scenarioId = useId()
  const choice = useCheckTarget(overview, writable)
  const { scenario, saved } = choice
  const [invalid, setInvalid] = useState<string | null>(null)
  const action = useAction<CreateSavedTask, Task>('create-saved', createTask, onCreated)
  const locked = action.sending || action.awaiting

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!writable || locked || choice.changed) return
    const { target } = choice
    if (!target || !saved) {
      setInvalid('Выберите доступную среду и сценарий.')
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
      {!overview.saved.length && !scenario && !locked ? (
        <Muted>Сохранённых сценариев нет.</Muted>
      ) : (
        <form className="grid gap-3" onSubmit={submit} aria-busy={action.sending} noValidate>
          <EnvironmentSelect
            environments={overview.environments}
            busy={stageBusy(overview)}
            value={choice.environment}
            onChange={(value) => { choice.chooseEnvironment(value); setInvalid(null) }}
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
              onChange={(event) => { choice.chooseScenario(event.target.value); setInvalid(null) }}
            >
              <option value="">Выберите сценарий</option>
              {scenario && !overview.saved.some((item) => item.scenario_id === scenario) && (
                <option value={scenario} disabled>{scenario} · Нет данных</option>
              )}
              {overview.saved.map((item) => (
                <option key={item.scenario_id} value={item.scenario_id}>
                  {item.title} ({item.scenario_id})
                </option>
              ))}
            </select>
            {saved && <Muted>{saved.title}</Muted>}
          </div>
          {invalid && (
            <p role="alert" className="text-sm text-destructive">
              {invalid}
            </p>
          )}
          <CreateNotice action={action} onRefresh={onRefresh} />
          <CheckTarget choice={choice} locked={locked} />
          <Button type="submit" disabled={locked || choice.changed} className="justify-self-start">
            {action.sending ? 'Ставим задачу…' : 'Запустить проверку'}
          </Button>
        </form>
      )}
    </Section>
  )
}

const lastEventId = (data: HistoryData) => data.overview.last_event_id

interface DashboardProps extends FilterProps, StreamSession {
  stream: StreamState
  onOpenTask: (task: Task) => void
  build?: string | null
  arrival: number
  comparison: Comparison | null
  navigation: ComparisonNavigation
}

export function Dashboard({ memory, stream, onState, checkSession, onOpenTask, filters, setFilters, build, arrival, comparison, navigation }: DashboardProps) {
  const live = useLive(loadDashboard, { path: '/api/events', memory, cursor: lastEventId, onState, checkSession })
  const [creating, setCreating] = useState(false)
  const [choosing, setChoosing] = useState(false)
  if (build === null) {
    if (creating) setCreating(false)
    if (choosing) setChoosing(false)
  }

  const choose = () => setChoosing(true)
  const { data } = live
  const names = new Map(data?.tasks.map((task) => [task.id, taskTitle(task, data.overview)]))
  const name = (run: Run) => names.get(run.task_id) ?? `Проверка в ${run.target.environment} · ${shortSha(run.target.commit_sha)}`
  const writable = stream === 'open' && !live.error
  const outdated = !!live.error || stream === 'lost' || stream === 'unavailable'
  const selection = data && !comparison && build !== null && runSelection(data.runs, filters, data.now)
  const sample = data?.overview.comparison

  const content = build === null ? (
    <div className="panel empty">
      <Icon name="warning" />
      <PageTitle title="Некорректная ссылка на сборку" />
      <p>В ссылке нужен один параметр <code>sha</code> — полный SHA сборки из 40 символов (0–9, a–f).</p>
      <a href="#/" className="btn solid">Открыть общий обзор</a>
    </div>
  ) : (
    <>
      {comparison && <BackLink />}
      <div className={comparison ? 'topline detail-title' : 'topline'}>
        <div>
          <PageTitle key={comparison ? comparisonPath(comparison) : `overview:${arrival}`} title={comparison ? 'Сравнение запусков' : 'Проверки'} />
          {data && <div className="stamp">
            {comparison && sample && comparisonPath(sample) === comparisonPath(comparison) && 'Сохранённый образец · '}
            Обновлено · {updatedAt(data.now)}
          </div>}
        </div>
        {data && comparison ? (
          <button className="btn" onClick={choose}><Icon name="compare" />Выбрать другую пару</button>
        ) : data && writable && (
          <button className="btn solid" onClick={() => setCreating(true)}><Icon name="plus" />Новая проверка</button>
        )}
      </div>
      <LoadProblem error={live.error} hasData={data !== null} onRetry={live.refresh} />
      {data === null ? (
        !live.error && <p role="status" className="panel loading">Загрузка обзора…</p>
      ) : comparison ? (
        <RunComparison data={data} comparison={comparison} name={name} navigation={navigation} />
      ) : selection && (
        <>
          <OverviewFilters data={data} filters={filters} setFilters={setFilters} choose={choose} />
          {build && <BuildRecord data={data} sha={build} outdated={outdated} />}
          <div className="board">
            <Readiness data={data} selected={selection.selected} filters={filters} setFilters={setFilters} name={name}
              outdated={outdated} />
            <div className="column context">
              <Environments data={data} outdated={outdated} onFilter={(env) => {
                flushSync(() => setFilters({ ...defaultFilters, env }))
                const title = document.getElementById('runs-title')
                showTarget(title)
                title?.scrollIntoView?.({ block: 'start' })
              }} />
              <Sample data={data} name={name} />
            </div>
            <Attention data={data} name={name} />
            <RunHistory data={data} filters={filters} setFilters={setFilters} name={name} choose={choose} selection={selection} />
            <Runner data={data} name={name}><Limits overview={data.overview} /></Runner>
          </div>
          <TaskHistory {...data} />
        </>
      )}
      {choosing && data && <ChoosePair data={data} comparison={comparison} name={name} close={() => setChoosing(false)} />}
    </>
  )

  return (
    <>
      <StreamStatus state={stream} />
      {data && !comparison && (
        <Dialog title="Новая проверка" open={creating} onClose={() => setCreating(false)} wide>
          {!writable && <p role="alert">Нет актуальных данных. Дождитесь восстановления связи.</p>}
          <fieldset className="create-form grid gap-3" disabled={!writable || build === null}>
            <TextForm overview={data.overview} onCreated={onOpenTask} onRefresh={live.refresh} writable={writable} />
            <SavedForm overview={data.overview} onCreated={onOpenTask} onRefresh={live.refresh} writable={writable} />
          </fieldset>
        </Dialog>
      )}
      {content}
    </>
  )
}
