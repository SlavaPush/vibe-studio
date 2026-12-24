import type {
  AgentRun,
  ApiError,
  CancelRun,
  ConfirmPublication,
  CreateTask,
  Keyed,
  Overview,
  Participant,
  Plan,
  Preview,
  Publication,
  RepeatRun,
  Report,
  RetryPublication,
  Run,
  SessionRequest,
  Task,
  TaskDecision,
  TestRecord,
} from '@/api/types'

export const NETWORK_MESSAGE = 'API QA Studio недоступен. Проверьте соединение и повторите.'
export const SERVER_MESSAGE = 'Внутренняя ошибка API QA Studio. Проверьте состояние объекта перед повтором.'

export class ApiRequestError extends Error {
  readonly status: number
  readonly code: string
  readonly retryable: boolean
  readonly retryAfter: number | null

  constructor(status: number, code: string, message: string, retryable = false, retryAfter: number | null = null) {
    super(message)
    this.name = 'ApiRequestError'
    this.status = status
    this.code = code
    this.retryable = retryable
    this.retryAfter = retryAfter
  }
}

const networkError = () => new ApiRequestError(0, 'network', NETWORK_MESSAGE, true)

export function asApiError(error: unknown): ApiRequestError {
  return error instanceof ApiRequestError ? error : networkError()
}

let unauthorizedHandler: (() => void) | null = null

export function onUnauthorized(handler: (() => void) | null) {
  unauthorizedHandler = handler
}

function parseRetryAfter(value: string | null): number | null {
  if (value === null || !/^\d+$/.test(value.trim())) return null
  return Number(value.trim())
}

export async function toError(response: Response): Promise<ApiRequestError> {
  let body: Partial<ApiError> = {}
  try {
    body = (await response.json()) as Partial<ApiError>
  } catch {
    body = {}
  }
  const code = typeof body.code === 'string' ? body.code : 'internal_error'
  const message = typeof body.message === 'string' && body.message ? body.message : SERVER_MESSAGE
  return new ApiRequestError(
    response.status,
    code,
    message,
    body.retryable === true,
    parseRetryAfter(response.headers.get('Retry-After')),
  )
}

export const apiUrl = (path: string) => import.meta.env.BASE_URL + path.slice(1)

export async function request(path: string, init: RequestInit = {}, guarded = true): Promise<Response> {
  const session = unauthorizedHandler
  let response: Response
  try {
    response = await fetch(apiUrl(path), { ...init, credentials: 'same-origin' })
  } catch (error) {
    if (init.signal?.aborted) throw error
    throw networkError()
  }
  if (response.ok) return response
  const error = await toError(response)
  if (guarded && error.status === 401 && (!session || session === unauthorizedHandler)) unauthorizedHandler?.()
  throw error
}

async function readJson<T>(response: Response): Promise<T> {
  try {
    return (await response.json()) as T
  } catch {
    throw networkError()
  }
}

async function getJson<T>(path: string): Promise<T> {
  return readJson<T>(await request(path, { headers: { Accept: 'application/json' } }))
}

async function postJson<T>(path: string, body: unknown, guarded = true): Promise<T> {
  const response = await request(
    path,
    {
      method: 'POST',
      headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    },
    guarded,
  )
  return readJson<T>(response)
}

const id = encodeURIComponent

export const me = () => getJson<Participant>('/api/me')

export const login = (body: SessionRequest) => postJson<Participant>('/api/session', body, false)

export async function logout(): Promise<void> {
  await request('/api/session', { method: 'DELETE' }, false)
}

export const getOverview = () => getJson<Overview>('/api/overview')

export const listTasks = () => getJson<Task[]>('/api/tasks')

export const getTask = (taskId: string) => getJson<Task>(`/api/tasks/${id(taskId)}`)

export const listPlans = (taskId: string) => getJson<Plan[]>(`/api/tasks/${id(taskId)}/plans`)

export const listRuns = (taskId?: string) =>
  getJson<Run[]>(taskId ? `/api/runs?task_id=${id(taskId)}` : '/api/runs')

export const getRun = (runId: string) => getJson<Run>(`/api/runs/${id(runId)}`)

export const getReport = (runId: string) => getJson<Report>(`/api/runs/${id(runId)}/report`)

export const getPreview = (runId: string) => getJson<Preview>(`/api/runs/${id(runId)}/publication-preview`)

export const listPublications = (taskId: string) => getJson<Publication[]>(`/api/tasks/${id(taskId)}/publications`)

export const confirmPublication = (runId: string, body: Keyed<ConfirmPublication>) =>
  postJson<Publication>(`/api/runs/${id(runId)}/publications`, body)

export const retryPublication = (publicationId: string, body: Keyed<RetryPublication>) =>
  postJson<Publication>(`/api/publications/${id(publicationId)}/retry`, body)

export const fileUrl = (runId: string, fileId: string) => `/api/runs/${id(runId)}/files/${id(fileId)}`

function attachmentName(header: string | null): string | null {
  const match = header ? /filename="?([^";]+)"?/i.exec(header) : null
  return match ? match[1] : null
}

export async function downloadFile(runId: string, fileId: string): Promise<{ blob: Blob; name: string | null }> {
  const response = await request(fileUrl(runId, fileId))
  try {
    return { blob: await response.blob(), name: attachmentName(response.headers.get('Content-Disposition')) }
  } catch {
    throw networkError()
  }
}

export const listTests = (taskId: string) => getJson<TestRecord[]>(`/api/tasks/${id(taskId)}/tests`)

export const listAgentRuns = (taskId: string) =>
  getJson<AgentRun[]>(`/api/tasks/${id(taskId)}/agent-runs`).catch((error: unknown) => {
    if (asApiError(error).status === 404) return []
    throw error
  })

export const testFileUrl =(testId: string) => `/api/tests/${id(testId)}/file`

export async function getTestFile(testId: string): Promise<{ bytes: ArrayBuffer; name: string | null }> {
  const response = await request(testFileUrl(testId))
  try {
    return { bytes: await response.arrayBuffer(), name: attachmentName(response.headers.get('Content-Disposition')) }
  } catch {
    throw networkError()
  }
}

export const createTask =(body: Keyed<CreateTask>) => postJson<Task>('/api/tasks', body)

export const decideTask = (taskId: string, body: Keyed<TaskDecision>) =>
  postJson<Task>(`/api/tasks/${id(taskId)}/decisions`, body)

export const repeatRun = (runId: string, body: Keyed<RepeatRun>) =>
  postJson<Run>(`/api/runs/${id(runId)}/repeat`, body)

export const cancelRun = (runId: string, body: Keyed<CancelRun>) =>
  postJson<Run>(`/api/runs/${id(runId)}/cancel`, body)
