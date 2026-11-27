"""A2A 协议的数据格式：内部统一用 1.0 的 JSON 形状，需要时转换成 0.3。

A2A 1.0 以 protobuf 为准，JSON 用 proto3 映射：字段 camelCase，枚举写成字符串
（TASK_STATE_WORKING、ROLE_AGENT），bytes 用 base64。0.3 是旧版 JSON Schema 形状
（kind 区分类型，状态写成 "working"）。两种客户端都可能来，入口按方法名区分：
1.0 用 SendMessage 这种写法，0.3 用 message/send。

对照依据：a2a-sdk 1.3.1 的 types/a2a_pb2.pyi、server/routes/jsonrpc_dispatcher.py、
compat/v0_3/。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

# ── 状态 ────────────────────────────────────────────────────────────────────
TERMINAL = {"completed", "failed", "canceled", "rejected"}

_STATE_V1 = {
    "submitted": "TASK_STATE_SUBMITTED",
    "working": "TASK_STATE_WORKING",
    "completed": "TASK_STATE_COMPLETED",
    "failed": "TASK_STATE_FAILED",
    "canceled": "TASK_STATE_CANCELED",
    "rejected": "TASK_STATE_REJECTED",
    "input-required": "TASK_STATE_INPUT_REQUIRED",
    "auth-required": "TASK_STATE_AUTH_REQUIRED",
}
_STATE_FROM_V1 = {v: k for k, v in _STATE_V1.items()}

# ── JSON-RPC 错误码（与 a2a-sdk utils/errors.py 一致）──────────────────────────
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
TASK_NOT_FOUND = -32001
TASK_NOT_CANCELABLE = -32002
PUSH_NOT_SUPPORTED = -32003
UNSUPPORTED_OPERATION = -32004
CONTENT_TYPE_NOT_SUPPORTED = -32005


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def iso(dt: Optional[datetime]) -> str:
    if dt is None:
        return now_iso()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def new_id() -> str:
    return str(uuid.uuid4())


# ── 1.0 对象构造 ─────────────────────────────────────────────────────────────

def text_part(text: str, media_type: Optional[str] = None) -> Dict[str, Any]:
    p: Dict[str, Any] = {"text": text}
    if media_type:
        p["mediaType"] = media_type
    return p


def agent_message(text: str, task_id: str, context_id: str) -> Dict[str, Any]:
    return {"messageId": new_id(), "role": "ROLE_AGENT", "parts": [text_part(text)],
            "taskId": task_id, "contextId": context_id}


def task_status(state: str, text: str = "", task_id: str = "", context_id: str = "",
                ts: Optional[str] = None) -> Dict[str, Any]:
    st: Dict[str, Any] = {"state": _STATE_V1.get(state, "TASK_STATE_UNSPECIFIED"), "timestamp": ts or now_iso()}
    if text:
        st["message"] = agent_message(text, task_id, context_id)
    return st


def status_update(task_id: str, context_id: str, state: str, text: str = "",
                  metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    ev: Dict[str, Any] = {"taskId": task_id, "contextId": context_id,
                          "status": task_status(state, text, task_id, context_id)}
    if metadata:
        ev["metadata"] = metadata
    return {"statusUpdate": ev}


def artifact_update(task_id: str, context_id: str, artifact: Dict[str, Any], *,
                    append: bool = False, last_chunk: bool = False) -> Dict[str, Any]:
    ev: Dict[str, Any] = {"taskId": task_id, "contextId": context_id, "artifact": artifact}
    if append:
        ev["append"] = True
    if last_chunk:
        ev["lastChunk"] = True
    return {"artifactUpdate": ev}


def build_task(*, task_id: str, context_id: str, state: str, status_text: str = "",
               artifacts: Optional[List[Dict[str, Any]]] = None,
               history: Optional[List[Dict[str, Any]]] = None,
               metadata: Optional[Dict[str, Any]] = None, ts: Optional[str] = None,
               history_length: Optional[int] = None) -> Dict[str, Any]:
    t: Dict[str, Any] = {"id": task_id, "contextId": context_id,
                         "status": task_status(state, status_text, task_id, context_id, ts)}
    if artifacts:
        t["artifacts"] = artifacts
    hist = list(history or [])
    if history_length is not None and history_length >= 0:
        hist = hist[-history_length:] if history_length else []
    if hist:
        t["history"] = hist
    if metadata:
        t["metadata"] = metadata
    return t


# ── 输入解析：把 1.0 / 0.3 的 Message 统一成内部格式 ──────────────────────────

def normalize_message(msg: Any, version: str) -> Dict[str, Any]:
    """→ {message_id, context_id, task_id, text, files:[{raw|url, filename, media_type}],
          data:[...], metadata, v1: 1.0 形状的原消息（用于 Task.history）}"""
    if not isinstance(msg, dict):
        raise RpcError(INVALID_PARAMS, "params.message 必须是对象")
    parts = msg.get("parts")
    if parts is None and version == "0.3":
        parts = msg.get("content")       # 极旧客户端
    if not isinstance(parts, list) or not parts:
        raise RpcError(INVALID_PARAMS, "message.parts 不能为空")

    texts: List[str] = []
    files: List[Dict[str, Any]] = []
    data: List[Any] = []
    v1_parts: List[Dict[str, Any]] = []
    for p in parts:
        if not isinstance(p, dict):
            continue
        if version == "0.3":
            kind = p.get("kind") or ("text" if "text" in p else "file" if "file" in p else "data" if "data" in p else "")
            if kind == "text":
                texts.append(str(p.get("text") or ""))
                v1_parts.append(text_part(str(p.get("text") or "")))
            elif kind == "file":
                f = p.get("file") or {}
                item = {"filename": f.get("name") or "", "media_type": f.get("mimeType") or ""}
                if f.get("bytes"):
                    item["raw"] = f["bytes"]
                elif f.get("uri"):
                    item["url"] = f["uri"]
                files.append(item)
                v1_parts.append(_v1_file_part(item))
            elif kind == "data":
                data.append(p.get("data"))
                v1_parts.append({"data": p.get("data")})
        else:
            if "text" in p:
                texts.append(str(p.get("text") or ""))
                v1_parts.append(text_part(str(p.get("text") or "")))
            elif "raw" in p or "url" in p:
                item = {"filename": p.get("filename") or "", "media_type": p.get("mediaType") or ""}
                if p.get("raw"):
                    item["raw"] = p["raw"]
                elif p.get("url"):
                    item["url"] = p["url"]
                files.append(item)
                v1_parts.append(_v1_file_part(item))
            elif "data" in p:
                data.append(p.get("data"))
                v1_parts.append({"data": p.get("data")})

    text = "\n".join(t for t in texts if t.strip()).strip()
    if not text and not files:
        raise RpcError(INVALID_PARAMS, "消息里没有文字问题，也没有文件")
    return {
        "message_id": msg.get("messageId") or new_id(),
        "context_id": msg.get("contextId") or "",
        "task_id": msg.get("taskId") or "",
        "text": text,
        "files": files,
        "data": data,
        "metadata": msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {},
        "v1": {"messageId": msg.get("messageId") or new_id(), "role": "ROLE_USER", "parts": v1_parts},
    }


def _v1_file_part(item: Dict[str, Any]) -> Dict[str, Any]:
    # Task.history 里不回传大文件内容，只留文件名和类型
    p: Dict[str, Any] = {"filename": item.get("filename") or "file"}
    if item.get("url"):
        p["url"] = item["url"]
    else:
        p["raw"] = ""
    if item.get("media_type"):
        p["mediaType"] = item["media_type"]
    return p


def parse_state_filter(v: Any) -> Optional[str]:
    if not v:
        return None
    return _STATE_FROM_V1.get(str(v)) or (str(v) if str(v) in _STATE_V1 else None)


# ── 1.0 → 0.3 输出转换 ───────────────────────────────────────────────────────

def _v03_state(v1: str) -> str:
    return _STATE_FROM_V1.get(v1, "unknown")


def _v03_part(p: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any]
    if "text" in p:
        out = {"kind": "text", "text": p["text"]}
    elif "data" in p:
        d = p["data"]
        out = {"kind": "data", "data": d if isinstance(d, dict) else {"value": d}}
    else:
        f: Dict[str, Any] = {}
        if p.get("url"):
            f["uri"] = p["url"]
        else:
            f["bytes"] = p.get("raw") or ""
        if p.get("filename"):
            f["name"] = p["filename"]
        if p.get("mediaType"):
            f["mimeType"] = p["mediaType"]
        out = {"kind": "file", "file": f}
    if p.get("metadata"):
        out["metadata"] = p["metadata"]
    return out


def _v03_message(m: Dict[str, Any]) -> Dict[str, Any]:
    out = {"kind": "message", "messageId": m.get("messageId") or new_id(),
           "role": "agent" if m.get("role") == "ROLE_AGENT" else "user",
           "parts": [_v03_part(p) for p in m.get("parts") or []]}
    for k in ("taskId", "contextId", "metadata"):
        if m.get(k):
            out[k] = m[k]
    return out


def _v03_status(st: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"state": _v03_state(st.get("state", "")), "timestamp": st.get("timestamp")}
    if st.get("message"):
        out["message"] = _v03_message(st["message"])
    return out


def _v03_artifact(a: Dict[str, Any]) -> Dict[str, Any]:
    out = {"artifactId": a.get("artifactId"), "parts": [_v03_part(p) for p in a.get("parts") or []]}
    for k in ("name", "description", "metadata"):
        if a.get(k):
            out[k] = a[k]
    return out


def task_to_v03(t: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"kind": "task", "id": t["id"], "contextId": t["contextId"],
                           "status": _v03_status(t["status"])}
    if t.get("artifacts"):
        out["artifacts"] = [_v03_artifact(a) for a in t["artifacts"]]
    if t.get("history"):
        out["history"] = [_v03_message(m) for m in t["history"]]
    if t.get("metadata"):
        out["metadata"] = t["metadata"]
    return out


def stream_to_v03(ev: Dict[str, Any]) -> Dict[str, Any]:
    """1.0 StreamResponse（{task}|{statusUpdate}|{artifactUpdate}）→ 0.3 事件对象。"""
    if "task" in ev:
        return task_to_v03(ev["task"])
    if "statusUpdate" in ev:
        su = ev["statusUpdate"]
        state = _v03_state(su["status"].get("state", ""))
        out = {"kind": "status-update", "taskId": su["taskId"], "contextId": su["contextId"],
               "status": _v03_status(su["status"]),
               "final": state in TERMINAL or state in ("input-required", "auth-required")}
        if su.get("metadata"):
            out["metadata"] = su["metadata"]
        return out
    if "artifactUpdate" in ev:
        au = ev["artifactUpdate"]
        return {"kind": "artifact-update", "taskId": au["taskId"], "contextId": au["contextId"],
                "artifact": _v03_artifact(au["artifact"]),
                "append": bool(au.get("append")), "lastChunk": bool(au.get("lastChunk"))}
    if "message" in ev:
        return _v03_message(ev["message"])
    return ev


def rpc_result(req_id: Any, result: Any) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def rpc_error(req_id: Any, code: int, message: str, data: Any = None) -> Dict[str, Any]:
    err: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}
