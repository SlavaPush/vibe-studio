import type {
  DecisionRecord,
  MergeQueueState,
  ReleaseCandidate,
  ReleaseQueueState,
  Slots,
  Task,
  VerifyResult,
} from '@/api/types'
import type { StreamState } from '@/lib/events'

export interface FactoryState {
  tasks: Task[]
  releases: ReleaseCandidate[]
  queue: ReleaseQueueState | null
  queueSeq: number
  mergeQueue: MergeQueueState | null
  mergeQueueSeq: number
  slots: Slots | null
  slotsSeq: number
  updatedAt: string | null
  stream: StreamState
}

export type FactoryAction =
  | { type: 'reset' }
  | { type: 'tasks'; tasks: Task[] }
  | { type: 'releases'; releases: ReleaseCandidate[] }
  | { type: 'queue'; seq: number; queue: ReleaseQueueState }
  | { type: 'merge_queue'; seq: number; mergeQueue: MergeQueueState }
  | { type: 'slots'; seq: number; slots: Slots }
  | { type: 'updated'; at: string }
  | { type: 'stream'; stream: StreamState }

export const initialFactoryState: FactoryState = {
  tasks: [],
  releases: [],
  queue: null,
  queueSeq: 0,
  mergeQueue: null,
  mergeQueueSeq: 0,
  slots: null,
  slotsSeq: 0,
  updatedAt: null,
  stream: 'connecting',
}

interface Versioned {
  id: string
  version: number
  created_at: string
  decisions: DecisionRecord[]
}

export function mergeByVersion<T extends Versioned>(current: readonly T[], incoming: readonly T[]): T[] {
  const byId = new Map(current.map((item) => [item.id, item]))
  for (const item of incoming) {
    const known = byId.get(item.id)
    if (!known || item.version > known.version ||
      (item.version === known.version && item.decisions.length >= known.decisions.length)) {
      byId.set(item.id, item)
    }
  }
  return [...byId.values()].sort(
    (a, b) => Date.parse(b.created_at) - Date.parse(a.created_at) || b.id.localeCompare(a.id),
  )
}

export function factoryReducer(state: FactoryState, action: FactoryAction): FactoryState {
  switch (action.type) {
    case 'reset':
      return initialFactoryState
    case 'tasks':
      return { ...state, tasks: mergeByVersion(state.tasks, action.tasks) }
    case 'releases':
      return { ...state, releases: mergeByVersion(state.releases, action.releases) }
    case 'queue':
      return action.seq > state.queueSeq
        ? { ...state, queue: action.queue, queueSeq: action.seq }
        : state
    case 'merge_queue':
      return action.seq > state.mergeQueueSeq
        ? { ...state, mergeQueue: action.mergeQueue, mergeQueueSeq: action.seq }
        : state
    case 'slots':
      return action.seq > state.slotsSeq
        ? { ...state, slots: action.slots, slotsSeq: action.seq }
        : state
    case 'updated':
      return { ...state, updatedAt: action.at }
    case 'stream':
      return { ...state, stream: action.stream }
  }
}

export function taskUrl(id: string): string {
  return '#/tasks/' + encodeURIComponent(id)
}

export function focusSection(id: string, visible = true) {
  const section = document.getElementById(id)
  section?.focus({ preventScroll: true, focusVisible: visible })
  section?.scrollIntoView?.({ block: 'start' })
}

export function focusWhenUnavailable(id?: string) {
  return (control: HTMLElement | null) => {
    if (!control || !id) return
    return () => {
      if (control !== document.activeElement) return
      queueMicrotask(() => {
        if (control.isConnected && !control.matches(':disabled')) return
        if (document.activeElement === document.body || document.activeElement === control) focusSection(id)
      })
    }
  }
}

export function mergeEntry(queue: MergeQueueState | null | undefined, taskId: string) {
  return queue?.entries.find((entry) => entry.task_id === taskId)
}

function includesVersion(releases: readonly ReleaseCandidate[], head: string, sha: string): boolean {
  const seen = new Set<string>()
  let current: string | undefined = head
  while (current && !seen.has(current)) {
    if (current === sha) return true
    seen.add(current)
    current = releases.find((release) =>
      release.kind === 'release' && release.commit_sha === current &&
      (release.status === 'released' || release.status === 'rolled_back'))?.expected_previous_sha
  }
  return false
}

export function taskOnProd(task: Task, releases: readonly ReleaseCandidate[], prodSha: string | null): boolean | null {
  if (!prodSha || !task.merge_sha) return null
  if (task.merge_sha === prodSha) return true
  const own = releases.find((release) =>
    release.kind === 'release' && release.commit_sha === task.merge_sha &&
    (release.status === 'released' || release.status === 'superseded'))
  const published = own?.superseded_by ? releases.find((release) => release.id === own.superseded_by) : own
  if (!published) return null
  if (includesVersion(releases, prodSha, published.commit_sha)) return true
  return includesVersion(releases, published.commit_sha, prodSha) ? false : null
}

export const STAGE_POLL_MS = 10000

const STAGE_OPEN:readonly (string | null | undefined)[] = ['requesting', 'waiting', 'held']

export function stageOpen(release: ReleaseCandidate): boolean {
  return STAGE_OPEN.includes(release.stage_state)
}

export function stageReleasing(release: ReleaseCandidate): boolean {
  return stageOpen(release) && !!release.stage_wait?.includes('шаг «освобождение доступа»')
}

export function stageHolder(releases: readonly ReleaseCandidate[]): ReleaseCandidate | undefined {
  return releases.find((release) => release.stage_state === 'held' && !stageReleasing(release))
}

export function verifiedSha(verify: VerifyResult | null | undefined, sha: string): string | null {
  return verify?.ok && verify.expected_sha === sha && !!verify.version && sha.startsWith(verify.version) ? sha : null
}

export function confirmedSha(release: ReleaseCandidate): string | null {
  return verifiedSha(release.verify, release.commit_sha)
}

export function qaBuildUrl(sha: string): string | null {
  return /^[0-9a-f]{40}$/.test(sha) ? `/qa/#/?sha=${sha}` : null
}
