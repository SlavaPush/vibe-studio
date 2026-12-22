import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import App from '@/App'
import type { Attempt, Overview, Plan, Report, Run, Task } from '@/api/types'
import { buildPath, comparisonPath, runPath } from '@/lib/history'
import { apiError, example, examples, fakeApi, json, signedIn } from '@/test/fake-api'
import { emptyReport, sampleReport } from '../../scripts/mock-reports'

const pair = { left_run_id: 'run_1', right_run_id: 'run_2' }
const card = () => within(screen.getByRole('region', { name: 'Что известно о готовности сборки' }))
const history = () => within(screen.getByRole('region', { name: 'Последние запуски' }))
const row = (name: string) => within(card().getByRole('article', { name }))
const record = () => document.getElementById('build-record')

function setup() {
  vi.setSystemTime(new Date('2026-12-18T12:00:00Z'))
  const api = fakeApi()
  signedIn(api)
  const overview = example<Overview>('Overview')
  const task = example<Task>('Task', 4)
  const plan = example<Plan>('Plan')
  plan.status = 'approved'
  plan.approved_by = task.author
  plan.approved_at = task.updated_at
  plan.checks = plan.checks.filter((check) => ['smoke', 'model-reload', 'chat-reply'].includes(check.scenario_id))
  plan.blocks_if_missing = ['smoke', 'model-reload']
  const a = example<Run>('Run', 1)
  const b: Run = {
    ...example<Run>('Run', 2), started_at: '2026-12-18T10:01:01Z', finished_at: '2026-12-18T10:01:12Z',
    version: 3, status: 'finished', conclusion: 'pass',
  }
  const left = sampleReport(examples) as Report
  const right = emptyReport(b.id) as Report
  left.analysis.failures.forEach((failure) => { failure.step = 4 })
  left.files = [{ ...left.files[0], attempt_id: left.attempts[1].id, kind: 'report' }]
  right.attempts = left.attempts.slice(0, 2).map((item, index): Attempt => ({
    ...left.attempts[0], id: `att_b${index}`, run_id: b.id, scenario_id: item.scenario_id,
    started_at: index ? '2026-12-18T10:01:08Z' : '2026-12-18T10:01:02Z',
    finished_at: index ? '2026-12-18T10:01:10Z' : '2026-12-18T10:01:05Z',
  }))
  right.results = left.results.map((item) => ({ ...left.results[0], scenario_id: item.scenario_id }))
  for (const [run, report] of [[a, left], [b, right]] as const) {
    const env = overview.environments.find((item) => item.environment === run.target.environment)!
    const measurement = { commit: env.commit, instance: env.instance, error: null }
    run.observations = report.attempts.flatMap((item) => [
      { ...measurement, phase: 'before', at: item.started_at },
      { ...measurement, phase: 'after', at: item.finished_at! },
    ])
    env.checked_at = run.observations.at(-1)!.at
    api.on(`GET /api/runs/${run.id}/report`, report)
  }
  overview.comparison = pair
  overview.coverage = { total: 6, verified: 5, catalog_sha: plan.test_sha }
  api.on('GET /api/overview', overview)
  api.on('GET /api/tasks', [task])
  api.on('GET /api/tasks/tsk_1', task)
  api.on('GET /api/tasks/tsk_1/plans', [plan])
  api.on('GET /api/runs', [a, b])
  api.on('GET /api/runs?task_id=tsk_1', [a, b])
  return { api, overview, a, b, plan, left, right }
}

