"""
src/utils/llm_audit.py

职责：判分审计（轨道C），只在"有分歧风险"的调用现场记录 snippet + LLM判分，
      供人工标注积累成 eval/labeled_cases.jsonl，最终支撑 llm_judgment_accuracy_pct。

设计原则（与 metrics_collector.py 同一套架构纪律）：
    - 单一权威来源：审计记录格式的唯一定义在本文件，label_audit.py /
      eval_llm_judgment.py 只读不重新定义字段。
    - 零侵入：不改 score_relevance() 的函数签名，不新增透传参数链路；
      调用方只需要在已经算出 (score, desc, status) 之后调一次
      record_relevance_audit()，本文件内部自己决定"这条要不要记"。
    - 只记录判分调用的"过程"（snippet + LLM原始判断），不记录"结果"
      （下游 status/confidence）——那是 metrics_collector.py 的职责范围，
      两者是平行轨道，不是同一份数据的两个视图。

采样策略（详见 should_audit()）：
    1. 强身份信号 vs 弱判分冲突：has_regulation_id 或 source_tag=official，
       但 relevance_score<=0
    2. 强制保留兜底触发：is_forced_retain=True（由 node_reflect 单独调用标记）
    3. 边界分值：score 落在 THRESHOLD_ATTENTION/THRESHOLD_NORMAL 临界 ±5 分内
    4. 随机采样：10%，且每次运行至少保底采样 MIN_SAMPLE_PER_RUN 条正常case
    5. 手动全开：环境变量 REGPILOT_AUDIT_SAMPLE=1
"""

import os
import json
import random
import contextvars
from pathlib import Path
from datetime import datetime

AUDIT_DIR = Path("audit")
MIN_SAMPLE_PER_RUN = 2          # 每次运行至少保底采样的"正常case"条数
RANDOM_SAMPLE_RATE = 0.10       # 10%随机采样


# ══════════════════════════════════════════════
# 轮次标记（修复：审计记录此前无法区分 node_validate 首轮 / node_reflect 二次搜索）
# ══════════════════════════════════════════════
#
# 背景：score_relevance() 被 node_validate.py 和 node_reflect.py 共用（同一份代码，
# 非复制），此前审计记录的 call_tag 只有 relevance_fast/relevance_full 两种取值，
# 无法回答"这次判分发生在首轮还是二次搜索"——而这恰恰是最初发现EMC/LVD/62368-1
# 判分问题时最想追问的问题：同一条法规两轮判分是否一致。
#
# 用 contextvars 而非普通模块级变量：为未来可能的并发/批量跑多市场场景
# （协程/线程隔离）预留空间，比普通全局变量更安全，成本几乎为零。
# 用 contextvars 而非给 score_relevance() 新增参数：调用方（node_validate.py /
# node_reflect.py）在各自主循环开头调用一次 set_audit_round()，score_relevance()
# 本身不用改签名，维持"零侵入"设计原则。
_current_round = contextvars.ContextVar("regpilot_audit_round", default="primary")


def set_audit_round(round_tag: str) -> None:
    """node_validate() / node_reflect() 主函数开头各调用一次。"""
    _current_round.set(round_tag)


def get_audit_round() -> str:
    return _current_round.get()

# 边界分值判断需要用到 node_validate 的阈值常量，此处不 import（避免循环依赖
# node_validate → llm_audit → node_validate），直接复制阈值数字。
# 如果未来阈值改了，这里需要同步改——这是唯一例外于"单一数据源"原则的地方，
# 因为审计模块必须独立于业务模块，不能反向依赖。
_THRESHOLD_NORMAL = 75
_THRESHOLD_ATTENTION = 50
_BOUNDARY_MARGIN = 5


def _run_sample_state():
    """
    每次进程内的运行级采样计数器，用于保证 MIN_SAMPLE_PER_RUN 生效。
    用模块级可变状态（而非传参）实现，原因同 llm_client._call_log：
    审计埋点必须对调用方零侵入，不能要求 score_relevance() 多传一个计数器。
    """
    if not hasattr(_run_sample_state, "_count"):
        _run_sample_state._count = 0
    return _run_sample_state


