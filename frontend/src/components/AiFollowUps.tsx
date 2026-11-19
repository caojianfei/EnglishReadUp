import { useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'

import { api, errorText } from '../lib/api'
import { streamFollowUp } from '../lib/stream'
import type { FollowUpHistory } from '../lib/types'

export default function AiFollowUps({ logId }: { logId: number }) {
  const qc = useQueryClient()
  const queryKey = ['aiFollowUps', logId] as const
  const history = useQuery({
    queryKey,
    queryFn: () => api.aiFollowUps(logId),
    staleTime: 0,
    refetchInterval: (query) => query.state.data?.pending ? 1000 : false,
  })
  const [draft, setDraft] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const submitting = useRef(false)
  const submission = useRef<string | null>(null)
  const answering = busy || history.data?.pending === true

  const submit = async () => {
    const question = draft.trim()
    if (!question || !history.data || answering || submitting.current) return
    submitting.current = true
    setBusy(true)
    setError(null)
    // getRandomValues 也适用于经 HTTP 访问的自托管阅读器。
    const requestId = submission.current ?? Array.from(
      crypto.getRandomValues(new Uint8Array(16)), (byte) => byte.toString(16).padStart(2, '0'),
    ).join('')
    submission.current = requestId

    try {
      await streamFollowUp(logId, {
        question,
        request_id: requestId,
        after_log_id: history.data.items.at(-1)?.id ?? null,
      }, {
        onDone: (turn) => {
          qc.setQueryData<FollowUpHistory>(queryKey, (old) => {
            const items = old?.items ?? []
            return {
              items: items.some((entry) => entry.id === turn.id)
                ? items : [...items, turn].sort((a, b) => a.id - b.id),
              pending: false,
            }
          })
          submission.current = null
          setDraft('')
          void qc.invalidateQueries({ queryKey })
        },
        onError: (status, detail) => {
          setError(detail)
          if (status === 409 || status === 0) void qc.invalidateQueries({ queryKey })
        },
      })
    } catch (e) {
      setError(errorText(e))
      void qc.invalidateQueries({ queryKey })
    } finally {
      submitting.current = false
      setBusy(false)
    }
  }

  return (
    <section className="mt-5 space-y-3 border-t pt-3" style={{ borderColor: 'var(--rule)' }}
      aria-label="围绕原文追问" data-testid="ai-follow-ups">
      <h3 className="text-sm font-semibold">追问</h3>
      {history.isPending ? <p role="status" className="text-xs er-muted">正在读取问答…</p> : null}
      {history.isError ? (
        <p className="text-xs">
          <span role="alert">{errorText(history.error)}</span>
          <button type="button" className="er-btn ml-2 !px-2 !py-1" onClick={() => void history.refetch()}>
            重新加载问答
          </button>
        </p>
      ) : null}
      {history.data?.items.map((turn) => (
        <div key={turn.id} className="space-y-1.5 text-sm leading-relaxed" data-testid="ai-follow-up-turn">
          <p className="whitespace-pre-wrap rounded-md px-2.5 py-1.5 font-medium"
            style={{ background: 'var(--code-bg)' }}>{turn.question}</p>
          <p className="whitespace-pre-wrap break-words">{turn.answer}</p>
        </div>
      ))}
      <form className="space-y-2" onSubmit={(e) => { e.preventDefault(); void submit() }}>
        <textarea
          aria-label="围绕原文追问"
          className="w-full resize-y rounded-md border bg-transparent px-2.5 py-2 text-sm"
          style={{ borderColor: 'var(--rule)' }}
          rows={2}
          maxLength={500}
          value={draft}
          disabled={busy}
          placeholder="例如：这部分修饰谁？换成普通语序怎么写？"
          onChange={(e) => {
            submission.current = null
            setError(null)
            setDraft(e.target.value)
          }}
        />
        <div className="flex items-center justify-between gap-2">
          {answering ? <span role="status" className="text-xs er-muted">正在回答…</span> : null}
          <button type="submit" className="er-btn ml-auto !px-3 !py-1 !text-xs"
            disabled={!draft.trim() || answering || !history.data}>
            {error ? '重试' : '发送'}
          </button>
        </div>
        {error ? <p role="alert" className="text-xs leading-relaxed">{error}</p> : null}
      </form>
    </section>
  )
}
