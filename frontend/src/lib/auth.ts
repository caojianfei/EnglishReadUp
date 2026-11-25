import { ApiError } from './http'

export interface Session {
  expires_at: number
}

export interface Captcha {
  id: string
  image: string
}

export class LoginError extends ApiError {
  constructor(status: number, body: string, readonly retryAfter: number) {
    super(status, body)
  }
}

export async function getSession(signal?: AbortSignal): Promise<Session | null> {
  const res = await fetch('/api/auth/session', { cache: 'no-store', signal })
  if (res.status === 401 && res.headers.get('X-Auth-Required') === '1') return null
  if (!res.ok) throw new ApiError(res.status, await res.text())
  return res.json()
}

async function postAuth(path: string, body?: object, signal?: AbortSignal): Promise<Response> {
  const res = await fetch(`/api/auth/${path}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
    signal,
  })
  if (!res.ok) {
    throw new LoginError(res.status, await res.text(), Number(res.headers.get('Retry-After')) || 0)
  }
  return res
}

export async function getCaptcha(signal?: AbortSignal): Promise<Captcha> {
  const res = await postAuth('captcha', undefined, signal)
  return res.json()
}

export async function signIn(
  username: string,
  password: string,
  captchaId: string,
  captcha: string,
): Promise<Session> {
  const res = await postAuth('login', { username, password, captcha_id: captchaId, captcha })
  return res.json()
}

export async function signOut(): Promise<void> {
  await postAuth('logout')
}
