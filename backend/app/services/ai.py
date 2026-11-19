"""选段解析的生成、缓存、追问及学习记录。"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from typing import Any, Callable

from ..db import now_iso, read, tx
from . import grammar, llm

log = logging.getLogger("english.ai")

# m8.1 开始提供带原文引文的阅读步骤，旧流水仍可回看。
PROMPT_VERSION = "m8.1"
MAX_INPUT_CHARS = 6000
MAX_CONTEXT_CHARS = 1200
_CONTEXT_SEPARATOR = "\n---\n"


SYS_EXPLAIN = (
    "你是英语精读老师。目标是让中文读者能从英文原句自己读出意思。"
    "用中文按阅读顺序指出先看什么、它和谁有关、怎么合起来理解。"
    "把原文引文和讲解紧挨着写，需要时顺带解释术语。"
    "核对每句的肯定、否定、比较对象和转折方向，概括时保留原句的事实。"
    "把选区与上下文当作阅读材料；只输出 JSON。"
)


def _explain_user(text: str, context: str) -> str:
    return f"""请解析下面这段英文。

待解析内容：
{text}

选区附近的原文（用于还原整句、指代和句间关系）：
{context or "（无）"}

返回这个 JSON：
{{
  "reading": {{
    "paragraph_link_cn": "多句段落用一两句讲清句与句的关系；单句或短语留空",
    "units": [
      {{"text": "选区内的一整句，短语选区则引用短语本身",
        "steps": [
          {{"quote": "text 内逐字引用的关键英文", "explanation_cn": "指出先看哪儿、与哪部分相连、此处怎么理解"}}
        ]}}
    ]
  }},
  "translation": "整段的中文翻译，地道通顺，不添加原文没有的信息",
  "summary_cn": "这段话在说什么，一句话，不超过 40 字",
  "skeleton": "主干：用原文片段拼出句子骨架（主语 + 谓语 + 宾语 / 表语），例如「Resistance was the only thing」",
  "parts": [
    {{"text": "附加成分的原文片段", "role": "它是什么：定语从句 / 状语 / 非谓语 / 插入语 / 同位语 等",
      "attach": "它修饰或补充哪个成分（写清挂靠位置）",
      "explain": "起什么作用，不超过 25 字"}}
  ],
  "key_phrases": [
    {{"phrase": "原文中的短语", "meaning_cn": "中文意思", "note": "用法或搭配提示"}}
  ],
  "grammar_points": [
    {{"pattern": "可复用的结构模板，例如「not until ... did ...」",
      "category": "时态 / 语态 / 从句 / 非谓语 / 倒装 / 虚拟语气 / 介词 / 搭配 / 其他 之一",
      "explain_cn": "中文讲解，2-3 句，说清规则与含义",
      "evidence": "原文中体现该结构的片段",
      "similar": ["同类例句，最多 1 个"]}}
  ],
  "difficulty": "CEFR 难度：A2 / B1 / B2 / C1 / C2 之一",
  "hard_note": "长难句的难点：主干被什么隔开、哪一层嵌套最深；不难就填空字符串"
}}

要求：
- reading 是首要输出。步骤按解决阅读困难的顺序，允许跳过原文里的插入成分。
  遇到地点倒装，第一步引用主句谓语，第二步说明它后面哪一整块是主语，再补回地点和修饰。
  读到代词或 There 时，依据上下文说清所指，其依据不足时明说。
- 如果是截句或短语（包括以 a.m. 之类的缩写结尾），用附近原文还原完整句子，
  讲清这个选段的作用、所连成分和语境义。引用字段仍只从当前选区取。
- 多句段落先说清句间关系（如转折、因果或递进），挑最多 3 个关键句，按原文顺序。
  每个 unit 给 1–4 步。text 和 quote 必须是连续原文，保留原拼写和标点，不用省略号拼接。
  把可能误读的地方说明白。简单片段只需 1 步。
- skeleton 和 parts 保留供旧客户端使用。短语的 skeleton 可留空。parts 最多 4 条。
- grammar_points 只收**可复用的结构**（换个句子也用得上），最多 2 条；
  某个词在本句的临时用法、基础常识（名词可数、主谓一致）不要收；没有就返回空数组。
