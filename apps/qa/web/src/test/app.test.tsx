import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it } from 'vitest'
import type { Overview, Participant, QaEvent, Run, Task } from '@/api/types'
import App, { SESSION_EXPIRED } from '@/App'
import { LOST_MESSAGE } from '@/lib/use-action'
import { apiError, example, examples, fakeApi, json, signedIn, unauthorized, type FakeApi } from '@/test/fake-api'

const runExample = (id: string, status: Run['status']) =>
  structuredClone((examples.Run as Run[]).find((run) => run.id === id && run.status === status)!)
const errorExample = (status: number, code: string) => json(status, examples.ApiError.find((item) => item.code === code))
const participant2: Participant = { id: 'prt_2', display_name: 'Участник 2', expires_at: '2026-12-25T09:59:00Z' }
const TASK_EVENTS = '/api/tasks/tsk_1/events'

function dashboard(api: FakeApi, data: { tasks?: Task[]; runs?: Run[]; overview?: Overview } = {}) {
  api.on('GET /api/overview', data.overview ?? example<Overview>('Overview'))
  api.on('GET /api/tasks', data.tasks ?? [])
  api.on('GET /api/runs', data.runs ?? [])
}

function card(api: FakeApi, runs: Run[], task = example<Task>('Task', 4)) {
  window.location.hash = `#/tasks/${task.id}`
  api.on(`GET /api/tasks/${task.id}`, task)
  api.on(`GET /api/runs?task_id=${task.id}`, runs)
  api.on('GET /api/overview', example<Overview>('Overview'))
}

async function tabTo(user: ReturnType<typeof userEvent.setup>, element: HTMLElement) {
  for (let step = 0; step < 50 && document.activeElement !== element; step += 1) await user.tab()
  expect(element).toHaveFocus()
}

