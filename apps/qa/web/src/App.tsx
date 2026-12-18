import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { asApiError, logout, me, onUnauthorized } from '@/api/client'
import type { Participant } from '@/api/types'
import { Dashboard } from '@/components/Dashboard'
import { Login } from '@/components/Login'
import { TaskCard } from '@/components/TaskCard'
import { Button } from '@/components/ui'
import { newMemory, type StreamMemory } from '@/lib/stream'
import { clearPendingActions } from '@/lib/use-action'

export const SESSION_EXPIRED = 'Сеанс не найден или истёк. Войдите по логину и паролю.'

function subscribeHash(listener: () => void) {
  window.addEventListener('hashchange', listener)
  return () => window.removeEventListener('hashchange', listener)
}

function useTaskRoute(): string | null {
  const hash = useSyncExternalStore(subscribeHash, () => window.location.hash)
  const match = /^#\/tasks\/([^/]+)$/.exec(hash)
  return match ? decodeURIComponent(match[1]) : null
}

function Workspace({ participant, onLogout }: { participant: Participant; onLogout: () => void }) {
  const taskId = useTaskRoute()
  const [memories] = useState(() => new Map<string, StreamMemory>())
  const heading = useRef<HTMLHeadingElement>(null)
  const [leaving, setLeaving] = useState(false)
  const [logoutError, setLogoutError] = useState<string | null>(null)
  const first = useRef(true)

  useEffect(() => {
    if (first.current) {
      first.current = false
      return
    }
    heading.current?.focus()
  }, [taskId])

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
      onLogout()
    } catch (error) {
      setLogoutError(asApiError(error).message)
      setLeaving(false)
    }
  }

  return (
    <div className="mx-auto grid max-w-6xl gap-4 p-4">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <div className="grid gap-1">
          <h1 ref={heading} tabIndex={-1} className="text-2xl font-semibold">
            {taskId ? `Задача ${taskId}` : 'Обзор QA Studio'}
          </h1>
          {taskId && (
            <a href="#/" className="text-sm underline">
              Вернуться к обзору
            </a>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-3 text-sm">
          <span>Участник: {participant.display_name}</span>
          <Button variant="outline" onClick={() => void leave()} disabled={leaving}>
            {leaving ? 'Выходим…' : 'Выйти'}
          </Button>
        </div>
      </header>
      {logoutError && (
        <p role="alert" className="text-sm text-destructive">
          {logoutError}
        </p>
      )}
      <main>
        {taskId ? (
          <TaskCard key={taskId} taskId={taskId} me={participant} memory={memory(`task:${taskId}`)} />
        ) : (
          <Dashboard
            memory={memory('all')}
            onOpenTask={(task) => {
              window.location.hash = `#/tasks/${encodeURIComponent(task.id)}`
            }}
          />
        )}
      </main>
    </div>
  )
}

export default function App() {
  const [participant, setParticipant] = useState<Participant | null>(null)
  const [checking, setChecking] = useState(true)
  const [checkError, setCheckError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)

  const verify = useCallback(() => {
    me().then(
      (current) => setParticipant(current),
      (error: unknown) => {
        const failure = asApiError(error)
        if (failure.status !== 401) setCheckError(failure.message)
      },
    ).finally(() => setChecking(false))
  }, [])

  useEffect(verify, [verify])

  const check = () => {
    setChecking(true)
    setCheckError(null)
    verify()
  }

  const end = useCallback((message: string | null) => {
    clearPendingActions()
    setParticipant(null)
    setNotice(message)
  }, [])

  useEffect(() => {
    if (!participant) return
    onUnauthorized(() => end(SESSION_EXPIRED))
    return () => onUnauthorized(null)
  }, [participant, end])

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

  if (!participant) {
    return (
      <Login
        notice={notice}
        onLogin={(current) => {
          clearPendingActions()
          setNotice(null)
          setParticipant(current)
        }}
      />
    )
  }

  return <Workspace key={participant.id} participant={participant} onLogout={() => end(null)} />
}
