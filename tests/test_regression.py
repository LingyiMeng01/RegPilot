"""
tests/test_regression.py

运行：pytest tests/test_regression.py -v

核心思路：不测"这次分数和上次一模一样"（LLM有天然浮动，这么测永远不稳），
测"给定固定输入（fixture）+ 固定LLM响应（mock），业务规则判定的status
是否符合预期"。这是agent系统测试的正确姿势——锁定决策结果，不锁定中间分数。

三层隔离：
    1. 网络/检索的不确定性 → 隔离在 record_fixture.py 录制的静态JSON里
    2. LLM打分的不确定性   → 隔离在下面 mock_ask_regpilot 这个夹具里
    3. 业务规则本身        → 这才是本文件真正要测的东西
"""

"""
设计原则：
  - 不测"这次结果和上次一模一样"，测"给定固定输入，业务规则判定是否符合预期"
  - 使用独立的 markets_test.yaml + monkeypatch CONFIG_PATH，与生产配置数据解耦，
    断言的是规则本身，不是当前10个市场的具体法规巧合成立的结果
  - 各类特性开关在测试内部显式覆盖，不依赖代码当前的生产默认值——已实现但
    暂时关闭的路径同样需要测试兜底（2026-07 更新：node_plan.py 原有的
    ENABLE_PLAN_LLM_ANALYSIS 开关已随其对应的 LLM 优先级排序调用一并移除，
    不再是这条原则的例子——见 TestNodePlanPriorityScoring 对"该开关已不
    存在"这件事本身的回归锁）
"""

import json
import importlib
import pytest
import yaml
from pathlib import Path
from unittest.mock import patch
from datetime import datetime, timedelta

# 【重要】这里不能用 `import src.nodes.node_validate as node_validate`。
# 原因：`import a.b.c as x` 底层走属性链 getattr(a.b, 'c')，而
# src/nodes/__init__.py 里出于给 graph.py 提供函数级导入的需要，写了
# `from .node_validate import node_validate`——这会把 src.nodes 包对象上
# node_validate 这个属性从"子模块引用"重新绑定成"函数引用"（graph.py 依赖
# 的正是这个函数引用，不能改）。于是 `import ... as` 拿到的是函数而不是
# 模块，导致 node_validate.ask_regpilot / node_validate.determine_status
# 访问报 AttributeError。
#
# 用 importlib.import_module 直接从 sys.modules 按路径取真实子模块，
# 绕开属性链，两边（graph.py 要函数 / 这里要模块）互不干扰。
node_validate = importlib.import_module("src.nodes.node_validate")
node_reflect = importlib.import_module("src.nodes.node_reflect")
node_report = importlib.import_module("src.nodes.node_report")

# scripts.validate_config 是普通模块，没有 src/nodes/__init__.py 那种
# "子模块名被函数引用覆盖"的问题，不需要走上面 importlib 那条特殊路径，
# 直接 from...import 即可。
from scripts.validate_config import validate_markets_config


def load_fixture(name: str) -> dict:
    path = Path(f"tests/fixtures/{name}.json")
    if not path.exists():
        pytest.skip(f"fixture {name} 不存在，先运行 scripts/record_fixture.py 录制")
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def mock_llm_always_relevant(monkeypatch):
    """
    把 score_relevance / score_regulation_level 内部调用的 ask_regpilot
    固定返回"1"（直接相关 / 对应量表里最高档），让语义评分维度不再是
    波动来源，测试聚焦在硬规则（authority_level/level_score/source_category）
    这些由fixture数据本身决定、不依赖LLM的分支上。

    如果某条测试专门要验证"LLM判无关时硬熔断生效"，在测试函数内部
    单独 monkeypatch 覆盖这个夹具即可（后面 test_relevance_zero_hard_filter
    就是这么做的）。
    """
    def _fake_ask_regpilot(*args, **kwargs):
        if kwargs.get("return_meta"):
            return "1", "stop"
        return "1"

    # 【2026-07 gap-driven重试功能新增后，本注释更新】
    # score_relevance() / score_regulation_level() 定义在 node_validate.py，
    # 内部调用 ask_regpilot 时走的是 node_validate 模块的全局命名空间——
    # patch node_validate.ask_regpilot 对 reflect_one_item() 复用这些函数
    # 的路径依然生效，这部分结论不变。
    #
    # 但 node_reflect.py 现在不再是"完全没有自己的 ask_regpilot 绑定"：
    # gap-driven重试新增的 _assess_gap() 直接
    # `from src.llm_client import ask_regpilot`（见文件顶部import块），
    # 这是 node_reflect 模块自己独立的名字绑定，与 node_validate 那份是
    # 两个不同的引用，即使指向同一个原始函数对象。_assess_gap() 内部查找
    # ask_regpilot 时，走的是 node_reflect 自己的命名空间，不受
    # patch node_validate.ask_regpilot 影响。
    #
    # 因此这里必须同时 patch 两处，否则 _assess_gap() 会在测试中发起真实
    # DeepSeek API 调用（历史教训：曾经这行确实是"错误多写的"，是因为当时
    # node_reflect.py 还没有 _assess_gap() 这个独立调用点；后续新增函数时
    # 如果引入了新的顶层 ask_regpilot import，必须回头检查这条 patch 是否
    # 又变得不完整）。
    monkeypatch.setattr(node_validate, "ask_regpilot", _fake_ask_regpilot)
    monkeypatch.setattr(node_reflect, "ask_regpilot", _fake_ask_regpilot)

    # 【补充隔离】node_reflect.node_reflect() 内部会调用
    # get_tavily_client() 创建真实 TavilyClient，reflect_one_item() 再用它
    # 发起真实的 client.search(...) 二次检索（见 node_reflect.py 第746行 /
    # reflect_one_item 内 for attempt in range(2): response = client.search(...)）。
    # 这条路径此前未被隔离，导致跑 test_eu_powerbank_core_regulations_covered /
    # test_forced_retain_has_explicit_reason / test_report_not_truncated 时
    # 会真的打 Tavily API（fixture录制耗时52秒的原因），既拖慢测试也消耗真实配额，
    # 且测试结果会随当天网络返回内容漂移，违反本文件开头"三层隔离"的设计初衷。
    #
    # 用一个假 client 替换 get_tavily_client() 的返回值，固定 search() 恒返回
    # 空结果——语义等价于"二次搜索没有找到更优来源"，这正好会稳定触发
    # is_forced_retain / retain_reason 兜底分支，让相关断言不再依赖当天
    # 网络实际返回了什么内容，测试结果100%确定性可复现。
    class _FakeTavilyClient:
        def search(self, *args, **kwargs):
            return {"results": []}

    monkeypatch.setattr(node_reflect, "get_tavily_client", lambda: _FakeTavilyClient())
    yield


def _run_validate_reflect(fixture: dict) -> dict:
    state = {
        "target_market":    fixture["target_market"],
        "product_category": fixture["product_category"],
        "regulation_list":  fixture["regulation_list"],
        "plan_metadata":    fixture.get("plan_metadata", {}),
        "regulation_category_map": fixture.get("regulation_category_map", {}),
        "identified_regulations":  fixture["identified_regulations"],
        "identify_log":     fixture.get("identify_log", []),
    }
    state = node_validate.node_validate(state)
    state = node_reflect.node_reflect(state)
    return state


class TestConfigIntegrity:
    """
    纯静态配置校验，不依赖fixture/mock/LLM，运行速度应在毫秒级。
    校验逻辑本身维护在 scripts/validate_config.py（可独立运行用于开发期
    自查/CI，见该文件顶部docstring），这里只是确保"改了 markets.yaml
    忘记手动跑校验脚本"这种情况也会被日常回归测试拦下来，不需要重复
    维护第二份检查逻辑——validate_markets_config() 是唯一权威实现。
    """

    def test_markets_config_integrity(self):
        issues = validate_markets_config()
        assert not issues, "配置完整性问题：\n" + "\n".join(issues)


class TestCoreRegulationCoverage:
    """
    这组测试是"核心法规覆盖率100%"这个headline指标的真正证据——
    不是靠人工跑一次看report.md，而是每次CI都能验证的硬断言。
    """

    def test_eu_powerbank_core_regulations_covered(self, mock_llm_always_relevant):
        fixture = load_fixture("eu_powerbank")
        state = _run_validate_reflect(fixture)

        supplemented = state["supplemented_regulations"]
        planned_ids = {r["id"] for r in fixture["regulation_list"] if r.get("id")}
        covered_ids = {
            r["regulation_id"] for r in supplemented
            if r.get("regulation_id") in planned_ids
            and r["status"] in ("normal", "attention")
        }

        missing = planned_ids - covered_ids
        assert not missing, (
            f"以下核心法规在最终报告中完全缺失（既非normal/attention，"
            f"也未被强制保留兜底）：{missing}"
        )

    def test_forced_retain_has_explicit_reason(self, mock_llm_always_relevant):
        """
        is_forced_retain=True 的条目必须有 retain_reason，不能是静默兜底——
        对应你架构文档里"找不到时如何诚实展示"这条设计原则。
        """
        fixture = load_fixture("eu_powerbank")
        state = _run_validate_reflect(fixture)

        for r in state["supplemented_regulations"]:
            if r.get("is_forced_retain"):
                assert r.get("retain_reason"), (
                    f"{r['name']} 被强制保留但没有retain_reason说明，"
                    f"违反'找不到时如何诚实展示'的设计原则"
                )
                # 设计不变量（见 Reporting统计技术文档 §4.1/§5.4）：
                # forced_retain 条目的 status 恒为 attention，不会是 expired——
                # categorize_active_regulations() 的四组互斥优先级分组
                # （forced_retain > standard_interpretation > normal_attention）
                # 成立的前提就是这条不变量。此前只能靠通读代码确认，未被
                # 任何测试兜底，这里补上防止未来改动悄悄破坏它。
                assert r["status"] == "attention", (
                    f"{r['name']} 是 forced_retain 条目但 status={r['status']!r}，"
                    f"违反'forced_retain 条目 status 恒为 attention'的设计不变量"
                )


class TestHardRuleInvariants:
    """
    这组测试直接对应 determine_status() 的5条硬规则——每条规则都应该有
    至少一条测试锁定它的行为，防止未来重构时误改。
    """

    def test_c_level_source_always_expired(self):
        """硬规则一：无论其他维度多高，C级来源必须expired，且不进入加权计算"""
        status = node_validate.determine_status(
            confidence=99.0, authority_level="C",
            relevance_score=100.0, level_score=100.0,
        )
        assert status == "expired"

    def test_relevance_zero_hard_filter(self):
        """硬规则二：relevance<=0 直接expired，即使confidence字段本身很高"""
        status = node_validate.determine_status(
            confidence=80.0, authority_level="A",
            relevance_score=0.0, level_score=90.0,
        )
        assert status == "expired"

    def test_url_blacklist_hard_filter(self):
        """硬规则三：level_score<=5（URL黑名单）直接expired，relevance救不回来"""
        status = node_validate.determine_status(
            confidence=70.0, authority_level="A",
            relevance_score=100.0, level_score=5.0,
        )
        assert status == "expired"

    def test_b_level_low_score_expired_unless_standard_interpretation(self):
        """硬规则四：B级低分expired，但standard_interpretation例外降级为attention"""
        status_default = node_validate.determine_status(
            confidence=60.0, authority_level="B",
            relevance_score=80.0, level_score=80.0,
        )
        assert status_default == "expired"

        status_interp = node_validate.determine_status(
            confidence=60.0, authority_level="B",
            relevance_score=80.0, level_score=80.0,
            source_category="standard_interpretation",
        )
        assert status_interp == "attention"

    def test_u_level_forced_attention(self):
        """硬规则四点五：U级来源强制attention，不能是normal也不能是expired"""
        status = node_validate.determine_status(
            confidence=95.0, authority_level="U",
            relevance_score=100.0, level_score=100.0,
        )
        assert status == "attention"

    def test_infer_expired_reason_matches_determine_status(self):
        """
        expired_reason的推断逻辑必须和determine_status()的判定顺序保持
        一致——这条测试防止未来改determine_status()时忘记同步改
        infer_expired_reason()（两者是分开维护的两份规则顺序）。
        """
        cases = [
            (dict(confidence=99, authority_level="C", relevance_score=100, level_score=100), "c_level_source"),
            (dict(confidence=80, authority_level="A", relevance_score=0,   level_score=90),  "relevance_zero"),
            (dict(confidence=70, authority_level="A", relevance_score=100, level_score=5),   "url_blacklist"),
            (dict(confidence=60, authority_level="B", relevance_score=80,  level_score=80),  "b_level_low_score"),
        ]
        for kwargs, expected_reason in cases:
            status = node_validate.determine_status(**kwargs)
            reason = node_validate.infer_expired_reason(status, **kwargs)
            assert reason == expected_reason, f"{kwargs} 应推断为 {expected_reason}，实际得到 {reason}"


class TestIdentityContextTemplate:
    """
    对应 node_validate._build_identity_context()（2026-07 新增，EMC/WEEE/LVD
    relevance误判修复的一部分）。纯函数测试，不涉及LLM调用、不需要mock——
    这条规则完全可以在"prompt文本生成"这一步就锁死，不需要等真实pipeline
    跑一次才能验证"disputed法规有没有被误导向选1"。

    覆盖三种情况：
      1. regulation_meta=None（没有身份信息）→ 空字符串，prompt与改动前
         逐字节一致，这是向后兼容的核心保证。
      2. status非disputed（如EMC/WEEE这类）→ 使用会引导"应选1"的模板。
      3. status=="disputed"（如LVD）→ 使用不引导选1、要求谨慎判断的模板，
         且不能包含"应选1"这类强指令文案——这是本次修复要防止的回归：
         如果以后有人误把两套模板合并简化，这条测试会第一时间失败。
    """

    def test_none_meta_renders_empty_string(self):
        """向后兼容核心保证：没有身份信息时，prompt不受任何影响"""
        assert node_validate._build_identity_context(None) == ""
        assert node_validate._build_identity_context({}) == ""

    def test_non_disputed_regulation_confirms_applicability(self):
        """
        EMC/WEEE这类没有已知适用性争议的法规，_build_identity_context()
        应给出确定性陈述（"适用性已经确认过了"），不带任何谨慎/保留措辞。
        注意："应选1"这个具体量表数字是RELEVANCE_PROMPT_TEMPLATE静态文案
        的职责（判断标准第1条），不是这个函数的输出范围——这个函数只负责
        渲染身份确认这一小块，不应该对1/2/3/4量表有任何感知，这里不测
        它没有的东西。
        """
        context = node_validate._build_identity_context({
            "name": "EMC Directive 2014/30/EU",
            "category": "电磁兼容",
            "notes": "测试标准：EN 55032（发射）、EN 55035（抗扰度）",
            "status": None,
        })
        assert "EMC Directive 2014/30/EU" in context
        assert "适用性已经确认过了" in context
        # 确认没有意外混入disputed模板才有的谨慎措辞
        assert "存在已知争议" not in context
        assert "谨慎判断" not in context

    def test_disputed_regulation_does_not_encourage_choice_1(self):
        """
        核心回归断言：LVD_2014_35这类status=disputed的法规，
        不能出现鼓励默认给出最高档判断的强指令文案——否则会把"身份已确认"和
        "适用性已确认"混为一谈，把本应谨慎判断的争议法规强行推成
        误判的"直接相关"。
        """
        context = node_validate._build_identity_context({
            "name": "Low Voltage Directive 2014/35/EU",
            "category": "电气安全",
            "notes": "电压阈值争议：50-1000V AC / 75-1500V DC，部分充电宝规格是否落入范围存在分歧",
            "status": "disputed",
        })
        assert "Low Voltage Directive 2014/35/EU" in context
        assert "适用性已经确认过了" not in context  # 不能是非disputed那套确定性陈述
        assert "存在已知争议" in context  # 必须出现disputed特有的争议警示
        assert "谨慎判断" in context

    def test_disputed_uses_different_template_than_default(self):
        """确认两套模板确实渲染出不同内容，不是只是外观相似的空壳分支"""
        common_meta = {"name": "同一法规", "category": "测试类别", "notes": "测试说明"}
        default_context = node_validate._build_identity_context({**common_meta, "status": None})
        disputed_context = node_validate._build_identity_context({**common_meta, "status": "disputed"})
        assert default_context != disputed_context


node_identify = importlib.import_module("src.nodes.node_identify")
# dedupe_by_identity 及其辅助函数已于 2026-07-11 从 node_identify 迁移至
# src/utils/dedupe.py（详见该模块 docstring 的迁移说明）。测试中所有对这组
# 函数的引用相应改为通过 dedupe 模块访问，不再经由 node_identify。
dedupe = importlib.import_module("src.utils.dedupe")
from src.state import make_raw_item, make_regulation_item


class TestIdentityBucketInvariants:
    """
    对应 dedupe._identity_bucket_key() / dedupe_by_identity()——
    验证"同一 regulation_id、不同 source_category 的候选各自独立保留，
    不会被去重逻辑二选一"这条不变量。这是REACH双锚点（条例本体 +
    SVHC动态清单）场景能正常工作的前提：如果这条不变量被破坏，REACH
    会退回到"两条候选互相顶掉，只剩一条"的旧行为，且不会有任何测试报错。

    同时反向验证"同一 source_category 仍然正常去重"，防止这次改动
    （从二元 interp/official 判断改成按 source_category 实际值分桶）
    意外让 IEC/UN 原有的双轨去重逻辑失效——那条不变量同样重要，
    只测"不同分桶不合并"而不测"同分桶仍合并"，会漏掉一半的回归风险。
    """

    def test_different_source_category_not_merged(self):
        """
        同一 regulation_id，source_category 不同（如REACH的条例本体
        vs SVHC动态清单）→ 分桶不同，去重后两条都应该保留，
        不能因为 regulation_id 相同就被合并成一条。
        """
        item_main = make_raw_item(
            name="REACH Regulation (EC) No 1907/2006",
            regulation_id="REACH_1907_2006",
            source_category="official_source",
            authority_score=100.0,
            is_anchor_source=True,
        )
        item_svhc = make_raw_item(
            name="SVHC Candidate List",
            regulation_id="REACH_1907_2006",
            source_category="dynamic_list_reference",
            authority_score=100.0,
            is_anchor_source=True,
        )

        result = dedupe.dedupe_by_identity(
            [item_main, item_svhc], score_field="authority_score"
        )

        assert len(result) == 2, (
            f"同一regulation_id下不同source_category的候选应各自独立保留，"
            f"实际去重后只剩 {len(result)} 条：{[r['name'] for r in result]}"
        )
        names = {r["name"] for r in result}
        assert names == {"REACH Regulation (EC) No 1907/2006", "SVHC Candidate List"}

    def test_same_source_category_still_deduped(self):
        """
        回归保护：同一 regulation_id、相同 source_category（含 None）的
        多条候选，仍应正常去重，只保留 score_field 更高的一条——
        防止"按source_category实际值分桶"这次改动意外放松了原有的
        去重行为（比如变成"只要regulation_id相同的两条，source_category
        判断出了bug导致永远分到不同桶，谁都不去重了"这种隐性回归）。
        """
        item_low = make_raw_item(
            name="Low Score Candidate",
            regulation_id="EMC_2014_30",
            source_category=None,
            authority_score=50.0,
        )
        item_high = make_raw_item(
            name="High Score Candidate",
            regulation_id="EMC_2014_30",
            source_category=None,
            authority_score=100.0,
        )

        result = dedupe.dedupe_by_identity(
            [item_low, item_high], score_field="authority_score"
        )

        assert len(result) == 1, (
            f"同一regulation_id、同一source_category的候选应正常去重为1条，"
            f"实际得到 {len(result)} 条"
        )
        assert result[0]["name"] == "High Score Candidate"

    def test_standard_interpretation_bucket_unaffected(self):
        """
        回归保护：IEC/UN 原有的双轨去重场景（official vs
        standard_interpretation）在改动后行为不变——这条锁定的是
        改动前就存在的既有行为，不是这次新增的能力。
        """
        item_official = make_raw_item(
            name="IEC 62133-2 Official Catalog Page",
            regulation_id="IEC_62133_2",
            source_category="official_source",
            authority_score=100.0,
        )
        item_interp = make_raw_item(
            name="TÜV Interpretation of IEC 62133-2",
            regulation_id="IEC_62133_2",
            source_category="standard_interpretation",
            authority_score=50.0,
        )

        result = dedupe.dedupe_by_identity(
            [item_official, item_interp], score_field="authority_score"
        )

        assert len(result) == 2, (
            f"official_source 和 standard_interpretation 桶应各自独立保留，"
            f"实际去重后只剩 {len(result)} 条"
        )


class TestTitleSimilarityCalibration:
    """
    P1-2 阈值校准的正式落地（此前只在对话里口头验证过方向，未写成测试）。

    样本来源：本次沙特充电宝case的 run.log 真实标题（见对话中
    「评估report.md和run.log中的问题.md」P0/P1排查记录），正负例均为
    实测真实标题，不是虚构文本：

      正例①（同页面标题截断变体，均为拉丁字母，应合并）：
        "Saudi Standards, Metrology and Quality Organization SASO ..."
        "Saudi Standards, Metrology and Quality Organization (SASO ..."

      负例①（同域名 saso.gov.sa、同为拉丁字母，但确实是不同法规，
      不应合并——这正是防线1"仅同域名不够，还需字符串相似度兜底"
      要拦住的场景）：
        "Technical Regulation of Electrical Batteries"
        "SASO Technical Regulation for Glue and Adhesive Materials"

      负例②（同域名，拉丁字母，标题结构相似但产品类别完全不同）：
        "saso draft standard saso 2663/0000"
        "Update Lighting part 2 standard SASO 2902"

    跨文字系统的一对（拉丁 vs 阿拉伯语原文"ةدوجلاو سيياقملاو تافص"）
    不在本类测试范围——那是 _dominant_script 分流之后走结构性信号判断的
    场景，由 TestStructuralDuplicateSignal 单独覆盖，不应该跟字符串相似度
    的阈值校准混在一起验证（两套判定逻辑，两组独立断言）。
    """

    def test_positive_pair_same_page_variants_hit_threshold(self):
        is_dup, reason = dedupe._is_near_duplicate_title(
            "Saudi Standards, Metrology and Quality Organization SASO ...",
            "Saudi Standards, Metrology and Quality Organization (SASO ...",
        )
        assert is_dup is True, f"同页面标题变体应判定为近似重复，实际未命中：{reason}"

    def test_negative_pair_different_regulation_same_domain_not_merged(self):
        is_dup, reason = dedupe._is_near_duplicate_title(
            "Technical Regulation of Electrical Batteries",
            "SASO Technical Regulation for Glue and Adhesive Materials",
        )
        assert is_dup is False, (
            f"同域名下不同法规被误判为近似重复，阈值设置过松：{reason}"
        )

    def test_negative_pair_different_product_category_not_merged(self):
        is_dup, reason = dedupe._is_near_duplicate_title(
            "saso draft standard saso 2663/0000",
            "Update Lighting part 2 standard SASO 2902",
        )
        assert is_dup is False, (
            f"不同品类的SASO标准被误判为近似重复，阈值设置过松：{reason}"
        )

    def test_threshold_gap_between_positive_and_negative_samples(self):
        """
        锁定"阈值卡在正负例之间且偏向反例一侧"这条设计原则本身，而不只是
        测最终布尔结果——如果以后有人调低阈值让负例也误判为True，这条测试
        能在数值层面直接暴露問題根源（而不是只看到布尔结果翻转，不知道
        是阈值挪动了还是判定逻辑本身坏了）。
        """
        pos_jaccard = dedupe._token_jaccard(
            dedupe._normalize_title(
                "Saudi Standards, Metrology and Quality Organization SASO ..."
            ),
            dedupe._normalize_title(
                "Saudi Standards, Metrology and Quality Organization (SASO ..."
            ),
        )
        neg_jaccard = dedupe._token_jaccard(
            dedupe._normalize_title("Technical Regulation of Electrical Batteries"),
            dedupe._normalize_title(
                "SASO Technical Regulation for Glue and Adhesive Materials"
            ),
        )
        assert pos_jaccard >= dedupe.TITLE_JACCARD_THRESHOLD
        assert neg_jaccard < dedupe.TITLE_JACCARD_THRESHOLD
        assert pos_jaccard > neg_jaccard, "正例相似度应明显高于负例，否则阈值选取失去意义"


class TestDominantScriptDetection:
    """
    _dominant_script()——不局限于阿语/拉丁二元判断，覆盖10+市场可能出现
    的主流文字系统。只测代表性样本，不需要穷举每个市场。
    """

    def test_latin_title(self):
        assert dedupe._dominant_script(
            dedupe._normalize_title("Radio Equipment Directive")
        ) == "latin"

    def test_arabic_title(self):
        assert dedupe._dominant_script(
            dedupe._normalize_title("ةدوجلاو سيياقملاو تافص")
        ) == "arabic"

    def test_cjk_title(self):
        assert dedupe._dominant_script(
            dedupe._normalize_title("電気用品安全法")
        ) == "cjk"

    def test_mixed_script_pair_skips_string_similarity(self):
        """
        跨文字系统的一对（拉丁 vs 阿拉伯语），即使内容实际相关，
        _is_near_duplicate_title 也必须返回False并说明原因，
        不能勉强算出一个字符串相似度分数——这是防止字符集不同导致
        虚假低分被误当作"确实不相似"结论使用的关键防线。
        """
        is_dup, reason = dedupe._is_near_duplicate_title(
            "Saudi Standards, Metrology and Quality Organization SASO ...",
            "ةدوجلاو سيياقملاو تافص",
        )
        assert is_dup is False
        assert "文字系统不同" in reason


class TestStructuralDuplicateSignal:
    """
    _structural_duplicate_signal()——文字系统不同时的兜底判定，
    仅在"同批次检索+同检索日期"同时命中时判定为中等置信度合并。
    """

    def test_same_batch_same_date_hits(self):
        item_a = {"keyword_used": "SASO battery safety", "retrieved_date": "2026-07-10"}
        item_b = {"keyword_used": "SASO battery safety", "retrieved_date": "2026-07-10"}
        is_dup, reason = dedupe._structural_duplicate_signal(item_a, item_b)
        assert is_dup is True
        assert "中等置信度" in reason

    def test_different_keyword_does_not_hit(self):
        item_a = {"keyword_used": "SASO battery safety", "retrieved_date": "2026-07-10"}
        item_b = {"keyword_used": "SASO CoC registration", "retrieved_date": "2026-07-10"}
        is_dup, _ = dedupe._structural_duplicate_signal(item_a, item_b)
        assert is_dup is False

    def test_different_date_does_not_hit(self):
        item_a = {"keyword_used": "SASO battery safety", "retrieved_date": "2026-07-10"}
        item_b = {"keyword_used": "SASO battery safety", "retrieved_date": "2026-07-09"}
        is_dup, _ = dedupe._structural_duplicate_signal(item_a, item_b)
        assert is_dup is False


