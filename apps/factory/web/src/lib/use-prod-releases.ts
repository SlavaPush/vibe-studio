import { useCallback, useRef, useState } from 'react'
import { asApiError, getProdReleases, isStale, isUnauthorized } from '@/api/client'
import type { ProdReleaseState } from '@/api/types'

type Load = <T>(operation: () => Promise<T>, apply: (value: T) => void) => Promise<void>

export interface ProdReading {
  state: ProdReleaseState | null
  loading: boolean
  error: string | null
}

const EMPTY: ProdReading = { state: null, loading: false, error: null }

export function useProdReleases() {
  const [reading, setReading] = useState(EMPTY)
  const busy = useRef(false)
  const requested = useRef(false)

  const read = useCallback(async (load: Load) => {
    requested.current = true
    if (busy.current) return
    busy.current = true
    setReading((current) => ({ ...current, loading: true }))
    while (requested.current) {
      requested.current = false
      try {
        await load(getProdReleases, (state) => setReading({ state, loading: true, error: null }))
      } catch (error) {
        if (!isStale(error) && !isUnauthorized(error)) {
          setReading((current) => ({ ...current, error: asApiError(error).message }))
        }
      }
    }
    busy.current = false
    setReading((current) => ({ ...current, loading: false }))
  }, [])

  const reset = useCallback(() => {
    requested.current = false
    setReading((current) => ({ ...EMPTY, loading: current.loading }))
  }, [])

  return { reading, read, reset }
}
