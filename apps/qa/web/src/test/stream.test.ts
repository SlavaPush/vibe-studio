import { describe, expect, it, vi } from 'vitest'
import type { QaEvent } from '@/api/types'
import { accept, newMemory, openStream, type StreamState } from '@/lib/stream'
import { apiError, example, examples, fakeApi, json, signedIn, unauthorized } from '@/test/fake-api'

const PATH = '/api/tasks/tsk_1/events'
const cancelEvents = () => structuredClone(examples['Event[]'][0]) as QaEvent[]

function resumed() {
  const memory = newMemory()
  const [processed] = cancelEvents()
  memory.seqs.set('tsk_1', processed.seq)
  memory.lastId = processed.event_id
  return memory
}

function start(memory = newMemory()) {
  const received: QaEvent[] = []
  const states: StreamState[] = []
  const resync = vi.fn(async () => undefined)
  const onReset = vi.fn()
  const stop = openStream({
    checkSession: () => true,
    path: PATH,
    memory,
    keep: true,
    resync,
    onReset,
    onEvent: (event) => received.push(event),
    onState: (state) => states.push(state),
  })
  return { received, states, resync, onReset, stop, memory }
}

describe('поток событий по контракту', () => {
  it('продолжает с Last-Event-ID и принимает первое сообщение из примера', async () => {
    const api = fakeApi()
    const run = start(resumed())
    await vi.waitFor(() => expect(api.stream(PATH)).toBeDefined())
    expect(api.requests(`GET ${PATH}`)[0].headers['Last-Event-ID']).toBe('102')
    const [, cancelRequested] = cancelEvents()
    api.stream(PATH).write(
      `id: 103\nevent: qa_event\ndata: ${JSON.stringify(cancelRequested)}\n\n: ping\n\n`,
    )
    await vi.waitFor(() => expect(run.received).toEqual([cancelRequested]))
    expect(run.states.at(-1)).toBe('open')
    run.stop()
  })

  it('пропускает дубликат и событие другой задачи не ломает порядок seq', () => {
    const memory = resumed()
    const [processed, ...next] = cancelEvents()
    expect(accept(memory, processed)).toBe(false)
    expect(next.map((event) => accept(memory, event, true))).toEqual([true, true, true])
    expect(accept(memory, next[0])).toBe(false)
    expect(memory.lastId).toBe(106)
    expect(memory.events.map((event) => event.event_id)).toEqual([103, 105, 106])
  })

  it('при разрыве проверяет сеанс, перечитывает данные и продолжает с последнего номера', async () => {
    const api = fakeApi()
    signedIn(api)
    const run = start(resumed())
    await vi.waitFor(() => expect(api.stream(PATH)).toBeDefined())
    const [, first, second] = cancelEvents()
    api.stream(PATH).send(first)
    await vi.waitFor(() => expect(run.received).toHaveLength(1))
    api.stream(PATH).end()
    await vi.waitFor(() => expect(api.streams(PATH)).toHaveLength(2))
    expect(run.states).toContain('lost')
    expect(api.count('GET /api/me')).toBe(1)
    expect(run.resync).toHaveBeenCalledTimes(1)
    expect(api.requests(`GET ${PATH}`)[1].headers['Last-Event-ID']).toBe('103')
    api.stream(PATH).send(first)
    api.stream(PATH).send(second)
    await vi.waitFor(() => expect(run.received.map((event) => event.event_id)).toEqual([103, 105]))
    run.stop()
  })

  it('при нарушении порядка seq читает заново от последнего непрерывного участка', async () => {
    const api = fakeApi()
    signedIn(api)
    const run = start(resumed())
    await vi.waitFor(() => expect(api.stream(PATH)).toBeDefined())
    const [, , , last] = cancelEvents()
    api.stream(PATH).send(last)
    await vi.waitFor(() => expect(api.streams(PATH)).toHaveLength(2))
    expect(run.received).toEqual([])
    expect(api.requests(`GET ${PATH}`)[1].headers['Last-Event-ID']).toBe('102')
    run.stop()
  })

  it('начинает общий поток с номера из обзора и принимает событие с любым seq', async () => {
    const api = fakeApi()
    const received: QaEvent[] = []
    const memory = newMemory()
    const stop = openStream({
      checkSession: () => true,
      path: '/api/events',
      memory,
      start: async () => 102,
      resync: async () => undefined,
      onEvent: (event) => received.push(event),
      onState: () => undefined,
    })
    await vi.waitFor(() => expect(api.stream('/api/events')).toBeDefined())
    expect(api.requests('GET /api/events')[0].headers['Last-Event-ID']).toBe('102')
    const [, cancelRequested] = cancelEvents()
    api.stream('/api/events').write(`id: 103\nevent: qa_event\ndata: ${JSON.stringify(cancelRequested)}\n\n`)
    await vi.waitFor(() => expect(received).toEqual([cancelRequested]))
    stop()
  })

  it.each([
    [409, 'cursor_invalid'],
    [422, 'validation_error'],
  ])('при %i %s сбрасывает курсор и загружает историю заново', async (status, code) => {
    const api = fakeApi()
    signedIn(api)
    api.on(`GET ${PATH}`, () => {
      api.off(`GET ${PATH}`)
      return apiError(status, code, 'Номер события не принят.')
    })
    const run = start(resumed())
    await vi.waitFor(() => expect(run.onReset).toHaveBeenCalled())
    expect(run.memory.lastId).toBe(0)
    expect(run.memory.events).toEqual([])
    await vi.waitFor(() => expect(api.count(`GET ${PATH}`)).toBeGreaterThanOrEqual(2))
    const retried = api.requests(`GET ${PATH}`)[1]
    expect(retried.headers['Last-Event-ID']).toBeUndefined()
    run.stop()
  })

  it('игнорирует запоздалый начальный курсор после закрытия потока', async () => {
    const api = fakeApi()
    const memory = newMemory()
    const stop = openStream({
      checkSession: () => true,
      path: '/api/events', memory, start: async () => 49, resync: async () => undefined,
      onEvent: vi.fn(), onState: vi.fn(),
    })
    stop()
    memory.lastId = 50
    await Promise.resolve()
    expect(memory.lastId).toBe(50)
    expect(api.count('GET /api/events')).toBe(0)
  })

  it('не принимает событие, прочитанное после закрытия потока', async () => {
    const api = fakeApi()
    const run = start(resumed())
    await vi.waitFor(() => expect(run.states.at(-1)).toBe('open'))
    api.stream(PATH).send(cancelEvents()[1])
    run.stop()
    await Promise.resolve()
    expect(run.memory.lastId).toBe(102)
    expect(run.received).toEqual([])
  })

  it('при 503 ждёт восстановления доступа', async () => {
    const api = fakeApi()
    let available = false
    api.on('GET /api/me', () =>
      available ? json(200, example('Participant')) : apiError(503, 'access_unavailable', 'Проверка доступа временно недоступна. Повторите позже.'),
    )
    api.on(`GET ${PATH}`, () => apiError(503, 'access_unavailable', 'Проверка доступа временно недоступна. Повторите позже.'))
    const run = start()
    await vi.waitFor(() => expect(api.count('GET /api/me')).toBeGreaterThanOrEqual(2))
    expect(run.states).toContain('unavailable')
    expect(run.resync).not.toHaveBeenCalled()
    api.off(`GET ${PATH}`)
    available = true
    await vi.waitFor(() => expect(run.states.at(-1)).toBe('open'))
    expect(run.resync).toHaveBeenCalled()
    run.stop()
  })

  it('при 401 прекращает подключение', async () => {
    const api = fakeApi()
    api.on(`GET ${PATH}`, () => unauthorized())
    const run = start()
    await vi.waitFor(() => expect(api.count(`GET ${PATH}`)).toBe(1))
    await new Promise((done) => setTimeout(done, 50))
    expect(api.count(`GET ${PATH}`)).toBe(1)
    expect(api.count('GET /api/me')).toBe(0)
    run.stop()
  })
})
