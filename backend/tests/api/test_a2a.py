"""A2A（Agent2Agent）对外访问：开关、钥匙、1.0 / 0.3 两种协议、排队、取消、重启恢复。

智能体本身用假的 run_turn 代替（和 test_step5_turn_detached 一样），这里只验证
A2A 适配层的行为；真实大模型的端到端联调见 tools/a2a_client_demo.py。
"""
import asyncio
import base64
import json
import time
from types import SimpleNamespace

import pytest

from .conftest import first_dataset, signup


class _FakeLLM:
    is_configured = True
    model = "fake"


CALLS: list = []


def _fake_run_turn(delay: float = 0.05, *, chart: bool = True, derived_id=None, error: bool = False):
    async def run_turn(**kw):
        CALLS.append({"message": kw["user_message"], "history": list(kw["history"]),
                      "datasets": [d.id for d in kw.get("datasets") or []]})
        await asyncio.sleep(delay)
        yield SimpleNamespace(kind="progress", payload={"phase": "llm_call", "step": 1})
        yield SimpleNamespace(kind="tool_call", payload={"action": "run_tool", "args": {"slug": "describe"}})
        yield SimpleNamespace(kind="progress", payload={"phase": "tool_start", "step": 1, "action": "run_tool"})
        res = {"status": "ok"}
        if chart:
            res.update({"kind": "chart", "chart": {"type": "line", "x": [1, 2], "series": [{"name": "CL", "values": [0.1, 0.2]}]}})
        if derived_id:
            res["derived_dataset"] = {"id": derived_id, "name": "示例 · 结果"}
        yield SimpleNamespace(kind="tool_result", payload={"action": "run_tool", "result": res})
        await asyncio.sleep(delay)
        yield SimpleNamespace(kind="answer_delta", payload={"text": "升力线斜率"})
        yield SimpleNamespace(kind="answer_delta", payload={"text": "升力线斜率 0.1/度"})
        if error:
            yield SimpleNamespace(kind="final", payload={"text": "**Agent error:** boom", "error": True})
        else:
            yield SimpleNamespace(kind="final", payload={"text": f"回答：{kw['user_message']}"})
    return run_turn


@pytest.fixture()
def a2a(client, monkeypatch):
    """开启入口、建一把钥匙，返回调用工具。"""
    import app.api.chat as chat
    import app.api.deps as deps
    monkeypatch.setattr(deps, "llm_for", lambda user: _FakeLLM())
    monkeypatch.setattr(chat, "run_turn", _fake_run_turn())
    CALLS.clear()

    admin = signup(client, "admin")
    _make_admin(client, admin["id"])
    user = signup(client, "agentuser")
    r = client.put("/api/a2a/settings", headers=admin["h"], json={"enabled": True})
    assert r.status_code == 200 and r.json()["enabled"], r.text
    r = client.post("/api/a2a/keys", headers=admin["h"], json={"name": "测试智能体", "user_id": user["id"]})
    assert r.status_code == 200, r.text
    key = r.json()["key"]
    assert key.startswith("a2a_")

    def rpc(method, params, *, version_header=True, k=None):
        h = {"Authorization": f"Bearer {k or key}"}
        if version_header:
            h["A2A-Version"] = "1.0"
        return client.post("/a2a", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})

    return SimpleNamespace(admin=admin, user=user, key=key, rpc=rpc, chat=chat, monkeypatch=monkeypatch)


def _make_admin(client, uid):
    async def go():
        from app.db.base import SessionLocal
        from app.db.models import User
        async with SessionLocal() as s:
            u = await s.get(User, uid)
            u.is_admin = True
            await s.commit()
    client.portal.call(go)


def _msg(text, **kw):
    m = {"messageId": f"m-{time.time_ns()}", "role": "ROLE_USER", "parts": [{"text": text}]}
    m.update(kw)
    return m


def _sse_events(body: str):
    return [json.loads(line[5:].strip()) for line in body.splitlines() if line.startswith("data:")]


