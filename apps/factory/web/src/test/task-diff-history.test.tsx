import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import type { Run } from '@/api/client'
import type { DecisionRecord, Participant, Task } from '@/api/types'
import { TaskCard } from '@/components/factory/TaskCard'
import { participants, tasks } from '@/mocks/data'
import { apiError, deferred, fakeApi, installEventSource } from '@/test/fake-api'

const maria = participants.find((participant) => participant.id === 'prt_maria') as Participant
const base = tasks.find((task) => task.id === 'tsk_101') as Task
const direct: Run = (operation) => operation()

const tsk105: Task = {
  ...base,
  id: 'tsk_105',
  title: 'Подсказка при выборе модели',
  status: 'needs_attention',
  halt_reason: 'Не удалось сверить результат слияния PR. Можно повторить сверку.',
  integration_started: true,
  merge_pending: true,
  head_sha: 'd'.repeat(40),
  base_sha: '5'.repeat(40),
  branch: 'factory/tsk_105',
  pr_url: 'https://github.invalid/vibe/vibe-chat-app/pull/45',
  pr_number: 45,
  changed_files: ['web/src/components/chat/ModelHint.tsx'],
}

const DIFF = '/api/tasks/tsk_105/diff'

function renderCard(task: Task = tsk105) {
  installEventSource()
  return render(<TaskCard task={task} participant={maria} run={direct} onRefresh={vi.fn()} />)
}

const openDiff = () => fireEvent.click(screen.getByRole('button', { name: 'Открыть diff' }))
const diffHeading = () => screen.getByRole('heading', { name: 'Diff рабочей копии' })

