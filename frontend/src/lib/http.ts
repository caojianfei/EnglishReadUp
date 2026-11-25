export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message)
    this.name = 'ApiError'
  }
}

let sessionRequests = new AbortController()
const authListeners = new Set<() => void>()

export function onAuthRequired(cb: () => void): () => void {
  authListeners.add(cb)
  return () => authListeners.delete(cb)
}

export function cancelSessionRequests(): void {
  sessionRequests.abort()
  sessionRequests = new AbortController()
}

export async function apiFetch(url: string, init: RequestInit = {}): Promise<Response> {
  const current = sessionRequests
  const headers = new Headers(init.headers)
  headers.set('X-EnglishReadUp-Request', '1')
  const response = await fetch(url, { ...init, cache: 'no-store', headers, signal: current.signal })
  if (
    current === sessionRequests &&
    response.status === 401 &&
    response.headers.get('X-Auth-Required') === '1'
  ) {
    authListeners.forEach((cb) => cb())
  }
  return response
}
