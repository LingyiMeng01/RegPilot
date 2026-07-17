"""
RegPilot LLM Client
封装对 DeepSeek API 的调用，让其他模块可以简单调用
"""

import os
import time
from openai import OpenAI
from dotenv import load_dotenv

load_dotenv()

# DeepSeek V4 默认启用 thinking 模式（除非显式关闭）。
# thinking 模式下 reasoning_content 和 content 共用同一个 max_tokens 预算，
# 如果 max_tokens 设得很小（比如分类任务的 10），reasoning 阶段就可能把预算
# 耗尽，content 返回空字符串——且不会抛异常，HTTP 200 正常返回。
# 这是 2026-06 版本排查过的真实 bug（node_validate 语义评分全量 parse_failed）。
DEFAULT_CLASSIFY_MAX_TOKENS = 10   # thinking 关闭后，10 个 token 对单字符分类足够
DEFAULT_GENERATE_MAX_TOKENS = 4096


# ══════════════════════════════════════════════
# 调用埋点（旁路记录，不影响任何现有调用方）
# ══════════════════════════════════════════════
# 用途：为后续独立的"成本/中间指标报告"提供数据源，按 call_tag 分组统计
# token 消耗、调用次数、延迟、失败率。不传 call_tag 的调用完全无感知。
_call_log: list = []


def get_call_log() -> list:
    """返回当前进程内的完整调用记录快照。"""
    return list(_call_log)


def reset_call_log() -> None:
    """清空调用记录。建议在每次完整 pipeline 运行（node_input 入口）前调用，
    避免跨 run 累积，保证每次 run 的 metrics 报告口径独立。"""
    _call_log.clear()


def get_client(timeout: float = 30.0) -> OpenAI:
    """
    timeout: 客户端级别超时（秒），可按调用类型覆盖。
      背景（2026-07 问题2修复）：此前 timeout 是全局写死的 30 秒，对所有调用
      一视同仁，导致两类调用互相拖累：
        - 快分类调用（thinking=False, max_tokens<=20）：30 秒对失败场景来说
          等太久，拖慢串行循环的整体耗时；
        - 深生成调用（thinking=True, reasoning_effort="high"）：reasoning
          阶段本身可能需要 30~90 秒，30 秒从设计上就必然超时，不是偶发。
      现在 timeout 由调用方通过 ask_regpilot(timeout=...) 显式传入，
      不同场景各自设置合理值，不再共用一个不匹配任何一方的默认值。
    """
    api_key = os.getenv("DEEPSEEK_API_KEY")
    base_url = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")

    if not api_key:
        raise ValueError("❌ 未找到 DEEPSEEK_API_KEY，请检查 .env 文件")

    return OpenAI(api_key=api_key, base_url=base_url, timeout=timeout)


