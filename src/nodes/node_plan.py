"""
规划节点 — node_plan.py
职责：读取 markets.yaml 获取权威法规清单，调用 LLM 补充分析角色
可扩展方向：
  - 接入销售模式（sales_mode）字段，区分 B2B/B2C 的差异化法规要求
  - 接入法规效力等级（regulation_authority_level），区分强制/推荐标准
  - 支持多市场并行规划（当前仅单市场）
  - Tier 3 市场可触发「人工核实」提醒标记
"""

import re
import json
from src.state import RegPilotState
from src.llm_client import ask_regpilot
from src.config_loader import (
    load_market_config, get_regulation_dicts,
    get_seed_queries, get_regulation_query_coverage,
    resolve_product_attributes, filter_regulations_by_attributes,
    CODE_TO_MARKET_NAME_MAP,  # ← 新增：仅用于展示层归一化（详见下方 market 变量注释）
)

# ── 开关：是否启用 LLM 优先级分析 ──
# False 时直接跳过 ask_regpilot 调用，走 yaml 原始清单降级路径
# （与 except 分支行为完全一致：regulation_list = regulation_dicts, priority_analysis = []）。
# 用途：调试/省成本场景下临时关闭 LLM 调用，不需要真的触发异常来复用降级逻辑。
ENABLE_PLAN_LLM_ANALYSIS = True

def _build_row_key_map(regulation_dicts: list[dict]) -> dict[str, dict]:
    """
    给每条法规分配一个稳定的行内编号 row_key，供 LLM 回填排序结果时使用。
    优先用真实 regulation_id；没有 id 的法规（未来人工漏填的情况）
    退化用 "ROW_{index}" 占位，保证任何法规都有唯一、稳定、无歧义的标识符
    可供LLM原样回传——彻底不依赖对法规名称字符串做正则剥离/匹配。
    """
    row_map = {}
    for idx, reg in enumerate(regulation_dicts):
        key = reg.get("id") or f"ROW_{idx}"
        row_map[key] = reg
    return row_map

# ── Prompt 模板 ──
# 注意：法规清单由 yaml 提供，LLM 只做优先级排序和风险提示
# 不再让 LLM 凭记忆生成法规，从机制上消除幻觉
PLAN_PROMPT_TEMPLATE = """
你是一个跨境出口合规专家。
用户想将「{product_category}」出口到「{target_market}」市场。

以下是该市场的权威法规清单，每条格式为「编号: 法规名称」（来源：官方配置数据库，不得修改、不得增删）：
{regulation_list_text}

请完成以下两项分析任务：
任务1：从以上法规中，标注每条属于【强制认证】【合规义务】【运输底层要求】中的哪一类
任务2：按「对出口影响的优先级」从高到低排序，每条用一句话说明原因

输出要求：
- 只输出一个合法的 JSON 对象，不输出任何解释、代码块标记或其他文字
- regulation_list 字段必须原样返回上面清单中每条的「编号」（不是法规名称），
  必须包含全部 {regulation_count} 个编号，不得增删、不得编造新编号
- 格式如下：

{{"regulation_list": ["编号1", "编号2"], "priority_analysis": [{{"regulation": "编号", "type": "强制认证", "priority_note": "原因"}}]}}
"""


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


