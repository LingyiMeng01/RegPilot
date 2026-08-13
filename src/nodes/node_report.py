"""
报告生成节点 — node_report.py

职责：
    读取 supplemented_regulations 和 reflect_log，生成结构化 Markdown 合规报告，
    存入 State 的 final_report 字段。

报告结构：
    第一部分：概览（市场、产品、检索时间、数据质量摘要）
    第二部分：法规清单（按类别分组，含可信度标注和风险提示）
    第三部分：补全说明（reflect_log 的可读化展示）
    第四部分：行动建议（LLM 适度发挥，temperature=0.3）
    第五部分：免责声明（固定文本）

核心设计约定：
    - 第一部分概览的统计数字和第三部分正文渲染必须来自同一个数据源
      （src.reflect_log_utils.categorize_reflect_log），禁止在本文件里
      重新手写 `r["action"] == "replaced"` 之类的过滤条件，否则两处统计
      口径会随时间推移各自漂移，出现"概览8条、正文6条"这类互相矛盾的报告
    - 行动建议采用「模板骨架 + LLM 润色」两层结构：_build_report_findings()
      从 reflect_log 提取确定性事实，LLM 只负责组织语言和补充行业经验，
      不允许凭空编造异常发现
    - 行动建议里的法规引用统一走 [[reg:REGULATION_ID]] 精确标记，由
      _postprocess_action_suggestions() 反查风险等级并统一追加标注文案，
      不依赖 LLM 每次都记得手写风险提示

可扩展方向：
    - 将 final_report（Markdown）作为内容源文件，接入 docx/pdf 转换工具
    - 接入认证成本数据（certification_cost 字段），在行动建议中补充预算估算
    - 支持多市场并行报告合并（当前仅单市场）
    - 接入 Decision Trace，将 Agent 推理过程附录在报告末尾
"""

import re
from datetime import datetime
from src.state import RegPilotState, RegulationItem
from src.llm_client import ask_regpilot
from src.utils.log_format import truncate_title
from src.utils.reflect_log_utils import categorize_reflect_log
from src.utils.report_summary_utils import (
    build_report_summary_stats,
    categorize_active_regulations,
)
from src.nodes.node_deep_dive import NO_DATA_PLACEHOLDER as _DD_NO_DATA


# ══════════════════════════════════════════════
# 常量
# ══════════════════════════════════════════════

# 法规类别关键词映射：category_map（来自 yaml）查不到时的兜底分类
# "EPR" 写成 "Producer Responsibility" 避免误匹配 "Entrepreneurship" 子串；
# 不收录 "CE"（两字母词太宽泛，"marking" 已能覆盖 CE marking 场景）
CATEGORY_KEYWORDS = {
    "安全认证":   ["safety", "PSE", "UL", "KC", "RCM", "BIS", "TISI", "GPSR", "SASO", "ANATEL", "G-Mark"],
    "电磁兼容":   ["EMC", "FCC", "KCC", "ACMA", "electromagnetic"],
    "有害物质":   ["RoHS", "REACH", "SVHC", "hazardous"],
    "电池法规":   ["battery", "Battery", "lithium", "IEC 62133", "62133"],
    "回收义务":   ["WEEE", "Producer Responsibility", "recycl", "waste"],
    "运输底层":   ["UN 38.3", "UN38.3", "IATA", "transport", "shipping"],
    "标签标识":   ["label", "marking", "UKCA", "标识"],
    "平台准入":   ["Amazon", "platform", "marketplace"],
}

ENABLE_LLM_CLASSIFY = True   # False = 跳过分类第三层 LLM 兜底，节省成本/加快调试

STATUS_BADGE = {
    "normal":    "✅ 正常",
    "attention": "⚠️ 建议核实",
    "expired":   "❌ 已过期",
}

ACTION_PROMPT_TEMPLATE = """
你是一个跨境出口合规顾问，专注于消费电子产品的出口认证流程。

用户正在准备将「{product_category}」出口到「{target_market}」市场。

【本次AI检索的有效法规清单】
{regulation_summary}

【本次报告的异常发现（必须在建议中处理）】
{report_findings}

请基于以上内容，生成 3~5 条具体的行动建议。

要求：
- 若「异常发现」中有「补全失败/已移除」的法规，必须单独列一条建议，提示用户人工补充核实
- 若「异常发现」中有「检索全程0结果」的核心法规，必须单独列一条建议，明确提示用户这条法规系统完全没找到来源，务必优先通过官方渠道自行查证
- 建议正文中提及某条具体法规时，必须紧跟着插入形如 [[reg:REGULATION_ID]] 的标记（REGULATION_ID 取自上方法规清单或异常发现中标出的 regulation_id 原值，逐字复制，不要翻译或改写）；一条建议涉及多条法规可插入多个标记；这些标记仅供系统内部做精确匹配，最终不会展示给用户，你不需要考虑它是否影响可读性
- 【重要】不要自己添加"（建议核实）"「（需人工核实）」等风险标注或置信度评价——这类标注由系统根据 [[reg:...]] 标记自动、统一添加，你如果自行添加会与系统标注重复或风格不一致
- 可以结合行业经验补充认证周期、申请顺序等实操信息（如「KC认证通常需要8~12周」）
- 按优先级从高到低排列，最重要的放第一条
- 每条建议必须严格使用单行格式：**[行动项]**：具体说明（不超过60字），不允许跨行
- 只输出行动建议列表本身，不要输出任何前言、总结、或列表之外的独立提示段落——所有需要提醒用户的内容都必须落在某一条【[行动项]】里
"""

# 行动建议风险标注统一文案：所有行动项末尾的风险提示只能来自这里，禁止 LLM 或
# 任何渲染路径自行拼写标注文字，确保同一严重等级的措辞完全一致。
# 顺序即优先级：一条行动项同时命中多个等级时，取列表中第一个匹配到的（最严重的）。
ACTION_SEVERITY_SUFFIX = [
    ("missing_source", "（注：涉及法规系统检索全程未获得任何来源，请务必优先通过官方渠道人工查证）"),
    ("forced_retain",  "（注：涉及条目来源可信度低，系统按白名单强制保留占位，请务必人工核实，不可直接采信）"),
    ("standard_interpretation", "（注：该标准官方原文为付费内容，以上为权威机构解读来源，正式认证请以IEC/UN官方原文为准）"),
    ("attention",      "（注：涉及条目建议人工核实）"),
]

# 剥离 LLM 可能违反 prompt 指令、自行残留的旧式手写标注，
# 避免和系统统一添加的 ACTION_SEVERITY_SUFFIX 重复出现
_LEGACY_SUFFIX_PATTERN = re.compile(
    r"[（(]\s*(建议核实|需人工核实|人工核实|待核实)\s*[)）]\s*$"
)

# LLM 在行动建议正文中嵌入的精确法规标记，如 [[reg:battery_reg_2023_1542]]。
# 相比对改写后的法规名称做字符串/token模糊匹配，直接用 regulation_id 做精确匹配，
# 不受 LLM 复述法规名称时简化、意译、缩写等改写幅度影响，也不会因短token误命中无关条目。
_REG_TAG_PATTERN = re.compile(r"\[\[reg:([^\[\]]+?)\]\]")

# 兜底清理：thinking+高推理强度的生成调用，即使 max_tokens 已经过预算爬升重试，
# 仍存在极小概率在标记闭合前被截断（例如 API 侧偶发的更保守截断行为）。
# 这个正则专门清理"标记开了头但没闭合"的残片——[[、[[reg:、[[reg:half_id 等任意
# 不完整前缀，且必须锚定在行尾（$），避免误伤正文中合法出现的方括号内容。
_DANGLING_TAG_PATTERN = re.compile(r"\[{1,2}(?:reg:[^\[\]]*)?$")

DISCLAIMER = """
---

## 免责声明

本报告由 RegPilot AI 合规情报系统自动生成，数据来源为公开官方网站的实时检索结果。

- 所有法规信息均标注原文链接，建议以官方渠道发布的最新版本为准
- ⚠️ 标注的条目存在来源时效或相关性风险，建议通过认证机构或法律顾问进一步核实
- 本报告不构成法律意见，不对因使用本报告内容产生的任何损失承担责任
- 生成时间：{generated_at}

*Powered by RegPilot — AI Regulatory Intelligence Agent*
"""


# ══════════════════════════════════════════════
# 辅助函数：法规号提取与分类
# ══════════════════════════════════════════════

