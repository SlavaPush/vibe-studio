import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import App from '@/App'
import type { Overview, Run, StageRequest, Task } from '@/api/types'
import { buildPath } from '@/lib/history'
import { example, examples, fakeApi, json, signedIn, type FakeApi } from '@/test/fake-api'

const STAGE = 'b'.repeat(40)
const OLD = 'c'.repeat(40)
const NEW = 'e'.repeat(40)
const task = example<Task>('Task', 4)
const runOf = (id: string, status: Run['status']) =>
  structuredClone((examples.Run as Run[]).find((run) => run.id === id && run.status === status)!)
const request = (kind: StageRequest['kind'], object_id: string, initiator: string, waiting_for: StageRequest['waiting_for'] = null) =>
  ({ kind, object_id, initiator, waiting_for })
const queue = () => [...screen.getByRole('complementary', { name: 'Очередь' }).querySelectorAll<HTMLElement>('.queue > li')]
const TITLE = 'После обновления вкладки должна остаться выбранная текстовая модель.'

function researchOn(environment: 'stage' | 'demo-a'): Task {
  const target = example<Overview>('Overview').environments.find((item) => item.environment === environment)!.target!
  return { ...example<Task>('Task', 3), id: 'tsk_3', status: 'generating', step: 'research', target }
}

function overviewWith(change: (overview: Overview) => void = () => undefined) {
  const overview = example<Overview>('Overview')
  change(overview)
  return overview
}

function dashboard(overview: Overview, runs: Run[] = [], hash = '#/') {
  vi.setSystemTime(new Date('2026-12-18T12:00:00Z'))
  window.location.hash = hash
  const api = fakeApi()
  signedIn(api)
  api.on('GET /api/overview', overview)
  api.on('GET /api/tasks', [task])
  api.on('GET /api/runs', runs)
  return api
}

function taskCard(overview: Overview, current: Task, runs: Run[]) {
  window.location.hash = `#/tasks/${current.id}`
  const api = fakeApi()
  signedIn(api)
  api.on(`GET /api/tasks/${current.id}`, current)
  api.on(`GET /api/runs?task_id=${current.id}`, runs)
  api.on('GET /api/overview', overview)
  return api
}

async function reconnect(api: FakeApi, path = '/api/events') {
  let release!: () => void
  const gate = new Promise<void>((done) => { release = done })
  api.on('GET /api/me', async () => { await gate; return json(200, example('Participant')) })
  api.stream(path).end()
  expect(await screen.findByText(/Данные могут устареть/)).toBeVisible()
  return release
}

describe('держатель stage', () => {
  it.each([
    ['run', 'run_2', 'Занимает stage · Запуск', TITLE],
    ['research', 'tsk_1', 'Занимает stage · Исследование', TITLE],
    ['release', 'rel_7', 'Занимает stage · Выпуск Factory', 'Выпуск Factory rel_7'],
    ['rollback', 'rel_8', 'Занимает stage · Откат Factory', 'Откат Factory rel_8'],
  ] as const)('показывает вид обращения %s и инициатора', async (kind, id, meta, label) => {
    const holder = request(kind, id, 'Участник 3')
    dashboard(overviewWith((overview) => { overview.stage_holder = holder; overview.queue = [] }), [runOf('run_2', 'running')])
    render(<App />)
    await screen.findByRole('complementary', { name: 'Очередь' })
    const [first] = queue()
    expect(first).toHaveTextContent(meta)
    expect(first).toHaveTextContent('Участник 3')
    expect(first).toHaveTextContent(label)
    const link = within(first).queryByRole('link')
    if (kind === 'run') expect(link).toHaveAttribute('href', '#/tasks/tsk_1/runs/run_2')
    else if (kind === 'research') expect(link).toHaveAttribute('href', '#/tasks/tsk_1')
    else expect(link).toBeNull()
    expect(screen.queryByText('Среда stage свободна.')).toBeNull()
  })

  it('показывает очередь в порядке поступления с местом и видом обращения', async () => {
    dashboard(overviewWith((overview) => {
      overview.stage_holder = request('release', 'rel_7', 'Участник 3')
      overview.queue = [
        request('rollback', 'rel_8', 'Участник 1', 'stage'),
        request('run', 'run_9', 'Участник 2', 'stage'),
        request('research', 'tsk_1', 'Участник 1', 'browser'),
      ]
    }))
    render(<App />)
    await screen.findByRole('complementary', { name: 'Очередь' })
    const items = queue()
    expect(items).toHaveLength(4)
    expect(items[0]).toHaveTextContent('Занимает stage · Выпуск Factory')
    expect(items[1]).toHaveTextContent('1. Ждёт доступа к stage · Откат Factory')
    expect(items[2]).toHaveTextContent('2. Ждёт доступа к stage · Запуск')
    expect(items[3]).toHaveTextContent('3. Ждёт браузер · Исследование')
  })

  it('при свободной среде и пустой очереди говорит об этом', async () => {
    dashboard(overviewWith((overview) => { overview.stage_holder = null; overview.queue = [] }))
    render(<App />)
    expect(await screen.findByText('Среда stage свободна.')).toBeVisible()
    expect(screen.getByText('Очередь пуста.')).toBeVisible()
  })
})

