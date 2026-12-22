import { useRef, useState, type ReactNode } from 'react'
import {
  SLOT_STATUSES,
  TASK_STATUSES,
  type MergeQueueState,
  type Participant,
  type ReleaseCandidate,
  type ReleaseQueueState,
  type Slots,
  type Task,
} from '@/api/types'
import { Icon } from '@/components/factory/Icon'
import { ReleaseSummary } from '@/components/factory/ReleaseQueue'
import {
  AGENT_ROLE_LABELS,
  STATUS_LABELS,
  failureLabel,
  formatDateTime,
  needsOwner,
  needsSpec,
  shortTime,
  stageLabel,
} from '@/lib/labels'
import { taskUrl } from '@/lib/factory-state'
import { canAct, hasRelease, reviewAccess } from '@/lib/permissions'
import { activeRole, formatElapsed, isLive, type TaskPulse } from '@/lib/pipeline'
import { useNow } from '@/lib/use-now'

interface TaskStackProps {
  tasks: Task[]
  slots: Slots | null
  pulses: Record<string, TaskPulse>
  participant: Participant
  releases: ReleaseCandidate[]
  queue: ReleaseQueueState | null
  mergeQueue?: MergeQueueState | null
  updatedAt: string
  readOnly: boolean
  prod?: ReactNode
}

function PulseMark({ pulse, now }: { pulse: TaskPulse | undefined; now: number }) {
  const elapsed = pulse ? formatElapsed(now - Date.parse(pulse.since), false) : null
  const active = pulse ? activeRole(pulse.roles) : null
  return (
    <span className="pulse">
      <span aria-hidden="true" className="size-2 shrink-0 animate-pulse rounded-full bg-primary motion-reduce:animate-none" />
      {active ? `${AGENT_ROLE_LABELS[active.role]} · ${elapsed}` : elapsed}
    </span>
  )
}

function Stage({ task }: { task: Task }) {
  const warn = needsOwner(task) || needsSpec(task) || task.status === 'needs_attention'
  const bad = task.status === 'failed' || task.status === 'rejected'
  const done = task.status === 'released'
  const pending = task.status === 'queued' || task.status === 'awaiting_release'
  const cancelled = task.status === 'cancelled'
  const tone = warn ? 'warn' : bad ? 'bad' : done ? 'good' : pending || cancelled ? 'neutral' : 'info'
  const icon = bad ? 'bad' : done ? 'good' : cancelled ? 'stop' : warn || pending ? 'pending' : 'run'
  return <span className={`signal ${tone}`}><Icon name={icon} />{stageLabel(task)}</span>
}

function Waiting({ task, participant, readOnly, releases }: Pick<TaskStackProps, 'participant' | 'readOnly' | 'releases'> & { task: Task }) {
  const spec = needsSpec(task)
  const canApprove = !readOnly && canAct(participant, task, 'approve_spec').allowed
  const canCancel = !readOnly && canAct(participant, task, 'cancel').allowed
  return (
    <div className="waiting">
      <div>
        <h3><a href={taskUrl(task.id)}>{task.title}</a></h3>
        {needsOwner(task) ? (
          <>
            <p>PR{task.pr_number && ` №${task.pr_number}`} ждёт одобрения <strong>владельца на GitHub</strong>.</p>
            <p>{reviewAccess(participant, task, readOnly)}</p>
          </>
        ) : spec ? (
          <>
            <p>Заказчик в Factory — <strong>{task.owner_name}</strong>.</p>
            <p>{canApprove
              ? canCancel ? 'Вы можете утвердить требования или отменить задачу.' : 'Вы можете утвердить требования.'
              : 'Требования утверждает заказчик. Вам доступен только просмотр.'}</p>
          </>
        ) : (
          <>
            <p>{task.halt_reason || 'Задача остановлена. Причина не указана.'}</p>
            <p>
              {hasRelease(task, releases)
                ? 'Выпуск возобновляет администратор в Factory.'
                : <>Решение в Factory принимает <strong>заказчик {task.owner_name}</strong>
                  {task.integration_started && ' или администратор при повторе интеграции'}.</>}
            </p>
          </>
        )}
      </div>
      <a className="textlink" href={taskUrl(task.id) + (spec ? '/spec' : '')}>
        {spec ? 'К требованиям' : 'Открыть задачу'}<Icon name="arrow" />
      </a>
    </div>
  )
}

