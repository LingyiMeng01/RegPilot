"""
scripts/aggregate_metrics.py

用法：
    python scripts/aggregate_metrics.py                    # 汇总全部
    python scripts/aggregate_metrics.py --prefix eu_powerbank  # 只看某组前缀

职责：读取 metrics/*.json，输出均值/范围，量化"波动幅度"本身——
这是你现在最缺的东西：不是"数字是多少"，而是"数字稳不稳"。
"""

import json
import argparse
import statistics
from pathlib import Path
from collections import Counter


def load_metrics(prefix: str = None) -> list[dict]:
    files = sorted(Path("metrics").glob("*.json"))
    data = [json.loads(f.read_text(encoding="utf-8")) for f in files]
    if prefix:
        data = [d for d in data if d["run_id"].startswith(prefix)]
    return data


def _fmt_range(values: list[float]) -> str:
    if not values:
        return "N/A（无数据）"
    if len(values) == 1:
        return f"{values[0]}（仅1次运行，无法评估波动）"
    return (
        f"均值={statistics.mean(values):.1f}, "
        f"标准差={statistics.pstdev(values):.1f}, "
        f"范围=[{min(values)}, {max(values)}]"
    )


def load_parse_metrics(kind: str) -> list[dict]:
    """
    kind: "parse_input_success" | "parse_input_failures"

    与 load_metrics() 分开维护而不是加个参数复用——那个函数假设了
    core_regulation_coverage_pct 等法规管线字段一定存在（如
    d["core_regulation_coverage_pct"]），直接对 parse 指标复用会在下游
    统计处因缺字段报 KeyError。两类文件字段结构本质不同，理由与
    metrics_collector.record_parse_outcome() 不复用 collect_run_metrics()
    的 schema 是同一条原则。
    """
    target_dir = Path("metrics") / kind
    if not target_dir.exists():
        return []
    files = sorted(target_dir.glob("*.json"))
    return [json.loads(f.read_text(encoding="utf-8")) for f in files]


def print_parse_phase_summary():
    """
    parse阶段（用户输入解析）质量汇总——与常规法规管线指标
    （load_metrics() 扫描的 metrics/*.json）完全独立的另一套统计口径，
    对应 metrics_collector.record_parse_outcome() 写入的
    metrics/parse_input_success|failures/ 两个目录。

    调用方需要在 main() 里把这个函数放在"常规指标为空则直接return"
    这条早退检查**之前**调用——否则一旦所有会话都在parse阶段就追问
    耗尽失败（一条常规 metrics/<run_id>.json 都不会产生，因为流程
    根本没跑到 main_graph/orchestrator_graph），"parse彻底失败率"这个
    本该最值得被看到的信号反而会因为常规指标为空而被提前 return 挡在
    外面，完全展示不出来——这正是本次改动要修复的问题。
    """
    successes = load_parse_metrics("parse_input_success")
    failures  = load_parse_metrics("parse_input_failures")
    total = len(successes) + len(failures)

    print("═══ Parse阶段（用户输入解析）质量汇总 ═══\n")
    if total == 0:
        print("⚠️ 未找到任何 parse 阶段记录（metrics/parse_input_success|failures/ 均为空）\n")
        return

    failure_rate = len(failures) / total * 100
    print(
        f"【parse彻底失败率】 {len(failures)}/{total} = {failure_rate:.1f}%  "
        f"← 追问轮数耗尽仍未解析出有效市场/品类的会话占比，理想值=0"
    )

    if successes:
        rounds_used = [s.get("clarification_rounds_used", 0) for s in successes]
        exceptions  = [s.get("parse_llm_exception_count", 0) for s in successes]
        print(f"【成功会话·追问轮数】     {_fmt_range(rounds_used)}")
        print(
            f"【成功会话·LLM异常次数】 {_fmt_range(exceptions)}  "
            f"← 理想值=0，非0说明infra不稳定但最终自愈，与最终彻底失败（上面那行）不同"
        )

    if failures:
        print("\n【失败会话明细】")
        for f in failures:
            print(
                f"   {f.get('run_id_hint', '?'):24s} "
                f"追问轮数={f.get('clarification_rounds_used')} "
                f"LLM异常={f.get('parse_llm_exception_count')} "
                f"最后输入={f.get('last_raw_user_input', '')!r}"
            )

    print()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--prefix", default=None, help="按run_id前缀过滤，如 eu_powerbank")
    args = parser.parse_args()

    # ← 新增：parse阶段汇总放在常规指标早退检查之前——即便下面
    # load_metrics() 为空（比如所有会话都在parse阶段就彻底失败，
    # 一条常规 metrics/<run_id>.json 都不会产生），这部分也应该正常
    # 展示，不能被下面的 return 挡住。
    print_parse_phase_summary()

    data = load_metrics(args.prefix)
    if not data:
        print("⚠️ metrics/ 目录下没有找到匹配的常规运行记录，先跑几次 collect_run_metrics()")
        return

    print(f"═══ 汇总 {len(data)} 次运行" + (f"（前缀：{args.prefix}）" if args.prefix else "") + " ═══\n")

    coverages = [d["core_regulation_coverage_pct"] for d in data if d["core_regulation_coverage_pct"] is not None]
    identity  = [d["identity_match_rate_pct"] for d in data if d["identity_match_rate_pct"] is not None]
    retains   = [d["forced_retain_count"] for d in data]
    truncated = [d for d in data if d.get("report_truncated") is True]

    print(f"【核心法规覆盖率】  {_fmt_range(coverages)}")
    print(f"【身份识别命中率】  {_fmt_range(identity)}  ← 预期本身就会波动，不是bug")
    print(f"【强制保留触发次数】{_fmt_range(retains)}   ← 越低越好，检索质量的直接信号")
    print(f"【报告截断出现次数】{len(truncated)}/{len(data)}  ← 理想值=0，出现即需排查")

    print("\n【噪音拦截分布（累加）】")
    total_reasons = Counter()
    for d in data:
        total_reasons.update(d.get("noise_filter_breakdown", {}))
    total_expired = sum(total_reasons.values())
    for reason, count in total_reasons.most_common():
        pct = count / total_expired * 100 if total_expired else 0
        print(f"   {reason:30s} {count:4d} 条 ({pct:.0f}%)")
    if total_reasons.get("untagged"):
        print("   ⚠️ 存在 untagged 条目——检查 node_validate.py 的 expired_reason 补丁是否已应用")

    print("\n【每次运行明细】")
    for d in data:
        print(
            f"   {d['run_id']:24s} "
            f"市场={d.get('market','?'):6s} "
            f"覆盖率={d['core_regulation_coverage_pct']}% "
            f"识别率={d['identity_match_rate_pct']}% "
            f"强制保留={d['forced_retain_count']} "
            f"截断={'是' if d.get('report_truncated') else '否'}"
        )


if __name__ == "__main__":
    main()