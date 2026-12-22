import { act, render, renderHook, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Attempt, Evidence, Overview, QaEvent, Report, Run, Task } from '@/api/types'
import App from '@/App'
import { DOWNLOAD_ERROR } from '@/lib/labels'
import { POLL_MS } from '@/lib/use-live'
import { useRunReport } from '@/lib/use-report'
import { apiError, example, examples, fakeApi, json, signedIn, unauthorized, type FakeApi } from '@/test/fake-api'
import { emptyReport, sampleReport } from '../../scripts/mock-reports.ts'

const TASK_EVENTS = '/api/tasks/tsk_1/events'
const REPORT_1 = 'GET /api/runs/run_1/report'
const REPORT_2 = 'GET /api/runs/run_2/report'

const runExample = (id: string, status: Run['status']) =>
  structuredClone((examples.Run as Run[]).find((run) => run.id === id && run.status === status)!)
const finishedRun = () => runExample('run_1', 'finished')
const sample = () => sampleReport(examples) as Report
const empty = (runId: string) => emptyReport(runId) as Report

function card(api: FakeApi, runs: Run[], reports: Record<string, Report>) {
  const task = example<Task>('Task', 4)
  window.location.hash = `#/tasks/${task.id}`
  api.on(`GET /api/tasks/${task.id}`, task)
  api.on(`GET /api/runs?task_id=${task.id}`, runs)
  api.on('GET /api/overview', example<Overview>('Overview'))
  for (const [id, report] of Object.entries(reports)) api.on(`GET /api/runs/${id}/report`, report)
}

const reportSection = (runId: string) => screen.findByRole('region', { name: `Отчёт запуска ${runId}` })

const attemptItem = (section: HTMLElement, name: RegExp) =>
  within(section).getByRole('heading', { level: 6, name }).closest('li') as HTMLElement

function definition(scope: HTMLElement, name: string) {
  const term = within(scope).getAllByText(name, { selector: 'dt' })[0]
  return term.nextElementSibling as HTMLElement
}

function event(type: QaEvent['type'], objectId: string, eventId: number, taskId = 'tsk_1', seq = eventId): QaEvent {
  return { event_id: eventId, seq, task_id: taskId, at: '2026-12-18T10:01:00Z', type, object_id: objectId, status: null, actor: null, detail: '' }
}