export function TaskStack({ tasks, slots, pulses, participant, releases, queue, mergeQueue, updatedAt, readOnly, prod }: TaskStackProps) {
  const now = useNow(tasks.some((task) => isLive(task.status) && pulses[task.id]))
  const [stage, setStage] = useState('')
  const [owner, setOwner] = useState('')
  const stageFilter = useRef<HTMLSelectElement>(null)
  const owners = new Map(tasks.map((task) => [task.owner_id, task.owner_name]))
  const waiting = tasks.filter((task) => needsOwner(task) || needsSpec(task) || task.status === 'needs_attention')
    .sort((a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at))
  const entries = tasks.filter((task) => (!stage || task.status === stage) && (!owner || task.owner_id === owner))
  const busy = tasks.filter((task) => SLOT_STATUSES.includes(task.status))

  function resetFilters() {
    setStage('')
    setOwner('')
    stageFilter.current?.focus()
  }

  return (
    <div className="board factory">
      <section aria-labelledby="attention-heading" className={`panel attention focus${waiting.length ? '' : ' quiet'}`}>
        <h2 id="attention-heading" className="flag">
          <Icon name="pending" />Ждут решения <span className="tally">{waiting.length}</span>
        </h2>
        {waiting.length === 0 && <p className="mt-3">Сейчас нет задач, которые ждут решения.</p>}
        {waiting.map((task) => (
          <Waiting key={task.id} task={task} participant={participant} releases={releases} readOnly={readOnly} />
        ))}
      </section>
      <ReleaseSummary releases={releases} tasks={tasks} queue={queue} mergeQueue={mergeQueue} updatedAt={updatedAt} />
      {prod}
      <section aria-labelledby="tasks-heading" className="panel listing">
        <div className="sectionhead">
          <h2 id="tasks-heading">Все задачи</h2>
          <span className="summary" role="status">Показано {entries.length} из {tasks.length}</span>
        </div>
        <div className="filters" role="group" aria-label="Фильтры">
          <label className="select">
            <Icon name="filter" />
            <select ref={stageFilter} aria-label="Этап задачи" value={stage} onChange={(event) => setStage(event.target.value)}>
              <option value="">Все этапы</option>
              {TASK_STATUSES.map((status) => (
                <option key={status} value={status}>
                  {status === 'awaiting_spec_approval' ? 'Требования'
                    : status === 'awaiting_integration' ? 'Слияние и проверки PR'
                    : status === 'deploying' ? 'Публикация' : STATUS_LABELS[status]}
                </option>
              ))}
            </select>
            <Icon name="down" />
          </label>
          <label className="select">
            <Icon name="user" />
            <select aria-label="Заказчик" value={owner} onChange={(event) => setOwner(event.target.value)}>
              <option value="">Все заказчики</option>
              {[...owners].map(([id, name]) => <option key={id} value={id}>{name}</option>)}
            </select>
            <Icon name="down" />
          </label>
          {(owner || stage) && (
            <button type="button" className="textlink" onClick={resetFilters}>
              Сбросить фильтры
            </button>
          )}
        </div>
        {entries.length === 0 ? (
          <p role="status" className="empty muted">{tasks.length ? 'Совпадений нет.' : 'Задач пока нет.'}</p>
        ) : (
          <table className="work">
            <caption className="sr-only">Задачи по времени создания, сначала новые</caption>
            <thead>
              <tr><th>Задача</th><th>Заказчик</th><th>Этап</th><th>Изменена, UTC</th></tr>
            </thead>
            <tbody>
              {entries.map((task) => (
                <tr key={task.id}>
                  <th scope="row">
                    <a id={`task-link-${task.id}`} href={taskUrl(task.id)} className="rowlink" title={task.title}>{task.title}</a>
                    {task.status === 'rejected' && <p className="summary">{task.rejection_reason}</p>}
                    {(task.status === 'failed' || task.status === 'needs_attention') && (
                      <p className="summary">{task.halt_reason || failureLabel(task)}</p>
                    )}
                    {isLive(task.status) && (pulses[task.id] || task.status === 'developing' || task.status === 'reviewing') && (
                      <PulseMark pulse={pulses[task.id]} now={now} />
                    )}
                  </th>
                  <td data-label="Заказчик">{task.owner_name}</td>
                  <td data-label="Этап"><Stage task={task} /></td>
                  <td data-label="Изменена, UTC">
                    <time dateTime={task.updated_at} title={formatDateTime(task.updated_at)}>
                      {shortTime(task.updated_at, updatedAt)}
                    </time>
                    <Icon name="next" />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
      <aside className="panel side" aria-labelledby="slots-heading">
        <div className="sectionhead"><h2 id="slots-heading">Работа команды</h2></div>
        {slots ? (
          <>
            <div className="capacity">Занято мест <strong>{slots.used} из {slots.total}</strong></div>
            <div className="slots" aria-hidden="true">
              {Array.from({ length: slots.total }, (_, index) => (
                <i key={index} className={index < slots.used ? 'occupied' : undefined} />
              ))}
            </div>
          </>
        ) : <p className="muted">Загружаем данные о занятости…</p>}
        <p className="muted">
          Место занято, пока задача готовится к утверждению, ждёт решения заказчика, находится в разработке или проходит проверку.
        </p>
        {busy.map((task) => (
          <a key={task.id} href={taskUrl(task.id)} className="textlink">{task.title}<Icon name="arrow" /></a>
        ))}
      </aside>
    </div>
  )
}
