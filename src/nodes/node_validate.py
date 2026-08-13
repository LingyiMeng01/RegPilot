"""
验证节点 — node_validate.py
职责：对 retrieved_regulations 的每条原始结果，从四个维度加权评分，
      标注状态（normal / attention / expired），输出 validated_regulations。

══════════════════════════════════════════════
评分架构（本版本）
══════════════════════════════════════════════

  最终 confidence = Σ(维度得分 × 维度权重)，满分 100 分

  维度              权重    评分方式
  ─────────────────────────────────────────
  来源权威性         30%    读取 node_retrieve 已计算的 authority_score（S/A/B/C）
  法规效力层级       30%    三层处理：URL黑名单→关键词匹配→兜底LLM分类
  差异化时效性       25%    按法规类型设不同阈值（纯代码）
  语义相关性         15%    LLM 判断（仅对 S/A 级来源调用）

  权重设定依据（面试解释用）：
    来源权威性（30%）：决定信息本身是否可信。
      从原来35%下调至30%：include_domains 已保证大多数结果来自官方域名，
      来源权威性的区分度降低（几乎都是S/A级），让出5%给语义相关性。
    效力层级（30%）：决定这条法规是否构成强制约束，是最核心的法规属性。
      "这是条例还是指南"决定了出口商的合规义务性质。
    时效性（25%）：超期意味着需要核实，但法规主体框架通常稳定，不一定失效。
      所以时效性是"建议核实"信号，不是"直接否定"信号，权重相对低。
    语义相关性（15%）：从原来10%上调至15%。
      include_domains 生效后来源权威性区分度降低，让出权重给语义相关性，
      使不相关内容（导航页、其他品类法规）在总分上更明显地被压低。
      配合 determine_status 的双重确认硬规则，共同拦截噪音页面。

  score_regulation_level 三层处理：
    第一层（URL黑名单）：零成本拦截搜索结果页/词汇表/导航页等结构性噪音，给5分。
    第二层（关键词匹配）：零成本覆盖绝大多数法规原文，命中即返回对应层级。
    第三层（兜底LLM）：仅在前两层都未命中时触发（如JRC报告、EC工作文件），
      LLM判断"文件类型"（独立于 score_relevance 的"内容相关性"判断）。

  注意：时效性的"预警阈值"针对的是检索内容的描述准确性，
        而非法规本身的有效性。法规本身的有效期由官方废止通告决定，
        本系统无法自动判断；但不同类型页面的内容腐烂速度不同，
        差异化阈值给出"建议人工核实"的提示，是更诚实的实现方式。

══════════════════════════════════════════════
状态阈值
══════════════════════════════════════════════

  confidence >= 75  → normal    ✅（直接进入报告）
  50 ~ 74           → attention ⚠️（报告中标注「建议核实」）
  < 50              → expired   ❌（触发 node_reflect 二次搜索）

  注意：C 级来源（authority_score=0）是硬规则前置：
        无论其他维度得多高，直接标记 expired，不进入加权计算。
        理由：来源本身不可信，加权后的数字也没有意义。

══════════════════════════════════════════════
可扩展方向
══════════════════════════════════════════════

  - 【V2】启用 score_applicability()：读取 State 中的 product_params 字段，
    判断法规适用范围是否覆盖当前产品规格（电压/容量/无线功能等）
    启用时：将 WEIGHTS 中注释掉的 applicability 解开，并按比例缩减其他权重
  - 接入页面真实发布日期 API，替代从 snippet 提取年份的启发式方法
  - 将语义评分结果缓存，避免同一 snippet 重复调用 LLM
  - 支持按市场自定义时效阈值（如沙特市场法规更新更快，阈值应更短）
"""

import re
import os
import time
from datetime import datetime
from src.state import RegPilotState, RawRegulationItem, RegulationItem, make_regulation_item
from src.llm_client import ask_regpilot
from src.utils.log_format import truncate_title
from src.utils.llm_audit import should_audit, should_audit_confidence, record_relevance_audit, set_audit_round


# ══════════════════════════════════════════════
# 权重配置（集中在一处，改权重只改这里）
# ══════════════════════════════════════════════

WEIGHTS = {
    "authority":         0.30,   # 来源权威性
    "regulation_level":  0.30,   # 法规效力层级
    "recency":           0.25,   # 差异化时效性
    "relevance":         0.15,   # 语义相关性
    # "applicability":   0.15,   # 【V2 待启用】适用范围匹配度
    #                             # 启用时：将上方四个权重各乘以 0.85，使总和仍为 1.0
}


# ══════════════════════════════════════════════
# 模型档位常量（修复此前model硬编码导致pro从未被调用的问题）
# ══════════════════════════════════════════════
MODEL_FAST = "deepseek-v4-flash"   # 速评通道：粗筛未过 + 无身份标签的条目
MODEL_FULL = "deepseek-v4-pro"     # 精评通道：其余所有S/A级条目（原有语义评分的真实档位）


# 速评通道prompt：与FULL通道输出同一套1/2/3/4量表，仅精简指令长度，
# 不引入独立分数映射——两通道产出天然同量纲、同语义，determine_status()
# 的硬规则（relevance<=0 / ==60.0）无需区分通道来源。
FAST_RELEVANCE_PROMPT_TEMPLATE = """判断以下检索结果与"{target_market}市场{product_category}出口合规"的相关性。

标题：{title}
摘要：{snippet}

分类规则：
1 - 直接相关：明确针对该品类的法规/标准
2 - 间接相关：涉及但非专门针对该品类
3 - 信息不足：内容太简短，无法判断
4 - 明确无关：确定属于其他领域

只输出数字 1、2、3 或 4，不输出任何其他内容。"""


# 状态阈值（满分100分制）
THRESHOLD_NORMAL    = 75
THRESHOLD_ATTENTION = 50

# needs_human_review=True 时，confidence 的上限（强制进入 attention 区间）
HUMAN_REVIEW_CAP = 74

# 语义评分 LLM 开关（False = 跳过 LLM，节省成本/加快调试）
ENABLE_RELEVANCE_SCORING = True


# ══════════════════════════════════════════════
# 机构名称映射表（域名 → 中文机构名）
# ══════════════════════════════════════════════

# ── 改动：不再手工维护，直接从 markets.yaml 动态汇总 ──
# 此前这里是硬编码字典，是从 markets.yaml 复制出来的快照，
# 曾经漏掉 unece.org / webstore.iec.ch / cenelec.eu 三个域名（两套系统不同步的bug）。
# 现在唯一数据源是 markets.yaml，node_validate.py 只读不维护。
from src.config_loader import get_official_domain_map, get_document_model_for_domain, get_regulation_meta

DOMAIN_TO_AUTHORITY = get_official_domain_map()


