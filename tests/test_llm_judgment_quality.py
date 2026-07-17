"""
tests/test_llm_judgment_quality.py

与 test_regression.py 的关键区别：这里验证的是 LLM 判分本身的准确率，
不是业务规则处理是否正确。数据来源于人工标注的 eval/labeled_cases.jsonl，
不是 tests/fixtures/*.json，且允许小幅波动，不要求确定性结果——因此
物理上独立于 test_regression.py，不共享测试基础设施。

BASELINE_ACCURACY 首次设定方式：先跑 scripts/eval_llm_judgment.py 拿到
真实准确率，人工过一遍分歧case确认数字合理（不是标注错误导致的假低），
再把这个数字填进下面的常量，不要凭空设一个理想值。
"""

import json
import pytest
from pathlib import Path
from scripts.eval_llm_judgment import eval_llm_judgment

LABELED_PATH = Path("eval/labeled_cases.jsonl")
MIN_CASES_THRESHOLD = 10

# TODO: 首次跑通 eval_llm_judgment.py 后，用实际数字替换此处（当前是占位值）
BASELINE_ACCURACY = None


class TestLLMJudgmentQuality:

    def _load_cases(self):
        if not LABELED_PATH.exists():
            pytest.skip(f"{LABELED_PATH} 不存在，尚未开始标注")
        return [json.loads(line) for line in open(LABELED_PATH, "r", encoding="utf-8")]

    def test_judgment_accuracy_above_baseline(self):
        cases = self._load_cases()
        result = eval_llm_judgment(cases)
        # ← 改动：判断样本量是否达标，用 llm_call_labeled（真实LLM调用现场的
        # 标注数），而不是 len(cases)（总数含confidence_boundary/forced_retain
        # 这类非LLM调用的衍生记录）。否则一次运行触发了大量confidence边界记录，
        # 会让"真实LLM判分才标了3条"这种样本不足的情况被误判为"已达标"。
        if result["llm_call_labeled"] < MIN_CASES_THRESHOLD:
            pytest.skip(f"真实LLM判分标注case仅 {result['llm_call_labeled']} 条，"
                        f"低于阈值 {MIN_CASES_THRESHOLD}，跳过")
        if BASELINE_ACCURACY is None:
            pytest.skip("BASELINE_ACCURACY 尚未设定，请先跑 eval_llm_judgment.py 拿到初始值")

        assert result["llm_judgment_accuracy_pct"] >= BASELINE_ACCURACY, (
            f"LLM判分准确率跌破基线：{result['llm_judgment_accuracy_pct']}% < {BASELINE_ACCURACY}%，"
            f"分歧分布：{result['disagreement_cases_by_reason']}"
        )