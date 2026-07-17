"""
scripts/eval_llm_judgment.py

读取 eval/labeled_cases.jsonl，计算 llm_judgment_accuracy_pct 及分歧分布。
运行方式：python scripts/eval_llm_judgment.py
"""

import json
from pathlib import Path
from collections import Counter

LABELED_PATH = Path("eval/labeled_cases.jsonl")
MIN_CASES_FOR_STATS = 10   # 少于这个数量时只打印原始case，不给百分比结论

# 非真实LLM调用现场的trigger_reason——这些记录的llm_raw_output是占位文本，
# 标注者回答的其实是"综合分数/兜底策略是否合理"，不是"LLM语义判断准不准"，
# 混进 llm_judgment_accuracy_pct 会污染这个指标的含义（详见改动说明）。
DERIVED_TRIGGER_REASONS = {"boundary_score_normal_line", "boundary_score_attention_line",
                            "forced_retain_fallback"}


def eval_llm_judgment(labeled_cases: list) -> dict:
    # ← 改动：按是否来自真实LLM调用现场分成两组，分别统计
    llm_cases = [c for c in labeled_cases if c.get("trigger_reason") not in DERIVED_TRIGGER_REASONS]
    derived_cases = [c for c in labeled_cases if c.get("trigger_reason") in DERIVED_TRIGGER_REASONS]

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
        # ← 只统计真实LLM调用现场，含义回归"LLM语义判断准确率"本身
        "llm_judgment_accuracy_pct": _accuracy(llm_cases),
        # ← 新增：非LLM调用现场的记录（confidence边界/强制保留兜底）单独统计，
        # 名字刻意不叫"accuracy"，避免和上面那个指标混淆
        "derived_trigger_agreement_pct": _accuracy(derived_cases),
        "disagreement_cases_by_reason": dict(disagreement_by_reason),
    }


def main():
    if not LABELED_PATH.exists():
        print(f"❌ 未找到 {LABELED_PATH}，请先运行 scripts/label_audit.py 标注数据")
        return

    cases = [json.loads(line) for line in open(LABELED_PATH, "r", encoding="utf-8")]
    result = eval_llm_judgment(cases)

    print(f"已标注case总数: {result['total_labeled']}"
          f"（真实LLM判分 {result['llm_call_labeled']} 条 / "
          f"非LLM衍生记录 {result['derived_labeled']} 条）")
    if result["llm_call_labeled"] < MIN_CASES_FOR_STATS:
        print(f"⚠️ 真实LLM判分标注量低于 {MIN_CASES_FOR_STATS} 条，以下数字仅供参考，不建议作为结论依据")
    print(f"LLM判分准确率（仅真实LLM调用）: {result['llm_judgment_accuracy_pct']}%")
    print(f"非LLM衍生记录一致率（confidence边界/强制保留兜底）: {result['derived_trigger_agreement_pct']}%")
    print(f"分歧case按触发原因分布: {result['disagreement_cases_by_reason']}")

    print("\n分歧case明细（供prompt迭代参考）：")
    for c in cases:
        if not c.get("human_agrees"):
            kind = "衍生记录" if c.get("trigger_reason") in DERIVED_TRIGGER_REASONS else "LLM判分"
            print(f"  · [{kind}][{c['trigger_reason']}] {c.get('regulation_id')} | "
                  f"分数={c['llm_parsed_score']} | 人工理由={c.get('human_reason', '(未填写)')}")


if __name__ == "__main__":
    main()