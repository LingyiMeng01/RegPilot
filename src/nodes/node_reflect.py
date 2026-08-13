"""
补全节点 — node_reflect.py

职责：
    对 validated_regulations 中 expired / attention 条目执行二次搜索，
    用更精准的官方结果替换或补充，输出 supplemented_regulations。

处理策略：
    C级来源 expired  → 前置过滤，直接丢弃，不做二次搜索
                        （C级内容本身不可信，二次搜索也是在C级域名里搜，没有意义；
                         node_validate 已做硬规则过滤，此处是双重保险）
    S/A/B级 expired  → 执行二次搜索（限定 include_domains），找到更优结果则替换，找不到则丢弃
    attention        → 执行二次搜索，找到更优结果则替换，找不到则保留原条目
    normal           → 直接保留，不做任何处理

核心设计约定：
    - regulation_id 是身份判定的唯一权威来源，由 node_identify 写入，本节点只读不重新推断
    - 核心法规（regulation_id 非空）享有两项特殊待遇：
        1. relevance=0 时二次搜索结果仍保留候选（避免被短 snippet 误判连累）
        2. 二次搜索彻底找不到替代时，强制保留原条目并标注 is_forced_retain=True，
           确保用户在报告里一定能看到这条必检法规的存在（哪怕来源不可靠）
    - 全球统一标准（UN 38.3 / IEC 62133-2 / IEC 62368-1 等）通过 is_cross_market 标记
      动态切换到 IEC/ISO/UNECE 域名白名单，不套用市场专属域名
    - reflect_log 是本节点唯一的处理过程记录，下游 node_report 完全依赖这份日志渲染
      报告第三部分「补全说明」；日志需要在法规号去重（dedupe_by_identity）之后回填
      survived_final_dedup 字段，否则日志展示的是去重前快照，会和最终正文对不上
    - 已知结论复用（2026-07-10 新增，沙特案例 EV法规误顶替 power bank 法规排查）：
      二次搜索是一次独立的 Tavily 查询 + LLM 重新打分，对 pipeline 自己在同一次
      运行里已经得出的结论一无所知。同一 source_url 若在第一轮验证
      （validated_regulations）里已被明确判定 status=="expired" 且 relevance<=0，
      二次搜索命中同一 URL 时不采信本次重新打分，直接排除出候选池——不新增
      否决点，只是让"谁能判relevance<=0"这件事在同一次运行内保持前后一致，
      is_planned 的两项特殊待遇（见上方）本身不变。详见 reflect_one_item()
      内 known_irrelevant_urls 参数与 node_reflect() 主函数里的黑名单构建注释。

可扩展方向：
    - 将 MAX_REFLECT_ROUNDS 改为多轮，对首次补全仍为 expired 的条目再次尝试
    - regulation_list 匹配失败时接入 LLM 重构查询词（当前用 URL 法规号兜底）
    - 对 reflect_log 做统计分析，输出补全成功率指标
    - 接入「法规替代关系」触发条件（当前条目被新法规替代时主动补搜新法）
"""

import os
import json
import time
from datetime import datetime
from tavily import TavilyClient
from dotenv import load_dotenv
from src import config_loader
from src.llm_client import ask_regpilot
from src.state import RegPilotState, RegulationItem, make_regulation_item, regulation_item_from_dict
from src.utils.log_format import truncate_title
from src.utils.llm_audit import record_relevance_audit, record_gap_assessment_audit, set_audit_round
from src.nodes.node_validate import (
    score_authority,
    score_regulation_level,
    score_recency,
    score_relevance,
    calculate_confidence,
    determine_status,
    extract_authority,
    HUMAN_REVIEW_CAP,
)
from src.nodes.node_retrieve import (
    get_authority_level,
    AUTHORITY_SCORE_MAP,
    extract_domain,
    detect_language,
    extract_regulation_number,
    _THIRD_PARTY_HEURISTIC,
)
# dedupe_by_identity 复用 node_retrieve.py 的法规号识别规则表（EU_CELEX / EU_UK_SLASH /
# US_CFR / BR_NUMERO_ANO 等多格式），实现本身在 src/utils/dedupe.py，本文件不重复维护一份，
# 避免两处改一边忘了改另一边导致去重结果不一致。
from src.utils.dedupe import dedupe_by_identity
from src.utils.reflect_log_utils import categorize_reflect_log

load_dotenv()


def _log_title_dedup_merges(merge_audit_log: list, reflect_log: list) -> None:
    """
    P1-2 修复配套：把 dedupe_by_identity(merge_audit_log=...) 产出的近似标题
    聚类判定，转换成 reflect_log 条目（action="title_dedup_merged"），实现
    "合并留痕、可审计"（防线4）——此前这类聚类判定完全不落地，只是静默
    影响最终去重结果，出问题时无从查起。

    字段沿用 reflect_log 现有命名惯例（original_name / action / reason / kept），
    并追加 domain / match_confidence / matched_representative_title 三个
    本类目专属字段，供 node_report 渲染时展示"这条候选是因为什么原因、
    和谁判定为同一页面变体"。

    不参与 survived_final_dedup 回填——这类记录描述的是"聚类分组"这一步，
    不是"是否最终活过法规号去重"，语义与 replaced/not_found 系列不同，
    没有对应的正文条目要去核对是否存活。
    """
    for entry in merge_audit_log:
        reflect_log.append({
            "original_name":                 entry.get("candidate_title", ""),
            "original_status":               "unresolved_identity",
            "action":                        "title_dedup_merged",
            "domain":                        entry.get("domain", ""),
            "matched_representative_title":  entry.get("matched_representative_title", ""),
            "match_confidence":              entry.get("confidence", ""),
            "reason":                        entry.get("reason", ""),
            # kept 语义与 not_found 分支的 kept=False 不同：那里表示"确实丢弃、
            # 报告里彻底消失"，这里的记录根本不对应正文里的独立条目（内容已
            # 归并进代表候选，谁最终胜出由 merged_from 机制体现），用 False
            # 会让读者误以为这是一次"丢弃"。改用 None 表示"kept这个概念对
            # 该action不适用"。categorize_reflect_log / node_report 里所有
            # 读取 kept 字段的地方都同时限定了 action=="not_found"（见
            # reflect_log_utils.py 与 node_report.py 的判定条件），
            # title_dedup_merged 记录的 action 不是 "not_found"，不会被
            # 这些分支读取到——这处改动因此不影响任何现有统计口径，
            # 纯粹是语义澄清（2026-07-11 确认）。
            "kept":                          None,
        })

# ══════════════════════════════════════════════
# 配置常量
# ══════════════════════════════════════════════

REFLECT_STATUSES = ["expired", "attention"]   # 触发二次搜索的状态
MAX_REFLECT_ROUNDS = 1                        # 遗留常量：原"非空即停"循环用，
                                               # 已被下方 MAX_REFLECT_RETRIES +
                                               # gap-driven 机制取代（见
                                               # reflect_item_with_gap_retry()），
                                               # 保留定义避免影响其他引用点，
                                               # node_reflect() 主循环不再使用它。


# ══════════════════════════════════════════════
# Tavily 客户端
# ══════════════════════════════════════════════

def get_tavily_client() -> TavilyClient:
    api_key = os.getenv("TAVILY_API_KEY")
    if not api_key:
        raise ValueError("❌ 未找到 TAVILY_API_KEY，请检查 .env 文件")
    return TavilyClient(api_key=api_key)


# ══════════════════════════════════════════════
# 判断是否值得二次搜索
# ══════════════════════════════════════════════

def should_reflect(item: RegulationItem) -> tuple[bool, str]:
    """
    判断该条目是否值得执行二次搜索，返回 (是否搜索, 原因说明)。

    判断逻辑直接读取 authority_level 字段（node_validate 已写入），零 LLM 调用：
    能走到 node_reflect 的条目 authority_level 一定是 S/A/B（C 级已被前置过滤），
    这些来源本身可信，是否值得二次搜索的判断结果几乎全是 YES，不需要额外调 LLM。

    早退分支：无 regulation_id（不在规划范围内的噪音条目）且 relevance=0（LLM 已判定
    内容明确无关）时直接跳过——这种情况问题不是"来源过期需要更新链接"，而是"这条
    内容本来就不该出现在报告里"，二次搜索只是在原 query 基础上换个说法重新验证同一个
    结论，最终都会被丢弃，直接跳过效果等价且节省 Tavily 配额。
    """
    authority_level = item.get("authority_level", "C")

    if authority_level == "C":
        # 理论上不应出现（node_validate 已过滤），此处是双重保险
        return False, "C级来源，前置过滤"

    no_regulation_id = not item.get("regulation_id")
    relevance_score = item.get("score_detail", {}).get("relevance_score", None)
    if no_regulation_id and relevance_score == 0:
        return False, "非规划法规且relevance=0，已确认无关，跳过二次搜索"

    # B级来源信息可靠性有限，但二次搜索会限定 include_domains，
    # 结果只会返回 S/A 级官方域名，所以仍然值得尝试
    return True, f"{authority_level}级来源，执行二次搜索"


