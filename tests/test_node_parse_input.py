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

【2026-07 schema 同步说明】
    node_parse_input.py 完成"统一单市场/多市场解析"重构后，LLM 响应结构变为：
      - market_codes: list[str]（原 market_code: str 单值 + multiple_markets_detected:
        bool 两个字段合并为一个数组字段，多市场不再是"需要澄清"的错误场景，
        而是正常支持的输入）
      - 新增 mentioned_attributes / mentioned_sales_context 两个可选抽取字段
    本文件此前仍使用旧字段名 mock，导致：
      - 3 个用例直接失败（market_codes 读不到值，永远判定市场缺失）
      - 另外 5 个"通过"的用例实际上是通过了错误的原因（比如幻觉市场码过滤
        测试，因为市场列表从一开始就是空的，根本没走到真正要测的过滤逻辑）
    本次改动：全部 mock payload 切换为 market_codes 数组写法；原
    "多市场触发需要澄清"的测试场景已不成立（多市场现在是被正常接受的输入），
    改写为断言"多市场被正常解析、不触发澄清"。

【2026-08 批次3新增】覆盖本轮"属性澄清答案回灌统一"改造新增的分支：
    - 数值型（numeric）属性抽取协议（TestNumericAttributeExtraction）
    - pending_attribute_questions 驱动的 prompt 上下文注入
      （TestPendingAttributeContextInjection）
    - attribute_clarification_status 解析 + opted_out_attributes 更新
      （TestAttributeClarificationStatus）
    - record_parse_input_audit() 的三种 trigger_reason 推导 + LLM异常分支
      不经过审计（TestParseInputAuditRecording）
    - parse_llm_exception_count 计数器（TestParseLlmExceptionCounter）

    测试用的 numeric 属性统一用生产 markets.yaml 里的 voltage_v
    （status=active, type=numeric, unit=V）——它是当前唯一挂在真实
    disputed_threshold（LVD_2014_35）上的数值属性，直接用生产配置测试，
    不需要额外造一份带 numeric 字段的测试 yaml。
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


def _base_payload(**overrides) -> dict:
    """
    新 schema 下的默认合法响应骨架，供各测试用 overrides 精简覆盖，
    避免每个测试都要把 mentioned_attributes/mentioned_sales_context 这类
    与该测试无关的字段重复敲一遍。
    """
    payload = {
        "market_codes": [],
        "category_canonical": None,
        "multiple_categories_detected": False,
        "market_out_of_scope": False,
        "category_out_of_scope": False,
        "market_suggestion": None,
        "category_suggestion": None,
        "mentioned_attributes": {},
        "mentioned_sales_context": {},
    }
    payload.update(overrides)
    return payload


class TestSuccessfulParse:

    def test_successful_parse_writes_standard_fields(self, monkeypatch):
        _mock_response(monkeypatch, _base_payload(
            market_codes=["EU"],
            category_canonical="portable power bank",
        ))

        result = node_parse_input_mod.node_parse_input(_base_state("我们想把充电宝出口到欧盟"))

        assert result["needs_clarification"] is False
        assert result["clarification_reasons"] is None
        assert result["parse_missing_fields"] == []
        assert result["target_markets"] == ["EU"]
        # 单市场场景下，向后兼容便利字段应等于该唯一市场
        assert result["target_market"] == "EU"
        assert result["product_category"] == "充电宝"
        # 未提及销售上下文时应为 None，不做默认值兜底
        assert result["sales_mode"] is None
        assert result["sales_scale"] is None


class TestMultipleMarketsSupported:
    """
    2026-07重构后，多市场不再是需要澄清的错误场景——market_codes 天然是数组，
    用户同时提到多个市场是正常输入，直接进入编排层的 fan-out 逻辑。
    """

    def test_multiple_markets_parsed_successfully_not_an_error(self, monkeypatch):
        _mock_response(monkeypatch, _base_payload(
            market_codes=["EU", "SA"],
            category_canonical="portable power bank",
        ))

        result = node_parse_input_mod.node_parse_input(_base_state("充电宝卖到欧盟和沙特"))

        assert result["needs_clarification"] is False
        assert result["target_markets"] == ["EU", "SA"]
        # 多市场场景下，单市场向后兼容便利字段应为 None（不能强行取第一个）
        assert result["target_market"] is None


