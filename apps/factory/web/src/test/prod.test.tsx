import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { ProdRelease, ProdReleaseState } from '@/api/types'
import App from '@/App'
import { ProdReleases } from '@/components/factory/ProdReleases'
import { clearAwaitedDecisions } from '@/lib/use-decision'
import {
  createdProdRelease,
  mergeQueue,
  participants,
  prodNotConfigured,
  prodState,
  releaseQueue,
  releases,
  tasks,
} from '@/mocks/data'
import { FakeEventSource, apiError, deferred, fakeApi, installEventSource, json, taskEvent } from '@/test/fake-api'

const GET = 'GET /api/prod-releases'
const POST = 'POST /api/prod-releases'
const STAGE_SHA = prodState.stage_sha as string
const NEXT_SHA = 'b2c3d4e5f60718293a4b5c6d7e8f901234567890'
const [rolledBack, released] = prodState.releases

const block = () => screen.getByRole('region', { name: 'Выпуск на prod' })
const releaseButton = () => within(block()).getByRole('button', { name: 'Выпустить на prod' })

beforeEach(() => clearAwaitedDecisions())

describe('состояние prod', () => {
  function renderState(state: ProdReleaseState) {
    render(
      <ProdReleases reading={{ state, loading: false, error: null }} releases={releases} tasks={tasks}
        run={(operation) => operation()} onRefresh={vi.fn()} readOnly={false} />,
    )
  }

  const running = { ...rolledBack, finished_at: null, reason: null }
  const cases: [string, ProdRelease, string[]][] = [
    ['деплой', createdProdRelease, ['Деплой', 'Пока на prod работает прежняя версия']],
    ['проверка', { ...running, status: 'verifying', rollback: null }, ['Проверка после деплоя', 'prod вернётся к прежней версии 5e0c1a7']],
    ['откат', { ...running, status: 'rolling_back' }, ['Автоматический откат', 'возвращает prod к прежней версии 5e0c1a7']],
    ['выпущен', released, ['Выпущен', 'Проверка после деплоя пройдена']],
    ['возвращён', rolledBack, ['Выполнен автоматический откат', 'prod вернулся к прежней версии 5e0c1a7', 'Ветка main и задача не менялись', '/healthz не ответил status ok']],
    ['деплой не начат', { ...rolledBack, rollback: null, reason: 'Деплой не начат. Render недоступен.' }, ['Не выпущен', 'на prod осталась прежняя', 'Деплой не начат. Render недоступен.']],
    ['остановлен', { ...rolledBack, status: 'stopped', reason: 'Откат Render завершился статусом canceled.' }, ['Остановлен', 'Проверьте prod вручную', 'Откат Render завершился статусом canceled.']],
  ]

  it.each(cases)('%s: видны состояние, пояснение, причина и участник', (_, release, texts) => {
    renderState({ ...prodState, releases: [release] })
    for (const text of texts) expect(block()).toHaveTextContent(text)
    expect(block()).toHaveTextContent(`выпуск подтвердил участник ${release.participant_name}`)
  })

  it.each([
    ['расхождение', { can_release: false, unavailable_code: 'prod_version_mismatch' as const, live_sha: 'f'.repeat(40) }, 'Рабочая версия не подтверждена'],
    ['Render недоступен', { can_release: false, unavailable_code: 'render_unavailable' as const, live_sha: null }, 'Рабочая версия не проверена'],
    ['после остановки', { releases: [{ ...rolledBack, status: 'stopped' as const }] }, 'Рабочая версия не подтверждена'],
    ['версия проверена', {}, null],
    ['версия stage уже на prod', { can_release: false, unavailable_code: 'already_released' as const }, null],
  ])('карточка prod: %s', (name, changes, mark) => {
    renderState({ ...prodState, ...changes })
    const card = within(block()).getByText('prod', { selector: 'dt' }).parentElement as HTMLElement
    expect(card).toHaveTextContent(mark ? `${mark}Последняя зарегистрированная версия: 5e0c1a7` : '5e0c1a7Последняя зарегистрированная версия')
    const live = within(card).queryByText(/Фактическая версия в Render/)
    if (name === 'расхождение') expect(live).toHaveTextContent('Фактическая версия в Render: fffffff')
    else expect(live).not.toBeInTheDocument()
  })

  it('без настройки видны версии реестра и причина, действие отключено', () => {
    renderState(prodNotConfigured)
    expect(block()).toHaveTextContent('stagea1b2c3dПоследняя зарегистрированная версия')
    expect(block()).toHaveTextContent('prodРабочая версия не проверенаПоследняя зарегистрированная версия: 5e0c1a7')
    expect(releaseButton()).toBeDisabled()
    expect(releaseButton()).toHaveAccessibleDescription(prodNotConfigured.unavailable_reason as string)
  })
})

