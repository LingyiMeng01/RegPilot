"""
市场分支执行器 — src/market_branch_worker.py

职责：
    在独立的操作系统进程中，完整执行一次单市场 RegPilot 主流程（编排层的
    parse阶段已在顶层完成，这里直接从 target_market/product_category/
    product_attributes 开始跑现有 main_graph：
    input→plan→retrieve→identify→validate→reflect→report），
    并把产出的完整 State + 报告文件写入
    runs/<orchestrator_run_id>/<market_code>/。

为什么用独立进程而不是线程/asyncio（架构决策，详见对话确认记录）：
    现有实现里 main.py._Tee（直接替换全局 sys.stdout/stderr）、
    llm_audit._run_sample_state（审计采样计数器）、llm_client 的模块级
    调用日志，都是**进程级全局可变状态**，靠 REGPILOT_RUN_ID/
    REGPILOT_RUN_DIR 环境变量 + reset_*() 在单次运行开始时归零一次。
    这套设计对"一个进程只跑一个market"成立，若在同一进程内用线程/asyncio
    并发跑多个market，这些全局状态会互相踩踏（A市场日志混进B市场run.log，
    审计采样计数器也会被共享而非按market隔离）。

    本次编排层雏形选择"进程级隔离"而非重构这些全局状态为显式传参——
    每个OS进程有独立的 sys.stdout/环境变量/模块全局变量，天然不互相踩踏，
    且完全不需要改动 main.py/llm_client.py/llm_audit.py 的既有实现。
    这不是权宜之计，而是刻意让本次编排层改动不牵连现有审计/指标体系，
    与项目一贯的"改动一处不牵连其余"原则一致。若未来需要更细粒度的
    单进程内并发，需要先完成全局状态重构，那是独立的技术债，不与
    编排层雏形混在一起做。

# ══════════════════════════════════════════════
# 自动化测试覆盖范围说明（2026-07）
# ══════════════════════════════════════════════
# run_single_market() 不纳入 test_regression.py 的
# pytest自动化回归，原因分三层，不是工程量问题：
#   ① orchestrator_graph.run_market() 通过 ProcessPoolExecutor.submit()
#      调用本模块函数——真实场景下被提交的必须是可pickle的顶层对象，
#      测试里现场造的假函数/闭包/lambda 天然不满足这个条件，这是Python
#      语言机制的硬限制，不是可以靠更精巧的mock绕过的工程问题。
#   ② 若不经ProcessPoolExecutor、在测试进程内直接调用本函数验证
#      跨进程隔离机制本身，需要把input→...→report全部节点的
#      LLM/Tavily依赖重新mock一遍，投入巨大，且这样测出来的东西对
#      "跨进程隔离是否真的生效"（本文件顶部docstring所述的核心设计
#      动机）没有任何覆盖力——因为这样测压根没有跨进程。
#   ③ 本文件要保护的核心属性（_Tee/审计采样计数器等进程级全局状态的
#      隔离性）在定义上就要求真实OS进程边界，任何同进程内的mock手段
#      都无法验证这个属性成立与否。
# 替代方案：手动端到端验证清单，见项目技术文档《P1-C 测试方案》第三节。
"""

import os
import sys
import json
import logging
from pathlib import Path
from typing import Any

from langgraph.checkpoint.sqlite import SqliteSaver

from src.llm_client import reset_call_log
from src.utils.llm_audit import reset_audit_sample_state
from src.utils.metrics_collector import collect_run_metrics
from src.config_loader import CODE_TO_MARKET_NAME_MAP
from src.graph import build_graph


class _Tee:
    """
    与 main.py 中的 _Tee 实现完全一致，刻意在本文件内独立复制而非
    import main.py——子进程执行入口应自成一体，不依赖"顺手带过来"的耦合
    （虽然当前 main.py 没有 import 时的副作用风险，但保持独立更安全）。
    每个子进程各自替换自己的 sys.stdout，进程间互不共享，因此不存在
    跨market互相踩踏的风险。
    """
    def __init__(self, *streams):
        self._streams = streams

    def write(self, data):
        for s in self._streams:
            s.write(data)
            s.flush()

    def flush(self):
        for s in self._streams:
            s.flush()

    def isatty(self):
        return self._streams[0].isatty() if hasattr(self._streams[0], "isatty") else False

    def fileno(self):
        return self._streams[0].fileno()


def _setup_branch_logging(run_dir: Path) -> None:
    log_path = run_dir / "run.log"
    log_file = open(log_path, "a", encoding="utf-8", buffering=1)
    sys.stdout = _Tee(sys.__stdout__, log_file)
    sys.stderr = _Tee(sys.__stderr__, log_file)
    logging.basicConfig(
        level=logging.INFO,
        format="%(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
        force=True,
    )
    for noisy_logger in ("httpx", "httpcore", "openai"):
        logging.getLogger(noisy_logger).setLevel(logging.WARNING)


