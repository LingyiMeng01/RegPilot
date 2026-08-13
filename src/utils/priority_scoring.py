"""
src/utils/priority_scoring.py — 法规优先级确定性打分（唯一权威实现）

背景：此前 node_plan.py 内部有一次独立的 LLM 调用，让模型直接判断"哪条法规
更该优先处理"并给出排序（PLAN_PROMPT_TEMPLATE 任务2）。这条路径已被移除，
原因：
  1. 与 node_compare.py 跨市场优先级排序框架的设计原则直接冲突——那边明确
     否决了"让LLM给优先级印象分"的方案，坚持排序必须由确定性加权公式产生，
     LLM 只能包装文案、不参与排序数字本身的产生（"Rules first, LLM only
     as fallback"）。node_plan 里的 LLM 排序正是那个被否决方案的遗留实现。
  2. 该LLM调用产出的 priority_analysis 从未被 node_report.py 消费（已在
     《检索与规划架构技术文档》§2.4 记录为技术债），是一次纯粹烧钱不产生
     任何下游效果的调用。

现状：本模块是"法规优先级怎么算"这件事的唯一权威来源，node_plan.py（单
市场，报告内展示"哪条更该优先处理"）与 node_compare.py（跨市场对比排序）
共用同一套公式，不允许任何调用方重新发明一套打分逻辑或反过来用LLM代替
其中任何一维的计算——这与项目里 categorize_active_regulations()/
categorize_reflect_log() 的"单一权威来源"纪律是同一类约束。

权重占位声明：以下权重值均为占位值，尚未经过真实多市场运行数据校准。
遵循项目"指标定义应被真实数据反哺，而非先验设计"原则——框架先上线观察，
具体数值待积累足够真实运行样本、遇到具体冲突场景后再调整；调整方式是改
这一处常量，不需要碰任何调用方代码。
"""

from datetime import datetime

# ── 四维度权重 ──
PRIORITY_WEIGHTS = {
    "mandatory_strength": 0.35,   # markets.yaml 法规级 status（active/conditional/disputed/updating）
    "effective_urgency":  0.25,   # 距 effective_date 的时间紧迫度
    "market_tier":        0.20,   # 该市场在 markets.yaml 的 tier（1/2/3）
    "sales_context":      0.20,   # 由 sales_mode/sales_scale 映射的敏感度系数（可能整体缺失）
}

# markets.yaml regulation-level status → 强制性分数（0~100，占位值）。
# None（多数常规法规未标注status）给中性默认值，不代表"不重要"，
# 只是没有这个特殊标注信号，不应该被当成惩罚项处理。
_MANDATORY_STRENGTH_SCORES = {
    "active": 100,
    "conditional": 70,   # applies_when已经判定过适用性，命中即视为等同active的强制性
    "updating": 60,      # 旧框架仍有效但即将变化，存在过渡期不确定性
    "disputed": 40,      # 适用范围本身存疑
}
_MANDATORY_STRENGTH_DEFAULT = 50.0

_MARKET_TIER_SCORES = {1: 100, 2: 70, 3: 40}
_MARKET_TIER_DEFAULT = 60.0

# sales_mode/sales_scale 对"认证紧迫度"的经验性映射（占位值，待真实数据校准）：
# 平台代管渠道（如FBA）通常有更强的强制合规检查（否则直接下架风险），紧迫度更高；
# 规模越大，认证成本分摊后的边际风险越值得优先处理。
_SALES_MODE_SCORES = {
    "amazon_fba": 100,
    "independent_dtc": 60,
    "b2b_distributor": 40,
}
_SALES_SCALE_SCORES = {
    "established_large": 100,
    "growth_medium": 65,
    "pilot_small": 30,
}


def _mandatory_strength_score(reg_status: str | None) -> float:
    return _MANDATORY_STRENGTH_SCORES.get(reg_status, _MANDATORY_STRENGTH_DEFAULT)


def _effective_urgency_score(effective_date: str | None) -> float:
    """距 effective_date 越近（或已生效）紧迫度越高；无 effective_date 时给
    中性默认值50（不代表不紧迫，只是没有这个信号，不应作为惩罚项）。"""
    if not effective_date:
        return 50.0
    try:
        eff = datetime.strptime(effective_date, "%Y-%m-%d")
    except (ValueError, TypeError):
        return 50.0
    days_until = (eff - datetime.now()).days
    if days_until <= 0:
        return 100.0
    if days_until <= 90:
        return 90.0
    if days_until <= 180:
        return 75.0
    if days_until <= 365:
        return 55.0
    return 35.0


