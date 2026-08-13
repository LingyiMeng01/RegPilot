"""
scripts/eval_llm_judgment.py

读取 eval/labeled_cases.jsonl，计算准确率/一致率及分歧分布。
运行方式：python scripts/eval_llm_judgment.py
"""

import json
from pathlib import Path
from collections import Counter

LABELED_PATH = Path("eval/labeled_cases.jsonl")
MIN_CASES_FOR_STATS = 10   # 少于这个数量时只打印原始case，不给百分比结论

# ══════════════════════════════════════════════
# 分组依据：call_tag（而非 trigger_reason）
# ══════════════════════════════════════════════
# 2026-08 修复：此前只用 trigger_reason ∈ DERIVED_TRIGGER_REASONS 把
# confidence_boundary/forced_retain_fallback 从"真实LLM调用"里摘出去，
# reflect_gap_assessment/deep_dive_sufficiency 两条线的 trigger_reason
# 取值（gap_assessment_normal 等）不在这个集合内，导致这两线记录被
# 误并入 llm_judgment_accuracy_pct（relevance系"真实LLM判分准确率"），
# 污染了这个指标的含义——这两条线问的是"充分性判断/gap诊断本身合不合理"，
# 不是"relevance判分准不准"，两者是完全不同维度的问题（详见《LLM决策
# 审计技术文档v2》§六3"为什么要按call_tag而非trigger_reason分组"，
# 这里是同一条原则的第三次应用）。
#
# 改为按 call_tag 分组：call_tag 取值集合稳定，trigger_reason 未来可能
# 继续增长新枚举值（比如gap_type新增第四种），按call_tag分组不需要
# 每次新增trigger_reason枚举值时同步维护这里的集合。
RELEVANCE_LLM_CALL_TAGS = {"relevance_fast", "relevance_full"}
DERIVED_CALL_TAGS = {"confidence_boundary", "reflect_forced_retain"}
GAP_ASSESSMENT_CALL_TAG = "reflect_gap_assessment"
DEEP_DIVE_CALL_TAG = "deep_dive_sufficiency"
PARSE_INPUT_CALL_TAG = "parse_input_extraction"

# 旧常量名保留做兼容别名，语义不变（confidence边界+强制保留兜底两个
# trigger_reason 的并集），只是不再作为分组判据本身使用——分组判据已
# 改用上面的 *_CALL_TAGS/*_CALL_TAG，避免有其他调用方仍引用这个旧名字
# 时直接报 NameError。
DERIVED_TRIGGER_REASONS = {"boundary_score_normal_line", "boundary_score_attention_line", "forced_retain_fallback"}


def eval_llm_judgment(labeled_cases: list) -> dict:
    llm_cases = [c for c in labeled_cases if c.get("call_tag") in RELEVANCE_LLM_CALL_TAGS]
    derived_cases = [c for c in labeled_cases if c.get("call_tag") in DERIVED_CALL_TAGS]
    gap_cases = [c for c in labeled_cases if c.get("call_tag") == GAP_ASSESSMENT_CALL_TAG]
    deep_dive_cases = [c for c in labeled_cases if c.get("call_tag") == DEEP_DIVE_CALL_TAG]
    parse_cases = [c for c in labeled_cases if c.get("call_tag") == PARSE_INPUT_CALL_TAG]

    # 已知 call_tag 全集，供"未分类记录"兜底检测使用——避免未来新增第五条
    # 审计线时忘记在这里补一个分组，导致记录被悄悄漏统计而没有任何提示。
    _known_tags = RELEVANCE_LLM_CALL_TAGS | DERIVED_CALL_TAGS | {
        GAP_ASSESSMENT_CALL_TAG, DEEP_DIVE_CALL_TAG, PARSE_INPUT_CALL_TAG,
    }
    unclassified_cases = [c for c in labeled_cases if c.get("call_tag") not in _known_tags]

    def _accuracy(cases):
        if not cases:
            return None
        agreed = sum(1 for c in cases if c.get("human_agrees"))
        return round(agreed / len(cases) * 100, 1)

    disagreement_by_reason = Counter(
        c["trigger_reason"] for c in labeled_cases if not c.get("human_agrees")
    )

    return {
        "total_labeled": len(labeled_cases),
        "llm_call_labeled": len(llm_cases),
        "derived_labeled": len(derived_cases),
        "gap_assessment_labeled": len(gap_cases),          # ← 新增
        "deep_dive_labeled": len(deep_dive_cases),          # ← 新增
        "parse_extraction_labeled": len(parse_cases),
        "unclassified_labeled": len(unclassified_cases),    # ← 新增
        # ← 只统计真实relevance系LLM调用现场，含义回归"LLM语义判断准确率"本身
        "llm_judgment_accuracy_pct": _accuracy(llm_cases),
        # ← 非LLM调用现场的记录（confidence边界/强制保留兜底）单独统计
        "derived_trigger_agreement_pct": _accuracy(derived_cases),
        # ← 新增：gap诊断/deep_dive充分性判断各自独立统计，不与上面两者混算
        "gap_assessment_agreement_pct": _accuracy(gap_cases),
        "deep_dive_agreement_pct": _accuracy(deep_dive_cases),
        # ← parse_input 抽取准确率，独立命名，不与其余四者混算
        "parse_extraction_accuracy_pct": _accuracy(parse_cases),
        "disagreement_cases_by_reason": dict(disagreement_by_reason),
    }


