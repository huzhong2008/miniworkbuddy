# MiniWorkBuddy

一句话 → 自动拆解步骤 → 调用工具 → 交付成品 的本地智能体助手。

输入一句自然语言任务，程序自主规划步骤、调用工具，最终产出可查看的成品文件（图表 + Word 报告），全过程可见。

## 快速开始

```powershell
# 1. 安装依赖
pip install -r requirements.txt

# 2. 不需要 API key，先验证主循环能不能跑通
python app.py --mock

# 3. 查看所有工具
python app.py --tools
```

## 接入真实大模型

```powershell
copy .env.example .env
# 编辑 .env，填入你的 LLM_API_KEY（DeepSeek / OpenAI 均可）
python app.py "把 data/sales.csv 按月份汇总，生成图表，出一份 Word 报告"
```

## 工具清单（5 个）

| 工具 | 作用 | 类别 |
|---|---|---|
| `list_dir` | 列目录，确认数据文件位置 | 读文件 |
| `read_file` | 读取文本文件，返回行数与前若干行 | 读文件 |
| `analyze_csv` | 按列分组求和、算占比 | 算数据 |
| `make_chart` | 把统计结果画成柱状图 PNG | 出成品 |
| `export_docx` | 把整理好的内容导出成 Word | 出成品 |

## 目录结构

```
app.py              命令行入口（执行过程可见）
agent/loop.py       ★ 主循环：规划 → 执行 → 结果回填，自己实现
agent/prompts.py    系统提示词
llm/client.py       大模型调用层（含 MockLLM，可离线验证）
tools/base.py       工具基类（统一接口）
tools/registry.py   工具注册表（加工具只改这里）
tools/*.py          5 个具体工具
data/sales.csv      演示数据
output/             成品输出目录
```

## 设计要点

- **主循环自己实现**：没有使用 LangChain / CrewAI / AutoGen 等任何 Agent 框架，`agent/loop.py` 就是"规划→执行"的完整循环。
- **工具插件化**：所有工具继承 `tools/base.py` 的 `Tool`，新增工具只需新建文件并在 `tools/registry.py` 注册，主循环无需改动。
- **失败可自愈**：工具异常被转换为 `[错误] ...` 字符串回填给模型，模型可据此修正参数重试。
- **过程可见**：主循环通过事件回调 `emit(kind, data)` 输出每一步，命令行实时打印，后续可接前端界面。

## 离线演示

`python app.py --mock` 使用写死的假模型，不消耗 token、不依赖网络，可直接演示完整链路。
