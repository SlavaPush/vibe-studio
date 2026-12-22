import type {
  ApiError,
  CheckReport,
  Decision,
  FactorySessionRequest,
  MergeQueueState,
  Participant,
  ProdRelease,
  ProdReleaseRequest,
  ProdReleaseState,
  ReleaseCandidate,
  ReleaseDecisionRequest,
  ReleaseQueueState,
  Slots,
  Task,
  TaskCreate,
  TaskDecisionRequest,
} from '@/api/types'

export const NETWORK_MESSAGE = 'API фабрики недоступен. Проверьте соединение и повторите.'
export const SERVER_MESSAGE = 'Внутренняя ошибка API фабрики. Проверьте состояние объекта перед повтором.'
export const STALE_MESSAGE = 'Сеанс изменился, ответ не применён.'

export class ApiRequestError extends Error {
  readonly status: number
  readonly code: string
  readonly retryable: boolean
  readonly retryAfter: number | null

  constructor(
    status: number,
    code: string,
    message: string,
    retryable = false,
    retryAfter: number | null = null,
  ) {
    super(message)
    this.name = 'ApiRequestError'
    this.status = status
    this.code = code
    this.retryable = retryable
    this.retryAfter = retryAfter
  }
}

export type Run = <T>(operation: () => Promise<T>) => Promise<T>

export function asApiError(error: unknown): ApiRequestError {
  return error instanceof ApiRequestError ? error : new ApiRequestError(0, 'network', NETWORK_MESSAGE)
}

export function isStale(error: unknown): boolean {
  return error instanceof ApiRequestError && error.code === 'stale'
}

export function isUnauthorized(error: unknown): boolean {
  return error instanceof ApiRequestError && error.status === 401 && error.code !== 'invalid_credentials'
}

function parseRetryAfter(value: string | null): number | null {
  if (value === null || !/^\d+$/.test(value.trim())) return null
  return Number(value.trim())
}

async function toError(response: Response): Promise<ApiRequestError> {
  let body: Partial<ApiError> = {}
  try {
    body = (await response.json()) as Partial<ApiError>
  } catch {
    body = {}
  }
  const code = typeof body.code === 'string' ? body.code : 'internal_error'
  const serverText = response.status < 500 || (response.status === 503 && code === 'access_unavailable')
  const message = serverText && typeof body.message === 'string' ? body.message : SERVER_MESSAGE
  return new ApiRequestError(
    response.status,
    code,
    message,
    body.retryable === true,
    parseRetryAfter(response.headers.get('Retry-After')),
  )
}

export const apiUrl = (path: string) => import.meta.env.BASE_URL + path.slice(1)

async function request(path: string, init: RequestInit = {}): Promise<Response> {
  let response: Response
  try {
    response = await fetch(apiUrl(path), { ...init, credentials: 'same-origin' })
  } catch {
    throw new ApiRequestError(0, 'network', NETWORK_MESSAGE)
  }
  if (!response.ok) throw await toError(response)
  return response
}

async function readBody<T>(read: () => Promise<T>): Promise<T> {
  try {
    return await read()
  } catch {
    throw new ApiRequestError(0, 'network', NETWORK_MESSAGE)
  }
}

async function getJson<T>(path: string): Promise<T> {
  const response = await request(path, { headers: { Accept: 'application/json' } })
  return readBody(() => response.json() as Promise<T>)
}

async function postJson<T>(path: string, body: unknown): Promise<T> {
  const response = await request(path, {
    method: 'POST',
    headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  return readBody(() => response.json() as Promise<T>)
}

const taskPath = (id: string) => `/api/tasks/${encodeURIComponent(id)}`

export const me = () => getJson<Participant>('/api/me')

export const login = ({ login, password }: FactorySessionRequest) =>
  postJson<Participant>('/api/factory-session', { login, password })

export async function logout(): Promise<void> {
  await request('/api/factory-session', { method: 'DELETE' })
}

export const listTasks = () => getJson<Task[]>('/api/tasks')

export const getTask = (id: string) => getJson<Task>(taskPath(id))

export const createTask = (body: TaskCreate) => postJson<Task>('/api/tasks', body)

export async function taskDiff(id: string): Promise<string> {
  const response = await request(`${taskPath(id)}/diff`, { headers: { Accept: 'text/plain' } })
  return readBody(() => response.text())
}

export const taskChecks = (id: string) => getJson<CheckReport>(`${taskPath(id)}/checks`)

export const decideTask = (id: string, body: TaskDecisionRequest) =>
  postJson<Decision>(`${taskPath(id)}/decisions`, body)

export const listReleases = () => getJson<ReleaseCandidate[]>('/api/releases')

export const decideRelease = (id: string, body: ReleaseDecisionRequest) =>
  postJson<Decision>(`/api/releases/${encodeURIComponent(id)}/decisions`, body)

export const getReleaseQueue = () => getJson<ReleaseQueueState>('/api/release-queue')

export const getProdReleases = () => getJson<ProdReleaseState>('/api/prod-releases')

export const createProdRelease = (body: ProdReleaseRequest) => postJson<ProdRelease>('/api/prod-releases', body)

export const getMergeQueue =() => getJson<MergeQueueState>('/api/merge-queue')

export const getSlots =() => getJson<Slots>('/api/slots')
