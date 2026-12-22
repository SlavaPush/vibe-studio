import { useCallback, useEffect, useState } from 'react'
import { ApiRequestError, asApiError, getPreview, listPublications } from '@/api/client'
import type { Participant, Preview, Publication, Run, Task, TestRecord } from '@/api/types'
import { runPath } from '@/lib/history'
import { publicationKey, recoverKey, type PublicationKey } from '@/lib/publication-key'
import { sha256 } from '@/lib/sha256'

const sha = /^[a-f0-9]{40}$/
const digest = /^[a-f0-9]{64}$/
const retryable = new Set(['github_rejected', 'not_created', 'branch_conflict'])

export function samePreview(a: Preview, b: Preview) {
  return a.run_id === b.run_id && a.base_sha === b.base_sha && a.file_sha256 === b.file_sha256 &&
    a.path === b.path && a.diff_sha256 === b.diff_sha256 && a.diff === b.diff && a.commit_sha === b.commit_sha &&
    a.commit_message === b.commit_message && a.pr_title === b.pr_title && a.pr_body === b.pr_body && a.existing_url === b.existing_url
}

function nextAction(preview: Preview, item?: Publication) {
  if (!preview.diff) return
  if (!item) return 'confirm'
  if (item.status !== 'failed') return
  if (item.reason === 'diff_changed') return 'confirm'
  if (!retryable.has(item.reason ?? '')) return
  if (samePreview(item.preview, preview)) return 'retry'
  if (item.preview.base_sha !== preview.base_sha || item.preview.diff_sha256 !== preview.diff_sha256) return 'confirm'
}

export function matchesPublication(item: Publication, run: Run, task: Task, test: TestRecord) {
  return /^pub_[A-Za-z0-9_-]{1,64}$/.test(item.id) && item.branch === `qa/${item.id}` &&
    item.task_id === task.id && item.initiator?.id === task.author.id && item.run_id === run.id &&
    item.report_url.endsWith(`/${runPath(run)}`) &&
    Number.isSafeInteger(item.version) && item.version > 0 && item.preview?.run_id === run.id &&
    item.preview.file_sha256 === run.file_sha256 && item.preview.path === test.path
}

async function verifyPreview(item: Preview, run: Run, test: TestRecord, confirmed = false) {
  const mismatch = new ApiRequestError(0, 'preview_mismatch', 'Не удалось сверить изменение с проверенным файлом этого запуска. Публикация недоступна.')
  if (!item || item.run_id !== run.id || item.file_sha256 !== run.file_sha256 || !digest.test(item.file_sha256)
      || item.path !== test.path || !sha.test(item.base_sha)) throw mismatch
  if (item.existing_url !== null) {
    if (confirmed || typeof item.existing_url !== 'string' || !item.existing_url || [item.diff, item.diff_sha256, item.commit_sha, item.commit_message, item.pr_title, item.pr_body]
      .some((value) => value !== null)) throw mismatch
  } else if (!item.diff_sha256 || !digest.test(item.diff_sha256) || !item.commit_sha || !sha.test(item.commit_sha)
      || [item.pr_title, item.pr_body, item.commit_message].some((text) => typeof text !== 'string' || !text.trim())
      || typeof item.diff !== 'string' || !item.diff.startsWith(`diff --git a/${test.path} b/${test.path}\n`)
      || item.diff.includes('\ndiff --git ') || await sha256(new TextEncoder().encode(item.diff).buffer) !== item.diff_sha256) {
    throw mismatch
  }
}

interface State {
  publication?: Publication
  otherRun?: string
  preview?: Preview
  error?: ApiRequestError
  operation?: 'confirm' | 'retry'
  key?: PublicationKey
  recovered?: string
}

async function readState(run: Run, task: Task, test: TestRecord, me: Participant, expected?: string): Promise<State> {
  const [list, result] = await Promise.allSettled([listPublications(task.id), getPreview(run.id)])
  if (list.status === 'rejected') throw list.reason
  const items = list.value.filter((item) => item.run_id === run.id)
  if (list.value.some((item) => item.task_id !== task.id || item.preview?.run_id !== item.run_id)
      || items.some((item) => !matchesPublication(item, run, task, test))
      || (expected && !items.some((item) => item.id === expected))) {
    throw new ApiRequestError(0, 'publication_mismatch', 'Не удалось сверить публикацию с этим запуском. Обновите данные.')
  }
  const publication = items.find((item) => item.status === 'requested' || item.status === 'unknown' || item.status === 'opened') ?? items.at(-1)
  const otherRun = list.value.find((item) => item.run_id !== run.id && item.preview?.file_sha256 === run.file_sha256
    && (item.status === 'unknown' || item.status === 'requested' || item.status === 'opened'))?.run_id
  if (result.status === 'rejected') return { publication, otherRun, error: asApiError(result.reason) }
  if (publication) await verifyPreview(publication.preview, run, test, true)
  await verifyPreview(result.value, run, test)
  const operation = nextAction(result.value, publication)
  const key = await publicationKey(me, run, result.value, publication, operation)
  return { publication, otherRun, preview: result.value, key, operation }
}

export function usePublication(run: Run, task: Task, test: TestRecord, me: Participant) {
  const [state, setState] = useState<State & { source: Run }>()
  const [request, setRequest] = useState<{ expected?: string }>({})
  const refresh = useCallback((expected?: string) => {
    setState(undefined)
    setRequest((current) => ({ expected: expected ?? current.expected }))
  }, [])

  useEffect(() => {
    let active = true
    readState(run, task, test, me, request.expected).then(
      (value) => { if (active) setState({ ...value, source: run, recovered: value.key && recoverKey(value.key) }) },
      (failure: unknown) => { if (active) setState({ source: run, error: asApiError(failure) }) },
    )
    return () => { active = false }
  }, [run, task, test, me, request])

  return { state, refresh, checking: state?.source !== run }
}
