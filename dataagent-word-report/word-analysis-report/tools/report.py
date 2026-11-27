"""Render verified findings as a Word document for DataAgent."""

import base64
import io
import math
import re
from pathlib import Path

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Mm, Pt, RGBColor
from PIL import Image, ImageDraw, ImageFont


BLUE = "235774"
TEMPLATE = Path(__file__).resolve().parents[1] / "assets" / "report-template.docx"
INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def text(value, field, max_length=3000):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field}须为非空文本")
    value = value.strip()
    if len(value) > max_length or INVALID_XML.search(value):
        raise ValueError(f"{field}含有非法字符或超过 {max_length} 字")
    return value


def items(value, field, maximum, required=False):
    if not isinstance(value, list) or len(value) > maximum or (required and not value):
        raise ValueError(f"{field}须为列表，最多 {maximum} 项" + ("，至少一项" if required else ""))
    return value


def obj(value, field):
    if not isinstance(value, dict):
        raise ValueError(f"{field}须为对象")
    return value


def default_document():
    doc = Document()
    section = doc.sections[0]
    section.page_width, section.page_height = Mm(210), Mm(297)
    section.left_margin, section.right_margin = Mm(23), Mm(23)
    section.top_margin, section.bottom_margin = Mm(21), Mm(20)
    for name, size, color in (
        ("Normal", 11, "24313A"), ("Title", 26, "183141"),
        ("Heading 1", 16, BLUE), ("Caption", 10, "4C6070"),
    ):
        style = doc.styles[name]
        style.font.name = "Microsoft YaHei"
        style.font.size = Pt(size)
        style.font.color.rgb = RGBColor.from_string(color)
        style.element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), "Microsoft YaHei")
    normal = doc.styles["Normal"].paragraph_format
    normal.line_spacing = 1.2
    normal.space_before, normal.space_after = Pt(0), Pt(5)
    heading = doc.styles["Heading 1"].paragraph_format
    heading.space_before, heading.space_after = Pt(11), Pt(3)
    heading.line_spacing = 1.15
    title = doc.styles["Title"].paragraph_format
    title.space_before, title.space_after = Pt(0), Pt(9)
    caption = doc.styles["Caption"].paragraph_format
    caption.space_before, caption.space_after = Pt(4), Pt(4)
    caption.keep_with_next = False
    footer = section.footer.paragraphs[0]
    footer.alignment = 2
    footer.add_run("第 ")
    field = OxmlElement("w:fldSimple")
    field.set(qn("w:instr"), "PAGE")
    footer._p.append(field)
    footer.add_run(" 页")
    return doc


def add_texts(doc, values, field, required=False):
    for value in items(values, field, 15, required):
        doc.add_paragraph(text(value, field))


def add_source(doc, evidence):
    if evidence.get("source"):
        doc.add_paragraph("数据来源  " + text(evidence["source"], "证据来源"), "Caption")


def cell_value(value):
    if value is None:
        return "—"
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("表格数值必须是有限数字")
    if not isinstance(value, (str, int, float, bool)):
        raise ValueError("表格单元格须为文本、数字或空值")
    return "" if value == "" else text(str(value), "表格单元格", 1000)


def add_table(doc, data, number):
    data = obj(data, "table")
    title = doc.add_paragraph(f"表 {number}  " + text(data.get("title"), "表题", 160), "Caption")
    title.paragraph_format.keep_with_next = True
    headers = items(data.get("headers"), "表头", 8, True)
    rows = items(data.get("rows"), "表格行", 100, True)
    table = doc.add_table(rows=1, cols=len(headers))
    table.style = "Light Shading Accent 1"
    head = table.rows[0]
    head._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
    for cell, header in zip(head.cells, headers):
        cell.text = text(header, "列名", 120)
    for values in rows:
        if not isinstance(values, list) or len(values) != len(headers):
            raise ValueError("每行表格数据必须与表头等宽")
        row = table.add_row()
        row._tr.get_or_add_trPr().append(OxmlElement("w:cantSplit"))
        for cell, value in zip(row.cells, values):
            cell.text = cell_value(value)
    add_source(doc, data)


