"""Keep what is sent to the model inside its context window.

Every turn used to send the WHOLE conversation history. Past the model's window
the provider rejects the request, the agent retried the identical request
(failing again), and from then on every turn of that conversation failed —
the only way out was a new conversation. A2A makes it likelier: one contextId
queues many follow-ups into one conversation.

Two mechanisms:
  * before a call — trim history to a budget (recent turns verbatim, older turns
    shortened, the oldest dropped) and slim older tool results of the turn;
  * on a "context too long" error — shrink the budget (to the limit the provider
    states, when it states one) and retry once more on the compacted messages.

Token counts are estimated from characters (no tokenizer dependency): CJK ≈ 1
token per character, other text ≈ 3.5 characters per token. Deliberately on the
high side — over-trimming a little is harmless, overflowing is not.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

KEEP_RECENT = 4            # last N history messages (≈ 2 turns) kept verbatim when possible
RECENT_CAP = 8000          # chars — cap of one recent message
OLD_CAP = 400              # chars — what is left of an older message
TOOL_CAP_SOFT = 1500       # chars — older tool results of the current turn, first pass
TOOL_CAP_HARD = 400        # second pass

_OVERFLOW = re.compile(
    r"context[_ ]length|maximum context|context window|too many tokens|prompt is too long|input is too long|"
    r"input too long|reduce the length|range of input length|exceeds? the (?:model'?s )?(?:maximum|context)|"
    r"token limit|超出.*(?:长度|上下文)|上下文.*(?:过长|超)",
    re.I,
)


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    wide = sum(1 for ch in text if ord(ch) > 0x2E7F)
    return int(wide + (len(text) - wide) / 3.5) + 4


def messages_tokens(messages: List[Dict[str, Any]]) -> int:
    return sum(estimate_tokens(str(m.get("content") or "")) + 4 for m in messages)


def is_context_overflow(err: Exception) -> bool:
    m = str(err)
    # 402 / 401 are billing / auth, never a length problem
    if "HTTP 402" in m or "HTTP 401" in m:
        return False
    return bool(_OVERFLOW.search(m))


def stated_limit(err: Exception) -> Optional[int]:
    """The window size a provider names in its error ("maximum context length is
    65536 tokens", "Range of input length should be [1, 30720]")."""
    nums = [int(x) for x in re.findall(r"(?<![\d.])(\d{4,7})(?![\d.])", str(err))]
    nums = [n for n in nums if 2000 <= n <= 4_000_000]
    return min(nums) if nums else None


def input_budget(context_tokens: int, max_output: int, thinking_headroom: int = 0) -> int:
    """Tokens available for the prompt: the window minus the answer (and the
    reasoning headroom when thinking is on) minus a safety margin."""
    margin = max(512, int(context_tokens * 0.05))
    return max(1500, context_tokens - max_output - thinking_headroom - margin)


def _cut(text: str, cap: int, note: str) -> str:
    return text if len(text) <= cap else text[:cap].rstrip() + note


def fit_history(history: List[Dict[str, str]], budget: int) -> Tuple[List[Dict[str, str]], Dict[str, int]]:
    """Trim conversation history to `budget` tokens. Returns (history, info) with
    info = {"shortened": n, "dropped": n}; the input list is not modified."""
    info = {"shortened": 0, "dropped": 0}
    hist = [dict(m) for m in history]
    if messages_tokens(hist) <= budget:
        return hist, info
    split = max(0, len(hist) - KEEP_RECENT)
    # 1) older messages → their first OLD_CAP chars; recent ones capped
    for i, m in enumerate(hist):
        c = str(m.get("content") or "")
        cap = OLD_CAP if i < split else RECENT_CAP
        if len(c) > cap:
            m["content"] = _cut(c, cap, "…（较早的内容已省略）" if i < split else "…（过长，已截断）")
            info["shortened"] += 1
    # 2) still over → drop the oldest, a user/assistant pair at a time
    while hist and messages_tokens(hist) > budget and len(hist) > 2:
        hist.pop(0)
        info["dropped"] += 1
        if hist and hist[0].get("role") == "assistant":
            hist.pop(0)
            info["dropped"] += 1
    # 3) even the last turn is too big → squeeze it, then give up on history
    if messages_tokens(hist) > budget:
        for m in hist:
            m["content"] = _cut(str(m.get("content") or ""), 1500, "…（过长，已截断）")
        if messages_tokens(hist) > budget:
            info["dropped"] += len(hist)
            hist = []
    if info["dropped"] and hist:
        hist[0] = {**hist[0], "content": f"（更早的 {info['dropped']} 条对话因长度限制已省略）\n" + str(hist[0].get("content") or "")}
    return hist, info


def compact_turn(messages: List[Dict[str, Any]], head: int, budget: int) -> Tuple[bool, int]:
    """Slim the current turn in place when it outgrows `budget`: older tool-result
    messages first (everything after the `head` prefix except the latest two
    messages), then the history inside the prefix. `head` = number of messages
    before this turn's steps (system + history + the user's message). Returns
    (changed, new_head) — trimming history moves where this turn's steps start."""
    if messages_tokens(messages) <= budget:
        return False, head
    changed = False
    tail_start = max(head, len(messages) - 2)
    for cap in (TOOL_CAP_SOFT, TOOL_CAP_HARD):
        for i in range(head, tail_start):
            c = str(messages[i].get("content") or "")
            if len(c) > cap:
                messages[i] = {**messages[i], "content": _cut(c, cap, "…（较早步骤的结果已精简）")}
                changed = True
        if messages_tokens(messages) <= budget:
            return changed, head
    # history sits between the system message (0) and the user's message (head-1)
    if head >= 3:
        hist = messages[1:head - 1]
        rest = messages_tokens(messages) - messages_tokens(hist)
        new_hist, info = fit_history(hist, max(0, budget - rest))
        if info["shortened"] or info["dropped"]:
            messages[1:head - 1] = new_hist
            head = head - len(hist) + len(new_hist)
            changed = True
    return changed, head
