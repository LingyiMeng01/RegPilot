# RegPilot — AI 出海合规情报 Agent

跨境卖家出海前要回答的第一个问题永远是"这个市场对我这类产品有什么强制性要求"——但答案分散在十几个国家的官方网站、标准目录、认证机构公告里，语言不通、时效不明、真假难辨。RegPilot 是一个基于 LangGraph 的合规情报 Agent：给定「目标市场 + 产品类别」，自动规划检索策略、多轨检索法规原文、判定每条结果的身份与可信度、对过期或存疑条目二次核实，最终产出一份带明确风险标注的结构化报告。

初版聚焦**便携式充电宝**品类，覆盖 EU / US / UK / JP / KR / AU / SA·UAE / IN / TH / BR 共10个市场。

> **English summary**: RegPilot is a LangGraph-based compliance intelligence agent for cross-border sellers. Given a target market and product category, it plans a retrieval strategy, searches for applicable regulations across official and standards-body sources, identifies which specific regulation each result corresponds to, scores source credibility and relevance, re-verifies stale or disputed entries, and produces a structured report with explicit risk flags (language barriers, low-confidence fallback sources, forced-retain placeholders). Initial scope: portable power banks across 10 markets (EU, US, UK, JP, KR, AU, SA/UAE, IN, TH, BR). Built with Python + LangGraph + Tavily search + LLM-based relevance scoring. Full architecture map and five in-depth technical docs (in Chinese) are linked below.

## 架构总览

```mermaid
flowchart LR
    A[parse_input<br/>解析市场+品类] -.-> B[plan<br/>生成法规清单+检索词]
    B --> C[retrieve<br/>多轨检索]
    C --> D[identify<br/>身份归属判定]
    D --> E[validate<br/>可信度评分+状态判定]
    E --> F[reflect<br/>二次补全+去重+兜底]
    F --> G[report<br/>结构化报告]
```

节点间仅通过统一的 `RegPilotState` 传递数据，禁止直接调用；`identify` 判定的 `regulation_id` 一经写入，下游节点全程只读。完整拓扑图、State生命周期与节点职责详见 [`docs/Overview.md`](./docs/Overview.md)。

## 核心能力

- **YAML-first 配置驱动**：新增市场或法规只改 `markets.yaml`，无需碰代码
- **多轨检索 + 身份识别**：结合人工核实锚点、目录页检索、关键词检索，并用独立环节判定每条结果对应哪条具体法规，避免因标题格式差异误判丢弃核心法规
- **五层过滤与可信度评分**：来源权威性、时效性、相关性多维度评分，去重晚于相关性判定，避免语义无关但权威分更高的页面误伤真正相关的结果
- **判分审计可追溯**：LLM 打分决策全程留痕，支持抽样人工标注与准确率回归验证
- **兜底透明化**：核心法规找不到可信来源时不会静默丢弃，而是标记为"强制保留"并在报告中明确提示不可直接采信

## 当前局限

RegPilot 目前是一条**固定拓扑的线性 workflow**，不是自主决策的 Agent——执行路径在编译期已确定，没有分支、并行或运行时才决定的路径选择。基于这个定位，当前版本明确不能做到：

- **无法区分具体 SKU**：只支持"市场+品类"两个输入维度，无法感知容量、功率、销售模式等会实质改变适用法规范围的产品参数
- **停留在信息汇总，未触达决策**：报告能回答"有哪些法规"，不能回答"具体测试项、认证流程、大概多少钱"
- **无法处理组合型任务**：例如"同一SKU卖欧盟+美国+日本，对比认证差异并给出优先级"，需要先识别任务结构、再并行处理、最后综合推理，超出当前固定线性图的能力范围

