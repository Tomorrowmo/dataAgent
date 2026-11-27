"""首页示例问题回归：按网页端的方式逐个跑一遍（按名称上传样例数据 → 新建会话 →
POST /send → 读完 SSE），每个问题写一份 JSON（步骤、结论、卡片上的预期数值），
再人工对照结论和预期。项目约定：首页第一个示例问题必须能跑通。

先导出和网页端完全一致的样例数据与问题（在仓库根目录）：
    node tools/home_examples_dump.cjs web tmp/home_examples
再跑（后端需在 8077 运行；每次注册一个新账号，所以用的是最新的预置数据）：
    backend/.venv/Scripts/python tools/home_examples_run.py r1 [w1 w2 ...]
结果在 tmp/home_examples/results_<label>/。
"""
import asyncio
import json
import sys
import time
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parents[1] / "tmp" / "home_examples"
B = "http://127.0.0.1:8077"
LABEL = sys.argv[1]
ONLY = set(sys.argv[2:])
OUT = HERE / f"results_{LABEL}"
OUT.mkdir(exist_ok=True)


async def account(c: httpx.AsyncClient) -> dict:
    email = f"examples-{LABEL}-{int(time.time())}@example.com"
    r = await c.post(f"{B}/api/auth/signup", json={"email": email, "name": "案例回归", "password": "examples-123456"})
    r.raise_for_status()
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def ensure(c, h, name, cache, lock):
    async with lock:
        if name in cache:
            return cache[name]
        ds = [d for d in (await c.get(f"{B}/api/datasets", headers=h)).json() if d["name"] == name]
        if ds:
            cache[name] = ds[0]["id"]
            return cache[name]
        data = (HERE / "csv" / f"{name}.csv").read_bytes()
        r = await c.post(f"{B}/api/datasets", headers=h, files={"file": (f"{name}.csv", data, "text/csv")})
        r.raise_for_status()
        j = r.json()
        cache[name] = (j.get("dataset") or j["datasets"][0])["id"]
        return cache[name]


async def run_q(c, h, q, cache, lock, sem):
    async with sem:
        ids = [await ensure(c, h, n, cache, lock) for n in q["samples"]]
        conv = (await c.post(f"{B}/api/chat/conversations", headers=h, json={})).json()["id"]
        t0 = time.monotonic()
        events = []
        async with c.stream("POST", f"{B}/api/chat/conversations/{conv}/send", headers=h, timeout=None,
                            json={"message": q["text"], "dataset_id": ids[0], "dataset_ids": ids, "skill_ids": []}) as r:
            if r.status_code != 200:
                rec = {"id": q["id"], "http": r.status_code, "body": (await r.aread()).decode("utf-8", "ignore")}
                (OUT / f"{q['id']}.json").write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
                print(q["id"], "HTTP", r.status_code)
                return
            async for line in r.aiter_lines():
                if line.startswith("data:"):
                    events.append(json.loads(line[5:]))
        dt = time.monotonic() - t0
        final = next((e["payload"] for e in reversed(events) if e["kind"] == "final"), {})
        steps = []
        for e in events:
            if e["kind"] == "tool_call":
                a = e["payload"]
                steps.append({"action": a.get("action"), "slug": (a.get("args") or {}).get("slug"),
                              "params": (a.get("args") or {}).get("params")})
            elif e["kind"] == "tool_result" and steps:
                res = e["payload"].get("result") or {}
                steps[-1]["status"] = res.get("status")
                steps[-1]["error"] = (res.get("error") or "")[:300]
                steps[-1]["kind"] = res.get("kind")
                steps[-1]["summary"] = json.dumps(res.get("summary"), ensure_ascii=False, default=str)[:600] if res.get("summary") else None
        prog = [e["payload"].get("msg") for e in events if e["kind"] == "progress" and e["payload"].get("phase") in ("wrapup",)]
        charts = sum(1 for s in steps if s.get("kind") in ("chart", "chart_batch") and s.get("status") == "ok")
        rec = {"id": q["id"], "tab": q["tab"], "question": q["text"], "conv": conv, "seconds": round(dt, 1),
               "error": bool(final.get("error")), "partial": bool(final.get("partial")), "charts": charts,
               "steps": steps, "fallback_msgs": prog, "answer": final.get("text", ""), "expected": q["kpis"],
               "expected_chain": q["chain"]}
        (OUT / f"{q['id']}.json").write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
        bad = sum(1 for s in steps if s.get("status") == "error")
        print(f"{q['id']:>3} {dt:6.1f}s err={rec['error']} partial={rec['partial']} steps={len(steps)} failed_steps={bad} charts={charts}", flush=True)


async def main():
    qs = json.loads((HERE / "questions.json").read_text(encoding="utf-8"))
    if ONLY:
        qs = [q for q in qs if q["id"] in ONLY]
    async with httpx.AsyncClient(timeout=120) as c:
        h = await account(c)
        cache, lock, sem = {}, asyncio.Lock(), asyncio.Semaphore(3)
        await asyncio.gather(*(run_q(c, h, q, cache, lock, sem) for q in qs))


asyncio.run(main())
