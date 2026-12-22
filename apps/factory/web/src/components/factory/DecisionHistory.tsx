import type { DecisionRecord, ReleaseCandidate, Task } from '@/api/types'
import { Icon } from '@/components/factory/Icon'
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogTitle,
  DialogTrigger,
} from '@/components/ui/dialog'
import { RECORDED_LABELS, formatDateTime } from '@/lib/labels'

export function TaskHistoryDialog({ task, releases }: { task: Task; releases: ReleaseCandidate[] }) {
  return (
    <Dialog>
      <DialogTrigger className="textlink">История решений<Icon name="next" /></DialogTrigger>
      <DialogContent className="max-h-[85svh] grid-rows-[auto_auto_minmax(0,1fr)_auto] sm:max-w-2xl max-sm:max-w-full max-sm:rounded-none">
        <DialogTitle>История решений</DialogTitle>
        <DialogDescription>
          Задача «{task.title}». Постановка задачи и решения участников по времени, сначала ранние.
        </DialogDescription>
        <TaskHistory task={task} releases={releases} />
        <DialogClose className="btn">Закрыть</DialogClose>
      </DialogContent>
    </Dialog>
  )
}

export function AuthorTime({ name, at }: { name: string; at: string }) {
  return (
    <span>
      <bdi>{name}</bdi> · <time className="text-muted-foreground" dateTime={at}>{formatDateTime(at)}</time>
    </span>
  )
}

export function RecordedDecision({ record }: { record: DecisionRecord }) {
  return (
    <span>
      <strong>{RECORDED_LABELS[record.decision]}</strong> ·{' '}
      <AuthorTime name={record.participant_name} at={record.recorded_at} />
    </span>
  )
}

function originDecision(release: ReleaseCandidate, releases: ReleaseCandidate[]) {
  const id = release.origin_decision_id
  if (!id) return
  const action = release.origin === 'manual_rollback' ? 'rollback' : 'resume_releases'
  for (const candidate of releases) {
    const record = candidate.decisions.find((item) => item.decision_id === id && item.decision === action)
    if (record) return record
  }
}

export function ReleaseOrigin({ release, releases }: { release: ReleaseCandidate; releases: ReleaseCandidate[] }) {
  if (!release.origin_decision_id && release.origin === 'auto_revert') return <>Factory автоматически подготовила исправление</>
  const record = originDecision(release, releases)
  return record ? <RecordedDecision record={record} /> : <>Нет данных о решении для этого выпуска.</>
}

export function TaskHistory({ task, releases }: { task: Task; releases: ReleaseCandidate[] }) {
  const entries = [
    ...task.decisions.map((record) => ({ record, release: null })),
    ...releases.flatMap((release) => release.decisions.map((record) => ({ record, release }))),
  ].sort((a, b) => Date.parse(a.record.recorded_at) - Date.parse(b.record.recorded_at))
  const linked = releases
    .filter((item) => item.origin === 'manual_rollback' || item.origin === 'resume' || item.origin_decision_id)
    .map((item) => ({ item, origin: originDecision(item, releases) }))
  return (
    <section
      aria-label="История решений"
      tabIndex={0}
      className="grid min-h-0 content-start gap-3 overflow-y-auto rounded-md text-sm outline-none focus-visible:ring-[3px] focus-visible:ring-ring/50"
    >
      <div>Задача поставлена · заказчик <AuthorTime name={task.owner_name} at={task.created_at} /></div>
      {entries.length ? (
        <ol className="grid gap-2">
          {entries.map(({ record, release }) => (
            <li key={record.decision_id}>
              <RecordedDecision record={record} />
              {release && <> · Выпуск <code>{release.id}</code></>}
              {linked.map(({ item, origin }) => origin?.decision_id === record.decision_id && (
                <span key={item.id}> → Кандидат <code>{item.id}</code></span>
              ))}
            </li>
          ))}
        </ol>
      ) : <p className="muted">Нет записей о решениях участников.</p>}
      {linked.map(({ item, origin }) => !origin && (
        <p className="muted" key={item.id}>Нет данных о решении для выпуска <code>{item.id}</code>.</p>
      ))}
      {releases.map((release) => release.rollback && (
        <p key={release.id}>Автоматический откат · <AuthorTime name="Factory" at={release.rollback.started_at} /> · Выпуск <code>{release.id}</code></p>
      ))}
    </section>
  )
}
