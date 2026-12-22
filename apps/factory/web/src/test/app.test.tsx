import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { NETWORK_MESSAGE } from '@/api/client'
import type { Participant, Task } from '@/api/types'
import App from '@/App'
import { CHECK_AGAIN, COOKIE_MISSING } from '@/components/factory/AccessGate'
import { qaUrl, taskUrl } from '@/lib/factory-state'
import { blockedRelease, participants, releaseQueue, releases, tasks } from '@/mocks/data'
import {
  FakeEventSource,
  apiError,
  deferred,
  fakeApi,
  installEventSource,
  json,
  taskEvent,
  unauthorized,
} from '@/test/fake-api'

const maria = participants.find((participant) => participant.id === 'prt_maria') as Participant
const admin = participants.find((participant) => participant.id === 'prt_admin') as Participant
const member: Participant = { ...maria, role: 'participant' }
const developing = tasks.find((task) => task.id === 'tsk_101') as Task
const STREAM = '/api/events'
const SLOW = { timeout: 3000 }

function backend(participant: Participant | null = maria) {
  installEventSource()
  const api = fakeApi()
  api.on('GET /api/me', () => (participant ? json(200, participant) : unauthorized()))
  api.on('GET /api/tasks', tasks)
  api.on('GET /api/releases', releases)
  api.on('GET /api/release-queue', { ...releaseQueue, release_blocked_by: null, blocked_reason: null })
  api.on('GET /api/merge-queue', { slot_task_id: null, release_blocked_by: null, entries: [] })
  api.on('GET /api/slots', { used: 2, total: 3 })
  for (const task of tasks) api.on(`GET /api/tasks/${task.id}`, task)
  return api
}

const stack = () => screen.getByRole('table', { name: /Задачи по времени создания/ })
const team = () => screen.getByRole('complementary', { name: 'Работа команды' })

function openProfile() {
  if (!screen.queryByRole('dialog', { name: 'Профиль' })) {
    fireEvent.click(screen.getByRole('button', { name: /^Профиль,/ }))
  }
}

async function ready() {
  await within(await screen.findByRole('region', { name: 'Все задачи' })).findByText(developing.title)
}

const credentials = { login: ' demo ', password: ' A-b 9 🌙 ' }

async function login({ login, password } = credentials) {
  fireEvent.change(await screen.findByLabelText('Логин'), { target: { value: login } })
  fireEvent.change(screen.getByLabelText('Пароль'), { target: { value: password } })
  fireEvent.click(screen.getByRole('button', { name: 'Войти' }))
}

async function confirmLogout() {
  openProfile()
  fireEvent.click(screen.getByRole('button', { name: 'Выйти' }))
  fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Выйти' }))
}

const ACCESS_UNAVAILABLE = 'Проверка доступа временно недоступна. Повторите позже.'
const accessUnavailable = () => json(503, {
  code: 'access_unavailable',
  message: ACCESS_UNAVAILABLE,
  retryable: true,
  operation_id: 'op_test',
})

function openStream() {
  const source = FakeEventSource.last(STREAM)
  act(() => source.open())
  return source
}

async function connect() {
  const source = openStream()
  await screen.findByText('На связи')
  return source
}

