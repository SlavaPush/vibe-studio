import type { Plan, Report, Run } from '@/api/types'
import { observedSha, summarizePlan, type PlanSummary, type ScenarioRow } from '@/lib/readiness'

export interface ComparisonSide {
  run: Run
  plan: Plan
  report: Report
}

export type ComparisonKind = 'new' | 'fixed' | 'unchanged' | 'incomparable'

export interface ComparisonRow {
  scenario_id: string
  left: ScenarioRow | null
  right: ScenarioRow | null
  kind: ComparisonKind
  reason: string
}

function sameFields(a: object, b: object) {
  return Object.keys(a).length === Object.keys(b).length
    && Object.entries(a).every(([key, value]) => Object.hasOwn(b, key) && Reflect.get(b, key) === value)
}

function differences(left: ComparisonSide, right: ComparisonSide): string[] {
  const reasons: string[] = []
  const a = left.plan
  const b = right.plan
  if (left.run.id === right.run.id) reasons.push('Для сравнения нужны два разных запуска.')
  for (const [label, first, second] of [
    ['SHA репозитория тестов', left.run.test_sha, right.run.test_sha],
    ['SHA-256 файла теста', left.run.file_sha256, right.run.file_sha256],
    ['Образ исполнителя', left.run.image, right.run.image],
    ['Версия Playwright', left.run.playwright, right.run.playwright],
    ['Версия Chromium', left.run.chromium, right.run.chromium],
    ['Версия правил регресса', a.rules_sha, b.rules_sha],
  ]) {
    if (!first || !second) reasons.push(`${label} — нет данных.`)
    else if (first !== second) reasons.push(`${label} — значения различаются.`)
  }
  if (!a.criteria.length || !b.criteria.length) reasons.push('Нет данных о критериях.')
  else if (a.criteria.length !== b.criteria.length
    || !a.criteria.every((item) => b.criteria.some((other) => sameFields(item, other)))) {
    reasons.push('Различаются критерии проверки.')
  }
  if (!sameFields(a.data, b.data)) reasons.push('Различаются тестовые данные.')
  if (a.checks.length !== b.checks.length
    || !a.checks.every((item) => b.checks.some((other) =>
      item.scenario_id === other.scenario_id && item.selection === other.selection))
    || a.blocks_if_missing.length !== b.blocks_if_missing.length
    || !a.blocks_if_missing.every((id) => b.blocks_if_missing.includes(id))) {
    reasons.push('Различается набор проверок или обязательность сценариев.')
  }
  return reasons
}

function limitation({ run, plan }: ComparisonSide, summary: PlanSummary) {
  if (run.status === 'cancelled') return 'отменён.'
  if (run.cancel) return 'запрошена отмена.'
  if (run.status !== 'finished') return 'не завершён.'
  if (run.conclusion === 'stale') return 'версия среды изменилась.'
  if (!observedSha(run)) return 'нет полного подтверждения сборки.'
  if (run.test_sha !== plan.test_sha) return 'SHA тестов в плане и запуске различаются.'
  if (!summary.total) return 'нет подтверждённого набора сценариев.'
  if (summary.flaky) return 'есть нестабильные результаты.'
  if (!summary.complete || summary.completed !== summary.total) return 'не все результаты подтверждены.'
  return null
}

function change(
  left: ScenarioRow | null, right: ScenarioRow | null, reasons: string[], sameBuild: boolean,
): Pick<ComparisonRow, 'kind' | 'reason'> {
  if (!left || !right) return { kind: 'incomparable', reason: 'Сценария нет в одном из наборов.' }
  if (reasons.length) return { kind: 'incomparable', reason: reasons[0] }
  if (left.segment !== right.segment) {
    if (sameBuild) return { kind: 'incomparable', reason: 'Результаты различаются на одной сборке.' }
    return left.segment === 'passed'
      ? { kind: 'new', reason: 'Второй запуск подтвердил нарушение.' }
      : { kind: 'fixed', reason: 'После подтверждённого нарушения проверка пройдена.' }
  }
  if (left.segment === 'passed') return { kind: 'unchanged', reason: 'Проверка пройдена в обоих запусках.' }
  if (left.attempts[0].assertion_id !== right.attempts[0].assertion_id) {
    return { kind: 'incomparable', reason: 'В запусках нарушены разные утверждения.' }
  }
  return { kind: 'unchanged', reason: 'Оба запуска подтвердили одно и то же нарушение.' }
}

export function compareRuns(left: ComparisonSide, right: ComparisonSide) {
  const reasons = differences(left, right)
  const scenarios = (side: ComparisonSide, name: string) => {
    const summary = summarizePlan(side.run, side.plan, side.report)
    const problem = limitation(side, summary)
    if (problem) reasons.push(`${name} запуск — ${problem}`)
    return new Map(summary.rows.map((row) => [row.scenario_id, row]))
  }
  const a = scenarios(left, 'Первый')
  const b = scenarios(right, 'Второй')
  const sameBuild = observedSha(left.run) === observedSha(right.run)
  const rows: ComparisonRow[] = []
  for (const scenario_id of new Set([...a.keys(), ...b.keys()])) {
    const before = a.get(scenario_id) ?? null
    const after = b.get(scenario_id) ?? null
    rows.push({ scenario_id, left: before, right: after, ...change(before, after, reasons, sameBuild) })
  }
  return { reasons, rows }
}