class TestCompletenessRankTieBreak:
    """
    _completeness_rank() / _better_candidate()——分数打平时的显式排序，
    替换此前"悄悄保留先出现那条"的隐式行为。
    """

    def test_url_presence_wins_first(self):
        a = make_raw_item(name="A", source_url="https://saso.gov.sa/x", authority_score=50.0)
        b = make_raw_item(name="B", source_url="", authority_score=50.0)
        assert dedupe._better_candidate(a, b, "authority_score") is True

    def test_longer_snippet_wins_when_url_tied(self):
        a = make_raw_item(
            name="A", source_url="https://saso.gov.sa/x",
            snippet="较长的正文摘要内容" * 5, authority_score=50.0,
        )
        b = make_raw_item(
            name="B", source_url="https://saso.gov.sa/y",
            snippet="短摘要", authority_score=50.0,
        )
        assert dedupe._better_candidate(a, b, "authority_score") is True

    def test_score_field_takes_priority_over_completeness(self):
        """score_field 不同时，完整度不参与比较——分数才是第一判据"""
        a = make_raw_item(name="A", source_url="", snippet="", authority_score=80.0)
        b = make_raw_item(
            name="B", source_url="https://saso.gov.sa/y",
            snippet="内容详实" * 10, authority_score=90.0,
        )
        assert dedupe._better_candidate(a, b, "authority_score") is False


class TestTitleDedupeMergeEndToEnd:
    """
    端到端验证：regulation_id缺失+正则提取失败的近似标题候选，经
    dedupe_by_identity 聚类后只剩1条，且 merge_audit_log 正确记录了
    合并依据（防线4：合并留痕）。
    """

    def test_same_domain_near_duplicate_titles_merge_into_one(self):
        item_a = make_raw_item(
            name="Saudi Standards, Metrology and Quality Organization SASO ...",
            regulation_id=None, domain="saso.gov.sa",
            source_url="https://saso.gov.sa/a", authority_score=60.0,
        )
        item_b = make_raw_item(
            name="Saudi Standards, Metrology and Quality Organization (SASO ...",
            regulation_id=None, domain="saso.gov.sa",
            source_url="https://saso.gov.sa/b", authority_score=80.0,
        )
        audit_log: list = []
        result = dedupe.dedupe_by_identity(
            [item_a, item_b], score_field="authority_score",
            merge_audit_log=audit_log,
        )
        assert len(result) == 1, f"应聚类合并为1条，实际得到 {len(result)} 条"
        assert result[0]["name"] == item_b["name"], "应保留authority_score更高的一条"
        assert len(audit_log) == 1
        assert audit_log[0]["domain"] == "saso.gov.sa"
        assert audit_log[0]["confidence"] == "高"

    def test_cross_domain_near_duplicate_titles_not_merged(self):
        """防线1：即使标题几乎一样，跨域名一律不合并"""
        item_a = make_raw_item(
            name="Saudi Standards, Metrology and Quality Organization SASO ...",
            regulation_id=None, domain="saso.gov.sa",
            source_url="https://saso.gov.sa/a", authority_score=60.0,
        )
        item_b = make_raw_item(
            name="Saudi Standards, Metrology and Quality Organization SASO ...",
            regulation_id=None, domain="esma.gov.ae",
            source_url="https://esma.gov.ae/a", authority_score=60.0,
        )
        result = dedupe.dedupe_by_identity(
            [item_a, item_b], score_field="authority_score",
        )
        assert len(result) == 2, "跨域名候选不应被近似标题去重合并，即使标题完全相同"

    def test_log_title_dedup_merges_writes_reflect_log_with_kept_none(self):
        """
        对应 node_reflect._log_title_dedup_merges()：合并判定应转换成
        action="title_dedup_merged" 的 reflect_log 条目，且 kept 字段为
        None（而非 False）——语义澄清后的行为，防止未来误改回 False。
        """
        audit_log = [{
            "domain": "saso.gov.sa",
            "candidate_title": "Saudi Standards, Metrology and Quality Organization SASO ...",
            "matched_cluster": "__unresolved__saso.gov.sa::1",
            "matched_representative_title": "Saudi Standards, Metrology and Quality Organization (SASO ...",
            "reason": "标题相似度命中（jaccard=0.90, ratio=0.95）",
            "confidence": "高",
        }]
        reflect_log: list = []
        node_reflect._log_title_dedup_merges(audit_log, reflect_log)

        assert len(reflect_log) == 1
        entry = reflect_log[0]
        assert entry["action"] == "title_dedup_merged"
        assert entry["kept"] is None
        assert entry["domain"] == "saso.gov.sa"
        assert entry["match_confidence"] == "高"


class TestReflectLogAndSummaryStatsForTitleDedup:
    """
    验证 title_dedup_merged 这类新记录正确接入两条既有的统一数据源
    （reflect_log_utils.categorize_reflect_log / report_summary_utils.
    build_report_summary_stats），不会被现有分类逻辑误吞或漏统计。
    """

    def test_categorize_reflect_log_buckets_title_dedup_merged(self):
        reflect_log_utils = importlib.import_module("src.utils.reflect_log_utils")
        log = [
            {"action": "title_dedup_merged", "kept": None},
            {"action": "not_found", "kept": False},
        ]
        cats = reflect_log_utils.categorize_reflect_log(log)
        assert len(cats["title_dedup_merged"]) == 1
        # 确认 kept=None 的记录不会被 not_found_removed / not_found_kept
        # 这类只认 action=="not_found" 的分组意外吞掉
        assert len(cats["not_found_removed"]) == 1  # 只有上面那条真正的not_found

    def test_summary_stats_counts_title_dedup_merged(self):
        report_summary_utils = importlib.import_module("src.utils.report_summary_utils")
        reflect_log = [
            {"action": "title_dedup_merged", "kept": None},
            {"action": "title_dedup_merged", "kept": None},
        ]
        stats = report_summary_utils.build_report_summary_stats(
            regulations=[], reflect_log=reflect_log,
        )
        assert stats["title_dedup_merged_count"] == 2

    def test_confidence_capped_count_excludes_identity_protected(self):
        report_summary_utils = importlib.import_module("src.utils.report_summary_utils")
        regs = [
            {
                "status": "attention",
                "score_detail": {"confidence_capped": True, "identity_protected": True},
            },
            {
                "status": "attention",
                "score_detail": {"confidence_capped": True, "identity_protected": False},
            },
        ]
        stats = report_summary_utils.build_report_summary_stats(
            regulations=regs, reflect_log=[],
        )
        assert stats["confidence_capped_count"] == 1, (
            "confidence_capped_count 应排除 identity_protected=True 的条目，"
            "避免与身份保护那一行概览数字重复统计"
        )
        assert stats["identity_protected_count"] == 1


class TestFunnelConsistency:
    """
    对应 Reporting统计技术文档 §6.1"三处消费点共享同一份计算"——此前只
    验证了代码结构上三处消费点都调用 categorize_reflect_log()，没有端到端
    断言过"跑一次真实流程，三处数字确实一致"这件事本身。历史上的"问题5/6/7"
    （漏斗表与正文对不上）正是这类回归，这组测试让同类问题在CI里直接报错，
    不需要靠人工读report.md才能发现。

    不断言具体数字（fixture数据变化时这些数字理应跟着变），只断言
    "同一次运行里，不同渲染入口读到的应该是同一个数字"这个关系本身。
    """

    def test_funnel_final_count_matches_supplemented_regulations(self, mock_llm_always_relevant):
        fixture = load_fixture("eu_powerbank")
        state = _run_validate_reflect(fixture)

        funnel = {step["label"]: step["count"] for step in state["reflect_funnel"]}
        final_count = funnel.get("最终条目数")
        assert final_count is not None, "reflect_funnel 里缺少'最终条目数'这一步"
        assert final_count == len(state["supplemented_regulations"]), (
            f"漏斗表'最终条目数'（{final_count}）与 supplemented_regulations "
            f"实际长度（{len(state['supplemented_regulations'])}）不一致"
        )

    def test_funnel_replaced_count_matches_summary_stats(self, mock_llm_always_relevant):
        """
        漏斗表"已替换"步数应与 build_report_summary_stats() 算出的
        replaced_count 一致——两者理应共享同一份 categorize_reflect_log()
        结果（cats["replaced_survived"]），这里用端到端断言验证这份共享
        关系没有被后续改动破坏（比如漏斗表侧口径统一修复前那次"漏掉
        replaced_no_upgrade"的问题，如果再次发生会在这里直接报错）。
        """
        report_summary_utils = importlib.import_module("src.utils.report_summary_utils")

        fixture = load_fixture("eu_powerbank")
        state = _run_validate_reflect(fixture)

        funnel = {step["label"]: step["count"] for step in state["reflect_funnel"]}
        funnel_replaced = funnel.get("已替换（二次搜索找到更优来源，升级为normal）")
        assert funnel_replaced is not None, "reflect_funnel 里缺少'已替换'这一步"

        stats = report_summary_utils.build_report_summary_stats(
            regulations=state["supplemented_regulations"],
            reflect_log=state["reflect_log"],
        )
        assert funnel_replaced == stats["replaced_count"], (
            f"漏斗表'已替换'计数（{funnel_replaced}）与概览统计 "
            f"replaced_count（{stats['replaced_count']}）不一致，"
            f"检查两处是否仍共享同一份 categorize_reflect_log() 结果"
        )

    def test_funnel_and_summary_consistent_when_replacement_actually_occurs(self, monkeypatch):
        """
        上面两条测试用的 mock_llm_always_relevant 会让二次搜索恒返回空结果
        （见该 fixture 注释），"已替换"计数在 eu_powerbank fixture 下永远是
        0，两处数字相等是平凡成立（0==0），无法验证"replaced_count 真的>0
        时两处是否仍然一致"这个更有说服力的场景。

        这里不依赖 fixture 文件，直接手工构造一条 status="attention" 的
        validated_regulations 条目 + 一个恒定返回"更优候选"的脚本化
        Tavily client，工程化地强制触发 `_handle_found_branch()` 的
        action="replaced" 路径：
          - determine_status 整体 monkeypatch 为恒返回 "normal"，不依赖
            真实的四维度加权阈值（那是 node_validate 测试的职责，不是本
            测试要验证的东西），只需要保证"二次搜索确实找到了一条会被
            判定为 normal 的候选"这个前提成立
          - get_authority_level 固定返回 "S"，绕开真实域名分类表
          - ask_regpilot 固定返回"1"（复用既有 mock_llm_always_relevant
            同款实现），保证 relevance_score > 0，不被"relevance<=0"
            的候选过滤掉

        这样 replaced_count 被工程化地锁定为确定的非零值（1），断言漏斗表
        与概览统计在这个非平凡场景下依然一致。
        """
        def _fake_ask_regpilot(*args, **kwargs):
            if kwargs.get("return_meta"):
                return "1", "stop"
            return "1"

        monkeypatch.setattr(node_validate, "ask_regpilot", _fake_ask_regpilot)
        # 同上方共享fixture的说明：这条测试不使用 mock_llm_always_relevant，
        # 自己独立patch，因此同样需要覆盖 node_reflect 自己的 ask_regpilot
        # 绑定（_assess_gap() 用到），否则该函数会在这条测试里发起真实网络请求。
        monkeypatch.setattr(node_reflect, "ask_regpilot", _fake_ask_regpilot)
        monkeypatch.setattr(node_reflect, "get_authority_level", lambda domain: "S")
        monkeypatch.setattr(
            node_reflect, "determine_status",
            lambda *args, **kwargs: "normal",
        )

        class _FakeReplacementClient:
            def search(self, *args, **kwargs):
                return {
                    "results": [{
                        "title": "Test Regulation V2 (Updated)",
                        "url": "https://new.example.com/reg-v2",
                        "content": "Full official text of the updated test regulation.",
                        "raw_content": "Full official text of the updated test regulation.",
                    }]
                }

        monkeypatch.setattr(node_reflect, "get_tavily_client", lambda: _FakeReplacementClient())

        old_item = make_regulation_item(
            name="Test Regulation V1 (Outdated)",
            authority="Test Authority",
            source_url="https://old.example.com/reg-v1",
            domain="old.example.com",
            snippet="旧版本法规摘要",
            retrieved_date="2020-01-01",
            is_official=False,
            status="attention",
            confidence=50.0,
            content_language="en",
            needs_human_review=False,
            authority_level="S",
            regulation_id="TEST_REG_1",
        )

        state = {
            "target_market":    "测试市场",
            "product_category": "测试品类",
            "regulation_list":  [{
                "id": "TEST_REG_1",
                "name": "Test Regulation",
                "search_query": "test regulation",
            }],
            "plan_metadata":    {},
            "validated_regulations": [old_item],
        }

        result_state = node_reflect.node_reflect(state)

        funnel = {step["label"]: step["count"] for step in result_state["reflect_funnel"]}
        funnel_replaced = funnel.get("已替换（二次搜索找到更优来源，升级为normal）")
        assert funnel_replaced == 1, (
            f"预期这条工程化构造的候选应被判定为'已替换'，实际漏斗表计数为 "
            f"{funnel_replaced}，检查 mock 链路（determine_status / "
            f"get_authority_level / ask_regpilot）是否仍然生效"
        )

        report_summary_utils = importlib.import_module("src.utils.report_summary_utils")
        stats = report_summary_utils.build_report_summary_stats(
            regulations=result_state["supplemented_regulations"],
            reflect_log=result_state["reflect_log"],
        )
        assert funnel_replaced == stats["replaced_count"] == 1, (
            f"replaced_count确实非零时，漏斗表（{funnel_replaced}）与概览统计"
            f"（{stats['replaced_count']}）仍需保持一致"
        )


class _ScriptedSequentialClient:
    """
    按调用顺序（从第1次开始）依次返回预设的 results 列表，供 gap-driven
    重试测试断言"第几次调用收到了哪个query、拿到了什么候选"。

    与本文件后面 TestSourceTagEligibility/TestDualTrackRetrieval 使用的
    _ScriptedTavilyClient（按query字符串路由）不同：gap-driven重试场景里
    query本身就是被断言的对象之一，用它做路由key会让断言逻辑本末倒置，
    因此改用【调用顺序】路由，两个替身类服务不同的断言需求，不是重复实现。

    调用次数超过脚本长度时复用最后一项，避免因重试次数估算偏差直接抛
    IndexError，掩盖真正应该失败的业务断言。
    """

    def __init__(self, scripted_results: list):
        self._scripted_results = scripted_results
        self.queries: list = []

    def search(self, *args, **kwargs):
        self.queries.append(kwargs.get("query"))
        idx = min(len(self.queries) - 1, len(self._scripted_results) - 1)
        return {"results": self._scripted_results[idx]}