# node_report 拿到的条目标题来自 Tavily 搜索结果，与 yaml 里写的法规名称往往
# 对不上（同一部法规，yaml 写的是 "Battery Regulation (EU) 2023/1542"，Tavily
# 返回的可能是 "Batteries - Environment - European Commission"），直接用标题
# 做字符串匹配成功率很低。解决思路：从标题/URL 里提取法规号（如 "2023/1542"），
# 再在 category_map 的所有 key 里搜含该法规号的条目，间接实现跨名称的精准匹配。
_REG_NUMBER_PATTERN = re.compile(
    r"""
    (?:
        # ── 欧盟 ──────────────────────────────────────
        \d{4}/\d{3,4}               # EU/UK 斜杠格式：2023/1542、2011/65
      | 0\d{4}[RL]\d+               # EUR-Lex CELEX格式：02023R1542、02011L0065
                                    # R=Regulation, L=Directive

        # ── 美国 ──────────────────────────────────────
      | \d{1,2}\s?CFR\s?(?:Part\s?)?\d+   # 47 CFR 15 / 47 CFR Part 15

        # ── 日本 ──────────────────────────────────────
      | JIS\s[A-Z]\s?\d{4,5}        # JIS C 8712 / JIS C8712
                                    # 单字母分类符（C/D/E等）需单独处理

        # ── 澳大利亚/新西兰 ────────────────────────────
      | AS(?:\/NZS)?\s?\d{4,5}      # AS/NZS 4268 / AS 62133

        # ── 沙特 ──────────────────────────────────────
      | SASO\s(?:IEC\s)?\d{3,5}     # SASO 2162 / SASO IEC 62133

        # ── 印度 ──────────────────────────────────────
      | IS(?:\/IEC)?\s?\d{4,5}      # IS 16046 / IS/IEC 62133

        # ── 泰国 ──────────────────────────────────────
      | TIS\s\d{3,5}                # TIS 2217

        # ── 巴西 ──────────────────────────────────────
      | ABNT\s+NBR\s+(?:IEC\s+)?\d{3,5}   # ABNT NBR IEC 62133
      | \d{2,4}\/\d{4}(?=\D|$)            # 巴西决议号：242/2000
                                           # 正向预查避免误匹配已覆盖的EU格式

        # ── 国际标准（所有市场通用）──────────────────────
      | IEC\s?\d{4,5}[-–]\d         # IEC 62133-2
      | ISO\s?\d{4,5}               # ISO 9001

        # ── 通用国家标准缩写兜底 ────────────────────────
      | [A-Z]{2,}\s\d{4,5}          # KS C 8513（韩国）/ GB 31241（中国）等
                                    # 放最后作为兜底，避免误匹配优先级更高的格式
    )
    """,
    re.VERBOSE | re.IGNORECASE,
)


def _extract_reg_number(text: str) -> str | None:
    """
    从文本中提取法规号，返回归一化字符串（去空格、大写），找不到返回 None。
    EUR-Lex CELEX 格式（02023R1542）会被转换为斜杠格式（2023/1542），
    因为 YAML 里统一写的是斜杠格式。
    """
    m = _REG_NUMBER_PATTERN.search(text)
    if not m:
        return None
    raw = m.group()
    celex_match = re.match(r'^0(\d{4})R(\d+)$', raw, re.IGNORECASE)
    if celex_match:
        return f"{celex_match.group(1)}/{celex_match.group(2)}"
    return re.sub(r"\s+", "", raw).upper()


_CLASSIFY_PROMPT_TEMPLATE = """
你是一个出口合规分类专家。请判断以下法规条目应归属于哪个合规类别。

法规名称：{name}
法规摘要：{snippet}

可选类别（只能选一个）：
- 安全认证：产品强制安全认证、准入标志（如PSE、KC、RCM、SASO CoC、GPSR）
- 电磁兼容：EMC/EMI电磁干扰测试要求（如FCC Part 15、KCC、ACMA EMC）
- 有害物质：有害物质限制（如RoHS、REACH、SVHC）
- 电池法规：锂电池专项安全与环保要求（如Battery Regulation、IEC 62133）
- 回收义务：生产者延伸责任、废弃物回收注册（如WEEE、EPR）
- 运输底层：航空/海运危险品运输规范（如UN 38.3、IATA）
- 标签标识：产品标签、标志要求（如CE marking、UKCA、标识规范）
- 平台准入：电商平台合规要求（如Amazon平台规则）
- 其他：无法归入以上类别

只输出类别名称，不输出任何其他内容。
"""


def _yaml_category_to_report_group(yaml_cat: str) -> str:
    """
    将 yaml 里的 category 字段值（如 "[产品专项]"，以「法规属性」为维度）
    映射到报告分组名（如 "安全认证"，以「用户在哪个环节需要处理」为维度）。
    两套命名体系不完全一一对应，此函数做转译，找不到时归入「其他」。

    可扩展方向：
        V2 直接在 yaml 里新增 report_group 字段，彻底去掉此转译层
    """
    mapping = {
        "[产品专项]": "安全认证",
        "[通用兜底]": "安全认证",
        "[电磁兼容]": "电磁兼容",
        "[有害物质]": "有害物质",
        "[回收义务]": "回收义务",
        "[运输底层]": "运输底层",
    }
    return mapping.get(yaml_cat, "其他")


def classify_regulation(
    name: str,
    category_map: dict[str, str] | None = None,
    snippet: str = "",
    regulation_list: list[dict] | None = None,
    regulation_id: str | None = None,
) -> str:
    """
    五层分类逻辑（原四层基础上新增最强信号层；能用规则解决的不调 LLM，与 node_validate 设计原则一致）：

    第-1层（新增）：regulation_id 精确匹配 —— regulation_id 由 node_identify
            写入后全程只读，是全流程里精度最高的身份信号；法规号去重合并后，
            存活条目的标题可能变成合并候选里confidence更高的那条（如修订案
            "Directive 2022/2380"替代原法规"2014/53"标题），此时标题/法规号
            字符串匹配会失效，但 regulation_id 本身从未变过。此前分类逻辑
            完全没用到这个字段，等于让"弱信号覆盖强信号"在分类层重演了一次
            node_validate 早就修复过的同类问题。
    第零层：regulation_list 直接匹配 —— 从 State 的 regulation_list 里找名称
            匹配的条目，直接取其 category。零LLM、零关键词，最精准。
    第一层：YAML category_map 精准匹配（法规名全文 + 法规号间接匹配），
            零LLM成本，覆盖所有 YAML 已知法规。
    第二层：关键词匹配（CATEGORY_KEYWORDS），覆盖补全节点引入的常见官方页面。
    第三层：LLM 兜底，仅在前两层都失败时触发（典型场景：Commission work
            programme、Access2Markets 通用产品页等）。
    """
    # ── 第-1层：regulation_id 精确匹配（最强信号，优先于一切字符串匹配）──
    if regulation_id and regulation_list:
        for reg in regulation_list:
            if reg.get("id") == regulation_id:
                cat = reg.get("category", "")
                if cat:
                    return _yaml_category_to_report_group(cat)
                break  # 命中id但category为空，视为数据缺失，不当作分类失败继续找

    # ── 第零层：regulation_list 直接匹配 ──
    if regulation_list:
        name_lower = name.lower()
        for reg in regulation_list:
            reg_name = reg.get("name", "")
            if reg_name and (reg_name.lower() in name_lower or name_lower in reg_name.lower()):
                cat = reg.get("category", "")
                if cat:
                    return _yaml_category_to_report_group(cat)
        # 名称对不上时，退化为法规号间接匹配
        reg_num = _extract_reg_number(name)
        if reg_num:
            for reg in regulation_list:
                yaml_reg_num = _extract_reg_number(reg.get("name", ""))
                if yaml_reg_num and yaml_reg_num == reg_num:
                    cat = reg.get("category", "")
                    if cat:
                        return _yaml_category_to_report_group(cat)

    # ── 第一层：YAML category_map 精准匹配 ──
    if category_map:
        name_lower = name.lower()
        for yaml_name, yaml_cat in category_map.items():
            if yaml_name.lower() in name_lower or name_lower in yaml_name.lower():
                return _yaml_category_to_report_group(yaml_cat)
        reg_num = _extract_reg_number(name)
        if reg_num:
            for yaml_name, yaml_cat in category_map.items():
                yaml_reg_num = _extract_reg_number(yaml_name)
                if yaml_reg_num and yaml_reg_num == reg_num:
                    return _yaml_category_to_report_group(yaml_cat)

    # ── 第二层：关键词匹配 ──
    for cat, keywords in CATEGORY_KEYWORDS.items():
        if any(kw.lower() in name.lower() for kw in keywords):
            return cat

    # ── 第三层：LLM 兜底 ──
    if not ENABLE_LLM_CLASSIFY:
        return "其他"

    try:
        prompt = _CLASSIFY_PROMPT_TEMPLATE.format(
            name=name,
            snippet=snippet[:200] if snippet else "（无摘要）",
        )
        # 显式声明调用参数，不依赖 llm_client 默认值：
        #   model=v4-flash   —— 单类别名称输出的纯分类任务，不需要 v4-pro 的推理能力
        #   thinking=False   —— 分类任务不需要思维链，避免 reasoning_content 抢占
        #                       max_tokens 预算导致 content 空、误判为解析失败
        #   temperature=0    —— 强约束单选任务，降到 0 减少类别名跑偏概率
        #   max_tokens=20    —— 类别名称最长 4~5 个中文字符，留出安全余量
        raw = ask_regpilot(
            user_question=prompt,
            system_prompt="你是合规文件分类专家，只输出类别名称，不输出任何其他内容。",
            model="deepseek-v4-flash",
            thinking=False,
            temperature=0,
            max_tokens=20,
            call_tag="report_category_classify",  # ← 新增
        )
        result = raw.strip()
        valid_cats = list(CATEGORY_KEYWORDS.keys()) + ["其他"]
        return result if result in valid_cats else "其他"
    except Exception:
        return "其他"


def group_by_category(
    regulations: list[RegulationItem],
    category_map: dict[str, str] | None = None,
    regulation_list: list[dict] | None = None,
) -> dict:
    """将法规列表按类别分组，返回 {类别: [条目列表]}，类别顺序固定以保证报告结构稳定。"""
    ordered_categories = ["安全认证", "电磁兼容", "有害物质", "电池法规",
                          "回收义务", "运输底层", "标签标识", "平台准入", "其他"]
    groups = {cat: [] for cat in ordered_categories}

    for item in regulations:
        cat = classify_regulation(
            item.get("name", ""), category_map, item.get("snippet", ""), regulation_list,
            regulation_id=item.get("regulation_id"),
        )
        groups[cat].append(item)

    return {cat: items for cat, items in groups.items() if items}


