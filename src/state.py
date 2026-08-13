"""
RegPilot 全局状态定义
所有节点通过这个 State 传递数据，禁止节点间直接调用

字段变更纪律（2026-07-04 起生效）：
    RawRegulationItem / RegulationItem 禁止在节点文件里用 dict 字面量直接构造，
    一律通过 make_raw_item() / make_regulation_item() 创建。新增字段只改这
    两个工厂函数的 DEFAULTS，不需要再逐个搜索 .append({ 手动补全——这是
    "markets.yaml 唯一数据源" / "config_loader 只读不维护" 同一套架构原则
    在 State 层的落地。
"""

from typing import TypedDict, List, Optional, Dict, Any
import typing


class RawRegulationItem(TypedDict, total=False):
    """
    检索节点输出的原始法规条目
    字段来源：Tavily 搜索结果解析

    total=False：配合 make_raw_item() 工厂函数使用，字段完整性由工厂函数的
    DEFAULTS 和 tests/test_state_factories.py 保证，不依赖 TypedDict 的
    静态必填检查（对 dict 字面量拼接写法本来就不生效，见工厂函数说明）。
    """
    name: str                       # 页面标题
    source_url: str                 # 原文链接
    domain: str                     # 来源域名，如 eur-lex.europa.eu
    snippet: str                    # 页面摘要（前500字符）
    retrieved_date: str             # 检索日期，格式 YYYY-MM-DD
    published_date: Optional[str]   # Tavily 提供的页面发布日期，可能为 None
    is_official: bool               # 是否来自官方域名白名单
    keyword_used: str                # 触发此结果的搜索关键词
    content_language: str           # 页面语言，如 en / th / pt / ar / ja / ko
    needs_human_review: bool        # 非英文官方页面标记，报告中附加人工核实建议
    authority_level: str            # 来源权威性等级：S / A / B / C
    authority_score: float          # 等级对应基础分：100 / 80 / 50 / 0
    regulation_id: Optional[str]    # 法规身份ID，由 node_identify 写入，对应 markets.yaml 中 regulations[].id
                                     # None 表示无法判定归属；一旦写入，下游节点只读，禁止重新推断
    source_category: Optional[str]  # official_source / standard_interpretation / None
    is_anchor_source: bool          # True = 来自 known_url_anchors 人工核实锚点表，非本次实时检索结果
    title_prefilter_passed: bool    # 标题/摘要是否命中 PRODUCT_KEYWORDS 品类关键词，由 node_retrieve 写入。
                                     # 默认 True（未参与粗筛判断时的行为=现状行为，向后兼容）。
                                     # 仅供 node_validate.score_relevance() 决定是否跳过LLM调用，
                                     # 不是相关性的最终裁决，不影响 regulation_id/最终状态判定。
                                     # 详见《RegPilot 过滤架构设计文档》v1.0。


_RAW_ITEM_DEFAULTS: RawRegulationItem = {
    "name": "",
    "source_url": "",
    "domain": "",
    "snippet": "",
    "retrieved_date": "",
    "published_date": None,
    "is_official": False,
    "keyword_used": "",
    "content_language": "en",
    "needs_human_review": False,
    "authority_level": "C",
    "authority_score": 0.0,
    "regulation_id": None,
    "source_category": None,
    "is_anchor_source": False,
    "title_prefilter_passed": True,
}


def make_raw_item(**overrides) -> RawRegulationItem:
    """
    RawRegulationItem 的唯一合法构造入口，node_retrieve.py / node_reflect.py
    禁止再用 dict 字面量直接拼这个结构。

    机制：_RAW_ITEM_DEFAULTS 是字段全集+默认值的唯一来源。新增字段只改这一处，
    所有调用方自动拿到新字段（默认值），不需要逐个组装点手动补。
    调用方只需要传"这次和默认值不一样的字段"。

    传入未知字段（拼写错误、字段改名后遗留的旧调用）→ 立刻 KeyError，
    不会静默产生一个不会被任何人读取的多余 key——这是刻意的严格性，
    比 TypedDict 的静态检查更可靠，因为它在每次真实调用时都生效。
    """
    unknown_keys = set(overrides) - set(_RAW_ITEM_DEFAULTS)
    if unknown_keys:
        raise KeyError(
            f"make_raw_item() 收到未知字段 {unknown_keys}，"
            f"如果是新增字段，请先在 _RAW_ITEM_DEFAULTS 里注册"
        )
    return {**_RAW_ITEM_DEFAULTS, **overrides}


