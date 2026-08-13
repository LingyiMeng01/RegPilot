"""
node_compare.py — 多市场对比节点（编排层雏形）

范围（雏形阶段，刻意收窄）：
    - 基础统计对比（法规总数/normal/attention/forced_retain等），复用
      report_summary_utils.build_report_summary_stats()（唯一权威统计口径，
      不重新手写任何过滤条件）。
    - 单市场输入（market_count==1）时，对比表退化为单列展示，复用同一套
      渲染路径，不需要两套逻辑（与 orchestrator_graph.py 里"单市场也走
      fan-out长度1"的设计一致）。
    - 某市场分支失败时"显示但标注失败"：对比表中该市场列的数字全部
      不展示（因为无数据可展示），并在报告顶部显式列出失败原因，不静默跳过。

2026-07 新增：跨市场优先级排序框架 + 保守版结构性冲突警示。
    设计定位（详见 docs/Overview.md 判据A+B框架讨论，务必在维护时保持这条
    边界）：优先级分数本身保持确定性加权公式，不用LLM计算——这是此前已经
    否决过的"让LLM给优先级印象分"方案的直接推论，延续项目"Rules first,
    LLM only as fallback"纪律。LLM角色收窄到"把已经算好的结构化数据组织成
    警示文案"，不参与排序数字本身的产生，也不判断"是不是冲突"（冲突探测
    是纯规则的结构性事实读取，见 detect_structural_conflicts()）。

2026-07 新增（deep_dive集成）：generate_conflict_warnings()
    的prompt新增第三部分只读上下文——从各市场 final_state["deep_dive_results"]
    里挑出与本次警示相关（出现在 conflicts 或 priority_rows 前5名）的法规，
    附带其 estimated_timeline_range/estimated_cost_range 供LLM在警示文案里
    引用（见 _build_deep_dive_context()）。

    边界（与"排序公式确定性"这条既有原则同源，不要在后续维护中破坏）：
        - deep_dive数据【不参与】compute_priority_ranking()的加权公式，
          只作为generate_conflict_warnings()的只读补充素材——区间估算不是
          精确数，参与打分公式会让排序结果"看起来精确但底层模糊"。
        - deep_dive数据【不改变】detect_structural_conflicts()的探测结果，
          冲突判定仍然只看跨市场status是否一致这一条结构性事实。
        - deep_dive_results 缺失该法规的 regulation_id（比如该法规
          should_deep_dive() 判定跳过、或对应市场分支尚未跑过deep_dive节点）
          时，_build_deep_dive_context() 静默跳过，不报错、不影响
          conflict_warnings 的正常生成——deep_dive数据是"有则更好、没有
          也不影响主流程"的增量信息，不是必需依赖。
        - estimated_*_range 若为"未搜到具体信息，建议咨询认证机构"占位文案，
          system_prompt 显式要求LLM必须如实转述该状态，不得替换为具体数字
          或做推测性估算——这与 node_deep_dive.py 里"结构化抽取阶段禁止
          编造数字"的护栏是同一条风控原则贯穿到警示文案生成这一步。
"""

from datetime import datetime
from src import config_loader
from src.llm_client import ask_regpilot
from src.utils.report_summary_utils import build_report_summary_stats
from src.utils.priority_scoring import score_regulation_priority, build_priority_note  # 暂时未在本文件使用，留作后续 detect_structural_conflicts 场景需要文案时复用


def _stats_row(market_code: str, result: dict) -> dict:
    if result.get("status") != "ok":
        return {
            "market_code": market_code,
            "ok": False,
            "error": result.get("error", "未知错误"),
            "stage": result.get("stage", "未知阶段"),
        }
    final_state = result["final_state"]
    regulations = final_state.get("supplemented_regulations", [])
    reflect_log = final_state.get("reflect_log", [])
    deep_dive_results = final_state.get("deep_dive_results") or {}  # ← 新增
    stats = build_report_summary_stats(regulations, reflect_log, deep_dive_results=deep_dive_results)  # ← 改动
    return {
        "market_code": market_code,
        "ok": True,
        "target_market_display": final_state.get("target_market", market_code),
        "stats": stats,
        "report_path_hint": f"{market_code}/report.md",
    }


