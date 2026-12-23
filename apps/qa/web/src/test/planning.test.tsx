import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it } from 'vitest'
import type { Overview, Participant, Plan, Task } from '@/api/types'
import App from '@/App'
import { apiError, example, examples, fakeApi, json, signedIn, type FakeApi } from '@/test/fake-api'

const participant2: Participant = { id: 'prt_2', display_name: 'Участник 2', expires_at: '2026-12-25T09:59:00Z' }
const waiting = () => example<Task>('Task', 5)
const proposed = () => ({ ...example<Task>('Task', 6), status: 'awaiting_approval', step: null, plan_version: 2, version: 4 }) as Task

function card(api: FakeApi, task: Task, plans: Plan[] = []) {
  window.location.hash = `#/tasks/${task.id}`
  api.on(`GET /api/tasks/${task.id}`, task)
  api.on(`GET /api/tasks/${task.id}/plans`, plans)
  api.on(`GET /api/runs?task_id=${task.id}`, [])
  api.on('GET /api/overview', example<Overview>('Overview'))
}

describe('задача по тексту', () => {
  it('образец заполняет форму, текст можно изменить, тело запроса совпадает с контрактом', async () => {
    window.location.hash = ''
    const api = fakeApi()
    signedIn(api)
    api.on('GET /api/overview', example<Overview>('Overview'))
    api.on('GET /api/tasks', [])
    api.on('GET /api/runs', [])
    const created = example<Task>('Task', 1)
    api.on('POST /api/tasks', () => json(201, created))
    api.on(`GET /api/tasks/${created.id}`, created)
    api.on(`GET /api/runs?task_id=${created.id}`, [])
    const user = userEvent.setup()
    render(<App />)
    await user.click(await screen.findByRole('button', { name: 'Новая проверка' }))
    expect(await screen.findByText(/Осталось задач по тексту на сутки UTC: у вас 3, всего 12\. Сброс: 19\.12/)).toBeInTheDocument()
    await user.click(screen.getByText('Образцы задач'))
    await user.click(screen.getByRole('button', { name: 'Проверь сохранение модели (prod)' }))
    const field = screen.getByLabelText('Текст задачи')
    expect(field).toHaveValue('Проверь сохранение модели')
    expect(field).toHaveFocus()
    expect(screen.getByLabelText('Среда задачи')).toHaveValue('prod')
    await user.type(field, ' после обновления')
    await user.click(screen.getByRole('button', { name: 'Поставить задачу' }))
    expect(await screen.findByRole('heading', { level: 1, name: created.text! })).toBeInTheDocument()
    expect(window.location.hash).toBe(`#/tasks/${created.id}`)
    const [body] = api.bodies('POST /api/tasks') as Record<string, unknown>[]
    expect(body).toEqual({
      kind: 'text', environment: 'prod', version_no: 1, text: 'Проверь сохранение модели после обновления',
      idempotency_key: body.idempotency_key,
    })
  })

  it('нулевой остаток отличается от неизвестного, ошибка квоты не стирает текст', async () => {
    window.location.hash = ''
    const api = fakeApi()
    signedIn(api)
    const overview = example<Overview>('Overview')
    overview.limits = { ...overview.limits!, tasks: { participant_remaining: 0, total_remaining: 4 } }
    api.on('GET /api/overview', overview)
    api.on('GET /api/tasks', [])
    api.on('GET /api/runs', [])
    api.on('POST /api/tasks', () =>
      apiError(429, 'quota_exceeded', 'Достигнут суточный предел задач или запусков.', { 'Retry-After': '60' }),
    )
    const user = userEvent.setup()
    render(<App />)
    await user.click(await screen.findByRole('button', { name: 'Новая проверка' }))
    expect(await screen.findByText(/Осталось задач по тексту на сутки UTC: у вас 0, всего 4/)).toBeInTheDocument()
    expect(screen.queryByText(/неизвестен/)).not.toBeInTheDocument()
    await user.selectOptions(screen.getByLabelText('Среда задачи'), 'stage')
    await user.type(screen.getByLabelText('Текст задачи'), 'Проверь тему')
    await user.click(screen.getByRole('button', { name: 'Поставить задачу' }))
    expect(await screen.findByText(/Достигнут суточный предел/)).toBeInTheDocument()
    expect(screen.getByLabelText('Текст задачи')).toHaveValue('Проверь тему')
  })

  it('вопрос с вариантами, ответ автора и подсказка другому участнику', async () => {
    const api = fakeApi()
    signedIn(api)
    const task = waiting()
    card(api, task)
    const answered = example<Task>('Task', 6)
    api.on(`POST /api/tasks/${task.id}/decisions`, () => {
      api.on(`GET /api/tasks/${task.id}`, answered)
      return json(200, answered)
    })
    const user = userEvent.setup()
    const view = render(<App />)
    expect(await screen.findByText(/После какого действия проверять выбранную модель\?/)).toBeInTheDocument()
    expect(screen.getByText(/- После выхода и входа другого пользователя/)).toBeInTheDocument()
    expect(screen.getByText(/Качество и содержание ответов чата не оцениваются/)).toBeInTheDocument()
    await user.type(screen.getByLabelText('Ответ на вопрос'), 'После обновления той же вкладки.')
    await user.click(screen.getByRole('button', { name: 'Отправить ответ' }))
    expect(await screen.findByText('Ответ отправлен. План составляется заново.')).toBeInTheDocument()
    const [body] = api.bodies(`POST /api/tasks/${task.id}/decisions`) as Record<string, unknown>[]
    expect(body).toEqual({
      action: 'answer', expected_version: 2, text: 'После обновления той же вкладки.', idempotency_key: body.idempotency_key,
    })
    const entry = (await screen.findByText(/Ответ, Участник 1, .*: После обновления той же вкладки\./)).closest('li')!
    expect(within(entry).getByText('Вопрос, на который дан ответ')).toBeInTheDocument()
    expect(entry).toHaveTextContent('После какого действия проверять выбранную модель?')
    expect(screen.getByText('План составляется.')).toBeInTheDocument()
    view.unmount()

    const other = fakeApi()
    signedIn(other, participant2)
    card(other, task)
    render(<App />)
    const field = await screen.findByLabelText('Ответ на вопрос')
    expect(field).toBeDisabled()
    expect(screen.getByText(/Отвечать, менять, подтверждать план и повторять шаг может только автор, Участник 1\./)).toBeInTheDocument()
  })

  it('план показывает версии, критерии, причины выбора, отсутствие тестов и оговорку, подтверждение и правка', async () => {
    const api = fakeApi()
    signedIn(api)
    const task = proposed()
    const plan = example<Plan>('Plan', 1)
    const older = { ...example<Plan>('Plan', 0), task_id: task.id, status: 'superseded' } as Plan
    card(api, task, [older, plan])
    let answer = () => apiError(409, 'version_mismatch', 'Версия изменилась. Обновите данные и примите решение заново.')
    api.on(`POST /api/tasks/${task.id}/decisions`, () => answer())
    const user = userEvent.setup()
    const view = render(<App />)
    const section = await screen.findByRole('region', { name: 'План, версия 2' })
    const scope = within(section)
    expect(scope.getByText('Ждёт подтверждения')).toBeInTheDocument()
    expect(scope.getByText(/c1: После обновления той же вкладки выбранная модель сохраняется\./)).toBeInTheDocument()
    expect(scope.getByText('ответ автора')).toBeInTheDocument()
    expect(scope.getByText('неизвестен, выполняется весь постоянный набор')).toBeInTheDocument()
    const required = scope.getByRole('table', { name: 'Обязательные сценарии' })
    const reload = within(required).getByRole('row', { name: /model-reload/ })
    expect(reload).toHaveTextContent('Сценарий задачи.')
    expect(reload).toHaveTextContent('теста нет')
    expect(reload).toHaveTextContent('да')
    expect(within(required).getAllByText(/diff неизвестен, базового commit нет в локальной копии/)).toHaveLength(4)
    const excluded = scope.getByRole('table', { name: 'Исключённые сценарии' })
    expect(within(excluded).getByRole('row', { name: /chat-reply/ })).toHaveTextContent('Запускается только по отдельной задаче')
    expect(scope.getByRole('note')).toHaveTextContent('Качество ответов не проверялось')
    expect(screen.getByText('Показать версии: 1')).toBeInTheDocument()
    expect(within(screen.getByRole('region', { name: 'Прежний план, версия 1' })).getByText('Заменён')).toBeInTheDocument()
    await user.click(scope.getByRole('button', { name: 'Подтвердить план версии 2' }))
    expect(await scope.findByRole('button', { name: 'Обновить данные' })).toBeInTheDocument()
    answer = () => json(200, { ...task, status: 'generating', step: 'research', version: 5 })
    await user.click(scope.getByRole('button', { name: 'Обновить данные' }))
    await user.click(scope.getByRole('button', { name: 'Подтвердить план версии 2' }))
    expect(await screen.findByText('План версии 2 подтверждён.')).toBeInTheDocument()
    await user.type(scope.getByLabelText('Изменить план'), 'Проверить и выход')
    await user.click(scope.getByRole('button', { name: 'Изменить план' }))
    await waitFor(() => expect(api.bodies(`POST /api/tasks/${task.id}/decisions`)).toHaveLength(3))
    const [first, second, third] = api.bodies(`POST /api/tasks/${task.id}/decisions`) as Record<string, unknown>[]
    expect(first).toMatchObject({ action: 'approve', expected_version: 4, plan_version: 2 })
    expect(second).toMatchObject({ action: 'approve', expected_version: 4, plan_version: 2 })
    expect(second.idempotency_key).not.toBe(first.idempotency_key)
    expect(third).toEqual({
      action: 'revise', expected_version: 4, plan_version: 2, text: 'Проверить и выход', idempotency_key: third.idempotency_key,
    })
    view.unmount()
    render(<App />)
    expect(await screen.findByRole('region', { name: 'План, версия 2' })).toBeInTheDocument()
  })

  it('ошибка шага показывает причину и повтор только для автора', async () => {
    const api = fakeApi()
    signedIn(api)
    const task = { ...waiting(), status: 'failed', step: 'plan', question: null, reason: 'commit_missing', version: 3 } as Task
    card(api, task)
    api.on(`POST /api/tasks/${task.id}/decisions`, () => json(200, { ...task, status: 'planning', reason: null, version: 4 }))
    const user = userEvent.setup()
    render(<App />)
    expect(await screen.findByText('нужного commit нет в локальной копии репозитория чата')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Повторить шаг' }))
    expect(await screen.findByText('Шаг будет выполнен заново.')).toBeInTheDocument()
    const [body] = api.bodies(`POST /api/tasks/${task.id}/decisions`) as Record<string, unknown>[]
    expect(body).toEqual({ action: 'retry', expected_version: 3, idempotency_key: body.idempotency_key })
  })

  it('после internal_error показывает сверку, когда исход обращения признан неизвестным', async () => {
    const api = fakeApi()
    signedIn(api)
    const task = { ...waiting(), status: 'failed', step: 'plan', question: null, reason: 'internal_error', version: 3 } as Task
    card(api, task)
    render(<App />)
    expect(await screen.findByText('внутренняя ошибка обработчика')).toBeInTheDocument()
    expect(screen.getByText('Повторить шаг')).toBeInTheDocument()
    api.on(`GET /api/tasks/${task.id}`, { ...task, reason: 'outcome_unknown', version: 4 })
    const event = {
      ...examples['Event[]'][0][0], event_id: 900, task_id: task.id, type: 'task_changed', object_id: task.id,
      status: 'failed', actor: null, detail: 'outcome_unknown',
    }
    await act(async () => { api.stream(`/api/tasks/${task.id}/events`).send(event) })
    expect(await screen.findByText('Сверить обращение')).toBeInTheDocument()
    expect(screen.queryByText('Повторить шаг')).not.toBeInTheDocument()
  })

  it('неизвестный исход сначала требует сверки, затем разрешает повтор', async () => {
    const api = fakeApi()
    signedIn(api)
    const task = { ...waiting(), status: 'failed', step: 'plan', question: null, reason: 'outcome_unknown', version: 3 } as Task
    const checked = { ...task, reason: 'outcome_reconciled', version: 4 } as Task
    card(api, task)
    const path = `POST /api/tasks/${task.id}/decisions` as const
    api.on(path, () => apiError(409, 'call_in_progress', 'Обращение ещё может выполняться.'))
    const user = userEvent.setup()
    render(<App />)
    await user.click(await screen.findByText('Сверить обращение'))
    expect(await screen.findByText(/Обращение ещё может выполняться/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Повторить шаг' })).not.toBeInTheDocument()
    api.on(path, () => {
      api.on(`GET /api/tasks/${task.id}`, checked)
      return json(200, checked)
    })
    await user.click(screen.getByRole('button', { name: 'Повторить запрос' }))
    expect(await screen.findByText('Сверка завершена. Шаг можно повторить.')).toBeInTheDocument()
    expect(await screen.findByText('Повторить шаг')).toBeInTheDocument()
    expect(screen.queryByText('Сверить обращение')).not.toBeInTheDocument()
    const [first, second] = api.bodies(path) as Record<string, unknown>[]
    expect(first).toEqual({ action: 'reconcile', expected_version: 3, idempotency_key: first.idempotency_key })
    expect(second).toEqual(first)
  })
})
