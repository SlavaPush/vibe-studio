import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { cancelRun, cancelTask, getOverview, getTask, listRuns, repeatRun } from '@/api/client'
import type {
  Actor,
  CancelRun,
  CancelTask,
  EnvironmentName,
  Overview,
  QaEvent,
  RepeatRun,
  Report,
  Run,
  Task,
} from '@/api/types'
import { EnvironmentSelect, LoadProblem, StreamStatus } from '@/components/common'
import { RunReport } from '@/components/RunReport'
import { reasonText, readyTarget, waitingReason } from '@/lib/describe'
import { ActionAlert, Button, Muted, Section } from '@/components/ui'
import {
  CONCLUSION,
  EVENT_TYPE,
  RUN_STATUS,
  TASK_STATUS,
  TASK_STEP,
  formatTime,
  shortSha,
} from '@/lib/labels'
import { canCancelRun, canCancelTask, canRepeat, runActive, taskCancelPossible } from '@/lib/permissions'
import type { StreamMemory } from '@/lib/stream'
import { useAction } from '@/lib/use-action'
import { COALESCE_MS, useLive } from '@/lib/use-live'

interface CardData {
  task: Task
  runs: Run[]
  overview: Overview
}

const REPORT_EVENTS = new Set<QaEvent['type']>(['run_created', 'run_changed', 'attempt_changed', 'file_changed', 'report_updated'])
const RUN_EVENTS = new Set<QaEvent['type']>(['run_created', 'run_changed', 'report_updated'])

function Field({ name, children }: { name: string; children: ReactNode }) {
  return (
    <div className="grid gap-1 sm:grid-cols-[minmax(8rem,12rem)_1fr] sm:gap-2">
      <dt className="font-medium">{name}</dt>
      <dd className="min-w-0 break-words">{children}</dd>
    </div>
  )
}

function TaskCancel({ task, me, onDone, onRefresh }: { task: Task; me: Actor; onDone: () => void; onRefresh: () => void }) {
  const action = useAction<CancelTask, Task>(`cancel-task:${task.id}`, (body) => cancelTask(task.id, body), onDone)
  if (!taskCancelPossible(task) && !action.notice) return null
  const allowed = canCancelTask(task, me)
  return (
    <div className="grid gap-2">
      <div className="flex flex-wrap items-center gap-3">
        <Button
          variant="destructive"
          disabled={!allowed}
          aria-disabled={action.sending || action.awaiting || undefined}
          aria-describedby={allowed ? undefined : `cancel-task-hint-${task.id}`}
          onClick={() => action.submit({ action: 'cancel', expected_version: task.version })}
        >
          {action.sending ? 'Отменяем…' : 'Отменить задачу'}
        </Button>
        {!allowed && taskCancelPossible(task) && (
          <span id={`cancel-task-hint-${task.id}`} className="text-sm text-muted-foreground">
            Отменить задачу может только автор, {task.author.display_name}.
          </span>
        )}
      </div>
      <ActionAlert
        notice={action.notice}
        sending={action.sending}
        onRetry={action.retry}
        onRefresh={onRefresh}
        onDismiss={action.dismiss}
      />
    </div>
  )
}

function RunCancel({ run, me, onDone, onRefresh }: { run: Run; me: Actor; onDone: () => void; onRefresh: () => void }) {
  const action = useAction<CancelRun, Run>(`cancel-run:${run.id}`, (body) => cancelRun(run.id, body), onDone)
  if ((!runActive(run) || run.cancel) && !action.notice) return null
  const allowed = canCancelRun(run, me)
  const hint = `cancel-run-hint-${run.id}`
  const forbidden = action.notice?.kind === 'error' && action.notice.error.code === 'forbidden_not_initiator'
  return (
    <div className="grid gap-2">
      {runActive(run) && !run.cancel && (
        <div className="flex flex-wrap items-center gap-3">
          <Button
            variant="destructive"
            disabled={!allowed}
            aria-disabled={action.sending || action.awaiting || undefined}
            aria-describedby={allowed ? undefined : hint}
            onClick={() => action.submit({ expected_version: run.version })}
          >
            {action.sending ? 'Отменяем…' : `Отменить запуск ${run.id}`}
          </Button>
          {!allowed && (
            <span id={hint} className="text-sm text-muted-foreground">
              Отменить запуск может только инициатор, {run.initiator.display_name}.
            </span>
          )}
        </div>
      )}
      <ActionAlert
        notice={action.notice}
        sending={action.sending}
        onRetry={action.retry}
        onRefresh={onRefresh}
        onDismiss={action.dismiss}
        extra={forbidden ? ` Инициатор: ${run.initiator.display_name}.` : undefined}
      />
    </div>
  )
}

