import { vi } from 'vitest'
import type { QaEvent } from '@/api/types'
import raw from '@/mocks/contract-examples.json'
import { emptyReport } from '../../scripts/mock-reports.ts'

export const examples = raw as unknown as Record<string, any[]>

export const example = <T>(name: string, index = 0): T => structuredClone(examples[name][index]) as T

export interface Call {
  method: string
  path: string
  headers: Record<string, string>
  body: unknown
}

type Handler = (call: Call) => Response | Promise<Response>

export function json(status: number, body: unknown, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json', ...headers } })
}

export function apiError(status: number, code: string, message: string, headers: Record<string, string> = {}): Response {
  const retryable = status === 429 || code === 'access_unavailable' || code === 'call_in_progress'
  return json(status, { code, message, retryable, operation_id: `op_${'0'.repeat(32)}` }, headers)
}

export const unauthorized = () => json(401, examples.ApiError.find((item) => item.code === 'unauthorized'))

export class FakeStream {
  readonly response: Response
  private controller!: ReadableStreamDefaultController<Uint8Array>
  private encoder = new TextEncoder()

  constructor() {
    const body = new ReadableStream<Uint8Array>({
      start: (controller) => {
        this.controller = controller
      },
    })
    this.response = new Response(body, { status: 200, headers: { 'Content-Type': 'text/event-stream' } })
  }

  write(text: string) {
    this.controller.enqueue(this.encoder.encode(text))
  }

  send(event: QaEvent) {
    this.write(`id: ${event.event_id}\nevent: qa_event\ndata: ${JSON.stringify(event)}\n\n`)
  }

  end() {
    try {
      this.controller.close()
    } catch {
      return
    }
  }
}

export function fakeApi() {
  const routes = new Map<string, Handler>()
  const calls: Call[] = []
  const streams = new Map<string, FakeStream[]>()
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const call: Call = {
      method: init?.method ?? 'GET',
      path: String(input).replace('/qa/api/', '/api/'),
      headers: { ...((init?.headers as Record<string, string>) ?? {}) },
      body: typeof init?.body === 'string' ? JSON.parse(init.body) : undefined,
    }
    calls.push(call)
    const handler = routes.get(`${call.method} ${call.path}`)
    if (handler) return handler(call)
    const report = /^\/api\/runs\/([^/]+)\/report$/.exec(call.path)
    if (call.method === 'GET' && report) return json(200, emptyReport(decodeURIComponent(report[1])))
    if (call.method === 'GET' && /^\/api\/tasks\/[^/]+\/(plans|tests|agent-runs)$/.test(call.path)) return json(200, [])
    if (call.path.endsWith('/events')) {
      const stream = new FakeStream()
      streams.set(call.path, [...(streams.get(call.path) ?? []), stream])
      init?.signal?.addEventListener('abort', () => stream.end())
      return stream.response
    }
    return apiError(404, 'not_found', 'Объект не найден.')
  })
  vi.stubGlobal('fetch', fetchMock)
  const matching = (route: string) => calls.filter((call) => `${call.method} ${call.path}` === route)
  return {
    calls,
    on(route: string, response: unknown) {
      routes.set(route, typeof response === 'function' ? (response as Handler) : () => json(200, response))
    },
    off(route: string) {
      routes.delete(route)
    },
    count: (route: string) => matching(route).length,
    bodies: (route: string) => matching(route).map((call) => call.body),
    requests: matching,
    streams: (path: string) => streams.get(path) ?? [],
    stream(path: string) {
      const list = streams.get(path) ?? []
      return list[list.length - 1]
    },
  }
}

export type FakeApi = ReturnType<typeof fakeApi>

export function signedIn(api: FakeApi, participant = example<{ id: string }>('Participant')) {
  api.on('GET /api/me', participant)
  return participant
}