describe('все среды', () => {
  it('различает результаты двух сред, читает общий план один раз и сохраняет фокус при переходах', async () => {
    const { api, a, b } = setup()
    const user = userEvent.setup()
    const earlier = { ...a, id: 'run_old', created_at: '2026-12-18T09:00:00Z' }
    api.on('GET /api/runs', [a, b, earlier])
    render(<App />)
    await screen.findByText('Шаг 4 не пройден в обеих попытках.')
    expect(card().getAllByRole('heading', { level: 3 }).map((item) => item.textContent)).toEqual(['stage', 'demo-a'])
    expect(row('stage').getByText('Пройдено')).toBeVisible()
    expect(row('stage').getByRole('status')).toHaveTextContent('stage. Пройдено')
    expect(row('demo-a').getByRole('status')).toHaveTextContent('demo-a. Не пройдено')
    expect(row('demo-a').getByRole('status')).toHaveAttribute('aria-atomic', 'true')
    expect(row('stage').getByRole('link')).toHaveAttribute('href', buildPath(b.target.commit_sha))
    expect(row('demo-a').getByText('Не пройдено')).toBeVisible()
    expect(row('demo-a').getByRole('link')).toHaveAttribute('href', buildPath(a.target.commit_sha))
    expect(card().queryByText('Обязательный набор')).toBeNull()
    expect(api.count('GET /api/tasks/tsk_1/plans')).toBe(1)
    expect(api.count('GET /api/runs/run_old/report')).toBe(0)
    const region = screen.getByRole('region', { name: 'Что известно о готовности сборки' })
    row('stage').getByRole('button', { name: 'Подробнее о проверке в stage' }).focus()
    await user.keyboard('{Enter}')
    expect(region).toHaveFocus()
    expect(card().getByRole('button', { name: 'Прошли, 2' })).toBeVisible()
    expect(screen.getByLabelText('Среда')).toHaveValue('stage')
    expect(api.count('GET /api/runs/run_1/report')).toBe(1)
    expect(api.count('GET /api/runs/run_2/report')).toBe(1)
    await user.selectOptions(screen.getByLabelText('Среда'), 'demo-a')
    await card().findByRole('button', { name: 'Упали, 1' })
    expect(card().queryByText('Пройдено')).toBeNull()
    card().getByRole('button', { name: 'Все среды' }).focus()
    await user.keyboard('{Enter}')
    await card().findByText('Пройдено')
    expect(region).toHaveFocus()
    expect(screen.getByLabelText('Среда')).toHaveValue('')
    expect(row('demo-a').getByText('Не пройдено')).toBeVisible()
    expect(api.count('GET /api/tasks/tsk_1/plans')).toBe(1)
    expect(api.streams('/api/events')).toHaveLength(1)
  })

  it('сохраняет пустую строку, период и SHA при просмотре подробностей и возврате', async () => {
    const { a } = setup()
    const user = userEvent.setup()
    render(<App />)
    await user.selectOptions(await screen.findByLabelText('Период'), 'week')
    await user.selectOptions(screen.getByLabelText('Наблюдавшаяся сборка'), a.target.commit_sha)
    expect(row('stage').getByText('Нет данных')).toBeVisible()
    expect(row('stage').getByText(/нет запусков сборки aaaaaaa/)).toBeVisible()
    expect(row('stage').queryByText('Пройдено')).toBeNull()
    await user.click(row('stage').getByRole('button'))
    expect(card().getByText('Нет подходящих запусков')).toBeVisible()
    expect(history().getByText('Показано 0 из 0')).toBeVisible()
    await user.click(card().getByRole('button', { name: 'Все среды' }))
    expect(screen.getByLabelText('Период')).toHaveValue('week')
    expect(screen.getByLabelText('Наблюдавшаяся сборка')).toHaveValue(a.target.commit_sha)
    expect(await card().findByText('Не пройдено')).toBeVisible()
    expect(row('stage').getByText('Нет данных')).toBeVisible()
    await user.selectOptions(screen.getByLabelText('Период'), 'yesterday')
    expect(card().getAllByText('Нет данных')).toHaveLength(2)
    expect(card().queryByText('Не пройдено')).toBeNull()
  })

  it('отличает ошибку одного плана от результата другой задачи и повторяет только неудачный запрос', async () => {
    const { api, a, plan } = setup()
    a.task_id = 'tsk_second'
    const path = 'GET /api/tasks/tsk_second/plans'
    api.on(path, () => apiError(503, 'access_unavailable', 'План недоступен.'))
    render(<App />)
    await screen.findByText('План недоступен.')
    expect(await card().findByText('Пройдено')).toBeVisible()
    expect(row('demo-a').getByRole('alert')).toHaveTextContent('План недоступен.')
    expect(api.count('GET /api/runs/run_1/report')).toBe(0)
    api.on(path, [{ ...plan, task_id: a.task_id }])
    await userEvent.click(row('demo-a').getByRole('button', { name: 'Загрузить снова' }))
    expect(await card().findByText('Не пройдено')).toBeVisible()
    expect(api.count(path)).toBe(2)
    expect(api.count('GET /api/tasks/tsk_1/plans')).toBe(1)
    expect(api.count('GET /api/runs/run_2/report')).toBe(1)
  })

  it('при новом запуске не переносит успех в строку другой задачи до загрузки и после неполного отчёта', async () => {
    const { api, a, b, overview, plan } = setup()
    const next = { ...b, id: 'run_latest', task_id: 'tsk_next', created_at: '2026-12-18T11:00:00Z' }
    let release!: () => void
    const pending = new Promise<void>((done) => { release = done })
    api.on('GET /api/tasks/tsk_next/plans', async () => {
      await pending
      return json(200, [{ ...plan, task_id: next.task_id }])
    })
    render(<App />)
    await screen.findByText(/Пройдено обязательных сценариев/)
    api.on('GET /api/runs', [a, b, next])
    overview.last_event_id++
    api.stream('/api/events').send({ event_id: overview.last_event_id, seq: 1, task_id: next.task_id, at: next.created_at,
      type: 'run_created', object_id: next.id, status: next.status, actor: null, detail: '' })
    await card().findByText('Загрузка плана…')
    expect(row('stage').queryByText('Пройдено')).toBeNull()
    expect(await card().findByText('Не пройдено')).toBeVisible()
    release()
    expect(await card().findByText(/Данные отчёта неполны/)).toBeVisible()
    expect(row('stage').getByText('Нет заключения')).toBeVisible()
    expect(row('demo-a').getByText('Не пройдено')).toBeVisible()
  })

  it('сохраняет обе строки при отсутствии замера и незавершённом запуске', async () => {
    const { api, a, b, overview } = setup()
    overview.environments = overview.environments.filter((item) => item.environment !== 'stage')
    const queued = { ...example<Run>('Run'), id: 'run_next', created_at: '2026-12-18T11:00:00Z' }
    api.on('GET /api/runs', [a, b, queued])
    render(<App />)
    await screen.findByText('В очереди. Отчёт пока неполный.')
    expect(row('stage').getByText('Нет заключения')).toBeVisible()
    expect(row('stage').getByText('Нет замера')).toBeVisible()
    expect(row('demo-a').getByText('Ожидается')).toBeVisible()
    expect(row('demo-a').queryByText('Не пройдено')).toBeNull()
    expect(api.count('GET /api/runs/run_1/report')).toBe(0)
    expect(api.count('GET /api/runs/run_2/report')).toBe(0)
  })
})