beforeEach(() => {
  vi.stubGlobal('URL', Object.assign(URL, { createObjectURL: vi.fn(() => 'blob:mock'), revokeObjectURL: vi.fn() }))
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('отчёт запуска', () => {
  it('завершённый запуск с двумя попытками совпадает с ответом Report из контракта', async () => {
    const api = fakeApi()
    signedIn(api)
    const report = example<Report>('Report')
    const run = { ...finishedRun(), id: 'run_4', conclusion: 'blocked' as const, reasons: ['Отчёт Playwright повреждён.'] }
    card(api, [run], { run_4: report })
    render(<App />)
    const section = await reportSection('run_4')
    await within(section).findByText('Проверяемая версия')

    expect(definition(section, 'Среда')).toHaveTextContent(run.target.environment)
    expect(definition(section, 'Номер версии')).toHaveTextContent(String(run.target.version_no))
    expect(definition(section, 'Ожидаемый SHA')).toHaveTextContent(run.target.commit_sha)
    expect(definition(section, 'Образ тестов')).toHaveTextContent(run.image!)
    expect(definition(section, 'Playwright')).toHaveTextContent('1.60.0')
    expect(definition(section, 'Chromium')).toHaveTextContent('148.0.0.0')
    const observations = within(section).getByRole('table', { name: 'Измерения версии запуска run_4' })
    expect(within(observations).getAllByRole('row')).toHaveLength(run.observations.length + 1)
    expect(within(observations).getByText('до попытки')).toBeInTheDocument()
    expect(within(observations).getByText('после попытки')).toBeInTheDocument()

    const results = within(section).getByRole('table', { name: 'Результаты сценариев запуска run_4' })
    const row = within(results).getByRole('rowheader', { name: 'smoke' }).closest('tr') as HTMLElement
    expect(within(row).getAllByRole('cell').map((item) => item.textContent)).toEqual([
      'Нет достоверного результата',
      'ошибка среды',
      'нет',
      'Отчёт Playwright повреждён.',
    ])

    const attempts = within(section).getByRole('list', { name: 'Попытки запуска run_4' })
    const items = within(attempts).getAllByRole('heading', { level: 6 })
    expect(items.map((item) => item.textContent)).toEqual([
      'Сценарий smoke, попытка 1: Завершена, Нет достоверного результата',
      'Сценарий smoke, попытка 2: Завершена, Нет достоверного результата',
    ])
    for (const [index, attempt] of report.attempts.entries()) {
      const item = attemptItem(section, new RegExp(`попытка ${attempt.number}:`))
      expect(definition(item, 'Начата')).toHaveTextContent(index === 0 ? '18.12, 10:00:27 UTC' : '18.12, 10:00:29 UTC')
      expect(definition(item, 'Завершена')).toHaveTextContent(index === 0 ? '18.12, 10:00:28 UTC' : '18.12, 10:00:30 UTC')
      expect(definition(item, 'Длительность')).toHaveTextContent('1 с')
      expect(definition(item, 'Причины')).toHaveTextContent('Отчёт Playwright повреждён.')
      const files = within(item).getByRole('table')
      const file = report.files.find((value) => value.attempt_id === attempt.id)!
      expect(within(files).getByRole('rowheader')).toHaveTextContent(`Сведения о попытке ${file.id}`)
      expect(within(files).getByText('512 Б')).toBeInTheDocument()
      expect(within(files).getByText('Ожидает выдачи')).toBeInTheDocument()
    }

    expect(definition(section, 'Ожидание в очереди')).toHaveTextContent('1 с')
    expect(definition(section, 'Выполнение')).toHaveTextContent('4 с')
    expect(definition(section, 'Создание теста')).toHaveTextContent('0 с')
    expect(definition(section, 'Ожидание человека')).toHaveTextContent('0 с')
    expect(definition(section, 'Общая стоимость')).toHaveTextContent('$0.00')
    expect(definition(section, 'Обращений к модели QA')).toHaveTextContent('0')
  })

  it('неуспешная попытка: утверждение, ожидание, наблюдение, шаги, причины и retry_missing', async () => {
    const api = fakeApi()
    signedIn(api)
    const [failed] = examples['Attempt[]'][0] as Attempt[]
    const report: Report = {
      ...empty('run_1'),
      attempts: [structuredClone(failed)],
      results: [{ scenario_id: 'model-reload', result: 'blocked', category: 'unknown', flaky: false, reasons: [...failed.reasons, 'retry_missing'] }],
    }
    card(api, [finishedRun()], { run_1: report })
    render(<App />)
    const section = await reportSection('run_1')
    const item = await waitFor(() => attemptItem(section, /model-reload, попытка 1/))
    expect(within(item).getByRole('heading', { level: 6 })).toHaveTextContent('Завершена, Не пройдена')
    expect(definition(item, 'Нарушенное утверждение')).toHaveTextContent('after')
    expect(definition(item, 'Ожидание')).toHaveTextContent('Модель 2')
    expect(definition(item, 'Наблюдение')).toHaveTextContent('Авто')
    expect(definition(item, 'Категория')).toHaveTextContent('нарушено утверждение')
    expect(definition(item, 'Причины')).toHaveTextContent('После обновления выбрано «Авто».')
    const steps = within(item).getByRole('list', { name: 'Шаги: сценарий model-reload, попытка 1' })
    expect(within(steps).getAllByRole('listitem').map((step) => step.textContent)).toEqual(failed.steps)
    const results = within(section).getByRole('table', { name: 'Результаты сценариев запуска run_1' })
    const row = within(results).getByRole('rowheader', { name: 'model-reload' }).closest('tr') as HTMLElement
    expect(row).toHaveTextContent('Нет достоверного результата')
    expect(row).toHaveTextContent('причина неизвестна')
    expect(row).toHaveTextContent('обязательная повторная попытка не выполнена')
    expect(within(item).getByText('Файлов нет.')).toBeInTheDocument()
  })

  it('skipped, missing, неполный отчёт выполняемого запуска и прерванная попытка без файлов', async () => {
    const api = fakeApi()
    signedIn(api, { id: 'prt_2', display_name: 'Участник 2', expires_at: '2026-12-25T09:59:00Z' } as never)
    const [, , , running, cancelled] = examples['Attempt[]'][1] as Attempt[]
    const interrupted: Attempt = { ...structuredClone(running), id: 'att_21', run_id: 'run_1', status: 'finished', result: 'blocked', finished_at: '2026-12-18T10:01:20Z', duration_ms: null, category: null, reasons: ['interrupted'] }
    const finished: Report = {
      ...empty('run_1'),
      attempts: [interrupted],
      results: [
        { scenario_id: 'smoke', result: 'skipped', category: null, flaky: false, reasons: ['skipped'] },
        { scenario_id: 'login', result: 'missing', category: null, flaky: false, reasons: ['missing'] },
      ],
    }
    const active: Report = { ...empty('run_2'), attempts: [structuredClone(cancelled), { ...structuredClone(running), id: 'att_22' }] }
    card(api, [runExample('run_2', 'running'), finishedRun()], { run_1: finished, run_2: active })
    render(<App />)

    const first = await reportSection('run_1')
    const results = await within(first).findByRole('table', { name: 'Результаты сценариев запуска run_1' })
    const cells = (name: string) =>
      within(within(results).getByRole('rowheader', { name }).closest('tr') as HTMLElement)
        .getAllByRole('cell')
        .map((item) => item.textContent)
    expect(cells('smoke')).toEqual(['Пропущен', 'не указано', 'нет', 'тест пропущен'])
    expect(cells('login')).toEqual(['Результат не найден', 'не указано', 'нет', 'результат или файл не найден'])
    const broken = attemptItem(first, /smoke, попытка 1/)
    expect(definition(broken, 'Причины')).toHaveTextContent('попытка прервана без отмены')
    expect(definition(broken, 'Длительность')).toHaveTextContent('неизвестно')
    expect(within(broken).getByText('Файлов нет.')).toBeInTheDocument()

    const second = await reportSection('run_2')
    expect(await within(second).findByText(/Отчёт неполный: запуск в состоянии «Выполняется»/)).toBeInTheDocument()
    expect(within(second).getByText('Результатов пока нет: запуск не завершён.')).toBeInTheDocument()
    expect(definition(second, 'Ожидание в очереди')).toHaveTextContent('не измерено')
    const headings = within(second).getAllByRole('heading', { level: 6 }).map((item) => item.textContent)
    expect(headings).toEqual([
      'Сценарий smoke, попытка 1: Отменена, итога нет, отменена раньше результата',
      'Сценарий smoke, попытка 1: Выполняется, итог ещё не получен',
    ])
    const stopped = within(second).getAllByRole('listitem').find((item) => item.textContent?.includes('Отменена'))!
    expect(definition(stopped, 'Причины')).toHaveTextContent('отменено участником')
    expect(within(stopped).getByText('Файлов нет.')).toBeInTheDocument()
  })

  it('отсутствующий отчёт назван прямо и загружается снова', async () => {
    const api = fakeApi()
    signedIn(api)
    card(api, [finishedRun()], {})
    api.on(REPORT_1, () => apiError(404, 'not_found', 'Объект не найден.'))
    const user = userEvent.setup()
    render(<App />)
    const section = await reportSection('run_1')
    expect(await within(section).findByRole('alert')).toHaveTextContent('Отчёт не загружен. Объект не найден.')
    api.on(REPORT_1, sample())
    await user.click(within(section).getByRole('button', { name: 'Загрузить отчёт снова' }))
    expect(await within(section).findByText('Результаты сценариев')).toBeInTheDocument()
    expect(within(section).queryByRole('alert')).not.toBeInTheDocument()
  })

  it('стоимость null и 0 показаны по-разному, обращения перечислены', async () => {
    const api = fakeApi()
    signedIn(api)
    const repeat = { ...runExample('run_2', 'queued'), status: 'finished' as const, conclusion: 'pass' as const }
    card(api, [repeat, finishedRun()], { run_1: sample(), run_2: empty('run_2') })
    render(<App />)
    const first = await reportSection('run_1')
    await within(first).findByText('Расходы')
    expect(definition(first, 'Общая стоимость')).toHaveTextContent('Стоимость неизвестна')
    expect(definition(first, 'Общая стоимость')).not.toHaveTextContent('$0')
    expect(definition(first, 'Обращений к модели QA')).toHaveTextContent('2')
    const calls = within(first).getByRole('table', { name: 'Обращения к модели QA, запуск run_1' })
    const rows = within(calls).getAllByRole('row').slice(1)
    expect(rows.map((row) => within(row).getAllByRole('cell').map((item) => item.textContent))).toEqual([
      ['qa-model-a', '1\u00a0200', '300', '$0.0123', 'успешно'],
      ['qa-model-a', 'неизвестно', 'неизвестно', 'стоимость неизвестна', 'исход неизвестен'],
    ])
    const second = await reportSection('run_2')
    await within(second).findByText('Расходы')
    expect(definition(second, 'Общая стоимость')).toHaveTextContent('$0.00')
    expect(definition(second, 'Обращений к модели QA')).toHaveTextContent('0')
    expect(within(second).queryByRole('table', { name: /Обращения к модели/ })).not.toBeInTheDocument()
  })

  it('обращения чата: неизвестный исход отправки и стоимость', async () => {
    const api = fakeApi()
    signedIn(api)
    const report: Report = {
      ...empty('run_1'),
      usage: { calls: [], cost_usd: null, chat: [{ attempt_id: 'att_9', model: null, sent: null, response_ms: null, cost_usd: null }] },
    }
    card(api, [finishedRun()], { run_1: report })
    render(<App />)
    const section = await reportSection('run_1')
    const chat = await within(section).findByRole('table', { name: 'Обращения чата, запуск run_1' })
    expect(within(chat).getAllByRole('cell').map((item) => item.textContent)).toEqual([
      'неизвестно',
      'исход отправки неизвестен',
      'неизвестно',
      'стоимость неизвестна',
    ])
  })
})

describe('файлы доказательств', () => {
  async function files(api: FakeApi) {
    card(api, [finishedRun()], { run_1: sample() })
    render(<App />)
    const section = await reportSection('run_1')
    await within(section).findByText('Попытки и файлы')
    return section
  }

  const fileRow = (section: HTMLElement, id: string) =>
    within(section).getByText(id, { selector: 'span' }).closest('tr') as HTMLElement

  it('четыре состояния, available_at = null и expires_at = null, ссылка только у available', async () => {
    const api = fakeApi()
    signedIn(api)
    const section = await files(api)
    const links = within(section).getAllByRole('link', { name: /^Скачать файл/ })
    expect(links.map((link) => link.getAttribute('href'))).toEqual(['/qa/api/runs/run_1/files/fil_1', '/qa/api/runs/run_1/files/fil_5'])
    expect(links.map((link) => link.getAttribute('aria-label'))).toEqual([
      'Скачать файл fil_1: Сведения о попытке',
      'Скачать файл fil_5: Trace Playwright',
    ])

    const pending = fileRow(section, 'fil_2')
    expect(within(pending).queryByRole('link')).not.toBeInTheDocument()
    expect(pending).toHaveTextContent('Ожидает выдачи')
    expect(pending).toHaveTextContent('ещё не определено')
    expect(pending).toHaveTextContent('Ссылки пока нет. Время доступности ещё не определено')
    expect(pending).toHaveTextContent('20 КиБ')

    const withheld = fileRow(section, 'fil_3')
    expect(within(withheld).queryByRole('link')).not.toBeInTheDocument()
    expect(withheld).toHaveTextContent('Выдача запрещена. Причина: файл не прошёл проверку безопасности')
    expect(withheld).toHaveTextContent('размер неизвестен')

    const expired = fileRow(section, 'fil_4')
    expect(within(expired).queryByRole('link')).not.toBeInTheDocument()
    expect(expired).toHaveTextContent('Срок хранения истёк. Причина: истёк срок хранения')
    expect(expired).toHaveTextContent('Ссылки нет: истёк срок хранения')

    const sampleFile = fileRow(section, 'fil_5')
    expect(sampleFile).toHaveTextContent('без срока, образец сравнения')
    expect(sampleFile).toHaveTextContent('3 МиБ')
  })

  it('pending с известным временем показывает, когда файл станет доступен', async () => {
    const api = fakeApi()
    signedIn(api)
    const report = example<Report>('Report')
    card(api, [{ ...finishedRun(), id: 'run_4' }], { run_4: report })
    render(<App />)
    const section = await reportSection('run_4')
    expect(await within(section).findByText('Ссылки пока нет. Станет доступен 18.12, 10:00:38 UTC')).toBeInTheDocument()
  })

  it('скачивает доступный файл запросом и сохраняет байты под именем из Content-Disposition', async () => {
    const api = fakeApi()
    signedIn(api)
    api.on('GET /api/runs/run_1/files/fil_1', () =>
      new Response('{"id":"att_1"}', { status: 200, headers: { 'Content-Type': 'application/json', 'Content-Disposition': 'attachment; filename="attempt.json"' } }),
    )
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      expect(this.download).toBe('fil_1-attempt.json')
      expect(this.href).toBe('blob:mock')
    })
    const user = userEvent.setup()
    const section = await files(api)
    await user.click(within(section).getByRole('link', { name: 'Скачать файл fil_1: Сведения о попытке' }))
    expect(await within(section).findByText('Файл fil_1 скачан.')).toBeInTheDocument()
    expect(click).toHaveBeenCalledTimes(1)
    const blob = vi.mocked(URL.createObjectURL).mock.calls[0][0] as Blob
    expect(await blob.text()).toBe('{"id":"att_1"}')
  })

  it.each([
    [409, 'file_pending'],
    [403, 'file_withheld'],
    [410, 'file_expired'],
  ])('ответ %i %s при скачивании даёт сообщение, переносит фокус и перечитывает отчёт', async (status, code) => {
    const api = fakeApi()
    signedIn(api)
    api.on('GET /api/runs/run_1/files/fil_1', () => apiError(status, code, 'Сообщение сервера.'))
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click')
    const user = userEvent.setup()
    const section = await files(api)
    const before = api.count(REPORT_1)
    await user.click(within(section).getByRole('link', { name: 'Скачать файл fil_1: Сведения о попытке' }))
    const alert = await within(section).findByRole('alert')
    expect(alert).toHaveTextContent(DOWNLOAD_ERROR[code])
    expect(alert).toHaveFocus()
    await waitFor(() => expect(api.count(REPORT_1)).toBe(before + 1))
    expect(click).not.toHaveBeenCalled()
  })

  it('ответ 401 при скачивании открывает вход с сообщением о сеансе', async () => {
    const api = fakeApi()
    signedIn(api)
    api.on('GET /api/runs/run_1/files/fil_1', () => unauthorized())
    const user = userEvent.setup()
    const section = await files(api)
    api.on('GET /api/me', () => unauthorized())
    await user.click(within(section).getByRole('link', { name: 'Скачать файл fil_1: Сведения о попытке' }))
    expect(await screen.findByLabelText('Логин')).toBeInTheDocument()
    expect(screen.getByRole('alert')).toHaveTextContent('Сеанс не найден или истёк. Войдите по логину и паролю.')
  })
})

