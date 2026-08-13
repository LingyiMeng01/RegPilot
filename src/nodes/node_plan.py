"""
规划节点 — node_plan.py
职责：读取 markets.yaml 获取权威法规清单，对清单做确定性优先级打分
可扩展方向：
  - 接入销售模式（sales_mode）字段，区分 B2B/B2C 的差异化法规要求
  - 接入法规效力等级（regulation_authority_level），区分强制/推荐标准
  - 支持多市场并行规划（当前仅单市场）
  - Tier 3 市场可触发「人工核实」提醒标记

2026-07 变更：移除原有的 LLM 优先级排序调用（PLAN_PROMPT_TEMPLATE /
ENABLE_PLAN_LLM_ANALYSIS 开关整体退休）。

移除原因：
  1. 该调用产出的 priority_analysis/regulation_list 排序结果从未被
     node_report.py 消费（《检索与规划架构技术文档》§2.4 已记录的技术债），
     是一次纯粹烧钱不产生任何下游效果的LLM调用。
  2. 该调用的设计思路（"让LLM直接判断哪条法规更该优先处理"）与项目后来
     在 node_compare.py 里确立的跨市场优先级排序框架原则直接冲突——
     那边明确否决了"LLM给优先级印象分"的方案，坚持排序必须由确定性
     加权公式产生，LLM 只能包装文案、不参与排序数字本身的产生。保留
     这次调用等于让一个已被自己项目否决的设计思路继续存活。

替代方案：改用 src/utils/priority_scoring.py 里的确定性加权公式（与
node_compare.py 跨市场对比共用同一套打分逻辑，不是另起一套），单市场场景下
market_tier 对全部法规是同一个值（本市场的tier），排序主要由
mandatory_strength（法规status）+ effective_urgency（生效日期紧迫度）+
sales_context（如果State里提供了销售模式/规模）三维驱动。理由文案
（build_priority_note()）同样规则驱动，不调用LLM，保证"分数说什么、
理由就说什么"的一致性——这是原LLM版本无法保证的（LLM可能算出的排序和
它自己写的理由文案不完全对得上）。
"""

from src.state import RegPilotState
from src.config_loader import (
    load_market_config, get_regulation_dicts,
    get_seed_queries, get_regulation_query_coverage,
    resolve_product_attributes, filter_regulations_by_attributes,
    CODE_TO_MARKET_NAME_MAP,  # ← 仅用于展示层归一化（详见下方 market 变量注释）
)
from src.utils.priority_scoring import score_regulation_priority, build_priority_note


def _build_category_map(regulation_dicts: list[dict]) -> dict[str, str]:
    """
    从「已完成属性过滤的」法规清单构建「法规名 → 分类」映射字典。

    2026-07 修正：此前直接读 market_config.get("regulations", [])（未经属性
    过滤的原始 yaml 清单），会导致被 applies_when 排除的法规（如充电宝品类
    不含无线充电时的 EU_RED_2014_53）依然出现在分类映射里——虽然这类法规
    实际不会被检索到、不会进入报告，不构成错误结果，但属于"存在但用不到"
    的冗余数据，且与 keyword_regulation_map（已经是用过滤后清单构建）的
    口径不一致，容易在后续做"属性过滤覆盖率"之类统计时被误用。
    改为消费 filter_regulations_by_attributes() 之后的 regulation_dicts，
    与 keyword_regulation_map 保持同一份数据源。

    用途：供 node_report 做分类时优先查询，替代纯关键词匹配，
         从根源上解决 EPR 误匹配 Entrepreneurship 这类子字符串 bug。

    可扩展方向：
      - V2 支持多市场时，可合并多个市场的 category_map，key 冲突时以主市场优先
    """
    category_map: dict[str, str] = {}
    for reg in regulation_dicts:
        name     = (reg.get("name") or "").strip()
        category = (reg.get("category") or "").strip()
        if name and category:
            category_map[name] = category
    return category_map


