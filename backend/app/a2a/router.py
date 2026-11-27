"""A2A 的 HTTP 入口。

对外（入口关闭时一律 404）：
  GET  /.well-known/agent-card.json   名片（1.0 / 0.3 通用）
  GET  /.well-known/agent.json        旧路径（0.2 及更早的客户端）
  POST /a2a                           JSON-RPC：1.0 方法名（SendMessage…）和 0.3 方法名（message/send…）都认
  GET  /a2a/files/{task}/{ds}.csv     结果表下载（带同一把钥匙）

管理员：
  GET/PUT /api/a2a/settings, GET/POST /api/a2a/keys, DELETE /api/a2a/keys/{id},
  GET /api/a2a/tasks, GET /api/a2a/users
"""
from __future__ import annotations

import json
import logging
from typing import Any, AsyncIterator, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..api.deps import current_user, get_db, llm_for
from ..db.models import A2AKey, A2ATask, Dataset, User
from . import access, runner
from . import protocol as P
from .card import build_card

logger = logging.getLogger(__name__)
public_router = APIRouter(tags=["a2a"])
admin_router = APIRouter(prefix="/a2a", tags=["a2a-admin"])

SSE_HEADERS = {"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no", "Connection": "keep-alive"}

_V03_METHODS = {
    "message/send": "SendMessage",
    "message/stream": "SendStreamingMessage",
    "tasks/get": "GetTask",
    "tasks/cancel": "CancelTask",
    "tasks/resubscribe": "SubscribeToTask",
    "agent/getAuthenticatedExtendedCard": "GetExtendedAgentCard",
}
_PUSH_METHODS = {
    "CreateTaskPushNotificationConfig", "GetTaskPushNotificationConfig", "ListTaskPushNotificationConfigs",
    "DeleteTaskPushNotificationConfig", "tasks/pushNotificationConfig/set", "tasks/pushNotificationConfig/get",
    "tasks/pushNotificationConfig/list", "tasks/pushNotificationConfig/delete",
}
_STREAMING = {"SendStreamingMessage", "SubscribeToTask"}


def _not_open() -> JSONResponse:
    return JSONResponse({"detail": "Not Found"}, status_code=404)


# ── 名片 ─────────────────────────────────────────────────────────────────────

async def _card_response(request: Request, session: AsyncSession):
    st = await access.get_settings(session)
    if not st["enabled"]:
        return _not_open()
    return JSONResponse(build_card(access.base_url_for(request, st["public_url"])),
                        headers={"Cache-Control": "no-cache"})


@public_router.get("/.well-known/agent-card.json")
async def agent_card(request: Request, session: AsyncSession = Depends(get_db)):
    return await _card_response(request, session)


@public_router.get("/.well-known/agent.json")
async def agent_card_legacy(request: Request, session: AsyncSession = Depends(get_db)):
    return await _card_response(request, session)


# ── JSON-RPC ─────────────────────────────────────────────────────────────────

def _sse(obj: Dict[str, Any]) -> str:
    return f"data: {json.dumps(obj, ensure_ascii=False, default=str)}\n\n"


async def _owned_task(session: AsyncSession, task_id: Any, user: User) -> A2ATask:
    row = await session.get(A2ATask, str(task_id or ""))
    if row is None or row.owner_id != user.id:
        raise P.RpcError(P.TASK_NOT_FOUND, f"任务不存在：{task_id}")
    return row