describe('причина ожидания', () => {
  it('для запуска называет держателя из Factory и место в очереди', async () => {
    const overview = overviewWith((value) => {
      value.stage_holder = request('release', 'rel_7', 'Участник 3')
      value.queue = [request('run', 'run_2', 'Участник 2', 'stage')]
    })
    taskCard(overview, task, [runOf('run_2', 'waiting_environment')])
    render(<App />)
    expect(await screen.findByText(
      'Ждёт доступа к stage. Сейчас stage занят: Выпуск Factory rel_7, Участник 3. Место в очереди: 1.',
    )).toBeInTheDocument()
  })

  it('для исследования задачи на stage называет держателя и место в очереди', async () => {
    const research = researchOn('stage')
    const overview = overviewWith((value) => {
      value.stage_holder = request('run', 'run_7', 'Участник 2')
      value.queue = [request('run', 'run_9', 'Участник 2', 'stage'), request('research', research.id, 'Участник 1', 'stage')]
    })
    taskCard(overview, research, [])
    render(<App />)
    expect(await screen.findByText(
      'Исследование ждёт доступа к stage. Сейчас stage занят: Запуск run_7, Участник 2. Место в очереди: 2.',
    )).toBeInTheDocument()
  })

  it('не показывает ожидание исследования, если задачи нет в очереди', async () => {
    const research = researchOn('stage')
    const overview = overviewWith((value) => { value.stage_holder = request('research', research.id, 'Участник 1') })
    taskCard(overview, research, [])
    render(<App />)
    expect(await screen.findByText('Автор')).toBeInTheDocument()
    expect(screen.queryByText('Ожидание')).toBeNull()
  })

  it('не приписывает исследованию на demo-a ожидание stage', async () => {
    const research = researchOn('demo-a')
    const overview = overviewWith((value) => {
      value.stage_holder = request('release', 'rel_7', 'Участник 3')
      value.queue = [request('research', research.id, 'Участник 1', 'stage')]
    })
    taskCard(overview, research, [])
    render(<App />)
    expect(await screen.findByText('Автор')).toBeInTheDocument()
    expect(screen.queryByText('Ожидание')).toBeNull()
    expect(screen.queryByText(/доступа к stage/)).toBeNull()
  })
})