def _ask_llm_choice(
    prompt: str,
    system_prompt: str,
    valid_choices: set,
    max_retries: int = 1,
    temperature: float = 0.0,
    max_tokens: int = 10,
    model: str = "deepseek-v4-flash",  # ← 新增，默认值＝原硬编码值，向后兼容
    call_tag: str = None,  # ← 新增
    timeout: float = 15.0,  # ← 从函数体内硬编码改为可传参
) -> tuple:
    """
    通用LLM单字符选择调用，带解析失败重试。

    temperature/max_tokens 默认值就按"分类任务"的严格约束来设：
      temperature=0（确定性输出，减少格式漂移）
      max_tokens=10（不给模型"多说一句解释"的空间）
    这两个默认值配合 llm_client.ask_regpilot 新增的可覆盖参数，
    从源头降低 parse_failed 的发生概率，和下面的重试逻辑互为补充：
    一个管"少犯错"，一个管"犯错了怎么办"。

    设计动机（解决"兜底分数掩盖解析失败"问题）：
      原来的写法是"调用一次，解析失败就直接给默认分"，导致默认分和LLM真实
      评估结果混在同一个字段里，report节点/下游逻辑无法区分"这是评估过的
      30分"还是"这是解析失败随便填的30分"。
      现在改为：调用失败或输出格式不对 → 重试一次（并在prompt里追加更严格的
      格式要求）→ 仍然失败才返回 None，由调用方决定兜底分数，同时必须
      显式打上 status="parse_failed" 标记，不能让下游把它当正常结果用。

    返回：(合法选项字符 或 None, 最后一次原始输出, 实际尝试次数)
      - 第1项非None：说明最终拿到了合法的LLM判断结果（无论是否重试过）
      - 第1项为None：说明重试后仍未拿到合法输出，调用方必须走"解析失败"分支

    model: 使用的DeepSeek模型。默认 flash（原有行为不变，level_classify 沿用）。
        score_relevance 的 full 通道会显式传入 "deepseek-v4-pro"——这是本次
        修复的核心：此前 model 被硬编码在函数体内，调用方无法覆盖，导致
        全部单选题式LLM调用（含理应更谨慎的语义相关性判断）实际上从未真正
        用过 pro，是此前"pro调用量异常低"的直接原因，而非路由设计的副作用。
    call_tag: 透传给 ask_regpilot 做调用埋点，不传则不记录。
    """
    last_raw = ""
    total_attempts = max_retries + 1

    for attempt in range(1, total_attempts + 1):
        try:
            raw = ask_regpilot(
                user_question=prompt,
                system_prompt=system_prompt,
                temperature=temperature,
                max_tokens=max_tokens,
                max_retries=0,   # ← 重试收口到外层，避免 2×3=6 次嵌套调用
                model=model,  # ← 纯单字符分类任务，不需要 v4-pro 的推理能力，flash 更快更省
                thinking=False,              # ← 显式关闭 thinking：分类任务不需要思维链，
                                             #   且 thinking 开启会和小 max_tokens 冲突导致 content 为空
                                             #   （2026-06 修复过的真实 bug：语义评分/效力分级 25/28 条 parse_failed，
                                             #   根因是 thinking 模式下 reasoning_content 吃满了 max_tokens=10 的预算，
                                             #   content 永远为空但不抛异常。此处显式声明，不依赖 llm_client 默认值）
                # ← 2026-07 问题2修复：快分类调用不需要 30s 的默认超时——
                # 正常响应在1~3秒内返回，失败了也有兜底分数兜底，早点放弃早点降级，
                # 避免58次串行调用里一旦有几次失败就整体拖慢很久。
                timeout=timeout,
                call_tag=call_tag,
            )
        except Exception as e:
            last_raw = f"[调用异常: {e}]"
            if attempt < total_attempts:
                # ← 2026-07 问题2修复：连接类错误常是瞬时抖动，重试前给1秒喘息，
                # 而不是无缝立即重试——立即重试大概率撞上同一波瞬时拥堵。
                time.sleep(1)
                continue
            else:
                break

        last_raw = raw
        choice = raw.strip()[:1]
        if choice in valid_choices:
            return choice, raw, attempt

        if attempt < total_attempts:
            prompt = prompt + "\n\n（上一次输出格式不正确，请只输出一个数字本身，不要输出任何文字、标点、解释或换行。）"

    return None, last_raw, total_attempts


# ══════════════════════════════════════════════
# 维度一：来源权威性（35分）
# ══════════════════════════════════════════════

def score_authority(item: RawRegulationItem) -> float:
    """
    来源权威性评分（0~100 分）

    直接读取 node_retrieve 已计算写入的 authority_score 字段。
    node_retrieve 里的 AUTHORITY_SCORE_MAP：S=100, A=80, B=50, C=0

    C 级来源（score=0）会触发后续的硬规则前置过滤，
    不进入加权求和，直接标记 expired。
    """
    return float(item.get("authority_score", 0))


# ══════════════════════════════════════════════
# 维度二：法规效力层级（30分）
# ══════════════════════════════════════════════

# 法规效力等级关键词映射
# 匹配优先级：从上到下，第一个命中的为准
# 注意：四级兜底规则（keywords=[]）已移除，由 score_regulation_level 第三层LLM处理
REGULATION_LEVEL_RULES = [
    # 一级（100分）：顶层强制立法，直接约束出口商
    {
        "score": 100,
        "label": "顶层强制立法",
        "keywords": [
            "regulation (eu)", "directive", "法規", "省令",
            "2023/1542", "2023/988", "2014/30", "2011/65", "1907/2006",
            "cfr part", "act ", "法令", "ordinance",
            "규정", "규칙",              # 韩语：规定、规则
            "lei ", "decreto",           # 葡语：法律、法令（巴西）
            "نظام", "لائحة",             # 阿拉伯语：规定、条例（沙特）
        ]
    },
    # 二级（80分）：强制技术标准，必须满足才能通过认证
    {
        "score": 80,
        "label": "强制技术标准",
        "keywords": [
            "en iso", "en iec", "iec ", "iso ", "jis ", "bs en",
            "as/nzs", "kc ", "kn ", "tis ", "is/iec",
            "ul 2056", "ul 62368", "un 38.3",
            "harmonised standard", "harmonized standard", "协调标准",
            "mandatory standard", "강제 표준",
        ]
    },
    # 三级（60分）：官方指南/FAQ，有参考价值但非强制
    {
        "score": 60,
        "label": "官方指南/FAQ",
        "keywords": [
            "guidance", "guide", "guideline", "faq", "q&a",
            "指南", "ガイド", "가이드",
            "summary", "overview", "factsheet",
            "circular", "notice", "advisory",
        ]
    },
    # 四级は削除 → 兜底逻辑移至 score_regulation_level 第三层（LLM分类）
]


# ── URL黑名单：结构性噪音页面 ──
#
# 设计原则：这里收录的是"URL模式能稳定识别"的功能页，
# 而不是靠内容判断的页面。功能页的URL特征跨域名通用，
# 不需要为每个市场单独维护。
#
# 注意：内容性噪音（其他品类的法规文件，如GPP for Computers）
# URL结构和目标法规完全一样，无法靠URL识别，靠score_relevance的LLM过滤。
URL_NOISE_PATTERNS = [
    # 搜索功能页：数据库检索界面，不含法规内容
    "search.html", "/search?", "?query=", "?text=", "?scope=",
    # 公报导航页：EUR-Lex每日公报浏览入口
    "oj/daily-view", "oj/index", "/oj/direct-access",
    # ELI注册表/词汇：法规标识符系统的工具页
    "/eli-register/", "/eli-register",
    # 网站关于/欢迎页
    "/content/welcome", "about.html", "/about-us", "/about/",
    # 词汇表/帮助
    "/glossary", "/help/", "/sitemap",
    # 用户账号/订阅
    "/rss", "/feed", "/subscribe", "/account",
    # 默认导航页（通常是站点首页或分类入口）
    "default.html",
    # 工作文件年度索引
    "/publications/working-documents",
    # Access2Markets介绍页（跨语言版本通用）
    "what-access2markets",
]


# 新代码（替换为）：
# ── 已移除：STUDY_REPORT_KEYWORDS ──
#
# 原设计：人工维护"研究报告特征词"列表，命中后将 level_score 从100降到60。
# 废弃原因：本质上是用规则系统解决语义判断问题，每个市场都需要单独维护词表，
#           欧委会有 COM/Brussels/final，日本有省令/通达，韩国有告示/훈령，
#           人工穷举不可持续，且跨语言效果差。
#
# 现设计：在 REGULATION_LEVEL_CLASSIFY_PROMPT 中直接指导LLM区分
#         "文件本身是法规" 和 "文件在引用/研究某法规"，
#         语义判断由LLM承担，跨市场、跨语言均有效。


# ── 兜底LLM分类提示词 ──
#
# 职责说明（与 RELEVANCE_PROMPT_TEMPLATE 的区别）：
#   RELEVANCE_PROMPT_TEMPLATE 问的是：这个页面和充电宝出口合规有没有关系？（内容相关性）
#   REGULATION_LEVEL_CLASSIFY_PROMPT 问的是：这是什么类型的法规文件？（法规属性分类）
#   两个问题完全独立，不能合并成一个LLM调用，各自负责不同的评分维度。
#
# 触发时机：仅在URL黑名单和关键词匹配都没有命中时调用（约占20-30%的条目）。
# 典型触发场景：JRC技术报告、EC工作文件、产品数据库条目、碳足迹计算规范等，
#               这类页面没有明显的"Regulation"/"Directive"/"guidance"等关键词，
#               但内容属性差异很大，关键词无法判断，需要LLM读取标题和摘要来分类。
# 新代码：
REGULATION_LEVEL_CLASSIFY_PROMPT = """
你是一个法规文件分类专家。请判断以下页面属于哪种类型。

页面标题：{title}
页面摘要：{snippet}
页面来源域名：{domain}

分类规则（严格执行，只能选一个）：

1 - 法规/指令/标准原文：政府或标准机构颁布的正式文本本身，对企业有直接强制约束力
    【判断要点】这份文件本身就是那部法规，而不是在研究、引用或分析它
    正例：EU Regulation 2023/1542全文、Low Voltage Directive条文、IEC 62133-2标准文本、
          日本省令、韩国KC认证法规原文、巴西ANATEL决议原文
    反例：对某指令的评估研究报告、引用了"Regulation (EU)"字样的通知文件、
          标题含 COM(20XX)、"Brussels,"、"Notification under Article"、
          "Study in support of"、"Impact Assessment" 的欧委会工作文件

2 - 强制技术标准原文：通过认证必须满足的技术规范文件本身
    【判断要点】是标准文件本身，不是关于该标准的解读或研究
    例如：IEC标准、EN标准、ISO标准、JIS标准、AS/NZS标准、GB强制标准正文

3 - 官方指南或解释性文件：官方发布的参考性/研究性文件，非法规本体
    例如：Guidance document、FAQ、政策解读、官网摘要页（summary）、
          通知文件（Notification）、工作文件（Working Document/Staff Working Document）、
          研究报告（Study/Report/Technical Report）、影响评估（Impact Assessment）、
          机构年度工作计划（Commission Work Programme、Working documents XXXX）、
          标准开发草案（Preliminary draft）、引用了法规但本身是分析性质的PDF

4 - 网站功能页或无关内容：不含实质法规内容的页面
    例如：数据库首页、搜索结果页、词汇表、关于本网站、站点导航、
          贸易数据库品类导航页（如Access2Markets机械与技术产品入口）、
          年度工作文件索引页、其他产品类别的法规（电脑、纺织品、食品、汽车等）

只输出数字 1、2、3 或 4，不输出任何其他内容。
"""

