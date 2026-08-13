"""
src/utils/metrics_collector.py

职责：从跑完一次完整工作流后的最终 RegPilotState 中提取结构化指标，写入
metrics/<run_id>.json。只读 State，不修改 State，零侵入现有节点逻辑——
node_report 跑完之后调用一次即可，不需要改动 node_input/plan/retrieve/
identify/validate/reflect 任何一行。

设计原则：
    这个文件只做"从State提取数字"，不做统计口径的最终解释权威——
    比如"核心法规覆盖率"具体怎么算，是本文件的实现细节，如果口径需要
    调整（比如未来要把 attention 也算进"覆盖"），只改这一个文件，
    不用碰任何节点代码。这是"YAML唯一数据源"同一条架构原则在
    指标层的延伸：指标定义唯一来源 = 本文件，其余脚本（aggregate_metrics.py）
    只读不重算。

使用方式（在 main.py 或 graph.py 跑完 node_report 之后）：
    from src.utils.metrics_collector import collect_run_metrics
    final_state = graph.invoke(initial_state)
    collect_run_metrics(final_state)
"""

import json
from datetime import datetime
from pathlib import Path
from collections import Counter


METRICS_DIR = Path("metrics")

# parse阶段（用户输入解析）质量记录目录——与 METRICS_DIR 下的常规
# <run_id>.json（法规管线指标）物理隔离，理由见 record_parse_outcome()
# docstring。命名刻意用 parse_input_* 前缀，避免与本文件下方已有的
# parse_failure_count 字段（relevance打分阶段LLM输出解析失败计数，
# 语义完全不同）撞名造成阅读混淆。
PARSE_SUCCESS_DIR = METRICS_DIR / "parse_input_success"
PARSE_FAILURE_DIR = METRICS_DIR / "parse_input_failures"



def collect_run_metrics(state: dict, run_id: str = None, run_dir: Path = None) -> dict:
    """
    提取本次运行的量化指标，写入两个位置：

    1. metrics/<run_id>.json（固定位置，唯一来源）——
       aggregate_metrics.py 只扫描这个目录，是跨run做统计分析的
       权威数据源，不受 main.py 的目录结构变化影响。

    2. <run_dir>/metrics.json（可选，若传入 run_dir）——
       与同一次运行的 report.md / run.log / state_snapshot.json
       放在一起，方便排查具体某一次运行问题时按 run_id 一次性
       找齐四个文件，不需要再去项目根目录的 metrics/ 里翻。

       这是同一份数据的两个视图，不是两份独立统计口径——本函数
       只计算一次，写两个文件，不会出现两处数字对不上的情况。

    run_id 默认按时间戳生成；如果你要跑同一个市场+品类的多次重复实验
    做统计分析，建议显式传 run_id（如 f"eu_powerbank_{i:03d}"），
    方便后续按前缀过滤分组。
    """
    run_id = run_id or datetime.now().strftime("%Y%m%d_%H%M%S")

    validated    = state.get("validated_regulations", [])
    supplemented = state.get("supplemented_regulations", []) or validated
    regulation_list = state.get("regulation_list", []) or []
    reflect_funnel  = state.get("reflect_funnel", []) or []
    identify_log    = state.get("identify_log", []) or []

    metrics = {
        "run_id":    run_id,
        "market":    state.get("target_market"),
        "category":  state.get("product_category"),
        "timestamp": datetime.now().isoformat(),

        # ── headline指标（对外可讲的三个数字）──
        "core_regulation_coverage_pct": _core_coverage(supplemented, regulation_list),
        "noise_filter_breakdown":       _expired_reason_distribution(validated),
        "identity_match_rate_pct":      _identity_match_rate(validated),

        # ── 成本/效率指标 ──
        "total_items_processed": len(validated),
        "status_distribution":   _status_distribution(supplemented),
        "reflect_funnel":        reflect_funnel,   # 已是结构化漏斗，直接透传

        # ── 健康度指标 ──
        # 强制保留次数越高，说明"规划节点认定的核心法规"检索质量越差，
        # 是比identity_match_rate更能反映"系统是否真的找到了该找的法规"的信号。
        "forced_retain_count": sum(
            1 for r in supplemented if r.get("is_forced_retain")
        ),
        "parse_failure_count": sum(
            1 for r in validated
            if r.get("score_detail", {}).get("parse_failed")
        ),

        # ── 产品级bug回归哨兵 ──
        # 对应此前修复过的报告截断问题，写回state后可直接读取，
        # 不再需要肉眼扫report.md找未闭合的markdown。
        "report_truncated": state.get("report_truncated", None),  # None=未接入该字段的旧state
    }

    METRICS_DIR.mkdir(exist_ok=True)
    out_path = METRICS_DIR / f"{run_id}.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(metrics, f, ensure_ascii=False, indent=2)

    print(f"📊 指标已写入 {out_path}")

    if run_dir is not None:
        run_dir = Path(run_dir)
        run_dir.mkdir(parents=True, exist_ok=True)
        copy_path = run_dir / "metrics.json"
        with open(copy_path, "w", encoding="utf-8") as f:
            json.dump(metrics, f, ensure_ascii=False, indent=2)
        print(f"📊 指标副本已写入 {copy_path}")

    return metrics


