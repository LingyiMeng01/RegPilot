"""
检索节点 — node_retrieve.py
职责：接收 node_plan 输出的 search_keywords，调用 Tavily 搜索官方法规页面，
      将结果解析为结构化字段，存入 State 供后续节点使用。

可扩展方向：
  - 接入本地 PDF 知识库作为主检索层，Tavily 降级为兜底（零幻觉风险）
  - 支持并发搜索（asyncio），提升多关键词检索速度
  - 加入搜索结果缓存，避免重复调用 API（节省成本）
  - 按市场语言切换搜索语言参数（ja/ko/th 市场）
"""

import os
import re as _re
import time
from datetime import datetime
from tavily import TavilyClient
from dotenv import load_dotenv
from src.state import RegPilotState, make_raw_item
from src import config_loader as _config_loader  # 局部别名，避免污染顶层命名空间

load_dotenv()

# ── 本地语言域名白名单 ──
NON_ENGLISH_DOMAINS = {
    "tisi.go.th":       "th",
    "etda.or.th":       "th",
    "anatel.gov.br":    "pt",
    "inmetro.gov.br":   "pt",
    "saso.gov.sa":      "ar",
    "meti.go.jp":       "ja",
    "nite.go.jp":       "ja",
    "kats.go.kr":       "ko",
    "rra.go.kr":        "ko",
}

# ── 来源权威性等级兜底映射 ──
# 优先级低于 markets.yaml official_sources；
# 仅当域名不在当前市场/跨市场的 official_sources 里时才查此表。
# 主要用途：兜底识别 B 级第三方机构（TÜV/UL/SGS等），
# 以及 include_domains=None 全网搜索时意外出现的域名。
# 注意：iec.ch 此处标 A 级，是"市场级搜索时的兜底等级"（合理）；
#       跨市场搜索时会优先读 CROSS_MARKET.official_sources 的 tier: S，
#       两者不冲突，设计上是有意区分的。
#
# 唯一数据源是 markets.yaml，S/A/B三级全部动态加载，不再手工复制维护
# ——此前手工维护漏掉了 acma.gov.au / erac.gov.au / esma.gov.ae /
# saber.sa / meity.gov.in / etda.or.th / webstore.iec.ch / unece.org
# 共8个域名，就是"改了yaml、代码里那份没同步"的同一类bug。

AUTHORITY_LEVEL_MAP = _config_loader.get_authority_level_map()

# 以下4个域名不在 markets.yaml 任何市场的 official_sources 里
# （是额外认可的关联官方域名，非某市场主清单成员），保留手动维护。
AUTHORITY_LEVEL_MAP.update({
    "eess.iec.ch":  "A",  # IEC电气产品安全互认体系，已修正原归类错误
    "etsi.org":     "A",  # 欧洲电信标准协会
    "iata.org":     "A",  # 国际航空运输协会，锂电池运输规则发布方
    "jisc.go.jp":   "A",  # 日本工业标准调查会
    "bsigroup.com": "A",  # 英国标准协会(BSI)
    "iecee.org":    "A",  # 国际电工委员会CB体系
    "oehha.ca.gov": "S",  # 加州65号提案主管机构——注意：markets.yaml的US
                           # official_sources里目前没有这一条，建议你后续把它
                           # 正式补进yaml的US市场（而不是只留在这里兜底），
                           # 这样它才能被真正用作搜索的include_domains目标
})

# 等级对应的基础分（用于validate节点的来源权威性维度）← 新增
AUTHORITY_SCORE_MAP = {
    "S": 100,
    "A": 80,
    "B": 50,
    "U": 30,   # 新增：域名不在任何已知名单，但特征像检测认证机构，待人工确认
    "C": 0,    # C级：不可信来源
}

# ── "未知第三方，待人工确认"启发式识别 ──
# recognized_third_party 是静态枚举名单，永远会有覆盖不到的新机构。
# 命中这里的域名不直接判C级/expired，而是标U级，进 node_validate 后
# 走"attention"（人工核实），不是"这个域名一定权威"，只是"不该被
# 一棍子打死"。命中不了才是真正意义不明的野生域名，才判C级。
_THIRD_PARTY_HEURISTIC = _re.compile(
    r"(test|cert|lab|inspection|assur|verif|conformity|compliance|\bqc\b|\bqa\b)",
    _re.IGNORECASE,
)


# ── [PDF]/[DOC] 前缀剥离正则 ──
# 匹配 Tavily 标题开头的方括号文件类型标注，如 "[PDF] "、"[DOC] "
_BRACKET_PREFIX = _re.compile(r"^\[(?:PDF|DOC|DOCX|XLS|XLSX)\]\s*", _re.IGNORECASE)

# ── 欧委会内部文件元数据风格识别规则 ──
# 命中任意一条，说明标题是文件编号/日期元数据而非法规名称，应回退到 URL 路径提取
# 可扩展方向：按市场在此追加新格式
#   （如日本「令和X年X月X日」省令格式；韩国 고시 번호 格式）
_METADATA_PATTERNS = [
    _re.compile(r"\b(?:COM|SWD|SEC|JOIN)\s*\(\d{4}\)\s*\d+", _re.IGNORECASE),
    # 匹配：COM(2019) 166、SWD(2021) 100 final、SEC(2020) 88
    _re.compile(r"\b(?:Brussels|Strasbourg),\s*\d{1,2}[./]\d{1,2}[./]\d{4}", _re.IGNORECASE),
    # 匹配：Brussels, 9.4.2019 或 Brussels, 9/4/2019
]


def get_tavily_client() -> TavilyClient:
    api_key = os.getenv("TAVILY_API_KEY")
    if not api_key:
        raise ValueError("❌ 未找到 TAVILY_API_KEY，请检查 .env 文件")
    return TavilyClient(api_key=api_key)


def extract_domain(url: str) -> str:
    try:
        return url.split("//")[-1].split("/")[0]
    except Exception:
        return ""


def detect_language(domain: str) -> str:
    for non_en_domain, lang_code in NON_ENGLISH_DOMAINS.items():
        if non_en_domain in domain:
            return lang_code
    return "en"


def get_authority_level(domain: str) -> str:  # ← 新增函数
    """
    根据域名查询来源权威性等级（S/A/B/C）

    查找逻辑：遍历 AUTHORITY_LEVEL_MAP，用"包含"匹配而非精确匹配，
    以兼容子域名差异（如 ec.europa.eu 和 environment.ec.europa.eu 都应匹配）
    未命中则返回 C 级。
    """
    for known_domain, level in AUTHORITY_LEVEL_MAP.items():
        if known_domain in domain:
            return level
    return "C"