class TestReflectGapDrivenRetry:
    """
    对应任务2（node_reflect gap-driven单步重试）：_assess_gap() /
    _build_gap_driven_query() / _is_result_sufficient() /
    reflect_item_with_gap_retry()，以及与已有强制保留兜底分支
    （_handle_not_found_branch()）的集成。

    ⚠️ 共享fixture mock_llm_always_relevant 的一个副作用（本类大部分测试
    不使用该fixture，原因即在此）：它把 ask_regpilot 固定返回字符串 "1"。
    "1" 是合法JSON（会被json.loads解析成整数1），但_assess_gap()内部紧接着
    调用 parsed.get("gap_type") 时，int没有.get()方法，会抛AttributeError，
    被_assess_gap()的try/except捕获后返回None——也就是说，在该共享fixture
    下，gap-driven重试永远在第一次尝试就因"gap判断失败"终止，无法测出
    "重试到第二次拿到更优结果"这条核心路径。因此本类测试凡是需要验证
    gap判断【成功】走完流程的场景，均改为对 node_reflect.ask_regpilot
    单独打自己的mock（返回合法的{"gap_type":...,"missing_entity":...}
    JSON），只有 test_gap_retry_llm_failure_stops_immediately 一条测试
    是直接利用/验证上述"1"导致解析失败"这一行为本身。

    与reflect_one_item()一致的测试思路（详见测试与指标体系技术文档
    §六.二"reflect_one_item()的依赖以参数传入,不是模块级函数"）：
    reflect_item_with_gap_retry()的client参数同样是显式传入，本类测试
    直接构造client传参调用，不需要monkeypatch get_tavily_client()
    （唯一例外是最后一条端到端集成测试，因为它经由node_reflect.node_reflect()
    主函数入口，client是主函数内部自己创建的，只能在那条测试里patch
    get_tavily_client()）。
    """

    # ── _assess_gap() 单元测试：三选一枚举校验 + 异常兜底 ──

    def test_gap_assessment_valid_json_parsed(self, monkeypatch):
        def _fake_ask(*args, **kwargs):
            return json.dumps({"gap_type": "authority_confirmation", "missing_entity": "官方生效确认文件"})

        monkeypatch.setattr(node_reflect, "ask_regpilot", _fake_ask)

        item = make_regulation_item(
            name="Test Regulation", authority="Test Authority",
            source_url="https://example.com/reg", domain="example.com",
            snippet="摘要", status="attention", confidence=40.0,
            authority_level="S", regulation_id="TEST_REG_1",
        )
        result = node_reflect._assess_gap(item, "base query", [], "测试品类", "测试市场")

        assert result is not None
        assert result["gap_type"] == "authority_confirmation"
        assert result["missing_entity"] == "官方生效确认文件"
        assert "raw_output" in result

    def test_gap_assessment_invalid_gap_type_returns_none(self, monkeypatch):
        """
        LLM返回的gap_type不在_GAP_TYPE_QUERY_MODIFIERS三选一枚举内（幻觉出
        第4种类型）时，不应被采信——不允许程序据此拼接出一个未经设计的
        查询修饰词。
        """
        def _fake_ask(*args, **kwargs):
            return json.dumps({"gap_type": "unknown_type_not_in_enum", "missing_entity": "某些信息"})

        monkeypatch.setattr(node_reflect, "ask_regpilot", _fake_ask)

        item = make_regulation_item(
            name="X", authority="Y", source_url="https://example.com/x", domain="example.com",
            snippet="s", status="attention", confidence=0.0, authority_level="S",
            regulation_id="TEST_REG_1",
        )
        assert node_reflect._assess_gap(item, "q", [], "cat", "market") is None

    def test_gap_assessment_empty_missing_entity_returns_none(self, monkeypatch):
        def _fake_ask(*args, **kwargs):
            return json.dumps({"gap_type": "recency_check", "missing_entity": ""})

        monkeypatch.setattr(node_reflect, "ask_regpilot", _fake_ask)

        item = make_regulation_item(
            name="X", authority="Y", source_url="https://example.com/x", domain="example.com",
            snippet="s", status="attention", confidence=0.0, authority_level="S",
            regulation_id="TEST_REG_1",
        )
        assert node_reflect._assess_gap(item, "q", [], "cat", "market") is None

    def test_gap_assessment_llm_exception_returns_none(self, monkeypatch):
        def _fake_ask_raises(*args, **kwargs):
            raise RuntimeError("模拟LLM调用异常")

        monkeypatch.setattr(node_reflect, "ask_regpilot", _fake_ask_raises)

        item = make_regulation_item(
            name="X", authority="Y", source_url="https://example.com/x", domain="example.com",
            snippet="s", status="attention", confidence=0.0, authority_level="S",
            regulation_id="TEST_REG_1",
        )
        result = node_reflect._assess_gap(item, "q", [], "cat", "market")
        assert result is None, "LLM调用异常时应返回None，不应向上抛出异常"

    # ── _build_gap_driven_query() ──

    def test_build_gap_driven_query_appends_modifier(self):
        """
        覆盖 _GAP_TYPE_QUERY_MODIFIERS 当前全部三种枚举值。

        ⚠️ 若后续在 node_reflect._GAP_TYPE_QUERY_MODIFIERS 里新增/修改
        枚举值，需要同步更新下面的 expected_modifiers 字典——这里刻意手写
        字面量而非直接遍历模块常量本身，为的正是让"枚举变了但测试没跟着改"
        这件事在下次新增枚举时显式暴露出来，而不是被自动遍历悄悄吃掉
        （呼应该模块"先上线三种，不预留自由扩展接口"的设计声明）。下面的
        set相等断言就是这条纪律的强制执行点：枚举集合一旦不一致，测试会
        直接报错并提示来这里补。
        """
        expected_modifiers = {
            "authority_confirmation": "official gazette confirmation",
            "scope_clarification": "applicability scope official guidance",
            "recency_check": "latest amendment update",
        }
        assert set(expected_modifiers) == set(node_reflect._GAP_TYPE_QUERY_MODIFIERS), (
            "node_reflect._GAP_TYPE_QUERY_MODIFIERS 的枚举集合与本测试硬编码的 "
            "expected_modifiers 不一致——说明枚举已变更但测试未同步更新，"
            "请对照上面的文档字符串补充/修改 expected_modifiers 后再继续"
        )

        item = make_regulation_item(
            name="Test Regulation", authority="Test Authority",
            source_url="https://example.com/reg", domain="example.com",
            snippet="s", status="attention", confidence=0.0,
            authority_level="S", regulation_id="TEST_REG_1",
        )
        regulation_list = [{
            "id": "TEST_REG_1", "name": "Test Regulation",
            "search_query": "test regulation base query",
        }]

        for gap_type, modifier in expected_modifiers.items():
            query = node_reflect._build_gap_driven_query(item, gap_type, regulation_list=regulation_list)
            assert query == f"test regulation base query {modifier}", (
                f"gap_type={gap_type} 拼接结果不符合预期：{query}"
            )

    # ── _is_result_sufficient() ──

    def test_is_result_sufficient_requires_normal_status(self):
        """
        对应任务2设计要点："足够"的标准是"确实升级为normal"，不是"非空即停"
        （旧逻辑）。三种情况：空列表/非空但仍attention/存在confidence最高
        且status=normal的候选，外加一条"confidence最高的候选恰好是attention、
        即使列表里混有低confidence的normal候选也不该被判定足够"的边界场景
        ——因为_is_result_sufficient()的判定依据是"confidence最高的那一个"，
        不是"列表里是否存在过normal"。
        """
        def _item(status, confidence, relevance=60):
            return make_regulation_item(
                name="X", authority="Y", source_url="https://example.com/x", domain="example.com",
                snippet="s", status=status, confidence=confidence, authority_level="S",
                score_detail={"relevance_score": relevance},
            )

        assert node_reflect._is_result_sufficient([]) is False, "空列表应判定为不足够"

        attention_only = [_item("attention", confidence=60.0)]
        assert node_reflect._is_result_sufficient(attention_only) is False, (
            "非空但仍attention的候选不应被判定为'足够'——这正是gap-driven重试"
            "相比旧'非空即停'逻辑更严格的核心设计点"
        )

        best_is_normal = [_item("attention", confidence=60.0), _item("normal", confidence=90.0)]
        assert node_reflect._is_result_sufficient(best_is_normal) is True, (
            "候选列表里confidence最高的候选status=normal时应判定为足够"
        )

        best_is_attention = [_item("normal", confidence=40.0), _item("attention", confidence=90.0)]
        assert node_reflect._is_result_sufficient(best_is_attention) is False, (
            "confidence最高的候选是attention时，即使列表里混有一个confidence"
            "更低的normal候选，也不该被判定为足够——判定依据是'confidence最高"
            "的那一个'，不是'列表里是否存在过normal'"
        )

    # ── reflect_item_with_gap_retry() 端到端（直接传参调用，不经过node_reflect()）──

    def test_gap_retry_second_attempt_uses_different_query(self, monkeypatch):
        """
        第一次搜索返回一个"确实相关但confidence不够、仍attention"的候选，
        触发gap判断；第二次搜索（gap-driven拼接出的新query）返回一个
        "confidence足够、升级为normal"的候选。断言：
          1. 第二次client.search收到的query确实带上了gap_type对应的修饰词
             （不是对第一次query的简单重复）
          2. sufficiency判断生效后最优候选status=="normal"
          3. 全程只搜索了2次（找到足够好的结果后不再继续重试）
        """
        def _fake_ask_validate(*args, **kwargs):
            if kwargs.get("return_meta"):
                return "1", "stop"
            return "1"

        monkeypatch.setattr(node_validate, "ask_regpilot", _fake_ask_validate)

        def _fake_ask_gap(*args, **kwargs):
            return json.dumps({"gap_type": "recency_check", "missing_entity": "最新修订版本确认"})

        monkeypatch.setattr(node_reflect, "ask_regpilot", _fake_ask_gap)
        monkeypatch.setattr(node_reflect, "get_authority_level", lambda domain: "S")

        status_sequence = ["attention", "normal"]
        call_state = {"n": 0}

        def _fake_determine_status(*args, **kwargs):
            idx = min(call_state["n"], len(status_sequence) - 1)
            call_state["n"] += 1
            return status_sequence[idx]

        monkeypatch.setattr(node_reflect, "determine_status", _fake_determine_status)

        client = _ScriptedSequentialClient(scripted_results=[
            [{"title": "Candidate V1 (insufficient)", "url": "https://example.com/v1",
              "content": "partial content, confidence not enough",
              "raw_content": "partial content, confidence not enough"}],
            [{"title": "Candidate V2 (updated, official confirmation)", "url": "https://example.com/v2",
              "content": "full official confirmation text with latest amendment",
              "raw_content": "full official confirmation text with latest amendment"}],
        ])

        item = make_regulation_item(
            name="Test Regulation", authority="Test Authority",
            source_url="https://old.example.com/reg-v1", domain="old.example.com",
            snippet="旧版本摘要", status="attention", confidence=50.0,
            authority_level="S", regulation_id="TEST_REG_1",
        )
        regulation_list = [{
            "id": "TEST_REG_1", "name": "Test Regulation",
            "search_query": "test regulation base query",
        }]

        result = node_reflect.reflect_item_with_gap_retry(
            client, item, official_sources=[], product_category="测试品类",
            target_market="测试市场", include_domains=[],
            regulation_list=regulation_list, is_planned=True,
        )

        assert len(client.queries) == 2, f"预期恰好搜索2次，实际{len(client.queries)}次：{client.queries}"
        assert client.queries[0] == "test regulation base query", (
            "第一次应使用build_reflect_query()算出的基础query"
        )
        assert client.queries[1] == "test regulation base query latest amendment update", (
            f"第二次应在基础query后追加recency_check对应的修饰词，实际收到：{client.queries[1]}"
        )
        assert result, "应返回非空候选列表"
        best = max(result, key=lambda x: (x["confidence"], x["score_detail"]["relevance_score"]))
        assert best["status"] == "normal", "sufficiency判断生效后，最优候选应为normal"

    def test_gap_retry_stops_at_max_retries(self, monkeypatch):
        """
        验证保险丝上限 MAX_REFLECT_RETRIES 生效：gap判断持续给出【不同】
        缺口描述（不触发原地打转提前终止），候选状态始终无法升级为normal
        时，总搜索次数应恰好为 1（初始）+ MAX_REFLECT_RETRIES，不多不少。
        """
        def _fake_ask_validate(*args, **kwargs):
            if kwargs.get("return_meta"):
                return "1", "stop"
            return "1"

        monkeypatch.setattr(node_validate, "ask_regpilot", _fake_ask_validate)

        call_state = {"n": 0}

        def _fake_ask_gap(*args, **kwargs):
            call_state["n"] += 1
            return json.dumps({
                "gap_type": "scope_clarification",
                "missing_entity": f"缺口描述第{call_state['n']}次",  # 每次不同，避免触发原地打转提前终止
            })

        monkeypatch.setattr(node_reflect, "ask_regpilot", _fake_ask_gap)
        monkeypatch.setattr(node_reflect, "get_authority_level", lambda domain: "S")
        monkeypatch.setattr(node_reflect, "determine_status", lambda *args, **kwargs: "attention")

        client = _ScriptedSequentialClient(scripted_results=[
            [{"title": f"Candidate round {i}", "url": f"https://example.com/v{i}",
              "content": "still insufficient content", "raw_content": "still insufficient content"}]
            for i in range(1, 5)
        ])

        item = make_regulation_item(
            name="Test Regulation", authority="Test Authority",
            source_url="https://old.example.com/reg-v1", domain="old.example.com",
            snippet="旧版本摘要", status="attention", confidence=50.0,
            authority_level="S", regulation_id="TEST_REG_1",
        )
        regulation_list = [{
            "id": "TEST_REG_1", "name": "Test Regulation",
            "search_query": "test regulation base query",
        }]

        node_reflect.reflect_item_with_gap_retry(
            client, item, official_sources=[], product_category="测试品类",
            target_market="测试市场", include_domains=[],
            regulation_list=regulation_list, is_planned=True,
        )

        expected_total_calls = 1 + node_reflect.MAX_REFLECT_RETRIES
        assert len(client.queries) == expected_total_calls, (
            f"预期总搜索次数为 1+MAX_REFLECT_RETRIES={expected_total_calls}"
            f"（保险丝上限生效），实际{len(client.queries)}次：{client.queries}"
        )

    def test_gap_retry_loop_detection_stops_early(self, monkeypatch):
        """
        gap判断连续两次给出完全相同的(gap_type, missing_entity)时，判定
        "原地打转"，提前终止——不应等到MAX_REFLECT_RETRIES耗尽才停止。
        """
        def _fake_ask_validate(*args, **kwargs):
            if kwargs.get("return_meta"):
                return "1", "stop"
            return "1"

        monkeypatch.setattr(node_validate, "ask_regpilot", _fake_ask_validate)

        def _fake_ask_gap(*args, **kwargs):
            # 每次都返回完全相同的 (gap_type, missing_entity)，模拟LLM"原地打转"
            return json.dumps({"gap_type": "scope_clarification", "missing_entity": "同一个缺口描述"})

        monkeypatch.setattr(node_reflect, "ask_regpilot", _fake_ask_gap)
        monkeypatch.setattr(node_reflect, "get_authority_level", lambda domain: "S")
        monkeypatch.setattr(node_reflect, "determine_status", lambda *args, **kwargs: "attention")

        client = _ScriptedSequentialClient(scripted_results=[
            [{"title": f"Candidate round {i}", "url": f"https://example.com/v{i}",
              "content": "still insufficient content", "raw_content": "still insufficient content"}]
            for i in range(1, 5)
        ])

        item = make_regulation_item(
            name="Test Regulation", authority="Test Authority",
            source_url="https://old.example.com/reg-v1", domain="old.example.com",
            snippet="旧版本摘要", status="attention", confidence=50.0,
            authority_level="S", regulation_id="TEST_REG_1",
        )
        regulation_list = [{
            "id": "TEST_REG_1", "name": "Test Regulation",
            "search_query": "test regulation base query",
        }]

        node_reflect.reflect_item_with_gap_retry(
            client, item, official_sources=[], product_category="测试品类",
            target_market="测试市场", include_domains=[],
            regulation_list=regulation_list, is_planned=True,
        )

        assert len(client.queries) == 2, (
            "gap判断连续两次(gap_type, missing_entity)相同时应判定原地打转，"
            "提前终止——预期总搜索次数为2（初始1次+第1次重试1次，第2次gap"
            f"判断识别出打转后不再发起第3次搜索），实际{len(client.queries)}"
            f"次：{client.queries}"
        )

    def test_gap_assessment_audit_called_for_every_attempt(self, monkeypatch):
        """
        验证 record_gap_assessment_audit() 在每一次gap判断（无论是否原地
        打转）都被无条件调用——这是"调用量小、审查价值高，不经过
        should_audit()采样"这条设计原则本身的回归锁（详见 llm_audit.py
        record_gap_assessment_audit 文档字符串）。复用loop-detection场景，
        因为它天然覆盖了loop_detected=False（第1次）和loop_detected=True
        （第2次）两种取值，比另开一个场景更省事。
        """
        def _fake_ask_validate(*args, **kwargs):
            if kwargs.get("return_meta"):
                return "1", "stop"
            return "1"

        monkeypatch.setattr(node_validate, "ask_regpilot", _fake_ask_validate)

        def _fake_ask_gap(*args, **kwargs):
            return json.dumps({"gap_type": "scope_clarification", "missing_entity": "同一个缺口描述"})

        monkeypatch.setattr(node_reflect, "ask_regpilot", _fake_ask_gap)
        monkeypatch.setattr(node_reflect, "get_authority_level", lambda domain: "S")
        monkeypatch.setattr(node_reflect, "determine_status", lambda *args, **kwargs: "attention")

        audit_calls = []

        def _spy_audit(**kwargs):
            audit_calls.append(kwargs)

        monkeypatch.setattr(node_reflect, "record_gap_assessment_audit", _spy_audit)

        client = _ScriptedSequentialClient(scripted_results=[
            [{"title": f"Candidate round {i}", "url": f"https://example.com/v{i}",
              "content": "still insufficient content", "raw_content": "still insufficient content"}]
            for i in range(1, 5)
        ])

        item = make_regulation_item(
            name="Test Regulation", authority="Test Authority",
            source_url="https://old.example.com/reg-v1", domain="old.example.com",
            snippet="旧版本摘要", status="attention", confidence=50.0,
            authority_level="S", regulation_id="TEST_REG_1",
        )
        regulation_list = [{
            "id": "TEST_REG_1", "name": "Test Regulation",
            "search_query": "test regulation base query",
        }]

        node_reflect.reflect_item_with_gap_retry(
            client, item, official_sources=[], product_category="测试品类",
            target_market="测试市场", include_domains=[],
            regulation_list=regulation_list, is_planned=True,
        )

        assert len(audit_calls) == 2, f"预期恰好2次gap判断审计记录，实际{len(audit_calls)}次"
        assert audit_calls[0]["loop_detected"] is False, "第1次gap判断不应判定为原地打转"
        assert audit_calls[0]["attempt"] == 1
        assert audit_calls[1]["loop_detected"] is True, (
            "第2次gap判断应识别出与第1次相同的(gap_type, missing_entity)，判定原地打转"
        )
        assert audit_calls[1]["attempt"] == 2

    def test_gap_retry_llm_failure_stops_immediately(self, monkeypatch):
        """
        _assess_gap 判断失败（LLM调用异常/非法输出）时，不做无依据的盲目
        重试，立即终止——复用"ask_regpilot固定返回'1'"这一行为：'1'是合法
        JSON（整数1），但int没有.get()方法，_assess_gap内部会在
        parsed.get("gap_type")处抛AttributeError，被其try/except捕获后
        返回None。⚠️ 如果_assess_gap的解析逻辑未来改变导致"1"不再触发这条
        失败路径，需要把下面的fake ask_regpilot换成显式返回非法JSON字符串
        （如"not valid json"），不要依赖这个巧合行为继续生效。
        """
        def _fake_ask(*args, **kwargs):
            if kwargs.get("return_meta"):
                return "1", "stop"
            return "1"

        monkeypatch.setattr(node_validate, "ask_regpilot", _fake_ask)
        monkeypatch.setattr(node_reflect, "ask_regpilot", _fake_ask)
        monkeypatch.setattr(node_reflect, "get_authority_level", lambda domain: "S")
        # determine_status 恒为 attention，确保第一次搜索本身不会因为"恰好
        # 升级为normal"而提前满足sufficiency，让断言真正落在"gap判断失败后
        # 终止"这条路径上，而不是"根本没触发重试"这条路径上。
        monkeypatch.setattr(node_reflect, "determine_status", lambda *args, **kwargs: "attention")

        client = _ScriptedSequentialClient(scripted_results=[
            [{"title": "Candidate", "url": "https://example.com/v1",
              "content": "insufficient content", "raw_content": "insufficient content"}]
        ])

        item = make_regulation_item(
            name="Test Regulation", authority="Test Authority",
            source_url="https://old.example.com/reg-v1", domain="old.example.com",
            snippet="旧版本摘要", status="attention", confidence=50.0,
            authority_level="S", regulation_id="TEST_REG_1",
        )
        regulation_list = [{
            "id": "TEST_REG_1", "name": "Test Regulation",
            "search_query": "test regulation base query",
        }]

        node_reflect.reflect_item_with_gap_retry(
            client, item, official_sources=[], product_category="测试品类",
            target_market="测试市场", include_domains=[],
            regulation_list=regulation_list, is_planned=True,
        )

        assert len(client.queries) == 1, (
            f"gap判断失败应立即终止重试，不做盲目重试，预期只搜索1次，"
            f"实际{len(client.queries)}次：{client.queries}"
        )

    def test_gap_retry_sufficient_on_first_try_no_retry(self, monkeypatch):
        """第一次搜索即足够时，不应触发任何gap判断LLM调用，也不应发起第二次搜索。"""
        def _fake_ask_validate(*args, **kwargs):
            if kwargs.get("return_meta"):
                return "1", "stop"
            return "1"

        monkeypatch.setattr(node_validate, "ask_regpilot", _fake_ask_validate)

        gap_call_count = {"n": 0}

        def _fake_ask_gap(*args, **kwargs):
            gap_call_count["n"] += 1
            return json.dumps({"gap_type": "recency_check", "missing_entity": "不应被调用到"})

        monkeypatch.setattr(node_reflect, "ask_regpilot", _fake_ask_gap)
        monkeypatch.setattr(node_reflect, "get_authority_level", lambda domain: "S")
        monkeypatch.setattr(node_reflect, "determine_status", lambda *args, **kwargs: "normal")

        client = _ScriptedSequentialClient(scripted_results=[
            [{"title": "Candidate", "url": "https://example.com/v1",
              "content": "already sufficient content", "raw_content": "already sufficient content"}]
        ])

        item = make_regulation_item(
            name="Test Regulation", authority="Test Authority",
            source_url="https://old.example.com/reg-v1", domain="old.example.com",
            snippet="旧版本摘要", status="attention", confidence=50.0,
            authority_level="S", regulation_id="TEST_REG_1",
        )
        regulation_list = [{
            "id": "TEST_REG_1", "name": "Test Regulation",
            "search_query": "test regulation base query",
        }]

        result = node_reflect.reflect_item_with_gap_retry(
            client, item, official_sources=[], product_category="测试品类",
            target_market="测试市场", include_domains=[],
            regulation_list=regulation_list, is_planned=True,
        )

        assert len(client.queries) == 1, "第一次搜索即足够时不应发起第二次搜索"
        assert gap_call_count["n"] == 0, "第一次搜索即sufficient时不应触发任何gap判断LLM调用"
        assert result and result[0]["status"] == "normal"

    # ── 与既有强制保留兜底分支的集成（端到端，经由node_reflect()主函数）──

    def test_gap_retry_exhausted_falls_through_to_forced_retain(self, monkeypatch):
        """
        端到端（经由 node_reflect.node_reflect() 主函数，而非直接调用
        reflect_item_with_gap_retry()）验证：gap-driven重试耗尽/失败后，
        走到 _handle_not_found_branch() 的核心法规强制保留分支时，原有
        链路（is_forced_retain=True、retain_reason文案、
        record_relevance_audit call_tag="reflect_forced_retain"）依然
        完整触发——防止gap-retry改动在"新旧代码交界处"意外破坏了这条
        此前已存在、任务2范围之外的逻辑。
        """
        def _fake_ask(*args, **kwargs):
            if kwargs.get("return_meta"):
                return "1", "stop"
            return "1"

        monkeypatch.setattr(node_validate, "ask_regpilot", _fake_ask)
        # ask_regpilot固定返回"1" → _assess_gap解析失败 → gap-driven重试在
        # 第一次尝试就终止（同test_gap_retry_llm_failure_stops_immediately），
        # 确保只搜索1次即进入强制保留分支。
        monkeypatch.setattr(node_reflect, "ask_regpilot", _fake_ask)
        monkeypatch.setattr(node_reflect, "get_authority_level", lambda domain: "S")

        audit_calls = []
        original_record = node_reflect.record_relevance_audit

        def _spy_record_relevance_audit(**kwargs):
            audit_calls.append(kwargs)
            return original_record(**kwargs)

        monkeypatch.setattr(node_reflect, "record_relevance_audit", _spy_record_relevance_audit)

        class _AlwaysEmptyClient:
            def __init__(self):
                self.call_count = 0

            def search(self, *args, **kwargs):
                self.call_count += 1
                return {"results": []}

        client = _AlwaysEmptyClient()
        monkeypatch.setattr(node_reflect, "get_tavily_client", lambda: client)

        old_item = make_regulation_item(
            name="Test Regulation V1 (Outdated)", authority="Test Authority",
            source_url="https://old.example.com/reg-v1", domain="old.example.com",
            snippet="旧版本法规摘要", is_official=False, status="attention",
            confidence=50.0, content_language="en", needs_human_review=False,
            authority_level="S", regulation_id="TEST_REG_1",
        )

        state = {
            "target_market":    "测试市场",
            "product_category": "测试品类",
            "regulation_list":  [{
                "id": "TEST_REG_1",
                "name": "Test Regulation",
                "search_query": "test regulation base query",
            }],
            "plan_metadata":    {},
            "validated_regulations": [old_item],
        }

        result_state = node_reflect.node_reflect(state)

        assert client.call_count == 1, (
            f"gap判断失败应立即终止重试，端到端场景下也应只搜索1次，实际"
            f"{client.call_count}次——如果这个数字变了，说明gap-retry改动"
            f"意外影响了强制保留分支的调用次数"
        )

        supplemented = result_state["supplemented_regulations"]
        forced = [r for r in supplemented if r.get("regulation_id") == "TEST_REG_1"]
        assert len(forced) == 1, "核心法规应恰好保留1条强制保留占位记录"
        assert forced[0]["is_forced_retain"] is True
        assert forced[0]["retain_reason"], "强制保留条目必须携带retain_reason说明文案"

        forced_retain_audit = [c for c in audit_calls if c.get("call_tag") == "reflect_forced_retain"]
        assert len(forced_retain_audit) == 1, (
            "强制保留兜底触发时应调用一次 record_relevance_audit(call_tag="
            "'reflect_forced_retain')，这条链路不应被gap-retry改动破坏"
        )


class TestReportIntegrity:
    """对应上次修复的P0截断bug——防止回归"""

    def test_report_not_truncated(self, mock_llm_always_relevant):
        fixture = load_fixture("eu_powerbank")
        state = _run_validate_reflect(fixture)
        state["regulation_category_map"] = fixture.get("regulation_category_map", {})

        # mock报告生成的LLM调用，固定返回一段正常闭合的文本+finish_reason="stop"
        def _fake_ask_regpilot(*args, **kwargs):
            if kwargs.get("return_meta"):
                return "建议核实相关认证要求，完成后再行出口。", "stop"
            return "建议核实相关认证要求，完成后再行出口。"

        with patch.object(node_report, "ask_regpilot", _fake_ask_regpilot):
            state = node_report.node_report(state)

        assert state.get("report_truncated") is False, (
            "报告生成被标记为截断，检查 node_report.py 的 max_tokens 爬升重试逻辑"
        )


class TestAnchorSourceBypassesLLM:
    """
    对应 node_validate.py 第1081-1115行的锚点短路分支（2026-07-09新增，
    IEC 62368-1 案例排查后落地）。锁定的行为：is_anchor_source=True 的条目
    不应该触发任何真实/模拟的 ask_regpilot 调用——因为这类条目的 snippet
    是人工核实备注文字，不是法规正文，语义相关性打分对它没有意义。

    不测具体分值（confidence=85.0这类数字以后可能会调），只测"LLM完全没被调用"
    这一个行为不变量，这样以后调分值不会误伤这条测试。
    """

    def test_anchor_source_skips_llm_call(self, monkeypatch):
        call_count = {"n": 0}

        def _fail_if_called(*args, **kwargs):
            call_count["n"] += 1
            if kwargs.get("return_meta"):
                return "1", "stop"
            return "1"

        monkeypatch.setattr(node_validate, "ask_regpilot", _fail_if_called)

        anchor_item = make_raw_item(
            name="IEC 62368-1",
            regulation_id="IEC_62368_1",
            source_url="https://webstore.iec.ch/publication/27412",
            domain="webstore.iec.ch",
            snippet="IEC官方Webstore出版物页面（Publication 27412）。（人工核实锚点，最后验证日期：2026-07-04）",
            is_official=True,
            is_anchor_source=True,
            authority_level="S",
            authority_score=100.0,
        )

        state = {
            "target_market": "欧盟",
            "product_category": "充电宝",
            "regulation_list": [],
            "plan_metadata": {},
            "regulation_category_map": {},
            "identified_regulations": [anchor_item],
            "identify_log": [],
        }
        result_state = node_validate.node_validate(state)

        assert call_count["n"] == 0, (
            f"is_anchor_source=True 的条目触发了 {call_count['n']} 次 ask_regpilot 调用，"
            f"锚点短路分支未生效或被绕过"
        )

        validated = result_state["validated_regulations"]
        assert len(validated) == 1
        item = validated[0]
        assert item["is_anchor_source"] is True
        assert item["score_detail"]["relevance_status"] == "rule_skip"
        assert item["score_detail"]["level_status"] == "rule_skip"
        # 设计不变量（见 Reporting统计技术文档 §7 排查记录）：is_anchor_source=True
        # 的条目在这条硬性前置短路分支里 status 恒为 attention，不经过任何
        # 评分即被硬编码赋值，不可能是 expired。此前只在代码走查中确认，
        # 未被测试兜底，这里补上防止未来改动悄悄破坏它。
        assert item["status"] == "attention", (
            f"is_anchor_source=True 的条目 status={item['status']!r}，"
            f"违反'锚点条目 status 恒为 attention'的设计不变量"
        )


class TestPageChromeDetection:
    """
    对应 node_reflect.py 第162-188行的 _looks_like_page_chrome()
    （2026-07-09新增，EMC 2014/30 案例排查后落地）。分两头测：
    垃圾内容要被识别，正常法条文本不能被误伤——只测一头容易把关键词表
    写过宽，把真实法规正文也当成垃圾回退掉。
    """

    def test_detects_eur_lex_cookie_banner(self):
        junk = (
            "![European Union flag](./../../../../../revamp/components/"
            "vendor/ec/eu-preset-v4.1.1/images/logo/condensed-version/"
            "positive/logo-eu--en.svg)\n\n##### Choose the experimental "
            "features you want to try\n\nDo you want to help improving EUR-Lex?"
        )
        assert node_reflect._looks_like_page_chrome(junk) is True

    def test_detects_empty_content(self):
        assert node_reflect._looks_like_page_chrome("") is True

    def test_does_not_flag_real_legal_text(self):
        real_text = (
            "GENERAL PROVISIONS\n\nArticle 1\n\nSubject matter and scope\n\n"
            "The purpose of this Directive is to ensure that electrical "
            "equipment on the market fulfils the requirements providing "
            "for a high level of protection of health and safety of persons "
            "and of domestic animals and property, while guaranteeing the "
            "functioning of the internal market."
        )
        assert node_reflect._looks_like_page_chrome(real_text) is False

    def test_reflect_one_item_falls_back_to_content_when_raw_content_is_junk(
        self, monkeypatch
    ):
        """
        端到端验证短路生效：raw_content 是垃圾、content 是干净摘要时，
        reflect_one_item() 最终产出的候选 snippet 应该是 content，不是
        raw_content。

        mock掉 ask_regpilot（隔离LLM判分本身的不确定性）和
        get_authority_level（强制为 "S"，避免真实域名分类逻辑的不确定性
        让候选在 allowed_levels 过滤那步被意外丢弃，跟这条测试要验证的
        snippet选取逻辑无关，不应该成为测试是否通过的变量）。
        """
        def _fake_ask_regpilot(*args, **kwargs):
            if kwargs.get("return_meta"):
                return "1", "stop"
            return "1"

        monkeypatch.setattr(node_validate, "ask_regpilot", _fake_ask_regpilot)
        monkeypatch.setattr(node_reflect, "get_authority_level", lambda domain: "S")

        class _FakeTavilyClient:
            def search(self, *args, **kwargs):
                return {
                    "results": [{
                        "title": "Directive - 2014/30 - EN - EUR-Lex",
                        "url": "https://eur-lex.europa.eu/eli/dir/2014/30/oj/eng",
                        "raw_content": (
                            "![European Union flag](.../logo-eu--en.svg)\n\n"
                            "##### Choose the experimental features you want to try"
                        ),
                        "content": (
                            "Directive 2014/30/EU applies to all electrical "
                            "and electronic equipment liable to cause "
                            "electromagnetic disturbance."
                        ),
                    }]
                }

        original_item = make_raw_item(
            name="Directive - 2014/30 - EN - EUR-Lex",
            regulation_id="EMC_2014_30",
        )

        result = node_reflect.reflect_one_item(
            client=_FakeTavilyClient(),
            item=original_item,
            official_sources=[],
            product_category="充电宝",
            target_market="欧盟",
           include_domains=[],
            regulation_list=[],
            is_planned=True,   # 核心法规兜底路径，对应EMC这类被身份保护覆盖的场景
        )

        assert len(result) == 1, f"预期返回1条候选，实际返回{len(result)}条"
        snippet = result[0].get("snippet", "").lower()
        assert "experimental features" not in snippet, (
            "raw_content 是页面骨架时未回退到 content，垃圾文本仍被当作snippet使用"
        )
        assert "electromagnetic disturbance" in snippet