class RegulationItem(TypedDict, total=False):
    """
    验证节点输出的结构化法规条目
    在 RawRegulationItem 基础上增加验证结果字段

    total=False：同上，配合 make_regulation_item() 使用。
    """
    name:               str    # 法规名称
    authority:          str    # 发布机构
    source_url:         str    # 原文链接
    domain:             str    # 来源域名
    snippet:            str    # 页面摘要
    retrieved_date:     str    # 检索日期
    is_official:        bool   # 是否官方来源
    status:             str    # 验证状态：normal / attention / expired
    confidence:         float  # 综合可信度：0~100分制
    content_language:   str    # 页面语言
    needs_human_review: bool   # 人工核实标记
    authority_level:    str    # 来源权威性等级
    score_detail:       dict   # 四维度评分明细（authority/level/recency/relevance）
    regulation_id:      Optional[str]  # 从 RawRegulationItem 透传
    source_category:    Optional[str]  # 从 RawRegulationItem 透传
    is_anchor_source:   bool           # 从 RawRegulationItem 透传，或锚点兜底路径直接写入
    is_forced_retain:   bool   # True = 核心法规二次搜索仍未找到更优来源，按规划兜底规则强制保留，
                                # 不代表来源本身可信；由 node_reflect 写入，其余节点只读
    retain_reason:      Optional[str]  # 配合 is_forced_retain=True 的说明文案，供 node_report 直接展示
    merged_from:        List[str]  # 法规号去重（dedupe_by_identity）时被合并掉的候选条目标题列表。
                                    # 由 node_identify.dedupe_by_identity(track_merged=True) 写入，
                                    # node_reflect 是唯一调用方，其余节点只读。问题6修复：此前
                                    # "候选被合并"只记在 reflect_log 里，正文胜出条目本身看不出
                                    # 自己合并过谁，可追溯性缺失。现在直接挂在胜出条目上，
                                    # node_report 渲染正文时可直接读取展示。默认空列表。


_REGULATION_ITEM_DEFAULTS: RegulationItem = {
    "name": "未知标题",
    "authority": "未知机构",
    "source_url": "",
    "domain": "",
    "snippet": "",
    "retrieved_date": "",
    "is_official": False,
    "status": "attention",
    "confidence": 0.0,
    "content_language": "en",
    "needs_human_review": False,
    "authority_level": "C",
    "score_detail": {},
    "regulation_id": None,
    "source_category": None,
    "is_anchor_source": False,
    "is_forced_retain": False,
    "retain_reason": None,
    "merged_from": [],
}


def make_regulation_item(**overrides) -> RegulationItem:
    """
    RegulationItem 的唯一合法构造入口，机制同 make_raw_item()。

    authority 是判断法规权威性的核心字段，若某调用分支遗漏赋值，
    会静默落到 _REGULATION_ITEM_DEFAULTS 里的 "未知机构"，不会报错，
    但下游报告/统计会产生看似正常实则错误的输出——比抛异常更危险。
    因此禁止依赖默认值，要求调用方显式传入非空 authority；如果确实
    查不到机构名，也要求显式传 authority="未知机构" 以表明是有意为之，
    而非遗漏。
    """
    unknown_keys = set(overrides) - set(_REGULATION_ITEM_DEFAULTS)
    if unknown_keys:
        raise KeyError(
            f"make_regulation_item() 收到未知字段 {unknown_keys}，"
            f"如果是新增字段，请先在 _REGULATION_ITEM_DEFAULTS 里注册"
        )
    if "authority" not in overrides or not overrides["authority"]:
        raise ValueError(
            "make_regulation_item() 必须显式传入非空 authority，"
            "不允许依赖默认值 '未知机构' —— 如果调用方确实拿不到机构名，"
            "请显式传 authority='未知机构' 以表明这是有意为之，而非遗漏"
        )
    return {**_REGULATION_ITEM_DEFAULTS, **overrides}


