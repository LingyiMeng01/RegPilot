"""
输入解析节点 — node_parse_input.py
职责：把用户自由文本（中/英文均可）解析为标准化的 target_markets（列表）/
      product_category / product_attributes，解析失败则中断，写入澄清说明。

2026-07 重构说明（统一单市场与多市场解析）：
    此前版本只允许单一市场，检测到多市场直接判为需要澄清。本版本改为
    market_codes 始终以列表形式输出（1个或多个），不再区分"单市场版prompt"
    和"多市场版prompt"两套逻辑——同一份 prompt、同一份幻觉防护、同一份
    "品类未识别怎么办"分支，服务单市场直接调用（parse_graph→main_graph）
    与多市场编排（orchestrator_graph）两种场景，避免两份相似逻辑各自维护、
    迟早随需求变化漂移。

    下游兼容方式：
    - target_markets: list[str]  —— 编排层读取，决定 Send fan-out 的分支数
    - target_market: str | None  —— 单市场场景的向后兼容便利字段，
      len(target_markets)==1 时等于 target_markets[0]，否则为 None；
      main.py 的现有单市场主流程改为显式取 target_markets[0]，
      不依赖这个便利字段（详见 main.py 改动说明），但保留它是为了兼容
      任何未来可能直接读取 target_market 的调用方，成本很低。

属性抽取（本次新增）：
    prompt 里新增"当前系统能识别的产品属性列表"（只列 status=active 的属性，
    reserved 属性没有任何默认值配置，问了也没意义），LLM 只抽取用户输入中
    明确提及的属性短语，不做默认值补全（默认值统一交给
    config_loader.resolve_product_attributes() 在品类确认之后做）。
    未提及的属性不追问——理由见设计讨论：属性数量级远大于市场/品类，
    每个缺失都追问会导致交互轮次爆炸，且属性天生有"品类默认值"这个合理
    兜底，市场/品类没有类似的合理默认。采用"默认值+报告层透明展示"而非
    "追问"，是刻意的产品设计取舍，不是遗漏。

销售上下文抽取（2026-07新增）：
    与产品属性同一批 prompt 里一起问，同样"提到就抽取、没提到不追问"——
    sales_mode/sales_scale 只影响 node_compare.py 的多市场优先级排序展示，
    不影响任何一条法规是否被检索/如何评分，且没有"品类默认值"这个概念
    （不像产品属性有 CATEGORY_DEFAULT_ATTRIBUTES 兜底），未提及时下游拿到
    的就是 None，node_compare 的加权公式需要自行处理这种缺失（见该文件
    权重归一化说明），不在这里假造一个默认销售模式。

数值属性抽取（2026-08新增，服务 disputed_threshold 机制）：
    属性候选清单里新增 type=="numeric" 的属性（如电压值），与既有
    boolean/enum 共用同一套"提到就抽取、没提到不追问"协议，只是校验规则
    换成"必须是数字，且 prompt 里明确要求只接受'数字+单位'的清晰表述"
    ——LLM 不做单位换算、不做模糊估算，抽不准就不抽，宁可留给
    node_attribute_gateway 的 disputed_threshold 三态判断走"unconfirmed"
    分支（该分支的产品设计就是为了兜住这种"用户提了但不够精确"的输入），
    也不在这一层引入猜测。

未映射上下文抽取（2026-08新增）：
    用户输入中提到、但未命中市场/品类/属性/销售上下文任何一个候选清单的
    内容原样摘录为 unmapped_user_context，与其余字段同一次LLM调用产出，
    不重复调用LLM。这是一个纯展示字段——只给 node_report 用来告诉用户
    "你还提到了这些，但系统没有据此做任何判断"，严禁被 applies_when/
    disputed_threshold/should_deep_dive 等任何判断逻辑读取（见
    state.py::unmapped_user_context 字段文档字符串的同一条边界说明，
    两处需要保持一致，不要出现"文档说不能用，代码却偷偷用了"的漂移）。

════════════════════════════════════════════════════════════════════
2026-08 二次改造：属性澄清答案回灌统一（对应设计讨论"最终版方案纪要"）
════════════════════════════════════════════════════════════════════
背景：此前 node_attribute_gateway 自己维护一份窄范围的单属性数值抽取
prompt，只能判断"这个数字是不是用户想说的电压"，无法识别用户在回答
过程中顺带提到的其他信息（新市场、其他属性等），且与本节点已有的完整
抽取能力重复维护了一份"剥离JSON围栏+容错解析"逻辑。

现在的流程：node_attribute_gateway 触发 interrupt() 拿到用户答案后，
不再自己解析，而是把答案原样拼进 raw_user_input，路由回本节点重新走
一次完整解析——用户这段话里能识别出的任何信息（市场、属性、销售上下文、
或者本次追问的属性本身）都会被同一套逻辑处理，不再区分"首次输入"和
"追问答案"两种解析路径。

本节点因此新增一项职责：如果 state.pending_attribute_questions 非空
（说明这次执行是紧跟在一轮属性追问之后），prompt 需要注入"当前正在
追问哪些属性"的上下文，并要求 LLM 额外判断每个被追问属性是否被用户
明确拒绝回答（attribute_clarification_status.user_declined）——这是
"用户主动退出"信号的唯一来源，普通的属性抽取本身无法区分"没提到"和
"明确拒绝"这两种性质不同的情况。
"""

