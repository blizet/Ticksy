// A small client for the Ticksy API: the same endpoints cli/conduence/client.py calls.
import type { EngineInterface } from 'claude-code'

export class ApiError extends Error {
  readonly status: number

  constructor(message: string, status = 0) {
    super(message)
    this.status = status
  }
}

export type Account = { token: string; userId?: string; handle?: string | null }

export type Api = {
  base: string
  token?: string
}

type Method = 'GET' | 'POST' | 'PATCH' | 'DELETE'

function query(params?: Record<string, string>): string {
  if (!params) return ''
  const parts = Object.entries(params)
    .filter(([, v]) => v !== '')
    .map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(v)}`)
  return parts.length ? `?${parts.join('&')}` : ''
}

function detailOf(data: unknown, status: number): string {
  if (data && typeof data === 'object' && 'detail' in data) {
    const detail = (data as { detail: unknown }).detail
    if (typeof detail === 'string') return detail
    if (Array.isArray(detail)) {
      return detail
        .map(d => (d && typeof d === 'object' && 'msg' in d ? String((d as { msg: unknown }).msg) : ''))
        .filter(Boolean)
        .join('; ')
    }
  }
  return `Request failed (${status})`
}

/** No request may hold the panel longer than this; the panel shows the failure and retries. */
export const REQUEST_TIMEOUT_MS = 15_000

export async function call<T = unknown>(
  $: EngineInterface,
  api: Api,
  method: Method,
  path: string,
  body?: unknown,
  params?: Record<string, string>,
): Promise<T> {
  const headers: Record<string, string> = { Accept: 'application/json' }
  if (api.token) headers.Authorization = `Bearer ${api.token}`
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  let res
  try {
    res = await $.http.fetch(`${api.base}${path}${query(params)}`, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      timeoutMs: REQUEST_TIMEOUT_MS,
    })
  } catch {
    throw new ApiError(`Can't reach the Ticksy API at ${api.base}.`)
  }
  let data: unknown = null
  try {
    data = res.text ? JSON.parse(res.text) : null
  } catch {
    data = null
  }
  if (!res.ok) throw new ApiError(detailOf(data, res.status), res.status)
  return data as T
}

export function errorText(err: unknown): string {
  if (err instanceof ApiError) return err.message
  if (err instanceof Error) return err.message
  return String(err)
}
