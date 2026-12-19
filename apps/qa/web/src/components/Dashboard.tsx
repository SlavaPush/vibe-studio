import { useId, useRef, useState, type FormEvent } from 'react'
import { createTask, getOverview, listRuns, listTasks } from '@/api/client'
import type { CreateSavedTask, CreateTextTask, EnvironmentName, Overview, Remaining, Run, Task, TaskExample } from '@/api/types'
import { EnvironmentSelect, LoadProblem, StreamStatus } from '@/components/common'
import { describeRequest, readyTarget, waitingReason } from '@/lib/describe'
import { ActionAlert, Button, Muted, Section, fieldClass } from '@/components/ui'
import {
  CONCLUSION,
  ENVIRONMENT_STATUS,
  RUNNER,
  RUN_STATUS,
  TASK_STATUS,
  UNKNOWN,
  formatTime,
  shortSha,
} from '@/lib/labels'
import type { StreamMemory } from '@/lib/stream'
import { useAction } from '@/lib/use-action'
import { useLive } from '@/lib/use-live'

interface DashboardData {
  overview: Overview
  tasks: Task[]
  runs: Run[]
}

async function loadDashboard(): Promise<DashboardData> {
  const [overview, tasks, runs] = await Promise.all([getOverview(), listTasks(), listRuns()])
  return { overview, tasks, runs }
}

const cell = 'border-b px-2 py-2 text-left align-top'

