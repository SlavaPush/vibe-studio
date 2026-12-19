import { useEffect, useState } from 'react'
import { asApiError, downloadFile } from '@/api/client'
import type { Evidence } from '@/api/types'
import { Icon } from '@/components/Icon'
import { FileAction } from '@/components/RunReport'
import { CopyLine, Dialog } from '@/components/Workspace'
import { DOWNLOAD_ERROR, EVIDENCE_KIND, EVIDENCE_STATUS, formatTime } from '@/lib/labels'

interface FileProps {
  file: Evidence
  onStale: () => void
}

function Preview({ file, onStale }: FileProps) {
  const [content, setContent] = useState<string>()
  const [error, setError] = useState<string>()
  const { run_id, id, kind } = file
  useEffect(() => {
    let current = true
    let url: string | undefined
    downloadFile(run_id, id).then(async ({ blob }) => {
      if (!current) return
      if (kind === 'screenshot') {
        url = URL.createObjectURL(blob.slice(0, blob.size, 'image/png'))
        setContent(url)
      } else {
        const text = await blob.text()
        if (current) setContent(text)
      }
    }).catch((failure: unknown) => {
      const problem = asApiError(failure)
      if (!current || problem.status === 401) return
      setError(DOWNLOAD_ERROR[problem.code] ?? problem.message)
      onStale()
    })
    return () => {
      current = false
      if (url) URL.revokeObjectURL(url)
    }
  }, [id, run_id, kind, onStale])
  if (error) return <p role="alert">{error}</p>
  if (content === undefined) return <p role="status">Загрузка файла…</p>
  if (kind === 'screenshot') return <img src={content} alt="Снимок экрана попытки" />
  return <CopyLine label="JSON" value={content} />
}

function EvidenceRow({ file, onStale }: FileProps) {
  const [open, setOpen] = useState(false)
  const label = EVIDENCE_KIND[file.kind]
  const type = file.kind === 'screenshot' ? 'PNG' : file.kind === 'trace' ? 'ZIP' : 'JSON'
  return (
    <div className="proof">
      <button className="file" onClick={() => setOpen(true)}>
        <span className="tile"><Icon name={file.kind === 'report' ? 'report' : 'file'} /></span>
        <span>{label}</span>
        <span className="summary">
          {file.status === 'available' ? type + (file.size_bytes === null ? '' : ` · ${file.size_bytes} Б`) : EVIDENCE_STATUS[file.status]}
        </span>
        <Icon name="next" />
      </button>
      {open && (
        <Dialog title={label} open onClose={() => setOpen(false)} wide>
          <p>{EVIDENCE_STATUS[file.status]} · {file.expires_at ? `Срок хранения до ${formatTime(file.expires_at)}` : 'Без срока хранения'}</p>
          <FileAction file={file} onStale={onStale} />
          {file.status === 'available' && file.kind !== 'trace' && <Preview file={file} onStale={onStale} />}
          <details className="fold">
            <summary>Данные файла</summary>
            <CopyLine label="SHA-256" value={file.sha256} />
            <CopyLine label="ID файла" value={file.id} />
            <CopyLine label="ID попытки" value={file.attempt_id} />
          </details>
        </Dialog>
      )}
    </div>
  )
}

export function Proofs({ files, number, onStale }: { files: Evidence[]; number: number; onStale: () => void }) {
  const sorted = files.toSorted((a, b) => Number(b.kind === 'report') - Number(a.kind === 'report'))
  return (
    <section className="proofs">
      <div className="sectionhead"><h2>Доказательства</h2><span className="summary">Попытка {number}</span></div>
      {sorted.map((file) => <EvidenceRow key={file.id} file={file} onStale={onStale} />)}
      {!files.length && <p className="muted">Нет файлов этой попытки.</p>}
      {!!files.length && files.every((file) => file.kind !== 'trace' && file.kind !== 'screenshot') && (
        <p className="muted">Снимка экрана и трассировки Playwright для этой попытки нет.</p>
      )}
    </section>
  )
}
