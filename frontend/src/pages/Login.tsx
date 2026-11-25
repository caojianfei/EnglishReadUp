import { useCallback, useEffect, useState } from 'react'
import type { FormEvent } from 'react'

import { errorText } from '../lib/api'
import { getCaptcha, LoginError, signIn } from '../lib/auth'
import type { Captcha, Session } from '../lib/auth'

const inputClass = 'w-full rounded-md border border-[var(--rule)] bg-[var(--panel)] px-3 py-2 text-sm'

export default function Login({ onSuccess }: { onSuccess: (session: Session) => void }) {
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [answer, setAnswer] = useState('')
  const [challenge, setChallenge] = useState<Captcha | null>(null)
  const [loadingCaptcha, setLoadingCaptcha] = useState(false)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const [lockedUntil, setLockedUntil] = useState(0)
  const [remaining, setRemaining] = useState(0)
  const locked = lockedUntil > 0

  const loadCaptcha = useCallback(async (signal?: AbortSignal) => {
    setChallenge(null)
    setAnswer('')
    setLoadingCaptcha(true)
    try {
      const next = await getCaptcha(signal)
      if (!signal?.aborted) setChallenge(next)
    } catch (err) {
      if (!signal?.aborted) setError(errorText(err))
    } finally {
      if (!signal?.aborted) setLoadingCaptcha(false)
    }
  }, [])

  useEffect(() => {
    if (locked) return
    const controller = new AbortController()
    void loadCaptcha(controller.signal)
    return () => controller.abort()
  }, [loadCaptcha, locked])

  useEffect(() => {
    if (!lockedUntil) return
    const update = () => {
      const seconds = Math.max(0, Math.ceil((lockedUntil - Date.now()) / 1000))
      setRemaining(seconds)
      if (seconds === 0) setLockedUntil(0)
    }
    update()
    const timer = window.setInterval(update, 1000)
    return () => window.clearInterval(timer)
  }, [lockedUntil])

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!challenge || pending || locked) return
    setPending(true)
    setError('')
    try {
      onSuccess(await signIn(username, password, challenge.id, answer))
    } catch (err) {
      setPassword('')
      if (err instanceof LoginError && err.status === 429 && err.retryAfter > 0) {
        setRemaining(err.retryAfter)
        setLockedUntil(Date.now() + err.retryAfter * 1000)
        setChallenge(null)
        setAnswer('')
      } else {
        setError(errorText(err))
        await loadCaptcha()
      }
    } finally {
      setPending(false)
    }
  }

  const minutes = Math.floor(remaining / 60)
  const seconds = String(remaining % 60).padStart(2, '0')

  return (
    <main className="mx-auto flex min-h-screen max-w-md items-center px-5 py-10">
      <form
        className="w-full space-y-5 rounded-xl border border-[var(--rule)] bg-[var(--paper)] p-6 sm:p-8"
        onSubmit={(event) => void submit(event)}
      >
        <div>
          <p className="er-muted text-sm">EnglishReadUp</p>
          <h1 className="mt-1 text-2xl font-semibold">登录</h1>
        </div>
        <label className="block space-y-1.5 text-sm">
          <span>账号</span>
          <input className={inputClass} name="username" autoComplete="username" required
            maxLength={128} value={username} onChange={(event) => setUsername(event.target.value)} />
        </label>
        <label className="block space-y-1.5 text-sm">
          <span>密码</span>
          <input className={inputClass} name="password" autoComplete="current-password" type="password"
            required maxLength={1024} value={password} onChange={(event) => setPassword(event.target.value)} />
        </label>
        <div className="space-y-1.5">
          <label htmlFor="login-captcha" className="block text-sm">验证码</label>
          <div className="flex items-center gap-2">
            <input className={`min-w-0 flex-1 ${inputClass}`} id="login-captcha" name="captcha"
              autoComplete="off" spellCheck={false} required maxLength={5}
              value={answer} onChange={(event) => setAnswer(event.target.value)} />
            <button
              type="button"
              className="er-btn shrink-0"
              aria-label="更换验证码"
              title="更换验证码"
              disabled={loadingCaptcha || pending || locked}
              onClick={() => { setError(''); void loadCaptcha() }}
            >
              {challenge
                ? <img src={challenge.image} alt="图片验证码" width={123} height={39} />
                : loadingCaptcha ? '加载中…' : '更换验证码'}
            </button>
          </div>
        </div>
        {locked ? (
          <p role="status" className="text-sm">账号已锁定，请在 {minutes}:{seconds} 后重试。</p>
        ) : error && <p role="alert" className="text-sm text-red-700 dark:text-red-300">{error}</p>}
        <button type="submit" className="er-btn w-full" disabled={!challenge || pending || locked}>
          {pending ? '正在登录…' : '登录'}
        </button>
      </form>
    </main>
  )
}
