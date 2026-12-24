import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiRequestError, asApiError, getReport, listPlans } from '@/api/client'
import type { Plan, Report, Run } from '@/api/types'
import { agentActive } from '@/lib/agents'
import { POLL_MS } from '@/lib/use-live'

export interface ReportProps {
  run: Run
  tick: number
  onLoaded?: (report: Report) => void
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
        notify.current?.(value)
        if (value.analysis?.explanation_state === 'pending' || (value.heal && agentActive(value.heal))) timer = setTimeout(reload, POLL_MS)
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

function useTaskPlans(task?: string) {
  const [state, setState] = useState<{ task: string; plans?: Plan[]; error?: ApiRequestError }>()
  const [again, setAgain] = useState(0)
  useEffect(() => {
    if (!task) return
    let active = true
    listPlans(task).then(
      (plans) => { if (active) setState({ task, plans }) },
      (failure: unknown) => {
        const problem = asApiError(failure)
        if (active && problem.status !== 401) setState({ task, error: problem })
      },
    )
    return () => { active = false }
  }, [task, again])
  return { ...(state?.task === task && state), reload: () => setAgain((value) => value + 1) }
}

export function useRunPlans(left?: Run | null, right?: Run | null) {
  const first = left?.task_id ?? right?.task_id
  const a = useTaskPlans(first)
  const b = useTaskPlans(right?.task_id !== first ? right?.task_id : undefined)
  return (run: Run) => {
    const { plans, error, reload } = run.task_id === first ? a : b
    const plan = plans?.find((item) => item.task_id === run.task_id && item.version === run.plan_version && item.status === 'approved')
    return {
      plan, reload, loading: !plans && !error,
      error: error ?? (plans && !plan ? new ApiRequestError(0, 'plan_missing', 'Подтверждённый план запуска не найден.') : null),
    }
  }
}
