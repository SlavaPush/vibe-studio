import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Attempt, Evidence, Report, Run } from '@/api/types'
import { Recordings } from '@/components/Recordings'
import { apiError, example, examples, fakeApi } from '@/test/fake-api'
import { emptyReport } from '../../scripts/mock-reports'

const run: Run = example<Run>('Run', 1)
const attempt: Attempt = examples['Attempt[]'][0][0]
const scenarios = [{ id: 'smoke', name: 'Проверка входа' }, { id: 'model-reload', name: 'Выбор модели' }]
const attempts: Attempt[] = [
  { ...attempt, id: 'a1', scenario_id: 'smoke', number: 1, result: 'passed' },
  { ...attempt, id: 'b1', scenario_id: 'model-reload', number: 1, result: 'failed' },
  { ...attempt, id: 'b2', scenario_id: 'model-reload', number: 2, result: 'failed' },
]
const file = (id: string, attempt_id: string, extra: Partial<Evidence> = {}): Evidence => ({
  ...example<Evidence>('Evidence'), id, attempt_id, kind: 'video', title: null, status: 'available', reason: null, ...extra,
})
const reportOf = (files: Evidence[], extra: Partial<Report> = {}): Report =>
  ({ ...emptyReport(run.id) as Report, attempts, files, ...extra })
const path = (id: string) => `GET /api/runs/${run.id}/files/${id}`
const onStale = vi.fn()
const view = (report: Report, current = run) => <Recordings scenarios={scenarios} run={current} report={report} onStale={onStale} />

let api: ReturnType<typeof fakeApi>
let urls: number
beforeEach(() => {
  api = fakeApi()
  urls = 0
  onStale.mockClear()
  vi.spyOn(URL, 'createObjectURL').mockImplementation(() => `blob:${++urls}`)
  vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => undefined)
})
afterEach(() => vi.restoreAllMocks())

const serve = (...ids: string[]) => ids.forEach((id) => api.on(path(id), () => new Response(id)))
const scenario = () => screen.getByRole('combobox', { name: 'Сценарий записи' })

