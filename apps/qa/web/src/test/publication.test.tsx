import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import App from '@/App'
import type { Participant, Plan, Preview, Publication, QaEvent, Run, Task, TestRecord } from '@/api/types'
import { runPath } from '@/lib/history'
import { sha256 } from '@/lib/sha256'
import { clearPendingActions } from '@/lib/use-action'
import { POLL_MS } from '@/lib/use-live'
import { apiError, example, fakeApi, json, signedIn, unauthorized } from '@/test/fake-api'

const current = 'GET /api/runs/run_1/publication-preview'
const history = 'GET /api/tasks/tsk_1/publications'
const post = 'POST /api/runs/run_1/publications'
const retry = 'POST /api/publications/pub_1/retry'
const events = '/api/tasks/tsk_1/events'
const confirm = 'Подтвердить и открыть черновик PR'
const again = 'Повторить публикацию без изменений'
const resend = 'Повторить тот же запрос в QA Studio'
const other = { ...example<Participant>('Participant'), id: 'prt_2', display_name: 'Участник 2' }
const poll = () => act(async () => { await vi.advanceTimersByTimeAsync(POLL_MS) })

function delayedResponse() {
  let resolve!: (response: Response) => void
  const promise = new Promise<Response>((done) => { resolve = done })
  return { promise, resolve }
}

function setup() {
  sessionStorage.clear()
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
  const api = fakeApi()
  signedIn(api)
  const task = example<Task>('Task', 4)
  const run = { ...example<Run>('Run', 1), initiator: other }
  const test = example<TestRecord>('Test')
  const plan: Plan = { ...example<Plan>('Plan'), status: 'approved', approved_by: task.author }
  const preview = example<Preview>('Preview')
  const publication = example<Publication>('Publication')
  const opened: Publication = { ...example<Publication>('Publication', 2), ci_status: 'pending' }
  const failed = { ...example<Publication>('Publication', 1), reason: 'github_rejected' }
  api.on('GET /api/overview', example('Overview'))
  api.on('GET /api/tasks/tsk_1', task)
  api.on('GET /api/tasks/tsk_1/tests', [test])
  api.on('GET /api/tasks/tsk_1/plans', [plan])
  api.on('GET /api/runs?task_id=tsk_1', [run])
  api.on(history, [])
  api.on(current, preview)
  window.location.hash = runPath(run)
  return { api, task, run, test, plan, preview, publication, opened, failed }
}

const dialog = () => within(screen.getByRole('dialog', { name: 'Публикация теста' }))
const button = (name: string) => dialog().getByRole('button', { name })
const open = async () => {
  const user = userEvent.setup()
  render(<App />)
  await user.click(await screen.findByRole('button', { name: 'Посмотреть изменение' }))
  return user
}