def build_comparison_summary(market_results: dict[str, dict]) -> dict:
    """
    纯函数：market_results = {market_code: run_single_market()的返回值}。
    返回结构化对比结果（供 render_comparison_report() 渲染，也可直接
    落盘为 comparison_summary.json 供后续阶段的优先级排序/跨市场推理复用，
    不需要重新解析 Markdown）。
    """
    rows = [_stats_row(code, result) for code, result in market_results.items()]
    ok_count = sum(1 for r in rows if r["ok"])
    return {
        "market_count": len(rows),
        "ok_count": ok_count,
        "failed_count": len(rows) - ok_count,
        "rows": rows,
    }


_COMPARE_FIELDS = [
    ("active_total", "正文条目数"),
    ("normal_count", "✅正常"),
    ("attention_count", "⚠️建议核实"),
    ("forced_retain_count", "🔴强制保留"),
    ("standard_interpretation_count", "📘标准解读来源"),
    ("expired_count", "❌已过期（附录）"),
    ("deep_dive_completed_count", "🔍已完成深挖"),  # ← 新增
]


# ══════════════════════════════════════════════
# 优先级打分：唯一权威实现见 src/utils/priority_scoring.py
# ══════════════════════════════════════════════
# node_plan.py（单市场展示）与本模块（跨市场对比）共用同一套确定性打分
# 逻辑，不允许各自维护一份——见该模块头部文档字符串。
# 下方导入沿用原有的模块内名称（_mandatory_strength_score 等），保持
# compute_priority_ranking() 与既有测试（test_regression.py 里
# TestPriorityScoringDimensions/TestWeightedScoreNormalization 用
# node_compare_mod._mandatory_strength_score 等方式访问）无需改动。
from src.utils.priority_scoring import (
    PRIORITY_WEIGHTS,
    _mandatory_strength_score,
    _effective_urgency_score,
    _market_tier_score,
    _sales_context_score,
    _weighted_score,
)


def compute_priority_ranking(
    market_results: dict[str, dict],
    sales_mode: str | None = None,
    sales_scale: str | None = None,
) -> list[dict]:
    """
    跨市场法规优先级排序。把所有成功市场分支里 status 为
    normal/attention 的法规（forced_retain占位与expired附录条目不参与
    排序——它们不构成"值得优先安排认证工作"的候选，语义上是"暂时无法
    采信"或"已过期"，排序的是"该优先处理哪条已确认/待核实的法规"这个
    问题）拍平成一张表，按加权分数降序排列。

    否决权边界：本函数只影响排序展示顺序，不改变任何条目的 status，
    不是新的否决点。
    """
    sales_context_score = _sales_context_score(sales_mode, sales_scale)

    rows = []
    for market_code, result in market_results.items():
        if result.get("status") != "ok":
            continue
        final_state = result["final_state"]
        try:
            market_tier = config_loader.load_market_config(market_code).get("tier")
        except Exception:
            market_tier = None

        for reg in final_state.get("supplemented_regulations", []):
            if reg.get("status") not in ("normal", "attention"):
                continue
            # ← 修复1（2026-07 debug）：is_forced_retain 条目的 status 恒为
            # "attention"（见 node_reflect.py 设计不变量），上面这行过滤条件
            # 本身拦不住它。此前的实现和函数文档字符串（"forced_retain占位
            # 与expired附录条目不参与排序"）自相矛盾——一条"两轮搜索都没
            # 找到可信来源、请勿直接采信"的占位记录，不应该和真正确认过的
            # 法规一起参与优先级打分、并排出现在排序表里，这与该字段的
            # 既定语义直接冲突，必须显式排除。
            if reg.get("is_forced_retain"):
                continue
            regulation_id = reg.get("regulation_id")
            # ← 修复2（2026-07 debug）：没有 regulation_id 的条目是非规划范围
            # 内的检索噪音（seed_queries 带回、未被身份识别环节确认归属），
            # 不应该以"中性默认分"混进"核心法规优先级排序"表——这类噪音
            # 没有 markets.yaml 里的法律状态/生效日期可查，get_regulation_meta()
            # 对它们必然返回 None，强行给它们打一个 50~60 分的默认分并排到
            # 排序表里，会让用户误以为这是一条值得优先处理的核心法规。
            # detect_structural_conflicts() 已经对同样的情况做了
            # `if not rid: continue`，这里补齐同一条过滤，保持同一文件内
            # 两个函数的过滤口径一致。
            if not regulation_id:
                continue
            meta = config_loader.get_regulation_meta(market_code, regulation_id)

            dims = {
                "mandatory_strength": _mandatory_strength_score(meta.get("status") if meta else None),
                "effective_urgency": _effective_urgency_score(meta.get("effective_date") if meta else None),
                "market_tier": _market_tier_score(market_tier),
                "sales_context": sales_context_score,
            }
            score = _weighted_score(dims)

            rows.append({
                "market_code": market_code,
                "regulation_id": regulation_id,
                "name": reg.get("name", ""),
                "status": reg.get("status"),
                "regulation_status": meta.get("status") if meta else None,
                "effective_date": meta.get("effective_date") if meta else None,
                "priority_score": round(score, 1),
                "score_breakdown": {
                    k: (round(v, 1) if v is not None else None) for k, v in dims.items()
                },
            })

    rows.sort(key=lambda r: r["priority_score"], reverse=True)
    return rows