describe('вход', () => {
  it('без сеанса показывает экран входа и не загружает данные', async () => {
    const api = backend(null)
    render(<App />)
    expect(await screen.findByRole('heading', { name: 'Вход в Factory' })).toBeInTheDocument()
    expect(api.count('GET /api/tasks')).toBe(0)
    expect(screen.getByLabelText('Логин')).toHaveFocus()
    expect(screen.getByLabelText('Логин')).toHaveAttribute('autocomplete', 'username')
    expect(screen.getByLabelText('Пароль')).toHaveAttribute('autocomplete', 'current-password')
    expect(screen.getByLabelText('Пароль')).toHaveAttribute('type', 'password')
    expect(screen.getByRole('radiogroup', { name: 'Тема оформления' })).toBeInTheDocument()
    expect(screen.queryByText(/код участника|одноразовый|регистрация/i)).not.toBeInTheDocument()
  })

  it.each([
    ['', 'test', 'Логин'],
    ['x'.repeat(65), 'test', 'Логин'],
    ['demo', '', 'Пароль'],
    ['demo', '🌙'.repeat(129), 'Пароль'],
  ])('пустое или слишком длинное поле получает фокус без отправки (%#)', async (name, password, field) => {
    const api = backend(null)
    render(<App />)
    await login({ login: name, password })
    const input = screen.getByLabelText(field)
    expect(input).toHaveFocus()
    expect(input).toHaveAttribute('aria-invalid', 'true')
    expect(input).toHaveAccessibleDescription(/Введите/)
    expect(api.count('POST /api/factory-session')).toBe(0)
  })

  it('отправляет данные без обрезки один раз до завершения проверки сеанса', async () => {
    const api = backend(null)
    const response = deferred<Response>()
    api.on('POST /api/factory-session', () => response.promise)
    render(<App />)
    const body = { login: 'x'.repeat(64), password: '🌙'.repeat(128) }
    await login(body)
    const input = screen.getByLabelText('Пароль') as HTMLInputElement
    expect(input).toHaveValue('')
    expect(input).toHaveAttribute('readonly')
    expect(screen.getByRole('button', { name: 'Входим…' })).toBeDisabled()
    fireEvent.submit(input.form!)
    const session = deferred<Response>()
    api.on('GET /api/me', () => session.promise)
    response.resolve(json(200, maria))
    await waitFor(() => expect(api.count('GET /api/me')).toBe(2))
    fireEvent.submit(input.form!)
    session.resolve(json(200, maria))
    await ready()
    expect(api.bodies('POST /api/factory-session')).toEqual([body])
  })

  it('вход создаёт сеанс, берёт участника из GET /api/me и загружает данные из API', async () => {
    const api = backend(null)
    let session = false
    api.on('GET /api/me', () => (session ? json(200, admin) : unauthorized()))
    api.on('POST /api/factory-session', () => {
      session = true
      return json(200, { ...admin, display_name: 'Ответ на вход' })
    })
    render(<App />)
    await login()
    await ready()
    const paths = api.calls.map((call) => `${call.method} ${call.path}`)
    expect(paths.slice(0, 3)).toEqual(['GET /api/me', 'POST /api/factory-session', 'GET /api/me'])
    expect(api.bodies('POST /api/factory-session')).toEqual([credentials])
    expect(screen.getByRole('heading', { name: 'Задачи и выпуски' })).toHaveFocus()
    expect(screen.queryByLabelText('Отображаемое имя')).not.toBeInTheDocument()
    expect(team()).toHaveTextContent('Занято мест 2 из 3')
    expect(screen.getByText(releases[0].id)).toBeInTheDocument()
    expect(screen.queryByText('Тестовые данные')).not.toBeInTheDocument()
    expect(screen.queryByLabelText('Тестовый участник')).not.toBeInTheDocument()
    openProfile()
    expect(screen.getByText(`${admin.display_name} (администратор)`)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Выйти' })).toBeEnabled()
  })

  it('после перезагрузки страницы участник определяется по GET /api/me', async () => {
    const api = backend(admin)
    render(<App />)
    await ready()
    expect(api.count('POST /api/factory-session')).toBe(0)
    openProfile()
    expect(screen.getByText(`${admin.display_name} (администратор)`)).toBeInTheDocument()
  })

  it('401 от GET /api/me после входа — сеанс не создан', async () => {
    const api = backend(null)
    api.on('POST /api/factory-session', maria)
    render(<App />)
    await login()
    expect(await screen.findByRole('alert')).toHaveTextContent(COOKIE_MISSING)
    expect(api.count('GET /api/tasks')).toBe(0)
    expect(screen.getByRole('button', { name: 'Войти' })).toBeEnabled()
  })

  it('503 от GET /api/me при загрузке показывает повтор проверки сеанса вместо формы входа', async () => {
    const api = backend()
    let failing = true
    api.on('GET /api/me', () => (failing ? accessUnavailable() : json(200, admin)))
    render(<App />)
    expect(await screen.findByRole('alert')).toHaveTextContent(ACCESS_UNAVAILABLE)
    expect(screen.getByRole('radiogroup', { name: 'Тема оформления' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: CHECK_AGAIN })).toHaveFocus()
    expect(screen.queryByRole('heading', { name: 'Вход в Factory' })).not.toBeInTheDocument()
    expect(screen.queryByLabelText('Пароль')).not.toBeInTheDocument()
    failing = false
    fireEvent.click(screen.getByRole('button', { name: CHECK_AGAIN }))
    await ready()
    expect(screen.getByRole('heading', { name: 'Задачи и выпуски' })).toHaveFocus()
    openProfile()
    expect(screen.getByText(`${admin.display_name} (администратор)`)).toBeInTheDocument()
    expect(api.count('GET /api/me')).toBe(2)
    expect(api.count('POST /api/factory-session')).toBe(0)
  })

  it('сетевая ошибка GET /api/me при загрузке не показывает форму входа', async () => {
    const api = backend()
    api.on('GET /api/me', () => Promise.reject(new TypeError('Failed to fetch')))
    render(<App />)
    expect(await screen.findByRole('alert')).toHaveTextContent(NETWORK_MESSAGE)
    expect(screen.queryByLabelText('Пароль')).not.toBeInTheDocument()
    api.on('GET /api/me', unauthorized)
    fireEvent.click(screen.getByRole('button', { name: CHECK_AGAIN }))
    expect(await screen.findByRole('heading', { name: 'Вход в Factory' })).toBeInTheDocument()
  })

  it('503 от GET /api/me после входа: пароль повторно не отправляется, повтор проверяет только сеанс', async () => {
    const api = backend(null)
    let state: 'none' | 'failing' | 'ok' = 'none'
    api.on('GET /api/me', () => {
      if (state === 'failing') return accessUnavailable()
      return state === 'ok' ? json(200, maria) : unauthorized()
    })
    api.on('POST /api/factory-session', () => {
      state = 'failing'
      return json(200, maria)
    })
    render(<App />)
    await login()
    expect(await screen.findByRole('alert')).toHaveTextContent(ACCESS_UNAVAILABLE)
    expect(screen.getByLabelText('Логин')).toBeDisabled()
    expect(screen.getByLabelText('Пароль')).toBeDisabled()
    expect(screen.getByLabelText('Пароль')).toHaveValue('')
    await waitFor(() => expect(screen.getByRole('button', { name: CHECK_AGAIN })).toHaveFocus())
    expect(screen.queryByRole('button', { name: 'Войти' })).not.toBeInTheDocument()
    state = 'ok'
    fireEvent.click(screen.getByRole('button', { name: CHECK_AGAIN }))
    await ready()
    expect(api.count('POST /api/factory-session')).toBe(1)
    expect(api.count('GET /api/me')).toBe(3)
  })

  it('ошибка чтения ответа входа: сеанс проверяется через GET /api/me без повторной отправки пароля', async () => {
    const api = backend(null)
    let session = false
    api.on('GET /api/me', () => (session ? json(200, maria) : unauthorized()))
    api.on('POST /api/factory-session', () => {
      session = true
      return new Response('not json', { status: 200 })
    })
    render(<App />)
    await login()
    await ready()
    expect(api.count('POST /api/factory-session')).toBe(1)
    expect(api.count('GET /api/me')).toBe(2)
  })

  it('сетевая ошибка входа без сеанса оставляет форму входа', async () => {
    const api = backend(null)
    api.on('POST /api/factory-session', () => Promise.reject(new TypeError('Failed to fetch')))
    render(<App />)
    await login()
    expect(await screen.findByRole('alert')).toHaveTextContent(NETWORK_MESSAGE)
    expect(api.count('GET /api/me')).toBe(2)
    expect(screen.getByRole('button', { name: 'Войти' })).toBeEnabled()
  })

  it('сетевая ошибка входа и 503 проверки сеанса предлагают только повтор проверки', async () => {
    const api = backend(null)
    let state: 'none' | 'failing' | 'ok' = 'none'
    api.on('GET /api/me', () => {
      if (state === 'failing') return accessUnavailable()
      return state === 'ok' ? json(200, maria) : unauthorized()
    })
    api.on('POST /api/factory-session', () => {
      state = 'failing'
      return Promise.reject(new TypeError('Failed to fetch'))
    })
    render(<App />)
    await login()
    expect(await screen.findByRole('alert')).toHaveTextContent(ACCESS_UNAVAILABLE)
    expect(screen.queryByRole('button', { name: 'Войти' })).not.toBeInTheDocument()
    state = 'ok'
    fireEvent.click(screen.getByRole('button', { name: CHECK_AGAIN }))
    await ready()
    expect(api.count('POST /api/factory-session')).toBe(1)
  })

  it.each([
    [apiError(401, 'invalid_credentials', 'Вход отклонён.'), 'Неверный логин или пароль.'],
    [apiError(403, 'forbidden_origin', 'Запрещено.'), 'Вход с этого адреса запрещён.'],
    [accessUnavailable(), ACCESS_UNAVAILABLE],
    [
      apiError(429, 'rate_limited', 'Слишком много попыток входа. Повторите позже.', {
        'Retry-After': '42',
      }),
      'Слишком много попыток входа. Повторите через 42 с.',
    ],
    [apiError(422, 'validation_error', 'Тело запроса не соответствует схеме.'), 'Неверный формат данных входа.'],
  ])('ошибка входа показывается понятным текстом (%#)', async (response, text) => {
    const api = backend(null)
    api.on('POST /api/factory-session', () => response.clone())
    render(<App />)
    await login()
    expect(await screen.findByRole('alert')).toHaveTextContent(text)
    await waitFor(() => expect(screen.getByLabelText('Пароль')).toHaveFocus())
    expect(screen.getByLabelText('Пароль')).toHaveValue('')
    expect(screen.getByLabelText('Логин')).toHaveValue(credentials.login)
    expect(screen.getByLabelText('Логин')).toHaveAttribute('aria-invalid', String(response.status === 401))
    expect(api.count('GET /api/me')).toBe(1)
    if (response.status === 429) expect(screen.getByRole('button', { name: 'Войти' })).toBeDisabled()
  })

  it('401 во время работы показывает вход, закрывает потоки и не применяет ответы прежнего сеанса', async () => {
    const api = backend()
    render(<App />)
    await ready()
    const source = openStream()
    const late = deferred<Response>()
    api.on('GET /api/tasks/tsk_101', () => late.promise)
    act(() => source.emit(taskEvent('tsk_101', 'role_started', { step: 'implement' })))
    await waitFor(() => expect(api.count('GET /api/tasks/tsk_101')).toBe(1))

    api.on('POST /api/tasks', unauthorized)
    fireEvent.click(screen.getByRole('button', { name: 'Новая задача' }))
    fireEvent.change(screen.getByRole('textbox', { name: 'Текст задачи' }), {
      target: { value: 'Добавить кнопку копирования ответа ассистента.' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Поставить задачу' }))
    expect(await screen.findByRole('heading', { name: 'Вход в Factory' })).toBeInTheDocument()
    expect(screen.getByRole('alert')).toHaveTextContent('Сеанс завершён. Войдите снова по логину и паролю.')
    expect(screen.getByLabelText('Логин')).toHaveFocus()
    expect(FakeEventSource.instances.every((item) => item.closed)).toBe(true)

    api.on('POST /api/factory-session', maria)
    api.on('GET /api/tasks/tsk_101', developing)
    await login()
    await ready()
    late.resolve(json(200, { ...developing, title: 'Ответ прежнего сеанса', version: 99 }))
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 50))
    })
    expect(screen.queryByText('Ответ прежнего сеанса')).not.toBeInTheDocument()
  })
})

