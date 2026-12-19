import type { Actor, Run, Task, TaskStatus } from '@/api/types'

const CANCELLABLE_TASK = new Set<TaskStatus>(['planning', 'needs_input', 'awaiting_approval', 'generating', 'failed'])

export const runActive = (run: Run) => run.status === 'queued' || run.status === 'waiting_environment' || run.status === 'running'

export const canCancelTask = (task: Task, me: Actor) =>
  task.author.id === me.id && CANCELLABLE_TASK.has(task.status) && task.cancel === null

export const taskCancelPossible = (task: Task) => CANCELLABLE_TASK.has(task.status) && task.cancel === null

export const isAuthor = (task: Task, me: Actor) => task.author.id === me.id && task.cancel === null

export const canCancelRun = (run: Run, me: Actor) => run.initiator.id === me.id && runActive(run) && run.cancel === null

export const canRepeat = (run: Run) => run.status === 'finished' || run.status === 'cancelled'
