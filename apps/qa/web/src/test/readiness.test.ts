import { describe, expect, it } from 'vitest'
import type { EnvironmentState, Overview, Plan, Report, Run } from '@/api/types'
import { matchesEnvironment, observedSha, observedShas, selectReadinessRun, summarizePlan } from '@/lib/readiness'
import { example } from '@/test/fake-api'

const environment = example<Overview>('Overview').environments[1]
const passed: Run = { ...example<Run>('Run', 1), conclusion: 'pass', reasons: [] }
const [before, during, after] = passed.observations
const sha = passed.target.commit_sha
const other = 'b'.repeat(40)

describe('фактическая сборка', () => {
  it('отличает наблюдавшиеся SHA от подтверждённой версии при переходе A → B → A', () => {
    const run: Run = { ...passed, observations: [before, { ...during, commit: other }, after], conclusion: 'stale' }
    expect(observedShas(run)).toEqual([sha, other])
    expect(observedSha(run)).toBeNull()
    expect(selectReadinessRun([run], environment, other)).toBe(run)
    expect(observedShas({ ...run, observations: [] })).toEqual([])
  })

  it.each([
    [], [before], [after], [during], [before, during], [before, before, after], [after, before],
    [before, { ...during, error: 'version_unavailable' }, after],
    [before, { ...during, commit: null }, after],
    [before, { ...during, instance: null }, after],
    [before, { ...after, instance: 'после перезапуска' }],
  ].map((observations) => ({ observations })))('не подтверждает неполные или противоречивые замеры №%#', (changes) => {
    const run = { ...passed, ...changes }
    expect(observedSha(run)).toBeNull()
    expect(selectReadinessRun([run, passed], environment)).toBeNull()
  })

  it('учитывает отказ подтверждения версии из отчёта Playwright', () => {
    expect(observedSha({ ...passed, conclusion: 'blocked', reasons: ['Не удалось подтвердить версию среды.'] })).toBeNull()
    expect(observedSha({ ...passed, conclusion: 'stale' })).toBeNull()
  })

  it.each<Partial<EnvironmentState>>([
    { status: 'unregistered', target: null }, { status: 'mismatch', commit: other },
    { status: 'unavailable', commit: null }, { checked_at: null }, { instance: null },
    { instance: 'после перезапуска' }, { target: { ...passed.target, version_no: 2 } },
  ])('не переносит прошлый успех на изменившуюся среду №%#', (changes) => {
    const current = { ...environment, ...changes }
    expect(matchesEnvironment(passed, current)).toBe(false)
    expect(selectReadinessRun([passed], current)).toBeNull()
    expect(selectReadinessRun([passed], current, sha)).toBeNull()
  })

  it('открывает прошлую сборку только по явному фильтру наблюдавшегося SHA', () => {
    const current = { ...environment, commit: other, target: { ...passed.target, version_no: 2, commit_sha: other } }
    expect(selectReadinessRun([passed], current)).toBeNull()
    expect(selectReadinessRun([passed], current, sha)).toBe(passed)
    expect(selectReadinessRun([passed], current, other)).toBeNull()
    expect(selectReadinessRun([passed], example<Overview>('Overview').environments[0])).toBeNull()
    expect(matchesEnvironment(passed, environment)).toBe(true)
  })

  it.each(['queued', 'waiting_environment', 'running', 'cancelled'] as const)(
    'показывает новый запуск без замеров в состоянии %s', (status) => {
      const recent = { ...example<Run>('Run'), id: 'run_recent', status }
      expect(selectReadinessRun([recent, passed], environment)).toBe(recent)
      expect(selectReadinessRun([recent, passed], environment, sha)).toBe(passed)
    },
  )
})

function sample() {
  const plan = example<Plan>('Plan')
  plan.status = 'approved'
  const report = example<Report>('Report', 1)
  const run = { ...example<Run>('Run', 1), id: report.run_id, observations: report.attempts.flatMap(() => passed.observations) }
  return { run, plan, report }
}