# ══════════════════════════════════════════════
# 保守版结构性冲突探测 + 警示文案生成（2026-07新增）
# ══════════════════════════════════════════════

def detect_structural_conflicts(market_results: dict[str, dict]) -> list[dict]:
    """
    只识别能直接从已有字段读出的事实性冲突，不做"是不是冲突"的LLM判断，
    不需要加权公式：同一 regulation_id（多为跨市场底层标准，如
    IEC_62368_1/UN_38_3）在不同市场分支里的最终 status 不一致（如EU判
    normal，US判attention）。同一份底层标准理论上不该在不同市场"忽然
    不可信"，出现不一致本身就是结构性事实，值得人工核对——这是规则判断，
    不是"多个都说得通、依赖权衡"的多解判断，所以不用LLM。
    """
    by_regulation: dict[str, list[dict]] = {}
    for market_code, result in market_results.items():
        if result.get("status") != "ok":
            continue
        for reg in result["final_state"].get("supplemented_regulations", []):
            rid = reg.get("regulation_id")
            if not rid:
                continue
            by_regulation.setdefault(rid, []).append({
                "market_code": market_code,
                "name": reg.get("name", ""),
                "status": reg.get("status"),
            })

    conflicts = []
    for rid, instances in by_regulation.items():
        if len(instances) < 2:
            continue
        if len({inst["status"] for inst in instances}) > 1:
            conflicts.append({
                "regulation_id": rid,
                "name": instances[0]["name"],
                "instances": instances,
            })
    return conflicts