def _get_authority_level_for_domain(domain: str, official_sources: list) -> str:
    """
    按优先级查询域名权威等级：
      1. 先查当前市场（或跨市场）的 official_sources（markets.yaml 配置优先）
      2. 找不到再查全局 AUTHORITY_LEVEL_MAP（兜底）
      3. 都找不到返回 C 级

    这样 markets.yaml 里的 tier 区分（S/A）才有实际意义——
    它同时控制"进不进白名单"和"评多少分"，两个职责统一由一处配置决定。
    """
    # 第一优先：查当前传入的 official_sources（市场级或跨市场级配置）
    for source in (official_sources or []):
        src_domain = source.get("domain", "")
        if src_domain and src_domain in domain:
            return source.get("tier", "A")  # tier 字段直接就是 S/A，和等级字母一致

    # 兜底：查全局固定表（处理意料之外的域名，如 B 级第三方机构）
    return get_authority_level(domain)


def _extract_celex_from_url(url: str) -> str:
    """
    从 EUR-Lex URL 的查询参数中提取 CELEX 编号。

    EUR-Lex 有两种常见 URL 格式：
      1. 查询参数格式：...?uri=CELEX%3A32012L0019  → 解码后取 CELEX: 后面的部分
      2. 路径格式：    /eli/reg/2023/1542          → 此函数不处理，由 parse_celex 兜底

    返回 CELEX 编号字符串（如 "32012L0019"），找不到返回空字符串。
    """
    import urllib.parse
    try:
        qs = urllib.parse.urlparse(url).query
        params = urllib.parse.parse_qs(qs)
        for key in ("uri", "celex"):
            if key in params:
                val = params[key][0]
                if "CELEX:" in val:
                    return val.split("CELEX:")[-1].strip()
                if _re.match(r"[03]\d{4}[LRDC]\d+", val):
                    return val.strip()
    except Exception:
        pass
    return ""


def parse_celex(celex: str) -> str:
    """
    将 CELEX 编号解析为人类可读标题。

    CELEX 格式：第1位=文件类型（3=二级立法），第2-5位=年份，
               第6位=文件类型字母（L=指令/R=法规/D=决定），第7位起=序号

    例：32012L0019 → Directive 2012/19/EU
        32023R1542 → Regulation 2023/1542/EU
        32023R0988 → Regulation 2023/988/EU

    解析失败时原样返回 CELEX 编号（至少比 XML 文件名可读）。

    可扩展方向：
      - 接入 EUR-Lex REST API（/EURLex/rest/query），用 CELEX 号直接查完整标题（零歧义）
    """
    m = _re.match(r"[03](\d{4})([LRDC])0*(\d{1,5})", celex)
    if not m:
        return celex
    year, doc_type, number = m.group(1), m.group(2), m.group(3)
    type_word = {"L": "Directive", "R": "Regulation", "D": "Decision", "C": "Communication"}.get(doc_type, "Document")
    return f"{type_word} {year}/{int(number)}/EU"


def _extract_title_from_url(url: str) -> str:
    """
    从 URL 路径提取可读标题（通用兜底函数，适用于所有市场）。

    逻辑：取路径最后一段，去掉扩展名，连字符/下划线替换为空格。
    若最后一段太短（≤4字符，如 "en"、"eng"），往前多取一段拼接。

    例：/topics/waste-and-recycling/batteries_en → "batteries en"
        /eli/reg/2023/1542                       → "1542"（配合 parse_celex 效果更好）
    """
    try:
        path = url.split("?")[0].split("#")[0]
        segments = [s for s in path.rstrip("/").split("/") if s]
        if not segments:
            return url
        last = segments[-1]
        last_clean = last.rsplit(".", 1)[0] if "." in last else last
        readable = last_clean.replace("-", " ").replace("_", " ").strip()
        if len(readable) <= 4 and len(segments) >= 2:
            second_last = segments[-2].replace("-", " ").replace("_", " ").strip()
            readable = f"{second_last} / {readable}"
        return readable if readable else url
    except Exception:
        return url


def clean_title(raw_title: str, url: str) -> str:
    """
    清洗 Tavily 返回的原始标题，处理四种噪音情况：

      1. 空标题或纯空白：→ 路径提取兜底
      2. XML/PDF/HTML 文件名（含扩展名且无空格，如 "L_2012197EN.01003801.xml"）：
           - EUR-Lex URL：优先从查询参数提取 CELEX 编号并解析为可读标题
                          例：Directive 2012/19/EU
           - 其他市场 URL：用路径提取兜底
           # 未来扩展：在 elif 里按域名加各市场专用解析分支
      3. [PDF]/[DOC] 前缀标题（外表是正常句子，但可能藏着元数据）：
           - 先剥离方括号前缀
           - 剩余内容命中元数据模式（COM(年份)/Brussels,日期 等）→ 路径提取兜底
           - 剩余内容有意义（如 "A Notification under Article 12..."）→ 返回剥离后正文
      4. 正常标题：→ 原样返回（strip 去除首尾空白）

    此函数只改 name 字段，不影响 source_url、authority_score 等其他字段。
    """
    # ── 情况1：空标题 ──
    if not raw_title or not raw_title.strip():
        return _extract_title_from_url(url)

    # ── 情况2：纯文件名（有扩展名、无空格）──
    if "." in raw_title and " " not in raw_title:
        ext = raw_title.rsplit(".", 1)[-1].lower()
        if ext in ("xml", "pdf", "html", "htm", "json", "xhtml"):
            if "eur-lex.europa.eu" in url:
                celex = _extract_celex_from_url(url)
                if celex:
                    return parse_celex(celex)
            # elif "regulations.gov" in url:    # 未来：美国 FCC/CPSC
            # elif "meti.go.jp" in url:         # 未来：日本 METI
            return _extract_title_from_url(url)

    # ── 情况3：[PDF]/[DOC] 前缀标题 ──
    stripped = _BRACKET_PREFIX.sub("", raw_title).strip()
    if stripped != raw_title.strip():
        # 命中前缀：判断剩余内容是否为元数据风格
        if any(p.search(stripped) for p in _METADATA_PATTERNS):
            # 元数据风格（COM(2019) 166 final / Brussels, 9.4.2019 等）→ 回退路径提取
            return _extract_title_from_url(url)
        # 剩余内容有意义 → 返回去掉前缀后的正文
        return stripped

    # ── 情况4：正常标题 ──
    return raw_title.strip()


