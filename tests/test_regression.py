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
  - ENABLE_PLAN_LLM_ANALYSIS 等开关在测试内部显式覆盖，不依赖代码当前的
    生产默认值——已实现但暂时关闭的路径同样需要测试兜底
"""

import json
import importlib
import pytest
from pathlib import Path
from unittest.mock import patch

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

    # 注意：这里只 patch node_validate.ask_regpilot 一处就够了。
    # node_reflect.py 并没有自己 import ask_regpilot——它是直接复用
    # node_validate.py 里的 score_relevance / score_regulation_level 等函数
    # （见 node_reflect.py 顶部 `from src.nodes.node_validate import (...)`）。
    # 这些函数体内查找 ask_regpilot 时，走的是它们"定义时所在模块"
    # （即 node_validate）的全局命名空间，而不是调用方（node_reflect）的
    # 命名空间。所以 patch node_validate.ask_regpilot 对两边同时生效；
    # 之前多写的 `monkeypatch.setattr(node_reflect, "ask_regpilot", ...)`
    # 是错误的 patch 目标（node_reflect 命名空间里根本没有这个名字），
    # 应删除，不能通过换个写法"修复"它。
    monkeypatch.setattr(node_validate, "ask_regpilot", _fake_ask_regpilot)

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
# 三、node_plan() 的 ENABLE_PLAN_LLM_ANALYSIS 开关与降级路径
# ══════════════════════════════════════════════════════════════════════

class TestNodePlanLLMSwitch:
    """
    覆盖三种场景，均显式设置开关值，不依赖代码当前的生产默认值：
      1. 开关关闭 → 不应调用 ask_regpilot，直接走 yaml 原始清单
      2. 开关开启 + LLM返回合法JSON → 按LLM结果重排序
      3. 开关开启 + LLM返回非法JSON → 降级为 yaml 原始清单（与开关关闭时行为一致）
    """

    @pytest.fixture(autouse=True)
    def _use_test_yaml(self, monkeypatch):
        monkeypatch.setattr(config_loader, "CONFIG_PATH", TEST_YAML_PATH)

    def _base_state(self):
        return {"target_market": "TESTMARKET_A", "product_category": "test_category"}

    def _raw_ids(self):
        mc = config_loader.load_market_config("TESTMARKET_A")
        return [r["id"] for r in config_loader.get_regulation_dicts(mc)]

    def test_switch_off_skips_llm_call(self, monkeypatch):
        monkeypatch.setattr(node_plan_mod, "ENABLE_PLAN_LLM_ANALYSIS", False)
        called = {"hit": False}

        def _fake_ask(*args, **kwargs):
            called["hit"] = True
            return ""

        monkeypatch.setattr(node_plan_mod, "ask_regpilot", _fake_ask)
        result = node_plan_mod.node_plan(self._base_state())

        assert called["hit"] is False, "开关关闭时不应该调用 ask_regpilot"
        assert result["plan_metadata"]["priority_analysis"] == []
        assert [r["id"] for r in result["regulation_list"]] == self._raw_ids()

    def test_switch_on_valid_json_reorders(self, monkeypatch):
        monkeypatch.setattr(node_plan_mod, "ENABLE_PLAN_LLM_ANALYSIS", True)

        def _fake_ask(*args, **kwargs):
            return json.dumps({
                "regulation_list": [
                    "REG_ACRONYM_ONLY", "REG_NUM_ONLY", "REG_SHARED_TOKEN_1",
                    "REG_SHARED_TOKEN_2", "REG_PURCHASABLE_NO_ANCHOR",
                    "REG_PURCHASABLE_WITH_ANCHOR", "UN_TEST_STD",
                ],
                "priority_analysis": [
                    {"regulation": "REG_ACRONYM_ONLY", "type": "合规义务", "priority_note": "测试理由"}
                ],
            })

        monkeypatch.setattr(node_plan_mod, "ask_regpilot", _fake_ask)
        result = node_plan_mod.node_plan(self._base_state())

        assert result["regulation_list"][0]["id"] == "REG_ACRONYM_ONLY"
        assert result["plan_metadata"]["priority_analysis"][0]["regulation"] == "REG_ACRONYM_ONLY"

    def test_switch_on_invalid_json_degrades(self, monkeypatch):
        monkeypatch.setattr(node_plan_mod, "ENABLE_PLAN_LLM_ANALYSIS", True)
        monkeypatch.setattr(node_plan_mod, "ask_regpilot", lambda *a, **kw: "not a json {{{")

        result = node_plan_mod.node_plan(self._base_state())

        assert result["plan_metadata"]["priority_analysis"] == []
        assert [r["id"] for r in result["regulation_list"]] == self._raw_ids()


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
                "priority_analysis": [],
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