describe('готовность сборки', () => {
  it('не показывает запуски по неверной ссылке и открывает общий обзор с клавиатуры', async () => {
    const { api } = setup()
    const user = userEvent.setup()
    window.location.hash = '#/?sha=bad-link'
    render(<App />)
    expect(await screen.findByRole('heading', { name: 'Некорректная ссылка на сборку' })).toHaveFocus()
    expect(screen.getByText(/полный SHA/)).toBeVisible()
    expect(document.body).not.toHaveTextContent('bad-link')
    expect(screen.queryByRole('region', { name: 'Последние запуски' })).toBeNull()
    await user.tab()
    expect(screen.getByRole('link', { name: 'Открыть общий обзор' })).toHaveFocus()
    await user.keyboard('{Enter}')
    expect(await screen.findByRole('heading', { name: 'Проверки' })).toHaveFocus()
    expect(await screen.findByLabelText('Наблюдавшаяся сборка')).toHaveValue('')
    expect(history().getAllByRole('link')).toHaveLength(2)
    expect(api.calls.every((call) => call.method === 'GET')).toBe(true)
  })

  it('убирает прежний результат при коротком SHA и отличает неизвестную сборку от неверной ссылки', async () => {
    const { a, b } = setup()
    window.location.hash = buildPath(b.target.commit_sha)
    render(<App />)
    await waitFor(() => expect(row('stage').getByText('Пройдено')).toBeVisible())
    await userEvent.click(screen.getByRole('button', { name: 'Новая проверка' }))
    window.location.hash = buildPath(a.target.commit_sha.slice(0, 7))
    await screen.findByRole('heading', { name: 'Некорректная ссылка на сборку' })
    expect(screen.queryByRole('region', { name: 'Что известно о готовности сборки' })).toBeNull()
    expect(screen.queryByRole('region', { name: 'Последние запуски' })).toBeNull()
    window.location.hash = '#/'
    expect(await screen.findByLabelText('Наблюдавшаяся сборка')).toHaveValue('')
    expect(screen.getByLabelText('Период')).toHaveValue('day')
    expect(screen.queryByRole('dialog')).toBeNull()
    window.location.hash = buildPath('e'.repeat(40))
    await screen.findByText('Совпадений нет')
    expect(card().getAllByText('Нет данных')).toHaveLength(2)
    window.location.hash = buildPath(b.target.commit_sha)
    await waitFor(() => expect(row('stage').getByText('Пройдено')).toBeVisible())
    expect(history().getByRole('link')).toHaveAttribute('href', runPath(b))
  })

  it('читает только выбранный план и отчёт, открывает обе попытки и доказательство с клавиатуры', async () => {
    const { api, a, b } = setup()
    const user = userEvent.setup()
    window.location.hash = buildPath(b.target.commit_sha)
    render(<App />)
    await user.selectOptions(await screen.findByLabelText('Среда'), 'stage')
    await screen.findByText('Обязательный набор')
    expect(card().getByRole('button', { name: 'Прошли, 2' })).toBeVisible()
    expect(api.count('GET /api/runs/run_1/report')).toBe(0)
    expect(api.count('GET /api/runs/run_2/report')).toBe(1)
    expect(card().getByText(/5 из 6/)).toBeVisible()
    await user.selectOptions(screen.getByLabelText('Наблюдавшаяся сборка'), '')
    await user.selectOptions(screen.getByLabelText('Среда'), 'demo-a')
    const failed = await card().findByRole('button', { name: /Упали.*1/ })
    expect(card().getByText(/2 из 2/)).toBeVisible()
    expect(card().getByRole('link', { name: /aaaaaaa/ })).toHaveAttribute('href', buildPath(a.target.commit_sha))
    failed.focus()
    await user.keyboard('{Enter}')
    const scenarios = within(await screen.findByRole('dialog', { name: /Упали/ }))
    expect(scenarios.getByText('Попытка 1 не пройдена')).toBeVisible()
    expect(scenarios.getByText('Попытка 2 не пройдена')).toBeVisible()
    expect(scenarios.getAllByText('Авто')).toHaveLength(2)
    expect(scenarios.getAllByRole('heading', { name: /Расхождение на шаге 4/ })).toHaveLength(2)
    expect(scenarios.getByRole('link', { name: /отчёт/i })).toHaveAttribute('href', runPath(a))
    expect(api.count('GET /api/runs/run_1/files/fil_1')).toBe(0)
    api.on('GET /api/runs/run_1/files/fil_1', () => json(200, { step: 4 }))
    const file = scenarios.getByRole('button', { name: /Отчёт Playwright/ })
    await user.click(file)
    const proof = screen.getByRole('dialog', { name: 'Отчёт Playwright' }) as HTMLDialogElement
    expect(await within(proof).findByText(/"step":4/)).toBeVisible()
    act(() => proof.close())
    expect(screen.queryByRole('dialog', { name: 'Отчёт Playwright' })).toBeNull()
    expect(screen.getByRole('dialog', { name: /Упали/ })).toBeVisible()
    expect(file).toHaveFocus()
    expect(api.calls.every((call) => call.method === 'GET')).toBe(true)
  })

  it('открывает всю историю замеров SHA и сохраняет фильтры после просмотра запуска', async () => {
    const { api, a } = setup()
    const user = userEvent.setup()
    const observed = 'e'.repeat(40)
    const old = { ...a, id: 'run_old', created_at: '2026-10-07T00:00:00Z', conclusion: 'stale',
      observations: [...a.observations, { ...a.observations[0], commit: observed }] }
    const expected = { ...a, id: 'run_expected', target: { ...a.target, commit_sha: observed } }
    api.on('GET /api/runs', [old, expected])
    api.on('GET /api/runs?task_id=tsk_1', [old, expected])
    window.location.hash = buildPath(observed)
    render(<App />)
    expect(await screen.findByLabelText('Период')).toHaveValue('all')
    expect(screen.getByLabelText('Наблюдавшаяся сборка')).toHaveValue(observed)
    expect(history().getByText('Показано 1 из 1')).toBeVisible()
    expect(record()).toHaveFocus()
    expect(record()).toHaveTextContent('Сборки нет в текущих записях сред')
    expect(api.calls.some((call) => call.path.includes('commit_sha'))).toBe(false)
    await user.selectOptions(history().getByLabelText('Результат'), 'stale')
    await user.click(history().getByRole('link'))
    await user.click(await screen.findByRole('link', { name: 'Все проверки' }))
    expect(await screen.findByLabelText('Наблюдавшаяся сборка')).toHaveValue(observed)
    expect(history().getByLabelText('Результат')).toHaveValue('stale')
  })

  it('закрывает окно среды и переводит фокус на сверку выбранной сборки по Enter', async () => {
    const { api, b } = setup()
    const user = userEvent.setup()
    render(<App />)
    const envs = within(await screen.findByRole('region', { name: 'Среды' }))
    await user.click(envs.getByRole('button', { name: /stage/ }))
    const dialog = within(screen.getByRole('dialog', { name: 'Среда stage' }))
    expect(dialog.getByText(/^Занят ·/)).toBeVisible()
    expect(dialog.getByText('Занимает: Откат Factory rel_83, Участник 1. В очереди 1 обращение. Новая проверка встанет в очередь.')).toBeVisible()
    dialog.getByRole('link', { name: /Все запуски сборки/ }).focus()
    await user.keyboard('{Enter}')
    await waitFor(() => expect(record()).toHaveFocus())
    expect(record()).toHaveTextContent(/^Сборка stage не подтверждена|^Текущая сборка stage/)
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(window.location.hash).toBe(buildPath(b.target.commit_sha))
    expect(screen.getByLabelText('Период')).toHaveValue('all')
    expect(screen.getByLabelText('Среда')).toHaveValue('')
    expect(history().getByText('Показано 1 из 1')).toBeVisible()
    expect(api.streams('/api/events')).toHaveLength(1)
  })

  it.each(['смене экземпляра', 'новом запуске'])('возвращает фокус к готовности сборки при %s в открытом доказательстве', async (reason) => {
    const { api, overview, a, b } = setup()
    const user = userEvent.setup()
    api.on('GET /api/runs/run_1/files/fil_1', () => json(200, { step: 4 }))
    render(<App />)
    await user.selectOptions(await screen.findByLabelText('Среда'), 'demo-a')
    await user.click(await card().findByRole('button', { name: /Упали.*1/ }))
    await user.click(screen.getByRole('button', { name: /Отчёт Playwright/ }))
    const proof = within(screen.getByRole('dialog', { name: 'Отчёт Playwright' }))
    await proof.findByText(/"step":4/)
    proof.getByRole('button', { name: 'Закрыть' }).focus()
    const queued = reason === 'новом запуске'
    const run = queued ? { ...example<Run>('Run'), id: 'run_queued', created_at: '2026-12-18T11:00:00Z' } : a
    if (queued) api.on('GET /api/runs', [run, a, b])
    else overview.environments.find((item) => item.environment === 'demo-a')!.instance = 'new'
    overview.last_event_id++
    api.stream('/api/events').send({ event_id: overview.last_event_id, seq: 1, task_id: a.task_id, at: a.finished_at!,
      type: queued ? 'run_created' : 'run_changed', object_id: run.id, status: run.status, actor: null, detail: '' })
    if (queued) await card().findByRole('button', { name: 'Ещё не проверены, 2' })
    else await card().findByText(/экземпляр среды изменились/)
    expect(screen.getByRole('region', { name: 'Что известно о готовности сборки' })).toHaveFocus()
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(api.streams('/api/events')).toHaveLength(1)
  })

  it('различает выбранную и текущую сборки, если в периоде нет запусков выбранной версии', async () => {
    const { api, b } = setup()
    const previous = 'c'.repeat(40)
    const old = { ...b, id: 'run_prev', created_at: '2026-12-17T10:01:00Z', target: { ...b.target, commit_sha: previous },
      observations: b.observations.map((item) => ({ ...item, commit: previous })) }
    api.on('GET /api/runs', [old, b])
    const user = userEvent.setup()
    render(<App />)
    await user.selectOptions(await screen.findByLabelText('Среда'), 'stage')
    await user.selectOptions(screen.getByLabelText('Наблюдавшаяся сборка'), previous)
    expect(card().getByText(/Выбранная сборка/)).toHaveTextContent('ccccccc')
    expect(card().getByText(/Сейчас в среде/)).toHaveTextContent('bbbbbbb')
    expect(card().getByText('Нет подходящих запусков')).toBeVisible()
    expect(card().queryByText('Пройдено')).toBeNull()
    expect(history().getByText('Показано 0 из 0')).toBeVisible()
  })

  it('после нового замера с ошибкой скрывает прежний успех без переподключения к событиям', async () => {
    const { api, overview, b } = setup()
    render(<App />)
    await userEvent.selectOptions(await screen.findByLabelText('Среда'), 'stage')
    await screen.findByText('Обязательный набор')
    expect(card().getByRole('button', { name: 'Прошли, 2' })).toBeVisible()
    overview.environments[0] = { ...overview.environments[0], status: 'unavailable', commit: null, instance: null }
    overview.last_event_id++
    api.stream('/api/events').send({ event_id: overview.last_event_id, seq: 1, task_id: b.task_id, at: b.finished_at!,
      type: 'run_changed', object_id: b.id, status: b.status, actor: null, detail: '' })
    await waitFor(() => expect(card().queryByRole('button', { name: /Прошли.*2/ })).toBeNull())
    expect(card().queryByText('Пройдено')).toBeNull()
    expect(card().getByText(/не подтвержден/i)).toBeVisible()
    expect(api.streams('/api/events')).toHaveLength(1)
  })

  it('отличает сбой загрузки отчёта от отсутствия данных и повторяет только чтение отчёта', async () => {
    const { api, right } = setup()
    api.on('GET /api/runs/run_2/report', () => apiError(503, 'access_unavailable', 'Отчёт недоступен.'))
    render(<App />)
    await userEvent.selectOptions(await screen.findByLabelText('Среда'), 'stage')
    expect(await screen.findByRole('alert')).toHaveTextContent('Отчёт недоступен.')
    expect(card().queryByText('Пройдено')).toBeNull()
    api.on('GET /api/runs/run_2/report', right)
    await userEvent.click(card().getByRole('button', { name: 'Загрузить отчёт снова' }))
    expect(await card().findByRole('button', { name: /Прошли.*2/ })).toBeVisible()
    expect(api.count('GET /api/runs')).toBe(1)
  })
})