# 兜底LLM分类结果映射：LLM输出数字 → (分数, 标签)
LEVEL_CLASSIFY_SCORE_MAP = {
    "1": (100.0, "顶层强制立法"),
    "2": (80.0,  "强制技术标准"),
    "3": (60.0,  "官方指南/FAQ"),
    "4": (5.0,   "网站功能页"),   # 5分而非0分：给极小容错空间，防止LLM误判完全摧毁有效条目
}


def score_regulation_level(item: RawRegulationItem) -> tuple[float, str]:
    """
    法规效力层级评分（0~100 分），三层处理：

    第一层：URL黑名单拦截（零LLM成本，拦截结构性噪音）
      命中 URL_NOISE_PATTERNS 中任意模式 → 直接返回5分"网站功能页"
      原理：搜索结果页/词汇表/导航页的URL特征跨域名通用，不需要读取内容

    第二层：关键词快速预判（零LLM成本，仅处理二级/三级明确特征词）
      跳过一级关键词（regulation/directive等）：这类词可能出现在引用文件标题里，
      需要LLM做语义区分；二级（iec/iso）和三级（guidance/faq）特征明确，直接返回。

    第三层：兜底LLM分类（有成本，仅在前两层都未命中时触发）
      典型触发场景：JRC技术报告、EC工作文件、碳足迹规范等无明显关键词的页面
      LLM问的是"这是什么类型的文件"，和 score_relevance 问的"这和目标产品是否相关"
      是两个独立问题，分别负责"效力层级"和"内容相关性"两个不同维度

    设计原则：LLM承担所有一级（顶层强制立法）判断 + 无法归类时的兜底，
      控制单条目最多2次LLM调用
      （score_relevance 1次 + 本函数最多1次）
    """
    url     = item.get("source_url", "").lower()
    name    = item.get("name",    "").lower()
    snippet = item.get("snippet", "").lower()
    domain  = item.get("domain",  "")
    text    = name + " " + snippet

    # ── 第一层：URL黑名单拦截 ──
    if any(pattern in url for pattern in URL_NOISE_PATTERNS):
        return 5.0, "网站功能页", "rule_skip"

    # ── 第二层：关键词快速预判（仅处理特征极明确的情况） ──
    #
    # 设计原则：第二层不再做"是法规 vs 引用法规"的区分判断，
    # 那个语义问题交给第三层LLM处理，跨市场跨语言更稳定。
    # 第二层只保留"特征极明确、误判风险极低"的关键词：
    #   - 二级标准词（iec/iso/en iso等）：标题出现即可确认是技术标准，无歧义
    #   - 三级指南词（guidance/faq/summary等）：标题出现即可确认是参考性文件，无歧义
    # 一级"顶层强制立法"不在这里判断，因为"Regulation (EU)"可能出现在引用文件标题里，
    # 需要LLM做"是本体还是引用"的语义区分。
    for rule in REGULATION_LEVEL_RULES:
        if rule["score"] == 100:
            # 一级关键词跳过，交给LLM判断（避免引用文件被误判为法规本体）
            continue
        if any(kw.lower() in text for kw in rule["keywords"]):
            return float(rule["score"]), rule["label"], "rule_skip"

    # ── 第三层：兜底LLM分类（带重试） ──
    # 走到这里说明：不是明显的导航页（第一层），也没有命中任何法规关键词（第二层）
    # 典型案例：JRC技术报告、EC工作文件、产品数据库页面、碳足迹方法文件等
    if not ENABLE_RELEVANCE_SCORING:
        # LLM评分全局关闭时，回退到保守默认值（官方指南级别）——这是功能开关关闭，
        # 不是解析失败，所以status给rule_skip，不占用parse_failed语义
        return 40.0, "其他官方页面（LLM评分已关闭）", "rule_skip"

    prompt = REGULATION_LEVEL_CLASSIFY_PROMPT.format(
        title=item.get("name", ""),
        snippet=item.get("snippet", "")[:300],
        domain=domain,
    )

    choice, raw, attempts = _ask_llm_choice(
        prompt=prompt,
        system_prompt="你是法规文件分类专家，只输出数字1、2、3或4，不输出其他内容。",
        valid_choices={"1", "2", "3", "4"},
        max_retries=1,
        call_tag="level_classify",  # ← 新增
    )

    if choice is not None:
        score, label = LEVEL_CLASSIFY_SCORE_MAP[choice]
        if attempts > 1:
            label = f"{label}（重试后成功）"
        return score, label, "ok"

    # 重试后仍未拿到合法输出：明确标记parse_failed，40分只是兜底展示值，
    # 不代表"这是一份中等强度的官方页面"这个真实判断
    return (
        40.0,
        f"其他官方页面（LLM输出解析失败，原始输出：{repr(raw.strip()[:10])}，非真实分类结果）",
        "parse_failed",
    )


# ══════════════════════════════════════════════
# 维度三：差异化时效性（25分）
# ══════════════════════════════════════════════

# 按法规类型设定不同的预警阈值（单位：月）
# 阈值含义：检索内容的描述准确性预警点，不是法规本身的失效时间
#
# 面试解释：
#   顶层立法 → 60个月：EU Regulation等修订周期长，5年内页面描述通常仍准确
    # 顶层强制立法：60个月 —— 仅作为 document_model="static" 市场
    # （目前是 markets.yaml.RECENCY_MODEL_OVERRIDES.static 里列出的域名，如 IN/TH/BR 部分官网）
    # 的兜底阈值。多数市场的顶层立法走 _score_recency_top_law()，不经过这里。
#   实施细则 → 30个月：委员会授权法案更新频繁，2.5年需要核实
#   技术标准 → 24个月：IEC/EN标准每5年评审但常有interim amendment，2年需核实
#   指南通知 → 18个月：更新最频繁，1.5年后准确性风险明显上升
RECENCY_THRESHOLDS = {
    "顶层强制立法": 60,
    "强制技术标准": 24,
    "官方指南/FAQ": 18,
    "其他官方页面": 30,
}


def extract_year_from_snippet(item: dict) -> int | None:
    # ── 第零层：优先从 URL 路径提取年份 ──
    #
    # 适用场景：EUR-Lex 修订版链接，URL 已编码了最后修订日期，
    #   例如 /eli/reg/2023/1542/2025-07-31/eng → 应取2025，而非页面内容里的历史引用年份
    #
    # 匹配规则：URL 路径中形如 /2025-07-31/ 或 /2025/ 的年份片段
    #   用 r'/(\d{4})(?:-\d{2}-\d{2})?/' 匹配，取最大值（最新修订）
    url = item.get("source_url", "")
    if url:
        url_years = re.findall(r'/(\b20[12]\d\b)(?:-\d{2}-\d{2})?/', url)
        if url_years:
            return max(int(y) for y in url_years)

    # 优先读 Tavily 提供的 published_date
    published_date = item.get("published_date")
    if published_date:
        match = re.search(r'\b(201[0-9]|202[0-9])\b', str(published_date))
        if match:
            return int(match.group())

    # fallback：从 snippet 文本里提取
    snippet = item.get("snippet", "")
    matches = re.findall(r'\b(201[0-9]|202[0-9])\b', snippet)
    return max(int(y) for y in matches) if matches else None