class TestMultipleCategoryDetection:
    """品类目前仍是单值语义，检测到多个品类依然是需要澄清的场景，未受本轮重构影响。"""

    def test_multiple_categories_triggers_clarification(self, monkeypatch):
        _mock_response(monkeypatch, _base_payload(
            market_codes=["EU"],
            category_canonical=None,
            multiple_categories_detected=True,
        ))

        result = node_parse_input_mod.node_parse_input(_base_state("充电宝和耳机卖到欧盟"))

        assert result["needs_clarification"] is True
        assert "category" in result["parse_missing_fields"]
        assert "market" not in result["parse_missing_fields"]
        assert any("多个产品品类" in r for r in result["clarification_reasons"])


class TestHallucinationGuard:

    def test_hallucinated_market_code_is_rejected(self, monkeypatch):
        """
        LLM 返回一个候选集里根本不存在的 code（如凭空编造"CN"），
        必须被后处理过滤为空列表，不能被当作合法解析结果直接写入 State。
        """
        _mock_response(monkeypatch, _base_payload(
            market_codes=["CN"],  # 候选集外的幻觉值
            category_canonical="portable power bank",
        ))

        result = node_parse_input_mod.node_parse_input(_base_state("充电宝卖到中国"))

        assert result["needs_clarification"] is True
        assert "market" in result["parse_missing_fields"]
        assert result.get("target_markets") != ["CN"]

    def test_hallucinated_code_filtered_but_valid_ones_kept(self, monkeypatch):
        """幻觉值与合法值混在同一个数组里时，只应保留合法的那部分，而不是整体作废。"""
        _mock_response(monkeypatch, _base_payload(
            market_codes=["EU", "CN"],  # CN 是候选集外的幻觉值
            category_canonical="portable power bank",
        ))

        result = node_parse_input_mod.node_parse_input(_base_state("充电宝卖到欧盟和中国"))

        assert result["needs_clarification"] is False
        assert result["target_markets"] == ["EU"]


class TestOutOfScopeVsSuggestion:

    def test_market_out_of_scope_lists_supported_markets(self, monkeypatch):
        _mock_response(monkeypatch, _base_payload(
            market_codes=[],
            category_canonical="portable power bank",
            market_out_of_scope=True,
        ))

        result = node_parse_input_mod.node_parse_input(_base_state("充电宝卖到印尼"))

        assert result["needs_clarification"] is True
        reasons_text = " ".join(result["clarification_reasons"])
        assert "暂不在支持范围内" in reasons_text
        assert "欧盟" in reasons_text  # 支持清单应被列出

    def test_market_suggestion_included_in_reason(self, monkeypatch):
        _mock_response(monkeypatch, _base_payload(
            market_codes=[],
            category_canonical="portable power bank",
            market_suggestion="沙特阿拉伯",
        ))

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
        _mock_response(monkeypatch, _base_payload(
            market_codes=["EU"],
            category_canonical=None,
        ))

        result = node_parse_input_mod.node_parse_input(_base_state("我们想出口到欧盟"))

        assert result["needs_clarification"] is True
        assert result["parse_missing_fields"] == ["category"]
        assert not any("目标市场" in r and "未能识别" in r for r in result["clarification_reasons"])


