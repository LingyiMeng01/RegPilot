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
"""

import json
from src.state import RegPilotState
from src.llm_client import ask_regpilot
from src.config_loader import (
    get_llm_market_candidates,
    get_llm_category_candidates,
    get_product_attribute_schema,
    resolve_product_attributes,
)


def _build_attribute_candidates_for_prompt() -> list[dict]:
    """
    只暴露 status=active 的属性给LLM抽取——reserved 属性没有任何品类的
    默认值配置，即使LLM"听懂"了用户提到蓝牙，也无处安放这个信息
    （resolve_product_attributes 里没有对应的 default 可覆盖），
    暴露出来只会让 prompt 变长却没有实际效果。
    """
    schema = get_product_attribute_schema()
    candidates = []
    for attr, meta in schema.items():
        if meta.get("status") != "active":
            continue
        candidates.append({
            "attr": attr,
            "desc": meta.get("desc", ""),
            "type": "enum" if meta.get("values") else "boolean",
            "values": meta.get("values"),
        })
    return candidates


PARSE_PROMPT_TEMPLATE = """
用户输入了一段关于出口目标市场、产品品类（可能还提到了产品属性）的描述：
「{raw_user_input}」

以下是当前系统支持的市场候选清单（JSON数组，code为标准代码，name_zh为中文标准名）：
{market_candidates_json}

以下是当前系统支持的产品品类候选清单（JSON数组，canonical为标准英文名，name_zh为中文标准名）：
{category_candidates_json}

以下是当前系统能够识别的产品属性列表（JSON数组，attr为属性标识，type为boolean或enum，
values仅enum类型有效，表示该属性只能取这些值之一）：
{attribute_candidates_json}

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
  "mentioned_attributes": {{}}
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
  boolean类型value为true/false，enum类型value必须是该属性values列表中的一个；
  未被提及的属性**不要**出现在这个对象里，不要猜测、不要补全、不要因为品类常见形态
  就自行假设某个属性的值——没提到就不写
"""


def _strip_json_fence(text: str) -> str:
    """去除 LLM 可能返回的 ```json 代码块围栏，容错处理。"""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("```")[1]
        if cleaned.startswith("json"):
            cleaned = cleaned[4:]
    return cleaned.strip()


def _clarify(state: RegPilotState, reasons: list[str], missing: list[str]) -> RegPilotState:
    return {
        **state,
        "needs_clarification": True,
        "clarification_reasons": reasons,
        "parse_missing_fields": missing,
    }


def node_parse_input(state: RegPilotState) -> RegPilotState:
    """
    输入解析节点（统一单市场/多市场）
    读取：raw_user_input
    写入（成功时）：target_markets（list[str]）, target_market（向后兼容便利字段）,
                    product_category, product_attributes, attribute_source,
                    needs_clarification=False
    写入（失败时）：needs_clarification=True, clarification_reasons, parse_missing_fields
    """
    raw_input = state["raw_user_input"]
    market_candidates = get_llm_market_candidates()
    category_candidates = get_llm_category_candidates()
    attribute_candidates = _build_attribute_candidates_for_prompt()

    print(f"⏳ 输入解析节点：正在解析用户输入「{raw_input}」...")

    prompt = PARSE_PROMPT_TEMPLATE.format(
        raw_user_input=raw_input,
        market_candidates_json=json.dumps(market_candidates, ensure_ascii=False),
        category_candidates_json=json.dumps(category_candidates, ensure_ascii=False),
        attribute_candidates_json=json.dumps(attribute_candidates, ensure_ascii=False),
    )

    try:
        raw_response = ask_regpilot(
            user_question=prompt,
            system_prompt="你是输入解析助手，只输出符合格式要求的JSON，不输出任何解释文字。",
            model="deepseek-v4-pro",
            thinking=False,
            temperature=0,
            max_tokens=768,  # ← 略增（原512），属性抽取增加了输出内容
            json_mode=True,
            timeout=15.0,
            retry_backoff=(2, 4),
            call_tag="parse_input",
        )
        parsed = json.loads(_strip_json_fence(raw_response))
        if not isinstance(parsed, dict):
            raise ValueError(f"LLM 返回了合法 JSON，但顶层结构不是对象：{type(parsed).__name__}")
    except Exception as e:
        print(f"⚠️  输入解析节点LLM调用/解析失败：{e}")
        return _clarify(
            state,
            reasons=["抱歉，未能理解您的输入，请重新描述目标市场和产品品类（例如：将充电宝出口到欧盟）。"],
            missing=["market", "category"],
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

    # ── 市场判定：只要有效市场数≥1即通过，不再有"多市场=错误"的分支 ──
    if not market_codes:
        missing.append("market")
        if parsed.get("market_out_of_scope"):
            supported = "、".join(c["name_zh"] for c in market_candidates)
            reasons.append(f"「{raw_input}」中提到的市场暂不在支持范围内。当前支持：{supported}。")
        elif parsed.get("market_suggestion"):
            reasons.append(f"未能明确识别目标市场，您想说的是「{parsed['market_suggestion']}」吗？请确认或重新描述。")
        else:
            reasons.append("未能识别目标市场，请明确说明（如：欧盟/美国/日本等，支持同时提到多个）。")

    # ── 品类判定：与原逻辑一致，仍是单值 ──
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
        return _clarify(state, reasons=reasons, missing=missing)

    # ── 成功：解析属性、合并默认值 ──
    valid_attr_names = {c["attr"] for c in attribute_candidates}
    attr_meta_by_name = {c["attr"]: c for c in attribute_candidates}
    raw_mentioned = parsed.get("mentioned_attributes") or {}
    mentioned_attrs: dict = {}
    for attr, value in raw_mentioned.items():
        if attr not in valid_attr_names:
            continue  # 幻觉出候选集外的属性名，直接丢弃，不进入下游
        meta = attr_meta_by_name[attr]
        if meta["type"] == "enum":
            if value not in (meta.get("values") or []):
                continue  # 枚举值不在允许范围内，丢弃这条，不强行猜测纠正
        elif meta["type"] == "boolean":
            if not isinstance(value, bool):
                continue
        mentioned_attrs[attr] = value

    product_attributes, attribute_source = resolve_product_attributes(
        category_canonical, mentioned_attrs
    )

    market_zh_names = [
        next(c["name_zh"] for c in market_candidates if c["code"] == code)
        for code in market_codes
    ]
    category_zh = next(c["name_zh"] for c in category_candidates if c["canonical"] == category_canonical)

    print(
        f"✅ 输入解析节点完成 — 市场：{'、'.join(market_zh_names)}，品类：{category_zh}，"
        f"识别到 {len(mentioned_attrs)} 项显式属性，"
        f"{len(product_attributes) - len(mentioned_attrs)} 项采用品类默认值"
    )

    return {
        **state,
        "target_markets": market_codes,
        "target_market": market_codes[0] if len(market_codes) == 1 else None,  # 向后兼容便利字段
        "product_category": category_zh,
        "product_attributes": product_attributes,
        "attribute_source": attribute_source,
        "needs_clarification": False,
        "clarification_reasons": None,
        "parse_missing_fields": [],
    }