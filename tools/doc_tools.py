"""成品工具：把整理好的内容导出成 Word 文档，支持插入图片。

sections 里可以用占位行插入图片：

    [图片:output/budget.png]

导出时会替换成真实的图片，宽度按页面自适应。
"""

from __future__ import annotations

import re
from pathlib import Path

from .base import Tool

# 匹配 [图片:xxx] 或 [图:xxx]
IMAGE_PATTERN = re.compile(r"^\[(?:图片|图)\s*[:：]\s*(.+?)\]\s*$")


class ExportDocx(Tool):
    name = "export_docx"
    description = (
        "把结构化文本导出成 Word 文档（.docx）。"
        "文本中：`## ` 开头的行是标题，`- ` 开头是项目符号，空行分段。"
        "插入图片：单独一行写 `[图片:output/xxx.png]`，导出时会替换成真实图片。"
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
        doc.add_heading(title, level=0)

        images_added = 0
        missing: list[str] = []

        for raw_line in sections.split("\n"):
            line = raw_line.rstrip()
            if not line.strip():
                continue

            match = IMAGE_PATTERN.match(line.strip())
            if match:
                path_text = match.group(1).strip().strip('"').strip("'")
                image_path = Path(path_text)
                if image_path.is_file():
                    try:
                        doc.add_picture(str(image_path), width=Inches(5.6))
                        images_added += 1
                    except Exception as exc:  # 图片损坏等情况
                        doc.add_paragraph(f"[图片无法插入：{path_text}（{exc}）]")
                        missing.append(path_text)
                else:
                    doc.add_paragraph(f"[图片未找到：{path_text}]")
                    missing.append(path_text)
                continue

            if line.startswith("## "):
                doc.add_heading(line[3:].strip(), level=1)
            elif line.startswith("- "):
                doc.add_paragraph(line[2:].strip(), style="List Bullet")
            else:
                doc.add_paragraph(line.strip())

        doc.save(target)

        parts = [f"已生成 Word 文档：{out}（{target.stat().st_size} 字节）"]
        if images_added:
            parts.append(f"插入图片 {images_added} 张")
        if missing:
            parts.append(f"有 {len(missing)} 张图片未找到：" + "、".join(missing))
        return "；".join(parts)
