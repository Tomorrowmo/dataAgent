"""模型回复的各种写法都要认出要执行的动作（否则被当成空回答，智能体改用文字描述、
不去真的画图 / 计算 —— 首页 w3、A2A 追问画图都栽在这里）。纯函数测试，不调模型。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.services.chat_agent import _chart_digest, _normalize_action, _safe_parse_json  # noqa: E402


def act(raw):
    return _normalize_action(_safe_parse_json(raw))


def test_deepseek_native_tool_markup():
    raw = ('\n\n<｜｜DSML｜｜ calls>\n<｜｜DSML｜｜ invoke name="run_tool">\n'
           '<｜｜DSML｜｜ parameter name="args" string="false">{"slug": "derived_column", '
           '"params": {"name": "CL", "expression": "Fz_N_savgol / 73.44"}}</｜｜DSML｜｜ parameter>\n'
           '</｜｜DSML｜｜ invoke>\n</｜｜DSML｜｜ calls>')
    a = act(raw)
    assert a["action"] == "run_tool" and a["args"]["slug"] == "derived_column"
    assert a["args"]["params"]["expression"].startswith("Fz_N_savgol")


def test_markup_with_tool_slug_and_plain_params():
    raw = ('先拟合\n<｜｜DSML｜｜ invoke name="linear_regression">'
           '<｜｜DSML｜｜ parameter name="x" string="true">cycle</｜｜DSML｜｜ parameter>'
           '<｜｜DSML｜｜ parameter name="y" string="true">capacity_Ah</｜｜DSML｜｜ parameter></｜｜DSML｜｜ invoke>')
    a = act(raw)
    assert a == {"thought": "先拟合", "action": "run_tool",
                 "args": {"slug": "linear_regression", "params": {"x": "cycle", "y": "capacity_Ah"}}}


def test_literal_newlines_in_answer_text():
    a = act('{"thought":"t","action":"answer","args":{"text":"第一行\n第二行"}}')
    assert a["action"] == "answer" and a["args"]["text"] == "第一行\n第二行"


def test_openai_style_and_plans():
    assert act('{"name":"generate_viz","arguments":"{\\"description\\":\\"画图\\"}"}') == \
        {"thought": "", "action": "generate_viz", "args": {"description": "画图"}}
    assert act('{"function":{"name":"visualize","arguments":{"x":"a"}}}')["action"] == "visualize"
    a = act('{"thought":"t","steps":[{"tool":"mark_peaks","params":{"column":"CL"}},{"action":"visualize"}]}')
    assert a["action"] == "run_tool" and a["args"]["slug"] == "mark_peaks" and a["thought"] == "t"
    # two objects back to back → the first one wins
    assert act('{"action":"run_tool","args":{"slug":"x"}}\n{"action":"visualize","args":{}}')["args"]["slug"] == "x"


def test_inner_fragment_is_not_taken_for_an_action():
    a = act('前言 [1, 2, 3] 然后 {"action":"visualize","args":{"x":"t"}}')
    assert a["action"] == "visualize"


def test_chart_digest_lists_what_was_drawn():
    d = _chart_digest({"plotly": {"data": [{"name": "CL", "y": [1, 2, 3]}, {"name": "失速", "mode": "markers", "y": [1.38]}],
                                  "layout": {"title": {"text": "升力"}, "annotations": [{"text": "失速 14°"}]}}})
    assert d["title"] == "升力" and d["traces"][1]["points"] == 1 and d["annotations"] == ["失速 14°"]
