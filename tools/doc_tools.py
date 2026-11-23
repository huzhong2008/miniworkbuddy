"""成品工具：把整理好的内容导出成 Word 文档，支持插入图片与字体层级。

排版约定（让文档有辨识度，而不是一片同样的字）：
  标题 / 小节标题 —— 微软雅黑（无衬线，醒目）
  正文 / 列表     —— 宋体（衬线，长文易读）
  行距 1.5，段后 6 磅

sections 里可以用占位行插入图片：

    [图片:output/budget.png]
"""

from __future__ import annotations

import re
from pathlib import Path

from .base import Tool

IMAGE_PATTERN = re.compile(r"^\[(?:图片|图)\s*[:：]\s*(.+?)\]\s*$")
TABLE_ROW = re.compile(r"^\s*\|(.+)\|\s*$")
TABLE_SEP = re.compile(r"^\s*\|[\s:\-|]+\|\s*$")


def _set_run_font(run, ascii_name: str, east_name: str, size: float) -> None:
    from docx.oxml.ns import qn
    from docx.shared import Pt

    run.font.name = ascii_name
    run.font.size = Pt(size)
    rpr = run._element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        from docx.oxml import OxmlElement
        rfonts = OxmlElement("w:rFonts")
        rpr.append(rfonts)
    rfonts.set(qn("w:ascii"), ascii_name)
    rfonts.set(qn("w:hAnsi"), ascii_name)
    rfonts.set(qn("w:eastAsia"), east_name)


def _shade_cell(cell, hex_fill: str) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    tc_pr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:fill"), hex_fill)
    tc_pr.append(shd)


def _add_rich_paragraph(doc, text: str, bullet: bool = False):
    """写一个段落，支持 **粗体** 片段。

    粗体片段用微软雅黑（无衬线、加粗），正文用宋体（有衬线）——
    这样"证件"这类标签和后面的内容在字体上就能区分开。
    """
    from docx.shared import Pt

    para = doc.add_paragraph(style="List Bullet" if bullet else None)
    parts = re.split(r"(\*\*.+?\*\*)", text)
    for part in parts:
        if not part:
            continue
        if part.startswith("**") and part.endswith("**") and len(part) > 4:
            run = para.add_run(part[2:-2])
            _set_run_font(run, "微软雅黑", "微软雅黑", 10.5)
            run.font.bold = True
            run.font.size = Pt(10.5)
        else:
            run = para.add_run(part)
            _set_run_font(run, "Calibri", "宋体", 10.5)
            run.font.bold = False
            run.font.size = Pt(10.5)
    return para


def _add_table(doc, rows: list[list[str]]) -> None:
    """把 Markdown 表格渲染成 Word 表格：表头浅底加粗，正文小一号。"""
    from docx.shared import Pt

    cols = max(len(r) for r in rows)
    table = doc.add_table(rows=len(rows), cols=cols)
    table.style = "Table Grid"
    table.autofit = True

    for ri, row in enumerate(rows):
        for ci in range(cols):
            cell = table.cell(ri, ci)
            cell.text = (row[ci] if ci < len(row) else "").strip()
            for para in cell.paragraphs:
                para.paragraph_format.space_before = Pt(1)
                para.paragraph_format.space_after = Pt(1)
                para.paragraph_format.line_spacing = 1.15
                for run in para.runs:
                    if ri == 0:
                        _set_run_font(run, "微软雅黑", "微软雅黑", 9)
                        run.font.bold = True
                    else:
                        _set_run_font(run, "Calibri", "宋体", 9)
            if ri == 0:
                _shade_cell(cell, "EEF2FF")

    # 表后留一点空隙
    doc.add_paragraph()


def _set_style_font(style, ascii_name: str, east_name: str, size: float | None = None,
                    bold: bool | None = None, color: tuple | None = None) -> None:
    """同时设置西文与中文字体（中文必须写 w:eastAsia，否则 Word 里不生效）。"""
    from docx.oxml.ns import qn
    from docx.shared import Pt, RGBColor

    style.font.name = ascii_name
    rpr = style.element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        from docx.oxml import OxmlElement
        rfonts = OxmlElement("w:rFonts")
        rpr.append(rfonts)
    rfonts.set(qn("w:ascii"), ascii_name)
    rfonts.set(qn("w:hAnsi"), ascii_name)
    rfonts.set(qn("w:eastAsia"), east_name)

    if size is not None:
        style.font.size = Pt(size)
    if bold is not None:
        style.font.bold = bold
    if color is not None:
        style.font.color.rgb = RGBColor(*color)