def _build_keyword_regulation_map(regulation_dicts: list[dict], regulation_queries: list[str]) -> dict[str, str]:
    """
    构建「专项搜索词 → regulation_id」映射表。

    背景：这是身份解析重构的源头环节——之前 node_reflect.py 要从检索结果的
    标题/URL 里用正则反推"这条结果属于哪条法规"，标题格式五花八门导致
    覆盖不全（如 "Radio Equipment Directive (RED)" 这种无数字标题就提不出号码）。
    根本修复：身份在生成搜索词的这一刻就已经确定，不需要事后猜——
    markets.yaml 里每条法规的 search_query 字段本来就是"专门为这条法规生成的"，
    直接记录"这个搜索词属于哪个 regulation_id"，后续节点只需要透传，不用再猜。

    只覆盖专项搜索词（regulation_queries，即 all_queries 里来自 regulation_dicts.search_query 的部分）。
    market 级 seed_queries 天生没有唯一归属（一个通用词可能同时搜出好几部法规的结果），
    不在此映射表内——这类结果的身份判定交给 node_identify 的正则兜底环节。

    返回：{search_query字符串: regulation_id}
    """
    query_to_id: dict[str, str] = {}
    queries_set = set(regulation_queries)
    for reg in regulation_dicts:
        sq = reg.get("search_query", "")
        reg_id = reg.get("id", "")
        if sq and reg_id and sq in queries_set:
            query_to_id[sq] = reg_id
    return query_to_id


def _apply_priority_scoring(
    regulation_dicts: list[dict],
    market_tier: int,
    sales_mode: str | None,
    sales_scale: str | None,
) -> list[dict]:
    """
    对每条法规原地写入 priority_score / priority_note 两个新字段，并按
    priority_score 降序返回一份新列表（不修改传入列表的顺序，返回排序后的
    新列表）。

    与 node_compare.py::compute_priority_ranking() 调用同一套
    score_regulation_priority()，market_tier 在单市场场景下对全部法规是
    同一个值（本市场的tier），因此该维度在单市场内部排序中不产生区分度，
    这是预期行为——mandatory_strength/effective_urgency/sales_context
    三维才是单市场场景下真正驱动排序的因素，market_tier 这一维是为跨市场
    对比场景保留的，单市场场景下它对所有法规打分结果相同、不影响相对顺序。
    """
    scored = []
    for reg in regulation_dicts:
        score, dims = score_regulation_priority(
            reg_status=reg.get("status"),
            effective_date=reg.get("effective_date"),
            market_tier=market_tier,
            sales_mode=sales_mode,
            sales_scale=sales_scale,
        )
        reg["priority_score"] = score
        reg["priority_note"] = build_priority_note(dims)
        scored.append(reg)
    return sorted(scored, key=lambda r: r["priority_score"], reverse=True)