describe('переходы обзора', () => {
  it('из окна среды переводит фокус на историю запусков этой среды с прокруткой', async () => {
    setup()
    const user = userEvent.setup()
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    render(<App />)
    const envs = within(await screen.findByRole('region', { name: 'Среды' }))
    await user.click(envs.getByRole('button', { name: /stage/ }))
    const dialog = within(screen.getByRole('dialog', { name: 'Среда stage' }))
    dialog.getByRole('button', { name: /Показать запуски в этой среде/ }).focus()
    await user.keyboard('{Enter}')
    const heading = history().getByRole('heading', { name: 'Последние запуски' })
    expect(heading).toHaveFocus()
    expect(focus.mock.contexts.at(-1)).toBe(heading)
    expect(focus.mock.calls.at(-1)).toEqual([{ focusVisible: true, preventScroll: true }])
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(screen.getByLabelText('Среда')).toHaveValue('stage')
    expect(history().getByText(/^stage · Все сборки/)).toBeVisible()
    focus.mockRestore()
  })

  it('по ссылке SHA и при её повторе отмечает видимым фокусом сверку сборки, в готовности — секцию', async () => {
    const { b } = setup()
    const user = userEvent.setup()
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    window.location.hash = buildPath(b.target.commit_sha)
    render(<App />)
    await screen.findByRole('heading', { name: 'Последние запуски' })
    await waitFor(() => expect(record()).toHaveFocus())
    expect(focus.mock.contexts.at(-1)).toBe(record())
    expect(focus.mock.calls.at(-1)).toEqual([{ focusVisible: true }])
    expect(history().getByText(/· bbbbbbb ·/)).toBeVisible()
    await user.click(within(await screen.findByRole('region', { name: 'Среды' })).getByRole('button', { name: /stage/ }))
    focus.mockClear()
    await user.click(within(screen.getByRole('dialog', { name: 'Среда stage' })).getByRole('link', { name: /Все запуски сборки/ }))
    expect(record()).toHaveFocus()
    expect(focus.mock.calls.at(-1)).toEqual([{ focusVisible: true }])
    expect(focus.mock.contexts.at(-1)).toBe(record())
    window.location.hash = '#/'
    await user.click(await card().findByRole('button', { name: 'Подробнее о проверке в stage' }))
    const readiness = screen.getByRole('region', { name: 'Что известно о готовности сборки' })
    expect(readiness).toHaveFocus()
    expect(focus.mock.contexts.at(-1)).toBe(readiness)
    expect(focus.mock.calls.at(-1)?.[0]).toMatchObject({ focusVisible: true })
    focus.mockRestore()
  })

  it.each(['строка на месте', 'строки больше нет'])('«Назад» из отчёта возвращает к строке истории с фильтрами: %s', async (state) => {
    const { api, a, b } = setup()
    const user = userEvent.setup()
    window.location.hash = '#/'
    render(<App />)
    await user.selectOptions(await screen.findByLabelText('Среда'), 'stage')
    const link = history().getByRole('link', { name: /После обновления/ })
    expect(link).toHaveAttribute('href', runPath(b))
    await user.click(link)
    await screen.findByRole('link', { name: 'Задача и все запуски' })
    if (state === 'строки больше нет') api.on('GET /api/runs', [a])
    window.history.back()
    await screen.findByRole('heading', { level: 1, name: 'Проверки' })
    expect(screen.getByLabelText('Среда')).toHaveValue('stage')
    if (state === 'строка на месте') {
      await waitFor(() => expect(history().getByRole('link', { name: /После обновления/ })).toHaveFocus())
      expect(history().queryByText(/Запуска, который вы открывали, нет в списке/)).toBeNull()
    } else {
      await waitFor(() => expect(history().getByRole('heading', { name: 'Последние запуски' })).toHaveFocus())
      expect(history().getByText(/Запуска, который вы открывали, нет в списке/)).toBeVisible()
      await user.selectOptions(screen.getByLabelText('Среда'), 'demo-a')
      expect(history().queryByText(/Запуска, который вы открывали, нет в списке/)).toBeNull()
    }
    expect(window.history.state.row).toBeUndefined()
  })

  it('«Задача и все запуски» открывает раздел запусков с названием задачи', async () => {
    const { b } = setup()
    const user = userEvent.setup()
    window.location.hash = runPath(b)
    render(<App />)
    await user.click(await screen.findByRole('link', { name: 'Задача и все запуски' }))
    const heading = await screen.findByRole('heading', { name: /^Запуски задачи «После обновления вкладки/ })
    await waitFor(() => expect(heading).toHaveFocus())
    expect(window.location.hash).toBe('#/tasks/tsk_1')
    expect(window.history.state.section).toBeUndefined()
    window.history.back()
    await waitFor(() => expect(window.location.hash).toBe(runPath(b)))
  })

  it.each(['ссылка в блоке сверки', 'ссылка в шапке', 'возврат браузера'])('уходит со ссылки по SHA в общий обзор без фильтра сборки: %s', async (way) => {
    setup()
    const user = userEvent.setup()
    window.location.hash = '#/'
    render(<App />)
    await screen.findByRole('region', { name: 'Последние запуски' })
    window.location.hash = buildPath('d'.repeat(40))
    expect(await screen.findByLabelText('Наблюдавшаяся сборка')).toHaveValue('d'.repeat(40))
    await screen.findByText('Сборки нет в текущих записях сред')
    if (way === 'возврат браузера') window.history.back()
    else await user.click(way === 'ссылка в шапке' ? screen.getByRole('link', { name: 'QA Studio' })
      : screen.getByRole('link', { name: 'Открыть общий обзор' }))
    await waitFor(() => expect(screen.getByLabelText('Наблюдавшаяся сборка')).toHaveValue(''))
    expect(window.location.hash).toBe('#/')
    expect(screen.getByLabelText('Период')).toHaveValue('day')
    expect(screen.queryByText('Сборки нет в текущих записях сред')).toBeNull()
    expect(screen.getByRole('heading', { level: 1, name: 'Проверки' })).toHaveFocus()
  })

  it('при смене фильтра на ссылке по SHA сохраняет сборку и фокус, а сброс возвращает фокус в свою группу', async () => {
    const { b } = setup()
    const user = userEvent.setup()
    window.location.hash = buildPath(b.target.commit_sha)
    render(<App />)
    const env = await screen.findByLabelText('Среда')
    await user.selectOptions(env, 'stage')
    expect(window.location.hash).toBe('#/')
    expect(env).toHaveFocus()
    expect(screen.getByLabelText('Наблюдавшаяся сборка')).toHaveValue(b.target.commit_sha)
    expect(screen.getByLabelText('Период')).toHaveValue('all')
    await user.click(screen.getByRole('group', { name: 'Фильтры обзора и запусков' }).querySelector('button.textlink')!)
    expect(screen.getByLabelText('Период')).toHaveFocus()
    expect(screen.getByLabelText('Наблюдавшаяся сборка')).toHaveValue('')
    expect(env).toHaveValue('')
  })
})