def _build_anchor_item(regulation_id: str, anchor: dict, keyword: str) -> dict:
    """
    根据 known_url_anchors 里人工核实过的条目，直接构造一条 RawRegulationItem，
    不发起任何网络请求——这是"静态确定性数据优先于检索猜测"原则在检索节点的落地。

    字段取值说明：
      is_official=True, authority_level="S", authority_score=100：
        这条数据是人工验证过的官方页面，给最高置信度，不需要 node_validate
        再用 authority_score 去猜权威性。
      source_category：默认 "official_source"（区别于轨道B的 standard_interpretation，
        锚点表收录的必须是官方域名下的页面，语义上就是"官方原文/目录"）。
        anchor 自身可显式覆盖为其他值（如 "dynamic_list_reference"，2026-07新增），
        用于REACH SVHC候选清单这类"官方域名但内容是动态更新列表、不是固定法规
        原文"的场景——下游 node_identify 的身份分桶按 source_category 区分，
        覆盖后不会和同一 regulation_id 下的其他锚点（如REACH条例本体）互相
        去重掉，两条都能独立进入报告。
      snippet 直接用 note 字段：篇幅短，但足以让 score_relevance 的LLM
        判断出"这是官方标准目录页"而不会误判无关，同时诚实展示这不是长文摘要。
    """
    today = datetime.today().strftime("%Y-%m-%d")
    return make_raw_item(
        name=anchor.get("title", regulation_id),
        source_url=anchor["url"],
        domain=extract_domain(anchor["url"]),
        snippet=f"{anchor.get('note', '')}（人工核实锚点，最后验证日期：{anchor.get('verified_date', '未知')}）",
        retrieved_date=today,
        published_date=anchor.get("verified_date"),
        is_official=True,
        keyword_used=keyword,
        content_language="en",
        needs_human_review=False,
        authority_level="S",
        authority_score=100,
        regulation_id=regulation_id,
        source_category=anchor.get("source_category") or "official_source",
        is_anchor_source=True,
    )


def check_title_prefilter(name: str, snippet: str, product_keywords: list) -> bool:
    """
    标题前置粗筛（Problem 4 成本优化，非相关性裁决）。

    判断标题+摘要前200字符是否包含品类关键词（如"power bank"/"充电宝"），
    仅用于 node_validate.score_relevance() 决定是否值得为该结果调用一次LLM，
    不做任何丢弃动作，也不影响 regulation_id / 最终 normal/attention/expired 判定
    ——那两件事分别由 node_identify 和 node_validate 的硬规则独立负责。

    未配置该品类关键词（product_keywords 为空，如新品类尚未在 markets.yaml
    的 PRODUCT_KEYWORDS 里登记）时返回 True（保守：未知情况下不跳过LLM），
    理由见 config_loader.get_product_keywords() 的文档说明。

    详见《RegPilot 过滤架构设计文档》v1.0 第4节。
    """
    if not product_keywords:
        return True
    haystack = f"{name} {snippet[:200]}".lower()
    return any(kw in haystack for kw in product_keywords)


