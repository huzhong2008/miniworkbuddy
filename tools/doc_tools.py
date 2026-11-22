"""成品工具：把整理好的内容导出成 Word 文档。"""

from __future__ import annotations

from pathlib import Path

from .base import Tool


class ExportDocx(Tool):
    name = "export_docx"
    description = (
        "把一段结构化文本导出成 Word 文档（.docx）。"
        "文本中：以 ## 开头的行会变成一级标题，以 - 开头的行会变成项目符号，空行分段。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "文档标题"},
            "sections": {"type": "string", "description": "正文内容，用 \\n 分段"},
            "out": {"type": "string", "description": "输出路径，例如 output/report.docx"},
        },
        "required": ["title", "sections"],
    }

    def run(self, title: str, sections: str, out: str = "output/report.docx") -> str:
        try:
            from docx import Document
        except ImportError as e:
            raise RuntimeError("缺少 python-docx，请先执行：pip install python-docx") from e

        target = Path(out)
        target.parent.mkdir(parents=True, exist_ok=True)

        doc = Document()
        doc.add_heading(title, level=0)

        for raw_line in sections.split("\n"):
            line = raw_line.rstrip()
            if not line.strip():
                continue
            if line.startswith("## "):
                doc.add_heading(line[3:].strip(), level=1)
            elif line.startswith("- "):
                doc.add_paragraph(line[2:].strip(), style="List Bullet")
            else:
                doc.add_paragraph(line.strip())

        doc.save(target)
        return f"已生成 Word 文档：{out}（{target.stat().st_size} 字节）"
