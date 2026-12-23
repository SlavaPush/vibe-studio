import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it } from 'vitest'
import App from '@/App'
import type { LatestResult, Overview, SavedScenario, Task } from '@/api/types'
import { apiError, example, fakeApi, json, signedIn } from '@/test/fake-api'

const submit = 'POST /api/tasks'
const titles = { smoke: 'Экран входа, API и версия', login: 'Вход', 'model-catalog': 'Список моделей', 'auth-session': 'Сеанс' }
const latest = (environment: LatestResult['environment'], result: LatestResult['result']): LatestResult => ({
  ...example<LatestResult>('LatestResult'), environment, result, run_id: `run_${environment}`,
})

async function open(change: (overview: Overview) => void = () => {}) {
  const api = fakeApi()
  signedIn(api)
  const overview = example<Overview>('Overview')
  const [smoke] = overview.saved
  overview.saved = Object.entries(titles).map(([scenario_id, title]): SavedScenario => ({ ...smoke, scenario_id, title }))
    .sort((a, b) => a.scenario_id.localeCompare(b.scenario_id))
  change(overview)
  api.on('GET /api/overview', overview)
  api.on('GET /api/tasks', [])
  api.on('GET /api/runs', [])
  render(<App />)
  const block = within(await screen.findByRole('region', { name: 'Сценарии' }))
  await waitFor(() => expect(screen.getByRole('button', { name: 'Новая проверка' })).toBeEnabled())
  return { api, overview, block, user: userEvent.setup() }
}

