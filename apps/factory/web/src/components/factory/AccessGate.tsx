import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { asApiError, isUnauthorized, login, me, type ApiRequestError } from '@/api/client'
import type { Participant } from '@/api/types'
import { Brand } from '@/components/factory/Icon'
import { ThemeToggle } from '@/components/factory/ThemeToggle'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'

export const COOKIE_MISSING = 'Сеанс не создан. Откройте панель по её основному адресу и разрешите cookie для этого сайта.'
export const CHECK_AGAIN = 'Проверить сеанс снова'

interface AccessGateProps {
  notice: string | null
  onLogin: (participant: Participant) => void
}

interface LoginError {
  text: string
  invalid?: 'login' | 'password' | 'both'
  pause?: number
  checkOnly?: boolean
}

function describe(error: ApiRequestError): LoginError {
  if (error.code === 'invalid_credentials') return { text: 'Неверный логин или пароль.', invalid: 'both' }
  if (error.status === 403) return { text: 'Вход с этого адреса запрещён. Откройте панель по её основному адресу.' }
  if (error.status === 422) return { text: 'Неверный формат данных входа. Обновите страницу и попробуйте снова.' }
  if (error.status === 429) {
    const seconds = error.retryAfter ?? 60
    return { text: `Слишком много попыток входа. Повторите через ${seconds} с.`, pause: seconds }
  }
  return { text: error.message }
}

export function AccessCard({ title, children }: { title: string; children: ReactNode }) {
  return (
    <main className="flex min-h-svh items-center justify-center p-4">
      <Card className="w-full max-w-sm">
        <CardHeader>
          <div className="mb-3 flex items-center justify-between">
            <Brand />
            <ThemeToggle />
          </div>
          <CardTitle>
            <h1>{title}</h1>
          </CardTitle>
        </CardHeader>
        <CardContent className="grid gap-4">{children}</CardContent>
      </Card>
    </main>
  )
}

export function AccessGate({ notice, onLogin }: AccessGateProps) {
  const loginInput = useRef<HTMLInputElement>(null)
  const passwordInput = useRef<HTMLInputElement>(null)
  const retry = useRef<HTMLButtonElement>(null)
  const [error, setError] = useState<LoginError | null>(null)
  const [pending, setPending] = useState(false)
  const message = error?.text ?? notice

  useEffect(() => {
    if (!error || pending) return
    if (error.checkOnly) retry.current?.focus()
    else if (error.invalid === 'login') loginInput.current?.focus()
    else passwordInput.current?.focus()
    if (!error.pause) return
    const timer = setTimeout(() => setError(null), error.pause * 1000)
    return () => clearTimeout(timer)
  }, [error, pending])

  const verify = async (missingText = COOKIE_MISSING) => {
    setPending(true)
    try {
      onLogin(await me())
    } catch (failure) {
      setError(isUnauthorized(failure)
        ? { text: missingText }
        : { text: `${asApiError(failure).message} Повторная проверка сеанса не отправит пароль.`, checkOnly: true })
      setPending(false)
    }
  }

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (pending || error?.pause || error?.checkOnly) return
    const username = loginInput.current!.value
    const password = passwordInput.current!.value
    if (!username || Array.from(username).length > 64) {
      setError({ text: 'Введите логин длиной от 1 до 64 символов.', invalid: 'login' })
      return
    }
    if (!password || Array.from(password).length > 128) {
      setError({ text: 'Введите пароль длиной от 1 до 128 символов.', invalid: 'password' })
      return
    }
    setPending(true)
    setError(null)
    passwordInput.current!.value = ''
    try {
      await login({ login: username, password })
    } catch (failure) {
      const problem = asApiError(failure)
      if (problem.status === 0) {
        await verify(problem.message)
        return
      }
      setError(describe(problem))
      setPending(false)
      return
    }
    await verify()
  }

  return (
    <AccessCard title="Вход в Vibe Factory">
      <CardDescription>Логин и пароль выдаёт владелец.</CardDescription>
      <form className="grid gap-4" method="post" onSubmit={submit} aria-busy={pending} noValidate>
        <div className="grid gap-2">
          <Label htmlFor="login">Логин</Label>
          <Input
            ref={loginInput}
            className="border-muted-foreground disabled:text-muted-foreground disabled:opacity-100"
            id="login"
            autoFocus
            autoComplete="username"
            autoCapitalize="none"
            spellCheck={false}
            readOnly={pending}
            disabled={error?.checkOnly}
            aria-invalid={error?.invalid === 'login' || error?.invalid === 'both'}
            aria-describedby={message ? 'access-error' : undefined}
            required
          />
        </div>
        <div className="grid gap-2">
          <Label htmlFor="password">Пароль</Label>
          <Input
            ref={passwordInput}
            className="border-muted-foreground disabled:text-muted-foreground disabled:opacity-100"
            id="password"
            type="password"
            autoComplete="current-password"
            readOnly={pending}
            disabled={error?.checkOnly}
            aria-invalid={error?.invalid === 'password' || error?.invalid === 'both'}
            aria-describedby={message ? 'access-error' : undefined}
            required
          />
        </div>
        {message && (
          <p id="access-error" role="alert" className="text-sm text-destructive">
            {message}
          </p>
        )}
        {error?.checkOnly ? (
          <Button ref={retry} type="button" aria-describedby="access-error" disabled={pending} onClick={() => void verify()}>
            {pending ? 'Проверяем…' : CHECK_AGAIN}
          </Button>
        ) : (
          <Button type="submit" disabled={pending || Boolean(error?.pause)}>
            {pending ? 'Входим…' : 'Войти'}
          </Button>
        )}
      </form>
    </AccessCard>
  )
}