class TestScoreRelevanceFastFullRouting:
    """
    对应 score_relevance() 的 fast/full 双档路由（第799-816行文档化的机制，
    此前无任何测试覆盖）。

    路由判据（第830-832行）：
        use_fast_tier = (not title_prefilter_passed) and (not has_regulation_id)

    4种组合穷尽覆盖，逐条锁定"调用了哪个 model"这个此前完全没有断言过的行为，
    而不是只测最终分数——分数两个通道用的都是同一套1/2/3/4量表，测分数测不出
    走错通道，必须直接断言 _ask_llm_choice 收到的 model 参数。

    不 mock ask_regpilot 本身返回值的业务含义（用固定返回"1"），因为这里要
    验证的是路由是否正确，不是相关性判断本身的正确性——那部分已由
    mock_llm_always_relevant 覆盖的其他测试负责。
    """

    def _capture_model_calls(self, monkeypatch, choice="1"):
        """
        通用 mock：记录每次 ask_regpilot 调用时收到的 model 参数，
        返回一个可供断言的调用记录列表。
        """
        calls = []

        def _fake_ask_regpilot(*args, **kwargs):
            calls.append({
                "model": kwargs.get("model"),
                "call_tag": kwargs.get("call_tag"),
            })
            if kwargs.get("return_meta"):
                return choice, "stop"
            return choice

        monkeypatch.setattr(node_validate, "ask_regpilot", _fake_ask_regpilot)
        return calls

    def test_title_fail_no_id_uses_fast_tier(self, monkeypatch):
        """
        组合1（唯一触发fast的组合）：title_prefilter_passed=False + regulation_id空
        → 应且仅应调用一次 deepseek-v4-flash，不应升级到 full。
        """
        calls = self._capture_model_calls(monkeypatch, choice="1")
        item = make_raw_item(
            name="Some Unrelated Page Title",
            snippet="不含品类关键词的摘要文本",
            authority_level="A",
            title_prefilter_passed=False,
            regulation_id=None,
        )

        score, desc, status = node_validate.score_relevance(
            item, product_category="充电宝", target_market="欧盟",
        )

        assert len(calls) == 1, f"预期恰好1次LLM调用，实际{len(calls)}次：{calls}"
        assert calls[0]["model"] == node_validate.MODEL_FAST
        assert calls[0]["call_tag"] == "relevance_fast"
        assert status == "ok"
        assert "fast通道" in desc

    def test_title_fail_with_id_uses_full_tier(self, monkeypatch):
        """
        组合2：title_prefilter_passed=False + regulation_id非空
        → 强身份信号覆盖弱粗筛信号，应直接走 full（deepseek-v4-pro），
        不经过fast通道（即不应出现"升级后full通道"字样）。
        """
        calls = self._capture_model_calls(monkeypatch, choice="1")
        item = make_raw_item(
            name="Some Unrelated Page Title",
            snippet="不含品类关键词的摘要文本",
            authority_level="A",
            title_prefilter_passed=False,
            regulation_id="EMC_2014_30",
        )

        score, desc, status = node_validate.score_relevance(
            item, product_category="充电宝", target_market="欧盟",
        )

        assert len(calls) == 1, f"预期恰好1次LLM调用，实际{len(calls)}次：{calls}"
        assert calls[0]["model"] == node_validate.MODEL_FULL
        assert calls[0]["call_tag"] == "relevance_full"
        assert status == "ok"
        assert "升级后full通道" not in desc, "已确认身份的条目不应经过fast通道再升级，应直接进full"

    def test_title_pass_no_id_uses_full_tier(self, monkeypatch):
        """
        组合3：title_prefilter_passed=True + regulation_id空
        → 粗筛已通过，没有必要省成本，走 full。
        """
        calls = self._capture_model_calls(monkeypatch, choice="1")
        item = make_raw_item(
            name="EU Radio Equipment Directive relevant page",
            snippet="包含品类关键词的摘要文本",
            authority_level="A",
            title_prefilter_passed=True,
            regulation_id=None,
        )

        score, desc, status = node_validate.score_relevance(
            item, product_category="充电宝", target_market="欧盟",
        )

        assert len(calls) == 1
        assert calls[0]["model"] == node_validate.MODEL_FULL
        assert calls[0]["call_tag"] == "relevance_full"
        assert status == "ok"

    def test_title_pass_with_id_uses_full_tier(self, monkeypatch):
        """
        组合4：title_prefilter_passed=True + regulation_id非空
        → 原有行为（此前所有S/A级条目的既有路径），走 full。
        """
        calls = self._capture_model_calls(monkeypatch, choice="1")
        item = make_raw_item(
            name="EU Radio Equipment Directive relevant page",
            snippet="包含品类关键词的摘要文本",
            authority_level="A",
            title_prefilter_passed=True,
            regulation_id="RED_2014_53",
        )

        score, desc, status = node_validate.score_relevance(
            item, product_category="充电宝", target_market="欧盟",
        )

        assert len(calls) == 1
        assert calls[0]["model"] == node_validate.MODEL_FULL
        assert calls[0]["call_tag"] == "relevance_full"
        assert status == "ok"

    def test_fast_tier_parse_failure_upgrades_to_full(self, monkeypatch):
        """
        第856-857行：fast通道解析失败（LLM未返回合法1/2/3/4）时，
        不返回兜底值，而是"落入"下方full通道逻辑重新评估——这条路径此前
        完全没有测试触达过。

        用一个"fast通道两次尝试都返回非法字符，full通道返回合法字符"的mock
        模拟：fast通道1次重试（max_retries=1，共2次尝试）都失败后，
        再进入full通道成功。
        """
        calls = []

        def _fake_ask_regpilot(*args, **kwargs):
            calls.append({"model": kwargs.get("model"), "call_tag": kwargs.get("call_tag")})
            if kwargs.get("call_tag") == "relevance_fast":
                choice = "X"  # 非法字符，触发解析失败
            else:
                choice = "1"
            if kwargs.get("return_meta"):
                return choice, "stop"
            return choice

        monkeypatch.setattr(node_validate, "ask_regpilot", _fake_ask_regpilot)

        item = make_raw_item(
            name="Some Unrelated Page Title",
            snippet="不含品类关键词的摘要文本",
            authority_level="A",
            title_prefilter_passed=False,
            regulation_id=None,
        )

        score, desc, status = node_validate.score_relevance(
            item, product_category="充电宝", target_market="欧盟",
        )

        fast_calls = [c for c in calls if c["call_tag"] == "relevance_fast"]
        full_calls = [c for c in calls if c["call_tag"] == "relevance_full"]

        assert len(fast_calls) == 2, (
            f"fast通道应重试1次（共2次尝试）后判定解析失败，实际{len(fast_calls)}次"
        )
        assert all(c["model"] == node_validate.MODEL_FAST for c in fast_calls)
        assert len(full_calls) == 1, f"fast通道失败后应恰好升级1次full通道，实际{len(full_calls)}次"
        assert full_calls[0]["model"] == node_validate.MODEL_FULL
        assert status == "ok"
        assert "升级后full通道" in desc, "升级路径的desc应显式标注，便于report/log区分"

    def test_both_tiers_parse_failure_returns_parse_failed(self, monkeypatch):
        """
        fast+full两通道均解析失败 → status必须是"parse_failed"，
        且返回兜底分30分，不能被下游误认为真实评估结果。
        """
        def _fake_ask_regpilot(*args, **kwargs):
            if kwargs.get("return_meta"):
                return "垃圾输出", "stop"
            return "垃圾输出"

        monkeypatch.setattr(node_validate, "ask_regpilot", _fake_ask_regpilot)

        item = make_raw_item(
            name="Some Unrelated Page Title",
            snippet="不含品类关键词的摘要文本",
            authority_level="A",
            title_prefilter_passed=False,
            regulation_id=None,
        )

        score, desc, status = node_validate.score_relevance(
            item, product_category="充电宝", target_market="欧盟",
        )

        assert status == "parse_failed"
        assert score == 30.0
        assert "fast+full两通道均异常" in desc


class TestFastTierNeverBypassesVeto:
    """
    对应方案确认阶段的架构一致性检查：验证fast通道不构成
    determine_status() 之外的隐性否决点。

    关键不变量：fast通道只在 has_regulation_id=False 时触发（见路由判据），
    而 determine_status() 里"relevance=0时降级attention而非expired"的保护
    只在 has_regulation_id=True 时生效——两个条件互斥，所以fast通道判定
    relevance=0 时必然落到"无身份保护"的分支，与full通道在同等身份状态下
    的行为完全一致。这条测试锁定这个互斥关系，防止未来有人往fast通道加
    身份相关逻辑时不小心破坏这个假设。
    """

    def test_fast_tier_relevance_zero_goes_expired_not_attention(self, monkeypatch):
        def _fake_ask_regpilot(*args, **kwargs):
            if kwargs.get("return_meta"):
                return "4", "stop"  # "4"="明确无关" → RELEVANCE_SCORE_MAP应映射为0分
            return "4"

        monkeypatch.setattr(node_validate, "ask_regpilot", _fake_ask_regpilot)

        item = make_raw_item(
            name="Some Unrelated Page Title",
            snippet="不含品类关键词的摘要文本",
            authority_level="A",
            title_prefilter_passed=False,
            regulation_id=None,   # fast通道触发条件之一：身份未确认
        )

        score, desc, status = node_validate.score_relevance(
            item, product_category="充电宝", target_market="欧盟",
        )

        assert score == 0.0, f"量表'4'（明确无关）应映射为0分，实际{score}"

        final_status = node_validate.determine_status(
            confidence=50.0, authority_level="A",
            relevance_score=score, level_score=80.0,
            has_regulation_id=False,   # fast通道触发时身份必为空，与上面item一致
        )
        assert final_status == "expired", (
            "fast通道判定relevance=0且无身份确认时，应直接expired，"
            "不应享受has_regulation_id=True才有的attention降级保护"
        )


# ══════════════════════════════════════════════════════════════════════
# 新增导入（node_plan/node_retrieve 测试覆盖，2026-07）
# ══════════════════════════════════════════════════════════════════════
from src import config_loader

node_plan_mod = importlib.import_module("src.nodes.node_plan")
node_retrieve_mod = importlib.import_module("src.nodes.node_retrieve")
# 优先级打分唯一权威模块（2026-07新增）：node_plan.py（单市场展示）与
# node_compare.py（跨市场对比）共用同一份定义，测试直接对权威模块断言，
# 不通过任一调用方转发访问——与 report_summary_utils_mod/llm_json_mod
# 的既有测试风格一致（详见下方 TestPriorityScoringDimensions 的改动说明）。
priority_scoring_mod = importlib.import_module("src.utils.priority_scoring")
# 走 importlib 而非 `import ... as` 的原因与文件顶部 node_validate/node_reflect/
# node_report 的既有说明完全一致：src/nodes/__init__.py 把这两个子模块名
# 重新绑定成函数引用，直接 import as 拿到的会是函数而非模块。

TEST_YAML_PATH = Path("tests/fixtures/markets_test.yaml")


# ══════════════════════════════════════════════════════════════════════
# 一、config_loader.get_regulation_query_coverage() / _is_covered_by_seed()
# ══════════════════════════════════════════════════════════════════════

class TestRegulationQueryCoverage:
    """
    覆盖方向C核心判断规则：编号优先于缩写词、同市场内共享token排除、
    seed覆盖判定的编号/缩写词两条路径。使用 markets_test.yaml 隔离，
    断言不依赖生产市场的具体法规数据。
    """

    @pytest.fixture(autouse=True)
    def _use_test_yaml(self, monkeypatch):
        monkeypatch.setattr(config_loader, "CONFIG_PATH", TEST_YAML_PATH)

    def test_number_token_only_uncovered(self):
        # REG_NUM_ONLY 的编号 2024/1234 未出现在 TESTMARKET_A 的 seed 里，
        # 应判定为未覆盖，即便法规名称本身与 seed 主题相关
        mc = config_loader.load_market_config("TESTMARKET_A")
        coverage = config_loader.get_regulation_query_coverage(mc)
        assert "TestMarket Regulation 2024/1234 official text" in coverage["uncovered_queries"]

    def test_acronym_only_fallback_uncovered(self):
        # REG_ACRONYM_ONLY 没有编号，退回缩写词 ABCD 判断；
        # seed 里没有 ABCD，应判定为未覆盖
        mc = config_loader.load_market_config("TESTMARKET_A")
        coverage = config_loader.get_regulation_query_coverage(mc)
        assert "TestMarket ABCD Directive official text" in coverage["uncovered_queries"]

    def test_shared_token_excluded_from_coverage(self):
        # REG_SHARED_TOKEN_1/2 共享缩写词 XYZW，该token owner_count=2，
        # 按规则应被排除出唯一token集合，两条法规都应判定为未覆盖
        # （不能因为某个共享token意外出现在seed里就误判"已覆盖"）
        mc = config_loader.load_market_config("TESTMARKET_A")
        coverage = config_loader.get_regulation_query_coverage(mc)
        assert "TestMarket XYZW Rule One official text" in coverage["uncovered_queries"]
        assert "TestMarket XYZW Rule Two official text" in coverage["uncovered_queries"]

    def test_seed_covered_regulation_skipped(self):
        # TESTMARKET_B 的 seed 故意包含编号 5566，REG_COVERED_BY_SEED
        # 应被判定为"已覆盖"，进入 skipped 而非 uncovered_queries
        mc = config_loader.load_market_config("TESTMARKET_B")
        coverage = config_loader.get_regulation_query_coverage(mc)
        skipped_queries = {s["search_query"] for s in coverage["skipped"]}
        assert "TestMarket B Regulation 5566 official text" in skipped_queries
        assert "TestMarket B Regulation 5566 official text" not in coverage["uncovered_queries"]
        # matched_token 应该是编号本身，不是别的
        matched = next(s for s in coverage["skipped"] if s["search_query"].startswith("TestMarket B"))
        assert matched["matched_token"] == "5566"


# ══════════════════════════════════════════════════════════════════════
# 二、node_plan._build_keyword_regulation_map()
# ══════════════════════════════════════════════════════════════════════

class TestKeywordRegulationMap:
    """
    覆盖身份标签源头传递机制：只覆盖专项搜索词，seed通用词不入表；
    已被seed覆盖、不生成专项词的法规也不应出现在映射表里。
    """

    @pytest.fixture(autouse=True)
    def _use_test_yaml(self, monkeypatch):
        monkeypatch.setattr(config_loader, "CONFIG_PATH", TEST_YAML_PATH)

    def test_only_covers_regulation_queries_not_seed(self):
        mc = config_loader.load_market_config("TESTMARKET_A")
        regulation_dicts = config_loader.get_regulation_dicts(mc)
        coverage = config_loader.get_regulation_query_coverage(mc)
        kw_map = node_plan_mod._build_keyword_regulation_map(
            regulation_dicts, coverage["uncovered_queries"]
        )

        for seed_q in mc.get("seed_queries", []):
            assert seed_q not in kw_map, "seed通用词不应进入keyword_regulation_map"

        assert kw_map.get("TestMarket Regulation 2024/1234 official text") == "REG_NUM_ONLY"

    def test_covered_regulation_not_in_map(self):
        # REG_COVERED_BY_SEED 已被判定为"覆盖"，不生成专项词，
        # 因此不应该出现在 keyword_regulation_map 里
        mc = config_loader.load_market_config("TESTMARKET_B")
        regulation_dicts = config_loader.get_regulation_dicts(mc)
        coverage = config_loader.get_regulation_query_coverage(mc)
        kw_map = node_plan_mod._build_keyword_regulation_map(
            regulation_dicts, coverage["uncovered_queries"]
        )
        assert "TestMarket B Regulation 5566 official text" not in kw_map


# ══════════════════════════════════════════════════════════════════════
# 三、node_plan() 的确定性优先级打分（2026-07 替换原 LLM 排序机制）
# ══════════════════════════════════════════════════════════════════════
# 原 ENABLE_PLAN_LLM_ANALYSIS 开关与对应的 LLM 排序调用（PLAN_PROMPT_TEMPLATE
# 任务2）已被整体移除，原因：
#   1. 该调用产出的 priority_analysis 从未被 node_report.py 消费
#      （《检索与规划架构技术文档》§2.4 记录的技术债），是一次纯粹烧钱
#      不产生任何下游效果的调用。
#   2. 其设计思路（"让LLM直接判断哪条法规更该优先处理"）与项目在
#      node_compare.py 里确立的跨市场优先级排序框架原则直接冲突——那边
#      明确否决了"LLM给优先级印象分"的方案，坚持排序必须由确定性加权
#      公式产生，LLM 只能包装文案、不参与排序数字本身的产生。
# 现状：node_plan.py 改用 src/utils/priority_scoring.py 的共享打分函数
# （score_regulation_priority() / build_priority_note()），与 node_compare.py
# 跨市场排序共用同一份定义，全程不调用 LLM。原 TestNodePlanLLMSwitch 三个
# 场景（开关开/关/LLM解析失败降级）随机制移除一并作废，替换为下方
# TestNodePlanPriorityScoring。

class TestNodePlanPriorityScoring:
    """
    覆盖 node_plan.py::_apply_priority_scoring()（经 node_plan() 主函数
    间接触发）：打分结果与共享模块一致、排序方向正确、字段完整写入，
    以及"node_plan 已完全不持有 LLM 调用能力"这条回归锁（防止未来有人
    在不知情的情况下把 LLM 排序悄悄加回来）。
    """

    @pytest.fixture(autouse=True)
    def _use_test_yaml(self, monkeypatch):
        monkeypatch.setattr(config_loader, "CONFIG_PATH", TEST_YAML_PATH)

    def _base_state(self, **overrides):
        state = {"target_market": "TESTMARKET_A", "product_category": "test_category"}
        state.update(overrides)
        return state

    def test_node_plan_no_longer_references_llm_client(self):
        # 回归锁：node_plan.py 不应再持有 ask_regpilot 引用——原LLM优先级
        # 排序调用已被移除，改用确定性打分。如果这条断言失败，说明代码里
        # 又重新引入了对 ask_regpilot 的依赖，需要先确认这是不是有意为之
        # 的新功能，而不是简单删掉这条测试放行。
        assert not hasattr(node_plan_mod, "ask_regpilot"), (
            "node_plan.py 不应再持有 ask_regpilot 引用（原LLM排序调用已移除，"
            "见 src/utils/priority_scoring.py 的确定性替代方案）"
        )

    def test_enable_plan_llm_analysis_switch_fully_retired(self):
        # 回归锁：开关本身也应已退休，不是只是被设为False——如果这个属性
        # 还存在，说明清理不彻底，可能残留了只在开关关闭时才生效的死代码分支
        assert not hasattr(node_plan_mod, "ENABLE_PLAN_LLM_ANALYSIS")

    def test_regulation_list_sorted_descending_by_priority_score(self):
        result = node_plan_mod.node_plan(self._base_state())
        scores = [r["priority_score"] for r in result["regulation_list"]]
        assert scores == sorted(scores, reverse=True)

    def test_priority_score_and_note_attached_to_every_item(self):
        result = node_plan_mod.node_plan(self._base_state())
        assert result["regulation_list"], "测试yaml应至少产出一条法规，否则本测试断言不到任何东西"
        for reg in result["regulation_list"]:
            assert isinstance(reg["priority_score"], float)
            assert isinstance(reg["priority_note"], str) and reg["priority_note"]

    def test_priority_score_matches_shared_scoring_module(self):
        # 回归锁：node_plan 打的分必须与 src/utils/priority_scoring.py 的
        # 公式逐一对得上（同一条法规、同一市场tier，不传sales_mode/
        # sales_scale）——防止 node_plan.py 未来悄悄发展出一套自己的打分
        # 逻辑，与 node_compare.py 跨市场排序各自漂移，重新退回"两套互不
        # 相干的优先级机制"这个已经清理过的问题状态。
        result = node_plan_mod.node_plan(self._base_state())
        mc = config_loader.load_market_config("TESTMARKET_A")
        tier = mc.get("tier", 1)
        for reg in result["regulation_list"]:
            expected_score, _dims = priority_scoring_mod.score_regulation_priority(
                reg_status=reg.get("status"),
                effective_date=reg.get("effective_date"),
                market_tier=tier,
            )
            assert reg["priority_score"] == expected_score

    def test_sales_context_from_state_changes_scores(self):
        # sales_mode/sales_scale 读取同一套 State key（与 node_compare.py::
        # node_compare() 一致），补上这两个信号后至少应有部分法规分数发生
        # 变化——验证 node_plan 确实把它们传给了共享打分函数，不是读了却
        # 没用上。
        result_without = node_plan_mod.node_plan(self._base_state())
        result_with = node_plan_mod.node_plan(
            self._base_state(sales_mode="amazon_fba", sales_scale="established_large")
        )
        scores_without = {r["id"]: r["priority_score"] for r in result_without["regulation_list"]}
        scores_with = {r["id"]: r["priority_score"] for r in result_with["regulation_list"]}
        assert scores_without != scores_with


class TestNodePlanDisputedThresholdFilter:
    """
    对应 node_plan.py 新增的 disputed_threshold 二次过滤（在 applies_when
    过滤结果之上）。三态穷尽覆盖：not_applies 从 regulation_list 中排除，
    applies 保留且记入 confirmed 列表（不改变"适用"身份，不从 applicable_regs
    挪走），unconfirmed（即 disputed_threshold_judgments 里完全没有该法规
    的记录）不受任何影响，两个新列表都不出现。

    直接在 state 里注入 disputed_threshold_judgments，不依赖 markets_test.yaml
    补充配置——node_plan.py 只按 regulation_id 匹配 applicable_regs，不关心
    这个判断本身是怎么产生的（那是 node_attribute_gateway 的职责，见
    TestNodeAttributeGateway），因此可以直接用 TESTMARKET_A 已有的任意
    法规 id 构造断言。
    """

    @pytest.fixture(autouse=True)
    def _use_test_yaml(self, monkeypatch):
        monkeypatch.setattr(config_loader, "CONFIG_PATH", TEST_YAML_PATH)

    def _base_state(self, disputed_threshold_judgments=None):
        return {
            "target_market": "TESTMARKET_A",
            "product_category": "test_category",
            "disputed_threshold_judgments": disputed_threshold_judgments or {},
        }

    def test_not_applies_excludes_regulation_from_list(self):
        judgments = {
            "REG_NUM_ONLY": {"outcome": "not_applies", "attribute": "voltage_v",
                              "user_value": 5, "boundary": [75], "applies": False, "note": "测试"},
        }
        result = node_plan_mod.node_plan(self._base_state(judgments))

        result_ids = [r["id"] for r in result["regulation_list"]]
        assert "REG_NUM_ONLY" not in result_ids

        excluded = result["plan_metadata"]["disputed_threshold_excluded_regulations"]
        assert len(excluded) == 1
        assert excluded[0]["id"] == "REG_NUM_ONLY"
        assert excluded[0]["threshold_judgment"] == judgments["REG_NUM_ONLY"]

    def test_applies_keeps_regulation_and_records_confirmed(self):
        judgments = {
            "REG_ACRONYM_ONLY": {"outcome": "applies", "attribute": "voltage_v",
                                  "user_value": 80, "boundary": [75], "applies": True, "note": "测试"},
        }
        result = node_plan_mod.node_plan(self._base_state(judgments))

        result_ids = [r["id"] for r in result["regulation_list"]]
        assert "REG_ACRONYM_ONLY" in result_ids  # ← applies不改变适用身份，仍在清单里

        confirmed = result["plan_metadata"]["disputed_threshold_confirmed_regulations"]
        assert len(confirmed) == 1
        assert confirmed[0]["id"] == "REG_ACRONYM_ONLY"
        assert confirmed[0]["threshold_judgment"] == judgments["REG_ACRONYM_ONLY"]

        # confirmed不应同时出现在excluded列表里
        assert result["plan_metadata"]["disputed_threshold_excluded_regulations"] == []

    def test_unconfirmed_untouched_not_in_either_new_list(self):
        # REG_SHARED_TOKEN_1 完全不在 disputed_threshold_judgments 里——
        # 对应 outcome=="unconfirmed" 在 node_plan 视角下的等价形态：
        # 不产生排除/确认记录，法规维持原样，两个新列表都不提及它
        result = node_plan_mod.node_plan(self._base_state({}))

        result_ids = [r["id"] for r in result["regulation_list"]]
        assert "REG_SHARED_TOKEN_1" in result_ids
        assert result["plan_metadata"]["disputed_threshold_excluded_regulations"] == []
        assert result["plan_metadata"]["disputed_threshold_confirmed_regulations"] == []


# ══════════════════════════════════════════════════════════════════════
# 三.5、config_loader.filter_regulations_by_attributes() / resolve_product_attributes()
# ══════════════════════════════════════════════════════════════════════
# 覆盖产品属性驱动过滤的两层判断：filter_regulations_by_attributes()（含内部
# _attribute_condition_matches() 三种条件结构：list-OR / {"attr","equals"} /
# {"any"}/{"all"}，未知结构保守放行）是纯函数判定；resolve_product_attributes()
# 是"品类默认属性 + 用户显式属性"合并与来源标记。两者与
# TestNodePlanDisputedThresholdFilter 覆盖的 disputed_threshold 二次过滤是
# 完全独立的两层（见 markets.yaml PRODUCT_ATTRIBUTE_SCHEMA 注释），不要混淆：
# applies_when 是二元闸门，disputed_threshold 是三态判断，两套判定函数刻意不合并。

class TestFilterRegulationsByAttributes:
    """
    纯函数测试，不依赖 markets_test.yaml / monkeypatch CONFIG_PATH——
    filter_regulations_by_attributes() 直接接收 regulation_dicts 字面量
    + product_attributes 字典，不读取任何配置文件。
    """

    def test_missing_applies_when_key_is_unconditional(self):
        regs = [{"id": "R1"}]
        applicable, excluded = config_loader.filter_regulations_by_attributes(regs, {})
        assert [r["id"] for r in applicable] == ["R1"]
        assert excluded == []

    def test_empty_applies_when_is_unconditional(self):
        # applies_when: [] 与"缺失"同等对待（filter函数用 `if not condition`
        # 判断，空列表和 None 都是 falsy），不会误判为"零选项永远不满足"
        regs = [{"id": "R1", "applies_when": []}]
        applicable, _ = config_loader.filter_regulations_by_attributes(regs, {})
        assert [r["id"] for r in applicable] == ["R1"]

    def test_single_attribute_list_condition_satisfied(self):
        regs = [{"id": "R1", "applies_when": ["has_wireless_charging"]}]
        applicable, _ = config_loader.filter_regulations_by_attributes(
            regs, {"has_wireless_charging": True}
        )
        assert [r["id"] for r in applicable] == ["R1"]

    def test_single_attribute_list_condition_not_satisfied(self):
        regs = [{"id": "R1", "applies_when": ["has_wireless_charging"]}]
        _, excluded = config_loader.filter_regulations_by_attributes(
            regs, {"has_wireless_charging": False}
        )
        assert [r["id"] for r in excluded] == ["R1"]

    def test_missing_attribute_key_treated_as_falsy_for_list_condition(self):
        # product_attributes 里完全没有这个key（不是显式False），.get()返回
        # None，list条件下与显式False同样判否——这条只锁定"list-OR"这一种
        # 条件结构下两者行为一致，不代表系统整体不区分缺失与显式False
        # （见下一条测试的对比）
        regs = [{"id": "R1", "applies_when": ["has_wireless_charging"]}]
        _, excluded = config_loader.filter_regulations_by_attributes(regs, {})
        assert [r["id"] for r in excluded] == ["R1"]

    def test_equals_condition_distinguishes_missing_from_explicit_false(self):
        # 这是"属性缺失 vs 显式False"真正产生行为差异的场景：equals条件做的
        # 是 == 比较而非 bool() 判断。显式 has_battery=False 与 equals:False
        # 匹配（用户明确说没有电池）；完全没提供该属性时 .get() 返回 None，
        # None != False，判不满足——"用户明确说没有"和"没提供信息"必须区分
        regs = [{"id": "R1", "applies_when": {"attr": "has_battery", "equals": False}}]

        applicable, _ = config_loader.filter_regulations_by_attributes(
            regs, {"has_battery": False}
        )
        assert [r["id"] for r in applicable] == ["R1"], "显式False应匹配equals:False条件"

        _, excluded = config_loader.filter_regulations_by_attributes(regs, {})
        assert [r["id"] for r in excluded] == ["R1"], "属性缺失不应被当作等同于显式False"

    def test_equals_condition_enum_match(self):
        regs = [{
            "id": "R1",
            "applies_when": {"attr": "battery_capacity_tier", "equals": "over_100wh"},
        }]
        applicable, _ = config_loader.filter_regulations_by_attributes(
            regs, {"battery_capacity_tier": "over_100wh"}
        )
        assert [r["id"] for r in applicable] == ["R1"]

        _, excluded = config_loader.filter_regulations_by_attributes(
            regs, {"battery_capacity_tier": "under_100wh"}
        )
        assert [r["id"] for r in excluded] == ["R1"]

    def test_any_condition_or_semantics(self):
        regs = [{"id": "R1", "applies_when": {"any": ["has_bluetooth", "has_wifi"]}}]
        applicable, _ = config_loader.filter_regulations_by_attributes(
            regs, {"has_bluetooth": False, "has_wifi": True}
        )
        assert [r["id"] for r in applicable] == ["R1"]

        _, excluded = config_loader.filter_regulations_by_attributes(
            regs, {"has_bluetooth": False, "has_wifi": False}
        )
        assert [r["id"] for r in excluded] == ["R1"]

    def test_all_condition_and_semantics(self):
        regs = [{
            "id": "R1",
            "applies_when": {"all": ["has_battery", "has_wireless_charging"]},
        }]
        applicable, _ = config_loader.filter_regulations_by_attributes(
            regs, {"has_battery": True, "has_wireless_charging": True}
        )
        assert [r["id"] for r in applicable] == ["R1"]

        # 只满足其中一个属性 → all() 判否
        _, excluded = config_loader.filter_regulations_by_attributes(
            regs, {"has_battery": True, "has_wireless_charging": False}
        )
        assert [r["id"] for r in excluded] == ["R1"]

    def test_unrecognized_dict_structure_conservatively_included(self):
        # 条件结构不含 attr/any/all 任一已知key → 保守放行（True），
        # 不因yaml配置结构错误静默排除一条真实法规
        regs = [{"id": "R1", "applies_when": {"unexpected_key": "value"}}]
        applicable, excluded = config_loader.filter_regulations_by_attributes(regs, {})
        assert [r["id"] for r in applicable] == ["R1"]
        assert excluded == []

    def test_non_list_non_dict_condition_conservatively_included(self):
        # applies_when 被误写成字符串等非法结构（非list非dict）→ 同样保守放行
        regs = [{"id": "R1", "applies_when": "weird_string"}]
        applicable, _ = config_loader.filter_regulations_by_attributes(regs, {})
        assert [r["id"] for r in applicable] == ["R1"]

    def test_mixed_regulations_partition_preserves_order(self):
        regs = [
            {"id": "R1"},
            {"id": "R2", "applies_when": ["has_wireless_charging"]},
            {"id": "R3", "applies_when": {"all": ["has_battery", "has_wireless_charging"]}},
            {"id": "R4", "applies_when": {"attr": "battery_capacity_tier", "equals": "over_100wh"}},
        ]
        attrs = {
            "has_wireless_charging": True,
            "has_battery": True,
            "battery_capacity_tier": "under_100wh",
        }
        applicable, excluded = config_loader.filter_regulations_by_attributes(regs, attrs)
        assert [r["id"] for r in applicable] == ["R1", "R2", "R3"]
        assert [r["id"] for r in excluded] == ["R4"]


