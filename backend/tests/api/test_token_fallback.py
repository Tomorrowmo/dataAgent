"""token 用完 / 模型出错时的分级兜底（A2A适配方案-1 · 第 2 节）。

用按剧本出牌的假模型直接跑 run_turn，验证：
- L1 回复被截断但有内容 → 从断处续写，拼成完整回答；
- 模型出错 → 先自动重试一次；
- L3 一步都没算成 → 仍是报错（不编结论）；算过几步 → 用已完成的结果收尾作答，标 partial。
"""
import asyncio

import pytest

from .conftest import signup


class ScriptLLM:
    is_configured = True
    model = "script"

    def __init__(self, script, chat_reply="根据已完成的计算：斜率约 0.1/度。", chat_fails=False):
        self.script = list(script)      # [(text | Exception, finish)]
        self.calls = []
        self.chat_reply = chat_reply
        self.chat_fails = chat_fails
        self.chat_calls = []

    async def stream(self, messages, *, temperature=0.2, max_tokens=4000, info=None):
        self.calls.append({"messages": messages, "max_tokens": max_tokens})
        item, finish = self.script.pop(0) if self.script else ('{"action":"answer","args":{"text":"兜底"}}', "stop")
        if isinstance(item, Exception):
            raise item
        if info is not None:
            info["finish"] = finish
        for i in range(0, len(item), 7):
            yield item[i:i + 7]

    async def chat(self, messages, **kw):
        self.chat_calls.append({"messages": messages, **kw})
        if self.chat_fails:
            raise RuntimeError("wrap-up failed")
        return self.chat_reply


def _run(client, uid, llm, message="求升力线斜率"):
    async def go():
        from app.db.base import SessionLocal
        from app.services.chat_agent import run_turn
        out = []
        async with SessionLocal() as s:
            async for st in run_turn(session=s, llm=llm, owner_id=uid, datasets=[], history=[],
                                     user_message=message, max_steps=4):
                out.append(st)
        return out
    return client.portal.call(go)


@pytest.fixture()
def uid(client):
    return signup(client, "tok")["id"]


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    real = asyncio.sleep

    async def fast(d, *a, **k):
        return await real(0)
    import app.services.chat_agent as ca
    monkeypatch.setattr(ca.asyncio, "sleep", fast)


def test_truncated_reply_is_regenerated_with_more_budget(client, uid):
    llm = ScriptLLM([
        ('{"thought":"直接回答","action":"answer","args":{"text":"升力线斜率约为 0.1', "length"),
        ('{"thought":"直接回答","action":"answer","args":{"text":"升力线斜率约为 0.105/度，失速攻角 14°。"}}', "stop"),
    ])
    steps = _run(client, uid, llm)
    final = steps[-1].payload
    assert final["text"] == "升力线斜率约为 0.105/度，失速攻角 14°。" and not final.get("error")
    assert len(llm.calls) == 2
    assert llm.calls[1]["messages"] == llm.calls[0]["messages"]       # same prompt, regenerated
    assert llm.calls[1]["max_tokens"] == 3 * llm.calls[0]["max_tokens"]
    assert any("加大额度" in str(s.payload.get("msg", "")) for s in steps if s.kind == "progress")


def test_still_truncated_after_regeneration_is_continued(client, uid):
    llm = ScriptLLM([
        ('{"thought":"t","action":"answer","args":{"text":"第一版很长', "length"),
        ('{"thought":"t","action":"answer","args":{"text":"升力线斜率约为 0.1', "length"),
        ('05/度，失速攻角 14°。"}}', "stop"),
    ])
    final = _run(client, uid, llm)[-1].payload
    assert final["text"] == "升力线斜率约为 0.105/度，失速攻角 14°。"
    assert llm.calls[2]["messages"][-2]["content"].endswith("0.1")      # partial reply handed back
    assert "截断" in llm.calls[2]["messages"][-1]["content"]


def test_llm_error_retried_once(client, uid):
    from app.services.llm import LLMError
    llm = ScriptLLM([
        (LLMError("网络超时"), None),
        ('{"action":"answer","args":{"text":"重试后成功"}}', "stop"),
    ])
    steps = _run(client, uid, llm)
    assert steps[-1].payload["text"] == "重试后成功"
    assert any("自动重试" in str(s.payload.get("msg", "")) for s in steps if s.kind == "progress")


def test_nothing_computed_still_reports_error(client, uid):
    from app.services.llm import LLMError
    llm = ScriptLLM([(LLMError("网络超时"), None), (LLMError("网络超时"), None)])
    final = _run(client, uid, llm)[-1].payload
    assert final.get("error") is True and "LLM call failed" in final["text"]
    assert llm.chat_calls == []          # 没有任何计算结果，不调收尾、不编结论


def test_wrap_up_uses_completed_results(client):
    from app.services.chat_agent import _wrap_up
    completed = [{"label": "linear_fit", "result": {"status": "ok", "summary": {"slope": 0.105},
                                                    "provenance": {"label": "线性拟合"}}}]

    async def collect(llm):
        return [s async for s in _wrap_up(llm, "求斜率", completed, "达到步数上限", "原报错")]

    llm = ScriptLLM([])
    steps = client.portal.call(collect, llm)
    final = steps[-1].payload
    assert final["partial"] is True and final["unfinished"] == ["达到步数上限"] and not final.get("error")
    assert final["text"].startswith("根据已完成的计算") and "达到步数上限" in final["text"]
    assert llm.chat_calls[0]["thinking"] is False
    assert "线性拟合" in llm.chat_calls[0]["messages"][1]["content"]

    # 收尾调用也失败 → 不调模型，直接用模板列出已算出的结果
    llm2 = ScriptLLM([], chat_fails=True)
    final2 = client.portal.call(collect, llm2)[-1].payload
    assert final2["partial"] is True and "线性拟合" in final2["text"] and "0.105" in final2["text"]

    # 没有完成的步骤 → 原样报错
    async def collect_empty():
        return [s async for s in _wrap_up(ScriptLLM([]), "求斜率", [], "达到步数上限", "原报错")]
    final3 = client.portal.call(collect_empty)[-1].payload
    assert final3 == {"text": "原报错", "error": True}


def test_account_problem_is_not_retried(client, uid):
    from app.services.llm import LLMError
    llm = ScriptLLM([(LLMError('LLM HTTP 402: {"error":{"message":"Insufficient Balance"}}'), None),
                     ('{"action":"answer","args":{"text":"不该走到这里"}}', "stop")])
    final = _run(client, uid, llm)[-1].payload
    assert "余额不足" in final["text"] and final.get("error") is True
    assert len(llm.calls) == 1 and llm.chat_calls == []


def test_continuation_that_restarts_the_json_is_merged(client, uid):
    """deepseek-v4-flash, asked to continue, answered with a NEW JSON object holding
    only the rest — the user used to get just that second half."""
    llm = ScriptLLM([
        ('{"thought":"直接回答","action":"answer","args":{"text":"第一版', "length"),
        ('{"thought":"直接回答","action":"answer","args":{"text":"升力线斜率约为 0.1/度，', "length"),
        ('{"thought":"续写","action":"answer","args":{"text":"失速后边界层分离，升力下降。","next":["画升力曲线"]}}', "stop"),
    ])
    final = _run(client, uid, llm)[-1].payload
    assert final["text"] == "升力线斜率约为 0.1/度，失速后边界层分离，升力下降。"
    assert final.get("suggestions") == ["画升力曲线"]
