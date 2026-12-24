import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import type { Run } from '@/api/client'
import type { MergeQueueState, Participant, ReleaseCandidate, ReleaseQueueState, Task } from '@/api/types'
import App from '@/App'
import { MergeQueueSummary } from '@/components/factory/MergeQueue'
import { ReleaseQueue, ReleaseSummary } from '@/components/factory/ReleaseQueue'
import { TaskCard } from '@/components/factory/TaskCard'
import { mergeQueue, participants, releaseQueue, releases, tasks } from '@/mocks/data'
import {
  FakeEventSource,
  deferred,
  fakeApi,
  installEventSource,
  json,
  taskEvent,
  unauthorized,
} from '@/test/fake-api'

const maria = participants.find((participant) => participant.id === 'prt_maria') as Participant
const admin = participants.find((participant) => participant.id === 'prt_admin') as Participant
const developing = tasks.find((task) => task.id === 'tsk_101') as Task
const awaiting = tasks.find((task) => task.id === 'tsk_102') as Task
const published = releases.find((release) => release.is_published) as ReleaseCandidate
const pending = releases.find((release) => release.status === 'pending') as ReleaseCandidate
const freeQueue: ReleaseQueueState = { ...releaseQueue, release_blocked_by: null, blocked_reason: null }
const direct: Run = (operation) => operation()
const NOW = '2026-12-21T12:00:00Z'

const ownQueue: MergeQueueState = {
  slot_task_id: awaiting.id,
  release_blocked_by: null,
  entries: [
    { ...mergeQueue.entries[0], task_id: awaiting.id },
    { ...mergeQueue.entries[1], task_id: developing.id, wait_reason: `Место слияния занято задачей ${awaiting.id}.` },
    mergeQueue.entries[2],
  ],
}

const emptyQueue: MergeQueueState = { slot_task_id: null, release_blocked_by: null, entries: [] }

function summary(queue: MergeQueueState | null) {
  return render(<MergeQueueSummary queue={queue} tasks={tasks} updatedAt={NOW} />)
}

const mergeRegion = () => screen.getByRole('region', { name: 'Очередь слияний' })

describe('очередь слияний', () => {
  it('показывает задачи в порядке ответа API с состоянием и причиной ожидания', () => {
    summary(ownQueue)
    const items = within(mergeRegion()).getAllByRole('listitem')
    expect(items).toHaveLength(3)
    expect(items[0]).toHaveTextContent('Проверка после слияния')
    expect(within(items[0]).getByRole('link', { name: awaiting.title })).toHaveAttribute('href', '#/tasks/tsk_102')
    expect(items[0]).toHaveTextContent('слит в d4e5f6a')
    expect(items[1]).toHaveTextContent('№1 · Ждёт места')
    expect(items[1]).toHaveTextContent('Место слияния занято задачей tsk_102.')
    expect(within(items[1]).getByRole('link', { name: developing.title })).toBeInTheDocument()
    expect(items[2]).toHaveTextContent('Ждёт владельца')
    expect(items[2]).toHaveTextContent('Задача tsk_c90e')
    expect(items[2]).toHaveTextContent('Ждёт одобрения владельца: место не занимает.')
    expect(within(items[2]).queryByRole('link')).not.toBeInTheDocument()
  })

  it('пример контракта показывает текст wait_reason без изменений', () => {
    summary(mergeQueue)
    for (const entry of mergeQueue.entries) {
      if (entry.wait_reason) expect(within(mergeRegion()).getByText(entry.wait_reason)).toBeInTheDocument()
    }
  })

  it('различает загрузку, пустую очередь и блокировку после отката', () => {
    const view = summary(null)
    expect(within(mergeRegion()).getByText('Загружаем очередь слияний…')).toBeInTheDocument()
    view.rerender(<MergeQueueSummary queue={emptyQueue} tasks={tasks} updatedAt={NOW} />)
    expect(within(mergeRegion()).getByText('Очередь слияний пуста.')).toBeInTheDocument()
    view.rerender(<MergeQueueSummary queue={{ ...emptyQueue, release_blocked_by: 'rel_5' }} tasks={tasks} updatedAt={NOW} />)
    expect(within(mergeRegion()).getByText('Слияния ждут проверки revert-PR после отката rel_5.')).toBeInTheDocument()
  })

  it('не выдумывает строку для задачи на месте слияния, которой нет в списке', () => {
    summary({ ...emptyQueue, slot_task_id: 'tsk_gone' })
    expect(within(mergeRegion()).getByText('Обновляем сведения о задаче на месте слияния.')).toBeInTheDocument()
    expect(within(mergeRegion()).queryByRole('listitem')).not.toBeInTheDocument()
  })

  it('карточка задачи называет её место в очереди слияний и причину ожидания', () => {
    const task: Task = { ...developing, status: 'awaiting_integration', pr_url: 'https://github.com/o/r/pull/9' }
    render(<TaskCard task={task} participant={maria} run={direct} onRefresh={vi.fn()} mergeQueue={ownQueue} />)
    expect(screen.getByText('Очередь слияний: №1 · Ждёт места. Место слияния занято задачей tsk_102.')).toBeInTheDocument()
  })
})

