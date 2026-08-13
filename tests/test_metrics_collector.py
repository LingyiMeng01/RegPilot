"""
tests/test_metrics_collector.py

运行：pytest tests/test_metrics_collector.py -v

职责边界：只测 src/utils/metrics_collector.py 这一个文件——纯函数式的
"从 state 提取数字、写文件"，不依赖 Tavily/LLM，不需要三层隔离框架里的
fixture/mock LLM 那两层，唯一的不确定性来源是"往磁盘写文件"这件事本身，
用 monkeypatch + tmp_path 隔离即可（与 test_regression.py 里
TestRecordDeepDiveAudit 一组针对 llm_audit.AUDIT_DIR 的隔离方式同构——
本文件的 METRICS_DIR/PARSE_SUCCESS_DIR/PARSE_FAILURE_DIR 是完全同类的
"模块级相对路径 Path 常量"问题，沿用同一种解法，不发明新方案）。

Mock 目标说明：src/utils/metrics_collector.py 未出现在 src/nodes/__init__.py
的重绑定链上，理论上直接 `import src.utils.metrics_collector` 就不会踩
"函数引用 vs 模块引用"的坑；这里仍然用 importlib.import_module 保持与项目
其余测试文件一致的写法，避免以后 src/utils/__init__.py 一旦新增类似的
函数级重导出就静默踩坑。
"""

import json
import importlib
import pytest

metrics_collector_mod = importlib.import_module("src.utils.metrics_collector")


@pytest.fixture(autouse=True)
def _isolate_metrics_dirs(monkeypatch, tmp_path):
    """
    METRICS_DIR/PARSE_SUCCESS_DIR/PARSE_FAILURE_DIR 三个都要单独替换，
    不能只替换 METRICS_DIR——PARSE_SUCCESS_DIR/PARSE_FAILURE_DIR 是模块
    加载时就已经算好的独立 Path 对象（METRICS_DIR / "parse_input_success"
    这种写法在 import 时求值一次，不是运行时动态拼接），只改 METRICS_DIR
    不会级联影响这两个派生常量。
    """
    metrics_dir = tmp_path / "metrics"
    monkeypatch.setattr(metrics_collector_mod, "METRICS_DIR", metrics_dir)
    monkeypatch.setattr(metrics_collector_mod, "PARSE_SUCCESS_DIR", metrics_dir / "parse_input_success")
    monkeypatch.setattr(metrics_collector_mod, "PARSE_FAILURE_DIR", metrics_dir / "parse_input_failures")


def _make_regulation(regulation_id=None, status="normal", is_forced_retain=False, score_detail=None):
    return {
        "regulation_id": regulation_id,
        "status": status,
        "is_forced_retain": is_forced_retain,
        "score_detail": score_detail or {},
    }


class TestCollectRunMetricsCoreCoverage:
    """_core_coverage()：规划清单里的法规ID，最终有多少条在报告里拿到了
    normal 或 attention（含 is_forced_retain 但仍是 attention 的条目，
    这也算"覆盖"，不是失败——真正的失败是规划清单里的法规在报告里
    完全找不到对应条目）。"""

    def test_full_coverage_when_all_planned_ids_present_as_normal_or_attention(self):
        state = {
            "regulation_list": [{"id": "EMC_2014_30"}, {"id": "ROHS_2011_65"}],
            "supplemented_regulations": [
                _make_regulation(regulation_id="EMC_2014_30", status="normal"),
                _make_regulation(regulation_id="ROHS_2011_65", status="attention", is_forced_retain=True),
            ],
        }

        metrics = metrics_collector_mod.collect_run_metrics(state, run_id="test_run")

        assert metrics["core_regulation_coverage_pct"] == 100.0

    def test_missing_planned_id_lowers_coverage(self):
        state = {
            "regulation_list": [{"id": "EMC_2014_30"}, {"id": "ROHS_2011_65"}],
            "supplemented_regulations": [
                _make_regulation(regulation_id="EMC_2014_30", status="normal"),
                # ROHS_2011_65 完全没有对应条目（既不是normal也不是attention占位）
            ],
        }

        metrics = metrics_collector_mod.collect_run_metrics(state, run_id="test_run")

        assert metrics["core_regulation_coverage_pct"] == 50.0

    def test_expired_status_does_not_count_as_covered(self):
        state = {
            "regulation_list": [{"id": "EMC_2014_30"}],
            "supplemented_regulations": [
                _make_regulation(regulation_id="EMC_2014_30", status="expired"),
            ],
        }

        metrics = metrics_collector_mod.collect_run_metrics(state, run_id="test_run")

        assert metrics["core_regulation_coverage_pct"] == 0.0

    def test_empty_regulation_list_returns_none_not_zero(self):
        """规划清单本身为空（比如上游节点异常提前退出）应该诚实返回 None，
        不能算出一个看似正常的 0% 或 100%——分母为0时百分比本身没有意义。"""
        state = {"regulation_list": [], "supplemented_regulations": []}

        metrics = metrics_collector_mod.collect_run_metrics(state, run_id="test_run")

        assert metrics["core_regulation_coverage_pct"] is None


