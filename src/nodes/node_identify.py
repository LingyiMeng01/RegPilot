"""
身份解析节点 — node_identify.py
职责：给 retrieved_regulations 中每一条结果确定 regulation_id（法规身份），
      输出 identified_regulations。

══════════════════════════════════════════════
为什么需要这个独立节点（架构背景）
══════════════════════════════════════════════

  这是 2026-06-30 重构的核心环节。重构前，"这条检索结果属于哪部法规"这个判断
  分散在 node_reflect.py 里用正则从标题/URL反推，而标题格式五花八门
  （CELEX编号 / 人类可读缩写 / 纯说明性网页标题），导致像
  "Radio Equipment Directive (RED)" 这种没有数字的标题提不出法规号，
  被误判为"非核心法规"在过滤时丢弃——这正是 RED 反复从报告中消失的根因。

  重构后，身份判定只在这一个节点发生一次，下游节点（validate/reflect/report）
  只读 regulation_id 字段，不再做任何形式的重新推断。

══════════════════════════════════════════════
判定优先级（三层，命中即停）
══════════════════════════════════════════════

  第1层：源头标签直通
    node_retrieve 对专项搜索词（search_query 来自 markets.yaml）搜出的结果，
    已经在检索阶段直接写入了 regulation_id（见 node_retrieve.py 的
    keyword_regulation_map 逻辑）。这一层只是确认透传，零成本、零误判。

  第2层：正则提取法规号匹配
    对第1层未命中的结果（通常来自 seed_queries 通用词，没有唯一归属），
    复用 node_retrieve.py 的 extract_regulation_number()，从标题+URL里
    提取法规号，与 regulation_list 里每条法规的 search_query/name 提取出的
    法规号比对，命中则赋值。
    覆盖范围与 extract_regulation_number 一致：EU/UK斜杠格式、EU CELEX、
    美国CFR、巴西编号/年份格式。日韩等无数字化格式的法规号无法通过此层识别。

  第3层：未识别
    前两层都未命中 → regulation_id 显式置 None，不是丢弃，是诚实标记"未分类"。
    这类结果仍会进入 validate/reflect 流程，只是 is_planned 判断为 False，
    走原有的"非核心法规"逻辑路径（relevance 必须 > 0 才保留）。

可扩展方向：
  - V2：第3层未识别的结果改为调用 LLM 做结构化分类（"这条结果属于以下哪个
    regulation_id，或者都不属于"），覆盖日韩等无数字化格式的长尾场景
  - 把每条结果的判定来源（source_tag / regex / unidentified）写入 identify_log，
    便于复盘身份解析的命中率

  注：近似标题去重（dedupe_by_identity 及其辅助函数 _normalize_title /
  _dominant_script / _is_near_duplicate_title / _structural_duplicate_signal /
  _completeness_rank / _better_candidate / _identity_bucket_key）已于
  2026-07-11 迁移至 src/utils/dedupe.py，本节点不再拥有/调用这组函数——
  它们的唯一生产调用方一直是 node_reflect.py，留在本文件纯属历史遗留。
"""

from src.state import RegPilotState, RawRegulationItem, raw_item_from_dict
from src.nodes.node_retrieve import extract_regulation_number
from src.utils.log_format import truncate_title, format_source_line


def _build_known_regulation_number_map(regulation_list: list) -> dict[str, str]:
    """
    构建「法规号 → regulation_id」映射，供第2层正则匹配兜底使用。

    遍历 regulation_list（来自 node_plan，即 markets.yaml 的 regulations），
    用 extract_regulation_number 从每条的 name + search_query 里提取法规号，
    建立 法规号 → id 的反查表。

    与 node_plan._build_keyword_regulation_map 的区别：
      那个映射是"搜索词字符串 → id"（精确字符串匹配，覆盖专项词）；
      这个映射是"法规号 → id"（结构化数字匹配，覆盖所有能提取出号码的法规，
      包括 seed_queries 搜出的结果，只要标题/URL里有法规号就能命中）。
    """
    number_to_id: dict[str, str] = {}
    for reg in regulation_list:
        reg_id = reg.get("id", "")
        if not reg_id:
            continue
        text = f"{reg.get('name', '')} {reg.get('search_query', '')}"
        reg_num = extract_regulation_number(text)
        if reg_num:
            number_to_id[reg_num] = reg_id
    return number_to_id


