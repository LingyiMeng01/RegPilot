"""
去重工具模块 — src/utils/dedupe.py

职责：提供"判定两条检索结果是否指向同一部法规"的通用去重能力，
      供 node_identify（authority_score 维度）和 node_reflect
      （confidence 维度）共同调用。

══════════════════════════════════════════════
迁移说明（2026-07-11，技术债清理）
══════════════════════════════════════════════

  本模块原全部定义在 src/nodes/node_identify.py 内。dedupe_by_identity
  唯一的生产调用方其实是 node_reflect.py（第946/1032行），node_identify.py
  自身从未调用过这组函数——它们混在"身份解析节点"文件里纯属历史遗留，
  与该节点"给检索结果判定 regulation_id"的职责无关。

  迁移原则：这组函数不依赖 State，不构成独立的 pipeline 阶段（没有自己的
  节点级输入输出契约），只是被多个节点共享的纯函数集合，因此不拆成独立
  节点，而是下沉到 src/utils/，符合"节点仅通过 State 传递数据，共享逻辑
  归 utils"的架构约定。

══════════════════════════════════════════════
近似标题去重（P1-2 修复）
══════════════════════════════════════════════

  背景：dedupe_by_identity() 原有逻辑对"regulation_id 缺失 + 正则法规号
  提取失败"的条目，一律退化为按 source_url 单独占坑（__unresolved__{url}），
  导致同一机构页面的标题变体（如 SASO 官网首页的不同截断/语言版本）
  各占一坑，白白触发多次二次搜索。SASO 这类"编号格式因标准类型差异较大，
  暂不通用"（见 node_retrieve.py extract_regulation_number 文档）的市场
  尤其容易触发这个问题。

  本模块新增两级判定，均限定在"同一 domain 内"比较（跨域名一律不参与，
  硬性前提，见方案防线1）：
    1) 字符串相似度（_is_near_duplicate_title）：仅当两个标题主要文字系统
       相同时才启用，覆盖同一文字系统内的标题变体。
    2) 结构性信号（_structural_duplicate_signal）：文字系统不同、字符串
       相似度不可靠时的兜底（如阿拉伯语原文标题 vs 拉丁转写标题），
       用"同批次检索+同检索日期"这类结构信号判断，置信度标记为"中"，
       区别于字符串相似度命中的"高"置信度。

  覆盖范围刻意不局限于阿语/拉丁场景——本项目覆盖 10+ 市场（含日/韩/泰/印
  等非拉丁文字系统），_dominant_script() 按 Unicode 区块识别任意主流文字
  系统，而不是只做"阿语 vs 拉丁"的二元判断。
"""

from src.state import raw_item_from_dict
from src.nodes.node_retrieve import extract_regulation_number

import re
import unicodedata
from difflib import SequenceMatcher


_TOKEN_RE = re.compile(r"[^\W\d_]+", re.UNICODE)  # 连续字母序列，忽略数字/标点/下划线


def _normalize_title(title: str) -> str:
    """标题归一化：Unicode NFKC 统一全半角/兼容字符、压缩空白、统一大小写。"""
    if not title:
        return ""
    text = unicodedata.normalize("NFKC", title)
    text = re.sub(r"\s+", " ", text).strip().lower()
    return text


# 主流文字系统的 Unicode 区块表，覆盖本项目 10 个市场可能出现的标题语言：
# 拉丁（EU/US/UK/AU/BR）、阿拉伯语（SA）、中日韩汉字+假名+韩文（JP/KR）、
# 泰文（TH）、天城文（IN，印地语）。刻意做成表驱动，后续新增市场如涉及
# 其他文字系统，只需要在这里加一行区块范围，不需要改判定逻辑。
_SCRIPT_RANGES: list[tuple[str, tuple[int, int]]] = [
    ("arabic",     (0x0600, 0x06FF)),
    ("arabic",     (0x0750, 0x077F)),   # 阿拉伯语补充区
    ("cjk",        (0x4E00, 0x9FFF)),   # 中日韩统一表意文字（汉字）
    ("cjk",        (0x3040, 0x309F)),   # 平假名
    ("cjk",        (0x30A0, 0x30FF)),   # 片假名
    ("hangul",     (0xAC00, 0xD7A3)),   # 韩文
    ("thai",       (0x0E00, 0x0E7F)),
    ("devanagari", (0x0900, 0x097F)),   # 印地语等
    ("latin",      (0x0041, 0x024F)),
]