@public_router.post("/a2a")
async def rpc(request: Request, session: AsyncSession = Depends(get_db)):
    st = await access.get_settings(session)
    if not st["enabled"]:
        return _not_open()

    req_id: Any = None
    try:
        body = json.loads(await request.body() or b"null")
    except (ValueError, UnicodeDecodeError) as e:
        return JSONResponse(P.rpc_error(None, P.PARSE_ERROR, f"请求不是合法 JSON：{e}"))
    if not isinstance(body, dict):
        return JSONResponse(P.rpc_error(None, P.INVALID_REQUEST, "请求必须是单个 JSON-RPC 对象（不支持批量）"))
    req_id = body.get("id")
    method = str(body.get("method") or "")
    params = body.get("params") or {}
    if body.get("jsonrpc") != "2.0" or not method:
        return JSONResponse(P.rpc_error(req_id, P.INVALID_REQUEST, "需要 jsonrpc=\"2.0\" 和 method"))

    auth = await access.authenticate(session, access.extract_key(request.headers))
    if auth is None:
        return JSONResponse(P.rpc_error(req_id, P.INVALID_REQUEST, "未授权：缺少或无效的 A2A 钥匙（Authorization: Bearer <钥匙>）"),
                            status_code=401, headers={"WWW-Authenticate": "Bearer"})
    key, user = auth

    version = "0.3" if "/" in method else "1.0"
    canonical = _V03_METHODS.get(method, method)
    is_stream = canonical in _STREAMING

    def out_task(t: Dict[str, Any]) -> Dict[str, Any]:
        return P.task_to_v03(t) if version == "0.3" else t

    def out_event(ev: Dict[str, Any]) -> Dict[str, Any]:
        return P.stream_to_v03(ev) if version == "0.3" else ev

    try:
        if method in _PUSH_METHODS:
            raise P.RpcError(P.PUSH_NOT_SUPPORTED, "暂不支持推送通知，请用流式订阅或轮询 GetTask")
        if not isinstance(params, dict):
            raise P.RpcError(P.INVALID_PARAMS, "params 必须是对象")

        if canonical in ("SendMessage", "SendStreamingMessage"):
            norm = P.normalize_message(params.get("message"), version)
            cfg = params.get("configuration") or {}
            norm["accepted_output_modes"] = cfg.get("acceptedOutputModes") or []
            if isinstance(params.get("metadata"), dict):
                norm["metadata"] = {**params["metadata"], **(norm.get("metadata") or {})}
            row = await runner.create_task(session, user=user, key=key, norm=norm, version=version,
                                           base_url=access.base_url_for(request, st["public_url"]))
            runner.enqueue(row)
            if is_stream:
                return _stream_response(req_id, row.id, out_event)
            blocking = not cfg.get("returnImmediately") if version == "1.0" else cfg.get("blocking", True) is not False
            if blocking:
                await runner.wait_done(row)
            await session.refresh(row)
            task = runner.snapshot(row, history_length=cfg.get("historyLength"))
            return JSONResponse(P.rpc_result(req_id, out_task(task) if version == "0.3" else {"task": task}))

        if canonical == "GetTask":
            row = await _owned_task(session, params.get("id"), user)
            return JSONResponse(P.rpc_result(req_id, out_task(runner.snapshot(row, params.get("historyLength")))))

        if canonical == "CancelTask":
            row = await _owned_task(session, params.get("id"), user)
            await runner.cancel(session, row)
            await session.refresh(row)
            return JSONResponse(P.rpc_result(req_id, out_task(runner.snapshot(row))))

        if canonical == "SubscribeToTask":
            row = await _owned_task(session, params.get("id"), user)
            if row.state in P.TERMINAL:
                raise P.RpcError(P.UNSUPPORTED_OPERATION, f"任务已结束（{row.state}），请用 GetTask 查询结果")
            return _stream_response(req_id, row.id, out_event)

        if canonical == "ListTasks" and version == "1.0":
            return JSONResponse(P.rpc_result(req_id, await _list_tasks(session, user, params)))

        if canonical == "GetExtendedAgentCard":
            return JSONResponse(P.rpc_result(req_id, build_card(access.base_url_for(request, st["public_url"]))))

        raise P.RpcError(P.METHOD_NOT_FOUND, f"不支持的方法：{method}")
    except P.RpcError as e:
        err = P.rpc_error(req_id, e.code, e.message, e.data)
        if is_stream:
            async def _one() -> AsyncIterator[str]:
                yield _sse(err)
            return StreamingResponse(_one(), media_type="text/event-stream", headers=SSE_HEADERS)
        return JSONResponse(err)
    except Exception as e:  # noqa: BLE001
        logger.exception("A2A rpc %s failed", method)
        from ..services.storage import scrub_text
        return JSONResponse(P.rpc_error(req_id, P.INTERNAL_ERROR, scrub_text(f"{type(e).__name__}: {e}")))