import os
import json
from datetime import datetime
from src.state import RegPilotState
from src.llm_client import ask_regpilot
from src.utils.llm_json import parse_json_output
from src.utils.llm_audit import record_parse_input_audit
from src.config_loader import (
    get_llm_market_candidates,
    get_llm_category_candidates,
    get_product_attribute_schema,
    get_sales_context_schema,
    resolve_product_attributes,
)


def _build_attribute_candidates_for_prompt() -> list[dict]:
    """
    只暴露 status=active 的属性给LLM抽取——reserved 属性没有任何品类的
    默认值配置，即使LLM"听懂"了用户提到蓝牙，也无处安放这个信息
    （resolve_product_attributes 里没有对应的 default 可覆盖），
    暴露出来只会让 prompt 变长却没有实际效果。

    2026-08 起（disputed_threshold机制新增）：新增 type 判别字段——优先
    读 markets.yaml::PRODUCT_ATTRIBUTE_SCHEMA 里显式声明的 type
    （boolean/enum/numeric），旧条目未声明 type 时按原有推断规则兜底
    （有 values 判 enum，否则判 boolean），保持向后兼容，不需要为存量
    yaml 条目挨个补 type 才能继续工作。numeric 类型额外携带 unit/
    value_kind，供 prompt 提示 LLM 抽取时必须匹配单位。
    """
    schema = get_product_attribute_schema()
    candidates = []
    for attr, meta in schema.items():
        if meta.get("status") != "active":
            continue
        attr_type = meta.get("type") or ("enum" if meta.get("values") else "boolean")
        candidates.append({
            "attr": attr,
            "desc": meta.get("desc", ""),
            "type": attr_type,
            "values": meta.get("values"),
            "unit": meta.get("unit"),
            "value_kind": meta.get("value_kind"),
        })
    return candidates


def _build_sales_context_candidates_for_prompt() -> list[dict]:
    """
    销售上下文候选清单（2026-07新增，任务3），与 _build_attribute_candidates_
    for_prompt() 同构但独立维护——两者服务不同职责（法规适用性过滤 vs
    node_compare 排序权重），详见 markets.yaml::SALES_CONTEXT_SCHEMA 注释。
    SALES_CONTEXT_SCHEMA 目前只有 enum 类型字段，没有 status=active/reserved
    区分（不像 PRODUCT_ATTRIBUTE_SCHEMA 那样分阶段开放），因此这里不做
    status 过滤，全量暴露。
    """
    schema = get_sales_context_schema()
    return [
        {"field": field, "desc": meta.get("desc", ""), "values": meta.get("values") or []}
        for field, meta in schema.items()
    ]


