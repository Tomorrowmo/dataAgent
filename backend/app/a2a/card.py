"""Agent Card（名片）。

一张名片同时让 1.0 和 0.3 客户端都能读：
- 1.0 字段：supportedInterfaces、securitySchemes（httpAuthSecurityScheme 包装）、securityRequirements；
- 0.3 字段：url、protocolVersion、preferredTransport、security，以及 securitySchemes 里的 type/scheme。
1.0 的 SDK 解析名片时会先把 0.3 字段转换掉、未知字段忽略（a2a-sdk client/card_resolver.py）；
0.3 的 SDK 用 pydantic，多出来的 1.0 字段同样被忽略。
"""
from __future__ import annotations

from typing import Any, Dict

from ..version import APP_VERSION, PRODUCT_NAME

DATA_INPUT_MODES = [
    "text/plain", "text/csv", "text/tab-separated-values",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "application/vnd.ms-excel",
    "application/json", "application/octet-stream", "image/png", "image/jpeg",
]
OUTPUT_MODES = ["text/markdown", "text/plain", "application/json", "text/csv"]

SKILLS = [
    {
        "id": "data-analysis",
        "name": "表格数据分析",
        "description": "对上传的表格或时序数据做统计、拟合、滤波、对比和画图，结论基于真实计算，"
                       "每一步用了哪个算法、什么参数都可追溯。可用文件（CSV / Excel / Parquet / JSON / Tecplot）"
                       "或在 metadata.datasets 里写账号里已有数据集的名称。结果表默认按步骤给出每一步的表；"
                       "只要最后一步写 metadata.result_tables=\"final\"，都不要写 \"none\"（也可以直接在问题里说明）。",
        "tags": ["数据分析", "统计", "拟合", "可视化"],
        "examples": ["这份数据各列的统计特征是什么？有没有异常值？", "对第二列做滑动平均去噪，再画出前后对比"],
        "inputModes": DATA_INPUT_MODES,
        "outputModes": OUTPUT_MODES,
    },
    {
        "id": "wind-tunnel",
        "name": "风洞试验分析",
        "description": "攻角扫描数据的气动分析：升力线斜率、失速攻角、最大升阻比、重复性对比、雷诺数影响。",
        "tags": ["风洞", "气动", "升力系数", "失速"],
        "examples": ["取 α ≤ 10° 为线性段，求升力线斜率、失速攻角和最大升阻比",
                     "两次吹风的结果一致吗？偏差集中在哪个攻角段？"],
        "inputModes": DATA_INPUT_MODES,
        "outputModes": OUTPUT_MODES,
    },
    {
        "id": "data-quality-check",
        "name": "数据质量检查",
        "description": "检查缺失值、重复行、异常值、采样间隔和通道异常，列出有问题的列和行。",
        "tags": ["数据质量", "异常检测"],
        "examples": ["检查各测点通道，列出数据异常的测点"],
        "inputModes": DATA_INPUT_MODES,
        "outputModes": OUTPUT_MODES,
    },
    {
        "id": "analysis-report",
        "name": "分析报告",
        "description": "把分析过程和结论整理成结构化报告（Markdown），附关键图表和结果表。",
        "tags": ["报告"],
        "examples": ["把这份数据的分析结果整理成一份报告"],
        "inputModes": DATA_INPUT_MODES,
        "outputModes": OUTPUT_MODES,
    },
]


def build_card(base_url: str) -> Dict[str, Any]:
    rpc_url = f"{base_url}/a2a"
    return {
        "name": f"{PRODUCT_NAME} 数据分析智能体",
        "description": ("面向工程与科研数据的分析智能体：上传数据并用自然语言提问，它会调用经过验证的算法库"
                        "完成统计、拟合、滤波、对比和画图，给出可追溯的结论、图表和结果表。"
                        "同一 contextId 内的任务按顺序执行并共享上下文。"),
        "version": APP_VERSION,
        "provider": {"organization": PRODUCT_NAME, "url": base_url},
        # ── 1.0 ──
        "supportedInterfaces": [
            {"url": rpc_url, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"},
            {"url": rpc_url, "protocolBinding": "JSONRPC", "protocolVersion": "0.3"},
        ],
        "capabilities": {"streaming": True, "pushNotifications": False},
        "securitySchemes": {
            "bearer": {
                # 0.3 形状
                "type": "http", "scheme": "bearer",
                "description": "在 Authorization: Bearer <钥匙> 中携带管理员发放的 A2A 钥匙",
                # 1.0 形状
                "httpAuthSecurityScheme": {"scheme": "bearer",
                                           "description": "在 Authorization: Bearer <钥匙> 中携带管理员发放的 A2A 钥匙"},
            },
        },
        "securityRequirements": [{"schemes": {"bearer": {"list": []}}}],
        "defaultInputModes": ["text/plain", "text/csv", "application/json"],
        "defaultOutputModes": OUTPUT_MODES,
        "skills": SKILLS,
        # ── 0.3 ──
        "url": rpc_url,
        "protocolVersion": "0.3.0",
        "preferredTransport": "JSONRPC",
        "security": [{"bearer": []}],
    }