def _render_deep_dive_block(dd: dict) -> str:
    """
    渲染单条法规的深挖信息区块（第二部分正文条目内嵌，非独立分组）。

    定位：deep_dive_results 是独立于评分体系之外的补充信息层，这里只做
    展示，不影响 status/confidence/normal-attention分组——否决权边界与
    node_deep_dive.py 保持一致。

    sufficiency_status 三态分别处理：
        skipped_low_priority → 说明跳过原因（不展示空的测试项/流程字段）
        sufficient           → 完整展示结构化findings
        insufficient_capped  → 展示已收集到的部分信息（可能为占位值）+ 追加提示

    2026-08 起（HITL机制迁移）：node_deep_dive.py 不再产出任何 hitl_*
    字段，原三态互斥展示（已澄清✅/待人工核实🔶/需要澄清🚩）及其
    _render_hitl_note() 辅助函数已删除。disputed_suppressed 分支本身
    （下方"该法规适用性本身存在已知争议"提示）保留不变——这条提示的
    触发条件（法规仍处于未被数值阈值确认的disputed状态）没有变化，
    只是不再额外叠加HITL确认状态展示。
    """
    status = dd.get("sufficiency_status")
    lines = ["", "- 🔍 **深挖信息（测试项/认证流程）**："]

    if status == "skipped_low_priority":
        reason = dd.get("skip_reason") or "该法规暂不满足深挖前提条件"
        lines.append(f"  - 暂未深挖：{reason}")
        return "\n".join(lines)

    if status == "disputed_suppressed":
        lines.append(
            "  - ⚠️ 已搜集到相关信息，但该法规适用性本身存在已知争议，"
            "系统不生成确定性的测试项/流程结论，避免误导——建议先确认该法规是否真正适用"
        )
        return "\n".join(lines)

    test_items = dd.get("test_items")
    if test_items:
        lines.append(f"  - 测试项：{'、'.join(test_items)}")
    if dd.get("certification_process"):
        lines.append(f"  - 认证流程：{dd['certification_process']}")
    if dd.get("responsible_party_note"):
        lines.append(f"  - 责任人/申请主体：{dd['responsible_party_note']}")
    lines.append(f"  - 预估周期：{dd.get('estimated_timeline_range', _DD_NO_DATA)}")
    lines.append(f"  - 预估费用：{dd.get('estimated_cost_range', _DD_NO_DATA)}")

    if status == "insufficient_capped":
        lines.append(
            "  - ⚠️ 以上信息可能不完整（系统多轮检索仍未收集到充分依据），"
            "建议直接联系认证机构确认"
        )

    return "\n".join(lines)


# ══════════════════════════════════════════════
# 渲染函数：法规条目 / 法规清单区块
# ══════════════════════════════════════════════

# ── 修改后 ──
def render_regulation_item(item: RegulationItem, deep_dive_results: dict | None = None) -> str:
    """将单条 RegulationItem 渲染为 Markdown：名称、机构、可信度、原文链接、各类风险提示。
    deep_dive_results 若传入且该条目 regulation_id 命中，追加深挖信息区块。
    """
    name = item.get("name", "未知")
    authority = item.get("authority", "未知机构")
    url = item.get("source_url", "")
    status = item.get("status", "attention")
    confidence = item.get("confidence", 0.0)
    badge = STATUS_BADGE.get(status, "⚠️ 未知")
    is_forced_retain = item.get("is_forced_retain", False)   # 新增

    score_detail = item.get("score_detail", {})
    recency_desc = score_detail.get("recency_desc", "")
    relevance_desc = score_detail.get("relevance_desc", "")

    lines = []
    lines.append(f"#### {name}")
    lines.append(f"- **发布机构**：{authority}")
    # ── 修改：强制保留条目不展示具体分数，避免和"判分环节失误导致的低分"混淆 ──
    if is_forced_retain:
        lines.append(f"- **可信度**：{badge}（N/A，核心法规强制保留，请人工核实）")
    else:
        lines.append(f"- **可信度**：{badge}（{confidence:.2f}）")
    if url:
        lines.append(f"- **原文链接**：[{url}]({url})")

    if recency_desc and ("超出" in recency_desc or "明显超期" in recency_desc):
        lines.append(f"- ⏰ **时效提示**：页面最近年份为 {recency_desc}，信息可能已更新")

    if relevance_desc == "部分相关":
        lines.append(f"- 🔍 **相关性提示**：页面内容与目标法规部分匹配，建议核查原文")

    # parse_failed 由 node_validate 显式打标，只有 LLM 重试后仍未拿到合法输出
    # 才会是 True，此时展示的分数是兜底值，需要单独提示区分于"评估后建议核实"
    if score_detail.get("parse_failed", False):
        lines.append(
            "- 🛠️ **系统提示**：本条目相关性/分类评估未能成功完成（LLM输出解析失败，"
            "已自动重试仍未恢复），当前分数为系统兜底值，**不代表真实评估结论**，"
            "请务必人工核实"
        )

    # source_missing 由 node_reflect.fill_missing_planned_regulations() 写入，
    # 与 parse_failed 是两回事：parse_failed 是"搜到了但LLM判断失败"，
    # source_missing 是"从头到尾就没搜到任何官方域名内容"，必须单独提示
    if score_detail.get("source_missing", False):
        lines.append(
            "- 🚫 **系统提示**：本条为规划节点认定的核心法规，但检索与补全阶段"
            "在限定的官方域名范围内均未返回任何可索引结果，**当前没有可展示的原文链接**，"
            "请直接通过官方渠道人工查找确认"
        )

    # needs_human_review 有两条互斥的触发路径（见 node_retrieve.py / node_reflect.py
    # 同名注释，问题8修复，2026-07-05），展示文案必须分别处理，不能共用一条，
    # 否则"非官方低权威来源"会被错误展示成"语言问题"，误导用户核实方向。
    if item.get("needs_human_review", False):
        lang = item.get("content_language", "")
        if lang and lang != "en" and item.get("is_official", False):
            lines.append(f"- 🌐 **语言提示**：原文为 `{lang}` 语言，建议通过认证机构或当地代理确认")
        else:
            lvl = item.get("authority_level", "")
            lines.append(
                f"- 🔎 **来源可靠性提示**：本条目来自非官方渠道（权威等级 {lvl}），"
                "虽已被采纳为参考来源，但**建议人工核实内容真实性与时效性**"
            )

    if item.get("is_anchor_source", False):
        lines.append(
            "- 📌 **来源标注**：本条目为系统维护的人工核实锚点（非本次实时检索结果），"
            "已定期人工复核有效性，可信度高，但仍建议核对官网是否有更新版本"
        )

    # merged_from 由 node_reflect.dedupe_by_identity(track_merged=True) 写入
    # （问题6修复，2026-07-05）：法规号去重时，同一 regulation_id 下分数较低的
    # 候选会被合并进这条胜出条目，标题记录在这里。此前这类"去向"只能在第三部分
    # 「补全说明」的"候选已并入同法规号"列表里查到，正文本身看不出自己合并过
    # 谁，用户拿着正文条目核对不到关联文件。现在直接在正文条目下点出，
    # 并保留指向补全说明的引用，两处信息互相印证而不是互相独立。
    merged_from = item.get("merged_from") or []
    if merged_from:
        preview = "、".join(truncate_title(n, max_len=40) for n in merged_from[:3])
        if len(merged_from) > 3:
            preview += f" 等"
        lines.append(
            f"- ℹ️ **关联条目**：已合并 {len(merged_from)} 条指向同一法规的其他候选来源"
            f"（{preview}），详见第三部分「补全说明」"
        )

    if item.get("source_category") == "standard_interpretation" and not item.get("is_forced_retain", False):
        lines.append(
            "- 📘 **来源类型提示**：本条目为标准官方原文的权威解读来源（非原文），"
            "可用于确认标准编号/现行版本，正式认证请以官方原文为准"
        )

    # dynamic_list_reference：REACH SVHC候选清单等"官方域名但内容持续更新"的场景
    # （2026-07新增，配合 known_url_anchors 多锚点机制）。与 standard_interpretation
    # 语义不同——不是"非官方解读"，而是"官方本身，但这是一份会员制变化的清单，
    # 不是固定文本"，用"超期"这类时效话术描述会产生和 P2 同样的误导（清单本来
    # 就该经常变，不存在"过期"这个概念），所以单独一条提示，且明确不使用
    # ⏰时效提示的措辞。
    if item.get("source_category") == "dynamic_list_reference":
        lines.append(
            "- 🔄 **动态数据源提示**：本条目指向官方持续更新的清单/数据库（非固定法规文本），"
            "内容会随时间变化，**请以官网当前查询结果为准**，不适用'超期'判断"
        )

    # is_forced_retain 由 node_reflect 显式写入，不从分数反推，避免和
    # needs_human_review / source_missing 语义混淆（三者互不包含：
    # 分别代表语言问题 / 完全无来源 / 来源不可靠但硬留）
    if item.get("is_forced_retain", False):
        reason = item.get("retain_reason", "该法规为必检项，系统按预设清单强制保留，来源可信度存疑")
        lines.append(
            f"- 🔴 **系统提示（强制保留占位）**：{reason}，"
            "**请勿直接采信当前来源，务必自行前往官方渠道核实**"
        )

    # identity_protected 由 node_validate/node_reflect 的 determine_status()
    # v4.0 身份保护降级写入 score_detail（v4.1 接入展示层，设计文档第7节
    # 待办6落地）：relevance<=0 但 regulation_id 已确认身份的条目，
    # 不再被判 expired/清零为0.00，而是降级 attention 并封顶展示分数。
    # 必须与 is_forced_retain / needs_human_review 视觉上明确区分，
    # 否则用户会把"身份确认、评估存疑"和"来源本身低质量强留"混为一谈。
    if score_detail.get("identity_protected", False):
        lines.append(
            "- 🛡️ **身份保护提示**：本条目已通过强身份信号（法规编号/来源标签）"
            "确认为规划清单认定的核心法规，但本次相关性评估判定为「明确无关」。"
            "按架构规则，身份信号优先于该判断，系统已将其降级为建议核实"
            "（而非直接丢弃或判定失效），**当前展示分数已按人工核实上限封顶，"
            "不代表真实相关性得分**，请务必核对原文内容"
        )

    # ── P1-1 新增：非身份保护类的 confidence 封顶提示 ──
    # score_detail.confidence_capped=True 但 identity_protected=False 时，
    # 说明封顶来自"语言壁垒"或"LLM解析失败"这两条规则（见 node_validate.py
    # cap_reasons），此前只有 identity_protected 这一种封顶原因在报告正文
    # 里有对应提示，另外两种封顶原因发生时，用户看到 74.0 这个数字却不知道
    # 它已经不是加权公式的真实产出——与 identity_protected 视觉上做区分
    # （⏫而非🛡️），避免用户误以为两者是同一回事。
    if score_detail.get("confidence_capped", False) and not score_detail.get("identity_protected", False):
        cap_reasons = score_detail.get("cap_reasons") or []
        reason_text = "；".join(cap_reasons) if cap_reasons else "触发人工核实上限"
        raw_conf = score_detail.get("raw_confidence")
        raw_note = f"（封顶前加权原始分：{raw_conf:.2f}）" if isinstance(raw_conf, (int, float)) else ""
        lines.append(
            f"- ⏫ **分数封顶提示**：当前展示分数已按人工核实上限封顶{raw_note}，"
            f"原因：{reason_text}，**不代表加权公式的真实产出**，请勿直接按分数判断权威性"
        )

    # ← 新增
    dd = (deep_dive_results or {}).get(item.get("regulation_id"))
    if dd:
        lines.append(_render_deep_dive_block(dd))

    return "\n".join(lines)