def _stream_response(req_id: Any, task_id: str, out_event) -> StreamingResponse:
    async def gen() -> AsyncIterator[str]:
        from ..db.base import SessionLocal
        async with SessionLocal() as s:
            row = await s.get(A2ATask, task_id)
        if row is None:
            yield _sse(P.rpc_error(req_id, P.TASK_NOT_FOUND, f"任务不存在：{task_id}"))
            return
        async for ev in runner.stream(row):
            if ev is None:
                yield ": keep-alive\n\n"
            else:
                yield _sse(P.rpc_result(req_id, out_event(ev)))
    return StreamingResponse(gen(), media_type="text/event-stream", headers=SSE_HEADERS)


async def _list_tasks(session: AsyncSession, user: User, params: Dict[str, Any]) -> Dict[str, Any]:
    from sqlalchemy import func
    q = select(A2ATask).where(A2ATask.owner_id == user.id)
    if params.get("contextId"):
        q = q.where(A2ATask.context_id == str(params["contextId"]))
    state = P.parse_state_filter(params.get("status"))
    if state:
        q = q.where(A2ATask.state == state)
    total = (await session.execute(select(func.count()).select_from(q.subquery()))).scalar_one()
    size = max(1, min(int(params.get("pageSize") or 50), 100))
    offset = int(params.get("pageToken") or 0) if str(params.get("pageToken") or "0").isdigit() else 0
    rows = (await session.execute(q.order_by(A2ATask.created_at.desc()).offset(offset).limit(size))).scalars().all()
    nxt = str(offset + size) if offset + size < total else ""
    hl = params.get("historyLength")
    return {"tasks": [runner.snapshot(r, history_length=hl, include_artifacts=bool(params.get("includeArtifacts")))
                      for r in rows],
            "nextPageToken": nxt, "pageSize": size, "totalSize": total}


# ── 结果表下载 ───────────────────────────────────────────────────────────────

@public_router.get("/a2a/files/{task_id}/{dataset_id}.csv")
async def task_file(task_id: str, dataset_id: int, request: Request, session: AsyncSession = Depends(get_db)):
    st = await access.get_settings(session)
    if not st["enabled"]:
        return _not_open()
    auth = await access.authenticate(session, access.extract_key(request.headers))
    if auth is None:
        raise HTTPException(401, "未授权：缺少或无效的 A2A 钥匙", headers={"WWW-Authenticate": "Bearer"})
    _, user = auth
    row = await session.get(A2ATask, task_id)
    if row is None or row.owner_id != user.id or all(
            int(t.get("id", -1)) != dataset_id for t in (row.meta or {}).get("tables") or []):
        raise HTTPException(404, "文件不存在")
    ds = await session.get(Dataset, dataset_id)
    if ds is None or ds.owner_id != user.id:
        raise HTTPException(404, "文件不存在")
    from ..api.artifacts import dataframe_download
    from ..services.datasets import load_dataset_df
    return dataframe_download(load_dataset_df(ds), ds.name, "csv")


# ── 管理员接口 ───────────────────────────────────────────────────────────────

def _admin(user: User) -> None:
    if not user.is_admin:
        raise HTTPException(403, "只有管理员可以管理 A2A 访问")


class SettingsReq(BaseModel):
    enabled: Optional[bool] = None
    public_url: Optional[str] = None
    allow_private_urls: Optional[bool] = None
    show_thought: Optional[bool] = None


@admin_router.get("/settings")
async def get_a2a_settings(request: Request, user: User = Depends(current_user), session: AsyncSession = Depends(get_db)):
    _admin(user)
    st = await access.get_settings(session)
    return {**st, "detected_url": access.base_url_for(request, "")}


@admin_router.put("/settings")
async def put_a2a_settings(body: SettingsReq, request: Request, user: User = Depends(current_user),
                           session: AsyncSession = Depends(get_db)):
    _admin(user)
    was = (await access.get_settings(session))["enabled"]
    st = await access.set_settings(session, body.model_dump())
    canceled = 0
    if was and not st["enabled"]:
        canceled = await runner.cancel_all_queued("管理员已关闭 A2A 访问入口，排队中的任务已取消")
    return {**st, "detected_url": access.base_url_for(request, ""), "canceled_queued": canceled}


