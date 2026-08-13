"""
report_summary_utils.py
职责：把 supplemented_regulations + reflect_log 汇总成报告「第一部分：概览」
      所需的全部统计数字，作为 node_report.py 概览表渲染的唯一数据源。

设计原则（与 reflect_log_utils.py 一致）：
    - 纯函数，不做任何字符串拼接/渲染，只返回结构化数据
    - 概览表用到的每一个数字都必须来自这里，node_report.py 里不允许
      再对 regulations / reflect_log 做任何独立的 count/filter 来产出
      概览数字，否则概览表和正文分组（📘/⚠️/🔴）迟早会对不上
    - 统计口径分两类数据源，本函数内部统一屏蔽给调用方：
        条目维度（读 RegulationItem 字段，如 is_forced_retain）
        日志维度（读 reflect_log，经 categorize_reflect_log 分类）
"""

from typing import TypedDict
from src.state import RegulationItem
from src.utils.reflect_log_utils import categorize_reflect_log


def categorize_active_regulations(
    active_regs: list[RegulationItem],
) -> dict[str, list[RegulationItem]]:
    """
    active_regs（status in normal/attention）按四个互斥/半互斥分组切分，
    是 node_report.py 正文渲染分组（📘/⚠️/🔴）与本文件统计计数唯一共享的
    判定逻辑来源 —— 问题5/6/7 的教训是"同一条件在两个文件各写一遍，
    早晚随需求变化各自漂移"，这个函数就是根治方案：谁都不许再手写
    is_forced_retain / source_category 的组合判断，只准调用这里。

    分组优先级（互斥，一个条目只落进一组）：
        forced_retain > standard_interpretation > normal_attention
    normal 单独一组，与上述三组不重叠（normal 条目不可能是 forced_retain
    或 standard_interpretation，由 node_reflect/node_validate 的写入逻辑保证）。
    """
    normal_regs = [r for r in active_regs if r["status"] == "normal"]
    attention_regs = [r for r in active_regs if r["status"] == "attention"]

    forced_retain_regs = [r for r in active_regs if r.get("is_forced_retain", False)]
    standard_interpretation_regs = [
        r for r in attention_regs
        if not r.get("is_forced_retain", False)
        and r.get("source_category") == "standard_interpretation"
    ]
    normal_attention_regs = [
        r for r in attention_regs
        if not r.get("is_forced_retain", False)
        and r.get("source_category") != "standard_interpretation"
    ]

    return {
        "normal": normal_regs,
        "attention": attention_regs,
        "forced_retain": forced_retain_regs,
        "standard_interpretation": standard_interpretation_regs,
        "normal_attention": normal_attention_regs,
    }


class ReportSummaryStats(TypedDict):
    normal_count:                 int
    attention_count:              int
    active_total:                 int
    expired_count:                int
    review_count:                 int
    language_review_count:        int
    source_reliability_review_count: int
    parse_failed_count:           int
    missing_source_count:         int
    forced_retain_count:          int
    standard_interpretation_count: int
    anchor_source_count:          int
    identity_protected_count:     int
    dynamic_list_reference_count: int
    replaced_count:               int
    removed_no_replacement:       int
    confidence_capped_count:      int  # P1-1新增：非identity_protected类的封顶（语言壁垒/解析失败）
    title_dedup_merged_count:     int  # P1-2新增：近似标题聚类合并次数
    deep_dive_completed_count:              int   # ← 新增
    # 2026-08 起：deep_dive_pending_clarification_count / hitl_confirmed_count /
    # hitl_batch_capped_count 三个字段已删除——法规适用性澄清（原HITL机制）
    # 已整体前移到 parse_graph 内部的 node_attribute_gateway，node_deep_dive.py
    # 不再产出 hitl_* 字段，继续保留这三个只读得到 None/恒为0 的统计字段属于
    # 症状性残留，一并清理（详见 node_deep_dive.py 文件头"2026-08起"说明）。


