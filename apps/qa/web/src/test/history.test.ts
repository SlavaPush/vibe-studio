import { describe, expect, it } from 'vitest'
import type { Run } from '@/api/types'
import { defaultFilters, factoryUrl, range, runSelection } from '@/lib/history'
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

describe('переход в Factory', () => {
  it.each([undefined, '', '/', 'https://', 'http:///admin', 'https://?url=x', 'https://#x',
    'https://example.test/a b', 'http://example.test/\\factory', 'https://name:pass@example.test/',
    'javascript:alert(1)', 'file:///factory', '//example.test'])('скрывает непригодный адрес %s', (address) => {
    expect(factoryUrl(address)).toBeNull()
  })

  it('сохраняет абсолютный адрес приложения', () => {
    expect(factoryUrl('https://factory.example.test')).toBe('https://factory.example.test/')
    expect(factoryUrl('http://127.0.0.1:18440/factory/')).toBe('http://127.0.0.1:18440/factory/')
  })
})
