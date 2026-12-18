import type { ComponentProps, ReactNode } from 'react'
import type { ActionNotice } from '@/lib/use-action'

const VARIANTS = {
  primary: 'bg-primary text-primary-foreground hover:bg-primary/90',
  outline: 'border border-input bg-background hover:bg-accent',
  destructive: 'bg-destructive text-white hover:bg-destructive/90',
}

export function Button({
  variant = 'primary',
  className = '',
  type = 'button',
  ...props
}: ComponentProps<'button'> & { variant?: keyof typeof VARIANTS }) {
  return (
    <button
      type={type}
      className={`inline-flex min-h-10 items-center justify-center rounded-md px-4 py-2 text-sm font-medium disabled:cursor-not-allowed disabled:opacity-50 ${VARIANTS[variant]} ${className}`}
      {...props}
    />
  )
}

export function Section({ id, title, children }: { id: string; title: string; children: ReactNode }) {
  return (
    <section aria-labelledby={id} className="rounded-xl border bg-card p-4 shadow-sm">
      <h2 id={id} tabIndex={-1} className="mb-3 text-lg font-semibold">
        {title}
      </h2>
      {children}
    </section>
  )
}

export const fieldClass =
  'min-h-10 w-full rounded-md border border-input bg-background px-3 py-2 text-sm aria-invalid:border-destructive'

interface NoticeProps {
  notice: ActionNotice | null
  sending: boolean
  onRetry: () => void
  onRefresh: () => void
  onDismiss: () => void
  extra?: ReactNode
}

export function ActionAlert({ notice, sending, onRetry, onRefresh, onDismiss, extra }: NoticeProps) {
  if (!notice) return null
  return (
    <div role="alert" className="grid gap-2 rounded-md border border-destructive/40 p-3 text-sm">
      <p>
        {notice.message}
        {extra}
      </p>
      <div className="flex flex-wrap gap-2">
        {notice.kind === 'lost' && (
          <Button onClick={onRetry} disabled={sending}>
            {sending ? 'Повторяем…' : 'Повторить запрос'}
          </Button>
        )}
        {notice.kind === 'conflict' && (
          <Button
            onClick={() => {
              onDismiss()
              onRefresh()
            }}
          >
            Обновить данные
          </Button>
        )}
        {notice.kind === 'error' && (
          <Button variant="outline" onClick={onDismiss}>
            Закрыть сообщение
          </Button>
        )}
      </div>
    </div>
  )
}

export function Muted({ children }: { children: ReactNode }) {
  return <p className="text-sm text-muted-foreground">{children}</p>
}
