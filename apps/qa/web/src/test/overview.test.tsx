import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { Overview, Run, Task } from '@/api/types'
import App from '@/App'
import { runPath } from '@/lib/history'
import { apiError, example, fakeApi, json, signedIn } from '@/test/fake-api'

const task = example<Task>('Task', 4)
const base = example<Run>('Run', 1)
const now = new Date('2026-12-18T12:00:00Z')
const setup = (runs: Run[], tasks: Task[] = [task]) => {
  vi.setSystemTime(now)
  const api = fakeApi()
  signedIn(api)
  api.on('GET /api/overview', example<Overview>('Overview'))
  api.on('GET /api/tasks', tasks)
  api.on('GET /api/runs', runs)
  api.on('GET /api/tasks/tsk_1', task)
  api.on('GET /api/runs?task_id=tsk_1', runs)
  return api
}

afterEach(() => {
  vi.restoreAllMocks()
  localStorage.clear()
})

describe('обзор проверок', () => {
  it('считает уникальные запуски, отделяет отмену и смену версии, сохраняет условия при выборе результата', async () => {
    const waiting = example<Run>('Run', 3)
    const cancelled = example<Run>('Run', 5)
    const blocked = { ...base, id: 'run_3', conclusion: 'blocked' as const, reasons: ['retry_missing'] }
    const stale = { ...base, id: 'run_4', conclusion: 'stale' as const }
    const passed = { ...base, id: 'run_5', conclusion: 'pass' as const }
    const runs = [base, base, { ...waiting, id: 'run_6' }, cancelled, blocked, stale, passed]
    const api = setup(runs)
    const user = userEvent.setup()
    render(<App />)
    const region = await screen.findByRole('region', { name: 'Последние запуски' })
    const list = within(region)
    const selector = (name: string) => list.getByRole('combobox', { name })
    const result = selector('Результат')
    const status = selector('Состояние запуска')
    expect(list.getByText('Показано 6 из 6')).toBeVisible()
    expect(list.getByText(/Загружено 6/)).toBeVisible()
    for (const text of ['Пройдено 1', 'Не пройдено 1', 'Отменено 1', 'Ожидается 1', 'Смена версии 1']) {
      expect(list.getByRole('button', { name: text })).toHaveAttribute('aria-pressed', 'false')
    }
    await user.selectOptions(status, 'waiting_environment')
    expect(list.getByText('Показано 1 из 1')).toBeVisible()
    expect(list.getByText('Ждёт доступа к stage')).toBeVisible()
    await user.selectOptions(result, 'none')
    expect(list.getByText('Совпадений нет')).toBeVisible()
    await user.selectOptions(status, 'cancelled')
    expect(list.getByText('Без результата')).toBeVisible()
    await user.selectOptions(selector('Период'), 'week')
    await user.selectOptions(selector('Среда'), 'demo-a')
    await user.selectOptions(status, 'finished')
    const control = list.getByRole('button', { name: /Нет заключения, 1/ })
    await user.click(control)
    expect(list.getByText('Показано 1 из 4')).toBeVisible()
    expect(control).toHaveAttribute('aria-pressed', 'true')
    expect(result).toHaveValue('blocked')
    expect(list.getByRole('link')).toHaveAttribute('href', runPath(blocked))
    await user.keyboard(' ')
    expect(control).toHaveAttribute('aria-pressed', 'false')
    expect(result).toHaveValue('')
    expect(status).toHaveValue('finished')
    expect(selector('Среда')).toHaveValue('demo-a')
    expect(selector('Период')).toHaveValue('week')
    expect(list.getAllByRole('link')).toHaveLength(4)
    await user.selectOptions(result, 'stale')
    expect(list.getByRole('link')).toHaveAttribute('href', runPath(stale))
    await user.click(list.getByRole('button', { name: 'Сбросить фильтры' }))
    expect(selector('Период')).toHaveFocus()
    expect(list.getAllByRole('link')).toHaveLength(6)
    expect(api.calls.some((item) => item.path.endsWith('/report'))).toBe(false)
  })

  it('даёт открыть проблемный запуск, сохраняет выбор при возврате и показывает старые записи', async () => {
    const old = { ...base, id: 'run_old', created_at: '2026-12-10T10:00:00Z' }
    setup([base, old])
    const user = userEvent.setup()
    render(<App />)
    const list = within(await screen.findByRole('region', { name: 'Последние запуски' }))
    await user.selectOptions(list.getByLabelText('Период'), 'all')
    expect(list.getByText('Показано 2 из 2')).toBeVisible()
    await user.click(screen.getByRole('link', { name: 'Разобрать расхождение' }))
    expect(await screen.findByRole('heading', { name: 'О проверке' })).toBeVisible()
    expect(window.location.hash).toBe(runPath(base))
    await user.click(screen.getByRole('link', { name: 'Все проверки' }))
    expect(await screen.findByRole('combobox', { name: 'Период' })).toHaveValue('all')
    expect(screen.getByText('Показано 2 из 2')).toBeVisible()
  })

  it('показывает ответственного за задачу без запуска и открывает её по названию', async () => {
    const pending = example<Task>('Task', 5)
    const api = setup([], [pending])
    api.on(`GET /api/tasks/${pending.id}`, pending)
    api.on(`GET /api/runs?task_id=${pending.id}`, [])
    const user = userEvent.setup()
    render(<App />)
    expect(await screen.findByText(/Нужен ответ автора · Автор задачи — Участник 1/)).toBeVisible()
    const history = within(screen.getByRole('region', { name: 'История задач' }))
    await user.click(history.getByRole('link', { name: pending.text! }))
    expect(await screen.findByLabelText('Ответ на вопрос')).toBeEnabled()
    expect(api.calls.every((request) => request.method === 'GET')).toBe(true)
  })

  it('отличает загрузку и ошибку от пустой выборки, восстанавливает список по запросу', async () => {
    const api = setup([base])
    let release!: () => void
    const pending = new Promise<void>((done) => { release = done })
    api.on('GET /api/runs', async () => {
      await pending
      return apiError(503, 'access_unavailable', 'История недоступна.')
    })
    const user = userEvent.setup()
    render(<App />)
    expect(await screen.findByText('Загрузка обзора…')).toBeVisible()
    expect(screen.queryByText('Запусков пока нет.')).toBeNull()
    release()
    expect(await screen.findByRole('alert')).toHaveTextContent('История недоступна.')
    expect(screen.queryByRole('group', { name: /Результаты за выбранный/ })).toBeNull()
    api.on('GET /api/runs', [base])
    await user.click(screen.getByRole('button', { name: 'Загрузить снова' }))
    expect(await screen.findByText('Показано 1 из 1')).toBeVisible()
  })

  it('показывает состояние среды, полные версии и фильтрует запуски по среде', async () => {
    const api = setup([base])
    const env = example<Overview>('Overview')
    env.environments[0].status = 'mismatch'
    env.environments[0].commit = 'c'.repeat(40)
    api.on('GET /api/overview', env)
    const user = userEvent.setup()
    render(<App />)
    const panel = within(await screen.findByRole('region', { name: 'Среды' }))
    await user.click(panel.getByRole('button', { name: /stage/ }))
    const dialog = within(screen.getByRole('dialog', { name: 'Среда stage' }))
    expect(dialog.getByText('b'.repeat(40))).toBeVisible()
    expect(dialog.getByText('c'.repeat(40))).toBeVisible()
    await user.click(dialog.getByRole('button', { name: /Показать запуски/ }))
    expect(screen.getByRole('combobox', { name: 'Среда' })).toHaveValue('stage')
    expect(screen.getByText('Совпадений нет')).toBeVisible()
  })

  it('при разрыве SSE сохраняет данные и блокирует отправку открытой формы до восстановления', async () => {
    const api = setup([base])
    const user = userEvent.setup()
    render(<App />)
    await user.click(await screen.findByRole('button', { name: 'Новая проверка' }))
    let release!: () => void
    const gate = new Promise<void>((done) => { release = done })
    api.on('GET /api/me', async () => { await gate; return json(200, example('Participant')) })
    api.stream('/api/events').end()
    expect(await screen.findByText(/Данные могут устареть/)).toBeVisible()
    expect(screen.getByText('Показано 1 из 1')).toBeVisible()
    expect(screen.getByRole('button', { name: 'Поставить задачу' })).toBeDisabled()
    release()
    await waitFor(() => expect(screen.getByRole('button', { name: 'Поставить задачу' })).toBeEnabled())
  })
})

