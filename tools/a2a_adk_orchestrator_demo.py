"""用 Google ADK 搭一个"总调度"智能体，把本智能体当作 A2A 远程子智能体，检验：
  1. 调度智能体能否根据名片上的描述，自己判断该把活交给我们；
  2. 不相关的问题，不会误派给我们；
  3. 能否读懂我们的交付物，以及追问时能否接上同一个上下文。

调度智能体本身用 DeepSeek（经 LiteLLM，读 backend/.env 里的 DEEPSEEK_API_KEY）。
不要装进后端的虚拟环境，单独建一个：
    python -m venv .adk && .adk\\Scripts\\pip install "google-adk[a2a]" litellm
    .adk\\Scripts\\python tools\\a2a_adk_orchestrator_demo.py --key a2a_xxx --file 风洞数据.csv
"""
from __future__ import annotations

import argparse
import asyncio
import mimetypes
import os
import sys
import time
from pathlib import Path

import httpx
from a2a.client import ClientConfig, ClientFactory
from google.adk.agents import LlmAgent
from google.adk.agents.remote_a2a_agent import RemoteA2aAgent
from google.adk.models.lite_llm import LiteLlm
from google.adk.runners import InMemoryRunner
from google.genai import types


def deepseek_key() -> str:
    if os.environ.get("DEEPSEEK_API_KEY"):
        return os.environ["DEEPSEEK_API_KEY"]
    env = Path(__file__).resolve().parents[1] / "backend" / ".env"
    for line in env.read_text(encoding="utf-8").splitlines():
        if line.strip().startswith("DEEPSEEK_API_KEY="):
            return line.split("=", 1)[1].strip().strip('"')
    raise SystemExit("没有找到 DEEPSEEK_API_KEY")


def build(url: str, key: str):
    model = LiteLlm(model="openai/deepseek-v4-flash", api_base="https://api.deepseek.com/v1", api_key=deepseek_key())
    http = httpx.AsyncClient(headers={"Authorization": f"Bearer {key}"}, timeout=httpx.Timeout(600.0))
    analyst = RemoteA2aAgent(
        name="data_analyst",
        # 描述故意只写一句泛泛的话：调度智能体主要靠我们名片里的技能说明来判断
        description="远程智能体（通过 A2A 接入）。",
        agent_card=f"{url}/.well-known/agent-card.json",
        a2a_client_factory=ClientFactory(ClientConfig(httpx_client=http, streaming=True)),
    )
    writer = LlmAgent(
        name="writer", model=model,
        description="写作助手：写诗、写文案、润色文字。不做任何数据计算。",
        instruction="你是写作助手，用中文简短作答。",
    )
    root = LlmAgent(
        name="coordinator", model=model,
        description="总调度",
        instruction=("你是总调度。根据用户的问题，把任务交给最合适的下属智能体（transfer_to_agent），自己不做计算。"
                     "涉及数据分析、试验数据、拟合、统计、画图的交给 data_analyst；写作类交给 writer。"
                     "下属回来结果后，用中文给用户一个简短的总结。"),
        sub_agents=[analyst, writer],
    )
    return root, http


async def ask(runner, user_id, session_id, text, file: str = ""):
    parts = [types.Part(text=text)]
    if file:
        p = Path(file)
        parts.append(types.Part.from_bytes(data=p.read_bytes(), mime_type="text/csv" if p.suffix.lower() == ".csv" else (mimetypes.guess_type(p.name)[0] or "application/octet-stream")))
    t0 = time.monotonic()
    who, last = [], ""
    async for ev in runner.run_async(user_id=user_id, session_id=session_id,
                                     new_message=types.Content(role="user", parts=parts)):
        if ev.author and (not who or who[-1] != ev.author):
            who.append(ev.author)
        for part in (ev.content.parts if ev.content else []) or []:
            if getattr(part, "function_call", None) and part.function_call.name == "transfer_to_agent":
                print(f"   [{ev.author}] 转交 → {part.function_call.args.get('agent_name')}")
            if getattr(part, "text", None) and not getattr(part, "thought", False):
                last = part.text
    print(f"   经手：{' → '.join(who)}   用时 {time.monotonic() - t0:.1f}s")
    print("   最终回复：" + last.strip().replace("\n", " ")[:500])
    return who


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8077")
    ap.add_argument("--key", required=True)
    ap.add_argument("--file", required=True, help="一份攻角扫描数据（CSV）")
    args = ap.parse_args()
    root, http = build(args.url, args.key)
    runner = InMemoryRunner(agent=root, app_name="a2a_probe")
    s = await runner.session_service.create_session(app_name="a2a_probe", user_id="u1")
    ok = True

    print("\n① 带数据文件的分析问题 —— 应交给 data_analyst")
    who = await ask(runner, "u1", s.id, "这是一组风洞攻角扫描数据。取 α ≤ 10° 为线性段，求升力线斜率、失速攻角和最大升阻比。", args.file)
    ok &= "data_analyst" in who

    print("\n② 写作问题 —— 应交给 writer，不该找 data_analyst")
    who = await ask(runner, "u1", s.id, "帮我写一句介绍风洞实验室的宣传语，不超过 20 个字。")
    ok &= "writer" in who and "data_analyst" not in who

    print("\n③ 追问上一道分析题 —— 应再交给 data_analyst，并接上上文")
    who = await ask(runner, "u1", s.id, "刚才那组风洞数据，失速后升力下降了多少？用具体数值回答。")
    ok &= "data_analyst" in who

    await http.aclose()
    print("\n结论：" + ("三项都符合预期" if ok else "有不符合预期的项，见上面输出"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