def _dominant_script(normalized_text: str) -> str:
    """
    检测标题的主要文字系统，用于判断字符级相似度算法是否可靠。
    返回值示例："latin" / "arabic" / "cjk" / "hangul" / "thai" / "devanagari" /
    "unknown"（无法归类，如纯数字/符号标题）。
    """
    counts: dict[str, int] = {}
    for ch in normalized_text:
        code = ord(ch)
        for name, (lo, hi) in _SCRIPT_RANGES:
            if lo <= code <= hi:
                counts[name] = counts.get(name, 0) + 1
                break
    if not counts:
        return "unknown"
    return max(counts, key=counts.get)


def _token_jaccard(a: str, b: str) -> float:
    """token 集合的 Jaccard 相似度（词形层面，对词序不敏感）。"""
    tokens_a, tokens_b = set(_TOKEN_RE.findall(a)), set(_TOKEN_RE.findall(b))
    if not tokens_a or not tokens_b:
        return 0.0
    return len(tokens_a & tokens_b) / len(tokens_a | tokens_b)


def _char_ratio(a: str, b: str) -> float:
    """字符序列相似度（对词序敏感，弥补 Jaccard 忽略顺序的盲区）。"""
    return SequenceMatcher(None, a, b).ratio()


# 阈值校准说明（tests/test_regression.py::TestTitleSimilarityCalibration
# 维护正负例集，未单独开独立校准脚本文件——样本量小，嵌入主回归测试
# 文件更符合"单文件维护"的偏好，且能与其他回归测试一起被CI一次性跑到）：
#   正例（应合并，同机构页面标题变体，如本次 SASO 案例三条候选）：
#     Jaccard/ratio 实测均 ≥ 0.80
#   反例（同机构不同法规，如 SASO 蓄电池技术法规 vs SASO 电动车技术法规）：
#     Jaccard/ratio 实测均 < 0.55
#   阈值设在两者之间，且偏向反例一侧——宁可漏合并（多花点检索配额），
#   不可错合并（丢失真实法规差异）。新增案例发现误判时，先补样本进校准
#   测试集重新验证，而不是直接改这两个数字。
TITLE_JACCARD_THRESHOLD    = 0.78
TITLE_CHAR_RATIO_THRESHOLD = 0.80


def _is_near_duplicate_title(title_a: str, title_b: str) -> tuple[bool, str]:
    """
    判断两个标题是否为"同一页面/同一机构的标题变体"（而非不同法规）。
    返回 (是否判定重复, 判定依据说明字符串，供审计日志使用)。

    调用方必须已确保两条候选同 domain——跨域名标题相似一律不参与本判断，
    这是防线1的硬性前提，不在本函数内部再校验（domain 比较由调用方负责，
    避免这个纯字符串函数意外拿到跨域名输入而"看似正常工作"）。
    """
    norm_a, norm_b = _normalize_title(title_a), _normalize_title(title_b)
    if not norm_a or not norm_b:
        return False, "标题为空，无法比较"

    script_a, script_b = _dominant_script(norm_a), _dominant_script(norm_b)
    if script_a != script_b or script_a == "unknown" or script_b == "unknown":
        # 文字系统不同（如阿语 vs 拉丁字母、泰文 vs 拉丁转写），字符级相似度
        # 天然不可靠，不在这里勉强给出结论，交由调用方尝试结构性信号判断。
        return False, f"文字系统不同（{script_a} vs {script_b}），字符串相似度不可靠，跳过"

    jaccard = _token_jaccard(norm_a, norm_b)
    ratio = _char_ratio(norm_a, norm_b)
    if jaccard >= TITLE_JACCARD_THRESHOLD and ratio >= TITLE_CHAR_RATIO_THRESHOLD:
        return True, f"标题相似度命中（jaccard={jaccard:.2f}, ratio={ratio:.2f}）"
    return False, f"标题相似度未达阈值（jaccard={jaccard:.2f}, ratio={ratio:.2f}）"


