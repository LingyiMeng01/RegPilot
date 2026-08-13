"""
深挖节点 — node_deep_dive.py

职责：
    对 supplemented_regulations 中已确认适用（status in normal/attention，
    非 is_forced_retain）且身份已确认（regulation_id 非空）的法规，检索并
    产出"具体测试项/认证流程/责任人要求/预估周期/预估成本"这类落地细节，
    回答用户"这条法规到底要不要管我这个SKU、划不划算现在就做"的问题。

设计定位（务必保持，与 node_plan/node_reflect/node_compare 的既有区分一致）：
    - 值不值得深挖：纯规则判断（should_deep_dive），不调用LLM——这一步的
      候选空间本身可枚举（regulation_meta.status 是否 disputed），不满足
      "依赖上下文的多解判断"这条agent决策点的门槛，写死规则更诚实。
    - sufficiency判断：LLM单步开放式输出，风险等级低于node_reflect的身份
      判定场景（deep_dive查错代价是"多花一次配额"，不是"误判法规身份"），
      因此允许LLM直接生成next_query本身，不走gap_type→模板的封闭映射。
    - 否决权边界：本节点任何判断都不影响 determine_status()，不改写
      status/confidence，只新增 deep_dive_results/deep_dive_log 两个
      独立字段。

2026-08 起（HITL机制迁移）：
    法规适用性澄清（原HITL would_trigger判断）已整体前移到
    node_attribute_gateway（parse_graph内部，plan之前）——用户在生成
    检索计划之前就把disputed法规的数值阈值确认清楚，不再需要deep_dive
    阶段"跑完才发现信息不足"再回头问。本节点不再判断/产出任何hitl_*
    字段，disputed法规是否已被上游确认适用改由 disputed_threshold_
    confirmed_ids（读自 plan_metadata，见 node_deep_dive() 主函数）决定
    是否仍需抑制展示（is_disputed 判断，见 deep_dive_one_item()）。
    node_hitl_gate.py 及其驱动的"批量打包+interrupt+resume"整套下游机制
    已删除。

2026-08（同批次）：_parse_json_output() 迁移至 src/utils/llm_json.py
    （改名为 parse_json_output，公开函数）——node_attribute_gateway.py
    新增的LLM答案解析同样需要这段"剥离```json围栏+json.loads"逻辑，
    两处各自维护一份重复实现不再是可接受状态，抽成共享模块后两处一并
    改为 import 复用。行为不变，只是实现位置和函数名（去掉下划线前缀）
    变化。
"""

import os
import re
from datetime import datetime

from src.state import RegPilotState, RegulationItem
from src import config_loader
from src.llm_client import ask_regpilot
from src.utils.log_format import truncate_title
from src.utils.llm_audit import (
    record_deep_dive_audit,
    set_audit_round,
)
from src.utils.llm_json import parse_json_output
from src.nodes.node_reflect import get_tavily_client

MAX_DEEP_DIVE_RETRIES = 2   # 硬上限（保险丝角色，不是决策者），超限强制 insufficient_capped

# 结构化抽取字段里，检索内容中没有具体数字/描述时的固定占位文案——
# 禁止LLM在没有依据时自行估算或凭经验编造，这条护栏和项目既有的
# "regulation_id不能被LLM生成"是同一类风控原则。
NO_DATA_PLACEHOLDER = "未搜到具体信息，建议咨询认证机构"


# ══════════════════════════════════════════════
# 一、值不值得深挖（纯规则，不调用LLM）
# ══════════════════════════════════════════════