describe('сравнение запусков', () => {
  it.each(['A', 'B'])('из отчёта %s возвращает к исходной строке, набору, раскрытым сценариям и ссылке', async (side) => {
    const { a, b } = setup()
    const user = userEvent.setup()
    window.location.hash = comparisonPath(pair)
    render(<App />)
    await user.click(await screen.findByRole('button', { name: 'Все сценарии' }))
    await user.click(screen.getByText('smoke', { selector: 'summary *' }))
    const selected = () => screen.getByText('model-reload', { selector: 'summary *' }).closest('details')!
    if (!selected().open) await user.click(selected().querySelector('summary')!)
    const link = () => within(selected()).getByRole('link', { name: `Отчёт ${side}` })
    link().focus()
    await user.keyboard('{Enter}')
    const back = await screen.findByRole('link', { name: 'Вернуться к сравнению' })
    expect(window.location.hash).toBe(runPath(side === 'A' ? a : b))
    expect(back).toHaveAttribute('href', comparisonPath(pair))
    if (side === 'A') await user.click(back)
    else window.history.back()
    await screen.findByRole('button', { name: 'Все сценарии', pressed: true })
    expect(window.location.hash).toBe(comparisonPath(pair))
    expect(selected()).toHaveAttribute('open')
    expect(screen.getByText('smoke', { selector: 'summary *' }).closest('details')).toHaveAttribute('open')
    expect(link()).toHaveFocus()
  })

  it('из карточки возвращает фокус и очищает привязку к паре при переходе через обзор', async () => {
    const { a } = setup()
    const user = userEvent.setup()
    window.location.hash = comparisonPath(pair)
    render(<App />)
    await user.click(await screen.findByRole('link', { name: 'Открыть отчёт A' }))
    await user.click(await screen.findByRole('link', { name: 'Вернуться к сравнению' }))
    await screen.findByRole('heading', { name: 'Результаты по сценариям' })
    const origin = screen.getByRole('link', { name: 'Открыть отчёт A' })
    expect(origin).toHaveFocus()
    await user.click(origin)
    await screen.findByRole('link', { name: 'Вернуться к сравнению' })
    await user.click(screen.getByRole('link', { name: 'Все проверки' }))
    await screen.findByLabelText('Среда')
    await user.click(screen.getByRole('link', { name: 'Открыть отчёт о сбое' }))
    await screen.findByRole('heading', { name: 'О проверке' })
    expect(window.location.hash).toBe(runPath(a))
    expect(screen.queryByRole('link', { name: 'Вернуться к сравнению' })).toBeNull()
  })

  it('не восстанавливает устаревший набор после смены версии и объясняет отсутствие стороны', async () => {
    const { api, a, b } = setup()
    const user = userEvent.setup()
    window.location.hash = comparisonPath(pair)
    render(<App />)
    await user.click(await screen.findByRole('button', { name: 'Все сценарии' }))
    await user.click(screen.getByRole('link', { name: 'Открыть отчёт A' }))
    b.version++
    await user.click(await screen.findByRole('link', { name: 'Вернуться к сравнению' }))
    expect(await screen.findByRole('button', { name: 'Изменения', pressed: true })).toBeVisible()
    await user.click(screen.getByRole('link', { name: 'Открыть отчёт A' }))
    api.on('GET /api/runs', [a])
    await user.click(await screen.findByRole('link', { name: 'Вернуться к сравнению' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('Запуск отсутствует в загруженной истории.')
    expect(screen.queryByRole('heading', { name: 'Результаты по сценариям' })).toBeNull()
    expect(screen.getByRole('button', { name: 'Выбрать другую пару' })).toBeVisible()
  })

  it('предупреждает о смене обеих сред образца даже при совпадении SHA', async () => {
    const { overview } = setup()
    for (const env of overview.environments) {
      if (env.target) env.target.version_no++
    }
    render(<App />)
    const sample = await screen.findByRole('region', { name: 'Сравнение A и B' })
    expect(sample).toHaveTextContent('На demo-a изменилась сборка или экземпляр приложения.')
    expect(sample).toHaveTextContent('На stage изменилась сборка или экземпляр приложения.')
  })

  it('открывает образец, показывает только изменения и даёт сверить шаг с двумя попытками', async () => {
    const { api, a, b } = setup()
    const user = userEvent.setup()
    render(<App />)
    const sample = await screen.findByRole('link', { name: 'Открыть сравнение' })
    expect(sample).toHaveAttribute('href', comparisonPath(pair))
    await user.selectOptions(screen.getByLabelText('Период'), 'week')
    await user.click(sample)
    expect(await screen.findByRole('heading', { level: 1, name: /Сравнение/ })).toHaveFocus()
    const row = await screen.findByText('model-reload', { selector: 'summary *' })
    await user.click(screen.getByRole('button', { name: 'Исправлено 1 · Без изменений 1' }))
    expect(screen.getByRole('heading', { name: 'Результаты по сценариям' })).toHaveFocus()
    expect(screen.queryByText('smoke', { selector: 'summary *' })).toBeNull()
    expect(row.closest('details')).toHaveAttribute('open')
    expect(screen.getByRole('link', { name: 'Открыть отчёт A' })).toHaveAttribute('href', runPath(a))
    expect(screen.getByRole('link', { name: 'Открыть отчёт B' })).toHaveAttribute('href', runPath(b))
    expect(screen.getByText('Попытка 2 не пройдена')).toBeVisible()
    expect(screen.getByRole('button', { name: /Отчёт Playwright/ })).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Все сценарии' }))
    expect(screen.getByText('smoke', { selector: 'summary *' })).toBeVisible()
    expect(api.streams('/api/events')).toHaveLength(1)
    await user.click(screen.getByRole('link', { name: 'Все проверки' }))
    expect(await screen.findByLabelText('Период')).toHaveValue('week')
  })

  it('по прямой ссылке загружает общий план один раз и объясняет несопоставимость разных файлов', async () => {
    const { api, b } = setup()
    b.file_sha256 = '9'.repeat(64)
    window.location.hash = comparisonPath(pair)
    render(<App />)
    expect(await screen.findByText(/файл.*тест.*различаются/i, { selector: '.hint' })).toBeVisible()
    expect(screen.queryByText('Исправлено', { selector: 'summary *' })).toBeNull()
    expect(api.count('GET /api/tasks/tsk_1/plans')).toBe(1)
    expect(api.count('GET /api/runs/run_1/report')).toBe(1)
    expect(api.count('GET /api/runs/run_2/report')).toBe(1)
  })

  it('показывает источник критерия и список блокирующих проверок в условиях обеих сторон', async () => {
    const { api, plan, b } = setup()
    b.task_id = 'tsk_second'
    const other = structuredClone(plan)
    other.task_id = b.task_id
    other.criteria[0].source = 'answer'
    other.blocks_if_missing = ['smoke']
    api.on('GET /api/tasks/tsk_second/plans', [other])
    window.location.hash = comparisonPath(pair)
    render(<App />)
    await userEvent.click(await screen.findByText('Условия и ограничения сравнения'))
    const sources = screen.getByRole('row', { name: /Критерии.*текст задачи.*ответ автора/ })
    expect(sources).toBeVisible()
    const blockers = screen.getByRole('row', { name: /Отсутствие теста блокирует заключение/ })
    expect(within(blockers).getAllByRole('cell').map((item) => item.textContent)).toEqual(['smoke, model-reload', 'smoke'])
    expect(screen.getByRole('button', { name: 'Несопоставимо 2', pressed: false })).toBeVisible()
  })

  it('при переходе из сравнения к другому SHA читает план и отчёт только выбранного запуска', async () => {
    const { api, b } = setup()
    const user = userEvent.setup()
    render(<App />)
    await user.selectOptions(await screen.findByLabelText('Среда'), 'demo-a')
    await card().findByRole('button', { name: /Упали.*1/ })
    await user.click(screen.getByRole('link', { name: 'Открыть сравнение' }))
    await screen.findByRole('heading', { name: 'Результаты по сценариям' })
    const before = api.calls.length
    await user.click(screen.getByRole('link', { name: /Все запуски сборки bbbbbbb/ }))
    await screen.findByText(/Пройдено обязательных сценариев/)
    expect(row('stage').getByText('Пройдено')).toBeVisible()
    expect(window.location.hash).toBe(buildPath(b.target.commit_sha))
    expect(record()).toHaveFocus()
    expect(api.calls.slice(before).map((call) => call.path)).toEqual(['/api/tasks/tsk_1/plans', '/api/runs/run_2/report'])
    await user.click(row('stage').getByRole('button'))
    expect(card().getByRole('button', { name: 'Прошли, 2' })).toBeVisible()
  })

  it('позволяет выбрать собственную пару без примера, включая запуск вне текущих фильтров', async () => {
    const { overview, a, b } = setup()
    overview.comparison = null
    const user = userEvent.setup()
    render(<App />)
    await user.selectOptions(await screen.findByLabelText('Среда'), 'stage')
    expect(screen.queryByRole('link', { name: 'Открыть сравнение' })).toBeNull()
    await user.click(screen.getAllByRole('button', { name: 'Сравнить запуски' })[0])
    const dialog = within(screen.getByRole('dialog'))
    await user.selectOptions(dialog.getByLabelText('Запуск A'), b.id)
    await user.selectOptions(dialog.getByLabelText('Запуск B'), a.id)
    await user.click(dialog.getByRole('button', { name: 'Сравнить' }))
    expect(await screen.findByText('Новая ошибка', { selector: 'summary *' })).toBeVisible()
    expect(window.location.hash).toBe(comparisonPath({ left_run_id: b.id, right_run_id: a.id }))
  })
})
