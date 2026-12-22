import { useEffect, useState, type FormEvent } from 'react'
import { asApiError, createTask, isStale, isUnauthorized, type Run } from '@/api/client'
import type { Task } from '@/api/types'
import { Button } from '@/components/ui/button'
import { Dialog, DialogClose, DialogContent, DialogTitle, DialogTrigger } from '@/components/ui/dialog'
import { Icon } from '@/components/factory/Icon'
import { Label } from '@/components/ui/label'
import { Textarea } from '@/components/ui/textarea'

const TEXT_MIN = 20
const TEXT_MAX = 4000
const LENGTH_MESSAGE = `Текст задачи должен содержать от ${TEXT_MIN} до ${TEXT_MAX} символов.`

interface TaskFormProps {
  run: Run
  onCreated: (task: Task) => void
  readOnly?: boolean
}

export function TaskForm({ run, onCreated, readOnly = false }: TaskFormProps) {
  const [open, setOpen] = useState(false)
  const [text, setText] = useState('')
  const [pending, setPending] = useState(false)
  const [pause, setPause] = useState(0)
  const [error, setError] = useState<string | null>(null)
  const length = Array.from(text).length
  const invalid = length > TEXT_MAX || error === LENGTH_MESSAGE

  useEffect(() => {
    if (pause <= 0) return
    const timer = setTimeout(() => setPause(0), pause * 1000)
    return () => clearTimeout(timer)
  }, [pause])

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (readOnly || pending || pause > 0) return
    if (length < TEXT_MIN || length > TEXT_MAX) {
      setError(LENGTH_MESSAGE)
      return
    }
    setPending(true)
    setError(null)
    try {
      const task = await run(() => createTask({ text }))
      onCreated(task)
      if (task.status === 'rejected') {
        setError(`Задача отклонена: ${task.rejection_reason ?? 'причина не указана.'}`)
      } else {
        setText('')
        setOpen(false)
      }
    } catch (error) {
      const failure = asApiError(error)
      if (isStale(failure) || isUnauthorized(failure)) return
      if (failure.status === 429) {
        const seconds = failure.retryAfter ?? 60
        setPause(seconds)
        setError(`${failure.message} Повторить можно через ${seconds} с.`)
        return
      }
      setError(failure.message)
    } finally {
      setPending(false)
    }
  }

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      {!readOnly && (
        <DialogTrigger className="btn solid">
          <Icon name="plus" />Новая задача
        </DialogTrigger>
      )}
      <DialogContent
        aria-describedby="task-text-hint"
        onCloseAutoFocus={(event) => {
          if (!window.location.hash.startsWith('#/tasks/')) return
          event.preventDefault()
          document.getElementById('task-heading')?.focus({ preventScroll: true })
        }}
      >
        <DialogTitle>Новая задача</DialogTitle>
        <form className="grid gap-3" onSubmit={submit} aria-busy={pending} noValidate>
          <div className="grid gap-2">
            <Label htmlFor="task-text">Текст задачи</Label>
            <Textarea
              id="task-text"
              value={text}
              onChange={(event) => setText(event.target.value)}
              rows={4}
              readOnly={pending || readOnly}
              aria-invalid={invalid}
              aria-describedby="task-text-hint"
              required
            />
            <p id="task-text-hint" className="text-sm text-muted-foreground">
              От {TEXT_MIN} до {TEXT_MAX} символов. Введено: {length}.
            </p>
          </div>
          <div className="flex flex-wrap items-end gap-3">
            <DialogClose asChild><Button type="button" variant="outline">Закрыть</Button></DialogClose>
            <Button type="submit" disabled={readOnly || pending || pause > 0}>
              {pending ? 'Проверяем задачу…' : 'Поставить задачу'}
            </Button>
          </div>
          <div role="status" className="text-sm text-muted-foreground">
            {pending && 'Фильтр приёма проверяет задачу. Это занимает до 30 секунд.'}
            {readOnly && 'Связь потеряна. Отправка временно недоступна.'}
          </div>
          {!pending && error && (
            <p role="alert" className="text-sm text-destructive">
              {error}
            </p>
          )}
        </form>
      </DialogContent>
    </Dialog>
  )
}
