"""
node_compare.py — 多市场对比节点（编排层雏形）

范围（雏形阶段，刻意收窄）：
    - 只做基础统计对比（法规总数/normal/attention/forced_retain等），复用
      report_summary_utils.build_report_summary_stats()（唯一权威统计口径，
      不重新手写任何过滤条件）——不做优先级排序算法、不做跨市场交叉验证
      推理，这些留给后续阶段。
    - 单市场输入（market_count==1）时，对比表退化为单列展示，复用同一套
      渲染路径，不需要两套逻辑（与 orchestrator_graph.py 里"单市场也走
      fan-out长度1"的设计一致）。
    - 某市场分支失败时"显示但标注失败"：对比表中该市场列的数字全部
      不展示（因为无数据可展示），并在报告顶部显式列出失败原因，不静默跳过。
"""

from src.utils.report_summary_utils import build_report_summary_stats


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
    stats = build_report_summary_stats(regulations, reflect_log)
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
]


def render_comparison_report(summary: dict, product_category: str) -> str:
    """
    渲染跨市场对比 Markdown。单市场（market_count==1）时仍走同一套渲染，
    只是只有一列，不强行包装成"对比"措辞。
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
            "各市场独立报告（见下方链接）。跨市场认证成本/周期估算、优先级排序等深度分析"
            "属于后续版本规划内容，当前雏形版本仅提供统计层面的横向对比。\n"
        )
        lines.append("### 各市场完整报告")
        for r in ok_rows:
            lines.append(f"- [{r['target_market_display']}]({r['report_path_hint']})")

    return "\n".join(lines)


def node_compare(state: dict) -> dict:
    """LangGraph 节点函数（join节点）：state 为 OrchestratorState。"""
    market_results = state.get("market_results", {})
    print(f"⏳ 对比节点：正在汇总 {len(market_results)} 个市场分支的结果...")

    summary = build_comparison_summary(market_results)
    print(f"✅ 对比节点完成 — 成功 {summary['ok_count']} / 失败 {summary['failed_count']}")

    return {
        **state,
        "comparison_summary": summary,
    }