@admin_router.get("/users")
async def a2a_users(user: User = Depends(current_user), session: AsyncSession = Depends(get_db)):
    _admin(user)
    rows = (await session.execute(select(User).order_by(User.id))).scalars().all()
    return [{"id": u.id, "email": u.email, "name": u.name, "llm_ready": llm_for(u).is_configured} for u in rows]


def _key_json(k: A2AKey, users: Dict[int, User]) -> Dict[str, Any]:
    u = users.get(k.user_id)
    return {"id": k.id, "name": k.name, "prefix": k.prefix, "user_id": k.user_id,
            "user": (u.name or u.email) if u else "（已删除）", "user_email": u.email if u else "",
            "created_at": P.iso(k.created_at), "last_used_at": P.iso(k.last_used_at) if k.last_used_at else None,
            "revoked": k.revoked_at is not None}


@admin_router.get("/keys")
async def list_keys(user: User = Depends(current_user), session: AsyncSession = Depends(get_db)):
    _admin(user)
    keys = (await session.execute(select(A2AKey).order_by(A2AKey.revoked_at.isnot(None), A2AKey.id.desc()))).scalars().all()
    users = {u.id: u for u in (await session.execute(select(User))).scalars().all()}
    return [_key_json(k, users) for k in keys]


class KeyReq(BaseModel):
    name: str
    user_id: int


@admin_router.post("/keys")
async def create_key(body: KeyReq, user: User = Depends(current_user), session: AsyncSession = Depends(get_db)):
    _admin(user)
    target = await session.get(User, body.user_id)
    if target is None:
        raise HTTPException(400, "绑定的账号不存在")
    row, plain = await access.create_key(session, name=body.name, user_id=target.id, created_by=user.id)
    return {**_key_json(row, {target.id: target}), "key": plain}


@admin_router.delete("/keys/{key_id}")
async def revoke_key(key_id: int, user: User = Depends(current_user), session: AsyncSession = Depends(get_db)):
    _admin(user)
    row = await session.get(A2AKey, key_id)
    if row is None:
        raise HTTPException(404, "钥匙不存在")
    if row.revoked_at is None:
        from datetime import datetime, timezone
        row.revoked_at = datetime.now(timezone.utc)
        await session.commit()
    return {"ok": True}


@admin_router.get("/tasks")
async def recent_tasks(limit: int = 20, user: User = Depends(current_user), session: AsyncSession = Depends(get_db)):
    _admin(user)
    rows = (await session.execute(select(A2ATask).order_by(A2ATask.created_at.desc()).limit(max(1, min(limit, 100))))).scalars().all()
    keys = {k.id: k for k in (await session.execute(select(A2AKey))).scalars().all()}
    owners = {u.id: u for u in (await session.execute(select(User).where(
        User.id.in_({r.owner_id for r in rows})))).scalars().all()} if rows else {}
    out: List[Dict[str, Any]] = []
    for r in rows:
        lt = runner._live.get(r.id)
        state = lt.state if lt is not None and not lt.done.is_set() else r.state
        dur = None
        if r.state in P.TERMINAL and r.updated_at and r.created_at:
            dur = round((r.updated_at - r.created_at).total_seconds(), 1)
        out.append({"id": r.id, "context_id": r.context_id, "conversation_id": r.conversation_id,
                    "key": keys[r.key_id].name if r.key_id in keys else "", "state": state,
                    "text": ((r.input or {}).get("text") or "")[:80], "status_text": (r.status_text or "")[:200],
                    "protocol": r.protocol, "attempt": r.attempt, "created_at": P.iso(r.created_at),
                    "duration_s": dur, "partial": bool((r.meta or {}).get("partial")),
                    "owner_id": r.owner_id,
                    "owner": ((owners[r.owner_id].name or owners[r.owner_id].email) if r.owner_id in owners else ""),
                    "queue_position": (list(runner._queues.get(r.conversation_id) or []).index(r.id)
                                       if state == "submitted" and r.id in (runner._queues.get(r.conversation_id) or []) else None)})
    return out