describe('блок «Сценарии»', () => {
  it('стоит между сборками и последними запусками, раздел в диалоге отсутствует', async () => {
    const { block, user } = await open()
    const regions = screen.getAllByRole('region').map((item) => item.querySelector('h2')?.textContent)
    expect(regions.indexOf('Сборки')).toBeLessThan(regions.indexOf('Сценарии'))
    expect(regions.indexOf('Сценарии')).toBeLessThan(regions.indexOf('Последние запуски'))
    expect(block.getAllByRole('listitem').map((item) => item.querySelector('code')?.textContent))
      .toEqual(['smoke', 'auth-session', 'login', 'model-catalog'])
    await user.click(screen.getByRole('button', { name: 'Новая проверка' }))
    const dialog = within(screen.getByRole('dialog', { name: 'Новая проверка' }))
    expect(dialog.getByRole('region', { name: 'Новая задача по тексту' })).toBeVisible()
    expect(dialog.getAllByRole('region')).toHaveLength(1)
    expect(dialog.queryByText(/[Сс]ценари/)).toBeNull()
  })

  it('«Запустить все» отправляет один запрос со всеми сценариями и открывает задачу', async () => {
    const { api, overview, block, user } = await open()
    const task = { ...example<Task>('Task'), scenario_ids: ['auth-session', 'login', 'model-catalog'] }
    api.on(submit, () => json(201, task))
    api.on(`GET /api/tasks/${task.id}`, task)
    api.on(`GET /api/runs?task_id=${task.id}`, [])
    await user.click(block.getByRole('button', { name: 'Запустить все' }))
    expect(await screen.findByRole('heading', { level: 1, name: 'Набор: 3 сценария' })).toHaveFocus()
    expect(window.location.hash).toBe(`#/tasks/${task.id}`)
    expect(screen.getByText('Сохранённые сценарии auth-session, login, model-catalog')).toBeVisible()
    expect(api.bodies(submit)).toEqual([{
      kind: 'saved', environment: 'stage', version_no: 2, test_sha: overview.saved[0].test_sha,
      scenario_ids: ['smoke', 'auth-session', 'login', 'model-catalog'], idempotency_key: expect.any(String),
    }])
  })

  it('отправляет только отмеченные сценарии, smoke закреплён', async () => {
    const { api, block, user } = await open()
    api.on(submit, () => apiError(409, 'version_mismatch', 'Версия изменилась.'))
    const smoke = block.getByRole('checkbox', { name: titles.smoke })
    expect(smoke).toBeChecked()
    expect(smoke).toBeDisabled()
    expect(smoke).toHaveAccessibleDescription('Выполняется в каждом запуске один раз')
    await user.click(block.getByRole('checkbox', { name: titles.login }))
    expect(block.getByRole('button', { name: 'Запустить выбранные: 1' })).toBeEnabled()
    await user.click(block.getByRole('checkbox', { name: titles['model-catalog'] }))
    await user.click(block.getByRole('checkbox', { name: titles['auth-session'] }))
    await user.click(block.getByRole('checkbox', { name: titles.login }))
    await user.click(block.getByRole('button', { name: 'Запустить выбранные: 2' }))
    expect(await block.findByRole('alert')).toHaveTextContent('Версия изменилась.')
    expect(block.getByRole('button', { name: 'Обновить данные' })).toBeVisible()
    expect(api.bodies(submit)).toEqual([expect.objectContaining({ scenario_ids: ['smoke', 'auth-session', 'model-catalog'] })])
    await user.click(block.getByRole('checkbox', { name: titles['model-catalog'] }))
    await user.click(block.getByRole('checkbox', { name: titles['auth-session'] }))
    expect(block.getByRole('button', { name: 'Запустить все' })).toBeEnabled()
  })

  it('показывает последний результат выбранной среды отдельно от фильтра обзора', async () => {
    const { api, block, user } = await open((overview) => {
      for (const item of overview.saved) {
        if (item.scenario_id === 'login') item.latest = [latest('stage', 'failed'), latest('prod', 'passed')]
        if (item.scenario_id === 'auth-session') item.latest = [latest('prod', 'blocked')]
      }
    })
    api.on(submit, () => apiError(409, 'version_mismatch', 'Версия изменилась.'))
    const row = (title: string) => within(block.getByRole('checkbox', { name: title }).closest('li')!)
    expect(row(titles.login).getByRole('link', { name: /Не пройден.*UTC/ })).toHaveAttribute('href', '#/tasks/tsk_12/runs/run_stage')
    expect(row(titles['auth-session']).getByText('Не запускался')).toBeVisible()
    await user.selectOptions(screen.getByRole('combobox', { name: 'Среда' }), 'prod')
    expect(block.getByLabelText('Среда сценариев')).toHaveValue('stage')
    await user.selectOptions(block.getByLabelText('Среда сценариев'), 'prod')
    expect(row(titles.login).getByRole('link', { name: /Пройден.*UTC/ })).toHaveAttribute('href', '#/tasks/tsk_12/runs/run_prod')
    expect(row(titles['auth-session']).getByRole('link', { name: /Нет заключения/ })).toBeVisible()
    await user.click(block.getByRole('button', { name: 'Запустить все' }))
    expect(api.bodies(submit)).toEqual([expect.objectContaining({ environment: 'prod', version_no: 1 })])
  })

  it('без права записи список виден, флажки и кнопка недоступны', async () => {
    const { api, block } = await open((overview) => {
      overview.saved[0].latest = [latest('stage', 'passed')]
    })
    api.on('GET /api/me', () => apiError(503, 'access_unavailable', 'Проверка доступа недоступна.'))
    await act(async () => { api.stream('/api/events').end() })
    await waitFor(() => expect(block.getByRole('button', { name: 'Запустить все' })).toBeDisabled())
    for (const item of block.getAllByRole('checkbox')) expect(item).toBeDisabled()
    expect(block.getAllByRole('listitem')).toHaveLength(4)
    expect(block.getByRole('link', { name: /Пройден/ })).toBeVisible()
  })

  it('без доступной среды и без сценариев запуск недоступен', async () => {
    const { block } = await open((overview) => {
      for (const item of overview.environments) item.status = 'unavailable'
    })
    expect(block.getByRole('button', { name: 'Запустить все' })).toBeDisabled()
    expect(block.getAllByText('Не запускался')).toHaveLength(4)
    expect(block.queryByRole('alert')).toBeNull()
  })

  it('пустой каталог', async () => {
    const { block } = await open((overview) => { overview.saved = [] })
    expect(block.getByText('Сохранённых сценариев нет.')).toBeVisible()
    expect(block.queryByRole('button')).toBeNull()
  })
})