def _kind_label(case: dict) -> str:
    tag = case.get("call_tag")
    if tag == PARSE_INPUT_CALL_TAG:
        return "parse抽取"
    if tag == GAP_ASSESSMENT_CALL_TAG:          # ← 新增
        return "gap诊断"                         # ← 新增
    if tag == DEEP_DIVE_CALL_TAG:                # ← 新增
        return "deep_dive充分性"                  # ← 新增
    if tag in DERIVED_CALL_TAGS:
        return "衍生记录"
    if tag in RELEVANCE_LLM_CALL_TAGS:
        return "LLM判分"
    return "未分类"                               # ← 新增：兜底，不再假设只有三种可能


def main():
    if not LABELED_PATH.exists():
        print(f"❌ 未找到 {LABELED_PATH}，请先运行 scripts/label_audit.py 标注数据")
        return

    cases = [json.loads(line) for line in open(LABELED_PATH, "r", encoding="utf-8")]
    result = eval_llm_judgment(cases)

    print(f"已标注case总数: {result['total_labeled']}"
          f"（真实LLM判分 {result['llm_call_labeled']} 条 / "
          f"非LLM衍生记录 {result['derived_labeled']} 条 / "
          f"gap诊断 {result['gap_assessment_labeled']} 条 / "
          f"deep_dive充分性 {result['deep_dive_labeled']} 条 / "
          f"parse抽取 {result['parse_extraction_labeled']} 条）")
    if result["unclassified_labeled"]:                                          # ← 新增
        print(f"⚠️ 发现 {result['unclassified_labeled']} 条记录的 call_tag "
              f"不属于任何已知分组，未计入任何准确率统计——很可能是新增了"
              f"审计线但忘记在本脚本补分组，请检查 eval/labeled_cases.jsonl")
    if result["llm_call_labeled"] < MIN_CASES_FOR_STATS:
        print(f"⚠️ 真实LLM判分标注量低于 {MIN_CASES_FOR_STATS} 条，以下数字仅供参考，不建议作为结论依据")
    print(f"LLM判分准确率（仅relevance系真实LLM调用）: {result['llm_judgment_accuracy_pct']}%")
    print(f"非LLM衍生记录一致率（confidence边界/强制保留兜底）: {result['derived_trigger_agreement_pct']}%")
    print(f"gap诊断一致率（reflect_gap_assessment）: {result['gap_assessment_agreement_pct']}%")            # ← 新增
    print(f"deep_dive充分性判断一致率（deep_dive_sufficiency）: {result['deep_dive_agreement_pct']}%")        # ← 新增
    if result["parse_extraction_labeled"] < MIN_CASES_FOR_STATS:
        print(f"⚠️ parse抽取标注量低于 {MIN_CASES_FOR_STATS} 条，以下数字仅供参考")
    print(f"parse_input抽取准确率: {result['parse_extraction_accuracy_pct']}%")
    print(f"分歧case按触发原因分布: {result['disagreement_cases_by_reason']}")

    print("\n分歧case明细（供prompt迭代参考）：")
    for c in cases:
        if not c.get("human_agrees"):
            kind = _kind_label(c)
            if c.get("call_tag") == PARSE_INPUT_CALL_TAG:
                print(f"  · [{kind}][{c['trigger_reason']}] "
                      f"用户原话={c.get('raw_user_input', '')[:60]!r} | "
                      f"人工理由={c.get('human_reason', '(未填写)')}")
            elif c.get("call_tag") == DEEP_DIVE_CALL_TAG:                       # ← 新增
                print(f"  · [{kind}][{c['trigger_reason']}] "                    # ← 新增
                      f"regulation_id={c.get('regulation_id')} "                 # ← 新增
                      f"market={c.get('market')} "                               # ← 新增
                      f"next_query={c.get('next_query')!r} | "                   # ← 新增
                      f"人工理由={c.get('human_reason', '(未填写)')}")            # ← 新增
            else:
                print(f"  · [{kind}][{c['trigger_reason']}] {c.get('regulation_id')} | "
                      f"分数={c.get('llm_parsed_score')} | 人工理由={c.get('human_reason', '(未填写)')}")


if __name__ == "__main__":
    main()