import { readFileSync } from 'node:fs'
import type { IncomingMessage, ServerResponse } from 'node:http'
import type { Plugin } from 'vite'
import { agentRun, sampleAgents } from './mock-agents.ts'
import { emptyReport, sampleRecordings, sampleReport } from './mock-reports.ts'

type Json = Record<string, any>

const LOGINS: Record<string, Json> = {
  'participant-1': { id: 'prt_1', display_name: 'Участник 1' },
  'participant-2': { id: 'prt_2', display_name: 'Участник 2' },
}
const PASSWORD = 'mock-password-1'
const SCENARIOS: Record<string, string> = {
  'auth-session': 'Сеанс после выхода и повторного входа',
  'conversation-isolation': 'Изоляция диалогов пользователей',
  login: 'Вход тестовых пользователей',
  'model-catalog': 'Список моделей совпадает с каталогом API',
  'model-session-boundary': 'Выбор модели при смене пользователя',
}

function apiError(res: ServerResponse, status: number, code: string, message: string, headers: Record<string, string> = {}) {
  send(res, status, { code, message, retryable: status === 429 || code === 'access_unavailable', operation_id: `op_${'0'.repeat(32)}` }, headers)
}

function send(res: ServerResponse, status: number, body: unknown, headers: Record<string, string> = {}) {
  res.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store', ...headers })
  res.end(status === 204 ? undefined : JSON.stringify(body))
}

async function readBody(req: IncomingMessage): Promise<Json> {
  let text = ''
  for await (const chunk of req) text += chunk
  return text ? JSON.parse(text) : {}
}

function createState(examples: Json) {
  const clone = <T>(value: T): T => structuredClone(value)
  const empty = process.env.QA_MOCK_EMPTY === '1'
  const overview = clone(examples.Overview[0])
  const tasks: Json[] = empty ? [] : [clone(examples.Task[4])]
  const runs: Json[] = empty ? [] : [clone(examples.Run[1]), clone(examples.Run[3])]
  const [smoke] = overview.saved
  for (const [scenario_id, title] of Object.entries(SCENARIOS)) {
    const check = { scenario_id, selection: 'required', reason: 'Выбранный сценарий', has_test: true }
    overview.saved.push({ ...clone(smoke), scenario_id, title, checks: [...clone(smoke.checks), check] })
  }
  if (!empty) {
    const [{ id, task_id, target, finished_at }] = runs
    smoke.latest = [{ environment: target.environment, task_id, run_id: id, finished_at, result: 'passed' }]
  }
  const events: Json[] = []
  const seqs = new Map<string, number>()
  if (!empty) {
    const history = examples['Event[]'][1].slice(0, 12)
    for (const event of history) {
      events.push(clone(event))
      seqs.set(event.task_id, event.seq)
    }
  }
  const report = sampleReport(examples)
  report.files.push(...sampleRecordings(examples))
  const reports = new Map<string, Json>(empty ? [] : [['run_1', report],['run_2', emptyReport('run_2')]])
  overview.limits.tasks = { participant_remaining: null, total_remaining: null }
  const plans: Json[] = [...examples.Plan]
  const tests: Json[] = [...examples.Test]
  const agents: Json[] = []
  if (!empty) {
    const sample = sampleAgents(examples)
    tasks.push(...sample.tasks)
    runs.push(...sample.runs)
    plans.push(...sample.plans)
    tests.push(...sample.tests)
    agents.push(...sample.agents)
    for (const [id, value] of sample.reports) reports.set(id, value)
  }
  return { overview, tasks, runs, plans, tests, agents, reports, events, seqs, nextId: 100 }
}