def score_recency(item: RawRegulationItem, regulation_level_label: str) -> tuple[float, str]:
    """
    差异化时效性评分（0~100 分）

    顶层强制立法（level=顶层强制立法）不走年份衰减，改为按 document_model
    判断（见 _score_recency_top_law）；技术标准/指南/其他官方页面维持原有逻辑，
    这两类内容本身"经常修订更新"，年份衰减是合理假设，不存在方法论问题。
    """
    if regulation_level_label.startswith("顶层强制立法"):
        top_law_result = _score_recency_top_law(item)
        if top_law_result is not None:
            return top_law_result
        # 返回 None 表示该域名是 static 模型，落到下方通用年份衰减逻辑

    year = extract_year_from_snippet(item)

    if year is None:
        return 85.0, "无法提取日期"

    current_year = datetime.today().year
    age_months   = (current_year - year) * 12

    threshold = next(
        (v for k, v in RECENCY_THRESHOLDS.items() if regulation_level_label.startswith(k)),
        30,
    )

    if age_months < threshold:
        return 100.0, f"{year}年（在{threshold}个月预警期内）"
    elif age_months < threshold * 2:
        return 70.0, f"{year}年（超出{threshold}个月预警期，建议核实）"
    # ── 修改后 ──
    else:
        excess_periods = (age_months - threshold * 2) / threshold
        score = max(10.0, 40.0 - excess_periods * 5.0)
        # 年份粒度只能精确到年（extract_year_from_snippet 提不到月份），
        # age_months 永远是12的整数倍，而各档 threshold*2 也恰好是12的整数倍
        # （60/24/18/30 → 120/48/36/60），导致"刚好卡在严重超期分界点"这种情况
        # 会规律性出现，此时 excess_periods 精确为 0.0，若沿用"明显超期约X个周期"
        # 的措辞会显示"超期0.0个周期"，与"风险较高"的判断自相矛盾。
        # 分数计算本身没有问题（40分在此分界点合理），只调整这一档的文案表述，
        # 避免把"刚达到分界点"误读成"超期为0"。
        if excess_periods < 1.0:
            desc = (
                f"{year}年（页面年份距今约{age_months}个月，已达到预警期2倍时长"
                f"[{threshold * 2}个月]分界点，时效风险较高，建议核实）"
            )
        else:
            desc = f"{year}年（明显超期约{excess_periods:.1f}个预警周期，时效风险较高）"
        return round(score, 1), desc


def _score_recency_top_law(item: RawRegulationItem) -> tuple[float, str] | None:
    """
    顶层立法专用时效判断。返回 None 表示该域名是 static 模型，
    交还给 score_recency() 里的通用年份衰减逻辑处理。
    """
    domain = item.get("domain", "")
    model, pattern = get_document_model_for_domain(domain)

    if model == "living":
        return 95.0, "官方持续维护页面（living document），页面年份不代表法规内容已过期"

    if model == "versioned":
        url = item.get("source_url", "")
        if pattern and re.search(pattern, url):
            return 100.0, "官方合并版本（consolidated text），当前生效全文"
        return 80.0, "官方原始公布版，建议核对是否存在更新的官方合并版本"

    return None  # model == "static"


# ══════════════════════════════════════════════
# 维度四：语义相关性（10分）
# ══════════════════════════════════════════════

# 身份确认上下文块——仅在 regulation_meta 非空时渲染，插入
# RELEVANCE_PROMPT_TEMPLATE 的 {identity_context} 占位符。regulation_meta
# 为 None 时该占位符渲染为空字符串，prompt 与改动前逐字节一致，不影响
# 任何已有调用方（含 fast 通道——fast 通道不使用这个模板）。
#
# 拆成两套文案（2026-07 新增，LVD_2014_35 案例排查）：
#   markets.yaml 里部分法规通过 status=="disputed" 标注了已知的适用范围
#   争议（如LVD电压阈值不覆盖低压设备）。这类法规的 relevance=0 判分
#   可能本身就是正确的合规判断，不是LLM误判——如果沿用非disputed那套
#   "适用性已确认，不要重新猜测，应选1"的强指令，会把一个合理的谨慎
#   判断强行掰成错误的"直接相关"，在修复EMC/WEEE这类真误判的同时，
#   对LVD这类真实存在争议的法规引入新的误判方向。
#   两套模板都提供身份信息，区别在于"要不要引导模型倾向选1"这一点上。
IDENTITY_CONTEXT_TEMPLATE = """
【身份确认信息】该候选已通过强身份信号（法规编号/来源标签）确认属于规划清单中的
「{name}」（{category}）。适用说明：{notes}
你现在要判断的是：下面这段摘要是否确实是该法规的有效正文内容，而不是重新判断
该法规本身是否适用于目标产品——法规适用性已经确认过了。
"""

IDENTITY_CONTEXT_DISPUTED_TEMPLATE = """
【身份确认信息】该候选已通过强身份信号（法规编号/来源标签）确认属于规划清单中的
「{name}」（{category}）。
⚠️ 该法规的适用范围存在已知争议：{notes}
这意味着"这条摘要属于该法规正文"和"该法规确实适用于目标产品"是两件事——
前者已经确认，后者仍然存在合理的专业分歧，不能仅因为身份已确认就默认给出
最高档判断。
请结合摘要内容和上述适用说明谨慎判断：如果摘要内容支持"目标产品不在争议
的适用范围内"，选2（间接相关）或4（明确无关）都是合理选项；如果摘要内容
明确支持适用，仍可选1。
"""

RELEVANCE_PROMPT_TEMPLATE = """
你是一个出口合规审核专家，任务是判断以下页面是否对「{target_market}」市场的「{product_category}」出口合规有直接参考价值。

{identity_context}
页面标题：{title}
页面摘要：{snippet}

判断标准（严格执行，必须选且只能选一个数字）：
1 - 直接相关：页面明确涉及该产品在该市场的「现行有效」强制法规、认证要求或测试标准
    例如：GPSR 2023/988 要求、Battery Regulation 2023/1542 合规、KC 认证流程
    若上方提供了【身份确认信息】，且本页摘要确实是该法规的正文/官方页面片段
    （即使片段本身未出现品类关键词），也应选1——适用性已经确认过，不要重新猜测。
2 - 间接相关：页面涉及相关领域但不够精准
    例如：通用的欧盟法规数据库首页、法规摘要索引、无具体要求的概述页
          或页面讨论的是具体技术条款/合规要求，但缺少足够上下文判断其是否
          属于目标市场的相关法规体系（且没有提供【身份确认信息】）
3 - 信息不足：摘要内容太少或太模糊，无法判断是否与目标产品相关
    例如：只有标题没有正文摘要、摘要是网站导航文字、摘要语言不可读
4 - 明确无关：页面内容确定属于其他领域，或虽涉及目标产品但研究对象已被废止或取代
    在选4之前，请先自问：这段内容是否明确讨论了与目标产品完全不同的领域
    （如食品、纺织品、医疗器械）？如果只是没有直接提到目标品类名称，但内容
    本身是具体的技术条款，且没有提供【身份确认信息】，应选2而非4。
    例如：AI法规、食品安全法规、纺织品指令、针对电脑/汽车/医疗器械的专项法规、
          原材料供应链研究报告、公共采购标准、Ecolabel标准制定文件、
          贸易数据库的通用品类导航页（如 Access2Markets 的机械与技术产品入口、
          产品类别索引页）、机构的年度工作计划或工作文件索引页（如 
          "Working documents 2026"、"Commission Work Programme"）、
          针对已被新法规取代的旧法规的评估研究报告

关键区分：
  - 选3（信息不足）：你不确定，因为信息太少
  - 选3（信息不足）：你不确定，因为信息太少（文本质量问题——看不清楚）
  - 选2（间接相关）：内容够读懂，但不确定是否精准适用于目标产品/市场
  - 选4（明确无关）：你很确定，因为内容明显属于其他领域
  - 注意：若页面研究的是已被更新法规取代的旧法规（如已废止指令的评估报告），
          即使内容涉及目标产品，也选4——旧法规的研究对当前合规决策无参考价值
  - 若上方提供了【身份确认信息】，你的任务是核实摘要是否确实是该法规的有效
    正文内容（而非无关跑题内容、失效链接或索引导航页），不是重新判断该法规
    本身是否适用——法规适用性已经确认过了。

只输出数字 1、2、3 或 4，不输出任何其他内容。
"""

