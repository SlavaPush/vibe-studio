import type { Attempt, Check, EnvironmentState, Plan, Report, Run, ScenarioResult } from '@/api/types'
import { reasonText } from '@/lib/describe'
import { SCENARIO_CATEGORY, SCENARIO_RESULT } from '@/lib/labels'

export function observedShas(run: Run): string[] {
  return [...new Set(run.observations.flatMap(({ commit, error }) => commit && !error ? [commit] : []))]
}

export function observedSha(run: Run): string | null {
  const first = run.observations[0]
  if (!first?.instance || run.conclusion === 'stale' || run.reasons.includes('Не удалось подтвердить версию среды.')) return null
  let expected: 'before' | 'after' = 'before'
  for (const { phase, commit, error, instance } of run.observations) {
    if (error || !commit || commit !== run.target.commit_sha || instance !== first.instance) return null
    if (phase === 'during' && expected === 'after') continue
    if (phase !== expected) return null
    expected = phase === 'before' ? 'after' : 'before'
  }
  return expected === 'before' ? first.commit : null
}

export function matchesEnvironment(run: Run, environment: EnvironmentState): boolean {
  const { target, commit, instance, checked_at, status } = environment
  return status === 'ready' && !!checked_at && !!commit && !!instance
    && target?.environment === environment.environment && run.target.environment === environment.environment
    && run.target.version_no === target.version_no && target.commit_sha === commit
    && observedSha(run) === commit && run.observations[0].instance === instance
}

export function selectReadinessRun(runs: Run[], environment: EnvironmentState, sha = ''): Run | null {
  const run = runs.find((item) => item.target.environment === environment.environment
    && (!sha || observedShas(item).includes(sha)))
  if (!run) return null
  const current = !sha || sha === environment.commit || sha === environment.target?.commit_sha
  if (current && (run.target.version_no !== environment.target?.version_no
    || run.target.commit_sha !== environment.target.commit_sha)) return null
  if (run.conclusion !== 'pass' && run.conclusion !== 'fail') return run
  if (run.status !== 'finished' || run.cancel) return null
  const confirmed = current ? matchesEnvironment(run, environment) : observedSha(run) === sha
  return confirmed ? run : null
}

export type Segment = 'passed' | 'failed' | 'unreliable' | 'pending'

export interface ScenarioRow {
  scenario_id: string
  check: Check
  result: ScenarioResult | null
  attempts: Attempt[]
  segment: Segment
  reason: string
}

export interface PlanSummary {
  rows: ScenarioRow[]
  excluded: Check[]
  counts: Record<Segment, number>
  completed: number
  total: number
  flaky: number
  skipped: number
  complete: boolean
}

function segmentFor(
  run: Run, result: ScenarioResult | null, attempts: Attempt[], measured: boolean,
): Pick<ScenarioRow, 'segment' | 'reason'> {
  const unreliable = (reason: string) => ({ segment: 'unreliable' as const, reason })
  if (run.status === 'cancelled') return unreliable('Запуск отменён.')
  if (run.cancel) return unreliable('Запрошена отмена запуска.')
  if (!result) {
    if (run.status === 'finished') return unreliable('В отчёте нет результата сценария.')
    return { segment: 'pending', reason: attempts.length ? 'Сценарий выполняется.' : 'Проверка ещё не началась.' }
  }
  const reasons = result.reasons.map(reasonText)
  if (result.flaky) return unreliable(['Нестабильный результат', ...reasons].join(' · '))
  if (result.result !== 'passed' && result.result !== 'failed') {
    const category = result.category ? [SCENARIO_CATEGORY[result.category]] : []
    return unreliable([SCENARIO_RESULT[result.result], ...category, ...reasons].join(' · '))
  }
  if (!measured) return unreliable('Сборка не подтверждена всеми замерами.')
  const [first, second] = attempts
  if (first?.number !== 1 || attempts.some((item) => item.status !== 'finished' || item.result !== result.result)) {
    return unreliable('В отчёте нет завершённых попыток с указанным результатом.')
  }
  if (result.result === 'passed' && !result.category && !first.category && attempts.length === 1) {
    return { segment: 'passed', reason: 'Проверка пройдена с первой попытки.' }
  }
  if (result.result === 'failed' && result.category === 'product' && attempts.length === 2
    && second.number === 2 && second.id !== first.id && first.category === 'assertion' && second.category === 'assertion'
    && first.assertion_id && first.assertion_id === second.assertion_id) {
    return { segment: 'failed', reason: reasons.join(' · ') || 'Обе попытки подтвердили одно нарушение.' }
  }
  return unreliable('Данные попыток не подтверждают результат сценария.')
}

export function summarizePlan(run: Run, plan: Plan, report: Report): PlanSummary {
  const matches = plan.task_id === run.task_id && plan.version === run.plan_version
    && plan.status === 'approved' && plan.test_sha === run.test_sha
    && report.run_id === run.id && report.attempts.every((item) => item.run_id === run.id)
  const checks = matches ? plan.checks : []
  const measured = !!observedSha(run) && run.observations.filter((item) => item.phase === 'after').length
    >= report.attempts.filter((item) => item.result === 'passed' || item.result === 'failed').length
  const counts = { passed: 0, failed: 0, unreliable: 0, pending: 0 }
  const rows = checks.filter((check) => check.selection === 'required').map((check) => {
    const { scenario_id } = check
    const results = report.results.filter((item) => item.scenario_id === scenario_id)
    const result = results.length === 1 ? results[0] : null
    const attempts = report.attempts.filter((item) => item.scenario_id === scenario_id).sort((a, b) => a.number - b.number)
    const outcome = segmentFor(run, result, attempts, measured)
    counts[outcome.segment]++
    return { scenario_id, check, result, attempts, ...outcome }
  })
  const completed = counts.passed + counts.failed
  const optional = rows.filter((row) => row.result?.result === 'missing' && !row.attempts.length
    && !plan.blocks_if_missing.includes(row.scenario_id)).length
  return {
    rows, counts, completed, total: rows.length,
    excluded: checks.filter((check) => check.selection === 'excluded'),
    flaky: rows.filter((row) => row.result?.flaky).length,
    skipped: rows.filter((row) => row.result?.result === 'skipped').length,
    complete: run.status === 'finished' && completed > 0 && completed + optional === rows.length
      && run.conclusion === (counts.failed ? 'fail' : 'pass'),
  }
}
