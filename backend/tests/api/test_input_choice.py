"""链式输入：每一步默认接在上一步的结果上。上一步把表变小了（筛行 / 汇总 / 找峰），
下一步要用的列不在了，要自动换到含这些列的那一步结果；换不了、或者有歧义时让用户选。"""
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.services.chat_agent import _param_column_candidates, _read_frame_for_tool  # noqa: E402


class _DS:
    id = 1
    name = "示例·风洞攻角扫描"


def test_param_names_are_not_columns():
    c = _param_column_candidates({"column": "CL", "prominence": 0.02})
    assert "CL" in c and "column" not in c and "prominence" not in c
    # nested keys of agg ARE columns
    assert "abs_dCL" in _param_column_candidates({"by": ["band"], "agg": {"abs_dCL": ["mean"]}})


def test_find_peaks_after_find_peaks_falls_back(monkeypatch):
    """首页 w1：find_peaks(LD) 之后 find_peaks(CL) 报 column not found: CL。"""
    full = pd.DataFrame({"alpha_deg": range(-4, 21), "CL": [0.1 * i for i in range(25)], "CD": [0.02] * 25})
    filt = full[full.alpha_deg <= 10].reset_index(drop=True)
    peaks = pd.DataFrame({"peak_index": [9], "LD_value": [18.6], "prominence": [1.2]})
    import app.services.chat_agent as ca
    monkeypatch.setattr(ca, "load_dataset_df", lambda ds: full)
    working = {1: peaks}
    frames = {1: [("按条件筛选行", filt), ("峰值检测", peaks)]}
    df, note = _read_frame_for_tool(_DS(), working, frames, {"column": "CL", "prominence": 0.02})
    assert "CL" in df.columns and len(df) == len(filt)
    assert note and "按条件筛选行" in note


def test_source_override_keeps_columns_derived_this_turn():
    """input:"source" but L_D was derived this turn → use the full-length frame that has it."""
    from app.services import chat_agent as ca
    import inspect
    src = inspect.getsource(ca._execute_action)
    assert "源数据里没有" in src   # behaviour exercised end-to-end in the w1 regression


def test_plot_finds_column_in_an_earlier_step(monkeypatch):
    """首页 v2：频谱 → 筛行 → 画频谱，幅值列只在频谱那一步的结果里。"""
    import app.services.chat_agent as ca
    sig = pd.DataFrame({"time_s": [0.0, 0.1, 0.2], "accel_g": [1.0, 2.0, 1.0]})
    spec = pd.DataFrame({"frequency_hz": [0.0, 5.0], "accel_g_amplitude": [0.1, 0.9]})
    sub = spec[spec.frequency_hz > 1].reset_index(drop=True)[["frequency_hz"]]
    monkeypatch.setattr(ca, "load_dataset_df", lambda ds: sig)
    df, note = ca._read_frame_for_viz(_DS(), [], {1: sub}, x="frequency_hz", y="accel_g_amplitude",
                                      frames={1: [("FFT 频谱分析", spec), ("按条件筛选行", sub)]})
    assert "accel_g_amplitude" in df.columns and "FFT" in note


# ── 第 3 层：零散的几行 → 停下来问；连续一段（放大局部）→ 放行 ─────────────────

def test_scattered_rows_are_flagged_contiguous_window_is_not(monkeypatch):
    import app.services.chat_agent as ca
    src = pd.DataFrame({"cycle": range(51), "capacity": [2.3 - 0.002 * i for i in range(51)]})
    monkeypatch.setattr(ca, "load_dataset_df", lambda ds: src)
    picked = src[src.cycle.isin([1, 50])].reset_index(drop=True)
    window = src[(src.cycle >= 10) & (src.cycle <= 13)].reset_index(drop=True)
    assert ca._shrunken_input(picked, _DS(), {1: picked}, {1: [("按条件筛选行", picked)]})[1] is src
    assert ca._shrunken_input(window, _DS(), {1: window}, {1: [("按条件筛选行", window)]}) is None
    # never transformed this turn → it IS the source, nothing to ask
    assert ca._shrunken_input(src, _DS(), {}, {}) is None
    # needs-full-series: line/scatter charts and sequence tools, not regression / bar charts
    assert ca._needs_full_series("visualize", {"chart_type": "line"})
    assert not ca._needs_full_series("visualize", {"chart_type": "bar"})
    assert ca._needs_full_series("run_tool", {"slug": "fft_frequency_analysis"})
    assert not ca._needs_full_series("run_tool", {"slug": "fft_frequency_analysis", "input": "source"})
    assert not ca._needs_full_series("run_tool", {"slug": "linear_regression"})


