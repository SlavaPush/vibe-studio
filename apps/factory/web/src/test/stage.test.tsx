import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Run } from '@/api/client'
import type { Participant, ReleaseCandidate, ReleaseQueueState, StageState } from '@/api/types'
import App from '@/App'
import { ReleaseQueue, ReleaseSummary } from '@/components/factory/ReleaseQueue'
import { STAGE_POLL_MS } from '@/lib/factory-state'
import { participants, releaseQueue, releases, tasks } from '@/mocks/data'
import { FakeEventSource, fakeApi, installEventSource, json, unauthorized } from '@/test/fake-api'

const maria = participants.find((participant) => participant.id === 'prt_maria') as Participant
const published = releases.find((release) => release.is_published) as ReleaseCandidate
const pending = releases.find((release) => release.status === 'pending') as ReleaseCandidate
const freeQueue: ReleaseQueueState = { ...releaseQueue, release_blocked_by: null, blocked_reason: null }
const direct: Run = (operation) => operation()
const NOW = '2026-12-21T12:00:00Z'
const WAIT = 'stage удерживает обращение №42 (run run_5c1d2e3f4a5b, Мария): деплой не начат.'
const RELEASING = 'Реестр сред недоступен, шаг «освобождение доступа» не выполнен: доступ к stage удерживается.'
const REGISTERING = 'Реестр сред недоступен, шаг «регистрация версии» не выполнен: доступ к stage удерживается.'

function renderReleases(list: ReleaseCandidate[]) {
  render(
    <ReleaseQueue releases={list} tasks={tasks} queue={freeQueue} participant={maria} run={direct}
      onRefresh={vi.fn()} onOpenTask={vi.fn()} qa="https://qa.example/" />,
  )
}

const row = (id: string) => screen.getByText(id, { selector: 'span.font-medium' }).closest('li') as HTMLElement
const stageCell = (id: string) => within(row(id)).getByText('Доступ к stage').nextElementSibling as HTMLElement
const verifyCell = (id: string) => within(row(id)).getByText('Проверка после деплоя').nextElementSibling as HTMLElement

describe('доступ к stage в карточке выпуска', () => {
  it.each([
    ['requesting', null, 'Запрашивает доступ, инициатор Vibe Factory'],
    ['waiting', WAIT, `Ждёт доступа, инициатор Vibe Factory${WAIT}`],
    ['held', null, 'Держит stage, инициатор Vibe Factory'],
    ['held', REGISTERING, `Держит stage, инициатор Vibe Factory${REGISTERING}`],
    ['released', null, 'Доступ освобождён, инициатор Vibe Factory'],
  ] as const)('состояние %s показано с инициатором и причиной без изменений', (state, wait, text) => {
    renderReleases([{ ...pending, stage_state: state as StageState, stage_wait: wait, stage_initiator: 'Vibe Factory' }])
    expect(stageCell(pending.id).textContent).toBe(text)
  })

  it('без обращения строки доступа нет', () => {
    renderReleases([{ ...pending, stage_state: null, stage_wait: null, stage_initiator: null }, { ...published, stage_state: undefined }])
    expect(within(row(pending.id)).queryByText('Доступ к stage')).not.toBeInTheDocument()
    expect(within(row(published.id)).queryByText('Доступ к stage')).not.toBeInTheDocument()
  })

  it('инициатор ручного отката показан по имени участника', () => {
    renderReleases([{ ...pending, kind: 'rollback', stage_state: 'waiting', stage_wait: WAIT, stage_initiator: 'Иван' }])
    expect(stageCell(pending.id)).toHaveTextContent('Ждёт доступа, инициатор Иван')
  })

  it.each(['requesting', 'waiting', 'held'] as const)('Н-8: %s с шагом «освобождение доступа» показан нейтрально', (state) => {
    renderReleases([{ ...pending, stage_state: state, stage_wait: RELEASING, stage_initiator: 'Vibe Factory' }])
    const cell = stageCell(pending.id)
    expect(cell).toHaveTextContent('Освобождение доступа не подтверждено, инициатор Vibe Factory')
    expect(cell).not.toHaveTextContent('Ждёт доступа')
    expect(cell).not.toHaveTextContent('Держит stage')
    expect(within(cell).getByText(RELEASING)).toHaveClass('text-muted-foreground')
    expect(cell).toHaveTextContent('Очередь этого обращения не ждёт, действующего держателя показывает реестр сред.')
  })
})

function summary(list: ReleaseCandidate[], queue: ReleaseQueueState = freeQueue) {
  return render(<ReleaseSummary releases={list} tasks={tasks} queue={queue} updatedAt={NOW} qa="https://qa.example/" />)
}

const aside = () => screen.getByRole('complementary', { name: 'Очередь выпусков' })

