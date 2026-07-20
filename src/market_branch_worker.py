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
"""

import os
import sys
import json
import logging
from pathlib import Path
from typing import Any

from src.llm_client import reset_call_log
from src.utils.llm_audit import reset_audit_sample_state
from src.utils.metrics_collector import collect_run_metrics
from src.config_loader import CODE_TO_MARKET_NAME_MAP
from src.graph import graph as main_graph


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


def run_single_market(
    market_code: str,
    product_category: str,
    product_attributes: dict[str, Any],
    attribute_source: dict[str, Any],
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
    }

    try:
        final_state = main_graph.invoke(initial_state)
    except Exception as e:
        logger.error(f"❌ [{market_code}] 市场分支执行失败：{e}")
        return {"market_code": market_code, "status": "error", "error": str(e), "stage": "graph_invoke"}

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