import { useQueryClient } from '@tanstack/react-query'
import { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { Navigate, useLocation } from 'react-router-dom'

import { clearLearningCache, clearLegacyCache } from '../lib/api'
import { getSession, signOut } from '../lib/auth'
import type { Session } from '../lib/auth'
import { cancelSessionRequests, onAuthRequired } from '../lib/http'
import Login from '../pages/Login'

const Logout = createContext<() => Promise<void>>(async () => {})

function loginDestination(search: string): string {
  const next = new URLSearchParams(search).get('next')
  if (!next?.startsWith('/') || next.startsWith('//') || next.includes('\\')) return '/'
  const target = new URL(next, window.location.origin)
  if (target.origin !== window.location.origin || /^\/login\/?$/i.test(target.pathname)) return '/'
  return target.pathname + target.search + target.hash
}

export default function AuthGate({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient()
  const location = useLocation()
  const [session, setSession] = useState<Session | null>()
  const [verificationFailed, setVerificationFailed] = useState(false)
  const verification = useRef<AbortController | null>(null)
  const channel = useRef<BroadcastChannel | null>(null)

  const changeSession = useCallback((next: Session | null) => {
    verification.current?.abort()
    if (!next) {
      cancelSessionRequests()
      clearLearningCache()
      queryClient.clear()
    }
    setSession(next)
    setVerificationFailed(false)
  }, [queryClient])

  const verify = useCallback(async () => {
    verification.current?.abort()
    const request = new AbortController()
    verification.current = request
    setVerificationFailed(false)
    try {
      const next = await getSession(request.signal)
      if (!request.signal.aborted) changeSession(next)
    } catch {
      if (!request.signal.aborted) setVerificationFailed(true)
    }
  }, [changeSession])

  useEffect(() => {
    clearLegacyCache()
    const unsubscribe = onAuthRequired(() => changeSession(null))
    if (typeof BroadcastChannel !== 'undefined') {
      channel.current = new BroadcastChannel('er:session')
      channel.current.onmessage = ({ data }) => {
        if (data === 'logout') changeSession(null)
      }
    }
    const checkVisible = () => {
      if (document.visibilityState === 'visible') void verify()
    }
    const checkRestored = (event: PageTransitionEvent) => {
      if (event.persisted) void verify()
    }
    void verify()
    document.addEventListener('visibilitychange', checkVisible)
    window.addEventListener('online', checkVisible)
    window.addEventListener('pageshow', checkRestored)
    return () => {
      unsubscribe()
      verification.current?.abort()
      channel.current?.close()
      channel.current = null
      document.removeEventListener('visibilitychange', checkVisible)
      window.removeEventListener('online', checkVisible)
      window.removeEventListener('pageshow', checkRestored)
    }
  }, [changeSession, verify])

  const expiry = session?.expires_at
  useEffect(() => {
    if (!expiry) return
    const expire = () => {
      if (Date.now() >= expiry * 1000) changeSession(null)
    }
    const timer = window.setTimeout(expire, Math.max(0, expiry * 1000 - Date.now()))
    document.addEventListener('visibilitychange', expire)
    return () => {
      window.clearTimeout(timer)
      document.removeEventListener('visibilitychange', expire)
    }
  }, [changeSession, expiry])

  const logout = async () => {
    await signOut()
    changeSession(null)
    channel.current?.postMessage('logout')
  }

  if (session === undefined) {
    return (
      <main className="mx-auto max-w-sm px-6 py-24 text-center" aria-live="polite">
        {verificationFailed ? (
          <>
            <p className="mb-4">暂时无法验证登录状态，请检查网络连接。</p>
            <button type="button" className="er-btn" onClick={() => void verify()}>重新连接</button>
          </>
        ) : '正在验证登录状态…'}
      </main>
    )
  }
  if (location.pathname === '/login') {
    return session
      ? <Navigate to={loginDestination(location.search)} replace />
      : <Login onSuccess={changeSession} />
  }
  if (!session) {
    const next = location.pathname + location.search + location.hash
    return <Navigate to={`/login?${new URLSearchParams({ next })}`} replace />
  }
  return <Logout.Provider value={logout}>{children}</Logout.Provider>
}

export function LogoutButton() {
  const logout = useContext(Logout)
  const [pending, setPending] = useState(false)
  const [failed, setFailed] = useState(false)

  const handleLogout = async () => {
    setPending(true)
    setFailed(false)
    try {
      await logout()
    } catch {
      setFailed(true)
    } finally {
      setPending(false)
    }
  }

  return (
    <span className="shrink-0">
      <button type="button" className="er-btn" disabled={pending} onClick={() => void handleLogout()}>
        {pending ? '正在退出…' : '退出登录'}
      </button>
      {failed && <span role="alert" className="er-muted ml-2 text-xs">退出失败，请重试</span>}
    </span>
  )
}
