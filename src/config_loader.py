"""
配置加载器 — config_loader.py
职责：读取 markets.yaml，为其他节点提供结构化的市场配置数据

可扩展方向：
  - 支持热重载（不重启服务即可更新法规配置）
  - 接入远程配置中心，替换本地 yaml 文件
  - 添加配置校验，防止 yaml 格式错误导致节点崩溃
"""

import yaml
import os
import re

# yaml 文件路径（相对项目根目录）
CONFIG_PATH = os.path.join(os.path.dirname(__file__), "..", "config", "markets.yaml")

# markets.yaml 顶层非市场专属的特殊 key。
# 用途：任何需要"遍历所有市场代码条目"的函数（如按市场汇总
# regulations/official_sources 等）都应该用这个常量排除掉这几个 key，
# 而不是各自手写一份排除列表——此前 get_known_url_anchors() /
# get_purchasable_standard_ids() / get_catalog_query_map() 三处
# 分别硬编码了几乎相同的元组，新增第5个顶层特殊 key 时很容易漏改其中一处
# （PRODUCT_KEYWORDS 曾经就是先加进 yaml、后来才发现漏了某处排除的真实案例）。
# 新增顶层特殊 key（如未来的 PRODUCT_PARAMS_SCHEMA）时，只改这一处。
_NON_MARKET_TOP_LEVEL_KEYS = (
    "CROSS_MARKET", "SEARCH_CONFIG", "RECENCY_MODEL_OVERRIDES", "PRODUCT_KEYWORDS",
    "PRODUCT_ATTRIBUTE_SCHEMA", "CATEGORY_DEFAULT_ATTRIBUTES",  # ← 新增
    "SALES_CONTEXT_SCHEMA",  # ← 新增（2026-07，任务3）
)

# 中文市场名 → yaml 市场代码映射
MARKET_NAME_MAP = {
    "欧盟": "EU",
    "美国": "US",
    "英国": "UK",
    "日本": "JP",
    "韩国": "KR",
    "澳大利亚": "AU",
    "沙特阿拉伯": "SA",
    "印度": "IN",
    "泰国": "TH",
    "巴西": "BR",
}

# 反向映射：yaml 市场代码 → 中文市场名。
# 唯一用途：供 node_input.resolve_market() 做英文/代码输入的双语校验，
# 从 MARKET_NAME_MAP 派生而不是手写第二份映射——保证市场名单只有一处
# 权威定义（MARKET_NAME_MAP），新增市场时只改这一处，两个方向的映射
# 自动保持同步，不会出现中文能查到但反查不到、或反之的情况。
CODE_TO_MARKET_NAME_MAP = {v: k for k, v in MARKET_NAME_MAP.items()}


# 品类注册表 — 唯一权威定义。
#
# 与 MARKET_NAME_MAP 的关键区别：市场输入基本是标准化的国家/地区名，
# 一对一映射足够；品类的自然语言表达方式天然是"多对一"（"充电宝"在英文里
# 至少有 power bank / powerbank / portable charger 等常见说法），
# 一对一映射会导致用户传入任何非canonical写法都直接报错，这是上一版的缺陷。
#
# 结构：{canonical_key: {"name_zh": 中文标准展示名, "aliases": [可接受的输入别名...]}}
#   - canonical_key 必须与 markets.yaml PRODUCT_KEYWORDS 顶层 key 完全一致
#     （目前只有 "portable power bank" 已配置关键词表，其余三个品类
#     尚未配置，get_product_keywords() 对它们返回空列表——这是保守兜底，
#     不是bug，不影响最终相关性判定，只是暂不启用标题粗筛这层成本优化）。
#   - aliases 不区分大小写（ASCII部分），中文/canonical key 本身也会被
#     自动注册为可命中输入，不需要重复填写。
#
# 新增品类 / 新增别名：只改这一处；如需启用标题粗筛，再到 markets.yaml
# PRODUCT_KEYWORDS 补一个同名英文 key。
CATEGORY_REGISTRY: dict[str, dict] = {
    "portable power bank": {
        "name_zh": "充电宝",
        "aliases": [
            "powerbank", "power bank", "power banks", "portable charger",
            "portable chargers", "portable battery", "portable battery pack",
            "battery pack", "power bank charger", "移动电源",
        ],
    },
    "earphone": {
        "name_zh": "耳机",
        "aliases": [
            "earphones", "earbud", "earbuds", "headphone", "headphones",
            "wireless earbuds", "tws earbuds", "tws", "无线耳机",
        ],
    },
    "smartwatch": {
        "name_zh": "智能手表",
        "aliases": ["smart watch", "smartwatches", "智能手环"],
    },
    "electric scooter": {
        "name_zh": "电动滑板车",
        "aliases": [
            "e-scooter", "escooter", "e scooter", "kick scooter",
            "electric kick scooter", "滑板车",
        ],
    },
}


def _normalize_category_key(raw: str) -> str:
    """
    归一化输入用于别名查表：ASCII 输入（英文别名/canonical key）统一转
    大写并去空白，实现大小写不敏感匹配；含非ASCII字符的输入（中文等）
    只做 strip，不做大小写转换——这些文字没有大小写概念，转换没有意义。
    """
    raw = raw.strip()
    return raw.upper() if raw.isascii() else raw


def _build_category_alias_lookup() -> dict[str, str]:
    """
    从 CATEGORY_REGISTRY 派生「归一化别名 → canonical key」查表。
    canonical key 本身和中文展示名都会被自动注册为可命中输入，
    不需要在 aliases 列表里重复填写。
    """
    lookup: dict[str, str] = {}
    for canonical, info in CATEGORY_REGISTRY.items():
        candidates = [canonical, info["name_zh"]] + info.get("aliases", [])
        for candidate in candidates:
            lookup[_normalize_category_key(candidate)] = canonical
    return lookup


CATEGORY_ALIAS_LOOKUP = _build_category_alias_lookup()

# canonical key → 中文标准展示名（反向查表，供 fixture 命名等场景使用）
NAME_ZH_TO_CANONICAL = {info["name_zh"]: canonical for canonical, info in CATEGORY_REGISTRY.items()}

# 中文标准展示名列表——供 node_input.SUPPORTED_CATEGORIES 派生使用，
# 不在 node_input.py 里重复硬编码。
SUPPORTED_CATEGORY_NAMES_ZH = [info["name_zh"] for info in CATEGORY_REGISTRY.values()]


