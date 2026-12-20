import { useCallback, useEffect, useRef, useState } from 'react'
import { asApiError, type ApiRequestError } from '@/api/client'
import type { QaEvent } from '@/api/types'
import { openStream, type StreamSession } from '@/lib/stream'

export const COALESCE_MS = 300
export const POLL_MS = 10_000

interface LiveOptions<T> extends StreamSession {
  path: string
  keep?: boolean
  cursor?: (data: T) => number
  onEvent?: (event: QaEvent) => void
  onResync?: () => void
}

export function useLive<T>(load: () => Promise<T>, { path, memory, onState, checkSession, keep = false, cursor, onEvent, onResync }: LiveOptions<T>) {
  const [data, setData] = useState<T | null>(null)
  const [error, setError] = useState<ApiRequestError | null>(null)
  const [events, setEvents] = useState<QaEvent[]>(() => [...memory.events])
  const latest = useRef(load)
  const listeners = useRef({ onEvent, onResync })
  const counter = useRef(0)

  useEffect(() => {
    latest.current = load
    listeners.current = { onEvent, onResync }
  })

  const reload = useCallback(async () => {
    const current = ++counter.current
    try {
      const value = await latest.current()
      if (current === counter.current) {
        setData(value)
        setError(null)
      }
      return value
    } catch (failure) {
      const problem = asApiError(failure)
      if (current === counter.current && problem.status !== 401) setError(problem)
      throw problem
    }
  }, [])

  const refresh = useCallback(() => {
    reload().catch(() => undefined)
  }, [reload])

  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | undefined
    const start = cursor && memory.lastId === 0 ? async () => cursor(await reload()) : undefined
    if (!start) refresh()
    const poll = setInterval(refresh, POLL_MS)
    const stop = openStream({
      path,
      memory,
      keep,
      start,
      resync: () => {
        listeners.current.onResync?.()
        return reload()
      },
      onState,
      checkSession,
      onReset: () => setEvents([]),
      onEvent: (event) => {
        listeners.current.onEvent?.(event)
        if (keep) setEvents([...memory.events])
        clearTimeout(timer)
        timer = setTimeout(refresh, COALESCE_MS)
      },
    })
    return () => {
      stop()
      clearTimeout(timer)
      clearInterval(poll)
    }
  }, [path, memory, onState, checkSession, keep, cursor, reload, refresh])

  return { data, error, events, refresh, setData }
}
