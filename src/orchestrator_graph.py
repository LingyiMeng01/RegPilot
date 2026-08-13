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
from src.nodes.node_compare import node_compare, render_comparison_report
from src.market_branch_worker import run_single_market
from src.config_loader import get_category_slug


def build_orchestrator_run_id(product_category: str) -> str:
    category_slug = get_category_slug(product_category)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"multi_{category_slug}_{timestamp}"


def _fan_out_to_markets(state: OrchestratorState):
    """
    条件入口：为每个市场生成一个 Send 任务，fan-out 到 run_market 节点。

    2026-08 起（HITL机制迁移 + 死代码清理）：此前存在的 "parse" 节点
    （直接调用 node_parse_input，不含市场/品类追问循环、不含属性澄清
    网关）及配套的 _entry_router() 兜底分支已删除——原因：
        1) 唯一真实调用方 main.py::main_orchestrator() 恒先完整跑完
           resolve_user_input()（驱动独立的 parse_graph）才调用本图，
           target_markets/orchestrator_run_id 调用时必然已就绪，这条
           "parse" 兜底路径在当前代码库里从未被触发；
        2) 市场/品类追问循环、属性澄清网关现在整体收拢进了 parse_graph
           （与本编排层图彻底解耦），这条兜底路径就算被调用，也无法
           提供完整的澄清能力，是一条"看起来支持、实际行为不完整"的
           误导性代码，一并清理，不保留"以防万一"的占位实现。
    如果未来确实需要一个不经 resolve_user_input() 预处理、只传
    raw_user_input 就能跑的编排层入口，应重新设计（复用 parse_graph
    而非重新引入一个残缺的 node_parse_input 直连分支），不是恢复本次
    删除的旧代码。
    """
    orchestrator_run_id = state["orchestrator_run_id"]
    return [
        Send(
            "run_market",
            {
                "market_code": market_code,
                "product_category": state["product_category"],
                "product_attributes": state.get("product_attributes") or {},
                "attribute_source": state.get("attribute_source") or {},
                "disputed_threshold_judgments": state.get("disputed_threshold_judgments") or {},  # ← 修复：此前遗漏
                "unmapped_user_context": state.get("unmapped_user_context"),  # ← 修复：此前遗漏
                "orchestrator_run_id": orchestrator_run_id,
            },
        )
        for market_code in state["target_markets"]
    ]


def run_market(payload: dict) -> dict:
    """
    Send 目标节点：payload 是 _fan_out_to_markets 里为每个市场构造的独立
    字典（Send允许目标节点接收自定义子集输入，不要求是完整OrchestratorState）。

    容错边界说明：future.result() 必须被 try/except 包裹——
    run_single_market() 内部的 try/except 只覆盖了"main_graph.invoke()
    执行失败"这一种故障（stage="graph_invoke"），但子进程可能在进入该
    try块之前就崩溃（配置加载异常、目录创建权限问题、甚至是被测试代码
    在函数入口处主动抛出），这类异常会原样从 future.result() 重新抛出。
    如果这里不兜底，会直接砸穿整个 orchestrator_graph.invoke()，
    使一个市场分支的故障演变成全局崩溃——这与"显示但标注失败，其余
    市场正常展示"的既定设计目标直接冲突。

    # 不纳入pytest自动化回归：本函数依赖 ProcessPoolExecutor 提交任务，
    # 详细原因见 market_branch_worker.py 顶部"自动化测试覆盖范围说明"，
    # 该说明同样适用于本函数。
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
                payload.get("disputed_threshold_judgments", {}),  # ← 修复：此前遗漏
                payload.get("unmapped_user_context"),  # ← 修复：此前遗漏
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

    is_error = result.get("status") != "ok"   # ← 简化：不再有 paused_for_hitl 分支

    return {
        "market_results": {market_code: result},
        "partial_failures": (
            [{"market_code": market_code, "error": result.get("error"), "stage": result.get("stage")}]
            if is_error else []
        ),
        "orchestrator_run_id": payload["orchestrator_run_id"],
    }


def node_finalize(state: OrchestratorState) -> OrchestratorState:
    """汇总节点：渲染最终 Markdown，落盘 comparison_report.md / comparison_summary.json。"""
    summary = state["comparison_summary"]
    report_md = render_comparison_report(
        summary,
        state["product_category"],
        priority_rows=state.get("priority_ranking"),
        conflict_warnings=state.get("conflict_warnings", ""),
    )

    orchestrator_run_id = state.get("orchestrator_run_id", "unknown_run")
    run_dir = Path("runs") / orchestrator_run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "comparison_report.md").write_text(report_md, encoding="utf-8")
    (run_dir / "comparison_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )

    print(f"✅ 编排层完成 — 报告已写入 {run_dir / 'comparison_report.md'}")

    return {"final_report": report_md}


def _join_markets(state: OrchestratorState) -> dict:
    """
    纯粹的汇合节点，不做任何业务逻辑，只是利用"多个Send实例指向同一个
    无条件下游节点时，LangGraph会等全部实例完成才调度该节点"这条barrier
    语义，把 run_market 的并行分支强制汇合成单一执行点，再由下游
    conditional edge统一判断路由——避免条件边直接挂在Send目标节点
    (run_market)本身时，出现"某个分支单独完成就独立触发路由，看不到
    其他分支最新状态"的竞态。

    必须返回空字典：market_results/partial_failures已经通过各自的
    reducer在run_market阶段合并完毕，这里不需要也不能再重复写一遍。
    """
    return {}


def build_orchestrator_graph(checkpointer=None):
    workflow = StateGraph(OrchestratorState)
    workflow.add_node("run_market", run_market)
    workflow.add_node("join_markets", _join_markets)
    workflow.add_node("compare", node_compare)
    workflow.add_node("finalize", node_finalize)

    workflow.set_conditional_entry_point(_fan_out_to_markets, ["run_market"])
    workflow.add_edge("run_market", "join_markets")
    workflow.add_edge("join_markets", "compare")   # ← 改为普通边，不再条件判断
    workflow.add_edge("compare", "finalize")
    workflow.add_edge("finalize", END)

    return workflow.compile(checkpointer=checkpointer)


orchestrator_graph = build_orchestrator_graph()   # 默认无checkpointer；main_orchestrator()
                                                   # 需要自行 build_orchestrator_graph(checkpointer=...)
                                                   # 才能支持真中断，见 main.py