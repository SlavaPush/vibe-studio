import { expect, it } from 'vitest'
import panel from '../../package.json'

const PLAYWRIGHT_VERSION = '1.64.1'
const [tests] = Object.values(import.meta.glob<{ devDependencies: Record<string, string> }>(
  '../../../../../../vibe-chat-e2e/package.json', { eager: true, import: 'default' },
))

it('версия Trace Viewer зафиксирована', () => {
  expect(panel.devDependencies['playwright-core']).toBe(PLAYWRIGHT_VERSION)
})

it.skipIf(!tests)('версия Trace Viewer совпадает с версией тестов vibe-chat-e2e', () => {
  expect(panel.devDependencies['playwright-core']).toBe(tests.devDependencies['@playwright/test'])
})