def raw_item_from_dict(d: dict) -> RawRegulationItem:
    """
    透传场景专用：node_validate/node_reflect 大量代码是"读一个已有的
    RawRegulationItem/RegulationItem，挑几个字段改写，其余原样带走"
    （如 {**item, "is_forced_retain": True}），不是从零构造。

    这种场景不应该用 make_raw_item(**item) 展开——那样 item 里任何一个
    字段名的拼写偏差（如上游遗留的旧字段）都会触发 unknown_keys 报错，
    反而破坏了"透传"本该有的容错性。这个函数只做"确保字段全集完整"，
    不做未知字段校验，配合 dict.update 语义使用：
        new_item = raw_item_from_dict({**old_item, "status": "attention"})
    """
    return {**_RAW_ITEM_DEFAULTS, **d}


def regulation_item_from_dict(d: dict) -> RegulationItem:
    """透传场景专用，机制同 raw_item_from_dict()。"""
    return {**_REGULATION_ITEM_DEFAULTS, **d}


class RegPilotState(TypedDict):
    """
    RegPilot 工作流全局状态
    每个节点只读取自己需要的字段，只写入自己负责的字段
    """

    # ── 第0层：原始输入解析（由 parse_input 节点写入，位于 parse_graph）──
    raw_user_input:         str                 # 用户原始自由文本（可能是多轮拼接后的累积文本）
    needs_clarification:    Optional[bool]      # True = 需要中断，等待用户补充/澄清
    clarification_reasons:  Optional[List[str]] # 面向用户的澄清说明（可含纠错建议）
    parse_missing_fields:   Optional[List[str]] # ["market"] / ["category"] / ["market","category"]
                                                # 供 main.py 编排循环判断"该追问哪一半"，
                                                # 不需要重新解析整句话来判断缺了什么
    clarification_round:    Optional[int]
    # 市场/品类追问累计轮数，由 node_clarify_market_category 每次循环自增，
    # 供 parse_graph 内部条件边（graph.py::_route_after_parse_input）判断
    # 是否已达 MAX_CLARIFICATION_ROUNDS 上限。调用方首次 invoke() 时
    # 显式传入 0（见 main.py::resolve_user_input()）。

    parse_llm_exception_count: Optional[int]
    # node_parse_input.py 内 ask_regpilot()/JSON解析 抛出异常（基础设施
    # 故障，如超时/网络错误/非法JSON）的累计次数，与 needs_clarification
    # 语义不同：后者是"LLM正常返回但没识别出市场/品类"，前者是"LLM调用
    # 本身没跑成功"。同一套约定：不需要reducer（parse_graph单线程顺序
    # 执行），调用方首次 invoke() 显式传入 0，node_parse_input 每次异常
    # 时读旧值+1写回（经 _clarify(**extra) 透传）。
    # 供 metrics_collector.record_parse_outcome() 读取，作为"最终解析
    # 成功，但过程中infra不稳定"这一信号的健康度指标，与
    # collect_run_metrics() 里已有的 parse_failure_count（relevance打分
    # 阶段LLM输出解析失败计数，语义完全不同）不要混淆。

    # ── 第1层：用户输入（由输入节点写入）──
    target_market: str
    target_markets: Optional[List[str]]  # ← 补充遗漏：node_parse_input 现在同时写入
                                         # target_markets（列表，供编排层/兼容判断用）
                                         # 和 target_market（单值兼容字段，供 node_input
                                         # 及下游单市场节点使用）。此前遗漏声明导致该字段
                                         # 流经 parse_graph（StateGraph(RegPilotState)）时
                                         # 被静默丢弃——LangGraph 只透传 TypedDict 里
                                         # 显式声明的字段，这是本次踩坑的根本原因。
    product_category: str
    # ══════════════════════════════════════════════
    # RegPilotState 新增字段（插入到"第1层：用户输入"分组内）
    # ══════════════════════════════════════════════
    # ── 属性驱动重构新增字段 ──
    product_attributes: Optional[Dict[str, Any]]
    # 本次运行最终生效的产品属性（品类默认值 + 用户显式指定合并后），
    # 由 node_parse_input 写入（单市场/多市场路径通用）；node_plan 读取
    # 用于 filter_regulations_by_attributes()。未提供时 node_plan 会
    # 用 resolve_product_attributes(category, None) 现算一份默认值兜底，
    # 保持向后兼容（不会因为State里没有这个字段就崩溃或跳过过滤）。

    attribute_source: Optional[Dict[str, str]]
    # {属性名: "user_specified" | "category_default"}，供报告层展示
    # "哪些属性是用户说的，哪些是系统按品类默认值猜的"，与
    # plan_metadata.attribute_excluded_regulations 同属"兜底透明化"设计。

    unmapped_user_context: Optional[str]
    # 用户输入中提到、但未命中任何已知产品属性/销售上下文字段的内容原样
    # 摘录，由 node_parse_input 与属性/销售上下文同一次LLM调用中一并产出，
    # 不重复调用LLM。仅供 node_report 展示"仅供参考，未参与自动判断"，
    # 严禁被任何 applies_when/disputed_threshold/should_deep_dive 判断
    # 逻辑读取。

    disputed_threshold_judgments: Optional[Dict[str, Dict[str, Any]]]
    # {regulation_id: {
    #     "outcome": "applies" | "not_applies" | "unconfirmed",
    #     "attribute": str, "user_value": float | None,
    #     "boundary": list[float], "applies": bool | None,
    #     "note": str | None,
    #     "source": "parse_input" | "hitl_answer",
    # }}
    # 由 node_attribute_gateway（parse_graph内部）写入。node_plan 读取后
    # 组装进 plan_metadata 的 disputed_threshold_excluded_regulations /
    # disputed_threshold_confirmed_regulations 两个字段。下游
    # node_validate/node_reflect/node_deep_dive 不直接读本字段，统一读
    # plan_metadata.disputed_threshold_confirmed_regulations——避免同一份
    # 原始数据被多处消费方各自加工，产生口径漂移。

    # ── 第2层：规划结果（由规划节点写入）──
    regulation_list:         List[Dict]
    search_keywords:         List[str]
    keyword_regulation_map:  Optional[Dict[str, str]]
    plan_metadata:           Optional[Dict[str, Any]]
    # {
    #   "tier": int, "priority_analysis": list[dict],
    #   "official_sources": list[dict],
    #   "skipped_regulation_queries": list[dict],
    #   "attribute_excluded_regulations": [{"name","search_query","applies_when"}],
    #   "disputed_threshold_excluded_regulations": [{"id","name","threshold_judgment"}],
    #   "disputed_threshold_confirmed_regulations": [{"id","name","threshold_judgment"}],
    # }
    # 完整口径以 node_plan.py 实际产出为准，这里只做速查，避免每次都要
    # 翻源码确认字段名——此前本字段一直没有 schema 说明，是既有文档空白，
    # 非本轮改动引入，顺手补上。
    regulation_category_map: Optional[Dict[str, str]]

    # ── 第3层：检索结果（由检索节点写入）──
    retrieved_regulations: List[RawRegulationItem]

    # ── 第3.5层：身份解析结果（由身份解析节点写入，新增独立环节）──
    identified_regulations: List[RawRegulationItem]
    identify_log: Optional[List[Dict[str, Any]]]

    # ── 第4层：验证结果（由验证节点写入）──
    validated_regulations: List[RegulationItem]

    # ── 第5层：补全结果（由补全节点写入）──
    supplemented_regulations: List[RegulationItem]
    reflect_log:              Optional[List[Dict[str, Any]]]
    reflect_funnel:           Optional[List[Dict[str, Any]]]
    # reflect_funnel：补全节点处理过程的阶段性计数，按处理顺序排列的
    # [{"label": str, "count": int}, ...]，是原来"保留normal:X｜补全替换:Y｜
    # 跳过:Z｜..."那行单行密集流水账（问题5）的结构化替代——node_reflect 只管
    # 按顺序 append，不再手动拼字符串；node_report 渲染成漏斗表，谁要改渲染
    # 样式（表格/图表）只改 node_report，不用碰 node_reflect 的统计逻辑，
    # 两者彻底解耦。

    # ── 第5.5层：Deep Dive 结果（由 node_deep_dive 写入）──
    deep_dive_results: Optional[Dict[str, Dict[str, Any]]]
    # {regulation_id: {
    #     "test_items": list[str] | None,
    #     "certification_process": str | None,
    #     "responsible_party_note": str | None,
    #     "estimated_timeline_range": str | None,
    #     "estimated_cost_range": str | None,
    #     "sufficiency_status": "sufficient" | "insufficient_capped" |
    #                            "skipped_low_priority" | "disputed_suppressed",
    #     "gap_iterations": int,
    #     "skip_reason": Optional[str],
    # }}
    # 2026-08 起：法规适用性澄清已整体前移到 node_attribute_gateway
    # （parse_graph 内部，plan 之前），本节点不再产出/消费任何 hitl_* 字段
    # （原 hitl_triggered/hitl_would_trigger/hitl_reason/hitl_round_answered/
    # hitl_batch_capped 已随 node_hitl_gate.py 一并删除）。
    deep_dive_log: Optional[List[Dict[str, Any]]]
    # 结构类似 reflect_log，每条 {regulation_id, action, iteration, ...}，
    # 供 node_report 回放展示 + 后续人工审阅shadow判断质量

    # ── 第6层：最终报告（由生成节点写入）──
    final_report:     str
    report_truncated: Optional[bool]  # ← 新增

    # ── 预留字段（初版不启用）──
    product_params:             Optional[Dict[str, Any]]
    sales_mode:                 Optional[str]
    sales_scale:                 Optional[str]  # ← 新增（任务3）：与 sales_mode
                                                  #   同一批在 node_parse_input
                                                  #   抽取，无默认值兜底
    certification_cost:         Optional[Dict[str, float]]
    regulation_authority_level: Optional[str]


