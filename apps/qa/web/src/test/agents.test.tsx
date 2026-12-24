import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it } from 'vitest'
import type { AgentRun, Overview, Report, Run, Task } from '@/api/types'
import App from '@/App'
import { Markdown } from '@/components/Markdown'
import { runPath, taskPath } from '@/lib/history'
import { apiError, example, examples, fakeApi, json, signedIn } from '@/test/fake-api'
import { agentRun, sampleAgents } from '../../scripts/mock-agents.ts'

function setup(name: string, hash?: string) {
  const api = fakeApi()
  signedIn(api)
  const sample = sampleAgents(examples)
  const id = `tsk_${name}`
  const own = <T,>(items: unknown[]) => (items as { task_id: string }[]).filter((item) => item.task_id === id) as T[]
  const task = sample.tasks.find((item) => item.id === id) as Task
  const agents = own<AgentRun>(sample.agents)
  const runs = own<Run>(sample.runs)
  api.on('GET /api/overview', example<Overview>('Overview'))
  api.on(`GET /api/tasks/${id}`, task)
  api.on(`GET /api/tasks/${id}/plans`, own(sample.plans))
  api.on(`GET /api/tasks/${id}/tests`, own(sample.tests))
  api.on(`GET /api/tasks/${id}/agent-runs`, agents)
  api.on(`GET /api/runs?task_id=${id}`, runs)
  for (const run of runs) api.on(`GET /api/runs/${run.id}/report`, sample.reports.get(run.id))
  window.location.hash = hash ?? taskPath(id)
  const send = (objectId: string) => act(async () => {
    api.stream(`/api/tasks/${id}/events`).send({
      event_id: 1, seq: 1, task_id: id, at: '2026-12-24T08:00:00Z', type: 'agent_changed', object_id: objectId, status: null, actor: null, detail: '',
    })
  })
  return { api, id, task, agents, report: sample.reports.get(`run_${name}`) as Report | undefined, send }
}

const section = async () => within(await screen.findByRole('region', { name: 'Работа агентов' }))
const steps = async () => within((await section()).getByRole('list', { name: 'Шаги агентов' })).getAllByRole('heading', { level: 3 })
  .map((item) => within(item.closest('li')!))

