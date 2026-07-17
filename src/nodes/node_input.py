"""
输入节点 — node_input.py
职责：接收用户输入，验证格式，写入 State
可扩展方向：
  - 接入 Streamlit 前端表单输入
  - 增加产品参数（product_specs）解析
  - 支持批量市场输入（List[str]）
"""

from src.state import RegPilotState
from src.config_loader import CODE_TO_MARKET_NAME_MAP
from src.config_loader import CODE_TO_MARKET_NAME_MAP, get_market_tier_groups
from src.config_loader import CATEGORY_REGISTRY, SUPPORTED_CATEGORY_NAMES_ZH, resolve_category_alias

# ── 欧盟成员国映射（输入任意成员国，自动对应到 EU）──
EU_MEMBER_STATES = {
    "德国", "法国", "意大利", "西班牙", "荷兰", "波兰", "比利时",
    "瑞典", "奥地利", "丹麦", "芬兰", "爱尔兰", "葡萄牙", "捷克",
    "罗马尼亚", "匈牙利", "希腊", "斯洛伐克", "保加利亚", "克罗地亚",
    "斯洛文尼亚", "立陶宛", "拉脱维亚", "爱沙尼亚", "塞浦路斯",
    "卢森堡", "马耳他"
}

# 英文成员国名（大写标准化）→ 中文成员国名。
# 唯一权威定义仍是上面的 EU_MEMBER_STATES（中文集合）；这份映射只是给
# resolve_market() 提供英文输入的翻译入口，value 必须是 EU_MEMBER_STATES
# 里已存在的中文名——新增/修改成员国时，只改上面中文集合 + 这里补一行
# 英文对照，不产生第三份独立的"成员国是否合法"判断逻辑。
# 只覆盖英文全称，不覆盖 ISO 两字母代码（如 DE/FR）——两字母代码与未来
# 可能新增的市场代码存在潜在歧义风险，暂不引入。
EU_MEMBER_STATES_EN_MAP = {
    "GERMANY": "德国",
    "FRANCE": "法国",
    "ITALY": "意大利",
    "SPAIN": "西班牙",
    "NETHERLANDS": "荷兰",
    "POLAND": "波兰",
    "BELGIUM": "比利时",
    "SWEDEN": "瑞典",
    "AUSTRIA": "奥地利",
    "DENMARK": "丹麦",
    "FINLAND": "芬兰",
    "IRELAND": "爱尔兰",
    "PORTUGAL": "葡萄牙",
    "CZECH REPUBLIC": "捷克",
    "CZECHIA": "捷克",
    "ROMANIA": "罗马尼亚",
    "HUNGARY": "匈牙利",
    "GREECE": "希腊",
    "SLOVAKIA": "斯洛伐克",
    "BULGARIA": "保加利亚",
    "CROATIA": "克罗地亚",
    "SLOVENIA": "斯洛文尼亚",
    "LITHUANIA": "立陶宛",
    "LATVIA": "拉脱维亚",
    "ESTONIA": "爱沙尼亚",
    "CYPRUS": "塞浦路斯",
    "LUXEMBOURG": "卢森堡",
    "MALTA": "马耳他",
}

_tier_groups = get_market_tier_groups()
TIER1_MARKETS = _tier_groups["tier1"]
TIER2_MARKETS = _tier_groups["tier2"]
TIER3_MARKETS = _tier_groups["tier3"]
TIER3_WARNING = _tier_groups["tier3_warning"]
ALL_SUPPORTED_MARKETS = TIER1_MARKETS | TIER2_MARKETS | TIER3_MARKETS

# ── 支持的产品类别 ──
# 唯一权威定义是 config_loader.CATEGORY_REGISTRY（与市场名单的设计原则一致），
# 这里不再重复维护第二份品类清单，避免"新增品类时改了一处忘了改另一处"。
SUPPORTED_CATEGORIES = SUPPORTED_CATEGORY_NAMES_ZH


