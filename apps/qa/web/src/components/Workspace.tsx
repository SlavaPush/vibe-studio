import { useId, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import type { Participant } from '@/api/types'
import { Brand, Icon } from '@/components/Icon'
import { Button } from '@/components/ui'
import { showTarget } from '@/lib/focus'
import type { StreamState } from '@/lib/stream'

const connection: Record<StreamState, string> = {
  connecting: 'Подключение',
  open: 'На связи',
  lost: 'Связь потеряна',
  unavailable: 'Нет связи',
}

interface HeaderProps {
  participant: Participant
  theme: ReactNode
  stream: StreamState
  leaving: boolean
  logoutError: string | null
  onLeave: () => void
}

export function Header({ participant, theme, stream, leaving, logoutError, onLeave }: HeaderProps) {
  const [profile, setProfile] = useState(false)
  const [confirming, setConfirming] = useState(false)
  return (
    <header>
      <div className="wrap" id="header">
        <Brand />
        <nav aria-label="Приложения">
          <a href="#/" aria-current="page"><Icon name="qa" />QA Studio</a>
          <a href="/factory/"><Icon name="factory" />Factory</a>
        </nav>
        <div className="tools">
          <span className={`connection ${stream}`}>{connection[stream]}</span>
          {theme}
          <button className="profile" aria-label={`${participant.display_name}. Профиль`} onClick={() => setProfile(true)}>
            <span className="avatar">{participant.display_name[0]}</span>
            <span>{participant.display_name}</span><Icon name="down" />
          </button>
        </div>
        <Dialog title="Профиль" open={profile} onClose={() => setProfile(false)}>
          <p>{participant.display_name} · QA Studio</p>
          {logoutError && <p role="alert" className="text-destructive">{logoutError}</p>}
          <Button variant="outline" onClick={() => setConfirming(true)} disabled={leaving}>{leaving ? 'Выходим…' : 'Выйти'}</Button>
          <Dialog title="Выйти из панели?" open={confirming} onClose={() => setConfirming(false)}>
            <p>Сеанс Factory и QA Studio в этом браузере завершится. Для повторного входа понадобятся логин и пароль.</p>
            <div className="flex flex-wrap justify-end gap-2">
              <Button variant="outline" onClick={() => setConfirming(false)}>Остаться</Button>
              <Button onClick={() => { setConfirming(false); onLeave() }}>Выйти</Button>
            </div>
          </Dialog>
        </Dialog>
      </div>
    </header>
  )
}

interface DialogProps {
  title: string
  open: boolean
  onClose: () => void
  children: ReactNode
  wide?: boolean
  fallbackFocus?: string
}

export function Dialog({ title, open, onClose, children, wide, fallbackFocus }: DialogProps) {
  const dialog = useRef<HTMLDialogElement>(null)
  const id = useId()
  useLayoutEffect(() => {
    const node = dialog.current
    if (open) {
      node?.showModal()
      node?.scrollTo?.(0, 0)
    } else if (node?.open) {
      node.close()
    }
    return () => {
      if (fallbackFocus && node?.open && node.contains(document.activeElement)) {
        queueMicrotask(() => {
          if (document.activeElement === document.body) showTarget(document.getElementById(fallbackFocus))
        })
      }
    }
  }, [open, fallbackFocus])

  return (
    <dialog ref={dialog} aria-labelledby={id} className={wide ? 'wide' : undefined} onClose={(event) => {
      if (event.target === event.currentTarget && !event.currentTarget.open) onClose()
    }}>
      <div className="dialoghead">
        <h2 id={id}>{title}</h2>
        <button className="close" aria-label="Закрыть" onClick={() => dialog.current?.close()}><Icon name="cross" /></button>
      </div>
      <div className="dialogbody">{children}</div>
    </dialog>
  )
}

export function PageTitle({ title }: { title: string }) {
  const heading = useRef<HTMLHeadingElement>(null)
  useLayoutEffect(() => {
    document.documentElement.scrollTop = 0
    heading.current?.focus({ preventScroll: true })
  }, [])
  useLayoutEffect(() => {
    document.title = `${title} · Vibe QA Studio`
    return () => { document.title = 'QA Studio' }
  }, [title])
  return <h1 ref={heading} tabIndex={-1}>{title}</h1>
}

export function BackLink({ comparison }: { comparison?: string }) {
  return (
    <div className="breadcrumb">
      {comparison && <a href={comparison}><Icon name="back" />Вернуться к сравнению</a>}
      <a href="#/"><Icon name="back" />Все проверки</a>
    </div>
  )
}

export function CopyLine({ label, value }: { label: string; value: string | null }) {
  const [notice, setNotice] = useState('')
  const code = useRef<HTMLElement>(null)
  async function copy() {
    if (!value) return
    try {
      await navigator.clipboard.writeText(value)
      setNotice('Скопировано')
    } catch {
      if (code.current) window.getSelection()?.selectAllChildren(code.current)
      setNotice('Не удалось скопировать автоматически. Скопируйте выделенный текст.')
    }
  }
  return (
    <div className="copyline">
      <span>{label}</span>
      <div>
        <code ref={code} className="whitespace-pre-wrap">{value ?? 'Нет данных'}</code>
        {value && <button title="Скопировать" aria-label={`Скопировать ${label}`} onClick={() => void copy()}><Icon name="clipboard" /></button>}
      </div>
      {notice && <span role="status">{notice}</span>}
    </div>
  )
}