def node_plan(state: RegPilotState) -> RegPilotState:
    """
    规划节点
    读取：target_market, product_category, product_attributes（可选）,
          sales_mode（可选）, sales_scale（可选）
    写入：regulation_list（含 priority_score/priority_note，已按分数降序排列）,
          search_keywords, keyword_regulation_map,
          regulation_category_map, product_attributes, plan_metadata
    """

    # ── market 变量：仅用于本节点自身的日志展示，不影响配置读取 ──
    # load_market_config() 内部已经用 MARKET_NAME_MAP 自行归一化（中文名/
    # 市场代码/任意大小写均可正确解析，见该函数实现），所以这里不需要、
    # 也不应该为了"读对配置"这件事再做一次转换——直接把 state["target_market"]
    # 原样传给它即可。
    #
    # 这里单独转一次只是为了让本节点打印的日志里市场名称显示为中文
    # （如"欧盟"）而不是代码（如"EU"），纯展示优化；即使不转换，功能也
    # 不会出错。按项目现有实际调用路径（main.py / market_branch_worker.py），
    # state["target_market"] 传进来的本来就已经是中文名，这里的转换
    # 大多数时候是原样返回，只在有调用方传了代码时才真正生效。
    market   = CODE_TO_MARKET_NAME_MAP.get(state["target_market"], state["target_market"])
    category = state["product_category"]

    print(f"⏳ 规划节点：正在加载「{market}」市场配置...")

    # ── 第一步：从 yaml 读取权威配置（不依赖 LLM）──
    # 注意：这里传的是 state["target_market"] 原始值，不是上面转换后的 market
    # 变量——两者对 load_market_config() 而言效果一致（它自己会归一化），
    # 但传原始值更直接，避免让读者误以为「必须先转换成中文名才能传给它」。
    market_config = load_market_config(state["target_market"])
    regulation_dicts = get_regulation_dicts(market_config)  # 组装完整 Dict，供写入 State
    seed_queries = get_seed_queries(market_config)

    # ── 方向C：只为"seed_queries覆盖不到"的法规生成专项搜索词 ──
    # 已覆盖的法规记录进 skipped_regulations，写入 plan_metadata 做透明化日志
    coverage = get_regulation_query_coverage(market_config)
    all_uncovered_queries = coverage["uncovered_queries"]
    all_skipped_regulations = coverage["skipped"]

    # ══════════════════════════════════════════════
    # 属性驱动过滤（2026-07新增）
    # ══════════════════════════════════════════════
    # product_attributes 优先读取上游（node_parse_input / 编排层）已解析好的值；
    # 未提供时（如直接单独调用 node_plan 做单元测试、或任何跳过 node_parse_input
    # 的调用路径）退化为按品类默认值现算，保持向后兼容，不会因为 State 里
    # 没有这个字段就崩溃或跳过过滤。
    #
    # 2026-07 修正：无论走哪个分支，最终生效的 product_attributes 都会随
    # return 写回 State（见函数末尾）——此前兜底分支算出的值只在本函数
    # 局部使用，不回写 State，导致"跳过 node_parse_input 直接调用
    # main_graph"这条路径下，报告层的属性透明展示会静默拿到 None。
    product_attributes = state.get("product_attributes")
    attribute_source = state.get("attribute_source")
    if product_attributes is None:
        product_attributes, attribute_source = resolve_product_attributes(category, None)

    applicable_regs, attribute_excluded_regs = filter_regulations_by_attributes(
        regulation_dicts, product_attributes
    )

    # ══════════════════════════════════════════════
    # disputed_threshold 二次过滤
    # ══════════════════════════════════════════════
    # 在 applies_when 过滤结果之上，进一步消费 node_attribute_gateway（parse_graph
    # 内部节点）写入的 disputed_threshold_judgments——三态判断中的 "not_applies"
    # 从适用清单里剔除（性质等同 attribute_excluded，只是判据不同：数值阈值而非
    # 布尔/equals条件）；"applies" 记录进 disputed_threshold_confirmed_regulations，
    # 仅用于下游（node_validate/node_reflect）覆盖 disputed 展示模板，不改变其
    # "适用"身份，因此不从 applicable_regs 里挪走；"unconfirmed" 不做任何过滤，
    # 该法规维持原有 disputed 状态，走既有开放流程（原样保留在 applicable_regs，
    # 不出现在这两个新列表里）。
    disputed_threshold_judgments = state.get("disputed_threshold_judgments") or {}
    dt_excluded_ids = {
        rid for rid, j in disputed_threshold_judgments.items() if j["outcome"] == "not_applies"
    }
    dt_confirmed_ids = {
        rid for rid, j in disputed_threshold_judgments.items() if j["outcome"] == "applies"
    }
    dt_excluded_regs = [r for r in applicable_regs if r.get("id") in dt_excluded_ids]
    applicable_regs = [r for r in applicable_regs if r.get("id") not in dt_excluded_ids]
    dt_confirmed_regs = [r for r in applicable_regs if r.get("id") in dt_confirmed_ids]

    if dt_excluded_regs:
        print(f"⏭️  阈值判定：{len(dt_excluded_regs)} 条法规因 disputed_threshold 数值判断"
              f"不适用被排除（"
              f"{'、'.join(r['name'] for r in dt_excluded_regs[:3])}"
              f"{'等' if len(dt_excluded_regs) > 3 else ''}）")
    if dt_confirmed_regs:
        print(f"✅ 阈值判定：{len(dt_confirmed_regs)} 条法规经 disputed_threshold 数值判断确认适用（"
              f"{'、'.join(r['name'] for r in dt_confirmed_regs[:3])}"
              f"{'等' if len(dt_confirmed_regs) > 3 else ''}）")

    # 只保留"适用法规"各自的 search_query，从 coverage 结果里同步剔除——
    # 否则被属性排除的法规仍会走"是否被seed覆盖"判断并生成检索词，
    # 属性过滤形同虚设。被属性排除的法规，其 search_query 既不进
    # regulation_queries（需要检索）也不进 skipped_regulations（已被seed覆盖），
    # 因为这是第三种性质不同的排除原因——不是"不需要专项词"，而是
    # "这条法规本身就不适用这个产品"，单独记入 attribute_excluded_regulations，
    # 不与 skipped_regulation_queries 混淆。
    applicable_queries = {r["search_query"] for r in applicable_regs if r.get("search_query")}
    regulation_queries = [q for q in all_uncovered_queries if q in applicable_queries]
    skipped_regulations = [s for s in all_skipped_regulations if s["search_query"] in applicable_queries]

    regulation_dicts = applicable_regs  # ← 后续分类映射/身份映射/优先级打分全部基于过滤后的清单

    if attribute_excluded_regs:
        print(f"⏭️  属性过滤：{len(attribute_excluded_regs)} 条法规因产品属性不满足 "
              f"applies_when 条件被排除（"
              f"{'、'.join(r['name'] for r in attribute_excluded_regs[:3])}"
              f"{'等' if len(attribute_excluded_regs) > 3 else ''}）")

    all_queries = list(dict.fromkeys(seed_queries + regulation_queries))

    # 如果是 Tier 3 市场，附加提醒
    tier = market_config.get("tier", 1)
    if tier == 3:
        risk_note = market_config.get("risk_note", "")
        print(f"⚠️  {market} 属于第三级监控市场，{risk_note}")

    # ── 构建法规分类映射，写入 State 供 node_report 使用 ──
    # 消费过滤后的 regulation_dicts（与 keyword_regulation_map 同一数据源，
    # 不再包含被属性过滤排除的法规，详见 _build_category_map 文档字符串）
    regulation_category_map = _build_category_map(regulation_dicts)

    # ── 构建「专项搜索词 → regulation_id」映射，写入 State 供 node_identify 使用 ──
    keyword_regulation_map = _build_keyword_regulation_map(regulation_dicts, regulation_queries)

    print(f"✅ 配置加载完成 — {len(regulation_dicts)} 条法规，"
          f"{len(seed_queries)} 个通用词 + {len(regulation_queries)} 个专项词"
          f"（另有 {len(skipped_regulations)} 条法规判定已被seed覆盖，跳过专项词）"
          f" = {len(all_queries)} 条去重后搜索词，"
          f"{len(regulation_category_map)} 条分类映射，"
          f"{len(keyword_regulation_map)} 条搜索词身份映射")

    # ── 第二步：确定性优先级打分（不调用LLM，替代原有的 PLAN_PROMPT_TEMPLATE 排序）──
    # sales_mode/sales_scale 读取同一套 State key，与 node_compare.py::node_compare()
    # 里 state.get("sales_mode")/state.get("sales_scale") 保持一致，确保单市场
    # 展示的优先级分数与跨市场对比场景使用的是同一份定义、同一份输入。
    sales_mode = state.get("sales_mode")
    sales_scale = state.get("sales_scale")
    regulation_list = _apply_priority_scoring(regulation_dicts, tier, sales_mode, sales_scale)

    print(f"✅ 规划节点完成 — {len(regulation_list)} 条法规进入检索队列（已按确定性优先级分数排序），"
          f"{len(all_queries)} 条搜索词进入检索队列")

    return {
        **state,
        "regulation_list":         regulation_list,
        "search_keywords":         all_queries,
        "keyword_regulation_map":  keyword_regulation_map,
        "regulation_category_map": regulation_category_map,
        "product_attributes":      product_attributes,
        "attribute_source":        attribute_source,
        "plan_metadata": {
            "tier":              tier,
            "official_sources":  market_config.get("official_sources", []),
            "skipped_regulation_queries": skipped_regulations,  # 方向C透明化日志
            "attribute_excluded_regulations": [
                {"name": r["name"], "search_query": r.get("search_query"), "applies_when": r.get("applies_when")}
                for r in attribute_excluded_regs
            ],
            "disputed_threshold_excluded_regulations": [  # 数值阈值判定为不适用
                {"id": r["id"], "name": r["name"],
                 "threshold_judgment": disputed_threshold_judgments[r["id"]]}
                for r in dt_excluded_regs
            ],
            "disputed_threshold_confirmed_regulations": [  # 数值阈值判定为确定适用
                {"id": r["id"], "name": r["name"],
                 "threshold_judgment": disputed_threshold_judgments[r["id"]]}
                for r in dt_confirmed_regs
            ],
        },
    }