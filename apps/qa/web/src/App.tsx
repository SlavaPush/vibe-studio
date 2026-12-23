import { useCallback, useEffect, useRef, useState, type ReactNode, useSyncExternalStore } from 'react'
import { asApiError, logout, me, onUnauthorized } from '@/api/client'
import type { Participant } from '@/api/types'
import { Dashboard } from '@/components/Dashboard'
import { Login } from '@/components/Login'
import type { ComparisonView } from '@/components/RunComparison'
import { TaskCard } from '@/components/TaskCard'
import { Button } from '@/components/ui'
import { useTheme } from '@/components/ThemeToggle'
import { Header } from '@/components/Workspace'
import { buildFromPath, comparisonFromPath, defaultFilters, taskPath, type Filters } from '@/lib/history'
import { newMemory, type StreamMemory, type StreamState } from '@/lib/stream'
import { clearPendingActions } from '@/lib/use-action'
import { clearPublicationKeys } from '@/lib/publication-key'
import { useStablePosition } from '@/lib/focus'

export const SESSION_EXPIRED = 'Сеанс не найден или истёк. Войдите по логину и паролю.'

function subscribeHash(listener: () => void) {
  window.addEventListener('hashchange', listener)
  return () => window.removeEventListener('hashchange', listener)
}

const sessionKey = (user: Participant) => `${user.id}:${user.expires_at}`

interface WorkspaceProps {
  participant: Participant
  changeSession: (current: Participant | null) => void
  theme: ReactNode
}

function Workspace({ participant, changeSession, theme }: WorkspaceProps) {
  const hash = useSyncExternalStore(subscribeHash, () => window.location.hash)
  const route = /^#\/tasks\/(tsk_[A-Za-z0-9_-]{1,64})(?:\/runs\/(run_[A-Za-z0-9_-]{1,64}))?$/.exec(hash)
  const [memories] = useState(() => new Map<string, StreamMemory>())
  const [leaving, setLeaving] = useState(false)
  const [logoutError, setLogoutError] = useState<string | null>(null)
  const [stream, setStream] = useState<StreamState>('connecting')
  const [filters, setFilters] = useState(defaultFilters)
  const [visit, setVisit] = useState<ComparisonView & { returning?: boolean }>()
  const [linked, setLinked] = useState<string>()
  const [arrival, setArrival] = useState(0)
  const area = useRef<HTMLElement>(null)
  useStablePosition(area)
  const build = buildFromPath(hash)

  if (visit && hash !== (visit.returning ? visit.pair : visit.report)) {
    setVisit(!visit.returning && hash === visit.pair ? { ...visit, returning: true } : undefined)
  }

  if (build === null && filters !== defaultFilters) {
    setFilters(defaultFilters)
  } else if (build && (filters.sha !== build || filters.period !== 'all' || filters.env || filters.status || filters.result)) {
    setFilters({ ...defaultFilters, period: 'all', sha: build })
  }
  if (build && linked !== build) {
    setLinked(build)
  } else if (!build && linked) {
    setLinked(undefined)
    setFilters(defaultFilters)
    setArrival(arrival + 1)
  }

  const changeFilters = (next: Filters) => {
    if (build) {
      window.history.replaceState(window.history.state, '', '#/')
      setLinked(undefined)
    }
    setFilters(next)
  }

  const checkSession = useCallback((current: Participant) => {
    if (sessionKey(current) === sessionKey(participant)) return true
    changeSession(current)
    return false
  }, [participant, changeSession])

  const memory = (key: string) => {
    let value = memories.get(key)
    if (!value) {
      value = newMemory()
      memories.set(key, value)
    }
    return value
  }

  const leave = async () => {
    setLeaving(true)
    setLogoutError(null)
    try {
      await logout()
      changeSession(null)
    } catch (error) {
      setLogoutError(asApiError(error).message)
      setLeaving(false)
    }
  }

  return (
    <>
      <Header participant={participant} theme={theme} stream={stream} leaving={leaving} logoutError={logoutError} onLeave={() => void leave()} />
      <main className="wrap" ref={area}>
        {route ? (
          <TaskCard
            key={route[1]}
            taskId={route[1]}
            runId={route[2]}
            comparisonLink={visit?.report === hash ? visit : undefined}
            me={participant}
            memory={memory(`task:${route[1]}`)}
            stream={stream}
            onState={setStream}
            checkSession={checkSession}
          />
        ) : (
          <Dashboard
            memory={memory('all')}
            onOpenTask={(task) => { window.location.hash = taskPath(task.id) }}
            stream={stream}
            onState={setStream}
            checkSession={checkSession}
            filters={filters}
            setFilters={changeFilters}
            build={build}
            arrival={arrival}
            comparison={comparisonFromPath(hash)}
            navigation={{
              restore: visit?.returning ? visit : undefined,
              open: (view) => {
                window.location.hash = view.report
                setVisit(view)
              },
            }}
          />
        )}
      </main>
    </>
  )
}

export default function App() {
  const theme = useTheme()
  const [participant, setParticipant] = useState<Participant | null>(null)
  const [checking, setChecking] = useState(true)
  const [checkError, setCheckError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)

  const verify = useCallback(() => {
    me().then(
      (current) => setParticipant(current),
      (error: unknown) => {
        const failure = asApiError(error)
        if (failure.status === 401) clearPublicationKeys()
        else setCheckError(failure.message)
      },
    ).finally(() => setChecking(false))
  }, [])

  useEffect(verify, [verify])

  const check = () => {
    setChecking(true)
    setCheckError(null)
    verify()
  }

  const changeSession = useCallback((current: Participant | null, message: string | null = null) => {
    clearPendingActions()
    clearPublicationKeys()
    setParticipant(current)
    setNotice(message)
  }, [])

  useEffect(() => {
    if (!participant) return
    onUnauthorized(() => changeSession(null, SESSION_EXPIRED))
    return () => onUnauthorized(null)
  }, [participant, changeSession])

  if (checking) {
    return (
      <main className="p-4">
        <p role="status">Проверяем сеанс…</p>
      </main>
    )
  }

  if (checkError) {
    return (
      <main className="grid justify-items-start gap-3 p-4">
        <h1 className="text-xl font-semibold">QA Studio</h1>
        <p role="alert">{checkError}</p>
        <Button onClick={check}>Проверить сеанс снова</Button>
      </main>
    )
  }

  if (!participant) return <Login notice={notice} onLogin={changeSession} theme={theme} />

  return <Workspace key={sessionKey(participant)} theme={theme} participant={participant} changeSession={changeSession} />
}