class TestResolveProductAttributes:
    """
    覆盖 resolve_product_attributes() 的品类默认值兜底路径。刻意不
    monkeypatch CONFIG_PATH（不用 markets_test.yaml）——CATEGORY_DEFAULT_
    ATTRIBUTES 目前只对生产配置里的 "portable power bank" 有真实数据，
    这是 markets.yaml 本身登记的稳定 schema 数据（非10个市场法规内容那种
    易变数据），与 6.7 节 TestNodeAttributeGateway 对 LVD_2014_35 沿用生产
    配置的理由一致，不额外在测试yaml里重复维护一份。
    """

    def test_category_default_used_when_no_user_input(self):
        final, source = config_loader.resolve_product_attributes("portable power bank", None)
        assert final == {
            "has_battery": True,
            "battery_capacity_tier": "under_100wh",
            "has_wireless_charging": False,
        }
        assert all(v == "category_default" for v in source.values())

    def test_user_specified_overrides_category_default(self):
        final, source = config_loader.resolve_product_attributes(
            "portable power bank", {"has_wireless_charging": True}
        )
        assert final["has_wireless_charging"] is True
        assert source["has_wireless_charging"] == "user_specified"
        # 未被用户提及的属性仍保留品类默认值+对应来源标记
        assert final["has_battery"] is True
        assert source["has_battery"] == "category_default"

    def test_user_specified_attribute_outside_defaults_is_added(self):
        # 品类默认值里没有 has_bluetooth（充电宝当前regulations未引用），
        # 用户显式提供后应正常并入 final，不因"不在默认表里"被丢弃
        final, source = config_loader.resolve_product_attributes(
            "portable power bank", {"has_bluetooth": True}
        )
        assert final["has_bluetooth"] is True
        assert source["has_bluetooth"] == "user_specified"
        assert final["has_battery"] is True  # 默认值仍在

    def test_user_provided_none_value_ignored(self):
        # v is None → continue：用户"显式传None"不等于"显式覆盖"，
        # 应保留品类默认值，来源标记也不应被错误改写为user_specified
        final, source = config_loader.resolve_product_attributes(
            "portable power bank", {"has_wireless_charging": None}
        )
        assert final["has_wireless_charging"] is False
        assert source["has_wireless_charging"] == "category_default"

    def test_category_without_registered_defaults_returns_empty_defaults(self):
        # "earphone" 是 CATEGORY_REGISTRY 里的合法canonical，但
        # CATEGORY_DEFAULT_ATTRIBUTES 尚未登记（markets.yaml中注释占位），
        # 应诚实返回空默认值，不报错、不臆造
        final, source = config_loader.resolve_product_attributes(
            "earphone", {"has_bluetooth": True}
        )
        assert final == {"has_bluetooth": True}
        assert source == {"has_bluetooth": "user_specified"}

    def test_category_alias_resolved_before_default_lookup(self):
        # "移动电源" 是 portable power bank 的已注册别名，应先归一化为
        # canonical 再查默认值表，而不是原样当作 canonical 查表落空
        final, _source = config_loader.resolve_product_attributes("移动电源", None)
        assert final.get("has_battery") is True

    def test_unrecognized_category_input_falls_back_gracefully(self):
        # resolve_category_alias() 查不到时，函数按设计原样把输入当canonical
        # 尝试查表——查不到就是空字典，不抛异常
        final, source = config_loader.resolve_product_attributes(
            "this-is-not-a-real-category", {"has_battery": True}
        )
        assert final == {"has_battery": True}
        assert source == {"has_battery": "user_specified"}


# ══════════════════════════════════════════════════════════════════════
# 四、node_retrieve.clean_title() / parse_celex()
# ══════════════════════════════════════════════════════════════════════

class TestTitleCleaning:
    """覆盖四种标题噪音情况 + CELEX解析，纯函数测试，无外部依赖。"""

    def test_empty_title_falls_back_to_url_path(self):
        result = node_retrieve_mod.clean_title("", "https://gov.testa/topics/battery-rules_en")
        assert "battery" in result.lower()

    def test_xml_filename_eurlex_uses_celex(self):
        url = "https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX%3A32012L0019"
        result = node_retrieve_mod.clean_title("L_2012197EN.01003801.xml", url)
        assert result == "Directive 2012/19/EU"

    def test_xml_filename_non_eurlex_falls_back_to_path(self):
        result = node_retrieve_mod.clean_title(
            "somefile.xml", "https://gov.testa/docs/battery-safety-notice"
        )
        assert "battery" in result.lower()

    def test_pdf_prefix_with_metadata_pattern_falls_back(self):
        result = node_retrieve_mod.clean_title(
            "[PDF] Brussels, 9.4.2019", "https://gov.testa/topics/battery-directive"
        )
        assert "battery" in result.lower()

    def test_pdf_prefix_with_meaningful_content_keeps_stripped_text(self):
        result = node_retrieve_mod.clean_title(
            "[PDF] A Notification under Article 12 of the Directive",
            "https://gov.testa/notice/123",
        )
        assert result == "A Notification under Article 12 of the Directive"

    def test_normal_title_returned_as_is(self):
        result = node_retrieve_mod.clean_title(
            "  Battery Safety Regulation 2024  ", "https://gov.testa/x"
        )
        assert result == "Battery Safety Regulation 2024"


# ══════════════════════════════════════════════════════════════════════
# 四.5、node_retrieve.extract_regulation_number()
# ══════════════════════════════════════════════════════════════════════
# 覆盖 REGULATION_NUMBER_RULES 规则表的全部14条法域格式（EU_CELEX /
# EU_UK_SLASH / EC_NUMBER_YEAR / US_CFR / BR_NUMERO_ANO / SA_SASO / IN_IS /
# ABNT_NBR / IEC / ISO / JP_JIS / KR_KS / AU_AS_NZS / TH_TIS），每种至少一个
# 正例；并锁定2026-07-10顺序修复的不变量（复合格式必须优先于通用IEC规则，
# 否则市场专属标准引用会被误并进全球通用IEC条目）以及2026-07-08 OJ公报
# 流水号剔除（corrigendum标题误判bug）的端到端回归。

class TestExtractRegulationNumber:
    """纯函数测试，无外部依赖。"""

    # ── 正例：每种法域格式至少一条 ──

    def test_eu_celex_original(self):
        assert node_retrieve_mod.extract_regulation_number("32012L0019") == "2012/19"

    def test_eu_celex_consolidated(self):
        assert node_retrieve_mod.extract_regulation_number("02023R1542") == "2023/1542"

    def test_eu_celex_and_slash_normalize_to_same_key(self):
        # 同一部法规，CELEX编号写法和斜杠写法必须归一化到同一个key，
        # 这是去重能否合并的前提
        celex = node_retrieve_mod.extract_regulation_number("02023R1542-20240818")
        slash = node_retrieve_mod.extract_regulation_number("Battery Regulation (EU) 2023/1542")
        assert celex == slash == "2023/1542"

    def test_eu_uk_slash(self):
        assert node_retrieve_mod.extract_regulation_number(
            "UK Radio Equipment Regulations 2017 SI 2017/1206"
        ) == "2017/1206"

    def test_ec_number_year_reversed_order_with_ec_prefix(self):
        assert node_retrieve_mod.extract_regulation_number(
            "REACH (EC) No 1907/2006"
        ) == "2006/1907"

    def test_ec_number_year_without_ec_prefix(self):
        assert node_retrieve_mod.extract_regulation_number("EC No. 1223/2009") == "2009/1223"

    def test_us_cfr_dotted(self):
        assert node_retrieve_mod.extract_regulation_number("16 C.F.R. Part 1500") == "US-16CFR1500"

    def test_us_cfr_plain(self):
        assert node_retrieve_mod.extract_regulation_number("FCC 47 CFR Part 15") == "US-47CFR15"

    def test_br_numero_ano(self):
        assert node_retrieve_mod.extract_regulation_number("Resolução nº 242/2000") == "BR-2000/242"

    def test_br_numero_ano_alt_symbol(self):
        assert node_retrieve_mod.extract_regulation_number(
            "ANATEL Resolução n° 780/2025"
        ) == "BR-2025/780"

    def test_sa_saso_plain(self):
        assert node_retrieve_mod.extract_regulation_number("SASO 2162") == "SASO-2162"

    def test_sa_saso_case_insensitive(self):
        assert node_retrieve_mod.extract_regulation_number("saso 2162") == "SASO-2162"

    def test_in_is_plain(self):
        assert node_retrieve_mod.extract_regulation_number("IS 16046") == "IS-16046"

    def test_abnt_nbr(self):
        assert node_retrieve_mod.extract_regulation_number("ABNT NBR IEC 62133") == "ABNT-62133"

    def test_iec_with_dash_suffix(self):
        assert node_retrieve_mod.extract_regulation_number("IEC 62133-2") == "IEC-62133-2"

    def test_iec_without_dash_suffix(self):
        assert node_retrieve_mod.extract_regulation_number("IEC 62368-1") == "IEC-62368-1"

    def test_iec_dash_and_no_dash_do_not_merge(self):
        # -1（便携式）与-2（固定式）是两个独立标准，归一化结果必须不同
        base = node_retrieve_mod.extract_regulation_number("IEC 62133")
        with_suffix = node_retrieve_mod.extract_regulation_number("IEC 62133-2")
        assert base == "IEC-62133"
        assert with_suffix == "IEC-62133-2"
        assert base != with_suffix

    def test_iso_ignores_trailing_year(self):
        assert node_retrieve_mod.extract_regulation_number("ISO 9001:2015") == "ISO-9001"

    def test_jp_jis_with_space(self):
        assert node_retrieve_mod.extract_regulation_number("JIS C 8712") == "JIS-C8712"

    def test_jp_jis_without_space(self):
        assert node_retrieve_mod.extract_regulation_number("JIS C8714") == "JIS-C8714"

    def test_kr_ks(self):
        assert node_retrieve_mod.extract_regulation_number("KS C 8513") == "KS-C8513"

    def test_au_as_nzs_ignores_trailing_year(self):
        assert node_retrieve_mod.extract_regulation_number("AS/NZS 4268:2017") == "AS-4268"

    def test_au_as_nzs_plain_as(self):
        assert node_retrieve_mod.extract_regulation_number("AS 62133") == "AS-62133"

    def test_th_tis(self):
        assert node_retrieve_mod.extract_regulation_number("TIS 2879") == "TIS-2879"

    # ── 规则顺序不变量：复合格式必须优先于通用IEC规则（2026-07-10修复回归锁）──

    def test_saso_iec_composite_not_swallowed_by_generic_iec_rule(self):
        result = node_retrieve_mod.extract_regulation_number("SASO IEC 62133")
        assert result == "SASO-62133"
        assert result != "IEC-62133"

    def test_is_iec_composite_not_swallowed_by_generic_iec_rule(self):
        # IS/IEC 62133 与 IEC 62133 归一化结果必须不同——印度BIS语境下是
        # 独立引用，不应被误并进全球通用IEC条目
        result = node_retrieve_mod.extract_regulation_number("IS/IEC 62133")
        assert result == "IS-62133"
        assert result != "IEC-62133"

    def test_abnt_iec_composite_not_swallowed_by_generic_iec_rule(self):
        result = node_retrieve_mod.extract_regulation_number("ABNT NBR IEC 62133")
        assert result == "ABNT-62133"
        assert result != "IEC-62133"

    # ── OJ公报流水号剔除（2026-07-08 corrigendum修复的端到端回归）──

    def test_oj_reference_stripped_before_matching(self):
        # 标题同时含公报流水号"2023/90192"和被勘误法规编号"2023/988"，
        # 必须提取到后者，不能被leftmost-match误命中公报流水号
        result = node_retrieve_mod.extract_regulation_number(
            "Corrigendum to Regulation (EU) 2023/988, OJ L, 2023/90192, 15.3.2024"
        )
        assert result == "2023/988"

    # ── 负例：找不到匹配格式，返回None（不参与去重，不误并）──

    def test_no_match_returns_none(self):
        assert node_retrieve_mod.extract_regulation_number(
            "General Product Safety Regulation"
        ) is None

    def test_generic_model_number_does_not_false_positive(self):
        assert node_retrieve_mod.extract_regulation_number("Model XYZ-100") is None


# ══════════════════════════════════════════════════════════════════════
# 五、node_retrieve.check_title_prefilter()
# ══════════════════════════════════════════════════════════════════════

class TestTitlePrefilter:
    """标题前置粗筛：仅影响成本路由，不做丢弃判定。"""

    def test_matches_keyword_in_title(self):
        assert node_retrieve_mod.check_title_prefilter(
            "Portable Power Bank Safety Rule", "some snippet", ["power bank"]
        ) is True

    def test_no_match_returns_false(self):
        assert node_retrieve_mod.check_title_prefilter(
            "Unrelated Topic", "nothing relevant here", ["power bank"]
        ) is False

    def test_empty_keywords_defaults_true(self):
        # 未登记该品类关键词时保守返回True，不跳过LLM评估
        assert node_retrieve_mod.check_title_prefilter("Anything", "anything", []) is True

    def test_case_insensitive_match(self):
        assert node_retrieve_mod.check_title_prefilter(
            "POWER BANK Regulation", "", ["power bank"]
        ) is True


# ══════════════════════════════════════════════════════════════════════
# 六、config_loader 付费标准双源合并 + 顶层特殊key排除
# ══════════════════════════════════════════════════════════════════════

class TestPurchasableStandardConfig:
    """
    覆盖 get_purchasable_standard_ids() / get_catalog_query_map() /
    get_known_url_anchors() 的跨市场+市场专属双源合并，以及
    _NON_MARKET_TOP_LEVEL_KEYS 排除逻辑（PRODUCT_KEYWORDS等不应被
    误当作市场遍历）。
    """

    @pytest.fixture(autouse=True)
    def _use_test_yaml(self, monkeypatch):
        monkeypatch.setattr(config_loader, "CONFIG_PATH", TEST_YAML_PATH)

    def test_cross_market_and_market_specific_merged(self):
        ids = config_loader.get_purchasable_standard_ids()
        assert "UN_TEST_STD" in ids
        assert "REG_PURCHASABLE_NO_ANCHOR" in ids
        assert "REG_PURCHASABLE_WITH_ANCHOR" in ids

    def test_catalog_query_map_merged(self):
        query_map = config_loader.get_catalog_query_map()
        assert query_map["UN_TEST_STD"] == "UN Test Standard 3843 official catalog page"
        assert query_map["REG_PURCHASABLE_NO_ANCHOR"] == "TestMarket Paid Standard 9999 catalog page"

    def test_known_url_anchors_merged(self):
        anchors = config_loader.get_known_url_anchors()
        assert "UN_TEST_STD" in anchors
        assert "REG_PURCHASABLE_WITH_ANCHOR" in anchors
        assert anchors["REG_PURCHASABLE_WITH_ANCHOR"]["url"] == "https://gov.testa/anchored-standard-8888"

    def test_non_market_keys_excluded_from_traversal(self):
        # 若 _NON_MARKET_TOP_LEVEL_KEYS 排除逻辑失效，PRODUCT_KEYWORDS 等
        # 顶层特殊key会被当成"市场"遍历，可能产生垃圾数据或抛异常
        ids = config_loader.get_purchasable_standard_ids()
        domain_map = config_loader.get_official_domain_map()
        assert "test_category" not in ids
        assert "test keyword" not in domain_map


# ══════════════════════════════════════════════════════════════════════
# 七、node_retrieve.search_one_keyword() 源头标签资格校验
# ══════════════════════════════════════════════════════════════════════

class _ScriptedTavilyClient:
    """
    可配置返回值的 Tavily 客户端替身，按 query 字符串路由到预设响应。
    与 markets_test.yaml 配合使用：yaml 里每条法规的 search_query/catalog_query
    字段即为这里的路由 key；未登记的 query 默认返回空结果列表。
    self.calls 记录每次真实"发起搜索"的 query，供断言"某条查询是否真的被调用过"
    （用于区分"锚点命中、不发起搜索" vs "走了检索"两种路径）。
    """

    def __init__(self, responses: dict):
        self.responses = responses
        self.calls = []

    def search(self, query, **kwargs):
        self.calls.append(query)
        return self.responses.get(query, {"results": []})


def _tavily_result(url, title="Test Title", content="test content"):
    return {"url": url, "title": title, "content": content}


class TestSourceTagEligibility:
    """
    覆盖 search_one_keyword() 内部标签资格校验的两条合法路径与两种
    拦截场景：官方域名直接打标、B级付费标准解读打标、未命中不打标、
    C级降级收回已有标签。
    """

    def test_official_domain_tags_regulation_id(self):
        client = _ScriptedTavilyClient({
            "kw1": {"results": [_tavily_result("https://gov.testa/reg-1234")]},
        })
        results = node_retrieve_mod.search_one_keyword(
            client, "kw1",
            official_sources=[{"domain": "gov.testa", "name": "TestA", "tier": "S"}],
            include_domains=["gov.testa"],
            keyword_regulation_map={"kw1": "REG_NUM_ONLY"},
            max_results=5,
        )
        assert results[0]["regulation_id"] == "REG_NUM_ONLY"
        assert results[0]["source_category"] == "official_source"
        assert results[0]["is_official"] is True

    def test_purchasable_standard_b_level_tags_as_interpretation(self, monkeypatch):
        monkeypatch.setattr(node_retrieve_mod, "AUTHORITY_LEVEL_MAP", {"tuv.com": "B"})
        client = _ScriptedTavilyClient({
            "catalog_q": {"results": [_tavily_result("https://tuv.com/interpretation/un3843")]},
        })
        results = node_retrieve_mod.search_one_keyword(
            client, "catalog_q",
            official_sources=[{"domain": "iec.ch", "name": "IEC", "tier": "S"}],
            include_domains=["iec.ch"],
            keyword_regulation_map={"catalog_q": "UN_TEST_STD"},
            max_results=5,
            is_purchasable_standard=True,
        )
        assert results[0]["regulation_id"] == "UN_TEST_STD"
        assert results[0]["source_category"] == "standard_interpretation"

    def test_untagged_domain_gets_no_regulation_id(self):
        client = _ScriptedTavilyClient({
            "kw1": {"results": [_tavily_result("https://random-blog.example.com/post")]},
        })
        results = node_retrieve_mod.search_one_keyword(
            client, "kw1",
            official_sources=[{"domain": "gov.testa", "name": "TestA", "tier": "S"}],
            include_domains=["gov.testa"],
            keyword_regulation_map={"kw1": "REG_NUM_ONLY"},
            max_results=5,
        )
        assert results[0]["regulation_id"] is None
        assert results[0]["source_category"] is None

    def test_c_level_downgrade_clears_regulation_id(self, monkeypatch):
        monkeypatch.setattr(node_retrieve_mod, "AUTHORITY_LEVEL_MAP", {})
        client = _ScriptedTavilyClient({
            "kw1": {"results": [_tavily_result("https://totally-unknown-domain.example/x")]},
        })
        results = node_retrieve_mod.search_one_keyword(
            client, "kw1",
            official_sources=[{"domain": "gov.testa", "name": "TestA", "tier": "S"}],
            include_domains=["gov.testa"],
            keyword_regulation_map={"kw1": "REG_NUM_ONLY"},
            max_results=5,
        )
        assert results[0]["authority_level"] == "C"
        assert results[0]["regulation_id"] is None
        assert results[0]["source_category"] is None


# ══════════════════════════════════════════════════════════════════════
# 八、node_retrieve() 端到端：双轨检索对称性
# ══════════════════════════════════════════════════════════════════════

class TestDualTrackRetrieval:
    """
    端到端验证 cross_market_ids 分支与市场专属 elif kw_regulation_id 分支
    结构对称：锚点命中跳过检索、无锚点走catalog_query窄查询、
    轨道A与轨道B（常规keyword检索）在同一关键词下都会被调用。
    """

    @pytest.fixture(autouse=True)
    def _use_test_yaml(self, monkeypatch):
        monkeypatch.setattr(config_loader, "CONFIG_PATH", TEST_YAML_PATH)
        # AUTHORITY_LEVEL_MAP 在 node_retrieve 模块导入时已按生产yaml计算完毕
        # （模块级语句，非函数内部），这里替换为与测试yaml对齐的最小版本，
        # 避免生产数据泄漏进本组测试的断言。
        monkeypatch.setattr(node_retrieve_mod, "AUTHORITY_LEVEL_MAP", {
            "gov.testa": "S", "gov.testb": "S", "iec.ch": "S", "tuv.com": "B",
        })

    def _build_plan_state(self, market_code):
        mc = config_loader.load_market_config(market_code)
        regulation_dicts = config_loader.get_regulation_dicts(mc)
        seed_queries = config_loader.get_seed_queries(mc)
        coverage = config_loader.get_regulation_query_coverage(mc)
        regulation_queries = coverage["uncovered_queries"]
        all_queries = list(dict.fromkeys(seed_queries + regulation_queries))
        keyword_regulation_map = node_plan_mod._build_keyword_regulation_map(
            regulation_dicts, regulation_queries
        )
        return {
            "target_market": market_code,
            "product_category": "test_category",
            "regulation_list": regulation_dicts,
            "search_keywords": all_queries,
            "keyword_regulation_map": keyword_regulation_map,
            "plan_metadata": {
                "tier": mc.get("tier", 1),
                "official_sources": mc.get("official_sources", []),
                "skipped_regulation_queries": coverage["skipped"],
            },
        }

    def test_market_specific_anchor_hit_bypasses_search(self, monkeypatch):
        state = self._build_plan_state("TESTMARKET_A")
        client = _ScriptedTavilyClient({})  # 空表：锚点命中不应发起任何真实搜索
        monkeypatch.setattr(node_retrieve_mod, "get_tavily_client", lambda: client)

        result = node_retrieve_mod.node_retrieve(state)

        anchor_items = [
            r for r in result["retrieved_regulations"]
            if r.get("regulation_id") == "REG_PURCHASABLE_WITH_ANCHOR" and r.get("is_anchor_source")
        ]
        assert len(anchor_items) == 1
        assert "TestMarket Anchored Standard 8888 catalog page" not in client.calls

    def test_market_specific_no_anchor_uses_catalog_query(self, monkeypatch):
        state = self._build_plan_state("TESTMARKET_A")
        client = _ScriptedTavilyClient({
            "TestMarket Paid Standard 9999 catalog page": {
                "results": [_tavily_result("https://gov.testa/paid-standard-9999", "Paid Standard 9999")],
            },
        })
        monkeypatch.setattr(node_retrieve_mod, "get_tavily_client", lambda: client)

        result = node_retrieve_mod.node_retrieve(state)

        assert "TestMarket Paid Standard 9999 catalog page" in client.calls
        matched = [
            r for r in result["retrieved_regulations"]
            if r.get("regulation_id") == "REG_PURCHASABLE_NO_ANCHOR"
        ]
        assert matched, "轨道A窄查询应产出至少一条打标结果"

    def test_track_b_broad_search_still_runs_after_track_a(self, monkeypatch):
        state = self._build_plan_state("TESTMARKET_A")
        client = _ScriptedTavilyClient({
            "TestMarket Paid Standard 9999 catalog page": {"results": []},
            "TestMarket Paid Standard 9999 official text": {"results": []},
        })
        monkeypatch.setattr(node_retrieve_mod, "get_tavily_client", lambda: client)

        node_retrieve_mod.node_retrieve(state)

        assert "TestMarket Paid Standard 9999 catalog page" in client.calls  # 轨道A
        assert "TestMarket Paid Standard 9999 official text" in client.calls  # 轨道B

    def test_cross_market_anchor_symmetric_with_market_specific(self, monkeypatch):
        # UN_TEST_STD（跨市场标准）与 REG_PURCHASABLE_WITH_ANCHOR（市场专属）
        # 应表现出对称行为：都是锚点命中即跳过检索
        state = self._build_plan_state("TESTMARKET_A")
        client = _ScriptedTavilyClient({})
        monkeypatch.setattr(node_retrieve_mod, "get_tavily_client", lambda: client)

        result = node_retrieve_mod.node_retrieve(state)

        anchor_items = [
            r for r in result["retrieved_regulations"]
            if r.get("regulation_id") == "UN_TEST_STD" and r.get("is_anchor_source")
        ]
        assert len(anchor_items) == 1


from src.nodes.node_report import classify_regulation