def _core_coverage(supplemented: list, regulation_list: list) -> float | None:
    """
    核心法规覆盖率 = 规划清单里的法规ID，最终有多少条在报告里拿到了
    normal 或 attention（即"进了报告，无论是否需要人工核实"）。

    刻意不要求必须是 normal——is_forced_retain=True 的条目状态可能是
    attention 甚至更低，但它代表"系统诚实地把找不到更优来源这件事
    摆在了报告里"，这也是覆盖，不是失败。真正的失败是"规划清单里的
    法规，报告里完全找不到对应条目"。
    """
    planned_ids = {r["id"] for r in regulation_list if r.get("id")}
    if not planned_ids:
        return None
    covered_ids = {
        r.get("regulation_id") for r in supplemented
        if r.get("regulation_id") in planned_ids
        and r.get("status") in ("normal", "attention")
    }
    return round(len(covered_ids) / len(planned_ids) * 100, 1)


def _expired_reason_distribution(validated: list) -> dict:
    """
    噪音拦截分布：按 node_validate.infer_expired_reason() 打的标签统计。
    需要 node_validate.py 已经应用了 expired_reason 补丁，否则这里
    全部落在 "untagged"（旧数据兼容，不报错）。
    """
    reasons = Counter()
    for r in validated:
        if r.get("status") == "expired":
            reason = r.get("score_detail", {}).get("expired_reason") or "untagged"
            reasons[reason] += 1
    return dict(reasons)


def _identity_match_rate(validated: list) -> float | None:
    if not validated:
        return None
    matched = sum(1 for r in validated if r.get("regulation_id"))
    return round(matched / len(validated) * 100, 1)


def _status_distribution(supplemented: list) -> dict:
    dist = Counter(r.get("status", "unknown") for r in supplemented)
    return dict(dist)


def record_parse_outcome(run_id_hint: str, parse_state: dict) -> dict:
    """
    记录一次 resolve_user_input() 会话的输入解析质量指标——与
    collect_run_metrics() 完全独立的姊妹函数（字段结构本质不同就不
    共用同一个函数/文件，这条原则本项目已经用过多次：
    record_deep_dive_audit() 不复用 record_relevance_audit()、
    record_parse_input_audit() 不复用 record_relevance_audit() 都是
    同一条原则的落地）。

    单一调用点：只在 main.py::resolve_user_input() 内部、无论最终解析
    成功还是追问轮数耗尽都调用一次。这保证"总尝试会话数"这个分母永远
    完整——彻底失败的会话根本不会跑到 main_graph/orchestrator_graph，
    collect_run_metrics() 永远不会被调用，metrics/<run_id>.json 也永远
    不会产生，如果不在这里单独兜底记录，"parse彻底失败"这件事会在整套
    指标体系里完全"隐身"，aggregate_metrics.py 算出来的任何比率都会
    默默地漏掉分母里最重要的一部分。

    main() 和 main_orchestrator() 两条入口共享同一个
    resolve_user_input() 实现，因此天然共享这一份记录，不需要在两个
    入口分别改造 initial_state 去携带 clarification_round/
    parse_llm_exception_count 这两个仅服务于parse阶段自身的计数器。

    命名说明：目录名与函数名统一用 parse_input_* 前缀，与
    collect_run_metrics() 里已有的 parse_failure_count 字段（relevance
    打分阶段LLM输出解析失败计数，与"用户输入解析"完全是两个问题）
    刻意区分，避免中文名字碰巧相似导致未来在 aggregate_metrics.py 里
    被误认成同一个指标。

    写入位置（按结果二选一，不会同时写两处）：
        metrics/parse_input_success/<run_id_hint>.json  —— 解析最终成功
        metrics/parse_input_failures/<run_id_hint>.json —— 追问轮数耗尽，
            main.py 即将抛出 RuntimeError 终止流程前的最后状态快照
    """
    outcome = "needs_clarification_exhausted" if parse_state.get("needs_clarification") else "resolved"

    record = {
        "run_id_hint":  run_id_hint,
        "timestamp":    datetime.now().isoformat(),
        "outcome":      outcome,
        "clarification_rounds_used":  parse_state.get("clarification_round", 0),
        "parse_llm_exception_count":  parse_state.get("parse_llm_exception_count", 0),
    }

    if outcome == "resolved":
        record["target_markets"]   = parse_state.get("target_markets")
        record["product_category"] = parse_state.get("product_category")
        target_dir = PARSE_SUCCESS_DIR
    else:
        record["last_raw_user_input"]   = parse_state.get("raw_user_input")
        record["clarification_reasons"] = parse_state.get("clarification_reasons")
        record["parse_missing_fields"]  = parse_state.get("parse_missing_fields")
        target_dir = PARSE_FAILURE_DIR

    target_dir.mkdir(parents=True, exist_ok=True)
    out_path = target_dir / f"{run_id_hint}.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(record, f, ensure_ascii=False, indent=2)

    print(f"📊 parse阶段指标已写入 {out_path}")
    return record