function renderReleases(list: ReleaseCandidate[]) {
  const onOpenTask = vi.fn()
  render(
    <ReleaseQueue
      releases={list}
      tasks={tasks}
      queue={freeQueue}
      participant={maria}
      run={direct}
      onRefresh={vi.fn()}
      onOpenTask={onOpenTask}
    />,
  )
  return { onOpenTask }
}

const item = (id: string) => screen.getByText(id, { selector: 'span.font-medium' }).closest('li') as HTMLElement

describe('состав версии', () => {
  it('перечисляет кандидатов, вошедших в опубликованную версию, и открывает их задачи', () => {
    const included: ReleaseCandidate = { ...pending, id: 'rel_5', status: 'superseded', superseded_by: published.id }
    const { onOpenTask } = renderReleases([published, included])
    const own = item(published.id)
    const list = within(own).getByText('Состав версии').nextElementSibling as HTMLElement
    expect(within(list).getAllByRole('listitem').map((entry) => entry.textContent)).toEqual([
      `${published.id} · задача ${published.task_id}`,
      `rel_5 · ${awaiting.title}`,
    ])
    fireEvent.click(within(list).getByRole('button', { name: awaiting.title }))
    expect(onOpenTask).toHaveBeenCalledWith(awaiting.id)
    expect(within(item('rel_5')).queryByText('Состав версии')).not.toBeInTheDocument()
    expect(within(item('rel_5')).getByText('В составе').nextElementSibling).toHaveTextContent('rel_6')
  })
})

describe('подтверждение опубликованной версии', () => {
  it('после автоматического отката показывает результат проверки восстановленной версии', () => {
    const target = pending.commit_sha
    const failed: ReleaseCandidate = {
      ...published,
      id: 'rel_9',
      status: 'failed',
      is_published: false,
      verify: { ...published.verify!, ok: false },
      rollback: {
        target_sha: target, target_deploy_id: 'dep_old', render_deploy_id: 'dep_rb', render_status: 'live',
        started_at: '2026-10-22T18:14:00Z', finished_at: '2026-10-22T18:20:00Z', error: null,
        verify: { ...published.verify!, expected_sha: target, version: target.slice(0, 7) },
      },
    }
    renderReleases([failed])
    const own = within(item('rel_9'))
    expect(own.getByText('Проверка после деплоя').nextElementSibling).toHaveTextContent('не пройдена')
    expect(own.getByText('Состояние отката').nextElementSibling)
      .toHaveTextContent(`к ${target.slice(0, 7)}, Render: live, проверка пройдена`)
  })

  it('сводка очереди выпусков предупреждает, только если опубликованная версия не подтверждена', () => {
    const view = render(<ReleaseSummary releases={[published]} tasks={tasks} queue={freeQueue} updatedAt={NOW} />)
    const aside = screen.getByRole('complementary', { name: 'Очередь выпусков на stage' })
    expect(within(aside).queryByText('Сборка не подтверждена проверкой')).not.toBeInTheDocument()
    const unconfirmed = { ...published, verify: { ...published.verify!, expected_sha: pending.commit_sha } }
    view.rerender(<ReleaseSummary releases={[unconfirmed]} tasks={tasks} queue={freeQueue} updatedAt={NOW} />)
    expect(within(aside).getByText('Сборка не подтверждена проверкой')).toBeInTheDocument()
    expect(within(aside).getByText('Опубликовано сейчас', { exact: false })).toBeInTheDocument()
  })
})

const STREAM = '/api/events'

function backend(queue: MergeQueueState = ownQueue) {
  installEventSource()
  const api = fakeApi()
  let current: Participant | null = maria
  api.on('GET /api/me', () => (current ? json(200, current) : unauthorized()))
  api.on('GET /api/tasks', tasks)
  api.on('GET /api/releases', releases)
  api.on('GET /api/release-queue', freeQueue)
  api.on('GET /api/merge-queue', queue)
  api.on('GET /api/slots', { used: 2, total: 3 })
  api.on('DELETE /api/factory-session', () => {
    current = null
    return new Response(null, { status: 204 })
  })
  api.on('POST /api/factory-session', () => {
    current = admin
    return json(200, admin)
  })
  for (const task of tasks) api.on(`GET /api/tasks/${task.id}`, task)
  return api
}