def _build_deep_dive_context(
    market_results: dict[str, dict],
    conflicts: list[dict],
    priority_rows: list[dict],
) -> str:
    """
    从各市场分支的 deep_dive_results 里，只挑出与本次警示文案相关的法规
    （出现在 conflicts 或 priority_rows 前5名里的 regulation_id），拼成
    一段只读文本追加进 CONFLICT_WARNING_PROMPT_TEMPLATE。

    刻意窄范围：不是把所有市场的 deep_dive_results 全量拼进prompt——
    警示文案只关心"排序靠前/有冲突"的法规，全量塞入既浪费token也稀释
    LLM对真正重要信号的注意力。

    否决权边界：这里产出的文本只作为LLM生成警示文案的参考素材，不参与
    compute_priority_ranking()的加权公式、不改变conflicts的探测结果——
    与"deep_dive数据不参与排序，只作只读上下文"的既定设计一致（详见
    node_deep_dive.py 与本文件模块docstring的分工声明）。
    """
    relevant_ids = {c["regulation_id"] for c in conflicts}
    relevant_ids |= {r["regulation_id"] for r in priority_rows[:5]}
    if not relevant_ids:
        return "（无）"

    lines = []
    for market_code, result in market_results.items():
        if result.get("status") != "ok":
            continue
        deep_dive_results = result["final_state"].get("deep_dive_results") or {}
        for rid, dd in deep_dive_results.items():
            if rid not in relevant_ids:
                continue
            lines.append(
                f"- [{market_code}] regulation_id={rid}："
                f"预估周期={dd.get('estimated_timeline_range', '未提供')}，"
                f"预估费用={dd.get('estimated_cost_range', '未提供')}"
                f"（数据状态：{dd.get('sufficiency_status', '未知')}）"
            )
    return "\n".join(lines) if lines else "（无）"


CONFLICT_WARNING_PROMPT_TEMPLATE = """
以下是跨市场对比中检测到的结构性信号，请将其组织成简洁的中文警示说明，
供出口合规负责人参考。

一、跨市场状态不一致的法规（同一底层标准在不同市场判定结果不同，建议人工核对）：
{conflict_summary}

二、当前优先级排序前列条目（仅供参考，具体排序依据见各市场报告）：
{priority_summary}

三、相关法规的深挖预估信息（只读参考；若标注"未搜到具体信息"表示确实没有查到，
不代表你可以自行估算填补）：
{deep_dive_summary}

要求：
- 只能引用上面提供的法规名称、市场代码、状态、周期/费用估算，不得编造未出现在
  以上三部分列表中的法规、费用、认证周期等任何数据
- 第三部分的周期/费用信息若为"未搜到具体信息，建议咨询认证机构"，警示文案中
  只能如实转述这一状态，不得替换为具体数字或做任何推测性估算
- 每条警示不超过2句话，总计不超过5条
- 输出纯文本，不使用markdown标题
"""


def generate_conflict_warnings(
    conflicts: list[dict],
    priority_rows: list[dict],
    product_category: str,
    deep_dive_summary: str = "（无）",   # ← 新增
) -> str:
    """
    LLM角色仅限于"把已有结构化数据组织成人类可读的警示文案"，不参与
    conflicts/priority_rows 本身的产生（前者是规则探测，后者是确定性加权
    公式），复用 node_report.generate_action_suggestions() 同一套反幻觉
    护栏模式（system_prompt强制"不得引用清单外内容、不得编造数字"）。

    ← 修复5（2026-07 debug）：本函数命名为"冲突警示"，调用契约收紧为
    conflicts 非空才有意义被调用——priority_rows 单独存在时不构成"警示"，
    只是正常的排序结果，已经由 render_comparison_report() 的表格单独展示，
    不需要再花一次LLM调用重复组织成"警示"文案。节点侧调用方
    （node_compare()）已经在 conflicts 非空时才调用本函数；这里保留
    "conflicts 为空直接返回空字符串"的内部兜底，是为了让本函数自身的
    契约在被其他调用方直接调用时也保持正确，不依赖调用方总是记得先判断。

    ← 批次2新增：deep_dive_summary 是只读上下文（见 _build_deep_dive_context()），
    LLM可以在警示文案里提及已完成深挖法规的周期/费用估算，但这段文本本身
    不参与 conflicts/priority_rows 的产生，也不改变本函数原有"conflicts为空
    直接返回空字符串"的契约——deep_dive_summary 有内容但 conflicts 为空时，
    调用方（node_compare()）依然不会触发本函数调用，deep_dive信息此时
    不会出现在任何警示文案里，这是刻意的（见 node_compare() 内的调用条件
    未变）。
    """
    if not conflicts:
        return ""

    conflict_summary = "\n".join(
        f"- {c['name']}（regulation_id={c['regulation_id']}）："
        + "，".join(f"{inst['market_code']}={inst['status']}" for inst in c["instances"])
        for c in conflicts
    ) or "（未检测到跨市场状态不一致的法规）"

    top_rows = priority_rows[:5]
    priority_summary = "\n".join(
        f"- [{r['market_code']}] {r['name']}（分数={r['priority_score']}，当前状态={r['status']}）"
        for r in top_rows
    ) or "（无可排序条目）"

    prompt = CONFLICT_WARNING_PROMPT_TEMPLATE.format(
        conflict_summary=conflict_summary,
        priority_summary=priority_summary,
        deep_dive_summary=deep_dive_summary,   # ← 新增
    )

    system_prompt = (
        "你是跨境出口合规顾问。基于提供的结构化对比数据生成警示说明，"
        "不得引用列表外的法规或编造具体数据（费用/周期/日期等），"
        "只能对已提供的字段做归纳性说明；若某字段标注为'未搜到具体信息'，"
        "必须如实转述该状态，不得替换为具体数字。"   # ← 追加一句
    )

    try:
        warnings_text, _finish_reason = ask_regpilot(
            user_question=prompt,
            system_prompt=system_prompt,
            model="deepseek-v4-pro",
            thinking=False,
            temperature=0.2,
            max_tokens=1024,
            timeout=60.0,
            max_retries=2,
            retry_backoff=(3, 8),
            return_meta=True,
            call_tag="compare_conflict_warning",
        )
        return warnings_text or ""
    except Exception as e:
        print(f"   ⚠️ 警示文案生成失败（不影响对比数字/排序本身）：{e}")
        return ""