def resolve_category_alias(raw_input: str) -> tuple[str, str] | None:
    """
    把任意品类输入（中文标准名 / canonical 英文名 / 常见英文别名，
    大小写不敏感）解析为 (canonical_key, name_zh)。

    查不到返回 None，不在此处抛异常——报错文案（该提示哪些支持项、
    用什么语言展示）是调用方（node_input.resolve_category）的职责，
    这里只负责纯数据查找，保持这个函数在其他调用场景
    （如未来的 API 层做输入校验）复用时不被特定的报错格式绑死。
    """
    if not raw_input:
        return None
    key = _normalize_category_key(raw_input)
    canonical = CATEGORY_ALIAS_LOOKUP.get(key)
    if canonical is None:
        return None
    return canonical, CATEGORY_REGISTRY[canonical]["name_zh"]


def load_market_config(market_code: str) -> dict:
    """
    读取指定市场的配置
    返回该市场的 official_sources / regulations / seed_queries 等字段
    如果市场不存在，抛出明确错误
    """
    market_code = MARKET_NAME_MAP.get(market_code, market_code).upper()

    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        all_config = yaml.safe_load(f)

    if market_code not in all_config:
        available = [k for k in all_config.keys() if k != "CROSS_MARKET"]
        raise ValueError(
            f"❌ 市场代码「{market_code}」不在配置中。\n"
            f"   当前支持的市场：{available}"
        )

    market_config = all_config[market_code]
    cross_market = all_config.get("CROSS_MARKET", {})

    # ── 标准类来源打标（解决：universal_requirements 误用市场域名白名单）──
    # 给每条 universal_requirement 打上 is_cross_market=True，
    # 让 get_regulation_dicts() 能把这个标记带到 regulation_list 里，
    # 供 node_reflect 判断该用市场域名还是标准域名。
    universal_reqs = cross_market.get("universal_requirements", [])
    for req in universal_reqs:
        req["is_cross_market"] = True
    market_config["universal_requirements"] = universal_reqs
    market_config["market_code"] = market_code

    return market_config


# config_loader.py 新增
def get_market_tier_groups() -> dict:
    """
    从 markets.yaml 汇总所有市场的 tier 分类和 Tier3 risk_note，
    按中文市场名分组返回，供 node_input.resolve_market() 使用。

    唯一数据源：markets.yaml 各市场的 tier / risk_note 字段
    （与 node_plan.py 读取 tier/risk_note 的方式完全一致，不新增第二套判断逻辑）。

    返回：
        {
            "tier1": {"欧盟", "美国", "英国"},
            "tier2": {"日本", "韩国", ...},
            "tier3": {"印度", "泰国", "巴西"},
            "tier3_warning": {"印度": "...", "泰国": "...", "巴西": "..."},
        }
    """
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        all_config = yaml.safe_load(f)

    groups = {"tier1": set(), "tier2": set(), "tier3": set(), "tier3_warning": {}}
    for code, data in all_config.items():
        if code == "CROSS_MARKET" or not isinstance(data, dict) or "tier" not in data:
            continue
        zh_name = CODE_TO_MARKET_NAME_MAP.get(code)
        if not zh_name:
            continue
        tier = data.get("tier", 1)
        groups[f"tier{tier}"].add(zh_name)
        if tier == 3:
            groups["tier3_warning"][zh_name] = data.get("risk_note", "")
    return groups


def get_cross_market_official_sources() -> list[dict]:
    """
    读取 markets.yaml 中 CROSS_MARKET.official_sources（IEC/ISO/UNECE/CENELEC等）。
    专供 node_reflect 给 universal_requirements（全球标准类条目）做二次搜索时
    替换域名白名单使用——这些条目不属于任何具体市场，不该套用市场的官方域名。
    """
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        all_config = yaml.safe_load(f)
    return all_config.get("CROSS_MARKET", {}).get("official_sources", [])


def get_purchasable_standard_ids() -> set[str]:
    """
    返回 document_type=purchasable_standard 的 regulation_id 集合。
    供 node_retrieve / node_reflect 判断是否启用双轨检索及放宽 B 级来源的候选资格。

    扫描范围（2026-07 扩展）：不再只读 CROSS_MARKET.universal_requirements，
    同时遍历各市场自己的 regulations[] / universal_requirements[]——
    markets.yaml 顶部 Schema 注释一直把 document_type/catalog_query 定义在
    "regulation 条目字段（regulations[] / universal_requirements[] 通用）"，
    市场专属的付费标准（如某国要求的本地专属检测标准）本就该能用这个字段，
    此前代码实现落后于文档承诺，这里补齐，不是新增语义。
    """
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        all_config = yaml.safe_load(f)

    ids = {
        r["id"] for r in all_config.get("CROSS_MARKET", {}).get("universal_requirements", [])
        if r.get("document_type") == "purchasable_standard" and r.get("id")
    }
    for market_key, market_data in all_config.items():
        if market_key in _NON_MARKET_TOP_LEVEL_KEYS:
            continue
        if not isinstance(market_data, dict):
            continue
        items = market_data.get("regulations", []) + market_data.get("universal_requirements", [])
        ids |= {
            r["id"] for r in items
            if r.get("document_type") == "purchasable_standard" and r.get("id")
        }
    return ids


def get_catalog_query_map() -> dict[str, str]:
    """
    返回 {regulation_id: catalog_query} 映射，供轨道A（官方目录页窄查询）使用。
    未配置 catalog_query 的条目不进此表。

    扫描范围同 get_purchasable_standard_ids()（2026-07 扩展至各市场 regulations[] /
    universal_requirements[]），两个函数必须保持扫描范围一致，否则会出现
    "regulation_id 判定为 purchasable 但 catalog_query_map 查不到"的不一致态
    （node_retrieve 里已有 .get(kw_regulation_id, keyword) 兜底，不会报错，
    但会静默退化成用 keyword 代替 catalog_query，失去窄查询的意义）。
    """
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        all_config = yaml.safe_load(f)

    query_map = {
        r["id"]: r["catalog_query"]
        for r in all_config.get("CROSS_MARKET", {}).get("universal_requirements", [])
        if r.get("document_type") == "purchasable_standard" and r.get("catalog_query")
    }
    for market_key, market_data in all_config.items():
        if market_key in _NON_MARKET_TOP_LEVEL_KEYS:
            continue
        if not isinstance(market_data, dict):
            continue
        items = market_data.get("regulations", []) + market_data.get("universal_requirements", [])
        query_map.update({
            r["id"]: r["catalog_query"] for r in items
            if r.get("document_type") == "purchasable_standard" and r.get("catalog_query")
        })
    return query_map


