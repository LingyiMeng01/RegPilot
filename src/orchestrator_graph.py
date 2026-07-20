"""
orchestrator_graph.py — 多市场编排顶层图

与现有 graph.py（parse_graph / main_graph，单市场专用）并列、职责分离，
不修改 graph.py 任何内容。

单市场与多市场统一走同一条 Send fan-out 路径（哪怕只有1个市场，也是
fan-out长度为1的特例）——只维护一套 run_market 节点逻辑，符合"单一权威
实现"原则；单市场时fan-out长度1，等价于直接跑一次，无额外开销。

两层关注点分离：
    - LangGraph 的 Send API 只负责"图结构层面的任务分发与结果合并"
      （调度哪些市场分支、结果如何汇总回State）
    - 真正的跨市场并行执行发生在 run_market 节点内部的 ProcessPoolExecutor
      （market_branch_worker.py），用于隔离现有全局状态（详见该文件顶部说明）
    LangGraph 本身对同一superstep内的多个并发节点调用是并行调度的
    （不同 Send 目标在不同线程里被调用），每个线程内部又阻塞等待一个独立
    子进程跑完——完整链路上，市场之间确实是并行的（多线程调度 + 每市场
    独立子进程），只是"真正干活"的并行度由进程边界保证正确性，
    而非线程本身。
"""

import json
from datetime import datetime
from pathlib import Path
from concurrent.futures import ProcessPoolExecutor

from langgraph.graph import StateGraph, END
from langgraph.types import Send

from src.state import OrchestratorState
from src.nodes.node_parse_input import node_parse_input
from src.nodes.node_compare import node_compare, render_comparison_report
from src.market_branch_worker import run_single_market
from src.config_loader import get_category_slug


def _build_orchestrator_run_id(product_category: str) -> str:
    category_slug = get_category_slug(product_category)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"multi_{category_slug}_{timestamp}"


def _route_after_parse(state: OrchestratorState):
    """
    条件边：需要澄清则直接结束（多轮追问循环由调用方 main.py 负责，
    与现有单市场 resolve_user_input() 是同一套模式，图内部不做多轮追问）；
    否则为每个市场生成一个 Send 任务，fan-out 到 run_market 节点。

    orchestrator_run_id 在这里现算（条件边函数本身不能写回State），
    通过每个 Send 的 payload 传给 run_market，再由 run_market 的返回值
    把它写回 State（见 run_market() 实现），确保后续 compare/finalize
    节点能从 State 里正确读到这个值。
    """
    if state.get("needs_clarification"):
        return END

    orchestrator_run_id = state.get("orchestrator_run_id") or _build_orchestrator_run_id(
        state["product_category"]
    )
    return [
        Send(
            "run_market",
            {
                "market_code": market_code,
                "product_category": state["product_category"],
                "product_attributes": state.get("product_attributes") or {},
                "attribute_source": state.get("attribute_source") or {},
                "orchestrator_run_id": orchestrator_run_id,
            },
        )
        for market_code in state["target_markets"]
    ]


def run_market(payload: dict) -> dict:
    """
    Send 目标节点：payload 是 _route_after_parse 里为每个市场构造的独立
    字典（Send允许目标节点接收自定义子集输入，不要求是完整OrchestratorState）。

    容错边界说明（本次修复）：future.result() 必须被 try/except 包裹——
    run_single_market() 内部的 try/except 只覆盖了"main_graph.invoke()
    执行失败"这一种故障（stage="graph_invoke"），但子进程可能在进入该
    try块之前就崩溃（配置加载异常、目录创建权限问题、甚至是被测试代码
    在函数入口处主动抛出），这类异常会原样从 future.result() 重新抛出。
    如果这里不兜底，会直接砸穿整个 orchestrator_graph.invoke()，
    使一个市场分支的故障演变成全局崩溃——这与"显示但标注失败，其余
    市场正常展示"的既定设计目标直接冲突。
    """
    market_code = payload["market_code"]
    try:
        with ProcessPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                run_single_market,
                market_code,
                payload["product_category"],
                payload["product_attributes"],
                payload.get("attribute_source", {}),
                payload["orchestrator_run_id"],
            )
            result = future.result()
    except Exception as e:
        # 子进程在 run_single_market 自身 try 块之外崩溃（或进程池调度层面
        # 出错），这里统一转成与 run_single_market 内部失败分支一致的
        # 结构，stage 标为 "process_pool"，与 "graph_invoke" 区分，
        # 便于事后判断故障发生在流程内部还是流程外部。
        result = {
            "market_code": market_code,
            "status": "error",
            "error": str(e),
            "stage": "process_pool",
        }

    return {
        "market_results": {market_code: result},
        "partial_failures": (
            [{"market_code": market_code, "error": result.get("error"), "stage": result.get("stage")}]
            if result.get("status") != "ok" else []
        ),
        "orchestrator_run_id": payload["orchestrator_run_id"],
    }


def node_finalize(state: OrchestratorState) -> OrchestratorState:
    """汇总节点：渲染最终 Markdown，落盘 comparison_report.md / comparison_summary.json。"""
    summary = state["comparison_summary"]
    report_md = render_comparison_report(summary, state["product_category"])

    orchestrator_run_id = state.get("orchestrator_run_id", "unknown_run")
    run_dir = Path("runs") / orchestrator_run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "comparison_report.md").write_text(report_md, encoding="utf-8")
    (run_dir / "comparison_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )

    print(f"✅ 编排层完成 — 报告已写入 {run_dir / 'comparison_report.md'}")

    return {**state, "final_report": report_md}


def build_orchestrator_graph():
    workflow = StateGraph(OrchestratorState)
    workflow.add_node("parse", node_parse_input)
    workflow.add_node("run_market", run_market)
    workflow.add_node("compare", node_compare)
    workflow.add_node("finalize", node_finalize)

    workflow.set_entry_point("parse")
    workflow.add_conditional_edges("parse", _route_after_parse, ["run_market", END])
    workflow.add_edge("run_market", "compare")
    workflow.add_edge("compare", "finalize")
    workflow.add_edge("finalize", END)

    return workflow.compile()


orchestrator_graph = build_orchestrator_graph()