def search_one_keyword(
    client: TavilyClient,
    keyword: str,
    official_sources: list,
    include_domains: list = None,           # ← 新增参数
    keyword_regulation_map: dict = None,    # ← 新增：身份解析重构，keyword → regulation_id
    max_results: int = 5,                   # ← 新增参数
    is_purchasable_standard: bool = False,  # ← 新增参数
    product_keywords: list = None,          # ← 新增参数：Problem 4 标题前置粗筛用品类关键词
) -> list:
    """
    对单个关键词执行 Tavily 搜索，返回解析后的结构化结果列表

    参数：
        client          : Tavily 客户端
        keyword         : 搜索关键词
        official_sources: 该市场的官方来源配置（来自 plan_metadata）
        include_domains : 传给 Tavily 的域名白名单（API层面限制）← 新增说明
                          如果为空，Tavily 会搜索全网，容易返回非官方内容
        keyword_regulation_map: 专项搜索词 → regulation_id 映射（来自 node_plan）← 新增说明
                          若 keyword 命中此映射，说明这是专为某条法规生成的搜索词，
                          该词搜出的结果【中域名命中官方来源的那些】直接打上对应
                          regulation_id（高置信度，不需要再猜）；域名未命中官方来源的
                          结果不再无差别打标，留给 node_identify 的正则兜底/未识别环节处理
                          （2026-07-03 修复：见下方"源头标签资格校验"说明）
                          未命中 keyword_regulation_map（通常是 seed_queries 通用词）
                          则 regulation_id 一律留空，交给 node_identify 处理
        max_results     : 本次搜索请求的结果条数上限，由调用方按关键词类型
                          （专项词/seed通用词/跨市场标准）传入不同值，
                          详见 config_loader.get_search_max_results()
        is_purchasable_standard: 该关键词是否属于"付费标准类"法规（IEC 62133-2 / UN 38.3 等，
                                 正文有付费墙，搜索引擎索引不到官方原文，只能索引到权威检测机构的解读文章）。
                                 由 node_retrieve主循环按 kw_regulation_id 是否命中
                                 purchasable_standard_ids 传入
        product_keywords: 品类关键词列表（来自 config_loader.get_product_keywords()），
                                 供 check_title_prefilter() 判断标题/摘要是否含品类信号。
                                 仅影响 title_prefilter_passed 字段，不影响身份/相关性判定。
    返回：
        list of dict，每条包含 RawRegulationItem 所需的全部字段
        （新增 source_category 字段，见下方组装说明）
    """
    official_domains = [s["domain"] for s in official_sources] if official_sources else []
    keyword_regulation_map = keyword_regulation_map or {}
    kw_regulation_id = keyword_regulation_map.get(keyword)   # ← 关键词命中的候选身份标签，
                                                             #   是否真正打到某一条结果身上，
                                                             #   还要看该条结果是否 is_official

    # ── 加入 retry 机制，最多尝试 3 次，间隔递增 ──
    # 原因：Tavily 在冷启动时 TCP 握手有概率被服务端重置（ConnectionResetError），
    # 重试 1~2 次后连接稳定，成功率接近 100%。
    max_attempts = 3
    response = None
    for attempt in range(1, max_attempts + 1):
        try:
            response = client.search(
                query=keyword,
                search_depth="advanced",
                max_results=max_results,   # ← 改这里，不再硬编码5
                include_answer=False,
                # ── 关键改动：在 API 层面限制只返回白名单域名的结果 ──  ← 新增
                # 比在 keyword 里写 site: 更可靠，因为 site: 有时会被搜索引擎忽略
                # include_domains=None 时 Tavily 搜索全网（兜底行为）
                include_domains=include_domains if include_domains else None,
            )
            break   # 成功就跳出循环
        except Exception as e:
            if attempt < max_attempts:
                wait = attempt * 2   # 第1次失败等2秒，第2次失败等4秒
                print(f"   ⚠️  第{attempt}次搜索失败，{wait}秒后重试：{e}")
                time.sleep(wait)
            else:
                print(f"   ⚠️  关键词搜索失败（已重试{max_attempts}次）：{e}")
                return []

    if response is None:
        return []

    results = []
    for item in response.get("results", []):
        url    = item.get("url", "")
        domain = extract_domain(url)
        lang   = detect_language(domain)

        is_official         = any(od in url for od in official_domains)
        authority_level     = _get_authority_level_for_domain(domain, official_sources)
        authority_score     = AUTHORITY_SCORE_MAP[authority_level]  # ← 新增

        # ── 源头标签资格校验（2026-07-03 修复 + 2026-07-04 扩展）──
        # 根因：kw_regulation_id 是"这个关键词属于哪部法规"，不是"这条结果属于哪部法规"，
        # 专项词搜出的结果里经常混入弱相关噪音，不能无差别打标。
        #
        # 资格校验分两条路径：
        #   路径①（原有逻辑）：is_official=True → 域名命中官方白名单，高置信度打标，
        #                       适用绝大多数普通法规。
        #   路径②（2026-07-04 新增）：is_purchasable_standard=True 且该条结果是 B 级
        #                       （识别名单里的权威检测机构，如TÜV/CSA/Intertek）→ 同样
        #                       允许打标，但标记为 standard_interpretation（非官方原文）。
        #                       原因：IEC/UN 这类标准正文本身有付费墙，官方域名
        #                       （webstore.iec.ch/unece.org）搜不到可索引内容是预期内
        #                       的常态，此时 B 级检测机构的解读文章是能拿到的最佳结果，
        #                       不该被当成"噪音"清空标签，否则该法规会从源头就无法
        #                       被追踪，最终触发 node_reflect 的"全程0结果占位"兜底
        #                       （run.log 里 IEC_62133_2 / UN_38_3 0结果的直接根因）。
        # 两条路径都不满足 → regulation_id 和 source_category 都留空，交给
        # node_identify 的正则兜底/未识别环节按内容重新判断。
        if is_official:
            item_regulation_id = kw_regulation_id
            source_category = "official_source"
        elif is_purchasable_standard and authority_level == "B":
            item_regulation_id = kw_regulation_id
            source_category = "standard_interpretation"
        else:
            item_regulation_id = None
            source_category = None

            # ── Tavily include_domains 实际生效性硬校验（修正版）──
            # Tavily文档承诺 include_domains 是硬过滤，但实测在指定域名内容稀疏时
            # （如IEC/ISO/UNECE多为付费墙，可索引内容很少）仍可能返回白名单外域名
            # （2026-07-01 UN 38.3 / EN 62133-2 报告案例：混入 intertek.com / iteh.ai）。
            # 不信任API承诺，代码层强制校验：结果域名不在本次实际传入的
            # include_domains里，需要进一步判断，而不是无脑打C级——
            # 否则会把 recognized_third_party 里正经的B级机构也一起误杀
            # （它们按设计本就不会出现在 include_domains 里）。
            if include_domains and not any(d in domain for d in include_domains):
                if authority_level in ("S", "A", "B"):
                    pass  # 已被 official_sources 或 AUTHORITY_LEVEL_MAP 正式识别，不误伤
                elif _THIRD_PARTY_HEURISTIC.search(domain):
                    authority_level = "U"
                    authority_score = AUTHORITY_SCORE_MAP["U"]
                else:
                    # 真正意义不明的野生域名 → C级，交给node_validate硬规则拦截
                    authority_level = "C"
                    authority_score = AUTHORITY_SCORE_MAP["C"]
                    # ← 新增：降级为C级的同时必须收回身份标签。否则会出现自相矛盾的
                    # 数据状态——"这条结果不可信(C级)"却又"标注着它属于某条核心法规"，
                    # 会被 node_reflect 当成该法规的有效候选，把不可信内容带进报告。
                    item_regulation_id = None
                    source_category = None

        # ── needs_human_review 判断（问题8修复，2026-07-05）──
        # 原逻辑 needs_human_review = lang != "en" and is_official 存在两个缺陷：
        #   1. 判断时机过早：写在 authority_level/item_regulation_id 资格校验与降级
        #      逻辑（上方 if/elif/else 块）之前，用的是"半成品"状态，后续任何降级
        #      （如 include_domains 硬校验把 authority_level 打回 C 级）都不会反映
        #      到这个标记上。
        #   2. 覆盖面过窄：detect_language() 是纯域名查表（NON_ENGLISH_DOMAINS），
        #      不做真实内容语言检测，命中率趋近于0——这就是 run.log 里
        #      "需人工核实：0条" 从未变化过的直接原因，是个事实上的死字段。
        # 修复为两路信号取或，且都基于本行之前已经计算完毕的最终值：
        #   路径①（保留原信号）：官方域名但页面语言非英文 → 人工确认翻译准确性。
        #   路径②（新增）：非官方域名、权威性等级为 B/U（中等可信度的第三方/
        #      检测机构来源），但仍然被打上了 regulation_id（即会被下游节点采信、
        #      写入最终报告）——这类"来源不够硬但被实际使用"的条目是真正需要
        #      人工核实的高风险条目。C级不在此列，因为C级会被 node_validate的
        #      硬规则直接拦截，不会进入最终报告，无需在检索阶段重复标记。
        needs_human_review = (
            (lang != "en" and is_official)
            or (
                not is_official
                and authority_level in ("B", "U")
                and item_regulation_id is not None
            )
        )

        cleaned_name = clean_title(item.get("title", ""), item.get("url", ""))
        cleaned_snippet = item.get("content", "")[:500]

        results.append(make_raw_item(
            name=cleaned_name,
            source_url=url,
            domain=domain,
            snippet=cleaned_snippet,
            retrieved_date=datetime.today().strftime("%Y-%m-%d"),
            published_date=item.get("published_date", None),
            is_official=is_official,
            keyword_used=keyword,
            content_language=lang,
            needs_human_review=needs_human_review,
            authority_level=authority_level,
            authority_score=authority_score,
            # regulation_id 只有满足资格校验（is_official，或付费标准+B级解读来源）才透传，
            # 否则留空交给 node_identify 处理，见上方"源头标签资格校验"说明
            regulation_id=item_regulation_id,
            source_category=source_category,
            is_anchor_source=False,  # 实时检索结果，非锚点表数据
            # ← 新增（Problem 4 成本优化）：标题前置粗筛，仅决定是否值得为该结果调用
            # node_validate 的语义相关性LLM评分，不参与身份/最终状态判定。
            title_prefilter_passed=check_title_prefilter(
                cleaned_name, cleaned_snippet, product_keywords
            ),
        ))

    return results