def _build_pending_attribute_context_block(pending_questions: list[dict] | None) -> tuple[str, list[str]]:
    """
    按需注入 prompt 片段：state.pending_attribute_questions 为空时返回
    ("", [])，本轮 prompt 不携带任何追问上下文，行为与改造前完全一致
    （首次解析、或本轮没有待澄清属性时，不应该为不存在的问题拉长prompt）。

    返回 (prompt片段文本, 本轮涉及的attribute标识列表)——后者供调用方
    校验 LLM 回传的 attribute_clarification_status 是否只涉及这次真的
    问过的属性，防止 LLM 幻觉出一个没问过的属性状态。
    """
    if not pending_questions:
        return "", []

    attrs = [q["attribute"] for q in pending_questions]
    lines = "\n".join(
        f'- attribute="{q["attribute"]}"：{q["question"]}' for q in pending_questions
    )
    block = f"""
系统在上一轮向用户提出了以下产品参数澄清问题，用户这段最新输入很可能是在
回答其中一个或多个问题（也可能同时提到了其他无关信息，正常按上述规则抽取即可）：
{lines}

针对上面列出的每一个 attribute，请在输出中额外填写 "attribute_clarification_status"
字段，判断用户这段话是否让该问题得到解决，格式为
{{"attribute标识": {{"user_declined": true或false}}}}：
    - 如果用户在这段话里给出了该属性的明确数值（该数值本应正常出现在
      mentioned_attributes 里，不需要在这里重复），此处 user_declined 填 false
    - 如果用户明确表示不知道/不想说/跳过/无法提供该问题，user_declined 填 true
    - 如果用户的回答仍然模糊，既没给出数值也没有明确拒绝，user_declined 填 false
      （保留继续追问的机会，不要因为回答模糊就判定为拒绝）
    - 只需要针对上面列出的 attribute 逐个给出判断，其余未被追问的属性不要
      出现在这个对象里；如果用户这段话跟上面任何问题都完全无关，也仍然要对
      每个 attribute 给出 user_declined: false（表示这轮没有解决，但也不是拒绝）
"""
    return block, attrs


