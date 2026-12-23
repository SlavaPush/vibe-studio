import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import type { Attempt, Evidence, Overview, Plan, Report, Run, Task, TestRecord } from '@/api/types'
import App from '@/App'
import { runPath } from '@/lib/history'
import { apiError, example, examples, fakeApi, json, signedIn } from '@/test/fake-api'
import { emptyReport } from '../../scripts/mock-reports'

const task = example<Task>('Task', 4)
const run: Run = { ...example<Run>('Run', 1), conclusion: 'blocked', reasons: ['retry_missing'] }
const repeat = example<Run>('Run', 2)
const test = example<TestRecord>('Test')
const first: Attempt = {
  ...examples['Attempt[]'][0][0], assertion_id: 'a6',
  steps: ['1. Открыть чат', '2. Проверить список', '3. Выбрать «Модель 2»', '4. Проверить выбор',
    '5. Обновить вкладку', '6. a6 c1: проверить выбор после обновления'],
}
const file = { ...example<Evidence>('Evidence'), attempt_id: first.id }

function setup() {
  const api = fakeApi()
  signedIn(api)
  const report: Report = {
    ...emptyReport(run.id) as Report,
    attempts: [first],
    analysis: {
      human_review: true, explanation_state: 'none', explanation_reason: null,
      failures: [{ attempt_id: first.id, scenario_id: first.scenario_id, number: 1, step: 6, cause: 'unknown' }],
    },
    results: [{ scenario_id: first.scenario_id, result: 'blocked', category: 'unknown', flaky: false, reasons: ['retry_missing'] }],
    files: [file],
  }
  api.on('GET /api/overview', example<Overview>('Overview'))
  api.on('GET /api/tasks/tsk_1', task)
  api.on('GET /api/tasks/tsk_1/tests', [test])
  api.on('GET /api/runs?task_id=tsk_1', [repeat, run])
  api.on('GET /api/runs/run_1/report', report)
  window.location.hash = runPath(run)
  return { api, report }
}