def build_report_summary_stats(
    regulations: list[RegulationItem],
    reflect_log: list | None,
    deep_dive_results: dict | None = None,   # ← 新增，默认None保持向后兼容
) -> ReportSummaryStats:
    """（原文档字符串不变，此处追加一句）
    deep_dive_results 为可选的第三个数据源维度（来自 node_deep_dive.py），
    默认 None——不传时对应两个新计数字段恒为0，不影响任何既有调用方
    （node_compare.py._stats_row() 目前就是这种未传状态，见下方说明）。
    """
    active_regs = [r for r in regulations if r.get("status") in ("normal", "attention")]
    expired_regs = [r for r in regulations if r.get("status") == "expired"]
    groups = categorize_active_regulations(active_regs)
    normal_regs = groups["normal"]
    attention_regs = groups["attention"]

    # ── review_count 拆分（问题8连锁修复，2026-07-05）──
    # needs_human_review 现在有两条互斥触发路径（见 node_retrieve.py /
    # node_reflect.py 同名注释）：
    #   路径①：官方来源但页面语言非英文 → 语言问题
    #   路径②：非官方+B/U级权威但被采信 → 来源可靠性问题
    # 加上本来就独立的 parse_failed（LLM解析失败），三者性质完全不同，
    # 混在一个 review_count 里会让 node_report.py 概览表的文案描述失真
    # （旧版把 review_count 统一展示成"本地语言来源"，路径②/parse_failed
    # 混入后这个标签就是错的）。三个子计数分别统计，review_count 保留作为
    # 三者的并集总数（有重叠只算一次），供不需要拆分展示的调用方使用。
    language_review_count = sum(
        1 for r in active_regs
        if r.get("needs_human_review")
        and r.get("content_language", "en") != "en"
        and r.get("is_official", False)
    )
    source_reliability_review_count = sum(
        1 for r in active_regs
        if r.get("needs_human_review")
        and not (r.get("content_language", "en") != "en" and r.get("is_official", False))
    )
    parse_failed_count = sum(
        1 for r in active_regs
        if r.get("score_detail", {}).get("parse_failed", False)
    )
    review_count = sum(
        1 for r in active_regs
        if r.get("needs_human_review") or r.get("score_detail", {}).get("parse_failed", False)
    )
    missing_source_count = sum(
        1 for r in active_regs
        if r.get("score_detail", {}).get("source_missing", False)
    )

    forced_retain_count = len(groups["forced_retain"])
    standard_interpretation_count = len(groups["standard_interpretation"])
    anchor_source_count = sum(1 for r in active_regs if r.get("is_anchor_source", False))

    # ── dynamic_list_reference_count（2026-07新增，REACH SVHC场景）──
    # 与 anchor_source_count 同一模式：非互斥附加标记，不参与 forced_retain/
    # standard_interpretation/normal_attention 的分组优先级链，因为该来源
    # 通常本身就是官方S级（如 echa.europa.eu），大概率落在 normal 或
    # normal_attention 组内，只是需要在概览表额外提示"这条是动态清单，
    # 不适用时效判断"，不需要单独开一个正文分组（不像 standard_interpretation
    # 那样需要独立小节承接一整批第三方解读来源）。
    dynamic_list_reference_count = sum(
        1 for r in active_regs if r.get("source_category") == "dynamic_list_reference"
    )

    # ── identity_protected_count（v4.1新增）──
    # 字段来源：node_validate.py / node_reflect.py 的 determine_status() 调用
    # 传入 has_regulation_id 后，relevance<=0 但身份已确认的条目被降级为
    # attention（而非expired），并在 score_detail 里显式打标
    # identity_protected=True。此前这个字段只存在于数据层，没有任何展示层
    # 消费方读取它——本次是v4.0设计文档第7节待办6在概览表侧的落地。
    # 注意：identity_protected 条目 status 必为 attention，因此天然是
    # active_regs 的子集，不需要额外过滤 status。
    identity_protected_count = sum(
        1 for r in active_regs
        if r.get("score_detail", {}).get("identity_protected", False)
    )

    # ── confidence_capped_count（P1-1新增）──
    # 只统计"非 identity_protected"的封顶，避免与上面那一行重复计数——
    # identity_protected 已经单独有一行概览展示（🛡️），这里只补上另外两种
    # 封顶原因（语言壁垒 needs_human_review / LLM解析失败 parse_failed）
    # 此前完全没有出现在概览表里的问题（用户复盘时被绕进去的那次，
    # 根源就是这两种封顶在报告层完全不可见）。
    confidence_capped_count = sum(
        1 for r in active_regs
        if r.get("score_detail", {}).get("confidence_capped", False)
        and not r.get("score_detail", {}).get("identity_protected", False)
    )

    cats = categorize_reflect_log(reflect_log)
    replaced_count = len(cats["replaced_survived"])
    removed_no_replacement = len(cats["not_found_removed"])
    # ── title_dedup_merged_count（P1-2新增）──
    # 来自 reflect_log 维度（node_reflect._log_title_dedup_merges 写入），
    # 不是条目维度统计——这类记录本身就不对应正文里的独立条目（已被聚类
    # 合并进代表候选），只能从 reflect_log 里数，与 replaced_count /
    # removed_no_replacement 的口径来源一致（同样读 cats）。
    title_dedup_merged_count = len(cats["title_dedup_merged"])

    dd_results = deep_dive_results or {}
    # ── deep_dive_completed_count（新增）──
    # 统计 sufficiency_status == "sufficient" 的条目数，即真正拿到完整
    # 测试项/流程/费用估算结构化结果的法规数量，不含 skipped_low_priority/
    # insufficient_capped 两种未完成状态。
    deep_dive_completed_count = sum(
        1 for dd in dd_results.values() if dd.get("sufficiency_status") == "sufficient"
    )
    # 2026-08 起：hitl_confirmed_count / hitl_batch_capped_count /
    # deep_dive_pending_clarification_count 三项统计已删除——
    # node_deep_dive.py 不再产出 hitl_triggered/hitl_batch_capped/
    # hitl_would_trigger 字段，法规适用性澄清改由 disputed_threshold
    # 机制在更早的 parse_graph 阶段完成，其统计口径见
    # plan_metadata.disputed_threshold_excluded_regulations /
    # disputed_threshold_confirmed_regulations（node_report.py 直接读取
    # plan_metadata，不经过本函数）。

    return {
        "normal_count":                  len(normal_regs),
        "attention_count":               len(attention_regs),
        "active_total":                  len(active_regs),
        "expired_count":                 len(expired_regs),
        "review_count":                  review_count,
        "language_review_count":         language_review_count,
        "source_reliability_review_count": source_reliability_review_count,
        "parse_failed_count":            parse_failed_count,
        "missing_source_count":          missing_source_count,
        "forced_retain_count":           forced_retain_count,
        "standard_interpretation_count": standard_interpretation_count,
        "anchor_source_count":           anchor_source_count,
        "identity_protected_count":      identity_protected_count,
        "dynamic_list_reference_count":  dynamic_list_reference_count,
        "replaced_count":                replaced_count,
        "removed_no_replacement":        removed_no_replacement,
        "confidence_capped_count":       confidence_capped_count,
        "title_dedup_merged_count":      title_dedup_merged_count,
        "deep_dive_completed_count":     deep_dive_completed_count,
    }