# 语义评分映射（0~100分）
#
# 四档设计：
#   1（直接相关）  → 100分：高度匹配，直接进入报告
#   2（间接相关）  →  60分：部分匹配，进入报告但标注建议核实
#   3（信息不足）  →  30分：无法判断，不触发硬性过滤，进 attention 供人工核实
#   4（明确无关）  →   0分：确定无关，触发硬性过滤直接 expired
#
# 3和4的区分是本版本的核心设计：
#   原版本只有"不相关"一档（0分），LLM无法区分"看不懂"和"确定无关"，
#   导致两种情况都被过滤（误伤真实法规）或都被保留（AI Act这类噪音进报告）。
#   拆分后：信息不足→保守保留（attention）；明确无关→直接过滤（expired）。
RELEVANCE_SCORE_MAP = {
    "1": 100.0,   # 直接相关
    "2":  60.0,   # 间接相关
    "3":  30.0,   # 信息不足（保守保留，进 attention）
    "4":   0.0,   # 明确无关（触发硬性过滤，进 expired）
}


# ══════════════════════════════════════════════
# 判分审计辅助（轨道C，详见 llm_audit.py）
# ══════════════════════════════════════════════

def _maybe_audit(
    item: RawRegulationItem, call_tag: str, raw_output: str, score: float, desc: str,
    disputed_threshold_overridden: bool = False,  # ← 新增：这条item的判分调用是否
                                           #   命中了 disputed_threshold_confirmed_ids
                                           #   （见 node_validate() 主循环调用处）。
                                           #   透传给 record_relevance_audit()，
                                           #   修复 label_audit.py 的误导性争议提示。
) -> None:
    """
    score_relevance() 内部调用，两个通道（fast/full）共用，避免重复代码。
    run_id 通过环境变量 REGPILOT_RUN_ID 获取（main.py 在调用 graph.invoke()
    前设置），未设置时退化为按天分组，保证不会因为忘记设置而报错或不记录。
    """
    has_regulation_id = bool(item.get("regulation_id"))
    trigger = should_audit(
        score=score,
        has_regulation_id=has_regulation_id,
        source_category=item.get("source_category"),
        authority_level=item.get("authority_level", "C"),
    )
    if trigger is None:
        return
    record_relevance_audit(
        run_id=os.getenv("REGPILOT_RUN_ID", datetime.today().strftime("%Y%m%d")),
        call_tag=call_tag,
        regulation_id=item.get("regulation_id"),
        name=item.get("name", ""),
        source_url=item.get("source_url", ""),
        domain=item.get("domain", ""),
        authority_level=item.get("authority_level", "C"),
        snippet=item.get("snippet", ""),
        llm_raw_output=raw_output,
        score=score,
        desc=desc,
        trigger_reason=trigger,
        disputed_threshold_overridden=disputed_threshold_overridden,
    )


def _maybe_audit_boundary(
    item: RawRegulationItem, confidence: float,
    disputed_threshold_overridden: bool = False,  # ← 新增：同 _maybe_audit()
) -> None:
    """
    边界分值审计——独立于 _maybe_audit()，在 calculate_confidence() 之后调用。
    修复：此前 should_audit() 内部拿 relevance_score（只可能是0/30/60/100）去跟
    THRESHOLD±5 比较，永远不会命中（详见 llm_audit.should_audit 文档字符串）。
    这里改用真正的加权后 confidence，且是独立记录现场（可能与 _maybe_audit()
    在同一条 item 上都触发，各自按各自的 trigger_reason 记一条，不去重合并——
    两者关心的问题不同：一个是"身份信号冲突"，一个是"分数在临界点摇摆"）。
    """
    trigger = should_audit_confidence(confidence)
    if trigger is None:
        return
    record_relevance_audit(
        run_id=os.getenv("REGPILOT_RUN_ID", datetime.today().strftime("%Y%m%d")),
        call_tag="confidence_boundary",
        regulation_id=item.get("regulation_id"),
        name=item.get("name", ""),
        source_url=item.get("source_url", ""),
        domain=item.get("domain", ""),
        authority_level=item.get("authority_level", "C"),
        snippet=item.get("snippet", ""),
        llm_raw_output="(N/A：本记录是confidence边界触发，非单次LLM调用现场)",
        score=confidence,
        desc=f"综合confidence={confidence:.1f}，落在阈值临界±{5}分内",
        trigger_reason=trigger,
        disputed_threshold_overridden=disputed_threshold_overridden,
    )


def _build_identity_context(regulation_meta: dict | None) -> str:
    """
    纯函数，不涉及LLM调用：根据 regulation_meta 是否为空、status 是否为
    disputed，选择对应模板并渲染。抽出来是为了能被 TestHardRuleInvariants
    直接单元测试（不需要mock LLM），覆盖"disputed法规不应该被引导选1"
    这条规则，避免它只能靠人工跑一次真实pipeline才能验证到。
    """
    if not regulation_meta:
        return ""
    template = (
        IDENTITY_CONTEXT_DISPUTED_TEMPLATE
        if regulation_meta.get("status") == "disputed"
        else IDENTITY_CONTEXT_TEMPLATE
    )
    return template.format(
        name=regulation_meta.get("name", ""),
        category=regulation_meta.get("category", "其他"),
        notes=regulation_meta.get("notes") or "（无额外说明）",
    )