describe('карточка запуска', () => {
  it('выбирает один запуск из нескольких, показывает данные попытки, файл и связь с исходным запуском', async () => {
    const { api } = setup()
    api.on('GET /api/runs/run_1/files/fil_1', () => json(200, { step: 6, name: '<script>example</script>' }))
    const user = userEvent.setup()
    render(<App />)
    expect(await screen.findByRole('heading', { name: 'Расхождение на шаге 6 a6' })).toBeVisible()
    expect(screen.getByText('Нужен разбор человеком.')).toBeVisible()
    expect(screen.queryByText(/Пояснение модели/)).toBeNull()
    const summary = screen.getByText(/Шаги воспроизведения/)
    await user.click(summary)
    const steps = within(summary.closest('details')!).getByRole('list', { name: 'Шаги: сценарий model-reload, попытка 1' })
    expect(within(steps).getAllByRole('listitem')).toHaveLength(6)
    expect(within(steps).getByText(/Проверенное утверждение/)).toHaveTextContent(first.steps[5])
    expect(screen.getByText('Второй попытки не было.')).toHaveTextContent('Любой участник QA может создать новый запуск с отдельным отчётом.')
    expect(screen.getByText('Попытка 1 не пройдена')).toBeVisible()
    const about = within(screen.getByRole('complementary'))
    expect(about.getByText('Тест готов')).toBeVisible()
    expect(about.getByText('Завершён', { selector: 'dd' })).toBeVisible()
    expect(about.getByText('Нет заключения')).toBeVisible()
    expect(screen.getByText('Ожидалось').parentElement).toHaveTextContent('Модель 2')
    expect(screen.getByText('Получено').parentElement).toHaveTextContent('Авто')
    expect(api.count('GET /api/runs/run_2/report')).toBe(0)
    expect(api.count('GET /api/runs/run_1/files/fil_1')).toBe(0)
    await user.click(screen.getByRole('button', { name: /Сведения о попытке/ }))
    const dialog = within(screen.getByRole('dialog', { name: 'Сведения о попытке' }))
    expect(await dialog.findByText(/<script>example<\/script>/)).toBeVisible()
    expect(document.querySelector('script')).toBeNull()
    expect(dialog.getByRole('link', { name: /Скачать файл/ })).toHaveAttribute('href', '/qa/api/runs/run_1/files/fil_1')
    await user.click(dialog.getByRole('button', { name: 'Закрыть' }))
    await user.click(about.getByRole('button', { name: 'Версии и идентификаторы' }))
    const version = within(screen.getByRole('dialog', { name: 'Версия проверки' }))
    expect(version.getByText(run.file_sha256)).toBeVisible()
    const copied = vi.spyOn(navigator.clipboard, 'writeText')
    await user.click(version.getByRole('button', { name: 'Скопировать ID запуска' }))
    expect(copied).toHaveBeenCalledWith('run_1')
    copied.mockRestore()
    await user.click(version.getByRole('button', { name: 'Закрыть' }))
    await user.click(about.getByRole('link', { name: /Повтор/ }))
    expect(await screen.findByRole('link', { name: /Исходный запуск/ })).toHaveAttribute('href', runPath(run))
    expect(screen.getByRole('button', { name: 'Отменить запуск' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Отменить запуск' })).toHaveAccessibleDescription(/Участник 2/)
    expect(screen.queryByRole('button', { name: /Новый запуск/ })).toBeNull()
    expect(api.count('GET /api/runs/run_2/report')).toBe(1)
    expect(api.calls.every((call) => call.method === 'GET')).toBe(true)
  })

  it.each([
    { scenario_id: 'smoke' }, { id: 'tst_other' }, { plan_version: 2 }, { assertions: [] },
  ])('не добавляет условие из чужого теста и не угадывает недостающий шаг %o', async (record) => {
    const { api, report } = setup()
    report.analysis.failures[0].step = null
    api.on('GET /api/tasks/tsk_1/tests', [{ ...test, ...record }])
    render(<App />)
    expect(await screen.findByRole('heading', { name: 'Расхождение a6' })).toBeVisible()
    expect(screen.queryByRole('heading', { name: /на шаге/ })).toBeNull()
    expect(screen.queryByText(/После обновления: combobox/)).toBeNull()
    expect(screen.getByRole('button', { name: /Сведения о попытке/ })).toBeEnabled()
  })

  it.each([{ step: null }, { step: 7 }, { number: 2 as const }, { attempt_id: 'att_other' }, { scenario_id: 'smoke' }])(
    'не подставляет шаг из плана при отсутствии подтверждённой строки %o', async (change) => {
      const { report } = setup()
      Object.assign(report.analysis.failures[0], change)
      render(<App />)
      expect(await screen.findByRole('heading', { name: 'Расхождение a6' })).toBeVisible()
      expect(screen.getByText(/Номер шага не установлен/)).toBeVisible()
      expect(screen.queryByText(/Проверенное утверждение/)).toBeNull()
    },
  )

  it('показывает все попытки в сценарии и не объединяет их доказательства', async () => {
    const { api, report } = setup()
    const second: Attempt = { ...first, id: 'att_3', number: 2, steps: [] }
    report.attempts.push(second)
    report.analysis.human_review = false
    report.analysis.failures[0].cause = 'product'
    report.analysis.failures.push({ ...report.analysis.failures[0], attempt_id: second.id, number: 2, step: null })
    report.files.push({ ...file, id: 'fil_2', attempt_id: second.id, kind: 'screenshot', status: 'expired', reason: 'expired' })
    report.results[0] = { ...report.results[0], result: 'failed', category: 'product', reasons: [] }
    api.on('GET /api/runs?task_id=tsk_1', [example<Run>('Run', 1)])
    const user = userEvent.setup()
    render(<App />)
    expect(await screen.findByRole('button', { name: /Сведения о попытке/ })).toBeVisible()
    expect(screen.queryByRole('button', { name: /Снимок экрана/ })).toBeNull()
    await user.click(screen.getByRole('button', { name: /Не пройден/ }))
    const scenario = within(screen.getByRole('dialog'))
    expect(scenario.getByText('Попытка 2 не пройдена')).toBeVisible()
    expect(scenario.getByRole('heading', { name: 'Расхождение на шаге 6 a6' })).toBeVisible()
    expect(scenario.getByRole('heading', { name: 'Расхождение a6' })).toBeVisible()
    expect(scenario.getAllByText(/Итог сценария · дефект продукта/)).toHaveLength(2)
    await user.click(scenario.getByRole('button', { name: /Снимок экрана.*Срок хранения истёк/ }))
    const expired = within(screen.getByRole('dialog', { name: 'Снимок экрана' }))
    expect(expired.queryByRole('link')).toBeNull()
    expect(expired.getByText(/Ссылки нет/)).toBeVisible()
    expect(api.count('GET /api/runs/run_1/files/fil_2')).toBe(0)
  })

  it('пока выполняется вторая попытка, не объявляет повтор отсутствующим', async () => {
    const { api, report } = setup()
    const active: Run = { ...run, status: 'running', finished_at: null, conclusion: null, reasons: [] }
    report.attempts.push({ ...first, id: 'att_3', number: 2, status: 'running', result: null, finished_at: null,
      duration_ms: null, assertion_id: null, expected: null, actual: null, category: null, reasons: [], steps: [] })
    report.results = []
    report.analysis.human_review = false
    report.analysis.failures[0].cause = null
    api.on('GET /api/runs?task_id=tsk_1', [active])
    api.on('GET /api/tasks/tsk_1/plans', [{ ...example<Plan>('Plan'), task_id: 'tsk_1', version: active.plan_version }])
    const user = userEvent.setup()
    render(<App />)
    const pending = await screen.findByRole('button', { name: /Выполняется/ })
    expect(screen.getAllByRole('button', { name: /Ожидает/ })).toHaveLength(5)
    expect(screen.getByText('Попытка 1 не пройдена')).toBeVisible()
    expect(screen.getByText('Отчёт неполный. Данные обновляются по мере выполнения.')).toBeVisible()
    expect(screen.queryByText(/Второй попытки не было/)).toBeNull()
    expect(screen.queryByText(/обязательная повторная попытка не выполнена/)).toBeNull()
    await user.click(pending)
    const scenario = within(screen.getByRole('dialog'))
    expect(scenario.getAllByText(/^Попытка \d .+/).map((item) => item.textContent)).toEqual([
      'Попытка 1 не пройдена', 'Попытка 2 выполняется',
    ])
    expect(scenario.queryByText('Попыток нет.')).toBeNull()
  })

  it('после ошибки выдачи перечитывает отчёт и отключает скачивание', async () => {
    const { api, report } = setup()
    api.on('GET /api/runs/run_1/files/fil_1', () => {
      report.files = [{ ...file, status: 'withheld', reason: 'unsafe' }]
      return apiError(403, 'file_withheld', 'Файл недоступен.')
    })
    const user = userEvent.setup()
    render(<App />)
    await user.click(await screen.findByRole('button', { name: /Сведения о попытке/ }))
    const dialog = within(screen.getByRole('dialog'))
    expect(await dialog.findByText(/Ссылки нет: файл не прошёл проверку безопасности/)).toBeVisible()
    expect(dialog.queryByRole('link')).toBeNull()
    expect(api.count('GET /api/runs/run_1/report')).toBe(2)
  })

  it('не подставляет другую задачу или попытку в адрес отчёта', async () => {
    const { api } = setup()
    api.on('GET /api/runs?task_id=tsk_1', [{ ...run, task_id: 'tsk_other' }])
    render(<App />)
    expect(await screen.findByText('Запуск не найден в этой задаче')).toBeVisible()
    expect(api.count('GET /api/runs/run_1/report')).toBe(0)
  })

  it.each(['attempts', 'files'] as const)('отклоняет чужие данные в %s', async (key) => {
    const { report } = setup()
    report[key][0] = { ...report[key][0], run_id: 'run_other' }
    render(<App />)
    expect(await screen.findByRole('alert')).toHaveTextContent('Отчёт содержит данные другого запуска.')
    expect(screen.queryByRole('button', { name: /Сведения о попытке/ })).toBeNull()
  })

  it('повтор создаёт отдельный запуск, сохраняет ключ и открывает новый отчёт', async () => {
    const { api } = setup()
    api.on('GET /api/runs?task_id=tsk_1', [run])
    let release!: () => void
    const gate = new Promise<void>((done) => { release = done })
    api.on('POST /api/runs/run_1/repeat', () => {
      if (api.count('POST /api/runs/run_1/repeat') === 1) throw new TypeError('Failed to fetch')
      api.on('GET /api/runs?task_id=tsk_1', async () => {
        await gate
        return json(200, [{ ...repeat, status: 'running' }, run])
      })
      return json(201, repeat)
    })
    const user = userEvent.setup()
    render(<App />)
    await user.click(await screen.findByRole('button', { name: 'создать новый запуск' }))
    const dialog = within(screen.getByRole('dialog', { name: 'Новый запуск' }))
    await user.selectOptions(dialog.getByRole('combobox'), 'stage')
    expect(api.count('POST /api/runs/run_1/repeat')).toBe(0)
    await user.click(dialog.getByRole('button', { name: 'Создать новый запуск' }))
    await user.click(await dialog.findByRole('button', { name: 'Повторить запрос' }))
    await waitFor(() => expect(window.location.hash).toBe(runPath(repeat)))
    expect(await screen.findByText('В очереди')).toBeVisible()
    expect(screen.queryByText('Запуск не найден в этой задаче')).toBeNull()
    release()
    expect(await screen.findByText('Выполняется')).toBeVisible()
    expect(screen.getByText('Создан отдельный запуск.')).toBeVisible()
    const [firstRequest, secondRequest] = api.bodies('POST /api/runs/run_1/repeat')
    expect(firstRequest).toEqual(secondRequest)
    expect(firstRequest).toMatchObject({ environment: 'stage', version_no: 2, expected_version: run.version, idempotency_key: expect.any(String) })
  })
})