class TestReportCategoryClassificationByRegulationId:
    def test_regulation_id_match_overrides_name_mismatch(self):
        """
        标题/法规号字符串对不上，但 regulation_id 精确命中时，
        必须走 regulation_id 分类，不得穿透到 LLM 兜底。
        """
        regulation_list = [{"id": "EU_RED_2014_53", "name": "RED (EU) 2014/53/EU",
                             "category": "[产品专项]", "search_query": "..."}]
        cat = classify_regulation(
            name="Directive - 2022/2380 - EN - EUR-Lex",  # 标题/法规号均对不上
            regulation_list=regulation_list,
            regulation_id="EU_RED_2014_53",
        )
        assert cat == "安全认证"


# ══════════════════════════════════════════════════════════════════════
# node_compare.py：跨市场优先级排序框架 + 结构性冲突探测（P1-B，2026-07）
# ══════════════════════════════════════════════════════════════════════
# 测试数据策略：不复用 markets_test.yaml —— node_compare.py 不拥有YAML解析
# 逻辑，只是 config_loader.get_regulation_meta()/load_market_config() 的
# 调用方，直接 monkeypatch 这两个函数返回受控数据，断言更聚焦，也不需要
# 为此扩展 markets_test.yaml。

node_compare_mod = importlib.import_module("src.nodes.node_compare")


# ── 一、四个打分子函数 + 加权归一化（纯函数）──
# 2026-07 迁移说明：这四个打分子函数与 _weighted_score() 原先定义在
# node_compare.py 内部，现已抽取到 src/utils/priority_scoring.py（唯一
# 权威实现），供 node_plan.py（单市场展示）与 node_compare.py（跨市场
# 对比）共用——详见该模块头部文档字符串。node_compare.py 现在通过
# `from src.utils.priority_scoring import ...` 把这些名字导入自己的
# 命名空间，所以 node_compare_mod._mandatory_strength_score 等写法仍然
# 能访问到（import 会在模块上创建同名属性），但测试改为直接对
# priority_scoring_mod 断言——这是测试"权威来源"本身，而不是测试
# "某个调用方恰好转发了它"，与 report_summary_utils_mod/llm_json_mod
# 的既有测试风格一致。如果 node_compare.py 未来某天不再 import 这些名字
# （比如改用 `priority_scoring.xxx()` 的模块限定调用），这组测试不受
# 任何影响，这正是"测权威来源"的好处。

class TestPriorityScoringDimensions:
    def test_mandatory_strength_known_and_default(self):
        assert priority_scoring_mod._mandatory_strength_score("active") == 100
        assert priority_scoring_mod._mandatory_strength_score("disputed") == 40
        assert priority_scoring_mod._mandatory_strength_score(None) == 50.0
        assert priority_scoring_mod._mandatory_strength_score("unknown_status") == 50.0

    def test_effective_urgency_buckets(self):
        # 用相对当前时间的偏移量构造测试日期，避免依赖固定日期字符串
        # 随测试运行日期推移而失效
        now = datetime.now()
        already_effective = (now - timedelta(days=5)).strftime("%Y-%m-%d")
        within_90 = (now + timedelta(days=30)).strftime("%Y-%m-%d")
        within_180 = (now + timedelta(days=150)).strftime("%Y-%m-%d")
        within_365 = (now + timedelta(days=300)).strftime("%Y-%m-%d")
        beyond_365 = (now + timedelta(days=500)).strftime("%Y-%m-%d")

        assert priority_scoring_mod._effective_urgency_score(already_effective) == 100.0
        assert priority_scoring_mod._effective_urgency_score(within_90) == 90.0
        assert priority_scoring_mod._effective_urgency_score(within_180) == 75.0
        assert priority_scoring_mod._effective_urgency_score(within_365) == 55.0
        assert priority_scoring_mod._effective_urgency_score(beyond_365) == 35.0
        assert priority_scoring_mod._effective_urgency_score(None) == 50.0
        assert priority_scoring_mod._effective_urgency_score("not-a-date") == 50.0

    def test_market_tier_known_and_default(self):
        assert priority_scoring_mod._market_tier_score(1) == 100
        assert priority_scoring_mod._market_tier_score(3) == 40
        assert priority_scoring_mod._market_tier_score(None) == 60.0
        assert priority_scoring_mod._market_tier_score(9) == 60.0

    def test_sales_context_both_missing_returns_none(self):
        # 必须是 None 而非 0——0分会被 _weighted_score() 当成"低优先级"
        # 这个有实际意义的分数处理
        assert priority_scoring_mod._sales_context_score(None, None) is None

    def test_sales_context_partial_uses_available_value(self):
        score = priority_scoring_mod._sales_context_score("amazon_fba", None)
        assert score == 100

    def test_sales_context_both_present_averages(self):
        score = priority_scoring_mod._sales_context_score("independent_dtc", "pilot_small")
        assert score == 45  # (60+30)/2


class TestWeightedScoreNormalization:
    def test_all_dims_present(self):
        dims = {
            "mandatory_strength": 100.0,
            "effective_urgency": 50.0,
            "market_tier": 100.0,
            "sales_context": 60.0,
        }
        expected = (100.0 * 0.35 + 50.0 * 0.25 + 100.0 * 0.20 + 60.0 * 0.20)
        assert priority_scoring_mod._weighted_score(dims) == pytest.approx(expected)

    def test_sales_context_none_normalizes_remaining_weights(self):
        # sales_context缺失时，权重按比例归一化到其余三维，不是简单跳过
        # 导致分数系统性偏低
        dims = {
            "mandatory_strength": 100.0,
            "effective_urgency": 50.0,
            "market_tier": 100.0,
            "sales_context": None,
        }
        total_weight = 0.35 + 0.25 + 0.20
        expected = (100.0 * 0.35 + 50.0 * 0.25 + 100.0 * 0.20) / total_weight
        assert priority_scoring_mod._weighted_score(dims) == pytest.approx(expected)

    def test_all_dims_missing_returns_neutral_default(self):
        dims = {k: None for k in
                ("mandatory_strength", "effective_urgency", "market_tier", "sales_context")}
        assert priority_scoring_mod._weighted_score(dims) == 50.0


# ── 二、compute_priority_ranking() 端到端（含debug修复1/2回归锁）──

class TestComputePriorityRanking:
    """
    monkeypatch config_loader.get_regulation_meta()/load_market_config()——
    这两个函数在 node_compare.py 内部是硬编码的模块级调用（不是参数传入），
    与 reflect_item_with_gap_retry() 里 client 走参数传入是两种不同情况，
    这里只能 monkeypatch，不是原则不一致。
    """

    @pytest.fixture(autouse=True)
    def _mock_config_loader(self, monkeypatch):
        def _fake_load_market_config(market_code):
            return {"tier": {"EU": 1, "US": 1, "TH": 3}.get(market_code, 2)}

        def _fake_get_regulation_meta(market_code, regulation_id):
            meta_table = {
                ("EU", "EU_REG_A"): {"status": "active", "effective_date": "2020-01-01"},
                ("EU", "EU_REG_DISPUTED"): {"status": "disputed", "effective_date": None},
                ("US", "US_REG_B"): {"status": "active", "effective_date": None},
            }
            return meta_table.get((market_code, regulation_id))

        monkeypatch.setattr(config_loader, "load_market_config", _fake_load_market_config)
        monkeypatch.setattr(config_loader, "get_regulation_meta", _fake_get_regulation_meta)

    def _ok_result(self, regs):
        return {"status": "ok", "final_state": {"supplemented_regulations": regs}}

    def test_forced_retain_excluded(self):
        # 回归锁定debug修复1：is_forced_retain条目status恒为attention，
        # 单靠 status in (normal, attention) 拦不住，必须显式排除
        reg = make_regulation_item(
            authority="test", name="Forced", status="attention",
            regulation_id="EU_REG_A", is_forced_retain=True,
        )
        rows = node_compare_mod.compute_priority_ranking({"EU": self._ok_result([reg])})
        assert rows == []

    def test_missing_regulation_id_excluded(self):
        # 回归锁定debug修复2：无regulation_id的检索噪音不应混入排序表
        reg = make_regulation_item(
            authority="test", name="Noise", status="attention", regulation_id=None,
        )
        rows = node_compare_mod.compute_priority_ranking({"EU": self._ok_result([reg])})
        assert rows == []

    def test_expired_excluded(self):
        reg = make_regulation_item(
            authority="test", name="Expired", status="expired", regulation_id="EU_REG_A",
        )
        rows = node_compare_mod.compute_priority_ranking({"EU": self._ok_result([reg])})
        assert rows == []

    def test_failed_market_branch_skipped(self):
        market_results = {"JP": {"status": "error", "error": "timeout", "stage": "retrieve"}}
        assert node_compare_mod.compute_priority_ranking(market_results) == []

    def test_sorted_descending_by_score(self):
        reg_high = make_regulation_item(
            authority="a", name="High priority", status="normal", regulation_id="EU_REG_A",
        )
        reg_low = make_regulation_item(
            authority="a", name="Disputed", status="attention", regulation_id="EU_REG_DISPUTED",
        )
        rows = node_compare_mod.compute_priority_ranking(
            {"EU": self._ok_result([reg_low, reg_high])}
        )
        assert [r["regulation_id"] for r in rows] == ["EU_REG_A", "EU_REG_DISPUTED"]
        assert rows[0]["priority_score"] >= rows[1]["priority_score"]


# ── 三、detect_structural_conflicts() ──

class TestDetectStructuralConflicts:
    def _ok_result(self, regs):
        return {"status": "ok", "final_state": {"supplemented_regulations": regs}}

    def test_status_mismatch_detected(self):
        reg_eu = make_regulation_item(authority="a", name="IEC 62368-1", status="normal", regulation_id="IEC_62368_1")
        reg_us = make_regulation_item(authority="a", name="IEC 62368-1", status="attention", regulation_id="IEC_62368_1")
        conflicts = node_compare_mod.detect_structural_conflicts(
            {"EU": self._ok_result([reg_eu]), "US": self._ok_result([reg_us])}
        )
        assert len(conflicts) == 1
        assert conflicts[0]["regulation_id"] == "IEC_62368_1"

    def test_status_consistent_not_flagged(self):
        reg_eu = make_regulation_item(authority="a", name="X", status="normal", regulation_id="X_ID")
        reg_us = make_regulation_item(authority="a", name="X", status="normal", regulation_id="X_ID")
        conflicts = node_compare_mod.detect_structural_conflicts(
            {"EU": self._ok_result([reg_eu]), "US": self._ok_result([reg_us])}
        )
        assert conflicts == []

    def test_single_market_occurrence_not_flagged(self):
        reg = make_regulation_item(authority="a", name="Solo", status="normal", regulation_id="SOLO_ID")
        conflicts = node_compare_mod.detect_structural_conflicts({"EU": self._ok_result([reg])})
        assert conflicts == []

    def test_missing_regulation_id_skipped(self):
        reg = make_regulation_item(authority="a", name="Noise", status="normal", regulation_id=None)
        conflicts = node_compare_mod.detect_structural_conflicts(
            {"EU": self._ok_result([reg]), "US": self._ok_result([reg])}
        )
        assert conflicts == []

    def test_failed_market_skipped(self):
        assert node_compare_mod.detect_structural_conflicts({"JP": {"status": "error"}}) == []


# ── 四、_build_deep_dive_context()（纯函数）──

class TestBuildDeepDiveContext:
    def _ok_result(self, deep_dive_results):
        return {"status": "ok", "final_state": {"deep_dive_results": deep_dive_results}}

    def test_no_relevant_ids_returns_placeholder(self):
        result = node_compare_mod._build_deep_dive_context({}, conflicts=[], priority_rows=[])
        assert result == "（无）"

    def test_filters_to_relevant_ids_only(self):
        conflicts = [{"regulation_id": "REG_A"}]
        priority_rows = [{"regulation_id": "REG_B"}]
        market_results = {
            "EU": self._ok_result({
                "REG_A": {"estimated_timeline_range": "2-4周", "estimated_cost_range": "$100-200", "sufficiency_status": "sufficient"},
                "REG_C": {"estimated_timeline_range": "6周", "estimated_cost_range": "$500", "sufficiency_status": "sufficient"},
            }),
        }
        text = node_compare_mod._build_deep_dive_context(market_results, conflicts, priority_rows)
        assert "REG_A" in text
        assert "REG_C" not in text

    def test_top5_priority_rows_included(self):
        priority_rows = [{"regulation_id": f"REG_{i}"} for i in range(10)]
        market_results = {
            "EU": self._ok_result({
                "REG_4": {"estimated_timeline_range": "x", "estimated_cost_range": "y", "sufficiency_status": "sufficient"},
                "REG_9": {"estimated_timeline_range": "x", "estimated_cost_range": "y", "sufficiency_status": "sufficient"},
            }),
        }
        text = node_compare_mod._build_deep_dive_context(market_results, conflicts=[], priority_rows=priority_rows)
        assert "REG_4" in text   # 前5名（index 0-4）
        assert "REG_9" not in text  # 排名第10，不在前5

    def test_missing_deep_dive_results_silently_skipped(self):
        conflicts = [{"regulation_id": "REG_A"}]
        market_results = {"EU": {"status": "ok", "final_state": {}}}
        text = node_compare_mod._build_deep_dive_context(market_results, conflicts, priority_rows=[])
        assert text == "（无）"

    def test_failed_market_skipped(self):
        conflicts = [{"regulation_id": "REG_A"}]
        text = node_compare_mod._build_deep_dive_context(
            {"JP": {"status": "error"}}, conflicts, priority_rows=[]
        )
        assert text == "（无）"


# ── 五、generate_conflict_warnings() ──

class TestGenerateConflictWarnings:
    def test_empty_conflicts_returns_empty_without_llm_call(self, monkeypatch):
        called = {"hit": False}

        def _fake_ask(*args, **kwargs):
            called["hit"] = True
            return "should not be called"

        monkeypatch.setattr(node_compare_mod, "ask_regpilot", _fake_ask)
        result = node_compare_mod.generate_conflict_warnings([], [], "portable power bank")
        assert result == ""
        assert called["hit"] is False

    def test_non_empty_conflicts_calls_llm_with_correct_call_tag(self, monkeypatch):
        captured = {}

        def _fake_ask(*args, **kwargs):
            captured.update(kwargs)
            return "警示文案", "stop"

        monkeypatch.setattr(node_compare_mod, "ask_regpilot", _fake_ask)
        conflicts = [{"regulation_id": "X", "name": "X reg", "instances": [
            {"market_code": "EU", "status": "normal"}, {"market_code": "US", "status": "attention"},
        ]}]
        result = node_compare_mod.generate_conflict_warnings(conflicts, [], "portable power bank")
        assert result == "警示文案"
        assert captured.get("call_tag") == "compare_conflict_warning"

    def test_deep_dive_summary_included_in_prompt(self, monkeypatch):
        captured = {}

        def _fake_ask(*args, **kwargs):
            captured.update(kwargs)
            return "text", "stop"

        monkeypatch.setattr(node_compare_mod, "ask_regpilot", _fake_ask)
        conflicts = [{"regulation_id": "X", "name": "X reg", "instances": []}]
        marker = "MARKER_UNIQUE_DEEP_DIVE_TEXT"
        node_compare_mod.generate_conflict_warnings(
            conflicts, [], "portable power bank", deep_dive_summary=marker,
        )
        assert marker in captured.get("user_question", "")

    def test_llm_exception_returns_empty_string(self, monkeypatch):
        def _fake_ask(*args, **kwargs):
            raise RuntimeError("simulated API failure")

        monkeypatch.setattr(node_compare_mod, "ask_regpilot", _fake_ask)
        conflicts = [{"regulation_id": "X", "name": "X reg", "instances": []}]
        result = node_compare_mod.generate_conflict_warnings(conflicts, [], "portable power bank")
        assert result == ""


# ── 六、node_compare() 端到端集成（含debug修复3/5回归锁）──

class TestNodeCompareIntegration:
    """
    用"包一层计数器"的替身函数断言某函数是否被调用过（而不只是看返回值），
    这是比"看最终结果是不是空"更强的断言方式。
    """

    def _wrap_with_counter(self, monkeypatch, target, name, fake_return):
        counter = {"calls": 0}

        def _wrapped(*args, **kwargs):
            counter["calls"] += 1
            return fake_return

        monkeypatch.setattr(target, name, _wrapped)
        return counter

    def test_single_market_skips_ranking_and_conflicts(self, monkeypatch):
        ranking_counter = self._wrap_with_counter(monkeypatch, node_compare_mod, "compute_priority_ranking", [])
        conflict_counter = self._wrap_with_counter(monkeypatch, node_compare_mod, "detect_structural_conflicts", [])

        state = {
            "market_results": {
                "EU": {"status": "ok", "final_state": {"supplemented_regulations": [], "reflect_log": []}},
            },
            "product_category": "portable power bank",
        }
        result = node_compare_mod.node_compare(state)

        assert ranking_counter["calls"] == 0
        assert conflict_counter["calls"] == 0
        assert result["priority_ranking"] == []
        assert result["conflict_warnings"] == ""

    def test_multi_market_no_conflicts_skips_llm_call(self, monkeypatch):
        # 回归锁定debug修复5：有排序结果但无冲突时，不应触发 generate_conflict_warnings
        monkeypatch.setattr(config_loader, "load_market_config", lambda mc: {"tier": 1})
        monkeypatch.setattr(config_loader, "get_regulation_meta",
                             lambda mc, rid: {"status": "active", "effective_date": None})

        warning_counter = self._wrap_with_counter(
            monkeypatch, node_compare_mod, "generate_conflict_warnings", "should not be produced"
        )

        reg = make_regulation_item(authority="a", name="X", status="normal", regulation_id="X_ID")
        state = {
            "market_results": {
                "EU": {"status": "ok", "final_state": {"supplemented_regulations": [reg], "reflect_log": []}},
                "US": {"status": "ok", "final_state": {"supplemented_regulations": [], "reflect_log": []}},
            },
            "product_category": "portable power bank",
        }
        result = node_compare_mod.node_compare(state)

        assert warning_counter["calls"] == 0
        assert result["conflict_warnings"] == ""
        assert result["priority_ranking"] != []  # 排序框架仍然正常产出

    def test_multi_market_with_conflicts_produces_warnings(self, monkeypatch):
        monkeypatch.setattr(config_loader, "load_market_config", lambda mc: {"tier": 1})
        monkeypatch.setattr(config_loader, "get_regulation_meta",
                             lambda mc, rid: {"status": "active", "effective_date": None})
        monkeypatch.setattr(node_compare_mod, "ask_regpilot", lambda *a, **kw: ("模拟警示", "stop"))

        reg_eu = make_regulation_item(authority="a", name="X", status="normal", regulation_id="X_ID")
        reg_us = make_regulation_item(authority="a", name="X", status="attention", regulation_id="X_ID")
        state = {
            "market_results": {
                "EU": {"status": "ok", "final_state": {"supplemented_regulations": [reg_eu], "reflect_log": []}},
                "US": {"status": "ok", "final_state": {"supplemented_regulations": [reg_us], "reflect_log": []}},
            },
            "product_category": "portable power bank",
        }
        result = node_compare_mod.node_compare(state)

        assert result["conflict_warnings"] == "模拟警示"
        assert len(result["priority_ranking"]) == 2

    def test_summary_dict_and_top_level_fields_consistent(self, monkeypatch):
        # 回归锁定debug修复3：summary["priority_ranking"]/["conflict_warnings"]/
        # ["structural_conflicts"] 必须与返回值顶层字段是同一份数据，
        # 不是落盘时会漏掉的两份独立数据
        monkeypatch.setattr(config_loader, "load_market_config", lambda mc: {"tier": 1})
        monkeypatch.setattr(config_loader, "get_regulation_meta",
                             lambda mc, rid: {"status": "active", "effective_date": None})
        monkeypatch.setattr(node_compare_mod, "ask_regpilot", lambda *a, **kw: ("模拟警示", "stop"))

        reg_eu = make_regulation_item(authority="a", name="X", status="normal", regulation_id="X_ID")
        reg_us = make_regulation_item(authority="a", name="X", status="attention", regulation_id="X_ID")
        state = {
            "market_results": {
                "EU": {"status": "ok", "final_state": {"supplemented_regulations": [reg_eu], "reflect_log": []}},
                "US": {"status": "ok", "final_state": {"supplemented_regulations": [reg_us], "reflect_log": []}},
            },
            "product_category": "portable power bank",
        }
        result = node_compare_mod.node_compare(state)
        summary = result["comparison_summary"]

        assert summary["priority_ranking"] is result["priority_ranking"]
        assert summary["conflict_warnings"] == result["conflict_warnings"]
        assert summary["structural_conflicts"] is not None


# ── 七、_stats_row() 的 deep_dive_results 接入（P1-附加项）──

class TestStatsRowDeepDiveIntegration:
    def test_deep_dive_results_present_populates_counts(self):
        reg = make_regulation_item(authority="a", name="X", status="normal", regulation_id="X_ID")
        result = {
            "status": "ok",
            "final_state": {
                "target_market": "EU",
                "supplemented_regulations": [reg],
                "reflect_log": [],
                "deep_dive_results": {
                    "X_ID": {"sufficiency_status": "sufficient"},
                    "Y_ID": {"sufficiency_status": "insufficient_capped"},
                },
            },
        }
        row = node_compare_mod._stats_row("EU", result)
        assert row["stats"]["deep_dive_completed_count"] == 1

    def test_missing_deep_dive_results_defaults_to_zero(self):
        reg = make_regulation_item(authority="a", name="X", status="normal", regulation_id="X_ID")
        result = {
            "status": "ok",
            "final_state": {
                "target_market": "EU",
                "supplemented_regulations": [reg],
                "reflect_log": [],
            },
        }
        row = node_compare_mod._stats_row("EU", result)
        assert row["stats"]["deep_dive_completed_count"] == 0


# ── 八、render_comparison_report() 轻量烟雾测试 ──

class TestRenderComparisonReport:
    """
    锁定"数据层信号在展示层可见"这条项目一贯原则：priority_rows/
    conflict_warnings 有内容才展示对应区块，没有就不展示空区块。
    """

    def _minimal_summary(self):
        return {
            "market_count": 1,
            "ok_count": 1,
            "failed_count": 0,
            "rows": [{
                "market_code": "EU", "ok": True, "target_market_display": "欧盟",
                "stats": {k: 0 for k, _ in node_compare_mod._COMPARE_FIELDS},
                "report_path_hint": "EU/report.md",
            }],
        }

    def test_priority_section_hidden_when_empty(self):
        report = node_compare_mod.render_comparison_report(
            self._minimal_summary(), "portable power bank", priority_rows=[], conflict_warnings="",
        )
        assert "跨市场优先级排序" not in report

    def test_priority_section_shown_when_present(self):
        priority_rows = [{
            "market_code": "EU", "name": "Battery Regulation", "status": "normal",
            "effective_date": "2024-08-18", "priority_score": 88.5,
        }]
        report = node_compare_mod.render_comparison_report(
            self._minimal_summary(), "portable power bank", priority_rows=priority_rows, conflict_warnings="",
        )
        assert "跨市场优先级排序" in report
        assert "Battery Regulation" in report

    def test_conflict_warnings_section_shown_only_when_non_empty(self):
        report_empty = node_compare_mod.render_comparison_report(
            self._minimal_summary(), "portable power bank", priority_rows=[], conflict_warnings="",
        )
        assert "需要关注的信号" not in report_empty

        report_with_warning = node_compare_mod.render_comparison_report(
            self._minimal_summary(), "portable power bank",
            priority_rows=[], conflict_warnings="请留意XX法规状态不一致",
        )
        assert "需要关注的信号" in report_with_warning
        assert "请留意XX法规状态不一致" in report_with_warning


# ══════════════════════════════════════════════════════════════════════
# node_deep_dive.py / llm_audit.py（deep_dive相关）/ graph.py /
# orchestrator_graph.py（纯函数部分）—— P1-C，2026-07
# ══════════════════════════════════════════════════════════════════════
# 范围说明：market_branch_worker.py 的 run_single_market()/
# resume_single_market()、orchestrator_graph.py 的 run_market()、
# main.py 的 resolve_user_input()/main_orchestrator() 不在本节
# 覆盖范围——这些函数依赖 ProcessPoolExecutor 真实子进程/SqliteSaver真实
# 持久化/LangGraph interrupt()真实恢复机制，详细排除理由见对应源文件
# 顶部 docstring 的"自动化测试覆盖范围说明"，这里不重复展开。
# 这部分改用手动端到端验证清单覆盖，见备忘录第三节。

node_deep_dive_mod = importlib.import_module("src.nodes.node_deep_dive")
llm_audit = importlib.import_module("src.utils.llm_audit")
llm_json_mod = importlib.import_module("src.utils.llm_json")
graph_mod = importlib.import_module("src.graph")
orchestrator_graph_mod = importlib.import_module("src.orchestrator_graph")
node_attribute_gateway_mod = importlib.import_module("src.nodes.node_attribute_gateway")
node_clarify_market_category_mod = importlib.import_module("src.nodes.node_clarify_market_category")
validate_config_mod = importlib.import_module("scripts.validate_config")


class _EmptyTavilyClient:
    """通用空检索替身，避免测试触发真实网络调用。"""
    def search(self, **kwargs):
        return {"results": []}


# ── 一、should_deep_dive()（纯规则）──

class TestShouldDeepDive:
    def test_no_regulation_id_skipped(self):
        item = make_regulation_item(authority="a", name="Noise", status="attention", regulation_id=None)
        worth, reason = node_deep_dive_mod.should_deep_dive(item, "EU")
        assert worth is False
        assert reason

    def test_forced_retain_skipped(self):
        item = make_regulation_item(authority="a", name="X", status="attention", regulation_id="X_ID", is_forced_retain=True)
        worth, reason = node_deep_dive_mod.should_deep_dive(item, "EU")
        assert worth is False
        assert reason

    def test_disputed_not_skipped_here(self):
        # 回归锁定debug修正：disputed状态法规不应在should_deep_dive()这一层
        # 被跳过，"要不要展示确定性结论"与"要不要跑深挖循环搜集证据"是两件事，
        # 后者应无条件进入循环，前者的抑制发生在deep_dive_one_item()内部
        item = make_regulation_item(authority="a", name="LVD", status="attention", regulation_id="LVD_2014_35")
        worth, reason = node_deep_dive_mod.should_deep_dive(item, "EU")
        assert worth is True
        assert reason is None

    def test_normal_item_worth_diving(self):
        item = make_regulation_item(authority="a", name="X", status="normal", regulation_id="X_ID")
        worth, reason = node_deep_dive_mod.should_deep_dive(item, "EU")
        assert worth is True


