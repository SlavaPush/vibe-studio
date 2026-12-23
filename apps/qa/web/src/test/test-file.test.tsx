import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Overview, Plan, Task, TestRecord } from '@/api/types'
import App from '@/App'
import { apiError, example, fakeApi, signedIn, type FakeApi } from '@/test/fake-api'

const SOURCE = [
  "import { test } from './qa'",
  '',
  'test("Выбранная модель", async ({ chat }) => {',
  '  await chat.open()',
  '  await chat.fill({"role":"textbox","name":"Сообщение"}, "<script>alert(1)</script> page.keyboard.press(\'Enter\')")',
  '  await chat.expectText("a6", "c1", {"role":"combobox","name":"Модель"}, "Модель 2")',
  '})',
  '',
].join('\n')
const BYTES = new TextEncoder().encode(SOURCE)

async function digest(bytes: Uint8Array<ArrayBuffer>) {
  const hash = await crypto.subtle.digest('SHA-256', bytes)
  return Array.from(new Uint8Array(hash), (byte) => byte.toString(16).padStart(2, '0')).join('')
}

async function card(api: FakeApi, file: () => Response, sha?: string) {
  const task = {
    ...example<Task>('Task'), kind: 'text', text: 'Проверь модель', scenario_ids: null, mode: 'mock',
    status: 'generating', step: 'start', test_id: 'tst_1', plan_version: 1, first_run_id: null,
  } as Task
  const plan = { ...example<Plan>('Plan'), task_id: task.id, version: task.plan_version! } as Plan
  const test = { ...example<TestRecord>('Test'), file_sha256: sha ?? (await digest(BYTES)) }
  window.location.hash = `#/tasks/${task.id}`
  api.on(`GET /api/tasks/${task.id}`, task)
  api.on(`GET /api/tasks/${task.id}/plans`, [plan])
  api.on(`GET /api/tasks/${task.id}/tests`, [test])
  api.on(`GET /api/runs?task_id=${task.id}`, [])
  api.on('GET /api/overview', example<Overview>('Overview'))
  api.on('GET /api/tests/tst_1/file', file)
  return { task, plan, test }
}

const served = () =>
  new Response(BYTES, {
    status: 200,
    headers: { 'Content-Type': 'text/plain; charset=utf-8', 'Content-Disposition': 'attachment; filename="model-reload.generated.users.ts"' },
  })

describe('код созданного теста', () => {
  beforeEach(() => {
    vi.stubGlobal('URL', Object.assign(URL, { createObjectURL: vi.fn(() => 'blob:test'), revokeObjectURL: vi.fn() }))
  })
  afterEach(() => vi.unstubAllGlobals())

  it('показывает код как текст, утверждения, критерии, расхождение и результат сверки', async () => {
    const api = fakeApi()
    signedIn(api)
    const { plan } = await card(api, served)
    render(<App />)
    const section = await screen.findByRole('region', { name: 'Тест' })
    expect(await within(section).findByText(/SHA-256 полученных байтов совпадает с записью/)).toBeInTheDocument()
    const code = within(section).getByText(/Код теста tests\/model-reload\.generated\.users\.ts/).closest('figure')!
    expect(code.textContent).toContain('<script>alert(1)</script>')
    expect(code.querySelector('script')).toBeNull()
    expect(code.textContent).toContain(`page.keyboard.press('Enter')`)
    const table = within(section).getByRole('table', { name: 'Утверждения и критерии' })
    expect(within(table).getByText(/После обновления: combobox «Модель» показывает «Модель 2»/)).toBeInTheDocument()
    expect(within(table).getAllByText(new RegExp(plan.criteria[0].requirement)).length).toBe(2)
    expect(within(section).getByText(/Шаг 6 \(a6\): ожидалось «Модель 2», наблюдалось «Авто»/)).toBeInTheDocument()
    expect(within(section).getByText('Структура принята, сверка с критерием положительная.', { exact: false })).toBeInTheDocument()
    expect(within(section).getByText('Проверен выбор до и после обновления.')).toBeInTheDocument()
  })

  it('скачивание сохраняет те же байты с именем из ответа', async () => {
    const api = fakeApi()
    signedIn(api)
    await card(api, served)
    const user = userEvent.setup()
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined)
    render(<App />)
    const button = await screen.findByRole('button', { name: 'Скачать файл теста' })
    await user.click(button)
    const blob = vi.mocked(URL.createObjectURL).mock.calls[0][0] as Blob
    expect(Array.from(new Uint8Array(await blob.arrayBuffer()))).toEqual(Array.from(BYTES))
    expect(blob.type).toBe('text/plain;charset=utf-8')
    expect((click.mock.contexts[0] as HTMLAnchorElement).download).toBe('model-reload.generated.users.ts')
    expect(await screen.findByText(`Файл model-reload.generated.users.ts сохранён, ${BYTES.byteLength} байт.`)).toBeInTheDocument()
    expect(api.calls.filter((call) => call.path === '/api/tests/tst_1/file')).toHaveLength(1)
    click.mockRestore()
  })

  it('несовпадение хеша запрещает скачивание', async () => {
    const api = fakeApi()
    signedIn(api)
    await card(api, served, '0'.repeat(64))
    render(<App />)
    expect(await screen.findByText(/не совпадает с записью 0{64}\. Файл не используйте/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Скачать файл теста' })).toBeDisabled()
  })

  it('отказ в выдаче и отсутствие файла показаны без кода', async () => {
    for (const [status, code, text] of [
      [403, 'file_withheld', /Выдача файла запрещена проверкой/],
      [404, 'not_found', /Файл теста не найден/],
    ] as const) {
      const api = fakeApi()
      signedIn(api)
      await card(api, () => apiError(status, code, 'Ошибка'))
      const { unmount } = render(<App />)
      expect(await screen.findByText(text)).toBeInTheDocument()
      expect(screen.queryByRole('button', { name: 'Скачать файл теста' })).toBeNull()
      unmount()
    }
  })
})