# ══════════════════════════════════════════════
# 搜索词构造
# ══════════════════════════════════════════════

def build_reflect_query(item: RegulationItem, regulation_list: list = None) -> str:
    """
    为需要补全的条目构造二次搜索关键词，三级优先策略，查询词越精准补全成功率越高：

    第1优先：item.regulation_id 直接命中 regulation_list 中对应法规的 search_query
             （来自 markets.yaml 的精准查询词）——regulation_id 已由 node_identify
             阶段判定好，这里只做一次 O(1) 字典查找，不再现场用正则反推法规归属。
    第2优先：从 source_url 中提取法规号，构造 "<法规号> EUR-Lex official" 格式查询，
             解决 EUR-Lex 索引标题格式不适合直接搜索的问题。
    第3优先（兜底）：截取条目标题前80字符，保证对未知条目的兜底覆盖。
    """
    reg_id = item.get("regulation_id")
    if reg_id and regulation_list:
        for reg in regulation_list:
            if reg.get("id") == reg_id:
                sq = reg.get("search_query", "")
                if sq:
                    return truncate_title(sq, max_len=150)   # 120→150，搜索词本身可能较长
                break

    url = item.get("source_url", "")
    if url:
        reg_num = extract_regulation_number(url)
        if reg_num:
            if "eur-lex.europa.eu" in url or "eur-lex" in item.get("name", "").lower():
                return f"{reg_num} EUR-Lex official"
            else:
                return f"{reg_num} official regulation"

    return truncate_title(item.get("name", ""), max_len=90)   # 80→90


# ══════════════════════════════════════════════
# 内容质量校验（2026-07-09 新增：EMC 2014/30 案例排查）
# ══════════════════════════════════════════════

def _looks_like_page_chrome(text: str) -> bool:
    """
    粗略判断一段文本是不是页面骨架（导航栏/cookie弹窗/图片alt文本），
    而不是法规正文本身。

    背景：reflect_one_item() 优先用 Tavily 的 raw_content（页面原始抓取全文）
    而非 content（AI摘要），目的是给 score_relevance() 更完整的上下文
    （见下方 raw_content 取值处注释）。但 raw_content 未经任何清洗，
    页面若未渲染完成，抓到的可能是"Choose the experimental features"
    这类EUR-Lex功能菜单文字、cookie弹窗、Markdown图片alt文本（"![...]"），
    而非条文正文——LLM读到这类内容会合理地判"明确无关"，但这不是
    对法规本身的判断，是抓取失败。

    这里只覆盖 EUR-Lex 页面实测到的已知特征，不是通用页面骨架检测器，
    命中新的页面结构需要补充关键词。
    """
    if not text:
        return True
    junk_markers = (
        "choose the experimental features",
        "accept all cookies",
        "cookie",
        "![",       # Markdown图片语法，正文极少在开头出现
        "##### ",   # Markdown五级标题，多见于页面导航/功能区块
    )
    lowered = text[:300].lower()
    return any(m in lowered for m in junk_markers)


# ══════════════════════════════════════════════
# 单条目二次搜索
# ══════════════════════════════════════════════