class TestAttributeAndSalesContextExtraction:
    """
    2026-07新增字段的抽取路径此前完全没有测试覆盖，一并补上——这两个字段
    都遵循"提到就抽取、没提到不追问、候选集外的幻觉值被丢弃"这条共同原则
    （见 node_parse_input.py 文件头设计说明），用同一组测试验证。
    """

    def test_mentioned_attributes_and_sales_context_are_parsed_through(self, monkeypatch):
        _mock_response(monkeypatch, _base_payload(
            market_codes=["EU"],
            category_canonical="portable power bank",
            mentioned_attributes={"has_wireless_charging": True},
            mentioned_sales_context={"sales_mode": "amazon_fba"},
        ))

        result = node_parse_input_mod.node_parse_input(_base_state("充电宝带无线充电，走亚马逊FBA卖到欧盟"))

        assert result["needs_clarification"] is False
        assert result["product_attributes"]["has_wireless_charging"] is True
        assert result["sales_mode"] == "amazon_fba"
        assert result["sales_scale"] is None  # 未提及，保持None，不做兜底猜测

    def test_hallucinated_attribute_and_sales_value_are_dropped(self, monkeypatch):
        """候选集外的属性名/字段名，以及枚举值不在允许范围内的取值，均应被静默丢弃，不报错。"""
        _mock_response(monkeypatch, _base_payload(
            market_codes=["EU"],
            category_canonical="portable power bank",
            mentioned_attributes={"has_teleportation": True},  # 候选集外的幻觉属性
            mentioned_sales_context={"sales_mode": "door_to_door"},  # 不在允许枚举值内
        ))

        result = node_parse_input_mod.node_parse_input(_base_state("充电宝卖到欧盟"))

        assert result["needs_clarification"] is False
        assert "has_teleportation" not in result["product_attributes"]
        assert result["sales_mode"] is None


class TestNumericAttributeExtraction:
    """
    2026-08新增：数值型属性抽取协议，服务 disputed_threshold 机制。
    与 boolean/enum 共用同一套"提到就抽取、没提到不追问"协议，但校验规则
    换成"必须是真实数字，且显式排除 bool"（Python 里 bool 是 int 子类，
    isinstance(True, (int, float)) 为 True，必须单独判断排除，否则 LLM
    把"是否知道电压"这类问题的布尔回答误抽成 voltage_v=1 这种语义错误的值）。
    """

    def test_valid_numeric_value_is_extracted(self, monkeypatch):
        _mock_response(monkeypatch, _base_payload(
            market_codes=["EU"],
            category_canonical="portable power bank",
            mentioned_attributes={"voltage_v": 100},
        ))

        result = node_parse_input_mod.node_parse_input(_base_state("充电宝工作电压100V，卖到欧盟"))

        assert result["needs_clarification"] is False
        assert result["product_attributes"]["voltage_v"] == 100

    def test_boolean_value_rejected_for_numeric_attribute(self, monkeypatch):
        _mock_response(monkeypatch, _base_payload(
            market_codes=["EU"],
            category_canonical="portable power bank",
            mentioned_attributes={"voltage_v": True},
        ))

        result = node_parse_input_mod.node_parse_input(_base_state("充电宝卖到欧盟"))

        assert result["needs_clarification"] is False
        assert "voltage_v" not in result["product_attributes"]

    def test_non_numeric_string_value_rejected(self, monkeypatch):
        """模糊表述（非纯数字）必须被丢弃，不做单位换算/模糊估算——宁可让
        disputed_threshold 三态判断走 unconfirmed 分支，也不在这一层猜测。"""
        _mock_response(monkeypatch, _base_payload(
            market_codes=["EU"],
            category_canonical="portable power bank",
            mentioned_attributes={"voltage_v": "大约100V左右"},
        ))

        result = node_parse_input_mod.node_parse_input(_base_state("充电宝电压大概100V左右，卖到欧盟"))

        assert result["needs_clarification"] is False
        assert "voltage_v" not in result["product_attributes"]

    def test_unmentioned_numeric_attribute_absent_not_error(self, monkeypatch):
        """未提及数值属性时应保持完全缺失（不是0、不是None占位），交由
        disputed_threshold 三态判断走 unconfirmed 分支处理。"""
        _mock_response(monkeypatch, _base_payload(
            market_codes=["EU"],
            category_canonical="portable power bank",
        ))

        result = node_parse_input_mod.node_parse_input(_base_state("充电宝卖到欧盟"))

        assert result["needs_clarification"] is False
        assert "voltage_v" not in result["product_attributes"]