def reset_audit_sample_state() -> None:
    """建议在每次完整 pipeline 运行（node_input 入口）前调用，与 reset_call_log()
    同一时机，避免跨 run 累积保底采样计数。"""
    _run_sample_state()._count = 0


def should_audit(
    *,
    score: float,
    has_regulation_id: bool,
    source_category: str | None,
    authority_level: str,
    is_forced_retain: bool = False,
) -> str | None:
    """
    返回触发原因字符串，或 None（不记录）。
    命名风格对齐 node_validate.expired_reason，同一套项目内命名习惯。

    ⚠️ 修复说明（此前的bug）：这里的 score 参数是 relevance_score
    （score_relevance() 的返回值，只可能是 0/30/60/100 四档），此前本函数
    直接拿它跟 THRESHOLD_NORMAL=75/THRESHOLD_ATTENTION=50 做±5边界比较，
    但 relevance_score 永远取不到 [70,80] 或 [45,55] 区间内的值——
    "boundary_score_*" 这两条触发条件因此从未真正命中过，且不报错，
    是个静默失效的死代码。边界分值判断需要的是加权后的 confidence，
    而 confidence 是 calculate_confidence() 在 score_relevance() 返回之后
    才算出来的（node_validate.py 主循环里），score_relevance() 内部
    （本函数的唯一调用现场）物理上拿不到这个值。
    修复方式：边界分值判断移到 should_audit_confidence()，由调用方在
    confidence 算出来之后单独调用——这和 is_forced_retain 单独在
    node_reflect.py 里开独立记录现场是同一个原则（"记录点跟着谁知道
    这件事走"），不是重新发明一套逻辑。
    """
    if os.getenv("REGPILOT_AUDIT_SAMPLE") == "1":
        return "manual_full_sample"

    is_official_like = authority_level in ("S", "A") or source_category == "official_source"

    if score <= 0 and (has_regulation_id or is_official_like):
        return "identity_signal_conflict"

    if is_forced_retain:
        return "forced_retain_fallback"

    state = _run_sample_state()
    if state._count < MIN_SAMPLE_PER_RUN or random.random() < RANDOM_SAMPLE_RATE:
        state._count += 1
        return "random_sample"

    return None


def should_audit_confidence(confidence: float) -> str | None:
    """
    边界分值判定，独立于 should_audit()——见上方 should_audit() 文档字符串的
    修复说明。调用时机：node_validate.py 主循环里 calculate_confidence() 之后。

    只做这一件事，不重复 should_audit() 里 identity_signal_conflict /
    forced_retain_fallback / random_sample 的判断，避免同一条记录被两套
    逻辑各判一次、可能重复采样。调用方按"任一函数返回非None就记录"的方式
    组合两者即可（互斥关系，不需要合并成一次调用）。
    """
    if (_THRESHOLD_NORMAL - _BOUNDARY_MARGIN) <= confidence <= (_THRESHOLD_NORMAL + _BOUNDARY_MARGIN):
        return "boundary_score_normal_line"
    if (_THRESHOLD_ATTENTION - _BOUNDARY_MARGIN) <= confidence <= (_THRESHOLD_ATTENTION + _BOUNDARY_MARGIN):
        return "boundary_score_attention_line"
    return None