PARSE_PROMPT_TEMPLATE = """
用户输入了一段关于出口目标市场、产品品类（可能还提到了产品属性、销售模式/规模）的描述：
「{raw_user_input}」

以下是当前系统支持的市场候选清单（JSON数组，code为标准代码，name_zh为中文标准名）：
{market_candidates_json}

以下是当前系统支持的产品品类候选清单（JSON数组，canonical为标准英文名，name_zh为中文标准名）：
{category_candidates_json}

以下是当前系统能够识别的产品属性列表（JSON数组，attr为属性标识，type为
boolean/enum/numeric之一，numeric类型额外提供unit单位和value_kind说明，
抽取时必须匹配单位；只接受"数字+单位"的明确表述，如"20V"，表述模糊或
缺单位时不要抽取该字段；values仅enum类型有效，表示该属性只能取这些值之一）：
{attribute_candidates_json}

以下是当前系统能够识别的销售上下文列表（JSON数组，field为字段标识，values为该字段
允许的取值范围；这些字段只影响多市场对比报告的优先级排序展示，不影响法规检索本身，
用户没有明确提及销售模式/规模是完全正常的情况，不需要主动追问）：
{sales_context_candidates_json}
{pending_attribute_context_block}
请完成结构化抽取任务，将用户输入的自然语言（可能是中文、英文，或包含非标准表达、
简称、口语化说法）匹配到上面的候选清单中。用户可能提到一个或多个目标市场
（如"卖到欧盟和日本"），也可能只提到一个。只输出一个合法JSON对象，
不输出任何解释文字或代码块标记，格式如下：

{{
  "market_codes": ["从市场候选清单中选出的code，可以是1个或多个，找不到任何匹配则为空数组"],
  "category_canonical": "从品类候选清单中选出的canonical，找不到匹配则为null",
  "multiple_categories_detected": false,
  "market_out_of_scope": false,
  "category_out_of_scope": false,
  "market_suggestion": null,
  "category_suggestion": null,
  "mentioned_attributes": {{}},
  "mentioned_sales_context": {{}},
  "attribute_clarification_status": {{}},
  "unmapped_context": null
}}

字段说明：
- market_codes：用户提到的所有市场都应该出现在这个数组里，不限制数量；
  一个都识别不出来时为空数组，而不是null
- multiple_categories_detected：当前系统仅支持单一品类，检测到多个品类也应设为true，
  category_canonical设为null（品类不支持多值，与市场不同）
- market_out_of_scope：true 表示用户明确提到的地区不在候选清单支持范围内（即使表达清晰、
  没有歧义，只是这个地区本身不受支持），而不是"表达方式没对上候选清单"这类问题
- category_out_of_scope：同上逻辑，针对品类
- market_suggestion：仅当 market_codes 为空数组且 market_out_of_scope 为 false 时才可能非null——
  即你判断用户的表达大概率对应候选清单中的某一项，但置信度不足以直接判定，
  此时填入该候选的 name_zh 作为向用户确认的建议；无法判断时为 null
- category_suggestion：同上逻辑，针对品类
- mentioned_attributes：只包含用户输入中**明确提及**的属性，key为属性列表中的attr标识，
  boolean类型value为true/false，enum类型value必须是该属性values列表中的一个，
  numeric类型value必须是从用户输入中明确抽取到的数字（不做单位换算、不做模糊补全）；
  未被提及的属性**不要**出现在这个对象里，不要猜测、不要补全、不要因为品类常见形态
  就自行假设某个属性的值——没提到就不写，numeric类型抽不到就不要出现在这个对象里
- mentioned_sales_context：只包含用户输入中**明确提及**的销售上下文字段，key为
  销售上下文列表中的field标识，value必须是该字段values列表中的一个；未被提及的
  字段**不要**出现在这个对象里，同样不要猜测、不要补全
- attribute_clarification_status：仅当上方出现"系统在上一轮..."这段提示时才需要填写，
  否则固定为空对象 {{}}；具体填写规则见该提示段落内的说明
- unmapped_context：用户输入中提到了、但没有被市场/品类/属性/销售上下文
  任何一个候选清单命中的内容片段，原样摘录（不做结构化解析、不做总结改写）；
  完全没有这类内容时为null
"""