# ══════════════════════════════════════════════
# OrchestratorState —— 多市场编排层专用状态，独立于 RegPilotState
# 与现有六节点主流程解耦：编排层不修改、不复用 RegPilotState 的字段结构，
# 每个市场分支内部完整跑一遍现有 main_graph，产出的完整 RegPilotState
# 作为不透明字典存入 market_results，orchestrator层不裁剪、不重新解释
# 其内部字段（node_compare 直接调用 build_report_summary_stats() 消费）。
# ══════════════════════════════════════════════

import operator
from typing import Annotated


def _last_write_wins(existing: Optional[str], new: Optional[str]) -> Optional[str]:
    """
    orchestrator_run_id 的归并规则：多个并行 Send 分支都会把相同的
    run_id 写回状态（各分支从同一次 routing 计算里拿到的值本就相同），
    这里用"新值非空则用新值，否则保留旧值"作为归并函数，纯粹是为了
    满足 LangGraph 对并行写同一 channel 必须提供 reducer 的要求，
    不代表这个字段真的有"多个不同候选值需要合并"的语义。
    """
    return new if new is not None else existing


class OrchestratorState(TypedDict):
    raw_user_input:        str
    target_markets:         List[str]              # 标准化市场代码列表，如 ["EU", "US", "JP"]
    product_category:       str
    product_attributes:     Optional[Dict[str, Any]]
    attribute_source:        Optional[Dict[str, str]]
    sales_mode:               Optional[str]   # ← 新增（任务3）：node_parse_input阶段
                                                #   与product_attributes同批抽取，缺失为
                                                #   None；只供node_compare排序权重使用，
                                                #   不经Send fan-out传给市场分支（各市场
                                                #   分支的检索/验证/补全逻辑不需要它）
    sales_scale:              Optional[str]   # ← 新增（任务3），同上
    needs_clarification:     Optional[bool]
    clarification_reasons:   Optional[List[str]]
    parse_missing_fields:    Optional[List[str]]

    disputed_threshold_judgments: Optional[Dict[str, Dict[str, Any]]]
    # ← 新增（本次修复）：resolve_user_input() 驱动的 parse_graph 产出，
    # 与 product_attributes 同批需要 Send fan-out 传给每个市场分支——
    # 与 sales_mode/sales_scale 不同，disputed_threshold 判断结果直接
    # 影响 node_plan.py 在每个市场分支内部的法规过滤（哪些disputed法规
    # 该排除/该按正常展示），不透传会导致每个市场分支的 node_plan()
    # 读到空字典，判断结果全部退化为"未确认"。

    pending_attribute_questions: Optional[List[Dict[str, Any]]]
    # 由 node_attribute_gateway 在触发新一轮 interrupt() 时写入，形如
    # [{"regulation_id", "regulation_name", "attribute", "question"}, ...]，
    # 即"这一轮到底问了哪些问题"。存在的唯一目的：node_parse_input 在
    # 紧接着的下一次执行中读取它，把"当前正在追问什么"注入 prompt 上下文，
    # 否则 LLM 拿到用户一句"80"或"不知道"，完全没有依据判断这是在回答
    # 哪个问题。node_parse_input 消费完之后必须显式清空（写回 None），
    # 避免残留到下一次已经不需要它的执行里。

    attribute_clarification_round: Optional[int]
    # 属性澄清已完整进行的轮数（每次 node_attribute_gateway 触发一次
    # interrupt() 才算一轮），供其判断是否达到 MAX_ATTRIBUTE_CLARIFICATION_
    # ROUNDS 上限。与 clarification_round（市场/品类追问计数）是两个独立
    # 计数器，互不影响。

    opted_out_attributes: Optional[List[str]]
    # 用户已明确表示"不知道/不想说/跳过"的属性名集合（由 node_parse_input
    # 依据 LLM 判断的 attribute_clarification_status.user_declined 累积
    # 写入，只增不减）。node_attribute_gateway 读取它，跳过对这些属性的
    # 再次追问；即便如此，若 product_attributes 里后续因某种原因确实拿到
    # 了该属性的值（如未来支持从别处间接推断），最终判断仍以
    # evaluate_disputed_threshold() 读到的实际值为准，opted_out 只影响
    # "要不要问"，不影响"有值时怎么判"。

    unmapped_user_context: Optional[str]
    # ← 新增（本次修复）：同样需要透传给每个市场分支，供各市场的
    # node_report.py 展示——这是跨市场共享的同一份用户输入，不是
    # market-specific信息，所有市场报告应展示相同内容。

    orchestrator_run_id:     Annotated[Optional[str], _last_write_wins]

    # market_results / partial_failures 由并行的 run_market 分支各自写入
    # 一部分，用 Annotated reducer 做"多分支结果合并"（LangGraph标准
    # map-reduce/fan-in模式）：
    #   market_results:   dict合并（operator.or_ 等价于 {**a, **b}）
    #   partial_failures: 列表拼接（operator.add）
    market_results:          Annotated[Dict[str, Dict[str, Any]], operator.or_]
    partial_failures:        Annotated[List[Dict[str, Any]], operator.add]

    comparison_summary:      Optional[Dict[str, Any]]
    priority_ranking:        Optional[List[Dict[str, Any]]]  # ← 新增（任务3）：
                                                                #   compute_priority_ranking()产出，
                                                                #   仅多市场场景非空
    conflict_warnings:       Optional[str]                   # ← 新增（任务3）：
                                                                #   generate_conflict_warnings()产出
    final_report:            Optional[str]