describe('доступность среды', () => {
  const tile = (name: string) => within(screen.getByRole('region', { name: 'Среды' })).getByRole('button', { name: new RegExp('^' + name) })

  it.each([
    [0, '0 обращений'], [1, '1 обращение'], [2, '2 обращения'], [5, '5 обращений'],
    [11, '11 обращений'], [21, '21 обращение'], [22, '22 обращения'],
  ])('при занятом stage и %i ожидающих называет держателя и размер очереди, demo-a остаётся доступной', async (count, size) => {
    dashboard(overviewWith((overview) => {
      overview.stage_holder = request('release', 'rel_83', 'Участник 3')
      overview.queue = Array.from({ length: count }, (_, index) => request('rollback', `rel_${100 + index}`, 'Участник 1', 'stage'))
    }))
    render(<App />)
    await screen.findByRole('region', { name: 'Среды' })
    expect(tile('stage')).toHaveTextContent(
      `Занимает: Выпуск Factory rel_83, Участник 3. В очереди ${size}. Новая проверка встанет в очередь.`,
    )
    expect(tile('stage')).not.toHaveTextContent('перед ней')
    expect(tile('stage')).toHaveTextContent('Занят')
    expect(tile('stage')).not.toHaveTextContent('Можно запускать')
    expect(tile('stage').querySelector('.signal')).toHaveClass('warn')
    expect(tile('demo-a')).toHaveTextContent('Можно запускать')
  })

  it('при свободном stage показывает готовность', async () => {
    dashboard(overviewWith((overview) => { overview.stage_holder = null; overview.queue = [] }))
    render(<App />)
    await screen.findByRole('region', { name: 'Среды' })
    expect(tile('stage')).toHaveTextContent('Можно запускать')
    expect(tile('stage').querySelector('.signal')).toHaveClass('good')
  })

  it('при отключённом исполнителе показывает устаревшие данные вместо готовности', async () => {
    dashboard(overviewWith((overview) => { overview.runner = 'offline'; overview.stage_holder = null }))
    render(<App />)
    await screen.findByRole('region', { name: 'Среды' })
    for (const name of ['stage', 'demo-a']) {
      expect(tile(name)).toHaveTextContent('Данные устарели')
      expect(tile(name)).toHaveTextContent('Исполнитель не подключён, замеры среды не обновляются.')
      expect(tile(name)).not.toHaveTextContent('Можно запускать')
      expect(tile(name).querySelector('.signal')).toHaveClass('neutral')
    }
  })

  it('без связи показывает устаревшие данные и возвращает готовность после восстановления', async () => {
    const api = dashboard(overviewWith((overview) => { overview.stage_holder = null }))
    render(<App />)
    await screen.findByRole('region', { name: 'Среды' })
    expect(tile('demo-a')).toHaveTextContent('Можно запускать')
    const release = await reconnect(api)
    expect(tile('demo-a')).toHaveTextContent('Данные устарели')
    expect(tile('demo-a')).not.toHaveTextContent('Нет связи с сервером')
    expect(screen.getAllByText(/Данные могут устареть/)).toHaveLength(1)
    release()
    await waitFor(() => expect(tile('demo-a')).toHaveTextContent('Можно запускать'))
  })

  it('в форме новой проверки предупреждает об очереди на занятом stage', async () => {
    const user = userEvent.setup()
    dashboard(overviewWith((overview) => { overview.stage_holder = request('release', 'rel_83', 'Участник 3') }))
    render(<App />)
    await user.click(await screen.findByRole('button', { name: 'Новая проверка' }))
    const select = screen.getByLabelText('Среда задачи')
    await user.selectOptions(select, 'stage')
    expect(select).toHaveAccessibleDescription(
      'stage занят: Выпуск Factory rel_83, Участник 3. В очереди 1 обращение. Новая проверка встанет в очередь.',
    )
    await user.selectOptions(select, 'demo-a')
    expect(select).toHaveAccessibleDescription('Можно запускать')
  })

  it('в форме повтора называет держателя и размер очереди на занятом stage', async () => {
    const user = userEvent.setup()
    const overview = overviewWith((value) => {
      value.stage_holder = request('release', 'rel_83', 'Участник 3')
      value.queue = [request('run', 'run_9', 'Участник 2', 'stage'), request('rollback', 'rel_85', 'Участник 1', 'stage')]
    })
    taskCard(overview, task, [example<Run>('Run', 1)])
    render(<App />)
    const select = await screen.findByLabelText('Среда для повтора run_1')
    await user.selectOptions(select, 'stage')
    expect(select).toHaveAccessibleDescription(
      'stage занят: Выпуск Factory rel_83, Участник 3. В очереди 2 обращения. Новая проверка встанет в очередь.',
    )
  })
})