# ── 二、parse_json_output() / _normalize_query()（纯函数）──

class TestParseJsonOutput:
    """
    2026-08修正：_parse_json_output() 已从 node_deep_dive.py 迁移至
    src/utils/llm_json.py（改名为公开函数 parse_json_output），因为
    node_attribute_gateway.py 的LLM答案解析同样需要这段"剥离```json围栏
    +json.loads"逻辑，两处各自维护一份重复实现不再可接受，抽成共享模块后
    两处一并改为 import 复用（见 node_deep_dive.py 文件头 2026-08 同批次
    改动说明）。行为完全不变，只是测试对象换成新的共享模块——这里改测
    llm_json_mod.parse_json_output()，而不是继续通过 node_deep_dive_mod
    间接测（node_deep_dive.py 现在只是这个共享函数的众多调用方之一，
    不应该再由它的测试文件承担这个纯函数本身的正确性责任）。
    """

    def test_valid_json(self):
        assert llm_json_mod.parse_json_output('{"a": 1}') == {"a": 1}

    def test_json_with_code_fence(self):
        raw = "```json\n{\"a\": 1}\n```"
        assert llm_json_mod.parse_json_output(raw) == {"a": 1}

    def test_empty_string_returns_none(self):
        assert llm_json_mod.parse_json_output("") is None

    def test_invalid_json_returns_none(self):
        assert llm_json_mod.parse_json_output("not json") is None

    def test_none_input_returns_none(self):
        assert llm_json_mod.parse_json_output(None) is None


class TestNormalizeQuery:
    def test_case_and_whitespace_normalized(self):
        assert node_deep_dive_mod._normalize_query("  Hello   World  ") == "hello world"

    def test_none_returns_empty_string(self):
        assert node_deep_dive_mod._normalize_query(None) == ""

    def test_empty_string_returns_empty_string(self):
        assert node_deep_dive_mod._normalize_query("") == ""


# ── 四、_search_for_deep_dive()（monkeypatch本模块的get_tavily_client）──

class TestSearchForDeepDive:
    """
    monkeypatch node_deep_dive_mod.get_tavily_client——`from
    src.nodes.node_reflect import get_tavily_client` 在 node_deep_dive.py
    里创建的是本模块自己的名字，要patch必须patch这边，patch
    node_reflect.get_tavily_client 对本文件的调用不生效。
    """

    def test_successful_search_concatenates_chunks(self, monkeypatch):
        class _FakeClient:
            def search(self, **kwargs):
                return {"results": [
                    {"title": "T1", "content": "内容1", "url": "https://a.gov/1"},
                    {"title": "T2", "content": "内容2", "url": "https://a.gov/2"},
                ]}
        monkeypatch.setattr(node_deep_dive_mod, "get_tavily_client", lambda: _FakeClient())
        text = node_deep_dive_mod._search_for_deep_dive("query", ["a.gov"])
        assert "内容1" in text
        assert "内容2" in text
        assert "T1" in text

    def test_empty_results_returns_empty_string(self, monkeypatch):
        monkeypatch.setattr(node_deep_dive_mod, "get_tavily_client", lambda: _EmptyTavilyClient())
        assert node_deep_dive_mod._search_for_deep_dive("query", []) == ""

    def test_search_exception_returns_empty_string(self, monkeypatch):
        class _FakeClient:
            def search(self, **kwargs):
                raise RuntimeError("network error")
        monkeypatch.setattr(node_deep_dive_mod, "get_tavily_client", lambda: _FakeClient())
        assert node_deep_dive_mod._search_for_deep_dive("query", []) == ""


# ── 五、deep_dive_one_item()（单条法规完整循环）──

class TestDeepDiveOneItem:
    """
    autouse fixture 静音审计写入 + 屏蔽真实检索，让这组测试专注于循环
    编排逻辑本身，不产生任何文件I/O副作用（审计写入的正确性由
    TestRecordDeepDiveAudit 单独覆盖）。
    """

    @pytest.fixture(autouse=True)
    def _mute_audit_and_search(self, monkeypatch):
        monkeypatch.setattr(node_deep_dive_mod, "record_deep_dive_audit", lambda **kw: None)
        monkeypatch.setattr(node_deep_dive_mod, "get_tavily_client", lambda: _EmptyTavilyClient())

    def test_sufficient_on_first_try_stops_immediately(self, monkeypatch):
        monkeypatch.setattr(config_loader, "get_regulation_meta", lambda m, r: {"status": "active"})
        call_count = {"n": 0}

        def _fake_ask(*a, **kw):
            call_count["n"] += 1
            if kw.get("call_tag") == "deep_dive_sufficiency":
                return json.dumps({"sufficient": True, "next_query": None, "reasoning": "够了"})
            if kw.get("call_tag") == "deep_dive_extraction":
                return json.dumps({
                    "test_items": ["测试1"], "certification_process": "流程A",
                    "responsible_party_note": "责任人A",
                    "estimated_timeline_range": "2-4周",
                    "estimated_cost_range": "$500",
                })
            raise AssertionError(f"未预期的call_tag: {kw.get('call_tag')}")

        monkeypatch.setattr(node_deep_dive_mod, "ask_regpilot", _fake_ask)

        item = make_regulation_item(authority="a", name="X", status="normal", regulation_id="X_ID", snippet="已有摘要")
        result, log_entries = node_deep_dive_mod.deep_dive_one_item(item, "EU", "portable power bank", [], "test_run", set())

        assert result["sufficiency_status"] == "sufficient"
        assert result["test_items"] == ["测试1"]
        assert call_count["n"] == 2  # 1次sufficiency + 1次extraction

    def test_max_retries_exhausted_returns_insufficient_capped(self, monkeypatch):
        monkeypatch.setattr(config_loader, "get_regulation_meta", lambda m, r: {"status": "active"})
        call_count = {"n": 0}

        def _fake_ask(*a, **kw):
            call_count["n"] += 1
            # 每次next_query不同，避免触发原地打转分支，专测硬上限
            return json.dumps({"sufficient": False, "next_query": f"query_{call_count['n']}", "reasoning": "还不够"})

        monkeypatch.setattr(node_deep_dive_mod, "ask_regpilot", _fake_ask)

        item = make_regulation_item(authority="a", name="X", status="normal", regulation_id="X_ID")
        result, log_entries = node_deep_dive_mod.deep_dive_one_item(item, "EU", "portable power bank", [], "test_run", set())

        assert result["sufficiency_status"] == "insufficient_capped"
        assert call_count["n"] == node_deep_dive_mod.MAX_DEEP_DIVE_RETRIES + 1

    def test_loop_detected_stops_retry(self, monkeypatch):
        monkeypatch.setattr(config_loader, "get_regulation_meta", lambda m, r: {"status": "active"})
        call_count = {"n": 0}

        def _fake_ask(*a, **kw):
            call_count["n"] += 1
            # 连续返回同一query（大小写/空格不同但标准化后相同）
            return json.dumps({"sufficient": False, "next_query": "Same Query  ", "reasoning": "还不够"})

        monkeypatch.setattr(node_deep_dive_mod, "ask_regpilot", _fake_ask)

        item = make_regulation_item(authority="a", name="X", status="normal", regulation_id="X_ID")
        result, log_entries = node_deep_dive_mod.deep_dive_one_item(item, "EU", "portable power bank", [], "test_run", set())

        assert result["sufficiency_status"] == "insufficient_capped"
        assert call_count["n"] == 2, "第二次检测到重复query后应立即终止，不应有第三次调用"
        assert any(e["action"] == "loop_detected" for e in log_entries)

    def test_assessment_parse_failure_stops_immediately(self, monkeypatch):
        monkeypatch.setattr(config_loader, "get_regulation_meta", lambda m, r: {"status": "active"})
        call_count = {"n": 0}

        def _fake_ask(*a, **kw):
            call_count["n"] += 1
            return "not valid json"

        monkeypatch.setattr(node_deep_dive_mod, "ask_regpilot", _fake_ask)

        item = make_regulation_item(authority="a", name="X", status="normal", regulation_id="X_ID")
        result, log_entries = node_deep_dive_mod.deep_dive_one_item(item, "EU", "portable power bank", [], "test_run", set())

        assert result["sufficiency_status"] == "insufficient_capped"
        assert call_count["n"] == 1
        assert any(e["action"] == "assessment_parse_failed" for e in log_entries)

    def test_disputed_law_suppresses_structured_extraction(self, monkeypatch):
        # 回归锁定debug修正：disputed法规最终sufficient=True时，不应调用
        # _extract_structured_findings（省一次调用），sufficiency_status
        # 应改判为disputed_suppressed
        monkeypatch.setattr(config_loader, "get_regulation_meta",
                             lambda m, r: {"status": "disputed", "notes": "存疑"})
        extraction_called = {"hit": False}

        def _fake_ask(*a, **kw):
            if kw.get("call_tag") == "deep_dive_sufficiency":
                return json.dumps({"sufficient": True, "next_query": None, "reasoning": "够了"})
            if kw.get("call_tag") == "deep_dive_extraction":
                extraction_called["hit"] = True
                return json.dumps({})
            raise AssertionError("未预期调用")

        monkeypatch.setattr(node_deep_dive_mod, "ask_regpilot", _fake_ask)

        item = make_regulation_item(authority="a", name="LVD", status="attention", regulation_id="LVD_2014_35")
        result, log_entries = node_deep_dive_mod.deep_dive_one_item(item, "EU", "portable power bank", [], "test_run", set())

        assert result["sufficiency_status"] == "disputed_suppressed"
        assert extraction_called["hit"] is False
        assert result["test_items"] is None


class TestDeepDiveIsDisputed:
    """
    对应 deep_dive_one_item() 内部 is_disputed 三态判断（2026-08新增）：
        is_disputed = bool(regulation_meta and status=="disputed")
                      and regulation_id not in disputed_threshold_confirmed_ids

    与上面 test_disputed_law_suppresses_structured_extraction 的关系：那条
    测试锁定的是"disputed且未确认"这一种历史行为（回归锁，confirmed_ids
    传空集合，语义等价于"这个机制不存在"时的行为）。本类补齐三态穷尽覆盖
    （未确认抑制/已确认放行/非disputed不受影响），并把 disputed_threshold_
    confirmed_ids 作为显式被测参数传入，而不是隐式传空集合。
    """

    @pytest.fixture(autouse=True)
    def _mute_audit_and_search(self, monkeypatch):
        monkeypatch.setattr(node_deep_dive_mod, "record_deep_dive_audit", lambda **kw: None)
        monkeypatch.setattr(node_deep_dive_mod, "get_tavily_client", lambda: _EmptyTavilyClient())

    def _fake_ask_sufficient(self, extraction_called: dict):
        def _fake_ask(*a, **kw):
            if kw.get("call_tag") == "deep_dive_sufficiency":
                return json.dumps({"sufficient": True, "next_query": None, "reasoning": "够了"})
            if kw.get("call_tag") == "deep_dive_extraction":
                extraction_called["hit"] = True
                return json.dumps({
                    "test_items": ["测试1"], "certification_process": "流程A",
                    "responsible_party_note": "责任人A",
                    "estimated_timeline_range": "2-4周", "estimated_cost_range": "$500",
                })
            raise AssertionError(f"未预期的call_tag: {kw.get('call_tag')}")
        return _fake_ask

    def test_disputed_and_unconfirmed_suppresses_extraction(self, monkeypatch):
        monkeypatch.setattr(config_loader, "get_regulation_meta",
                             lambda m, r: {"status": "disputed", "notes": "存疑"})
        extraction_called = {"hit": False}
        monkeypatch.setattr(node_deep_dive_mod, "ask_regpilot", self._fake_ask_sufficient(extraction_called))

        item = make_regulation_item(authority="a", name="LVD", status="attention", regulation_id="LVD_2014_35")
        result, _ = node_deep_dive_mod.deep_dive_one_item(
            item, "EU", "portable power bank", [], "test_run", set(),  # ← 未确认：空集合
        )

        assert result["sufficiency_status"] == "disputed_suppressed"
        assert extraction_called["hit"] is False
        assert result["test_items"] is None

    def test_disputed_but_confirmed_allows_normal_extraction(self, monkeypatch):
        monkeypatch.setattr(config_loader, "get_regulation_meta",
                             lambda m, r: {"status": "disputed", "notes": "存疑"})
        extraction_called = {"hit": False}
        monkeypatch.setattr(node_deep_dive_mod, "ask_regpilot", self._fake_ask_sufficient(extraction_called))

        item = make_regulation_item(authority="a", name="LVD", status="attention", regulation_id="LVD_2014_35")
        result, _ = node_deep_dive_mod.deep_dive_one_item(
            item, "EU", "portable power bank", [], "test_run", {"LVD_2014_35"},  # ← 已被数值阈值确认适用
        )

        assert result["sufficiency_status"] == "sufficient"
        assert extraction_called["hit"] is True
        assert result["test_items"] == ["测试1"]

    def test_non_disputed_unaffected_regardless_of_confirmed_ids(self, monkeypatch):
        monkeypatch.setattr(config_loader, "get_regulation_meta", lambda m, r: {"status": "active"})
        extraction_called = {"hit": False}
        monkeypatch.setattr(node_deep_dive_mod, "ask_regpilot", self._fake_ask_sufficient(extraction_called))

        item = make_regulation_item(authority="a", name="EMC", status="normal", regulation_id="EMC_2014_30")
        # 非disputed法规：confirmed_ids是否包含该regulation_id对结果无意义，
        # is_disputed门槛由status决定，这里用空集合验证"不在集合里也不受影响"
        result, _ = node_deep_dive_mod.deep_dive_one_item(
            item, "EU", "portable power bank", [], "test_run", set(),
        )
        assert result["sufficiency_status"] == "sufficient"
        assert extraction_called["hit"] is True


# ── 六、node_deep_dive() 主循环 ──

class TestNodeDeepDive:
    @pytest.fixture(autouse=True)
    def _mock_market_config(self, monkeypatch):
        monkeypatch.setattr(config_loader, "load_market_config",
                             lambda market: {"official_sources": [{"domain": "eur-lex.europa.eu"}]})

    def test_expired_and_forced_retain_items_fully_skipped(self, monkeypatch):
        # 连should_deep_dive都不应被调用——主循环前置过滤条件
        # （status检查+is_forced_retain）在调用should_deep_dive之前就
        # 已经拦下这两类条目
        call_count = {"n": 0}
        original = node_deep_dive_mod.should_deep_dive

        def _spy(*a, **kw):
            call_count["n"] += 1
            return original(*a, **kw)

        monkeypatch.setattr(node_deep_dive_mod, "should_deep_dive", _spy)

        expired_item = make_regulation_item(authority="a", name="Expired", status="expired", regulation_id="E_ID")
        forced_item = make_regulation_item(authority="a", name="Forced", status="attention",
                                            regulation_id="F_ID", is_forced_retain=True)
        state = {
            "supplemented_regulations": [expired_item, forced_item],
            "target_market": "EU",
            "product_category": "portable power bank",
        }
        result = node_deep_dive_mod.node_deep_dive(state)

        assert call_count["n"] == 0
        assert result["deep_dive_results"] == {}

    def test_low_priority_item_without_regulation_id_no_placeholder(self):
        # regulation_id为空的条目不会写入占位记录（对应代码里`if regulation_id:`判断）
        item = make_regulation_item(authority="a", name="Noise", status="attention", regulation_id=None)
        state = {
            "supplemented_regulations": [item],
            "target_market": "EU",
            "product_category": "portable power bank",
        }
        result = node_deep_dive_mod.node_deep_dive(state)
        assert result["deep_dive_results"] == {}

    def test_forced_retain_with_regulation_id_still_skipped(self):
        item = make_regulation_item(authority="a", name="X", status="attention",
                                     regulation_id="X_ID", is_forced_retain=True)
        state = {
            "supplemented_regulations": [item],
            "target_market": "EU",
            "product_category": "portable power bank",
        }
        result = node_deep_dive_mod.node_deep_dive(state)
        assert result["deep_dive_results"] == {}

    def test_normal_item_invokes_deep_dive_one_item_and_aggregates(self, monkeypatch):
        fake_result = {
            "test_items": ["t1"], "certification_process": "p", "responsible_party_note": "r",
            "estimated_timeline_range": "2周", "estimated_cost_range": "$100",
            "sufficiency_status": "sufficient", "gap_iterations": 1,
            "skip_reason": None,
        }
        fake_log = [{"regulation_id": "X_ID", "iteration": 1, "action": "sufficient"}]
        call_args = {}

        def _fake_deep_dive_one_item(item, target_market, product_category, include_domains, run_id, disputed_threshold_confirmed_ids):
            call_args["item"] = item
            return fake_result, fake_log

        monkeypatch.setattr(node_deep_dive_mod, "deep_dive_one_item", _fake_deep_dive_one_item)

        item = make_regulation_item(authority="a", name="X", status="normal", regulation_id="X_ID")
        state = {
            "supplemented_regulations": [item],
            "target_market": "EU",
            "product_category": "portable power bank",
        }
        result = node_deep_dive_mod.node_deep_dive(state)

        assert result["deep_dive_results"]["X_ID"] == fake_result
        assert result["deep_dive_log"] == fake_log
        assert call_args["item"]["regulation_id"] == "X_ID"


# ── 八、llm_audit.py 新增函数（改用 tmp_path 隔离，风格说明见下）──

class TestRecordDeepDiveAudit:
    """
    与本文件里 TestReflectGapDrivenRetry 一类测试沿用的"真实写入 audit/
    目录、spy包裹原函数"风格不同，这组改用 monkeypatch AUDIT_DIR 指向
    tmp_path，避免pytest运行时把测试产生的审计记录写进仓库真实audit/
    目录、污染真实运行数据。两种风格并存，互不冲突，不要求把旧测试
    也改成这个风格。
    """

    @pytest.fixture(autouse=True)
    def _isolate_audit_dir(self, monkeypatch, tmp_path):
        monkeypatch.setattr(llm_audit, "AUDIT_DIR", tmp_path / "audit")
        self.tmp_path = tmp_path

    def test_writes_expected_fields(self):
        llm_audit.record_deep_dive_audit(
            run_id="test_run", call_tag="deep_dive_sufficiency",
            regulation_id="X_ID", market="EU", iteration=1,
            sufficient=True, next_query=None, reasoning="够了",
            trigger_reason="gap_assessment_normal",
        )
        out_file = (self.tmp_path / "audit") / "test_run.jsonl"
        assert out_file.exists()
        lines = out_file.read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert record["call_tag"] == "deep_dive_sufficiency"
        assert record["regulation_id"] == "X_ID"
        assert record["sufficient"] is True
        assert record["trigger_reason"] == "gap_assessment_normal"

    def test_round_tag_defaults_to_current_contextvar(self):
        llm_audit.set_audit_round("deep_dive")
        llm_audit.record_deep_dive_audit(
            run_id="test_run", call_tag="deep_dive_sufficiency",
            regulation_id="X_ID", market="EU", iteration=1,
            sufficient=False, next_query="q", reasoning="",
            trigger_reason="gap_assessment_normal",
        )
        out_file = (self.tmp_path / "audit") / "test_run.jsonl"
        record = json.loads(out_file.read_text(encoding="utf-8").strip().splitlines()[0])
        assert record["round"] == "deep_dive"

    def test_write_failure_does_not_raise(self, monkeypatch):
        def _broken_open(*a, **kw):
            raise OSError("disk full (simulated)")

        monkeypatch.setattr("builtins.open", _broken_open)
        # 不应抛出任何异常——审计写入失败不能拖垮主流程
        llm_audit.record_deep_dive_audit(
            run_id="test_run", call_tag="deep_dive_sufficiency",
            regulation_id="X_ID", market="EU", iteration=1,
            sufficient=True, next_query=None, reasoning="",
            trigger_reason="gap_assessment_normal",
        )


# ── 九、graph.py（结构性断言）──

class TestGraphTopology:
    """
    ⚠️ 这组测试依赖 LangGraph compiled graph 的 get_graph().nodes/.edges
    API（用于绘图/内省），我没有你的真实LangGraph版本环境验证过属性名
    是否完全一致。如果本地跑起来报 AttributeError，把报错贴给我，我按
    实际版本调整。

    2026-08 重写：hitl_gate 节点已删除，main_graph 现在 deep_dive 直连
    report；parse_graph 新增 clarify_market_category/attribute_gateway 两个节点，
    旧断言（断言 hitl_gate 存在）与新拓扑直接矛盾，必须重写而非修补。
    """

    def test_main_graph_contains_deep_dive_but_no_hitl_gate_node(self):
        compiled = graph_mod.build_graph()
        node_names = set(compiled.get_graph().nodes.keys())
        assert "deep_dive" in node_names
        assert "hitl_gate" not in node_names

    def test_main_graph_edge_sequence_reflect_deep_dive_report(self):
        compiled = graph_mod.build_graph()
        edges = {(e.source, e.target) for e in compiled.get_graph().edges}
        assert ("reflect", "deep_dive") in edges
        assert ("deep_dive", "report") in edges
        assert ("deep_dive", "hitl_gate") not in edges

    def test_main_graph_accepts_checkpointer_kwarg(self):
        # 只验证参数能被接受、无checkpointer场景编译不报错；真实SqliteSaver
        # 场景下的checkpointer行为属于B类，由手动验证清单覆盖
        compiled = graph_mod.build_graph(checkpointer=None)
        assert compiled is not None

    def test_parse_graph_contains_clarify_and_attribute_gateway_nodes(self):
        compiled = graph_mod.build_parse_graph()
        node_names = set(compiled.get_graph().nodes.keys())
        assert "parse_input" in node_names
        assert "clarify_market_category" in node_names
        assert "attribute_gateway" in node_names

    def test_parse_graph_clarify_loops_back_to_parse_input(self):
        compiled = graph_mod.build_parse_graph()
        edges = {(e.source, e.target) for e in compiled.get_graph().edges}
        assert ("clarify_market_category", "parse_input") in edges

    def test_parse_graph_accepts_checkpointer_kwarg(self):
        compiled = graph_mod.build_parse_graph(checkpointer=None)
        assert compiled is not None


# ── 十、orchestrator_graph.py 纯函数部分 ──

class TestBuildOrchestratorRunId:
    def test_format_contains_prefix_and_category_slug(self, monkeypatch):
        # orchestrator_graph.py 里 `from src.config_loader import
        # get_category_slug` 创建的是本模块自己的名字，patch要patch
        # orchestrator_graph_mod，不是config_loader
        monkeypatch.setattr(orchestrator_graph_mod, "get_category_slug", lambda c: "powerbank")
        run_id = orchestrator_graph_mod.build_orchestrator_run_id("portable power bank")
        assert run_id.startswith("multi_powerbank_")


market_branch_worker_mod = importlib.import_module("src.market_branch_worker")
node_report_mod = importlib.import_module("src.nodes.node_report")
report_summary_utils_mod = importlib.import_module("src.utils.report_summary_utils")


# ── 二、market_branch_worker.py 纯函数部分 ──

class TestFinalizeMarketResult:
    def test_success_writes_report_and_snapshot_returns_ok_status(self, tmp_path, monkeypatch):
        monkeypatch.setattr(market_branch_worker_mod, "collect_run_metrics", lambda *a, **kw: None)
        final_state = {"final_report": "# 报告内容", "target_market": "欧盟"}

        result = market_branch_worker_mod._finalize_market_result(
            final_state, tmp_path, "test_sub_run", "EU",
        )

        assert result == {"market_code": "EU", "status": "ok", "final_state": final_state}
        assert (tmp_path / "report.md").read_text(encoding="utf-8") == "# 报告内容"
        snapshot_content = json.loads((tmp_path / "state_snapshot.json").read_text(encoding="utf-8"))
        assert snapshot_content["target_market"] == "欧盟"

    def test_metrics_collection_failure_does_not_propagate(self, tmp_path, monkeypatch):
        def _raise(*a, **kw):
            raise RuntimeError("metrics collector boom")

        monkeypatch.setattr(market_branch_worker_mod, "collect_run_metrics", _raise)
        final_state = {"final_report": "# 报告内容"}

        # 不应抛出异常，报告仍应正常落盘
        result = market_branch_worker_mod._finalize_market_result(
            final_state, tmp_path, "test_sub_run", "EU",
        )
        assert result["status"] == "ok"
        assert (tmp_path / "report.md").exists()

    def test_file_write_failure_does_not_propagate_still_returns_ok(self, tmp_path, monkeypatch):
        monkeypatch.setattr(market_branch_worker_mod, "collect_run_metrics", lambda *a, **kw: None)
        # final_state 缺少 final_report 键 → 写入阶段 final_state["final_report"]
        # 会抛 KeyError，验证该异常被内部 try/except 吞掉，不向上抛出
        final_state = {}

        result = market_branch_worker_mod._finalize_market_result(
            final_state, tmp_path, "test_sub_run", "EU",
        )
        assert result["status"] == "ok"
        assert not (tmp_path / "report.md").exists()


# ══════════════════════════════════════════════════════════════════════
# 十一、disputed_threshold 结构化阈值判断全链路（2026-08新增）
# ══════════════════════════════════════════════════════════════════════
# 覆盖范围：config_loader.evaluate_disputed_threshold()（纯函数）→
# node_attribute_gateway.py（parse_graph内部澄清网关）→
# node_clarify_market_category.py（轻量中断节点）→
# graph.py 两条条件边（_route_after_parse_input / _route_after_attribute_gateway）→
# validate_config.py 检查7/8（配置完整性）→ disputed_threshold_overridden
# 标记在审计链路上的透传（record_relevance_audit/record_gap_assessment_audit）→
# record_parse_input_audit() 自身字段结构。
# node_plan.py 的二次过滤见 TestNodePlanDisputedThresholdFilter（已插入前方
# TestNodePlanPriorityScoring 之后）；node_deep_dive.py 的 is_disputed 三态见
# TestDeepDiveIsDisputed（已插入前方 TestDeepDiveOneItem 之后）——两处按
# "就近原则"放在各自节点既有测试旁边，不塞进本节。

