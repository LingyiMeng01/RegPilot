"""
RegPilot 工作流定义 — graph.py
职责：将所有节点串联为 LangGraph StateGraph，定义执行顺序。

当前工作流（线性）：
  node_input → node_plan → node_retrieve → node_identify → node_validate → node_reflect → node_report

node_identify（新增于本次重构）：
  职责单一——给每条检索结果判定 regulation_id（法规身份），且只在这一个节点判定一次。
  判定优先级：① keyword_regulation_map 直接命中（专项搜索词，高置信度）
            ② 正则从标题/URL提取法规号，匹配 regulation_list 已知ID
            ③ 仍未命中则交给 LLM 做结构化分类，或显式标记为 None（未识别）
  下游所有节点（validate/reflect/report）只读 regulation_id，禁止重新推断身份。
  这是为了修复 LVD/RED 等核心法规因标题格式多样、正则覆盖不到而被误判为"非核心"丢弃的问题——
  根因是"身份判断"原先被分散在多个节点里隐式进行，现在收口为单一环节、单一职责。

可扩展方向：
  - 在 node_validate 后加条件分支：
    若 expired 条目超过阈值则触发 node_reflect，否则直接跳到 node_report
  - 加入 Cross-market Comparison Agent（多市场并行后合并）
  - 加入 Action Plan Agent（独立于 node_report 的认证路径规划节点）
  - 接入 Human-in-the-loop：对 Tier 3 市场报告，暂停等待人工确认后再生成
"""

from langgraph.graph import StateGraph, END
from src.state import RegPilotState
from src.nodes import (
    node_input,
    node_parse_input,
    node_plan,
    node_retrieve,
    node_identify,
    node_validate,
    node_reflect,
    node_report,
)


def build_parse_graph() -> StateGraph:
    """
    独立的输入解析小 graph，只含 node_parse_input 一个节点。
    与 main_graph 分开编译的原因见 node_parse_input.py 顶部说明——
    main.py 需要先拿到解析结果构建 run_id，再调用 main_graph。
    """
    workflow = StateGraph(RegPilotState)
    workflow.add_node("parse_input", node_parse_input)
    workflow.set_entry_point("parse_input")
    workflow.add_edge("parse_input", END)
    return workflow.compile()


def build_graph() -> StateGraph:
    """
    构建并返回编译好的主工作流（不含输入解析，解析已由 parse_graph 独立完成）
    调用方执行 graph.invoke(initial_state) 即可运行完整流程
    """

    # 初始化 StateGraph，绑定全局状态类型
    workflow = StateGraph(RegPilotState)

    # ── 注册所有节点 ──
    workflow.add_node("input",    node_input)
    workflow.add_node("plan",     node_plan)
    workflow.add_node("retrieve", node_retrieve)
    workflow.add_node("identify", node_identify)
    workflow.add_node("validate", node_validate)
    workflow.add_node("reflect",  node_reflect)
    workflow.add_node("report",   node_report)

    # ── 定义执行顺序（线性工作流）──
    workflow.set_entry_point("input")
    workflow.add_edge("input",    "plan")
    workflow.add_edge("plan",     "retrieve")
    workflow.add_edge("retrieve", "identify")
    workflow.add_edge("identify", "validate")
    workflow.add_edge("validate", "reflect")
    workflow.add_edge("reflect",  "report")
    workflow.add_edge("report",   END)

    return workflow.compile()


# 全局图实例，main.py 直接导入使用
parse_graph = build_parse_graph()
graph = build_graph()