import { describe, expect, it } from 'vitest'
import type { Plan, Report, Run } from '@/api/types'
import { compareRuns, type ComparisonSide } from '@/lib/comparison'
import { example } from '@/test/fake-api'

function side(version: 'A' | 'B', failed = version === 'A'): ComparisonSide {
  const run = example<Run>('Run', 1)
  const plan = example<Plan>('Plan')
  const report = example<Report>('Report', 1)
  plan.status = 'approved'
  plan.checks = plan.checks.slice(0, 2)
  plan.blocks_if_missing = plan.blocks_if_missing.slice(0, 2)
  run.id = report.run_id = `run_${version}`
  if (version === 'B') run.target = example<Run>('Run', 2).target
  if (!failed) {
    run.conclusion = 'pass'
    run.reasons = []
    report.attempts = [report.attempts[0], { ...report.attempts[0], id: 'att_pass', scenario_id: 'model-reload' }]
    report.results[1] = { ...report.results[0], scenario_id: 'model-reload' }
  }
  for (const attempt of report.attempts) attempt.run_id = run.id
  run.observations = report.attempts.flatMap(() => run.observations.map((item) => ({
    ...item, commit: run.target.commit_sha, instance: version,
  })))
  return { run, plan, report }
}

describe('сравнение двух отчётов', () => {
  it('сопоставляет по сценарию, учитывает направление сравнения и возвращает все попытки', () => {
    const a = side('A')
    const b = side('B')
    b.report.results.reverse()
    const { reasons, rows } = compareRuns(a, b)
    expect(reasons).toEqual([])
    expect(rows.map((row) => [row.scenario_id, row.kind])).toEqual([['smoke', 'unchanged'], ['model-reload', 'fixed']])
    expect(rows[1].left?.attempts.map((item) => item.number)).toEqual([1, 2])
    expect(rows[1].right?.attempts).toHaveLength(1)
    expect(compareRuns(b, a).rows[1].kind).toBe('new')
    expect(compareRuns(a, a).rows[1].kind).toBe('incomparable')
  })

  it('различает одно и то же нарушение и разные нарушенные утверждения', () => {
    const a = side('A')
    const b = side('B', true)
    expect(compareRuns(a, b).rows[1].kind).toBe('unchanged')
    for (const attempt of b.report.attempts.slice(1)) attempt.assertion_id = 'a4'
    expect(compareRuns(a, b).rows[1].kind).toBe('incomparable')
  })

  it('не объявляет исправление и новую ошибку между запусками одного SHA', () => {
    const a = side('A')
    const b = side('B')
    b.run.target.commit_sha = a.run.target.commit_sha
    for (const item of b.run.observations) item.commit = b.run.target.commit_sha
    expect(compareRuns(a, b).rows.map((row) => row.kind)).toEqual(['unchanged', 'incomparable'])
    expect(compareRuns(b, a).rows[1].kind).toBe('incomparable')
  })

  it('сравнивает одинаковый сохранённый тест и условия независимо от ID задачи и порядка ключей', () => {
    const a = side('A')
    const b = side('B')
    b.run.test_id = 'tst_other'
    b.run.task_id = b.plan.task_id = 'tsk_other'
    b.plan.checks.reverse()
    a.plan.data = { model: 'Модель 2', initial: 'Авто' }
    b.plan.data = { initial: 'Авто', model: 'Модель 2' }
    expect(compareRuns(a, b).rows[1].kind).toBe('fixed')
  })

  it.each([
    ['file_sha256', 'файла'], ['test_sha', 'репозитория'], ['image', 'Образ'],
    ['playwright', 'Playwright'], ['chromium', 'Chromium'],
  ] as const)('объясняет отличие %s и не объявляет исправление', (field, label) => {
    const b = side('B')
    b.run[field] = 'd'.repeat(40)
    if (field === 'test_sha') b.plan.test_sha = b.run.test_sha
    const comparison = compareRuns(side('A'), b)
    expect(comparison.reasons.join(' ')).toContain(label)
    expect(comparison.rows.map((item) => item.kind)).toEqual(['incomparable', 'incomparable'])
  })

  it.each(['image', 'playwright', 'chromium'] as const)('не считает совпадением отсутствие %s с обеих сторон', (field) => {
    const a = side('A')
    const b = side('B')
    a.run[field] = b.run[field] = null
    expect(compareRuns(a, b).rows[1]).toMatchObject({ kind: 'incomparable', reason: expect.stringContaining('нет данных') })
  })

  it('не подтверждает исправление при отличиях плана и сохраняет строки из обоих наборов', () => {
    const b = side('B')
    b.plan.criteria[0].expected = 'Другое ожидание'
    b.plan.data.model = 'Другая модель'
    b.plan.rules_sha = 'd'.repeat(40)
    b.plan.checks[1].scenario_id = 'login'
    const { reasons, rows } = compareRuns(side('A'), b)
    expect(reasons.join(' ')).toMatch(/правил.*критерии.*данные.*набор/)
    expect(rows.map((row) => row.scenario_id)).toEqual(['smoke', 'model-reload', 'login'])
    expect(rows[1].right).toBeNull()
    expect(rows[2].left).toBeNull()
    expect(rows.every((row) => row.kind === 'incomparable')).toBe(true)
  })

  it('учитывает условия обязательности и отказ подтверждения SHA тестов', () => {
    const b = side('B')
    b.plan.blocks_if_missing.pop()
    expect(compareRuns(side('A'), b).rows[1].kind).toBe('incomparable')
    b.plan.test_sha = 'f'.repeat(40)
    expect(compareRuns(side('A'), b).reasons.join(' ')).toContain('SHA тестов в плане')
  })

  it.each<Partial<Run>>([
    { conclusion: 'stale' }, { conclusion: 'blocked' }, { status: 'cancelled', conclusion: null },
    { status: 'running', conclusion: null }, { observations: [] },
  ])('не подтверждает исправление без достоверного результата №%#', (changes) => {
    const b = side('B')
    Object.assign(b.run, changes)
    expect(compareRuns(side('A'), b).rows[1].kind).toBe('incomparable')
  })

  it('сохраняет проверенные факты при неполном отчёте и нестабильной проверке', () => {
    const a = side('A')
    const b = side('B')
    b.report.results.pop()
    expect(compareRuns(a, b).rows[1].kind).toBe('incomparable')
    a.run.conclusion = 'blocked'
    Object.assign(a.report.results[1], { flaky: true, category: 'unknown', result: 'blocked' })
    const { rows, reasons } = compareRuns(a, side('B'))
    expect(reasons.join(' ')).toContain('нестабильные')
    expect(rows[0].left?.segment).toBe('passed')
    expect(rows[1].kind).toBe('incomparable')
  })
})
