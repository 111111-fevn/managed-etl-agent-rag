export interface Identity {
  id: string
  username: string
  display_name: string
  department_id: string | null
  role_ids: string[]
  permissions: string[]
  enabled: boolean
  authz_revision: number
}

export interface LoginResult {
  access_token: string
  token_type: 'bearer'
  expires_at: string
  user: Identity
}

let token = sessionStorage.getItem('knowledge-platform-token')
let onUnauthorized: () => void = () => {}
let onForbidden: () => void = () => {}

export function setForbiddenHandler(handler: () => void) {
  onForbidden = handler
}

export function setUnauthorizedHandler(handler: () => void) {
  onUnauthorized = handler
}

export function setToken(value: string | null) {
  token = value
  if (value) sessionStorage.setItem('knowledge-platform-token', value)
  else sessionStorage.removeItem('knowledge-platform-token')
}

export function hasToken() {
  return token !== null
}

export class ApiError extends Error {
  constructor(public status: number, message: string, public requestId?: string) {
    super(message)
  }
}

export async function authenticatedFetch(path: string, options: RequestInit = {}): Promise<Response> {
  const headers = new Headers(options.headers)
  if (token) headers.set('Authorization', `Bearer ${token}`)
  if (options.body && !(options.body instanceof FormData)) headers.set('Content-Type', 'application/json')
  const response = await fetch(`/api${path}`, { ...options, headers })
  if (!response.ok) {
    const error = await response.json().catch(() => ({ detail: '请求失败' }))
    if (response.status === 401 && path !== '/auth/login') {
      setToken(null)
      onUnauthorized()
    }
    if (response.status === 403 && path !== '/auth/me') onForbidden()
    throw new ApiError(response.status, error.detail || '请求失败', error.request_id)
  }
  return response
}

export async function api<T>(path: string, options: RequestInit = {}): Promise<T> {
  const response = await authenticatedFetch(path, options)
  return response.status === 204 ? undefined as T : response.json()
}