def reflect_one_item(
    client:           TavilyClient,
    item:             RegulationItem,
    official_sources: list,
    product_category: str,
    target_market:    str,
    include_domains:  list,
    regulation_list:  list = None,
    is_planned:       bool = False,   # 核心法规（regulation_id非空）放宽 relevance 过滤门槛
    purchasable_ids:  set = None,     # IEC/UN等付费标准的regulation_id集合，
                                       #   命中时放宽B级来源的候选资格（正文付费，
                                       #   官方域名下搜不到原文，只能靠权威机构解读）
    known_irrelevant_urls: set = None,  # 本次运行第一轮验证（validated_regulations）里
                                       #   已经被判定 status=="expired" 且 relevance<=0 的
                                       #   source_url 集合。见 node_reflect() 主函数里的
                                       #   构建注释和文件头"已知结论复用"说明——防止同一份
                                       #   内容在二次搜索里被重新打分成"看似相关"，蒙混过关。
    query_override:   str = None,     # ← 新增（任务2）：非None时优先于内部
                                       #   build_reflect_query() 的结果，供
                                       #   reflect_item_with_gap_retry() 传入
                                       #   gap-driven拼接出的查询词。本参数只改变
                                       #   "查什么"，不改变本函数"单次搜索+打分"
                                       #   的职责边界——重试要不要继续、下一次搜
                                       #   什么，由调用方决定，不是本函数关心的事。
    disputed_threshold_confirmed_ids: set = None,  # ← 新增：已被数值阈值判断确认
                                       #   适用的法规id集合，与 node_validate.py
                                       #   同一逻辑——命中时不再让下方
                                       #   regulation_meta 走 disputed 展示模板。
) -> list[RegulationItem]:
    """
    对单条 expired/attention 条目执行二次搜索，返回验证后的新官方结果列表（可能为空）。
    使用与 node_validate 完全相同的四维度评分逻辑，保证评分标准一致。
    """
    purchasable_ids = purchasable_ids or set()
    is_purchasable = item.get("regulation_id") in purchasable_ids
    # 允许进入最终候选列表的权威等级：默认S/A；若该法规是付费标准，放宽到含B级
    allowed_levels = ("S", "A", "B") if is_purchasable else ("S", "A")

    query = query_override or build_reflect_query(item, regulation_list=regulation_list)

    response = None
    for attempt in range(2):  # 最多尝试2次（第0次 + 重试1次）
        try:
            response = client.search(
                query=query,
                search_depth="advanced",
                max_results=3,
                include_answer=False,
                include_raw_content=True,
                include_domains=include_domains if include_domains else None,
            )
            break
        except Exception as e:
            if attempt == 0:
                print(f"   ⚠️  二次搜索失败，2秒后重试：{e}")
                time.sleep(2)
            else:
                print(f"   ⚠️  二次搜索重试仍失败，放弃：{e}")
                return []

    if not response:
        return []

    official_domains = [s["domain"] for s in official_sources] if official_sources else []
    new_items = []

    for result in response.get("results", []):
        url = result.get("url", "")
        domain = extract_domain(url)
        lang = detect_language(domain)

        is_official = any(od in domain for od in official_domains)
        authority_level = get_authority_level(domain)
        authority_score = AUTHORITY_SCORE_MAP[authority_level]

        # ── include_domains 实际生效性硬校验 ──
        # Tavily 的 include_domains 承诺是硬过滤，但实测在指定域名内容稀疏时
        # （如 IEC/ISO/UNECE 多为付费墙）仍可能返回白名单外域名。不信任 API 承诺，
        # 代码层强制校验，但不能无脑打 C 级，否则会误杀 recognized_third_party
        # 里正经的 B 级机构（它们按设计本就不在 include_domains 里）：
        #   S/A/B 已被正式识别            → 不误伤
        #   不在名单但域名特征像检测机构   → 降级 U，待人工确认
        #   真正认不出来的野生域名        → 降级 C，交给 node_validate 硬规则拦截
        # 这里只调整本次搜索结果的权威等级评分，confidence 会因此联动重新计算，
        # 来源被打低分后更容易触发下方的强制保留兜底分支，这是预期内的效果——
        # 虚假高分的商业网站不该被当成"找到了更优来源"。
        if include_domains and not any(d in domain for d in include_domains):
            if authority_level in ("S", "A", "B"):
                pass
            elif _THIRD_PARTY_HEURISTIC.search(domain):
                authority_level = "U"
                authority_score = AUTHORITY_SCORE_MAP["U"]
            else:
                authority_level = "C"
                authority_score = AUTHORITY_SCORE_MAP["C"]

        # ── 来源分类打标（2026-07 新增：purchasable_standard 双轨检索配套）──
        # official_source：域名命中官方白名单，原文本身
        # standard_interpretation：付费标准专属——B级权威检测机构对标准的解读，
        #   不是原文，但对确认"标准是否存在、现行版本、适用范围"有效
        # None：既非官方也非权威解读，走原有流程（大概率被后续状态判定拦截）
        if is_official:
            source_category = "official_source"
        elif is_purchasable and authority_level == "B":
            source_category = "standard_interpretation"
        else:
            source_category = None

        # ── needs_human_review 判断（问题8同步修复，2026-07-05）──
        # 与 node_retrieve.py 保持同一套口径。本函数场景下 regulation_id 是从
        # 原条目继承而来（补全的定义就是"找同一部法规的更优来源"），不存在
        # node_retrieve 那种"打标/收回标签"的分支，因此改用 source_category
        # is not None 作为"是否会被下游采信"的等价信号：只有 standard_
        # interpretation（非官方但被采纳为B级解读来源）才会真正进入报告，
        # 纯 C/None 级别的候选本来就会被 determine_status 拦截，无需重复标记。
        needs_human_review = (
            (lang != "en" and is_official)
            or (
                not is_official
                and authority_level in ("B", "U")
                and source_category is not None
            )
        )

        # 标题为空时从 URL 提取法规号作为后备标题，比显示"未知标题"更有信息量
        raw_title = result.get("title", "") or ""
        if not raw_title.strip():
            from src.nodes.node_retrieve import extract_regulation_number
            reg_num = extract_regulation_number(url)
            raw_title = f"Regulation {reg_num}" if reg_num else f"Official Source ({domain})"

        # 优先用 raw_content（页面原始正文），回退到 content（Tavily 摘要）：
        # raw_content 信息量更大，能显著减少 score_relevance 因 snippet 过短而误判低分。
        # ← 新增（2026-07-09）：raw_content 若像页面骨架（导航栏/cookie弹窗等），
        # 回退到更干净但更短的 content 摘要——EMC 2014/30 案例证实，
        # 未经校验的 raw_content 有时抓到的是页面外壳而非正文，直接喂给LLM
        # 会导致"明确无关"的误判，且这种误判无法从最终结果区分出来，
        # 后果比"信息不足保守保留"更危险。
        raw_content = result.get("raw_content") or ""
        tavily_content = result.get("content", "")
        if _looks_like_page_chrome(raw_content) and tavily_content and not _looks_like_page_chrome(tavily_content):
            snippet = tavily_content[:1000]
        else:
            snippet = (raw_content or tavily_content)[:1000]

        raw = {
            "name": raw_title,
            "source_url": url,
            "domain": domain,
            "snippet": snippet,
            "retrieved_date": datetime.today().strftime("%Y-%m-%d"),
            "published_date": result.get("published_date", None),
            "is_official": is_official,
            "keyword_used": query,
            "content_language": lang,
            "needs_human_review": needs_human_review,
            "authority_level": authority_level,
            "authority_score": authority_score,
            "source_category": source_category,
        }

        # ── 四维度评分（与 node_validate 逻辑完全一致）──
        a_score = score_authority(raw)
        l_score, l_label, l_status = score_regulation_level(raw)
        r_score, r_desc = score_recency(raw, l_label)

        # ⚠️ 有意行为，不要"补全"以下两个字段 ⚠️
        # raw 字典不携带 title_prefilter_passed / regulation_id，
        # score_relevance() 内部对这两个字段的默认取值分别是
        # True（视为"标题粗筛已通过"）和 False（视为"无身份标签"）：
        #     use_fast_tier = (not title_prefilter_passed) and (not has_regulation_id)
        #                   = (not True) and (not False) = False
        # 也就是说，二次搜索阶段的语义评分【恒定走 full 通道（deepseek-v4-pro）】，
        # 不会被路由到 fast 通道（deepseek-v4-flash）。
        #
        # 这是设计决策，不是遗漏：node_reflect 处理的是已经被判 expired/attention、
        # 需要二次确认的条目（含核心法规兜底），属于"已知有问题，需要精细判断"的
        # 场景，理应比首轮检索更谨慎，不应该为了省成本被降级到速评通道。
        #
        # 如果后续为了"字段一致性"给 raw 补上 title_prefilter_passed（比如对二次
        # 搜索结果也跑一遍标题粗筛）或 regulation_id，会在不知情的情况下让补全阶段
        # 意外漏进 fast 通道，改变本节点的评估严谨度。如确实需要在二次搜索阶段引入
        # 标题粗筛，必须同步在此处显式覆盖，强制 full 通道，例如：
        #     raw["title_prefilter_passed"] = True   # 强制 full，不受粗筛结果影响
        #
        # ← 新增（regulation_meta 注入）：raw 依然不带 regulation_id（上面这段
        # 注释描述的 fast/full 路由设计完全不变），但外层 item（本函数发起二次
        # 搜索前已知的原条目）本来就带着 regulation_id——item 和 raw 是同一部
        # 法规的"旧候选/新候选"关系，这里单独把 item 的身份信息喂给 relevance
        # 打分，让 full 通道能看到"已确认属于哪部法规"，不影响 raw 本身、
        # 不改变 use_fast_tier 的判断结果。
        _reflect_regulation_meta = (
            config_loader.get_regulation_meta(target_market, item.get("regulation_id"))
            if item.get("regulation_id") else None
        )
        _reflect_disputed_overridden = bool(
            _reflect_regulation_meta and item.get("regulation_id") in (disputed_threshold_confirmed_ids or set())
        )
        if _reflect_disputed_overridden:
            _reflect_regulation_meta = {**_reflect_regulation_meta, "status": None}
        rel_score, rel_desc, rel_status = score_relevance(
            raw, product_category, target_market, regulation_meta=_reflect_regulation_meta,
            disputed_threshold_overridden=_reflect_disputed_overridden,
        )
        confidence = calculate_confidence(a_score, l_score, r_score, rel_score)

        if raw.get("needs_human_review", False):
            confidence = min(confidence, HUMAN_REVIEW_CAP)

        if l_status == "parse_failed" or rel_status == "parse_failed":
            confidence = min(confidence, HUMAN_REVIEW_CAP)

        # v4新增：与node_validate.py保持同一套confidence展示口径——身份保护降级的
        # 候选不应该携带一个由relevance=0拉低但未做任何封顶处理的confidence数字
        if rel_score <= 0 and is_planned:
            confidence = min(confidence, HUMAN_REVIEW_CAP)

        status = determine_status(
            confidence, authority_level, rel_score, l_score,
            source_category=source_category,
            has_regulation_id=is_planned,    # ← 新增（v4）：修复此前"打印保留候选、
                                             #   实际因status==expired被return过滤掉"的真bug。
                                             #   is_planned在本函数已经算好，此前只是没传给
                                             #   determine_status()，导致它对"身份已确认"这件事
                                             #   一无所知，relevance=0时依然判expired，
                                             #   与下方return语句里is_planned的放宽条件互相矛盾。
        )
        authority = extract_authority(raw)

        # 新候选继承原条目的 regulation_id：补全的目的是"找到这条法规更新的版本"，
        # 新候选和原条目逻辑上是同一部法规，不重新判断身份。
        # is_forced_retain 不传 → 工厂默认 False：二次搜索找到的候选，是否要标记
        # 强制保留由主循环调用方按结局决定，本函数只负责产出候选本身。
        validated_item = make_regulation_item(
            name=raw["name"],
            authority=authority,
            source_url=raw["source_url"],
            domain=raw["domain"],
            snippet=raw["snippet"],
            retrieved_date=raw["retrieved_date"],
            is_official=raw["is_official"],
            status=status,
            confidence=confidence,
            content_language=raw["content_language"],
            needs_human_review=raw["needs_human_review"],
            authority_level=authority_level,
            regulation_id=item.get("regulation_id"),
            source_category=source_category,
            is_anchor_source=False,  # 二次搜索结果，锚点数据不会经过这条路径
            score_detail={
                "authority_score": a_score,
                "level_score": l_score,
                "level_label": l_label,
                "level_status": l_status,
                "recency_score": r_score,
                "recency_desc": r_desc,
                "relevance_score": rel_score,
                "relevance_desc": rel_desc,
                "relevance_status": rel_status,
                "parse_failed": (l_status == "parse_failed" or rel_status == "parse_failed"),
                "hard_filter": False,
                "identity_protected": (rel_score <= 0 and is_planned),  # ← 新增（v4）
            },
        )
        new_items.append(validated_item)

    # ── 已知结论复用：剔除本次运行第一轮验证已明确判无关的 URL ──
    # 背景（详见文件头"核心设计约定"下方新增说明）：二次搜索是一次完全独立的
    # Tavily 查询 + LLM 重新打分，对 pipeline 自己在同一次运行里已经得出的
    # 结论一无所知。同一份内容（同一 source_url）如果在第一轮验证
    # （node_validate，对应 validated_regulations）里已经被明确判定
    # status=="expired" 且 relevance<=0（"内容明确无关"），二次搜索这次
    # 重新打分即使给出 relevance>0，也不采信——不是因为这次评分一定错，
    # 而是同一次运行里不允许自相矛盾：不能第一轮说"无关"，几十行日志之后
    # 因为换了个 query 重新搜到同一个 URL，就当作"找到更优来源"直接顶替。
    #
    # 注意这里剔除发生在 filtered_by_relevance 诊断打印【之前】：命中黑名单的
    # 候选不需要、也不应该走"relevance<=0 但因 is_planned 保留候选"那条打印
    # 分支——它已经被本次独立评分判成 relevance>0（否则会被下面的
    # filtered_by_relevance 正常拦下），走到这里说明是"评分本身给出了矛盾
    # 结论"，需要单独的诊断信息，不能和"这次评分就判了0分"的候选混在一起看。
    known_irrelevant_urls = known_irrelevant_urls or set()
    blacklisted_items = [i for i in new_items if i["source_url"] in known_irrelevant_urls]
    for b in blacklisted_items:
        print(
            f"   ⚠️  二次搜索候选命中本轮已知无关URL（第一轮已判expired+relevance<=0），"
            f"不采信本次重新打分，直接排除：{b['name'][:100]}"
        )
    if blacklisted_items:
        new_items = [i for i in new_items if i["source_url"] not in known_irrelevant_urls]

    # ── relevance 必须 > 0 才允许进入候选替换列表（核心法规放宽此门槛）──
    # 只看 authority_level 不够：determine_status 的硬规则存在保护漏洞——
    # level_score >= 80（被关键词误判为"顶层强制立法/强制标准"）的条目，即使
    # relevance=0（LLM 判定内容不相关），也不会被标记 expired。补全节点是"把
    # 新条目重新放回报告"的最后关口，不能完全依赖 node_validate 算出来的 status，
    # 这里必须独立加一道 relevance 检查兜底。
    #
    # 核心法规（is_planned=True）放宽门槛，relevance=0 也允许通过：is_planned
    # 现在直接读 regulation_id，规划清单已知该法规必须存在，不应该再被 LLM 对
    # 短 snippet 的误判二次否决。
    filtered_by_relevance = [
        i for i in new_items
        if i.get("authority_level") in allowed_levels
           and i["score_detail"]["relevance_score"] <= 0
    ]
    for f in filtered_by_relevance:
        label = "核心法规，relevance=0 但保留候选" if is_planned else "疑似不相关，丢弃"
        print(f"   ⚠️  二次搜索结果 relevance=0（{label}）：{f['name'][:100]}")

    return [
        i for i in new_items
        if i.get("authority_level") in allowed_levels
           and (is_planned or i["score_detail"]["relevance_score"] > 0)
           and i["status"] != "expired"
    ]