describe('обновление отчёта', () => {
  it('завершает ожидание без события при остановленном обработчике и прекращает опрос', async () => {
    vi.useFakeTimers()
    const api = fakeApi()
    const report = sample()
    report.explanation = null
    report.analysis.explanation_state = 'pending'
    api.on(REPORT_1, report)
    const run = finishedRun()
    const { result } = renderHook(() => useRunReport({ run, tick: 0, onLoaded: vi.fn() }))
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    expect(result.current.report?.analysis.explanation_state).toBe('pending')
    report.analysis.explanation_state = 'none'
    await act(async () => { await vi.advanceTimersByTimeAsync(POLL_MS) })
    expect(result.current.report?.analysis.explanation_state).toBe('none')
    await act(async () => { await vi.advanceTimersByTimeAsync(POLL_MS * 2) })
    expect(api.count(REPORT_1)).toBe(2)
  })

  async function opened(runs: Run[] = [finishedRun()], report = sample()) {
    const api = fakeApi()
    signedIn(api)
    card(api, runs, { run_1: report, run_2: empty('run_2') })
    render(<App />)
    await reportSection('run_1')
    await waitFor(() => expect(api.count(REPORT_1)).toBe(1))
    await waitFor(() => expect(api.stream(TASK_EVENTS)).toBeDefined())
    const history = examples['Event[]'][1].slice(0, 12) as QaEvent[]
    for (const item of history) api.stream(TASK_EVENTS).send(item)
    await waitFor(() => expect(api.count(REPORT_1)).toBe(2))
    return api
  }

  it.each(['ready', 'failed', 'none'] as const)('показывает факты до пояснения и применяет report_updated при %s', async (state) => {
    const report = sample()
    report.analysis.explanation_state = 'pending'
    report.explanation = null
    const api = await opened([finishedRun()], report)
    const section = within(await reportSection('run_1'))
    expect(await section.findByText(/Пояснение модели ещё не готово/)).toBeVisible()
    expect(section.getByText('Попытки и файлы')).toBeVisible()
    expect(section.getAllByText('дефект продукта')).toHaveLength(3)
    const next = sample()
    next.analysis.explanation_state = state
    next.analysis.explanation_reason = state === 'failed' ? 'invalid_response' : null
    next.explanation = state === 'ready' ? '<b>Пояснение</b> по двум попыткам.' : null
    next.usage.calls.push({ model: 'qa-model-b', input_tokens: 12, output_tokens: 2, cost_usd: 0, outcome: 'ok' })
    api.on(REPORT_1, next)
    api.stream(TASK_EVENTS).send(event('report_updated', 'run_1', 13))
    expect(await section.findByText('qa-model-b')).toBeVisible()
    expect(section.queryByText(/ещё не готово/)).toBeNull()
    if (state === 'ready') {
      expect(section.getByText('<b>Пояснение</b> по двум попыткам.')).toBeVisible()
      expect(section.getByText(/Модель может ошибаться/)).toBeVisible()
    } else if (state === 'failed') {
      expect(section.getByText(/ответ модели не прошёл проверку/)).not.toHaveTextContent('после повтора')
    } else {
      expect(section.queryByText(/Пояснение модели/)).toBeNull()
    }
    expect(section.getAllByText('дефект продукта')).toHaveLength(3)
    expect(api.count(REPORT_1)).toBe(3)
  })

  it.each([
    ['run_changed', 'run_1'],
    ['attempt_changed', 'att_2'],
    ['file_changed', 'fil_5'],
    ['attempt_changed', 'att_new'],
  ] as const)('%s %s перечитывает отчёт run_1 один раз', async (type, objectId) => {
    const api = await opened()
    api.stream(TASK_EVENTS).send(event(type, objectId, 13))
    await waitFor(() => expect(api.count(REPORT_1)).toBe(3))
    await new Promise((done) => setTimeout(done, 400))
    expect(api.count(REPORT_1)).toBe(3)
  })

  it('событие одного запуска перечитывает только его отчёт', async () => {
    const api = await opened([runExample('run_2', 'running'), finishedRun()])
    const second = api.count(REPORT_2)
    api.stream(TASK_EVENTS).send(event('attempt_changed', 'att_3', 13))
    await waitFor(() => expect(api.count(REPORT_1)).toBe(3))
    await new Promise((done) => setTimeout(done, 400))
    expect(api.count(REPORT_2)).toBe(second)
  })

  it('пачка событий даёт одно чтение отчёта', async () => {
    const api = await opened()
    for (let id = 13; id < 18; id += 1) api.stream(TASK_EVENTS).send(event('file_changed', 'fil_1', id))
    await waitFor(() => expect(api.count(REPORT_1)).toBe(3))
    await new Promise((done) => setTimeout(done, 400))
    expect(api.count(REPORT_1)).toBe(3)
  })

  it('событие другой задачи и события без отчёта не перечитывают отчёт', async () => {
    const api = await opened()
    api.stream(TASK_EVENTS).send(event('attempt_changed', 'att_new', 13, 'tsk_2', 1))
    api.stream(TASK_EVENTS).send(event('plan_changed', 'tsk_1/2', 14, 'tsk_1', 13))
    await new Promise((done) => setTimeout(done, 500))
    expect(api.count(REPORT_1)).toBe(2)
  })

  it('после восстановления потока отчёт перечитывается', async () => {
    const api = await opened()
    api.stream(TASK_EVENTS).end()
    await waitFor(() => expect(api.streams(TASK_EVENTS)).toHaveLength(2))
    await waitFor(() => expect(api.count(REPORT_1)).toBe(3))
  })

  it('новые данные отчёта видны после события', async () => {
    const api = await opened()
    const report = sample()
    report.files[1] = { ...report.files[1], status: 'available', available_at: '2026-12-18T10:00:41Z' } as Evidence
    api.on(REPORT_1, report)
    api.stream(TASK_EVENTS).send(event('file_changed', 'fil_2', 13))
    const section = await reportSection('run_1')
    expect(await within(section).findByRole('link', { name: 'Скачать файл fil_2: Снимок экрана' })).toBeInTheDocument()
  })
})

