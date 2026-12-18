import { readFileSync } from 'node:fs'
import type { IncomingMessage, ServerResponse } from 'node:http'
import type { Plugin } from 'vite'

type Json = Record<string, any>

const LOGINS: Record<string, Json> = {
  'participant-1': { id: 'prt_1', display_name: 'Участник 1' },
  'participant-2': { id: 'prt_2', display_name: 'Участник 2' },
}
const PASSWORD = 'mock-password-1'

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
  const events: Json[] = []
  const seqs = new Map<string, number>()
  if (!empty) {
    const history = examples['Event[]'][1].slice(0, 12)
    for (const event of history) {
      events.push(clone(event))
      seqs.set(event.task_id, event.seq)
    }
  }
  return { overview, tasks, runs, events, seqs, nextId: 100 }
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

  const progress = (run: Json) => {
    const steps: [number, () => void][] = [
      [4000, () => run.target.environment === 'stage' && !run.cancel && changeRun(run, 'waiting_environment')],
      [9000, () => !run.cancel && changeRun(run, 'running', { started_at: now() })],
      [16000, () => !run.cancel && changeRun(run, 'finished', { finished_at: now(), conclusion: 'pass', reasons: [] })],
    ]
    for (const [delay, step] of steps) setTimeout(step, delay)
  }

  const participantOf = (req: IncomingMessage) => {
    const match = /(?:^|;\s*)qa_session=([^;]+)/.exec(req.headers.cookie ?? '')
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
      return send(res, 200, { ...who, expires_at: '2026-12-25T09:59:00Z' }, { 'Set-Cookie': `qa_session=${token}; HttpOnly; SameSite=Lax; Path=/` })
    }
    if (route === 'DELETE /api/session') {
      return send(res, 204, null, { 'Set-Cookie': 'qa_session=; Max-Age=0; Path=/' })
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

    const task = /^\/api\/tasks\/([^/]+)(\/events)?$/.exec(url.pathname)
    const events = url.pathname === '/api/events' || task?.[2]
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
      return found ? send(res, 200, found) : apiError(res, 404, 'not_found', 'Объект не найден.')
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
        const created = { ...structuredClone(examples.Task[0]), id, author: who, created_at: now(), updated_at: now(), target: env.target, scenario_id: body.scenario_id, first_run_id: runId }
        const run = { ...structuredClone(examples.Run[0]), id: runId, task_id: id, initiator: who, created_at: now(), target: env.target }
        state.tasks.push(created)
        state.runs.push(run)
        emit(id, 'task_created', id, 'ready', who, 'Выбран сохранённый сценарий.')
        emit(id, 'run_created', runId, 'queued', who, 'Первый запуск.')
        progress(run)
        return [201, created]
      })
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
          setTimeout(() => changeRun(run, 'cancelled', { finished_at: now(), reasons: ['user_cancelled'] }), 3000)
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
        const path = req.url ?? ''
        if (!path.startsWith('/api/') && !path.startsWith('/__mock/')) return next()
        handle(req, res).catch(() => apiError(res, 500, 'internal_error', 'Внутренняя ошибка.'))
      })
    },
  }
}