export function mockApi(): Plugin {
  const examples = JSON.parse(readFileSync(new URL('../src/mocks/contract-examples.json', import.meta.url), 'utf8'))
  const state = createState(examples)
  const sessions = new Map<string, Json>()
  const keys = new Map<string, { signature: string; status: number; body: unknown }>()
  const streams = new Set<{ res: ServerResponse; taskId: string | null }>()
  let loseNext = false
  const now = () => new Date().toISOString().replace(/\.\d+Z$/, 'Z')

  const emit = (taskId: string, type: string, objectId: string, status: string | null, actor: Json | null, detail: string) => {
    const seq = (state.seqs.get(taskId) ?? 0) + 1
    state.seqs.set(taskId, seq)
    state.nextId += 1
    const event = { event_id: state.nextId, seq, task_id: taskId, at: now(), type, object_id: objectId, status, actor, detail }
    state.events.push(event)
    for (const stream of streams) {
      if (stream.taskId === null || stream.taskId === taskId) {
        stream.res.write(`id: ${event.event_id}\nevent: qa_event\ndata: ${JSON.stringify(event)}\n\n`)
      }
    }
  }

  const changeRun = (run: Json, status: string, extra: Json = {}) => {
    if (run.status === 'cancelled' || run.status === 'finished') return
    Object.assign(run, { status, version: run.version + 1 }, extra)
    emit(run.task_id, 'run_changed', run.id, status, null, status)
  }

  const reportOf = (runId: string) => {
    let report = state.reports.get(runId)
    if (!report) {
      report = emptyReport(runId)
      state.reports.set(runId, report)
    }
    return report
  }

  const observe = (run: Json, phase: string) => {
    run.observations.push({ at: now(), phase, commit: run.target.commit_sha, instance: 'process-2', error: null })
  }

  const start = (run: Json) => {
    const sample = examples.Run[1]
    observe(run, 'before')
    changeRun(run, 'running', { started_at: now(), image: sample.image, playwright: sample.playwright, chromium: sample.chromium })
    const report = reportOf(run.id)
    state.nextId += 1
    const attempt = { ...structuredClone(examples['Attempt[]'][1][3]), id: `att_${state.nextId}`, run_id: run.id, started_at: now() }
    report.attempts.push(attempt)
    report.timing.queue_ms = Date.parse(run.started_at) - Date.parse(run.created_at)
    emit(run.task_id, 'attempt_changed', attempt.id, 'running', null, `Начат ${attempt.scenario_id}.`)
  }

  const finish = (run: Json) => {
    const report = reportOf(run.id)
    const attempt = report.attempts.find((item: Json) => item.status === 'running')
    if (attempt) {
      Object.assign(attempt, { status: 'finished', result: 'passed', finished_at: now(), duration_ms: Date.now() - Date.parse(attempt.started_at) })
      emit(run.task_id, 'attempt_changed', attempt.id, 'finished', null, `Завершён ${attempt.scenario_id}.`)
      const others = (state.tasks.find((item) => item.id === run.task_id)?.scenario_ids ?? []).filter((item: string) => item !== 'smoke')
      report.attempts.push(...others.map((scenario_id: string) => ({ ...structuredClone(attempt), id: `att_${++state.nextId}`, scenario_id })))
      report.results = ['smoke', ...others].map((scenario_id) => ({ scenario_id, result: 'passed', category: null, flaky: false, reasons: [] }))
      const { environment } = run.target
      for (const saved of state.overview.saved.filter((item: Json) => report.results.some((result: Json) => result.scenario_id === item.scenario_id))) {
        const latest = { environment, task_id: run.task_id, run_id: run.id, finished_at: now(), result: 'passed' }
        saved.latest = [...saved.latest.filter((item: Json) => item.environment !== environment), latest]
      }
    }
    observe(run, 'after')
    changeRun(run, 'finished', { finished_at: now(), conclusion: 'pass', reasons: [] })
    Object.assign(report.timing, { execution_ms: Date.parse(run.finished_at) - Date.parse(run.started_at), generation_ms: 0, human_wait_ms: 0 })
    if (!attempt) return
    const created = now()
    for (const owner of report.attempts) {
      for (const kind of owner === attempt ? ['attempt', 'video', 'trace'] : ['video', 'trace']) {
        const file = {
          ...structuredClone(examples.Evidence[0]),
          id: `fil_${++state.nextId}`,
          run_id: run.id,
          attempt_id: owner.id,
          kind,
          title: kind === 'attempt' ? null : SCENARIOS[owner.scenario_id] ?? owner.scenario_id,
          created_at: created,
          available_at: new Date(Date.now() + 10_000).toISOString().replace(/\.\d+Z$/, 'Z'),
          expires_at: new Date(Date.now() + 14 * 86_400_000).toISOString().replace(/\.\d+Z$/, 'Z'),
          status: 'pending',
        }
        report.files.push(file)
        emit(run.task_id, 'file_changed', file.id, 'pending', null, 'Файл зарегистрирован.')
        setTimeout(() => {
          file.status = 'available'
          emit(run.task_id, 'file_changed', file.id, 'available', null, 'Файл доступен.')
        }, 10_000)
      }
    }
  }

  const progress = (run: Json) => {
    const steps: [number, () => void][] = [
      [4000, () => run.target.environment === 'stage' && !run.cancel && changeRun(run, 'waiting_environment')],
      [9000, () => !run.cancel && start(run)],
      [16000, () => !run.cancel && finish(run)],
    ]
    for (const [delay, step] of steps) setTimeout(step, delay)
  }

  const cancelAttempt = (run: Json) => {
    const attempt = reportOf(run.id).attempts.find((item: Json) => item.status === 'running')
    if (!attempt) return
    Object.assign(attempt, { status: 'cancelled', finished_at: now(), duration_ms: Date.now() - Date.parse(attempt.started_at), reasons: ['user_cancelled'] })
    emit(run.task_id, 'attempt_changed', attempt.id, 'cancelled', null, 'user_cancelled')
  }

  const download = (res: ServerResponse, runId: string, fileId: string) => {
    const report = state.reports.get(runId)
    const file = report?.files.find((item: Json) => item.id === fileId)
    if (!file) return apiError(res, 404, 'not_found', 'Объект не найден.')
    if (file.status === 'expired' || (file.expires_at && Date.parse(file.expires_at) <= Date.now())) {
      return apiError(res, 410, 'file_expired', 'Срок хранения файла истёк.')
    }
    if (file.status === 'withheld') return apiError(res, 403, 'file_withheld', 'Выдача файла запрещена проверкой.')
    if (file.status !== 'available' || (file.available_at && Date.parse(file.available_at) > Date.now())) {
      return apiError(res, 409, 'file_pending', 'Файл ещё проверяется.', {})
    }
    const attempt = report!.attempts.find((item: Json) => item.id === file.attempt_id)
    const ext = { attempt: 'json', report: 'json', screenshot: 'png', trace: 'zip', video: 'webm' }[file.kind as string] ?? 'bin'
    const type = { json: 'application/json', png: 'image/png', zip: 'application/zip', webm: 'video/webm' }[ext] ?? 'application/octet-stream'
    const body = ext === 'json'
      ? JSON.stringify(file.kind === 'attempt' ? attempt : { mock: true }, null, 2)
      : ext === 'zip' || ext === 'webm'
        ? readFileSync(new URL(`./mock-files/${file.kind}.${ext}`, import.meta.url))
        : `mock ${file.kind} ${file.id}`
    res.writeHead(200, {
      'Content-Type': type,
      'Content-Disposition': `attachment; filename="${file.kind}.${ext}"`,
      'X-Content-Type-Options': 'nosniff',
      'Cache-Control': 'no-store',
    })
    res.end(body)
  }

  const participantOf = (req: IncomingMessage) => {
    const match = /(?:^|;\s*)vibe_session=([^;]+)/.exec(req.headers.cookie ?? '')
    return match ? (sessions.get(match[1]) ?? null) : null
  }

  const idempotent = async (req: IncomingMessage, res: ServerResponse, who: Json, path: string, act: (body: Json) => [number, unknown] | null) => {
    const body = await readBody(req)
    const scope = `${who.id}:${body.idempotency_key}`
    const signature = `${path}:${JSON.stringify(body)}`
    const saved = keys.get(scope)
    let status: number
    let payload: unknown
    if (saved) {
      if (saved.signature !== signature) return apiError(res, 409, 'idempotency_conflict', 'Идентификатор действия уже использован для другого запроса.')
      ;({ status, body: payload } = saved)
    } else {
      const result = act(body)
      if (!result) return
      ;[status, payload] = result
      keys.set(scope, { signature, status, body: payload })
    }
    if (loseNext) {
      loseNext = false
      res.writeHead(status, { 'Content-Type': 'application/json' })
      res.write('{', () => setTimeout(() => res.destroy(), 100))
      return
    }
    send(res, status, payload)
  }

  const handle = async (req: IncomingMessage, res: ServerResponse) => {
    const url = new URL(req.url ?? '/', 'http://localhost')
    const route = `${req.method} ${url.pathname}`

    if (route === 'POST /__mock/break') {
      for (const stream of streams) stream.res.destroy()
      streams.clear()
      return send(res, 204, null)
    }
    if (route === 'POST /__mock/lose') {
      loseNext = true
      return send(res, 204, null)
    }
    if (route === 'POST /api/session') {
      const body = await readBody(req)
      const who = LOGINS[body.login]
      if (!who || body.password !== PASSWORD) return apiError(res, 401, 'invalid_credentials', 'Неверный логин или пароль.')
      const token = crypto.randomUUID()
      sessions.set(token, who)
      return send(res, 200, { ...who, expires_at: '2026-12-25T09:59:00Z' }, { 'Set-Cookie': `vibe_session=${token}; HttpOnly; SameSite=Lax; Path=/` })
    }
    if (route === 'DELETE /api/session') {
      return send(res, 204, null, { 'Set-Cookie': 'vibe_session=; Max-Age=0; Path=/' })
    }

    const who = participantOf(req)
    if (!who) return apiError(res, 401, 'unauthorized', 'Сеанс не найден или истёк. Войдите по логину и паролю.')

    if (route === 'GET /api/me') return send(res, 200, { ...who, expires_at: '2026-12-25T09:59:00Z' })
    if (route === 'GET /api/overview') return send(res, 200, { ...state.overview, last_event_id: state.events.at(-1)?.event_id ?? 0 })
    if (route === 'GET /api/tasks') return send(res, 200, [...state.tasks].reverse())
    if (route === 'GET /api/runs') {
      const taskId = url.searchParams.get('task_id')
      return send(res, 200, [...state.runs].reverse().filter((run) => !taskId || run.task_id === taskId))
    }

    const task = /^\/api\/tasks\/([^/]+)(\/events|\/plans|\/tests|\/agent-runs)?$/.exec(url.pathname)
    const events = url.pathname === '/api/events' || task?.[2] === '/events'
    if (req.method === 'GET' && events) {
      const taskId = task ? decodeURIComponent(task[1]) : null
      const cursor = Number(req.headers['last-event-id'] ?? url.searchParams.get('after') ?? 0)
      const last = state.events.at(-1)?.event_id ?? 0
      if (cursor > last) return apiError(res, 409, 'cursor_invalid', 'Номер события больше последнего зафиксированного.')
      res.writeHead(200, { 'Content-Type': 'text/event-stream; charset=utf-8', 'Cache-Control': 'no-store' })
      res.flushHeaders()
      for (const event of state.events) {
        if (event.event_id > cursor && (!taskId || event.task_id === taskId)) {
          res.write(`id: ${event.event_id}\nevent: qa_event\ndata: ${JSON.stringify(event)}\n\n`)
        }
      }
      const stream = { res, taskId }
      streams.add(stream)
      const ping = setInterval(() => res.write(': ping\n\n'), 15000)
      req.on('close', () => {
        clearInterval(ping)
        streams.delete(stream)
      })
      return
    }
    if (route.startsWith('GET /api/tasks/') && task) {
      const found = state.tasks.find((item) => item.id === decodeURIComponent(task[1]))
      if (!found) return apiError(res, 404, 'not_found', 'Объект не найден.')
      if (task[2] === '/tests') return send(res, 200, state.tests.filter((test: Json) => test.task_id === found.id))
      if (task[2] === '/agent-runs') return send(res, 200, state.agents.filter((run: Json) => run.task_id === found.id))
      if (task[2] === '/plans') {
        const plans = state.plans.filter((plan: Json) => plan.task_id === found.id)
        return send(res, 200, plans.map((plan: Json) => {
          const approval = state.events.find((event) => event.type === 'plan_changed' && event.status === 'approved'
            && event.object_id === `${found.id}/${plan.version}`)
          return approval ? { ...plan, status: 'approved', approved_by: approval.actor, approved_at: approval.at } : plan
        }))
      }
      return send(res, 200, found)
    }
    if (route === 'POST /api/tasks') {
      return idempotent(req, res, who, url.pathname, (body) => {
        const env = state.overview.environments.find((item: Json) => item.environment === body.environment)
        if (!env || env.status !== 'ready' || env.target.version_no !== body.version_no) {
          apiError(res, 409, 'environment_unavailable', 'Версия среды не подтверждена. Обновите обзор.')
          return null
        }
        state.nextId += 1
        const id = `tsk_${state.nextId}`
        const runId = `run_${state.nextId}`
        const others = (body.scenario_ids ?? []).filter((item: string) => item !== 'smoke').sort()
        const scenarios = body.kind === 'saved' ? { scenario_ids: others.length ? others : ['smoke'] } : { kind: 'text', text: body.text, scenario_ids: null }
        const created = { ...structuredClone(examples.Task[0]), id, author: who, created_at: now(), updated_at: now(), target: env.target, ...scenarios, first_run_id: runId }
        const run = { ...structuredClone(examples.Run[0]), id: runId, task_id: id, initiator: who, created_at: now(), target: env.target }
        state.tasks.push(created)
        state.runs.push(run)
        emit(id, 'task_created', id, 'ready', who, 'Выбран сохранённый сценарий.')
        emit(id, 'run_created', runId, 'queued', who, 'Первый запуск.')
        progress(run)
        return [201, created]
      })
    }
    const decision = /^\/api\/tasks\/([^/]+)\/decisions$/.exec(url.pathname)
    if (req.method === 'POST' && decision) {
      const found = state.tasks.find((item) => item.id === decodeURIComponent(decision[1]))
      if (!found) return apiError(res, 404, 'not_found', 'Объект не найден.')
      return idempotent(req, res, who, url.pathname, (body) => {
        if (body.action !== 'retry' || found.status !== 'failed' || found.author.id !== who.id) {
          apiError(res, 409, 'decision_not_allowed', 'Подменённый API принимает только повтор шага автором.')
          return null
        }
        if (body.expected_version !== found.version) {
          apiError(res, 409, 'version_mismatch', 'Задача изменилась. Обновите карточку и примите решение заново.')
          return null
        }
        Object.assign(found, { status: 'generating', reason: null, version: found.version + 1, updated_at: now() })
        emit(found.id, 'task_changed', found.id, 'generating', who, 'Повтор шага.')
        const agent = agentRun(found.id, 'generator', {
          id: `agr_${++state.nextId}`, status: 'waiting', outcome: null, created_at: now(), started_at: null, finished_at: null, turns: null, cost_usd: null,
        })
        state.agents.push(agent)
        emit(found.id, 'agent_changed', agent.id, 'waiting', null, 'Generator ждёт запуска.')
        setTimeout(() => {
          Object.assign(agent, { status: 'running', started_at: now() })
          emit(found.id, 'agent_changed', agent.id, 'running', null, 'Generator запущен.')
        }, 4000)
        return [200, structuredClone(found)]
      })
    }
    const runRead =/^\/api\/runs\/([^/]+)\/(report|files\/([^/]+))$/.exec(url.pathname)
    if (req.method === 'GET' && runRead) {
      const runId = decodeURIComponent(runRead[1])
      if (!state.runs.some((item) => item.id === runId)) return apiError(res, 404, 'not_found', 'Объект не найден.')
      if (runRead[2] === 'report') return send(res, 200, reportOf(runId))
      return download(res, runId, decodeURIComponent(runRead[3]))
    }
    const runAction = /^\/api\/runs\/([^/]+)\/(cancel|repeat)$/.exec(url.pathname)
    if (req.method === 'POST' && runAction) {
      const run = state.runs.find((item) => item.id === decodeURIComponent(runAction[1]))
      if (!run) return apiError(res, 404, 'not_found', 'Объект не найден.')
      return idempotent(req, res, who, url.pathname, (body) => {
        if (body.expected_version !== run.version) {
          apiError(res, 409, 'version_mismatch', 'Запуск изменился. Обновите карточку и примите решение заново.')
          return null
        }
        if (runAction[2] === 'cancel') {
          if (run.initiator.id !== who.id) {
            apiError(res, 403, 'forbidden_not_initiator', 'Отменить запуск может только его инициатор.')
            return null
          }
          run.cancel = { actor: who, at: now(), reason: 'user_cancelled' }
          run.version += 1
          emit(run.task_id, 'cancel_requested', run.id, run.status, who, 'user_cancelled')
          setTimeout(() => {
            if (run.status === 'cancelled' || run.status === 'finished') return
            cancelAttempt(run)
            changeRun(run, 'cancelled', { finished_at: now(), reasons: ['user_cancelled'] })
          }, 3000)
          return [200, structuredClone(run)]
        }
        const env = state.overview.environments.find((item: Json) => item.environment === body.environment)
        state.nextId += 1
        const repeated = { ...structuredClone(examples.Run[0]), id: `run_${state.nextId}`, task_id: run.task_id, source_run_id: run.id, initiator: who, created_at: now(), target: env.target }
        state.runs.push(repeated)
        emit(run.task_id, 'run_created', repeated.id, 'queued', who, 'Повтор проверки.')
        progress(repeated)
        return [201, repeated]
      })
    }
    return apiError(res, 404, 'not_found', 'Объект не найден.')
  }

  return {
    name: 'qa-mock-api',
    apply: 'serve',
    configureServer(server) {
      server.middlewares.use((req, res, next) => {
        const path = (req.url ?? '').replace(/^\/qa(?=\/api\/)/, '')
        if (!path.startsWith('/api/') && !path.startsWith('/__mock/')) return next()
        req.url = path
        handle(req, res).catch(() => apiError(res, 500, 'internal_error', 'Внутренняя ошибка.'))
      })
    },
  }
}
