"""选段解析、连续追问和历史记录。"""

from __future__ import annotations

import asyncio
import json
import logging
import queue
import threading
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse

from ..schemas import AiLogList, AiResultOut, AiStreamIn, FollowUpHistoryOut, FollowUpIn, SegmentIn
from ..services import ai, highlights, ingest, llm

log = logging.getLogger("english.api.ai")

router = APIRouter(prefix="/api/ai", tags=["ai"])

# 心跳间隔。explain 冷启动能跑 10~20 秒，中间任何一层（代理、杀软、浏览器）
# 看到长时间没有字节流过都可能把连接掐掉。发一个 SSE 注释帧成本极低。
_HEARTBEAT_S = 12.0


def _auto_context(
    article_id: int, block_id: int, text: str, highlight: dict | None,
) -> str:
    blocks = [b for b in ingest.get_blocks(article_id) if b["text"] and b["type"] != "image"]
    idx = next((i for i, b in enumerate(blocks) if b["id"] == block_id), None)
    if idx is None:
        # 重抓后，旧高亮仍可能指向已经归档的段落。
        old = next((b for b in ingest.get_blocks(article_id, include_stale=True)
                    if b["id"] == block_id and b["text"]), None)
        if old is None:
            return ""
        idx = next((i for i, b in enumerate(blocks) if b["order_index"] >= old["order_index"]),
                   len(blocks))
        blocks.insert(idx, old)

    block_text = blocks[idx]["text"]
    text = text.strip()
    start = end = -1
    if highlight is not None:
        first, last = highlight["start_offset"], highlight["end_offset"]
        if block_text[first:last].strip() == text:
            start, end = first, last
    if start < 0 and text:
        first = block_text.find(text)
        if first >= 0 and block_text.find(text, first + 1) < 0:
            start, end = first, first + len(text)

    # 各自优先保留选区所在块紧邻的文字，然后补相邻块。
    before = [b["text"] for b in blocks[max(0, idx - 2):idx]]
    after = [b["text"] for b in blocks[idx + 1:idx + 3]]
    if start >= 0:
        before.append(block_text[:start])
        after.insert(0, block_text[end:])
    budget = (ai.MAX_CONTEXT_CHARS - len("选区之前：\n\n选区之后：\n")) // 2
    left = "\n".join(t.strip() for t in before if t.strip())[-budget:]
    right = "\n".join(t.strip() for t in after if t.strip())[:budget]
    return f"选区之前：\n{left}\n选区之后：\n{right}" if left or right else ""


def _guard(article_id: int, highlight_id: int | None) -> dict | None:
    if ingest.get_article(article_id) is None:
        raise HTTPException(status_code=404, detail="文章不存在")
    if highlight_id is None:
        return None
    highlight = highlights.get_highlight(highlight_id)
    if highlight is None or highlight["article_id"] != article_id:
        raise HTTPException(status_code=404, detail="痕迹不存在")
    return highlight


def _run(kind: str, **kwargs) -> AiResultOut:
    try:
        data = ai.run(kind, **kwargs)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except llm.LLMError as e:
        # 上游不可用：502 而不是 500，前端据此提示「AI 暂时不可用，可稍后重试」
        raise HTTPException(status_code=502, detail=f"AI 调用失败：{e}") from e
    return AiResultOut(**data)


def _segment_args(payload: SegmentIn) -> dict:
    highlight = _guard(payload.article_id, payload.highlight_id)
    block_id = highlight["block_id"] if highlight else payload.block_id
    context = payload.context
    if not context and block_id is not None:
        context = _auto_context(payload.article_id, block_id, payload.text, highlight)
    return dict(article_id=payload.article_id, text=payload.text, context=context,
                highlight_id=payload.highlight_id, force=payload.force)


@router.post("/explain", response_model=AiResultOut)
def explain(payload: SegmentIn) -> AiResultOut:
    return _run("explain", **_segment_args(payload))


# ---------------------------------------------------------------- 流式（M5）

def _frame(event: str, data: Any) -> str:
    """拼一个 SSE 帧。

    `ensure_ascii=False` + json.dumps 是关键：模型输出里必然有换行，
    而 SSE 的帧分隔就是空行 —— 直接塞原文会把一个帧劈成好几个，
    前端收到的 JSON 全是半截。json.dumps 会把换行转义成 `\\n`，
    于是「任何字符串都装得进一行 data:」这件事由序列化层保证，不靠内容自觉。
    """
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


_SENTINEL = object()