def _structural_duplicate_signal(item_a: dict, item_b: dict) -> tuple[bool, str]:
    """
    结构性信号判断：用于文字系统不同、字符串相似度判定为"不可靠"的场景
    （如阿拉伯语原文标题 vs 拉丁转写标题，理论上可能是同一页面）。

    命中条件（同域名前提下）：同一批次检索（keyword_used 相同）+
    同一检索日期（retrieved_date 相同）。命中时判定为"中等置信度"合并
    （区别于字符串相似度命中的"高"置信度），供后续复查时优先关注。

    刻意不单独依赖"同 domain"作为判定条件——domain 相同只是调用方已经
    保证的前提，不是这里的区分信号，否则该函数对同域名下的任意两条都会
    判"命中"，起不到筛选作用。
    """
    same_keyword = bool(
        item_a.get("keyword_used") and item_a.get("keyword_used") == item_b.get("keyword_used")
    )
    same_retrieved_date = bool(
        item_a.get("retrieved_date") and item_a.get("retrieved_date") == item_b.get("retrieved_date")
    )
    if same_keyword and same_retrieved_date:
        return True, "结构性信号命中（同批次检索+同检索日期，中等置信度，建议人工复核）"
    return False, "结构性信号未命中"


def _completeness_rank(item: dict) -> tuple:
    """
    "内容更完整"的显式量化排序 key，元组比较，数值越大越优先。

    优先级（从高到低）：
      1. 是否有非空 source_url（有 > 无）
      2. snippet 原始长度（未做页面chrome过滤的近似代理——精确过滤依赖
         node_reflect.py 私有的 _looks_like_page_chrome()，本模块不跨节点
         导入该函数，保持"节点间禁止直接调用"的架构约束；如果后续需要
         精确过滤，应将该函数也迁到 src/utils/ 供两边共享，属于独立改动）
      3. 结构化字段命中数（published_date / is_official / authority_level
         非默认C级 三项，命中越多说明这条候选信息更完整）
      4. 标题字符串长度（兜底，信息量的弱代理，仅在前三项都打平时生效）
    """
    has_url = 1 if item.get("source_url") else 0
    snippet_len = len(item.get("snippet") or "")
    structured_fields = sum([
        1 if item.get("published_date") else 0,
        1 if item.get("is_official") else 0,
        1 if item.get("authority_level") and item.get("authority_level") != "C" else 0,
    ])
    title_len = len(item.get("name") or "")
    return (has_url, snippet_len, structured_fields, title_len)


def _better_candidate(a: dict, b: dict, score_field: str) -> bool:
    """
    判断候选 a 是否优于候选 b，用于去重时决定保留哪一条。

    先比 score_field（dedupe_by_identity 原有依据：authority_score 或
    confidence），分数不同时沿用原有行为不变；只有打平时才引入
    _completeness_rank 作为 tie-break（补强点3：量化"内容更完整"，
    而不是隐式取"先出现的那条"）。
    """
    score_a, score_b = a.get(score_field, 0), b.get(score_field, 0)
    if score_a != score_b:
        return score_a > score_b
    return _completeness_rank(a) > _completeness_rank(b)


def _identity_bucket_key(item: dict, base_id: str) -> str:
    """
    在 regulation_id 基础上按来源类型再分桶，桶间互不竞争、各自保留最优一条。

    背景：purchasable_standard（IEC/UN 等付费标准）走双轨检索——
    轨道A（官方目录页确认版本/编号）与轨道B（source_category=
    standard_interpretation，权威机构解读）解决的是不同问题，不是同一部法规
    的"不同版本/不同链接"，不能用同一套"取分数最高一条"的去重逻辑二选一，
    否则要么丢了官方版本确认，要么丢了唯一有实质内容的解读来源，
    report.md 里"📘 标准释义来源"分组会因此变空。

    2026-07 扩展：不再只区分 interp/official 两档，而是直接用 source_category
    的实际值做桶后缀（None 归一为 "official"）。动机是REACH场景——同一个
    regulation_id 下要并存"官方条例本体"（source_category=None）和"SVHC动态
    清单入口"（source_category="dynamic_list_reference"）两条锚点，二者性质
    不同、都需要保留，不能被去重逻辑二选一。用实际值分桶是通用解法：以后任何
    新的 source_category 取值都自动获得独立桶，不需要每次新增一种来源类型就
    回来改一次这个函数的分支逻辑。
    对现有 standard_interpretation / None（普通法规）两档，行为与改动前完全
    一致，不影响现有逻辑。
    """
    bucket = item.get("source_category") or "official"
    return f"{base_id}::{bucket}"


