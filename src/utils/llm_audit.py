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
    disputed_threshold_overridden: bool = False,  # ← 新增（2026-08）：这条记录对应的
                                           #   判分调用发生时，regulation_meta.status
                                           #   是否已被 disputed_threshold_confirmed_ids
                                           #   覆盖为 None（即该法规已被数值阈值机制
                                           #   确认适用，不再走disputed语义评分模板）。
                                           #   修复 label_audit.py 的误导性gap：不加
                                           #   这个字段，标注者会看到一条"已确定适用"
                                           #   的记录却被提示"这可能是对争议的合理低分
                                           #   判断"，与实际情况相悖。默认 False 保证
                                           #   旧调用点（不了解此字段的调用方）行为不变。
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
            "disputed_threshold_overridden": disputed_threshold_overridden,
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


# ══════════════════════════════════════════════
# node_deep_dive 专用审计记录（独立于 record_relevance_audit()）
# ══════════════════════════════════════════════
#
# 为什么不复用 record_relevance_audit()：字段结构本质不同——relevance审计记录
# 的是"snippet→单次LLM判分"，deep_dive审计记录的是"sufficiency判断本身"
# （sufficient/next_query/reasoning），没有 llm_parsed_score/desc 这类
# 相关性打分特有的字段。硬套同一个函数会导致一半字段永远是占位值，
# 违反"记录点跟着谁知道这件事走"这条原则的字段层面延伸。
#
# 无条件记录：不经过 should_audit() 采样判断，与 forced_retain_fallback
# 同一设计原则——这类调用量本身就小（每条法规最多 MAX_DEEP_DIVE_RETRIES+1 次），
# 审查价值高，抽样反而会漏掉真正值得核对的记录。