def get_known_url_anchors() -> dict[str, dict]:
    """
    读取 CROSS_MARKET.known_url_anchors（人工核实过的固定锚点表）。
    以及各市场 regulations 列表中条目自带的 known_url_anchors 字段（2026-07新增）。

    背景：锚点机制最早只服务 CROSS_MARKET 的跨市场标准（IEC/UN），但"人工核实
    固定URL兜底"这个能力和"是否跨市场"无关——市场专属法规（如EU REACH）同样可能
    遇到"检索长期0结果，需要人工锚点兜底"的场景。与其把市场专属数据硬塞进
    CROSS_MARKET（语义错误，会让人误以为REACH适用所有市场），不如让锚点字段可以
    直接挂在任意 regulation 条目自己身上，和 search_query 平级维护。
    两处来源按 regulation_id 合并进同一张返回表，下游调用方无需感知锚点具体来自
    哪一处，行为完全一致。

    与 get_catalog_query_map() 的区别（不要混用）：
      catalog_query_map : regulation_id → 搜索词，供 Tavily 现场搜索（轨道A-动态）
      known_url_anchors  : regulation_id → 已核实的固定URL+元数据，不发请求（轨道A-静态）

    优先级：node_retrieve 应先查这张表，命中则直接构造结果，不消耗 Tavily 配额；
    未命中才退化到 catalog_query 现场搜索——这正是"能用人工维护的确定性表解决的，
    不要用检索去猜"这条项目原则的落地。

    返回值：{regulation_id: anchor_dict} 或 {regulation_id: [anchor_dict, ...]}
    ——单个来源仍是 dict（IEC/UN 现状，向后兼容），需要多锚点（如REACH）的条目
    value 是 list。调用方（node_retrieve._build_anchor_item 消费处）需要判断类型。
    """
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        all_config = yaml.safe_load(f)

    anchors = dict(all_config.get("CROSS_MARKET", {}).get("known_url_anchors", {}))

    # 汇总各市场 regulations 列表里条目自带的 known_url_anchors 字段
    for market_key, market_data in all_config.items():
        if market_key in _NON_MARKET_TOP_LEVEL_KEYS:
            continue
        if not isinstance(market_data, dict):
            continue
        for reg in market_data.get("regulations", []):
            reg_id = reg.get("id")
            reg_anchors = reg.get("known_url_anchors")
            if reg_id and reg_anchors:
                if reg_id in anchors:
                    # 理论上不应该同一个 id 在两处都配置，出现即视为配置错误，
                    # 显式报错比静默覆盖更安全，避免维护者没注意到冲突
                    raise ValueError(
                        f"❌ known_url_anchors 配置冲突：regulation_id={reg_id} "
                        f"在 CROSS_MARKET 和市场「{market_key}」的 regulations 中重复定义"
                    )
                anchors[reg_id] = reg_anchors

    return anchors


def get_search_max_results() -> dict:
    """
    读取 markets.yaml 中 SEARCH_CONFIG.max_results（Tavily 检索条数三档配置）。

    三档划分依据（对应 node_retrieve.py 里已有的关键词分类信号，不新增判断逻辑）：
      keyword_specific : 命中 keyword_regulation_map 且非跨市场 —— 域名精准，无需加量
      seed_generic      : 未命中 keyword_regulation_map（seed 通用词）—— 适度加量
      cross_market       : 命中 cross_market_ids —— 域名窄、付费墙多，加量换质量

    找不到该配置块时返回旧硬编码值（=5）作为兜底，保证 yaml 漏配置不会导致节点崩溃。
    """
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        all_config = yaml.safe_load(f)
    default_map = {
        "keyword_specific": 5,
        "seed_generic": 5,
        "cross_market": 5,
    }
    configured = all_config.get("SEARCH_CONFIG", {}).get("max_results", {})
    return {**default_map, **configured}


def get_official_domain_map() -> dict:
    """
    汇总所有市场的 official_sources + CROSS_MARKET.official_sources，
    生成 域名 -> 机构中文名 映射表。

    唯一数据源：markets.yaml。供 node_validate.py 的 extract_authority()
    使用，替代此前手工维护、容易漏同步的硬编码字典。
    """
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        all_config = yaml.safe_load(f)

    domain_map = {}
    for market_key, market_data in all_config.items():
        if market_key in _NON_MARKET_TOP_LEVEL_KEYS or not isinstance(market_data, dict):
            continue
        for src in market_data.get("official_sources", []):
            domain_map[src["domain"]] = src["name"]

    for src in all_config.get("CROSS_MARKET", {}).get("official_sources", []):
        domain_map[src["domain"]] = src["name"]

    return domain_map


def get_document_model_for_domain(domain: str) -> tuple[str, str | None]:
    """
    判断顶层立法条目在时效评分时该走哪种模型：("living" | "versioned" | "static", pattern_or_None)。

    默认 "living"：顶层立法来自官方域名 → 视为持续维护的活页面，页面年份不代表内容过期
    （多数政府监管机构官网本身就是这个模式，用年份判过期是方法论错误，这条对10个市场
    普遍成立，不需要逐个市场标注）。

    只有 markets.yaml 里 RECENCY_MODEL_OVERRIDES 显式收录的域名才会走另外两种分支：
      versioned → 官方原文与合并版本分开发布，需要按 pattern 判断链接类型（目前只有EUR-Lex）
      static    → 暂不确定官网是否持续维护，保守起见沿用原有"年份衰减"逻辑
                  （IN/TH/BR 当前监控市场里的部分域名，见 yaml 注释）

    这张例外表刻意维持很小，新增第11个市场时默认不需要碰这里。
    供 node_validate.py 的 score_recency() 使用。
    """
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        all_config = yaml.safe_load(f)

    overrides = all_config.get("RECENCY_MODEL_OVERRIDES", {})
    versioned = overrides.get("versioned", {})
    static_list = overrides.get("static", [])

    for known_domain, pattern in versioned.items():
        if known_domain in domain:
            return "versioned", pattern
    for known_domain in static_list:
        if known_domain in domain:
            return "static", None

    return "living", None   # 默认：官方域名 = 持续维护的活文档


def get_recognized_third_party_domains() -> list[dict]:
    """
    读取 markets.yaml 中 CROSS_MARKET.recognized_third_party
    （TÜV/UL/SGS/Intertek 等已知第三方检测认证机构）。

    职责边界（务必保持）：这份名单只用于"结果自然出现时的识别与评级"，
    绝不能传入 Tavily 的 include_domains——它们是商业检测机构，
    不是法规/标准发布方，不该成为主动搜索目标。
    与 get_cross_market_official_sources() / 各市场 official_sources
    （驱动 include_domains 的"主动搜索目标"）是两套不同职责的名单，
    不要合并使用。
    """
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        all_config = yaml.safe_load(f)
    return all_config.get("CROSS_MARKET", {}).get("recognized_third_party", [])