def dedupe_by_identity(
    items: list,
    score_field: str,
    track_merged: bool = False,
    merge_audit_log: list | None = None,
) -> list:
    """
    通用版本去重：合并指向同一部法规的不同链接/版本，只保留最优一条。

    这是合并重构（2026-06-30）新增的共享函数，取代了原来分散在两处、
    几乎是同一套逻辑的独立实现：
      - node_retrieve.deduplicate() 第二轮"法规号去重"（用 authority_score 做依据）
      - node_reflect.dedupe_by_regulation_number()（用 confidence 做依据）
    两处除了比较依据的字段名不同，逻辑完全一样，现在统一成这一个函数，
    按调用场景传入对应的 score_field 即可，不再各自维护一份。

    判定"是否同一部法规"的优先级：
      1. regulation_id —— 来自身份解析节点，是这次重构后唯一应该被信任的判定依据。
         只要条目经过 node_identify，这一层就足够覆盖大多数情况，不需要再猜。
      2. 没有 regulation_id 的条目（极少数：node_identify 两层都未命中的"未识别"条目，
         或 node_reflect 二次搜索新产生、尚未走过 node_identify 的候选）
         → 退回 extract_regulation_number 从标题+URL 现场提取法规号兜底。
         这不是身份判断的回潮，而是去重职责本身决定的——去重必须处理"没有身份标签"
         的条目，不能因为没有标签就放弃合并明显重复的版本。
      3. 前两层都未命中（P1-2 修复新增）→ 在同一 domain 内做近似标题聚类
         （_is_near_duplicate_title / _structural_duplicate_signal），命中则
         归入已有簇；仍未命中才各自占坑（__unresolved__{domain}::{序号}）。
         这一层专门覆盖"SASO 这类编号格式不通用的机构，同一页面反复被不同
         搜索词命中出不同标题变体"的场景（见 node_retrieve.py
         extract_regulation_number 文档中对 SASO 的说明）。

    参数：
      items         : 待去重的条目列表（RawRegulationItem 或 RegulationItem 均可）
      score_field   : 用哪个字段判断"同一法规的多条里保留哪一条"（打平时见
                      _completeness_rank tie-break）。
                      "authority_score"（node_identify 阶段，validate 还没跑，没有 confidence）
                      "confidence"（node_reflect 阶段，已有完整四维度评分，更全面的信号）
      track_merged  : 为 True 时，每组内被淘汰的候选，其 name 会被追加进胜出条目的
                      merged_from 字段，供 node_report 在正文条目下直接展示"已合并N条
                      关联文件"。默认 False 不影响任何现有调用方。
      merge_audit_log : P1-2 新增，默认 None（不产生任何副作用，向后兼容）。
                      传入一个列表时，函数会把每一次"近似标题聚类"的判定过程追加
                      进去（domain / 候选标题 / 命中的簇 / 判定依据 / 置信度），
                      供调用方写入日志或 identify_log，实现防线4要求的"合并留痕、
                      可审计"，而不是让聚类静默发生。

    返回：去重后的列表，尽量保持原始相对顺序（已合并组按原顺序排列，未识别条目紧随其后）

    2026-07-04 补充：合并的"同一部法规"判定不再是单纯的 regulation_id 相等，
    而是 regulation_id + 来源类型分桶（见 _identity_bucket_key）。这不是
    放松去重，而是修正"同一部法规"这个概念本身——官方原文候选和标准释义
    来源候选即使 regulation_id 相同，也不是彼此的重复版本，不应竞争同一个坑位。
    """
    best_by_key: dict[str, dict] = {}
    # key -> 该组内被淘汰候选的 name 列表，按淘汰发生顺序追加。
    # 只在 track_merged=True 时才会被填充和使用，其余情况保持零开销。
    merged_names_by_key: dict[str, list[str]] = {}

    # 近似标题去重专用聚类状态（P1-2）：domain -> [(cluster_key, representative_item), ...]
    # 只对"regulation_id 缺失 + 正则法规号提取失败"的条目生效，且严格限定
    # 同域名内比较（跨域名标题相似一律不参与，硬性前提，见方案防线1）。
    unresolved_clusters: dict[str, list[tuple[str, dict]]] = {}
    unresolved_counter = 0

    for item in items:
        existing_id = item.get("regulation_id")

        if existing_id:
            key = _identity_bucket_key(item, existing_id)
        else:
            fallback_num = extract_regulation_number(
                f"{item.get('name', '')} {item.get('source_url', '')}"
            )
            if fallback_num:
                item = raw_item_from_dict({**item, "regulation_id": fallback_num})
                key = _identity_bucket_key(item, fallback_num)
            else:
                domain = item.get("domain", "") or "__no_domain__"
                cluster_reps = unresolved_clusters.setdefault(domain, [])

                matched_key = None
                match_reason = None
                match_confidence = None
                for cand_key, rep in cluster_reps:
                    is_dup, reason = _is_near_duplicate_title(item.get("name", ""), rep.get("name", ""))
                    if is_dup:
                        matched_key, match_reason, match_confidence = cand_key, reason, "高"
                        break
                    struct_dup, struct_reason = _structural_duplicate_signal(item, rep)
                    if struct_dup:
                        matched_key, match_reason, match_confidence = cand_key, struct_reason, "中"
                        break

                if matched_key:
                    key = matched_key
                    if merge_audit_log is not None:
                        merge_audit_log.append({
                            "domain":                     domain,
                            "candidate_title":            item.get("name", ""),
                            "matched_cluster":             key,
                            # 聚类比较时的对照代表标题，不一定是最终score_field
                            # 择优后的胜出者（3条以上候选时可能不同），仅用于
                            # 审计时快速定位"当初判定和谁相似"，最终谁胜出仍
                            # 以 track_merged 产出的 merged_from 字段为准。
                            "matched_representative_title": rep.get("name", ""),
                            "reason":                      match_reason,
                            "confidence":                  match_confidence,
                        })
                else:
                    unresolved_counter += 1
                    key = f"__unresolved__{domain}::{unresolved_counter}"
                    cluster_reps.append((key, item))

        existing = best_by_key.get(key)
        if existing is None:
            best_by_key[key] = item
        elif _better_candidate(item, existing, score_field):
            # 新条目更优，原来的胜出者被淘汰，记下它的名字
            if track_merged:
                merged_names_by_key.setdefault(key, []).append(existing.get("name", ""))
            best_by_key[key] = item
        else:
            # 当前条目不如已有胜出者，自己被淘汰
            if track_merged:
                merged_names_by_key.setdefault(key, []).append(item.get("name", ""))

    order_map = {id(i): idx for idx, i in enumerate(items)}
    kept_items = sorted(best_by_key.values(), key=lambda x: order_map.get(id(x), 9999))

    if track_merged:
        # 组装 merged_from：与胜出条目已有的 merged_from（如果上游已经带过）
        # 取并集去重，而不是直接覆盖——避免多轮 dedupe_by_identity 调用时
        # 早期轮次记录的合并关系被后一轮覆盖丢失。
        # 注意：这里必须重新赋值一个新 list，不能对已有 list 原地 append——
        # RegulationItem 的 merged_from 默认值来自 state.py 里唯一的
        # _REGULATION_ITEM_DEFAULTS["merged_from"] 这一个共享空列表对象，
        # 原地 append 会污染所有尚未显式设置过 merged_from 的条目。
        for key, winner in best_by_key.items():
            new_names = merged_names_by_key.get(key)
            if not new_names:
                continue
            prior = winner.get("merged_from") or []
            merged = list(prior)
            for n in new_names:
                if n and n not in merged:
                    merged.append(n)
            winner["merged_from"] = merged

    return kept_items