# ── 法规号识别规则表 ──
#
# 和上面 AUTHORITY_LEVEL_MAP / 下面 deduplicate() 用的是同一套设计哲学：
# 一张规则表，每加一个新市场的格式，只需要在这里加一行，不用改函数逻辑本身。
#
# 2026-07-08 新增：欧盟官方公报（Official Journal）自身流水编号的排除模式。
# 2023年起 OJ 改用连续序号发布格式，如 "OJ L, 2023/90192"，格式与法规编号
# （"年份/编号"）完全相同，但语义完全不同——它是公报文档本身的流水号，
# 不是被引用/勘误法规的编号。集中定义在这里（而不是散落在各处正则里），
# 便于以后如果发现其他"格式相同但语义不同"的噪音模式时按同一模式扩展。
_OJ_REFERENCE_PATTERN = _re.compile(r"\bOJ\s+[LC],?\s*20\d{2}/\d{1,6}\b", _re.IGNORECASE)

# 每条规则三元组：(法域标签, 正则, 归一化函数)
#
# 2026-08-08 顺序修复（发现于补齐 extract_regulation_number() 回归测试
# 过程中，此前完全没有测试覆盖，是历史遗留的静默bug，不是本次新引入的
# 问题）：SA_SASO / IN_IS / ABNT_NBR 三条规则原先排在通用 IEC 规则之后。
# pattern.search() 是对整段文本做子串搜索，不要求"从头匹配整个标准名"，
# 而外层循环按规则表顺序尝试、命中第一条就返回——导致像
# "SASO IEC 62133"/"IS/IEC 62133"/"ABNT NBR IEC 62133" 这类"某国标准采纳
# 了某个IEC编号"的复合格式，会被排在前面的通用 IEC 规则提前当成子串
# "IEC 62133" 匹配掉，归一化为 IEC-62133，永远轮不到后面更具体的
# SASO_/IS_/ABNT_ 规则——这与三条规则各自的行内注释描述的设计意图
# （如"IS/IEC 62133 和 IEC 62133 归一化结果不同，不会误并，因为在印度
# BIS语境下是独立引用"）完全相反，实际运行时会把这些市场专属标准引用
# 误并进全球通用 IEC 条目，可能导致市场专属合规要求被静默吞并。
# 修复方式：把这三条"更具体的复合格式"规则挪到通用 IEC 规则之前——
# 更具体的格式应该优先于更宽泛的格式，这是规则表顺序设计的通用原则，
# 不是这三条规则独有的特例，未来新增"某国标准引用IEC/ISO编号"这类
# 复合格式规则时同样要放在对应通用规则之前。
REGULATION_NUMBER_RULES = [
    (
        "EU_CELEX",
        _re.compile(r"\b\d(\d{4})([RLD])0*(\d{1,5})\b"),
        lambda m: f"{m.group(1)}/{m.group(3)}",
        # 02023R1542 → 2023/1542，与 EU_UK_SLASH 归一化结果一致，去重时能合并
    ),
    (
        "EU_UK_SLASH",
        _re.compile(r"\b(20\d{2})/(\d{1,6})\b"),
        lambda m: f"{m.group(1)}/{m.group(2)}",
    ),
    (
        "EC_NUMBER_YEAR",
        # 欧盟部分旧式条例编号是"编号在前、年份在后"，与 EU_UK_SLASH（年份在前）顺序相反，
        # 例：REACH (EC) No 1907/2006、EC No 1223/2009。
        # 若不单独处理，这类法规的编号永远无法被 extract_regulation_number 提取到，
        # 导致 _build_known_regulation_number_map 里没有它的条目——
        # 不是"识别错"，而是从源头上就没有可匹配的 key。
        _re.compile(r"\b(?:\(EC\)\s*)?No\.?\s*(\d{1,4})/(\d{4})\b", _re.IGNORECASE),
        lambda m: f"{m.group(2)}/{m.group(1)}",
        # No 1907/2006 → "2006/1907"（年份放前面，与其他规则的 key 格式统一）
    ),
    (
        "US_CFR",
        _re.compile(r"\b(\d{1,2})\s*C\.?F\.?R\.?\s*(?:Part\s*)?(\d{1,4})\b", _re.IGNORECASE),
        lambda m: f"US-{m.group(1)}CFR{m.group(2)}",
    ),
    (
        "BR_NUMERO_ANO",
        _re.compile(r"\bn[º°o]\.?\s*(\d{1,5})/(\d{4})\b", _re.IGNORECASE),
        lambda m: f"BR-{m.group(2)}/{m.group(1)}",
    ),
    (
        "SA_SASO",
        # 2026-07-10：挪到通用 IEC 规则之前，见本表头部说明
        _re.compile(r"\bSASO\s+(?:IEC\s+)?(\d{3,5})\b", _re.IGNORECASE),
        lambda m: f"SASO-{m.group(1)}",
        # SASO 2162 / SASO IEC 62133 → SASO-2162 / SASO-62133
    ),
    (
        "IN_IS",
        # 2026-07-10：挪到通用 IEC 规则之前，见本表头部说明
        _re.compile(r"\bIS(?:/IEC)?\s?(\d{4,5})\b", _re.IGNORECASE),
        lambda m: f"IS-{m.group(1)}",
        # IS 16046 / IS/IEC 62133 → IS-16046 / IS-62133
        # 注意：IS/IEC 62133 和 IEC 62133 归一化结果不同（IS-62133 vs IEC-62133），
        # 不会误并——这两个虽内容相近但在印度BIS语境下是独立引用，保持区分是对的
    ),
    (
        "ABNT_NBR",
        # 2026-07-10：挪到通用 IEC 规则之前，见本表头部说明
        _re.compile(r"\bABNT\s+NBR\s+(?:IEC\s+)?(\d{3,5})\b", _re.IGNORECASE),
        lambda m: f"ABNT-{m.group(1)}",
        # ABNT NBR IEC 62133 → ABNT-62133
    ),
    (
        "IEC",
        _re.compile(r"\bIEC\s?(\d{4,5})(?:[-–](\d+))?\b", _re.IGNORECASE),
        lambda m: f"IEC-{m.group(1)}" + (f"-{m.group(2)}" if m.group(2) else ""),
        # IEC 62133-2 → IEC-62133-2；IEC 62133 → IEC-62133
        # 注意：IEC 62133 和 IEC 62133-2 归一化后不同，不会被误并——这是正确的，
        # 因为 -1（便携式）和 -2（固定式）是两个独立标准
    ),
    (
        "ISO",
        _re.compile(r"\bISO\s?(\d{4,5})(?:[-–](\d+))?\b", _re.IGNORECASE),
        lambda m: f"ISO-{m.group(1)}" + (f"-{m.group(2)}" if m.group(2) else ""),
    ),
    (
        "JP_JIS",
        _re.compile(r"\bJIS\s+([A-Z])\s?(\d{4,5})\b", _re.IGNORECASE),
        lambda m: f"JIS-{m.group(1).upper()}{m.group(2)}",
        # JIS C 8712 / JIS C8712 → JIS-C8712
    ),
    (
        "KR_KS",
        _re.compile(r"\bKS\s+([A-Z])\s?(\d{4,5})\b", _re.IGNORECASE),
        lambda m: f"KS-{m.group(1).upper()}{m.group(2)}",
        # KS C 8513 → KS-C8513
    ),
    (
        "AU_AS_NZS",
        _re.compile(r"\bAS(?:/NZS)?\s?(\d{4,5})(?:[:\s]\d{4})?\b", _re.IGNORECASE),
        lambda m: f"AS-{m.group(1)}",
        # AS/NZS 4268 / AS 62133 → AS-4268 / AS-62133
        # 年份部分（如 AS/NZS 4268:2012）被忽略，去重时只看标准号
    ),
    (
        "TH_TIS",
        _re.compile(r"\bTIS\s?(\d{3,5})\b", _re.IGNORECASE),
        lambda m: f"TIS-{m.group(1)}",
        # TIS 2217 → TIS-2217
    ),
]


