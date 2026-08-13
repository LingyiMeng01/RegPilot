"""
属性澄清网关节点 — node_attribute_gateway.py

职责：
    在 parse_graph 内部、node_parse_input 成功解析出 target_markets/
    product_category 之后，plan（及编排层 Send fan-out）之前，把
    "适用性随连续数值变量变化的disputed法规"（如 LVD_2014_35 的电压阈值）
    结构化澄清清楚——能从已知 product_attributes 里确定性判断的，直接判断；
    判断不了的，打包 interrupt() 问用户。

读取：target_markets, product_category, product_attributes, attribute_source,
      opted_out_attributes, attribute_clarification_round
写入：product_attributes（不变，答案通过 node_parse_input 回填，本节点不直接写）,
      disputed_threshold_judgments, pending_attribute_questions,
      attribute_clarification_round, raw_user_input（追加用户答案）

不做的事：本节点不做 applies_when 过滤（node_plan 职责）；本节点不再自己
调用 LLM 解析用户答案（node_parse_input 职责，见下方"回灌统一"说明）。

════════════════════════════════════════════════════════════════════
2026-08 三次改造：答案回灌统一（彻底改图结构，取代此前的单节点内自环）
════════════════════════════════════════════════════════════════════
此前版本（已废弃）：本节点内部用一个 for 循环包住多次 interrupt()，
每轮自己调用一次窄范围LLM判断"这个数字是不是用户想说的电压"。问题：
用户答案里可能包含超出这个窄问题范围的信息（新市场、其他属性），完全
被忽略；且与 node_parse_input 已有的完整抽取能力重复维护了一份解析逻辑。

现在的设计：本节点每次执行只处理"一轮"——计算当前是否还有待澄清属性，
有则打包 interrupt()，拿到用户原话后追加进 raw_user_input，路由回
node_parse_input 重新走一次完整解析；node_parse_input 消费答案后再次
路由回本节点，本节点用更新后的 product_attributes/opted_out_attributes
重新判断。这不再是"一个节点内部多次interrupt()"的自环，而是"两个节点
之间的图级循环"，边界更清晰，且不存在"resume时重复触发此前已执行过的
LLM调用"这个问题——每次进入本节点都是全新的一次函数调用，不是从某个
interrupt()断点续跑一段更长的函数体。

原地打转检测机制随之简化/移除：不再比较"用户连续两轮是否给出相同原话"
——因为答案现在先经过完整解析才回到这里，"这轮到底解决没解决"由
product_attributes 是否新增了值来直接判断，比"文本层面是否重复"更可靠。
真正的终止机制只剩两条：① 用户被 node_parse_input 判定为明确拒绝回答
（进入 opted_out_attributes）；② 达到 MAX_ATTRIBUTE_CLARIFICATION_ROUNDS
硬上限。两条对称，任何一条命中都会让该属性对应的法规维持"unconfirmed"，
完全退化为"这套机制不存在"时的现状行为。
"""

from src.state import RegPilotState
from src import config_loader

MAX_ATTRIBUTE_QUESTIONS_PER_BATCH = 20
# 单轮最多打包问几条——防止未来品类扩展后yaml配置异常导致超大批量提问
# 的安全阀，不是真实会触达的业务上限（当前真实数据下只有1条LVD）。

MAX_ATTRIBUTE_CLARIFICATION_ROUNDS = 5
# 硬上限（保险丝角色，不是决策者）：最多追问5轮。超限仍未确认的属性，
# 转入下方"收尾"逻辑，维持 outcome="unconfirmed"。


def _render_threshold_question(disputed_threshold: dict) -> str:
    """把 disputed_threshold 配置渲染成结构化提问文案（逻辑不变）。"""
    unit = disputed_threshold.get("unit", "")
    value_kind = disputed_threshold.get("value_kind", "")
    segments = disputed_threshold.get("segments") or []
    parts = "；".join(
        f"{s.get('range', '')}{unit} {'适用' if s.get('applies') else '不适用'}"
        f"（{s.get('note', '')}）"
        for s in segments
    )
    kind_label = f"（{value_kind}）" if value_kind else ""
    return (
        f"该法规是否适用于您的产品，取决于工作电压{kind_label}：{parts}。"
        f"请问具体数值是多少？（如果不确定或不想提供，可以直接回答"
        f"「不知道」或「跳过」，系统会按现有规则处理该法规，不会强行反复追问）"
    )


def _judgment_with_source(outcome: str, judgment: dict, attribute: str, attribute_source: dict) -> dict:
    """
    组装最终写入 disputed_threshold_judgments 的记录，修复此前的 source
    字段bug：outcome=="unconfirmed" 时该属性大概率根本不在 attribute_source
    里（从未真正获得过值），此时不应该落到任何默认字符串——那会让审计记录
    误显示"这条判断有确定来源"，实际上没有。只有 outcome 非 unconfirmed
    （说明确实拿到了值）时，source 才有意义，直接查表，查不到属于不该发生
    的异常情况（此时也应为 None，而不是编一个默认值掩盖问题）。
    """
    source = attribute_source.get(attribute) if outcome != "unconfirmed" else None
    return {"outcome": outcome, **judgment, "source": source}


