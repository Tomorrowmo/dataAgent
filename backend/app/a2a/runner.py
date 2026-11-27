"""A2A 任务的排队、执行和事件翻译。

- 一个 contextId = 一个会话；同一会话的任务先进先出排队，一次跑一个，后一个能看到
  前一个的结果（LangGraph 的 enqueue 策略）。不同会话互不影响、可并行。
- 一个任务 = 会话里的一轮对话：复用网页端同一套回合机制（api/chat.py · start_turn），
  所以网页上打开这个会话也能实时看到它在跑、也能点停止。
- 任务输入落库（a2a_tasks），服务重启后未完成的任务自动重跑，最多执行 MAX_EXECUTIONS 次。
- 进行中的事件存在内存（LiveTask），供流式订阅；结束后的结果从库里读，随时可查。
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Deque, Dict, List, Optional

from sqlalchemy import func, select

from ..db.base import SessionLocal
from ..db.models import A2AContext, A2AKey, A2ATask, Conversation, Dataset, Message, User
from ..services.storage import scrub_text
from . import protocol as P

logger = logging.getLogger(__name__)

MAX_QUEUE_PER_CONTEXT = 10       # 同一会话最多排队任务数
MAX_ACTIVE_PER_KEY = 20          # 每把钥匙同时在排队/执行的任务数
MAX_EXECUTIONS = 3               # 首次 + 重启后最多重跑 2 次
_LINGER_S = 120.0                # 结束后内存里保留多久（之后从库里读）
_HEARTBEAT_S = 15.0


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ── 进行中任务的事件流 ───────────────────────────────────────────────────────

class LiveTask:
    def __init__(self, task_id: str, context_id: str) -> None:
        self.task_id = task_id
        self.context_id = context_id
        self.events: List[Dict[str, Any]] = []        # 1.0 StreamResponse（statusUpdate / artifactUpdate）
        self.state = "submitted"
        self.status_text = ""
        self.artifacts: Dict[str, Dict[str, Any]] = {}
        self.done = asyncio.Event()
        self._cond = asyncio.Condition()

    async def emit(self, ev: Dict[str, Any]) -> None:
        self._apply(ev)
        self.events.append(ev)
        async with self._cond:
            self._cond.notify_all()

    async def status(self, state: str, text: str = "", metadata: Optional[Dict[str, Any]] = None) -> None:
        await self.emit(P.status_update(self.task_id, self.context_id, state, text, metadata))

    def _apply(self, ev: Dict[str, Any]) -> None:
        if "statusUpdate" in ev:
            st = ev["statusUpdate"]["status"]
            self.state = P._STATE_FROM_V1.get(st.get("state", ""), self.state)
            msg = st.get("message") or {}
            self.status_text = "".join(p.get("text", "") for p in msg.get("parts") or [])
            if self.state in P.TERMINAL:
                self.done.set()
        elif "artifactUpdate" in ev:
            au = ev["artifactUpdate"]
            art = au["artifact"]
            aid = art["artifactId"]
            cur = self.artifacts.get(aid)
            if au.get("append") and cur is not None:
                parts = cur.setdefault("parts", [])
                for p in art.get("parts") or []:
                    if parts and "text" in p and "text" in parts[-1]:
                        parts[-1] = {**parts[-1], "text": parts[-1]["text"] + p["text"]}
                    else:
                        parts.append(dict(p))
            else:
                self.artifacts[aid] = {**art, "parts": [dict(p) for p in art.get("parts") or []]}

    async def follow(self, start: int) -> AsyncIterator[Optional[Dict[str, Any]]]:
        """从第 start 个事件起推送，结束为止；静默时每 15 秒给一个 None（心跳）。"""
        i = start
        while True:
            while i < len(self.events):
                yield self.events[i]
                i += 1
            if self.done.is_set():
                return
            async with self._cond:
                if i >= len(self.events) and not self.done.is_set():
                    try:
                        await asyncio.wait_for(self._cond.wait(), timeout=_HEARTBEAT_S)
                    except asyncio.TimeoutError:
                        yield None


_live: Dict[str, LiveTask] = {}
_queues: Dict[int, Deque[str]] = {}
_workers: Dict[int, asyncio.Task] = {}
_exec_tasks: Dict[str, asyncio.Task] = {}
_turns: Dict[str, Any] = {}               # task_id → chat_turns.Turn
_cancel_requested: set = set()


def _live_for(row: A2ATask) -> LiveTask:
    lt = _live.get(row.id)
    if lt is None:
        lt = LiveTask(row.id, row.context_id)
        lt.state = row.state
        lt.status_text = row.status_text or ""
        if row.state in P.TERMINAL:
            lt.done.set()
        _live[row.id] = lt
    return lt


def _forget_later(task_id: str) -> None:
    try:
        asyncio.get_running_loop().call_later(_LINGER_S, lambda: _live.pop(task_id, None))
    except RuntimeError:
        _live.pop(task_id, None)


def busy(conversation_id: int) -> bool:
    """这个会话还有 A2A 任务在排队或执行（网页端发消息前检查）。"""
    return bool(_queues.get(conversation_id))


# ── 快照：任务当前的样子（1.0 Task 对象）─────────────────────────────────────

def _history(row: A2ATask) -> List[Dict[str, Any]]:
    v1 = dict((row.input or {}).get("v1") or {})
    if not v1:
        return []
    v1["taskId"] = row.id
    v1["contextId"] = row.context_id
    return [v1]


def _task_meta(row: A2ATask) -> Dict[str, Any]:
    meta = {k: v for k, v in (row.meta or {}).items() if k in ("partial", "unfinished", "restarted", "queuePosition")}
    meta["conversationId"] = row.conversation_id
    return meta


def snapshot(row: A2ATask, history_length: Optional[int] = None, include_artifacts: bool = True) -> Dict[str, Any]:
    lt = _live.get(row.id)
    if lt is not None and not lt.done.is_set():
        meta = _task_meta(row)
        q = _queues.get(row.conversation_id)
        if lt.state == "submitted" and q and row.id in q:
            meta["queuePosition"] = list(q).index(row.id)
        return P.build_task(task_id=row.id, context_id=row.context_id, state=lt.state,
                            status_text=lt.status_text,
                            artifacts=list(lt.artifacts.values()) if include_artifacts else None,
                            history=_history(row), metadata=meta, history_length=history_length)
    return P.build_task(task_id=row.id, context_id=row.context_id, state=row.state, status_text=row.status_text or "",
                        artifacts=(row.artifacts or None) if include_artifacts else None,
                        history=_history(row), metadata=_task_meta(row), ts=P.iso(row.updated_at),
                        history_length=history_length)


# ── 提交 ─────────────────────────────────────────────────────────────────────

async def create_task(session, *, user: User, key: A2AKey, norm: Dict[str, Any], version: str,
                      base_url: str) -> A2ATask:
    from . import files as F

    if norm.get("task_id"):
        existing = await session.get(A2ATask, norm["task_id"])
        if existing is None or existing.owner_id != user.id:
            raise P.RpcError(P.TASK_NOT_FOUND, f"任务不存在：{norm['task_id']}")
        raise P.RpcError(P.UNSUPPORTED_OPERATION,
                         "这个任务已经提交，不能再往里追加消息。请不带 taskId 发新消息；带上 contextId 即可接着同一个上下文追问。")

    ctx_id = norm.get("context_id") or ""
    conv: Optional[Conversation] = None
    if ctx_id:
        ctx = await session.get(A2AContext, ctx_id)
        if ctx is not None:
            if ctx.owner_id != user.id:
                raise P.RpcError(P.INVALID_PARAMS, f"contextId 不存在：{ctx_id}")
            conv = await session.get(Conversation, ctx.conversation_id)
    if conv is None:
        ctx_id = ctx_id or P.new_id()
        title = (norm.get("text") or "A2A 任务").strip().splitlines()[0][:40] or "A2A 任务"
        conv = Conversation(owner_id=user.id, title=title, source="a2a")
        session.add(conv)
        await session.flush()
        if await session.get(A2AContext, ctx_id) is None:
            session.add(A2AContext(context_id=ctx_id, conversation_id=conv.id, owner_id=user.id, key_id=key.id))

    # 输入落库：base64 文件先存盘（库里只放相对路径），链接留到执行时再下载
    saved_files: List[Dict[str, Any]] = []
    for f in norm.get("files") or []:
        if f.get("raw"):
            try:
                saved_files.append(F.save_raw(user.id, f))
            except F.FileInputError as e:
                raise P.RpcError(P.INVALID_PARAMS, str(e)) from e
        elif f.get("url"):
            saved_files.append({"url": f["url"], "filename": f.get("filename") or "", "media_type": f.get("media_type") or ""})

    row = A2ATask(
        id=P.new_id(), context_id=ctx_id, conversation_id=conv.id, owner_id=user.id, key_id=key.id,
        state="submitted", protocol=version, base_url=base_url,
        input={"text": norm.get("text") or "", "files": saved_files, "data": norm.get("data") or [],
               "accepted_output_modes": norm.get("accepted_output_modes") or [],
               "metadata": norm.get("metadata") or {}, "v1": norm.get("v1") or {}},
        artifacts=[], meta={},
    )

    # 排队上限 / 每把钥匙的并发上限 → 直接拒绝（A2A 的 rejected 状态）
    queued = (await session.execute(select(func.count()).select_from(A2ATask).where(
        A2ATask.conversation_id == conv.id, A2ATask.state.in_(["submitted", "working"])))).scalar_one()
    active = (await session.execute(select(func.count()).select_from(A2ATask).where(
        A2ATask.key_id == key.id, A2ATask.state.in_(["submitted", "working"])))).scalar_one()
    if queued >= MAX_QUEUE_PER_CONTEXT:
        row.state, row.status_text = "rejected", f"这个上下文里已有 {queued} 个任务在排队，请等前面的完成后再提交。"
    elif active >= MAX_ACTIVE_PER_KEY:
        row.state, row.status_text = "rejected", f"这把钥匙已有 {active} 个任务在排队或执行，请稍后再提交。"
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


def enqueue(row: A2ATask) -> None:
    lt = _live_for(row)
    lt.state = row.state
    if row.state in P.TERMINAL:
        lt.done.set()
        _forget_later(row.id)
        return
    q = _queues.setdefault(row.conversation_id, deque())
    if row.id not in q:
        q.append(row.id)
    w = _workers.get(row.conversation_id)
    if w is None or w.done():
        _workers[row.conversation_id] = asyncio.create_task(_worker(row.conversation_id, row.owner_id))


async def _worker(conv_id: int, owner_id: int) -> None:
    from ..services import chat_turns
    q = _queues.get(conv_id)
    try:
        while q:
            tid = q[0]
            # 网页端正在这个会话里跑一轮 → 等它结束，避免两轮同时写同一个会话
            while chat_turns.running(conv_id, owner_id) is not None:
                await asyncio.sleep(1.0)
            t = asyncio.create_task(_execute(tid))
            _exec_tasks[tid] = t
            await asyncio.wait({t})
            _exec_tasks.pop(tid, None)
            if q and q[0] == tid:
                q.popleft()
            elif tid in q:
                q.remove(tid)
    finally:
        if not _queues.get(conv_id):
            _queues.pop(conv_id, None)
        _workers.pop(conv_id, None)


# ── 执行一个任务 ─────────────────────────────────────────────────────────────

_ACTION_LABELS = {
    "visualize": "画图", "visualize_batch": "批量画图", "generate_viz": "生成图表",
    "generate_tool": "编写新算法", "describe_tool": "查看算法说明", "list_tools": "查看算法库",
    "analyze_image": "识别图片", "load_skill": "加载技能",
}


_ZH_NAMES: Optional[Dict[str, str]] = None


def algo_name_zh(slug: str) -> str:
    """内置算法的中文名。来源是前端 web/lib/algoMeta.ts 的 ALGO_ZH，导出在
    algo_names_zh.json（后端部署时拿不到前端文件）。"""
    global _ZH_NAMES
    if _ZH_NAMES is None:
        import json
        from pathlib import Path
        try:
            _ZH_NAMES = json.loads((Path(__file__).parent / "algo_names_zh.json").read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            _ZH_NAMES = {}
    return _ZH_NAMES.get(slug, "")


def _action_label(action: str, args: Dict[str, Any]) -> str:
    if action == "run_tool":
        slug = str((args or {}).get("slug") or "")
        zh = algo_name_zh(slug)
        if zh:
            return f"{zh}（{slug}）"
        try:
            from ..algorithms import registry
            spec = registry.get_builtin(slug)
            if spec:
                return f"{spec.name}（{slug}）"
        except Exception:  # noqa: BLE001
            pass
        return slug or "运行算法"
    return _ACTION_LABELS.get(action, action)


class _Translator:
    """把对话回合的事件翻译成 A2A 事件。"""

    def __init__(self, lt: LiveTask, show_thought: bool) -> None:
        self.lt = lt
        self.show_thought = show_thought
        self.answer_sent = ""
        self._last_emit = 0.0
        self.label = ""
        self.slug = ""
        self.charts: List[Dict[str, Any]] = []
        self.tables: List[Dict[str, Any]] = []
        self.final: Optional[Dict[str, Any]] = None

    async def handle(self, ev: Dict[str, Any]) -> None:
        kind = ev.get("kind")
        p = ev.get("payload") or {}
        lt = self.lt
        if kind == "progress":
            ph = p.get("phase")
            if ph == "llm_call":
                await lt.status("working", f"正在思考（第 {p.get('step')} 步）")
            elif ph == "tool_start":
                await lt.status("working", f"正在执行：{self.label or p.get('action')}")
            elif ph == "tool_done" and p.get("ok") is False:
                await lt.status("working", scrub_text(f"{self.label or p.get('action')} 出错：{p.get('error') or ''}")[:300])
            elif ph == "codegen" and p.get("msg"):
                await lt.status("working", str(p["msg"])[:300])
            elif ph in ("wrapup", "input", "context") and p.get("msg"):
                await lt.status("working", str(p["msg"])[:300])
        elif kind == "tool_call":
            self.label = _action_label(str(p.get("action") or ""), p.get("args") or {})
            self.slug = str((p.get("args") or {}).get("slug") or "") if p.get("action") == "run_tool" else ""
        elif kind == "tool_result":
            res = p.get("result") or {}
            if isinstance(res, dict) and res.get("status") == "ok":
                if res.get("kind") == "chart" and isinstance(res.get("chart"), dict):
                    self.charts.append(res["chart"])
                elif res.get("kind") == "chart_batch":
                    self.charts += [c for c in res.get("charts") or [] if isinstance(c, dict)]
                dd = res.get("derived_dataset")
                if isinstance(dd, dict) and dd.get("id") and all(t["id"] != dd["id"] for t in self.tables):
                    self.tables.append({"id": int(dd["id"]), "name": str(dd.get("name") or f"result_{dd['id']}"),
                                        "step_name": algo_name_zh(self.slug) or self.slug or "结果"})
        elif kind == "thought" and self.show_thought and p.get("text"):
            await lt.status("working", "思考：" + str(p["text"])[:500])
        elif kind == "answer_delta":
            text = str(p.get("text") or "")
            if not text:
                return
            # The agent streams 1–2 characters per delta; one A2A event each flooded
            # callers (500 events for one answer). Coalesce to ≤ 4 events/s — the
            # next emitted delta carries everything since answer_sent, and the final
            # artifact replaces the whole answer anyway.
            now = time.monotonic()
            if self.answer_sent and now - self._last_emit < 0.25:
                return
            self._last_emit = now
            if self.answer_sent and text.startswith(self.answer_sent):
                delta = text[len(self.answer_sent):]
                if delta:
                    await lt.emit(P.artifact_update(lt.task_id, lt.context_id, _answer_artifact(delta), append=True))
            else:
                await lt.emit(P.artifact_update(lt.task_id, lt.context_id, _answer_artifact(text)))
            self.answer_sent = text
        elif kind == "final":
            self.final = p


def _answer_artifact(text: str, metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    a: Dict[str, Any] = {"artifactId": "answer", "name": "分析结论", "parts": [P.text_part(text, "text/markdown")]}
    if metadata:
        a["metadata"] = metadata
    return a


_TABLES_NONE = re.compile(r"(不要|不需要|无需|不用|别)(给|返回|附带?|输出|提供)?(我)?(任何)?(的)?(结果)?(表|表格|CSV|csv)")
_TABLES_FINAL = re.compile(r"(只要|只需要?|只给|仅需?|仅要)(给我)?(最终|最后)(一步)?(的)?(结果)?(表|表格|CSV|csv)|不要(给)?中间(步骤|结果)?(的)?(表|表格|结果)")


def table_policy(text: str, metadata: Dict[str, Any]) -> str:
    """结果表交付范围：默认 all（每个中间步骤的表都给）；调用方在
    metadata.result_tables 里写 all / final / none，或在问题里说"只要最终结果表"
    "不要结果表"，就按要求来。"""
    v = str((metadata or {}).get("result_tables") or "").strip().lower()
    if v in ("all", "final", "none"):
        return v
    if _TABLES_NONE.search(text or ""):
        return "none"
    if _TABLES_FINAL.search(text or ""):
        return "final"
    return "all"


def files_accepted(modes: Any) -> bool:
    """Whether the caller said it takes CSV files (SendMessageConfiguration.acceptedOutputModes).

    Result tables used to go out as FileParts (download URLs). A Google-ADK
    orchestrator on a text-only model (DeepSeek via LiteLLM) turns those into
    file references its model cannot take and crashes ("File URI … not supported
    for provider: openai"). So file parts are sent only to callers that ask for
    them; everyone else gets the same links as structured data + in the answer text."""
    if not isinstance(modes, list):
        return False
    return any(str(m).strip().lower() in ("text/csv", "text/*", "*/*") for m in modes)


def _final_artifacts(tr: _Translator, task_id: str, base_url: str, policy: str = "all",
                     files_ok: bool = False) -> List[Dict[str, Any]]:
    final = tr.final or {}
    meta: Dict[str, Any] = {}
    if final.get("suggestions"):
        meta["suggestions"] = final["suggestions"]
    if final.get("partial"):
        meta["partial"] = True
        meta["unfinished"] = final.get("unfinished") or []
    answer_text = str(final.get("text") or "")
    arts = [_answer_artifact(answer_text, meta or None)]
    if tr.charts:
        arts.append({"artifactId": "charts", "name": "图表",
                     "description": "图表规格（JSON）：type 为图表类型，x / series 为数据。",
                     "parts": [{"data": {"type": "chart", "spec": c}, "mediaType": "application/json"}
                               for c in tr.charts]})
    tables = list(enumerate(tr.tables, 1))
    if policy == "final":
        tables = tables[-1:]
    elif policy == "none":
        tables = []
    if tables:
        desc = ("按执行顺序列出每一步算法产出的结果表（文件名前的序号即步骤号）。" if policy == "all"
                else "按要求只给最后一步的结果表。") + "CSV 下载链接需带同一把钥匙访问。"
        files = [{"step": i, "name": t["name"], "url": f"{base_url}/a2a/files/{task_id}/{t['id']}.csv",
                  "filename": f"{i:02d}_{_safe_filename(t.get('step_name') or t['name'])}.csv"} for i, t in tables]
        if files_ok:
            parts = [{"url": f["url"], "filename": f["filename"], "mediaType": "text/csv",
                      "metadata": {"step": f["step"], "name": f["name"]}} for f in files]
        else:
            parts = [{"data": {"type": "result_tables", "note": "CSV 下载链接需带同一把钥匙（Authorization: Bearer）访问",
                               "files": files}, "mediaType": "application/json"}]
            links = "\n".join(f"- [{f['filename']}]({f['url']})" for f in files)
            arts[0] = _answer_artifact(answer_text + "\n\n**结果表（CSV，需带同一把钥匙下载）**\n" + links, meta or None)
        arts.append({"artifactId": "tables", "name": "结果表", "description": desc,
                     "metadata": {"policy": policy, "steps": len(tr.tables), "as": "files" if files_ok else "links"},
                     "parts": parts})
    return arts


def _safe_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|\r\n]+', "_", name).strip() or "result"


async def _finish(row_id: str, lt: LiveTask, *, state: str, text: str = "",
                  artifacts: Optional[List[Dict[str, Any]]] = None, meta: Optional[Dict[str, Any]] = None,
                  message_id: Optional[int] = None) -> None:
    """先落库、再推终态事件 —— 调用方收到终态后马上查，一定查得到。"""
    async with SessionLocal() as s:
        row = await s.get(A2ATask, row_id)
        if row is None:
            return
        row.state = state
        row.status_text = text
        if artifacts is not None:
            row.artifacts = artifacts
        if meta:
            row.meta = {**(row.meta or {}), **meta}
        if message_id:
            row.message_id = message_id
        row.updated_at = _utcnow()
        await s.commit()
    for a in artifacts or []:
        await lt.emit(P.artifact_update(lt.task_id, lt.context_id, a, last_chunk=True))
    await lt.status(state, text, {k: v for k, v in (meta or {}).items() if k in ("partial", "unfinished")} or None)
    _forget_later(row_id)


async def _execute(task_id: str) -> None:
    from ..api.chat import history_before, persist_user_message, resolve_turn_inputs, start_turn
    from ..api.deps import llm_for
    from fastapi import HTTPException
    from . import access
    from . import files as F

    async with SessionLocal() as s:
        row = await s.get(A2ATask, task_id)
        if row is None or row.state in P.TERMINAL:
            return
        lt = _live_for(row)
        settings = await access.get_settings(s)
        row.state = "working"
        row.attempt = (row.attempt or 0) + 1
        row.updated_at = _utcnow()
        await s.commit()
        restarted = bool((row.meta or {}).get("restarted"))
        await lt.status("working", "服务重启后自动重新执行" if restarted else "开始执行")

        try:
            user = await s.get(User, row.owner_id)
            conv = await s.get(Conversation, row.conversation_id)
            if user is None or conv is None:
                raise F.FileInputError("任务对应的账号或会话已被删除")
            inp = dict(row.input or {})

            # 1) 文件：下载链接、导入数据集；结果写回输入，重跑时不再重复导入
            if not inp.get("files_done"):
                dataset_ids: List[int] = []
                image_rel: Optional[str] = None
                files = list(inp.get("files") or [])
                for i, f in enumerate(files):
                    if f.get("url") and not f.get("path"):
                        await lt.status("working", f"正在下载文件：{f.get('filename') or f['url'][:80]}")
                        f = await F.download(row.owner_id, f, allow_private=settings["allow_private_urls"])
                        files[i] = f
                    if F.is_image(f.get("filename") or "", f.get("media_type") or ""):
                        image_rel = f["path"]
                        continue
                    await lt.status("working", f"正在导入数据文件：{f.get('filename')}")
                    dss = await F.ingest(s, row.owner_id, f)
                    await s.commit()
                    dataset_ids += [d.id for d in dss]
                inp.update({"files": files, "dataset_ids": dataset_ids, "image_rel": image_rel, "files_done": True})
                row.input = inp
                await s.commit()

            # 2) metadata 里点名的已有数据集（按名称或 ID）
            md = inp.get("metadata") or {}
            dataset_ids = list(inp.get("dataset_ids") or [])
            for did in md.get("dataset_ids") or []:
                try:
                    if int(did) not in dataset_ids:
                        dataset_ids.append(int(did))
                except (TypeError, ValueError):
                    pass
            names = md.get("datasets") or md.get("dataset_names") or []
            if isinstance(names, str):
                names = [names]
            missing: List[str] = []
            for nm in names:
                ds = (await s.execute(select(Dataset).where(
                    Dataset.owner_id == row.owner_id, Dataset.name == str(nm)).order_by(Dataset.id.desc()))).scalars().first()
                if ds is None:
                    missing.append(str(nm))
                elif ds.id not in dataset_ids:
                    dataset_ids.append(ds.id)
            if missing:
                raise F.FileInputError(f"账号里没有名为「{'」「'.join(missing)}」的数据集")
            skill_ids = [int(x) for x in md.get("skill_ids") or [] if str(x).isdigit()] or None

            # 3) 和网页端同一套准备逻辑
            datasets, image_ref, image_fresh = await resolve_turn_inputs(
                s, conv, row.owner_id, dataset_ids=dataset_ids, image_ref=inp.get("image_rel"))
            text = inp.get("text") or "请分析这份数据，给出主要特征和结论。"
            if row.user_message_id and await s.get(Message, row.user_message_id) is not None:
                history = await history_before(s, conv.id, row.user_message_id)      # 重跑：沿用上次存的问题
                await s.commit()
            else:
                umsg, history = await persist_user_message(
                    s, conv, text, image_ref=image_ref, datasets=datasets,
                    extra_meta={"source": "a2a", "a2a_task_id": row.id})
                row.user_message_id = umsg.id
                await s.commit()
            user_msg_id = row.user_message_id

            llm = llm_for(user)
            if not llm.is_configured:
                raise F.FileInputError("这把钥匙绑定的账号还没有配置大模型，请管理员在「设置」里为该账号配置。")

            # 4) 开跑，并把事件翻译给 A2A 订阅方
            turn = start_turn(conv.id, row.owner_id, llm=llm, datasets=datasets, history=history, message=text,
                              image_ref=image_ref, image_fresh=image_fresh, skill_ids=skill_ids,
                              interactive=False)   # 调用方是机器：不停下来问，按推荐的输入继续
            _turns[task_id] = turn
            tr = _Translator(lt, settings["show_thought"])
            async for ev in turn.events_from(0):
                if ev is not None:
                    await tr.handle(ev)
            _turns.pop(task_id, None)
            base_url = row.base_url
            conv_id = conv.id
            policy = table_policy(inp.get("text") or "", md)
            files_ok = files_accepted(inp.get("accepted_output_modes"))
        except asyncio.CancelledError:
            _turns.pop(task_id, None)
            if task_id in _cancel_requested:
                _cancel_requested.discard(task_id)
                await _finish(task_id, lt, state="canceled", text="已取消")
                return
            raise
        except (F.FileInputError, HTTPException) as e:
            msg = e.detail if isinstance(e, HTTPException) else str(e)
            await _finish(task_id, lt, state="failed", text=scrub_text(str(msg)))
            return
        except Exception as e:  # noqa: BLE001
            logger.exception("A2A task %s crashed", task_id)
            await _finish(task_id, lt, state="failed", text=scrub_text(f"执行出错：{type(e).__name__}: {e}"))
            return

    # 5) 收尾：找到这轮存下的回答，落库并推终态
    async with SessionLocal() as s:
        mid = (await s.execute(select(Message.id).where(
            Message.conversation_id == conv_id, Message.role == "assistant", Message.id > (user_msg_id or 0))
            .order_by(Message.id).limit(1))).scalar_one_or_none()
    final = tr.final or {}
    if final.get("cancelled"):
        _cancel_requested.discard(task_id)
        await _finish(task_id, lt, state="canceled", text="已停止，已完成部分的结果见交付物",
                      artifacts=_final_artifacts(tr, task_id, base_url, policy, files_ok), message_id=mid,
                      meta={"tables": tr.tables})
    elif not final or final.get("error"):
        await _finish(task_id, lt, state="failed", text=str(final.get("text") or "智能体没有给出回答"),
                      artifacts=_final_artifacts(tr, task_id, base_url, policy, files_ok) if (tr.charts or tr.tables) else [],
                      message_id=mid, meta={"tables": tr.tables})
    else:
        meta: Dict[str, Any] = {"tables": tr.tables}
        if final.get("partial"):
            meta.update({"partial": True, "unfinished": final.get("unfinished") or []})
        await _finish(task_id, lt, state="completed", artifacts=_final_artifacts(tr, task_id, base_url, policy, files_ok),
                      message_id=mid, meta=meta)


# ── 取消 / 关停 / 重启恢复 ───────────────────────────────────────────────────

async def cancel(session, row: A2ATask) -> None:
    if row.state in P.TERMINAL:
        raise P.RpcError(P.TASK_NOT_CANCELABLE, f"任务已结束（{row.state}），不能取消")
    turn = _turns.get(row.id)
    lt = _live_for(row)
    if turn is not None and turn.task is not None:
        _cancel_requested.add(row.id)
        turn.task.cancel()                          # 和网页上的停止按钮一样：已产出的部分会保存
    elif row.id in _exec_tasks:
        _cancel_requested.add(row.id)
        _exec_tasks[row.id].cancel()                # 还在下载 / 导入文件
    else:
        q = _queues.get(row.conversation_id)
        if q and row.id in q:
            q.remove(row.id)
        await _finish(row.id, lt, state="canceled", text="已取消（尚未开始执行）")
        return
    try:
        await asyncio.wait_for(lt.done.wait(), timeout=15)
    except asyncio.TimeoutError:
        pass


async def cancel_all_queued(reason: str) -> int:
    """管理员关闭入口：正在跑的跑完，排队中的取消。"""
    n = 0
    for conv_id, q in list(_queues.items()):
        running = q[0] if q and q[0] in _exec_tasks else None
        for tid in [t for t in list(q) if t != running]:
            q.remove(tid)
            lt = _live.get(tid) or LiveTask(tid, "")
            _live[tid] = lt
            async with SessionLocal() as s:
                row = await s.get(A2ATask, tid)
                if row is not None:
                    lt.context_id = row.context_id
            await _finish(tid, lt, state="canceled", text=reason)
            n += 1
    return n


async def recover() -> int:
    """服务启动时：没跑完的任务按原顺序重新排队；执行次数用完的标失败。"""
    n = 0
    async with SessionLocal() as s:
        rows = (await s.execute(select(A2ATask).where(A2ATask.state.in_(["submitted", "working"]))
                                .order_by(A2ATask.created_at))).scalars().all()
        to_queue: List[A2ATask] = []
        for r in rows:
            if (r.attempt or 0) >= MAX_EXECUTIONS:
                r.state = "failed"
                r.status_text = f"服务重启后已自动重跑 {MAX_EXECUTIONS - 1} 次仍未完成，请重新提交。"
                r.updated_at = _utcnow()
            else:
                if r.state == "working":
                    r.meta = {**(r.meta or {}), "restarted": True}
                r.state = "submitted"
                r.status_text = "服务重启，等待重新执行"
                to_queue.append(r)
        await s.commit()
        for r in to_queue:
            enqueue(r)
            n += 1
    if n:
        logger.info("A2A: re-queued %d unfinished task(s) after restart", n)
    return n


async def recover_when_ready(warm: Dict[str, Any]) -> None:
    while not warm.get("ready"):
        if warm.get("error"):
            return
        await asyncio.sleep(0.5)
    try:
        await recover()
    except Exception:  # noqa: BLE001
        logger.exception("A2A recovery failed")


async def stream(row: A2ATask) -> AsyncIterator[Optional[Dict[str, Any]]]:
    """流式订阅：先给任务快照，再推后续事件，直到结束。"""
    lt = _live.get(row.id)
    start = len(lt.events) if lt is not None else 0
    yield {"task": snapshot(row)}
    if lt is None or lt.done.is_set():
        return
    async for ev in lt.follow(start):
        yield ev


async def wait_done(row: A2ATask) -> None:
    lt = _live.get(row.id)
    if lt is not None:
        await lt.done.wait()