def render_regulation_section(
    regulations: list[RegulationItem],
    category_map: dict[str, str] | None = None,
    regulation_list: list[dict] | None = None,
    deep_dive_results: dict | None = None,   # ← 新增
) -> str:
    """渲染完整的法规清单部分（第二部分），按类别分组，每个类别下列出所有条目。"""
    groups = group_by_category(regulations, category_map, regulation_list)
    sections = []

    for category, items in groups.items():
        sections.append(f"### {category}")
        for item in items:
            sections.append(render_regulation_item(item, deep_dive_results=deep_dive_results))  # ← 改动
            sections.append("")

    return "\n".join(sections)


def render_expired_appendix(expired_regs: list[RegulationItem]) -> str:
    """
    渲染已过期法规的附录区（附录A）。

    不在正文展示，避免误导用户将过期条目当作有效合规依据；保留在附录而非
    完全删除，方便用户溯源、了解历史合规要求。

    可扩展方向：
        - 接入「法规废止替代关系」数据库，自动注明「已被 XXX 替代」
        - 支持用户配置「是否在报告中显示附录A」（默认显示）
    """
    if not expired_regs:
        return ""

    lines = []
    lines.append("## 附录 A：已过期法规（仅供溯源参考，不作为现行合规依据）\n")
    lines.append("> ❌ 以下条目经验证节点判定为过期（发布时间超过 18 个月且补全节点未找到更新版本），")
    lines.append("> 已从正文法规清单中移除。如需确认现行版本，请通过官方渠道或认证机构查询。\n")

    for item in expired_regs:
        name = item.get("name", "未知")
        authority = item.get("authority", "未知机构")
        url = item.get("source_url", "")
        url_part = f" — [原文链接]({url})" if url else ""
        lines.append(f"- **{name}**（{authority}）{url_part}")

    return "\n".join(lines)


# ══════════════════════════════════════════════
# 渲染函数：补全说明（第三部分）
# ══════════════════════════════════════════════

def render_funnel_table(reflect_funnel: list | None) -> str:
    """
    渲染补全处理过程漏斗表（问题5修复，2026-07-05）。

    数据源：node_reflect.py 里按处理顺序 append 的 reflect_funnel
    （[{"label": str, "count": int}, ...]），本函数只负责渲染成
    Markdown 表格，不做任何计数或口径判断——统计口径的唯一权威来源
    在 node_reflect.py，这里改样式（比如以后想换成图表）不影响那边的统计逻辑。
    """
    if not reflect_funnel:
        return ""
    lines = ["| 处理阶段 | 数量 |", "|------|------|"]
    for step in reflect_funnel:
        lines.append(f"| {step.get('label', '')} | {step.get('count', 0)} 条 |")
    return "\n".join(lines)


def render_reflect_log(reflect_log: list) -> str:
    """
    渲染第三部分「补全说明」。

    全部数据取自 categorize_reflect_log() 的分类结果，其中 *_survived 系列
    只包含真正活过法规号去重、最终出现在正文里的条目，merged_away 单独
    列出被合并掉的记录，避免用户拿着清单去正文查却查无此条。
    """
    if not reflect_log:
        return "_所有检索结果均通过验证，无需补全。_"

    cats = categorize_reflect_log(reflect_log)
    lines = []

    if cats["replaced_survived"]:
        lines.append(f"**已替换**（找到更优官方来源，状态已提升为正常，共 {len(cats['replaced_survived'])} 条）：")
        for r in cats["replaced_survived"]:
            matched_name = r.get("matched_name", "")
            matched_url = r.get("source_url", "")
            matched_desc = f"→ {truncate_title(matched_name)}" if matched_name else ""
            lines.append(
                f"- {truncate_title(r['original_name'])}（原状态：{r['original_status']}）"
                f"{matched_desc}"
                + (f"　[{matched_url}]({matched_url})" if matched_url else "")
            )

    if cats["replaced_no_upgrade_survived"]:
        lines.append(f"\n**已补充候选来源，但仍建议核实**（confidence不足以判定正常，共 {len(cats['replaced_no_upgrade_survived'])} 条）：")
        for r in cats["replaced_no_upgrade_survived"]:
            matched_name = r.get("matched_name", "")
            matched_url = r.get("source_url", "")
            matched_desc = f"→ {truncate_title(matched_name)}" if matched_name else ""
            lines.append(
                f"- {truncate_title(r['original_name'])}"
                f"（原状态：{r['original_status']}，二次搜索后：{r.get('resulting_status', 'attention')}）"
                f"{matched_desc}"
                + (f"　[{matched_url}]({matched_url})" if matched_url else "")
            )

    if cats["merged_away"]:
        lines.append(f"\n**候选已并入同法规号的其他条目**（不单独出现在正文中，共 {len(cats['merged_away'])} 条）：")
        for r in cats["merged_away"]:
            lines.append(f"- {truncate_title(r['original_name'])}（regulation_id: {r.get('regulation_id', '未知')}）")

    if cats["not_found_removed"]:
        lines.append(f"\n**未找到替代**（已从报告中移除，共 {len(cats['not_found_removed'])} 条）：")
        for r in cats["not_found_removed"]:
            lines.append(f"- {truncate_title(r['original_name'])}")

    if cats["not_found_kept"]:
        lines.append(f"\n**未找到更优来源**（原结果保留在报告中，共 {len(cats['not_found_kept'])} 条）：")
        for r in cats["not_found_kept"]:
            lines.append(f"- {truncate_title(r['original_name'])}（来源可信但建议人工核实）")

    if cats["forced_retain_kept"]:
        lines.append(f"\n**🔴 未找到可靠来源，强制保留占位**（核心法规，共 {len(cats['forced_retain_kept'])} 条）：")
        for r in cats["forced_retain_kept"]:
            sub = "检索全程0结果" if r["action"] == "missing_placeholder" else "已找到候选但可信度不足"
            lines.append(f"- {truncate_title(r['original_name'])}（{sub}，不代表来源可信，请人工核实）")

    if cats["skipped"]:
        lines.append(f"\n**跳过补全**（C级来源，已过滤，共 {len(cats['skipped'])} 条）：")
        for r in cats["skipped"]:
            lines.append(f"- {truncate_title(r['original_name'])}")

    if cats["anchor_fallback"]:
        lines.append(
            f"\n**📌 命中人工核实锚点表**（检索全程0结果，已用人工维护的固定来源兜底，共 {len(cats['anchor_fallback'])} 条）：")
        for r in cats["anchor_fallback"]:
            lines.append(f"- {truncate_title(r['original_name'])}（regulation_id: {r.get('regulation_id', '未知')}）")

    # P1-2 新增：近似标题聚类合并留痕（防线4，可审计）
    if cats["title_dedup_merged"]:
        lines.append(
            f"\n**🔗 近似标题聚类合并**（regulation_id 缺失且无法提取法规号，"
            f"按同域名内标题相似度/结构性信号判定为同一页面变体，避免重复二次搜索，"
            f"共 {len(cats['title_dedup_merged'])} 条）：")
        for r in cats["title_dedup_merged"]:
            rep_title = r.get("matched_representative_title", "")
            lines.append(
                f"- {truncate_title(r['original_name'])} → 归入「{truncate_title(rep_title)}」同一候选簇"
                f"（{r.get('match_confidence', '')}置信度，{r.get('reason', '')}）"
            )

    return "\n".join(lines)