describe('блок записи', () => {
  it('выбирает неуспешный сценарий, меняет попытку и освобождает object URL', async () => {
    serve('v1', 'v2')
    const user = userEvent.setup()
    const { unmount } = render(view(reportOf([file('v1', 'b1', { title: 'Тест' }), file('v2', 'b2', { title: 'Тест' })])))
    expect(scenario()).toHaveValue('model-reload')
    expect(await screen.findByLabelText('Тест')).toHaveAttribute('src', 'blob:1')
    await user.selectOptions(screen.getByRole('combobox', { name: 'Попытка' }), 'b2')
    await waitFor(() => expect(screen.getByLabelText('Тест')).toHaveAttribute('src', 'blob:2'))
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:1')
    unmount()
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:2')
  })

  it('без неуспешных сценариев выбирает первый и различает файлы одной попытки по названию', async () => {
    serve('v1', 'v2')
    const user = userEvent.setup()
    render(view(reportOf([file('v1', 'a1', { title: 'Экран входа' }), file('v2', 'a1', { title: 'Каталог' })], { attempts: [attempts[0]] })))
    expect(scenario()).toHaveValue('smoke')
    expect(screen.queryByRole('combobox', { name: 'Попытка' })).toBeNull()
    await user.selectOptions(screen.getByRole('combobox', { name: 'Файл' }), '2. Каталог')
    expect(await screen.findByLabelText('Каталог')).toBeInTheDocument()
  })

  it.each<[Partial<Evidence>, RegExp]>([
    [{ status: 'pending', available_at: null }, /ожидает выдачи. Время доступности ещё не определено/],
    [{ status: 'pending', available_at: '2026-12-18T10:00:38Z' }, /Время доступности: 18\.12/],
    [{ status: 'withheld', reason: 'too_large' }, /Видео не выдаётся: /],
    [{ status: 'expired', reason: 'expired' }, /Срок хранения истёк/],
  ])('не запрашивает недоступный файл %o', (extra, text) => {
    render(view(reportOf([file('v1', 'b1', extra)])))
    expect(screen.getByText(text)).toBeInTheDocument()
    expect(api.calls).toHaveLength(0)
  })

  it('сообщает об отсутствии записи и о выполняющемся запуске', () => {
    const { rerender } = render(view(reportOf([])))
    expect(screen.getByText(/^Записи нет\. Файл не сохранён/)).toBeInTheDocument()
    const active: Run = { ...run, status: 'running' }
    rerender(view(reportOf([], { attempts: [] }), active))
    expect(screen.getByText(/Запуск ещё выполняется/)).toBeInTheDocument()
    rerender(view(reportOf([], { attempts: [{ ...attempts[0], status: 'running', result: null }] }), active))
    expect(screen.getByText(/Попытка ещё выполняется/)).toBeInTheDocument()
  })

  it('повторяет загрузку после ошибки', async () => {
    api.on(path('v1'), () => apiError(500, 'internal_error', 'Ошибка сервера.'))
    const user = userEvent.setup()
    render(view(reportOf([file('v1', 'b1', { title: 'Тест' })])))
    expect(await screen.findByRole('alert')).toHaveTextContent('Ошибка сервера.')
    expect(onStale).toHaveBeenCalledTimes(1)
    serve('v1')
    await user.click(screen.getByRole('button', { name: 'Повторить загрузку' }))
    expect(await screen.findByLabelText('Тест')).toBeInTheDocument()
  })

  it('после обновления отчёта сохраняет сценарий и вкладку и открывает выданный файл', async () => {
    serve('v1')
    const user = userEvent.setup()
    const { rerender } = render(view(reportOf([file('v1', 'a1', { status: 'pending' })])))
    await user.selectOptions(scenario(), 'smoke')
    expect(screen.getByText(/ожидает выдачи/)).toBeInTheDocument()
    rerender(view(reportOf([file('v1', 'a1', { title: 'Тест' })])))
    expect(await screen.findByLabelText('Тест')).toBeInTheDocument()
    await user.click(screen.getByRole('tab', { name: 'Трейс' }))
    rerender(view(reportOf([file('v1', 'a1')])))
    expect(scenario()).toHaveValue('smoke')
    expect(screen.getByRole('tab', { name: 'Трейс' })).toHaveAttribute('aria-selected', 'true')
  })

  it('не меняет открытое видео, когда другой сценарий завершается неуспешно', async () => {
    serve('v1')
    const active: Run = { ...run, status: 'running' }
    const { rerender } = render(view(reportOf([file('v1', 'a1', { title: 'Тест' })], { attempts: [attempts[0]] }), active))
    expect(await screen.findByLabelText('Тест')).toBeInTheDocument()
    rerender(view(reportOf([file('v1', 'a1', { title: 'Тест' })]), active))
    expect(scenario()).toHaveValue('smoke')
    expect(api.count(path('v1'))).toBe(1)
  })

  it('переключает вкладки стрелками, Home и End', async () => {
    const user = userEvent.setup()
    render(view(reportOf([])))
    const [video, trace] = screen.getAllByRole('tab')
    act(() => video.focus())
    for (const [key, target] of [['ArrowRight', trace], ['ArrowRight', video], ['ArrowLeft', trace], ['Home', video], ['End', trace]] as const) {
      await user.keyboard(`{${key}}`)
      expect(target).toHaveFocus()
      expect(target).toHaveAttribute('aria-selected', 'true')
      expect(screen.getByRole('tabpanel')).toHaveAccessibleName(target.textContent!)
    }
    expect(video).toHaveAttribute('tabindex', '-1')
  })

  it('загружает viewer только на вкладке «Трейс» и передаёт файл после сообщения своего iframe', async () => {
    serve('v1', 't1')
    const user = userEvent.setup()
    render(view(reportOf([file('v1', 'b1'), file('t1', 'b1', { kind: 'trace' })])))
    expect(screen.queryByTitle('Playwright Trace Viewer')).toBeNull()
    expect(api.count(path('t1'))).toBe(0)
    await user.click(screen.getByRole('tab', { name: 'Трейс' }))
    const frame = screen.getByTitle<HTMLIFrameElement>('Playwright Trace Viewer')
    expect(frame).toHaveAttribute('src', '/qa/trace/index.html')
    const post = vi.spyOn(frame.contentWindow!, 'postMessage').mockImplementation(() => undefined)
    const ready = (origin: string, source: Window | null) =>
      fireEvent(window, new MessageEvent('message', { data: { method: 'ready' }, origin, source }))
    ready('https://example.com', frame.contentWindow)
    ready(window.location.origin, window)
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)))
    expect(post).not.toHaveBeenCalled()
    ready(window.location.origin, frame.contentWindow)
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1))
    const [message, origin] = post.mock.calls[0] as unknown as [{ method: string; params: { trace: Blob } }, string]
    expect(message.method).toBe('load')
    expect(await message.params.trace.text()).toBe('t1')
    expect(origin).toBe(window.location.origin)
    expect(within(screen.getByRole('tabpanel')).queryByRole('status')).toBeNull()
  })
})
