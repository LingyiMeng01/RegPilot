"""
RegPilot 工作流定义 — graph.py
职责：将所有节点串联为 LangGraph StateGraph，定义执行顺序。

当前工作流（线性）：
  node_input → node_plan → node_retrieve → node_identify → node_validate → node_reflect → node_deep_dive → node_report

node_identify：
  职责单一——给每条检索结果判定 regulation_id（法规身份），且只在这一个节点判定一次。
  判定优先级：① keyword_regulation_map 直接命中（专项搜索词，高置信度）
            ② 正则从标题/URL提取法规号，匹配 regulation_list 已知ID
            ③ 仍未命中则交给 LLM 做结构化分类，或显式标记为 None（未识别）
  下游所有节点（validate/reflect/report）只读 regulation_id，禁止重新推断身份。

2026-08 重构说明（属性澄清网关 + parse_graph checkpointer化）：
    此前 node_hitl_gate（deep_dive阶段的HITL真中断）已删除——法规适用性的
    结构化澄清（disputed_threshold机制）整体前移到 parse_graph 内部的
    node_attribute_gateway，在 plan 之前就把"这条产品参数是否已知"问清楚，
    而不是等到 deep_dive 阶段才发现信息不足。main_graph（本文件的
    build_graph()）现在从头到尾不再包含任何 interrupt() 调用——
    node_deep_dive 只负责"搜集落地细节"，不再产出 hitl_would_trigger 之类
    的中断信号。

    parse_graph（build_parse_graph()）现在包含三个节点，内部驱动"市场/
    品类追问"与"disputed_threshold属性澄清"两类多轮追问，机制统一为
    Command(resume=...)：

        parse_input → [条件边] ─┬─→ clarify_market_category → parse_input（循环）
                                ├─→ attribute_gateway → END
                                └─→ END（追问轮数超限，仍未解析成功）

    parse_input 本身不含 interrupt()，可以安全地在每次 resume 后重新
    执行——它每次都是对累积文本做一次全新的、完整的重新解析（这正是
    "自我纠错能力"的来源：机制上和重构前完全一致，只是驱动循环的
    主体从 main.py 里的 Python for 循环变成了图内部的条件边）。真正
    包含 interrupt() 的节点（clarify_market_category / attribute_gateway）
    保持轻量，符合"含interrupt()的节点必须轻量，避免resume时重复触发
    昂贵操作"这条项目既有纪律。

可扩展方向：
  - 加入 Cross-market Comparison Agent（多市场并行后合并，已在 orchestrator_graph.py 实现雏形）
  - 加入 Action Plan Agent（独立于 node_report 的认证路径规划节点）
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
    node_deep_dive,
    node_report,
)
from src.nodes.node_clarify_market_category import node_clarify_market_category
from src.nodes.node_attribute_gateway import node_attribute_gateway

# 市场/品类最大追问轮数（原 main.py::MAX_CLARIFICATION_ROUNDS 迁移至此）——
# 现在由 parse_graph 内部的条件边直接消费，main.py 需要这个数字时从本模块导入，
# 不再各自维护一份。
MAX_CLARIFICATION_ROUNDS = 3


def _route_after_parse_input(state: RegPilotState):
    """
    parse_input 之后的条件边：
        - 解析成功（needs_clarification=False）→ 进入属性澄清网关
        - 解析失败且未超限 → 进入市场/品类追问节点（会循环回parse_input）
        - 解析失败且已超限 → 直接结束，needs_clarification 保持 True，
          交由调用方（main.py::resolve_user_input()）识别并处理

    "超限"判断用 clarification_round（已完成的追问循环次数，从0开始）而非
    "已消耗的用户输入轮数"——两者相差1（首轮输入在调用方invoke()时已经
    提供，不经过本节点计数）。MAX_CLARIFICATION_ROUNDS=3 语义是"最多3轮
    用户输入"，因此本节点允许的追问循环上限是 MAX_CLARIFICATION_ROUNDS-1
    次（1次首轮 + 最多2次追问 = 3轮），与原 main.py 里
    `for turn_idx in range(MAX_CLARIFICATION_ROUNDS)` 的语义完全对齐。
    """
    if not state.get("needs_clarification"):
        return "attribute_gateway"
    if state.get("clarification_round", 0) >= MAX_CLARIFICATION_ROUNDS - 1:
        return END
    return "clarify_market_category"


def _route_after_attribute_gateway(state: RegPilotState):
    """
    条件边：本轮 attribute_gateway 触发了新的追问（pending_attribute_questions
    非空）→ 路由回 parse_input 重新解析；否则（无候选/已全部确认/已达轮数
    上限）→ 直接结束，parse_graph 跑到 END。
    """
    if state.get("pending_attribute_questions"):
        return "parse_input"
    return END


def build_parse_graph(checkpointer=None) -> StateGraph:
    """
    独立的输入解析 graph：市场/品类解析 + 属性阈值澄清，均通过
    interrupt()/Command(resume=...) 驱动多轮追问。

    必须传入 checkpointer 才能正常工作——本图含 interrupt() 调用，
    不带 checkpointer 编译出的图在第一次遇到 interrupt() 时会直接报错，
    这是刻意的"快速失败"设计，不提供无checkpointer的可用默认值。

    与 main_graph 分开编译的原因：main.py 需要先拿到解析结果（含已经
    通过disputed_threshold澄清确认/排除的属性）构建 run_id，再调用
    main_graph；parse阶段的多轮追问循环也不适合和主线性流程共享同一张图。
    """
    workflow = StateGraph(RegPilotState)
    workflow.add_node("parse_input", node_parse_input)
    workflow.add_node("clarify_market_category", node_clarify_market_category)
    workflow.add_node("attribute_gateway", node_attribute_gateway)

    workflow.set_entry_point("parse_input")
    workflow.add_conditional_edges(
        "parse_input",
        _route_after_parse_input,
        ["clarify_market_category", "attribute_gateway", END],
    )
    workflow.add_edge("clarify_market_category", "parse_input")
    workflow.add_conditional_edges(
        "attribute_gateway", _route_after_attribute_gateway, ["parse_input", END],
    )
    return workflow.compile(checkpointer=checkpointer)


def build_graph(checkpointer=None) -> StateGraph:
    """
    构建并返回编译好的主工作流（不含输入解析，解析已由 parse_graph 独立完成）
    调用方执行 graph.invoke(initial_state) 即可运行完整流程。

    checkpointer 仍然保留（即使本图内部不再有任何 interrupt() 调用）——
    它提供的"运行崩溃后可从最近节点恢复"能力与本次重构无关，成本很低，
    不因为"暂时用不到中断"就顺带拿掉。
    """
    workflow = StateGraph(RegPilotState)

    workflow.add_node("input",    node_input)
    workflow.add_node("plan",     node_plan)
    workflow.add_node("retrieve", node_retrieve)
    workflow.add_node("identify", node_identify)
    workflow.add_node("validate", node_validate)
    workflow.add_node("reflect",  node_reflect)
    workflow.add_node("deep_dive",node_deep_dive)
    workflow.add_node("report",   node_report)

    workflow.set_entry_point("input")
    workflow.add_edge("input",    "plan")
    workflow.add_edge("plan",     "retrieve")
    workflow.add_edge("retrieve", "identify")
    workflow.add_edge("identify", "validate")
    workflow.add_edge("validate", "reflect")
    workflow.add_edge("reflect",  "deep_dive")
    workflow.add_edge("deep_dive", "report")   # ← 改动：不再经过 hitl_gate
    workflow.add_edge("report",   END)

    return workflow.compile(checkpointer=checkpointer)


# 全局图实例：main_graph 提供一个不带checkpointer的模块级默认实例，供不需要
# 中断能力的调用方（如某些测试场景）直接使用。
#
# parse_graph 不再提供模块级默认实例——它现在含 interrupt()，不带
# checkpointer 无法正常工作，调用方必须显式调用 build_parse_graph(checkpointer=...)。
graph = build_graph()