function Environments({ overview }: { overview: Overview }) {
  return (
    <Section id="environments-title" title="Среды">
      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <thead>
            <tr>
              <th scope="col" className={cell}>Среда</th>
              <th scope="col" className={cell}>Состояние</th>
              <th scope="col" className={cell}>Версия в реестре</th>
              <th scope="col" className={cell}>Ожидаемый SHA</th>
              <th scope="col" className={cell}>Фактический SHA</th>
              <th scope="col" className={cell}>Экземпляр</th>
              <th scope="col" className={cell}>Проверено</th>
            </tr>
          </thead>
          <tbody>
            {overview.environments.map((item) => (
              <tr key={item.environment}>
                <th scope="row" className={cell}>{item.environment}</th>
                <td className={cell}>{ENVIRONMENT_STATUS[item.status]}</td>
                <td className={cell}>{item.target ? item.target.version_no : 'не зарегистрирована'}</td>
                <td className={`${cell} font-mono`}>{item.target ? shortSha(item.target.commit_sha) : UNKNOWN}</td>
                <td className={`${cell} font-mono`}>{shortSha(item.commit)}</td>
                <td className={cell}>{item.instance ?? UNKNOWN}</td>
                <td className={cell}>{formatTime(item.checked_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Section>
  )
}

function Runner({ overview }: { overview: Overview }) {
  return (
    <Section id="runner-title" title="Исполнитель и очередь">
      <dl className="grid gap-1 text-sm">
        <div className="flex gap-2">
          <dt className="font-medium">Исполнитель:</dt>
          <dd>{RUNNER[overview.runner]}</dd>
        </div>
        <div className="flex gap-2">
          <dt className="font-medium">Держатель stage:</dt>
          <dd>{overview.stage_holder ? describeRequest(overview.stage_holder) : 'stage свободен'}</dd>
        </div>
      </dl>
      <h3 className="mt-3 text-sm font-medium">Ожидают по порядку поступления</h3>
      {overview.queue.length === 0 ? (
        <Muted>Очередь пуста.</Muted>
      ) : (
        <ol className="list-decimal pl-6 text-sm">
          {overview.queue.map((item) => (
            <li key={`${item.kind}-${item.object_id}`}>{describeRequest(item)}</li>
          ))}
        </ol>
      )}
    </Section>
  )
}

function remaining(value: Remaining) {
  return `у вас ${value.participant_remaining}, всего ${value.total_remaining}`
}

function Limits({ overview }: { overview: Overview }) {
  const { limits } = overview
  return (
    <Section id="limits-title" title="Лимиты на сутки UTC">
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
    </Section>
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
          <div className="grid gap-2">
            <p className="text-sm">Образцы задач. Выберите образец, при необходимости измените текст и среду, затем отправьте.</p>
            <ul className="flex flex-wrap gap-2">
              {overview.examples.map((sample) => (
                <li key={`${sample.environment}-${sample.text}`}>
                  <Button variant="outline" disabled={locked} onClick={() => choose(sample)} className="h-auto text-left">
                    {sample.text} ({sample.environment})
                  </Button>
                </li>
              ))}
            </ul>
          </div>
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
  const [invalid, setInvalid] = useState<string | null>(null)
  const action = useAction<CreateSavedTask, Task>('create-saved', createTask, onCreated)
  const locked = action.sending || action.awaiting

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    const target = readyTarget(overview.environments, environment)
    const saved = overview.saved.find((item) => item.scenario_id === scenario)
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
            label="Среда"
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

function TaskHistory({ tasks }: { tasks: Task[] }) {
  return (
    <Section id="tasks-title" title="История задач">
      {tasks.length === 0 ? (
        <Muted>Задач пока нет. Поставьте задачу по тексту или запустите сохранённый сценарий.</Muted>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr>
                <th scope="col" className={cell}>Задача</th>
                <th scope="col" className={cell}>Содержание</th>
                <th scope="col" className={cell}>Автор</th>
                <th scope="col" className={cell}>Среда</th>
                <th scope="col" className={cell}>Состояние</th>
                <th scope="col" className={cell}>Создана</th>
              </tr>
            </thead>
            <tbody>
              {tasks.map((task) => (
                <tr key={task.id}>
                  <th scope="row" className={cell}>
                    <a className="underline" href={`#/tasks/${encodeURIComponent(task.id)}`}>
                      {task.id}
                    </a>
                  </th>
                  <td className={cell}>{task.kind === 'saved' ? `Сценарий ${task.scenario_id}` : task.text}</td>
                  <td className={cell}>{task.author.display_name}</td>
                  <td className={cell}>{task.target.environment}</td>
                  <td className={cell}>{TASK_STATUS[task.status]}</td>
                  <td className={cell}>{formatTime(task.created_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Section>
  )
}

function RunHistory({ runs, overview }: { runs: Run[]; overview: Overview }) {
  return (
    <Section id="runs-title" title="Последние запуски">
      {runs.length === 0 ? (
        <Muted>Запусков пока нет.</Muted>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr>
                <th scope="col" className={cell}>Запуск</th>
                <th scope="col" className={cell}>Задача</th>
                <th scope="col" className={cell}>Инициатор</th>
                <th scope="col" className={cell}>Среда и SHA</th>
                <th scope="col" className={cell}>Состояние</th>
                <th scope="col" className={cell}>Создан</th>
              </tr>
            </thead>
            <tbody>
              {runs.map((run) => (
                <tr key={run.id}>
                  <th scope="row" className={cell}>{run.id}</th>
                  <td className={cell}>
                    <a className="underline" href={`#/tasks/${encodeURIComponent(run.task_id)}`}>
                      {run.task_id}
                    </a>
                  </td>
                  <td className={cell}>{run.initiator.display_name}</td>
                  <td className={cell}>
                    {run.target.environment}, <span className="font-mono">{shortSha(run.target.commit_sha)}</span>
                  </td>
                  <td className={cell}>
                    {RUN_STATUS[run.status]}
                    {run.conclusion && `: ${CONCLUSION[run.conclusion]}`}
                    {run.cancel && run.status !== 'cancelled' && '. Отмена в процессе'}
                    {waitingReason(run, overview) && <span className="block text-muted-foreground">{waitingReason(run, overview)}</span>}
                  </td>
                  <td className={cell}>{formatTime(run.created_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Section>
  )
}

const lastEventId = async () => (await getOverview()).last_event_id

export function Dashboard({ memory, onOpenTask }: { memory: StreamMemory; onOpenTask: (task: Task) => void }) {
  const live = useLive(loadDashboard, { path: '/api/events', memory, start: lastEventId })
  const { data } = live

  return (
    <div className="grid gap-4">
      <StreamStatus state={live.stream} />
      <LoadProblem error={live.error} hasData={data !== null} onRetry={live.refresh} />
      {data === null ? (
        !live.error && (
          <p role="status" className="text-sm">
            Загрузка обзора…
          </p>
        )
      ) : (
        <>
          <Environments overview={data.overview} />
          <div className="grid gap-4 lg:grid-cols-2">
            <TextForm overview={data.overview} onCreated={onOpenTask} onRefresh={live.refresh} />
            <SavedForm overview={data.overview} onCreated={onOpenTask} onRefresh={live.refresh} />
          </div>
          <div className="grid gap-4 lg:grid-cols-2">
            <Runner overview={data.overview} />
            <Limits overview={data.overview} />
          </div>
          <TaskHistory tasks={data.tasks} />
          <RunHistory runs={data.runs} overview={data.overview} />
        </>
      )}
    </div>
  )
}