# ══════════════════════════════════════════════
# 覆盖率兜底：官方域名限定后0结果导致法规静默消失
# ══════════════════════════════════════════════
#
# 背景：node_retrieve.py / node_reflect.py 都用 include_domains 把跨市场标准
# （UN 38.3 / IEC 62133-2 等）限定在真正的官方域名里搜索，避免用商业站点冒充
# 官方来源。但严格限定域名的代价是：如果这些官方域名确实没有可被搜索引擎索引
# 的公开页面，第一轮检索会直接返回 0 条结果——这类条目从一开始就不会出现在
# retrieved_regulations 里，也走不到本文件"is_planned 核心法规保底"那条
# attention 兜底分支（那条分支只能救"检索到了但分数不够"的条目，救不了"从头
# 到尾都没检索到"的条目）。
#
# 结果就是：一条 markets.yaml 里明确规划要查的核心法规，可能在用户完全无感知
# 的情况下从最终报告里彻底消失。
#
# 修复思路：不追求"让它一定能搜到"（搜不到往往是官方站点确实没收录，技术上
# 无解），而是让"搜不到"这件事变得可见。做法：拿 regulation_list 里所有带 id
# 的条目和最终结果里出现过的 regulation_id 做差集，把差集里的每一条都补一条
# 显式占位记录（状态 attention，来源等级 C），而不是让它悄悄蒸发。
def fill_missing_planned_regulations(
    final_items: list,
    regulation_list: list,
    reflect_log: list,
) -> list:
    """
    对比 regulation_list（规划节点认定的核心法规，带 id）和 final_items 里实际
    出现的 regulation_id，把"规划了但检索全程0结果"的条目补成显式占位记录。

    只处理带 id 的条目——没有 id 的法规本来就不在"核心法规"范围内
    （比如 seed_queries 带回来的噪音页面），不需要兜底。
    """
    planned_ids = {r["id"] for r in (regulation_list or []) if r.get("id")}
    present_ids = {r.get("regulation_id") for r in final_items if r.get("regulation_id")}
    missing_ids = planned_ids - present_ids

    if not missing_ids:
        return final_items

    known_url_anchors = config_loader.get_known_url_anchors()
    id_to_reg = {r["id"]: r for r in regulation_list if r.get("id")}
    result = list(final_items)

    for reg_id in missing_ids:
        reg = id_to_reg.get(reg_id)
        if not reg:
            continue

        # ── 优先用人工核实锚点兜底，而不是直接判定"未检索到" ──
        anchor = known_url_anchors.get(reg_id)
        if anchor:
            result.append(make_regulation_item(
                name=anchor.get("title", reg.get("name", reg_id)),
                authority="官方来源（人工核实锚点）",
                source_url=anchor["url"],
                domain=anchor["url"].split("//")[-1].split("/")[0],
                snippet=f"{anchor.get('note', '')}（最后验证日期：{anchor.get('verified_date', '未知')}）",
                retrieved_date=anchor.get("verified_date", ""),
                is_official=True,
                status="attention",
                confidence=85.0,
                content_language="en",
                needs_human_review=False,
                authority_level="S",
                regulation_id=reg_id,
                source_category="official_source",
                is_anchor_source=True,
                # is_forced_retain/retain_reason 不传 → 工厂默认 False/None：
                # 锚点确认了标准存在，不属于"强制保留低可信来源"的语义
                score_detail={
                    "authority_score":  100.0,
                    "level_score":      80.0,
                    "level_label":      "强制技术标准（人工锚点确认）",
                    "level_status":     "rule_skip",
                    "recency_score":    90.0,
                    "recency_desc":     f"人工锚点，最后验证：{anchor.get('verified_date', '未知')}",
                    "relevance_score":  100.0,
                    "relevance_desc":   "规划核心法规，人工锚点直接确认",
                    "relevance_status": "rule_skip",
                    "parse_failed":     False,
                    "hard_filter":      False,
                },
            ))
            reflect_log.append({
                "original_name": reg.get("name", ""),
                "original_status": "never_retrieved",
                "action": "anchor_fallback",
                "regulation_id": reg_id,
                "reason": "检索阶段0结果，但命中人工核实锚点表，已用锚点数据兜底",
                "kept": True,
                "is_forced_retain": False,
            })
            print(f"   📌 规划核心法规「{reg.get('name', '')}」检索0结果，命中人工锚点表，已兜底")
            continue  # 跳过下面的"未检索到"占位分支

        # ── 完全无来源占位：语义上归入"核心法规强制保留" ──
        # is_forced_retain=True，与"搜到了但可信度不足"的强制保留共用同一个
        # 展示分组（🔴），因为对用户而言要做的动作完全一样——自行前往官方
        # 渠道核实。score_detail.source_missing=True 保留，供单条渲染时
        # 展示比 retain_reason 更精确的"零结果"提示。
        result.append(make_regulation_item(
            name=reg.get("name", f"未知法规（{reg_id}）"),
            authority="⚠️ 未检索到官方来源",
            source_url="",
            domain="",
            snippet="系统在检索和补全阶段均未从官方域名找到该法规的可索引页面，请通过官方渠道人工核实。",
            retrieved_date="",
            is_official=False,
            status="attention",
            confidence=0.0,
            content_language="en",
            needs_human_review=False,
            authority_level="C",
            regulation_id=reg_id,
            source_category=None,
            is_anchor_source=False,
            is_forced_retain=True,
            retain_reason="规划节点认定的核心法规，检索与补全阶段官方域名限定下均未返回任何结果，无可用来源候选",
            score_detail={
                "authority_score":  0.0,
                "level_score":      0.0,
                "level_label":      "未检索到内容",
                "level_status":     "no_result",
                "recency_score":    0.0,
                "recency_desc":     "无数据",
                "relevance_score":  0.0,
                "relevance_desc":   "无数据",
                "relevance_status": "no_result",
                "parse_failed":     False,
                "hard_filter":      False,
                "source_missing":   True,
            },
        ))
        reflect_log.append({
            "original_name": reg.get("name", ""),
            "original_status": "never_retrieved",
            "action": "missing_placeholder",
            "regulation_id": reg_id,
            "reason": "规划核心法规，检索与补全阶段官方域名限定下均未返回任何结果，已生成占位记录防止在报告中静默消失",
            "kept": True,
            "is_forced_retain": True,  # 供 categorize_reflect_log 合并进 forced_retain_kept
        })
        print(f"   ⚠️  规划核心法规「{reg.get('name', '')}」全程未检索到内容，已生成占位记录")

    return [regulation_item_from_dict(r) for r in result]