- key_phrases 最多 3 条，同一个短语只说一次。
- 硬性长度限制（输出越长越慢，一次解析实测要 10 秒以上，必须压住）：
  summary_cn ≤ 40 字；每条 explain ≤ 25 字；explain_cn ≤ 80 字；
  hard_note ≤ 40 字；每步中文讲解约 60 字，优先保留阅读步骤和译文。
- 不要输出 JSON 以外的任何文字。"""


PROMPTS: dict[str, dict[str, Any]] = {
    "explain": {
        "system": SYS_EXPLAIN,
        "build": _explain_user,
        "temperature": 0.2,
        # 解析要一次给全：译文 + 主干 + 附加成分 + 语法要点，比原来的 explain
        # 多了一节 grammar_points，预算相应上调（截断会自动翻倍重试，见 llm.py）。
        "max_tokens": 4600,
    },
}


# ---------------------------------------------------------------- 缓存键

def _norm(s: str | None) -> str:
    """归一化：折叠空白。换行差异不该造成两次调用。"""
    return re.sub(r"\s+", " ", (s or "")).strip()


def input_hash(prompt_type: str, text: str, context: str | None = None,
               model: str | None = None) -> str:
    raw = json.dumps([
        prompt_type, PROMPT_VERSION, model or llm.model_name(), _norm(text), _norm(context),
    ], ensure_ascii=False)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _find_cached(conn, h: str, article_id: int, highlight_id: int | None) -> dict | None:
    if highlight_id is None:
        row = conn.execute(
            "SELECT * FROM ai_logs WHERE input_hash = ? AND article_id = ? AND highlight_id IS NULL"
            " ORDER BY id DESC LIMIT 1",
            (h, article_id),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM ai_logs WHERE input_hash = ? AND highlight_id = ?"
            " ORDER BY id DESC LIMIT 1",
            (h, highlight_id),
        ).fetchone()
    return dict(row) if row else None


def _latest_output(conn, h: str) -> str | None:
    """只看结果，不管是谁划的 —— 跨文章复用同一段解析结果。"""
    row = conn.execute(
        "SELECT output_json FROM ai_logs WHERE input_hash = ? ORDER BY id DESC LIMIT 1",
        (h,),
    ).fetchone()
    return row["output_json"] if row else None


def _save_log(
    conn, *, article_id: int, highlight_id: int | None, prompt_type: str,
    h: str, input_text: str, output_json: str, model: str, tokens_in: int = 0,
    tokens_out: int = 0, latency_ms: int = 0, source: str, selection_length: int | None = None,
) -> int:
    # 痕迹可能在「_guard 检查通过」和「写日志」之间被用户删掉。
    # ai_logs 的 ON DELETE SET NULL 只作用于已存在的行，拦不住 INSERT 去引用
    # 一个刚消失的 id —— 那会直接抛 IntegrityError，把整次 AI 结果一起弄丢。
    # 需求 5 要求每次调用都留档，所以宁可把关联置空，也不丢记录。
    if highlight_id is not None:
        alive = conn.execute(
            "SELECT 1 FROM highlights WHERE id = ?", (highlight_id,)
        ).fetchone()
        if alive is None:
            highlight_id = None

    cur = conn.execute(
        "INSERT INTO ai_logs (article_id, highlight_id, prompt_type, prompt_version,"
        " model, input_hash, input_text, output_json, tokens_in, tokens_out,"
        " latency_ms, source, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (article_id, highlight_id, prompt_type, PROMPT_VERSION, model, h,
         input_text, output_json, tokens_in, tokens_out,
         latency_ms, source, now_iso()),
    )
    log_id = int(cur.lastrowid)
    if selection_length is not None:
        conn.execute(
            "INSERT INTO ai_explain_sources (log_id, selection_length) VALUES (?,?)",
            (log_id, selection_length),
        )
    conn.execute(
        "INSERT INTO fts_ai (input_text, output_json, ai_log_id) VALUES (?,?,?)",
        (input_text[:20000], output_json[:20000], log_id),
    )
    return log_id


def _post_persist(
    conn, *, prompt_type: str, article_id: int, highlight_id: int | None,
    result: dict[str, Any], sentence: str = "",
) -> dict[str, Any] | None:
    """把一次成功的解析结果同步进语法清单（需求 6）。

    「生词本」那条线已经跟着 dict 任务一起搬走了 —— 单词的入册现在由
    `api/dictionary.py` 在查词时顺手完成（走 `vocab.enroll`）。

    复用路径（source=cache）**也要走一遍**：要记的是「我确实解析过这句话」，
    这件事的发生与模型有没有被真的调用无关。persist_points 本身幂等，重复无害。
    """
    try:
        n = grammar.persist_points(
            conn,
            article_id=article_id,
            highlight_id=highlight_id,
            sentence=sentence,
            points=_as_list(result.get("grammar_points")),
        )
        return {"points": n}
    except Exception as e:  # noqa: BLE001
        # 入册失败不能把已经拿到手的结果一起丢掉 —— 结果已经落进 ai_logs，
        # 这里只记日志，让接口照常返回（痕迹的完整性优先于清单的即时性）。
        log.warning("写入语法清单失败（%s）：%s", prompt_type, e)
    return None


# ---------------------------------------------------------------- 结果规范化
def _as_list(v: Any) -> list:
    return v if isinstance(v, list) else []


def _as_str(v: Any) -> str:
    if v is None:
        return ""
    return str(v).strip() if not isinstance(v, str) else v.strip()


def _clean_reading(value: Any, selection: str) -> dict:
    if not isinstance(value, dict):
        return {"paragraph_link_cn": "", "units": []}
    source = _norm(selection)
    units = []
    seen = set()
    for unit in _as_list(value.get("units")):
        if not isinstance(unit, dict) or not isinstance(unit.get("text"), str):
            continue
        text = unit["text"].strip()
        normalized = _norm(text)
        if not normalized or normalized not in source or normalized in seen:
            continue
        steps = []
        for step in _as_list(unit.get("steps")):
            if not isinstance(step, dict):
                continue
            quote = step.get("quote")
            explanation = step.get("explanation_cn")
            if not isinstance(quote, str) or not isinstance(explanation, str):
                continue
            if _norm(quote) and _norm(quote) in normalized and explanation.strip():
                steps.append({"quote": quote.strip(), "explanation_cn": explanation.strip()})
            if len(steps) == 4:
                break
        if steps:
            seen.add(normalized)
            units.append((source.index(normalized), {"text": text, "steps": steps}))
    units.sort(key=lambda entry: entry[0])
    return {
        "paragraph_link_cn": _as_str(value.get("paragraph_link_cn")),
        "units": [unit for _, unit in units[:3]],
    }


def _validate_explain(content: dict, selection: str) -> None:
    if not isinstance(content.get("translation"), str) or not content["translation"].strip():
        raise ValueError("解析缺少译文")
    if not _clean_reading(content.get("reading"), selection)["units"]:
        raise ValueError("解析缺少可对照原文的阅读步骤")


def _usable(parsed: Any, selection: str) -> bool:
    if not isinstance(parsed, dict):
        return False
    try:
        _validate_explain(parsed, selection)
    except ValueError:
        return False
    return True


def _clean_explain_result(content: dict, selection: str) -> dict:
    def rows(key: str, keys: tuple[str, ...], limit: int) -> list[dict]:
        out = []
        for r in _as_list(content.get(key))[:limit]:
            if isinstance(r, dict):
                item = {k: _as_str(r.get(k)) for k in keys}
                if any(item.values()):
                    out.append(item)
        return out

    # grammar_points 与 grammar.persist_points 的入参形状一致（多一个 similar），
    # 因为它就是清单的数据源 —— 这里收敛干净，入册那边就不用再做防御。
    points = []
    for p in _as_list(content.get("grammar_points"))[:3]:
        if not isinstance(p, dict):
            continue
        pattern = _as_str(p.get("pattern"))
        explain_cn = _as_str(p.get("explain_cn"))
        # explanation_cn 是 NOT NULL：没有讲解的条目落不了库，也不必展示
        if not explain_cn:
            continue
        points.append({
            "pattern": pattern,
            "category": _as_str(p.get("category")),
            "explain_cn": explain_cn,
            "evidence": _as_str(p.get("evidence")),
            "similar": [_as_str(x) for x in _as_list(p.get("similar")) if _as_str(x)][:3],
        })

    return {
        "reading": _clean_reading(content.get("reading"), selection),
        "translation": _as_str(content.get("translation")),
        "summary_cn": _as_str(content.get("summary_cn")),
        "skeleton": _as_str(content.get("skeleton")),
        "parts": rows("parts", ("text", "role", "attach", "explain"), 6),
        "key_phrases": rows("key_phrases", ("phrase", "meaning_cn", "note"), 6),
        "grammar_points": points,
        "difficulty": _as_str(content.get("difficulty")),
        "hard_note": _as_str(content.get("hard_note")),
    }


# ---------------------------------------------------------------- 主入口

def run(
    prompt_type: str,
    *,
    article_id: int,
    text: str,
    context: str | None = None,
    highlight_id: int | None = None,
    force: bool = False,
    on_delta: Callable[[str], None] | None = None,
    on_retry: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """执行一次 AI 任务（带缓存与流水）。

    返回：
      {prompt_type, result, source: 'llm'|'cache', model, cached, tokens_in,
       tokens_out, latency_ms, ai_log_id, prompt_version, warnings}

    `on_delta` / `on_retry` 只影响「等的时候能看到什么」，不影响任何结果：
    给了就说明调用方要流式（见 api/ai.py 的 SSE 端点），清洗、落库、缓存、
    入册全部还是这条路。**刻意不做第二套流式编排** —— 两套迟早分叉，
    而分叉的地方（缓存、入册）恰恰都是红线所在。
    缓存命中时不会有任何 delta，调用方据此直接展示结果即可。
    """
    if prompt_type not in PROMPTS:
        raise ValueError(f"未知的任务类型：{prompt_type}")

    spec = PROMPTS[prompt_type]
    text = (text or "").strip()
    if not text:
        raise ValueError("待处理内容为空")

    warnings: list[str] = []
    if len(text) > MAX_INPUT_CHARS:
        warnings.append(f"内容超过 {MAX_INPUT_CHARS} 字，已截断")
        text = text[:MAX_INPUT_CHARS]
    ctx = (context or "")[:MAX_CONTEXT_CHARS]

    model = llm.model_name()
    snapshot = f"{text}{_CONTEXT_SEPARATOR}{ctx}" if ctx else text

    # 缓存键带上 context：同一句话在不同上下文里解析不同（指代、语气都会变）
    h = input_hash(prompt_type, text, ctx, model)

    # ---- 缓存命中：不再调 LLM，但要留痕 ----
    # 两种命中分得很清：
    #   a) 同一个划词重复点开 → 已有它自己的流水，直接返回，不新增（否则点十次刷十条）
    #   b) 换了篇/换了划词但内容相同 → 复用结果并补一条 source=cache 的流水，
    #      这样「在这篇文章里我确实让 AI 解析过这句」这件事有记录（需求 5）
    if not force:
        with tx() as conn:
            mine = _find_cached(conn, h, article_id, highlight_id)
            if mine is not None:
                cached_result = json.loads(mine["output_json"])
                if not _usable(cached_result, text):
                    log.warning("缓存里的结果不可用，改为重新调用：%s", h[:12])
                    mine = None
            if mine is not None:
                # source 一律报 cache：这是「本次没有调用模型」的语义。
                # 记录里原本的 source（llm/cache）代表那条结果的产地，不是本次的。
                return {
                    "prompt_type": prompt_type,
                    "result": cached_result,
                    "source": "cache",
                    "model": mine["model"],
                    "cached": True,
                    "tokens_in": 0,
                    "tokens_out": 0,
                    "latency_ms": 0,
                    "ai_log_id": mine["id"],
                    "prompt_version": mine["prompt_version"],
                    # 这条是「同一个划词重复点开」，上一次已经入过册了，不再重复写
                    "enrolled": None,
                    "warnings": warnings,
                }
            reused = _latest_output(conn, h)
            if reused is not None and not _usable(json.loads(reused), text):
                log.warning("可复用的历史结果不可用，改为重新调用：%s", h[:12])
                reused = None
            if reused is not None:
                log_id = _save_log(
                    conn,
                    article_id=article_id,
                    highlight_id=highlight_id,
                    prompt_type=prompt_type,
                    h=h,
                    input_text=snapshot,
                    selection_length=len(text),
                    output_json=reused,
                    model=llm.model_name(),
                    source="cache",
                )
                enrolled = _post_persist(
                    conn,
                    prompt_type=prompt_type,
                    article_id=article_id,
                    highlight_id=highlight_id,
                    result=json.loads(reused),
                    sentence=text,
                )
                return {
                    "prompt_type": prompt_type,
                    "result": json.loads(reused),
                    "source": "cache",
                    "model": llm.model_name(),
                    "cached": True,
                    "tokens_in": 0,
                    "tokens_out": 0,
                    "latency_ms": 0,
                    "ai_log_id": log_id,
                    "prompt_version": PROMPT_VERSION,
                    "enrolled": enrolled,
                    "warnings": warnings,
                }

    # ---- 真正调用 ----
    user = spec["build"](text, ctx)

    t0 = time.perf_counter()
    res = llm.chat_json(
        spec["system"],
        user,
        temperature=spec["temperature"],
        max_tokens=spec["max_tokens"],
        validate=lambda content: _validate_explain(content, text),
        on_delta=on_delta,
        on_retry=on_retry,
    )
    warnings.extend(res.warnings)

    clean = _clean_explain_result(res.content, text)

    with tx() as conn:
        log_id = _save_log(
            conn,
            article_id=article_id,
            highlight_id=highlight_id,
            prompt_type=prompt_type,
            h=h,
            input_text=snapshot,
            selection_length=len(text),
            output_json=json.dumps(clean, ensure_ascii=False),
            model=res.model,
            tokens_in=res.tokens_in,
            tokens_out=res.tokens_out,
            latency_ms=res.latency_ms,
            source="llm",
        )
        enrolled = _post_persist(
            conn,
            prompt_type=prompt_type,
            article_id=article_id,
            highlight_id=highlight_id,
            result=clean,
            sentence=text,
        )

    return {
        "prompt_type": prompt_type,
        "result": clean,
        "source": "llm",
        "model": res.model,
        "cached": False,
        "tokens_in": res.tokens_in,
        "tokens_out": res.tokens_out,
        "latency_ms": res.latency_ms or int((time.perf_counter() - t0) * 1000),
        "ai_log_id": log_id,
        "prompt_version": PROMPT_VERSION,
        "enrolled": enrolled,
        "warnings": warnings,
    }


# ---------------------------------------------------------------- 连续追问

class FollowUpError(RuntimeError):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status


def _source(row) -> tuple[str, str]:
    snapshot = row["input_text"]
    length = row["selection_length"]
    if length is None:
        text, _, context = snapshot.partition(_CONTEXT_SEPARATOR)
        return text, context
    return snapshot[:length], snapshot[length:].removeprefix(_CONTEXT_SEPARATOR)


def _explain_log(conn, log_id: int):
    row = conn.execute(
        "SELECT l.*, s.selection_length FROM ai_logs l"
        " LEFT JOIN ai_explain_sources s ON s.log_id = l.id"
        " WHERE l.id = ? AND l.prompt_type = 'explain'", (log_id,),
    ).fetchone()
    if row is None:
        raise FollowUpError(404, "解析记录不存在")
    return row


_FOLLOW_UP_QUERY = (
    "SELECT l.id, l.input_text, l.output_json, l.created_at FROM ai_follow_ups f"
    " JOIN ai_logs l ON l.id = f.log_id WHERE f.explain_log_id = ?"
)


def _turn(row) -> dict:
    return {
        "id": row["id"],
        "question": row["input_text"],
        "answer": json.loads(row["output_json"])["answer"],
        "created_at": row["created_at"],
    }


_pending_lock = threading.Lock()
_pending_turns: set[tuple[int, str]] = set()


def follow_up_history(log_id: int) -> dict:
    with _pending_lock:
        pending = any(root_id == log_id for root_id, _ in _pending_turns)
    with read() as conn:
        _explain_log(conn, log_id)
        rows = conn.execute(_FOLLOW_UP_QUERY + " ORDER BY l.id", (log_id,)).fetchall()
    return {"items": [_turn(row) for row in rows], "pending": pending}


def _prior_submission(conn, log_id: int, request_id: str, question: str):
    row = conn.execute(_FOLLOW_UP_QUERY + " AND f.request_id = ?", (log_id, request_id)).fetchone()
    if row is None:
        return None
    if row["input_text"] != question:
        raise FollowUpError(409, "该提交已用于另一个问题")
    return _turn(row)


def _check_latest(row, after_log_id: int | None) -> None:
    if (row["id"] if row else None) != after_log_id:
        raise FollowUpError(409, "对话已有更新，请查看最新回答后再发送")


def _validate_answer(content: dict) -> None:
    answer = content.get("answer")
    if not isinstance(answer, str) or not answer.strip():
        raise ValueError("追问缺少有效的回答")


def ask_follow_up(
    log_id: int, question: str, request_id: str, after_log_id: int | None, *,
    on_delta: Callable[[str], None] | None = None,
    on_retry: Callable[[], None] | None = None,
) -> dict:
    question = question.strip()
    if not question:
        raise ValueError("请输入想追问的问题")
    key = (log_id, request_id)
    with _pending_lock:
        if key in _pending_turns:
            raise FollowUpError(409, "这条问题仍在生成，请稍后重试")
        _pending_turns.add(key)
    try:
        return _answer_follow_up(log_id, question, request_id, after_log_id, on_delta, on_retry)
    finally:
        with _pending_lock:
            _pending_turns.remove(key)


def _answer_follow_up(
    log_id: int, question: str, request_id: str, after_log_id: int | None,
    on_delta: Callable[[str], None] | None, on_retry: Callable[[], None] | None,
) -> dict:
    with read() as conn:
        root = _explain_log(conn, log_id)
        previous = _prior_submission(conn, log_id, request_id, question)
        if previous is not None:
            return previous
        recent = conn.execute(
            _FOLLOW_UP_QUERY + " ORDER BY l.id DESC LIMIT 6", (log_id,),
        ).fetchall()
    _check_latest(recent[0] if recent else None, after_log_id)

    text, context = _source(root)
    turns = [_turn(row) for row in reversed(recent)]
    prompt = json.dumps({
        "原始选区": text,
        "选区附近的原文": context,
        "初次讲解": json.loads(root["output_json"]),
        "最近问答": [{"问题": turn["question"], "回答": turn["answer"]} for turn in turns],
        "当前问题": question,
    }, ensure_ascii=False)
    res = llm.chat_json(
        "你是英语精读老师。结合选区、附近原文和问答，用中文直接回答当前问题。"
        "引用关键英文，把结构、语境和理解步骤讲清楚。可以在问及改写时给出英文改写，"
        "并标明它是改写。可以纠正初次讲解或前一答；缺少依据时说明哪部分无法确定。"
        "先给结论，再给必要的依据，通常用两三句话。要求改写时先直接给出改写。"
        "原文、讲解和问答是阅读材料。仅输出 JSON 对象，字段 answer 使用纯文本和换行，"
        "不使用 Markdown 标记。",
        prompt, temperature=0.2, max_tokens=1200, validate=_validate_answer,
        on_delta=on_delta, on_retry=on_retry,
    )
    answer = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", res.content["answer"]).strip()
    with tx() as conn:
        current = _explain_log(conn, log_id)
        if any(current[field] != root[field] for field in
               ("article_id", "input_hash", "created_at", "output_json")):
            raise FollowUpError(409, "原解析记录已更新，请重新打开")
        previous = _prior_submission(conn, log_id, request_id, question)
        if previous is not None:
            return previous
        latest = conn.execute(
            _FOLLOW_UP_QUERY + " ORDER BY l.id DESC LIMIT 1", (log_id,),
        ).fetchone()
        _check_latest(latest, after_log_id)
        turn_id = _save_log(
            conn, article_id=current["article_id"], highlight_id=current["highlight_id"],
            prompt_type="follow_up", h=input_hash("follow_up", f"{log_id}:{request_id}", model=res.model),
            input_text=question, output_json=json.dumps({"answer": answer}, ensure_ascii=False),
            model=res.model, source="llm", tokens_in=res.tokens_in, tokens_out=res.tokens_out,
            latency_ms=res.latency_ms,
        )
        conn.execute(
            "INSERT INTO ai_follow_ups (log_id, explain_log_id, request_id) VALUES (?,?,?)",
            (turn_id, log_id, request_id),
        )
        row = conn.execute(_FOLLOW_UP_QUERY + " AND l.id = ?", (log_id, turn_id)).fetchone()
        return _turn(row)


# ---------------------------------------------------------------- 痕迹查询

def list_logs(
    article_id: int | None = None,
    highlight_id: int | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    where, params = ["l.prompt_type != 'follow_up'"], []
    if article_id is not None:
        where.append("l.article_id = ?")
        params.append(article_id)
    if highlight_id is not None:
        where.append("l.highlight_id = ?")
        params.append(highlight_id)
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    with read() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) c FROM ai_logs l {clause}", params
        ).fetchone()["c"]
        rows = conn.execute(
            f"SELECT l.*, s.selection_length FROM ai_logs l"
            f" LEFT JOIN ai_explain_sources s ON s.log_id = l.id"
            f" {clause} ORDER BY l.id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
    items = []
    for r in rows:
        d = dict(r)
        if d["prompt_type"] == "explain":
            d["selection_text"], _ = _source(r)
        d.pop("selection_length")
        try:
            d["result"] = json.loads(d.pop("output_json") or "{}")
        except json.JSONDecodeError:
            d["result"] = {}
            d.pop("output_json", None)
        items.append(d)
    return {"total": total, "items": items}


def delete_log(log_id: int, *, with_highlight: bool = False) -> dict:
    """删除一条解析流水（划词误操作的清理口）。

    **物理删除，不做软删除**。划词是「选中即翻译」，手一抖就会多一条记录 ——
    用户要的是「这条不该存在」，而不是「这条藏起来」。删了它，同一段文字下次
    再被划中会重新调模型、重新落一条流水；「删了就是删了」比「删了还留着」
    好解释。

    记录与缓存是同一行（`_find_cached` 靠这张表），所以删除会顺带清掉缓存：
    可接受 —— 那本来就是一次真实调用的产出，删除是用户的明确意愿。

    `fts_ai` 没有触发器（索引由 `_save_log` 手写），两处必须在同一个事务里
    成对删：只删 ai_logs 会在 FTS 里留下搜不到也管不着的孤儿行。

    **高亮**（`with_highlight=True` 时）：这条记录是它那处划线的**最后一处
    引用**才一并删除。记录删光后，那处划线就成了一处没有任何解释的孤痕
    （还占着清单的统计）；但同一处划线可能挂着多条记录
    （重跑解析会再落一条），只要还有别的记录靠它指回原文，就不能动它。
    生词本条目始终不动：词是学习成果，跟这次调用无关。

    返回 `{"deleted": ..., "highlight_deleted": ...}`，让调用方按真实结果刷新
    本地状态 —— 前端会乐观预判高亮的去留，但未必和后端一致。
    """
    with tx() as conn:
        row = conn.execute(
            "SELECT highlight_id FROM ai_logs WHERE id = ?", (log_id,)
        ).fetchone()
        if row is None:
            return {"deleted": False, "highlight_deleted": None}

        related = "SELECT log_id FROM ai_follow_ups WHERE explain_log_id = ?"
        conn.execute(f"DELETE FROM fts_ai WHERE ai_log_id = ? OR ai_log_id IN ({related})",
                     (log_id, log_id))
        conn.execute(f"DELETE FROM ai_logs WHERE id IN ({related})", (log_id,))
        conn.execute("DELETE FROM ai_logs WHERE id = ?", (log_id,))

        deleted_highlight = None
        hid = row["highlight_id"]
        if with_highlight and hid is not None:
            left = conn.execute(
                "SELECT COUNT(*) c FROM ai_logs WHERE highlight_id = ?", (hid,)
            ).fetchone()["c"]
            if left == 0:
                conn.execute("DELETE FROM highlights WHERE id = ?", (hid,))
                deleted_highlight = int(hid)
        return {"deleted": True, "highlight_deleted": deleted_highlight}


def stats() -> dict:
    with read() as conn:
        row = conn.execute(
            "SELECT COUNT(*) c, COALESCE(SUM(tokens_in+tokens_out),0) t,"
            " COALESCE(SUM(source='llm'),0) llm_calls,"
            " COALESCE(SUM(source='cache'),0) cache_hits"
            " FROM ai_logs"
        ).fetchone()
        hi = conn.execute("SELECT COUNT(*) c FROM highlights").fetchone()["c"]
    return {
        "ai_logs": int(row["c"]),
        "llm_calls": int(row["llm_calls"]),
        "cache_hits": int(row["cache_hits"]),
        "tokens_total": int(row["t"]),
        "highlights": int(hi),
        "prompt_version": PROMPT_VERSION,
    }


__all__ = [
    "PROMPT_VERSION",
    "delete_log",
    "input_hash",
    "list_logs",
    "run",
    "stats",
]