def should_deep_dive(item: RegulationItem, market: str) -> tuple[bool, str | None]:
    """
    判断该条目是否值得进入 sufficiency 循环，返回 (是否深挖, 跳过原因)。

    前置条件（调用方 node_deep_dive() 主循环已过滤，这里是双重保险）：
        item 必须 status in (normal, attention)，非 is_forced_retain，
        regulation_id 非空（无身份的噪音条目深挖没有意义——deep_dive
        回答的是"这条具体法规怎么落地"，没有身份就没有"这条"可言）。
    """
    regulation_id = item.get("regulation_id")
    if not regulation_id:
        return False, "无regulation_id，非规划范围内法规，不深挖"
    if item.get("is_forced_retain"):
        return False, "强制保留占位条目，来源本身不可信，不深挖"
    return True, None
    # 注：disputed 状态法规不再在这里跳过——原设计误把"要不要展示确定性
    # 结论"和"要不要跑深挖循环搜集证据"混在同一个判断点，见下方
    # deep_dive_one_item() 里的 disputed 抑制逻辑。函数结构保留，
    # 为未来其他"低优先级"信号预留挂钩点。


# ══════════════════════════════════════════════
# 二、Sufficiency 判断（LLM单步，开放式输出）
# ══════════════════════════════════════════════

DEEP_DIVE_SUFFICIENCY_PROMPT_TEMPLATE = """你是出口合规专家，正在为「{target_market}」市场「{product_category}」
的「{regulation_name}」（{regulation_id}）搜集落地细节，目标是回答：
具体要测哪几项、走什么认证流程、大概找谁做、预估周期和费用区间。

已收集的信息（第{iteration}轮）：
{accumulated_context}

请判断：以上信息是否已经足够回答上述问题？

请只输出JSON，不要有任何其他文字：
{{"sufficient": true或false, "next_query": "如果不够，下一步该搜什么（具体查询词，不够则填null）", "reasoning": "一句话说明判断依据"}}
"""

DEEP_DIVE_EXTRACTION_PROMPT_TEMPLATE = """你是出口合规专家，请基于以下已收集的信息，为「{target_market}」市场
「{product_category}」的「{regulation_name}」（{regulation_id}）整理结构化的落地信息。

已收集的信息：
{accumulated_context}

严格规则（必须遵守）：
    - estimated_timeline_range / estimated_cost_range 这两个字段只能照抄以上信息中
      明确出现的具体数字/描述；以上信息中没有出现具体周期或费用时，字段值必须填
      "{no_data_placeholder}"，禁止自行估算或凭经验编造任何数字。
    - test_items / certification_process / responsible_party_note 同样只能总结
      以上信息中出现的内容，不得添加信息之外的内容。

请只输出JSON，不要有任何其他文字：
{{"test_items": ["测试项1", "测试项2"]或[], "certification_process": "认证流程简述或null", "responsible_party_note": "责任人/申请主体说明或null", "estimated_timeline_range": "...", "estimated_cost_range": "..."}}
"""


def _normalize_query(q: str | None) -> str:
    """原地打转判断用：去除大小写与多余空格后比较。"""
    if not q:
        return ""
    return re.sub(r"\s+", " ", q.strip().lower())


def _assess_sufficiency(
    regulation_name: str,
    regulation_id: str,
    target_market: str,
    product_category: str,
    accumulated_context: str,
    iteration: int,
    run_id: str,
) -> dict | None:
    """
    单步LLM调用，返回 {"sufficient": bool, "next_query": str|None, "reasoning": str}
    或 None（解析失败，调用方需保守按"不够"处理，但不再重试本轮，直接推进
    iteration避免死循环）。
    """
    prompt = DEEP_DIVE_SUFFICIENCY_PROMPT_TEMPLATE.format(
        target_market=target_market,
        product_category=product_category,
        regulation_name=regulation_name,
        regulation_id=regulation_id,
        iteration=iteration,
        accumulated_context=accumulated_context[:3000],
    )
    raw = ask_regpilot(
        user_question=prompt,
        temperature=0.2,
        max_tokens=300,
        model="deepseek-v4-flash",
        thinking=False,
        json_mode=True,
        timeout=20.0,
        call_tag="deep_dive_sufficiency",
    )
    parsed = parse_json_output(raw)

    trigger_reason = "gap_assessment_normal" if parsed else "gap_assessment_parse_failed"
    record_deep_dive_audit(
        run_id=run_id,
        call_tag="deep_dive_sufficiency",
        regulation_id=regulation_id,
        market=target_market,
        iteration=iteration,
        sufficient=parsed.get("sufficient") if parsed else None,
        next_query=parsed.get("next_query") if parsed else None,
        reasoning=parsed.get("reasoning", "") if parsed else f"[解析失败] raw={raw[:200]}",
        trigger_reason=trigger_reason,
    )
    return parsed