def _stream(kind: str, run: Callable) -> StreamingResponse:
    """将同步模型任务的增量、重试和最终结果交给 SSE。"""
    events: queue.Queue = queue.Queue()

    def work() -> None:
        try:
            data = run(
                on_delta=lambda piece: events.put({"type": "delta", "text": piece}),
                on_retry=lambda: events.put({"type": "reset"}),
            )
            events.put({"type": "done", "data": data})
        except ai.FollowUpError as e:
            events.put({"type": "error", "status": e.status, "detail": str(e)})
        except ValueError as e:
            events.put({"type": "error", "status": 422, "detail": str(e)})
        except llm.LLMError as e:
            events.put({"type": "error", "status": 502, "detail": f"AI 调用失败：{e}"})
        except Exception as e:  # noqa: BLE001 —— 流已经开始，只能用 error 帧收尾
            log.exception("流式 AI 调用异常")
            events.put(
                {"type": "error", "status": 500, "detail": f"{type(e).__name__}: {e}"[:300]}
            )
        finally:
            events.put(_SENTINEL)

    threading.Thread(target=work, name=f"ai-stream-{kind}", daemon=True).start()

    async def frames():
        yield _frame("open", {"kind": kind, "prompt_version": ai.PROMPT_VERSION})
        loop = asyncio.get_running_loop()
        while True:
            try:
                item = await loop.run_in_executor(None, events.get, True, _HEARTBEAT_S)
            except queue.Empty:
                yield ": ping\n\n"      # SSE 注释帧：不触发任何事件，只为了让字节流动
                continue
            if item is _SENTINEL:
                break
            typ = item["type"]
            if typ == "delta":
                yield _frame("delta", {"text": item["text"]})
            elif typ == "reset":
                yield _frame("reset", {"reason": "上游重试，请清空增量"})
            elif typ == "done":
                yield _frame("done", item["data"])
            else:
                yield _frame("error", {"status": item["status"], "detail": item["detail"]})

    return StreamingResponse(
        frames(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            # 有反代在前面时禁掉缓冲，否则流会被攒成一大块再吐，等于没流
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/stream")
def stream(payload: AiStreamIn) -> StreamingResponse:
    if payload.kind not in ai.PROMPTS:
        raise HTTPException(status_code=422, detail=f"未知的任务类型：{payload.kind}")
    args = _segment_args(payload)
    return _stream(payload.kind, lambda **callbacks: ai.run(payload.kind, **args, **callbacks))


@router.get("/logs/{log_id}/follow-ups", response_model=FollowUpHistoryOut)
def follow_ups(log_id: int) -> dict:
    try:
        return ai.follow_up_history(log_id)
    except ai.FollowUpError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from e


@router.post("/logs/{log_id}/follow-ups")
def follow_up(log_id: int, payload: FollowUpIn) -> StreamingResponse:
    return _stream("follow_up", lambda **callbacks: ai.ask_follow_up(
        log_id, payload.question, str(payload.request_id), payload.after_log_id, **callbacks,
    ))


@router.get("/stats")
def stats() -> dict:
    """调用量 / 缓存命中 / token 消耗。调 prompt 或排查缓存问题时看这个。"""
    return ai.stats()


@router.get("/health")
def health() -> dict:
    """探一次真实请求，确认 key 与模型名都可用。"""
    return {
        "model": llm.model_name(),
        "prompt_version": ai.PROMPT_VERSION,
        "ping": llm.ping(),
    }


@router.get("/logs", response_model=AiLogList)
def all_logs(
    article_id: int | None = Query(None),
    highlight_id: int | None = Query(None),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> AiLogList:
    data = ai.list_logs(
        article_id=article_id, highlight_id=highlight_id, limit=limit, offset=offset
    )
    return AiLogList(total=data["total"], items=data["items"])


@router.delete("/logs/{log_id}")
def delete_log(log_id: int, with_highlight: bool = Query(False)) -> dict:
    """删除一条解析记录。

    「划词即翻译」意味着误操作天生无法避免（手一抖划中一个词就会调一次、
    落一条记录），这条路径给它一个清理口。删的是**这一次 AI 调用**：
    生词本条目不受影响 —— 想撤销的是那次查询，不是那个词。

    `with_highlight=1`（阅读页面板用）时，若这处划线不再被任何其他记录引用，
    连它一并删掉：记录删光后它只是一处没有解释的孤痕（还占着清单的统计）。
    同一高亮还挂着别的记录时不删 —— 那些记录仍要靠它指回原文。
    默认 0 保持旧语义：检索页只清记录，不动原文里的标注。

    缓存随记录一起消失：同一段文字再被划中会重新调模型、重新落一条流水。
    """
    result = ai.delete_log(log_id, with_highlight=with_highlight)
    if not result["deleted"]:
        raise HTTPException(status_code=404, detail="记录不存在")
    return {"ok": True, "highlight_deleted": result["highlight_deleted"]}