def extract_regulation_number(text: str) -> str | None:
    """
    从标题或 URL 中提取法规号，返回归一化后的 key

    支持格式（按优先级从上到下尝试，命中第一条就返回，不继续往下试）：

      EU_CELEX     EUR-Lex 编号，如 "32023R0988"（原始版）、
                   "02023R0988"（合并/consolidated版，前缀数字不同）
                   → 归一化为 "2023/988"
      EU_UK_SLASH  欧盟/英国常见斜杠格式，如 "2023/988"、英国SI "2021/1417"
                   → 归一化为 "2023/988"（与 EU_CELEX 共用同一 key 空间，可互相去重）
      US_CFR       美国联邦法规，如 "47 CFR Part 15"（FCC）、"16 CFR Part 1500"（CPSC）
                   → 归一化为 "US-47CFR15"
      BR_NUMERO_ANO 巴西「编号/年份」格式（注意顺序与欧盟相反），
                   如 "Resolução nº 242/2000" → 归一化为 "BR-2000/242"

    关键设计：EU_CELEX 和 EU_UK_SLASH 归一化到同一种 key 格式（"年份/编号"），
      这样同一部法规不管是用 CELEX 编号写的，还是用斜杠格式写的，
      去重时都能被识别为同一部法规——这正是
      "标题里是02023R0988-20260529，URL里是/eli/reg/2023/988，
       两条都进了报告"这个 bug 的根因修复。

    已知未覆盖（V2 待加，找不到匹配会返回 None，不参与去重，不会误并）：
      - 日本省令编号（如"令和5年経済産業省令第15号"）—— 没有数字化的统一格式
      - 韩国고시编号 —— 同上
      - 澳大利亚 Act 编号 —— 通常只有年份没有序号，无法唯一识别
      - 沙特 SASO 标准编号 —— 编号格式因标准类型差异较大，暂不通用
      这些市场目前"重复的不同版本链接"无法自动识别，需要人工核对报告。

    历史版本：旧版只支持 EU_UK_SLASH 一种格式（\\b(20\\d{2}/\\d{1,6})\\b），
      已升级为规则表，方便后续按市场继续加新格式（每加一种市场只需加一条规则）。

    2026-07-08 修复（corrigendum 标题去重失效，法规号"2023/90192"误判）：
      2023年起欧盟官方公报（Official Journal）改用连续流水编号发布格式，
      如 "OJ L, 2023/90192"——这是公报文档本身的流水号，与它勘误/引用的
      法规编号（如 Regulation (EU) 2023/988）毫无关系，但格式恰好也是
      "年份/数字"，与 EU_UK_SLASH 规则的匹配模式完全一样。
      corrigendum（勘误公告）标题里往往同时出现这两个"年份/数字"串，
      而 pattern.search() 取最左匹配，一旦 OJ 流水号在标题里排在法规号
      前面，就会被误当成法规号提取，导致同一部法规的正文条目和勘误条目
      各自算出不同的 regulation_id，去重（node_identify 第2层 /
      dedupe_by_identity 的 fallback 提取）都无法把它们识别为同一部法规。
      修复：套用规则表之前，先把明确带 "OJ L," / "OJ C," 前缀的公报流水号
      从文本中剔除——这是剔除噪音而不是新增一条猜测规则，不影响不含
      OJ 引用的正常标题，也不需要改动 REGULATION_NUMBER_RULES 本身。
    """
    text = _OJ_REFERENCE_PATTERN.sub("", text)
    for _label, pattern, normalize in REGULATION_NUMBER_RULES:
        match = pattern.search(text)
        if match:
            return normalize(match)
    return None