def get_product_keywords(product_category: str) -> list[str]:
    """
    读取 markets.yaml 顶层 PRODUCT_KEYWORDS，返回指定品类的关键词列表（已转小写）。

    供 node_retrieve.py 的标题前置粗筛使用（Problem 4 成本优化，详见
    《RegPilot 过滤架构设计文档》v1.0）：判断检索结果标题/摘要是否包含
    品类相关信号，决定是否值得为该结果调用 node_validate 的语义相关性LLM评分。
    这不是相关性的最终裁决——粗筛未命中不代表结果无关，只影响是否跳过LLM调用，
    真正的相关性判定始终由 node_validate.score_relevance() 负责。

    匹配策略（三级，从精确到模糊）：
      1. CATEGORY_REGISTRY 别名解析：product_category 是中文标准名、
         canonical 英文名、或常见英文别名（如"powerbank"）时，先解析成
         canonical key（"portable power bank"）再查表——这是主路径，
         消除了此前"中文类目/口语化英文查不到 yaml key"导致标题粗筛
         被整批跳过的问题（2026-07 record_fixture 日志暴露的
         "品类「充电宝」未在 PRODUCT_KEYWORDS 登记"就是这个根因）。
      2. 精确匹配：product_category 本身就是 yaml key 时直接命中
         （兼容调用方传入了未登记在 CATEGORY_REGISTRY 里的自定义 key）。
      3. 退化：包含匹配（子串双向包含）——仅作最后兜底，保留给品类命名
         尚未通过 CATEGORY_REGISTRY 完全统一时的过渡期使用。

    未配置该品类时返回空列表——调用方应将"空列表"视为"未知品类，
    无法判断，不跳过LLM"（即粗筛保持保守，宁可多花LLM调用，不误伤未收录品类）。
    """
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        all_config = yaml.safe_load(f)
    keyword_map = all_config.get("PRODUCT_KEYWORDS", {})

    if not keyword_map or not product_category:
        return []

    category_input = product_category.strip()
    category_lower = category_input.lower()
    keyword_map_lower = {k.strip().lower(): v for k, v in keyword_map.items()}

    # 第一优先级：CATEGORY_REGISTRY 别名解析（中文/canonical/常见英文别名）
    resolved = resolve_category_alias(category_input)
    if resolved is not None:
        canonical, _name_zh = resolved
        if canonical.lower() in keyword_map_lower:
            return [kw.lower() for kw in keyword_map_lower[canonical.lower()]]

    # 第二优先级：调用方直接传入了 yaml key（可能是尚未登记进 CATEGORY_REGISTRY 的品类）
    if category_lower in keyword_map_lower:
        return [kw.lower() for kw in keyword_map_lower[category_lower]]

    # 第三优先级（兜底）：子串包含匹配
    for key, keywords in keyword_map.items():
        key_lower = key.strip().lower()
        if key_lower in category_lower or category_lower in key_lower:
            return [kw.lower() for kw in keywords]

    return []


def get_authority_level_map() -> dict:
    """
    汇总完整的"权威等级兜底表"：
    - 各市场 official_sources → S级（yaml里没标tier的，市场级一律按S，
      即该市场的最高立法/监管机构）
    - CROSS_MARKET.official_sources → 按yaml自身tier（S/A）
    - CROSS_MARKET.recognized_third_party → 按yaml自身tier（默认B）

    供 node_retrieve.py / node_reflect.py 的域名等级兜底查询使用，
    替代此前硬编码在节点文件里的 AUTHORITY_LEVEL_MAP，且唯一数据源是
    markets.yaml——此前手工维护漏掉了 acma.gov.au / erac.gov.au /
    esma.gov.ae / saber.sa / meity.gov.in / etda.or.th / webstore.iec.ch /
    unece.org 共8个域名，就是因为这部分是手工复制、没有跟着yaml同步。

    注意：这张表是"兜底"，优先级低于 _get_authority_level_for_domain()
    里"先查当前搜索实际传入的 official_sources"的逻辑；只有域名不在
    当次搜索的 official_sources 里时才会查到这里。
    """
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        all_config = yaml.safe_load(f)

    level_map = {}

    # 各市场官方来源 → 兜底按S级（该市场最高监管机构）
    for market_key, market_data in all_config.items():
        if market_key in _NON_MARKET_TOP_LEVEL_KEYS or not isinstance(market_data, dict):
            continue
        for src in market_data.get("official_sources", []):
            level_map[src["domain"]] = "S"

    # 跨市场官方来源（IEC/ISO/UNECE/CENELEC等）→ 按yaml自身tier
    for src in all_config.get("CROSS_MARKET", {}).get("official_sources", []):
        level_map[src["domain"]] = src.get("tier", "A")

    # 已知第三方检测认证机构 → 按yaml自身tier（默认B）
    for src in all_config.get("CROSS_MARKET", {}).get("recognized_third_party", []):
        level_map[src["domain"]] = src.get("tier", "B")

    return level_map


def get_regulation_names(market_config: dict) -> list[str]:
    """
    从市场配置中提取所有法规名称（含跨市场底层标准）。

    有 name_zh 字段时，拼接为「官方名 (中文名)」格式传给 LLM，
    帮助 LLM 识别韩文/日文/泰文等非英文法规的语义。

    注意：_extract_match_tokens() 做 token 提取时只读 yaml 的 name 字段，
    不会读到这里拼接后的字符串，两处逻辑互不干扰。
    """
    def _fmt(reg: dict) -> str:
        name = reg["name"]
        name_zh = reg.get("name_zh", "").strip()
        return f"{name} ({name_zh})" if name_zh else name

    names    = [_fmt(reg) for reg in market_config.get("regulations", [])]
    universal = [_fmt(req) for req in market_config.get("universal_requirements", [])]
    return names + universal

