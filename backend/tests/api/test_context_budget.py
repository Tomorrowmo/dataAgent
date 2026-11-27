"""长对话不超出模型上下文：历史按预算裁剪；模型报"上下文超长"时压缩后重试。"""
import asyncio

import pytest

from .conftest import signup


# ── pure functions ───────────────────────────────────────────────────────────

def _hist(n, size=3000):
    out = []
    for i in range(n):
        out.append({"role": "user", "content": f"问题{i} " + "数" * size})
        out.append({"role": "assistant", "content": f"回答{i} " + "据" * size})
    return out


def test_fit_history_keeps_recent_turns_and_marks_the_cut():
    from app.services.context_budget import fit_history, messages_tokens
    hist = _hist(30)                       # ≈ 180k tokens
    out, info = fit_history(hist, 20000)
    assert messages_tokens(out) <= 20000
    assert info["dropped"] > 0 and info["shortened"] > 0
    assert out[-1]["content"] == hist[-1]["content"]          # latest answer verbatim
    assert out[-2]["content"] == hist[-2]["content"]          # latest question verbatim
    assert "已省略" in out[0]["content"]
    assert hist[0]["content"].startswith("问题0 ") and len(hist[0]["content"]) > 3000   # input untouched


def test_fit_history_noop_when_it_fits():
    from app.services.context_budget import fit_history
    hist = _hist(2, 50)
    out, info = fit_history(hist, 50000)
    assert out == hist and info == {"shortened": 0, "dropped": 0}


def test_compact_turn_slims_old_tool_results_first():
    from app.services.context_budget import compact_turn, messages_tokens
    msgs = [{"role": "system", "content": "s"}, *_hist(1, 100), {"role": "user", "content": "q"}]
    head = len(msgs)
    for i in range(6):
        msgs += [{"role": "assistant", "content": '{"action":"run_tool"}'},
                 {"role": "user", "content": "Tool result:\n" + "x" * 8000}]
    changed, new_head = compact_turn(msgs, head, 4000)
    assert changed and new_head == head and messages_tokens(msgs) <= 4000
    assert len(msgs[-1]["content"]) > 8000          # the latest result is kept whole


@pytest.mark.parametrize("msg,limit", [
    ("LLM HTTP 400: This model's maximum context length is 131072 tokens. However, you requested 140000 tokens", 131072),
    ('{"error":{"code":"context_length_exceeded","message":"..."}}', None),
    ("Range of input length should be [1, 129024]", 129024),
    ("prompt is too long: 210000 tokens > 200000 maximum", 200000),
])
def test_overflow_errors_are_recognised(msg, limit):
    from app.services.context_budget import is_context_overflow, stated_limit
    e = Exception(msg)
    assert is_context_overflow(e)
    assert stated_limit(e) == limit


def test_billing_errors_are_not_overflow():
    from app.services.context_budget import is_context_overflow
    assert not is_context_overflow(Exception('LLM HTTP 402: {"error":{"message":"Insufficient Balance"}}'))
    assert not is_context_overflow(Exception("LLM HTTP 500: upstream timeout"))


# ── the agent loop ───────────────────────────────────────────────────────────

class WindowLLM:
    """Rejects any request longer than `window` tokens, like a real provider."""
    is_configured = True
    model = "window"

    def __init__(self, window, stated=True):
        self.window = window
        self.stated = stated
        self.sizes = []

    async def stream(self, messages, *, temperature=0.2, max_tokens=4000, info=None):
        from app.services.context_budget import messages_tokens
        n = messages_tokens(messages)
        self.sizes.append(n)
        if n > self.window:
            from app.services.llm import LLMError
            raise LLMError(f"LLM HTTP 400: This model's maximum context length is {self.window} tokens. "
                           f"However, you requested {n} tokens." if self.stated else "LLM HTTP 400: context_length_exceeded")
        if info is not None:
            info["finish"] = "stop"
        yield '{"thought":"t","action":"answer","args":{"text":"长对话里照样答出来了"}}'

    async def chat(self, messages, **kw):
        return "x"


def _run(client, uid, llm, history):
    async def go():
        from app.db.base import SessionLocal
        from app.services.chat_agent import run_turn
        async with SessionLocal() as s:
            return [st async for st in run_turn(session=s, llm=llm, owner_id=uid, datasets=[], history=history,
                                                user_message="继续：最终结论是什么？", max_steps=4)]
    return client.portal.call(go)


@pytest.fixture()
def uid(client):
    return signup(client, "ctx")["id"]


def test_long_history_is_trimmed_before_the_call(client, uid):
    llm = WindowLLM(window=60000)
    steps = _run(client, uid, llm, _hist(40))            # ≈ 240k tokens of history
    assert steps[-1].payload["text"] == "长对话里照样答出来了"
    assert len(llm.sizes) == 1 and llm.sizes[0] <= 60000  # no failed call at all
    assert any(s.kind == "progress" and s.payload.get("phase") == "context" for s in steps)


def test_overflow_error_compacts_and_retries(client, uid, monkeypatch):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "llm_context_tokens", 2_000_000)   # we think the window is huge…
    import app.services.chat_agent as ca
    real = asyncio.sleep

    async def fast(d, *a, **k):
        return await real(0)
    monkeypatch.setattr(ca.asyncio, "sleep", fast)
    for stated in (True, False):
        llm = WindowLLM(window=30000, stated=stated)       # …but the model only takes 30k
        steps = _run(client, uid, llm, _hist(40))
        assert steps[-1].payload["text"] == "长对话里照样答出来了", (stated, llm.sizes)
        assert llm.sizes[0] > 30000 and llm.sizes[-1] <= 30000
        assert any("超出了模型的上下文" in str(s.payload.get("msg", "")) for s in steps)
