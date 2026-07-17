"""
reflect_log 统一分类模块
职责：把 node_reflect.py 产出的原始 reflect_log 列表，
      按 action + survived_final_dedup 分类成语义明确的分组，
      作为 node_reflect.py（终端打印）和 node_report.py（正文渲染+概览统计）
      的唯一数据源，避免同一套分类逻辑在多处重复实现、各自漂移。

设计原则：
  - 这个函数是纯函数，不做任何 print/渲染，只返回结构化分类结果
  - 每个分类既提供"原始列表"（去重前，反映搜索/补全本身的效果），
    也提供"存活列表"（去重后仍出现在最终报告里的子集）
  - 调用方（node_reflect 终端打印 / node_report 正文渲染）按各自需要
    取 raw 或 survived，不重新实现 filter 条件

字段口径说明：
  - survived_final_dedup 字段由 node_reflect.py 在法规号去重之后回填，
    只覆盖带 source_url 且被追加进 final_list 的记录
    （replaced / replaced_no_upgrade / 强制保留 / 普通attention保留）
  - 不带 source_url 的记录（skipped / not_found_removed / missing_placeholder）
    本身就不受法规号去重影响，raw == survived，无需区分
"""

from typing import TypedDict


class ReflectLogCategories(TypedDict):
    replaced_raw:              list        # 二次搜索后真正升级为normal（去重前）
    replaced_survived:         list        # 同上，且活过了法规号去重
    replaced_no_upgrade_raw:   list        # 找到候选但仍attention（去重前）
    replaced_no_upgrade_survived: list     # 同上，且活过了法规号去重
    merged_away:               list        # replaced/replaced_no_upgrade 里被去重合并掉的部分
    not_found_removed:         list        # 未找到替代且被丢弃
    not_found_kept:            list        # 未找到替代但保留（普通attention，非强制保留）
    forced_retain_kept:        list        # 未找到替代但保留（核心法规强制保留）
    skipped:                   list        # C级前置过滤跳过
    # "missing_source" 已删除，并入 forced_retain_kept
    anchor_fallback:           list        # 命中人工核实锚点表兜底的条目
    title_dedup_merged:        list        # P1-2新增：近似标题聚类合并（regulation_id缺失+
                                            # 正则法规号提取失败时，同域名内标题相似度/结构性
                                            # 信号判定为同一页面变体，归并入同一候选簇）


def categorize_reflect_log(reflect_log: list | None) -> ReflectLogCategories:
    log = reflect_log or []

    replaced_raw = [r for r in log if r["action"] == "replaced"]
    replaced_no_upgrade_raw = [r for r in log if r["action"] == "replaced_no_upgrade"]

    replaced_survived = [r for r in replaced_raw if r.get("survived_final_dedup", True)]
    replaced_no_upgrade_survived = [
        r for r in replaced_no_upgrade_raw if r.get("survived_final_dedup", True)
    ]

    merged_away = [
        r for r in (replaced_raw + replaced_no_upgrade_raw)
        if r.get("survived_final_dedup") is False
    ]

    not_found = [r for r in log if r["action"] == "not_found"]
    not_found_removed = [r for r in not_found if not r.get("kept", False)]
    not_found_kept_all = [r for r in not_found if r.get("kept", False)]

    # forced_retain_kept 合并两个来源：
    #   ① 主循环 not_found 分支里 is_forced_retain=True 的记录
    #   ② fill_missing_planned_regulations 的 missing_placeholder 记录（检索全程0结果）
    # 语义相同："核心法规最终没有可靠来源，强制保留占位提醒用户"，只是触发路径不同。
    forced_retain_from_not_found = [
        r for r in not_found_kept_all
        if r.get("is_forced_retain", False) and r.get("survived_final_dedup", True)
    ]
    missing_placeholder_records = [r for r in log if r["action"] == "missing_placeholder"]
    forced_retain_kept = forced_retain_from_not_found + missing_placeholder_records

    not_found_kept = [
        r for r in not_found_kept_all
        if not r.get("is_forced_retain", False) and r.get("survived_final_dedup", True)
    ]
    merged_away += [
        r for r in not_found_kept_all
        if r.get("survived_final_dedup") is False
    ]

    return {
        "replaced_raw":                 replaced_raw,
        "replaced_survived":            replaced_survived,
        "replaced_no_upgrade_raw":      replaced_no_upgrade_raw,
        "replaced_no_upgrade_survived": replaced_no_upgrade_survived,
        "merged_away":                  merged_away,
        "not_found_removed":            not_found_removed,
        "not_found_kept":               not_found_kept,
        "forced_retain_kept":           forced_retain_kept,
        "skipped":                      [r for r in log if r["action"] == "skipped"],
        "anchor_fallback":              [r for r in log if r["action"] == "anchor_fallback"],
        "title_dedup_merged":           [r for r in log if r["action"] == "title_dedup_merged"],
    }