def deduplicate(results: list) -> list:
    """
    URL 精确匹配去重：同一个 URL 只保留第一条，
    处理 Tavily 多关键词重复返回同一页面的情况。

    合并重构说明（2026-06-30）：
      原本这里还有「第二轮：法规号去重」，用于合并 EUR-Lex 同一法规的多个
      URL 格式（/eli/reg/2023/988/oj、/eli/reg/2023/988/2026-05-29 等）。
      这一轮已搬到 node_identify.dedupe_by_identity()——理由是此时还没有
      regulation_id（要等 node_identify 判定完才有），只能现场用正则猜法规号去重，
      和 node_reflect 原来重复维护的那份逻辑是同一个问题。搬过去后，
      两处独立实现合并成一个共享函数，去重依据也从"现场猜"升级为
      "已确定的身份标签"，更可靠。
      本函数现在只做最基础的 URL 去重，是后续身份解析的前置步骤，不是终态。
    """
    seen_urls = set()
    deduped = []
    for item in results:
        if item["source_url"] not in seen_urls:
            seen_urls.add(item["source_url"])
            deduped.append(item)

    removed = len(results) - len(deduped)
    if removed:
        print(f"   去重：URL重复去除 {removed} 条")

    return deduped


def node_retrieve(state: RegPilotState) -> RegPilotState:
    """
    检索节点主函数
    读取：search_keywords, plan_metadata（含 official_sources、tier）
    写入：retrieved_regulations

    双轨检索（轨道A：官方目录页/人工锚点确认；轨道B：常规 keyword 搜索）
    覆盖范围（2026-07 起）：不再局限于 cross_market_ids（IEC/UN等全球标准），
    market_config 里任何标注了 document_type=purchasable_standard 的市场专属
    法规（is_purchasable 由 keyword_regulation_map → purchasable_ids 判定）
    同样会先尝试 known_url_anchors 锚点、锚点未命中则用 catalog_query_map
    做窄查询兜底，再继续走下方常规检索——两条分支（cross_market_ids /
    market专属 elif kw_regulation_id）现在结构对称，任何一处新增/调整
    双轨逻辑时另一处也要同步检查。
    """
    keywords                = state.get("search_keywords", [])
    plan_metadata           = state.get("plan_metadata", {})
    official_sources        = plan_metadata.get("official_sources", [])
    market                  = state.get("target_market", "未知市场")
    tier                    = plan_metadata.get("tier", 1)
    keyword_regulation_map  = state.get("keyword_regulation_map", {})  # ← 新增：身份解析重构
    max_results_map         = _config_loader.get_search_max_results()  # ← 新增：三档检索条数配置
    product_category        = state.get("product_category", "")
    # ← 新增（Problem 4 成本优化）：标题前置粗筛用品类关键词，未收录该品类时返回空列表，
    # check_title_prefilter() 对空列表保守处理为 True（不跳过LLM），详见该函数文档。
    product_keywords        = _config_loader.get_product_keywords(product_category)

    # ── 跨市场标准类条目的专属域名白名单（解决：universal_requirements 误用市场域名）──
    # regulation_list 里 is_cross_market=True 的条目（UN_38_3/IEC_62133_2/IEC_62368_1等）
    # 不属于任何具体市场，专项搜索词搜出来的结果不该套用市场域名（eur-lex.europa.eu等），
    # 否则第一轮检索就只能搜到第三方转售平台，后面 reflect 节点要多花一次调用才能纠正。
    # 这里在第一轮检索阶段就切对域名，减少不必要的"先搜错再补救"。
    regulation_list = state.get("regulation_list", [])
    cross_market_ids = {
        r["id"] for r in regulation_list
        if r.get("is_cross_market") and r.get("id")
    }

    cross_market_sources = _config_loader.get_cross_market_official_sources()
    cross_market_domains = [
        s["domain"] for s in cross_market_sources
        if s.get("tier", "S") in ("S", "A")
    ]

    # ← 新增：purchasable_standard 相关配置
    purchasable_ids  = _config_loader.get_purchasable_standard_ids()
    catalog_query_map = _config_loader.get_catalog_query_map()
    # ← 新增：人工核实锚点表
    known_url_anchors = _config_loader.get_known_url_anchors()

    if not keywords:
        raise ValueError("❌ 检索节点：search_keywords 为空，请检查 node_plan 是否正常运行")

    # ── 从 official_sources 提取 include_domains 列表 ──  ← 新增
    #
    # official_sources 来自 markets.yaml，格式如：
    #   - domain: eur-lex.europa.eu
    #     name: EUR-Lex
    #     tier: S
    #
    # 这里提取所有 S 级和 A 级域名，传给 Tavily 做 API 层面的域名过滤。
    # B 级域名（TÜV、UL等）不加入 include_domains，允许它们在全网搜索时自然出现，
    # 但不作为主要检索目标——这样既保证官方来源优先，又不完全排除权威第三方。
    include_domains = [
        s["domain"] for s in official_sources
        if s.get("tier", "S") in ("S", "A")  # 只限 S/A 级  ← 新增逻辑
    ]

    if tier == 3:
        print(f"⚠️  「{market}」为第三级监控市场，部分结果可能为本地语言，建议人工核实")

    print(f"⏳ 检索节点：开始检索「{market}」市场，共 {len(keywords)} 个关键词...")
    if include_domains:
        print(f"   域名过滤：{include_domains}")  # ← 新增：打印确认过滤生效

    client      = get_tavily_client()
    all_results = []

    for i, keyword in enumerate(keywords, 1):
        # ── 按 keyword 对应的 regulation_id 判断是否为跨市场标准 ──
        # keyword_regulation_map 在专项搜索词命中时才有值，seed_queries 通用词
        # 命中不了，regulation_id 为 None，自然走市场域名分支（行为不变）。
        kw_regulation_id = keyword_regulation_map.get(keyword)
        is_purchasable = kw_regulation_id in purchasable_ids

        if kw_regulation_id in cross_market_ids:
            kw_official_sources = cross_market_sources
            kw_include_domains = cross_market_domains
            kw_max_results = max_results_map["cross_market"]           # ← 新增
            print(f"   [{i}/{len(keywords)}] 搜索：{keyword}（跨市场标准，使用 IEC/ISO/UNECE 域名，"
                  f"max_results={kw_max_results}）"
                  f"，付费标准兜底={'是' if is_purchasable else '否'}）") # ← 可选：日志补充说明

            # ── 轨道A：官方目录页确认（人工锚点优先，检索兜底）──
            if is_purchasable:
                anchor = known_url_anchors.get(kw_regulation_id)
                if anchor:
                    # 命中人工核实锚点表：直接使用，不消耗 Tavily 配额，
                    # 也不存在"这次搜索窄查询恰好0结果"的不确定性
                    print(
                        f"       └─ 轨道A：命中人工核实锚点表"
                        f"（最后验证：{anchor.get('verified_date', '未知')}），跳过检索"
                    )
                    all_results.append(_build_anchor_item(kw_regulation_id, anchor, keyword))
                else:
                    # 未维护锚点的标准，退化为原有的现场搜索兜底
                    catalog_query = catalog_query_map.get(kw_regulation_id, keyword)
                    print(f"       └─ 轨道A：无人工锚点，现场搜索确认（{catalog_query}）")
                    catalog_results = search_one_keyword(
                        client, catalog_query, cross_market_sources,
                        include_domains=cross_market_domains,
                        keyword_regulation_map={catalog_query: kw_regulation_id},
                        max_results=2,
                        is_purchasable_standard=True,
                        product_keywords=product_keywords,
                    )
                    print(f"       └─ 轨道A获得 {len(catalog_results)} 条结果")
                    all_results.extend(catalog_results)

        elif kw_regulation_id:  # ← 新增分支：命中专项词映射，但不是跨市场
            kw_official_sources = official_sources
            kw_include_domains = include_domains
            kw_max_results = max_results_map["keyword_specific"]  # ← 新增

            # ── 市场专属法规的人工核实锚点兜底（2026-07新增，REACH场景）──
            # 此前锚点表只在 cross_market_ids 分支内被检查（服务IEC/UN），市场
            # 专属法规（如REACH）即使配置了 known_url_anchors 也不会被读取。
            # 这里补上同样的检查：命中则先补一条锚点结果兜底，不影响下方
            # 常规检索继续执行（锚点是"保证下限"，不是"替代搜索"——常规检索
            # 仍可能找到锚点之外的B级权威解读来源，两者互不冲突）。
            anchor = known_url_anchors.get(kw_regulation_id)
            if anchor:
                anchor_list = anchor if isinstance(anchor, list) else [anchor]
                print(
                    f"   [{i}/{len(keywords)}] 搜索：{keyword}"
                    f"（命中人工核实锚点表 {len(anchor_list)} 条，先行补底，不影响下方常规检索）"
                )
                for a in anchor_list:
                    all_results.append(_build_anchor_item(kw_regulation_id, a, keyword))
            elif is_purchasable:
                # ← 新增：市场专属 purchasable_standard 且无锚点 —— 补齐与
                # cross_market 分支对称的"轨道A：官方目录页窄查询确认"。
                # 此前这里直接 print 后落到下方通用 search_one_keyword(keyword)，
                # 用市场官方域名 + 宽泛 keyword 搜一条"标记为付费标准但从未走
                # 窄查询"的法规，等同于没启用双轨检索——document_type 扩展到
                # 市场专属法规（config_loader 改动）后必须补这一段，否则该标记
                # 只在 title_prefilter/relevance 判分时生效，检索阶段形同虚设。
                catalog_query = catalog_query_map.get(kw_regulation_id, keyword)
                print(
                    f"   [{i}/{len(keywords)}] 搜索：{keyword}"
                    f"（市场专属付费标准，无人工锚点，轨道A现场搜索确认：{catalog_query}）"
                )
                catalog_results = search_one_keyword(
                    client, catalog_query, kw_official_sources,
                    include_domains = kw_include_domains,
                    keyword_regulation_map = {catalog_query: kw_regulation_id},
                    max_results = 2,
                    is_purchasable_standard = True,
                    product_keywords = product_keywords,
                )
                print(f"       └─ 轨道A获得 {len(catalog_results)} 条结果")
                all_results.extend(catalog_results)
            else:
                print(f"   [{i}/{len(keywords)}] 搜索：{keyword}")
        else:  # seed 通用词
            kw_official_sources = official_sources
            kw_include_domains = include_domains
            kw_max_results = max_results_map["seed_generic"]  # ← 新增
            print(f"   [{i}/{len(keywords)}] 搜索：{keyword}（通用词，max_results={kw_max_results}）")

        results = search_one_keyword(
            client,
            keyword,
            kw_official_sources,
            include_domains=kw_include_domains,
            keyword_regulation_map=keyword_regulation_map,
            max_results=kw_max_results,  # ← 新增
            is_purchasable_standard=is_purchasable,  # ← 新增：透传标记
            product_keywords=product_keywords,  # ← 新增：Problem 4 标题前置粗筛
        )
        print(f"   → 获得 {len(results)} 条结果")
        all_results.extend(results)

    deduped = deduplicate(all_results)

    official_count = sum(1 for r in deduped if r["is_official"])
    review_count   = sum(1 for r in deduped if r["needs_human_review"])
    non_en_count   = sum(1 for r in deduped if r["content_language"] != "en")
    # ← 新增：按等级统计，方便判断过滤效果
    s_count = sum(1 for r in deduped if r.get("authority_level") == "S")
    a_count = sum(1 for r in deduped if r.get("authority_level") == "A")
    b_count = sum(1 for r in deduped if r.get("authority_level") == "B")

    # ← 新增：统计身份标签覆盖率，方便确认 keyword_regulation_map 是否生效
    tagged_count = sum(1 for r in deduped if r.get("regulation_id"))

    # ← 新增（Problem 4 成本优化）：标题前置粗筛未通过的条数，
    # 预估 node_validate 阶段可跳过的LLM语义评分调用数量上限
    # （实际跳过数会略少，因为其中带 regulation_id 的条目仍会走LLM，见
    # node_validate.score_relevance() 的双重闸门说明）
    prefilter_failed_count = sum(1 for r in deduped if not r.get("title_prefilter_passed", True))

    print(f"✅ 检索节点完成 — 共 {len(deduped)} 条结果（去重后）")
    print(f"   官方来源：{official_count} 条｜需人工核实：{review_count} 条｜非英文：{non_en_count} 条")
    print(f"   来源等级：S级 {s_count} 条 / A级 {a_count} 条 / B级 {b_count} 条")  # ← 新增
    print(f"   身份标签：{tagged_count}/{len(deduped)} 条已在检索阶段直接打上 regulation_id")  # ← 新增
    if product_keywords:
        print(f"   标题粗筛：{prefilter_failed_count}/{len(deduped)} 条未命中品类关键词"
              f"（不影响身份/最终状态，仅供 node_validate 决定是否跳过LLM）")
    else:
        print(f"   标题粗筛：品类「{product_category}」未在 PRODUCT_KEYWORDS 登记，本次全部保守跳过粗筛")

    anchor_hit_count = sum(1 for r in deduped if r.get("is_anchor_source"))
    if anchor_hit_count:
        print(f"   📌 人工核实锚点命中：{anchor_hit_count} 条（未消耗 Tavily 配额）")

    return {
        **state,
        "retrieved_regulations": deduped,
    }