def _build_report_findings(reflect_log: list) -> str:
    """
    从 reflect_log 提取本次报告的关键异常发现（行动建议 prompt 的事实骨架）。
    目的：给 LLM 提供确定性的事实基础，避免 LLM 自行编造报告摘要。

    可扩展方向：
        接入 regulation_list 对移除条目做重要性分级，高重要性单独标红
    """
    if not reflect_log:
        return "（本次检索结果质量良好，无异常发现）"

    lines = []

    # 1. 补全失败、已从报告移除的条目（最需要人工介入）
    removed = [
        r for r in reflect_log
        if r.get("action") == "not_found" and not r.get("kept", False)
    ]
    if removed:
        lines.append("以下法规补全失败，已从报告正文移除，需人工通过官方渠道补充核实：")
        for r in removed:
            lines.append(f"  - {truncate_title(r.get('original_name', '未知'))}（regulation_id: {r.get('regulation_id', '未知')}）")

    # 2. 规划核心法规，检索全程0结果的占位条目
    missing_source = [r for r in reflect_log if r.get("action") == "missing_placeholder"]
    if missing_source:
        lines.append("以下核心法规在官方域名限定下检索与补全均0结果，报告中已标注但无原文链接，需重点提示用户人工查找：")
        for r in missing_source:
            lines.append(f"  - {truncate_title(r.get('original_name', '未知'))}")

    # 3. attention 条目保留但需核实（次优先级），排除强制保留的核心法规（单独处理）
    kept_attention = [
        r for r in reflect_log
        if r.get("action") == "not_found" and r.get("kept", False)
        and not r.get("is_forced_retain", False)
    ]
    if kept_attention:
        lines.append("以下条目来源可信但时效存疑，已保留在报告中，建议人工核实：")
        for r in kept_attention:
            lines.append(f"  - {truncate_title(r.get('original_name', '未知'))}（regulation_id: {r.get('regulation_id', '未知')}）")

    # 4. 核心法规二次搜索仍失败、纯靠白名单强制保留的占位条目——必须单独提示
    #    LLM，这批和"来源可信但存疑"的性质完全不同（可能完全不相关也被硬留）
    forced_retain = [
        r for r in reflect_log
        if r.get("action") == "not_found" and r.get("kept", False)
        and r.get("is_forced_retain", False)
    ]
    if forced_retain:
        lines.append("以下法规为出口该品类的必检项，系统检索及二次搜索均未找到可信来源，"
                      "按预设清单强制保留原始结果以避免漏检，来源可信度低，需在行动建议中单独提醒用户务必自行核实：")
        for r in forced_retain:
            lines.append(f"  - {truncate_title(r.get('original_name', '未知'))}（regulation_id: {r.get('regulation_id', '未知')}）")

    return "\n".join(lines) if lines else "（本次检索结果质量良好，无异常发现）"


# ══════════════════════════════════════════════
# 行动建议生成与后处理
# ══════════════════════════════════════════════

_ACTION_ITEM_LINE = re.compile(r"^\*\*\[.+?\]\*\*：")


def _name_matches(name: str, text: str) -> bool:
    """判断某条法规名称是否被行动建议正文提及（用于反推该行动项应标注的风险等级）。"""
    name_clean = (name or "").strip()
    if not name_clean:
        return False
    text_lower = text.lower()
    if name_clean.lower() in text_lower:
        return True
    # 全名匹配不上时，退化为关键 token（法规号/长度≥4的英文词）部分匹配，
    # 应对 LLM 复述法规名称时做了简化/意译的情况
    tokens = re.findall(r"[A-Za-z]{4,}|\d{4}/\d{3,4}", name_clean)
    return any(tok.lower() in text_lower for tok in tokens[:3])


def _collect_severity_name_sets(
    regulations: list[RegulationItem],
    reflect_log: list,
    active_groups: dict[str, list[RegulationItem]] | None = None,
) -> dict[str, list[str]]:
    """
    汇总四档风险等级各自涉及的法规名称，供 _postprocess_action_suggestions
    在 LLM 未打 [[reg:ID]] 标记时做模糊匹配兜底。四档互斥、优先级固定
    （与 ACTION_SEVERITY_SUFFIX 顺序一致）：
    missing_source > forced_retain > standard_interpretation > attention。

    active_groups 若传入（来自 categorize_active_regulations），forced_retain /
    standard_interpretation / attention 三档直接复用，不再重新过滤 regulations
    —— 与 assemble_report() 的分组口径强绑定，避免第三处独立判定条件。
    """
    _log = reflect_log or []

    if active_groups is None:
        active_regs = [r for r in regulations if r.get("status") in ("normal", "attention")]
        active_groups = categorize_active_regulations(active_regs)

    missing_source_names = [
        r.get("original_name", "") for r in _log
        if r.get("action") == "missing_placeholder"
    ]

    forced_retain_names = [
        r.get("name", "") for r in active_groups["forced_retain"]
    ] + [
        r.get("original_name", "") for r in _log
        if r.get("action") == "not_found" and r.get("kept", False) and r.get("is_forced_retain", False)
    ]

    standard_interpretation_names = [
        r.get("name", "") for r in active_groups["standard_interpretation"]
    ]

    attention_names = [
        r.get("name", "") for r in active_groups["normal_attention"]
    ] + [
        r.get("original_name", "") for r in _log
        if r.get("action") == "not_found" and r.get("kept", False) and not r.get("is_forced_retain", False)
    ]

    return {
        "missing_source": [n for n in missing_source_names if n],
        "forced_retain": [n for n in forced_retain_names if n],
        "standard_interpretation": [n for n in standard_interpretation_names if n],
        "attention": [n for n in attention_names if n],
    }


def _collect_severity_id_sets(
    regulations: list[RegulationItem],
    reflect_log: list,
    active_groups: dict[str, list[RegulationItem]] | None = None,
) -> dict[str, str]:
    """
    汇总 regulation_id -> 风险等级 的精确映射，是行动建议标注的主路径。

    按优先级从低到高依次赋值、后写覆盖前写，确保一个 id 若命中多档时
    最终落在最高优先级：
        attention < standard_interpretation < forced_retain < missing_source
    """
    _log = reflect_log or []
    id_severity: dict[str, str] = {}

    if active_groups is None:
        active_regs = [r for r in regulations if r.get("status") in ("normal", "attention")]
        active_groups = categorize_active_regulations(active_regs)

    # 优先级最低：attention（来源可信但存疑，且非强制保留、非标准释义来源）
    for r in active_groups["normal_attention"] + active_groups["standard_interpretation"]:
        rid = r.get("regulation_id")
        if rid:
            id_severity[rid] = "attention"
    for r in _log:
        rid = r.get("regulation_id")
        if rid and r.get("action") == "not_found" and r.get("kept", False) \
                and not r.get("is_forced_retain", False):
            id_severity[rid] = "attention"

    # standard_interpretation（覆盖同 id 的 attention）
    # 来源本身可信，只是"不是官方原文"，不应套用"建议人工核实"的存疑措辞——
    # 这正是问题7要拆开的"⚠️存疑" vs "📘类型不同但可信"
    for r in active_groups["standard_interpretation"]:
        rid = r.get("regulation_id")
        if rid:
            id_severity[rid] = "standard_interpretation"

    # 中优先级：forced_retain（覆盖同 id 的前两档）
    for r in active_groups["forced_retain"]:
        rid = r.get("regulation_id")
        if rid:
            id_severity[rid] = "forced_retain"
    for r in _log:
        rid = r.get("regulation_id")
        if rid and r.get("action") == "not_found" and r.get("kept", False) \
                and r.get("is_forced_retain", False):
            id_severity[rid] = "forced_retain"

    # 最高优先级：missing_source（覆盖前三档）
    for r in _log:
        rid = r.get("regulation_id")
        if rid and r.get("action") == "missing_placeholder":
            id_severity[rid] = "missing_source"

    return id_severity


def _postprocess_action_suggestions(
    raw_text: str,
    regulations: list[RegulationItem],
    reflect_log: list,
    was_truncated: bool = False,
) -> str:
    """
    行动建议统一后处理：

    1. 只保留符合「**[行动项]**：」格式的行，丢弃 LLM 可能违反 prompt 输出的
       游离前言/总结段落。
    2. 剥离 LLM 可能残留的旧式手写标注，避免和系统统一标注重复出现。
    3. 按 ACTION_SEVERITY_SUFFIX 定义的优先级，把每条建议引用到的法规
       反查风险等级，自动、统一地追加标注——是否出现、文案是什么完全由
       代码决定，不依赖 LLM 当次是否记得写。
    4. was_truncated=True 时（调用方探测到 finish_reason=="length"，且已经
       尝试过提高 max_tokens 重试仍未解决），最后一行保证是不完整的——
       直接整行丢弃，而不是依赖正则清理残留标记去"猜"哪部分是完整内容。
       这是 2026-07 截断 bug 的根治措施之一：generate_action_suggestions()
       里的预算爬升重试解决绝大多数情况，这里是兜底，双重保险。

    参数:
        was_truncated: 见上方说明 4。
    """
    if not raw_text or not raw_text.strip():
        return raw_text

    lines = raw_text.strip().splitlines()
    if was_truncated and lines:
        # 截断必然发生在生成的最后位置，只有最后一行（很可能是半截的）不可信，
        # 之前已完整生成的行不受影响，不需要整体丢弃重来
        print("   ⚠️ 行动建议：检测到截断，已丢弃最后一条可能不完整的建议")
        lines = lines[:-1]

    active_regs = [r for r in regulations if r.get("status") in ("normal", "attention")]
    active_groups = categorize_active_regulations(active_regs)
    id_severity = _collect_severity_id_sets(regulations, reflect_log, active_groups)
    name_sets = _collect_severity_name_sets(regulations, reflect_log, active_groups)

    kept_items = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if not _ACTION_ITEM_LINE.match(line):
            # 不符合行动项格式的游离文字，直接丢弃，不进入最终报告
            continue
        line = _LEGACY_SUFFIX_PATTERN.sub("", line).rstrip()

        # 主路径：提取 LLM 嵌入的精确 [[reg:ID]] 标记，按 id 精确反查风险等级
        tags = _REG_TAG_PATTERN.findall(line)
        line = _REG_TAG_PATTERN.sub("", line).rstrip()
        # 兜底：即便 was_truncated 探测失效（如 API 未如实上报 finish_reason），
        # 仍清理掉任何未闭合的 [[reg:... 残片，确保绝不把裸露的 [[ 输出给用户
        line = _DANGLING_TAG_PATTERN.sub("", line).rstrip()

        matched_suffix = ""
        if tags:
            hit_severities = {id_severity[t] for t in tags if t in id_severity}
            for severity_key, suffix_text in ACTION_SEVERITY_SUFFIX:
                if severity_key in hit_severities:
                    matched_suffix = suffix_text
                    break  # 命中最高优先级即停止，不叠加多个标注
        else:
            # 兜底路径：LLM 未按要求打标记时，退化为模糊名称匹配，
            # 避免因 LLM 偶尔漏加标记导致该条完全不标注（宁可误差，不可漏标）
            for severity_key, suffix_text in ACTION_SEVERITY_SUFFIX:
                names = name_sets.get(severity_key, [])
                if any(_name_matches(n, line) for n in names):
                    matched_suffix = suffix_text
                    break

        kept_items.append(f"{line}{matched_suffix}" if matched_suffix else line)

    if not kept_items:
        # 极端情况：LLM 输出完全不符合格式，保留原文本比返回空字符串更安全
        return raw_text.strip()

    return "\n\n".join(kept_items)