def score_relevance(
    item: RawRegulationItem,
    product_category: str,
    target_market: str,
    regulation_meta: dict | None = None,   # ← 新增：已确认身份时的法规元数据
                                            #   （来自 markets.yaml，由调用方按
                                            #   item["regulation_id"] 查出后传入）
    disputed_threshold_overridden: bool = False,  # ← 新增（2026-08）：调用方
                                            #   传入的 regulation_meta 是否已因
                                            #   命中 disputed_threshold_confirmed_ids
                                            #   被覆盖为 status=None。仅用于透传给
                                            #   _maybe_audit()/_maybe_audit_boundary()
                                            #   的审计记录，不影响任何打分逻辑本身——
                                            #   regulation_meta 参数已经是覆盖后的
                                            #   结果，本参数只是"覆盖发生过"这件事
                                            #   本身的旁路标记，供 label_audit.py
                                            #   判断是否还应该展示争议提示。
) -> tuple[float, str, str]:
    """
    语义相关性评分（0~100 分）

    触发条件：仅对 S/A 级来源调用 LLM（B/C 级不调用，逻辑不变）。

    regulation_meta：仅在有值时影响 full 通道的 prompt（插入身份确认上下文，
      见 IDENTITY_CONTEXT_TEMPLATE）。为 None 时 prompt 与改动前完全一致。
      fast 通道不使用这个参数——fast 通道的触发条件本来就是 regulation_id
      为空（见下方 use_fast_tier 判断），不可能有身份信息可传。
      注意：本函数是否走 fast/full 通道，判断依据仍是 item.get("regulation_id")
      （即调用方是否在 item 本身写入了 regulation_id），与本参数彼此独立——
      node_reflect.py 会出现"item 本身不带 regulation_id（保持恒定 full 通道
      的既有设计），但仍显式传入 regulation_meta"这种组合，这是有意为之。

    ══ 双档路由（本次新增）══
    触发 fast 通道的条件（同时满足）：
      - title_prefilter_passed == False（第2层粗筛判定标题/摘要不含品类关键词）
      - regulation_id 为空（第1层身份未确认——若已确认身份，即使标题粗筛未过，
        仍优先信任强信号走 full 通道，这是"弱信号不能覆盖强信号"原则的具体体现）
    其余情况一律走 full 通道（含此前所有S/A级条目的行为，向后兼容）。

    fast 通道：deepseek-v4-flash + 精简prompt。
    full 通道：deepseek-v4-pro + 完整prompt（此前因 _ask_llm_choice 硬编码model，
      这个通道实际上从未真正调用过pro，本次一并修复）。
    两通道输出同一套1/2/3/4量表，区别仅在模型档位和prompt详略，不产出任何代理数值。

    fast 通道解析失败时不返回兜底值，直接升级到 full 通道重新评估——
    合规场景下不允许任何条目因"评估未成功"被静默降级处理。

    返回三元组：(score, desc, status)
      status: "ok" | "rule_skip" | "parse_failed"
        "parse_failed" 仅在 fast+full 两通道均未拿到合法输出时出现。
    """
    if not ENABLE_RELEVANCE_SCORING:
        return 100.0, "语义评分已关闭（默认满分）", "rule_skip"

    authority_level = item.get("authority_level", "C")

    if authority_level == "B":
        return 60.0, "B级来源，跳过语义评分（默认部分相关）", "rule_skip"

    if authority_level == "C":
        return 10.0, "C级来源，跳过语义评分", "rule_skip"

    labels = {"1": "直接相关", "2": "间接相关", "3": "信息不足", "4": "明确无关"}
    title_prefilter_passed = item.get("title_prefilter_passed", True)
    has_regulation_id = bool(item.get("regulation_id"))
    use_fast_tier = (not title_prefilter_passed) and (not has_regulation_id)

    if use_fast_tier:
        fast_prompt = FAST_RELEVANCE_PROMPT_TEMPLATE.format(
            product_category=product_category,
            target_market=target_market,
            title=item.get("name", ""),
            snippet=item.get("snippet", "")[:300],   # 统一为300，与full通道一致
        )
        choice, raw, attempts = _ask_llm_choice(
            prompt=fast_prompt,
            system_prompt="你是合规文件审核专家，只输出数字 1、2、3 或 4，不输出任何其他内容。",
            valid_choices={"1", "2", "3", "4"},
            max_retries=1,
            model=MODEL_FAST,
            call_tag="relevance_fast",
            timeout=15.0,
        )
        if choice is not None:
            score = RELEVANCE_SCORE_MAP[choice]
            desc = f"{labels[choice]}（fast通道）" if attempts == 1 else f"{labels[choice]}（fast通道，重试后成功）"
            # ← 新增：审计埋点（不影响返回值，不改函数签名）
            _maybe_audit(item, "relevance_fast", raw, score, desc,
                         disputed_threshold_overridden=disputed_threshold_overridden)
            return score, desc, "ok"
        print(f"   ⚠️ fast通道解析失败，升级到full通道重新评估：{truncate_title(item.get('name',''), max_len=60)}")
        # 不 return，直接落入下方 full 通道逻辑

    # ── full 通道 ──
    identity_context = _build_identity_context(regulation_meta)

    prompt = RELEVANCE_PROMPT_TEMPLATE.format(
        product_category=product_category,
        target_market=target_market,
        title=item.get("name", ""),
        snippet=item.get("snippet", "")[:500],   # ← 300→500：node_retrieve.py/
                                                  # node_reflect.py 检索时已经存了
                                                  # 500~1000字，此前这里截回300字
                                                  # 是纯粹的信息浪费，不产生任何
                                                  # 额外Tavily/LLM成本。
        identity_context=identity_context,
    )

    choice, raw, attempts = _ask_llm_choice(
        prompt=prompt,
        system_prompt="你是合规文件审核专家，只输出数字 1、2、3 或 4，不输出任何其他内容。",
        valid_choices={"1", "2", "3", "4"},
        max_retries=1,
        model=MODEL_FULL,          # ← 关键修复点：此前隐式硬编码为flash
        call_tag="relevance_full",
        timeout=30.0,
    )

    if choice is not None:
        score = RELEVANCE_SCORE_MAP[choice]
        tier_note = "（升级后full通道）" if use_fast_tier else ""
        desc = f"{labels[choice]}{tier_note}" if attempts == 1 else f"{labels[choice]}{tier_note}（重试后成功）"
        # ← 新增
        _maybe_audit(item, "relevance_full", raw, score, desc,
                     disputed_threshold_overridden=disputed_threshold_overridden)
        return score, desc, "ok"

    return (
        30.0,
        f"LLM输出解析失败（fast+full两通道均异常，原始输出：{repr(raw.strip()[:20])}），非真实评估结果",
        "parse_failed",
    )


# ══════════════════════════════════════════════
# 【V2 预留插槽】适用范围匹配度（暂不启用）
# ══════════════════════════════════════════════

def score_applicability(item: RawRegulationItem, product_params: dict) -> float:
    """
    适用范围匹配度评分（0~100 分）

    【V2 待实现】
    当前版本：product_params 为空时返回 60（中性默认值）
    中性值的含义：不加分也不扣分，不影响其他维度对总分的判断方向

    V2 实现思路：
      读取 State 中的 product_params 字段（电压/容量/是否含无线充电等），
      调用 LLM 判断当前检索到的法规是否适用于该产品规格。
      启用时需同步更新 WEIGHTS，将 applicability 权重加入并重新归一化。
    """
    if not product_params:
        return 60.0   # 中性默认值，等同于「未知，不加分也不扣分」
    # V2: LLM 语义判断逻辑（待实现）
    return 60.0


# ══════════════════════════════════════════════
# 辅助函数
# ══════════════════════════════════════════════

def calculate_confidence(
    authority_score:  float,
    level_score:      float,
    recency_score:    float,
    relevance_score:  float,
) -> float:
    """
    加权求和计算最终 confidence（0~100 分）

    所有维度使用同一评分尺度（0~100），权重之和为 1.0，
    结果四舍五入到两位小数。

    将计算逻辑独立为函数的原因：
      方便单元测试（可直接传入各维度分数验证权重）；
      V2 添加 applicability 维度时只改这一个函数和 WEIGHTS 字典。
    """
    score = (
        authority_score  * WEIGHTS["authority"]        +
        level_score      * WEIGHTS["regulation_level"] +
        recency_score    * WEIGHTS["recency"]          +
        relevance_score  * WEIGHTS["relevance"]
    )
    return round(score, 2)


def determine_status(
    confidence:        float,
    authority_level:    str,
    relevance_score:    float,
    level_score:        float,
    source_category:    str | None = None,
    has_regulation_id:  bool = False,   # ← 新增（v4）
) -> str:
    """
    根据综合分数和硬规则确定条目最终状态。

    处理顺序：硬规则优先于阈值判断，按代码执行顺序排列。

    硬规则一：C级来源 → 直接expired。
      来源不可信时，加权后的数字本身也没有意义。

    硬规则二：LLM明确判「明确无关」（relevance=0）→ 直接expired。
      例外（v4新增）：has_regulation_id=True 时，说明这条结果已经通过
      node_identify 的强身份信号（source_tag直通/正则法规号匹配）确认了
      身份，属于规划节点认定的核心法规。relevance 是 LLM 对一段短 snippet
      的语义判断，本质是弱信号，不应对已确认的身份判定拥有清零/丢弃的效力
      ——降级为 attention（强制人工核实），而不是 expired。
      这不是给第2层新增否决权，也不是引入第二个否决点：determine_status()
      仍是唯一硬否决点，只是这唯一的否决点现在完整贯彻了架构文档第2节
      早已声明、但此前只在eval_tier路由层生效的原则——"弱信号不能覆盖强信号"。
      区别于"信息不足"（30分）：信息不足进 attention 供人工核实，本来就不
      触发此规则；本次改动只影响"relevance=0 且 has_regulation_id=True"
      这一种此前被误判的组合。

    硬规则三：URL黑名单命中（level_score=5）→ 直接expired。
      level=5 由 score_regulation_level 第一层赋予，是结构性判断，不被
      relevance 或身份信号救活——身份信号只对抗"relevance误杀"，
      不对抗"URL本身就是导航页/搜索页"这个结构性事实。

    硬规则四：B级来源低分（confidence < 65）→ 直接expired。
      第三方机构页面不应作为正式法规条目；65分门槛保留极少数高质量B级参考。

    硬规则四点五：U级来源（未知第三方，域名特征像检测机构但不在
      recognized_third_party 名单里）→ 强制 attention，不判 normal
      也不直接 expired。这类域名本质是"识别不出来，不代表不可信"，
      不该被当权威信息用（不能normal），但也不该被当垃圾信息杀掉
      （不能expired）——交给人工核实，同时也提示需要考虑把这个域名
      正式补进 markets.yaml 的 recognized_third_party。
    """
    # 硬规则一：C级来源直接过滤
    if authority_level == "C":
        return "expired"

    # 硬规则二：LLM明确判「明确无关」→ 直接expired（身份已确认时降级attention）
    if relevance_score <= 0:
        if has_regulation_id:
            return "attention"
        return "expired"

    # 硬规则三：URL黑名单命中（导航页/功能页）→ 直接expired
    if level_score <= 5:
        return "expired"

    # 硬规则四：B级来源低分直接过滤
    if authority_level == "B" and confidence < 65:
        if source_category == "standard_interpretation":
            return "attention"
        return "expired"

    # 硬规则四点五：U级来源强制attention，不参与normal/expired的常规判断
    if authority_level == "U":
        return "attention"

    # 硬规则五：「间接相关」且「非强制文件」→ 不进 normal，强制 attention
    if relevance_score == 60.0 and level_score <= 60.0:
        if confidence >= THRESHOLD_NORMAL:
            return "attention"

    if confidence >= THRESHOLD_NORMAL:
        return "normal"
    elif confidence >= THRESHOLD_ATTENTION:
        return "attention"
    else:
        return "expired"