async function connect() {
  await screen.findByRole('region', { name: 'Очередь слияний' })
  const source = FakeEventSource.last(STREAM)
  act(() => source.open())
  await screen.findByText('На связи')
  return source
}

describe('очередь слияний в панели', () => {
  it('загружает очередь при входе и показывает её в сводке выпусков', async () => {
    const api = backend()
    render(<App />)
    await connect()
    expect(api.count('GET /api/merge-queue')).toBeGreaterThanOrEqual(1)
    const aside = screen.getByRole('complementary', { name: 'Очередь выпусков на stage' })
    expect(within(aside).getByRole('region', { name: 'Очередь слияний' })).toHaveTextContent('Место слияния занято задачей tsk_102.')
  })

  it.each([
    ['pr_merged', {}],
    ['checks_status', {}],
    ['owner_review', {}],
    ['release_blocked', { release_id: 'rel_5' }],
    ['release_unblocked', { release_id: 'rel_5' }],
    ['role_finished', { step: 'merge_queue', outcome: 'ok' }],
  ] as const)('событие %s перечитывает очередь слияний', async (type, payload) => {
    const api = backend()
    render(<App />)
    const source = await connect()
    const before = api.count('GET /api/merge-queue')
    api.on('GET /api/merge-queue', { ...ownQueue, entries: [{ ...ownQueue.entries[1], position: 1, wait_reason: 'Новая причина ожидания.' }] })
    act(() => source.emit(taskEvent('tsk_101', type, payload)))
    expect(await screen.findByText('Новая причина ожидания.')).toBeInTheDocument()
    expect(api.count('GET /api/merge-queue')).toBe(before + 1)
  })

  it('прочие события очередь слияний не перечитывают', async () => {
    const api = backend()
    render(<App />)
    const source = await connect()
    const before = api.count('GET /api/merge-queue')
    act(() => source.emit(taskEvent('tsk_101', 'role_finished', { step: 'implement', outcome: 'ok' })))
    act(() => source.emit(taskEvent('tsk_101', 'role_started', { step: 'merge_queue' })))
    await waitFor(() => expect(api.count('GET /api/tasks/tsk_101')).toBe(1))
    expect(api.count('GET /api/merge-queue')).toBe(before)
  })

  it('поздний ответ прежнего запроса не заменяет более новый', async () => {
    const api = backend()
    render(<App />)
    const source = await connect()
    const late = deferred<Response>()
    api.on('GET /api/merge-queue', () => late.promise)
    act(() => source.emit(taskEvent('tsk_101', 'pr_merged')))
    await waitFor(() => expect(api.count('GET /api/merge-queue')).toBe(2))
    api.on('GET /api/merge-queue', emptyQueue)
    act(() => source.emit(taskEvent('tsk_101', 'checks_status')))
    expect(await screen.findByText('Очередь слияний пуста.')).toBeInTheDocument()
    await act(async () => late.resolve(json(200, ownQueue)))
    expect(screen.getByText('Очередь слияний пуста.')).toBeInTheDocument()
  })

  it('после выхода очередь слияний прежнего участника не показывается новому', async () => {
    const api = backend()
    render(<App />)
    await connect()
    expect(screen.getByText('Место слияния занято задачей tsk_102.')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /^Профиль,/ }))
    fireEvent.click(screen.getByRole('button', { name: 'Выйти' }))
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Выйти' }))
    expect(await screen.findByRole('heading', { name: 'Вход в Vibe Factory' })).toBeInTheDocument()
    expect(screen.queryByText('Место слияния занято задачей tsk_102.')).not.toBeInTheDocument()
    expect(FakeEventSource.instances.every((source) => source.closed)).toBe(true)

    const next = deferred<Response>()
    api.on('GET /api/merge-queue', () => next.promise)
    fireEvent.change(screen.getByLabelText('Логин'), { target: { value: 'admin' } })
    fireEvent.change(screen.getByLabelText('Пароль'), { target: { value: 'secret' } })
    fireEvent.click(screen.getByRole('button', { name: 'Войти' }))
    expect(await screen.findByText('Загружаем задачи и выпуски…')).toBeInTheDocument()
    expect(screen.queryByText('Место слияния занято задачей tsk_102.')).not.toBeInTheDocument()
    await act(async () => next.resolve(json(200, emptyQueue)))
    expect(await screen.findByText('Очередь слияний пуста.')).toBeInTheDocument()
  })
})
