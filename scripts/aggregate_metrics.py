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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--prefix", default=None, help="按run_id前缀过滤，如 eu_powerbank")
    args = parser.parse_args()

    data = load_metrics(args.prefix)
    if not data:
        print("⚠️ metrics/ 目录下没有找到匹配的记录，先跑几次 collect_run_metrics()")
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