describe('Diff задачи', () => {
  it('«Открыть diff» открывает область diff и ставит туда фокус', async () => {
    const api = fakeApi()
    api.on(`GET ${DIFF}`, () => new Response('diff --git a/x b/x\n+new\n'))
    renderCard()
    openDiff()
    expect(screen.getByRole('tab', { name: 'Изменения' })).toHaveAttribute('aria-selected', 'true')
    await waitFor(() => expect(diffHeading()).toHaveFocus())
    expect(await screen.findByLabelText('Unified diff')).toHaveTextContent('+new')
  })

  it('повторное «Открыть diff» при открытой области снова ставит фокус на неё', async () => {
    const api = fakeApi()
    api.on(`GET ${DIFF}`, () => new Response('diff --git a/x b/x\n'))
    renderCard()
    openDiff()
    await waitFor(() => expect(diffHeading()).toHaveFocus())
    const trigger = screen.getByRole('button', { name: 'Открыть diff' })
    trigger.focus()
    fireEvent.click(trigger)
    expect(diffHeading()).toHaveFocus()
  })

  it('«К сводке изменений» прокручивает к заголовку сводки и ставит на него фокус', async () => {
    const api = fakeApi()
    api.on(`GET ${DIFF}`, () => new Response('diff --git a/x b/x\n'))
    const scroll = vi.fn()
    Element.prototype.scrollIntoView = scroll
    renderCard()
    openDiff()
    const back = await screen.findByRole('button', { name: 'К сводке изменений' })
    scroll.mockClear()
    back.focus()
    fireEvent.click(back)
    const heading = screen.getByRole('heading', { name: 'Изменения', level: 2 })
    expect(heading).toHaveFocus()
    expect(scroll).toHaveBeenCalledOnce()
    expect(scroll.mock.contexts[0]).toBe(heading)
    expect(scroll).toHaveBeenCalledWith({ block: 'start' })
    expect(screen.getByRole('tab', { name: 'Изменения' })).toHaveAttribute('aria-selected', 'true')
  })

  it('подписывает источник: рабочая копия относительно base_sha и PR на GitHub', async () => {
    const api = fakeApi()
    api.on(`GET ${DIFF}`, () => new Response('diff --git a/x b/x\n'))
    renderCard()
    openDiff()
    const region = screen.getByRole('region', { name: 'Diff рабочей копии' })
    expect(region).toHaveTextContent('Источник: рабочая копия задачи в Factory относительно 5555555, включая изменения после последнего commit.')
    expect(within(region).getByRole('link', { name: 'PR №45 на GitHub' })).toHaveAttribute('href', tsk105.pr_url)
  })

  it('без PR так и сказано', async () => {
    const api = fakeApi()
    api.on(`GET ${DIFF}`, () => new Response(''))
    renderCard({ ...tsk105, pr_url: null, pr_number: null })
    openDiff()
    expect(screen.getByRole('region', { name: 'Diff рабочей копии' })).toHaveTextContent('PR ещё не открыт.')
  })

  it('tsk_105: пустой diff при изменённых файлах не называется «Изменений нет»', async () => {
    const api = fakeApi()
    api.on(`GET ${DIFF}`, () => new Response(''))
    renderCard()
    openDiff()
    const text = await screen.findByText(/^Пусто: рабочая копия совпадает с исходной версией\./)
    expect(text).toHaveTextContent('При этом в сводке изменённых файлов: 1.')
    expect(text).toHaveTextContent('Список записан при последнем commit задачи')
    expect(screen.queryByText(/Изменений нет/)).not.toBeInTheDocument()
    expect(screen.getByRole('list', { name: 'Изменённые файлы' })).toHaveTextContent('ModelHint.tsx')
  })

  it('пустой diff без изменённых файлов назван пустым без пояснения о расхождении', async () => {
    const api = fakeApi()
    api.on(`GET ${DIFF}`, () => new Response(''))
    renderCard({ ...tsk105, changed_files: [] })
    openDiff()
    const text = await screen.findByText('Пусто: рабочая копия совпадает с исходной версией.')
    expect(text).not.toHaveTextContent('расходиться')
  })

  it('различает загрузку, недоступность и ошибку', async () => {
    const api = fakeApi()
    const pending = deferred<Response>()
    api.on(`GET ${DIFF}`, () => pending.promise)
    const view = renderCard()
    openDiff()
    expect(screen.getByRole('status')).toHaveTextContent('Загружаем diff…')
    pending.resolve(apiError(404, 'not_found', 'Рабочая копия задачи не найдена.'))
    expect(await screen.findByText(/^Недоступно\. Рабочая копия задачи не найдена в Factory\./)).toHaveTextContent('(файлов: 1)')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    view.unmount()
    api.on(`GET ${DIFF}`, () => apiError(500, 'internal_error', 'x'))
    renderCard()
    openDiff()
    expect(await screen.findByRole('alert')).toHaveTextContent(/^Ошибка загрузки diff\./)
  })

  it('длинный diff можно показать полностью и свернуть', async () => {
    const api = fakeApi()
    const long = Array.from({ length: 500 }, (_, index) => `+line ${index}`).join('\n') + '\n'
    api.on(`GET ${DIFF}`, () => new Response(long))
    renderCard()
    openDiff()
    const pre = await screen.findByLabelText('Unified diff')
    expect(screen.getByText('Строк в diff: 500.')).toBeInTheDocument()
    expect(pre).toHaveClass('max-h-96')
    expect(pre.textContent).toBe(long)
    const toggle = screen.getByRole('button', { name: 'Показать diff полностью' })
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    expect(toggle).toHaveAttribute('aria-controls', pre.id)
    const scroll = vi.fn()
    Element.prototype.scrollIntoView = scroll
    fireEvent.click(toggle)
    expect(pre).not.toHaveClass('max-h-96')
    expect(screen.getByRole('button', { name: 'Свернуть diff' })).toHaveAttribute('aria-expanded', 'true')
    expect(scroll).not.toHaveBeenCalled()
    toggle.focus()
    fireEvent.click(toggle)
    expect(pre).toHaveClass('max-h-96')
    expect(toggle).toHaveTextContent('Показать diff полностью')
    expect(toggle).toHaveFocus()
    expect(scroll).toHaveBeenCalledOnce()
    expect(scroll.mock.contexts[0]).toBe(toggle)
    expect(scroll).toHaveBeenCalledWith({ block: 'nearest' })
  })
})