def infer_expired_reason(
    status:          str,
    confidence:      float,
    authority_level: str,
    relevance_score: float,
    level_score:     float,
    source_category: str | None = None,
) -> str | None:
    """
    与 determine_status() 保持完全相同的规则顺序判断"这条 expired 具体是
    被哪一条硬规则命中的"，仅用于指标统计（噪音拦截分布），不影响状态判定本身。

    刻意不合并进 determine_status() 内部：determine_status() 的职责是
    "返回状态"，这个函数的职责是"状态已经是 expired 时，解释原因"——
    两者调用时机不同（后者只在 status=="expired" 时才有意义调用），
    合并会让 determine_status() 承担不必要的分支复杂度。

    返回 None 表示 status != "expired"，调用方不应该把 None 当成"未知原因"
    去展示，而是直接跳过（正常状态不需要原因）。
    """
    if status != "expired":
        return None

    if authority_level == "C":
        return "c_level_source"
    if relevance_score <= 0:
        return "relevance_zero"
    if level_score <= 5:
        return "url_blacklist"
    if authority_level == "B" and confidence < 65 and source_category != "standard_interpretation":
        return "b_level_low_score"
    # 兜底：常规阈值判断落入 expired（非硬规则触发，是加权分数本身低于50）
    return "low_confidence_threshold"


def extract_authority(item: RawRegulationItem) -> str:
    """
    从域名推断发布机构名称，未匹配时返回域名本身
    """
    domain = item.get("domain", "")
    for known_domain, authority in DOMAIN_TO_AUTHORITY.items():
        if known_domain in domain:
            return authority
    return domain if domain else "未知机构"


# ══════════════════════════════════════════════
# 节点主函数
# ══════════════════════════════════════════════

