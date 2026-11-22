"""文件类工具：列目录、读文件。"""

from __future__ import annotations

from pathlib import Path

from .base import Tool


class ListDir(Tool):
    name = "list_dir"
    description = "列出一个目录里有哪些文件和子目录。用于确认数据文件放在哪里。"
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "目录的相对路径，例如 data"},
        },
        "required": ["path"],
    }

    def run(self, path: str = ".") -> str:
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(f"目录不存在：{path}")
        if not p.is_dir():
            raise NotADirectoryError(f"这不是目录：{path}")
        entries = sorted(p.iterdir(), key=lambda x: (x.is_file(), x.name))
        lines = [f"{'[目录]' if e.is_dir() else '[文件]'} {e.name}" for e in entries]
        if not lines:
            return f"{path}/ 是个空目录"
        return f"{path}/ 下共 {len(lines)} 项：\n" + "\n".join(lines)


class ReadFile(Tool):
    name = "read_file"
    description = (
        "读取一个本地文本文件（.csv / .md / .txt 等），返回总行数和前若干行内容。"
        "当你不确定文件里有什么列、什么格式时，先用它看一眼。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "文件相对路径，例如 data/sales.csv"},
            "max_lines": {"type": "integer", "description": "最多返回多少行，默认 20"},
        },
        "required": ["path"],
    }

    def run(self, path: str, max_lines: int = 20) -> str:
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(f"文件不存在：{path}")
        if p.is_dir():
            raise IsADirectoryError(f"{path} 是目录，不是文件")
        text = p.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        n = max(1, int(max_lines))
        head = "\n".join(lines[:n])
        return f"{path} 共 {len(lines)} 行，前 {min(len(lines), n)} 行：\n{head}"