describe('кто держит stage в сводке очереди выпусков', () => {
  it('выпуск с held после результата назван держателем', () => {
    summary([{ ...published, stage_state: 'held', stage_wait: REGISTERING, stage_initiator: 'Vibe Factory' }])
    expect(within(aside()).getByText(/stage держит выпуск rel_6/)).toHaveTextContent(
      `stage держит выпуск rel_6, инициатор Vibe Factory. ${REGISTERING}`,
    )
  })

  it('ожидающий кандидат показывает причину ожидания', () => {
    summary([{ ...pending, stage_state: 'waiting', stage_wait: WAIT, stage_initiator: 'Vibe Factory' }])
    expect(within(aside()).getByText(`Ждёт доступа. ${WAIT}`)).toBeInTheDocument()
    expect(within(aside()).queryByText(/stage держит/)).not.toBeInTheDocument()
  })

  it('Н-8: устаревшее удержание не называется держателем', () => {
    summary([
      { ...published, stage_state: 'held', stage_wait: RELEASING, stage_initiator: 'Vibe Factory' },
      { ...pending, stage_state: 'waiting', stage_wait: RELEASING, stage_initiator: 'Vibe Factory' },
    ])
    expect(within(aside()).queryByText(/stage держит/)).not.toBeInTheDocument()
    const line = within(aside()).getByText(`Освобождение доступа не подтверждено. ${RELEASING}`)
    expect(line).toHaveClass('summary')
  })

  it('освобождённый доступ и отсутствие обращения в сводке не показываются', () => {
    summary([{ ...published, stage_state: 'released' }, { ...pending, stage_state: null }])
    expect(within(aside()).queryByText(/stage держит|Ждёт доступа|Доступ освобождён/)).not.toBeInTheDocument()
  })
})

describe('исправность сервиса и точный SHA', () => {
  it('подтверждённая версия: проверка пройдена и есть ссылка', () => {
    renderReleases([published])
    expect(verifyCell(published.id)).toHaveTextContent('пройдена (попыток: 2)')
  })

  it('сервис отвечает, но проверка относится к другому commit: видны ожидаемый и наблюдаемый SHA', () => {
    const other = { ...published, verify: { ...published.verify!, expected_sha: pending.commit_sha } }
    renderReleases([other])
    expect(verifyCell(published.id).textContent).toBe(
      'сервис отвечает, совпадение сборки с commit не подтверждено, проверка относится к другому commit. ' +
      `Ожидался ${pending.commit_sha}, /api/version: a1b2c3d, страница: a1b2c3d`,
    )
    expect(verifyCell(published.id)).not.toHaveClass('text-destructive')
    expect(verifyCell(published.id)).not.toHaveTextContent('пройдена')
  })

  it('наблюдаемого SHA нет в ответе: так и сказано', () => {
    renderReleases([{ ...published, verify: { ...published.verify!, version: null, page_version: null } }])
    expect(verifyCell(published.id)).toHaveTextContent(
      `Ожидался ${published.commit_sha}, /api/version: нет данных, страница: нет данных`,
    )
  })

  it('сводка не обещает проверенную сборку без подтверждения', () => {
    summary([{ ...published, verify: { ...published.verify!, version: 'ffffff0' } }])
    expect(within(aside()).getByText('Сборка не подтверждена проверкой')).toBeInTheDocument()
    expect(within(aside()).queryByRole('link', { name: /Проверки в QA Studio/ })).not.toBeInTheDocument()
  })
})

const STREAM = '/api/events'

describe('периодическое перечитывание выпусков', () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
  })
  afterEach(() => {
    vi.useRealTimers()
  })

  function backend(list: ReleaseCandidate[]) {
    installEventSource()
    const api = fakeApi()
    let current: Participant | null = maria
    api.on('GET /api/me', () => (current ? json(200, current) : unauthorized()))
    api.on('GET /api/tasks', tasks)
    api.on('GET /api/releases', list)
    api.on('GET /api/release-queue', freeQueue)
    api.on('GET /api/merge-queue', { slot_task_id: null, release_blocked_by: null, entries: [] })
    api.on('GET /api/slots', { used: 1, total: 3 })
    api.on('DELETE /api/factory-session', () => {
      current = null
      return new Response(null, { status: 204 })
    })
    return api
  }

  async function connect() {
    await screen.findByRole('heading', { name: 'Задачи и выпуски' })
    act(() => FakeEventSource.last(STREAM).open())
    await screen.findByText('На связи')
  }

  const tick = () => act(async () => { await vi.advanceTimersByTimeAsync(STAGE_POLL_MS) })
  const waiting = { ...pending, stage_state: 'waiting' as const, stage_wait: WAIT, stage_initiator: 'Vibe Factory' }

  it('перечитывает, пока есть открытое обращение, и останавливается после освобождения', async () => {
    const api = backend([waiting, published])
    render(<App />)
    await connect()
    const before = api.count('GET /api/releases')
    await tick()
    await waitFor(() => expect(api.count('GET /api/releases')).toBe(before + 1))
    expect(api.count('GET /api/release-queue')).toBeGreaterThan(1)
    api.on('GET /api/releases', [{ ...waiting, version: waiting.version + 1, stage_state: 'released', stage_wait: null }, published])
    await tick()
    await waitFor(() => expect(within(screen.getByRole('complementary', { name: 'Очередь выпусков' })).queryByText(/Ждёт доступа/)).not.toBeInTheDocument())
    const after = api.count('GET /api/releases')
    await tick()
    await tick()
    expect(api.count('GET /api/releases')).toBe(after)
  })

  it('без открытых обращений не перечитывает', async () => {
    const api = backend([{ ...pending, stage_state: null }, { ...published, stage_state: 'released' }])
    render(<App />)
    await connect()
    const before = api.count('GET /api/releases')
    await tick()
    await tick()
    expect(api.count('GET /api/releases')).toBe(before)
  })

  it('останавливается при выходе', async () => {
    const api = backend([waiting, published])
    render(<App />)
    await connect()
    fireEvent.click(screen.getByRole('button', { name: /^Профиль,/ }))
    fireEvent.click(screen.getByRole('button', { name: 'Выйти' }))
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Выйти' }))
    await screen.findByRole('heading', { name: 'Вход в Factory' })
    const before = api.count('GET /api/releases')
    await tick()
    await tick()
    expect(api.count('GET /api/releases')).toBe(before)
  })
})