describe('Переходы к разделам задачи', () => {
  const visible = { preventScroll: true, focusVisible: true }

  it('«Открыть diff» и «К сводке изменений» ставят видимый фокус, в том числе повторно', async () => {
    const api = fakeApi()
    api.on(`GET ${DIFF}`, () => new Response('+x\n'))
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    renderCard()
    openDiff()
    await waitFor(() => expect(diffHeading()).toHaveFocus())
    expect(focus.mock.contexts.at(-1)).toBe(diffHeading())
    expect(focus).toHaveBeenLastCalledWith(visible)
    openDiff()
    expect(focus.mock.contexts.at(-1)).toBe(diffHeading())
    expect(focus).toHaveBeenLastCalledWith(visible)
    const back = screen.getByRole('button', { name: 'К сводке изменений' })
    fireEvent.click(back)
    fireEvent.click(back)
    const summary = screen.getByRole('heading', { name: 'Изменения', level: 2 })
    expect(summary).toHaveFocus()
    expect(focus.mock.contexts.slice(-2)).toEqual([summary, summary])
    expect(focus).toHaveBeenLastCalledWith(visible)
    focus.mockRestore()
  })

  it('«Локальные проверки и артефакты» ведёт к заголовку отчёта и при загрузке, и повторно', async () => {
    const api = fakeApi()
    const answer = deferred<Response>()
    api.on('GET /api/tasks/tsk_105/checks', () => answer.promise)
    const scroll = vi.fn()
    Element.prototype.scrollIntoView = scroll
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    renderCard({ ...tsk105, checks: null })
    const open = screen.getByRole('button', { name: 'Локальные проверки и артефакты' })
    fireEvent.click(open)
    const heading = screen.getByRole('heading', { name: 'Локальные проверки и артефакты', level: 3 })
    expect(heading).toHaveFocus()
    expect(screen.getByRole('tab', { name: 'Проверки' })).toHaveAttribute('aria-selected', 'true')
    expect(screen.getByText('Загрузка…')).toBeInTheDocument()
    expect(scroll.mock.contexts.at(-1)).toBe(heading)
    scroll.mockClear()
    fireEvent.click(open)
    expect(heading).toHaveFocus()
    expect(focus).toHaveBeenLastCalledWith(visible)
    expect(scroll.mock.contexts).toEqual([heading])
    answer.resolve(Response.json({ task_id: 'tsk_105', commit_sha: null, spec_hash: null, suite_hash: null, checks: [] }))
    expect(await screen.findByText('Проверки ещё не запускались.')).toBeInTheDocument()
    expect(screen.getAllByRole('heading', { name: 'Локальные проверки и артефакты' })).toHaveLength(1)
    focus.mockRestore()
  })
})

describe('Обновление задачи во время просмотра', () => {
  it('новая версия перечитывает diff, не убирая его с экрана и не сворачивая', async () => {
    const api = fakeApi()
    const next = deferred<Response>()
    let reads = 0
    api.on(`GET ${DIFF}`, () => (++reads === 1 ? new Response('+first\n') : next.promise))
    const view = renderCard()
    openDiff()
    const pre = await screen.findByLabelText('Unified diff')
    fireEvent.click(screen.getByRole('button', { name: 'Показать diff полностью' }))
    const toggle = screen.getByRole('button', { name: 'Свернуть diff' })
    toggle.focus()
    view.rerender(<TaskCard task={{ ...tsk105, version: tsk105.version + 1 }} participant={maria} run={direct} onRefresh={vi.fn()} />)
    await waitFor(() => expect(reads).toBe(2))
    expect(screen.queryByText('Загружаем diff…')).not.toBeInTheDocument()
    expect(screen.getByLabelText('Unified diff')).toBe(pre)
    expect(toggle).toHaveFocus()
    next.resolve(new Response('+second\n'))
    await waitFor(() => expect(pre).toHaveTextContent('+second'))
    expect(screen.getByRole('button', { name: 'Свернуть diff' })).toBe(toggle)
    expect(pre).not.toHaveClass('max-h-96')
  })

  it('смена исходной версии убирает прежний diff до получения нового', async () => {
    const api = fakeApi()
    const next = deferred<Response>()
    let reads = 0
    api.on(`GET ${DIFF}`, () => (++reads === 1 ? new Response('+first\n') : next.promise))
    const view = renderCard()
    openDiff()
    await screen.findByLabelText('Unified diff')
    view.rerender(<TaskCard task={{ ...tsk105, version: tsk105.version + 1, base_sha: '6'.repeat(40) }} participant={maria} run={direct} onRefresh={vi.fn()} />)
    expect(screen.queryByLabelText('Unified diff')).not.toBeInTheDocument()
    expect(screen.getByRole('status')).toHaveTextContent('Загружаем diff…')
    expect(screen.getByRole('region', { name: 'Diff рабочей копии' })).toHaveTextContent('относительно 6666666')
    next.resolve(new Response('+second\n'))
    expect(await screen.findByLabelText('Unified diff')).toHaveTextContent('+second')
    expect(reads).toBe(2)
  })

  it('новая версия перечитывает отчёт проверок, не убирая таблицу с экрана', async () => {
    const api = fakeApi()
    const next = deferred<Response>()
    let reads = 0
    const report = (commit: string) => Response.json({
      task_id: 'tsk_105', commit_sha: commit, spec_hash: null, suite_hash: null,
      checks: [{ command: 'npm test', exit_code: 0, duration_ms: 1000, artifact_urls: [] }],
    })
    api.on('GET /api/tasks/tsk_105/checks', () => (++reads === 1 ? report('d'.repeat(40)) : next.promise))
    const view = renderCard()
    fireEvent.mouseDown(screen.getByRole('tab', { name: 'Проверки' }))
    const table = await screen.findByRole('table', { name: 'Результаты проверок' })
    view.rerender(<TaskCard task={{ ...tsk105, version: tsk105.version + 1 }} participant={maria} run={direct} onRefresh={vi.fn()} />)
    await waitFor(() => expect(reads).toBe(2))
    expect(screen.queryByText('Загрузка…')).not.toBeInTheDocument()
    expect(screen.getByRole('table', { name: 'Результаты проверок' })).toBe(table)
    next.resolve(report('e'.repeat(40)))
    await waitFor(() => expect(screen.getByText('e'.repeat(40))).toBeInTheDocument())
  })
})