def _extract_structured_findings(
    regulation_name: str,
    regulation_id: str,
    target_market: str,
    product_category: str,
    accumulated_context: str,
) -> dict:
    """
    仅在 sufficient=True 后调用一次。解析失败时返回全字段占位值
    （而非抛异常中断整条法规的deep_dive），status由调用方另行标注。
    """
    prompt = DEEP_DIVE_EXTRACTION_PROMPT_TEMPLATE.format(
        target_market=target_market,
        product_category=product_category,
        regulation_name=regulation_name,
        regulation_id=regulation_id,
        accumulated_context=accumulated_context[:4000],
        no_data_placeholder=NO_DATA_PLACEHOLDER,
    )
    raw = ask_regpilot(
        user_question=prompt,
        temperature=0.0,
        max_tokens=600,
        model="deepseek-v4-pro",
        thinking=False,
        json_mode=True,
        timeout=25.0,
        call_tag="deep_dive_extraction",
    )
    parsed = parse_json_output(raw)
    if not parsed:
        return {
            "test_items": None,
            "certification_process": None,
            "responsible_party_note": None,
            "estimated_timeline_range": NO_DATA_PLACEHOLDER,
            "estimated_cost_range": NO_DATA_PLACEHOLDER,
            "_extraction_parse_failed": True,
        }
    parsed.setdefault("estimated_timeline_range", NO_DATA_PLACEHOLDER)
    parsed.setdefault("estimated_cost_range", NO_DATA_PLACEHOLDER)
    parsed["_extraction_parse_failed"] = False
    return parsed


# ══════════════════════════════════════════════
# 三、检索（复用 node_reflect 的 Tavily client，限定官方域名）
# ══════════════════════════════════════════════

def _search_for_deep_dive(query: str, include_domains: list[str]) -> str:
    """
    执行一次Tavily检索，返回拼接后的文本片段（供累积进 accumulated_context）。
    失败返回空字符串，不抛异常——deep_dive是锦上添花的信息补充，单次检索
    失败不应该中断整条法规的处理。
    """
    try:
        client = get_tavily_client()
        response = client.search(
            query=query,
            search_depth="advanced",
            max_results=3,
            include_answer=False,
            include_raw_content=False,   # 用 content 摘要即可，deep_dive不需要整页原文
            include_domains=include_domains if include_domains else None,
        )
    except Exception as e:
        print(f"      ⚠️ deep_dive检索失败：{e}")
        return ""

    chunks = []
    for result in response.get("results", []):
        title = result.get("title", "")
        content = result.get("content", "")
        url = result.get("url", "")
        if content:
            chunks.append(f"[来源：{title} | {url}]\n{content[:800]}")
    return "\n\n".join(chunks)


# ══════════════════════════════════════════════
# 四、单条法规的深挖循环
# ══════════════════════════════════════════════