def _configure_styles(doc) -> None:
    from docx.shared import Pt

    styles = doc.styles

    # 正文：宋体，1.5 倍行距
    _set_style_font(styles["Normal"], "Calibri", "宋体", 10.5)
    normal_pf = styles["Normal"].paragraph_format
    normal_pf.line_spacing = 1.5
    normal_pf.space_after = Pt(6)

    # 文档标题
    _set_style_font(styles["Title"], "微软雅黑", "微软雅黑", 22, bold=True, color=(0x11, 0x18, 0x27))

    # 三级标题：字号递减 + 颜色区分
    _set_style_font(styles["Heading 1"], "微软雅黑", "微软雅黑", 16, bold=True, color=(0x1F, 0x29, 0x37))
    _set_style_font(styles["Heading 2"], "微软雅黑", "微软雅黑", 13, bold=True, color=(0x25, 0x63, 0xEB))
    _set_style_font(styles["Heading 3"], "微软雅黑", "微软雅黑", 11.5, bold=True, color=(0x47, 0x55, 0x69))

    for name, before, after in (("Heading 1", 18, 8), ("Heading 2", 12, 6), ("Heading 3", 10, 4)):
        pf = styles[name].paragraph_format
        pf.space_before = Pt(before)
        pf.space_after = Pt(after)

    # 列表项也用宋体，但行距略紧，避免太散
    try:
        _set_style_font(styles["List Bullet"], "Calibri", "宋体", 10.5)
        styles["List Bullet"].paragraph_format.space_after = Pt(3)
    except KeyError:
        pass


class ExportDocx(Tool):
    name = "export_docx"
    description = (
        "把结构化文本导出成 Word 文档（.docx），自动套用字体层级（标题雅黑 / 正文宋体）。"
        "文本中：`## ` 一级标题，`### ` 二级标题，`#### ` 三级标题，`- ` 项目符号，空行分段。"
        "插入图片：单独一行写 `[图片:output/xxx.png]`。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "文档标题"},
            "sections": {
                "type": "string",
                "description": "正文内容，用 \\n 分段；插图用 [图片:路径] 单独成行",
            },
            "out": {"type": "string", "description": "输出路径，例如 output/杭州3日行程.docx"},
        },
        "required": ["title", "sections"],
    }

    def run(self, title: str, sections: str, out: str = "output/report.docx") -> str:
        try:
            from docx import Document
            from docx.shared import Inches
        except ImportError as e:
            raise RuntimeError("缺少 python-docx，请先执行：pip install python-docx") from e

        target = Path(out)
        target.parent.mkdir(parents=True, exist_ok=True)

        doc = Document()
        _configure_styles(doc)

        # 文档标题（单行，不加编号）
        heading = doc.add_heading(title, level=0)

        images_added = 0
        missing: list[str] = []
        tables_added = 0

        lines = sections.split("\n")
        # 去掉与文档标题重复的首行，避免标题出现两次
        first_idx = next((i for i, ln in enumerate(lines) if ln.strip()), None)
        if first_idx is not None and lines[first_idx].strip().rstrip("：:") == title.strip():
            lines.pop(first_idx)

        idx = 0
        while idx < len(lines):
            line = lines[idx].rstrip()
            if not line.strip():
                idx += 1
                continue

            # ① 图片占位
            match = IMAGE_PATTERN.match(line.strip())
            if match:
                path_text = match.group(1).strip().strip('"').strip("'")
                image_path = Path(path_text)
                if image_path.is_file():
                    try:
                        doc.add_picture(str(image_path), width=Inches(5.6))
                        images_added += 1
                    except Exception as exc:
                        doc.add_paragraph(f"[图片无法插入：{path_text}（{exc}）]")
                        missing.append(path_text)
                else:
                    doc.add_paragraph(f"[图片未找到：{path_text}]")
                    missing.append(path_text)
                idx += 1
                continue

            # ② Markdown 表格块：连续以 | 开头的行
            if TABLE_ROW.match(line):
                block: list[list[str]] = []
                while idx < len(lines) and TABLE_ROW.match(lines[idx]):
                    row_line = lines[idx].strip()
                    if not TABLE_SEP.match(row_line):
                        cells = [c.strip() for c in row_line.strip("|").split("|")]
                        block.append(cells)
                    idx += 1
                if block:
                    _add_table(doc, block)
                    tables_added += 1
                continue

            # ③ 标题与段落
            if line.startswith("#### "):
                doc.add_heading(line[5:].strip(), level=3)
            elif line.startswith("### "):
                doc.add_heading(line[4:].strip(), level=2)
            elif line.startswith("## "):
                doc.add_heading(line[3:].strip(), level=1)
            elif line.startswith("# "):
                doc.add_heading(line[2:].strip(), level=1)
            elif line.startswith("- "):
                _add_rich_paragraph(doc, line[2:].strip(), bullet=True)
            else:
                _add_rich_paragraph(doc, line.strip())
            idx += 1

        doc.save(target)

        parts = [f"已生成 Word 文档：{out}（{target.stat().st_size} 字节）"]
        if images_added:
            parts.append(f"插入图片 {images_added} 张")
        if tables_added:
            parts.append(f"生成表格 {tables_added} 张")
        if missing:
            parts.append(f"有 {len(missing)} 张图片未找到：" + "、".join(missing))
        return "；".join(parts)