这些局限是刻意的架构取舍而非遗漏——完整的演进路线（State扩展 → agentic loop → Planner-Aggregator）见 [`docs/Overview.md`](./docs/Overview.md#五架构演进从-workflow-到-agent)。

## 示例输出

以下为沙特阿拉伯市场充电宝品类的真实报告片段（概览部分）：

| 项目 | 内容 |
|------|------|
| 目标市场 | 沙特阿拉伯 |
| 正文法规条目数 | 17 条 |
| 数据质量 | ⚠️ 建议核实 17 条 |
| 语言问题（官方来源非英文，需核实翻译） | 是，共 6 条 |
| 核心法规强制保留（来源可信度低） | 是，共 6 条，见 🔴 标记，请勿直接采信 |
| 人工核实锚点确认（非实时检索） | 是，共 3 条，见 📌 标记 |

报告正文中，每条法规都会标注发布机构、可信度分数、原文链接，并在存在语言壁垒、来源降级、分数封顶等情况时给出对应提示——完整示例见 [`examples/report_sample.md`](./examples/report_sample.md)。

## 运行

要求 Python ≥ 3.10.

```bash
pip install -e .
```

在 `.env` 中配置 `OPENAI_API_KEY`（或对应 LLM 服务商密钥）与 `TAVILY_API_KEY`。

> **运行前请注意**：`main.py` 中的多轮输入解析（市场/品类识别、不足时追问）目前通过 `_get_next_user_turn()` 模拟固定的三轮输入，用于开发期验证 `parse_graph` 的追问循环逻辑，尚未接入真实交互层（CLI `input()` 或前端请求）。真实接入时只需替换这一个函数的实现，`resolve_user_input()` 的循环控制逻辑无需改动。

```bash
python main.py
```

单次运行会在 `runs/<run_id>/` 下生成完整产物：`report.md`（合规报告）、`run.log`（运行日志）、`state_snapshot.json`（State快照，便于排查具体某次运行）。该目录为运行时产出，不纳入版本库（见 `.gitignore`）；报告结构与标注体系的示例见 [`examples/report_sample.md`](./examples/report_sample.md)。

## 架构与深度文档

系统由 7 个 LangGraph 节点串联：`input → plan → retrieve → identify → validate → reflect → report`，另有独立的 `parse_input` 子图负责前置的多轮输入解析。

完整架构地图、State生命周期、五份技术文档导航、以及从当前 workflow 向 agent 架构演进的具体路线，见 **[`docs/Overview.md`](./docs/Overview.md)**。

按关注点划分的五份深度文档：

| 文档                                                        | 回答的问题 |
|-----------------------------------------------------------|---|
| [检索与规划架构](./docs/RegPilot_检索与规划架构_技术文档_v1.md)             | 系统如何决定搜什么、从哪搜 |
| [过滤架构](./docs/RegPilot_过滤架构_技术文档_v1.md)                   | 一条法规如何被判定去留、评分、去重 |
| [判分审计](./docs/RegPilot_判分审计_技术文档_v1.md)                   | LLM打分决策如何被追溯 |
| [测试与指标体系](./docs/RegPilot_测试与指标体系_技术文档_v1.md)             | 如何验证系统正确性 |
| [Reporting统计体系](./docs/RegPilot_Reporting统计体系_技术文档_v1.md) | 处理结果如何被计数展示 |

配置字段/数据结构速查见 [`SCHEMA_REFERENCE.md`](./docs/SCHEMA_REFERENCE.md)。

## 开发与评测工具

`scripts/` 下有一套配套的开发/评测工具，非运行时依赖，独立于主流程：

| 脚本 | 用途 |
|---|---|
| `validate_config.py` | `markets.yaml` 配置完整性校验，可接入 CI |
| `record_fixture.py` / `test_regression.py` | 回归测试基准录制与运行（轨道A） |
| `aggregate_metrics.py` | 真实运行指标定期汇总（轨道B） |
| `label_audit.py` / `eval_llm_judgment.py` | LLM 判分人工标注与准确率回归验证 |

具体用法与命令速查见 [测试与指标体系](./docs/RegPilot_测试与指标体系_技术文档_v1.md) 和 [判分审计](./docs/RegPilot_判分审计_技术文档_v1.md) 两份文档。

## 技术栈

Python · LangGraph · Tavily（检索）· DeepSeek/OpenAI 兼容 LLM · PyYAML

---

## Roadmap

当前架构的核心局限与演进方向（State扩展、agentic deep-dive、多市场并行比较）详见 [`docs/Overview.md`](./docs/Overview.md#五架构演进从-workflow-到-agent) 第五节。用户反馈闭环、批量查询、团队协作、一键导出等产品化功能有意暂不实现，原因同样在该节说明。