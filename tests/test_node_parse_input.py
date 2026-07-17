"""
tests/test_node_parse_input.py

运行：pytest tests/test_node_parse_input.py -v

职责边界说明：
    与 test_regression.py 不同，本文件不依赖 tests/fixtures/*.json（那套 fixture
    只覆盖 node_input → node_identify 这一段的检索结果，与本节点无关）。
    node_parse_input 的唯一不确定性来源是 ask_regpilot 的返回值，直接 monkeypatch
    掉即可覆盖全部分支，不需要三层隔离里的"网络检索"那一层。

Mock 目标说明：
    node_parse_input.py 是直接 `from src.llm_client import ask_regpilot`，
    不像 node_reflect.py 那样复用 node_validate 命名空间下的函数，所以这里
    patch 的是 node_parse_input 模块自己的 ask_regpilot 属性，不涉及
    test_regression.py 里那套"函数引用 vs 模块引用"的坑
    （因为 src/nodes/__init__.py 里 `from .node_parse_input import node_parse_input`
    同样会把 node_parse_input 这个名字在包对象上重新绑定成函数引用，
    所以这里同样用 importlib.import_module 拿真实子模块，保持与
    test_regression.py 一致的写法，避免以后维护者踩同一个坑）。
"""

import json
import importlib
import pytest

node_parse_input_mod = importlib.import_module("src.nodes.node_parse_input")


def _mock_response(monkeypatch, payload: dict):
    """把 ask_regpilot 固定为返回给定 dict 的 JSON 字符串。"""
    def _fake_ask_regpilot(*args, **kwargs):
        text = json.dumps(payload, ensure_ascii=False)
        if kwargs.get("return_meta"):
            return text, "stop"
        return text

    monkeypatch.setattr(node_parse_input_mod, "ask_regpilot", _fake_ask_regpilot)


def _mock_failure(monkeypatch):
    """模拟 ask_regpilot 抛异常（网络失败/超时等）。"""
    def _raise(*args, **kwargs):
        raise RuntimeError("模拟网络失败")

    monkeypatch.setattr(node_parse_input_mod, "ask_regpilot", _raise)


def _base_state(raw_user_input: str) -> dict:
    return {"raw_user_input": raw_user_input}


class TestSuccessfulParse:

    def test_successful_parse_writes_standard_fields(self, monkeypatch):
        _mock_response(monkeypatch, {
            "market_code": "EU",
            "category_canonical": "portable power bank",
            "multiple_markets_detected": False,
            "multiple_categories_detected": False,
            "market_out_of_scope": False,
            "category_out_of_scope": False,
            "market_suggestion": None,
            "category_suggestion": None,
        })

        result = node_parse_input_mod.node_parse_input(_base_state("我们想把充电宝出口到欧盟"))

        assert result["target_market"] == "欧盟"
        assert result["product_category"] == "充电宝"
        assert result["needs_clarification"] is False
        assert result["clarification_reasons"] is None
        assert result["parse_missing_fields"] == []


class TestMultipleValueDetection:

    def test_multiple_markets_triggers_clarification(self, monkeypatch):
        _mock_response(monkeypatch, {
            "market_code": None,
            "category_canonical": "portable power bank",
            "multiple_markets_detected": True,
            "multiple_categories_detected": False,
            "market_out_of_scope": False,
            "category_out_of_scope": False,
            "market_suggestion": None,
            "category_suggestion": None,
        })

        result = node_parse_input_mod.node_parse_input(_base_state("充电宝卖到欧盟和沙特"))

        assert result["needs_clarification"] is True
        assert "market" in result["parse_missing_fields"]
        assert any("多个目标市场" in r for r in result["clarification_reasons"])

    def test_multiple_categories_triggers_clarification(self, monkeypatch):
        _mock_response(monkeypatch, {
            "market_code": "EU",
            "category_canonical": None,
            "multiple_markets_detected": False,
            "multiple_categories_detected": True,
            "market_out_of_scope": False,
            "category_out_of_scope": False,
            "market_suggestion": None,
            "category_suggestion": None,
        })

        result = node_parse_input_mod.node_parse_input(_base_state("充电宝和耳机卖到欧盟"))

        assert result["needs_clarification"] is True
        assert "category" in result["parse_missing_fields"]
        assert any("多个产品品类" in r for r in result["clarification_reasons"])