def deep_dive_one_item(
    item: RegulationItem,
    target_market: str,
    product_category: str,
    include_domains: list[str],
    run_id: str,
    disputed_threshold_confirmed_ids: set[str],
) -> tuple[dict, list[dict]]:
    """
    对单条已确认值得深挖的法规执行完整循环：should_deep_dive已在调用方
    判断过，这里直接进 sufficiency 循环。

    disputed_threshold_confirmed_ids：由调用方 node_deep_dive() 从
        plan_metadata.disputed_threshold_confirmed_regulations 读出并传入
        ——这些法规虽然 yaml 里 status=="disputed"，但已经在 parse_graph
        的 node_attribute_gateway 阶段被数值阈值判断确认适用，不应再走
        下方的 disputed 抑制展示逻辑。

    返回 (result, log_entries)：
        result 直接对应 state["deep_dive_results"][regulation_id] 的结构
        log_entries 是本次循环产生的过程记录，供调用方拼进 deep_dive_log
    """
    regulation_id = item["regulation_id"]
    regulation_name = item.get("name", regulation_id)
    regulation_meta = config_loader.get_regulation_meta(target_market, regulation_id)
    is_disputed = (
        bool(regulation_meta and regulation_meta.get("status") == "disputed")
        and regulation_id not in disputed_threshold_confirmed_ids
    )

    accumulated_context = item.get("snippet", "") or "（暂无检索内容）"
    log_entries = []
    prev_query_normalized = None
    sufficiency_status = "insufficient_capped"
    findings = None

    for iteration in range(1, MAX_DEEP_DIVE_RETRIES + 2):  # 首次判断 + 最多MAX次重试
        assessment = _assess_sufficiency(
            regulation_name, regulation_id, target_market, product_category,
            accumulated_context, iteration, run_id,
        )

        if assessment is None:
            log_entries.append({
                "regulation_id": regulation_id,
                "iteration": iteration,
                "action": "assessment_parse_failed",
            })
            break

        if assessment.get("sufficient"):
            sufficiency_status = "sufficient"
            log_entries.append({
                "regulation_id": regulation_id,
                "iteration": iteration,
                "action": "sufficient",
                "reasoning": assessment.get("reasoning", ""),
            })
            break

        next_query = assessment.get("next_query")
        next_query_normalized = _normalize_query(next_query)

        # 原地打转检测：连续两次 next_query 标准化后相同
        if next_query_normalized and next_query_normalized == prev_query_normalized:
            log_entries.append({
                "regulation_id": regulation_id,
                "iteration": iteration,
                "action": "loop_detected",
                "next_query": next_query,
            })
            record_deep_dive_audit(
                run_id=run_id,
                call_tag="deep_dive_sufficiency",
                regulation_id=regulation_id,
                market=target_market,
                iteration=iteration,
                sufficient=False,
                next_query=next_query,
                reasoning="连续两次生成相同查询，判定原地打转，强制终止",
                trigger_reason="gap_assessment_loop_detected",
            )
            break

        if iteration > MAX_DEEP_DIVE_RETRIES or not next_query:
            log_entries.append({
                "regulation_id": regulation_id,
                "iteration": iteration,
                "action": "max_retries_reached",
            })
            break

        print(
            f"      🔍 [deep_dive] {truncate_title(regulation_name, 60)} "
            f"第{iteration}轮：{assessment.get('reasoning', '')[:60]}，续搜：{next_query}"
        )
        new_content = _search_for_deep_dive(next_query, include_domains)
        if new_content:
            accumulated_context = f"{accumulated_context}\n\n[第{iteration}轮补充检索]\n{new_content}"

        log_entries.append({
            "regulation_id": regulation_id,
            "iteration": iteration,
            "action": "retried",
            "next_query": next_query,
            "reasoning": assessment.get("reasoning", ""),
        })
        prev_query_normalized = next_query_normalized

    if sufficiency_status == "sufficient":
        if is_disputed:
            # ← 新增：法规适用性本身存在争议时，即使搜集到的信息看似充分，
            # 也不生成结构化落地结论——避免把"我们还不确定该不该管"包装成
            # "测试项是这些"这种确定性表述。顺带省了一次结构化抽取调用。
            sufficiency_status = "disputed_suppressed"
            findings = None
        else:
            findings = _extract_structured_findings(
                regulation_name, regulation_id, target_market, product_category, accumulated_context,
            )
            if findings.get("_extraction_parse_failed"):
                sufficiency_status = "insufficient_capped"

    result = {
        "test_items": (findings or {}).get("test_items"),
        "certification_process": (findings or {}).get("certification_process"),
        "responsible_party_note": (findings or {}).get("responsible_party_note"),
        "estimated_timeline_range": (findings or {}).get("estimated_timeline_range", NO_DATA_PLACEHOLDER),
        "estimated_cost_range": (findings or {}).get("estimated_cost_range", NO_DATA_PLACEHOLDER),
        "sufficiency_status": sufficiency_status,
        "gap_iterations": len(log_entries),
        "skip_reason": None,
    }
    return result, log_entries