# ══════════════════════════════════════════════
# 主循环分支处理函数（从 node_reflect() 主循环原样拆出）
# ══════════════════════════════════════════════
# 以下几个函数对应主循环里原来的 if/elif 分支，逻辑一字未改，只是从大段
# if-elif 里挪出来、套一个具名函数壳，让主循环变成一目了然的调度表。

def _handle_skip_branch(item, original_status, reason, reflect_log):
    """
    分支①：should_reflect() 判定不值得二次搜索（C级来源，或非规划法规且relevance=0）。
    C级 expired → 丢弃；C级 attention 理论上不存在，但保留逻辑完整性。
    返回值：需要加入 final_list 的条目，或 None（表示丢弃）。
    """
    print(f"   → 跳过：{reason}")
    reflect_log.append({
        "original_name": item["name"],
        "original_status": original_status,
        "action": "skipped",
        "reason": reason,
    })
    if original_status == "attention":
        return regulation_item_from_dict(item)
    return None


def _resolve_item_domains(item, cross_market_ids, cross_market_sources, cross_market_domains,
                           official_sources, include_domains):
    """
    分支②（辅助）：核心法规里若属于全球标准（regulation_id 命中 cross_market_ids），
    用 IEC/ISO/UNECE 域名搜；否则用当前市场域名搜。非核心条目一律用当前市场域名。
    """
    if item.get("regulation_id") in cross_market_ids:
        return cross_market_sources, cross_market_domains
    return official_sources, include_domains


def _handle_found_branch(item, original_status, new_results, reflect_log):
    """
    分支③：二次搜索找到新的官方候选，取 confidence 最高的一条替换原条目。
    次要加固（P0-1 方案第3.5节第4点）：多个候选 confidence 被同一个封顶值
    （如 HUMAN_REVIEW_CAP=74.0）打平时，原 key=confidence 无法区分优劣，
    max() 会稳定选中 new_results 里排在前面的那一条——具体是哪条完全取决于
    Tavily 返回顺序，等价于随机。二级排序键 relevance_score 在封顶打平时
    优先选相关性更高的候选，降低"同分下选中不相关文档"的概率。这不改变
    confidence 是第一排序依据的语义，只在相同 confidence 时打破平局，
    不新增否决点，也不影响未打平场景下的原有选择结果。
    """
    best = max(
        new_results,
        key=lambda x: (x["confidence"], x["score_detail"]["relevance_score"]),
    )
    # 问题（P1）修复：此前只打印 confidence/status，命中的具体标题/URL 完全
    # 不落地到任何日志（终端 print 和 reflect_log 都没有），导致报告和过程
    # 日志之间的审计链路断裂——报告里出现一条"✅ 正常"的法规，但无法反查
    # 它到底是从哪条二次搜索结果替换来的。这里把 best 的标题/URL 补进
    # 终端日志和 reflect_log（node_report 渲染补全说明的数据源），
    # 报告侧是否展示由 node_report 决定，本函数只负责把数据落地。
    print(
        f"   → 找到 {len(new_results)} 条官方结果，"
        f"最优 confidence={best['confidence']:.1f} → {best['status']} "
        f"| 命中：{truncate_title(best['name'], max_len=90)} | {best['source_url']}"
    )
    final_item = regulation_item_from_dict({**best, "is_forced_retain": False})

    # 区分"真正提升为normal"和"仅补充候选但仍attention"两种结局：
    #   upgraded=True  → 原本 expired/attention，二次搜索后确实变成 normal，
    #                     可以告诉用户"这条已经解决了"
    #   upgraded=False → 只是找到了一个官方候选，但可信度/相关性仍不够，
    #                     状态依旧是 attention，不能用"已替换"这种容易让人
    #                     误读为"已解决"的措辞去描述它
    upgraded = original_status != "normal" and best["status"] == "normal"

    reflect_log.append({
        "original_name": item["name"],
        "original_status": original_status,
        "action": "replaced" if upgraded else "replaced_no_upgrade",
        "resulting_status": best["status"],
        "new_count": len(new_results),
        "best_confidence": best["confidence"],
        "matched_name": best["name"],       # P1修复：命中来源标题，供 node_report 审计展示
        "source_url": best["source_url"],   # 供下方去重回填 survived 标记用
        "regulation_id": item.get("regulation_id"),
    })
    return final_item


def _handle_not_found_branch(item, original_status, is_planned, reflect_log,
                              disputed_threshold_confirmed_ids: set = None):
    """
    分支④⑤⑥：二次搜索未找到官方替代，按三种情况分别处理：
      ④ 核心法规（is_planned） → 强制保留原条目，标注 is_forced_retain=True
      ⑤ 非核心 attention 且 relevance>0 → 保留原条目
      ⑥ 非核心 attention 且 relevance=0，或非核心 expired → 丢弃
    返回值：需要加入 final_list 的条目，或 None（表示丢弃）。

    disputed_threshold_confirmed_ids：← 新增（2026-08），原样透传给
      record_relevance_audit() 的 disputed_threshold_overridden 参数，
      修复 label_audit.py 对已被数值阈值确认适用的法规仍误报"争议提示"
      的问题，见该函数同名参数说明。
    """
    print("   → 未找到官方替代")

    reflect_log.append({
        "original_name": item["name"],
        "original_status": original_status,
        "action": "not_found",
        "is_planned": is_planned,
        "regulation_id": item.get("regulation_id"),
    })

    if is_planned:
        # 核心法规保底逻辑：二次搜索也没找到更优来源，按白名单兜底硬留，
        # 不管原始 relevance/confidence 多低都会走到这里。必须显式打标
        # is_forced_retain=True，不能让下游靠 status=="attention" 反推——
        # 普通 attention（见下方 elif 分支）是"确实有相关来源但存疑"，
        # 和这里"可能完全不相关也硬留"性质不同。
        #
        # 互斥前提（SVHC 标签矛盾问题修复，2026-07-09）：is_anchor_source=True
        # 的条目已经是人工核实锚点表兜底的结果（见本文件 missing_ids 分支，
        # 那条路径显式把 is_forced_retain 设为 False），语义上是"来源本身
        # 可信"，和这里"两轮搜索都没找到、可信度存疑"完全相反。此前这条分支
        # 无条件展开 {**item, "is_forced_retain": True}，没检查 item 是否
        # 已经是锚点来源，导致同一条目被两套语义相反的话术同时打标
        # （📌人工核实可信度高 + 🔴请勿直接采信）——两条路径没有共享同一份
        # "是否已是锚点来源"判断，不是 node_report.py 展示层的锅，展示层
        # 只是如实渲染了这里传出的矛盾字段。
        if item.get("is_anchor_source", False):
            kept_item = regulation_item_from_dict({**item, "is_forced_retain": False})
            print(f"   → 核心法规（regulation_id={item.get('regulation_id')}），已是人工核实锚点来源，不套用强制保留话术")
            reflect_log[-1]["kept"] = True
            reflect_log[-1]["reason"] = "规划核心法规，已命中人工核实锚点表，二次搜索未找到更优来源但无需强制保留"
            reflect_log[-1]["is_forced_retain"] = False
            reflect_log[-1]["source_url"] = kept_item["source_url"]
            return kept_item

        fallback_item = regulation_item_from_dict({
            **item,
            "status": "attention",
            "is_forced_retain": True,
            "retain_reason": "规划节点认定的核心法规，二次搜索未找到更优来源，"
                             "按预设清单强制保留原始检索结果，不代表来源本身可信",
        })
        print(f"   → 核心法规（regulation_id={item.get('regulation_id')}），保留原条目并标注 attention（强制保留）")
        reflect_log[-1]["kept"] = True
        reflect_log[-1]["reason"] = "规划核心法规，检索失败保留待人工核实"
        reflect_log[-1]["is_forced_retain"] = True
        reflect_log[-1]["source_url"] = fallback_item["source_url"]  # 供去重回填 survived 标记用

        # ← 新增：直接调用通用记录函数，不经过 score_relevance()。
        # 这里记录的不是"这次判分对不对"，而是"这条核心法规两轮搜索都失败了，
        # 原始snippet的判分是否也存在问题"——是独立于 score_relevance() 的
        # 另一个审计现场，trigger_reason 单独标注，标注时按不同视角审阅。
        record_relevance_audit(
            run_id=os.getenv("REGPILOT_RUN_ID", datetime.today().strftime("%Y%m%d")),
            call_tag="reflect_forced_retain",
            round_tag="reflect",   # ← 显式传入，不依赖contextvar默认值，
                                     #   该记录明确就是二次搜索现场，不留隐式推断
            regulation_id=item.get("regulation_id"),
            name=item.get("name", ""),
            source_url=item.get("source_url", ""),
            domain=item.get("domain", ""),
            authority_level=item.get("authority_level", ""),
            snippet=item.get("snippet", ""),
            llm_raw_output="(N/A：本记录非LLM调用现场，是二次搜索失败后的兜底事件)",
            score=item.get("score_detail", {}).get("relevance_score", 0),
            desc=item.get("score_detail", {}).get("relevance_desc", ""),
            trigger_reason="forced_retain_fallback",
            disputed_threshold_overridden=bool(
                item.get("regulation_id") in (disputed_threshold_confirmed_ids or set())
            ),
        )

        return fallback_item

    elif original_status == "attention":
        orig_relevance = item.get("score_detail", {}).get("relevance_score", 0)
        if orig_relevance > 0:
            # 非核心法规的正常 attention 保留，显式置 False，避免字段缺失
            kept_item = regulation_item_from_dict({**item, "is_forced_retain": False})
            print("   → attention 条目保留原结果")
            reflect_log[-1]["kept"] = True
            reflect_log[-1]["source_url"] = item["source_url"]  # 同上
            return kept_item
        else:
            print("   → attention 条目 relevance=0，丢弃")
            reflect_log[-1]["kept"] = False
            reflect_log[-1]["reason"] = "relevance=0，丢弃"
            return None

    # expired + 非核心法规 → 丢弃（原有行为不变）
    return None


