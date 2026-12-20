import { useRef } from 'react'
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import { focusSection, focusWhenUnavailable } from '@/lib/factory-state'
import type { DecisionBody, DecisionNotice } from '@/lib/use-decision'

interface DecisionMessageProps<D extends string> {
  notice: DecisionNotice<D> | null
  pending: boolean
  readOnly?: boolean
  onRetry: (body: DecisionBody<D>) => void
}

export function DecisionMessage<D extends string>({ notice, pending, onRetry, readOnly }: DecisionMessageProps<D>) {
  if (!notice) return pending ? <p role="status">Отправляем решение…</p> : null
  const retry = notice.retry
  return (
    <div className="flex flex-wrap items-center gap-2 text-sm">
      <p
        role={notice.tone === 'error' ? 'alert' : 'status'}
        className={notice.tone === 'error' ? 'text-destructive' : 'text-muted-foreground'}
      >
        {notice.text}
      </p>
      {retry && !readOnly && (
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={pending}
          onClick={() => onRetry(retry)}
        >
          Отправить решение повторно
        </Button>
      )}
    </div>
  )
}

interface ConfirmButtonProps {
  label: string
  title: string
  description: string
  disabled?: boolean
  describedBy?: string
  focusOnConfirm?: string
  onConfirm: () => void
}

export function ConfirmButton({
  label,
  title,
  description,
  disabled,
  describedBy,
  focusOnConfirm,
  onConfirm,
}: ConfirmButtonProps) {
  const confirmed = useRef(false)
  return (
    <AlertDialog>
      <AlertDialogTrigger asChild>
        <Button ref={focusWhenUnavailable(focusOnConfirm)} type="button" variant="outline" disabled={disabled} aria-describedby={describedBy}>
          {label}
        </Button>
      </AlertDialogTrigger>
      <AlertDialogContent onCloseAutoFocus={(event) => {
        if (!focusOnConfirm) return
        if (confirmed.current || document.activeElement !== document.body) event.preventDefault()
        confirmed.current = false
        queueMicrotask(() => {
          if (document.activeElement === document.body) focusSection(focusOnConfirm)
        })
      }}>
        <AlertDialogHeader>
          <AlertDialogTitle>{title}</AlertDialogTitle>
          <AlertDialogDescription>{description}</AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel>Закрыть</AlertDialogCancel>
          <AlertDialogAction disabled={disabled} onClick={() => {
            confirmed.current = true
            onConfirm()
          }}>{label}</AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}