describe('выполнение плана', () => {
  it('считает обязательные сценарии, оставляет обе попытки и отделяет исключения', () => {
    const { run, plan, report } = sample()
    plan.checks = plan.checks.filter((item) => !plan.blocks_if_missing.slice(2).includes(item.scenario_id))
    plan.blocks_if_missing = plan.blocks_if_missing.slice(0, 2)
    const summary = summarizePlan(run, plan, report)
    expect(summary).toMatchObject({
      total: 2, completed: 2, complete: true, skipped: 0, flaky: 0,
      counts: { passed: 1, failed: 1, pending: 0, unreliable: 0 },
      excluded: [{ scenario_id: 'chat-reply' }],
    })
    expect(summary.rows[1]).toMatchObject({ check: { has_test: false }, segment: 'failed', attempts: report.attempts.slice(1) })
  })

  it('при отсутствии результата отличает ожидание от неполного отчёта и отмены', () => {
    const { run, plan, report } = sample()
    expect(summarizePlan({ ...run, status: 'running', conclusion: null }, plan, report).counts)
      .toEqual({ passed: 1, failed: 1, pending: 4, unreliable: 0 })
    expect(summarizePlan(run, plan, report)).toMatchObject({ complete: false, completed: 2, counts: { unreliable: 4 } })
    expect(summarizePlan({ ...run, status: 'cancelled', conclusion: null }, plan, report).counts)
      .toEqual({ passed: 0, failed: 0, pending: 0, unreliable: 6 })
  })

  it('сохраняет факты при отмене и показывает попытки по номеру без изменения отчёта', () => {
    const { run, plan, report } = sample()
    report.attempts.reverse()
    const cancel = { at: run.created_at, actor: run.initiator, reason: 'user_cancelled' }
    const summary = summarizePlan({ ...run, cancel, status: 'running', conclusion: null }, plan, report)
    expect(summary.rows[1].reason).toBe('Запрошена отмена запуска.')
    expect(summary.rows[1].attempts.map((attempt) => attempt.number)).toEqual([1, 2])
    expect(report.attempts[0].number).toBe(2)
    expect(summary.completed).toBe(0)
  })

  it('отличает отсутствие необязательного теста от пропуска, который блокирует заключение', () => {
    const { run, plan, report } = sample()
    plan.checks = plan.checks.slice(0, 3)
    plan.blocks_if_missing = plan.blocks_if_missing.slice(0, 2)
    report.results.push({ scenario_id: 'auth-session', result: 'missing', category: null, flaky: false, reasons: ['missing'] })
    expect(summarizePlan(run, plan, report)).toMatchObject({ complete: true, completed: 2, total: 3, counts: { unreliable: 1 } })
    plan.blocks_if_missing.push('auth-session')
    expect(summarizePlan(run, plan, report).complete).toBe(false)
    report.results[2].result = 'skipped'
    expect(summarizePlan({ ...run, conclusion: 'blocked' }, plan, report)).toMatchObject({
      complete: false, completed: 2, skipped: 1, counts: { passed: 1, failed: 1, unreliable: 1 },
    })
  })

  it('не засчитывает успешный повтор, ошибку теста и сбой среды как нарушение продукта', () => {
    const { run, plan, report } = sample()
    run.conclusion = 'blocked'
    Object.assign(report.attempts[2], { result: 'passed', category: null, assertion_id: null })
    Object.assign(report.results[1], { result: 'blocked', category: 'unknown', flaky: true, reasons: [] })
    const summary = summarizePlan(run, plan, report)
    expect(summary).toMatchObject({ complete: false, flaky: 1, completed: 1, counts: { passed: 1, failed: 0 } })
    expect(summary.rows[1]).toMatchObject({ segment: 'unreliable', reason: 'Нестабильный результат' })
    for (const category of ['test', 'environment'] as const) {
      Object.assign(report.results[1], { category, flaky: false })
      expect(summarizePlan(run, plan, report).rows[1].segment).toBe('unreliable')
    }
  })

  it.each([
    { number: 1 }, { status: 'cancelled' }, { category: 'test' }, { assertion_id: null }, { assertion_id: 'a5' },
  ])('не засчитывает противоречивые данные второй попытки №%#', (change) => {
    const { run, plan, report } = sample()
    Object.assign(report.attempts[2], change)
    expect(summarizePlan(run, plan, report).rows[1].segment).toBe('unreliable')
  })

  it('не засчитывает попытку без замеров и нарушение без обязательного повтора', () => {
    const { run, plan, report } = sample()
    const partial = { ...run, observations: run.observations.slice(0, -3) }
    expect(summarizePlan(partial, plan, report).completed).toBe(0)
    report.attempts.pop()
    expect(summarizePlan(partial, plan, report).rows[1].segment).toBe('unreliable')
  })

  it('не создаёт сводку из чужих данных или пустого плана', () => {
    const { run, plan, report } = sample()
    for (const invalid of [{ ...plan, task_id: 'tsk_other' }, { ...plan, version: 2 }, { ...plan, checks: [] }]) {
      expect(summarizePlan(run, invalid, report)).toMatchObject({ total: 0, complete: false })
    }
    expect(summarizePlan(run, plan, { ...report, run_id: 'run_other' }).total).toBe(0)
    report.attempts[1].run_id = 'run_other'
    expect(summarizePlan(run, plan, report).total).toBe(0)
  })
})