class TestPendingAttributeContextInjection:
    """
    2026-08新增：state.pending_attribute_questions 驱动的 prompt 追问上下文
    注入（_build_pending_attribute_context_block()）。验证"空/非空"两态，
    以及追问内容确实被拼进发给LLM的prompt里（而不只是state字段本身对不对）。
    """

    def test_no_pending_questions_prompt_has_no_clarification_block(self, monkeypatch):
        captured = {}

        def _fake_ask_regpilot(*args, **kwargs):
            captured["prompt"] = kwargs.get("user_question")
            text = json.dumps(_base_payload(
                market_codes=["EU"], category_canonical="portable power bank",
            ), ensure_ascii=False)
            return (text, "stop") if kwargs.get("return_meta") else text

        monkeypatch.setattr(node_parse_input_mod, "ask_regpilot", _fake_ask_regpilot)

        node_parse_input_mod.node_parse_input(_base_state("充电宝卖到欧盟"))

        # 注意：不能用"系统在上一轮"做判据——这个短语在 prompt 模板固定的
        # attribute_clarification_status 字段说明里也会出现（引用性文字，
        # 描述"什么时候需要填写这个字段"），无论是否真的注入追问块都存在。
        # 只有实际注入的追问块才包含这句更完整、更具体的开场白。
        assert "向用户提出了以下产品参数澄清问题" not in captured["prompt"]

    def test_pending_questions_injected_into_prompt(self, monkeypatch):
        captured = {}

        def _fake_ask_regpilot(*args, **kwargs):
            captured["prompt"] = kwargs.get("user_question")
            text = json.dumps(_base_payload(
                market_codes=["EU"], category_canonical="portable power bank",
                mentioned_attributes={"voltage_v": 100},
            ), ensure_ascii=False)
            return (text, "stop") if kwargs.get("return_meta") else text

        monkeypatch.setattr(node_parse_input_mod, "ask_regpilot", _fake_ask_regpilot)

        state = {
            "raw_user_input": "100V",
            "pending_attribute_questions": [
                {"attribute": "voltage_v", "question": "请问产品的工作电压是多少？"},
            ],
        }
        node_parse_input_mod.node_parse_input(state)

        assert "向用户提出了以下产品参数澄清问题" in captured["prompt"]
        assert 'attribute="voltage_v"' in captured["prompt"]
        assert "请问产品的工作电压是多少" in captured["prompt"]

    def test_pending_attribute_questions_cleared_after_processing(self, monkeypatch):
        """无论本轮是否成功解决追问，pending_attribute_questions 消费后
        必须清空为 None，否则下一次调用会重复注入同一批已经问过的问题。"""
        _mock_response(monkeypatch, _base_payload(
            market_codes=["EU"], category_canonical="portable power bank",
            mentioned_attributes={"voltage_v": 100},
        ))

        state = {
            "raw_user_input": "100V",
            "pending_attribute_questions": [
                {"attribute": "voltage_v", "question": "请问产品的工作电压是多少？"},
            ],
        }
        result = node_parse_input_mod.node_parse_input(state)

        assert result["pending_attribute_questions"] is None


