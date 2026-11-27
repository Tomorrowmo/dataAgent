"""用 Google 官方 A2A SDK 当"另一个智能体"，调用本智能体做端到端联调。

不要装进后端的虚拟环境（SDK 依赖较新的 starlette/pydantic，会和后端冲突），单独建一个：
    python -m venv .a2a-client && .a2a-client\\Scripts\\pip install a2a-sdk==1.3.1
    .a2a-client\\Scripts\\python tools\\a2a_client_demo.py --url http://127.0.0.1:8077 --key a2a_xxx \\
        --dataset 示例·风洞攻角扫描 --question "取 α ≤ 10° 为线性段，求升力线斜率、失速攻角和最大升阻比" \\
        --followup "把升力曲线画出来"

可选：--file 本地数据文件（随消息一起发送）、--cancel-after 秒（中途取消，验证部分结果保存）、
--no-stream（走阻塞式 SendMessage）。
"""
from __future__ import annotations

import argparse
import asyncio
import mimetypes
import sys
import time
import uuid
from pathlib import Path

import httpx
from google.protobuf.json_format import MessageToDict
from google.protobuf.struct_pb2 import Struct

from a2a.client import ClientConfig, create_client
from a2a.types import Message, Part, Role, SendMessageRequest, TaskState

STATE_CN = {
    "TASK_STATE_SUBMITTED": "排队中", "TASK_STATE_WORKING": "执行中", "TASK_STATE_COMPLETED": "已完成",
    "TASK_STATE_FAILED": "失败", "TASK_STATE_CANCELED": "已取消", "TASK_STATE_REJECTED": "已拒绝",
}


def build_request(question: str, *, context_id: str = "", file: str = "", dataset: str = "",
                  return_immediately: bool = False) -> SendMessageRequest:
    parts = [Part(text=question)]
    if file:
        p = Path(file)
        parts.append(Part(raw=p.read_bytes(), filename=p.name,
                          media_type=mimetypes.guess_type(p.name)[0] or "application/octet-stream"))
    msg = Message(message_id=str(uuid.uuid4()), role=Role.ROLE_USER, parts=parts)
    if context_id:
        msg.context_id = context_id
    if dataset:
        md = Struct()
        md.update({"datasets": [dataset]})
        msg.metadata.CopyFrom(md)
    req = SendMessageRequest(message=msg)
    if return_immediately:
        req.configuration.return_immediately = True
    return req


async def run_one(client, req: SendMessageRequest, *, cancel_after: float = 0.0) -> dict:
    t0 = time.monotonic()
    task_id = ""
    ctx = ""
    state = ""
    answer = ""
    artifacts: dict = {}
    cancel_task = None
    async for ev in client.send_message(req):
        which = ev.WhichOneof("payload")
        el = f"[{time.monotonic() - t0:6.1f}s]"
        if which == "task":
            task_id, ctx = ev.task.id, ev.task.context_id
            state = TaskState.Name(ev.task.status.state)
            print(f"{el} 任务已创建 id={task_id[:8]}… context={ctx[:8]}… 状态={STATE_CN.get(state, state)}")
            for a in ev.task.artifacts:
                artifacts[a.artifact_id] = a
            if cancel_after and cancel_task is None:
                async def _cancel(tid=task_id):
                    await asyncio.sleep(cancel_after)
                    print(f"\n>>> {cancel_after}s 到，发送 CancelTask")
                    from a2a.types import CancelTaskRequest
                    await client.cancel_task(CancelTaskRequest(id=tid))
                cancel_task = asyncio.create_task(_cancel())
        elif which == "status_update":
            su = ev.status_update
            state = TaskState.Name(su.status.state)
            text = "".join(p.text for p in su.status.message.parts)
            if answer:
                print()
                answer = ""
            print(f"{el} {STATE_CN.get(state, state)}  {text}")
        elif which == "artifact_update":
            au = ev.artifact_update
            a = au.artifact
            if a.artifact_id == "answer" and not au.last_chunk:
                chunk = "".join(p.text for p in a.parts)
                if not au.append:
                    print(f"{el} 回答（流式）：", end="")
                print(chunk, end="", flush=True)
                answer += chunk
            else:
                artifacts[a.artifact_id] = a
        elif which == "message":
            print(f"{el} 消息：", "".join(p.text for p in ev.message.parts))
    if cancel_task is not None and not cancel_task.done():
        cancel_task.cancel()
    print(f"\n== 结束：{STATE_CN.get(state, state)}，用时 {time.monotonic() - t0:.1f}s ==")
    for aid, a in artifacts.items():
        if aid == "answer":
            print("\n—— 分析结论 ——\n" + "".join(p.text for p in a.parts))
            if a.metadata:
                print("（metadata：", MessageToDict(a.metadata), "）")
        elif aid == "charts":
            print(f"\n—— 图表：{len(a.parts)} 张 ——")
            for p in a.parts:
                spec = MessageToDict(p.data).get("spec", {})
                print(f"  · {spec.get('title') or spec.get('type')}")
        elif aid == "tables":
            print(f"\n—— 结果表：{len(a.parts)} 个 ——")
            for p in a.parts:
                print(f"  · {p.filename}  {p.url}")
    return {"task_id": task_id, "context_id": ctx, "state": state, "artifacts": artifacts}


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8077")
    ap.add_argument("--key", required=True)
    ap.add_argument("--question", required=True)
    ap.add_argument("--dataset", default="")
    ap.add_argument("--file", default="")
    ap.add_argument("--followup", default="")
    ap.add_argument("--cancel-after", type=float, default=0.0)
    ap.add_argument("--no-stream", action="store_true")
    args = ap.parse_args()

    http = httpx.AsyncClient(headers={"Authorization": f"Bearer {args.key}"}, timeout=httpx.Timeout(600.0))
    # 声明能接收 CSV 文件 → 结果表以文件形式返回；不声明则以"链接 + 结构化数据"返回（见 runner.files_accepted）
    client = await create_client(args.url, ClientConfig(httpx_client=http, streaming=not args.no_stream,
                                                        accepted_output_modes=["text/markdown", "application/json", "text/csv"]))
    card = client._card  # noqa: SLF001 — 只为打印
    print(f"名片：{card.name}  v{card.version}  技能：{', '.join(s.name for s in card.skills)}")
    print(f"接口：{[(i.protocol_binding, i.protocol_version, i.url) for i in card.supported_interfaces]}\n")

    r1 = await run_one(client, build_request(args.question, file=args.file, dataset=args.dataset),
                       cancel_after=args.cancel_after)
    if args.followup and r1["context_id"]:
        print("\n\n######## 同一上下文追问 ########\n")
        await run_one(client, build_request(args.followup, context_id=r1["context_id"], dataset=args.dataset))

    tables = r1["artifacts"].get("tables")
    if tables and tables.parts:
        r = await http.get(tables.parts[0].url)
        print(f"\n下载结果表：HTTP {r.status_code}，{len(r.content)} 字节，前两行：")
        print("\n".join(r.content.decode("utf-8-sig").splitlines()[:2]))
    await client.close()
    await http.aclose()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