function RunRepeat({ run, overview, onDone, onRefresh }: { run: Run; overview: Overview; onDone: (run: Run) => void; onRefresh: () => void }) {
  const [environment, setEnvironment] = useState<EnvironmentName | ''>('')
  const [invalid, setInvalid] = useState<string | null>(null)
  const action = useAction<RepeatRun, Run>(`repeat-run:${run.id}`, (body) => repeatRun(run.id, body), onDone)
  if (!canRepeat(run)) return null
  const locked = action.sending || action.awaiting

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (locked) return
    const target = readyTarget(overview.environments, environment)
    if (!target) {
      setInvalid('Выберите готовую среду.')
      return
    }
    setInvalid(null)
    action.submit({ expected_version: run.version, environment: target.environment, version_no: target.version_no })
  }

  return (
    <form className="grid gap-2" onSubmit={submit} noValidate aria-label={`Повтор запуска ${run.id}`}>
      <EnvironmentSelect
        environments={overview.environments}
        value={environment}
        onChange={setEnvironment}
        label={`Среда для повтора ${run.id}`}
        disabled={locked}
      />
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
      <Button type="submit" variant="outline" aria-disabled={locked || undefined} className="justify-self-start">
        {action.sending ? 'Создаём запуск…' : 'Повторить на выбранной среде'}
      </Button>
    </form>
  )
}

interface RunItemProps {
  run: Run
  repeats: Run[]
  me: Actor
  overview: Overview
  tick: number
  onChanged: (message: string) => void
  onReport: (report: Report) => void
}

function RunItem({ run, repeats, me, overview, tick, onChanged, onReport }: RunItemProps) {
  const waiting = waitingReason(run, overview)
  const cancelling = run.cancel !== null && run.status !== 'cancelled'
  const heading = useRef<HTMLHeadingElement>(null)
  return (
    <li className="grid gap-3 rounded-lg border p-3">
      <h3 ref={heading} tabIndex={-1} className="font-semibold">
        Запуск {run.id}: {RUN_STATUS[run.status]}
        {run.conclusion && `, ${CONCLUSION[run.conclusion]}`}
      </h3>
      <dl className="grid gap-1 text-sm">
        <Field name="Инициатор">{run.initiator.display_name}</Field>
        <Field name="Среда">
          {run.target.environment}, версия {run.target.version_no}, ожидаемый SHA{' '}
          <span className="font-mono">{shortSha(run.target.commit_sha)}</span>
        </Field>
        {run.source_run_id && <Field name="Повтор запуска">{run.source_run_id}</Field>}
        {repeats.length > 0 && <Field name="Повторы этого запуска">{repeats.map((item) => item.id).join(', ')}</Field>}
        <Field name="Создан">{formatTime(run.created_at)}</Field>
        {run.started_at && <Field name="Начат">{formatTime(run.started_at)}</Field>}
        {run.finished_at && <Field name="Завершён">{formatTime(run.finished_at)}</Field>}
        {waiting && <Field name="Ожидание">{waiting}</Field>}
        {run.cancel && (
          <Field name="Отмена">
            {cancelling ? 'Отмена в процессе: ' : ''}
            {reasonText(run.cancel.reason)}
            {run.cancel.actor ? `, ${run.cancel.actor.display_name}` : ', система'}, {formatTime(run.cancel.at)}
          </Field>
        )}
        {run.reasons.length > 0 && <Field name="Основания">{run.reasons.map(reasonText).join('; ')}</Field>}
      </dl>
      <RunCancel
        run={run}
        me={me}
        onDone={() => {
          heading.current?.focus()
          onChanged(`Отмена запуска ${run.id} принята.`)
        }}
        onRefresh={() => onChanged('')}
      />
      <RunRepeat
        run={run}
        overview={overview}
        onDone={(created) => onChanged(`Создан запуск ${created.id}.`)}
        onRefresh={() => onChanged('')}
      />
      <RunReport run={run} tick={tick} onLoaded={onReport} />
    </li>
  )
}

function EventLog({ events }: { events: QaEvent[] }) {
  return (
    <Section id="events-title" title="События">
      {events.length === 0 ? (
        <Muted>Событий пока нет.</Muted>
      ) : (
        <ol role="log" aria-label="События задачи" className="grid gap-1 text-sm">
          {events.map((event) => (
            <li key={event.event_id}>
              <span className="text-muted-foreground">{formatTime(event.at)}</span> {EVENT_TYPE[event.type] ?? event.type}{' '}
              {event.object_id}
              {event.status && `: ${event.status}`}. {reasonText(event.detail)}
              {event.actor && ` (${event.actor.display_name})`}
            </li>
          ))}
        </ol>
      )}
    </Section>
  )
}

