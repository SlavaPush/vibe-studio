import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiRequestError, asApiError, getReport } from '@/api/client'
import type { Report, Run } from '@/api/types'
import { POLL_MS } from '@/lib/use-live'

export interface ReportProps {
  run: Run
  tick: number
  onLoaded: (report: Report) => void
}

export function useRunReport({ run, tick, onLoaded }: ReportProps) {
  const [report, setReport] = useState<Report | null>(null)
  const [error, setError] = useState<ApiRequestError | null>(null)
  const [again, setAgain] = useState(0)
  const reload = useCallback(() => setAgain((value) => value + 1), [])
  const notify = useRef(onLoaded)

  useEffect(() => {
    notify.current = onLoaded
  })

  useEffect(() => {
    let active = true
    let timer: ReturnType<typeof setTimeout> | undefined
    getReport(run.id).then(
      (value) => {
        if (!active) return
        if (value.run_id !== run.id) {
          setError(new ApiRequestError(0, 'report_mismatch', `Ответ относится к запуску ${value.run_id}, а не к ${run.id}.`))
          return
        }
        if (value.attempts.some((item) => item.run_id !== run.id) || value.files.some((file) => file.run_id !== run.id)) {
          setError(new ApiRequestError(0, 'report_mismatch', 'Отчёт содержит данные другого запуска.'))
          return
        }
        setReport(value)
        setError(null)
        notify.current(value)
        if (value.analysis?.explanation_state === 'pending') timer = setTimeout(reload, POLL_MS)
      },
      (failure: unknown) => {
        const problem = asApiError(failure)
        if (active && problem.status !== 401) setError(problem)
      },
    )
    return () => {
      active = false
      clearTimeout(timer)
    }
  }, [run.id, tick, again, reload])

  return { report, error, reload }
}