describe('ссылка по SHA', () => {
  it('для текущей сборки stage показывает полный SHA, версию и ID выпуска', async () => {
    const user = userEvent.setup()
    dashboard(overviewWith((overview) => { overview.environments[0].target!.release_ref = 'rel_83' }), [], buildPath(STAGE))
    render(<App />)
    const note = await screen.findByText('Текущая сборка stage')
    const box = note.closest('.note') as HTMLElement
    expect(box).toHaveTextContent(`Версия 2 · SHA ${STAGE} · ID выпуска rel_83 · Подтверждена в 10:00 UTC`)
    await user.click(within(screen.getByRole('region', { name: 'Среды' })).getByText('stage'))
    const dialog = screen.getByRole('dialog', { name: 'Среда stage' })
    expect(within(dialog).getByText('ID выпуска').parentElement).toHaveTextContent('rel_83')
  })

  it('для неизвестного SHA не показывает данные другой версии и даёт переход к текущей', async () => {
    dashboard(overviewWith(), [example<Run>('Run', 1)], buildPath('d'.repeat(40)))
    render(<App />)
    const note = (await screen.findByText('Сборки нет в текущих записях сред')).closest('.note') as HTMLElement
    expect(note).toHaveTextContent(`SHA ${'d'.repeat(40)}`)
    expect(within(note).getByRole('link', { name: 'Все запуски сборки bbbbbbb' })).toHaveAttribute('href', buildPath(STAGE))
    expect(within(note).getByRole('link', { name: 'Открыть общий обзор' })).toHaveAttribute('href', '#/')
    expect(within(screen.getByRole('region', { name: 'Последние запуски' })).getByText('Совпадений нет')).toBeVisible()
  })

  it('для устаревшего SHA показывает только сохранённые результаты этой сборки', async () => {
    const base = example<Run>('Run', 1)
    const old = { ...base, id: 'run_old', target: { ...base.target, environment: 'stage' as const, commit_sha: OLD },
      observations: base.observations.map((item) => ({ ...item, commit: OLD })) }
    dashboard(overviewWith(), [old, base], buildPath(OLD))
    render(<App />)
    expect(await screen.findByText('Сборки нет в текущих записях сред')).toBeVisible()
    const history = within(screen.getByRole('region', { name: 'Последние запуски' }))
    expect(history.getByText('Показано 1 из 1')).toBeVisible()
    expect(history.getByText('ccccccc')).toBeVisible()
  })

  it('при несовпадении замера с записью среды объясняет причину', async () => {
    dashboard(overviewWith((overview) => {
      overview.environments[0] = { ...overview.environments[0], commit: NEW, status: 'mismatch' }
    }), [], buildPath(STAGE))
    render(<App />)
    const note = (await screen.findByText('Сборка stage не подтверждена')).closest('.note') as HTMLElement
    expect(note).toHaveTextContent('Сборка отличается от реестра')
    expect(within(note).getByRole('link', { name: 'Все запуски сборки eeeeeee' })).toHaveAttribute('href', buildPath(NEW))
    expect(note).toHaveTextContent('Результаты ниже не подтверждены текущим замером среды.')
  })

  it('без замера среды не называет сборку подтверждённой', async () => {
    dashboard(overviewWith((overview) => {
      overview.environments[0] = { ...overview.environments[0], commit: null, instance: null, checked_at: null, status: 'unavailable' }
    }), [], buildPath(STAGE))
    render(<App />)
    const note = (await screen.findByText('Сборка stage не подтверждена')).closest('.note') as HTMLElement
    expect(note).toHaveTextContent('Версия не подтверждена')
    expect(note).toHaveTextContent('Нет замера.')
  })
})

describe('восстановление связи', () => {
  it('перечитывает очередь и держателя и не оставляет прежнего держателя', async () => {
    const api = dashboard(overviewWith((overview) => { overview.stage_holder = request('release', 'rel_7', 'Участник 3') }))
    render(<App />)
    await screen.findByRole('complementary', { name: 'Очередь' })
    expect(queue()[0]).toHaveTextContent('Выпуск Factory rel_7')
    const release = await reconnect(api)
    api.on('GET /api/overview', overviewWith((overview) => {
      overview.stage_holder = request('run', 'run_9', 'Участник 2')
      overview.queue = []
    }))
    release()
    await waitFor(() => expect(queue()[0]).toHaveTextContent('Занимает stage · Запуск'))
    expect(screen.queryByText(/rel_7/)).toBeNull()
  })

  it('после смены версии stage сверяет ссылку с новой записью', async () => {
    const api = dashboard(overviewWith(), [], buildPath(STAGE))
    render(<App />)
    expect(await screen.findByText('Текущая сборка stage')).toBeVisible()
    const release = await reconnect(api)
    expect(screen.getByText('Нет актуальных данных о средах')).toBeVisible()
    expect(screen.queryByText('Текущая сборка stage')).toBeNull()
    api.on('GET /api/overview', overviewWith((overview) => {
      overview.environments[0] = {
        ...overview.environments[0], commit: NEW,
        target: { ...overview.environments[0].target!, version_no: 3, commit_sha: NEW, release_ref: 'rel_9' },
      }
    }))
    release()
    const note = (await screen.findByText('Сборки нет в текущих записях сред')).closest('.note') as HTMLElement
    expect(note).toHaveTextContent('Сейчас в stage: версия 3 · eeeeeee')
    expect(within(note).getByRole('link', { name: 'Все запуски сборки eeeeeee' })).toHaveAttribute('href', buildPath(NEW))
    expect(screen.queryByText('Текущая сборка stage')).toBeNull()
  })
})
