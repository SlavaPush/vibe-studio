import { asApiError, me, request } from '@/api/client'
import type { Participant, QaEvent } from '@/api/types'

export type StreamState = 'connecting' | 'open' | 'lost' | 'unavailable'

export const RECONNECT_DELAYS_MS = [1000, 2000, 5000, 10000]

export interface StreamMemory {
  lastId: number
  seqs: Map<string, number>
  events: QaEvent[]
}

export const newMemory = (): StreamMemory => ({ lastId: 0, seqs: new Map(), events: [] })

export interface StreamSession {
  memory: StreamMemory
  onState: (state: StreamState) => void
  checkSession: (current: Participant) => boolean
}

interface StreamOptions extends StreamSession {
  path: string
  keep?: boolean
  onEvent: (event: QaEvent) => void
  onReset?: () => void
  resync: () => Promise<unknown>
  start?: () => Promise<number>
}

class Gap extends Error {}

function parseBlock(block: string): QaEvent | null {
  let type = 'message'
  const data: string[] = []
  for (const line of block.split('\n')) {
    if (!line || line.startsWith(':')) continue
    const colon = line.indexOf(':')
    const field = colon < 0 ? line : line.slice(0, colon)
    const value = colon < 0 ? '' : line.slice(colon + 1).replace(/^ /, '')
    if (field === 'event') type = value
    if (field === 'data') data.push(value)
  }
  if (type !== 'qa_event' || data.length === 0) return null
  try {
    return JSON.parse(data.join('\n')) as QaEvent
  } catch {
    return null
  }
}

export function accept(memory: StreamMemory, event: QaEvent, keep = false): boolean {
  if (event.event_id <= memory.lastId) return false
  const previous = memory.seqs.get(event.task_id)
  if (previous !== undefined) {
    if (event.seq <= previous) return false
    if (event.seq !== previous + 1) throw new Gap()
  }
  memory.seqs.set(event.task_id, event.seq)
  memory.lastId = event.event_id
  if (keep) memory.events.push(event)
  return true
}

async function consume(body: ReadableStream<Uint8Array>, handle: (event: QaEvent) => void) {
  const reader = body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) return
      buffer = (buffer + decoder.decode(value, { stream: true })).replace(/\r\n?/g, '\n')
      let end = buffer.indexOf('\n\n')
      while (end >= 0) {
        const event = parseBlock(buffer.slice(0, end))
        buffer = buffer.slice(end + 2)
        if (event) handle(event)
        end = buffer.indexOf('\n\n')
      }
    }
  } finally {
    reader.releaseLock()
  }
}

export function openStream({ path, memory, keep, onEvent, onState, checkSession, onReset, resync, start }: StreamOptions): () => void {
  let closed = false
  let controller: AbortController | null = null
  let timer: ReturnType<typeof setTimeout> | undefined
  let failures = 0

  const pause = () =>
    new Promise<void>((done) => {
      const delay = RECONNECT_DELAYS_MS[Math.min(failures, RECONNECT_DELAYS_MS.length - 1)]
      failures += 1
      timer = setTimeout(done, delay)
    })

  const recover = async (): Promise<boolean> => {
    for (;;) {
      if (closed) return false
      try {
        const current = await me()
        if (closed || !checkSession(current)) return false
        if (!start) await resync()
        return !closed
      } catch (error) {
        if (closed) return false
        const failure = asApiError(error)
        if (failure.status === 401) return false
        onState(failure.code === 'access_unavailable' ? 'unavailable' : 'lost')
        await pause()
      }
    }
  }

  const run = async () => {
    let broken = false
    let unavailable = false
    onState('connecting')
    while (!closed) {
      if (broken) {
        onState(unavailable ? 'unavailable' : 'lost')
        await pause()
        if (!(await recover()) || closed) return
      }
      broken = true
      controller = new AbortController()
      const headers: Record<string, string> = { Accept: 'text/event-stream' }
      try {
        if (start && memory.lastId === 0) {
          const cursor = await start()
          if (closed) return
          memory.lastId = cursor
        }
        if (memory.lastId > 0 || start) headers['Last-Event-ID'] = String(memory.lastId)
        start = undefined
        const response = await request(path, { headers, signal: controller.signal })
        if (closed) return
        if (!response.body) continue
        onState('open')
        failures = 0
        unavailable = false
        await consume(response.body, (event) => {
          if (!closed && accept(memory, event, keep)) onEvent(event)
        })
      } catch (error) {
        if (closed) return
        if (error instanceof Gap) {
          controller.abort()
          continue
        }
        const failure = asApiError(error)
        if (failure.status === 401) return
        if (failure.code === 'cursor_invalid' || failure.code === 'validation_error') {
          Object.assign(memory, newMemory())
          onReset?.()
        }
        unavailable = failure.code === 'access_unavailable'
      }
    }
  }

  void run()

  return () => {
    closed = true
    clearTimeout(timer)
    controller?.abort()
  }
}