def get_regulation_dicts(market_config: dict) -> list[dict]:
    """
    从 market_config 的 regulations 列表中，组装完整的法规 Dict 列表。
    每个 Dict 包含 id / name / name_zh / search_query / category 五个字段。

    字段规则：
      - id：可选，取 reg["id"]；YAML 未配置则为 None
            ← 新增（身份解析重构）：node_plan._build_keyword_regulation_map 和
            node_identify._build_known_regulation_number_map 都依赖这个字段
            把"专项搜索词/法规号"映射回 regulation_id。这里如果漏写，
            整条身份标签链路会静默失效（不报错，只是映射表永远是空的）——
            这是白名单字段组装的典型易丢失点，新增/修改本函数时务必检查。
      - name：必填，取 reg["name"]
      - name_zh：可选，YAML 有则取，无则 None
      - search_query：必填，取 reg["search_query"]；
                      若 YAML 未配置则降级为 name（保证字段不缺失）
      - category：必填，取 reg["category"]；
                  若 YAML 未配置则填 "其他"（兜底，供 node_report 使用）

    可扩展方向：
      - 增加 reg["effective_date"]、reg["authority_level"] 等字段直接透传
    """
    result = []

    # ── 主法规列表 ──
    for reg in market_config.get("regulations", []):
        name = reg.get("name", "").strip()
        if not name:
            continue
        result.append({
            "id": reg.get("id", None),  # ← 新增：身份解析重构
            "name": name,
            "name_zh": reg.get("name_zh", None),
            "search_query": reg.get("search_query", name),
            "category": reg.get("category", "其他"),
            "applies_when": reg.get("applies_when", None),   # ← 新增：属性驱动过滤依据
        })

    # ── universal_requirements：与 get_regulation_names 保持覆盖范围一致 ──
    # 注意：universal_requirements 条目通常无 category，统一归为"基础要求"
    for req in market_config.get("universal_requirements", []):
        name = req.get("name", "").strip()
        if not name:
            continue
        result.append({
            "id": req.get("id", None),  # ← 新增：身份解析重构
            "name": name,
            "name_zh": req.get("name_zh", None),
            "search_query": req.get("search_query", name),
            "category": req.get("category", "基础要求"),  # 兜底值与主法规不同，便于区分
            "is_cross_market": req.get("is_cross_market", False),  # ← 新增：标准类域名切换依据
            "applies_when": req.get("applies_when", None),  # ← 新增（通常不会用到，透传保持一致）
        })

    return result

def get_regulation_meta(market_code: str, regulation_id: str) -> dict | None:
    """
    按 (market, regulation_id) 查询法规的展示元数据（name/category/notes），
    供 node_validate.score_relevance() / node_reflect.reflect_one_item() 在
    relevance 打分时注入"身份确认上下文"使用。

    唯一数据源仍是 markets.yaml，这里只是新增一个按 id 查询的维度，
    不新增字段、不重复维护，定位和 get_official_domain_map() 一样。

    查找范围：市场专属 regulations + 市场级 universal_requirements +
    CROSS_MARKET.universal_requirements（覆盖 UN_38_3/IEC_62133_2 这类
    跨市场标准的 regulation_id，它们不会出现在市场专属 regulations 列表里）。

    找不到（regulation_id 为空、market_code 不存在、或 yaml 缺字段）一律
    返回 None，不抛异常——调用方需要能在查不到时安全地把 identity_context
    渲染成空字符串，而不是让语义评分因为一次查表失败而中断。
    """
    if not regulation_id:
        return None
    try:
        market_code_norm = MARKET_NAME_MAP.get(market_code, market_code).upper()
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            all_config = yaml.safe_load(f)
    except Exception:
        return None

    market_config = all_config.get(market_code_norm, {}) if isinstance(all_config, dict) else {}
    cross_market = all_config.get("CROSS_MARKET", {}) if isinstance(all_config, dict) else {}
    candidates = (
        market_config.get("regulations", [])
        + market_config.get("universal_requirements", [])
        + cross_market.get("universal_requirements", [])
    )
    for reg in candidates:
        if reg.get("id") == regulation_id:
            return {
                "name": reg.get("name", ""),
                "category": reg.get("category", "其他"),
                "notes": reg.get("notes"),
                "status": reg.get("status"),  # ← 新增：如 "disputed"， markets.yaml 里部分法规（如LVD_2014_35）
                                              # 已标注已知的适用范围争议，relevance判分环节和label_audit.py标注环节
                                              # 都需要这个信号，不能被当成普通"已确认适用"处理
                "effective_date": reg.get("effective_date"),  # ← 新增（2026-07，任务3）：
                                              # 纯增量字段，node_compare.py优先级排序的
                                              # effective_urgency维度需要它，此前调用方
                                              # （score_relevance身份上下文注入）不读这个
                                              # key，新增不影响其行为
            }
    return None

def get_seed_queries(market_config: dict) -> list[str]:
    """从市场配置中提取预设搜索词"""
    return market_config.get("seed_queries", [])


# ══════════════════════════════════════════════════════════════════════
# ── 方向C：法规专项词覆盖判断 ──
#
# 设计原则：宁可漏判"未覆盖"（多发一次专项搜索，浪费一点Tavily配额），
#          不可误判"已覆盖"（少发一次专项搜索，重新引入P1的法规缺失bug）。
#          下面几层过滤都是真实测试跑出来的bug，不是凭空设计的：
#            1. 排除市场代码本身（EU/UK/US...）
#            2. 排除通用英文停用词（IS/AS/OR...）
#            3. 排除标准发布机构前缀（IEC/ISO/IEEE...）
#            4. 排除同一市场内被2条以上法规/标准共享的token
#               （英文如AS/NZS 62368-1与4268共享"AS""NZS"，
#                韩文等本土文字同理，见下方③号防护逐项说明）
#          即便如此，这仍是V1启发式规则，不保证100%准确。
#          plan_metadata.skipped_regulation_queries 是人工抽查的安全网。
# ══════════════════════════════════════════════════════════════════════
_NUMBER_PATTERN  = re.compile(r"(?<!\d)\d{3,6}(?:[/-]\d{1,6})?(?!\d)")
_ACRONYM_PATTERN = re.compile(r"(?<![A-Za-z])[A-Za-z]{2,10}(?![A-Za-z])")
_STOPWORDS        = {"IS", "AS", "OR", "IT", "TO", "IN", "ON", "AT", "BY", "AN", "BE", "OF", "IF"}
_STANDARDS_BODIES = {"IEC", "ISO", "IEEE", "ANSI", "ASTM", "ITU", "CEN", "CENELEC"}