def node_plan(state: RegPilotState) -> RegPilotState:
    """
    规划节点
    读取：target_market, product_category, product_attributes（可选）
    写入：regulation_list, search_keywords, keyword_regulation_map,
          regulation_category_map, product_attributes, plan_metadata
    """

    # ── market 变量：仅用于本节点自身的日志/LLM prompt 展示，不影响配置读取 ──
    # load_market_config() 内部已经用 MARKET_NAME_MAP 自行归一化（中文名/
    # 市场代码/任意大小写均可正确解析，见该函数实现），所以这里不需要、
    # 也不应该为了"读对配置"这件事再做一次转换——直接把 state["target_market"]
    # 原样传给它即可。
    #
    # 这里单独转一次只是为了让本节点打印的日志和喂给 LLM 的 prompt 里，
    # 市场名称显示为中文（如"欧盟"）而不是代码（如"EU"），纯展示优化；
    # 即使不转换，功能也不会出错，只是日志/prompt 好看程度打折。
    # 按项目现有实际调用路径（main.py / market_branch_worker.py），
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
    regulation_dicts = get_regulation_dicts(market_config)  # 新增：组装完整 Dict，供写入 State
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

    regulation_dicts = applicable_regs  # ← 后续分类映射/身份映射全部基于过滤后的清单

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

    # ── 第二步：LLM 做优先级分析（不生成法规，只分析）──
    if not ENABLE_PLAN_LLM_ANALYSIS:
        print(f"⏭️  规划节点：ENABLE_PLAN_LLM_ANALYSIS=False，跳过 LLM 分析，直接使用 yaml 原始清单")
        regulation_list = regulation_dicts
        priority_analysis = []
    else:
        row_map = _build_row_key_map(regulation_dicts)
        regulation_list_text = "\n".join(
            f"- {key}: {reg['name']}" for key, reg in row_map.items()
        )

        prompt = PLAN_PROMPT_TEMPLATE.format(
            target_market = market,
            product_category = category,
            regulation_list_text = regulation_list_text,
            regulation_count = len(row_map),
        )

        print(f"⏳ 规划节点：LLM 正在分析优先级...")

        try:
            raw_response = ask_regpilot(
                user_question = prompt,
                system_prompt = "你是跨境出口合规专家，只输出符合格式要求的 JSON，不输出任何解释文字。",
                model = "deepseek-v4-pro",
                thinking = False,
                temperature = 0.1,
                max_tokens = 2048,
                json_mode = True,
            )

            cleaned = raw_response.strip()
            if cleaned.startswith("```"):
                cleaned = cleaned.split("```")[1]
                if cleaned.startswith("json"):
                    cleaned = cleaned[4:]
            parsed = json.loads(cleaned.strip())

            if not isinstance(parsed, dict) or "regulation_list" not in parsed:
                raise ValueError(f"LLM 返回了合法 JSON，但顶层结构不符合预期：{type(parsed).__name__}")

            llm_keys = [str(k).strip() for k in parsed["regulation_list"]]
            priority_analysis = parsed.get("priority_analysis", [])

            ordered = [row_map[k] for k in llm_keys if k in row_map]
            matched_keys = set(llm_keys)
            remaining = [reg for key, reg in row_map.items() if key not in matched_keys]
            regulation_list = ordered + remaining  # List[Dict]

        except Exception as e:
            print(f"⚠️  规划节点LLM分析失败/格式异常，降级使用 yaml 原始清单。错误：{e}")
            regulation_list = regulation_dicts
            priority_analysis = []

    print(f"✅ 规划节点完成 — {len(regulation_list)} 条法规进入检索队列，"
          f"{len(all_queries)} 条搜索词进入检索队列")

    return {
        **state,
        "regulation_list":         regulation_list,
        "search_keywords":         all_queries,           # ← 改动点：从 seed_queries 改为 all_queries
        "keyword_regulation_map":  keyword_regulation_map,  # ← 新增：身份解析重构
        "regulation_category_map": regulation_category_map,
        "product_attributes":      product_attributes,      # ← 新增：确保兜底计算的值也回写 State
        "attribute_source":        attribute_source,         # ← 新增：同上，兜底场景下均为 category_default
        "plan_metadata": {
            "tier":              tier,
            "priority_analysis": priority_analysis,
            "official_sources":  market_config.get("official_sources", []),
            "skipped_regulation_queries": skipped_regulations,  # ← 新增：方向C透明化日志
            "attribute_excluded_regulations": [  # ← 新增
                {"name": r["name"], "search_query": r.get("search_query"), "applies_when": r.get("applies_when")}
                for r in attribute_excluded_regs
            ],
        },
    }