describe('вход', () => {
  it('отправляет логин и пароль без изменений и открывает обзор', async () => {
    const api = fakeApi()
    dashboard(api)
    let signed = false
    api.on('GET /api/me', () => (signed ? json(200, example('Participant')) : unauthorized()))
    api.on('POST /api/session', () => {
      signed = true
      return json(200, example('Participant'))
    })
    const user = userEvent.setup()
    render(<App />)
    await user.type(await screen.findByLabelText('Логин'), 'maria')
    await user.type(screen.getByLabelText('Пароль'), ' pass word ')
    await user.keyboard('{Enter}')
    expect(await screen.findByRole('heading', { level: 1, name: 'Проверки' })).toBeInTheDocument()
    expect(api.bodies('POST /api/session')).toEqual([{ login: 'maria', password: ' pass word ' }])
  })

  it('показывает отказ входа и паузу при 429', async () => {
    const api = fakeApi()
    api.on('GET /api/me', () => unauthorized())
    api.on('POST /api/session', () => apiError(401, 'invalid_credentials', 'Неверный логин или пароль.'))
    const user = userEvent.setup()
    render(<App />)
    await user.type(await screen.findByLabelText('Логин'), 'maria')
    await user.type(screen.getByLabelText('Пароль'), 'wrong')
    await user.click(screen.getByRole('button', { name: 'Войти' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('Неверный логин или пароль.')
    api.on('POST /api/session', () =>
      apiError(429, 'rate_limited', 'Слишком много попыток входа. Повторите позже.', { 'Retry-After': '30' }),
    )
    await user.click(screen.getByRole('button', { name: 'Войти' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('Повторить можно через 30 с.')
    expect(screen.getByRole('button', { name: 'Войти' })).toBeDisabled()
  })

  it('при 401 в работе открывает вход и сбрасывает данные', async () => {
    const api = fakeApi()
    signedIn(api)
    dashboard(api)
    api.on('GET /api/events', () => {
      api.on('GET /api/me', () => unauthorized())
      return unauthorized()
    })
    render(<App />)
    expect(await screen.findByLabelText('Логин')).toBeInTheDocument()
    expect(screen.getByRole('alert')).toHaveTextContent(SESSION_EXPIRED)
  })
})

describe('смена сеанса при восстановлении событий', () => {
  it('сбрасывает курсор карточки и проверяет право на отмену для нового участника', async () => {
    const api = fakeApi()
    signedIn(api, participant2)
    card(api, [{ ...runExample('run_2', 'running'), cancel: null }])
    window.location.hash = '#/tasks/tsk_1/runs/run_2'
    render(<App />)
    const cancel = { name: 'Отменить запуск' }
    expect(await screen.findByRole('button', cancel)).toBeEnabled()
    const stream = api.stream(TASK_EVENTS)
    await act(async () => { stream.send(examples['Event[]'][0][0]) })
    signedIn(api)
    stream.end()
    await waitFor(() => expect(api.streams(TASK_EVENTS)).toHaveLength(2))
    expect(api.requests(`GET ${TASK_EVENTS}`)[1].headers['Last-Event-ID']).toBeUndefined()
    expect(screen.getByRole('button', { name: /Участник 1. Профиль/ })).toBeVisible()
    expect(await screen.findByRole('button', cancel)).toBeDisabled()
    expect(screen.getByRole('button', cancel)).toHaveAccessibleDescription(/Участник 2/)
    expect(api.calls.every((request) => request.method === 'GET')).toBe(true)
  })

  it('после отмены запуска в отчёте поднимает страницу к сообщению и заголовку', async () => {
    const api = fakeApi()
    signedIn(api, participant2)
    const run = { ...runExample('run_2', 'running'), cancel: null }
    card(api, [run])
    api.on('POST /api/runs/run_2/cancel', { ...run, version: run.version + 1, cancel: { actor: participant2, at: run.created_at, reason: 'user_cancelled' } })
    window.location.hash = '#/tasks/tsk_1/runs/run_2'
    render(<App />)
    const user = userEvent.setup()
    const button = await screen.findByRole('button', { name: 'Отменить запуск' })
    document.documentElement.scrollTop = 900
    await user.click(button)
    expect(await screen.findByText('Отмена запуска принята.')).toBeVisible()
    expect(document.documentElement.scrollTop).toBe(0)
    expect(screen.getByRole('heading', { level: 1 })).toHaveFocus()
  })

  it.each([
    participant2,
    { ...example<Participant>('Participant'), expires_at: '2026-12-25T18:00:00Z' },
  ])('при смене сеанса на $id до $expires_at очищает форму, фильтры и неподтверждённую отправку', async (current) => {
    const api = fakeApi()
    signedIn(api)
    dashboard(api)
    api.on('POST /api/tasks', () => { throw new TypeError('Failed to fetch') })
    const user = userEvent.setup()
    render(<App />)
    await user.selectOptions(await screen.findByLabelText('Период'), 'week')
    await user.click(screen.getByRole('button', { name: 'Новая проверка' }))
    await user.selectOptions(screen.getByLabelText('Среда задачи'), 'stage')
    await user.type(screen.getByLabelText('Текст задачи'), 'Задача прежнего участника')
    await user.click(screen.getByRole('button', { name: 'Поставить задачу' }))
    expect(await screen.findByText(LOST_MESSAGE)).toBeVisible()
    signedIn(api, current)
    dashboard(api, { overview: { ...example<Overview>('Overview'), last_event_id: 90 } })
    api.stream('/api/events').end()
    await waitFor(() => expect(api.streams('/api/events')).toHaveLength(2))
    expect(api.requests('GET /api/events')[1].headers['Last-Event-ID']).toBe('90')
    expect(screen.getByRole('button', { name: current.display_name + '. Профиль' })).toBeVisible()
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(screen.getByLabelText('Период')).toHaveValue('day')
    await user.click(screen.getByRole('button', { name: 'Новая проверка' }))
    expect(screen.getByLabelText('Текст задачи')).toHaveValue('')
    expect(screen.getByLabelText('Среда задачи')).toHaveValue('')
    expect(screen.queryByText(LOST_MESSAGE)).toBeNull()
    expect(screen.queryByRole('button', { name: 'Повторить запрос' })).toBeNull()
    expect(api.count('POST /api/tasks')).toBe(1)
  })

  it('игнорирует поздний ответ на создание задачи из прежнего сеанса', async () => {
    const api = fakeApi()
    signedIn(api)
    dashboard(api)
    let release!: () => void
    const pending = new Promise<void>((done) => { release = done })
    api.on('POST /api/tasks', async () => {
      await pending
      return json(201, example<Task>('Task', 0))
    })
    const user = userEvent.setup()
    render(<App />)
    await user.click(await screen.findByRole('button', { name: 'Новая проверка' }))
    await user.selectOptions(screen.getByLabelText('Среда сценария'), 'stage')
    await user.selectOptions(screen.getByLabelText('Сценарий'), 'smoke')
    await user.click(screen.getByRole('button', { name: 'Запустить проверку' }))
    signedIn(api, participant2)
    api.stream('/api/events').end()
    await waitFor(() => expect(api.streams('/api/events')).toHaveLength(2))
    await act(async () => { release() })
    expect(window.location.hash).toBe('')
    expect(api.count('POST /api/tasks')).toBe(1)
    expect(screen.getByRole('button', { name: /Участник 2. Профиль/ })).toBeVisible()
  })
})

describe('обзор', () => {
  it('пустая история', async () => {
    const api = fakeApi()
    signedIn(api)
    dashboard(api)
    render(<App />)
    expect(await screen.findByText('Задач пока нет. Поставьте задачу по тексту или запустите сохранённый сценарий.')).toBeInTheDocument()
    expect(screen.getByText('Запусков пока нет.')).toBeInTheDocument()
  })

  it('показывает среды, исполнителя, очередь, держателя stage и лимиты', async () => {
    const api = fakeApi()
    signedIn(api)
    dashboard(api)
    render(<App />)
    const environments = await screen.findByRole('region', { name: 'Среды' })
    expect(within(environments).getByRole('button', { name: /^demo-a/ })).toHaveTextContent('Можно запускать')
    expect(within(environments).getByRole('button', { name: /^stage/ })).toHaveTextContent('Занят')
    expect(within(environments).getAllByText('bbbbbbb').length).toBeGreaterThan(0)
    expect(screen.getByText('Исполнитель свободен')).toBeInTheDocument()
    const queue = within(screen.getByRole('complementary', { name: 'Очередь' })).getAllByRole('listitem')
    expect(queue[0]).toHaveTextContent('Занимает stage · Откат FactoryОткат Factory rel_83Участник 1')
    expect(queue[1]).toHaveTextContent('1. Ждёт доступа к stage · ЗапускЗапуск run_9Участник 2')
    await userEvent.click(screen.getByText('Данные очереди'))
    expect(screen.getByText('Откат Factory rel_83, Участник 1')).toBeInTheDocument()
    expect(screen.getByText('Запуск run_9, Участник 2, ждёт доступа к stage')).toBeInTheDocument()
    await userEvent.click(screen.getByText('Доступные лимиты'))
    expect(screen.getByText('Задачи по тексту: у вас 3, всего 12.')).toBeInTheDocument()
  })

  it('неизвестные значения не показываются нулём, неготовая среда недоступна', async () => {
    const api = fakeApi()
    signedIn(api)
    const overview = example<Overview>('Overview')
    overview.limits = null
    overview.environments[0] = { ...overview.environments[0], commit: null, instance: null, checked_at: null, status: 'unavailable' }
    dashboard(api, { overview })
    render(<App />)
    expect(await screen.findByText('Данные о лимитах недоступны. Остаток неизвестен.')).toBeInTheDocument()
    expect(screen.getByText('Версия не подтверждена')).toBeInTheDocument()
    expect(screen.queryByText(/у вас 0/)).not.toBeInTheDocument()
    await userEvent.click(await screen.findByRole('button', { name: 'Новая проверка' }))
    expect(screen.getByText(/Остаток задач по тексту на сутки неизвестен/)).toBeInTheDocument()
    const stage = screen.getAllByRole('option', { name: /^stage:/ }) as HTMLOptionElement[]
    expect(stage).toHaveLength(2)
    for (const option of stage) expect(option.disabled).toBe(true)
    for (const option of screen.getAllByRole('option', { name: /^demo-a:/ })) expect(option).toBeEnabled()
  })

  it('ставит сохранённый сценарий с клавиатуры и открывает карточку', async () => {
    const api = fakeApi()
    signedIn(api)
    dashboard(api)
    const created = example<Task>('Task', 0)
    api.on('POST /api/tasks', () => json(201, created))
    api.on(`GET /api/tasks/${created.id}`, created)
    api.on(`GET /api/runs?task_id=${created.id}`, [])
    const user = userEvent.setup()
    render(<App />)
    const create = await screen.findByRole('button', { name: 'Новая проверка' })
    await tabTo(user, create)
    await user.keyboard('{Enter}')
    const environment = await screen.findByLabelText('Среда сценария')
    await tabTo(user, environment)
    await user.selectOptions(environment, 'stage')
    await user.tab()
    await user.selectOptions(screen.getByLabelText('Сценарий'), 'smoke')
    await tabTo(user, screen.getByRole('button', { name: 'Запустить проверку' }))
    await user.keyboard('{Enter}')
    expect(await screen.findByRole('heading', { level: 1, name: 'Экран входа, API и версия' })).toHaveFocus()
    expect(window.location.hash).toBe('#/tasks/tsk_8')
    const [body] = api.bodies('POST /api/tasks') as Record<string, unknown>[]
    const { idempotency_key: key, ...rest } = body
    const { idempotency_key: _, ...expected } = examples.CreateTask.find((item) => item.kind === 'saved')
    expect(rest).toEqual(expected)
    expect(typeof key).toBe('string')
  })

  it('после потери ответа повторяет постановку с тем же ключом', async () => {
    const api = fakeApi()
    signedIn(api)
    dashboard(api)
    let attempts = 0
    api.on('POST /api/tasks', () => {
      attempts += 1
      if (attempts === 1) throw new TypeError('Failed to fetch')
      return json(201, example<Task>('Task', 0))
    })
    const user = userEvent.setup()
    render(<App />)
    await user.click(await screen.findByRole('button', { name: 'Новая проверка' }))
    await user.selectOptions(await screen.findByLabelText('Среда сценария'), 'stage')
    await user.selectOptions(screen.getByLabelText('Сценарий'), 'smoke')
    await user.click(screen.getByRole('button', { name: 'Запустить проверку' }))
    expect(await screen.findByText(LOST_MESSAGE)).toBeInTheDocument()
    expect(screen.getByLabelText('Среда сценария')).toBeDisabled()
    await user.click(screen.getByRole('button', { name: 'Повторить запрос' }))
    await waitFor(() => expect(window.location.hash).toBe('#/tasks/tsk_8'))
    const [first, second] = api.bodies('POST /api/tasks')
    expect(second).toEqual(first)
  })
})

describe('карточка задачи', () => {
  it('показывает ожидание stage и причину', async () => {
    const api = fakeApi()
    signedIn(api)
    card(api, [runExample('run_2', 'waiting_environment'), runExample('run_1', 'finished')])
    render(<App />)
    expect(await screen.findByRole('heading', { name: 'Запуск run_2: Ждёт доступа к stage' })).toBeInTheDocument()
    expect(screen.getByText('Ждёт доступа к stage. Сейчас stage занят: Откат Factory rel_83, Участник 1.')).toBeInTheDocument()
    expect(screen.getByText('Участник 2', { selector: 'dd' })).toBeInTheDocument()
  })

  it('отмена чужого запуска отключена с объяснением', async () => {
    const api = fakeApi()
    signedIn(api)
    card(api, [runExample('run_2', 'waiting_environment')])
    render(<App />)
    const button = await screen.findByRole('button', { name: 'Отменить запуск run_2' })
    expect(button).toBeDisabled()
    expect(button).toHaveAccessibleDescription('Отменить запуск может только инициатор, Участник 2.')
  })

  it('показывает 403 forbidden_not_initiator и инициатора', async () => {
    const api = fakeApi()
    signedIn(api, participant2)
    card(api, [runExample('run_2', 'waiting_environment')])
    api.on('POST /api/runs/run_2/cancel', () => errorExample(403, 'forbidden_not_initiator'))
    const user = userEvent.setup()
    render(<App />)
    await user.click(await screen.findByRole('button', { name: 'Отменить запуск run_2' }))
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Отменить запуск может только его инициатор. Инициатор: Участник 2.',
    )
  })

  it('инициатор отменяет запуск с клавиатуры, панель показывает отмену в процессе и итог', async () => {
    const api = fakeApi()
    signedIn(api, participant2)
    const running = { ...runExample('run_2', 'running'), version: 3, cancel: null }
    card(api, [running])
    api.on('POST /api/runs/run_2/cancel', () => {
      api.on('GET /api/runs?task_id=tsk_1', [runExample('run_2', 'running')])
      return json(200, runExample('run_2', 'running'))
    })
    const user = userEvent.setup()
    render(<App />)
    const button = await screen.findByRole('button', { name: 'Отменить запуск run_2' })
    await tabTo(user, button)
    await user.keyboard('{Enter}')
    expect(await screen.findByText(/Отмена в процессе: отменено участником, Участник 2/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Отменить запуск run_2' })).not.toBeInTheDocument()
    const [body] = api.bodies('POST /api/runs/run_2/cancel') as Record<string, unknown>[]
    expect(body).toEqual({ expected_version: 3, idempotency_key: expect.any(String) })

    api.on('GET /api/runs?task_id=tsk_1', [runExample('run_2', 'cancelled')])
    const stream = api.stream(TASK_EVENTS)
    for (const event of examples['Event[]'][1].slice(0, 12) as QaEvent[]) stream.send(event)
    expect(await screen.findByRole('heading', { name: 'Запуск run_2: Отменён' })).toBeInTheDocument()
  })

  it('после потери ответа повторяет отмену с тем же idempotency_key', async () => {
    const api = fakeApi()
    signedIn(api, participant2)
    card(api, [{ ...runExample('run_2', 'running'), version: 3, cancel: null }])
    let attempts = 0
    api.on('POST /api/runs/run_2/cancel', () => {
      attempts += 1
      if (attempts === 1) throw new TypeError('Failed to fetch')
      return json(200, runExample('run_2', 'running'))
    })
    const user = userEvent.setup()
    render(<App />)
    await user.click(await screen.findByRole('button', { name: 'Отменить запуск run_2' }))
    expect(await screen.findByText(LOST_MESSAGE)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Повторить запрос' }))
    await waitFor(() => expect(attempts).toBe(2))
    const [first, second] = api.bodies('POST /api/runs/run_2/cancel')
    expect(second).toEqual(first)
  })

  it('409 version_mismatch предлагает обновить данные', async () => {
    const api = fakeApi()
    signedIn(api)
    card(api, [runExample('run_1', 'finished')])
    api.on('POST /api/runs/run_1/repeat', () => errorExample(409, 'version_mismatch'))
    const user = userEvent.setup()
    render(<App />)
    await user.selectOptions(await screen.findByLabelText('Среда для повтора run_1'), 'stage')
    await user.click(screen.getByRole('button', { name: 'Повторить на выбранной среде' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('Задача изменилась. Обновите карточку и примите решение заново.')
    const before = api.count('GET /api/tasks/tsk_1')
    await user.click(screen.getByRole('button', { name: 'Обновить данные' }))
    await waitFor(() => expect(api.count('GET /api/tasks/tsk_1')).toBeGreaterThan(before))
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('повтор на выбранной среде отправляет тело из примера контракта', async () => {
    const api = fakeApi()
    signedIn(api, participant2)
    card(api, [runExample('run_1', 'finished')])
    api.on('POST /api/runs/run_1/repeat', () => json(201, runExample('run_2', 'queued')))
    const user = userEvent.setup()
    render(<App />)
    await user.selectOptions(await screen.findByLabelText('Среда для повтора run_1'), 'stage')
    await user.click(screen.getByRole('button', { name: 'Повторить на выбранной среде' }))
    expect(await screen.findByText('Создан запуск run_2.')).toBeInTheDocument()
    const [body] = api.bodies('POST /api/runs/run_1/repeat') as Record<string, unknown>[]
    const { idempotency_key: _, ...expected } = examples.RepeatRun[0]
    expect({ ...body, idempotency_key: undefined }).toEqual({ ...expected, idempotency_key: undefined })
  })

  it('показывает потерю связи и продолжает поток без дубликатов', async () => {
    const api = fakeApi()
    signedIn(api)
    card(api, [runExample('run_1', 'finished')])
    render(<App />)
    await screen.findByRole('heading', { name: /Запуск run_1/ })
    await waitFor(() => expect(api.stream(TASK_EVENTS)).toBeDefined())
    const events = examples['Event[]'][1] as QaEvent[]
    for (const event of events.slice(0, 12)) api.stream(TASK_EVENTS).send(event)
    const log = await screen.findByRole('log', { name: 'События задачи' })
    await waitFor(() => expect(within(log).getAllByRole('listitem')).toHaveLength(12))
    const reads = api.count('GET /api/tasks/tsk_1')
    let release!: () => void
    const gate = new Promise<void>((done) => {
      release = done
    })
    api.on('GET /api/me', async () => {
      await gate
      return json(200, example('Participant'))
    })
    api.stream(TASK_EVENTS).end()
    expect(await screen.findByText('Связь с сервером потеряна. Проверяем сеанс и переподключаемся…')).toBeInTheDocument()
    release()
    await waitFor(() => expect(api.streams(TASK_EVENTS)).toHaveLength(2))
    expect(api.count('GET /api/tasks/tsk_1')).toBeGreaterThan(reads)
    expect(api.requests(`GET ${TASK_EVENTS}`)[1].headers['Last-Event-ID']).toBe('12')
    api.stream(TASK_EVENTS).send(events[11])
    api.stream(TASK_EVENTS).send({ ...events[11], event_id: 13, seq: 13, type: 'run_changed', object_id: 'run_1', status: 'finished', detail: 'Готово.' })
    expect(await screen.findByText('Связь восстановлена. Изменения снова доступны.')).toBeVisible()
    expect(screen.queryByText(/Данные могут устареть/)).toBeNull()
    await waitFor(() => expect(within(log).getAllByRole('listitem')).toHaveLength(13))
  })

  it('автор отменяет задачу до первого запуска, остальным кнопка недоступна', async () => {
    const api = fakeApi()
    signedIn(api, participant2)
    card(api, [], example<Task>('Task', 2))
    render(<App />)
    const button = await screen.findByRole('button', { name: 'Отменить задачу' })
    expect(button).toBeDisabled()
    expect(button).toHaveAccessibleDescription('Отменить задачу может только автор, Участник 1.')
  })
})