# ── 本土文字（韩文/日文假名/泰文/阿拉伯文等）锚点提取 ──
#
# _extract_match_tokens() 只读 yaml 的 name 字段。
# name 字段经过规范化后只存官方名称，中文说明已移至独立的 name_zh 字段，
# 因此 name 字段里出现的汉字只可能是目标市场的官方语言（如未来台湾市场的繁体法规名）。
#
# 尽管如此，当前10个市场的 name 字段里均不含汉字，汉字排除逻辑实际上是无效路径。
# 保留该逻辑的原因：防御性设计——万一 yaml 维护时不慎在 name 字段写入中文括注，
# 汉字排除可以防止通用说明词（"标志"/"认证"/"框架"等）成为误匹配的锚点 token，
# 和英文停用词 IS/AS/OR 的风险完全一致。
#
# 如果未来新增以汉字为官方法规语言的市场（如台湾 TW），
# 需要将该市场的 name 字段改为繁体官方名，届时再评估是否取消汉字排除。
#
# 韩文（Hangul）、日文假名（平假名/片假名）、泰文等有自己独立的 Unicode 区段，
# 与汉字不重叠，可安全提取，无需按市场区分。
_HAN_LOW, _HAN_HIGH = 0x4E00, 0x9FFF
_NATIVE_SCRIPT_MIN_LEN = 3  # 太短的片段通用性太强（如韩语助词"및"），和英文停用词同理排除


def _is_han(ch: str) -> bool:
    return _HAN_LOW <= ord(ch) <= _HAN_HIGH


def _extract_native_script_runs(name: str) -> list[str]:
    """
    提取「非ASCII、非汉字」的连续文字片段，按空格/标点/拉丁字母/数字断开。
    汉字排除的设计意图见上方块注释。
    """
    runs, current = [], ""
    for ch in name:
        if ch.isalpha() and ord(ch) > 127 and not _is_han(ch):
            current += ch
        else:
            if len(current) >= _NATIVE_SCRIPT_MIN_LEN:
                runs.append(current)
            current = ""
    if len(current) >= _NATIVE_SCRIPT_MIN_LEN:
        runs.append(current)
    return runs


def _extract_match_tokens(name: str, market_code: str) -> list[str]:
    """
    从法规/标准名称提取候选锚点token：
      1. 编号（如2014/35、2023/1542、62368-1）—— 最强信号
      2. 缩写词（如LVD、EMC、RoHS）—— 连续2-10个英文字母、且至少2个大写字母，
         排除市场代码本身 / 英文停用词 / 标准发布机构前缀
      3. 本土文字片段（韩文/日文假名/泰文等，排除汉字）—— 原因见上方注释

    用digit-aware / letter-aware的lookaround而非通用\\b判断边界：
    名称里常有"中文+数字"紧贴的写法（如"2026年5月"），Python re的\\b
    按Unicode word char判断、中文也算word char，会导致数字和后面的
    中文字之间找不到边界——这是测试时发现的真实bug。
    """
    tokens = []
    tokens += _NUMBER_PATTERN.findall(name)
    for word in _ACRONYM_PATTERN.findall(name):
        upper_count = sum(1 for ch in word if ch.isupper())
        if (upper_count >= 2
                and word.upper() != market_code.upper()
                and word.upper() not in _STOPWORDS
                and word.upper() not in _STANDARDS_BODIES):
            tokens.append(word)
    tokens += _extract_native_script_runs(name)
    return tokens


def _token_pattern(token: str):
    """
    根据token类型选用对应的边界判断方式：
      - 数字token：digit-aware lookaround
      - 拉丁字母token：letter-aware lookaround
      - 非ASCII token（韩文/日文假名/泰文等）：返回None，交给调用方
        改用"子串包含"判断——\\b对这些文字基本不起作用。
    """
    if re.search(r"[^\x00-\x7F]", token):
        return None
    if token[0].isdigit():
        return re.compile(r"(?<!\d)" + re.escape(token) + r"(?!\d)")
    return re.compile(r"(?<![A-Za-z])" + re.escape(token) + r"(?![A-Za-z])", re.IGNORECASE)


def _is_covered_by_seed(tokens: list[str], seed_text: str):
    """
    依次检查token是否在seed_queries拼接文本里出现，命中第一个就返回（供日志展示依据）。

    关键规则（2026-07-02 修复：REACH 覆盖误判 bug）：
      如果这批token里存在「编号」token（如1907/2006），覆盖判断只认编号命中，
      不再接受缩写词（如"REACH"）单独命中就判定为已覆盖。

      原因：缩写词命中只能证明"seed搜到的结果大概率和这个话题相关"，
      不能证明"seed里带了这条法规的规范编号"。而专项搜索词存在的唯一意义，
      往往就是把编号带进搜索关键词，供 node_identify 第1/2层通过编号打
      regulation_id 标签。如果编号没被seed覆盖却因为缩写词命中被跳过，
      这条法规的专项词（唯一携带编号的搜索词）就会被错误跳过，
      导致该法规从检索源头开始就再也没有机会被正确打标签
      （REACH从最终报告消失的根因）。

      只有当这条法规完全没有编号token（极少数情况，如无数字化编号的法规）时，
      才退回到用缩写词/本土文字token判断覆盖——这种情况下没有编号可丢失，
      缩写词命中确实能代表"seed已经搜到了同一话题"。
    """
    number_tokens = [t for t in tokens if _NUMBER_PATTERN.fullmatch(t)]

    if number_tokens:
        for token in number_tokens:
            pattern = _token_pattern(token)
            if pattern is not None and pattern.search(seed_text):
                return token
        # 存在编号token，但一个都没在seed里命中 → 不算覆盖，
        # 即便同一批token里有缩写词命中，也不能替代编号信息。
        return None

    # 没有编号token的法规，退回原有的任意token匹配逻辑（缩写词/本土文字）
    for token in tokens:
        pattern = _token_pattern(token)
        if pattern is None:
            if token in seed_text:
                return token
        elif pattern.search(seed_text):
            return token
    return None


def get_regulation_query_coverage(market_config: dict) -> dict:
    """
    方向C核心函数：把法规/标准的专项搜索词分成「需要补」和「已被seed覆盖可跳过」两组。
    同时处理 market_config["regulations"] 和 market_config["universal_requirements"]。

    返回：
        {
            "uncovered_queries": [...]，
            "skipped": [{"name", "search_query", "matched_token"}, ...]，
        }
    """
    market_code = market_config.get("market_code", "")
    seed_text   = " ".join(market_config.get("seed_queries", []))
    items = market_config.get("regulations", []) + market_config.get("universal_requirements", [])

    raw_tokens = {}
    token_owner_count = {}
    for idx, item in enumerate(items):
        tokens = _extract_match_tokens(item.get("name", ""), market_code)
        raw_tokens[idx] = tokens
        for t in set(tokens):
            key = t.upper()
            token_owner_count[key] = token_owner_count.get(key, 0) + 1

    uncovered_queries = []
    skipped = []
    for idx, item in enumerate(items):
        search_query = item.get("search_query")
        if not search_query:
            continue

        tokens = raw_tokens[idx]
        unique_tokens = [t for t in tokens if token_owner_count.get(t.upper(), 0) == 1]
        matched_token = _is_covered_by_seed(unique_tokens, seed_text) if unique_tokens else None

        if matched_token:
            skipped.append({
                "name": item.get("name", ""),
                "search_query": search_query,
                "matched_token": matched_token,
            })
        else:
            uncovered_queries.append(search_query)

    return {"uncovered_queries": uncovered_queries, "skipped": skipped}