def identify_one_item(
    item: RawRegulationItem,
    known_number_map: dict[str, str],
) -> tuple[RawRegulationItem, str]:
    """
    对单条检索结果判定 regulation_id，返回 (更新后的条目, 判定来源标签)

    判定来源标签：source_tag（第1层命中）/ regex（第2层命中）/ unidentified（均未命中）
    """
    # ── 第1层：源头标签已存在，直接确认透传 ──
    if item.get("regulation_id"):
        return item, "source_tag"

    # ── 第2层：正则提取法规号匹配 ──
    text = f"{item.get('name', '')} {item.get('source_url', '')}"
    reg_num = extract_regulation_number(text)
    if reg_num and reg_num in known_number_map:
        updated = raw_item_from_dict({**item, "regulation_id": known_number_map[reg_num]})
        return updated, "regex"

    # ── 第3层：未识别，显式置 None（不是漏写，是诚实标记）──
    updated = raw_item_from_dict({**item, "regulation_id": None})
    return updated, "unidentified"


def node_identify(state: RegPilotState) -> RegPilotState:
    """
    身份解析节点主函数
    读取：retrieved_regulations, regulation_list
    写入：identified_regulations, identify_log
    """
    raw_items       = state.get("retrieved_regulations", [])
    regulation_list = state.get("regulation_list", [])

    if not raw_items:
        raise ValueError("❌ 身份解析节点：retrieved_regulations 为空，请检查 node_retrieve 是否正常运行")

    print(f"⏳ 身份解析节点：开始处理 {len(raw_items)} 条检索结果...")

    known_number_map = _build_known_regulation_number_map(regulation_list)

    identified = []
    identify_log = []
    source_tag_count = 0
    regex_count = 0
    unidentified_count = 0

    for item in raw_items:
        updated_item, source = identify_one_item(item, known_number_map)
        identified.append(updated_item)
        identify_log.append({
            "name":          truncate_title(item.get("name", ""), max_len=80),
            "regulation_id": updated_item.get("regulation_id"),
            "source":        source,
        })
        if source == "source_tag":
            source_tag_count += 1
        elif source == "regex":
            regex_count += 1
        else:
            unidentified_count += 1

    interpretation_count = sum(
        1 for i in identified if i.get("source_category") == "standard_interpretation"
    )
    if interpretation_count:
        print(f"   📘 其中 {interpretation_count} 条来自「标准释义来源」双轨检索（非官方原文）")

    print(
        f"✅ 身份解析节点完成 — "
        f"源头直标: {source_tag_count} 条｜"
        f"正则兜底命中: {regex_count} 条｜"
        f"未识别: {unidentified_count} 条"
    )

    # ── 不在此阶段做"同一 regulation_id 多候选择优"的合并 ──
    # 根因（2026-07-03定位）：node_retrieve 的"源头标签直通"是按【搜索关键词】打标，
    # 不是按【内容相关性】打标——一个专项搜索词搜出的多条结果，即便部分内容与
    # 该法规无关（如域名受限时 Tavily 返回的同域名弱相关页面），也会被无差别
    # 打上同一个 regulation_id。此时 relevance 尚未计算（node_validate 还没跑），
    # 用 authority_score 去重无法区分"真正相关"和"同域名但内容不相关"，
    # 曾导致真实 REACH 结果被无关页面挤掉、进而在报告里张冠李戴。
    #
    # 正确的合并时机是 relevance 算出来之后——node_reflect.py 第673行的
    # dedupe_by_identity(..., score_field="confidence") 承担这个职责，
    # confidence 内含 relevance 维度，才有能力正确排除"同域名但不相关"的候选。
    from collections import Counter
    id_counts = Counter(i.get("regulation_id") for i in identified if i.get("regulation_id"))
    multi_candidate_ids = {rid: c for rid, c in id_counts.items() if c > 1}
    if multi_candidate_ids:
        print(f"   ℹ️  {len(multi_candidate_ids)} 个 regulation_id 存在多条候选，"
              f"将全部送入 validate 打分，由 reflect 阶段按 confidence 择优：")
        for rid, c in multi_candidate_ids.items():
            print(f"      - {rid}: {c} 条候选")

    # ── 暴露"去重后仍无 regulation_id"的条目 ──
    # 这些条目会在 validate 节点走"非规划法规"的严格规则（relevance>0 才保留），
    # 提前打印出来，方便你判断是不是本该被识别却漏了的重要法规（如 REACH/WEEE），
    # 而不是等它们从最终报告里悄悄消失了才去猜。
    orphaned = [i for i in identified if not i.get("regulation_id")]
    if orphaned:
        print(f"   ⚠️  {len(orphaned)} 条去重后仍无 regulation_id，将按'非规划法规'规则处理：")
        for o in orphaned:
            print(f"      - {format_source_line(o.get('name', ''), o.get('source_url', ''))}")

    return {
        **state,
        "identified_regulations": identified,
        "identify_log":           identify_log,
    }