def generate_action_suggestions(
    regulations: list[RegulationItem],
    product_category: str,
    target_market: str,
    reflect_log: list | None = None,
) -> tuple[str, bool]:
    """
    两层结合生成行动建议（第四部分）：
        第一层（模板）：_build_report_findings() 从 reflect_log 提取确定性事实骨架
        第二层（LLM） ：将骨架注入 prompt，润色并生成针对性建议
    temperature=0.3：允许适度发挥行业经验，但不过度自由发挥。

    返回值变更（2026-07 指标收集接入）：
        原返回 str，现改为 tuple[str, bool]，第二项 was_truncated 标注本次
        LLM生成是否命中过 finish_reason=="length" 截断（即使最终通过预算
        爬升重试恢复了完整内容，只要中途出现过截断就记 True——用于
        node_report() 把这个信号写回 state["report_truncated"]，供
        metrics_collector.py 统计"报告截断出现次数"这个回归哨兵指标，
        不需要再靠人工肉眼扫 report.md 找未闭合的 markdown。
        fallback 分支（LLM 全部重试失败/异常）一律返回 was_truncated=False——
        这种情况不是"截断"，是"LLM不可用降级到模板"，两者是不同的故障类型，
        不应该混进同一个标志位，否则 metrics 里会把"LLM挂了"误判成"输出被截断"。

    可扩展方向：
        接入 certification_cost 字段，在建议中补充预算估算
    """
    reg_summary = "\n".join(
        f"- {'[仅供参考]' if item['status'] == 'attention' else '[有效]'} "
        f"{item['name']}（{item['authority']}）regulation_id={item.get('regulation_id', 'unknown')}"
        for item in regulations
    )

    report_findings = _build_report_findings(reflect_log or [])

    prompt = ACTION_PROMPT_TEMPLATE.format(
        product_category=product_category,
        target_market=target_market,
        regulation_summary=reg_summary,
        report_findings=report_findings,
    )

    # 显式声明调用参数，不依赖 llm_client 默认值：
    #   model="deepseek-v4-pro"          —— 生成类任务（组织建议、补充实操经验），
    #                                        保留推理能力更强的模型
    #   thinking=True, reasoning_effort="high" —— 3~5条行动建议需要综合多个异常
    #                                        发现做优先级排序，用思维链提升质量
    #   temperature=0.3                  —— 与函数设计意图一致，显式声明而非依赖
    #                                        默认值，防止未来默认参数调整时无声牵连
    #   timeout=90.0, retry_backoff=(5,15) —— thinking+high reasoning 的推理阶段
    #                                        本身可能耗时 30~90 秒，需要比 node_validate
    #                                        的快分类调用（15s）更长的超时和更强的退避
    #
    # max_tokens 预算爬升重试（2026-07 截断 bug 修复）：
    #   thinking 模式下 reasoning_content 和正文共用 max_tokens 预算，本次报告的
    #   真实故障就是 4096 在某次推理里被 reasoning 挤占，正文恰好在 [[reg:ID]]
    #   标记闭合前被截断——content 非空但不完整，此前的诊断逻辑只捕获"content
    #   为空"的截断，捕获不到这种"部分内容"截断，问题被悄悄吞掉，直接进了报告。
    #   现在通过 return_meta=True 拿到 finish_reason，命中 "length" 就判定为
    #   不可信结果，用更高的 max_tokens 重试，而不是把半截文本直接交给后处理。
    _ACTION_MAX_TOKENS_LADDER = (4096, 6144, 8192)
    system_prompt = (
        "你是跨境出口合规顾问，专注于消费电子产品认证流程。"
        "基于提供的法规清单生成行动建议，可补充认证周期等实操经验，"
        "但不得引用清单外的法规或编造具体数据。"
        "行动建议只能基于标注「[有效]」的法规条目，"
        "标注「[仅供参考]」的条目不得作为行动建议的依据，"
        "但可以在建议末尾单独用一句话提示用户关注。"
    )

    suggestions, finish_reason = "", None
    # ← 新增：记录本次生成过程中是否出现过截断，独立于最终 finish_reason——
    #   即使最后一次重试成功（finish_reason != "length"），只要爬升过程中
    #   任意一次命中过 "length"，就说明这次生成"曾经不可信"，这个事实本身
    #   值得被指标记录下来（哪怕最终靠重试兜底成功了）。
    ever_truncated = False
    try:
        for i, budget in enumerate(_ACTION_MAX_TOKENS_LADDER):
            suggestions, finish_reason = ask_regpilot(
                user_question=prompt,
                system_prompt=system_prompt,
                model="deepseek-v4-pro",
                thinking=True,
                reasoning_effort="high",
                temperature=0.3,
                max_tokens=budget,
                timeout=90.0,
                max_retries=2,
                retry_backoff=(5, 15),
                return_meta=True,
                call_tag="report_action_suggestions",
            )
            if finish_reason != "length":
                # 正常结束（或调用彻底失败返回空+None），不需要再往上爬升预算
                break
            ever_truncated = True
            is_last_rung = (i == len(_ACTION_MAX_TOKENS_LADDER) - 1)
            print(
                f"   ⚠️ 行动建议：max_tokens={budget} 时输出被截断（finish_reason=length），"
                + ("已达最高预算，改由后处理丢弃末行" if is_last_rung
                   else f"提高到 {_ACTION_MAX_TOKENS_LADDER[i + 1]} 重试...")
            )

        if suggestions and suggestions.strip():
            final_text = _postprocess_action_suggestions(
                suggestions.strip(), regulations, reflect_log,
                was_truncated=(finish_reason == "length"),
            )
            # 最终判断：只要过程中出现过截断（无论最后是否恢复），
            # 或者最后一次仍然是截断状态，都记为 True。
            return final_text, (ever_truncated or finish_reason == "length")
        print("   ⚠️ 行动建议：LLM 返回空内容，启用模板 fallback")
    except Exception as e:
        print(f"   ⚠️ 行动建议：LLM 调用异常（{e}），启用模板 fallback")

    # ── Fallback：LLM 不可用时根据实际数据生成模板建议 ──
    normal_items = [r for r in regulations if r["status"] == "normal"]
    attention_items = [r for r in regulations if r["status"] == "attention"]
    removed_items = [
        r for r in (reflect_log or [])
        if r.get("action") == "not_found" and not r.get("kept", False)
    ]

    fallback_lines = ["_（注：行动建议由模板生成，LLM 服务暂时不可用）_\n"]

    if normal_items:
        fallback_lines.append(
            f"**[优先认证]**：共检索到 {len(normal_items)} 条有效法规，"
            "建议按报告第二部分的法规清单逐项确认认证状态。"
        )
    if attention_items:
        names = "、".join(truncate_title(r["name"], 20) for r in attention_items[:3])
        suffix = "等" if len(attention_items) > 3 else ""
        attention_suffix = dict(ACTION_SEVERITY_SUFFIX)["attention"]
        fallback_lines.append(
            f"**[人工核实]**：{len(attention_items)} 条条目时效存疑，"
            f"建议通过官方渠道或认证机构确认后再使用：{names}{suffix}。{attention_suffix}"
        )
    if removed_items:
        names = "、".join(truncate_title(r["original_name"], 20) for r in removed_items[:3])
        suffix = "等" if len(removed_items) > 3 else ""
        fallback_lines.append(
            f"**[补充核查]**：{len(removed_items)} 条法规未检索到官方替代来源，"
            f"需人工通过官方网站补充确认：{names}{suffix}。"
        )

    fallback_lines.append(
        "**[持续监控]**：法规更新频繁，建议每 6 个月重新运行 RegPilot 检索，确认合规状态。"
    )

    # ← 改动：fallback 路径明确返回 was_truncated=False（详见函数docstring说明，
    #   这是"LLM不可用降级"而非"输出被截断"，两种故障类型不应共用同一标志位）
    return "\n\n".join(fallback_lines), False


# ══════════════════════════════════════════════
# 法规优先级参考（2026-08新增）
# ══════════════════════════════════════════════
# 展示 node_plan.py 用确定性加权公式（src/utils/priority_scoring.py）算出的
# priority_score / priority_note——替代此前 node_plan 内部一次独立LLM排序
# 调用（PLAN_PROMPT_TEMPLATE 任务2），该调用产出的 priority_analysis 从未
# 被本文件消费，属于已清理的技术债（详见《检索与规划架构技术文档》§2.4）。
# 现在 regulation_list 里每条已经带 priority_score/priority_note 且已按
# 分数降序排列，本函数只负责截断展示前 top_n 条，不重新排序、不引入LLM。