def _market_tier_score(tier: int | None) -> float:
    return _MARKET_TIER_SCORES.get(tier, _MARKET_TIER_DEFAULT)


def _sales_context_score(sales_mode: str | None, sales_scale: str | None) -> float | None:
    """
    两个子维度取平均；两者都缺失时返回 None（不是0）——返回0会被
    _weighted_score() 当成"低优先级"这个有实际意义的分数处理，但真实语义
    是"没有这个信号"，两者必须区分，调用方据此决定是否要做权重归一化。
    """
    scores = []
    if sales_mode in _SALES_MODE_SCORES:
        scores.append(_SALES_MODE_SCORES[sales_mode])
    if sales_scale in _SALES_SCALE_SCORES:
        scores.append(_SALES_SCALE_SCORES[sales_scale])
    if not scores:
        return None
    return sum(scores) / len(scores)


def _weighted_score(dims: dict[str, float | None]) -> float:
    """
    加权求和，跳过值为None的维度并把权重按比例归一化到其余维度——保证
    "缺失sales_context"（用户未提供销售模式/规模）不会被当成0分处理，
    否则会系统性拉低所有未提供销售上下文用户的排序结果，这是排序失真，
    不是"没有这个信号"该有的中性效果。
    """
    present = {k: v for k, v in dims.items() if v is not None}
    if not present:
        return 50.0  # 全部维度都缺失的极端情况，中性兜底
    total_weight = sum(PRIORITY_WEIGHTS[k] for k in present)
    return sum(PRIORITY_WEIGHTS[k] * v for k, v in present.items()) / total_weight


def score_regulation_priority(
    reg_status: str | None,
    effective_date: str | None,
    market_tier: int | None,
    sales_mode: str | None = None,
    sales_scale: str | None = None,
) -> tuple[float, dict[str, float | None]]:
    """
    单条法规的组合打分入口，node_plan.py（单市场）与 node_compare.py（跨市场）
    的调用方式应完全一致——这是"两个场景共用同一份优先级定义"这条约束在
    调用层面的落地。返回 (加权后的最终分数, 四维度原始分数字典)，
    后者供 _build_priority_note() 生成理由文案时判断"哪一维在主导"。
    """
    dims = {
        "mandatory_strength": _mandatory_strength_score(reg_status),
        "effective_urgency":  _effective_urgency_score(effective_date),
        "market_tier":        _market_tier_score(market_tier),
        "sales_context":      _sales_context_score(sales_mode, sales_scale),
    }
    return round(_weighted_score(dims), 1), dims


# ── 理由文案：规则驱动，非LLM ──
# 与排序数字产生方式保持同一条纪律——"哪条法规优先级更高"由公式决定，
# "为什么"这句展示文案同样不引入LLM，改用"取加权贡献最大的维度，映射到
# 预设短语"这种确定性规则。可读性弱于LLM生成的自然语言，但换来零成本、
# 零幻觉风险、且理由与分数产生方式完全同源（不会出现"分数说A优先，
# 理由文案却在讲B"这种此前LLM排序版本无法保证的一致性问题）。
_NOTE_TEMPLATES = {
    "mandatory_strength": "该法规强制性较高，属于必须完成的合规项",
    "effective_urgency":  "生效日期临近，建议从速处理",
    "market_tier":        "目标市场为核心/重点市场，合规优先级相应提高",
    "sales_context":      "当前销售渠道/规模对该法规的合规要求更敏感",
}
_NOTE_FALLBACK = "综合强制性、时效性、市场层级等因素判定的优先级"


def build_priority_note(dims: dict[str, float | None]) -> str:
    """
    取"加权贡献"（分数 × 权重）最大的维度对应一句预设说明。加权贡献而非
    原始分数最大，是因为不同维度权重不同（mandatory_strength权重0.35 vs
    sales_context权重0.20），原始分数相同时权重更高的维度才是真正的
    排序主导因素。
    """
    contributions = {
        k: v * PRIORITY_WEIGHTS[k]
        for k, v in dims.items()
        if v is not None
    }
    if not contributions:
        return _NOTE_FALLBACK
    dominant_dim = max(contributions, key=contributions.get)
    return _NOTE_TEMPLATES.get(dominant_dim, _NOTE_FALLBACK)