describe('выход', () => {
  const noContent = () => new Response(null, { status: 204 })

  it('«Выйти» удаляет сеанс, закрывает потоки, очищает данные и позволяет войти под другой ролью', async () => {
    const api = backend()
    let current: Participant | null = member
    api.on('GET /api/me', () => (current ? json(200, current) : unauthorized()))
    api.on('DELETE /api/factory-session', () => {
      current = null
      return noContent()
    })
    render(<App />)
    await ready()
    const source = openStream()
    fireEvent.click(within(stack()).getByRole('link', { name: new RegExp(developing.title) }))
    fireEvent.mouseDown(await screen.findByRole('tab', { name: 'Ход работы' }), { button: 0 })
    await waitFor(() => expect(FakeEventSource.all('/api/tasks/tsk_101/events')).toHaveLength(1))
    const late = deferred<Response>()
    api.on('GET /api/tasks/tsk_101', () => late.promise)
    act(() => source.emit(taskEvent('tsk_101', 'role_started', { step: 'implement' })))
    await waitFor(() => expect(api.count('GET /api/tasks/tsk_101')).toBe(1))

    openProfile()
    const button = screen.getByRole('button', { name: 'Выйти' })
    button.focus()
    expect(button).toHaveFocus()
    fireEvent.click(button)
    const dialog = await screen.findByRole('alertdialog')
    expect(dialog).toHaveTextContent('Для повторного входа понадобятся логин и пароль')
    fireEvent.click(within(dialog).getByRole('button', { name: 'Остаться' }))
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument())
    expect(api.count('DELETE /api/factory-session')).toBe(0)
    await confirmLogout()
    expect(await screen.findByRole('heading', { name: 'Вход в Factory' })).toBeInTheDocument()
    expect(api.count('DELETE /api/factory-session')).toBe(1)
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(FakeEventSource.instances.every((item) => item.closed)).toBe(true)

    api.on('POST /api/factory-session', () => {
      current = admin
      return json(200, admin)
    })
    api.on('GET /api/tasks/tsk_101', developing)
    const next = { login: 'second', password: 'demo-2' }
    await login(next)
    await ready()
    openProfile()
    expect(screen.getByText(`${admin.display_name} (администратор)`)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Закрыть' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(api.bodies('POST /api/factory-session')).toEqual([next])
    expect(screen.queryByRole('heading', { name: developing.title })).not.toBeInTheDocument()
    late.resolve(json(200, { ...developing, title: 'Ответ прежнего сеанса', version: 99 }))
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 50))
    })
    expect(screen.queryByText('Ответ прежнего сеанса')).not.toBeInTheDocument()
  })

  it.each([
    [() => Promise.reject(new TypeError('Failed to fetch')), NETWORK_MESSAGE],
    [accessUnavailable, ACCESS_UNAVAILABLE],
  ])('при ошибке выхода панель и потоки остаются до подтверждения выхода (%#)', async (failure, text) => {
    const api = backend(member)
    api.on('DELETE /api/factory-session', failure)
    render(<App />)
    await ready()
    const source = openStream()
    await confirmLogout()
    expect(await screen.findByRole('alert')).toHaveTextContent(text)
    expect(screen.getByRole('button', { name: 'Выйти' })).toBeEnabled()
    await waitFor(() => expect(screen.getByRole('button', { name: 'Выйти' })).toHaveFocus())
    expect(screen.getByRole('button', { name: 'Выйти' })).toHaveAccessibleDescription(text)
    expect(source.closed).toBe(false)
    fireEvent.click(screen.getByRole('button', { name: 'Закрыть' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(within(stack()).getByText(developing.title)).toBeInTheDocument()
    openProfile()
    expect(screen.getByText('Мария (участник)')).toBeInTheDocument()

    api.on('DELETE /api/factory-session', noContent)
    await confirmLogout()
    expect(await screen.findByRole('heading', { name: 'Вход в Factory' })).toBeInTheDocument()
    expect(source.closed).toBe(true)
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(api.count('DELETE /api/factory-session')).toBe(2)
  })
})

describe('поток задачи', () => {
  it('истёкший сеанс при открытии журнала возвращает экран входа', async () => {
    const api = backend()
    render(<App />)
    await ready()
    await connect()
    api.on('GET /api/me', unauthorized)
    fireEvent.click(within(stack()).getByRole('link', { name: new RegExp(developing.title) }))
    fireEvent.mouseDown(await screen.findByRole('tab', { name: 'Ход работы' }), { button: 0 })
    act(() => FakeEventSource.last('/api/tasks/tsk_101/events').fail('closed'))
    expect(await screen.findByRole('heading', { name: 'Вход в Factory' })).toBeInTheDocument()
    expect(screen.getByRole('alert')).toHaveTextContent('Сеанс завершён. Войдите снова по логину и паролю.')
    expect(screen.getByLabelText('Логин')).toHaveFocus()
    expect(FakeEventSource.instances.every((item) => item.closed)).toBe(true)
  })
})

describe('проверка сеанса при восстановлении SSE', () => {
  const waiting: Task = { ...developing, status: 'awaiting_spec_approval' }
  const other: Participant = { ...maria, id: 'prt_other', display_name: 'Другой участник' }

  it('смена участника очищает черновик, прежние задачи, журнал и действия заказчика', async () => {
    const api = backend()
    const previous = { ...developing, id: 'previous', title: 'Задача прежнего сеанса' }
    api.on('GET /api/tasks', [waiting, previous])
    render(<App />)
    await ready()
    const source = await connect()
    fireEvent.click(screen.getByRole('button', { name: 'Новая задача' }))
    fireEvent.change(screen.getByRole('textbox', { name: 'Текст задачи' }), { target: { value: 'Черновик Марии' } })
    fireEvent.click(screen.getByRole('button', { name: 'Закрыть' }))
    fireEvent.click(await screen.findByRole('link', { name: 'К требованиям' }))
    expect(await screen.findByRole('button', { name: 'Утвердить требования' })).toBeEnabled()
    const journal = FakeEventSource.last('/api/tasks/' + waiting.id + '/events')
    api.on('GET /api/me', other)
    api.on('GET /api/tasks', [waiting])
    act(() => source.fail())
    await screen.findByRole('button', { name: 'Профиль, Другой участник' }, SLOW)
    await ready()
    await connect()
    expect(journal.closed).toBe(true)
    expect(window.location.hash).toBe('#/')
    expect(screen.getByRole('heading', { name: 'Задачи и выпуски' })).toHaveFocus()
    expect(screen.queryByText(previous.title)).not.toBeInTheDocument()
    expect(screen.queryByText(/Вы можете утвердить/)).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Новая задача' }))
    expect(screen.getByRole('textbox', { name: 'Текст задачи' })).toHaveValue('')
    fireEvent.click(screen.getByRole('button', { name: 'Закрыть' }))
    fireEvent.click(await screen.findByRole('link', { name: 'К требованиям' }))
    await screen.findByRole('heading', { level: 1, name: waiting.title })
    expect(screen.queryByRole('button', { name: 'Утвердить требования' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Отменить задачу' })).not.toBeInTheDocument()
    expect(FakeEventSource.last('/api/tasks/' + waiting.id + '/events')).not.toBe(journal)
    expect(api.calls.every((call) => call.method === 'GET')).toBe(true)
  })

  it('при переподключении журнала проверяет роль до разрешения действий', async () => {
    const api = backend({ ...maria, role: 'admin' })
    render(<App />)
    await ready()
    const source = await connect()
    expect(screen.getByRole('button', { name: 'Откатить' })).toBeEnabled()
    fireEvent.click(within(stack()).getByRole('link', { name: developing.title }))
    expect(await screen.findByRole('button', { name: 'Отменить задачу' })).toBeEnabled()
    const journal = FakeEventSource.last('/api/tasks/' + developing.id + '/events')
    const delayed = deferred<Response>()
    api.on('GET /api/me', () => delayed.promise)
    act(() => journal.fail('reconnecting'))
    expect(screen.queryByRole('button', { name: 'Отменить задачу' })).not.toBeInTheDocument()
    api.on('GET /api/me', member)
    delayed.resolve(json(200, member))
    await ready()
    expect(source.closed).toBe(true)
    expect(journal.closed).toBe(true)
    await connect()
    expect(screen.queryByRole('button', { name: 'Откатить' })).not.toBeInTheDocument()
    openProfile()
    expect(screen.getByText('Мария (участник)')).toBeInTheDocument()
    expect(api.calls.every((call) => call.method === 'GET')).toBe(true)
  })

  it('поздний ответ на откат из прежнего сеанса не снимает блокировку решения нового администратора', async () => {
    const api = backend({ ...maria, role: 'admin' })
    const published = releases.find((release) => release.is_published)!
    const route = 'POST /api/releases/' + published.id + '/decisions'
    api.on('GET /api/tasks/' + published.task_id, { ...developing, id: published.task_id, status: 'released' })
    const first = deferred<Response>()
    const second = deferred<Response>()
    const rollback = () => screen.getByRole('button', { name: 'Откатить' })
    const confirm = async () => {
      fireEvent.click(rollback())
      fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Откатить' }))
      expect(rollback()).toBeDisabled()
    }
    api.on(route, () => first.promise)
    render(<App />)
    await ready()
    const source = await connect()
    await confirm()
    api.on('GET /api/me', { ...other, role: 'admin' })
    act(() => source.fail())
    await screen.findByRole('button', { name: 'Профиль, Другой участник' }, SLOW)
    await ready()
    await connect()
    expect(api.count(route)).toBe(1)
    api.on(route, () => second.promise)
    await confirm()
    await act(async () => {
      first.resolve(json(200, { decision_id: 'old' }))
      await first.promise
    })
    expect(rollback()).toBeDisabled()
    second.resolve(apiError(409, 'version_mismatch', 'Версия выпуска изменилась.'))
    await screen.findByText('Версия выпуска изменилась.')
    expect(rollback()).toBeEnabled()
    expect(api.count(route)).toBe(2)
  })

  it('401 при восстановлении общего потока закрывает сеанс до чтения данных', async () => {
    const api = backend()
    render(<App />)
    await ready()
    const source = await connect()
    const before = api.count('GET /api/tasks')
    api.on('GET /api/me', unauthorized)
    act(() => source.fail())
    await screen.findByRole('heading', { name: 'Вход в Factory' }, SLOW)
    expect(screen.getByRole('alert')).toHaveTextContent('Сеанс завершён. Войдите снова по логину и паролю.')
    expect(screen.getByLabelText('Логин')).toHaveFocus()
    expect(api.count('GET /api/tasks')).toBe(before)
    expect(FakeEventSource.instances.every((item) => item.closed)).toBe(true)
    expect(api.calls.every((call) => call.method === 'GET')).toBe(true)
  })

  it('503 при проверке сеанса оставляет только просмотр до следующей успешной проверки', async () => {
    const api = backend()
    render(<App />)
    await ready()
    const source = await connect()
    const profile = screen.getByRole('button', { name: 'Профиль, Мария' })
    profile.focus()
    const before = api.count('GET /api/me')
    const reads = api.count('GET /api/tasks')
    api.on('GET /api/me', accessUnavailable)
    act(() => source.fail())
    await waitFor(() => expect(api.count('GET /api/me')).toBe(before + 1), SLOW)
    expect(api.count('GET /api/tasks')).toBe(reads)
    expect(await screen.findByRole('alert')).toHaveTextContent(ACCESS_UNAVAILABLE)
    expect(screen.getByRole('alert')).toHaveTextContent('Восстанавливаем соединение автоматически')
    expect(screen.getByText('Связь потеряна')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Новая задача' })).not.toBeInTheDocument()
    expect(screen.queryByLabelText('Пароль')).not.toBeInTheDocument()
    api.on('GET /api/me', maria)
    await waitFor(() => expect(FakeEventSource.all(STREAM)).toHaveLength(2), SLOW)
    await connect()
    expect(api.count('GET /api/me')).toBe(before + 3)
    expect(screen.queryByText(/Проверка доступа временно недоступна/)).not.toBeInTheDocument()
    expect(profile).toHaveFocus()
    expect(screen.getByRole('button', { name: 'Новая задача' })).toBeEnabled()
    expect(api.calls.every((call) => call.method === 'GET')).toBe(true)
  })
})

describe('обновление через SSE', () => {
  it('сохраняет историю отката после запоздалого ответа с прежним списком решений той же версии', async () => {
    const api = backend()
    const [source] = releases
    const changed = {
      ...source, status: 'released', decisions: [{
        decision_id: 'dec_rollback', decision: 'rollback', participant_id: 'prt_maria',
        participant_name: 'Мария', recorded_at: '2026-10-23T11:00:00Z',
      }],
    }
    api.on('GET /api/releases', [{ ...changed, decisions: [] }])
    render(<App />)
    await ready()
    const stream = await connect()
    const delayed = deferred<Response>()
    const reads = api.count('GET /api/releases')
    api.on('GET /api/releases', () => delayed.promise)
    act(() => stream.emit(taskEvent(source.task_id, 'release_candidate')))
    await waitFor(() => expect(api.count('GET /api/releases')).toBe(reads + 1))
    api.on('GET /api/releases', [changed])
    act(() => stream.emit(taskEvent(source.task_id, 'decision_recorded', { decision: 'rollback' })))
    const history = screen.getByRole('region', { name: 'История выпусков' })
    expect(await within(history).findByText('Запрошен откат')).toBeInTheDocument()
    await act(async () => {
      delayed.resolve(json(200, [{ ...changed, decisions: [] }]))
      await delayed.promise
    })
    expect(within(history).getByText('Запрошен откат')).toBeInTheDocument()
  })

  it('status_changed перечитывает задачу и слоты, события объединяются', async () => {
    const api = backend()
    render(<App />)
    await ready()
    const source = await connect()
    api.on('GET /api/tasks/tsk_101', { ...developing, status: 'reviewing', version: 6 })
    api.on('GET /api/slots', { used: 3, total: 3 })
    const before = api.count('GET /api/slots')
    act(() => {
      source.emit(taskEvent('tsk_101', 'status_changed', { from: 'developing', to: 'reviewing' }))
      source.emit(taskEvent('tsk_101', 'role_started', { step: 'qa' }))
    })
    expect(await within(stack()).findByText('Проверка')).toBeInTheDocument()
    await waitFor(() => expect(team()).toHaveTextContent('Занято мест 3 из 3'))
    expect(api.count('GET /api/tasks/tsk_101')).toBe(1)
    expect(api.count('GET /api/slots')).toBe(before + 1)
  })

  it('событие выпуска перечитывает очередь выпусков', async () => {
    const api = backend()
    render(<App />)
    await ready()
    const source = await connect()
    const before = api.count('GET /api/releases')
    api.on('GET /api/releases', [{ ...releases[0], id: 'rel_8', version: 1 }, ...releases])
    act(() => source.emit(taskEvent('tsk_102', 'release_candidate', { release_id: 'rel_8' })))
    expect(await screen.findByText('rel_8')).toBeInTheDocument()
    expect(api.count('GET /api/releases')).toBe(before + 1)
  })

  it.each(['rollback_status', 'release_blocked', 'release_unblocked', 'external_publish'] as const)(
    'событие %s перечитывает выпуски и состояние очереди',
    async (type) => {
      const api = backend()
      render(<App />)
      await ready()
      const source = await connect()
      const before = api.count('GET /api/release-queue')
      api.on('GET /api/release-queue', releaseQueue)
      act(() => source.emit(taskEvent('tsk_102', type, { release_id: 'rel_5' })))
      expect(await screen.findByText('Выпуск заблокирован после отката rel_5')).toBeInTheDocument()
      expect(api.count('GET /api/release-queue')).toBe(before + 1)
    },
  )

  it.each([
    { step: 'release', outcome: 'blocked', summary: 'Состав выпуска не подтверждён.', release_id: 'rel_5' },
    { step: 'release', outcome: 'blocked', summary: 'Исправление после отката остановлено.', revert_of: 'rel_5' },
  ])('role_finished выпуска или revert-PR перечитывает выпуски и очередь', async (payload) => {
    const api = backend()
    render(<App />)
    await ready()
    const source = await connect()
    const before = api.count('GET /api/release-queue')
    const releasesBefore = api.count('GET /api/releases')
    api.on('GET /api/release-queue', releaseQueue)
    act(() => source.emit(taskEvent('tsk_102', 'role_finished', payload)))
    expect(await screen.findByText('Выпуск заблокирован после отката rel_5')).toBeInTheDocument()
    expect(api.count('GET /api/release-queue')).toBe(before + 1)
    expect(api.count('GET /api/releases')).toBe(releasesBefore + 1)
  })

  it('role_finished без выпуска не перечитывает выпуски', async () => {
    const api = backend()
    render(<App />)
    await ready()
    const source = await connect()
    const before = api.count('GET /api/releases')
    act(() => source.emit(taskEvent('tsk_101', 'role_finished', { step: 'qa', outcome: 'ok', summary: 'QA.' })))
    await new Promise((resolve) => setTimeout(resolve, 400))
    expect(api.count('GET /api/releases')).toBe(before)
  })

  it('событие выбранной задачи зажигает индикатор вкладки «Ход работы», событие другой задачи — нет', async () => {
    backend()
    render(<App />)
    await ready()
    const source = openStream()
    fireEvent.click(within(stack()).getByRole('link', { name: new RegExp(developing.title) }))
    expect(await screen.findByRole('tab', { name: 'Ход работы' })).toBeInTheDocument()
    act(() => source.emit(taskEvent('tsk_102', 'role_started', { step: 'qa' })))
    expect(screen.getByRole('tab', { name: 'Ход работы' })).toBeInTheDocument()
    act(() => source.emit(taskEvent('tsk_101', 'role_started', { step: 'qa' })))
    expect(screen.getByRole('tab', { name: 'Ход работы, есть новые события' })).toBeInTheDocument()
  })

  it('список задач: до события из общего потока только точка, после — роль и время', async () => {
    backend()
    render(<App />)
    await ready()
    const source = openStream()
    const item = () => within(stack()).getByRole('row', { name: new RegExp(developing.title) })
    expect(item().querySelector('.animate-pulse')).toHaveClass('motion-reduce:animate-none')
    expect(item()).not.toHaveTextContent('мин')
    const at = new Date(Date.now() - 125_000).toISOString()
    act(() => source.emit({ ...taskEvent('tsk_101', 'role_started', { step: 'implement' }), role: 'developer', timestamp: at }))
    expect(item()).toHaveTextContent('Разработчик · 2 мин')
    act(() =>
      source.emit({ ...taskEvent('tsk_101', 'role_finished', { step: 'implement', outcome: 'ok' }), role: 'developer', timestamp: at }),
    )
    expect(item()).not.toHaveTextContent('Разработчик')
    expect(item()).toHaveTextContent('2 мин')
  })

  it('при разрыве очищает роль из общего потока и отклоняет поздние сообщения закрытого источника', async () => {
    const api = backend()
    render(<App />)
    await ready()
    const first = await connect()
    const row = () => within(stack()).getByRole('row', { name: new RegExp(developing.title) })
    const started = { ...taskEvent(developing.id, 'role_started', { step: 'implement' }), role: 'developer' } as const
    act(() => first.emit(started))
    expect(row()).toHaveTextContent('Разработчик')
    await waitFor(() => expect(api.count('GET /api/tasks/' + developing.id)).toBe(1))
    act(() => first.fail())
    expect(row()).not.toHaveTextContent('Разработчик')
    const reviewing = { ...developing, status: 'reviewing', version: developing.version + 1 }
    api.on('GET /api/tasks', [reviewing])
    api.on('GET /api/tasks/' + developing.id, reviewing)
    await waitFor(() => expect(FakeEventSource.all(STREAM)).toHaveLength(2), SLOW)
    const second = await connect()
    expect(row()).toHaveTextContent('Проверка')
    expect(row()).not.toHaveTextContent('Разработчик')
    act(() => first.emit(started))
    expect(row()).not.toHaveTextContent('Разработчик')
    act(() => second.emit({ ...taskEvent(developing.id, 'role_started', { step: 'review' }), role: 'critic' }))
    expect(row()).toHaveTextContent('Критик')
  })

  it('после разрыва перечитывает списки до подключения и повторно после open', async () => {
    const api = backend()
    render(<App />)
    await ready()
    const source = await connect()
    expect(api.count('GET /api/tasks')).toBe(2)
    act(() => source.fail())
    expect(source.closed).toBe(true)
    expect(screen.getByText('Связь потеряна')).toHaveAttribute('role', 'status')
    await waitFor(() => expect(FakeEventSource.all(STREAM)).toHaveLength(2), SLOW)
    expect(api.count('GET /api/tasks')).toBe(3)
    expect(api.count('GET /api/releases')).toBe(3)
    expect(api.count('GET /api/slots')).toBe(3)

    api.on('GET /api/tasks', tasks.map((task) =>
      task.id === 'tsk_101' ? { ...task, status: 'awaiting_integration', version: 9 } : task,
    ))
    openStream()
    expect(await within(stack()).findByText('Ждёт слияния')).toBeInTheDocument()
    expect(api.count('GET /api/tasks')).toBe(4)
    expect(screen.getByText('На связи')).toHaveAttribute('role', 'status')
  })

  it('ошибка перечитывания после разрыва повторяется, пока API не восстановится', async () => {
    const api = backend()
    render(<App />)
    await ready()
    openStream()
    expect(await screen.findByText('На связи')).toBeInTheDocument()
    let calls = 0
    api.on('GET /api/tasks', () => {
      calls += 1
      if (calls === 1) return apiError(500, 'internal_error', 'Внутренняя ошибка.')
      return json(
        200,
        tasks.map((task) =>
          task.id === 'tsk_101' ? { ...task, status: 'awaiting_integration', version: 9 } : task,
        ),
      )
    })
    act(() => FakeEventSource.last(STREAM).fail())
    await waitFor(() => expect(calls).toBe(1), SLOW)
    expect(FakeEventSource.all(STREAM)).toHaveLength(1)
    expect(screen.getByText('Связь потеряна')).toBeInTheDocument()
    await waitFor(() => expect(FakeEventSource.all(STREAM)).toHaveLength(2), { timeout: 4000 })
    expect(calls).toBe(2)
    openStream()
    expect(await within(stack()).findByText('Ждёт слияния')).toBeInTheDocument()
    expect(await screen.findByText('На связи')).toBeInTheDocument()
  })

  it('ошибка перечитывания задачи по событию запускает восстановление', async () => {
    const api = backend()
    render(<App />)
    await ready()
    const source = openStream()
    await screen.findByText('На связи')
    api.on('GET /api/tasks/tsk_101', () => apiError(500, 'internal_error', 'Внутренняя ошибка.'))
    const before = api.count('GET /api/tasks')
    act(() => source.emit(taskEvent('tsk_101', 'role_started', { step: 'qa' })))
    await waitFor(() => expect(source.closed).toBe(true))
    await waitFor(() => expect(api.count('GET /api/tasks')).toBe(before + 1), SLOW)
    await waitFor(() => expect(FakeEventSource.all(STREAM)).toHaveLength(2))
  })

  it('ошибка обновления по событию во время перечитывания после open повторяет перечитывание', async () => {
    const api = backend()
    render(<App />)
    await ready()
    const slots = deferred<Response>()
    api.on('GET /api/slots', () => slots.promise)
    api.on('GET /api/tasks/tsk_101', () => apiError(500, 'internal_error', 'Внутренняя ошибка.'))
    const source = openStream()
    act(() => source.emit(taskEvent('tsk_101', 'status_changed', { from: 'developing', to: 'awaiting_integration' })))
    await waitFor(() => expect(api.count('GET /api/tasks/tsk_101')).toBe(1))
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 20))
    })
    const before = api.count('GET /api/tasks')
    api.on('GET /api/tasks', tasks.map((task) =>
      task.id === 'tsk_101' ? { ...task, status: 'awaiting_integration', version: 9 } : task,
    ))
    api.on('GET /api/slots', { used: 2, total: 3 })
    slots.resolve(json(200, { used: 2, total: 3 }))
    expect(await within(stack()).findByText('Ждёт слияния')).toBeInTheDocument()
    expect(api.count('GET /api/tasks')).toBe(before + 1)
    expect(await screen.findByText('На связи')).toBeInTheDocument()
    expect(source.closed).toBe(false)
  })

  it('ответы GET задачи в обратном порядке не откатывают версию', async () => {
    const api = backend()
    render(<App />)
    await ready()
    const source = openStream()
    const first = deferred<Response>()
    let calls = 0
    api.on('GET /api/tasks/tsk_101', () => {
      calls += 1
      return calls === 1 ? first.promise : json(200, { ...developing, status: 'awaiting_integration', version: 7 })
    })
    act(() => source.emit(taskEvent('tsk_101', 'role_started', { step: 'qa' })))
    await waitFor(() => expect(calls).toBe(1))
    act(() => source.emit(taskEvent('tsk_101', 'role_finished', { step: 'qa' })))
    expect(await within(stack()).findByText('Ждёт слияния')).toBeInTheDocument()
    first.resolve(json(200, { ...developing, status: 'reviewing', version: 6 }))
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 50))
    })
    expect(within(stack()).queryByText('Проверка')).not.toBeInTheDocument()
    expect(within(stack()).getByText('Ждёт слияния')).toBeInTheDocument()
  })

  it('запоздалый ответ, начатый до разрыва, не откатывает результат восстановления', async () => {
    const api = backend()
    render(<App />)
    await ready()
    const source = openStream()
    const late = deferred<Response>()
    api.on('GET /api/tasks/tsk_101', () => late.promise)
    act(() => source.emit(taskEvent('tsk_101', 'role_started', { step: 'qa' })))
    await waitFor(() => expect(api.count('GET /api/tasks/tsk_101')).toBe(1))
    api.on('GET /api/tasks', tasks.map((task) =>
      task.id === 'tsk_101' ? { ...task, status: 'awaiting_integration', version: 8 } : task,
    ))
    act(() => source.fail())
    expect(await within(stack()).findByText('Ждёт слияния', {}, SLOW)).toBeInTheDocument()
    late.resolve(json(200, { ...developing, status: 'reviewing', version: 6 }))
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 50))
    })
    expect(within(stack()).getByText('Ждёт слияния')).toBeInTheDocument()
  })

  it('запоздалый ответ очереди не снимает блокировку выпуска', async () => {
    const api = backend()
    render(<App />)
    await ready()
    const source = await connect()
    const first = deferred<Response>()
    let calls = 0
    api.on('GET /api/release-queue', () => ++calls === 1 ? first.promise : json(200, releaseQueue))
    act(() => source.emit(taskEvent('tsk_102', 'release_unblocked', { release_id: 'rel_5' })))
    await waitFor(() => expect(calls).toBe(1))
    act(() => source.emit(taskEvent('tsk_102', 'release_blocked', { release_id: 'rel_5' })))
    expect(await screen.findByText('Выпуск заблокирован после отката rel_5')).toBeInTheDocument()
    await act(async () => {
      first.resolve(json(200, { ...releaseQueue, release_blocked_by: null, blocked_reason: null }))
      await first.promise
    })
    expect(screen.getByText('Выпуск заблокирован после отката rel_5')).toBeInTheDocument()
  })

  it('ответы GET /api/slots в обратном порядке: применяется последний начатый', async () => {
    const api = backend()
    render(<App />)
    await ready()
    const source = await connect()
    expect(team()).toHaveTextContent('Занято мест 2 из 3')
    const first = deferred<Response>()
    let calls = 0
    api.on('GET /api/slots', () => {
      calls += 1
      return calls === 1 ? first.promise : json(200, { used: 3, total: 3 })
    })
    act(() => source.emit(taskEvent('tsk_101', 'status_changed', { from: 'a', to: 'b' })))
    await waitFor(() => expect(calls).toBe(1))
    act(() => source.emit(taskEvent('tsk_102', 'status_changed', { from: 'a', to: 'b' })))
    await waitFor(() => expect(team()).toHaveTextContent('Занято мест 3 из 3'))
    first.resolve(json(200, { used: 1, total: 3 }))
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 50))
    })
    expect(team()).toHaveTextContent('Занято мест 3 из 3')
  })
})