describe('повтор и доступность', () => {
  it('после повтора видны два связанных запуска с отдельными отчётами', async () => {
    const api = fakeApi()
    signedIn(api, { id: 'prt_2', display_name: 'Участник 2', expires_at: '2026-12-25T09:59:00Z' } as never)
    card(api, [finishedRun()], { run_1: sample(), run_2: empty('run_2') })
    api.on('POST /api/runs/run_1/repeat', () => {
      api.on('GET /api/runs?task_id=tsk_1', [runExample('run_2', 'queued'), finishedRun()])
      return json(201, runExample('run_2', 'queued'))
    })
    const user = userEvent.setup()
    render(<App />)
    await user.selectOptions(await screen.findByLabelText('Среда для повтора run_1'), 'stage')
    await user.click(screen.getByRole('button', { name: 'Повторить на выбранной среде' }))
    expect(await screen.findByText('Создан запуск run_2.')).toBeInTheDocument()

    const repeated = (await screen.findByRole('heading', { level: 3, name: /Запуск run_2/ })).closest('li') as HTMLElement
    const source = screen.getByRole('heading', { level: 3, name: /Запуск run_1/ }).closest('li') as HTMLElement
    expect(definition(repeated, 'Повтор запуска')).toHaveTextContent('run_1')
    expect(definition(source, 'Повторы этого запуска')).toHaveTextContent('run_2')

    const second = await within(repeated).findByRole('region', { name: 'Отчёт запуска run_2' })
    const first = within(source).getByRole('region', { name: 'Отчёт запуска run_1' })
    expect(await within(second).findByText('Попыток пока нет.')).toBeInTheDocument()
    expect(within(second).getByText(/Отчёт неполный/)).toBeInTheDocument()
    expect(within(second).queryByRole('link')).not.toBeInTheDocument()
    expect(within(first).getAllByRole('link', { name: /^Скачать файл/ })).toHaveLength(2)
    expect(api.count(REPORT_2)).toBeGreaterThan(0)
  })

  it('ответ отчёта другого запуска не подменяет отчёт', async () => {
    const api = fakeApi()
    signedIn(api)
    card(api, [finishedRun()], { run_1: empty('run_2') })
    render(<App />)
    const section = await reportSection('run_1')
    expect(await within(section).findByRole('alert')).toHaveTextContent('Ответ относится к запуску run_2, а не к run_1.')
    expect(within(section).queryByText('Результаты сценариев')).not.toBeInTheDocument()
  })

  it('роли и имена таблиц, заголовки отчёта, состояния текстом', async () => {
    const api = fakeApi()
    signedIn(api)
    card(api, [finishedRun()], { run_1: sample() })
    render(<App />)
    const section = await reportSection('run_1')
    await within(section).findByText('Попытки и файлы')
    const tables = within(section).getAllByRole('table').map((table) => table.getAttribute('aria-label') ?? table.querySelector('caption')?.textContent)
    expect(tables).toEqual([
      'Измерения версии запуска run_1',
      'Результаты сценариев запуска run_1',
      'Файлы: сценарий smoke, попытка 1',
      'Файлы: сценарий model-reload, попытка 1',
      'Файлы: сценарий model-reload, попытка 2',
      'Обращения к модели QA, запуск run_1',
    ])
    for (const table of within(section).getAllByRole('table')) {
      expect(within(table).getAllByRole('columnheader').length).toBeGreaterThan(2)
    }
    expect(within(section).getAllByRole('heading', { level: 5 }).map((item) => item.textContent)).toEqual([
      'Проверяемая версия',
      'Результаты сценариев',
      'Попытки и файлы',
      'Времена',
      'Расходы',
    ])
  })

  it('фокус на ссылке скачивания сохраняется после обновления отчёта', async () => {
    const api = fakeApi()
    signedIn(api)
    card(api, [finishedRun()], { run_1: sample() })
    const user = userEvent.setup()
    render(<App />)
    const section = await reportSection('run_1')
    const link = await within(section).findByRole('link', { name: 'Скачать файл fil_5: Trace Playwright' })
    await waitFor(() => expect(api.stream(TASK_EVENTS)).toBeDefined())
    for (let step = 0; step < 80 && document.activeElement !== link; step += 1) await user.tab()
    expect(link).toHaveFocus()
    const before = api.count(REPORT_1)
    const report = sample()
    report.usage.cost_usd = 0.5
    api.on(REPORT_1, report)
    api.stream(TASK_EVENTS).send(event('run_changed', 'run_1', 20))
    await waitFor(() => expect(api.count(REPORT_1)).toBe(before + 1))
    await waitFor(() => expect(definition(section, 'Общая стоимость')).toHaveTextContent('$0.50'))
    expect(within(section).getByRole('link', { name: 'Скачать файл fil_5: Trace Playwright' })).toHaveFocus()
  })

  it('после принятой отмены фокус переходит на заголовок запуска, а не на body', async () => {
    const api = fakeApi()
    signedIn(api, { id: 'prt_2', display_name: 'Участник 2', expires_at: '2026-12-25T09:59:00Z' } as never)
    const running = { ...runExample('run_2', 'running'), version: 3, cancel: null }
    card(api, [running], { run_2: empty('run_2') })
    api.on('POST /api/runs/run_2/cancel', () => {
      api.on('GET /api/runs?task_id=tsk_1', [runExample('run_2', 'running')])
      return json(200, runExample('run_2', 'running'))
    })
    const user = userEvent.setup()
    render(<App />)
    const button = await screen.findByRole('button', { name: 'Отменить запуск run_2' })
    button.focus()
    await user.keyboard('{Enter}')
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Отменить запуск run_2' })).not.toBeInTheDocument())
    expect(screen.getByRole('heading', { level: 3, name: /Запуск run_2/ })).toHaveFocus()
    expect(document.body).not.toHaveFocus()
  })

  it('во время отправки повтора кнопка остаётся в фокусе', async () => {
    const api = fakeApi()
    signedIn(api)
    card(api, [finishedRun()], { run_1: sample() })
    let release!: () => void
    const gate = new Promise<void>((done) => {
      release = done
    })
    api.on('POST /api/runs/run_1/repeat', async () => {
      await gate
      return json(201, runExample('run_2', 'queued'))
    })
    const user = userEvent.setup()
    render(<App />)
    await user.selectOptions(await screen.findByLabelText('Среда для повтора run_1'), 'stage')
    const button = screen.getByRole('button', { name: 'Повторить на выбранной среде' })
    button.focus()
    await user.keyboard('{Enter}')
    expect(await screen.findByRole('button', { name: 'Создаём запуск…' })).toHaveFocus()
    expect(button).toHaveAttribute('aria-disabled', 'true')
    await user.keyboard('{Enter}')
    release()
    expect(await screen.findByText('Создан запуск run_2.')).toBeInTheDocument()
    expect(api.count('POST /api/runs/run_1/repeat')).toBe(1)
    expect(button).toHaveFocus()
  })
})
