import { useState } from 'react'
import type { Task } from '@/api/types'
import { Icon } from '@/components/factory/Icon'
import { Dialog, DialogClose, DialogContent, DialogTitle, DialogTrigger } from '@/components/ui/dialog'
import { formatDateTime, shortTime } from '@/lib/labels'

export function ChangesSummary({ task, onOpen }: { task: Task; onOpen: () => void }) {
  const summary = task.pr_review?.head_sha === task.head_sha && task.pr_review?.owner_summary
  return (
    <section className="panel pad">
      <div className="sectionhead">
        <h2 id="task-changes-heading" tabIndex={-1}>Изменения</h2>
        <button id="open-diff" type="button" className="textlink" onClick={onOpen}>Открыть diff<Icon name="arrow" /></button>
      </div>
      <p>{summary || task.text}</p>
      {task.notes.length > 0 && (
        <ul className="files" aria-label="Обратите внимание">
          {task.notes.map((note) => <li key={note}><span className="signal warn"><Icon name="alert" /></span><span>{note}</span></li>)}
        </ul>
      )}
      {task.changed_files.length > 0 ? (
        <ul className="files" aria-label="Изменённые файлы">
          {task.changed_files.map((file) => <li key={file}><Icon name="file" /><code>{file}</code></li>)}
        </ul>
      ) : <p className="muted">Список изменённых файлов пуст.</p>}
    </section>
  )
}

export function ChecksSummary({ task, onOpen }: { task: Task; onOpen: () => void }) {
  const code = task.merge_sha || task.head_sha
  const current = code && task.checks?.head_sha === code
  const checks = current ? task.checks?.checks : null
  const passed = checks?.filter((check) => check.status === 'completed' && check.conclusion === 'success').length
  const review = task.pr_review
  const approved = review?.verdict === 'approve'
  return (
    <section className="panel pad">
      <div className="sectionhead">
        <h2>Проверки</h2>
        {code && (
          <span className="summary">
            {task.merge_sha ? 'После слияния' : 'Ветка PR'} <code title={code}>{code.slice(0, 7)}</code>
          </span>
        )}
      </div>
      {checks?.length ? (
        <div className="checkline">
          <span className={passed === checks.length ? 'signal good' : 'signal warn'}>
            <Icon name={passed === checks.length ? 'good' : 'alert'} />
            <span className="sr-only">Пройдено</span> {passed} из {checks.length}
          </span>
          <code>{checks.map((check) => check.name).join(' · ')}</code>
        </div>
      ) : (
        <p className="muted">
          {task.checks && !current
            ? <>Проверки относятся к другой редакции <code>{task.checks.head_sha.slice(0, 7)}</code>. </>
            : null}
          Для текущей версии нет данных об обязательных проверках.
        </p>
      )}
      {review && (
        <div className="checkline">
          {review.head_sha === task.head_sha ? (
            <span className={approved ? 'signal good' : 'signal bad'}>
              <Icon name={approved ? 'good' : 'bad'} />
              {approved ? 'Агент одобрил изменения' : 'Агент отклонил изменения'}
            </span>
          ) : (
            <span className="signal warn"><Icon name="alert" />Решение агента для другой редакции</span>
          )}
          <span>Ревью PR {task.merge_sha && <code title={review.head_sha}>{review.head_sha.slice(0, 7)}</code>} · <time dateTime={review.created_at} title={formatDateTime(review.created_at)}>
            {shortTime(review.created_at, task.updated_at)} UTC
          </time></span>
        </div>
      )}
      <button className="textlink mt-3" type="button" onClick={onOpen}>
        Локальные проверки и артефакты<Icon name="arrow" />
      </button>
    </section>
  )
}

export function Versions({ task }: { task: Task }) {
  const fields: [string, string | undefined | null][] = [
    ['Задача', task.id],
    ['Заказчик', task.owner_id],
    ['Исходная версия', task.base_sha],
    ['Ветка PR', task.head_sha],
    ['После слияния', task.merge_sha],
    ['Обязательные проверки', task.checks?.head_sha],
    ['Решение агента', task.pr_review?.head_sha],
    ['Редакция для владельца', task.owner_review?.head_sha],
    ['Хеш требований', task.spec?.spec_hash],
  ]
  const [notice, setNotice] = useState('')
  const copy = async (label: string, value: string) => {
    try {
      await navigator.clipboard.writeText(value)
      setNotice(`Скопировано поле «${label}».`)
    } catch {
      setNotice('Буфер обмена недоступен. Выделите значение и скопируйте вручную.')
    }
  }
  return (
    <Dialog onOpenChange={() => setNotice('')}>
      <DialogTrigger className="textlink">Версии и идентификаторы<Icon name="next" /></DialogTrigger>
      <DialogContent aria-describedby={undefined}>
        <DialogTitle>Версии и идентификаторы</DialogTitle>
        {fields.map(([label, value]) => value && (
          <div className="copyline" key={label}>
            {label}
            <div>
              <code>{value}</code>
              <button type="button" aria-label={`Скопировать поле «${label}»`} onClick={() => void copy(label, value)}>
                <Icon name="clipboard" />
              </button>
            </div>
          </div>
        ))}
        <p role="status" className="muted">{notice}</p>
        <DialogClose className="btn">Закрыть</DialogClose>
      </DialogContent>
    </Dialog>
  )
}