describe('шаги агентов в карточке задачи', () => {
  it('ожидание сменяется работой planner по событию agent_changed', async () => {
    const { api, id, agents, send } = setup('wait')
    render(<App />)
    const scope = await section()
    expect(scope.getByRole('status')).toHaveTextContent('Planner ждёт запуска.')
    expect(scope.queryByText(/Время работы/)).not.toBeInTheDocument()
    expect(scope.queryByText('План теста')).not.toBeInTheDocument()
    await waitFor(() => expect(api.streams(`/api/tasks/${id}/events`)).toHaveLength(1))
    api.on(`GET /api/tasks/${id}/agent-runs`, [{ ...agents[0], status: 'running', started_at: new Date(Date.now() - 75_000).toISOString() }])
    await send(agents[0].id)
    await waitFor(() => expect(scope.getByRole('status')).toHaveTextContent('Planner исследует приложение и пишет план теста.'))
    expect(scope.getByText(/Время работы: 1 мин 1\d с · Расход: пока неизвестен · Модель: claude-sonnet-5-6/)).toBeInTheDocument()
  })

  it('generator работает по готовому плану, план раскрывается только для чтения', async () => {
    setup('generator')
    render(<App />)
    const scope = await section()
    expect(scope.getByRole('status')).toHaveTextContent('Generator пишет файл теста по плану.')
    const [planner, generator] = await steps()
    expect(planner.getByText('Готово')).toBeInTheDocument()
    expect(planner.getByText(/Время работы: 3 мин 12 с · Расход: \$0\.3142/)).toBeInTheDocument()
    expect(generator.getByText('Работает')).toBeInTheDocument()
    const plan = scope.getByText('План теста', { selector: 'summary' })
    expect(plan.closest('details')).not.toHaveAttribute('open')
    await userEvent.click(plan)
    expect(scope.getByRole('heading', { name: 'Лимит 4500 символов' })).toBeVisible()
    expect(scope.getByText('В поле не больше 4500 символов.', { exact: false })).toBeVisible()
  })

  it('проверку файла выполняет код, прогоны другой редакции плана не показываются', async () => {
    const { api, id, task, agents } = setup('generator')
    api.on(`GET /api/tasks/${id}`, { ...task, step: 'verify' })
    api.on(`GET /api/tasks/${id}/agent-runs`, [{ ...agents[0], plan_version: 7 }, { ...agents[1], status: 'finished', outcome: 'done' }])
    render(<App />)
    expect((await section()).getByRole('status')).toHaveTextContent('Код проверяет файл теста.')
    expect(await steps()).toHaveLength(1)
    expect(screen.getByRole('heading', { name: 'Создание теста, шаг: проверка файла' })).toBeInTheDocument()
  })

  it('отказ шага показывает причину, автор повторяет шаг решением retry', async () => {
    const { api, id, task } = setup('failed')
    api.on(`POST /api/tasks/${id}/decisions`, () => json(200, { ...task, status: 'generating' }))
    render(<App />)
    const [, generator] = await steps()
    expect(generator.getByText('Истекло время шага')).toBeInTheDocument()
    expect(generator.getByText('Причина: Агент не завершил файл теста за 15 минут.')).toBeInTheDocument()
    expect(screen.getByText('истекло предельное время шага')).toBeInTheDocument()
    const button = screen.getByRole('button', { name: 'Повторить шаг' })
    await waitFor(() => expect(button).toBeEnabled())
    await userEvent.click(button)
    await waitFor(() => expect(api.bodies(`POST /api/tasks/${id}/decisions`)).toMatchObject([{ action: 'retry', expected_version: task.version }]))
  })

  it('резервный агент отмечен, до его запуска видна передача шага', async () => {
    const { api, id, agents, send } = setup('fallback')
    api.on(`GET /api/tasks/${id}/agent-runs`, agents.slice(0, 1))
    render(<App />)
    const scope = await section()
    expect(scope.getByRole('status')).toHaveTextContent('Основная модель недоступна. Шаг передаётся резервной.')
    await waitFor(() => expect(api.streams(`/api/tasks/${id}/events`)).toHaveLength(1))
    api.on(`GET /api/tasks/${id}/agent-runs`, agents)
    await send(agents[1].id)
    expect(await scope.findByText('Основная модель недоступна, шаг выполняет резервная.')).toBeInTheDocument()
    expect(scope.getByText(/Модель: gpt-6\.2-sol/)).toBeInTheDocument()
    expect(scope.getByRole('status')).toHaveTextContent('Planner исследует приложение')
  })

  it('без запусков агентов и при ответе 404 карточка открывается без раздела, другая ошибка видна', async () => {
    const { api, id } = setup('wait')
    const path = `GET /api/tasks/${id}/agent-runs`
    api.on(path, () => json(404, { detail: 'Not Found' }))
    const view = render(<App />)
    expect(await screen.findByRole('heading', { level: 1, name: 'Ожидание агента' })).toBeInTheDocument()
    expect(screen.queryByRole('region', { name: 'Работа агентов' })).not.toBeInTheDocument()
    view.unmount()
    api.on(path, () => apiError(503, 'access_unavailable', 'Доступ не проверен.'))
    render(<App />)
    expect(await screen.findByText('Доступ не проверен.')).toBeInTheDocument()
  })
})

