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


def _build_category_map(market_config: dict) -> dict[str, str]:
    """
    从 markets.yaml 的 regulations 列表构建「法规名 → 分类」映射字典。

    用途：供 node_report 做分类时优先查询，替代纯关键词匹配，
         从根源上解决 EPR 误匹配 Entrepreneurship 这类子字符串 bug。

    可扩展方向：
      - V2 支持多市场时，可合并多个市场的 category_map，key 冲突时以主市场优先
    """
    category_map: dict[str, str] = {}
    for reg in market_config.get("regulations", []):
        name     = reg.get("name", "").strip()
        category = reg.get("category", "").strip()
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
    读取：target_market, product_category
    写入：regulation_list, search_keywords, plan_metadata, regulation_category_map
    """

    market   = state["target_market"]
    category = state["product_category"]

    print(f"⏳ 规划节点：正在加载「{market}」市场配置...")

    # ── 第一步：从 yaml 读取权威配置（不依赖 LLM）──
    market_config = load_market_config(market)
    regulation_dicts = get_regulation_dicts(market_config)  # 新增：组装完整 Dict，供写入 State
    seed_queries = get_seed_queries(market_config)

    # ── 方向C：只为"seed_queries覆盖不到"的法规生成专项搜索词 ──
    # 已覆盖的法规记录进 skipped_regulations，写入 plan_metadata 做透明化日志
    coverage = get_regulation_query_coverage(market_config)
    regulation_queries = coverage["uncovered_queries"]
    skipped_regulations = coverage["skipped"]

    all_queries = list(dict.fromkeys(seed_queries + regulation_queries))

    # 如果是 Tier 3 市场，附加提醒
    tier = market_config.get("tier", 1)
    if tier == 3:
        risk_note = market_config.get("risk_note", "")
        print(f"⚠️  {market} 属于第三级监控市场，{risk_note}")

    # ── 构建法规分类映射，写入 State 供 node_report 使用 ──
    regulation_category_map = _build_category_map(market_config)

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
        "plan_metadata": {
            "tier":              tier,
            "priority_analysis": priority_analysis,
            "official_sources":  market_config.get("official_sources", []),
            "skipped_regulation_queries": skipped_regulations,  # ← 新增：方向C透明化日志
        },
    }