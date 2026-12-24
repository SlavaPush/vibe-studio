import type { AgentRun, Task } from '@/api/types'

export const agentActive = (run: AgentRun) => run.status === 'waiting' || run.status === 'running'

export function agentProgress(task: Task, runs: AgentRun[]): string | null {
  if (task.status !== 'generating' || task.cancel) return null
  if (task.step === 'verify') return 'Код проверяет файл теста. Модель на этом шаге не используется.'
  if (task.step === 'start') return 'Файл теста принят. Создаётся первый запуск.'
  const kind = task.step === 'research' ? 'planner' : 'generator'
  const last = runs.filter((run) => run.kind === kind).at(-1)
  if (last?.status === 'running') {
    return kind === 'planner' ? 'Planner исследует приложение и пишет план теста.' : 'Generator пишет файл теста по плану.'
  }
  if (last?.outcome === 'provider_error' && last.fallback_of === null) {
    return 'Основная модель недоступна. Шаг передаётся резервной.'
  }
  return kind === 'planner' ? 'Planner ждёт запуска. Он составит план теста.' : 'Generator ждёт запуска. Он напишет файл теста.'
}