# ══════════════════════════════════════════════
# gap-driven 单步重试（任务2，2026-07新增）
# ══════════════════════════════════════════════
#
# 定位声明（避免后续误读为"agent自主决策"）：这里做的事情本质仍是一个
# 分类器——LLM在预先定义好的 gap_type 有限空间里做单步判断，程序按判断
# 结果拼接查询词，重试次数受硬上限约束。这是"决策质量/成本优化"，不是
# "自主规划"或"多轮反思"的agent特征证据（该判断标准详见
# docs/Overview.md 第五节"如何判断某个节点是否值得升级为LLM决策"）。
#
# 相比此前 for _ in range(MAX_REFLECT_ROUNDS) 那种"非空结果即停"的重试：
# 现在的重试判断标准更严格（必须真正升级为normal才算"足够"），且重试用的
# 查询词不再是对第一次查询的简单重复——LLM先诊断"这次结果具体缺什么类型
# 的信息"，程序再据此拼接出有实质差异的查询，而不是问一遍同样的问题
# 期待运气变好。

MAX_REFLECT_RETRIES = 2  # 硬性重试上限（保险丝角色：LLM充分性判断触顶后
                          # 无条件终止，不给LLM覆盖这个边界的权限）

# gap_type → 查询词修饰片段。先上线三种，覆盖面不够时再扩展（详见
# record_gap_assessment_audit 的无条件记录设计——每次判断都留痕，
# 供标注时判断"LLM是不是被迫在三选一里凑了个勉强答案"，积累够样本后
# 再决定要不要扩展枚举，而不是现在凭空猜）。
_GAP_TYPE_QUERY_MODIFIERS = {
    "authority_confirmation": "official gazette confirmation",   # 缺官方生效确认
    "scope_clarification":    "applicability scope official guidance",  # 缺适用范围界定
    "recency_check":          "latest amendment update",         # 缺时效性确认
}

GAP_ASSESSMENT_PROMPT_TEMPLATE = """
你在协助判断一条跨境合规法规的检索结果是否足够支撑最终判断。

法规信息：
- 法规名称：{regulation_name}
- 法规编号/ID：{regulation_id}
- 目标市场：{target_market}
- 产品品类：{product_category}

本次检索使用的查询词：「{query_used}」
检索结果：{result_summary}

以下是系统能识别的三种信息缺口类型：
- authority_confirmation：缺少官方生效/权威确认（如来源不是官方，或官方来源未明确确认该法规当前有效）
- scope_clarification：缺少适用范围的官方说明（如不确定该法规是否真的适用于当前产品/场景）
- recency_check：缺少时效性确认（如担心找到的版本已过期，需要确认是否为最新修订版）

请判断当前信息缺口最接近上述哪一种类型，并具体说明缺的是什么（missing_entity，
一句话，不超过30字，用于生成下一次检索的方向，不要输出解释性长句）。

只输出一个合法JSON对象，不输出任何解释文字或代码块标记：
{{"gap_type": "从三种类型中选一个", "missing_entity": "具体缺口描述"}}
"""