def render_comparison_report(
    summary: dict,
    product_category: str,
    priority_rows: list | None = None,
    conflict_warnings: str = "",
) -> str:
    """
    渲染跨市场对比 Markdown。单市场（market_count==1）时仍走同一套渲染，
    只是只有一列，不强行包装成"对比"措辞。priority_rows/conflict_warnings
    为空时对应区块直接跳过，不展示空表格（单市场场景下排序意义不大，
    调用方可以选择不传，见 node_compare() 里的调用条件）。
    """
    rows = summary["rows"]
    is_multi = summary["market_count"] > 1

    lines = [f"# RegPilot {'多市场对比' if is_multi else '合规情报'}报告\n"]
    lines.append(f"**产品类别**：{product_category}\n")

    if summary["failed_count"] > 0:
        failed_rows = [r for r in rows if not r["ok"]]
        lines.append("> ⚠️ 以下市场分支执行失败，未纳入对比数据（建议单独重试该市场）：\n")
        for r in failed_rows:
            lines.append(f"> - **{r['market_code']}**：{r['error']}（失败阶段：{r['stage']}）")
        lines.append("")

    ok_rows = [r for r in rows if r["ok"]]
    if ok_rows:
        header = "| 指标 | " + " | ".join(r["target_market_display"] for r in ok_rows) + " |"
        sep = "|---|" + "---|" * len(ok_rows)
        lines.append(header)
        lines.append(sep)
        for field_key, field_label in _COMPARE_FIELDS:
            row_vals = [str(r["stats"].get(field_key, 0)) for r in ok_rows]
            lines.append(f"| {field_label} | " + " | ".join(row_vals) + " |")
        lines.append("")
        lines.append(
            "> 说明：以上为各市场法规清单的统计口径对比，具体法规明细与行动建议请查看"
            "各市场独立报告（见下方链接）。跨市场认证成本/周期估算等深度分析属于后续"
            "版本规划内容，当前版本仅提供统计层面的横向对比与下方的优先级排序框架。\n"
        )

    if priority_rows:
        lines.append("### 跨市场优先级排序（框架版，权重为占位值，待真实数据校准）")
        lines.append("| 排序 | 市场 | 法规 | 状态 | 生效日期 | 优先级分数 |")
        lines.append("|---|---|---|---|---|---|")
        for i, r in enumerate(priority_rows, 1):
            lines.append(
                f"| {i} | {r['market_code']} | {r['name']} | {r['status']} | "
                f"{r.get('effective_date') or '—'} | {r['priority_score']} |"
            )
        lines.append(
            "\n> 排序依据：法规强制性、生效紧迫度、市场层级、销售上下文四个维度加权，"
            "权重当前为占位值，会随真实多市场运行数据陆续校准，不代表最终结论。\n"
        )

    if conflict_warnings:
        lines.append("### 需要关注的信号")
        lines.append(conflict_warnings.strip())
        lines.append("")

    if ok_rows:
        lines.append("### 各市场完整报告")
        for r in ok_rows:
            lines.append(f"- [{r['target_market_display']}]({r['report_path_hint']})")

    return "\n".join(lines)