def ask_regpilot(
    user_question: str,
    system_prompt: str = None,
    max_retries: int = 2,
    temperature: float = 0.3,
    max_tokens: int = 4096,
    model: str = "deepseek-v4-pro",
    thinking: bool = False,
    reasoning_effort: str = "high",
    json_mode: bool = False,
    timeout: float = 30.0,
    retry_backoff: tuple = (3, 6),
    return_meta: bool = False,
    call_tag: str = None,   # ← 新增
):
    """
    向 DeepSeek 发送问题并获取回答，带超时和重试机制

    参数:
        user_question: 用户的问题
        system_prompt: 给模型的角色设定（可选）
        max_retries: 失败后最多重试次数（默认 2 次）
        temperature: 采样温度（默认 0.3，适合自由文本生成场景，如报告行动建议）
            对"只输出单个数字"这类强约束分类任务，调用方应显式传 temperature=0，
            降低格式漂移概率。
            注意：thinking=True 时 temperature/top_p 不生效（DeepSeek官方限制），
            调用方若同时传 thinking=True 和自定义 temperature，temperature 会被忽略。
        max_tokens: 最大输出 token 数（默认 4096，适合自由文本生成）
            分类任务可传更小的值（如 10），但前提是 thinking=False——
            thinking=True 时 reasoning_content 和 content 共用这个预算，
            小 max_tokens 会导致 content 永远为空（见下方 thinking 参数说明）。
        model: DeepSeek 模型 ID。默认 "deepseek-v4-pro"（推理能力更强，用于生成类任务）。
            纯分类/抽取任务建议显式传 "deepseek-v4-flash"（更快更省）。
            旧别名 deepseek-chat / deepseek-reasoner 将于 2026-07-24 停用，不要新写。
        thinking: 是否启用 V4 的 thinking（思维链）模式。
            ⚠️ DeepSeek V4 默认开启 thinking，本函数默认显式关闭（thinking=False），
            这与旧版本 SDK 默认行为不同，是刻意的工程决策：
              - 分类/抽取/格式化类任务不需要思维链，开启只会消耗 max_tokens 预算
                且不抛异常地返回空 content（历史 bug 复现路径）
              - 只有明确需要"深度推理/多步规划"的生成类调用（如 generate_action_suggestions）
                才应该显式传 thinking=True，并同时把 max_tokens 提高到至少几百
                （reasoning_content 需要足够预算，具体见 reasoning_effort）
        reasoning_effort: thinking=True 时生效，"high" 或 "max"（DeepSeek 目前只认这两档，
            low/medium 会被自动映射为 high）。thinking=False 时此参数被忽略。
        json_mode: 是否启用 DeepSeek 原生 JSON 模式（response_format={"type": "json_object"}）。
            启用后 DeepSeek 保证返回合法可解析的 JSON 字符串，调用方不需要再手动剥离
            ```json``` 代码块围栏或猜测输出边界。
            ⚠️ DeepSeek 官方要求：system_prompt 或 user_question 中必须出现"json"字样
            （不区分大小写），否则 API 会报错拒绝该请求——调用方需自行确保 prompt 里
            提到了 json，本函数不做自动注入（避免悄悄改变调用方的 prompt 内容）。
        timeout: 客户端级别超时（秒），透传给 get_client()。默认 30 秒适合一般调用；
            分类类快调用建议调低（如 15s，失败了也有兜底分，早点放弃早点降级）；
            thinking=True 的深生成调用必须调高（如 90s），否则 reasoning 阶段
            还没跑完就会被判超时（2026-07 问题2的根因，见 node_report.py 调用处注释）。
        retry_backoff: 每次重试前的等待秒数序列，例如 (3, 6) 表示第1次重试前等3秒，
            第2次等6秒；超出序列长度则复用最后一个值。深生成调用建议用更长的退避
            （如 (5, 15)），避免第二次重试撞上同一波瞬时拥堵。
        return_meta: False（默认，向后兼容）时返回值不变，仍是纯字符串。
            True 时返回 (content, finish_reason) 二元组。
            ⚠️ 2026-07 截断 bug 修复背景：此前只有"content 为空 + finish_reason=length"
            会被诊断日志捕获；但 content 非空、只是在句子/标记中途被截断
            （典型场景：正文里嵌了 [[reg:ID]] 这类标记，输出恰好在标记闭合前用完预算）
            时，本函数会把这段不完整文本当作正常结果返回，调用方无从得知它被截断过。
            对"允许 LLM 自由发挥格式"的生成类调用（如 node_report 的行动建议），
            调用方必须能拿到 finish_reason 自行判断是否要提高 max_tokens 重试，
            所以新增这个显式开关，而不是默认改变返回类型影响所有现有调用方。
        call_tag: 可选的业务场景标记（如 "relevance_fast" / "relevance_full" /
            "level_classify" / "action_suggestion"），仅用于调用日志分组统计，
            不影响请求本身。不传则不记录，对现有调用方零影响。

    返回:
        return_meta=False：模型的文字回答；全部失败或内容为空时返回空字符串
        return_meta=True：(content, finish_reason) —— 全部失败时为 ("", None)
    """
    client = get_client(timeout=timeout)
    _call_start = time.time()  # ← 新增

    if system_prompt is None:
        system_prompt = """你是 RegPilot，一个专业的 AI 监管情报分析助手。
你的任务是帮助用户理解 AI 相关法规、分析合规要求，并生成结构化报告。
请用清晰、专业的中文回答。"""

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_question}
    ]

    extra_body = {"thinking": {"type": "enabled" if thinking else "disabled"}}
    request_kwargs = dict(
        model=model,
        messages=messages,
        max_tokens=max_tokens,
        extra_body=extra_body,
    )
    if thinking:
        request_kwargs["reasoning_effort"] = reasoning_effort
    else:
        request_kwargs["temperature"] = temperature
    if json_mode:
        request_kwargs["response_format"] = {"type": "json_object"}

    for attempt in range(max_retries + 1):
        try:
            response = client.chat.completions.create(**request_kwargs)
            choice = response.choices[0]
            content = choice.message.content
            finish_reason = getattr(choice, "finish_reason", None)
            content = content if content is not None else ""

            if not content and finish_reason == "length":
                reasoning_len = len(getattr(choice.message, "reasoning_content", "") or "")
                print(
                    f"   ⚠️ LLM 返回空 content（finish_reason=length，"
                    f"reasoning_content长度={reasoning_len}，max_tokens={max_tokens}，"
                    f"thinking={thinking}）——大概率是输出预算在生成正文前耗尽，"
                    f"请检查 max_tokens 是否足够，或 thinking 是否应该关闭"
                )

            # ← 新增：埋点，仅在传了 call_tag 时记录
            if call_tag is not None:
                usage = getattr(response, "usage", None)
                _call_log.append({
                    "call_tag": call_tag,
                    "model": model,
                    "thinking": thinking,
                    "prompt_tokens": getattr(usage, "prompt_tokens", None),
                    "completion_tokens": getattr(usage, "completion_tokens", None),
                    "latency_sec": round(time.time() - _call_start, 3),
                    "finish_reason": finish_reason,
                    "attempt": attempt + 1,
                })

            return (content, finish_reason) if return_meta else content

        except Exception as e:
            err_msg = str(e)
            if attempt < max_retries:
                wait = retry_backoff[min(attempt, len(retry_backoff) - 1)]
                print(f"   ⚠️ LLM 调用失败（第{attempt + 1}次），{wait}秒后重试... 错误：{err_msg[:60]}")
                time.sleep(wait)
            else:
                print(f"   ❌ LLM 调用失败（已重试{max_retries}次），跳过本条语义评分。错误：{err_msg[:60]}")
                # ← 新增：失败也记录一条，便于后续统计失败率
                if call_tag is not None:
                    _call_log.append({
                        "call_tag": call_tag,
                        "model": model,
                        "thinking": thinking,
                        "prompt_tokens": None,
                        "completion_tokens": None,
                        "latency_sec": round(time.time() - _call_start, 3),
                        "finish_reason": "error",
                        "attempt": attempt + 1,
                    })
                return ("", None) if return_meta else ""

    return ("", None) if return_meta else ""