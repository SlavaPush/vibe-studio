import { useEffect, useState, type FormEvent, type ReactNode } from 'react'
import { asApiError, login, me } from '@/api/client'
import type { Participant } from '@/api/types'
import { Brand } from '@/components/Icon'
import { Button, fieldClass } from '@/components/ui'

export const COOKIE_MISSING =
  'Сеанс не создан. Откройте панель по её основному адресу и разрешите cookie для этого сайта.'

interface LoginProps {
  notice: string | null
  onLogin: (participant: Participant) => void
  theme: ReactNode
}

export function Login({ notice, onLogin, theme }: LoginProps) {
  const [name, setName] = useState('')
  const [password, setPassword] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [pending, setPending] = useState(false)
  const [pause, setPause] = useState(0)
  const message = error ?? notice

  useEffect(() => {
    if (pause <= 0) return
    const timer = setTimeout(() => setPause(0), pause * 1000)
    return () => clearTimeout(timer)
  }, [pause])

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (pending || pause > 0) return
    if (!name || !password) {
      setError('Введите логин и пароль.')
      return
    }
    setPending(true)
    setError(null)
    try {
      await login({ login: name, password })
      onLogin(await me())
      return
    } catch (failure) {
      const problem = asApiError(failure)
      if (problem.status === 401 && problem.code === 'unauthorized') {
        setError(COOKIE_MISSING)
      } else if (problem.status === 429) {
        const seconds = problem.retryAfter ?? 60
        setError(`${problem.message} Повторить можно через ${seconds} с.`)
        setPause(seconds)
      } else {
        setError(problem.message)
      }
    }
    setPending(false)
  }

  return (
    <main className="flex min-h-svh items-center justify-center p-4">
      <div className="w-full max-w-sm rounded-xl border bg-card p-6 shadow-sm">
        <div className="mb-5 flex items-center justify-between">
          <Brand />
          {theme}
        </div>
        <h1 className="mb-2 text-base font-semibold">Вход в Vibe Studio</h1>
        <p className="mb-4 text-sm text-muted-foreground">Логин и пароль выдаёт владелец.</p>
        <form className="grid gap-4" onSubmit={submit} aria-busy={pending} noValidate>
          <div className="grid gap-1">
            <label htmlFor="login" className="text-sm font-medium">
              Логин
            </label>
            <input
              id="login"
              className={fieldClass}
              value={name}
              onChange={(event) => setName(event.target.value)}
              autoComplete="username"
              autoCapitalize="none"
              spellCheck={false}
              maxLength={64}
              required
              aria-invalid={error !== null}
              aria-describedby={message ? 'login-error' : undefined}
            />
          </div>
          <div className="grid gap-1">
            <label htmlFor="password" className="text-sm font-medium">
              Пароль
            </label>
            <input
              id="password"
              type="password"
              className={fieldClass}
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              autoComplete="current-password"
              maxLength={128}
              required
              aria-invalid={error !== null}
              aria-describedby={message ? 'login-error' : undefined}
            />
          </div>
          {message && (
            <p id="login-error" role="alert" className="text-sm text-destructive">
              {message}
            </p>
          )}
          <Button type="submit" disabled={pending || pause > 0}>
            {pending ? 'Входим…' : 'Войти'}
          </Button>
        </form>
      </div>
    </main>
  )
}
