import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import type { Participant, Task } from '@/api/types'
import App from '@/App'
import { participants, releaseQueue, releases, tasks } from '@/mocks/data'
import { FakeEventSource, fakeApi, installEventSource, json } from '@/test/fake-api'

const maria = participants.find((participant) => participant.id === 'prt_maria') as Participant
const [first, second] = tasks
const NARROW = '(max-width: 1023.98px)'

function backend() {
  installEventSource()
  const api = fakeApi()
  api.on('GET /api/me', maria)
  api.on('GET /api/tasks', tasks)
  api.on('GET /api/releases', releases)
  api.on('GET /api/release-queue', { ...releaseQueue, release_blocked_by: null, blocked_reason: null })
  api.on('GET /api/merge-queue', { slot_task_id: null, release_blocked_by: null, entries: [] })
  api.on('GET /api/slots', { used: 2, total: 3 })
  for (const task of tasks) api.on(`GET /api/tasks/${task.id}`, task)
  return api
}

function viewport(matches: boolean) {
  const matchMedia = vi.fn((query: string) => ({ matches: query === NARROW && matches, media: query }))
  vi.stubGlobal('matchMedia', matchMedia)
  return matchMedia
}

const stack = () => screen.getByRole('region', { name: 'Все задачи' })
const item = (task: Task) => within(stack()).getByRole('link', { name: new RegExp(task.title) })

async function ready() {
  render(<App />)
  await within(await screen.findByRole('region', { name: 'Все задачи' })).findByText(first.title)
  expect(await screen.findByRole('heading', { level: 1, name: 'Задачи и выпуски' })).toBeInTheDocument()
}

async function back() {
  fireEvent.click(screen.getByRole('link', { name: 'Все задачи' }))
  await screen.findByRole('heading', { level: 1, name: 'Задачи и выпуски' })
}

async function select(task: Task) {
  const button = item(task)
  button.focus()
  fireEvent.click(button)
  await screen.findByRole('heading', { level: 1, name: task.title })
  return button
}

describe('новые элементы на узкой ширине', () => {
  it('шапка: переключатель темы с целями касания 44 px, список: полное название, карточка: описание', async () => {
    backend()
    viewport(true)
    await ready()
    const theme = screen.getByRole('radiogroup', { name: 'Тема оформления' })
    expect(screen.queryByRole('button', { name: 'Тёмная тема' })).not.toBeInTheDocument()
    for (const option of within(theme).getAllByRole('radio')) expect(option).toHaveClass('size-11', 'desk:size-8')
    const title = within(item(first)).getByText(first.title)
    expect(title).toHaveAttribute('href', '#/tasks/' + first.id)
    expect(title).toHaveAttribute('title', first.title)
    const row = item(first).closest('tr') as HTMLElement
    expect(within(row).getByText(first.owner_name)).toHaveAttribute('data-label', 'Заказчик')
    await select(first)
    const description = screen.getByRole('region', { name: 'Описание' })
    expect(within(description).getByText(first.text.split('\n')[0], { exact: false })).toHaveClass('whitespace-pre-wrap')
  })
})

describe('строка «Сейчас» на узкой ширине', () => {
  it('переносится без горизонтальной прокрутки', async () => {
    backend()
    viewport(true)
    await ready()
    await select(second)
    const status = await screen.findByText('Сейчас:', { exact: false })
    const text = status.closest('[role="status"]') as HTMLElement
    expect(text).toHaveClass('min-w-0', 'break-words')
    expect(text.parentElement).toHaveClass('flex', 'flex-wrap')
    expect(text.parentElement?.className).not.toMatch(/whitespace-nowrap|w-\[|min-w-\[/)
  })
})

describe('выбор задачи на узкой ширине', () => {
  it('переводит фокус на заголовок карточки, в том числе при повторном выборе', async () => {
    backend()
    viewport(true)
    await ready()
    await select(second)
    const title = await screen.findByRole('heading', { level: 1, name: second.title })
    expect(title).toHaveFocus()
    await back()
    expect(item(second)).toHaveFocus()
    await select(second)
    expect(screen.getByRole('heading', { level: 1, name: second.title })).toHaveFocus()
  })

  it('на широком экране возвращает фокус на ссылку после просмотра', async () => {
    backend()
    viewport(false)
    await ready()
    const button = await select(second)
    expect(await screen.findByRole('heading', { level: 1, name: second.title })).toHaveFocus()
    await back()
    expect(button).toHaveFocus()
  })

  it('без window.matchMedia возвращает фокус на ссылку после просмотра', async () => {
    backend()
    vi.stubGlobal('matchMedia', undefined)
    await ready()
    const button = await select(second)
    expect(await screen.findByRole('heading', { level: 1, name: second.title })).toHaveFocus()
    await back()
    expect(button).toHaveFocus()
  })

  it.each([true, false])(
    'кнопка задачи в очереди выпуска открывает карточку и переводит фокус на заголовок (узкий экран: %s)',
    async (narrow) => {
      backend()
      viewport(narrow)
      await ready()
      const target = tasks.find(
        (task) => task.id === releases.find((release) => release.status === 'pending')?.task_id,
      ) as Task
      const open = () =>
        within(screen.getByRole('region', { name: 'Очередь выпуска' })).getByRole('button', {
          name: `Открыть задачу «${target.title}»`,
        })
      open().focus()
      fireEvent.click(open())
      expect(await screen.findByRole('heading', { level: 1, name: target.title })).toHaveFocus()
      expect(window.location.hash).toBe('#/tasks/' + target.id)
      await back()
      expect(open()).toHaveFocus()
      open().focus()
      fireEvent.click(open())
      expect(await screen.findByRole('heading', { level: 1, name: target.title })).toHaveFocus()
    },
  )

  it('после создания задачи через диалог открывается её карточка', async () => {
    const api = backend()
    viewport(true)
    const created: Task = { ...first, id: 'tsk_300', title: 'Задача из формы на телефоне', status: 'queued', version: 1 }
    api.on('POST /api/tasks', () => json(201, created))
    await ready()
    act(() => FakeEventSource.last('/api/events').open())
    await screen.findByText('На связи')
    fireEvent.click(screen.getByRole('button', { name: 'Новая задача' }))
    const text = screen.getByRole('textbox', { name: 'Текст задачи' })
    fireEvent.change(text, { target: { value: 'Задача из формы на телефоне для vibe-chat.' } })
    const submit = screen.getByRole('button', { name: 'Поставить задачу' })
    submit.focus()
    fireEvent.click(submit)
    const title = await screen.findByRole('heading', { level: 1, name: created.title })
    await waitFor(() => expect(title).toHaveFocus())
    expect(window.location.hash).toBe('#/tasks/' + created.id)
    expect(api.count('POST /api/tasks')).toBe(1)
    await back()
    expect(item(created)).toHaveAttribute('href', '#/tasks/' + created.id)
  })
})
