"""工具基类：所有工具都长成这个样子。

为什么要统一？
  主循环不需要知道"读文件"和"画图"有什么区别，
  它只认 name / parameters / run() 这套统一接口。
  于是加第 5、第 6 个工具时，主循环一行都不用改。
"""

from __future__ import annotations

from abc import ABC, abstractmethod


class Tool(ABC):
    # 工具名：模型靠这个名字调用它，用英文小写下划线
    name: str = ""
    # 工具说明：模型靠这段文字判断"该不该用、什么时候用"——写得越清楚，模型越靠谱
    description: str = ""
    # 参数说明：JSON Schema 格式
    parameters: dict = {}

    def schema(self) -> dict:
        """转换成 OpenAI tools 参数要求的格式。"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    @abstractmethod
    def run(self, **kwargs) -> str:
        """真正干活的地方。返回值会原样喂回给模型，所以尽量返回文字描述。"""
        raise NotImplementedError