def render_priority_reference(regulation_list: list[dict] | None, top_n: int = 5) -> str:
    """
    渲染"法规优先级参考"小节。

    数据源说明（务必注意，避免与本文件其余渲染函数的数据源混淆）：
    这里读的是 node_plan.py 产出的原始法规配置字典列表（yaml条目 + 打分
    字段，如 id/name/status/priority_score/priority_note），不是
    render_regulation_section() 等函数消费的 RegulationItem（经过
    validate/reflect 之后的检索结果条目，字段集合完全不同）。两张表按
    regulation_id 存在对应关系，但不是同一份数据，不要在这里尝试拿
    RegulationItem 的字段（如 confidence/source_url）。

    向后兼容：regulation_list 为空、或其中条目不带 priority_score 字段
    （例如读取的是本次改动之前生成的旧 State 快照，或直接单独调用
    node_plan 做单元测试时跳过了打分步骤）时返回空字符串，调用方直接
    跳过该小节，不展示任何占位表格或报错。
    """
    if not regulation_list:
        return ""
    scored = [r for r in regulation_list if r.get("priority_score") is not None]
    if not scored:
        return ""

    lines = [
        "### 法规优先级参考（确定性打分，非最终结论）\n",
        "> 排序依据：法规强制性、生效紧迫度、市场层级、销售上下文四维加权，"
        "全程规则计算，不经 LLM 判断；权重为占位值，会随真实运行数据陆续校准。"
        "此排序仅供参考处理优先顺序，不改变下方第二部分任何条目的可信度分组。\n",
    ]
    for reg in scored[:top_n]:
        lines.append(
            f"- **{reg.get('name', '（未命名法规）')}**"
            f"（优先级分数={reg['priority_score']}）：{reg.get('priority_note', '')}"
        )
    return "\n".join(lines) + "\n"


# ══════════════════════════════════════════════
# 报告组装
# ══════════════════════════════════════════════

def assemble_report(
    market: str,
    category: str,
    regulations: list[RegulationItem],
    reflect_log: list,
    action_suggestions: str,
    generated_at: str,
    category_map: dict[str, str] | None = None,
    regulation_list: list[dict] | None = None,
    reflect_funnel: list | None = None,
    product_attributes: dict | None = None,  # ← 新增
    attribute_source: dict | None = None,  # ← 新增
    attribute_excluded_regulations: list[dict] | None = None,  # ← 新增（2026-07）
    # plan_metadata.attribute_excluded_regulations 透传：因产品属性不满足
    # applies_when 条件而未被主动检索的法规清单，与 attribute_summary_row
    # 是同一个"兜底透明化"设计的两个半面——前者说明"哪些属性是猜的"，
    # 这里说明"哪些法规因为这些属性判断被跳过了"。此前该字段只写入 State
    # 未被任何展示逻辑消费，违反"数据层产出的信号必须在展示层可见"原则，
    # 详见《过滤架构技术文档》§4 核心原则5。
    unmapped_user_context: str | None = None,                              # ← 新增（2026-08）
    disputed_threshold_excluded_regulations: list[dict] | None = None,      # ← 新增（2026-08）
    disputed_threshold_confirmed_regulations: list[dict] | None = None,     # ← 新增（2026-08）
    deep_dive_results: dict | None = None,  # ← 新增
) -> str:
    """
    将各部分内容组装为完整 Markdown 报告。
    结构固定，LLM 只生成行动建议部分，其余均为程序生成。
    """
    # ── 修改后 ──
    # 分组用的条目列表（渲染 section2 用，保留在本函数，不属于"统计数字"范畴）
    active_regs = [r for r in regulations if r.get("status") in ("normal", "attention")]
    expired_regs = [r for r in regulations if r.get("status") == "expired"]
    # 分组逻辑唯一来源：categorize_active_regulations()，与
    # build_report_summary_stats() 内部共享同一份判定条件，禁止在本文件
    # 任何位置重新手写 is_forced_retain / source_category 的组合判断
    _active_groups = categorize_active_regulations(active_regs)
    normal_regs = _active_groups["normal"]
    attention_regs = _active_groups["attention"]
    forced_retain_regs = _active_groups["forced_retain"]
    standard_interpretation_regs = _active_groups["standard_interpretation"]
    normal_attention_regs = _active_groups["normal_attention"]

    # 概览表全部数字统一从这里取，禁止在本函数任何其他位置再对 regulations/
    # reflect_log 做独立 count —— 这是问题5/6/7 的根本解法落地
    stats = build_report_summary_stats(regulations, reflect_log, deep_dive_results=deep_dive_results)  # ← 改动

    expired_count = stats["expired_count"]
    review_count = stats["review_count"]
    language_review_count = stats["language_review_count"]
    source_reliability_review_count = stats["source_reliability_review_count"]
    parse_failed_count = stats["parse_failed_count"]
    missing_source_count = stats["missing_source_count"]
    forced_retain_count = stats["forced_retain_count"]
    standard_interpretation_count = stats["standard_interpretation_count"]
    anchor_source_count = stats["anchor_source_count"]
    identity_protected_count = stats["identity_protected_count"]
    dynamic_list_reference_count = stats["dynamic_list_reference_count"]
    replaced_count = stats["replaced_count"]
    removed_no_replacement = stats["removed_no_replacement"]
    confidence_capped_count = stats["confidence_capped_count"]
    title_dedup_merged_count = stats["title_dedup_merged_count"]
    normal_count = stats["normal_count"]
    attention_count = stats["attention_count"]
    active_total = stats["active_total"]
    deep_dive_completed_count = stats["deep_dive_completed_count"]

    # 法规优先级参考小节（见 render_priority_reference() 文档字符串）——
    # 数据源是 regulation_list（node_plan 产出的原始配置字典+打分字段），
    # 与下方 section2 的数据源（RegulationItem）不是同一张表。
    priority_section = render_priority_reference(regulation_list)

    # ══════════════════════════════════════════════
    # section2 按优先级渲染四段
    # 顺序：✅正常 → 📘标准释义来源 → ⚠️建议核实 → 🔴强制保留
    # （越往下越需要用户警惕，符合报告"从可信到存疑"的阅读顺序）
    # ══════════════════════════════════════════════
    section2 = render_regulation_section(normal_regs, category_map, regulation_list,
                                         deep_dive_results=deep_dive_results)

    if standard_interpretation_regs:
        section2 += "\n\n### 📘 标准释义来源（非官方原文）\n\n"
        section2 += (
            "> IEC / UN 等国际标准原文为付费内容，搜索引擎无法索引其正文。"
            "以下条目来自权威检测认证机构（如 TÜV、CSA、Intertek 等）对该标准的解读，"
            "可用于确认标准编号、适用范围与现行版本信息，但**不能替代官方原文**，"
            "正式认证请通过 IEC Webstore / UNECE 官方渠道获取原文。\n\n"
        )
        section2 += render_regulation_section(standard_interpretation_regs, category_map, regulation_list,
                                              deep_dive_results=deep_dive_results)

    if normal_attention_regs:
        section2 += "\n\n### ⚠️ 建议核实条目\n\n"
        section2 += "> 以下条目来源可信，但存在时效或相关性风险，建议通过官方渠道确认后使用。\n\n"
        section2 += render_regulation_section(normal_attention_regs, category_map, regulation_list,
                                              deep_dive_results=deep_dive_results)

    if forced_retain_regs:
        section2 += "\n\n### 🔴 未找到可靠来源（核心法规强制保留占位）\n\n"
        section2 += (
            "> 以下条目为出口该品类的必检法规，系统检索及二次搜索均未找到可信来源，"
            "按预设清单强制保留原始检索结果以提醒用户不要漏检。**这类条目的来源本身可信度低，"
            "不代表已完成合规确认，请务必自行前往官方渠道核实。**\n\n"
        )
        section2 += render_regulation_section(forced_retain_regs, category_map, regulation_list,
                                              deep_dive_results=deep_dive_results)

    # 附录A：已过期法规（不进正文，仅供溯源）—— render_expired_appendix 早已实现，
    # 此前遗漏了调用与赋值，导致 f-string 里 appendix_section 未定义（NameError）
    appendix_section = render_expired_appendix(expired_regs)
    if appendix_section:
        appendix_section = f"\n---\n\n{appendix_section}\n"

    # ── 新增：属性透明展示（对应"兜底透明化"原则）──
    attribute_summary_row = ""
    if product_attributes:
        default_attrs = [k for k, v in (attribute_source or {}).items() if v == "category_default"]
        if default_attrs:
            defaults_desc = "、".join(f"{k}={product_attributes.get(k)}" for k in default_attrs)
            attribute_summary_row = (
                f"| 产品属性确认（未提及部分采用品类默认值，如与实际产品不符请重新描述） "
                f"| {defaults_desc} |\n"
            )

    # ── 新增：属性排除法规透明展示（同一原则的另一半，见函数签名注释）──
    # ← 修复4（2026-07 debug）：此前 excluded_desc 没有做数量截断，也没有
    # 像同一张表里其他行那样给出"共 N 条"计数——如果某个品类因为属性组合
    # 命中较多 applies_when 排除条件（比如未来扩展到耳机/门锁等品类，
    # 一次排除7、8条法规很正常），这一行会变得很长，破坏概览表的可读性，
    # 且和上面 attribute_summary_row 等其余行的"是，共 X 条"措辞风格不统一。
    # 现在对齐同一套截断规则：最多展示前5条名称，超出部分用"共 N 条"+"等"
    # 概括。
    attribute_excluded_summary_row = ""
    if attribute_excluded_regulations:
        excluded_desc = "、".join(r["name"] for r in attribute_excluded_regulations[:5])
        excluded_suffix = "等" if len(attribute_excluded_regulations) > 5 else ""
        attribute_excluded_summary_row = (
            f"| 根据产品属性判断可能不适用（未主动检索，如有疑问请人工确认） "
            f"| 共 {len(attribute_excluded_regulations)} 条：{excluded_desc}{excluded_suffix} |\n"
        )

    # 以下三段（2026-08新增）均镜像 attribute_excluded_summary_row 同一
    # 截断+计数模式，理由同上：避免品类扩展后条目变多时表格行失控变长，
    # 且与全表其余行"是，共 X 条"措辞风格保持一致。
    unmapped_context_row = ""
    if unmapped_user_context:
        unmapped_context_row = (
            f"| 用户提及但系统未据此判断的内容（仅供参考） | {unmapped_user_context} |\n"
        )

    disputed_threshold_excluded_row = ""
    if disputed_threshold_excluded_regulations:
        dt_excluded_desc = "、".join(r["name"] for r in disputed_threshold_excluded_regulations[:5])
        dt_excluded_suffix = "等" if len(disputed_threshold_excluded_regulations) > 5 else ""
        disputed_threshold_excluded_row = (
            f"| 根据用户提供的数值参数判断不适用（已排除） "
            f"| 共 {len(disputed_threshold_excluded_regulations)} 条："
            f"{dt_excluded_desc}{dt_excluded_suffix} |\n"
        )

    disputed_threshold_confirmed_row = ""
    if disputed_threshold_confirmed_regulations:
        dt_confirmed_desc = "、".join(r["name"] for r in disputed_threshold_confirmed_regulations[:5])
        dt_confirmed_suffix = "等" if len(disputed_threshold_confirmed_regulations) > 5 else ""
        disputed_threshold_confirmed_row = (
            f"| 根据用户提供的数值参数判断确定适用（已按正常法规展示，不再标注争议） "
            f"| 共 {len(disputed_threshold_confirmed_regulations)} 条："
            f"{dt_confirmed_desc}{dt_confirmed_suffix} |\n"
        )

    report = f"""# RegPilot 合规情报报告

---

## 第一部分：概览

| 项目 | 内容 |
|------|------|
| 目标市场 | {market} |
| 产品类别 | {category} |
| 报告生成时间 | {generated_at} |
| 正文法规条目数 | {active_total} 条 |
| 补全处理 | 替换更新：{replaced_count} 条 / 无替代移除：{removed_no_replacement} 条 |
| 数据质量 | ✅ 正常 {normal_count} 条 / ⚠️ 建议核实 {attention_count} 条 |
| 语言问题（官方来源非英文，需核实翻译） | {"是，共 " + str(language_review_count) + " 条" if language_review_count else "否"} |
| 来源可靠性提示（非官方渠道但被采信） | {"是，共 " + str(source_reliability_review_count) + " 条" if source_reliability_review_count else "否"} |
| 解析失败（LLM评估未成功，分数为兜底值） | {"是，共 " + str(parse_failed_count) + " 条" if parse_failed_count else "否"} |
| 规划核心法规未检索到官方来源 | {"是，共 " + str(missing_source_count) + " 条，已并入下方 🔴 强制保留分组，请勿直接采信" if missing_source_count else "否"} |
| 核心法规强制保留（来源可信度低） | {"是，共 " + str(forced_retain_count) + " 条，见下方 🔴 标记，请勿直接采信" if forced_retain_count else "否"} |
| 标准类核心法规（官方原文付费，来源为权威解读） | {"是，共 " + str(standard_interpretation_count) + " 条，见下方 📘 标记" if standard_interpretation_count else "否"} |
| 人工核实锚点确认（非实时检索） | {"是，共 " + str(anchor_source_count) + " 条，见下方 📌 标记" if anchor_source_count else "否"} |
| 动态数据源提示（内容持续更新，不适用时效判断） | {"是，共 " + str(dynamic_list_reference_count) + " 条，见下方 🔄 标记" if dynamic_list_reference_count else "否"} |
| 身份保护降级（核心法规relevance误判，已按人工核实上限封顶） | {"是，共 " + str(identity_protected_count) + " 条，见下方 🛡️ 标记" if identity_protected_count else "否"} |
| 分数封顶（语言壁垒/解析失败，展示分非加权公式真实产出） | {"是，共 " + str(confidence_capped_count) + " 条，见下方 ⏫ 标记" if confidence_capped_count else "否"} |
| 近似标题聚类合并（同域名标题变体，避免重复二次搜索） | {"是，共 " + str(title_dedup_merged_count) + " 条，详见第三部分「补全说明」🔗 标记" if title_dedup_merged_count else "否"} |
| 已完成深挖（测试项/流程/费用预估） | {deep_dive_completed_count} 条 |
{attribute_summary_row}{attribute_excluded_summary_row}{unmapped_context_row}{disputed_threshold_excluded_row}{disputed_threshold_confirmed_row}
---

## 第二部分：法规清单

{priority_section}
{section2}

---

## 第三部分：补全说明

{("### 处理过程漏斗\n\n" + render_funnel_table(reflect_funnel) + "\n\n### 明细\n\n") if reflect_funnel else ""}{render_reflect_log(reflect_log)}

---

## 第四部分：行动建议

{action_suggestions}
{appendix_section}
{DISCLAIMER.format(generated_at=generated_at)}"""

    return report


