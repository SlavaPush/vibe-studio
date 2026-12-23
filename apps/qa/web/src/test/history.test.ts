import { describe, expect, it } from 'vitest'
import type { Overview, Run, Task } from '@/api/types'
import { buildFromPath, buildPath, comparisonFromPath, comparisonPath, defaultFilters, range, runSelection, taskTitle } from '@/lib/history'
import { example } from '@/test/fake-api'

describe('границы истории в UTC', () => {
  const now = Date.parse('2027-01-01T11:59:00Z')
  const entries = [
    '2026-12-25T23:59:59.999Z', '2026-12-26T00:00:00Z', '2026-12-30T23:59:59.999Z',
    '2026-12-31T00:00:00Z', '2026-12-31T23:59:59.999Z', '2027-01-01T00:00:00Z',
    '2027-01-01T11:59:00Z', '2027-01-01T11:59:00.001Z',
  ].map((created_at, i) => ({ ...example<Run>('Run'), id: `run_${i}`, created_at }))

  it.each([
    ['day', [5, 6]], ['yesterday', [3, 4]], ['week', [1, 2, 3, 4, 5, 6]], ['all', [0, 1, 2, 3, 4, 5, 6]],
  ] as const)('период %s ограничен временем среза и датой создания', (period, indices) => {
    const { scope, shown } = runSelection(entries, { ...defaultFilters, period }, now)
    expect(scope).toEqual(indices.map((i) => entries[i]))
    expect(shown).toEqual(scope)
  })

  it('переключает дату в полночь и подписывает год на границе лет', () => {
    const midnight = Date.parse('2027-01-01T00:00:00Z')
    expect(runSelection(entries, defaultFilters, midnight - 1).shown).toEqual(entries.slice(3, 5))
    expect(runSelection(entries, defaultFilters, midnight).shown).toEqual([entries[5]])
    expect(range(midnight - 1, midnight)).toMatch(/2026, 23:59.*2027, 00:00 UTC/)
  })
})

describe('название задачи с сохранёнными сценариями', () => {
  const overview = example<Overview>('Overview')

  it.each([
    [['smoke'], 'Экран входа, API и версия'], [['login'], 'login'],
    [['auth-session', 'login'], 'Набор: 2 сценария'],
    [['auth-session', 'conversation-isolation', 'login', 'model-catalog', 'model-session-boundary'], 'Набор: 5 сценариев'],
  ])('%s', (scenario_ids, title) => {
    expect(taskTitle({ ...example<Task>('Task'), scenario_ids }, overview)).toBe(title)
  })
})

describe('переходы к сборке и сравнению', () => {
  const run = example<Run>('Run', 1)
  const sha = 'f'.repeat(40)
  const pair = { left_run_id: 'run_a', right_run_id: 'run_b-2' }

  it('сохраняет полный SHA и порядок запусков, отклоняет неверные ссылки', () => {
    expect(buildFromPath(buildPath(sha))).toBe(sha)
    expect(buildFromPath('#/')).toBeUndefined()
    expect(buildFromPath('#/?other=1')).toBeUndefined()
    expect(comparisonFromPath(comparisonPath(pair))).toEqual(pair)
    expect(comparisonFromPath('#/compare/run_a/tsk_1')).toBeNull()
    expect(comparisonFromPath('#/compare/run_a/run_b/report')).toBeNull()
  })

  it.each([
    'sha', 'sha=2a3ef62', 'sha=' + 'g'.repeat(40), 'sha=' + 'F'.repeat(40), `sha=${sha}&sha=${sha}`,
  ])('отличает неверную ссылку от отсутствия фильтра для %s', (query) => {
    expect(buildFromPath('#/?' + query)).toBeNull()
  })

  it('учитывает только наблюдавшийся SHA и отделяет фильтры истории от общей выборки', () => {
    const observations = [{ ...run.observations[0], commit: sha }]
    const changed = { ...run, observations, conclusion: 'stale' as const }
    const expected = { ...run, id: 'run_expected', target: { ...run.target, commit_sha: sha }, observations: [] }
    const filters = { ...defaultFilters, sha, result: 'pass' as const }
    const now = Date.parse(run.finished_at!)
    const result = runSelection([run, changed, expected], filters, now)
    expect(result.selected).toEqual([changed])
    expect(result.scope).toEqual([changed])
    expect(result.shown).toEqual([])
    expect(runSelection([changed], { ...filters, status: 'queued' }, now).selected).toEqual([changed])
    expect(runSelection([changed], { ...filters, env: 'stage' }, now).selected).toEqual([])
  })
})