def node_validate(state: RegPilotState) -> RegPilotState:
    """
    验证节点主函数
    读取：retrieved_regulations, plan_metadata, target_market, product_category
    写入：validated_regulations
    """
    raw_items        = state.get("identified_regulations", [])  # ← 改动点：原读 retrieved_regulations
    plan_metadata    = state.get("plan_metadata", {})
    market           = state.get("target_market",    "未知市场")
    category         = state.get("product_category", "未知产品")
    product_params   = state.get("product_params",   {})   # V2 预留字段，当前为空

    # disputed_threshold 三态判断中已被数值阈值确认适用的法规集合——这些
    # 法规虽然 yaml 里 status=="disputed"，但不应再走下方 score_relevance()
    # 里的 disputed 展示模板（IDENTITY_CONTEXT_DISPUTED_TEMPLATE），
    # 而是当作普通法规正常评分展示。
    disputed_threshold_confirmed_ids = {
        r["id"] for r in plan_metadata.get("disputed_threshold_confirmed_regulations", [])
    }

    if not raw_items:
        raise ValueError("❌ 验证节点：identified_regulations 为空，请检查 node_identify 是否正常运行")

    # ← 新增：标记本轮审计记录为"首轮验证"，供 llm_audit.py 区分
    # node_validate（首轮）与 node_reflect（二次搜索）的判分记录
    set_audit_round("primary")

    print(f"⏳ 验证节点：开始验证「{market}」市场的 {len(raw_items)} 条检索结果...")
    print(f"   评分模式：加权求和（authority×{WEIGHTS['authority']} + "
          f"level×{WEIGHTS['regulation_level']} + "
          f"recency×{WEIGHTS['recency']} + "
          f"relevance×{WEIGHTS['relevance']}）")
    if ENABLE_RELEVANCE_SCORING:
        print(f"   语义评分：已开启（仅对 S/A 级来源调用 LLM）")

    validated    = []
    status_count = {"normal": 0, "attention": 0, "expired": 0}
    # C 级前置过滤计数，供调试判断 include_domains 是否生效
    c_level_count = 0

    for i, item in enumerate(raw_items, 1):

        authority_level = item.get("authority_level", "C")

        # ── 硬规则前置：C 级来源直接过滤 ──
        # 不进入加权计算，也不调用 LLM，直接标记 expired
        if authority_level == "C":
            c_level_count += 1
            status_count["expired"] += 1
            authority = extract_authority(item)
            validated.append(make_regulation_item(
                name=item.get("name", "未知标题"),
                authority=authority,
                source_url=item.get("source_url", ""),
                domain=item.get("domain", ""),
                snippet=item.get("snippet", ""),
                retrieved_date=item.get("retrieved_date", ""),
                is_official=False,
                status="expired",
                confidence=0.0,
                content_language=item.get("content_language", "en"),
                needs_human_review=item.get("needs_human_review", False),
                authority_level="C",
                regulation_id=item.get("regulation_id"),      # 白名单字段，必须显式透传
                source_category=item.get("source_category"),
                is_anchor_source=item.get("is_anchor_source", False),
                # is_forced_retain/retain_reason 不传 → 工厂默认 False/None，
                # C级过滤不涉及强制保留判断
                score_detail={
                    "authority_score":  0.0,
                    "level_score":      0.0,
                    "level_label":      "C级来源，前置过滤",
                    "level_status":     "rule_skip",
                    "recency_score":    0.0,
                    "recency_desc":     "C级来源，前置过滤",
                    "relevance_score":  0.0,
                    "relevance_desc":   "C级来源，前置过滤",
                    "relevance_status": "rule_skip",
                    "parse_failed":     False,
                    "hard_filter":      True,
                    "expired_reason":   "c_level_source",  # ← 新增
                },
            ))
            print(f"   [{i}/{len(raw_items)}] [C级过滤] {truncate_title(item.get('name', ''), max_len=90)}")
            continue

        # ── 硬规则前置：锚点来源直接跳过LLM打分 ──
        # 人工核实过的 known_url_anchors 数据，relevance 硬编码为满分，
        # 不再送 score_relevance()——note 字段信息量不足以支撑LLM正确判断
        # "这是官方标准目录页"，2026-07-08 debug 已证实（IEC 62368-1 案例）。
        # status/confidence 对齐 node_reflect.py 锚点兜底分支（同一语义，
        # 不应因为命中于首轮还是二次搜索而给出不同的可信度结论）。
        if item.get("is_anchor_source", False):
            authority = extract_authority(item)
            validated.append(make_regulation_item(
                name=item.get("name", "未知标题"),
                authority=authority,
                source_url=item.get("source_url", ""),
                domain=item.get("domain", ""),
                snippet=item.get("snippet", ""),
                retrieved_date=item.get("retrieved_date", ""),
                is_official=True,
                status="attention",
                confidence=85.0,
                content_language=item.get("content_language", "en"),
                needs_human_review=item.get("needs_human_review", False),
                authority_level="S",
                regulation_id=item.get("regulation_id"),
                source_category=item.get("source_category"),
                is_anchor_source=True,
                score_detail={
                    "authority_score": 100.0,
                    "level_score": 80.0,
                    "level_label": "人工核实锚点，跳过LLM打分",
                    "level_status": "rule_skip",
                    "recency_score": 90.0,
                    "recency_desc": f"人工锚点，最后验证：{item.get('published_date', '未知')}",
                    "relevance_score": 100.0,
                    "relevance_desc": "官方锚点直接确认，无需语义评分",
                    "relevance_status": "rule_skip",
                    "parse_failed": False,
                    "hard_filter": False,
                },
            ))
            print(f"   [{i}/{len(raw_items)}] [锚点跳过] {truncate_title(item.get('name', ''), max_len=90)}")
            status_count["attention"] += 1
            continue


        # ── 维度一：来源权威性 ──
        authority_score = score_authority(item)

        # ── 维度二：法规效力层级 ──
        level_score, level_label, level_status = score_regulation_level(item)

        # ── 维度三：差异化时效性（依赖效力层级的阈值） ──
        recency_score, recency_desc = score_recency(item, level_label)

        # ── 维度四：语义相关性 ──
        regulation_meta = (
            get_regulation_meta(market, item["regulation_id"])
            if item.get("regulation_id") else None
        )
        _is_disputed_threshold_overridden = bool(
            regulation_meta and item.get("regulation_id") in disputed_threshold_confirmed_ids
        )
        if _is_disputed_threshold_overridden:
            regulation_meta = {**regulation_meta, "status": None}   # ← 新增：覆盖，不再走disputed模板
        relevance_score, relevance_desc, relevance_status = score_relevance(
            item, category, market, regulation_meta=regulation_meta,
            disputed_threshold_overridden=_is_disputed_threshold_overridden,
        )

        # ── 加权求和 ──
        confidence = calculate_confidence(
            authority_score, level_score, recency_score, relevance_score
        )

        # ← 新增：边界分值审计（修复此前 should_audit() 内部误用relevance_score
        # 判边界、永远不命中的问题，见 _maybe_audit_boundary() 文档字符串）
        _maybe_audit_boundary(item, confidence,
                               disputed_threshold_overridden=_is_disputed_threshold_overridden)

        # ── 封顶前快照（P1-1 修复：74.0 封顶透明化）──
        # raw_confidence 保留加权公式算出的原始分数，供下面任何一处封顶发生时
        # 对照展示。此前的问题：日志打印的 authority/level/recency/relevance
        # 分项看起来像是参与了最终计算，实际上 confidence 可能被下面三处
        # 任意一处整体覆盖为 HUMAN_REVIEW_CAP，分项数字因此失去了"能反推出
        # confidence"的能力，容易让人误以为加权公式本身有 bug（见评估报告
        # P1 记录，复盘时也曾被绕进去过一次）。
        # cap_reasons 收集本条目命中的所有封顶原因（可能不止一个，如
        # identity_protected 且 needs_human_review 同时命中），不是只记
        # 第一个命中的原因——封顶是"取min"的层层覆盖，展示时应该让使用者
        # 知道全部命中了哪些规则，而不是只看到最后一次覆盖的原因。
        raw_confidence = confidence
        cap_reasons: list[str] = []

        # ── 硬性熔断修正（问题2）──
        # relevance=0 已在 determine_status() 里判定为 expired（或身份保护降级为
        # attention），但加权公式本身不知道"熔断"这件事，算出来的仍是一个 0~100
        # 的正常数字，会出现"relevance=0却confidence=58"这种自相矛盾的展示。
        relevance_hard_filtered = (relevance_score <= 0)
        has_regulation_id = bool(item.get("regulation_id"))  # ← 新增（v4）

        # v4变更：身份已确认的核心法规不再清零到0.0——0.0会在报告里造成
        # "官方EUR-Lex原文却显示可信度0.00"的误导性展示。改用HUMAN_REVIEW_CAP
        # 封顶（与needs_human_review/parse_failed两处已有逻辑保持同一套模式），
        # 让confidence仍反映authority/level/recency三个维度的真实评估结果，
        # 只是被封顶到attention区间，而不是携带一个失去意义的0.0。
        identity_protected = relevance_hard_filtered and has_regulation_id  # ← 新增
        if relevance_hard_filtered:
            if has_regulation_id:
                confidence = min(confidence, HUMAN_REVIEW_CAP)
                cap_reasons.append("身份保护降级（核心法规relevance=0，已确认regulation_id，封顶而非清零）")
            else:
                confidence = 0.0
                cap_reasons.append("relevance=0且身份未确认，清零（非封顶，raw_confidence仅供参考）")

        # ── 语言壁垒修正 ──
        if item.get("needs_human_review", False):
            confidence = min(confidence, HUMAN_REVIEW_CAP)
            cap_reasons.append("非英文官方来源，需人工核实，confidence封顶")

        # ── 解析失败修正（问题4的核心修复点） ──
        has_parse_failure = (relevance_status == "parse_failed" or level_status == "parse_failed")
        if has_parse_failure:
            confidence = min(confidence, HUMAN_REVIEW_CAP)
            cap_reasons.append("LLM解析失败，confidence封顶待核实")

        # confidence_capped：raw_confidence 本身就 <= HUMAN_REVIEW_CAP 时，
        # min() 不会改变数值，此时虽然命中了上面某条规则的条件分支，但并未
        # 真正"压低"分数，不应算作封顶（避免日志对着一个没有变化的数字说
        # "raw→capped"，制造新的困惑）。
        confidence_capped = confidence < raw_confidence

        # ── 状态标注 ──
        status = determine_status(
            confidence, authority_level, relevance_score, level_score,
            source_category=item.get("source_category"),
            has_regulation_id=has_regulation_id,  # ← 新增（v4）
        )
        status_count[status] += 1

        expired_reason = infer_expired_reason(
            status, confidence, authority_level, relevance_score, level_score,
            source_category=item.get("source_category"),
        )

        # ── 机构推断 ──
        authority = extract_authority(item)

        # ── 组装 RegulationItem ──
        # is_forced_retain/retain_reason 不传 → 工厂默认 False/None：node_validate
        # 阶段尚未经过 reflect 的强制保留判定，只有 node_reflect 的"未找到替代"
        # 分支才会把它改写为 True，这里给出的是基线值。
        validated_item = make_regulation_item(
            name=item.get("name", "未知标题"),
            authority=authority,
            source_url=item.get("source_url", ""),
            domain=item.get("domain", ""),
            snippet=item.get("snippet", ""),
            retrieved_date=item.get("retrieved_date", ""),
            is_official=item.get("is_official", False),
            status=status,
            confidence=confidence,
            content_language=item.get("content_language", "en"),
            needs_human_review=item.get("needs_human_review", False),
            authority_level=authority_level,
            regulation_id=item.get("regulation_id"),      # 白名单字段，必须显式透传
            source_category=item.get("source_category"),
            is_anchor_source=item.get("is_anchor_source", False),
            score_detail={
                "authority_score": authority_score,
                "level_score": level_score,
                "level_label": level_label,
                "level_status": level_status,
                "recency_score": recency_score,
                "recency_desc": recency_desc,
                "relevance_score": relevance_score,
                "relevance_desc": relevance_desc,
                "relevance_status": relevance_status,
                "parse_failed": has_parse_failure,
                "hard_filter": relevance_hard_filtered,
                "hard_filter_reason": (
                    "relevance=0，但已通过强身份信号（regulation_id）确认为核心法规，"
                    "降级attention而非expired，confidence封顶而非清零"
                    if identity_protected
                    else "relevance=0，明确无关，硬性熔断" if relevance_hard_filtered else None
                ),
                "identity_protected": identity_protected,  # ← 新增（v4），供node_report后续接入展示标签
                "expired_reason": expired_reason,
                # ── P1-1 新增（74.0封顶透明化）──
                # raw_confidence：封顶前的加权原始分，即使本条目最终未被封顶
                # （confidence_capped=False）也照常写入，保持字段始终存在、
                # 语义一致，调用方不需要先判断字段是否存在。
                # cap_reasons：命中的封顶规则列表，可能为空（未封顶）、
                # 一条或多条（如身份保护+语言壁垒同时命中）。
                "raw_confidence": raw_confidence,
                "confidence_capped": confidence_capped,
                "cap_reasons": cap_reasons,
            },
        )

        validated.append(validated_item)

        # ── P1-1：封顶发生时，日志显式打印 raw→capped 及原因 ──
        # 未封顶（confidence_capped=False）时保持原有单行格式不变，不引入
        # 视觉噪音；封顶发生时追加一段，明确告知"分项分数与最终展示分数
        # 已经不是同一回事"，避免重蹈"以为加权公式有bug"的复盘成本。
        if confidence_capped:
            cap_note = "；".join(cap_reasons)
            print(
                f"   [{i}/{len(raw_items)}] {truncate_title(item.get('name', ''), max_len=90)} | "
                f"authority={authority_score:.0f}({authority_level}) "
                f"level={level_score:.0f}({level_label}) "
                f"recency={recency_score:.0f} "
                f"relevance={relevance_score:.0f}({relevance_desc[:20]}) "
                f"→ raw={raw_confidence:.2f} → capped={confidence:.1f} [{status}]"
                f"（封顶原因：{cap_note}）"
            )
        else:
            print(
                f"   [{i}/{len(raw_items)}] {truncate_title(item.get('name', ''), max_len=90)} | "
                f"authority={authority_score:.0f}({authority_level}) "
                f"level={level_score:.0f}({level_label}) "
                f"recency={recency_score:.0f} "
                f"relevance={relevance_score:.0f}({relevance_desc[:20]}) "  # ← 10→20
                f"→ {confidence:.1f} [{status}]"
            )

    print(
        f"✅ 验证节点完成 — "
        f"normal: {status_count['normal']} 条，"
        f"attention: {status_count['attention']} 条，"
        f"expired: {status_count['expired']} 条"
        + (f"（含 {c_level_count} 条 C级前置过滤）" if c_level_count else "")
    )

    return {
        **state,
        "validated_regulations": validated,
    }