def _open_market_checkpointer(run_dir: Path):
    """
    返回 (checkpointer_context_manager, checkpoint_path)。
    每个市场分支独立的 sqlite 文件，路径固定在 run_dir/checkpoint.db。
    checkpoint_path 目前仅由调用方按需读取（如崩溃后人工排查），
    main_graph 本身不再产生中断，因此不存在"续跑"这一使用场景。
    """
    checkpoint_path = str(run_dir / "checkpoint.db")
    return SqliteSaver.from_conn_string(checkpoint_path), checkpoint_path


def _finalize_market_result(
    final_state: dict[str, Any],
    run_dir: Path,
    sub_run_id: str,
    market_code: str,
) -> dict[str, Any]:
    """
    run_single_market() 的尾部逻辑：指标收集 + 报告/快照落盘。
    独立拆出为函数，保持与其原有结构一致，也便于未来若有第二个调用方
    复用（如崩溃恢复重跑）时不需要重新组织代码。
    """
    logger = logging.getLogger("regpilot")
    try:
        collect_run_metrics(final_state, run_id=sub_run_id, run_dir=run_dir)
    except Exception as e:
        logger.warning(f"⚠️ [{market_code}] 指标收集失败（不影响该分支报告）：{e}")

    try:
        (run_dir / "report.md").write_text(final_state["final_report"], encoding="utf-8")
        (run_dir / "state_snapshot.json").write_text(
            json.dumps(final_state, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
    except Exception as e:
        logger.warning(f"⚠️ [{market_code}] 报告文件写入失败：{e}")

    logger.info(f"✅ [{market_code}] 市场分支完成")
    return {"market_code": market_code, "status": "ok", "final_state": final_state}


def run_single_market(
    market_code: str,
    product_category: str,
    product_attributes: dict[str, Any],
    attribute_source: dict[str, Any],
    disputed_threshold_judgments: dict[str, Any],  # ← 修复：此前遗漏，
                                       # 导致本市场分支内 node_plan() 读到
                                       # 空字典，disputed_threshold 的排除/
                                       # 确认结果全部丢失，退化为"从未确认"
    unmapped_user_context: str | None,  # ← 修复：同上，此前遗漏导致本市场
                                       # 报告的"用户提及但未参与判断"展示区
                                       # 恒为空
    orchestrator_run_id: str,
    runs_root: str = "runs",
) -> dict[str, Any]:
    """
    子进程入口函数（供 ProcessPoolExecutor.submit() 调用，必须是模块级
    函数以便可被 pickle——这是选它而非闭包/嵌套函数作为worker的硬性约束）。

    返回：
        成功：{"market_code": ..., "status": "ok", "final_state": {...完整RegPilotState...}}
        失败：{"market_code": ..., "status": "error", "error": str, "stage": str}

    注意：target_market 传入 main_graph 时用中文标准名（如"欧盟"）而非
    市场代码（"EU"）——load_market_config() 两种输入都能正确解析，
    但 node_report.py 会把 target_market 原样展示在报告"目标市场"一栏，
    传中文名能保持与现有单市场报告一致的展示质量。

    2026-08 起（HITL机制迁移）：main_graph（input→...→report）不再包含
    任何 interrupt() 调用点——法规适用性澄清已整体前移到 parse_graph
    内部（编排层顶层的市场/品类追问 + 属性澄清网关，见 orchestrator_graph.py
    顶部说明），因此本函数不再需要检查/返回 "paused_for_hitl" 状态，
    配套的 resume_single_market() 已一并删除。
    """
    run_dir = Path(runs_root) / orchestrator_run_id / market_code
    run_dir.mkdir(parents=True, exist_ok=True)
    _setup_branch_logging(run_dir)
    logger = logging.getLogger("regpilot")

    sub_run_id = f"{orchestrator_run_id}__{market_code}"
    os.environ["REGPILOT_RUN_ID"] = sub_run_id
    os.environ["REGPILOT_RUN_DIR"] = str(run_dir)
    reset_call_log()
    reset_audit_sample_state()

    logger.info("=" * 50)
    logger.info(f"🚀 [{market_code}] 市场分支启动 run_id={sub_run_id}")
    logger.info("=" * 50)

    initial_state = {
        "target_market": CODE_TO_MARKET_NAME_MAP.get(market_code, market_code),
        "product_category": product_category,
        "product_attributes": product_attributes,
        "attribute_source": attribute_source,
        "disputed_threshold_judgments": disputed_threshold_judgments,  # ← 修复：此前遗漏
        "unmapped_user_context": unmapped_user_context,  # ← 修复：此前遗漏
    }

    checkpointer_cm, _ = _open_market_checkpointer(run_dir)
    config = {"configurable": {"thread_id": sub_run_id}}

    try:
        with checkpointer_cm as checkpointer:
            market_graph = build_graph(checkpointer=checkpointer)
            try:
                final_state = market_graph.invoke(initial_state, config=config)
            except Exception as e:
                logger.error(f"❌ [{market_code}] 市场分支执行失败：{e}")
                return {"market_code": market_code, "status": "error", "error": str(e), "stage": "graph_invoke"}

            return _finalize_market_result(final_state, run_dir, sub_run_id, market_code)
    except Exception as e:
        logger.error(f"❌ [{market_code}] checkpointer初始化或图调用外层异常：{e}")
        return {"market_code": market_code, "status": "error", "error": str(e), "stage": "checkpointer_setup"}