function useReportTicks(taskId: string, runIds: () => string[]) {
  const [ticks, setTicks] = useState<Record<string, number>>({})
  const owners = useRef(new Map<string, string>())
  const dirty = useRef(new Set<string>())
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)

  useEffect(() => () => clearTimeout(timer.current), [])

  const mark = (ids: string[]) => {
    for (const id of ids) dirty.current.add(id)
    clearTimeout(timer.current)
    timer.current = setTimeout(() => {
      const ids = [...dirty.current]
      dirty.current.clear()
      setTicks((current) => {
        const next = { ...current }
        for (const id of ids) next[id] = (next[id] ?? 0) + 1
        return next
      })
    }, COALESCE_MS)
  }

  return {
    ticks,
    onEvent: (event: QaEvent) => {
      if (event.task_id !== taskId || !REPORT_EVENTS.has(event.type)) return
      if (RUN_EVENTS.has(event.type)) return mark([event.object_id])
      const owner = owners.current.get(event.object_id)
      mark(owner ? [owner] : runIds())
    },
    onResync: () => mark(runIds()),
    onReport: (report: Report) => {
      for (const item of report.attempts) owners.current.set(item.id, report.run_id)
      for (const item of report.files) owners.current.set(item.id, report.run_id)
    },
  }
}

export function TaskCard({ taskId, me, memory }: { taskId: string; me: Actor; memory: StreamMemory }) {
  const [announce, setAnnounce] = useState('')
  const known = useRef<Run[]>([])
  const reports = useReportTicks(taskId, () => known.current.map((run) => run.id))
  const live = useLive(
    async (): Promise<CardData> => {
      const [task, runs, overview] = await Promise.all([getTask(taskId), listRuns(taskId), getOverview()])
      return { task, runs, overview }
    },
    {
      path: `/api/tasks/${encodeURIComponent(taskId)}/events`,
      memory,
      keep: true,
      onEvent: reports.onEvent,
      onResync: reports.onResync,
    },
  )
  const { data } = live
  useEffect(() => {
    known.current = data?.runs ?? []
  }, [data])
  const changed = (message: string) => {
    setAnnounce(message)
    live.refresh()
  }

  if (data === null) {
    return (
      <div className="grid gap-4">
        <StreamStatus state={live.stream} />
        <LoadProblem error={live.error} hasData={false} onRetry={live.refresh} />
        {!live.error && (
          <p role="status" className="text-sm">
            Загрузка задачи…
          </p>
        )}
      </div>
    )
  }

  const { task, runs, overview } = data
  const cancelling = task.cancel !== null && task.status !== 'cancelled'

  return (
    <div className="grid gap-4">
      <StreamStatus state={live.stream} />
      <p role="status" className="text-sm">
        {announce}
      </p>
      <LoadProblem error={live.error} hasData onRetry={live.refresh} />
      <Section id="task-title" title={`${TASK_STATUS[task.status]}${task.step ? `, шаг: ${TASK_STEP[task.step]}` : ''}`}>
        <dl className="grid gap-1 text-sm">
          <Field name="Автор">{task.author.display_name}</Field>
          <Field name="Содержание">{task.kind === 'saved' ? `Сохранённый сценарий ${task.scenario_id}` : task.text}</Field>
          <Field name="Среда">
            {task.target.environment}, версия {task.target.version_no}, SHA{' '}
            <span className="font-mono">{shortSha(task.target.commit_sha)}</span>
          </Field>
          <Field name="Создана">{formatTime(task.created_at)}</Field>
          <Field name="Изменена">{formatTime(task.updated_at)}</Field>
          {task.question && <Field name="Вопрос">{task.question}</Field>}
          {task.reason && <Field name="Причина">{reasonText(task.reason)}</Field>}
          {task.cancel && (
            <Field name="Отмена">
              {cancelling ? 'Отмена в процессе: ' : ''}
              {reasonText(task.cancel.reason)}
              {task.cancel.actor ? `, ${task.cancel.actor.display_name}` : ', система'}, {formatTime(task.cancel.at)}
            </Field>
          )}
        </dl>
        <div className="mt-3">
          <TaskCancel
            task={task}
            me={me}
            onDone={() => {
              document.getElementById('task-title')?.focus()
              changed('Отмена задачи принята.')
            }}
            onRefresh={() => changed('')}
          />
        </div>
      </Section>
      <Section id="task-runs-title" title="Запуски">
        {runs.length === 0 ? (
          <Muted>Запусков пока нет.</Muted>
        ) : (
          <ul className="grid gap-3">
            {runs.map((run) => (
              <RunItem
                key={run.id}
                run={run}
                repeats={runs.filter((item) => item.source_run_id === run.id)}
                me={me}
                overview={overview}
                tick={reports.ticks[run.id] ?? 0}
                onChanged={changed}
                onReport={reports.onReport}
              />
            ))}
          </ul>
        )}
      </Section>
      <EventLog events={live.events} />
    </div>
  )
}