def resolve_market(raw_input: str) -> tuple[str, str | None]:
    """
    解析用户输入的市场名称
    返回：(标准市场名称, 附加提示信息 or None)

    逻辑：
      1. 如果输入是英文市场代码（如 EU/US/eu/us，大小写不敏感）
         → 通过 config_loader.CODE_TO_MARKET_NAME_MAP 转换为中文标准名，
           转换后视同用户输入了对应中文名，继续走下面的标准分支
      2. 如果是欧盟成员国 → 映射为"欧盟"，并告知用户
      3. 如果是支持的市场（中文） → 直接返回
      4. 否则 → 抛出错误

    设计说明：
      不在本文件新增第二份英文市场名单——TIER1/2/3_MARKETS 和
      EU_MEMBER_STATES 这两组集合仍然是唯一的"中文市场分层/成员国"权威定义，
      因为它们承载的分层信息（Tier3风险提示等）只有这里维护。英文输入
      只是"翻译"成中文后复用同一套分支，不重复判断市场是否合法/属于
      哪个tier——避免出现"中文名单更新了，英文名单忘了同步"的一致性风险。
    """
    name = raw_input.strip()

    # 英文市场代码识别：大小写不敏感（EU / eu / Eu 均可）
    code_upper = name.upper()
    if code_upper in CODE_TO_MARKET_NAME_MAP:
        name = CODE_TO_MARKET_NAME_MAP[code_upper]
        # 转换后 name 现在是中文标准名，继续往下走，不 return——
        # 让欧盟成员国判断和Tier3风险提示这些逻辑对英文输入同样生效
        # （虽然实际上代码到不了成员国分支，因为CODE_TO_MARKET_NAME_MAP
        # 只覆盖已收录的10个市场代码本身，不含成员国代码，这里继续走
        # 是为了让下面"检查是否在支持市场列表中"这一分支统一处理）

    # 检查是否为欧盟成员国
    if name in EU_MEMBER_STATES:
        note = f"📌 {name} 是欧盟成员国，已自动对应欧盟法规体系。"
        return "欧盟", note

    # 检查是否在支持市场列表中
    if name in ALL_SUPPORTED_MARKETS:
        warning = TIER3_WARNING.get(name)  # Tier3 市场附加风险提示
        return name, warning

    # 都不匹配，抛出错误
    all_markets = sorted(ALL_SUPPORTED_MARKETS) + sorted(EU_MEMBER_STATES)
    supported_codes = sorted(CODE_TO_MARKET_NAME_MAP.keys())
    raise ValueError(
        f"❌ 不支持的目标市场：「{raw_input}」\n"
        f"支持的市场（含欧盟成员国）：{sorted(ALL_SUPPORTED_MARKETS)}\n"
        f"或输入欧盟任意成员国，如「德国」「法国」\n"
        f"也支持英文市场代码（大小写不敏感）：{supported_codes}"
    )


def resolve_category(raw_input: str) -> tuple[str, str | None]:
    """
    解析用户输入的产品品类名称，支持：
      - 中文标准品类名（如"充电宝"）
      - canonical 英文名（如"portable power bank"）
      - 常见英文口语化别名（如"powerbank"/"power bank"/"portable charger"，
        大小写不敏感）
    返回：(标准中文品类名, 附加提示信息 or None)

    实际解析逻辑委托给 config_loader.resolve_category_alias()——
    CATEGORY_REGISTRY 才是唯一权威数据源，这里只负责"查不到时怎么报错"
    这个和 UI/CLI 呈现相关的职责，与 resolve_market() 的分工方式一致。
    """
    resolved = resolve_category_alias(raw_input)
    if resolved is not None:
        _canonical, name_zh = resolved
        return name_zh, None

    all_aliases = sorted({
        alias
        for info in CATEGORY_REGISTRY.values()
        for alias in [info["name_zh"]] + info["aliases"]
    })
    raise ValueError(
        f"❌ 不支持的产品类别：「{raw_input}」\n"
        f"当前支持（中文标准名）：{SUPPORTED_CATEGORIES}\n"
        f"也支持常见英文别名/canonical名（大小写不敏感），例如：{all_aliases}"
    )


def node_input(state: RegPilotState) -> RegPilotState:
    """
    输入节点
    读取：target_market, product_category（由 main.py 传入）
    写入：标准化后的市场名称和品类，校验失败则终止流程
    """

    raw_market = state.get("target_market", "")
    raw_category = state.get("product_category", "").strip()

    # 解析市场（含欧盟成员国映射）
    market, market_note = resolve_market(raw_market)
    if market_note:
        print(market_note)

    # 解析品类（含中英文 canonical 双向映射）
    category, category_note = resolve_category(raw_category)
    if category_note:
        print(category_note)

    print(f"✅ 输入节点完成 — 市场：{market}，品类：{category}")

    return {
        **state,
        "target_market": market,
        "product_category": category,
    }