class TestAttributeClarificationStatus:
    """
    2026-08新增：attribute_clarification_status 解析——只信任
    pending_attribute_questions 范围内真的问过的属性（防幻觉），且"有值"
    优先于"声称拒绝回答"这个矛盾信号。
    """

    def test_declined_attribute_not_in_mentioned_is_added_to_opted_out(self, monkeypatch):
        _mock_response(monkeypatch, _base_payload(
            market_codes=["EU"], category_canonical="portable power bank",
            attribute_clarification_status={"voltage_v": {"user_declined": True}},
        ))

        state = {
            "raw_user_input": "电压多少我不清楚",
            "pending_attribute_questions": [
                {"attribute": "voltage_v", "question": "请问产品的工作电压是多少？"},
            ],
        }
        result = node_parse_input_mod.node_parse_input(state)

        assert result["opted_out_attributes"] == ["voltage_v"]
        assert "voltage_v" not in result["product_attributes"]

    def test_declined_flag_ignored_when_value_also_given(self, monkeypatch):
        """同一轮既给出了数值、attribute_clarification_status又矛盾地标了
        user_declined=True——有值应优先，不计入opted_out（该字段本应正常
        出现在mentioned_attributes里，不需要在这里重复"拒绝"语义）。"""
        _mock_response(monkeypatch, _base_payload(
            market_codes=["EU"], category_canonical="portable power bank",
            mentioned_attributes={"voltage_v": 100},
            attribute_clarification_status={"voltage_v": {"user_declined": True}},
        ))

        state = {
            "raw_user_input": "100V",
            "pending_attribute_questions": [
                {"attribute": "voltage_v", "question": "请问产品的工作电压是多少？"},
            ],
        }
        result = node_parse_input_mod.node_parse_input(state)

        assert result["opted_out_attributes"] == []
        assert result["product_attributes"]["voltage_v"] == 100

    def test_status_for_non_pending_attribute_is_ignored(self, monkeypatch):
        """LLM 幻觉出一个本轮没问过的属性的 clarification_status，必须被
        忽略——只信任 pending_attribute_questions 范围内确实问过的属性，
        防止污染 opted_out_attributes。"""
        _mock_response(monkeypatch, _base_payload(
            market_codes=["EU"], category_canonical="portable power bank",
            attribute_clarification_status={
                "voltage_v": {"user_declined": False},
                "has_wireless_charging": {"user_declined": True},  # 本轮未追问，应被忽略
            },
        ))

        state = {
            "raw_user_input": "还没想好",
            "pending_attribute_questions": [
                {"attribute": "voltage_v", "question": "请问产品的工作电压是多少？"},
            ],
        }
        result = node_parse_input_mod.node_parse_input(state)

        assert "has_wireless_charging" not in result["opted_out_attributes"]

    def test_opted_out_attributes_accumulate_across_rounds(self, monkeypatch):
        """已有的 opted_out_attributes（历史轮次积累）必须保留，只增不减。"""
        _mock_response(monkeypatch, _base_payload(
            market_codes=["EU"], category_canonical="portable power bank",
            attribute_clarification_status={"voltage_v": {"user_declined": True}},
        ))

        state = {
            "raw_user_input": "还是不清楚",
            "opted_out_attributes": ["has_wireless_charging"],
            "pending_attribute_questions": [
                {"attribute": "voltage_v", "question": "请问产品的工作电压是多少？"},
            ],
        }
        result = node_parse_input_mod.node_parse_input(state)

        assert result["opted_out_attributes"] == ["has_wireless_charging", "voltage_v"]

    def test_ambiguous_response_neither_value_nor_declined_not_opted_out(self, monkeypatch):
        """回答仍然模糊（既没给数值也没有明确拒绝）时不应计入opted_out，
        保留继续追问的机会——对应 prompt 里"保留继续追问的机会"这条规则。"""
        _mock_response(monkeypatch, _base_payload(
            market_codes=["EU"], category_canonical="portable power bank",
            attribute_clarification_status={"voltage_v": {"user_declined": False}},
        ))

        state = {
            "raw_user_input": "嗯这个我要问问工程师",
            "pending_attribute_questions": [
                {"attribute": "voltage_v", "question": "请问产品的工作电压是多少？"},
            ],
        }
        result = node_parse_input_mod.node_parse_input(state)

        assert result["opted_out_attributes"] == []
        assert "voltage_v" not in result["product_attributes"]


