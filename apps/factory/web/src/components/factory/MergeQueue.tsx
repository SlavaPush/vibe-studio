import type { MergeQueueEntry, MergeQueueState, Task } from '@/api/types'
import { Icon } from '@/components/factory/Icon'
import { mergeEntry, taskUrl } from '@/lib/factory-state'
import { formatDateTime, mergeLine, shortTime } from '@/lib/labels'

const IN_SLOT: readonly MergeQueueEntry['state'][] = ['active', 'merging', 'verifying']

interface MergeQueueSummaryProps {
  queue: MergeQueueState | null
  tasks: Task[]
  updatedAt: string
}

export function MergeQueueSummary({ queue, tasks, updatedAt }: MergeQueueSummaryProps) {
  return (
    <section aria-labelledby="merge-queue-heading" className="mt-6 border-t pt-4">
      <div className="sectionhead">
        <h3 id="merge-queue-heading">Очередь слияний</h3>
      </div>
      {!queue ? <p className="muted">Загружаем очередь слияний…</p> : (
        <>
          {queue.release_blocked_by && (
            <p className="hint">
              Слияния ждут проверки revert-PR после отката {queue.release_blocked_by}.
            </p>
          )}
          {queue.slot_task_id && !mergeEntry(queue, queue.slot_task_id) && (
            <p className="hint">Обновляем сведения о задаче на месте слияния.</p>
          )}
          {queue.entries.length === 0 && <p className="muted mt-3">Очередь слияний пуста.</p>}
          <ol className="queue">
            {queue.entries.map((entry) => {
              const task = tasks.find((item) => item.id === entry.task_id)
              const running = IN_SLOT.includes(entry.state)
              return (
                <li key={entry.task_id}>
                  <span className={running ? 'track active' : 'track'}>
                    <Icon name={running ? 'run' : 'pending'} />
                  </span>
                  <div>
                    <p className={running ? 'line-meta running' : 'line-meta'}>{mergeLine(entry)}</p>
                    {task
                      ? <a className="rowlink" href={taskUrl(task.id)}>{task.title}</a>
                      : <span>Задача {entry.task_id}</span>}
                    <span className="summary">
                      {entry.head_sha && <code title={entry.head_sha}>{entry.head_sha.slice(0, 7)}</code>}
                      {entry.merge_sha && <> · слит в <code title={entry.merge_sha}>{entry.merge_sha.slice(0, 7)}</code></>}
                      {entry.ready_at && (
                        <>
                          {entry.head_sha || entry.merge_sha ? ' · ' : ''}готова с{' '}
                          <time dateTime={entry.ready_at} title={formatDateTime(entry.ready_at)}>
                            {shortTime(entry.ready_at, updatedAt)} UTC
                          </time>
                        </>
                      )}
                    </span>
                    {entry.wait_reason && <p>{entry.wait_reason}</p>}
                  </div>
                  {task && <Icon name="next" />}
                </li>
              )
            })}
          </ol>
        </>
      )}
    </section>
  )
}