describe('публикация из отчёта', () => {
  it('показывает собственный PR один раз вместе с проверенным изменением после исчезновения текущего diff', async () => {
    const { api, opened, publication, preview } = setup()
    api.on(post, () => {
      api.on(history, [publication])
      return json(201, publication)
    })
    const user = await open()
    await user.click(button(confirm))
    await dialog().findByText(/Запрос принят/)
    const currentPR = { ...example<Preview>('Preview', 1), base_sha: preview.base_sha, existing_url: opened.pr_url }
    api.on(current, currentPR)
    api.on(history, [{ ...opened, ci_status: null }])
    api.stream(events).send({ event_id: 102, task_id: 'tsk_1', seq: 1, object_id: 'pub_1', type: 'publication_changed' } as QaEvent)
    await dialog().findByText('CI · Нет данных')
    expect(dialog().getAllByRole('link')).toHaveLength(1)
    expect(dialog().getByText('Подтверждённое изменение')).toBeVisible()
    expect(dialog().getByText(preview.diff_sha256!)).toBeVisible()
    expect(screen.getByRole('dialog').textContent).toContain(preview.diff)
    expect(dialog().queryByText(/отличается от подтверждённого|Сверить новое изменение/)).toBeNull()
    button('Скопировать Полный diff').focus()
    currentPR.base_sha = 'e'.repeat(40)
    api.on(history, [{ ...opened, version: 4, ci_status: 'passed' }])
    await poll()
    await dialog().findByText('CI · Пройдено')
    expect(button('Скопировать Полный diff')).toHaveFocus()
    expect(dialog().getByText(currentPR.base_sha)).toBeVisible()
    expect(dialog().getByText('Базовый SHA репозитория тестов').parentElement).toHaveTextContent(preview.base_sha)
    expect(dialog().queryByRole('button', { name: /Повторить|Подтвердить/ })).toBeNull()
    await user.click(button('Закрыть'))
    expect(screen.getAllByRole('link', { name: /Открыть PR/ })).toHaveLength(1)
    expect(api.count(post)).toBe(1)
  })

  it.each(['withheld', 'tampered', 'wrong_path'])('не раскрывает сохранённое изменение после %s', async (reason) => {
    const { api, opened, preview } = setup()
    if (reason === 'withheld') api.on(current, () => apiError(403, 'file_withheld', 'Материал недоступен.'))
    if (reason === 'tampered') opened.preview.diff += 'подмена'
    if (reason === 'wrong_path') opened.preview.path = 'tests/other.ts'
    api.on(history, [opened])
    render(<App />)
    await screen.findByText(/Проверка безопасности запретила|Не удалось сверить/)
    expect(screen.queryByRole('button', { name: /Сверить версию|Посмотреть изменение/ })).toBeNull()
    expect(document.body.textContent).not.toContain(preview.diff_sha256)
  })

  it('оставляет фокус на diff при получении подтверждения из другой вкладки', async () => {
    const { api, opened, preview } = setup()
    await open()
    const copy = button('Скопировать Полный diff')
    copy.focus()
    api.on(current, { ...example<Preview>('Preview', 1), base_sha: preview.base_sha, existing_url: opened.pr_url })
    api.on(history, [opened])
    await poll()
    await dialog().findByText('Подтверждённое изменение')
    expect(copy).toHaveFocus()
    expect(dialog().queryByRole('button', { name: confirm })).toBeNull()
    expect(api.count(post)).toBe(0)
  })

  it('после обрыва и сверки разрешает повтор с версией отказа и новым ключом', async () => {
    const { api, publication, failed } = setup()
    api.on(post, () => {
      api.on(history, [{ ...publication, status: 'unknown', version: 2 }])
      throw new TypeError('network')
    })
    const user = await open()
    await user.click(button(confirm))
    await dialog().findByText(/Исполнитель ищет/)
    expect(dialog().queryByRole('button', { name: /Повторить|Подтвердить/ })).toBeNull()
    expect(sessionStorage.length).toBe(0)
    api.on(history, [{ ...failed, reason: 'not_created', version: 3 }])
    api.stream(events).send({ event_id: 103, task_id: 'tsk_1', seq: 1, object_id: 'pub_1', type: 'publication_changed' } as QaEvent)
    await dialog().findByText(/PR не создан/)
    api.on(retry, () => {
      api.on(history, [{ ...publication, version: 4 }])
      return json(200, { ...publication, version: 4 })
    })
    await user.click(button(again))
    await dialog().findByText(/Запрос принят/)
    expect(api.count(post)).toBe(1)
    expect(api.bodies(retry)).toEqual([{ expected_version: 3, idempotency_key: expect.any(String) }])
    expect(api.requests(retry)[0].body).not.toMatchObject({ idempotency_key: (api.requests(post)[0].body as { idempotency_key: string }).idempotency_key })
  })

  it.each([
    ['branch_conflict', /владельца репозитория устранить конфликт/, true],
    ['check_failed', /обнаружено несовпадение/, false],
    ['already_exists', /уже есть в репозитории/, false],
    ['unknown_refusal', /Причина не определена/, false],
  ] as const)('объясняет отказ %s и проверяет право повтора', async (reason, message, allowed) => {
    const { api, failed } = setup()
    api.on(history, [{ ...failed, reason }])
    await open()
    expect(dialog().getByText(message)).toBeVisible()
    expect(screen.getByRole('dialog').textContent).not.toContain(reason)
    expect(Boolean(dialog().queryByRole('button', { name: again }))).toBe(allowed)
    expect(dialog().queryByRole('button', { name: confirm })).toBeNull()
  })

  it('после отказа outcome_unknown ждёт нового состояния даже при задержке списка', async () => {
    const { api, failed } = setup()
    api.on(history, [failed])
    api.on(retry, () => apiError(409, 'outcome_unknown', 'Исход неизвестен.'))
    const user = await open()
    await user.click(button(again))
    await dialog().findByText(/Дождитесь сверки с GitHub/)
    expect(dialog().queryByRole('button', { name: /Повторить|Подтвердить/ })).toBeNull()
    api.on(history, [{ ...failed, version: 4, reason: 'not_created' }])
    await poll()
    expect(await dialog().findByRole('button', { name: 'Сверить новое изменение' })).toBeVisible()
    await user.click(button('Сверить новое изменение'))
    expect(button(again)).toBeVisible()
    expect(api.count(retry)).toBe(1)
  })

  it('требует нового решения при другом diff на той же базе после отказа', async () => {
    const { api, failed, preview, run } = setup()
    api.on(history, [failed])
    const user = await open()
    expect(button(again)).toBeVisible()
    const diff = preview.diff + '+добавленная строка\n'
    const diff_sha256 = await sha256(new TextEncoder().encode(diff).buffer)
    api.on(current, { ...preview, diff, diff_sha256 })
    await poll()
    await user.click(await dialog().findByRole('button', { name: 'Сверить новое изменение' }))
    expect(api.count(post)).toBe(0)
    expect(dialog().queryByRole('button', { name: again })).toBeNull()
    expect(dialog().getByText(diff_sha256)).toBeVisible()
    api.on(post, () => apiError(409, 'decision_not_allowed', 'Недоступно.'))
    await user.click(button(confirm))
    await dialog().findByRole('alert')
    expect(api.count(retry)).toBe(0)
    expect(api.bodies(post)).toEqual([{ base_sha: preview.base_sha, file_sha256: preview.file_sha256,
      expected_version: run.version, diff_sha256, idempotency_key: expect.any(String) }])
    expect(dialog().queryByRole('button', { name: /Повторить|Подтвердить|Сверить новое/ })).toBeNull()
  })
  it('даёт автору сверить diff и публичные тексты чужого запуска, читает состояние после одного подтверждения', async () => {
    const { api, run, preview, publication, opened } = setup()
    preview.pr_body += '<img src=x onerror=alert(1)>'
    publication.preview = preview
    opened.preview = preview
    const delayed = delayedResponse()
    api.on(post, () => delayed.promise)
    const user = await open()
    const contents = screen.getByRole('dialog')
    for (const value of [preview.path, run.test_sha, preview.file_sha256, preview.diff_sha256, preview.base_sha,
      preview.commit_sha, preview.diff, preview.commit_message, preview.pr_title, preview.pr_body]) {
      expect(contents.textContent).toContain(value)
    }
    expect(contents.querySelector('img')).toBeNull()
    expect(dialog().getByText(/Слияние и добавление в регресс/)).toBeVisible()
    await user.click(button('Скопировать Полный diff'))
    expect(await navigator.clipboard.readText()).toBe(preview.diff)
    expect(api.count(post)).toBe(0)
    await user.dblClick(button(confirm))
    expect(api.bodies(post)).toEqual([{ ...example<object>('ConfirmPublication'), idempotency_key: expect.any(String) }])
    expect(dialog().getByText(/Отправляем запрос/)).toBeVisible()
    api.on(history, [opened])
    delayed.resolve(json(201, publication))
    expect(await dialog().findByText('PR · Черновик')).toBeVisible()
    expect(dialog().getByText('CI · Ожидается')).toBeVisible()
    expect(dialog().getByRole('link', { name: 'Открыть PR №1 в GitHub' })).toHaveAttribute('href', opened.pr_url)
    expect(dialog().queryByRole('button', { name: confirm })).toBeNull()
    expect(within(screen.getByRole('complementary')).getByText('Не пройдено')).toBeVisible()
    expect(api.count(post)).toBe(1)
  })

  it('показывает инициатору чужой задачи только просмотр, в том числе после отказа', async () => {
    const { api, failed } = setup()
    signedIn(api, other)
    await open()
    expect(dialog().getByText(/только автор задачи — Участник 1/)).toBeVisible()
    expect(dialog().queryByRole('button', { name: confirm })).toBeNull()
    api.on(history, [failed])
    await poll()
    expect(await dialog().findByText(/GitHub отклонил запрос/)).toBeVisible()
    expect(dialog().queryByRole('button', { name: again })).toBeNull()
    expect(api.calls.every((item) => item.method === 'GET')).toBe(true)
  })

  it.each(['saved', 'running', 'rejected', 'plan', 'version', 'hash', 'path'])('не предлагает публикацию при %s', async (reason) => {
    const { api, run, task, test, plan } = setup()
    if (reason === 'saved') task.kind = 'saved'
    if (reason === 'running') run.status = 'running'
    if (reason === 'rejected') test.review_ok = false
    if (reason === 'plan') plan.status = 'superseded'
    if (reason === 'version') plan.test_sha = 'd'.repeat(40)
    if (reason === 'hash') test.file_sha256 = '9'.repeat(64)
    if (reason === 'path') test.path = '../tests/other.ts'
    render(<App />)
    expect(await screen.findByRole('complementary')).toBeVisible()
    expect(screen.queryByText('Публикация теста')).toBeNull()
    expect(api.count(current)).toBe(0)
  })

  it.each(['run_id', 'file_sha256', 'path', 'diff_sha256', 'diff', 'base_sha'] as const)(
    'блокирует несовпадающее поле %s', async (field) => {
      const { preview } = setup()
      preview[field] += 'x'
      render(<App />)
      expect(await screen.findByText(/Не удалось сверить изменение/)).toBeVisible()
      expect(screen.queryByText('Посмотреть изменение')).toBeNull()
    },
  )

  it('обновляет просмотр по событию, запоздавший ответ не подменяет новую базу', async () => {
    const { api, preview } = setup()
    const slow = delayedResponse()
    api.on(current, () => slow.promise)
    render(<App />)
    await screen.findByText(/Получаем данные публикации/)
    api.on(current, () => apiError(409, 'preview_pending', 'Подготовка.'))
    await poll()
    expect(await screen.findByText(/Изменение ещё не готово/)).toBeVisible()
    const next = { ...preview, base_sha: 'e'.repeat(40) }
    api.on(current, next)
    api.stream(events).send({ event_id: 100, task_id: 'tsk_1', seq: 1, object_id: 'run_1', type: 'preview_changed' } as QaEvent)
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Посмотреть изменение' }))
    await act(async () => { slow.resolve(json(200, preview)) })
    expect(dialog().getByText(next.base_sha)).toBeVisible()
    preview.base_sha = 'b'.repeat(40)
    api.on(current, preview)
    await poll()
    expect(await dialog().findByText(/Данные изменились/)).toBeVisible()
    expect(dialog().queryByRole('button', { name: confirm })).toBeNull()
    await user.click(button('Сверить новое изменение'))
    expect(dialog().getByText(preview.base_sha)).toBeVisible()
    expect(button(confirm)).toBeEnabled()
    expect(api.count(post)).toBe(0)
  })

  it('после конфликта версии требует просмотра и нового решения с новым ключом', async () => {
    const { api, preview } = setup()
    api.on(post, () => {
      preview.base_sha = 'e'.repeat(40)
      return apiError(409, 'version_mismatch', 'Изменение заменено.')
    })
    const user = await open()
    await user.click(button(confirm))
    await user.click(await dialog().findByRole('button', { name: 'Сверить новое изменение' }))
    expect(api.count(post)).toBe(1)
    expect(dialog().getByText(preview.base_sha)).toBeVisible()
    await user.click(button(confirm))
    const [first, second] = api.bodies(post) as { idempotency_key: string; base_sha: string }[]
    expect(first.idempotency_key).not.toEqual(second.idempotency_key)
    expect(second.base_sha).toEqual(preview.base_sha)
  })

  it('заменяет diff и требует просмотра даже при неизменной базе', async () => {
    const { api, preview } = setup()
    const user = await open()
    const diff = preview.diff + '+новая строка\n'
    const hash = await sha256(new TextEncoder().encode(diff).buffer)
    api.on(current, { ...preview, diff, diff_sha256: hash })
    await poll()
    await dialog().findByText(/Данные изменились/)
    expect(dialog().queryByRole('button', { name: confirm })).toBeNull()
    await user.click(button('Сверить новое изменение'))
    expect(dialog().getByText(hash)).toBeVisible()
    expect(button(confirm)).toBeEnabled()
    expect(api.count(post)).toBe(0)
  })

  it('при повторном чтении сохраняет фокус и блокирует отправку до проверки состояния', async () => {
    const { api, publication } = setup()
    const user = await open()
    const slow = delayedResponse()
    api.on(history, () => slow.promise)
    button(confirm).focus()
    await poll()
    await waitFor(() => expect(button(confirm)).toHaveAttribute('aria-disabled', 'true'))
    expect(button(confirm)).toHaveFocus()
    await user.keyboard('{Enter}')
    slow.resolve(json(200, [{ ...publication, status: 'unknown' }]))
    expect(await dialog().findByText(/Исполнитель ищет/)).toBeVisible()
    expect(dialog().queryByRole('button', { name: confirm })).toBeNull()
    expect(api.count(post)).toBe(0)
  })

  it('после github_rejected и смены базы требует отдельного подтверждения заново', async () => {
    const { api, failed, preview } = setup()
    api.on(history, [failed])
    const user = await open()
    expect(button(again)).toBeVisible()
    preview.base_sha = 'f'.repeat(40)
    await poll()
    expect(await dialog().findByText('Прежний базовый SHA')).toBeVisible()
    expect(dialog().queryByRole('button', { name: again })).toBeNull()
    await user.click(button('Сверить новое изменение'))
    expect(button(confirm)).toBeVisible()
    expect(api.count(post)).toBe(0)
    expect(api.count(retry)).toBe(0)
  })

  it('не выдаёт чужую публикацию за текущую при несовпадении задачи, участника или отчёта', async () => {
    const { api, opened } = setup()
    for (const stale of [{ task_id: 'tsk_2' }, { initiator: other }, { report_url: 'https://vibe.test/qa/#/tasks/tsk_1/runs/run_4' },
      { run_id: 'run_2' }, { branch: 'qa/pub_another' }]) {
      api.on(history, [{ ...opened, ...stale }])
      const view = render(<App />)
      expect(await screen.findByText(/Не удалось сверить публикацию/)).toBeVisible()
      expect(screen.queryByRole('link', { name: /в GitHub/ })).toBeNull()
      expect(screen.queryByText('Посмотреть изменение')).toBeNull()
      view.unmount()
    }
  })

  it('не предлагает вторую публикацию, пока сверяется публикация того же файла из другого запуска', async () => {
    const { api, publication, preview } = setup()
    api.on(history, [{ ...publication, run_id: 'run_2', preview: { ...preview, run_id: 'run_2' }, status: 'unknown' }])
    await open()
    expect(dialog().getByRole('link', { name: 'в другом запуске' })).toHaveAttribute('href', '#/tasks/tsk_1/runs/run_2')
    expect(dialog().queryByRole('button', { name: confirm })).toBeNull()
    expect(dialog().queryByText(/Исполнитель ищет/)).toBeNull()
  })

  it('после подтверждения запрещает повтор до обнаружения публикации в списке', async () => {
    const { api, publication } = setup()
    api.on(post, () => json(201, publication))
    const user = await open()
    await user.click(button(confirm))
    expect(await dialog().findByText(/Не удалось сверить публикацию/)).toBeVisible()
    expect(dialog().queryByRole('button', { name: confirm })).toBeNull()
    api.on(history, [publication])
    await user.click(button('Обновить данные публикации'))
    expect(await dialog().findByText(/Запрос принят/)).toBeVisible()
    expect(api.count(post)).toBe(1)
  })

  it.each([0, 500, 503])('после потери ответа или ошибки %i сохраняет путь, тело и ключ даже при возврате в отчёт', async (code) => {
    const { api, run, publication } = setup()
    api.on(post, () => {
      if (!code) throw new TypeError('network')
      return apiError(code, code === 500 ? 'internal_error' : 'access_unavailable', 'Ответ недоступен.')
    })
    const user = await open()
    await user.click(button(confirm))
    expect(await dialog().findByRole('button', { name: resend })).toBeVisible()
    await user.click(button('Закрыть'))
    window.location.hash = '#/tasks/tsk_1/runs/run_not_here'
    await screen.findByText('Запуск не найден в этой задаче')
    window.location.hash = runPath(run)
    await user.click(await screen.findByRole('button', { name: 'Посмотреть изменение' }))
    expect(dialog().queryByRole('button', { name: confirm })).toBeNull()
    api.on(post, () => {
      api.on(history, [publication])
      return json(201, publication)
    })
    await user.click(await dialog().findByRole('button', { name: resend }))
    expect(await dialog().findByText(/Запрос принят/)).toBeVisible()
    const bodies = api.bodies(post)
    expect(bodies).toEqual([bodies[0], bodies[0]])
  })

  it.each([post, retry])('после перезагрузки восстанавливает только ключ точного запроса %s', async (route) => {
    const { api, failed, publication } = setup()
    if (route === retry) api.on(history, [failed])
    api.on(route, () => { throw new TypeError('network') })
    const user = await open()
    await user.click(button(route === retry ? again : confirm))
    await dialog().findByRole('button', { name: resend })
    expect(Object.keys(sessionStorage)).toEqual([expect.stringMatching(/^vibe-qa-publication:[0-9a-f]{64}$/)])
    expect(sessionStorage.getItem(sessionStorage.key(0)!)).toMatch(/^[0-9a-f]{64}:[0-9a-f-]{36}$/)
    cleanup()
    clearPendingActions()
    await open()
    expect(api.count(route)).toBe(1)
    expect(dialog().queryByRole('button', { name: route === retry ? again : confirm })).toBeNull()
    api.on(route, () => {
      api.on(history, [publication])
      return json(route === retry ? 200 : 201, publication)
    })
    await user.click(button(resend))
    await dialog().findByText(/Запрос принят/)
    const [first, second] = api.bodies(route)
    expect(second).toEqual(first)
    expect(sessionStorage.length).toBe(0)
  })

  it.each(['session', 'version', 'change', 'actor', 'known'])('после перезагрузки не переносит ключ при изменении %s', async (kind) => {
    const { api, preview, run, publication } = setup()
    api.on(post, () => { throw new TypeError('network') })
    const user = await open()
    await user.click(button(confirm))
    await dialog().findByRole('button', { name: resend })
    cleanup()
    clearPendingActions()
    if (kind === 'session') api.on('GET /api/me', { ...example<Participant>('Participant'), expires_at: '2026-12-25T19:00:00Z' })
    if (kind === 'version') run.version++
    if (kind === 'change') preview.pr_title += ' · новый заголовок'
    if (kind === 'actor') signedIn(api, other)
    if (kind === 'known') api.on(history, [publication])
    await open()
    expect(dialog().queryByRole('button', { name: resend })).toBeNull()
    expect(api.count(post)).toBe(1)
    expect(sessionStorage.length).toBe(0)
  })

  it('при запрете хранилища повторяет запрос в пределах документа без нового ключа', async () => {
    const { api, publication } = setup()
    vi.stubGlobal('sessionStorage', new Proxy({}, { get() { throw new Error('Доступ закрыт') } }))
    api.on(post, () => { throw new TypeError('network') })
    const user = await open()
    await user.click(button(confirm))
    const same = await dialog().findByRole('button', { name: resend })
    api.on(post, () => {
      api.on(history, [publication])
      return json(201, publication)
    })
    await user.click(same)
    await dialog().findByText(/Запрос принят/)
    const [first, second] = api.bodies(post)
    expect(second).toEqual(first)
  })

  it('удаляет ключ публикации при смене участника и не затрагивает другие данные вкладки', async () => {
    const { api } = setup()
    sessionStorage.setItem('other', 'value')
    api.on(post, () => { throw new TypeError('network') })
    const user = await open()
    await user.click(button(confirm))
    await dialog().findByRole('button', { name: resend })
    expect(sessionStorage.length).toBe(2)
    signedIn(api, other)
    api.stream(events).end()
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(Object.keys(sessionStorage)).toEqual(['other'])
  })

  it('после потери ответа видит unknown и найденный закрытый PR, не отправляет повтор', async () => {
    const { api, publication, opened } = setup()
    api.on(post, () => {
      api.on(history, [{ ...publication, status: 'unknown', version: 2 }])
      throw new TypeError('network')
    })
    const user = await open()
    await user.click(button(confirm))
    expect(await dialog().findByText(/Исполнитель ищет/)).toBeVisible()
    expect(dialog().queryByRole('button', { name: /Повторить|Подтвердить/ })).toBeNull()
    api.on(history, [{ ...opened, pr_status: 'closed', ci_status: 'failed' }])
    api.stream(events).send({ event_id: 101, task_id: 'tsk_1', seq: 1, object_id: 'pub_1', type: 'publication_changed' } as QaEvent)
    expect(await dialog().findByText('PR · Закрыт')).toBeVisible()
    expect(dialog().getByText('CI · Не пройдено')).toBeVisible()
    expect(api.count(post)).toBe(1)
    expect(api.count(retry)).toBe(0)
  })

  it('только установленный отказ допускает повтор с версией публикации и тем же ключом при обрыве', async () => {
    const { api, failed, publication, opened } = setup()
    api.on(history, [failed])
    api.on(retry, () => { throw new TypeError('network') })
    const user = await open()
    await user.click(button(again))
    const [body] = api.bodies(retry)
    expect(body).toEqual({ expected_version: failed.version, idempotency_key: expect.any(String) })
    api.on(retry, () => {
      api.on(history, [{ ...opened, pr_status: 'merged', ci_status: 'passed', version: 4 }])
      return json(200, { ...publication, version: 3 })
    })
    await user.click(await dialog().findByRole('button', { name: resend }))
    expect(await dialog().findByText('PR · Слит')).toBeVisible()
    expect(dialog().getByText('CI · Пройдено')).toBeVisible()
    expect(api.bodies(retry)).toEqual([body, body])
    expect(api.count(post)).toBe(0)
  })

  it.each(['cancelled', 'mismatch', 'unsafe', 'other'])('не предлагает повтор после %s', async (caseName) => {
    const { api, failed } = setup()
    if (caseName === 'cancelled') Object.assign(failed, { status: 'cancelled', reason: 'access_suspended' })
    if (caseName === 'mismatch') failed.preview.pr_title += 'x'
    if (caseName === 'unsafe') failed.reason = 'unsafe'
    if (caseName === 'other') failed.reason = 'unknown_error'
    api.on(history, [failed])
    await open()
    expect(dialog().queryByRole('button', { name: /Повторить|Подтвердить/ })).toBeNull()
  })

  it.each(['forbidden_not_owner', 'file_withheld'])('учитывает отказ сервера %s и оставляет результат', async (reason) => {
    const { api } = setup()
    api.on(post, () => apiError(403, reason, 'Подтвердить может только автор.'))
    const user = await open()
    await user.click(button(confirm))
    await dialog().findByRole('alert')
    await poll()
    expect(dialog().queryByRole('button', { name: /Повторить|Подтвердить/ })).toBeNull()
    expect(within(screen.getByRole('complementary')).getByText('Не пройдено')).toBeVisible()
    expect(api.count(post)).toBe(1)
  })

  it('не показывает изменение при ошибке безопасности и снимает форму при потере доступа', async () => {
    const { api } = setup()
    api.on(current, () => apiError(403, 'file_withheld', 'Выдача запрещена.'))
    render(<App />)
    expect(await screen.findByText(/Проверка безопасности запретила/)).toBeVisible()
    expect(screen.queryByText('Посмотреть изменение')).toBeNull()
    api.on(history, unauthorized)
    await poll()
    expect(await screen.findByText(/Сеанс не найден/)).toBeVisible()
  })

  it('теряет право записи при разрыве потока и не переносит решение на другой сеанс', async () => {
    const { api } = setup()
    const session = delayedResponse()
    await open()
    api.on('GET /api/me', () => session.promise)
    api.stream(events).end()
    expect(await dialog().findByText(/Доступен только просмотр/)).toBeVisible()
    expect(dialog().queryByRole('button', { name: confirm })).toBeNull()
    session.resolve(json(200, other))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(await screen.findByText(/только автор задачи — Участник 1/)).toBeVisible()
    expect(api.count(post)).toBe(0)
  })

  it('запоздалый 401 подтверждения не завершает новый сеанс другого участника', async () => {
    const { api } = setup()
    const late = delayedResponse()
    api.on(post, () => late.promise)
    const user = await open()
    await user.click(button(confirm))
    signedIn(api, other)
    api.stream(events).end()
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    await screen.findByText(/только автор задачи — Участник 1/)
    await act(async () => { late.resolve(unauthorized()) })
    expect(screen.getByRole('button', { name: 'Участник 2. Профиль' })).toBeVisible()
    expect(api.count(post)).toBe(1)
  })

  it('при потере и восстановлении связи сохраняет фокус на статусе вместо исчезнувшей кнопки', async () => {
    const { api } = setup()
    const session = delayedResponse()
    const user = await open()
    api.on('GET /api/me', () => session.promise)
    button(confirm).focus()
    api.stream(events).end()
    const status = (await dialog().findByText(/Доступен только просмотр/)).closest('[role=status]')
    expect(status).toHaveFocus()
    await user.keyboard('{Enter}')
    session.resolve(json(200, example('Participant')))
    await dialog().findByRole('button', { name: confirm })
    expect(status).toHaveFocus()
    expect(api.count(post)).toBe(0)
  })

  it.each(['tests/model-reload.spec.ts', 'tests/smoke.v1/_A-b/model-reload.spec.ts', 'tests/../bad.ts',
    'tests/%2e%2e/bad.ts', 'tests/x.ts#more', 'tests/x.ts?x', 'tests/.secret.ts', 'tests//x.ts',
    'tests/other.js', 'test/x.ts', 'tests\\x.ts'])('проверяет точный путь совпадающего файла %s', async (path) => {
    const { api, test } = setup()
    const existing = example<Preview>('Preview', 1)
    existing.existing_url = existing.existing_url!.replace(existing.path, path)
    api.on(current, existing)
    render(<App />)
    const region = within(await screen.findByRole('region', { name: 'Публикация теста' }))
    await region.findByText(/Новый PR не нужен/)
    if (path.endsWith('/model-reload.spec.ts')) {
      expect(region.getByRole('link')).toHaveAttribute('href', existing.existing_url)
      expect(region.getByText(path)).toBeVisible()
      await userEvent.setup().click(region.getByRole('button', { name: 'Сверить версию файла' }))
      expect(dialog().getByText(test.path)).toBeVisible()
      expect(dialog().queryByRole('button', { name: /Повторить|Подтвердить/ })).toBeNull()
    } else {
      expect(region.queryByRole('link')).toBeNull()
    }
  })

  it.each(['file', 'pr', 'other_repo', 'unsafe', 'wrong_path'])('различает существующий файл и PR, сверяет ссылку %s', async (kind) => {
    const { api } = setup()
    const existing = example<Preview>('Preview', 1)
    if (kind === 'pr') existing.existing_url = 'https://github.com/example/vibe-chat-e2e/pull/42'
    if (kind === 'other_repo') existing.existing_url = 'https://github.com/example/other/pull/42'
    if (kind === 'unsafe') existing.existing_url = 'javascript:alert(1)'
    if (kind === 'wrong_path') existing.existing_url += '/extra'
    api.on(current, existing)
    render(<App />)
    const region = within(await screen.findByRole('region', { name: 'Публикация теста' }))
    await region.findByText(/Новый PR не нужен/)
    if (kind === 'file' || kind === 'pr') {
      expect(region.getByRole('link')).toHaveAttribute('href', existing.existing_url)
    } else {
      expect(region.queryByRole('link')).toBeNull()
      expect(region.getByText(/не прошёл проверку/)).toBeVisible()
    }
    expect(api.count(post)).toBe(0)
  })
})