def _strip_json_fence(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("```")[1]
        if cleaned.startswith("json"):
            cleaned = cleaned[4:]
    return cleaned.strip()


def _assess_gap(
    item: RegulationItem,
    query_used: str,
    new_results: list,
    product_category: str,
    target_market: str,
) -> dict | None:
    """
    单次纯分类+抽取调用，不做自身重试（LLM调用异常直接返回None）。
    调用方收到None时的处理原则：没有依据生成更好的查询，不做盲目重试，
    直接终止交给强制保留兜底——这与"评估必须真实，不允许静默降级为
    默认判定"是同一条项目已有原则（见《过滤架构技术文档》§4核心原则4）
    在gap-driven场景的延伸。
    """
    if new_results:
        best = max(new_results, key=lambda x: (x["confidence"], x["score_detail"]["relevance_score"]))
        result_summary = (
            f"找到候选「{truncate_title(best.get('name', ''), max_len=90)}」"
            f"（域名：{best.get('domain', '')}，status={best.get('status')}，"
            f"confidence={best.get('confidence', 0):.1f}，"
            f"relevance说明：{best.get('score_detail', {}).get('relevance_desc', '无')}）"
        )
    else:
        result_summary = "本次未检索到任何符合官方域名要求的结果"

    prompt = GAP_ASSESSMENT_PROMPT_TEMPLATE.format(
        regulation_name=item.get("name", ""),
        regulation_id=item.get("regulation_id") or "无（非规划范围内条目）",
        target_market=target_market,
        product_category=product_category,
        query_used=query_used,
        result_summary=result_summary,
    )

    try:
        raw_response = ask_regpilot(
            user_question=prompt,
            system_prompt="你是跨境合规检索助手，只输出符合格式要求的JSON，不输出任何解释文字。",
            model="deepseek-v4-flash",  # 三选一分类+短文本抽取，用fast tier足够，
                                          # 与 score_relevance() 的 fast/full 路由
                                          # 是同一条"能用便宜模型不用贵模型"纪律
            thinking=False,
            temperature=0.1,
            max_tokens=256,
            json_mode=True,
            timeout=15.0,
            retry_backoff=(2, 4),
            call_tag="reflect_gap_assessment",
        )
        parsed = json.loads(_strip_json_fence(raw_response))
        gap_type = parsed.get("gap_type")
        missing_entity = (parsed.get("missing_entity") or "").strip()
        if gap_type not in _GAP_TYPE_QUERY_MODIFIERS or not missing_entity:
            print(f"   ⚠️  gap判断返回非法gap_type或空missing_entity，判定评估失败：{parsed}")
            return None
        return {"gap_type": gap_type, "missing_entity": missing_entity, "raw_output": raw_response}
    except Exception as e:
        print(f"   ⚠️  gap判断LLM调用/解析失败：{e}")
        return None


def _build_gap_driven_query(item: RegulationItem, gap_type: str, regulation_list: list = None) -> str:
    """按gap_type在原查询词基础上追加修饰片段，与原查询保持同一法规身份锚点
    （复用build_reflect_query()的三级优先链结果作为基底），只是追加了
    "这次具体缺什么"的限定词，不是重新发明一套查询生成逻辑。"""
    base_query = build_reflect_query(item, regulation_list=regulation_list)
    modifier = _GAP_TYPE_QUERY_MODIFIERS.get(gap_type, "")
    return f"{base_query} {modifier}".strip()


def _is_result_sufficient(new_results: list) -> bool:
    """
    "足够"的标准是"确实把状态升级为normal"，不是"有非空结果就算数"——
    这是相比原有 for _ in range(MAX_REFLECT_ROUNDS) 循环（只判断"非空即停"）
    更严格的地方：非空但仍attention的候选，恰恰是最值得gap-driven重试
    介入的场景（找到了东西，但可信度还不够），不应该被当作"已解决"提前放行。
    """
    if not new_results:
        return False
    best = max(new_results, key=lambda x: (x["confidence"], x["score_detail"]["relevance_score"]))
    return best.get("status") == "normal"


def reflect_item_with_gap_retry(
    client:           TavilyClient,
    item:             RegulationItem,
    official_sources: list,
    product_category: str,
    target_market:    str,
    include_domains:  list,
    regulation_list:  list = None,
    is_planned:       bool = False,
    purchasable_ids:  set = None,
    known_irrelevant_urls: set = None,
    run_id:           str = "",
    disputed_threshold_confirmed_ids: set = None,  # ← 新增：原样透传给
                                       #   reflect_one_item()，见该函数同名
                                       #   参数说明。
) -> list[RegulationItem]:
    """
    reflect_one_item() 的gap-driven单步重试编排层（任务2）。

    职责边界（与reflect_one_item()严格分离，不修改后者"单次搜索+打分"的职责）：
        本函数负责"要不要再试一次、下一次搜什么"这两件事的决策与循环控制；
        reflect_one_item() 依然只负责"给定一个查询词，搜索并打分"，新增的
        query_override 参数只是让调用方能覆盖它内部默认的build_reflect_query()
        结果，reflect_one_item() 本身的单一职责边界不变（测试文档已明确
        它是"参数传入依赖、非模块级函数"，方便独立单测的设计优点，本次
        改动刻意保留这一点）。

    终止条件（三选一，任一命中即停）：
        1. _is_result_sufficient() 判定为真（找到了真正normal级别的候选）
        2. 达到 MAX_REFLECT_RETRIES 硬上限（保险丝，任何情况下无条件生效，
           不给LLM覆盖这个边界的权限）
        3. 连续两次gap判断的 (gap_type, missing_entity标准化后) 完全相同，
           判定为原地打转，提前终止，不浪费剩余重试配额
        4.（隐含）gap判断本身失败（LLM异常/非法输出）→ 没有依据生成更好的
           查询，直接终止，不做盲目重试

    否决权边界：本函数的判断只影响"要不要再多花一次检索+LLM配额"，不影响
    最终 determine_status() 的否决结果——即使提前终止，返回的仍然是
    reflect_one_item() 按现有四维度评分逻辑算出的结果，调用方
    _handle_found_branch()/_handle_not_found_branch() 的判定逻辑完全不变，
    不新增否决点。
    """
    query_used = build_reflect_query(item, regulation_list=regulation_list)
    new_results = reflect_one_item(
        client, item, official_sources, product_category, target_market, include_domains,
        regulation_list=regulation_list, is_planned=is_planned,
        purchasable_ids=purchasable_ids, known_irrelevant_urls=known_irrelevant_urls,
        query_override=query_used,
        disputed_threshold_confirmed_ids=disputed_threshold_confirmed_ids,
    )

    if _is_result_sufficient(new_results):
        return new_results

    resolved_run_id = run_id or os.getenv("REGPILOT_RUN_ID", datetime.today().strftime("%Y%m%d"))
    previous_gap_key = None

    for attempt in range(1, MAX_REFLECT_RETRIES + 1):
        gap = _assess_gap(item, query_used, new_results, product_category, target_market)

        if gap is None:
            print("   ⚠️  gap判断失败，终止重试，交由强制保留兜底处理")
            break

        gap_key = (gap["gap_type"], gap["missing_entity"].strip().lower())
        loop_detected = previous_gap_key is not None and gap_key == previous_gap_key

        record_gap_assessment_audit(
            run_id=resolved_run_id,
            regulation_id=item.get("regulation_id"),
            name=item.get("name", ""),
            snippet=(new_results[0].get("snippet", "") if new_results else item.get("snippet", ""))[:300],
            llm_raw_output=gap.get("raw_output", ""),
            gap_type=gap["gap_type"],
            missing_entity=gap["missing_entity"],
            attempt=attempt,
            loop_detected=loop_detected,
            source_url=item.get("source_url", ""),
            domain=item.get("domain", ""),
            authority_level=item.get("authority_level", ""),
            disputed_threshold_overridden=bool(
                item.get("regulation_id") in (disputed_threshold_confirmed_ids or set())
            ),
        )

        if loop_detected:
            print(f"   ⚠️  gap判断连续两次结果相同（{gap_key}），判定原地打转，终止重试")
            break

        previous_gap_key = gap_key
        query_used = _build_gap_driven_query(item, gap["gap_type"], regulation_list=regulation_list)
        print(f"   → gap判断：{gap['gap_type']}（{gap['missing_entity']}），第{attempt}次重试，新查询：「{query_used}」")

        new_results = reflect_one_item(
            client, item, official_sources, product_category, target_market, include_domains,
            regulation_list=regulation_list, is_planned=is_planned,
            purchasable_ids=purchasable_ids, known_irrelevant_urls=known_irrelevant_urls,
            query_override=query_used,
            disputed_threshold_confirmed_ids=disputed_threshold_confirmed_ids,
        )

        if _is_result_sufficient(new_results):
            break

    return new_results


# ══════════════════════════════════════════════
# 节点主函数
# ══════════════════════════════════════════════

def node_reflect(state: RegPilotState) -> RegPilotState:
    """
    补全节点主函数。
    读取：validated_regulations, regulation_list, plan_metadata, target_market, product_category
    写入：supplemented_regulations（最终合并列表），reflect_log（处理日志）
    """
    # ← 新增：标记本轮审计记录为"二次搜索"，供 llm_audit.py 区分
    # node_validate（首轮）与 node_reflect（二次搜索）的判分记录——
    # score_relevance() 在 reflect_one_item() 内部被直接调用，走的是
    # 同一份代码、同一套 _maybe_audit 逻辑，此前无法区分轮次的问题就出在这里。
    set_audit_round("reflect")

    validated = state.get("validated_regulations", [])
    plan_metadata = state.get("plan_metadata", {})
    official_sources = plan_metadata.get("official_sources", [])
    regulation_list = state.get("regulation_list", [])
    market = state.get("target_market", "未知市场")
    category = state.get("product_category", "未知产品")

    # 与 node_validate.py 完全一致的一行：已被数值阈值判断确认适用的
    # 法规集合，透传给下方 reflect_item_with_gap_retry()，避免这些法规
    # 在二次搜索的语义评分里仍被当作 disputed 处理。
    disputed_threshold_confirmed_ids = {
        r["id"] for r in plan_metadata.get("disputed_threshold_confirmed_regulations", [])
    }

    # S/A 级域名作为二次搜索的 include_domains，逻辑与 node_retrieve 完全一致，
    # 保证两次搜索的域名白名单相同
    include_domains = [
        s["domain"] for s in official_sources
        if s.get("tier", "S") in ("S", "A")
    ]

    # ── 全球统一标准的独立域名白名单 ──
    # IEC_62133_2 / UN_38_3 / IEC_62368_1 这类全球标准不属于任何市场，套用
    # EU/US 的官方域名（eur-lex.europa.eu 等）搜不到 IEC/ISO 官网内容，只能
    # 搜到第三方转售平台，可信度评分被压低。这里单独加载 CROSS_MARKET 的
    # official_sources，按条目的 is_cross_market 标记动态切换白名单，而不是
    # 全市场统一一套域名。

    cross_market_sources = config_loader.get_cross_market_official_sources()
    cross_market_domains = [
        s["domain"] for s in cross_market_sources
        if s.get("tier", "S") in ("S", "A")
    ]
    cross_market_ids = {
        r["id"] for r in regulation_list
        if r.get("is_cross_market") and r.get("id")
    }
    purchasable_ids = config_loader.get_purchasable_standard_ids()

    items_to_reflect = [r for r in validated if r["status"] in REFLECT_STATUSES]
    normal_items = [r for r in validated if r["status"] == "normal"]

    # ── 已知结论复用：构建"第一轮已判无关"的 URL 黑名单 ──
    # 用全量 validated（不是 items_to_reflect 子集）构建：这里要的是"pipeline
    # 本次运行对这个 URL 下过的第一手结论"，跟这条 URL 对应的条目本身是否
    # 触发二次搜索无关（哪怕它自己没进 items_to_reflect，它的 URL 依然可能
    # 作为另一条核心法规的二次搜索候选被重新搜到，如沙特案例：EV法规URL
    # 第一轮独立判定 expired+relevance=0，第二轮却作为 SA_BATTERY_SAFETY
    # 的二次搜索候选被重新打分蒙混过关）。
    # 口径：status=="expired" 且 relevance_score<=0——只锁定"内容明确无关"
    # 这一种结论，不包括"来源过期但内容相关"的 expired（那种候选理应允许
    # 二次搜索重新评估是否有更新版本）。
    known_irrelevant_urls = {
        r["source_url"] for r in validated
        if r.get("status") == "expired"
            and r.get("score_detail", {}).get("relevance_score", 1) <= 0
            and r.get("source_url")
        }

    if not items_to_reflect:
        print("✅ 补全节点：无需补全，所有条目状态正常")
        # 即使不需要二次搜索，也跑一次法规号去重，保持两条分支行为一致，
        # 不依赖"node_retrieve 那边一定没漏"这个假设
        early_reflect_log: list = []
        title_dedup_audit: list = []
        deduped_validated = dedupe_by_identity(
            validated, score_field="confidence", track_merged=True,
            merge_audit_log=title_dedup_audit,
        )
        _log_title_dedup_merges(title_dedup_audit, early_reflect_log)
        # 所有条目状态都正常时，也要检查一遍 regulation_list 里是否有核心法规
        # 从头到尾就没出现在 validated 里
        before_fill_early = len(deduped_validated)
        deduped_validated = fill_missing_planned_regulations(
            deduped_validated, regulation_list, early_reflect_log
        )
        early_funnel = [
            {"label": "验证后条目数（全部normal，无需补全）", "count": len(validated)},
            {"label": "法规号合并去除后", "count": before_fill_early},
            {"label": "最终条目数", "count": len(deduped_validated)},
        ]
        return {
            **state,
            "supplemented_regulations": deduped_validated,
            "reflect_log": early_reflect_log,
            "reflect_funnel": early_funnel,
        }

    expired_count = sum(1 for r in items_to_reflect if r["status"] == "expired")
    attention_count = sum(1 for r in items_to_reflect if r["status"] == "attention")
    print(
        f"⏳ 补全节点：发现 {expired_count} 条 expired，"
        f"{attention_count} 条 attention，开始处理..."
    )

    client = get_tavily_client()
    final_list = [regulation_item_from_dict(r) for r in normal_items]
    reflect_log = []

    for i, item in enumerate(items_to_reflect, 1):
        original_status = item["status"]
        name_short = truncate_title(item["name"], max_len=90)
        print(f"   [{i}/{len(items_to_reflect)}] [{original_status}] {name_short}")

        do_reflect, reason = should_reflect(item)
        if not do_reflect:
            result_item = _handle_skip_branch(item, original_status, reason, reflect_log)
            if result_item is not None:
                final_list.append(result_item)
            continue

        # 直接读 regulation_id 判断是否为规划节点已知的核心法规——不再从标题/URL
        # 用正则反推法规号（旧实现对标题不含数字的法规如 RED 会判定失败）。
        # 提前到二次搜索之前计算，因为 is_planned 同时影响 reflect_one_item
        # 内部的 relevance 过滤门槛，不能等到"未找到替代"分支才算。
        is_planned = bool(item.get("regulation_id"))

        item_official_sources, item_include_domains = _resolve_item_domains(
            item, cross_market_ids, cross_market_sources, cross_market_domains,
            official_sources, include_domains,
        )

        # ← 切换为 gap-driven 单步重试编排层（任务2）。原 for _ in
        # range(MAX_REFLECT_ROUNDS) 的"非空即停"循环已被
        # reflect_item_with_gap_retry() 内部更严格的终止条件取代
        # （见该函数文档字符串），此处不再需要外层循环包裹。
        new_results = reflect_item_with_gap_retry(
            client, item, item_official_sources, category, market, item_include_domains,
            regulation_list=regulation_list,
            is_planned=is_planned,
            purchasable_ids=purchasable_ids,
            known_irrelevant_urls=known_irrelevant_urls,
            disputed_threshold_confirmed_ids=disputed_threshold_confirmed_ids,
        )

        if new_results:
            final_list.append(_handle_found_branch(item, original_status, new_results, reflect_log))
        else:
            result_item = _handle_not_found_branch(
                item, original_status, is_planned, reflect_log,
                disputed_threshold_confirmed_ids=disputed_threshold_confirmed_ids,
            )
            if result_item is not None:
                final_list.append(result_item)

    # 去重（URL 维度）—— 第一轮
    seen, deduped_by_url = set(), []
    for it in final_list:
        if it["source_url"] not in seen:
            seen.add(it["source_url"])
            deduped_by_url.append(it)

    # 去重（法规号维度）—— 第二轮：URL 不同但法规号相同（同一法规的新旧版本链接）在这一步合并
    before_number_dedup = len(deduped_by_url)
    title_dedup_audit: list = []
    deduped_final = dedupe_by_identity(
        deduped_by_url, score_field="confidence", track_merged=True,
        merge_audit_log=title_dedup_audit,
    )
    _log_title_dedup_merges(title_dedup_audit, reflect_log)
    number_dedup_removed = before_number_dedup - len(deduped_final)

    # ── 回填 survived_final_dedup ──
    # 没有这一步，node_report 只能相信 reflect_log 自己的即时记录，而 reflect_log
    # 是去重前的候选级快照——一条记录写着"已替换为normal"，但这个候选完全可能在
    # 上面这行去重时被同法规号的更高分候选合并掉，最终正文里根本查不到它。
    # 回填范围覆盖所有带 source_url 且实际被追加进 final_list 的记录：
    # replaced / replaced_no_upgrade / 强制保留 / 普通attention保留，
    # 这几类都同样可能被法规号去重合并，回填口径必须一致。
    survived_urls = {r["source_url"] for r in deduped_final if r.get("source_url")}
    for log_entry in reflect_log:
        has_source_url = bool(log_entry.get("source_url"))
        is_replace_action = log_entry.get("action") in ("replaced", "replaced_no_upgrade")
        is_kept_not_found = log_entry.get("action") == "not_found" and log_entry.get("kept")
        if has_source_url and (is_replace_action or is_kept_not_found):
            log_entry["survived_final_dedup"] = log_entry["source_url"] in survived_urls

    # URL去重、法规号去重之后，最后检查一遍 regulation_list 里是否还有核心法规
    # 完全没出现在 deduped_final 里（典型场景：跨市场标准限定官方域名后，
    # 第一轮和二次补全都是0结果）
    before_fill = len(deduped_final)
    deduped_final = fill_missing_planned_regulations(deduped_final, regulation_list, reflect_log)
    missing_filled_count = len(deduped_final) - before_fill

    cats = categorize_reflect_log(reflect_log)
    skipped_count = len(cats["skipped"])

    # ── 处理过程漏斗（问题5修复，2026-07-05；口径统一修复，2026-07-09）──
    # 原来是一行拼接了7+个数字的密集字符串（"保留normal:X｜补全替换:Y｜..."），
    # 数字之间的加减关系需要读者自己心算才能验证是否对得上账。
    # 现在改为按处理顺序 append 到一个有序列表，每步只关心自己的(阶段名, 计数)，
    # 不在这里做任何字符串拼接——渲染成什么样（终端逐行打印 / 报告里的
    # Markdown 表格）完全是调用方（这里的 print 循环、node_report 的
    # render_funnel_table）的职责，统计口径和展示形式彻底解耦。
    # 以后加一个新阶段，只需要在这个列表里插入一行 append，不用去改字符串模板。
    # 口径统一修复说明（2026-07-09，"漏斗计数依旧对不上"问题）：
    # 此前"补全替换"只统计 action=="replaced" 的去重前原始计数，漏掉了
    # replaced_no_upgrade（明细里"已补充候选但仍建议核实"）；"未找到替代"
    # 用的是去重前总数，跟明细去重后拆分的三类结局对不上。现在漏斗表
    # 和明细共用同一份 cats，统一取 survived 系列，逐类拆开展示。
    funnel_steps = [
        {"label": "验证后待补全条目（expired+attention）", "count": len(items_to_reflect)},
        {"label": "保留 normal（无需处理，直接进入最终列表）", "count": len(normal_items)},
        {"label": "已替换（二次搜索找到更优来源，升级为normal）", "count": len(cats["replaced_survived"])},
        {"label": "已补充候选但仍建议核实（confidence不足以升级）","count": len(cats["replaced_no_upgrade_survived"])},
        {"label": "跳过（C级来源/确认无关，未做二次搜索）", "count": skipped_count},
        {"label": "未找到替代-已移除", "count": len(cats["not_found_removed"])},
        {"label": "未找到替代-保留（普通attention）", "count": len(cats["not_found_kept"])},
        {"label": "未找到替代-强制保留占位（核心法规）", "count": len(cats["forced_retain_kept"])},
        {"label": "候选并入同法规号其他条目（不单独出现在正文）", "count": len(cats["merged_away"])},
        {"label": "命中人工核实锚点表兜底", "count": len(cats["anchor_fallback"])},
        {"label": "URL去重后合计", "count": before_number_dedup},
        {"label": "法规号合并去除", "count": number_dedup_removed},
    ]
    if missing_filled_count:
        funnel_steps.append(
            {"label": "检索全程0结果占位补全（新增，非去除）", "count": missing_filled_count}
        )
    funnel_steps.append({"label": "最终条目数", "count": len(deduped_final)})

    print("✅ 补全节点完成，处理过程如下：")
    for step in funnel_steps:
        print(f"   · {step['label']}：{step['count']} 条")

    return {
        **state,
        "supplemented_regulations": deduped_final,
        "reflect_log": reflect_log,
        "reflect_funnel": funnel_steps,
    }