class TestCollectRunMetricsOtherHeadlineFields:

    def test_noise_filter_breakdown_groups_by_expired_reason(self):
        state = {
            "validated_regulations": [
                {"status": "expired", "score_detail": {"expired_reason": "c_level_source"}},
                {"status": "expired", "score_detail": {"expired_reason": "c_level_source"}},
                {"status": "expired", "score_detail": {}},  # 未打标签，兜底untagged
                {"status": "normal", "score_detail": {}},   # 非expired，不计入
            ],
        }

        metrics = metrics_collector_mod.collect_run_metrics(state, run_id="test_run")

        assert metrics["noise_filter_breakdown"] == {"c_level_source": 2, "untagged": 1}

    def test_identity_match_rate_counts_regulation_id_presence(self):
        state = {
            "validated_regulations": [
                {"regulation_id": "EMC_2014_30"},
                {"regulation_id": None},
                {},
            ],
        }

        metrics = metrics_collector_mod.collect_run_metrics(state, run_id="test_run")

        assert metrics["identity_match_rate_pct"] == pytest.approx(33.3, abs=0.1)

    def test_identity_match_rate_none_when_no_validated_items(self):
        metrics = metrics_collector_mod.collect_run_metrics({}, run_id="test_run")

        assert metrics["identity_match_rate_pct"] is None

    def test_forced_retain_count(self):
        state = {
            "supplemented_regulations": [
                _make_regulation(is_forced_retain=True),
                _make_regulation(is_forced_retain=True),
                _make_regulation(is_forced_retain=False),
            ],
        }

        metrics = metrics_collector_mod.collect_run_metrics(state, run_id="test_run")

        assert metrics["forced_retain_count"] == 2

    def test_parse_failure_count_reads_score_detail_not_top_level(self):
        """parse_failure_count 统计的是 relevance 打分阶段 LLM 输出解析失败
        （score_detail.parse_failed），与 parse_llm_exception_count（用户
        输入解析阶段的基础设施故障计数，record_parse_outcome()的字段）是
        完全不同维度的两件事，中文名字碰巧相似，不能混用同一个计数。"""
        state = {
            "validated_regulations": [
                {"score_detail": {"parse_failed": True}},
                {"score_detail": {"parse_failed": False}},
                {"score_detail": {}},
            ],
        }

        metrics = metrics_collector_mod.collect_run_metrics(state, run_id="test_run")

        assert metrics["parse_failure_count"] == 1
        assert "parse_llm_exception_count" not in metrics

    def test_report_truncated_passthrough_and_none_default(self):
        state_with_flag = {"report_truncated": True}
        state_without_flag = {}

        m1 = metrics_collector_mod.collect_run_metrics(state_with_flag, run_id="run1")
        m2 = metrics_collector_mod.collect_run_metrics(state_without_flag, run_id="run2")

        assert m1["report_truncated"] is True
        assert m2["report_truncated"] is None  # 旧state未接入该字段时的诚实兜底，不是False


class TestCollectRunMetricsDualWrite:

    def test_writes_to_metrics_dir_with_run_id_filename(self):
        metrics_collector_mod.collect_run_metrics({}, run_id="eu_powerbank_001")

        out_path = metrics_collector_mod.METRICS_DIR / "eu_powerbank_001.json"
        assert out_path.exists()
        on_disk = json.loads(out_path.read_text(encoding="utf-8"))
        assert on_disk["run_id"] == "eu_powerbank_001"

    def test_run_dir_copy_is_optional_and_identical_content(self, tmp_path):
        run_dir = tmp_path / "runs" / "eu_powerbank_001"

        metrics = metrics_collector_mod.collect_run_metrics(
            {"target_market": "EU"}, run_id="eu_powerbank_001", run_dir=run_dir,
        )

        copy_path = run_dir / "metrics.json"
        assert copy_path.exists()
        on_disk_copy = json.loads(copy_path.read_text(encoding="utf-8"))
        assert on_disk_copy == metrics

    def test_no_run_dir_copy_when_not_passed(self):
        metrics_collector_mod.collect_run_metrics({}, run_id="no_copy_run")

        # 没传 run_dir 时不应该凭空在 tmp_path 之外产生任何 metrics.json 副本，
        # 只应该有 METRICS_DIR 下的那一份主文件
        assert (metrics_collector_mod.METRICS_DIR / "no_copy_run.json").exists()

    def test_run_id_defaults_to_timestamp_when_not_provided(self):
        metrics = metrics_collector_mod.collect_run_metrics({})

        assert metrics["run_id"] is not None
        out_path = metrics_collector_mod.METRICS_DIR / f"{metrics['run_id']}.json"
        assert out_path.exists()