class TestParseInputAuditRecording:
    """
    2026-08新增：record_parse_input_audit() 的调用点覆盖——trigger_reason
    三态推导（依据*进入*本次执行时的state上下文，与图路由判断依据*本次
    执行的输出*是两套独立读取，见 node_parse_input.py 对应docstring）、
    outcome 二态选择，以及LLM异常分支不经过这条审计线（走
    metrics_collector.record_parse_outcome() 另一条独立路径）。
    """

    def test_initial_parse_trigger_reason(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            node_parse_input_mod, "record_parse_input_audit",
            lambda **kwargs: calls.append(kwargs),
        )
        _mock_response(monkeypatch, _base_payload(
            market_codes=["EU"], category_canonical="portable power bank",
        ))

        node_parse_input_mod.node_parse_input(_base_state("充电宝卖到欧盟"))

        assert len(calls) == 1
        assert calls[0]["trigger_reason"] == "initial_parse"
        assert calls[0]["outcome"] == "resolved"

    def test_clarification_round_trigger_reason(self, monkeypatch):
        """clarification_round>0 且无 pending_attribute_questions，说明
        本次是市场/品类追问答案的解析（区别于属性追问答案解析）。"""
        calls = []
        monkeypatch.setattr(
            node_parse_input_mod, "record_parse_input_audit",
            lambda **kwargs: calls.append(kwargs),
        )
        _mock_response(monkeypatch, _base_payload(
            market_codes=[], category_canonical=None,
        ))

        state = {"raw_user_input": "还是没说清楚", "clarification_round": 1}
        node_parse_input_mod.node_parse_input(state)

        assert calls[0]["trigger_reason"] == "market_category_clarification_parse"
        assert calls[0]["outcome"] == "needs_clarification"

    def test_attribute_clarification_response_trigger_reason(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            node_parse_input_mod, "record_parse_input_audit",
            lambda **kwargs: calls.append(kwargs),
        )
        _mock_response(monkeypatch, _base_payload(
            market_codes=["EU"], category_canonical="portable power bank",
            mentioned_attributes={"voltage_v": 100},
        ))

        state = {
            "raw_user_input": "100V",
            "pending_attribute_questions": [
                {"attribute": "voltage_v", "question": "请问产品的工作电压是多少？"},
            ],
        }
        node_parse_input_mod.node_parse_input(state)

        assert calls[0]["trigger_reason"] == "attribute_clarification_response_parse"

    def test_llm_exception_branch_does_not_call_audit(self, monkeypatch):
        """基础设施故障（LLM调用异常/非法JSON）走 parse_llm_exception_count
        计数，不经过 record_parse_input_audit()——两者评估维度不同（"解析
        准不准" vs "调用本身有没有跑成功"），混进同一条审计线会污染判分
        质量的判断对象。"""
        calls = []
        monkeypatch.setattr(
            node_parse_input_mod, "record_parse_input_audit",
            lambda **kwargs: calls.append(kwargs),
        )
        _mock_failure(monkeypatch)

        node_parse_input_mod.node_parse_input(_base_state("随便写点什么"))

        assert calls == []

    def test_malformed_json_branch_does_not_call_audit(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            node_parse_input_mod, "record_parse_input_audit",
            lambda **kwargs: calls.append(kwargs),
        )

        def _fake_ask_regpilot(*args, **kwargs):
            text = "这不是合法JSON"
            return (text, "stop") if kwargs.get("return_meta") else text

        monkeypatch.setattr(node_parse_input_mod, "ask_regpilot", _fake_ask_regpilot)

        node_parse_input_mod.node_parse_input(_base_state("乱七八糟的输入"))

        assert calls == []


class TestParseLlmExceptionCounter:
    """2026-08新增：parse_llm_exception_count 计数器，只在LLM调用/JSON解析
    异常分支自增，成功与"需要澄清但非异常"两种路径不应递增该计数器。"""

    def test_exception_counter_starts_at_zero_when_absent(self, monkeypatch):
        _mock_failure(monkeypatch)

        result = node_parse_input_mod.node_parse_input(_base_state("乱写"))

        assert result["parse_llm_exception_count"] == 1

    def test_exception_counter_increments_from_existing_value(self, monkeypatch):
        _mock_failure(monkeypatch)

        state = {"raw_user_input": "乱写", "parse_llm_exception_count": 2}
        result = node_parse_input_mod.node_parse_input(state)

        assert result["parse_llm_exception_count"] == 3

    def test_counter_not_incremented_on_normal_needs_clarification(self, monkeypatch):
        """普通的"缺市场/品类"澄清（非LLM异常）不应触碰这个计数器——
        它专门统计基础设施故障，不是"解析没成功"的泛化计数。"""
        _mock_response(monkeypatch, _base_payload(
            market_codes=[], category_canonical=None,
        ))

        state = {"raw_user_input": "随便说点啥", "parse_llm_exception_count": 1}
        result = node_parse_input_mod.node_parse_input(state)

        assert result.get("parse_llm_exception_count", 1) == 1