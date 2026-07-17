"""
输入解析节点 — node_parse_input.py
职责：把用户自由文本（中/英文均可）解析为标准化的 target_market / product_category，
      解析失败（未识别/多值/超出支持范围）则中断，写入澄清说明供调用方展示。

架构说明：
    本节点独立封装为 parse_graph（见 graph.py），不并入主工作流 main_graph。
    原因：main.py 需要在 graph.invoke() 之前就拿到解析后的市场/品类用于构建
    run_id（日志目录命名），如果把本节点塞进主 graph 第一环，main.py 在
    调用主 graph 时还只有原始自由文本，run_id 无法正确命名。拆成两段式调用
    （先 parse_graph 再 main_graph）解决这个矛盾，同时仍然保持"解析"是一个
    真正的 LangGraph 节点，而不是退化成 main.py 里的裸函数校验。

候选集来源：
    market/category 候选清单直接从 config_loader 动态生成（get_llm_market_candidates /
    get_llm_category_candidates），本文件不硬编码任何市场/品类名称——LLM 只在
    这个闭集里做选择，不允许自由生成字符串，从机制上避免幻觉出候选集外的值
    （即使 LLM 输出了集合外的值，也会在后处理阶段被过滤为"未识别"）。

可扩展方向：
    - 升级为多市场支持后，multiple_markets_detected 分支从"拒绝"改为"接受列表"
    - 接入真实前端后，parse_missing_fields 用于精准追问，不用户重复描述已确认部分
    - 品类候选集固定后，可以把 aliases 也加入 prompt 做 few-shot 示例，提升长尾表达的识别率
"""

import json
from src.state import RegPilotState
from src.llm_client import ask_regpilot
from src.config_loader import get_llm_market_candidates, get_llm_category_candidates


PARSE_PROMPT_TEMPLATE = """
用户输入了一段关于出口目标市场和产品品类的描述：
「{raw_user_input}」

以下是当前系统支持的市场候选清单（JSON数组，code为标准代码，name_zh为中文标准名）：
{market_candidates_json}

以下是当前系统支持的产品品类候选清单（JSON数组，canonical为标准英文名，name_zh为中文标准名）：
{category_candidates_json}

请完成结构化抽取任务，将用户输入的自然语言（可能是中文、英文，或包含非标准表达、
简称、口语化说法）匹配到上面两个候选清单中的某一项。只输出一个合法JSON对象，
不输出任何解释文字或代码块标记，格式如下：

{{
  "market_code": "从市场候选清单中选出的code，找不到匹配则为null",
  "category_canonical": "从品类候选清单中选出的canonical，找不到匹配则为null",
  "multiple_markets_detected": false,
  "multiple_categories_detected": false,
  "market_out_of_scope": false,
  "category_out_of_scope": false,
  "market_suggestion": null,
  "category_suggestion": null
}}

字段说明：
- multiple_markets_detected / multiple_categories_detected：用户是否提到了多个市场/品类
  （当前系统仅支持单一市场单一品类，检测到多个也应设为true，market_code/category_canonical设为null）
- market_out_of_scope：true 表示用户明确提到的地区不在候选清单支持范围内（即使表达清晰、
  没有歧义，只是这个地区本身不受支持），而不是"表达方式没对上候选清单"这类问题
- category_out_of_scope：同上逻辑，针对品类
- market_suggestion：仅当 market_code 为 null 且 market_out_of_scope 为 false 时才可能非null——
  即你判断用户的表达大概率对应候选清单中的某一项，但置信度不足以直接判定，
  此时填入该候选的 name_zh 作为向用户确认的建议；无法判断时为 null
- category_suggestion：同上逻辑，针对品类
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
    输入解析节点
    读取：raw_user_input
    写入（成功时）：target_market, product_category, needs_clarification=False
    写入（失败时）：needs_clarification=True, clarification_reasons, parse_missing_fields
    """
    raw_input = state["raw_user_input"]
    market_candidates = get_llm_market_candidates()
    category_candidates = get_llm_category_candidates()

    print(f"⏳ 输入解析节点：正在解析用户输入「{raw_input}」...")

    prompt = PARSE_PROMPT_TEMPLATE.format(
        raw_user_input=raw_input,
        market_candidates_json=json.dumps(market_candidates, ensure_ascii=False),
        category_candidates_json=json.dumps(category_candidates, ensure_ascii=False),
    )

    try:
        raw_response = ask_regpilot(
            user_question=prompt,
            system_prompt="你是输入解析助手，只输出符合格式要求的JSON，不输出任何解释文字。",
            model="deepseek-v4-pro",
            thinking=False,
            temperature=0,
            max_tokens=512,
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

    # ── 防幻觉校验：确保 LLM 返回值确实落在候选集内 ──
    valid_market_codes = {c["code"] for c in market_candidates}
    market_code = parsed.get("market_code")
    if market_code not in valid_market_codes:
        market_code = None

    valid_categories = {c["canonical"] for c in category_candidates}
    category_canonical = parsed.get("category_canonical")
    if category_canonical not in valid_categories:
        category_canonical = None

    reasons: list[str] = []
    missing: list[str] = []

    # ── 市场判定 ──
    if parsed.get("multiple_markets_detected"):
        reasons.append("检测到您提到了多个目标市场，当前版本暂不支持多市场同时分析，请指定单一市场。")
        missing.append("market")
    elif market_code is None:
        missing.append("market")
        if parsed.get("market_out_of_scope"):
            supported = "、".join(c["name_zh"] for c in market_candidates)
            reasons.append(f"「{raw_input}」中提到的市场暂不在支持范围内。当前支持：{supported}。")
        elif parsed.get("market_suggestion"):
            reasons.append(f"未能明确识别目标市场，您想说的是「{parsed['market_suggestion']}」吗？请确认或重新描述。")
        else:
            reasons.append("未能识别目标市场，请明确说明（如：欧盟/美国/日本等）。")

    # ── 品类判定 ──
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

    # ── 成功：写入标准中文名，交给下游 node_input 做防御性二次校验 ──
    market_zh = next(c["name_zh"] for c in market_candidates if c["code"] == market_code)
    category_zh = next(c["name_zh"] for c in category_candidates if c["canonical"] == category_canonical)

    print(f"✅ 输入解析节点完成 — 市场：{market_zh}，品类：{category_zh}")

    return {
        **state,
        "target_market": market_zh,
        "product_category": category_zh,
        "needs_clarification": False,
        "clarification_reasons": None,
        "parse_missing_fields": [],
    }