# ══════════════════════════════════════════════
# 数据质量兜底扫描
# ══════════════════════════════════════════════

def _warn_on_default_fallbacks(regulations: list[RegulationItem]) -> None:
    """
    报告生成前的轻量数据质量提示，不阻断流程。

    与 state.py 里 make_regulation_item() 的强制校验是互补关系：
    强制校验拦截"新写的构造调用忘传 authority"，这里兜底扫描"任何
    渠道（包括 regulation_item_from_dict 透传、历史数据）产出的
    authority 落到默认值"的情况，给出可观测性而非直接报错。
    """
    suspicious = [r for r in regulations if r.get("authority") == "未知机构"]
    if suspicious:
        names = "、".join(truncate_title(r.get("name", ""), 20) for r in suspicious[:3])
        suffix = "等" if len(suspicious) > 3 else ""
        print(
            f"   ⚠️  数据质量提示：{len(suspicious)} 条条目 authority 为默认兜底值"
            f"（{names}{suffix}），建议检查 node_validate.py 对应分支是否遗漏赋值"
        )


# ══════════════════════════════════════════════
# 节点主函数 (报告组装)
# ══════════════════════════════════════════════

def node_report(state: RegPilotState) -> RegPilotState:
    """
    报告生成节点主函数。
    读取：supplemented_regulations, reflect_log, target_market, product_category,
          regulation_category_map（来自 node_plan）
    写入：final_report
    """
    regulations = state.get("supplemented_regulations", [])
    reflect_log = state.get("reflect_log", []) or []
    reflect_funnel = state.get("reflect_funnel", []) or []
    market = state.get("target_market", "未知市场")
    category = state.get("product_category", "未知产品")
    generated_at = datetime.today().strftime("%Y-%m-%d %H:%M")
    category_map = state.get("regulation_category_map") or {}
    regulation_list = state.get("regulation_list") or []
    plan_metadata = state.get("plan_metadata") or {}  # ← 新增：取属性排除法规清单

    if not regulations:
        raise ValueError("❌ 报告节点：supplemented_regulations 为空，请检查前序节点是否正常运行")

    # ── 数据质量兜底扫描（不阻断流程，仅打印警告）──
    # 覆盖 make_regulation_item() 强制校验之外的路径：regulation_item_from_dict()
    # 透传场景、或历史遗留数据里可能已经存在的 authority="未知机构" 兜底值。
    # 出现即说明 node_validate.py（或更上游）某个分支遗漏了机构名赋值，
    # 报告本身仍会正常生成，但需要人工回查对应条目。
    _warn_on_default_fallbacks(regulations)

    print(f"⏳ 报告节点：开始生成「{market}」市场合规报告，共 {len(regulations)} 条法规...")
    if category_map:
        print(f"   使用 yaml 分类映射（{len(category_map)} 条），兜底关键词匹配保留")

    active_regs = [r for r in regulations if r.get("status") in ("normal", "attention")]

    print(f"   正在生成行动建议（LLM）...")
    action_suggestions, report_truncated = generate_action_suggestions(
        active_regs, category, market, reflect_log=reflect_log
    )

    deep_dive_results = state.get("deep_dive_results") or {}  # ← 新增

    report = assemble_report(
        market=market,
        category=category,
        regulations=regulations,
        reflect_log=reflect_log,
        action_suggestions=action_suggestions,
        generated_at=generated_at,
        category_map=category_map,
        regulation_list=regulation_list,
        reflect_funnel=reflect_funnel,
        product_attributes=state.get("product_attributes"),  # ← 新增
        attribute_source=state.get("attribute_source"),  # ← 新增
        attribute_excluded_regulations=plan_metadata.get("attribute_excluded_regulations"),  # ← 新增
        unmapped_user_context=state.get("unmapped_user_context"),  # ← 新增（2026-08）
        disputed_threshold_excluded_regulations=plan_metadata.get("disputed_threshold_excluded_regulations"),  # ← 新增（2026-08）
        disputed_threshold_confirmed_regulations=plan_metadata.get("disputed_threshold_confirmed_regulations"),  # ← 新增（2026-08）
        deep_dive_results=deep_dive_results,  # ← 新增
    )

    print(f"✅ 报告节点完成 — 报告共 {len(report)} 字符")

    return {
        **state,
        "final_report": report,
        "report_truncated": report_truncated,  # ← 新增，写回state供指标收集
    }