def node_compare(state: dict) -> dict:
    """LangGraph 节点函数（join节点）：state 为 OrchestratorState。"""
    market_results = state.get("market_results", {})
    print(f"⏳ 对比节点：正在汇总 {len(market_results)} 个市场分支的结果...")

    summary = build_comparison_summary(market_results)

    # 优先级排序/冲突警示只在真正的多市场场景下有意义（单市场时"排序"和
    # "跨市场冲突"这两个概念本身不成立，跳过而非展示一张单行/空表格）。
    priority_rows: list = []
    conflicts: list = []
    conflict_warnings = ""
    if summary["market_count"] > 1 and summary["ok_count"] > 0:
        priority_rows = compute_priority_ranking(
            market_results,
            sales_mode=state.get("sales_mode"),
            sales_scale=state.get("sales_scale"),
        )
        conflicts = detect_structural_conflicts(market_results)
        # ← 修复5（2026-07 debug）：generate_conflict_warnings() 顾名思义是
        # "冲突警示"，此前只要 priority_rows 非空就会调用一次LLM——多市场
        # 运行只要有正常排序结果、哪怕完全没有跨市场状态冲突，也会照样
        # 触发一次LLM调用去生成一段"警示"文案，函数命名和实际触发条件
        # 不一致，也带来不必要的LLM调用成本。现在改为只在真正探测到结构性
        # 冲突（conflicts 非空）时才调用——没有冲突就不该有"警示"，
        # 优先级排序表本身已经通过 render_comparison_report() 的表格单独
        # 展示，不需要靠这段文案重复传达。
        if conflicts:
            deep_dive_summary = _build_deep_dive_context(market_results, conflicts, priority_rows)  # ← 这行漏了
            conflict_warnings = generate_conflict_warnings(
                conflicts, priority_rows, state.get("product_category", ""),
                deep_dive_summary=deep_dive_summary,
            )

    # ← 修复3（2026-07 debug）：priority_ranking/conflict_warnings 此前只写入
    # OrchestratorState 的两个独立顶层字段，node_finalize() 落盘
    # comparison_summary.json 时只序列化 state["comparison_summary"]，
    # 这两块数据实际上不会进入磁盘文件——与 build_comparison_summary()
    # 自己文档字符串里"落盘为 comparison_summary.json 供后续阶段的优先级
    # 排序/跨市场推理复用，不需要重新解析 Markdown"的承诺自相矛盾。
    # 现在把它们同时并入 summary 字典本身，随 comparison_summary 一起
    # 落盘——render_comparison_report()/orchestrator_graph.node_finalize()
    # 仍然按原有方式从 state 顶层字段读取用于渲染，两处是同一份数据的
    # 两个视图，不会出现数字对不上的问题（此处赋值和 return 里的顶层字段
    # 使用同一个 priority_rows/conflict_warnings 变量）。
    summary["priority_ranking"] = priority_rows
    summary["conflict_warnings"] = conflict_warnings
    summary["structural_conflicts"] = conflicts

    print(f"✅ 对比节点完成 — 成功 {summary['ok_count']} / 失败 {summary['failed_count']}")

    return {
        "comparison_summary": summary,
        "priority_ranking": priority_rows,
        "conflict_warnings": conflict_warnings,
    }