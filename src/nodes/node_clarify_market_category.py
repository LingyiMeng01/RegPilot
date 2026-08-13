"""
市场/品类追问中断节点 — node_clarify_market_category.py

职责：
    仅负责"暂停、把用户下一轮输入拼进 raw_user_input"这一件事，不做任何
    LLM调用、不做任何解析——真正的解析逻辑完全在 node_parse_input 里，
    每次 resume 后由 graph.py 的条件边重新路由回 parse_input，用完整的
    累积文本重新解析一次。

为什么这样设计能保留"自我纠错能力"：
    这套机制在 2026-08 重构前后，node_parse_input 每次收到的都是"目前为止
    用户说过的全部内容拼接起来的完整文本"——LLM 每次都基于完整上下文
    重新判断，用户前面说错/说漏的内容可以在后续轮次里被自然纠正。重构
    只改变了"谁来驱动多轮循环"（从 main.py 里的 Python for 循环，变成
    图内部的 interrupt()/Command(resume=...)），解析本身的输入形态和
    自纠错特性完全不变。

为什么必须是独立的轻量节点（而不是把 interrupt() 塞进 node_parse_input 内部）：
    LangGraph 的 interrupt() 恢复语义是"整个节点函数从头重新执行"——如果
    interrupt() 调用点在 node_parse_input 内部，resume 后会把该节点已经
    做过的 LLM 调用重新触发一次（这次调用不是 interrupt()，不会被自动
    缓存重放），既浪费成本又可能产出与第一次不同的结果。拆成独立节点后，
    本节点在 resume 时重新执行的只是"拼接字符串+自增计数器"这几行代码，
    代价可忽略——与项目里 node_deep_dive/node_hitl_gate 的拆分是同一条
    既有纪律（该拆分模式的完整解释见已删除的 node_hitl_gate.py 历史版本
    文档字符串）。
"""

from src.state import RegPilotState


def node_clarify_market_category(state: RegPilotState) -> RegPilotState:
    """
    读取：raw_user_input, clarification_reasons, clarification_round
    写入：raw_user_input（追加本轮用户回答）, clarification_round（自增1）

    interrupt() 的 payload 形如：
        {"stage": "market_category", "reasons": [<面向用户的澄清说明>, ...]}

    resume 时期望传入的 payload 是用户下一轮输入的原始文本（str），
    与 main.py::resolve_user_input() 里 Command(resume=next_turn) 的
    调用形态一一对应。
    """
    from langgraph.types import interrupt

    payload = {
        "stage": "market_category",
        "reasons": state.get("clarification_reasons") or [],
    }
    next_turn = interrupt(payload)
    # 执行到这一行，说明这是resume之后的重新执行（第一次执行会在
    # 上面interrupt()调用处直接中断，不会到达这里）

    accumulated = f'{state.get("raw_user_input", "")} {next_turn}'.strip()

    return {
        **state,
        "raw_user_input": accumulated,
        "clarification_round": state.get("clarification_round", 0) + 1,
    }