class TestRecordParseOutcomeResolved:

    def test_resolved_outcome_writes_only_to_success_dir(self):
        parse_state = {
            "needs_clarification": False,
            "target_markets": ["EU", "SA"],
            "product_category": "充电宝",
            "clarification_round": 1,
            "parse_llm_exception_count": 0,
        }

        record = metrics_collector_mod.record_parse_outcome("test_hint_001", parse_state)

        assert record["outcome"] == "resolved"
        success_path = metrics_collector_mod.PARSE_SUCCESS_DIR / "test_hint_001.json"
        failure_path = metrics_collector_mod.PARSE_FAILURE_DIR / "test_hint_001.json"
        assert success_path.exists()
        assert not failure_path.exists()

    def test_resolved_record_contains_target_markets_and_category(self):
        parse_state = {
            "needs_clarification": False,
            "target_markets": ["EU"],
            "product_category": "充电宝",
        }

        record = metrics_collector_mod.record_parse_outcome("test_hint_002", parse_state)

        assert record["target_markets"] == ["EU"]
        assert record["product_category"] == "充电宝"
        # 成功场景不应该出现失败分支专属字段
        assert "last_raw_user_input" not in record
        assert "clarification_reasons" not in record

    def test_resolved_defaults_rounds_and_exception_count_to_zero_when_absent(self):
        record = metrics_collector_mod.record_parse_outcome(
            "test_hint_003", {"needs_clarification": False},
        )

        assert record["clarification_rounds_used"] == 0
        assert record["parse_llm_exception_count"] == 0


class TestRecordParseOutcomeExhausted:

    def test_exhausted_outcome_writes_only_to_failure_dir(self):
        parse_state = {
            "needs_clarification": True,
            "raw_user_input": "还是没说清楚",
            "clarification_reasons": ["未能识别目标市场"],
            "parse_missing_fields": ["market"],
            "clarification_round": 5,
            "parse_llm_exception_count": 2,
        }

        record = metrics_collector_mod.record_parse_outcome("test_hint_004", parse_state)

        assert record["outcome"] == "needs_clarification_exhausted"
        success_path = metrics_collector_mod.PARSE_SUCCESS_DIR / "test_hint_004.json"
        failure_path = metrics_collector_mod.PARSE_FAILURE_DIR / "test_hint_004.json"
        assert not success_path.exists()
        assert failure_path.exists()

    def test_exhausted_record_contains_failure_specific_fields(self):
        parse_state = {
            "needs_clarification": True,
            "raw_user_input": "乱七八糟",
            "clarification_reasons": ["未能识别目标市场", "未能识别产品品类"],
            "parse_missing_fields": ["market", "category"],
        }

        record = metrics_collector_mod.record_parse_outcome("test_hint_005", parse_state)

        assert record["last_raw_user_input"] == "乱七八糟"
        assert record["clarification_reasons"] == ["未能识别目标市场", "未能识别产品品类"]
        assert record["parse_missing_fields"] == ["market", "category"]
        # 失败场景不应该出现成功分支专属字段
        assert "target_markets" not in record
        assert "product_category" not in record

    def test_exhausted_defaults_rounds_and_exception_count_to_zero_when_absent(self):
        record = metrics_collector_mod.record_parse_outcome(
            "test_hint_006", {"needs_clarification": True},
        )

        assert record["clarification_rounds_used"] == 0
        assert record["parse_llm_exception_count"] == 0


class TestRecordParseOutcomeFileContentMatchesReturnValue:
    """写盘内容应与函数返回值完全一致——record_parse_outcome() 只应该
    计算一次，不应该出现"返回值和落盘内容不一致"这种双份来源漂移。"""

    def test_success_file_content_matches_return_value(self):
        record = metrics_collector_mod.record_parse_outcome(
            "test_hint_007",
            {"needs_clarification": False, "target_markets": ["EU"], "product_category": "充电宝"},
        )

        on_disk = json.loads(
            (metrics_collector_mod.PARSE_SUCCESS_DIR / "test_hint_007.json").read_text(encoding="utf-8")
        )
        assert on_disk == record

    def test_failure_file_content_matches_return_value(self):
        record = metrics_collector_mod.record_parse_outcome(
            "test_hint_008",
            {"needs_clarification": True, "raw_user_input": "x", "clarification_reasons": ["y"]},
        )

        on_disk = json.loads(
            (metrics_collector_mod.PARSE_FAILURE_DIR / "test_hint_008.json").read_text(encoding="utf-8")
        )
        assert on_disk == record