def record_deep_dive_audit(
    *,
    run_id: str,
    call_tag: str,           # "deep_dive_sufficiency"
    regulation_id: str | None,
    market: str,
    iteration: int,
    sufficient: bool | None,     # None = 本次调用解析失败
    next_query: str | None,
    reasoning: str,
    trigger_reason: str,         # "gap_assessment_normal" | "gap_assessment_loop_detected" | "gap_assessment_capped"
    round_tag: str | None = None,
    run_dir: str | Path | None = None,
) -> None:
    """
    追加写入 audit/<run_id>.jsonl（与 record_relevance_audit() 共用同一份
    文件，靠 call_tag 区分记录类型，不新开文件——与"round字段而非拆文件区分
    primary/reflect轮次"是同一个设计选择：同一次run的审计记录集中在一处，
    方便人工按run_id一次性核查完整判分/判断轨迹）。

    容错设计与写入位置完全对齐 record_relevance_audit()，不重复展开说明。
    """
    try:
        AUDIT_DIR.mkdir(exist_ok=True)
        record = {
            "run_id": run_id,
            "round": round_tag if round_tag is not None else get_audit_round(),
            "call_tag": call_tag,
            "trigger_reason": trigger_reason,
            "regulation_id": regulation_id,
            "market": market,
            "iteration": iteration,
            "sufficient": sufficient,
            "next_query": next_query,
            "reasoning": (reasoning or "")[:500],
            "timestamp": datetime.now().isoformat(),
        }
        line = json.dumps(record, ensure_ascii=False) + "\n"

        out_path = AUDIT_DIR / f"{run_id}.jsonl"
        with open(out_path, "a", encoding="utf-8") as f:
            f.write(line)

        resolved_run_dir = run_dir if run_dir is not None else os.getenv("REGPILOT_RUN_DIR")
        if resolved_run_dir:
            run_dir_path = Path(resolved_run_dir)
            run_dir_path.mkdir(parents=True, exist_ok=True)
            copy_path = run_dir_path / "audit.jsonl"
            with open(copy_path, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception as e:
        print(f"   ⚠️ deep_dive审计记录写入失败（不影响主流程）：{e}")


# ══════════════════════════════════════════════
# reflect gap-driven 单步重试审计（2026-07新增，任务2）
# ══════════════════════════════════════════════
#
# 设计原则：无条件记录，不经过 should_audit() 的采样判断——与
# forced_retain_fallback 是同一条设计原则的应用（见文件头/should_audit()
# 文档字符串："强制保留本身已经是100%值得记录的信号"）。gap判断调用量小
# （只在 reflect_item_with_gap_retry() 的重试循环内触发，非全量条目），
# 但审查价值高：人工标注时要判断"LLM在gap_type三选一里是不是被迫凑了个
# 勉强答案"，这件事必须逐条人工核对，抽样反而会漏掉真正有问题的那几条。
#
# 字段复用说明（与 should_audit_confidence() 复用 llm_parsed_score 存
# confidence、不存 relevance_score，是同一种"记录格式字段不新增，语义按
# call_tag 区分"的既有模式，详见 record_relevance_audit() 文档字符串）：
#     llm_parsed_desc  → 存 "{gap_type}:{missing_entity}"，不是 relevance
#                         的文字描述
#     llm_parsed_score → 存本次是第几次重试（attempt，从1开始），不是分数
#     trigger_reason   → "gap_assessment_loop_detected"（判定为原地打转，
#                         即将转入强制保留分支）或 "gap_assessment_normal"
#                         （正常生成新查询，继续重试）

def record_gap_assessment_audit(
    *,
    run_id: str,
    regulation_id: str | None,
    name: str,
    snippet: str,
    llm_raw_output: str,
    gap_type: str,
    missing_entity: str,
    attempt: int,
    loop_detected: bool,
    source_url: str = "",
    domain: str = "",
    authority_level: str = "",
    run_dir: str | Path | None = None,
    disputed_threshold_overridden: bool = False,  # ← 新增（2026-08）：透传给
                                           #   record_relevance_audit()，见该函数
                                           #   同名参数说明。gap判断同样可能发生在
                                           #   一条已被数值阈值确认适用的disputed
                                           #   法规上（reflect_item_with_gap_retry()
                                           #   的 disputed_threshold_confirmed_ids
                                           #   在调用现场已经可知），不加这个字段，
                                           #   label_audit.py 会对这类记录同样误报
                                           #   争议提示。
) -> None:
    """
    reflect_item_with_gap_retry() 的唯一调用入口，每次LLM gap判断后调用一次，
    无条件写入（不调用 should_audit()）。round_tag 固定为 "reflect"——
    gap-driven重试只发生在 node_reflect.py 的二次搜索阶段，不存在 primary
    轮次的调用现场，与 forced_retain_fallback 的轮次标记方式一致，不依赖
    contextvar 自动读取（虽然此时 contextvar 也确实是 "reflect"，显式传入
    更清楚，避免未来调用点顺序调整导致隐式依赖出错）。
    """
    trigger_reason = "gap_assessment_loop_detected" if loop_detected else "gap_assessment_normal"
    record_relevance_audit(
        run_id=run_id,
        call_tag="reflect_gap_assessment",
        regulation_id=regulation_id,
        name=name,
        snippet=snippet,
        llm_raw_output=llm_raw_output,
        score=float(attempt),
        desc=f"{gap_type}:{missing_entity}",
        trigger_reason=trigger_reason,
        round_tag="reflect",
        source_url=source_url,
        domain=domain,
        authority_level=authority_level,
        run_dir=run_dir,
        disputed_threshold_overridden=disputed_threshold_overridden,
    )

# ══════════════════════════════════════════════
# parse_input 自然语言解析质量审计（2026-08新增）
# ══════════════════════════════════════════════
#
# 职责：记录 node_parse_input() 每次LLM调用的"用户原话 → 结构化抽取结果"，
# 供后续人工标注积累成 parse_extraction_accuracy_pct（eval_llm_judgment.py）。
# 与 record_relevance_audit() 是姊妹函数但字段结构本质不同——relevance审计
# 记的是"regulation_id+snippet→单一分数"，这里记的是"用户整句话→市场/品类/
# 属性/销售上下文/未映射内容 多字段联合抽取结果"，没有regulation_id/snippet
# 这类以单条法规为中心的字段，硬套 record_relevance_audit() 会导致大量字段
# 常年是无意义占位值，违反"记录点跟着谁知道这件事走"这条原则的字段层面延伸
# （与 record_deep_dive_audit() 不复用 record_relevance_audit() 是同一决策）。
#
# 采样策略：无条件全量记录，不经过 should_audit()——单次会话最多
# MAX_CLARIFICATION_ROUNDS(3) + MAX_ATTRIBUTE_CLARIFICATION_ROUNDS(5) ≈ 8次
# 调用，量级和 forced_retain_fallback/reflect_gap_assessment 同级，且这是
# 下游一切判断（市场/品类/属性/disputed_threshold）的源头输入，审查价值
# 高于抽样成本，抽样反而会漏掉真正该复核的那几条。
#
# run_id 来源说明：本函数被调用时（node_parse_input 执行期间），最终的
# <market_slug>_<category_slug>_<时间戳> run_id 还未算出（市场/品类本身
# 就是这次解析要产出的结果）。main.py::resolve_user_input() 在驱动
# parse_graph 之前会把 REGPILOT_RUN_ID 环境变量临时设为 parse阶段的
# 占位ID（时间戳+随机后缀），本函数调用方（node_parse_input.py）按
# 既有约定读取该环境变量即可，不需要新增参数传递链路。因此 parse阶段
# 审计记录会落在 audit/<parse_hint>.jsonl，与后续 regulation 阶段的
# audit/<final_run_id>.jsonl 是两个不同文件——这是"parse阶段身份尚未
# 确定"这一架构现实的直接体现，label_audit.py 按目录扫描 audit/*.jsonl，
# 不受影响。

def record_parse_input_audit(
    *,
    run_id: str,
    trigger_reason: str,      # "initial_parse" | "market_category_clarification_parse"
                               # | "attribute_clarification_response_parse"
    outcome: str,              # "resolved" | "needs_clarification"
    raw_user_input: str,       # 不截断——这是标注时唯一的判断依据，截断会
                               #   直接损害审计价值，与 llm_raw_output 从不
                               #   截断是同一考量
    llm_raw_output: str,       # 不截断
    parsed_summary: dict,      # outcome=="resolved" 时：{target_markets,
                               #   product_category, mentioned_attributes,
                               #   sales_mode, sales_scale,
                               #   unmapped_user_context,
                               #   newly_declined_attributes}
                               # outcome=="needs_clarification" 时：
                               #   {market_codes_raw, category_canonical_raw,
                               #   missing, reasons}
                               # 两种结构不统一shape，因为两种场景下"值得
                               #   标注者核对什么"根本不同
    attribute_clarification_round: int | None = None,
    round_tag: str | None = None,
    run_dir: str | Path | None = None,
) -> None:
    """
    node_parse_input() 的唯一审计入口，两个调用点（成功分支 / 缺市场品类
    需要澄清分支）共用本函数，用 outcome 字段区分，不拆成两个函数——两者
    共享同一套"这次解析准不准"的评估问题，只是产出结构不同，不满足
    record_deep_dive_audit() 那种"字段结构完全不同该拆分"的判定标准。

    容错/双写位置设计与 record_relevance_audit() 完全对齐，不重复展开。
    """
    try:
        AUDIT_DIR.mkdir(exist_ok=True)
        record = {
            "run_id": run_id,
            "round": round_tag if round_tag is not None else get_audit_round(),
            "call_tag": "parse_input_extraction",
            "trigger_reason": trigger_reason,
            "outcome": outcome,
            "regulation_id": None,   # ← 恒为None：本记录不以单条法规为中心，
                                     #   与 label_audit.py 现有"regulation_id
                                     #   为空的记录各自单独成组"逻辑天然兼容，
                                     #   不需要改动分组代码
            "attribute_clarification_round": attribute_clarification_round,
            "raw_user_input": raw_user_input,
            "llm_raw_output": llm_raw_output,
            "parsed_summary": parsed_summary,
            "timestamp": datetime.now().isoformat(),
        }
        line = json.dumps(record, ensure_ascii=False) + "\n"

        out_path = AUDIT_DIR / f"{run_id}.jsonl"
        with open(out_path, "a", encoding="utf-8") as f:
            f.write(line)

        resolved_run_dir = run_dir if run_dir is not None else os.getenv("REGPILOT_RUN_DIR")
        if resolved_run_dir:
            run_dir_path = Path(resolved_run_dir)
            run_dir_path.mkdir(parents=True, exist_ok=True)
            copy_path = run_dir_path / "audit.jsonl"
            with open(copy_path, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception as e:
        print(f"   ⚠️ parse_input审计记录写入失败（不影响主流程）：{e}")