describe('шапка', () => {
  it('следит за системной темой, запоминает выбор и работает при запрете хранилища', async () => {
    const query = Object.assign(new EventTarget(), { matches: false })
    vi.stubGlobal('matchMedia', () => query)
    setup([])
    const user = userEvent.setup()
    const view = render(<App />)
    expect(await screen.findByRole('button', { name: 'Системная тема' })).toHaveAttribute('aria-pressed', 'true')
    act(() => { query.matches = true; query.dispatchEvent(new Event('change')) })
    expect(document.documentElement).toHaveClass('dark')
    await user.click(screen.getByRole('button', { name: 'Светлая тема' }))
    expect(document.documentElement).not.toHaveClass('dark')
    expect(localStorage.getItem('vibe-qa-theme')).toBe('light')
    view.unmount()
    const second = render(<App />)
    expect(await screen.findByRole('button', { name: 'Светлая тема' })).toHaveAttribute('aria-pressed', 'true')
    second.unmount()
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => { throw new Error('denied') })
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('denied') })
    render(<App />)
    await user.click(await screen.findByRole('button', { name: 'Светлая тема' }))
    expect(document.documentElement).not.toHaveClass('dark')
    await user.click(screen.getByRole('button', { name: 'Тёмная тема' }))
    expect(document.documentElement).toHaveClass('dark')
  })

  it('выходит через профиль и сбрасывает данные сеанса', async () => {
    const api = setup([base])
    api.on('DELETE /api/session', () => new Response(null, { status: 204 }))
    const user = userEvent.setup()
    render(<App />)
    await user.click(await screen.findByRole('button', { name: /Участник 1. Профиль/ }))
    await user.click(screen.getByRole('button', { name: 'Выйти' }))
    expect(await screen.findByLabelText('Логин')).toBeVisible()
    expect(api.count('DELETE /api/session')).toBe(1)
    expect(screen.queryByText('Показано 1 из 1')).toBeNull()
  })
})