def chart_font(size, labels):
    for name in (
        "msyh.ttc", "simhei.ttf", "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    ):
        try:
            return ImageFont.truetype(name, size), labels
        except OSError:
            continue
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", size)
    except OSError:
        font = ImageFont.load_default()
    if all(label.isascii() for label in labels):
        return font, labels
    return font, [str(index) for index in range(1, len(labels) + 1)]


def chart_image(labels, values, kind):
    chart = Image.new("RGB", (1100, 365), "white")
    draw = ImageDraw.Draw(chart)
    font, visible_labels = chart_font(21, labels)
    left, right, top, bottom = 125, 1060, 30, 310
    low, high = min(0.0, min(values)), max(0.0, max(values))
    scale = max(abs(low), abs(high)) or 1.0
    low, high = low / scale, high / scale
    if low == high:
        high = 1.0
    step = (right - left) / len(values)

    def ordinate(value):
        return bottom - (value - low) / (high - low) * (bottom - top)

    for index in range(5):
        tick = low + index * (high - low) / 4
        y = ordinate(tick)
        draw.line((left, y, right, y), fill="#dbe5eb", width=2)
        draw.text((left - 10, y), f"{tick * scale:.4g}", font=font, anchor="rm", fill="#415967")
    zero = ordinate(0)
    draw.line((left, zero, right, zero), fill="#9bb0bb", width=2)
    points = [(left + (index + 0.5) * step, ordinate(value / scale))
              for index, value in enumerate(values)]
    if kind == "line":
        if len(points) > 1:
            draw.line(points, fill="#" + BLUE, width=5)
        for x, y in points:
            draw.ellipse((x - 5, y - 5, x + 5, y + 5), fill="#" + BLUE)
    else:
        for x, y in points:
            half_width = min(32, step * 0.32)
            draw.rectangle((x - half_width, min(zero, y), x + half_width, max(zero, y)), fill="#" + BLUE)
    numbered = visible_labels != labels or any(
        draw.textlength(label, font=font) > step - 8 for label in visible_labels
    )
    if numbered:
        visible_labels = [str(index) for index in range(1, len(labels) + 1)]
    for (x, _), label in zip(points, visible_labels):
        draw.text((x, bottom + 20), label, font=font, anchor="mt", fill="#415967")
    stream = io.BytesIO()
    chart.save(stream, format="PNG")
    stream.seek(0)
    return stream, numbered


def add_chart(doc, data, number, width):
    data = obj(data, "chart")
    title = text(data.get("title"), "图题", 160)
    labels = [text(label, "图表标签", 80) for label in items(data.get("labels"), "图表标签", 24, True)]
    values = items(data.get("values"), "图表数值", 24, True)
    if len(labels) != len(values):
        raise ValueError("图表标签与数值的数量须一致")
    if any(type(value) not in (int, float) or abs(value) > 1e300 or not math.isfinite(value)
           for value in values):
        raise ValueError("图表数值必须是有限数字")
    kind = data.get("kind", "bar")
    if kind not in ("bar", "line"):
        raise ValueError("图表类型仅支持 bar 和 line")
    unit = "（" + text(data["unit"], "图表单位", 60) + "）" if data.get("unit") else ""
    stream, numbered = chart_image(labels, values, kind)
    picture = doc.add_picture(stream, width=width)
    picture._inline.docPr.set("descr", title + unit)
    paragraph = doc.paragraphs[-1]
    paragraph.alignment = 1
    paragraph.paragraph_format.keep_with_next = True
    doc.add_paragraph(f"图 {number}  {title}{unit}", "Caption")
    if numbered:
        add_texts(doc, ["横轴  " + "；".join(f"{i}. {label}" for i, label in enumerate(labels, 1))], "图例")
    add_source(doc, data)


def export_docx(report):
    report = obj(report, "report")
    title = text(report.get("title"), "标题", 120)
    doc = Document(TEMPLATE) if TEMPLATE.is_file() else default_document()
    section = doc.sections[-1]
    width = min(Mm(147), section.page_width - section.left_margin - section.right_margin)
    doc.core_properties.title = title
    doc.add_paragraph(title, "Title")
    doc.add_heading("摘要", 1)
    add_texts(doc, report.get("summary"), "摘要", True)
    if report.get("scope"):
        doc.add_heading("分析范围与口径", 1)
        add_texts(doc, report["scope"], "分析范围与口径")
    tables, charts = 0, 0
    for section_data in items(report.get("sections"), "报告章节", 20, True):
        section_data = obj(section_data, "章节")
        doc.add_heading(text(section_data.get("title"), "章节标题", 120), 1)
        if not any(section_data.get(key) for key in ("paragraphs", "table", "chart")):
            raise ValueError("每节至少需要正文、表格或图表中的一项")
        add_texts(doc, section_data.get("paragraphs", []), "分析正文")
        if "table" in section_data:
            tables += 1
            add_table(doc, section_data["table"], tables)
        if "chart" in section_data:
            charts += 1
            add_chart(doc, section_data["chart"], charts, width)
    if report.get("limitations"):
        doc.add_heading("局限与待验证事项", 1)
        add_texts(doc, report["limitations"], "局限")
    doc.add_heading("数据来源", 1)
    add_texts(doc, report.get("sources"), "数据来源", True)
    output = io.BytesIO()
    doc.save(output)
    return {
        "filename": title + ".docx",
        "docx_base64": base64.b64encode(output.getvalue()).decode("ascii"),
        "tables": tables,
        "charts": charts,
    }
