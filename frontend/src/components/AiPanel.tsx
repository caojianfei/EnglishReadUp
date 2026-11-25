import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import type { PointerEvent as ReactPointerEvent } from 'react'

import { PANEL_DEFAULT_W, clampPanelWidth } from '../lib/prefs'
import type { AiLog, AiPromptType, AiResponse } from '../lib/types'
import AiFollowUps from './AiFollowUps'
import AiResultView, { AI_LABEL, hasReading } from './AiResultView'

export type AiProgress = 'waiting' | 'thinking' | 'writing'

export interface AiRequest {
  type: AiPromptType
  text: string
  blockId: number | null
  context?: string
  highlightId: number | null
}

export default function AiPanel({
  request,
  response,
  loading,
  error,
  progress,
  logs,
  activeLogId,
  width,
  mobile,
  onWidth,
  onClose,
  restoreFocus,
  onLocate,
  onRetry,
  onOpenLog,
  onDeleteLog,
}: {
  request: AiRequest | null
  response: AiResponse | null
  loading: boolean
  error: string | null
  progress: AiProgress
  logs: AiLog[]
  activeLogId: number | null
  /** 面板宽度（px），来自阅读偏好 */
  width?: number
  mobile: boolean
  /** 拖完松手时回调一次，把宽度写回偏好（拖动中不回调，见 startResize） */
  onWidth?: (w: number) => void
  onClose: () => void
  restoreFocus: () => void
  onLocate?: () => void
  onRetry: () => void
  onOpenLog: (log: AiLog) => void
  onDeleteLog: (log: AiLog) => Promise<boolean>
}) {
  const [elapsed, setElapsed] = useState(0)
  const [copied, setCopied] = useState(false)
  const [historyOpen, setHistoryOpen] = useState(false)
  const [deleteFailed, setDeleteFailed] = useState(false)
  const dialogRef = useRef<HTMLDialogElement>(null)
  const closeRef = useRef<HTMLButtonElement>(null)
  const historyButtonRef = useRef<HTMLButtonElement>(null)
  const contentRef = useRef<HTMLDivElement>(null)
  const titleId = useId()
  const historyId = useId()
  const showHistory = mobile && historyOpen

  useLayoutEffect(() => {
    const dialog = dialogRef.current
    if (!dialog) return
    if (!mobile) {
      // Keep the desktop sidebar non-modal without moving focus off the article.
      dialog.setAttribute('open', '')
      return () => dialog.removeAttribute('open')
    }

    const root = document.documentElement
    const scrollY = window.scrollY
    const gutter = window.innerWidth - root.clientWidth
    root.style.setProperty('--er-ai-scroll-top', `${-scrollY}px`)
    root.style.setProperty('--er-ai-scroll-gutter', `${gutter}px`)
    root.classList.add('er-ai-modal-open')

    // The keyboard can resize or pan the visual viewport without resizing the page.
    const viewport = window.visualViewport
    let previousHeight = viewport?.height ?? 0
    const updateViewport = () => {
      if (!viewport) return
      dialog.style.setProperty('--er-ai-viewport-height', `${viewport.height}px`)
      dialog.style.setProperty('--er-ai-viewport-bottom', `${viewport.offsetTop + viewport.height}px`)
      const content = contentRef.current
      const active = document.activeElement
      if (viewport.height < previousHeight && content?.contains(active) && active instanceof HTMLTextAreaElement) {
        const bottom = active.getBoundingClientRect().bottom + 8
        const visibleBottom = content.getBoundingClientRect().bottom
        if (bottom > visibleBottom) content.scrollTop += bottom - visibleBottom
      }
      previousHeight = viewport.height
    }
    updateViewport()
    viewport?.addEventListener('resize', updateViewport)
    viewport?.addEventListener('scroll', updateViewport)
    dialog.showModal()
    closeRef.current?.focus({ preventScroll: true })

    return () => {
      viewport?.removeEventListener('resize', updateViewport)
      viewport?.removeEventListener('scroll', updateViewport)
      dialog.close()
      root.classList.remove('er-ai-modal-open')
      root.style.removeProperty('--er-ai-scroll-top')
      root.style.removeProperty('--er-ai-scroll-gutter')
      window.scrollTo({ top: scrollY, behavior: 'instant' })
      // The opener can be hidden until React finishes removing the panel.
      queueMicrotask(() => {
        if (!dialog.matches(':modal')) restoreFocus()
      })
    }
  }, [mobile, restoreFocus])

  const baseWidth = clampPanelWidth(width ?? PANEL_DEFAULT_W)
  const [dragW, setDragW] = useState<number | null>(null)
  const [resizing, setResizing] = useState(false)
  /** 按下时的指针横坐标与面板宽度，拖动全程用它算新宽度 */
  const dragRef = useRef<{ x: number; w: number } | null>(null)

  // 拖动期间指针会压到正文上，光标得由 body 统一接管，否则一抖一抖
  useEffect(() => {
    if (mobile || !resizing) return
    document.body.classList.add('er-resizing')
    return () => document.body.classList.remove('er-resizing')
  }, [mobile, resizing])

  useLayoutEffect(() => {
    if (!mobile) return
    dragRef.current = null
    setDragW(null)
    setResizing(false)
  }, [mobile])

  /**
   * 拖动中只改**本组件**的宽度，全程不碰偏好。
   *
   * 两个原因：偏好每变一次就往 localStorage 写一次，拖一趟要写几百次；更要紧的是
   * 偏好在 App 里，改它会让整个阅读页（几百个高亮节点）跟着重渲染，手感发涩。
   * 松手时才算落定，一次性交给 `onWidth`。
   */
  const startResize = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (mobile || !onWidth || e.button !== 0) return
    e.preventDefault()
    // 指针捕获：拖到面板外面、甚至窗口外面，move/up 也照样回到这里
    e.currentTarget.setPointerCapture(e.pointerId)
    dragRef.current = { x: e.clientX, w: dialogRef.current?.offsetWidth ?? baseWidth }
    setResizing(true)
  }

  const moveResize = (e: ReactPointerEvent<HTMLDivElement>) => {
    const start = dragRef.current
    if (!start) return
    // 面板贴右边：指针往左 = 变宽
    setDragW(clampPanelWidth(start.w + (start.x - e.clientX)))
  }

  const endResize = (e: ReactPointerEvent<HTMLDivElement>) => {
    const start = dragRef.current
    if (!start) return
    dragRef.current = null
    setResizing(false)
    setDragW(null)
    if (e.currentTarget.hasPointerCapture(e.pointerId)) {
      e.currentTarget.releasePointerCapture(e.pointerId)
    }
    const next = clampPanelWidth(start.w + (start.x - e.clientX))
    if (next !== start.w) onWidth?.(next)
  }

  useEffect(() => {
    if (!loading) {
      setElapsed(0)
      return
    }
    const t0 = Date.now()
    const timer = window.setInterval(() => setElapsed(Date.now() - t0), 200)
    return () => window.clearInterval(timer)
  }, [loading])

  useEffect(() => {
    setCopied(false)
  }, [response])

  useLayoutEffect(() => {
    if (mobile && !showHistory && contentRef.current) contentRef.current.scrollTop = 0
  }, [mobile, showHistory, request])

  const type = request?.type ?? 'explain'
  const oldExplain = response?.prompt_type === 'explain' && !hasReading(response.result)
  const logId = !loading && !error && response?.prompt_type === 'explain' ? response.ai_log_id : null

  const copy = () => {
    const text =
      response && typeof response.result === 'object' && response.result
        ? JSON.stringify(response.result, null, 2)
        : ''
    if (!text) return
    void navigator.clipboard?.writeText(text).then(
      () => {
        setCopied(true)
        window.setTimeout(() => setCopied(false), 1600)
      },
      () => undefined,
    )
  }

  return (
    <dialog
      ref={dialogRef}
      className="er-ai-dialog er-aside"
      data-mobile={mobile ? '' : undefined}
      style={{ width: mobile ? undefined : dragW ?? baseWidth }}
      aria-labelledby={titleId}
      data-testid="ai-panel"
      onCancel={(event) => {
        event.preventDefault()
        onClose()
      }}
      onClick={(event) => {
        if (!mobile || event.target !== event.currentTarget) return
        const { top, right, bottom, left } = event.currentTarget.getBoundingClientRect()
        if (event.clientY < top || event.clientY > bottom || event.clientX < left || event.clientX > right) {
          onClose()
        }
      }}
    >
      {/* 左边缘拖拽条：跨在 border-left 上（左右各 4px），整条高度都能抓。
          双击复位 —— 拖窄了想一键还原时，不必再对准那个像素慢慢拉。 */}
      <div
        className="er-panel-resizer"
        data-drag={resizing ? '1' : undefined}
        data-testid="panel-resizer"
        role="separator"
        aria-orientation="vertical"
        aria-label="拖动调整面板宽度"
        title="拖动调整宽度（双击复位）"
        onPointerDown={startResize}
        onPointerMove={moveResize}
        onPointerUp={endResize}
        onPointerCancel={endResize}
        onDoubleClick={() => onWidth?.(PANEL_DEFAULT_W)}
      />

      {/* 头部 */}
      <div className="flex shrink-0 items-start justify-between gap-2 px-3.5 py-3" style={{ borderBottom: '1px solid var(--rule)' }}>
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2">
            <span id={titleId} className="text-sm font-semibold">{showHistory ? '本篇解析记录' : AI_LABEL[type]}</span>
            {response && !showHistory ? (
              <span
                className="rounded px-1.5 py-0.5 text-[10px]"
                style={{ background: 'var(--code-bg)', color: 'var(--ink-faint)' }}
                data-testid="ai-source-badge"
                data-source={response.source}
                title={response.source === 'cache' ? '命中历史结果，未重复调用模型' : '本次调用模型生成'}
              >
                {response.source === 'cache' ? '缓存' : `${(response.latency_ms / 1000).toFixed(1)}s`}
              </span>
            ) : null}
          </div>
          {!mobile && request?.text ? (
            <p className="mt-1 line-clamp-2 text-[11px] leading-snug" style={{ color: 'var(--ink-faint)' }}>
              {request.text.length > 90 ? `${request.text.slice(0, 90)}…` : request.text}
            </p>
          ) : null}
        </div>
        <div className="flex flex-wrap items-center justify-end gap-1">
          {mobile ? (
            <button
              ref={historyButtonRef}
              type="button"
              className="er-btn er-ai-sheet-button"
              aria-controls={historyId}
              aria-expanded={showHistory}
              onClick={() => setHistoryOpen(!showHistory)}
            >
              {showHistory ? '返回解析' : `记录（${logs.length}）`}
            </button>
          ) : null}
          {!mobile && response ? (
            <button type="button" className="er-btn !px-2 !py-1 !text-[11px]" onClick={copy}>
              {copied ? '已复制' : '复制'}
            </button>
          ) : null}
          <button
            ref={closeRef}
            type="button"
            className="er-ai-sheet-close shrink-0 rounded px-1.5 text-sm leading-6 transition-opacity hover:opacity-60"
            style={{ color: 'var(--ink-faint)' }}
            onClick={onClose}
            title="关闭面板"
            aria-label="关闭面板"
          >
            ✕
          </button>
        </div>
      </div>

      {/* 主体 */}
      <div ref={contentRef} hidden={showHistory} className="er-ai-content min-h-0 flex-1 overflow-auto px-3.5 py-3">
        {mobile && (onLocate || response) ? (
          <div className="mb-3 flex flex-wrap gap-2">
            {onLocate ? <button type="button" className="er-btn er-ai-sheet-button" onClick={onLocate}>回到原文</button> : null}
            {response ? <button type="button" className="er-btn er-ai-sheet-button" onClick={copy}>{copied ? '已复制' : '复制'}</button> : null}
          </div>
        ) : null}
        {mobile && request?.text && (loading || error || !response) ? (
          <p className="mb-3 text-sm wrap-break-word" style={{ color: 'var(--ink-soft)' }}>{request.text}</p>
        ) : null}
        {loading ? (
          <div className="flex flex-col py-2" role="status" data-testid="ai-progress" data-state={progress}>
            <div className="flex items-center gap-2">
              <div
                className="h-4 w-4 shrink-0 animate-spin rounded-full"
                style={{ border: '2px solid var(--rule)', borderTopColor: 'var(--link)' }}
                aria-hidden="true"
              />
              <p className="text-sm" style={{ color: 'var(--ink-soft)' }}>
                {progress === 'writing' ? '正在整理原文讲解…' : '正在理解原文和上下文…'}
              </p>
              <p className="ml-auto text-[11px]" style={{ color: 'var(--ink-faint)' }} aria-hidden="true">
                {(elapsed / 1000).toFixed(1)}s
              </p>
            </div>
          </div>
        ) : null}

        {!loading && error ? (
          <div className="py-6 text-center">
            <p className="text-sm" style={{ color: 'var(--ink)' }}>
              {error}
            </p>
            {/* 只有【解析】能重跑：历史里的 dict 记录已经无处可跑（划词不再经模型），
                给一个必然失败的重试按钮不如不给。 */}
            {type === 'explain' ? (
              <button type="button" className="er-btn mt-3 !px-3 !py-1 !text-xs" onClick={onRetry}>
                重试
              </button>
            ) : null}
          </div>
        ) : null}

        {!loading && !error && response ? (
          <>
            <AiResultView key={response.ai_log_id} type={response.prompt_type} result={response.result} />
            {oldExplain ? (
              <button type="button" className="er-btn mt-3 !px-3 !py-1 !text-xs" onClick={onRetry}>
                用新版解析
              </button>
            ) : null}
            {/* 语法要点是自动入册的 —— 不告诉用户的话，「语法清单里凭多出一条」 */}
            {response.enrolled?.points ? (
              <p
                className="mt-3 text-[11px]"
                style={{ color: 'var(--ink-faint)' }}
                data-testid="enrolled-points"
              >
                {response.enrolled.points} 条语法要点已收入本篇清单
              </p>
            ) : null}
            {response.warnings.length ? (
              <p className="mt-3 text-[11px]" style={{ color: 'var(--ink-faint)' }}>
                {response.warnings.join('；')}
              </p>
            ) : null}
          </>
        ) : null}

        {logId != null ? <AiFollowUps key={logId} logId={logId} /> : null}

        {!loading && !error && !response && request?.text ? (
          <button type="button" className="er-btn !px-3 !py-1 !text-xs" onClick={onRetry}>解析选区</button>
        ) : null}

        {!loading && !error && !response && !request?.text ? (
          <p className="py-6 text-center text-sm" style={{ color: 'var(--ink-faint)' }}>
            在正文里选中一段，点【解析】。
            <br />
            划中的
            <span style={{ color: 'var(--ink-soft)' }}>单词</span>
            不出现在这里 —— 它会直接弹出词卡（本地词典，即时）。
          </p>
        ) : null}
      </div>

      {/* 历史痕迹：需求 5「AI 协助过的内容全部可检索」的入口 */}
      <div id={historyId} hidden={mobile && !showHistory} className="er-ai-history">
        <div hidden={mobile} className="flex items-center justify-between px-3.5 py-2">
          <span className="text-[11px] font-semibold uppercase tracking-wide" style={{ color: 'var(--ink-faint)' }}>
            本篇解析记录
          </span>
          <span className="text-[11px]" style={{ color: 'var(--ink-faint)' }}>
            {logs.length}
          </span>
        </div>
        <div className="er-ai-history-list overflow-auto px-2 pb-2">
          {mobile && deleteFailed ? (
            <p role="alert" className="px-1.5 py-2 text-xs">删除失败，请稍后重试</p>
          ) : null}
          {logs.length === 0 ? (
            <p className="px-1.5 pb-2 text-[11px]" style={{ color: 'var(--ink-faint)' }}>
              还没有记录。
            </p>
          ) : (
            logs.map((log) => (
              <div key={log.id} className="er-del-host" data-log-id={log.id}>
                <button
                  type="button"
                  className="er-log-item"
                  data-on={log.id === activeLogId ? '1' : undefined}
                  onClick={() => {
                    if (mobile) {
                      setHistoryOpen(false)
                      historyButtonRef.current?.focus({ preventScroll: true })
                    }
                    onOpenLog(log)
                  }}
                >
                  <span className="mr-1.5 font-medium" style={{ color: 'var(--link)' }}>
                    {AI_LABEL[log.prompt_type] ?? log.prompt_type}
                  </span>
                  <span className="text-[10px]" style={{ color: 'var(--ink-faint)' }}>
                    {log.source === 'cache' ? '缓存' : '生成'} · #{log.id}
                  </span>
                  <span className="mt-0.5 block truncate">{(log.selection_text ?? log.input_text).replace(/\s+/g, ' ').slice(0, 46)}</span>
                </button>
                {/* 解析有误操作（选长了、选错了）时留一个删除口，悬停才亮出来 */}
                <button
                  type="button"
                  className="er-log-del"
                  title="删除这条记录"
                  aria-label="删除这条记录"
                  data-testid="ai-log-delete"
                  onClick={() => {
                    if (mobile) historyButtonRef.current?.focus({ preventScroll: true })
                    setDeleteFailed(false)
                    void onDeleteLog(log).then((deleted) => {
                      if (!deleted) setDeleteFailed(true)
                    })
                  }}
                >
                  ✕
                </button>
              </div>
            ))
          )}
        </div>
      </div>
    </dialog>
  )
}