describe('постановка и решения в панели', () => {
  it('принятая задача добавляется в стек и выбирается', async () => {
    const api = backend()
    const created: Task = {
      ...developing,
      id: 'tsk_200',
      title: 'Новая задача из формы',
      status: 'queued',
      version: 1,
      created_at: '2026-10-24T12:00:00Z',
      spec: null,
    }
    api.on('POST /api/tasks', () => json(201, created))
    render(<App />)
    await ready()
    await connect()
    fireEvent.click(screen.getByRole('button', { name: 'Новая задача' }))
    fireEvent.change(screen.getByRole('textbox', { name: 'Текст задачи' }), {
      target: { value: 'Новая задача из формы для vibe-chat.' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Поставить задачу' }))
    expect(await screen.findByRole('heading', { level: 1, name: created.title })).toBeInTheDocument()
    await waitFor(() => expect(screen.getByRole('heading', { level: 1, name: created.title })).toHaveFocus())
    expect(window.location.hash).toBe('#/tasks/tsk_200')
    expect(screen.getByText('Задача принята и ждёт свободного слота.')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('link', { name: 'Все задачи' }))
    await ready()
    const item = within(stack()).getByRole('link', { name: created.title })
    expect(item).toHaveAttribute('href', '#/tasks/tsk_200')
    expect(within(stack()).getAllByRole('link')[0]).toBe(item)
  })

  it('решение по задаче перечитывает задачу после ответа 409', async () => {
    const api = backend()
    api.on('POST /api/tasks/tsk_101/decisions', () =>
      apiError(409, 'version_mismatch', 'Задача изменилась. Обновите карточку и примите решение заново.'),
    )
    render(<App />)
    await ready()
    await connect()
    fireEvent.click(within(stack()).getByRole('link', { name: new RegExp(developing.title) }))
    const before = api.count('GET /api/tasks/tsk_101')
    fireEvent.click(await screen.findByRole('button', { name: 'Отменить задачу' }))
    fireEvent.click(
      within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Отменить задачу' }),
    )
    expect(await screen.findByText(/Задача изменилась/)).toBeInTheDocument()
    await waitFor(() => expect(api.count('GET /api/tasks/tsk_101')).toBe(before + 1))
  })

  it('событие начала слияния обновляет открытую карточку и блокирует отмену', async () => {
    const integrating: Task = {
      ...developing,
      status: 'awaiting_integration',
      pr_number: 7,
      pr_url: 'https://github.com/SlavaPush/vibe-chat-app/pull/7',
      head_sha: 'b7c8d9e0f1a2b3c4d5e6f708192a3b4c5d6e7f80',
      integration_started: true,
    }
    const api = backend()
    api.on('GET /api/tasks', tasks.map((task) => (task.id === developing.id ? integrating : task)))
    api.on('GET /api/tasks/tsk_101', integrating)
    render(<App />)
    await ready()
    const source = openStream()
    fireEvent.click(within(stack()).getByRole('link', { name: new RegExp(developing.title) }))
    expect(await screen.findByRole('button', { name: 'Отменить задачу' })).toBeEnabled()
    api.on('GET /api/tasks/tsk_101', { ...integrating, merge_pending: true, version: integrating.version + 1 })
    act(() =>
      source.emit(taskEvent('tsk_101', 'merge_started', { pr_number: 7, head_sha: integrating.head_sha })),
    )
    await waitFor(() => expect(screen.getByRole('button', { name: 'Отменить задачу' })).toBeDisabled())
    expect(screen.getByRole('button', { name: 'Отменить задачу' })).toHaveAccessibleDescription(
      'Выполняется слияние PR задачи: отмена недоступна.',
    )
  })

  it('участник не видит активных действий по чужой задаче и по выпуску', async () => {
    backend(member)
    render(<App />)
    await ready()
    await connect()
    fireEvent.click(within(stack()).getByRole('link', { name: /Переключатель тёмной темы/ }))
    expect(await screen.findByRole('heading', { name: 'Переключатель тёмной темы в настройках' }))
      .toBeInTheDocument()
    const enabled = screen
      .getAllByRole('button')
      .filter((button) => !button.hasAttribute('disabled'))
      .map((button) => button.textContent)
    expect(enabled).not.toContain('Отменить задачу')
    expect(enabled).not.toContain('Подтвердить выпуск')
    expect(enabled).not.toContain('Откатить')
  })
})

describe('обзор Factory', () => {
  const waiting: Task = { ...developing, status: 'awaiting_spec_approval' }
  const revision = 'a'.repeat(40)
  const review: Task = {
    ...developing,
    id: 'tsk_pr',
    title: 'Изменение серверного API',
    status: 'awaiting_integration',
    head_sha: revision,
    contour: 'server',
    pr_number: 7,
    owner_review: { state: 'requested', head_sha: revision, login: null, comment: null },
  }

  it('до завершения всех запросов не показывает пустой список', async () => {
    const api = backend()
    const queue = deferred<Response>()
    api.on('GET /api/tasks', [])
    api.on('GET /api/release-queue', () => queue.promise)
    render(<App />)
    expect(await screen.findByText('Загружаем задачи и выпуски…')).toHaveAttribute('role', 'status')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(screen.queryByText('Связь потеряна')).not.toBeInTheDocument()
    expect(screen.queryByText('Задач пока нет.')).not.toBeInTheDocument()
    queue.resolve(json(200, releaseQueue))
    expect(await screen.findByText('Задач пока нет.')).toHaveAttribute('role', 'status')
    expect(screen.queryByText('Совпадений нет.')).not.toBeInTheDocument()
  })

  it('ошибку начальной загрузки отличает от пустого списка', async () => {
    const api = backend()
    api.on('GET /api/tasks', () => apiError(503, 'internal_error', 'Нет данных'))
    render(<App />)
    expect(await screen.findByRole('alert')).toHaveTextContent('Не удалось загрузить')
    expect(screen.queryByText('Задач пока нет.')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Новая задача' })).not.toBeInTheDocument()
  })

  it('до открытия SSE и во время второго чтения задач оставляет заказчику только просмотр', async () => {
    const api = backend()
    api.on('GET /api/tasks', [waiting])
    window.history.replaceState(null, '', taskUrl(waiting.id))
    render(<App />)
    await screen.findByRole('heading', { level: 1, name: waiting.title })
    const duringSync = () => {
      expect(screen.getByText('Подключение')).toHaveAttribute('role', 'status')
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
      expect(screen.queryByText('Связь потеряна')).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: 'Утвердить требования' })).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: 'Отменить задачу' })).not.toBeInTheDocument()
      expect(screen.getByText('Вам доступен только просмотр.')).toBeInTheDocument()
    }
    expect(api.count('GET /api/tasks')).toBe(1)
    duringSync()
    const second = deferred<Response>()
    api.on('GET /api/tasks', () => second.promise)
    openStream()
    await waitFor(() => expect(api.count('GET /api/tasks')).toBe(2))
    duringSync()
    second.resolve(json(200, [{ ...developing, version: waiting.version + 1 }]))
    await screen.findByText('На связи')
    expect(screen.queryByRole('button', { name: 'Утвердить требования' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Отменить задачу' })).toBeEnabled()
    expect(api.calls.every((call) => call.method === 'GET')).toBe(true)
  })

  it('до синхронизации скрывает создание задачи и управление выпуском у администратора', async () => {
    const api = backend(participants.find((item) => item.id === 'prt_admin'))
    api.on('GET /api/releases', [...releases, blockedRelease])
    api.on('GET /api/release-queue', releaseQueue)
    render(<App />)
    await ready()
    expect(screen.queryByRole('button', { name: 'Новая задача' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Откатить' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Возобновить выпуск' })).not.toBeInTheDocument()
    await connect()
    expect(screen.getByRole('button', { name: 'Новая задача' })).toBeEnabled()
    expect(screen.getByRole('button', { name: 'Откатить' })).toBeEnabled()
    expect(screen.getByRole('button', { name: 'Возобновить выпуск' })).toBeDisabled()
    expect(api.calls.every((call) => call.method === 'GET')).toBe(true)
  })

  it('показывает ответственного и место решения только для текущих требований и редакции PR', async () => {
    const api = backend()
    api.on('GET /api/tasks', [
      waiting,
      review,
      { ...waiting, id: 'preparing', title: 'Подготовка', spec: null },
      { ...review, id: 'old', title: 'Старая редакция', head_sha: 'b'.repeat(40) },
      { ...review, id: 'merging', title: 'Идёт слияние', merge_pending: true },
      { ...review, id: 'merged', title: 'После слияния', merge_sha: 'c'.repeat(40) },
    ])
    render(<App />)
    const area = await screen.findByRole('region', { name: 'Ждут решения 2' })
    expect(area).not.toHaveTextContent('Вы можете')
    expect(screen.queryByRole('button', { name: 'Новая задача' })).not.toBeInTheDocument()
    await connect()
    expect(area).toHaveTextContent('PR №7 ждёт одобрения владельца на GitHub')
    expect(area).toHaveTextContent('Заказчик в Factory — Мария')
    expect(area).toHaveTextContent('Вы можете утвердить требования или отменить задачу')
    for (const hidden of ['Подготовка', 'Старая редакция', 'Идёт слияние', 'После слияния']) {
      expect(area).not.toHaveTextContent(hidden)
    }
    expect(stack()).toHaveTextContent('Готовим требования')
    expect(stack()).toHaveTextContent('Проверка после слияния')
    expect(within(area).getByRole('link', { name: 'Открыть задачу' })).toHaveAttribute('href', taskUrl(review.id))
    fireEvent.click(within(area).getByRole('link', { name: 'К требованиям' }))
    expect(await screen.findByRole('button', { name: 'Утвердить требования' })).toBeEnabled()
    expect(api.calls.every((call) => call.method === 'GET')).toBe(true)
  })

  it('чужая задача открывается из адресной строки только для просмотра', async () => {
    const api = backend(participants.find((item) => item.id === 'prt_admin'))
    api.on('GET /api/tasks', [waiting])
    window.history.replaceState(null, '', taskUrl(waiting.id))
    render(<App />)
    expect(await screen.findByRole('heading', { level: 1, name: waiting.title })).toHaveFocus()
    await connect()
    expect(screen.getByText('Вам доступен только просмотр.')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Утвердить требования' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Отменить задачу' })).not.toBeInTheDocument()
    expect(api.calls.every((call) => call.method === 'GET')).toBe(true)
  })

  it('переходит к требованиям, возвращает фокус к ссылке, после решения — к строке той же задачи', async () => {
    const api = backend()
    const answer = deferred<Response>()
    const post = `POST /api/tasks/${waiting.id}/decisions`
    api.on('GET /api/tasks', [waiting])
    api.on(post, () => answer.promise)
    render(<App />)
    await ready()
    await connect()
    const link = screen.getByRole('link', { name: 'К требованиям' })
    expect(link).toHaveAttribute('href', taskUrl(waiting.id) + '/spec')
    fireEvent.click(link)
    expect(await screen.findByRole('heading', { name: 'Требования' })).toHaveFocus()
    fireEvent.click(screen.getByRole('link', { name: 'Все задачи' }))
    await waitFor(() => expect(link).toHaveFocus())
    fireEvent.click(link)
    const panel = await screen.findByRole('tabpanel', { name: 'Требования' })
    const approve = within(panel).getByRole('button', { name: 'Утвердить требования' })
    expect(approve).toHaveAccessibleDescription(/Мария.*начнётся разработка/)
    expect(api.count(post)).toBe(0)
    fireEvent.click(approve)
    expect(approve).toBeDisabled()
    expect(screen.getByText('Отправляем решение…').closest('section')).toHaveFocus()
    fireEvent.click(approve)
    expect(api.count(post)).toBe(1)
    api.on(`GET /api/tasks/${waiting.id}`, { ...developing, version: waiting.version + 1 })
    answer.resolve(json(200, { decision_id: 'dec_3' }))
    expect((await screen.findByRole('heading', { name: 'Разработка' })).closest('section')).toHaveFocus()
    expect(api.bodies(post)).toEqual([expect.objectContaining({ decision: 'approve_spec', expected_version: waiting.version })])
    fireEvent.click(screen.getByRole('link', { name: 'Все задачи' }))
    await ready()
    expect(within(stack()).getByRole('link', { name: waiting.title })).toHaveFocus()
    expect(screen.queryByRole('link', { name: 'К требованиям' })).not.toBeInTheDocument()
  })

  it('прямая ссылка на требования не переносит фокус при синхронизации и смене этапа', async () => {
    const api = backend()
    api.on('GET /api/tasks', [waiting])
    window.history.replaceState(null, '', taskUrl(waiting.id) + '/spec')
    render(<App />)
    expect(await screen.findByRole('heading', { name: 'Требования' })).toHaveFocus()
    expect(screen.getByText('Вам доступен только просмотр.')).toBeInTheDocument()
    const selected = screen.getByRole('tab', { name: 'Требования' })
    act(() => selected.focus())
    api.on('GET /api/tasks', [{ ...developing, version: waiting.version + 1 }])
    await connect()
    expect(screen.getByRole('heading', { name: 'Разработка' })).toBeInTheDocument()
    expect(selected).toHaveFocus()
    expect(screen.queryByRole('button', { name: 'Утвердить требования' })).not.toBeInTheDocument()
    expect(api.calls.every((call) => call.method === 'GET')).toBe(true)
  })

  it('без требований фокус на разделе, для неизвестной задачи на сообщении об отсутствии', async () => {
    const api = backend()
    api.on('GET /api/tasks', [{ ...waiting, spec: null }])
    window.history.replaceState(null, '', taskUrl(waiting.id) + '/spec')
    render(<App />)
    expect(await screen.findByRole('heading', { name: 'Требования' })).toHaveFocus()
    await connect()
    expect(screen.getByText('Требования ещё не подготовлены.')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Утвердить требования' })).not.toBeInTheDocument()
    window.location.hash = '#/tasks/absent/spec'
    expect(await screen.findByRole('heading', { name: 'Задача не найдена' })).toHaveFocus()
    expect(api.calls.every((call) => call.method === 'GET')).toBe(true)
  })

  it.each(['смена этапа', 'разрыв SSE'])('возвращает фокус к требованиям, когда исчезает активное утверждение (%s)', async (reason) => {
    const api = backend()
    api.on('GET /api/tasks', [waiting])
    window.history.replaceState(null, '', taskUrl(waiting.id) + '/spec')
    render(<App />)
    const heading = await screen.findByRole('heading', { name: 'Требования' })
    const source = await connect()
    screen.getByRole('button', { name: 'Утвердить требования' }).focus()
    if (reason === 'разрыв SSE') {
      act(() => source.fail())
    } else {
      api.on('GET /api/tasks/' + waiting.id, { ...developing, version: waiting.version + 1 })
      act(() => source.emit(taskEvent(waiting.id, 'status_changed')))
    }
    await waitFor(() => expect(heading).toHaveFocus())
    expect(screen.queryByRole('button', { name: 'Утвердить требования' })).not.toBeInTheDocument()
    expect(api.calls.every((call) => call.method === 'GET')).toBe(true)
  })

  it('первым показывает активный выпуск, при возврате в очередь фокус остаётся на исходной задаче', async () => {
    const api = backend()
    const [pending] = releases
    const active = { ...pending, id: 'rel_now', status: 'deploying', task_id: developing.id }
    api.on('GET /api/releases', [pending, active])
    api.on('GET /api/release-queue', {
      ...releaseQueue, active_release_id: active.id, release_blocked_by: null, blocked_reason: null,
    })
    render(<App />)
    await ready()
    await connect()
    fireEvent.click(screen.getByRole('link', { name: 'История' }))
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Выпуски vibe-chat' })).toHaveFocus())
    const queue = screen.getByRole('region', { name: 'Очередь выпуска' })
    const [current, next] = within(queue).getAllByRole('button')
    expect(current).toHaveTextContent(developing.title)
    fireEvent.click(next)
    expect(await screen.findByText(/Сейчас Factory выполняет другой выпуск/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('link', { name: 'Очередь и история выпусков' }))
    await waitFor(() => expect(next).toHaveFocus())
    window.history.back()
    expect(await screen.findByRole('link', { name: 'Очередь и история выпусков' })).toHaveFocus()
    expect(api.calls.every((call) => call.method === 'GET')).toBe(true)
  })

  it('совместно фильтрует этап и заказчика, сохраняет выбор при возврате, сбрасывает фильтры', async () => {
    const api = backend()
    render(<App />)
    await ready()
    const stage = screen.getByRole('combobox', { name: 'Этап задачи' })
    const owner = screen.getByRole('combobox', { name: 'Заказчик' })
    fireEvent.change(stage, { target: { value: 'developing' } })
    fireEvent.change(owner, { target: { value: tasks[0].owner_id } })
    expect(screen.getByText('Совпадений нет.')).toBeInTheDocument()
    fireEvent.change(owner, { target: { value: developing.owner_id } })
    expect(within(stack()).getAllByRole('link')).toHaveLength(1)
    const link = within(stack()).getByRole('link', { name: developing.title })
    fireEvent.click(link)
    fireEvent.click(await screen.findByRole('link', { name: 'Все задачи' }))
    await waitFor(() => expect(link).toHaveFocus())
    expect(stage).toHaveValue('developing')
    expect(owner).toHaveValue(developing.owner_id)
    fireEvent.click(screen.getByRole('button', { name: 'Сбросить фильтры' }))
    expect(within(stack()).getAllByRole('link')).toHaveLength(tasks.length)
    expect(api.calls.every((call) => call.method === 'GET')).toBe(true)
  })

  it.each([
    ['developing', ''],
    ['', developing.owner_id],
    ['developing', developing.owner_id],
    ['developing', tasks[0].owner_id],
  ])('при сбросе фильтров возвращает фокус к этапу (этап «%s», заказчик «%s»)', async (status, id) => {
    backend()
    render(<App />)
    await ready()
    const filters = screen.getByRole('group', { name: 'Фильтры' })
    const stage = within(filters).getByRole('combobox', { name: 'Этап задачи' })
    const owner = within(filters).getByRole('combobox', { name: 'Заказчик' })
    if (status) fireEvent.change(stage, { target: { value: status } })
    if (id) fireEvent.change(owner, { target: { value: id } })
    if (id === tasks[0].owner_id) expect(screen.getByText('Совпадений нет.')).toBeInTheDocument()
    const reset = within(filters).getByRole('button', { name: 'Сбросить фильтры' })
    reset.focus()
    fireEvent.click(reset)
    expect(reset).not.toBeInTheDocument()
    expect(stage).toHaveFocus()
    expect(stage).toHaveValue('')
    expect(owner).toHaveValue('')
    expect(within(stack()).getAllByRole('link')).toHaveLength(tasks.length)
    const controls = Array.from(filters.querySelectorAll<HTMLElement>('*')).filter(el => el.tabIndex >= 0)
    expect(controls).toEqual([stage, owner])
    for (const control of controls) {
      expect(control).toBeVisible()
      expect(control).toBeEnabled()
      expect(control.tabIndex).toBe(0)
    }
  })

  it('закрывает подтверждение при потере связи и возвращает действия после синхронизации', async () => {
    const api = backend()
    api.on('GET /api/tasks', [waiting])
    render(<App />)
    await ready()
    const source = openStream()
    fireEvent.click(within(stack()).getByRole('link', { name: waiting.title }))
    fireEvent.click(await screen.findByRole('button', { name: 'Отменить задачу' }))
    expect(await screen.findByRole('alertdialog')).toBeInTheDocument()
    act(() => source.fail())
    expect(await screen.findByText(/Данные могут устареть/)).toHaveAttribute('role', 'alert')
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
    await waitFor(() => expect(document.getElementById('task-decision')).toHaveFocus())
    expect(within(document.getElementById('task-decision') as HTMLElement).getByRole('alert'))
      .toHaveTextContent('Подтверждение устарело, решение не отправлено. Связь с Factory потеряна.')
    expect(screen.queryByRole('button', { name: 'Отменить задачу' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Утвердить требования' })).not.toBeInTheDocument()
    await waitFor(() => expect(FakeEventSource.all(STREAM)).toHaveLength(2), SLOW)
    expect(screen.queryByRole('button', { name: 'Утвердить требования' })).not.toBeInTheDocument()
    openStream()
    expect(await screen.findByRole('button', { name: 'Утвердить требования' })).toBeEnabled()
    expect(api.calls.every((call) => call.method === 'GET')).toBe(true)
  })

  it('новая версия по SSE без смены доступности оставляет подтверждение отмены открытым', async () => {
    const api = backend()
    api.on('GET /api/tasks/' + developing.id, { ...developing, version: developing.version + 1 })
    api.on('POST /api/tasks/tsk_101/decisions', () =>
      apiError(409, 'version_mismatch', 'Задача изменилась. Обновите карточку и примите решение заново.'),
    )
    render(<App />)
    await ready()
    const source = openStream()
    fireEvent.click(within(stack()).getByRole('link', { name: developing.title }))
    fireEvent.click(await screen.findByRole('button', { name: 'Отменить задачу' }))
    const dialog = await screen.findByRole('alertdialog')
    const before = api.count('GET /api/tasks/' + developing.id)
    act(() => source.emit(taskEvent(developing.id, 'role_started')))
    await waitFor(() => expect(api.count('GET /api/tasks/' + developing.id)).toBe(before + 1), SLOW)
    await waitFor(() => expect(screen.getByText('Версия задачи').nextElementSibling).toHaveTextContent(String(developing.version + 1)))
    expect(screen.getByRole('alertdialog')).toBe(dialog)
    expect(api.calls.every((call) => call.method === 'GET')).toBe(true)
    fireEvent.click(within(dialog).getByRole('button', { name: 'Отменить задачу' }))
    await waitFor(() => expect(api.count('POST /api/tasks/tsk_101/decisions')).toBe(1))
    expect(api.bodies('POST /api/tasks/tsk_101/decisions')[0]).toMatchObject({ decision: 'cancel', expected_version: developing.version + 1 })
  })

  it('смена этапа по SSE закрывает подтверждение отмены, называет причину и не отправляет решение', async () => {
    const api = backend()
    api.on('GET /api/tasks/' + developing.id, { ...developing, status: 'awaiting_release', version: developing.version + 1 })
    render(<App />)
    await ready()
    const source = openStream()
    fireEvent.click(within(stack()).getByRole('link', { name: developing.title }))
    fireEvent.click(await screen.findByRole('button', { name: 'Отменить задачу' }))
    expect(await screen.findByRole('alertdialog')).toBeInTheDocument()
    act(() => source.emit(taskEvent(developing.id, 'status_changed')))
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument(), SLOW)
    const decision = document.getElementById('task-decision') as HTMLElement
    await waitFor(() => expect(decision).toHaveFocus())
    expect(within(decision).getByRole('alert')).toHaveTextContent(/^Подтверждение устарело, решение не отправлено\. /)
    expect(api.calls.every((call) => call.method === 'GET')).toBe(true)
  })

  it('проверяет адрес QA и исключает учётные данные, относительные и невалидные адреса', () => {
    expect(qaUrl('https://qa.example/')).toBe('https://qa.example/')
    expect(qaUrl('http://127.0.0.1:18439')).toBe('http://127.0.0.1:18439/')
    for (const value of [
      undefined, '', '/qa', '//qa.example/', 'https:///qa', 'https://host/some path',
      'https://user@qa.example', 'https://user:pass@qa.example', 'ftp://qa.example',
      'https://qa.example:65536', 'https://qa.example\\other', 'javascript:alert(1)',
    ]) expect(qaUrl(value)).toBeNull()
  })
})

describe('переходы внутри обзора', () => {
  it('повторное «История» при адресе #releases снова ведёт к заголовку выпусков с видимым фокусом', async () => {
    backend()
    window.history.replaceState(null, '', '#releases')
    render(<App />)
    await ready()
    await connect()
    const heading = screen.getByRole('heading', { name: 'Выпуски vibe-chat' })
    const link = screen.getByRole('link', { name: 'История' })
    link.focus()
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    expect(fireEvent.click(link)).toBe(false)
    expect(heading).toHaveFocus()
    expect(focus).toHaveBeenLastCalledWith({ preventScroll: true, focusVisible: true })
    expect(window.location.hash).toBe('#releases')
    focus.mockRestore()
  })

  it('после входа заголовок обзора получает фокус без видимой рамки', async () => {
    const api = backend(null)
    let session = false
    api.on('GET /api/me', () => (session ? json(200, maria) : unauthorized()))
    api.on('POST /api/factory-session', () => {
      session = true
      return json(200, maria)
    })
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    render(<App />)
    await login()
    await ready()
    const heading = screen.getByRole('heading', { name: 'Задачи и выпуски' })
    expect(heading).toHaveFocus()
    expect(focus.mock.calls[focus.mock.contexts.lastIndexOf(heading)]).toEqual([{ preventScroll: true, focusVisible: false }])
    focus.mockRestore()
  })
})