describe('История решений', () => {
  const many: DecisionRecord[] = Array.from({ length: 30 }, (_, index) => ({
    decision_id: `dec_${index}`,
    decision: index % 2 ? 'retry' : 'approve_spec',
    participant_id: maria.id,
    participant_name: index % 3 ? 'Мария' : 'Вячеслав Константинович Александровский-Преображенский',
    recorded_at: new Date(Date.parse('2026-12-21T09:00:00Z') + (30 - index) * 60000).toISOString(),
  }))

  it('открывается диалогом с заголовком и хронологией, задача остаётся под ним', () => {
    fakeApi()
    renderCard({ ...tsk105, decisions: many })
    fireEvent.click(screen.getByRole('button', { name: 'История решений' }))
    const dialog = screen.getByRole('dialog', { name: 'История решений' })
    expect(dialog).toHaveAccessibleDescription('Задача «Подсказка при выборе модели». Постановка задачи и решения участников по времени, сначала ранние.')
    const times = within(dialog).getAllByRole('listitem').map((item) => item.querySelector('time')?.getAttribute('datetime') ?? '')
    expect(times).toHaveLength(30)
    expect([...times].sort()).toEqual(times)
    expect(dialog).toHaveClass('max-h-[85svh]', 'grid-rows-[auto_auto_minmax(0,1fr)_auto]', 'max-sm:max-w-full')
    expect(dialog).not.toHaveClass('overflow-y-auto')
    const list = within(dialog).getByRole('region', { name: 'История решений' })
    expect(list).toHaveClass('min-h-0', 'overflow-y-auto')
    expect(list).toHaveAttribute('tabindex', '0')
    const close = within(dialog).getByRole('button', { name: 'Закрыть' })
    expect(list.contains(close)).toBe(false)
    expect(list.compareDocumentPosition(close) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(screen.getByRole('heading', { name: tsk105.title, level: 1, hidden: true })).toBeInTheDocument()
  })

  it('кнопка «Закрыть» и Escape возвращают фокус на «История решений»', async () => {
    fakeApi()
    renderCard()
    const trigger = screen.getByRole('button', { name: 'История решений' })
    trigger.focus()
    fireEvent.click(trigger)
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Закрыть' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(trigger).toHaveFocus()
    fireEvent.click(trigger)
    within(screen.getByRole('dialog')).getByRole('region', { name: 'История решений' }).focus()
    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(trigger).toHaveFocus()
  })
})
