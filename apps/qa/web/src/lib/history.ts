import type { Conclusion, EnvironmentName, Overview, Run, RunStatus, Task } from '@/api/types'
import { shortSha } from '@/lib/labels'

export const periods = { day: 'Сегодня', yesterday: 'Вчера', week: '7 дней', all: 'Вся история' }
export const outcomes = {
  pass: 'Пройдено',
  fail: 'Не пройдено',
  blocked: 'Нет заключения',
  none: 'Нет (отмена)',
  pending: 'Ожидается',
  stale: 'Смена версии',
} satisfies Record<Conclusion | 'none' | 'pending', string>

export interface Filters {
  period: keyof typeof periods
  env: EnvironmentName | ''
  status: RunStatus | ''
  result: keyof typeof outcomes | ''
}

export const defaultFilters: Filters = { period: 'day', env: '', status: '', result: '' }
export const outcome = (run: Run) => run.conclusion ?? (run.status === 'cancelled' ? 'none' : 'pending')
export const taskPath = (id: string) => `#/tasks/${encodeURIComponent(id)}`
export const runPath = (run: Run) => `${taskPath(run.task_id)}/runs/${encodeURIComponent(run.id)}`

export function taskTitle(task: Task, overview: Overview) {
  const title = task.kind === 'saved'
    ? overview.saved.find((item) => item.scenario_id === task.scenario_id)?.title || task.scenario_id
    : task.text?.trim()
  if (!title) return `Проверка в ${task.target.environment} · ${shortSha(task.target.commit_sha)}`
  return title.length > 100 ? `${title.slice(0, 99)}…` : title
}

export function runSelection(runs: Run[], filters: Filters, now: number) {
  const day = 86_400_000
  const today = Math.floor(now / day) * day
  const start = { day: today, week: today - 6 * day, yesterday: today - day, all: -Infinity }[filters.period]
  const end = filters.period === 'yesterday' ? today - 1 : now
  const scope = runs.filter((run) => {
    const at = Date.parse(run.created_at)
    return at >= start && at <= end
      && (!filters.env || filters.env === run.target.environment)
      && (!filters.status || filters.status === run.status)
  })
  const shown = filters.result ? scope.filter((run) => outcome(run) === filters.result) : scope
  return { start, end, scope, shown }
}

const date = new Intl.DateTimeFormat('ru-RU', { day: 'numeric', month: 'short', timeZone: 'UTC' })
const full = new Intl.DateTimeFormat('ru-RU', { day: 'numeric', month: 'long', timeZone: 'UTC' })
const clock = new Intl.DateTimeFormat('ru-RU', { hour: '2-digit', minute: '2-digit', timeZone: 'UTC' })

export function updatedAt(at: number) {
  return `${full.format(at)} ${new Date(at).getUTCFullYear()}, ${clock.format(at)} UTC`
}

export function range(start: number, end: number, withYear = false) {
  const first = new Date(start)
  const last = new Date(end)
  const years = first.getUTCFullYear() !== last.getUTCFullYear()
  const day = (value: Date) => `${date.format(value)}${years || withYear ? ' ' + value.getUTCFullYear() : ''}`
  const sameDay = first.toISOString().slice(0, 10) === last.toISOString().slice(0, 10)
  return `${day(first)}, ${clock.format(first)}${sameDay ? '–' : ' — ' + day(last) + ', '}${clock.format(last)} UTC`
}

export function utcTime(value: string, now?: number, seconds = false) {
  const at = new Date(value)
  const sameDay = now !== undefined && at.toISOString().slice(0, 10) === new Date(now).toISOString().slice(0, 10)
  return `${sameDay ? '' : date.format(at) + ', '}${at.toISOString().slice(11, seconds ? 19 : 16)}`
}

export function factoryUrl(value: string | undefined): string | null {
  if (!value || /[\\\s]/.test(value) || !/^https?:\/\/[^/?#]/i.test(value)) return null
  try {
    const url = new URL(value)
    return url.username || url.password ? null : url.href
  } catch {
    return null
  }
}