def record_relevance_audit(
    *,
    run_id: str,
    call_tag: str,
    regulation_id: str | None,
    name: str,
    snippet: str,
    llm_raw_output: str,
    score: float,
    desc: str,
    trigger_reason: str,
    round_tag: str | None = None,        # ← 新增：None时自动读取当前contextvar
    source_url: str = "",                 # ← 新增：标注时用于对照report.md/核实来源
    domain: str = "",                     # ← 新增
    authority_level: str = "",            # ← 新增
    run_dir: str | Path | None = None,    # ← 新增：为 None 时从环境变量
                                           #   REGPILOT_RUN_DIR 兜底读取，与
                                           #   run_id 参数当前"调用方不传就
                                           #   读环境变量"的既有约定完全一致
                                           #   （见 node_validate.py/node_reflect.py
                                           #   三处调用点的 run_id=os.getenv(...)
                                           #   写法）。因此本次改动不需要动
                                           #   任何调用点。
) -> None:
    """
    追加写入 audit/<run_id>.jsonl 一行。只记录调用现场信息，不记录下游
    status/confidence——那需要在 determine_status() 之后才知道，而本函数
    的调用点在 score_relevance() 内部，早于 determine_status()。
    这是刻意的简化：审计的核心价值是"snippet→判分"这一步，下游状态可以
    在人工标注时通过 regulation_id 回查 report.md 对照，不值得为此在
    score_relevance() 和 determine_status() 之间搭一条数据传递链路
    （那会破坏 score_relevance() 单一职责："只管打分，不管下游怎么用"）。

    双写位置说明（与 collect_run_metrics 同一约定，但写法不同）：
        audit/<run_id>.jsonl        —— 唯一权威来源，label_audit.py /
                                        eval_llm_judgment.py 只读这里。
        <run_dir>/audit.jsonl       —— 单次运行排查副本，与 report.md/
                                        run.log/metrics.json 放一起。
                                        两者是同一条 record 的两个视图，
                                        本函数只 dumps 一次，写两处，
                                        不会数字对不上。区别于 metrics.json
                                        的整体覆盖写：这里两个文件都是
                                        追加写，因为一次 run 会产生多条
                                        审计记录。
        REGPILOT_RUN_DIR 未设置（比如单独跑 pytest 测本函数）时，
        run_dir 解析为 None，副本这一步直接跳过，只写 audit/ 主文件，
        不报错——和 run_id 环境变量缺省时退化为按天分组是同一个
        容错优先级。

    容错设计：本函数任何异常都不应该向上抛出——审计是可观测性组件，
    不是业务逻辑的一部分。参考 metrics_collector.py 在 main.py 里
    被 try/except 包裹的同一原则，但这里选择把 try/except 收在
    函数内部而不是留给调用方，因为本函数有两个调用点
    （score_relevance() 内部 + node_reflect.py 强制保留分支），
    在函数内部兜底一次，比让两个调用点分别包 try/except 更省事，
    也不会有遗漏风险。
    """
    try:
        AUDIT_DIR.mkdir(exist_ok=True)
        # snippet 截断长度需要和业务侧保持一致，而不是固定300——
        # full通道（relevance_full）2026-07起prompt里snippet是500字，
        # fast通道（relevance_fast）仍是300字。审计记录如果截断长度和
        # 实际喂给LLM的内容不一致，标注者看到的和LLM当时看到的就不是
        # 同一份输入，会削弱标注结果的参考价值。
        # confidence_boundary/reflect_forced_retain 这两个call_tag不是
        # 真实LLM调用现场（见should_audit_confidence()/forced_retain
        # 分支），沿用300即可，它们的snippet字段本来就只是给标注者
        # 提供上下文参考，不对应任何一次真实的prompt截断行为。
        snippet_limit = 500 if call_tag == "relevance_full" else 300
        record = {
            "run_id": run_id,
            "round": round_tag if round_tag is not None else get_audit_round(),
            "call_tag": call_tag,
            "trigger_reason": trigger_reason,
            "regulation_id": regulation_id,
            "name": name,
            "source_url": source_url,
            "domain": domain,
            "authority_level": authority_level,
            "snippet": (snippet or "")[:snippet_limit],
            "llm_raw_output": llm_raw_output,
            "llm_parsed_score": score,
            "llm_parsed_desc": desc,
            "timestamp": datetime.now().isoformat(),
        }
        line = json.dumps(record, ensure_ascii=False) + "\n"

        out_path = AUDIT_DIR / f"{run_id}.jsonl"
        with open(out_path, "a", encoding="utf-8") as f:
            f.write(line)

        # ← 新增：run_dir 未显式传入时，从环境变量兜底——与 node_validate.py/
        # node_reflect.py 三处调用点里 run_id=os.getenv("REGPILOT_RUN_ID", ...)
        # 是同一套约定，因此这三处调用点本次不需要任何改动。
        resolved_run_dir = run_dir if run_dir is not None else os.getenv("REGPILOT_RUN_DIR")
        if resolved_run_dir:
            run_dir_path = Path(resolved_run_dir)
            run_dir_path.mkdir(parents=True, exist_ok=True)
            copy_path = run_dir_path / "audit.jsonl"
            with open(copy_path, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception as e:
        print(f"   ⚠️ 审计记录写入失败（不影响主流程）：{e}")