def get_market_slug(market_zh: str) -> str:
    """
    中文市场名 → 小写市场代码，供 run_id / audit / metrics 文件名统一使用。
    复用 MARKET_NAME_MAP（唯一权威定义），不新增第二份市场表。
    查不到时返回原字符串的安全化版本（去空格转小写），不报错——
    run_id 只是文件名标识，容错优先于严格校验。
    """
    code = MARKET_NAME_MAP.get(market_zh)
    if code:
        return code.lower()
    return re.sub(r"\s+", "", market_zh).lower()


def get_category_slug(category_zh: str) -> str:
    """
    中文品类名 → 文件名安全的英文slug，供 run_id / audit / metrics 文件名统一使用。
    复用 NAME_ZH_TO_CANONICAL（唯一权威定义）。canonical key 本身带空格
    （如 "portable power bank"），用下划线替代空格而非直接去除，
    保持多词品类名的可读性（"portable_power_bank" 优于 "portablepowerbank"）。
    """
    canonical = NAME_ZH_TO_CANONICAL.get(category_zh)
    if canonical:
        return canonical.replace(" ", "_")   # "portable power bank" → "portable_power_bank"
    return re.sub(r"\s+", "_", category_zh.strip())


# ══════════════════════════════════════════════════════════════════════
# ── LLM 输入解析候选集生成（供 node_parse_input.py 使用）──
#
# 设计原则：不新增第二份市场/品类名单。MARKET_NAME_MAP / CATEGORY_REGISTRY
# 仍是唯一权威定义，这两个函数只做"转换成 LLM prompt 友好的格式"，
# 不引入新的候选集合来源，保证 markets.yaml / 品类注册表改了以后，
# LLM 候选集自动同步，不需要额外维护。
# ══════════════════════════════════════════════════════════════════════

def get_llm_market_candidates() -> list[dict]:
    """
    从 MARKET_NAME_MAP 派生供 LLM 做闭集选择的候选清单。
    返回：[{"code": "EU", "name_zh": "欧盟"}, ...]，顺序与 MARKET_NAME_MAP 一致。
    """
    return [{"code": code, "name_zh": name_zh} for name_zh, code in MARKET_NAME_MAP.items()]


def get_llm_category_candidates() -> list[dict]:
    """
    从 CATEGORY_REGISTRY 派生供 LLM 做闭集选择的候选清单。
    只给标准名（canonical + name_zh），不下发 aliases——别名匹配这层职责
    转交给 LLM 的语义理解能力，避免 prompt 冗长，也避免 LLM 输出别名
    而非标准名导致下游还要再做一次归一化。
    返回：[{"canonical": "portable power bank", "name_zh": "充电宝"}, ...]
    """
    return [
        {"canonical": canonical, "name_zh": info["name_zh"]}
        for canonical, info in CATEGORY_REGISTRY.items()
    ]


# ══════════════════════════════════════════════════════════════════════
# ── 产品属性驱动过滤（2026-07新增）──
#
# 设计原则：applies_when 缺失 = 无条件适用（向后兼容，绝大多数条目不用改）。
# 条件结构不识别/异常时，保守放行（不因结构错误静默排除法规）——
# 与"方向C：宁可漏判'未覆盖'，不可误判'已覆盖'"是同一条哲学在过滤层的延伸：
# 排除一条真实适用的法规，比多展示一条实际不适用的法规危害更大。
# ══════════════════════════════════════════════════════════════════════

def get_product_attribute_schema() -> dict:
    """读取 PRODUCT_ATTRIBUTE_SCHEMA，供输入解析节点做属性合法性/枚举校验、
    以及 prompt 生成候选集使用。"""
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        all_config = yaml.safe_load(f)
    return all_config.get("PRODUCT_ATTRIBUTE_SCHEMA", {})


def get_sales_context_schema() -> dict:
    """读取 SALES_CONTEXT_SCHEMA（2026-07新增，任务3），供 node_parse_input.py
    生成销售上下文候选清单、以及后续 node_compare.py 校验字段合法性使用。
    与 get_product_attribute_schema() 同构但刻意不合并——两张表服务不同职责
    （法规适用性过滤 vs 排序权重），详见 markets.yaml 中 SALES_CONTEXT_SCHEMA
    小节注释。没有对应的 resolve_*()/get_category_default_*() 函数，因为
    销售上下文没有品类默认值兜底这个概念，缺失就是 None，不做合并。"""
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        all_config = yaml.safe_load(f)
    return all_config.get("SALES_CONTEXT_SCHEMA", {})


def get_category_default_attributes(category_canonical: str) -> dict:
    """读取指定品类（canonical key）的默认属性集合，未登记的品类返回空字典
    （诚实兜底：不是"该品类无属性"，而是"该品类尚未接入属性驱动过滤"）。"""
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        all_config = yaml.safe_load(f)
    return dict(all_config.get("CATEGORY_DEFAULT_ATTRIBUTES", {}).get(category_canonical, {}))


def resolve_product_attributes(
    category_input: str,
    user_provided_attrs: dict | None = None,
) -> tuple[dict, dict]:
    """
    合并"品类默认属性"与"用户显式指定属性"，用户输入优先覆盖默认值。

    返回 (final_attributes, attribute_source)：
        final_attributes  — 本次运行最终生效的属性字典
        attribute_source  — {属性名: "user_specified" | "category_default"}，
                             只记录最终字典里出现的属性各自的来源，供报告层
                             诚实展示"哪些是用户说的，哪些是系统猜的默认值"
                             （对应"兜底透明化"原则，与 attribute_excluded_regulations
                             /skipped_regulation_queries 是同一模式）。

    category_input 可以是中文标准名/canonical英文名/常见别名（复用
    resolve_category_alias 做归一化），找不到归一化结果时原样当作 canonical
    尝试查表（查不到则 defaults 为空字典，不报错）。
    """
    resolved = resolve_category_alias(category_input)
    canonical = resolved[0] if resolved else category_input
    defaults = get_category_default_attributes(canonical)
    user_attrs = user_provided_attrs or {}

    final = dict(defaults)
    source = {k: "category_default" for k in defaults}
    for k, v in user_attrs.items():
        if v is None:
            continue
        final[k] = v
        source[k] = "user_specified"
    return final, source


