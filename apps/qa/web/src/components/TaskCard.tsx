import { useEffect, useId, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { cancelRun, decideTask, getOverview, getTask, listPlans, listRuns, listTests, repeatRun } from '@/api/client'
import type {
  Actor,
  CancelRun,
  CancelTask,
  Check,
  EnvironmentName,
  Overview,
  Plan,
  QaEvent,
  RepeatRun,
  Report,
  Run,
  Task,
  TaskDecision,
  TestRecord,
} from '@/api/types'
import { EnvironmentSelect, LoadProblem, StreamStatus } from '@/components/common'
import { RunReport } from '@/components/RunReport'
import { TestSection } from '@/components/TestView'
import { reasonText, readyTarget, waitingReason } from '@/lib/describe'
import { ActionAlert, Button, Muted, Section, fieldClass } from '@/components/ui'
import {
  CONCLUSION,
  CRITERION_SOURCE,
  EVENT_TYPE,
  HISTORY_ACTION,
  PLAN_STATUS,
  RUN_STATUS,
  TASK_STATUS,
  TASK_STEP,
  formatTime,
  shortSha,
} from '@/lib/labels'
import { canCancelRun, canCancelTask, canRepeat, isAuthor, runActive, taskCancelPossible } from '@/lib/permissions'
import type { StreamMemory } from '@/lib/stream'
import { useAction } from '@/lib/use-action'
import { COALESCE_MS, useLive } from '@/lib/use-live'

interface CardData {
  task: Task
  runs: Run[]
  overview: Overview
  plans: Plan[]
  tests: TestRecord[]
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

interface DecisionProps {
  task: Task
  me: Actor
  onDone: (message: string) => void
  onRefresh: () => void
}

function AuthorHint({ task, id }: { task: Task; id: string }) {
  return (
    <p id={id} className="text-sm text-muted-foreground">
      Отвечать, менять, подтверждать план и повторять шаг может только автор, {task.author.display_name}.
    </p>
  )
}

function TextDecision({ task, me, onDone, onRefresh, action, label, button, sending, done, plan }: DecisionProps & {
  action: 'answer' | 'revise'
  label: string
  button: string
  sending: string
  done: string
  plan?: Plan
}) {
  const fieldId = useId()
  const [text, setText] = useState('')
  const [invalid, setInvalid] = useState<string | null>(null)
  const decision = useAction<TaskDecision, Task>(`${action}:${task.id}`, (body) => decideTask(task.id, body), () => {
    setText('')
    onDone(done)
  })
  const allowed = isAuthor(task, me)
  const locked = decision.sending || decision.awaiting || !allowed

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (locked) return
    if (!text.trim()) {
      setInvalid('Введите текст.')
      return
    }
    setInvalid(null)
    decision.submit(
      action === 'answer'
        ? { action, expected_version: task.version, text }
        : { action, expected_version: task.version, plan_version: plan!.version, text },
    )
  }

  return (
    <form className="grid gap-2" onSubmit={submit} noValidate>
      <label htmlFor={fieldId} className="text-sm font-medium">
        {label}
      </label>
      <textarea
        id={fieldId}
        rows={3}
        maxLength={4000}
        className={fieldClass}
        value={text}
        disabled={locked}
        aria-describedby={allowed ? undefined : `${fieldId}-hint`}
        onChange={(event) => setText(event.target.value)}
      />
      {!allowed && <AuthorHint task={task} id={`${fieldId}-hint`} />}
      {invalid && (
        <p role="alert" className="text-sm text-destructive">
          {invalid}
        </p>
      )}
      <ActionAlert
        notice={decision.notice}
        sending={decision.sending}
        onRetry={decision.retry}
        onRefresh={onRefresh}
        onDismiss={decision.dismiss}
      />
      <Button type="submit" variant="outline" disabled={!allowed} aria-disabled={locked || undefined} className="justify-self-start">
        {decision.sending ? sending : button}
      </Button>
    </form>
  )
}

function SimpleDecision({ task, me, onDone, onRefresh, body, label, sending, done }: DecisionProps & {
  body: TaskDecision
  label: string
  sending: string
  done: string
}) {
  const hint = useId()
  const decision = useAction<TaskDecision, Task>(`${body.action}:${task.id}`, (value) => decideTask(task.id, value), () => onDone(done))
  const allowed = isAuthor(task, me)
  return (
    <div className="grid gap-2">
      <Button
        disabled={!allowed}
        aria-disabled={decision.sending || decision.awaiting || undefined}
        aria-describedby={allowed ? undefined : hint}
        className="justify-self-start"
        onClick={() => decision.submit(body)}
      >
        {decision.sending ? sending : label}
      </Button>
      {!allowed && <AuthorHint task={task} id={hint} />}
      <ActionAlert
        notice={decision.notice}
        sending={decision.sending}
        onRetry={decision.retry}
        onRefresh={onRefresh}
        onDismiss={decision.dismiss}
      />
    </div>
  )
}

function History({ task }: { task: Task }) {
  if (task.history.length === 0) return null
  return (
    <div className="grid gap-1">
      <h3 className="text-sm font-medium">История ответов и правок</h3>
      <ol className="grid gap-1 text-sm">
        {task.history.map((item, index) => (
          <li key={`${item.at}-${index}`} className="whitespace-pre-wrap">
            {HISTORY_ACTION[item.action]}
            {item.action === 'revise' && item.plan_version !== null && ` к плану версии ${item.plan_version}`}, {item.actor.display_name},{' '}
            {formatTime(item.at)}: {item.text}
            {item.action === 'answer' && item.question && (
              <details className="text-muted-foreground">
                <summary>Вопрос, на который дан ответ</summary>
                {item.question}
              </details>
            )}
          </li>
        ))}
      </ol>
    </div>
  )
}

const cell = 'border-b px-2 py-2 text-left align-top'

function PlanDetails({ plan }: { plan: Plan }) {
  const required = plan.checks.filter((check) => check.selection === 'required')
  const excluded = plan.checks.filter((check) => check.selection === 'excluded')
  const blocking = new Set(plan.blocks_if_missing)
  const rows = (checks: Check[]) =>
    checks.map((check) => (
      <tr key={check.scenario_id}>
        <th scope="row" className={`${cell} font-mono`}>{check.scenario_id}</th>
        <td className={cell}>{check.reason}</td>
        <td className={cell}>{check.has_test ? 'есть' : 'теста нет'}</td>
        {check.selection === 'required' && <td className={cell}>{blocking.has(check.scenario_id) ? 'да' : 'нет'}</td>}
      </tr>
    ))
  return (
    <div className="grid gap-3 text-sm">
      <dl className="grid gap-1">
        <Field name="Состояние">
          {PLAN_STATUS[plan.status]}
          {plan.approved_by && `. Подтвердил ${plan.approved_by.display_name}, ${formatTime(plan.approved_at)}`}
        </Field>
        <Field name="Среда">
          {plan.target.environment}, версия {plan.target.version_no}, SHA <span className="font-mono">{shortSha(plan.target.commit_sha)}</span>
          , база <span className="font-mono">{shortSha(plan.target.base_sha)}</span>
        </Field>
        <Field name="Версии">
          тесты <span className="font-mono">{shortSha(plan.test_sha)}</span>, правила{' '}
          <span className="font-mono">{shortSha(plan.rules_sha)}</span>
        </Field>
        <Field name="Diff">{plan.diff_known ? 'известен полностью' : 'неизвестен, выполняется весь постоянный набор'}</Field>
        <Field name="Составлен">{formatTime(plan.created_at)}</Field>
      </dl>
      <div className="grid gap-2">
        <h4 className="font-medium">Критерии, версия {plan.version}</h4>
        <ol className="grid gap-2">
          {plan.criteria.map((criterion) => (
            <li key={criterion.id} className="rounded-md border p-2">
              <p className="font-medium">
                {criterion.id}: {criterion.requirement}
              </p>
              <dl className="grid gap-1">
                <Field name="Источник">{CRITERION_SOURCE[criterion.source]}</Field>
                <Field name="Предусловие">{criterion.precondition}</Field>
                <Field name="Действие">{criterion.action}</Field>
                <Field name="Ожидается">{criterion.expected}</Field>
                <Field name="Границы">{criterion.scope}</Field>
              </dl>
            </li>
          ))}
        </ol>
      </div>
      {Object.keys(plan.data).length > 0 && (
        <Field name="Тестовые данные">
          {Object.entries(plan.data)
            .map(([name, value]) => `${name}: ${value}`)
            .join('; ')}
        </Field>
      )}
      <div className="overflow-x-auto">
        <table className="w-full">
          <caption className="text-left font-medium">Обязательные сценарии</caption>
          <thead>
            <tr>
              <th scope="col" className={cell}>Сценарий</th>
              <th scope="col" className={cell}>Причина выбора</th>
              <th scope="col" className={cell}>Тест</th>
              <th scope="col" className={cell}>Без результата заключение заблокировано</th>
            </tr>
          </thead>
          <tbody>{rows(required)}</tbody>
        </table>
      </div>
      {excluded.length > 0 && (
        <div className="overflow-x-auto">
          <table className="w-full">
            <caption className="text-left font-medium">Исключённые сценарии</caption>
            <thead>
              <tr>
                <th scope="col" className={cell}>Сценарий</th>
                <th scope="col" className={cell}>Причина исключения</th>
                <th scope="col" className={cell}>Тест</th>
              </tr>
            </thead>
            <tbody>{rows(excluded)}</tbody>
          </table>
        </div>
      )}
      {plan.answer_quality_caveat && (
        <p role="note" className="rounded-md border border-amber-500/50 p-2">
          {plan.answer_quality_caveat}
        </p>
      )}
    </div>
  )
}

function PlanSection({ task, plans, me, onDone, onRefresh }: DecisionProps & { plans: Plan[] }) {
  const current = plans.find((plan) => plan.version === task.plan_version) ?? null
  const earlier = plans.filter((plan) => plan !== current).reverse()
  const deciding = current !== null && current.status === 'proposed' && task.status === 'awaiting_approval' && !task.cancel
  return (
    <>
    <Section id="plan-title" title={current ? `План, версия ${current.version}` : 'План'}>
      {current ? (
        <div className="grid gap-4">
          <PlanDetails plan={current} />
          {deciding && (
            <div className="grid gap-3">
              <SimpleDecision
                task={task}
                me={me}
                onDone={onDone}
                onRefresh={onRefresh}
                body={{ action: 'approve', expected_version: task.version, plan_version: current.version }}
                label={`Подтвердить план версии ${current.version}`}
                sending="Подтверждаем…"
                done={`План версии ${current.version} подтверждён.`}
              />
              <TextDecision
                task={task}
                me={me}
                onDone={onDone}
                onRefresh={onRefresh}
                action="revise"
                plan={current}
                label="Изменить план"
                button="Изменить план"
                sending="Отправляем правку…"
                done="Правка отправлена. Новый план потребует отдельного подтверждения."
              />
            </div>
          )}
        </div>
      ) : (
        <Muted>{task.status === 'planning' ? 'План составляется.' : 'Действующего плана нет.'}</Muted>
      )}
    </Section>
    {earlier.length > 0 && (
      <Section id="plans-history-title" title="Прежние версии плана">
        <details className="text-sm">
          <summary>Показать версии: {earlier.length}</summary>
          <div className="mt-2 grid gap-4">
            {earlier.map((plan) => (
              <section key={plan.version} aria-label={`Прежний план, версия ${plan.version}`} className="rounded-md border p-3">
                <h3 className="mb-2 font-medium">Версия {plan.version}</h3>
                <PlanDetails plan={plan} />
              </section>
            ))}
          </div>
        </details>
      </Section>
    )}
    </>
  )
}

function TaskCancel({ task, me, onDone, onRefresh }: { task: Task; me: Actor; onDone: () => void; onRefresh: () => void }) {
  const action = useAction<CancelTask, Task>(`cancel-task:${task.id}`, (body) => decideTask(task.id, body), onDone)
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
  first: boolean
  repeats: Run[]
  me: Actor
  overview: Overview
  tick: number
  onChanged: (message: string) => void
  onReport: (report: Report) => void
}

function RunItem({ run, first, repeats, me, overview, tick, onChanged, onReport }: RunItemProps) {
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
        {first && <Field name="Связь с задачей">Первый запуск, создан при переходе задачи в «готово»</Field>}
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
      const [plans, tests] = task.kind === 'text' ? await Promise.all([listPlans(taskId), listTests(taskId)]) : [[], []]
      return { task, runs, overview, plans, tests }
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

  const { task, runs, overview, plans, tests } = data
  const cancelling = task.cancel !== null && task.status !== 'cancelled'
  const decisions = { task, me, onDone: changed, onRefresh: () => changed('') }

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
          {task.question && (
            <Field name="Вопрос или ограничение">
              <span className="whitespace-pre-wrap">{task.question}</span>
            </Field>
          )}
          {task.reason && <Field name="Причина">{reasonText(task.reason)}</Field>}
          {task.kind === 'text' && (
            <Field name="Режим модели">
              {task.mode === 'mock' ? 'подменённые ответы модели' : task.mode === 'live' ? 'реальная модель' : 'без модели'}
            </Field>
          )}
          {task.cancel && (
            <Field name="Отмена">
              {cancelling ? 'Отмена в процессе: ' : ''}
              {reasonText(task.cancel.reason)}
              {task.cancel.actor ? `, ${task.cancel.actor.display_name}` : ', система'}, {formatTime(task.cancel.at)}
            </Field>
          )}
        </dl>
        {task.kind === 'text' && (
          <p className="mt-2 text-sm text-muted-foreground">
            QA Studio проверяет только наблюдаемое поведение интерфейса. Качество и содержание ответов чата не оцениваются.
          </p>
        )}
        <div className="mt-3 grid gap-3">
          <History task={task} />
          {task.status === 'needs_input' && !task.cancel && (
            <TextDecision
              {...decisions}
              action="answer"
              label="Ответ на вопрос"
              button="Отправить ответ"
              sending="Отправляем ответ…"
              done="Ответ отправлен. План составляется заново."
            />
          )}
          {task.status === 'failed' && !task.cancel && (
            <SimpleDecision
              {...decisions}
              body={{ action: 'retry', expected_version: task.version }}
              label="Повторить шаг"
              sending="Повторяем…"
              done="Шаг будет выполнен заново."
            />
          )}
        </div>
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
      {task.kind === 'text' && <PlanSection {...decisions} plans={plans} />}
      {task.kind === 'text' && <TestSection tests={tests} plans={plans} currentId={task.test_id} />}
      <Section id="task-runs-title" title="Запуски">
        {runs.length === 0 ? (
          <Muted>Запусков пока нет.</Muted>
        ) : (
          <ul className="grid gap-3">
            {runs.map((run) => (
              <RunItem
                key={run.id}
                run={run}
                first={task.kind === 'text' && run.id === task.first_run_id}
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