def _strip_json_fence(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("```")[1]
        if cleaned.startswith("json"):
            cleaned = cleaned[4:]
    return cleaned.strip()


def _clarify(state: RegPilotState, reasons: list[str], missing: list[str], **extra) -> RegPilotState:
    """
    **extra：除 reasons/missing 外需要随本次澄清结果一并写回 state 的
    额外字段（目前仅 parse_llm_exception_count，由调用方在 except 分支
    算好新值后传入）。用 **extra 而不是新增具名形参，是因为这类"随澄清
    结果附带写回"的字段以后可能还会增加，不想每次都改一次函数签名——
    与 record_relevance_audit() 新增可选参数、旧调用点不受影响的兼容性
    考量是同一条原则。
    """
    return {
        **state,
        "needs_clarification": True,
        "clarification_reasons": reasons,
        "parse_missing_fields": missing,
        **extra,
    }


def node_parse_input(state: RegPilotState) -> RegPilotState:
    """
    输入解析节点（统一单市场/多市场 + 统一首次输入/属性追问答案）
    读取：raw_user_input, pending_attribute_questions（可能为None）,
          opted_out_attributes（可能为None）
    写入（成功时）：target_markets, target_market, product_category,
                    product_attributes, attribute_source, sales_mode,
                    sales_scale, unmapped_user_context,
                    opted_out_attributes（累积更新）,
                    pending_attribute_questions=None（消费后清空）,
                    needs_clarification=False
    写入（失败时）：needs_clarification=True, clarification_reasons, parse_missing_fields
    """
    raw_input = state["raw_user_input"]
    market_candidates = get_llm_market_candidates()
    category_candidates = get_llm_category_candidates()
    attribute_candidates = _build_attribute_candidates_for_prompt()
    sales_context_candidates = _build_sales_context_candidates_for_prompt()

    pending_questions = state.get("pending_attribute_questions")
    pending_block, pending_attrs = _build_pending_attribute_context_block(pending_questions)

    # ── 审计用 trigger_reason（2026-08新增，仅供 record_parse_input_audit()
    # 标注"这次解析发生在什么上下文"，不影响任何解析/路由逻辑本身）──
    #
    # ⚠️ 与图路由判断（graph.py::_route_after_parse_input /
    # _route_after_attribute_gateway）是两套独立的读取，不能合并：
    #   - 图路由判断的是"解析完成之后，下一步该去哪个节点"（依据的是
    #     本次执行的*输出*：needs_clarification/pending_attribute_questions
    #     是否非空），发生在 node_parse_input() 返回之后，由 graph.py
    #     的条件边函数负责；
    #   - 这里判断的是"本次执行开始时，state 处于哪种上下文"（依据的是
    #     进入函数时已有的*输入*：pending_questions 是否非空、
    #     clarification_round 是否>0），只用于审计记录打标签，不产生
    #     任何路由副作用，也不写回 state。
    # 两者一个看"进来时的上下文"、一个看"出去时的结果"，字面上都在读
    # state 但服务完全不同的目的，不要因为都叫"路由/判断"就试图合并成
    # 一份读取逻辑——合并后一旦其中一方的语义变化（比如未来图路由新增
    # 分支条件），另一方会被悄悄带偏。
    if pending_questions:
        _audit_trigger_reason = "attribute_clarification_response_parse"
    elif state.get("clarification_round", 0) > 0:
        _audit_trigger_reason = "market_category_clarification_parse"
    else:
        _audit_trigger_reason = "initial_parse"

    print(f"⏳ 输入解析节点：正在解析用户输入「{raw_input}」...")

    prompt = PARSE_PROMPT_TEMPLATE.format(
        raw_user_input=raw_input,
        market_candidates_json=json.dumps(market_candidates, ensure_ascii=False),
        category_candidates_json=json.dumps(category_candidates, ensure_ascii=False),
        attribute_candidates_json=json.dumps(attribute_candidates, ensure_ascii=False),
        sales_context_candidates_json=json.dumps(sales_context_candidates, ensure_ascii=False),
        pending_attribute_context_block=pending_block,
    )

    try:
        raw_response = ask_regpilot(
            user_question=prompt,
            system_prompt="你是输入解析助手，只输出符合格式要求的JSON，不输出任何解释文字。",
            model="deepseek-v4-pro",
            thinking=False,
            temperature=0,
            max_tokens=900,  # ← 略增（原768），attribute_clarification_status增加了输出内容
            json_mode=True,
            timeout=15.0,
            retry_backoff=(2, 4),
            call_tag="parse_input",
        )
        parsed = parse_json_output(raw_response)
        if not isinstance(parsed, dict):
            raise ValueError(f"LLM 返回内容无法解析为JSON对象：{raw_response[:200]!r}")
    except Exception as e:
        print(f"⚠️  输入解析节点LLM调用/解析失败：{e}")
        # 基础设施故障计数（超时/网络错误/非法JSON），不经过
        # record_parse_input_audit()——那条审计线评估的是"解析准不准"，
        # 这里是"调用本身有没有跑成功"，两者是不同维度，混进审计记录会
        # 污染判分质量的判断对象（与本文件模块docstring"2026-08二次改造"
        # 之前就已确立的边界一致）。计数结果走 metrics_collector.py 的
        # record_parse_outcome()，在 resolve_user_input() 结束时统一记录。
        exception_count = state.get("parse_llm_exception_count", 0) + 1
        return _clarify(
            state,
            reasons=["抱歉，未能理解您的输入，请重新描述目标市场和产品品类（例如：将充电宝出口到欧盟）。"],
            missing=["market", "category"],
            parse_llm_exception_count=exception_count,
        )

    # ── 防幻觉校验：市场列表逐个过滤，只保留落在候选集内的 ──
    valid_market_codes = {c["code"] for c in market_candidates}
    raw_market_codes = parsed.get("market_codes") or []
    if not isinstance(raw_market_codes, list):
        raw_market_codes = []
    market_codes = [m for m in raw_market_codes if m in valid_market_codes]

    valid_categories = {c["canonical"] for c in category_candidates}
    category_canonical = parsed.get("category_canonical")
    if category_canonical not in valid_categories:
        category_canonical = None

    reasons: list[str] = []
    missing: list[str] = []

    if not market_codes:
        missing.append("market")
        if parsed.get("market_out_of_scope"):
            supported = "、".join(c["name_zh"] for c in market_candidates)
            reasons.append(f"「{raw_input}」中提到的市场暂不在支持范围内。当前支持：{supported}。")
        elif parsed.get("market_suggestion"):
            reasons.append(f"未能明确识别目标市场，您想说的是「{parsed['market_suggestion']}」吗？请确认或重新描述。")
        else:
            reasons.append("未能识别目标市场，请明确说明（如：欧盟/美国/日本等，支持同时提到多个）。")

    if parsed.get("multiple_categories_detected"):
        reasons.append("检测到您提到了多个产品品类，当前版本暂不支持多品类同时分析，请指定单一品类。")
        missing.append("category")
    elif category_canonical is None:
        missing.append("category")
        if parsed.get("category_out_of_scope"):
            supported = "、".join(c["name_zh"] for c in category_candidates)
            reasons.append(f"「{raw_input}」中提到的产品品类暂不在支持范围内。当前支持：{supported}。")
        elif parsed.get("category_suggestion"):
            reasons.append(f"未能明确识别产品品类，您想说的是「{parsed['category_suggestion']}」吗？请确认或重新描述。")
        else:
            reasons.append("未能识别产品品类，请明确说明（如：充电宝/耳机等）。")

    if missing:
        print(f"⚠️  输入解析节点：需要澄清 — 缺失字段 {missing}")
        record_parse_input_audit(
            run_id=os.getenv("REGPILOT_RUN_ID", datetime.today().strftime("%Y%m%d")),
            trigger_reason=_audit_trigger_reason,
            outcome="needs_clarification",
            raw_user_input=raw_input,
            llm_raw_output=raw_response,
            parsed_summary={
                "market_codes_raw": raw_market_codes,
                "category_canonical_raw": parsed.get("category_canonical"),
                "missing": missing,
                "reasons": reasons,
            },
            attribute_clarification_round=state.get("attribute_clarification_round"),
        )
        return _clarify(state, reasons=reasons, missing=missing)

    # ── 成功：解析属性、合并默认值 ──
    valid_attr_names = {c["attr"] for c in attribute_candidates}
    attr_meta_by_name = {c["attr"]: c for c in attribute_candidates}
    raw_mentioned = parsed.get("mentioned_attributes") or {}
    mentioned_attrs: dict = {}
    for attr, value in raw_mentioned.items():
        if attr not in valid_attr_names:
            continue
        meta = attr_meta_by_name[attr]
        if meta["type"] == "enum":
            if value not in (meta.get("values") or []):
                continue
        elif meta["type"] == "boolean":
            if not isinstance(value, bool):
                continue
        elif meta["type"] == "numeric":
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                continue
        mentioned_attrs[attr] = value

    product_attributes, attribute_source = resolve_product_attributes(
        category_canonical, mentioned_attrs
    )

    # ── attribute_clarification_status 解析（2026-08新增）──
    # 只信任 pending_attrs 范围内的 key（本轮真的问过的属性），防止LLM
    # 幻觉出一个没问过的属性状态；只有 user_declined=True 且该属性这轮
    # 确实没拿到值（不在 mentioned_attrs 里）时才计入 opted_out——
    # 有值时值本身就是最强信号，不应该被同时出现的 declined 标记矛盾覆盖。
    raw_status = parsed.get("attribute_clarification_status") or {}
    existing_opted_out = set(state.get("opted_out_attributes") or [])
    newly_declined = {
        attr for attr in pending_attrs
        if isinstance(raw_status.get(attr), dict)
        and raw_status[attr].get("user_declined") is True
        and attr not in mentioned_attrs
    }
    opted_out_attributes = sorted(existing_opted_out | newly_declined)

    # ── 销售上下文解析（逻辑不变）──
    sales_context_schema = {c["field"]: c for c in sales_context_candidates}
    raw_sales_context = parsed.get("mentioned_sales_context") or {}
    mentioned_sales_context: dict = {}
    for field, value in raw_sales_context.items():
        if field not in sales_context_schema:
            continue
        allowed_values = sales_context_schema[field].get("values") or []
        if value not in allowed_values:
            continue
        mentioned_sales_context[field] = value

    sales_mode = mentioned_sales_context.get("sales_mode")
    sales_scale = mentioned_sales_context.get("sales_scale")

    unmapped_context = parsed.get("unmapped_context")
    if not isinstance(unmapped_context, str) or not unmapped_context.strip():
        unmapped_context = None

    market_zh_names = [
        next(c["name_zh"] for c in market_candidates if c["code"] == code)
        for code in market_codes
    ]
    category_zh = next(c["name_zh"] for c in category_candidates if c["canonical"] == category_canonical)

    print(
        f"✅ 输入解析节点完成 — 市场：{'、'.join(market_zh_names)}，品类：{category_zh}，"
        f"识别到 {len(mentioned_attrs)} 项显式属性，"
        f"{len(product_attributes) - len(mentioned_attrs)} 项采用品类默认值"
        + (f"，本轮新增拒答属性 {sorted(newly_declined)}" if newly_declined else "")
    )

    record_parse_input_audit(
        run_id=os.getenv("REGPILOT_RUN_ID", datetime.today().strftime("%Y%m%d")),
        trigger_reason=_audit_trigger_reason,
        outcome="resolved",
        raw_user_input=raw_input,
        llm_raw_output=raw_response,
        parsed_summary={
            "target_markets": market_codes,
            "product_category": category_zh,
            "mentioned_attributes": mentioned_attrs,
            "sales_mode": sales_mode,
            "sales_scale": sales_scale,
            "unmapped_user_context": unmapped_context,
            "newly_declined_attributes": sorted(newly_declined),
        },
        attribute_clarification_round=state.get("attribute_clarification_round"),
    )

    return {
        **state,
        "target_markets": market_codes,
        "target_market": market_codes[0] if len(market_codes) == 1 else None,
        "product_category": category_zh,
        "product_attributes": product_attributes,
        "attribute_source": attribute_source,
        "sales_mode": sales_mode,
        "sales_scale": sales_scale,
        "unmapped_user_context": unmapped_context,
        "opted_out_attributes": opted_out_attributes,        # ← 新增
        "pending_attribute_questions": None,                  # ← 新增：消费后清空
        "needs_clarification": False,
        "clarification_reasons": None,
        "parse_missing_fields": [],
    }