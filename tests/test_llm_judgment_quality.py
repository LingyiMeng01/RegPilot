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

# 同上（新增三线的独立基线，与relevance系不混算，见《LLM决策审计技术文档v2》§六3）
BASELINE_GAP_ASSESSMENT_ACCURACY = None
BASELINE_DEEP_DIVE_ACCURACY = None
BASELINE_PARSE_EXTRACTION_ACCURACY = None


def _load_labeled_cases() -> list:
    """模块级复用：relevance/gap/deep_dive/parse_extraction 四条独立基线
    测试共享同一份加载逻辑，避免每个测试类各自维护一份等价的
    skip-if-missing 判断。"""
    if not LABELED_PATH.exists():
        pytest.skip(f"{LABELED_PATH} 不存在，尚未开始标注")
    return [json.loads(line) for line in open(LABELED_PATH, "r", encoding="utf-8")]


class TestLLMJudgmentQuality:

    def _load_cases(self):
        return _load_labeled_cases()

    def test_judgment_accuracy_above_baseline(self):
        cases = self._load_cases()
        result = eval_llm_judgment(cases)
        if result["llm_call_labeled"] < MIN_CASES_THRESHOLD:
            pytest.skip(f"真实LLM判分标注case仅 {result['llm_call_labeled']} 条，"
                        f"低于阈值 {MIN_CASES_THRESHOLD}，跳过")
        if BASELINE_ACCURACY is None:
            pytest.skip("BASELINE_ACCURACY 尚未设定，请先跑 eval_llm_judgment.py 拿到初始值")

        assert result["llm_judgment_accuracy_pct"] >= BASELINE_ACCURACY, (
            f"LLM判分准确率跌破基线：{result['llm_judgment_accuracy_pct']}% < {BASELINE_ACCURACY}%，"
            f"分歧分布：{result['disagreement_cases_by_reason']}"
        )


class TestGapAssessmentJudgmentQuality:
    """对应 reflect_gap_assessment 线（node_reflect.py 二次搜索gap诊断）。
    与 relevance 系互不混算，见《LLM决策审计技术文档v2》§六3。"""

    def _load_cases(self):
        return _load_labeled_cases()

    def test_gap_assessment_agreement_above_baseline(self):
        cases = self._load_cases()
        result = eval_llm_judgment(cases)
        if result["gap_assessment_labeled"] < MIN_CASES_THRESHOLD:
            pytest.skip(f"gap诊断标注case仅 {result['gap_assessment_labeled']} 条，"
                        f"低于阈值 {MIN_CASES_THRESHOLD}，跳过")
        if BASELINE_GAP_ASSESSMENT_ACCURACY is None:
            pytest.skip("BASELINE_GAP_ASSESSMENT_ACCURACY 尚未设定，请先跑 eval_llm_judgment.py 拿到初始值")

        assert result["gap_assessment_agreement_pct"] >= BASELINE_GAP_ASSESSMENT_ACCURACY, (
            f"gap诊断一致率跌破基线：{result['gap_assessment_agreement_pct']}% "
            f"< {BASELINE_GAP_ASSESSMENT_ACCURACY}%，分歧分布：{result['disagreement_cases_by_reason']}"
        )


class TestDeepDiveJudgmentQuality:
    """对应 deep_dive_sufficiency 线（node_deep_dive.py 充分性判断）。"""

    def _load_cases(self):
        return _load_labeled_cases()

    def test_deep_dive_agreement_above_baseline(self):
        cases = self._load_cases()
        result = eval_llm_judgment(cases)
        if result["deep_dive_labeled"] < MIN_CASES_THRESHOLD:
            pytest.skip(f"deep_dive充分性标注case仅 {result['deep_dive_labeled']} 条，"
                        f"低于阈值 {MIN_CASES_THRESHOLD}，跳过")
        if BASELINE_DEEP_DIVE_ACCURACY is None:
            pytest.skip("BASELINE_DEEP_DIVE_ACCURACY 尚未设定，请先跑 eval_llm_judgment.py 拿到初始值")

        assert result["deep_dive_agreement_pct"] >= BASELINE_DEEP_DIVE_ACCURACY, (
            f"deep_dive充分性判断一致率跌破基线：{result['deep_dive_agreement_pct']}% "
            f"< {BASELINE_DEEP_DIVE_ACCURACY}%，分歧分布：{result['disagreement_cases_by_reason']}"
        )


class TestParseExtractionQuality:
    """对应 parse_input_extraction 线（node_parse_input.py 结构化抽取）。"""

    def _load_cases(self):
        return _load_labeled_cases()

    def test_parse_extraction_accuracy_above_baseline(self):
        cases = self._load_cases()
        result = eval_llm_judgment(cases)
        if result["parse_extraction_labeled"] < MIN_CASES_THRESHOLD:
            pytest.skip(f"parse_input抽取标注case仅 {result['parse_extraction_labeled']} 条，"
                        f"低于阈值 {MIN_CASES_THRESHOLD}，跳过")
        if BASELINE_PARSE_EXTRACTION_ACCURACY is None:
            pytest.skip("BASELINE_PARSE_EXTRACTION_ACCURACY 尚未设定，请先跑 eval_llm_judgment.py 拿到初始值")

        assert result["parse_extraction_accuracy_pct"] >= BASELINE_PARSE_EXTRACTION_ACCURACY, (
            f"parse_input抽取准确率跌破基线：{result['parse_extraction_accuracy_pct']}% "
            f"< {BASELINE_PARSE_EXTRACTION_ACCURACY}%，分歧分布：{result['disagreement_cases_by_reason']}"
        )


class TestAuditLineClassificationCoverage:
    """
    结构性回归哨兵，不是准确率门禁：锁定 eval_llm_judgment() 的 call_tag
    分组逻辑没有漏掉任何审计线。unclassified_labeled 非零意味着存在某条
    记录的 call_tag 不属于当前已知分组（relevance/衍生记录/gap/deep_dive/
    parse_extraction）——通常是新增了第五条审计线，但忘记在
    eval_llm_judgment.py 里登记。与上面几个准确率门禁不同，本测试不受
    BASELINE_*/MIN_CASES_THRESHOLD 约束：哪怕只有1条标注数据，只要它落进
    "未分类"，就值得立刻暴露，不需要等样本量达标或基线设定。
    """

    def test_no_unclassified_records(self):
        cases = _load_labeled_cases()
        result = eval_llm_judgment(cases)
        assert result["unclassified_labeled"] == 0, (
            f"发现 {result['unclassified_labeled']} 条记录的 call_tag 不属于任何已知分组，"
            f"很可能是新增了审计线但忘记在 eval_llm_judgment.py 补分组"
        )