def _wait_state(a2a, task_id, states, timeout=15.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        t = a2a.rpc("GetTask", {"id": task_id}).json()["result"]
        if t["status"]["state"] in states:
            return t
        time.sleep(0.1)
    raise AssertionError(f"task {task_id} never reached {states}: {t}")


# ── 开关 / 名片 / 认证 ───────────────────────────────────────────────────────

def test_switch_off_hides_everything(client, a2a):
    assert client.get("/.well-known/agent-card.json").status_code == 200
    client.put("/api/a2a/settings", headers=a2a.admin["h"], json={"enabled": False})
    assert client.get("/.well-known/agent-card.json").status_code == 404
    assert a2a.rpc("GetTask", {"id": "x"}).status_code == 404
    client.put("/api/a2a/settings", headers=a2a.admin["h"], json={"enabled": True})
    assert client.get("/.well-known/agent-card.json").status_code == 200


def test_card_serves_both_versions(client, a2a):
    c = client.get("/.well-known/agent-card.json").json()
    assert c["supportedInterfaces"][0]["protocolVersion"] == "1.0"
    assert c["supportedInterfaces"][0]["url"].endswith("/a2a")
    assert c["capabilities"]["streaming"] is True
    assert c["securitySchemes"]["bearer"]["httpAuthSecurityScheme"]["scheme"] == "bearer"
    # 0.3 字段
    assert c["url"].endswith("/a2a") and c["protocolVersion"].startswith("0.3") and c["security"] == [{"bearer": []}]
    assert any("升力线斜率" in e for s in c["skills"] for e in s["examples"])
    assert client.get("/.well-known/agent.json").json()["name"] == c["name"]


def test_admin_only_and_auth(client, a2a):
    assert client.get("/api/a2a/settings", headers=a2a.user["h"]).status_code == 403
    r = client.post("/a2a", json={"jsonrpc": "2.0", "id": 1, "method": "GetTask", "params": {"id": "x"}})
    assert r.status_code == 401 and r.json()["error"]["code"] == -32600
    assert a2a.rpc("GetTask", {"id": "x"}, k="a2a_wrong").status_code == 401
    # 吊销后不能再用
    keys = client.get("/api/a2a/keys", headers=a2a.admin["h"]).json()
    kid = next(k["id"] for k in keys if k["name"] == "测试智能体" and not k["revoked"])
    client.delete(f"/api/a2a/keys/{kid}", headers=a2a.admin["h"])
    assert a2a.rpc("GetTask", {"id": "x"}).status_code == 401


def test_unknown_method_and_push(a2a):
    assert a2a.rpc("Nope", {}).json()["error"]["code"] == -32601
    assert a2a.rpc("CreateTaskPushNotificationConfig", {}).json()["error"]["code"] == -32003
    assert a2a.rpc("GetTask", {"id": "missing"}).json()["error"]["code"] == -32001


# ── 1.0：发送、交付物、查询 ──────────────────────────────────────────────────

def test_send_blocking_v1_with_artifacts_and_file(client, a2a):
    ds = first_dataset(client, a2a.user)
    a2a.monkeypatch.setattr(a2a.chat, "run_turn", _fake_run_turn(derived_id=ds["id"]))
    r = a2a.rpc("SendMessage", {"message": _msg("求升力线斜率"),
                                "configuration": {"acceptedOutputModes": ["text/markdown", "application/json", "text/csv"]}})
    assert r.status_code == 200, r.text
    task = r.json()["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    arts = {a["artifactId"]: a for a in task["artifacts"]}
    assert arts["answer"]["parts"][0]["text"] == "回答：求升力线斜率"
    assert arts["charts"]["parts"][0]["data"]["spec"]["type"] == "line"
    url = arts["tables"]["parts"][0]["url"]
    assert url.endswith(f"/a2a/files/{task['id']}/{ds['id']}.csv")
    assert arts["tables"]["parts"][0]["filename"].startswith("01_")
    assert task["history"][0]["parts"][0]["text"] == "求升力线斜率"
    assert task["metadata"]["conversationId"]

    path = url.split("://", 1)[1].split("/", 1)[1]
    assert client.get("/" + path).status_code == 401
    f = client.get("/" + path, headers={"Authorization": f"Bearer {a2a.key}"})
    assert f.status_code == 200 and "text/csv" in f.headers["content-type"]

    # 结束很久以后也查得到（从库里读）
    from app.a2a import runner
    runner._live.pop(task["id"], None)
    got = a2a.rpc("GetTask", {"id": task["id"], "historyLength": 0}).json()["result"]
    assert got["status"]["state"] == "TASK_STATE_COMPLETED" and "history" not in got
    assert {a["artifactId"] for a in got["artifacts"]} == {"answer", "charts", "tables"}

    lst = a2a.rpc("ListTasks", {"contextId": task["contextId"]}).json()["result"]
    assert lst["totalSize"] == 1 and lst["tasks"][0]["id"] == task["id"]

    # 会话在网页上可见，并标了来源
    convs = client.get("/api/chat/conversations", headers=a2a.user["h"]).json()
    assert any(c["id"] == task["metadata"]["conversationId"] for c in convs)


def test_agent_error_becomes_failed(a2a):
    a2a.monkeypatch.setattr(a2a.chat, "run_turn", _fake_run_turn(error=True, chart=False))
    task = a2a.rpc("SendMessage", {"message": _msg("坏问题")}).json()["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_FAILED"
    assert "boom" in task["status"]["message"]["parts"][0]["text"]


def test_streaming_v1(client, a2a):
    r = a2a.rpc("SendStreamingMessage", {"message": _msg("流式问题")})
    assert r.headers["content-type"].startswith("text/event-stream")
    evs = [e["result"] for e in _sse_events(r.text)]
    assert "task" in evs[0]
    kinds = [next(iter(e)) for e in evs]
    assert "statusUpdate" in kinds and "artifactUpdate" in kinds
    assert evs[-1]["statusUpdate"]["status"]["state"] == "TASK_STATE_COMPLETED"
    # 增量文本：紧挨着的两段合并（≤ 4 次/秒），最终交付物整体替换
    deltas = [e["artifactUpdate"] for e in evs if "artifactUpdate" in e and e["artifactUpdate"]["artifact"]["artifactId"] == "answer"]
    assert deltas[0]["artifact"]["parts"][0]["text"] == "升力线斜率" and not deltas[0].get("append")
    assert len(deltas) == 2          # the second delta came within 0.25 s → coalesced away
    assert deltas[-1]["artifact"]["parts"][0]["text"] == "回答：流式问题" and deltas[-1].get("lastChunk")
    msgs = [e["statusUpdate"]["status"].get("message", {}).get("parts", [{}])[0].get("text", "")
            for e in evs if "statusUpdate" in e]
    assert any("正在执行" in m for m in msgs)


# ── 0.3 兼容 ─────────────────────────────────────────────────────────────────

def test_v03_send_and_stream(a2a):
    m = {"kind": "message", "messageId": "m03", "role": "user", "parts": [{"kind": "text", "text": "旧版问题"}]}
    t = a2a.rpc("message/send", {"message": m}, version_header=False).json()["result"]
    assert t["kind"] == "task" and t["status"]["state"] == "completed"
    ans = next(a for a in t["artifacts"] if a["artifactId"] == "answer")
    assert ans["parts"][0] == {"kind": "text", "text": "回答：旧版问题"}
    assert t["history"][0]["role"] == "user"

    r = a2a.rpc("message/stream", {"message": {**m, "messageId": "m04", "contextId": t["contextId"]}}, version_header=False)
    evs = [e["result"] for e in _sse_events(r.text)]
    assert evs[0]["kind"] == "task"
    assert evs[-1]["kind"] == "status-update" and evs[-1]["final"] is True and evs[-1]["status"]["state"] == "completed"
    assert t["contextId"] == evs[0]["contextId"]
    g = a2a.rpc("tasks/get", {"id": t["id"]}, version_header=False).json()["result"]
    assert g["status"]["state"] == "completed"


# ── 排队 / 取消 / 文件 ───────────────────────────────────────────────────────

def test_same_context_queues_in_order_with_context(a2a):
    a2a.monkeypatch.setattr(a2a.chat, "run_turn", _fake_run_turn(delay=0.3, chart=False))
    t1 = a2a.rpc("SendMessage", {"message": _msg("第一问"), "configuration": {"returnImmediately": True}}).json()["result"]["task"]
    ctx = t1["contextId"]
    t2 = a2a.rpc("SendMessage", {"message": _msg("第二问", contextId=ctx), "configuration": {"returnImmediately": True}}).json()["result"]["task"]
    t3 = a2a.rpc("SendMessage", {"message": _msg("第三问", contextId=ctx), "configuration": {"returnImmediately": True}}).json()["result"]["task"]
    assert t3["status"]["state"] == "TASK_STATE_SUBMITTED" and t3["metadata"]["queuePosition"] >= 1
    # 取消排在最后的那个
    c = a2a.rpc("CancelTask", {"id": t3["id"]}).json()["result"]
    assert c["status"]["state"] == "TASK_STATE_CANCELED"
    assert a2a.rpc("CancelTask", {"id": t3["id"]}).json()["error"]["code"] == -32002
    _wait_state(a2a, t2["id"], {"TASK_STATE_COMPLETED"})
    order = [c["message"] for c in CALLS]
    assert order == ["第一问", "第二问"]
    # 第二问执行时能看到第一问的问答
    assert [h["content"] for h in CALLS[1]["history"]] == ["第一问", "回答：第一问"]


def test_cancel_running_task(a2a):
    a2a.monkeypatch.setattr(a2a.chat, "run_turn", _fake_run_turn(delay=2.0, chart=False))
    t = a2a.rpc("SendMessage", {"message": _msg("慢问题"), "configuration": {"returnImmediately": True}}).json()["result"]["task"]
    _wait_state(a2a, t["id"], {"TASK_STATE_WORKING"})
    time.sleep(0.3)
    c = a2a.rpc("CancelTask", {"id": t["id"]}).json()["result"]
    assert c["status"]["state"] == "TASK_STATE_CANCELED"


def test_file_part_becomes_dataset(a2a):
    csv = "alpha,CL\n0,0.0\n2,0.2\n4,0.4\n6,0.6\n"
    part = {"raw": base64.b64encode(csv.encode()).decode(), "filename": "polar.csv", "mediaType": "text/csv"}
    m = {"messageId": "mf", "role": "ROLE_USER", "parts": [{"text": "算斜率"}, part]}
    task = a2a.rpc("SendMessage", {"message": m}).json()["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_COMPLETED", task
    assert len(CALLS[-1]["datasets"]) == 1


def test_bad_file_fails_cleanly(a2a):
    part = {"raw": base64.b64encode(b"\x00\x01\x02binary").decode(), "filename": "x.weird"}
    task = a2a.rpc("SendMessage", {"message": {"messageId": "mb", "role": "ROLE_USER",
                                               "parts": [{"text": "看看"}, part]}}).json()["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_FAILED"
    assert "无法解析文件" in task["status"]["message"]["parts"][0]["text"]


def test_private_url_rejected(a2a):
    part = {"url": "http://127.0.0.1:1/data.csv", "filename": "data.csv"}
    task = a2a.rpc("SendMessage", {"message": {"messageId": "mu", "role": "ROLE_USER",
                                               "parts": [{"text": "看看"}, part]}}).json()["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_FAILED"
    assert "内网" in task["status"]["message"]["parts"][0]["text"]


def test_dataset_by_name_in_metadata(client, a2a):
    ds = first_dataset(client, a2a.user)
    m = _msg("分析它", metadata={"datasets": [ds["name"]]})
    task = a2a.rpc("SendMessage", {"message": m}).json()["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    assert CALLS[-1]["datasets"] == [ds["id"]]
    bad = a2a.rpc("SendMessage", {"message": _msg("分析它", metadata={"datasets": ["不存在的数据"]})}).json()["result"]["task"]
    assert bad["status"]["state"] == "TASK_STATE_FAILED"


def test_web_send_blocked_while_a2a_queue_busy(client, a2a):
    a2a.monkeypatch.setattr(a2a.chat, "run_turn", _fake_run_turn(delay=1.0, chart=False))
    t = a2a.rpc("SendMessage", {"message": _msg("占住会话"), "configuration": {"returnImmediately": True}}).json()["result"]["task"]
    cid = t["metadata"]["conversationId"]
    r = client.post(f"/api/chat/conversations/{cid}/send", headers=a2a.user["h"], json={"message": "网页插话"})
    assert r.status_code == 409
    _wait_state(a2a, t["id"], {"TASK_STATE_COMPLETED"})


def test_disable_cancels_queued(client, a2a):
    a2a.monkeypatch.setattr(a2a.chat, "run_turn", _fake_run_turn(delay=0.8, chart=False))
    t1 = a2a.rpc("SendMessage", {"message": _msg("一"), "configuration": {"returnImmediately": True}}).json()["result"]["task"]
    t2 = a2a.rpc("SendMessage", {"message": _msg("二", contextId=t1["contextId"]),
                                 "configuration": {"returnImmediately": True}}).json()["result"]["task"]
    r = client.put("/api/a2a/settings", headers=a2a.admin["h"], json={"enabled": False}).json()
    assert r["canceled_queued"] >= 1
    client.put("/api/a2a/settings", headers=a2a.admin["h"], json={"enabled": True})
    assert _wait_state(a2a, t2["id"], {"TASK_STATE_CANCELED"})
    assert _wait_state(a2a, t1["id"], {"TASK_STATE_COMPLETED"})


# ── 重启恢复 ─────────────────────────────────────────────────────────────────

def test_restart_requeues_unfinished(client, a2a):
    from app.a2a import runner
    t = a2a.rpc("SendMessage", {"message": _msg("重启前的问题")}).json()["result"]["task"]
    cid = t["metadata"]["conversationId"]

    async def fake_crash(attempt):
        from app.db.base import SessionLocal
        from app.db.models import A2ATask
        async with SessionLocal() as s:
            row = A2ATask(id=f"crash-{attempt}-{time.time_ns()}", context_id=t["contextId"], conversation_id=cid,
                          owner_id=a2a.user["id"], key_id=None, state="working", attempt=attempt,
                          input={"text": "被中断的问题", "files": [], "v1": {"role": "ROLE_USER", "parts": [{"text": "被中断的问题"}]}},
                          artifacts=[], meta={})
            s.add(row)
            await s.commit()
            return row.id
    alive = client.portal.call(fake_crash, 1)
    dead = client.portal.call(fake_crash, 3)
    client.portal.call(runner.recover)
    done = _wait_state(a2a, alive, {"TASK_STATE_COMPLETED"})
    assert done["metadata"].get("restarted") is True
    gone = a2a.rpc("GetTask", {"id": dead}).json()["result"]
    assert gone["status"]["state"] == "TASK_STATE_FAILED"


def test_admin_recent_tasks(client, a2a):
    a2a.rpc("SendMessage", {"message": _msg("记录一下")})
    rows = client.get("/api/a2a/tasks", headers=a2a.admin["h"]).json()
    assert rows and rows[0]["text"] == "记录一下" and rows[0]["key"] == "测试智能体"
    users = client.get("/api/a2a/users", headers=a2a.admin["h"]).json()
    assert any(u["id"] == a2a.user["id"] for u in users)


def test_result_table_policy(client, a2a):
    from app.a2a.runner import table_policy
    assert table_policy("求斜率", {}) == "all"
    assert table_policy("求斜率，只要最终结果表", {}) == "final"
    assert table_policy("不要中间表", {}) == "final"
    assert table_policy("只要结论，不要结果表", {}) == "none"
    assert table_policy("随便", {"result_tables": "none"}) == "none"
    ds = first_dataset(client, a2a.user)
    a2a.monkeypatch.setattr(a2a.chat, "run_turn", _fake_run_turn(derived_id=ds["id"]))
    t = a2a.rpc("SendMessage", {"message": _msg("求斜率", metadata={"result_tables": "none"})}).json()["result"]["task"]
    assert "tables" not in {a["artifactId"] for a in t["artifacts"]}


def test_tables_as_links_when_caller_did_not_ask_for_files(client, a2a):
    """Google ADK sends no acceptedOutputModes and its text-only orchestrator crashes
    on FileParts with a URL — so by default tables go out as data + links in the text."""
    ds = first_dataset(client, a2a.user)
    a2a.monkeypatch.setattr(a2a.chat, "run_turn", _fake_run_turn(derived_id=ds["id"]))
    t = a2a.rpc("SendMessage", {"message": _msg("求斜率")}).json()["result"]["task"]
    arts = {a["artifactId"]: a for a in t["artifacts"]}
    assert all("url" not in p for p in arts["tables"]["parts"])
    files = arts["tables"]["parts"][0]["data"]["files"]
    assert files[0]["url"].endswith(f"/{ds['id']}.csv") and files[0]["filename"].startswith("01_")
    assert files[0]["url"] in arts["answer"]["parts"][0]["text"]
