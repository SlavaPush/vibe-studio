import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import App from '@/App'
import type { Overview, Plan, Run, Task } from '@/api/types'
import { buildPath, runPath, taskPath } from '@/lib/history'
import { POLL_MS } from '@/lib/use-live'
import { apiError, example, fakeApi, json, signedIn } from '@/test/fake-api'

const submit = 'POST /api/tasks'
const accept = 'Принять новую цель'
const poll = () => act(async () => { await vi.advanceTimersByTimeAsync(POLL_MS) })

function setup() {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
  const api = fakeApi()
  signedIn(api)
  const overview = example<Overview>('Overview')
  api.on('GET /api/overview', overview)
  api.on('GET /api/tasks', [])
  api.on('GET /api/runs', [])
  api.on(submit, () => apiError(409, 'version_mismatch', 'Обновите данные.'))
  return { api, overview, user: userEvent.setup() }
}

async function open() {
  const context = setup()
  render(<App />)
  await context.user.click(await screen.findByRole('button', { name: 'Новая проверка' }))
  const text = within(screen.getByRole('region', { name: 'Новая задача по тексту' }))
  const saved = within(screen.getByRole('region', { name: 'Запустить сохранённый сценарий' }))
  return { ...context, text, saved }
}

describe('цель проверки', () => {
  it.each(['черновик', 'запрос без ответа'])('сохраняет %s при возврате с неверной ссылки на сборку', async (state) => {
    window.location.hash = buildPath('b'.repeat(40))
    const { api, overview, user, text, saved } = await open()
    await user.selectOptions(text.getByLabelText('Среда задачи'), 'stage')
    await user.type(text.getByLabelText('Текст задачи'), 'Проверить модель')
    await user.selectOptions(saved.getByLabelText('Среда сценария'), 'demo-a')
    await user.selectOptions(saved.getByLabelText('Сценарий'), 'smoke')
    const sent = state === 'запрос без ответа'
    if (sent) {
      api.on(submit, () => { throw new TypeError('Failed to fetch') })
      await user.click(text.getByRole('button', { name: 'Поставить задачу' }))
      const retry = await text.findByRole('button', { name: 'Повторить запрос' })
      await user.tab()
      expect(retry).toHaveFocus()
    } else {
      await user.click(screen.getByRole('button', { name: 'Закрыть' }))
    }
    window.location.hash = '#/?sha=2a3ef62'
    expect(await screen.findByRole('heading', { name: 'Некорректная ссылка на сборку' })).toHaveFocus()
    expect(screen.queryByRole('dialog')).toBeNull()
    overview.environments[0].target!.version_no++
    await poll()
    window.history.back()
    await user.click(await screen.findByRole('button', { name: 'Новая проверка' }))
    expect(screen.getByLabelText('Текст задачи')).toHaveValue('Проверить модель')
    expect(screen.getByLabelText('Среда задачи')).toHaveValue('stage')
    expect(screen.getByLabelText('Среда сценария')).toHaveValue('demo-a')
    expect(screen.getByLabelText('Сценарий')).toHaveValue('smoke')
    expect(text.getByText('Сейчас').parentElement).toHaveTextContent('stage · версия 3')
    expect(screen.getByRole('button', { name: 'Поставить задачу' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Запустить проверку' })).toBeEnabled()
    if (sent) {
      expect(screen.getByText('В запросе').parentElement).toHaveTextContent('stage · версия 2')
      expect(screen.getByLabelText('Текст задачи')).toBeDisabled()
      const [body] = api.bodies(submit)
      await user.click(screen.getByRole('button', { name: 'Повторить запрос' }))
      expect(api.bodies(submit)).toEqual([body, body])
    } else {
      await user.click(screen.getByRole('button', { name: accept }))
      expect(screen.getByRole('button', { name: 'Поставить задачу' })).toBeEnabled()
      expect(api.count(submit)).toBe(0)
    }
  })

  it('отделяет выбор форм и не отправляет другую версию после нескольких обновлений', async () => {
    const { api, overview, user, text, saved } = await open()
    const field = text.getByLabelText('Текст задачи')
    const button = text.getByRole('button', { name: 'Поставить задачу' })
    const stage = overview.environments[0]
    await user.selectOptions(text.getByLabelText('Среда задачи'), 'stage')
    await user.selectOptions(saved.getByLabelText('Среда сценария'), 'demo-a')
    await user.selectOptions(saved.getByLabelText('Сценарий'), 'smoke')
    await user.type(field, 'Проверить модель')
    stage.target!.version_no++
    await poll()
    const alert = text.getByRole('alert')
    expect(alert).toHaveTextContent('Было stage · версия 2')
    expect(alert).toHaveTextContent('Сейчас stage · версия 3')
    expect(field).toHaveFocus()
    expect(saved.queryByRole('alert')).toBeNull()
    expect(button).toBeDisabled()
    await user.click(button)
    fireEvent.submit(button.closest('form')!)
    expect(api.count(submit)).toBe(0)
    stage.target!.version_no++
    await poll()
    expect(alert).toHaveTextContent('Сейчас stage · версия 4')
    await user.click(text.getByRole('button', { name: accept }))
    await user.keyboard('{Enter}')
    expect(api.count(submit)).toBe(0)
    expect(button).toBeEnabled()
    stage.commit = stage.target!.commit_sha = 'b'.repeat(39) + 'a'
    await poll()
    expect(text.getByRole('alert')).toHaveTextContent(stage.commit)
    expect(button).toBeDisabled()
    await user.click(text.getByRole('button', { name: accept }))
    expect(field).toHaveValue('Проверить модель')
    await user.click(button)
    expect(api.bodies(submit)).toEqual([expect.objectContaining({
      kind: 'text', text: 'Проверить модель', environment: 'stage', version_no: 4,
    })])
  })

  it('смена среды и выбор образца не принимают новую редакцию сохранённого теста', async () => {
    const { api, overview, user, text, saved } = await open()
    const field = saved.getByLabelText('Среда сценария')
    const button = saved.getByRole('button', { name: 'Запустить проверку' })
    await user.selectOptions(field, 'stage')
    await user.selectOptions(saved.getByLabelText('Сценарий'), 'smoke')
    const sha = overview.saved[0].test_sha
    overview.saved[0].test_sha = 'c'.repeat(39) + 'b'
    await poll()
    await user.click(text.getByText('Образцы задач'))
    await user.click(text.getByRole('button', { name: 'Проверь сохранение модели (demo-a)' }))
    expect(field).toHaveValue('stage')
    expect(saved.getByRole('alert')).toHaveTextContent(sha)
    expect(saved.getByRole('alert')).toHaveTextContent(overview.saved[0].test_sha)
    await user.selectOptions(field, 'demo-a')
    expect(button).toBeDisabled()
    fireEvent.submit(button.closest('form')!)
    expect(api.count(submit)).toBe(0)
    await user.click(saved.getByRole('button', { name: accept }))
    overview.saved[0].test_sha = 'a'.repeat(40)
    await poll()
    expect(button).toBeDisabled()
    await user.click(saved.getByRole('button', { name: accept }))
    await user.click(button)
    expect(api.bodies(submit)).toEqual([expect.objectContaining({
      kind: 'saved', environment: 'demo-a', version_no: 1, scenario_id: 'smoke', test_sha: overview.saved[0].test_sha,
    })])
  })

  it('при потере среды, сценария и связи снимает подтверждение, сохраняет выбор и текст', async () => {
    const { api, overview, user, text, saved } = await open()
    const button = saved.getByRole('button', { name: 'Запустить проверку' })
    await user.selectOptions(text.getByLabelText('Среда задачи'), 'stage')
    await user.type(text.getByLabelText('Текст задачи'), 'Черновик')
    await user.selectOptions(saved.getByLabelText('Среда сценария'), 'stage')
    await user.selectOptions(saved.getByLabelText('Сценарий'), 'smoke')
    const [stage] = overview.environments.splice(0, 1)
    const [scenario] = overview.saved.splice(0, 1)
    await poll()
    expect(text.getByRole('alert')).toHaveTextContent('сборка недоступна')
    expect(saved.getByRole('alert')).toHaveTextContent('тест недоступен')
    expect(saved.queryByRole('button', { name: accept })).toBeNull()
    expect(button).toBeDisabled()
    overview.environments.unshift(stage)
    overview.saved.push(scenario)
    await poll()
    expect(button).toBeDisabled()
    await user.click(saved.getByRole('button', { name: accept }))
    expect(button).toBeEnabled()
    stage.status = 'unavailable'
    await poll()
    expect(button).toBeDisabled()
    expect(saved.queryByRole('button', { name: accept })).toBeNull()
    stage.status = 'ready'
    await poll()
    await user.click(saved.getByRole('button', { name: accept }))
    api.on('GET /api/overview', () => apiError(503, 'access_unavailable', 'Нет данных'))
    await poll()
    expect(button).toBeDisabled()
    api.on('GET /api/overview', overview)
    await poll()
    expect(button).toBeDisabled()
    expect(text.getByLabelText('Текст задачи')).toHaveValue('Черновик')
    expect(saved.getByLabelText('Сценарий')).toHaveValue('smoke')
    expect(api.count(submit)).toBe(0)
  })

  it('при потерянном ответе повторяет исходное тело с тем же ключом после смены теста', async () => {
    const { api, overview, user, saved } = await open()
    api.on(submit, () => { throw new TypeError('Failed to fetch') })
    await user.selectOptions(saved.getByLabelText('Среда сценария'), 'stage')
    await user.selectOptions(saved.getByLabelText('Сценарий'), 'smoke')
    await user.click(saved.getByRole('button', { name: 'Запустить проверку' }))
    const retry = await saved.findByRole('button', { name: 'Повторить запрос' })
    const [body] = api.bodies(submit)
    overview.saved = []
    overview.environments[0].target!.version_no++
    await poll()
    expect(saved.getByText('В запросе')).toBeVisible()
    expect(saved.queryByRole('button', { name: accept })).toBeNull()
    await user.click(retry)
    expect(api.bodies(submit)).toEqual([body, body])
  })

  it('при задержке ответа повторный Enter не создаёт вторую задачу по тексту', async () => {
    const { api, overview, user, text } = await open()
    let release!: (reply: Response) => void
    const request = new Promise<Response>((resolve) => { release = resolve })
    api.on(submit, () => request)
    await user.selectOptions(text.getByLabelText('Среда задачи'), 'stage')
    await user.type(text.getByLabelText('Текст задачи'), 'Проверить тему')
    text.getByRole('button', { name: 'Поставить задачу' }).focus()
    await user.keyboard('{Enter}{Enter}')
    overview.environments[0].target!.version_no++
    await poll()
    expect(text.getByLabelText('Текст задачи')).toBeDisabled()
    expect(text.queryByRole('button', { name: accept })).toBeNull()
    expect(api.count(submit)).toBe(1)
    release(apiError(409, 'version_mismatch', 'Обновите данные.'))
    await text.findByRole('button', { name: 'Обновить данные' })
    expect(text.getByRole('button', { name: 'Поставить задачу' })).toBeDisabled()
    expect(text.getByLabelText('Текст задачи')).toHaveValue('Проверить тему')
  })

  it('различает первый запуск и повтор, блокирует смену сборки перед новым запуском', async () => {
    const { api, overview, user } = setup()
    const task = example<Task>('Task', 4)
    const source = example<Run>('Run', 1)
    const repeat = example<Run>('Run', 2)
    const path = `POST /api/runs/${source.id}/repeat`
    const runs = [source]
    window.location.hash = taskPath(task.id)
    api.on(`GET /api/tasks/${task.id}`, task)
    api.on(`GET /api/runs?task_id=${task.id}`, runs)
    api.on(path, () => {
      if (api.count(path) === 1) throw new TypeError('Failed to fetch')
      runs.unshift(repeat)
      return json(201, repeat)
    })
    render(<App />)
    const start = await screen.findByRole('link', { name: 'Открыть запуск' })
    expect(start).toHaveAttribute('href', runPath(source))
    await user.click(start)
    await user.click(await screen.findByRole('button', { name: /[Нн]овый запуск/ }))
    const scope = within(screen.getByRole('dialog', { name: 'Новый запуск' }))
    const button = scope.getByRole('button', { name: 'Создать новый запуск' })
    await user.selectOptions(scope.getByRole('combobox'), 'stage')
    overview.environments[0].target!.version_no++
    await poll()
    expect(button).toBeDisabled()
    fireEvent.submit(button.closest('form')!)
    await user.click(scope.getByRole('button', { name: accept }))
    expect(api.count(path)).toBe(0)
    await user.click(button)
    const retry = await scope.findByRole('button', { name: 'Повторить запрос' })
    overview.environments[0].target!.version_no++
    await poll()
    expect(scope.queryByRole('button', { name: accept })).toBeNull()
    await user.click(retry)
    await waitFor(() => expect(window.location.hash).toBe(runPath(repeat)))
    const [first, second] = api.bodies(path)
    expect(api.count(path)).toBe(2)
    expect(second).toEqual(first)
    expect(second).toMatchObject({ environment: 'stage', version_no: 3, expected_version: source.version })
    await user.click(await screen.findByRole('link', { name: /Исходный запуск/ }))
    await waitFor(() => expect(window.location.hash).toBe(runPath(source)))
  })
})

describe('от плана к запуску', () => {
  function planning() {
    const { api, user } = setup()
    const task = example<Task>('Task', 2)
    const plan = example<Plan>('Plan')
    const run = example<Run>('Run')
    const decision = `POST /api/tasks/${task.id}/decisions`
    const taskRoute = `GET /api/tasks/${task.id}`
    const runsRoute = `GET /api/runs?task_id=${task.id}`
    window.location.hash = taskPath(task.id)
    api.on(taskRoute, task)
    api.on(runsRoute, [])
    api.on(`${taskRoute}/plans`, [plan])
    return { api, user, task, run, decision, taskRoute, runsRoute }
  }

  it('после подтверждения фокус в карточке, новый запуск не меняет точку чтения', async () => {
    const { api, user, run, decision, taskRoute, runsRoute } = planning()
    const generating = example<Task>('Task', 3)
    api.on(decision, () => {
      api.on(taskRoute, generating)
      return json(200, generating)
    })
    render(<App />)
    const approve = await screen.findByRole('button', { name: 'Подтвердить план версии 1' })
    approve.focus()
    await user.keyboard('{Enter}')
    const heading = await screen.findByRole('heading', { name: /^Создание теста/ })
    expect(heading).toHaveFocus()
    expect(screen.queryByRole('link', { name: 'Открыть запуск' })).toBeNull()
    await user.tab()
    const selected = document.activeElement
    expect(selected).toHaveTextContent('Идентификатор задачи')
    api.on(taskRoute, example<Task>('Task', 4))
    await poll()
    expect(screen.queryByRole('link', { name: 'Открыть запуск' })).toBeNull()
    api.on(runsRoute, [run])
    await poll()
    expect(document.activeElement).toBe(selected)
    const link = screen.getByRole('link', { name: 'Открыть запуск' })
    expect(link.closest('section')).toBe(heading.closest('section'))
    expect(link).toHaveAttribute('href', runPath(run))
    expect(heading.closest('section')).toHaveTextContent('Первый запуск · В очереди')
    expect(heading.closest('section')).toHaveTextContent('Результат · Ожидается')
    expect(api.count(decision)).toBe(1)
  })

  it('чужой план нельзя подтвердить с клавиатуры', async () => {
    const { api, user, task, decision } = planning()
    task.author = { id: 'prt_2', display_name: 'Участник 2' }
    render(<App />)
    const approve = await screen.findByRole('button', { name: 'Подтвердить план версии 1' })
    expect(approve).toBeDisabled()
    expect(approve).toHaveAccessibleDescription(/только автор, Участник 2/)
    await user.click(approve)
    expect(api.count(decision)).toBe(0)
  })
})
