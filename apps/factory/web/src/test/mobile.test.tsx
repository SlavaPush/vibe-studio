import { fireEvent, render, screen, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import type { Participant, Task } from '@/api/types'
import App from '@/App'
import { participants, releaseQueue, releases, tasks } from '@/mocks/data'
import { fakeApi, installEventSource } from '@/test/fake-api'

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
}

function narrowViewport() {
  vi.stubGlobal('matchMedia', vi.fn((query: string) => ({ matches: query === NARROW, media: query })))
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
}

describe('выбор задачи на узкой ширине', () => {
  it('переводит фокус на заголовок карточки, в том числе при повторном выборе', async () => {
    backend()
    narrowViewport()
    await ready()
    await select(second)
    const title = await screen.findByRole('heading', { level: 1, name: second.title })
    expect(title).toHaveFocus()
    await back()
    expect(item(second)).toHaveFocus()
    await select(second)
    expect(screen.getByRole('heading', { level: 1, name: second.title })).toHaveFocus()
  })

  it('кнопка задачи в очереди выпуска открывает карточку и переводит фокус на заголовок', async () => {
    backend()
    narrowViewport()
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
  })
})