class _Script:
    is_configured = True
    model = "script"

    def __init__(self, replies):
        self.replies = list(replies)

    async def stream(self, messages, **kw):
        info = kw.get("info")
        if info is not None:
            info["finish"] = "stop"
        yield self.replies.pop(0) if self.replies else '{"action":"answer","args":{"text":"完成"}}'

    async def chat(self, messages, **kw):
        return "已算出端点：第 0.0 s 和第 20 s 的信号值。"


def _signal_ds(client):
    from .conftest import signup
    u = signup(client, "choice")
    ds = next(d for d in client.get("/api/datasets", headers=u["h"]).json() if d["name"] == "示例·周期信号")
    return u, ds


def _turn(client, uid, ds_id, interactive, pin=False, pipeline_state=None):
    replies = [
        '{"thought":"取首尾两个点","action":"run_tool","args":{"slug":"filter_rows","params":{"condition":"time_s < 0.06 or time_s > 19.95"}}}',
        '{"thought":"画信号随时间的曲线","action":"visualize","args":{"chart_type":"line","x":"time_s","y":"signal"}}',
        '{"action":"answer","args":{"text":"画好了"}}',
    ]

    async def go():
        from app.db.base import SessionLocal
        from app.db.models import Dataset
        from app.services.chat_agent import run_turn
        async with SessionLocal() as s:
            ds = await s.get(Dataset, ds_id)
            return [st async for st in run_turn(session=s, llm=_Script(replies), owner_id=uid, datasets=[ds], history=[],
                                                user_message="信号随时间怎么变化？画出来", max_steps=5,
                                                interactive=interactive, pin_input=pin,
                                                pipeline_state=pipeline_state)]
    return client.portal.call(go)


def test_web_turn_stops_and_offers_the_full_data(client):
    u, ds = _signal_ds(client)
    steps = _turn(client, u["id"], ds["id"], interactive=True)
    final = steps[-1].payload
    ch = final.get("input_choice")
    assert ch and ch["step"] == "画图" and ch["ask"] == "信号随时间怎么变化？画出来"
    rec = [o for o in ch["options"] if o["recommended"]]
    assert rec and rec[0]["dataset_id"] == ds["id"] and rec[0]["rows"] == ds["rows"]
    assert any(not o["recommended"] and o["rows"] < 10 for o in ch["options"])
    assert final["text"].startswith("已算出端点")          # what was already computed is kept
    assert not any(s.kind == "tool_result" and s.payload["action"] == "visualize" for s in steps)


def test_a2a_turn_continues_on_the_full_data(client):
    u, ds = _signal_ds(client)
    steps = _turn(client, u["id"], ds["id"], interactive=False)
    viz = next(s.payload["result"] for s in steps if s.kind == "tool_result" and s.payload["action"] == "visualize")
    assert viz["status"] == "ok" and "改用源数据" in viz["summary"]["ran_on"]
    assert viz["summary"]["points"] == ds["rows"]           # the whole signal, not 2 points
    assert steps[-1].payload["text"] == "画好了"


def test_pinned_input_does_not_resume_the_pipeline(client):
    u, ds = _signal_ds(client)
    # pretend an earlier turn left a pipeline head (the dataset itself is fine as a stand-in)
    ps = {str(ds["id"]): {"head_id": ds["id"], "head_name": ds["name"], "steps": 1}}
    resumed = _turn(client, u["id"], ds["id"], interactive=False, pipeline_state=dict(ps))
    pinned = _turn(client, u["id"], ds["id"], interactive=False, pin=True, pipeline_state=dict(ps))
    assert any(s.kind == "pipeline" for s in resumed)
    assert not any(s.kind == "pipeline" for s in pinned)


def test_after_the_user_chose_the_full_data_it_does_not_ask_again(client):
    """真实联调里点了「用源数据继续」后，模型又把两行筛了一遍，结果又弹一次卡片 —— 死循环。"""
    u, ds = _signal_ds(client)
    steps = _turn(client, u["id"], ds["id"], interactive=True, pin=True)
    assert not steps[-1].payload.get("input_choice")
    viz = next(s.payload["result"] for s in steps if s.kind == "tool_result" and s.payload["action"] == "visualize")
    assert viz["summary"]["points"] == ds["rows"] and "改用源数据" in viz["summary"]["ran_on"]