class TestEvaluateDisputedThreshold:
    """
    对应 config_loader.evaluate_disputed_threshold()：纯函数，三态判断
    （applies/not_applies/unconfirmed）+ 边界值精确落点 + 配置不完整防御分支。
    用真实 LVD_2014_35 的阈值形状（attribute=voltage_v, boundaries=[75]）
    做断言依据，因为这是当前唯一真实用例，脱离真实形状测试意义不大。
    """

    def _lvd_threshold(self):
        return {
            "attribute": "voltage_v", "unit": "V", "value_kind": "DC",
            "boundaries": [75],
            "segments": [
                {"range": "<75", "applies": False, "note": "低于75V DC不适用LVD"},
                {"range": ">=75", "applies": True, "note": "适用LVD"},
            ],
        }

    def test_value_below_boundary_returns_not_applies(self):
        outcome, judgment = config_loader.evaluate_disputed_threshold(
            self._lvd_threshold(), {"voltage_v": 5},
        )
        assert outcome == "not_applies"
        assert judgment["applies"] is False
        assert judgment["user_value"] == 5
        assert judgment["note"] == "低于75V DC不适用LVD"

    def test_value_above_boundary_returns_applies(self):
        outcome, judgment = config_loader.evaluate_disputed_threshold(
            self._lvd_threshold(), {"voltage_v": 80},
        )
        assert outcome == "applies"
        assert judgment["applies"] is True

    def test_value_exactly_on_boundary_falls_into_last_segment(self):
        # 实现是 `segments[0] if user_value < boundaries[0] else segments[-1]`，
        # 等于边界值时不满足严格小于，落最后一段（>=75 → applies）
        outcome, judgment = config_loader.evaluate_disputed_threshold(
            self._lvd_threshold(), {"voltage_v": 75},
        )
        assert outcome == "applies"
        assert judgment["applies"] is True

    def test_missing_attribute_value_returns_unconfirmed(self):
        outcome, judgment = config_loader.evaluate_disputed_threshold(
            self._lvd_threshold(), {},  # product_attributes里完全没有voltage_v
        )
        assert outcome == "unconfirmed"
        assert judgment["user_value"] is None
        assert judgment["applies"] is None
        assert judgment["note"] is None

    def test_incomplete_config_missing_boundaries_defensive_branch(self):
        broken = {"attribute": "voltage_v", "unit": "V", "boundaries": [], "segments": []}
        outcome, judgment = config_loader.evaluate_disputed_threshold(
            broken, {"voltage_v": 80},
        )
        assert outcome == "unconfirmed"
        assert judgment["applies"] is None
        assert "配置不完整" in judgment["note"]

    def test_judgment_always_carries_attribute_and_boundary(self):
        # judgment结构在三态下都应包含attribute/boundary这两个可追溯字段
        for attrs in ({"voltage_v": 5}, {"voltage_v": 80}, {}):
            _, judgment = config_loader.evaluate_disputed_threshold(self._lvd_threshold(), attrs)
            assert judgment["attribute"] == "voltage_v"
            assert judgment["boundary"] == [75]


class TestValidateConfigDisputedThreshold:
    """
    对应 validate_config.py 检查7/8（disputed_threshold.attribute 必须已注册
    且 type=numeric；boundaries长度必须等于segments长度-1）。

    用 tmp_path 构造最小化yaml，monkeypatch validate_config模块自身的
    CONFIG_PATH——该模块用 `from src.config_loader import CONFIG_PATH` 直接
    导入了一份独立绑定，patch config_loader.CONFIG_PATH对它不生效（同一类
    问题在 llm_audit.py 阈值常量副本那里也出现过，是刻意的架构代价）。
    同时把 get_known_url_anchors 打桩为no-op——该函数走的是真实生产
    config_loader.CONFIG_PATH（本类不触碰这个绑定），不打桩的话生产yaml的
    校验副作用会混入本类断言的 issues 列表。
    """

    @pytest.fixture(autouse=True)
    def _isolate(self, monkeypatch):
        monkeypatch.setattr(validate_config_mod, "get_known_url_anchors", lambda: None)

    def _write_yaml(self, tmp_path, product_attribute_schema, disputed_threshold, monkeypatch):
        config = {
            "PRODUCT_ATTRIBUTE_SCHEMA": product_attribute_schema,
            "TESTMARKET_X": {
                "tier": 1,
                "official_sources": [],
                "regulations": [{
                    "id": "TEST_DT_REG", "name": "Test Disputed Threshold Regulation",
                    "disputed_threshold": disputed_threshold,
                }],
                "seed_queries": [],
                "language": "EN",
            },
        }
        yaml_path = tmp_path / "test_markets.yaml"
        yaml_path.write_text(yaml.dump(config, allow_unicode=True), encoding="utf-8")
        monkeypatch.setattr(validate_config_mod, "CONFIG_PATH", yaml_path)

    def test_unregistered_attribute_is_hard_error(self, tmp_path, monkeypatch):
        self._write_yaml(
            tmp_path,
            product_attribute_schema={},  # voltage_v 完全未注册
            disputed_threshold={"attribute": "voltage_v", "boundaries": [75],
                                 "segments": [{"applies": False}, {"applies": True}]},
            monkeypatch=monkeypatch,
        )
        issues = validate_config_mod.validate_markets_config()
        assert any("未注册属性" in i and "voltage_v" in i for i in issues)

    def test_registered_but_not_numeric_type_is_hard_error(self, tmp_path, monkeypatch):
        self._write_yaml(
            tmp_path,
            product_attribute_schema={"voltage_v": {"status": "active", "type": "boolean"}},
            disputed_threshold={"attribute": "voltage_v", "boundaries": [75],
                                 "segments": [{"applies": False}, {"applies": True}]},
            monkeypatch=monkeypatch,
        )
        issues = validate_config_mod.validate_markets_config()
        assert any("type: numeric" in i for i in issues)

    def test_boundaries_segments_length_mismatch_is_hard_error(self, tmp_path, monkeypatch):
        self._write_yaml(
            tmp_path,
            product_attribute_schema={"voltage_v": {"status": "active", "type": "numeric"}},
            disputed_threshold={"attribute": "voltage_v", "boundaries": [75],
                                 "segments": [{"applies": False}]},  # 应为2段，只给1段
            monkeypatch=monkeypatch,
        )
        issues = validate_config_mod.validate_markets_config()
        assert any("boundaries 长度" in i for i in issues)

    def test_well_formed_disputed_threshold_produces_no_issues(self, tmp_path, monkeypatch):
        self._write_yaml(
            tmp_path,
            product_attribute_schema={"voltage_v": {"status": "active", "type": "numeric"}},
            disputed_threshold={"attribute": "voltage_v", "boundaries": [75],
                                 "segments": [{"applies": False}, {"applies": True}]},
            monkeypatch=monkeypatch,
        )
        issues = validate_config_mod.validate_markets_config()
        assert issues == []


class TestNodeAttributeGateway:
    """
    对应 node_attribute_gateway.py：disputed_threshold三态判断在parse_graph
    内部的前置澄清流程编排（applies/not_applies直接判定不问、unconfirmed且
    未拒答时打包interrupt()、opted_out直接落unconfirmed不问、达轮数上限
    强制收尾、单批数量上限的批次/溢出切分）。

    除"批次切分"一条外，均使用生产 markets.yaml 里唯一的真实
    disputed_threshold用例（EU市场的LVD_2014_35，attribute=voltage_v，
    阈值75），不额外构造测试yaml——node_attribute_gateway.py本身只通过
    config_loader.load_market_config()/get_disputed_threshold_regulations()
    间接读取市场配置，用真实数据更贴近实际运行路径，且不需要为此新增
    markets_test.yaml条目。
    """

    def _no_interrupt_guard(self, monkeypatch):
        def _fail_if_called(payload):
            raise AssertionError(f"不应调用interrupt()，收到payload：{payload}")
        monkeypatch.setattr("langgraph.types.interrupt", _fail_if_called)

    def test_no_candidates_in_target_markets_returns_empty_judgments(self, monkeypatch):
        self._no_interrupt_guard(monkeypatch)
        state = {"target_markets": ["US"], "product_attributes": {}}
        result = node_attribute_gateway_mod.node_attribute_gateway(state)

        assert result["disputed_threshold_judgments"] == {}
        assert result["pending_attribute_questions"] is None

    def test_known_value_applies_confirmed_without_interrupt(self, monkeypatch):
        self._no_interrupt_guard(monkeypatch)
        state = {"target_markets": ["EU"], "product_attributes": {"voltage_v": 80}}
        result = node_attribute_gateway_mod.node_attribute_gateway(state)

        judgment = result["disputed_threshold_judgments"]["LVD_2014_35"]
        assert judgment["outcome"] == "applies"
        assert result["pending_attribute_questions"] is None

    def test_known_value_not_applies_excluded_without_interrupt(self, monkeypatch):
        self._no_interrupt_guard(monkeypatch)
        state = {"target_markets": ["EU"], "product_attributes": {"voltage_v": 5}}
        result = node_attribute_gateway_mod.node_attribute_gateway(state)

        judgment = result["disputed_threshold_judgments"]["LVD_2014_35"]
        assert judgment["outcome"] == "not_applies"
        assert result["pending_attribute_questions"] is None

    def test_opted_out_attribute_skips_pending_lands_unconfirmed(self, monkeypatch):
        self._no_interrupt_guard(monkeypatch)
        state = {
            "target_markets": ["EU"], "product_attributes": {},
            "opted_out_attributes": ["voltage_v"],
        }
        result = node_attribute_gateway_mod.node_attribute_gateway(state)

        judgment = result["disputed_threshold_judgments"]["LVD_2014_35"]
        assert judgment["outcome"] == "unconfirmed"
        assert judgment["source"] is None  # ← _judgment_with_source() 的bug修复点：
                                            #   unconfirmed时不应落到任何默认字符串
        assert result["pending_attribute_questions"] is None

    def test_unconfirmed_not_opted_out_triggers_interrupt_and_accumulates_answer(self, monkeypatch):
        captured_payload = {}

        def _fake_interrupt(payload):
            captured_payload.update(payload)
            return "电压是80V"

        monkeypatch.setattr("langgraph.types.interrupt", _fake_interrupt)

        state = {
            "target_markets": ["EU"], "product_attributes": {},
            "raw_user_input": "充电宝卖欧盟",
        }
        result = node_attribute_gateway_mod.node_attribute_gateway(state)

        assert captured_payload["stage"] == "attribute_clarification"
        assert captured_payload["round"] == 1
        assert len(captured_payload["questions"]) == 1
        assert captured_payload["questions"][0]["regulation_id"] == "LVD_2014_35"

        assert result["raw_user_input"] == "充电宝卖欧盟 电压是80V"
        assert result["attribute_clarification_round"] == 1
        assert result["pending_attribute_questions"] == captured_payload["questions"]
        # ← 需要新一轮时，本次已算出的judgments不回写State（下次重新计算即可，
        #   见node_attribute_gateway.py该分支return语句的文档字符串说明）
        assert "disputed_threshold_judgments" not in result

    def test_round_limit_reached_forces_unconfirmed_without_interrupt(self, monkeypatch):
        self._no_interrupt_guard(monkeypatch)
        state = {
            "target_markets": ["EU"], "product_attributes": {},
            "attribute_clarification_round": node_attribute_gateway_mod.MAX_ATTRIBUTE_CLARIFICATION_ROUNDS,
        }
        result = node_attribute_gateway_mod.node_attribute_gateway(state)

        judgment = result["disputed_threshold_judgments"]["LVD_2014_35"]
        assert judgment["outcome"] == "unconfirmed"
        assert result["pending_attribute_questions"] is None

    def test_batch_and_overflow_split_when_pending_exceeds_max_per_batch(self, monkeypatch):
        # 构造25个虚构候选，验证单批上限切分逻辑本身，不依赖真实yaml能否
        # 凑出这么多disputed_threshold条目——直接对 _collect_candidates 打桩，
        # 与生产配置解耦。
        fake_candidates = {
            f"FAKE_REG_{i}": {
                "id": f"FAKE_REG_{i}", "name": f"Fake Regulation {i}",
                "disputed_threshold": {
                    "attribute": "voltage_v", "unit": "V", "boundaries": [75],
                    "segments": [{"range": "<75", "applies": False, "note": ""},
                                 {"range": ">=75", "applies": True, "note": ""}],
                },
            }
            for i in range(25)
        }
        monkeypatch.setattr(node_attribute_gateway_mod, "_collect_candidates", lambda markets: fake_candidates)
        monkeypatch.setattr("langgraph.types.interrupt", lambda payload: "不知道")

        state = {"target_markets": ["EU"], "product_attributes": {}}
        result = node_attribute_gateway_mod.node_attribute_gateway(state)

        assert len(result["pending_attribute_questions"]) == node_attribute_gateway_mod.MAX_ATTRIBUTE_QUESTIONS_PER_BATCH


class TestNodeClarifyMarketCategory:
    """
    对应 node_clarify_market_category.py：轻量中断节点，只做"拼接用户下一轮
    原话到raw_user_input + clarification_round自增"，不做任何解析。
    """

    def test_interrupt_payload_carries_clarification_reasons(self, monkeypatch):
        captured_payload = {}

        def _fake_interrupt(payload):
            captured_payload.update(payload)
            return "我说的是欧盟"

        monkeypatch.setattr("langgraph.types.interrupt", _fake_interrupt)

        state = {
            "raw_user_input": "充电宝卖某个地方",
            "clarification_reasons": ["无法识别目标市场"],
            "clarification_round": 0,
        }
        result = node_clarify_market_category_mod.node_clarify_market_category(state)

        assert captured_payload == {"stage": "market_category", "reasons": ["无法识别目标市场"]}
        assert result["raw_user_input"] == "充电宝卖某个地方 我说的是欧盟"
        assert result["clarification_round"] == 1

    def test_missing_clarification_reasons_defaults_to_empty_list(self, monkeypatch):
        monkeypatch.setattr("langgraph.types.interrupt", lambda payload: "答案")
        result = node_clarify_market_category_mod.node_clarify_market_category({})

        assert result["clarification_round"] == 1
        assert result["raw_user_input"] == "答案"

    def test_round_increments_from_existing_value(self, monkeypatch):
        monkeypatch.setattr("langgraph.types.interrupt", lambda payload: "答案")
        state = {"clarification_round": 2, "raw_user_input": "已有内容"}
        result = node_clarify_market_category_mod.node_clarify_market_category(state)
        assert result["clarification_round"] == 3


class TestRouteAfterParseInput:
    """对应 graph._route_after_parse_input() 三分支条件边。"""

    def test_parse_success_routes_to_attribute_gateway(self):
        state = {"needs_clarification": False}
        assert graph_mod._route_after_parse_input(state) == "attribute_gateway"

    def test_parse_failed_under_round_limit_routes_to_clarify(self):
        state = {"needs_clarification": True, "clarification_round": 0}
        assert graph_mod._route_after_parse_input(state) == "clarify_market_category"

    def test_parse_failed_at_round_limit_routes_to_end(self):
        from langgraph.graph import END
        # MAX_CLARIFICATION_ROUNDS=3，允许的追问循环上限是 MAX-1=2
        state = {"needs_clarification": True,
                 "clarification_round": graph_mod.MAX_CLARIFICATION_ROUNDS - 1}
        assert graph_mod._route_after_parse_input(state) == END

    def test_parse_failed_missing_round_defaults_to_zero_routes_to_clarify(self):
        # clarification_round缺省时按0处理，不应误判为已超限
        state = {"needs_clarification": True}
        assert graph_mod._route_after_parse_input(state) == "clarify_market_category"


class TestRouteAfterAttributeGateway:
    """对应 graph._route_after_attribute_gateway() 二分支条件边。"""

    def test_pending_questions_routes_back_to_parse_input(self):
        state = {"pending_attribute_questions": [{"regulation_id": "LVD_2014_35"}]}
        assert graph_mod._route_after_attribute_gateway(state) == "parse_input"

    def test_no_pending_questions_routes_to_end(self):
        from langgraph.graph import END
        state = {"pending_attribute_questions": None}
        assert graph_mod._route_after_attribute_gateway(state) == END

    def test_empty_list_pending_questions_routes_to_end(self):
        from langgraph.graph import END
        # 空列表在Python里是falsy，与None行为一致，不应被误判为"有待澄清"
        state = {"pending_attribute_questions": []}
        assert graph_mod._route_after_attribute_gateway(state) == END


class TestDisputedThresholdOverriddenAudit:
    """
    对应 disputed_threshold_overridden 标记在审计链路上的透传：
    score_relevance() → record_relevance_audit()（node_validate.py调用点），
    reflect_item_with_gap_retry() → record_gap_assessment_audit()（node_reflect.py
    调用点）。只测"标记有没有被正确透传"，不重复测should_audit()自身的
    采样判断（已由TestScoreRelevanceFastFullRouting等既有测试覆盖）。
    """

    def test_score_relevance_passes_flag_through_to_record_relevance_audit(self, monkeypatch):
        # 强制should_audit()必定触发，隔离"是否被采样"这个独立判断，
        # 只验证一旦触发，flag是否被原样传给record_relevance_audit()
        monkeypatch.setattr(node_validate, "should_audit", lambda **kw: "identity_signal_conflict")

        audit_calls = []
        monkeypatch.setattr(node_validate, "record_relevance_audit",
                             lambda **kw: audit_calls.append(kw))

        def _fake_ask(*a, **kw):
            if kw.get("return_meta"):
                return "1", "stop"
            return "1"
        monkeypatch.setattr(node_validate, "ask_regpilot", _fake_ask)

        item = make_raw_item(
            name="LVD", regulation_id="LVD_2014_35", authority_level="A",
            title_prefilter_passed=True,
        )
        node_validate.score_relevance(
            item, product_category="充电宝", target_market="欧盟",
            regulation_meta=None, disputed_threshold_overridden=True,
        )

        assert len(audit_calls) == 1
        assert audit_calls[0]["disputed_threshold_overridden"] is True

    def test_score_relevance_default_flag_is_false(self, monkeypatch):
        monkeypatch.setattr(node_validate, "should_audit", lambda **kw: "identity_signal_conflict")
        audit_calls = []
        monkeypatch.setattr(node_validate, "record_relevance_audit",
                             lambda **kw: audit_calls.append(kw))

        def _fake_ask(*a, **kw):
            if kw.get("return_meta"):
                return "1", "stop"
            return "1"
        monkeypatch.setattr(node_validate, "ask_regpilot", _fake_ask)

        item = make_raw_item(name="EMC", regulation_id="EMC_2014_30", authority_level="A")
        node_validate.score_relevance(item, product_category="充电宝", target_market="欧盟")

        assert audit_calls[0]["disputed_threshold_overridden"] is False

    def _gap_scaffold(self, monkeypatch, audit_calls):
        # score_relevance()（reflect_one_item()内部会调用）与_assess_gap()各自
        # 引用不同模块命名空间里的ask_regpilot，两处都要打桩——与既有
        # TestReflectGapDrivenRetry.test_gap_assessment_audit_called_for_every_attempt
        # 完全同源的两处patch，缺一处会打真实LLM请求。
        def _fake_ask_validate(*args, **kwargs):
            if kwargs.get("return_meta"):
                return "1", "stop"
            return "1"
        monkeypatch.setattr(node_validate, "ask_regpilot", _fake_ask_validate)

        def _fake_ask_gap(*args, **kwargs):
            return json.dumps({"gap_type": "scope_clarification", "missing_entity": "补充信息"})
        monkeypatch.setattr(node_reflect, "ask_regpilot", _fake_ask_gap)
        monkeypatch.setattr(node_reflect, "get_authority_level", lambda domain: "S")
        monkeypatch.setattr(node_reflect, "determine_status", lambda *a, **kw: "attention")
        monkeypatch.setattr(node_reflect, "record_gap_assessment_audit",
                             lambda **kw: audit_calls.append(kw))

    def _gap_item_and_regulation_list(self):
        item = make_regulation_item(
            name="LVD", authority="Test Authority",
            source_url="https://old.example.com/lvd", domain="old.example.com",
            snippet="旧摘要", status="attention", confidence=50.0,
            authority_level="S", regulation_id="LVD_2014_35",
        )
        regulation_list = [{"id": "LVD_2014_35", "name": "LVD", "search_query": "lvd query"}]
        return item, regulation_list

    def test_gap_assessment_audit_flag_true_when_regulation_id_confirmed(self, monkeypatch):
        audit_calls = []
        self._gap_scaffold(monkeypatch, audit_calls)
        item, regulation_list = self._gap_item_and_regulation_list()

        client = _ScriptedSequentialClient(scripted_results=[
            [{"title": "候选", "url": "https://example.com/v1",
              "content": "仍不充分", "raw_content": "仍不充分"}],
        ] * 3)

        node_reflect.reflect_item_with_gap_retry(
            client, item, official_sources=[], product_category="测试品类",
            target_market="测试市场", include_domains=[],
            regulation_list=regulation_list, is_planned=True,
            disputed_threshold_confirmed_ids={"LVD_2014_35"},
        )

        assert len(audit_calls) >= 1
        assert audit_calls[0]["disputed_threshold_overridden"] is True

    def test_gap_assessment_audit_flag_false_when_regulation_id_not_confirmed(self, monkeypatch):
        audit_calls = []
        self._gap_scaffold(monkeypatch, audit_calls)
        item, regulation_list = self._gap_item_and_regulation_list()

        client = _ScriptedSequentialClient(scripted_results=[
            [{"title": "候选", "url": "https://example.com/v1",
              "content": "仍不充分", "raw_content": "仍不充分"}],
        ] * 3)

        node_reflect.reflect_item_with_gap_retry(
            client, item, official_sources=[], product_category="测试品类",
            target_market="测试市场", include_domains=[],
            regulation_list=regulation_list, is_planned=True,
            disputed_threshold_confirmed_ids=set(),  # ← 未确认
        )

        assert len(audit_calls) >= 1
        assert audit_calls[0]["disputed_threshold_overridden"] is False


class TestRecordParseInputAudit:
    """
    对应 llm_audit.record_parse_input_audit()：node_parse_input() 的唯一
    审计入口，用 outcome 字段区分两种不同shape的parsed_summary，不拆成
    两个函数。本类只单测该函数自身的字段结构与写入行为，不测
    node_parse_input.py 三处调用点各自应该传入哪个trigger_reason——那部分
    是该节点自身解析分支的正确性问题，留给 test_node_parse_input.py 的
    集成测试覆盖，不在本文件重复。
    """

    @pytest.fixture(autouse=True)
    def _isolate_audit_dir(self, monkeypatch, tmp_path):
        monkeypatch.setattr(llm_audit, "AUDIT_DIR", tmp_path / "audit")
        self.tmp_path = tmp_path

    def _read_record(self):
        out_file = (self.tmp_path / "audit") / "test_run.jsonl"
        lines = out_file.read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 1
        return json.loads(lines[0])

    def _resolved_summary(self):
        return {
            "target_markets": ["EU"], "product_category": "portable power bank",
            "mentioned_attributes": {"voltage_v": 80}, "sales_mode": None,
            "sales_scale": None, "unmapped_user_context": None,
            "newly_declined_attributes": [],
        }

    def test_resolved_outcome_writes_full_parsed_summary_shape(self):
        parsed_summary = self._resolved_summary()
        llm_audit.record_parse_input_audit(
            run_id="test_run", trigger_reason="initial_parse", outcome="resolved",
            raw_user_input="充电宝卖欧盟，电压80V", llm_raw_output="{...}",
            parsed_summary=parsed_summary,
        )
        record = self._read_record()
        assert record["call_tag"] == "parse_input_extraction"
        assert record["trigger_reason"] == "initial_parse"
        assert record["outcome"] == "resolved"
        assert record["regulation_id"] is None  # ← 恒为None：本记录不以单条法规为中心
        assert record["parsed_summary"] == parsed_summary
        assert record["raw_user_input"] == "充电宝卖欧盟，电压80V"

    def test_needs_clarification_outcome_writes_alternate_shape(self):
        parsed_summary = {
            "market_codes_raw": [], "category_canonical_raw": None,
            "missing": ["target_markets"], "reasons": ["无法识别目标市场"],
        }
        llm_audit.record_parse_input_audit(
            run_id="test_run", trigger_reason="market_category_clarification_parse",
            outcome="needs_clarification",
            raw_user_input="随便什么产品", llm_raw_output="{...}",
            parsed_summary=parsed_summary,
        )
        record = self._read_record()
        assert record["outcome"] == "needs_clarification"
        # 两种outcome的parsed_summary shape刻意不统一（字段集合完全不同），
        # 这里验证不会被错误拍平/合并成同一套字段
        assert record["parsed_summary"] == parsed_summary
        assert "target_markets" not in record["parsed_summary"]

    def test_attribute_clarification_round_field_present(self):
        llm_audit.record_parse_input_audit(
            run_id="test_run", trigger_reason="attribute_clarification_response_parse",
            outcome="resolved", raw_user_input="80V", llm_raw_output="{...}",
            parsed_summary=self._resolved_summary(),
            attribute_clarification_round=2,
        )
        record = self._read_record()
        assert record["attribute_clarification_round"] == 2

    def test_round_tag_defaults_to_current_contextvar(self):
        llm_audit.set_audit_round("primary")
        llm_audit.record_parse_input_audit(
            run_id="test_run", trigger_reason="initial_parse", outcome="resolved",
            raw_user_input="x", llm_raw_output="{}",
            parsed_summary=self._resolved_summary(),
        )
        record = self._read_record()
        assert record["round"] == "primary"

    def test_write_failure_does_not_raise(self, monkeypatch):
        def _broken_open(*a, **kw):
            raise OSError("disk full (simulated)")
        monkeypatch.setattr("builtins.open", _broken_open)
        # 不应抛出任何异常——审计写入失败不能拖垮主流程，与
        # record_relevance_audit()/record_deep_dive_audit() 同一原则
        llm_audit.record_parse_input_audit(
            run_id="test_run", trigger_reason="initial_parse", outcome="resolved",
            raw_user_input="x", llm_raw_output="{}",
            parsed_summary=self._resolved_summary(),
        )


class TestRenderDeepDiveBlockDisputedSuppressed:
    """
    2026-08 重写：原类名含WithHitl后缀，因 _render_hitl_note() 已删除而
    去掉；保留 disputed_suppressed 分支本身的抑制提示断言不变（触发条件
    未变），去掉已不存在的 HITL note 断言。
    """
    def test_disputed_suppressed_renders_suppression_notice(self):
        dd = {"sufficiency_status": "disputed_suppressed"}
        text = node_report_mod._render_deep_dive_block(dd)
        assert "适用性本身存在已知争议" in text