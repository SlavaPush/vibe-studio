import { useState } from 'react'
import { asApiError, type ApiRequestError } from '@/api/client'
import type { Keyed } from '@/api/types'

export type ActionNotice =
  | { kind: 'lost'; message: string }
  | { kind: 'conflict'; message: string }
  | { kind: 'error'; message: string; error: ApiRequestError }

export const LOST_MESSAGE =
  'Ответ сервера не получен. Действие могло быть принято. Повторите тот же запрос: повтор не создаст второе действие.'

const CONFLICTS = new Set(['version_mismatch', 'decision_not_allowed', 'environment_unavailable'])

const pendingActions = new Map<string, Keyed<object>>()

export function clearPendingActions() {
  pendingActions.clear()
}

export function keepsKey(error: ApiRequestError): boolean {
  if (error.status === 0 || error.code === 'internal_error') return true
  return error.retryable && !CONFLICTS.has(error.code)
}

export function useAction<B extends object, R>(
  name: string,
  send: (body: Keyed<B>) => Promise<R>,
  onDone: (result: R) => void,
  onFailure?: () => void,
) {
  const [pending, setPending] = useState(() => (pendingActions.get(name) as Keyed<B> | undefined) ?? null)
  const [sending, setSending] = useState(false)
  const [notice, setNotice] = useState<ActionNotice | null>(() =>
    pendingActions.has(name) ? { kind: 'lost', message: LOST_MESSAGE } : null,
  )

  const keep = (body: Keyed<B> | null) => {
    if (body) pendingActions.set(name, body)
    else pendingActions.delete(name)
    setPending(body)
  }

  const deliver = async (body: Keyed<B>) => {
    keep(body)
    setSending(true)
    setNotice(null)
    try {
      const result = await send(body)
      if (pendingActions.get(name) !== body) return
      keep(null)
      onDone(result)
    } catch (error) {
      if (pendingActions.get(name) !== body) return
      onFailure?.()
      const failure = asApiError(error)
      if (failure.status === 401) {
        keep(null)
      } else if (keepsKey(failure)) {
        const unknown = failure.status === 0 || failure.code === 'internal_error'
        const message = failure.status === 0 ? LOST_MESSAGE : unknown ? `${failure.message} ${LOST_MESSAGE}` : failure.message
        setNotice({ kind: 'lost', message })
      } else {
        keep(null)
        setNotice(
          CONFLICTS.has(failure.code)
            ? { kind: 'conflict', message: failure.message }
            : { kind: 'error', message: failure.message, error: failure },
        )
      }
    } finally {
      setSending(false)
    }
  }

  return {
    sending,
    pending,
    awaiting: pending !== null,
    notice,
    submit: (body: B) => {
      if (sending || pending) return
      void deliver({ ...body, idempotency_key: crypto.randomUUID() })
    },
    retry: () => {
      if (pending && !sending) void deliver(pending)
    },
    dismiss: () => {
      keep(null)
      setNotice(null)
    },
  }
}
