import type { Participant, Preview, Publication, Run } from '@/api/types'
import { sha256 } from '@/lib/sha256'

const prefix = 'vibe-qa-publication:'
const hash = (parts: unknown[]) => sha256(new TextEncoder().encode(JSON.stringify(parts)).buffer)

export async function publicationKey(me: Participant, run: Run, preview: Preview, publication: Publication | undefined, action?: 'confirm' | 'retry') {
  const slot = prefix + await hash([run.task_id, run.id])
  const context = await hash([
    me.id, me.expires_at, run.task_id, run.id, run.version, action, publication?.id, publication?.version,
    publication?.status, publication?.reason, preview.base_sha, preview.file_sha256, preview.path,
    preview.diff_sha256, preview.commit_sha, preview.commit_message, preview.pr_title, preview.pr_body,
  ])
  return { slot, context }
}

export type PublicationKey = Awaited<ReturnType<typeof publicationKey>>

export function recoverKey({ slot, context }: PublicationKey) {
  try {
    const stored = sessionStorage.getItem(slot)
    if (!stored) return
    const [signature, key, extra] = stored.split(':')
    if (signature === context && extra === undefined && /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/.test(key)) return key
    sessionStorage.removeItem(slot)
  } catch {
    return
  }
}

export function saveKey({ slot, context }: PublicationKey, key?: string) {
  try {
    if (key) sessionStorage.setItem(slot, context + ':' + key)
    else if (sessionStorage.getItem(slot)?.startsWith(context + ':')) sessionStorage.removeItem(slot)
  } catch {
    return
  }
}

export function clearPublicationKeys() {
  try {
    for (const slot of Object.keys(sessionStorage)) {
      if (slot.startsWith(prefix)) sessionStorage.removeItem(slot)
    }
  } catch {
    return
  }
}