class TestHallucinationGuard:

    def test_hallucinated_market_code_is_rejected(self, monkeypatch):
        """
        LLM 返回一个候选集里根本不存在的 code（如凭空编造"CN"），
        必须被后处理过滤为 None，不能被当作合法解析结果直接写入 State。
        """
        _mock_response(monkeypatch, {
            "market_code": "CN",  # 候选集外的幻觉值
            "category_canonical": "portable power bank",
            "multiple_markets_detected": False,
            "multiple_categories_detected": False,
            "market_out_of_scope": False,
            "category_out_of_scope": False,
            "market_suggestion": None,
            "category_suggestion": None,
        })

        result = node_parse_input_mod.node_parse_input(_base_state("充电宝卖到中国"))

        assert result["needs_clarification"] is True
        assert "market" in result["parse_missing_fields"]
        assert "target_market" not in result or result.get("target_market") != "CN"


class TestOutOfScopeVsSuggestion:

    def test_market_out_of_scope_lists_supported_markets(self, monkeypatch):
        _mock_response(monkeypatch, {
            "market_code": None,
            "category_canonical": "portable power bank",
            "multiple_markets_detected": False,
            "multiple_categories_detected": False,
            "market_out_of_scope": True,
            "category_out_of_scope": False,
            "market_suggestion": None,
            "category_suggestion": None,
        })

        result = node_parse_input_mod.node_parse_input(_base_state("充电宝卖到印尼"))

        assert result["needs_clarification"] is True
        reasons_text = " ".join(result["clarification_reasons"])
        assert "暂不在支持范围内" in reasons_text
        assert "欧盟" in reasons_text  # 支持清单应被列出

    def test_market_suggestion_included_in_reason(self, monkeypatch):
        _mock_response(monkeypatch, {
            "market_code": None,
            "category_canonical": "portable power bank",
            "multiple_markets_detected": False,
            "multiple_categories_detected": False,
            "market_out_of_scope": False,
            "category_out_of_scope": False,
            "market_suggestion": "沙特阿拉伯",
            "category_suggestion": None,
        })

        result = node_parse_input_mod.node_parse_input(_base_state("充电宝卖到沙地阿拉伯"))

        assert result["needs_clarification"] is True
        reasons_text = " ".join(result["clarification_reasons"])
        assert "沙特阿拉伯" in reasons_text
        assert "您想说的是" in reasons_text


class TestLLMFailureFallback:

    def test_llm_call_failure_falls_back_to_generic_clarification(self, monkeypatch):
        _mock_failure(monkeypatch)

        result = node_parse_input_mod.node_parse_input(_base_state("随便写点什么"))

        assert result["needs_clarification"] is True
        assert result["parse_missing_fields"] == ["market", "category"]
        assert len(result["clarification_reasons"]) == 1

    def test_malformed_json_falls_back_to_generic_clarification(self, monkeypatch):
        def _fake_ask_regpilot(*args, **kwargs):
            text = "这不是合法JSON"
            if kwargs.get("return_meta"):
                return text, "stop"
            return text

        monkeypatch.setattr(node_parse_input_mod, "ask_regpilot", _fake_ask_regpilot)

        result = node_parse_input_mod.node_parse_input(_base_state("乱七八糟的输入"))

        assert result["needs_clarification"] is True
        assert result["parse_missing_fields"] == ["market", "category"]


class TestPartialSuccess:

    def test_partial_success_only_flags_missing_field(self, monkeypatch):
        """市场命中、品类未命中 → 只应该报告品类缺失，不能误报市场也缺失。"""
        _mock_response(monkeypatch, {
            "market_code": "EU",
            "category_canonical": None,
            "multiple_markets_detected": False,
            "multiple_categories_detected": False,
            "market_out_of_scope": False,
            "category_out_of_scope": False,
            "market_suggestion": None,
            "category_suggestion": None,
        })

        result = node_parse_input_mod.node_parse_input(_base_state("我们想出口到欧盟"))

        assert result["needs_clarification"] is True
        assert result["parse_missing_fields"] == ["category"]
        assert not any("目标市场" in r and "未能识别" in r for r in result["clarification_reasons"])