describe('выпуск на prod в панели', () => {
  function backend(state: unknown = prodState) {
    installEventSource()
    const api = fakeApi()
    api.on('GET /api/me', participants[0])
    api.on('GET /api/tasks', tasks)
    api.on(`GET /api/tasks/${tasks[0].id}`, tasks[0])
    api.on('GET /api/releases', releases)
    api.on('GET /api/release-queue', releaseQueue)
    api.on('GET /api/merge-queue', mergeQueue)
    api.on('GET /api/slots', { used: 1, total: 3 })
    api.on(GET, state)
    return api
  }

  async function connect() {
    render(<App />)
    await screen.findByRole('heading', { name: 'Задачи и выпуски' })
    act(() => FakeEventSource.last('/api/events').open())
    await screen.findByText('На связи')
  }

  const emitProd = () => act(() => FakeEventSource.last('/api/events').emit(
    taskEvent(tasks[0].id, 'prod_status',{ release_id: 'rel_8', prod_release_id: 'rel_p3' }),
  ))

  async function confirm() {
    await waitFor(() => expect(releaseButton()).toBeEnabled())
    fireEvent.click(releaseButton())
    const dialog = await screen.findByRole('alertdialog')
    expect(dialog).toHaveTextContent(`Новая версия: ${STAGE_SHA}`)
    expect(dialog).toHaveTextContent(`Сейчас на prod: ${prodState.prod_sha}`)
    return within(dialog).getByRole('button', { name: 'Выпустить на prod' })
  }

  it('отправляет подтверждённый SHA и показывает результат по событию', async () => {
    const api = backend()
    await connect()
    const button = await confirm()
    const started = { ...prodState, can_release: false, unavailable_reason: 'Выпуск на prod уже выполняется.', releases: [createdProdRelease, ...prodState.releases] }
    api.on(POST, () => {
      api.on(GET, started)
      return json(200, createdProdRelease)
    })
    fireEvent.click(button)
    await within(block()).findByText(/Выпуск подтверждён, деплой ждёт запуска/)
    expect(api.bodies(POST)).toEqual([{ commit_sha: STAGE_SHA, idempotency_key: expect.stringMatching(/.{16,}/) }])
    api.on(GET, { ...started, prod_sha: STAGE_SHA, releases: [{ ...createdProdRelease, status: 'released' }] })
    emitProd()
    expect(await within(block()).findByText('Выпущен')).toBeInTheDocument()
  })

  it('409 показывает причину и новую версию stage', async () => {
    const api = backend()
    await connect()
    const button = await confirm()
    const message = 'На stage теперь версия b2c3d4e, а подтверждена a1b2c3d. Проверьте новую версию и подтвердите выпуск заново.'
    api.on(POST, () => {
      api.on(GET, { ...prodState, stage_sha: NEXT_SHA })
      return apiError(409, 'version_mismatch', message)
    })
    fireEvent.click(button)
    expect(await within(block()).findByRole('alert')).toHaveTextContent(message)
    expect(await within(block()).findByRole('link', { name: /b2c3d4e/ })).toBeInTheDocument()
    expect(releaseButton()).toBeEnabled()
    const reason = 'Выпуск или откат stage ещё не завершён.'
    api.on(GET, { ...prodState, stage_sha: NEXT_SHA, can_release: false, unavailable_reason: reason })
    fireEvent.click(within(block()).getByRole('button', { name: 'Обновить' }))
    await waitFor(() => expect(within(block()).queryByRole('alert')).not.toBeInTheDocument())
    expect(block()).toHaveTextContent(reason)
  })

  it('смена версии stage закрывает открытое подтверждение без отправки', async () => {
    const api = backend()
    await connect()
    await confirm()
    api.on(GET, { ...prodState, stage_sha: NEXT_SHA })
    emitProd()
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument())
    expect(within(block()).getByRole('alert')).toHaveTextContent('решение не отправлено. На stage теперь версия b2c3d4e')
    expect(api.count(POST)).toBe(0)
  })

  it('новое чтение ждёт предыдущего и не задерживает остальную панель', async () => {
    const answers: ReturnType<typeof deferred<Response>>[] = []
    const api = backend(() => {
      const answer = deferred<Response>()
      answers.push(answer)
      return answer.promise
    })
    await connect()
    expect(block()).toHaveTextContent('Проверяем версии stage и prod')
    const before = api.count('GET /api/releases')
    emitProd()
    await waitFor(() => expect(api.count('GET /api/releases')).toBe(before + 1))
    expect(api.count(GET)).toBe(1)
    await act(async () => answers[0].resolve(json(200, prodState)))
    await waitFor(() => expect(api.count(GET)).toBe(2))
    await act(async () => answers[1].resolve(json(200, { ...prodState, stage_sha: NEXT_SHA })))
    expect(await within(block()).findByRole('link', { name: /b2c3d4e/ })).toBeInTheDocument()
    expect(api.count(GET)).toBe(2)
  })
})