def _attribute_condition_matches(condition, product_attributes: dict) -> bool:
    """
    判定单条 applies_when 条件是否命中。支持三种结构：
        ["attr1", "attr2"]                          → OR简写：命中任一truthy属性即适用
        {"attr": "battery_capacity_tier", "equals": "over_100wh"}  → 枚举精确匹配
        {"any": [...]} / {"all": [...]}             → 显式OR/AND（预留扩展，当前无引用）

    未知/异常结构 → 保守放行（True），不因配置结构错误静默排除法规。
    """
    if isinstance(condition, list):
        return any(bool(product_attributes.get(attr)) for attr in condition)
    if isinstance(condition, dict):
        if "attr" in condition and "equals" in condition:
            return product_attributes.get(condition["attr"]) == condition["equals"]
        if "any" in condition:
            return any(bool(product_attributes.get(attr)) for attr in condition["any"])
        if "all" in condition:
            return all(bool(product_attributes.get(attr)) for attr in condition["all"])
    return True


def filter_regulations_by_attributes(
    regulation_dicts: list[dict],
    product_attributes: dict,
) -> tuple[list[dict], list[dict]]:
    """
    纯函数：输入 get_regulation_dicts() 的输出 + 属性字典，
    输出 (applicable, excluded) 两个列表。

    applies_when 缺失/为空 = 无条件适用，直接进 applicable，
    不调用 _attribute_condition_matches（省一次判断，也更清晰体现
    "缺失=无条件"这条向后兼容承诺不依赖判定函数的具体实现）。
    """
    applicable, excluded = [], []
    for reg in regulation_dicts:
        condition = reg.get("applies_when")
        if not condition:
            applicable.append(reg)
            continue
        if _attribute_condition_matches(condition, product_attributes):
            applicable.append(reg)
        else:
            excluded.append(reg)
    return applicable, excluded


# ══════════════════════════════════════════════════════════════════════
# ── disputed_threshold：结构化阈值判断（2026-08新增）──
#
# 与上面的 applies_when / filter_regulations_by_attributes() 刻意保持
# 独立实现，不合并成同一套判断管线。理由：
#   applies_when 是二元闸门（条件不满足直接排除，没有第三种状态），
#   _attribute_condition_matches() 对"属性值缺失"的处理是 product_attributes.
#   get(attr) 返回 None → 直接判 False（排除）。
#   disputed_threshold 需要的是三态判断（确定适用 / 确定不适用 / 未确认），
#   "属性值缺失"在这里必须映射为"未确认"（保留原有disputed流程），而不是
#   "不适用"——与 applies_when 的缺失语义正好相反，不能共用同一个判定函数。
# ══════════════════════════════════════════════════════════════════════

def get_disputed_threshold_regulations(market_config: dict) -> list[dict]:
    """
    从 market_config['regulations'] 中筛出配置了 disputed_threshold 的条目。

    只读 regulations[]，不含 universal_requirements（当前无真实用例；
    需要时按 get_regulation_dicts() 的双源合并模式补第二个来源，本轮不做）。

    返回：[{"id": str, "name": str, "disputed_threshold": dict}, ...]
    """
    result = []
    for reg in market_config.get("regulations", []):
        dt = reg.get("disputed_threshold")
        if not dt:
            continue
        result.append({
            "id": reg.get("id"),
            "name": reg.get("name"),
            "disputed_threshold": dt,
        })
    return result


def evaluate_disputed_threshold(
    disputed_threshold: dict,
    product_attributes: dict,
) -> tuple[str, dict]:
    """
    纯函数：结合当前已知产品属性，对单条法规的 disputed_threshold 配置做
    确定性判断（不调用LLM——数值比较是确定性事实，不是需要语义判断的场景）。

    disputed_threshold 结构（定义于 markets.yaml，见该文件 Schema 权威注释块）：
        {"attribute": str, "unit": str, "value_kind": str（可选）,
         "boundaries": list[float], "segments": [{"range": str,
         "applies": bool, "note": str}, ...]}

    返回 (outcome, judgment)：
        outcome ∈ {"applies", "not_applies", "unconfirmed"}
        judgment = {"attribute": str, "user_value": float | None,
                    "boundary": list[float], "applies": bool | None,
                    "note": str | None}
        —— judgment 是供 plan_metadata/审计追溯使用的结构化记录，与
        outcome 共同构成完整的可追溯判断依据（对应 regulation_id/
        identity_context 的可追溯性要求）。

    "unconfirmed"：product_attributes 里没有该 attribute 的值，是正常的
    "还不知道"状态，不是错误，调用方（node_attribute_gateway）据此决定
    是否需要向用户追问。

    当前实现只支持单一 boundary（两段式 </>= 判断）——这是唯一真实用例
    （LVD_2014_35 的75V单阈值）的形状。boundaries 长度>1时按
    "数值 < boundaries[0] 判第一段，其余情况判最后一段"处理，中间段落
    不做精细判断，是已知的窄实现；未来出现真实多段阈值需求时需要重写
    比较逻辑，不建议现在为不存在的场景过度设计。
    """
    attribute = disputed_threshold.get("attribute")
    boundaries = disputed_threshold.get("boundaries") or []
    segments = disputed_threshold.get("segments") or []

    user_value = product_attributes.get(attribute)
    if user_value is None:
        return "unconfirmed", {
            "attribute": attribute, "user_value": None,
            "boundary": boundaries, "applies": None, "note": None,
        }

    if not boundaries or not segments:
        # 配置不完整（防御性分支——理论上 validate_config.py 已经在开发期
        # 拦下这类配置疏漏，运行时走到这里说明校验被绕过或未及时执行）
        return "unconfirmed", {
            "attribute": attribute, "user_value": user_value,
            "boundary": boundaries, "applies": None,
            "note": "disputed_threshold 配置不完整（boundaries/segments 缺失），无法判定",
        }

    segment = segments[0] if user_value < boundaries[0] else segments[-1]
    applies = segment.get("applies")
    outcome = "applies" if applies else "not_applies"
    return outcome, {
        "attribute": attribute, "user_value": user_value,
        "boundary": boundaries, "applies": applies, "note": segment.get("note"),
    }