# ══════════════════════════════════════════════
# 五、节点主函数
# ══════════════════════════════════════════════

def node_deep_dive(state: RegPilotState) -> RegPilotState:
    """
    读取：supplemented_regulations, target_market, product_category, plan_metadata
    写入：deep_dive_results, deep_dive_log

    本节点只负责深挖循环本身（搜集落地细节）。法规适用性澄清（原HITL
    机制）已整体前移到 parse_graph 内部的 node_attribute_gateway，本节点
    只读取其间接产出（plan_metadata.disputed_threshold_confirmed_regulations）
    决定是否仍需对某条 disputed 法规抑制结构化结论展示，不直接参与澄清。
    """
    regulations = state.get("supplemented_regulations", [])
    target_market = state.get("target_market", "未知市场")
    product_category = state.get("product_category", "未知产品")
    run_id = os.getenv("REGPILOT_RUN_ID", datetime.today().strftime("%Y%m%d"))

    set_audit_round("deep_dive")

    print(f"⏳ 深挖节点：开始处理「{target_market}」市场，共 {len(regulations)} 条已确认法规...")

    market_config = config_loader.load_market_config(target_market) or {}
    official_sources = market_config.get("official_sources", [])
    include_domains = [s["domain"] for s in official_sources] if official_sources else []

    # disputed_threshold 二次过滤在 node_plan 阶段确认适用的法规集合——
    # 这些法规虽然 yaml 里 status=="disputed"，但用户已在 parse_graph 的
    # node_attribute_gateway 阶段被结构化数值阈值判断确认适用，deep_dive
    # 阶段不应再对它们做 disputed 展示抑制。
    disputed_threshold_confirmed_ids = {
        r["id"] for r in (state.get("plan_metadata") or {}).get(
            "disputed_threshold_confirmed_regulations", []
        )
    }

    deep_dive_results = {}
    deep_dive_log = []
    skipped_count = 0
    processed_count = 0

    for item in regulations:
        if item.get("status") not in ("normal", "attention") or item.get("is_forced_retain"):
            continue

        worth, skip_reason = should_deep_dive(item, target_market)
        regulation_id = item.get("regulation_id")

        if not worth:
            if regulation_id:
                deep_dive_results[regulation_id] = {
                    "test_items": None,
                    "certification_process": None,
                    "responsible_party_note": None,
                    "estimated_timeline_range": NO_DATA_PLACEHOLDER,
                    "estimated_cost_range": NO_DATA_PLACEHOLDER,
                    "sufficiency_status": "skipped_low_priority",
                    "gap_iterations": 0,
                    "skip_reason": skip_reason,
                }
                deep_dive_log.append({
                    "regulation_id": regulation_id,
                    "action": "skipped_low_priority",
                    "reason": skip_reason,
                })
            skipped_count += 1
            continue

        result, log_entries = deep_dive_one_item(
            item, target_market, product_category, include_domains, run_id,
            disputed_threshold_confirmed_ids,
        )
        deep_dive_results[regulation_id] = result
        deep_dive_log.extend(log_entries)
        processed_count += 1

        status_icon = "✅" if result["sufficiency_status"] == "sufficient" else "⚠️"
        print(
            f"   {status_icon} [{processed_count}] {truncate_title(item.get('name', ''), 60)} "
            f"→ {result['sufficiency_status']}（{result['gap_iterations']}轮）"
        )

    print(f"✅ 深挖节点完成 — 处理 {processed_count} 条，跳过 {skipped_count} 条")

    return {
        **state,
        "deep_dive_results": deep_dive_results,
        "deep_dive_log": deep_dive_log,
    }