def _collect_candidates(target_markets: list[str]) -> dict[str, dict]:
    """汇总所有目标市场里配置了 disputed_threshold 的法规（逻辑不变）。"""
    candidates: dict[str, dict] = {}
    for market_code in target_markets:
        market_config = config_loader.load_market_config(market_code)
        for reg in config_loader.get_disputed_threshold_regulations(market_config):
            if reg.get("id"):
                candidates[reg["id"]] = reg
    return candidates


def node_attribute_gateway(state: RegPilotState) -> RegPilotState:
    target_markets = state.get("target_markets") or []
    product_attributes = dict(state.get("product_attributes") or {})
    attribute_source = dict(state.get("attribute_source") or {})
    opted_out = set(state.get("opted_out_attributes") or [])
    round_idx = state.get("attribute_clarification_round", 0)

    candidates = _collect_candidates(target_markets)
    if not candidates:
        return {**state, "disputed_threshold_judgments": {}, "pending_attribute_questions": None}

    judgments: dict[str, dict] = {}
    pending: list[dict] = []

    for regulation_id, reg in candidates.items():
        dt = reg["disputed_threshold"]
        attribute = dt["attribute"]
        outcome, judgment = config_loader.evaluate_disputed_threshold(dt, product_attributes)

        if outcome != "unconfirmed":
            judgments[regulation_id] = _judgment_with_source(outcome, judgment, attribute, attribute_source)
        elif attribute in opted_out:
            # 用户已明确拒绝回答，直接落 unconfirmed，不再进 pending
            judgments[regulation_id] = _judgment_with_source(outcome, judgment, attribute, attribute_source)
        else:
            pending.append({
                "regulation_id": regulation_id,
                "regulation_name": reg["name"],
                "attribute": attribute,
                "question": _render_threshold_question(dt),
            })

    # ── 终止条件①：本轮没有真正需要问的了 ──
    if not pending:
        confirmed_count = sum(1 for j in judgments.values() if j["outcome"] != "unconfirmed")
        print(f"      ✅ [attribute_gateway] 共 {confirmed_count}/{len(judgments)} 条法规已确认适用性")
        return {**state, "disputed_threshold_judgments": judgments, "pending_attribute_questions": None}

    # ── 终止条件②：达到轮数上限，剩余全部转 unconfirmed ──
    if round_idx >= MAX_ATTRIBUTE_CLARIFICATION_ROUNDS:
        print(
            f"      ⏸️ [attribute_gateway] 已达最大追问轮数"
            f"（{MAX_ATTRIBUTE_CLARIFICATION_ROUNDS}），剩余 {len(pending)} 条属性转入既有disputed流程"
        )
        for q in pending:
            regulation_id = q["regulation_id"]
            attribute = q["attribute"]
            reg = candidates[regulation_id]
            outcome, judgment = config_loader.evaluate_disputed_threshold(
                reg["disputed_threshold"], product_attributes,
            )
            judgments[regulation_id] = _judgment_with_source(outcome, judgment, attribute, attribute_source)
        confirmed_count = sum(1 for j in judgments.values() if j["outcome"] != "unconfirmed")
        print(f"      ✅ [attribute_gateway] 共 {confirmed_count}/{len(judgments)} 条法规已确认适用性")
        return {**state, "disputed_threshold_judgments": judgments, "pending_attribute_questions": None}

    # ── 需要新的一轮：打包、interrupt()、答案回灌 raw_user_input ──
    batch = pending[:MAX_ATTRIBUTE_QUESTIONS_PER_BATCH]
    overflow = pending[MAX_ATTRIBUTE_QUESTIONS_PER_BATCH:]

    if overflow:
        print(
            f"      🚩 [attribute_gateway] 第{round_idx + 1}轮：{len(batch)} 条法规需要产品参数澄清"
            f"（另有 {len(overflow)} 条因超过单批上限{MAX_ATTRIBUTE_QUESTIONS_PER_BATCH}"
            f"未纳入本轮，下一轮视情况再问）"
        )
    else:
        print(f"      🚩 [attribute_gateway] 第{round_idx + 1}轮：{len(batch)} 条法规需要产品参数澄清")

    from langgraph.types import interrupt

    raw_answer = interrupt({
        "stage": "attribute_clarification",
        "round": round_idx + 1,
        "questions": batch,
    })
    # 执行到这一行，说明这是resume之后的重新执行（第一次执行会在上面
    # interrupt()调用处直接中断，不会到达这里）。raw_answer 预期是一段
    # 用户原话（str），与 node_clarify_market_category 的 resume payload
    # 形态一致——不再是按 attribute 分组的字典，因为答案现在整体回灌给
    # node_parse_input 做统一解析，不需要调用方预先按属性拆分。

    accumulated = f'{state.get("raw_user_input", "")} {raw_answer}'.strip()

    return {
        **state,
        "raw_user_input": accumulated,
        "attribute_clarification_round": round_idx + 1,
        "pending_attribute_questions": batch,  # ← 供 node_parse_input 下一次执行读取上下文
    }