describe('итог healer в отчёте', () => {
  const open = (name: string) => setup(name, `#/tasks/tsk_${name}/runs/run_${name}`)

  it('ожидание сменяется исправлением: diff и ссылка на новый запуск', async () => {
    const { api, id, report, send } = open('healing')
    render(<App />)
    expect(await screen.findByText(/Healer разбирает ошибку теста/)).toBeInTheDocument()
    await waitFor(() => expect(api.streams(`/api/tasks/${id}/events`)).toHaveLength(1))
    const heal = {
      ...report!.heal!, status: 'finished', outcome: 'done', finished_at: '2026-12-24T08:03:17Z', next_run_id: 'run_next',
      diff: '--- a/t.ts\n+++ b/t.ts\n@@ -1 +1 @@\n-старый\n+новый\n',
    }
    api.on('GET /api/runs/run_healing/report', { ...report, heal })
    await send(heal.id)
    expect(await screen.findByText(/Тест исправлен, создан новый запуск\. Заключение этого запуска не изменилось\./)).toBeInTheDocument()
    const diff = screen.getByRole('region', { name: 'Изменения в файле теста' })
    expect(within(diff).getByText('+новый')).toHaveClass('added')
    expect(within(diff).getByText('-старый')).toHaveClass('removed')
    expect(within(diff).getByText('+++ b/t.ts')).toHaveClass('mark')
    expect(diff).toHaveAttribute('tabindex', '0')
    expect(screen.getByRole('link', { name: 'Открыть новый запуск' })).toHaveAttribute('href', runPath({ id: 'run_next', task_id: id }))
  })

  it('без изменений показывает вывод агента, без diff и ссылки', async () => {
    open('unchanged')
    render(<App />)
    expect(await screen.findByText(/Healer не изменил тест\. Заключение/)).toBeInTheDocument()
    expect(screen.getByText(/расхождение относится к продукту/)).toBeInTheDocument()
    expect(screen.queryByText(/Изменения/)).not.toBeInTheDocument()
    expect(screen.queryByRole('link', { name: 'Открыть новый запуск' })).not.toBeInTheDocument()
  })

  it('отклонённое исправление показывает причину', async () => {
    open('rejected')
    render(<App />)
    expect(await screen.findByText(/Исправление отклонено проверкой файла/)).toBeInTheDocument()
    expect(screen.getByText('Причина: Число вызовов expect уменьшилось с 1 до 0.')).toBeInTheDocument()
    expect(screen.getByRole('region', { name: 'Изменения, которые не применены' })).toBeInTheDocument()
  })

  it.each([
    ['failed', 'agent_failed', 'Healer не выдал результат.', 'агент не выдал результат'],
    ['provider_error', 'model_unavailable', 'Модель недоступна. Тест не изменён.', 'провайдер отклонил обращение к модели'],
    ['timeout', 'agent_timeout', 'Истекло время работы healer.', 'истекло предельное время шага'],
    ['interrupted', 'agent_interrupted', 'Работа healer прервана.', 'работа агента прервана'],
  ])('исход %s показывает причину', async (outcome, reason, result, text) => {
    const { api, id, report } = open('rejected')
    api.on('GET /api/runs/run_rejected/report', { ...report, heal: { ...agentRun(id, 'healer'), run_id: 'run_rejected', outcome, reason } })
    render(<App />)
    expect(await screen.findByText(result, { exact: false })).toBeInTheDocument()
    expect(screen.getByText(`Причина: ${text}`)).toBeInTheDocument()
  })
})

describe('Markdown', () => {
  it('строит вложенные списки, нумерацию, код и выделение, HTML выводит текстом', () => {
    const source = [
      '# Заголовок', '', 'Первая строка', '**важно** и `код`', '', '3. Шаг', '    - expect: один', '', '    - expect: два', '4. Ещё шаг',
      '', '```ts', 'const a = 1', '```', '', '<img src=x onerror=alert(1)>',
    ].join('\n')
    const { container } = render(<Markdown source={source} />)
    expect(screen.getByRole('heading', { level: 3, name: 'Заголовок' })).toBeInTheDocument()
    const list = container.querySelector('ol')!
    expect(list).toHaveAttribute('start', '3')
    expect(list.children).toHaveLength(2)
    expect(list.querySelectorAll('ul > li')).toHaveLength(2)
    expect(container.querySelector('strong')).toHaveTextContent('важно')
    expect(container.querySelector('p code')).toHaveTextContent('код')
    expect(container.querySelector('pre')).toHaveTextContent('const a = 1')
    expect(container.querySelector('img')).toBeNull()
    expect(screen.getByText('<img src=x onerror=alert(1)>')).toBeInTheDocument()
  })
})
