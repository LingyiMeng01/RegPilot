"""
scripts/label_audit.py

交互式CLI，读取 audit/*.jsonl 中尚未标注的记录，按 regulation_id 分组展示
snippet+LLM判分，人工确认后追加写入 eval/labeled_cases.jsonl。

按 regulation_id 分组的原因：同一条法规可能因为不同 trigger_reason
（identity_signal_conflict / confidence_boundary / reflect_forced_retain）
产生多条审计记录，也可能横跨 primary（node_validate首轮）和 reflect
（node_reflect二次搜索）两轮各产生一条——分组展示能让标注者一次性看到
"这条法规到底发生了什么"，而不是被打散成互不相关的记录逐条追问，
尤其是"同一法规两轮判分是否一致"这个问题，只有放在一起看才容易判断。
regulation_id 为空的记录（不在规划清单内的检索噪音）不参与分组，
逐条单独展示——它们之间没有关联性，强行分组没有意义。

运行方式：python scripts/label_audit.py
"""

import json
from pathlib import Path
from itertools import groupby

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # 保证从 scripts/ 目录直接运行时也能 import src
from src.config_loader import get_regulation_meta

AUDIT_DIR = Path("audit")
LABELED_PATH = Path("eval/labeled_cases.jsonl")


def _load_labeled_keys() -> set:
    """去重依据：run_id + regulation_id + call_tag + timestamp（同一条audit记录
    只应该被标注一次，重复运行本脚本不应该重复问同一条）。"""
    if not LABELED_PATH.exists():
        return set()
    keys = set()
    with open(LABELED_PATH, "r", encoding="utf-8") as f:
        for line in f:
            rec = json.loads(line)
            keys.add((rec["run_id"], rec.get("regulation_id"), rec["call_tag"], rec["timestamp"]))
    return keys


def _load_pending_records() -> list:
    labeled_keys = _load_labeled_keys()
    pending = []
    for audit_file in sorted(AUDIT_DIR.glob("*.jsonl")):
        with open(audit_file, "r", encoding="utf-8") as f:
            for line in f:
                rec = json.loads(line)
                key = (rec["run_id"], rec.get("regulation_id"), rec["call_tag"], rec["timestamp"])
                if key not in labeled_keys:
                    pending.append(rec)
    return pending


def _group_pending(pending: list) -> list[tuple[str | None, list]]:
    """
    按 regulation_id 分组，保持"该 regulation_id 第一次出现"的相对顺序
    （不用 sorted()+groupby 那种先排序的写法，避免打乱审计记录本来的
    时间顺序——标注时按运行发生的先后顺序看，比按 regulation_id 字母序更直观）。

    regulation_id 为 None 的记录，每条各自成一个单独的"组"（组大小恒为1），
    不与其他 None 记录合并——它们之间没有关联，合并只会造成误导性的"分组"假象。
    """
    order: list[str | None] = []
    seen_keys = set()
    buckets: dict = {}
    for idx, rec in enumerate(pending):
        reg_id = rec.get("regulation_id")
        if reg_id is None:
            # 用索引构造唯一key，保证每条None记录各自单独成组
            group_key = f"__none_{idx}__"
        else:
            group_key = reg_id
        if group_key not in seen_keys:
            seen_keys.add(group_key)
            order.append(group_key)
            buckets[group_key] = []
        buckets[group_key].append(rec)
    return [(key, buckets[key]) for key in order]


def _extract_market_code(run_id: str) -> str:
    """
    从 run_id 反推市场代码。run_id 格式固定为
    <market_slug>_<category_slug>_<时间戳>（见 config_loader.get_market_slug()）。
    market_slug 目前恒为不含下划线的国家代码小写形式（"eu"/"us"/"uk"...），
    取第一段再转大写即可还原市场代码——不需要为此新增一张反查表，
    MARKET_NAME_MAP 本身的 value 集合就是这批代码。

    这是"按当前10个市场代码规律"的轻量假设，不是通用解析器：如果未来
    market_slug 本身可能包含下划线（比如新增复合地区代码），这里需要
    改成显式传参而不是从 run_id 反推。当前不做过度设计。
    """
    return run_id.split("_")[0].upper()


def _print_record(rec: dict) -> None:
    print(f"  轮次: {rec.get('round', '(未知，旧版记录)')}")
    print(f"  触发原因: {rec['trigger_reason']}")
    print(f"  标题: {rec['name']}")
    if rec.get("source_url"):
        print(f"  来源: {rec['source_url']}")
    print(f"  内容片段: {rec['snippet'][:200]}")
    print(f"  LLM判分: {rec['llm_parsed_score']}分（{rec['llm_parsed_desc']}）")
    print(f"  LLM原始输出: {rec['llm_raw_output']!r}")
    if rec["call_tag"] in ("confidence_boundary", "reflect_forced_retain"):
        print("  ⚠️ 注意：这不是一次真实LLM判分，是加权分数/兜底策略触发的记录，"
              "请针对「这个综合结果是否合理」作答，而非「LLM单次判分是否准确」")
    # ← 新增：disputed 争议提示（判分审计技术文档v1"已知边界"第9条落地）
    # 只在有 regulation_id 时查表——没有 regulation_id 的记录本来就不在
    # markets.yaml 规划清单里，查不到任何 status，不需要查。
    reg_id = rec.get("regulation_id")
    if reg_id:
        try:
            market_code = _extract_market_code(rec["run_id"])
            meta = get_regulation_meta(market_code, reg_id)
        except Exception:
            meta = None  # 查表失败不影响标注流程本身（容错优先于严格，
                         # 与llm_audit.py record_relevance_audit()同一原则）
        if meta and meta.get("status") == "disputed":
            print(f"  ⚠️ 业务侧已知争议：该法规适用范围存在争议——{meta.get('notes') or '（markets.yaml未填写具体说明）'}")
            print("     标注时请一并考虑：relevance=0 有可能是对已知争议的合理判断，不一定是LLM误判")


def _ask_and_label(rec: dict, out_f) -> bool:
    """返回是否新增了一条标注（跳过/无效输入返回False）。"""
    answer = input("  这个判断合理吗? [1]同意 [2]不同意 [3]跳过: ").strip()
    if answer == "3":
        print()
        return False
    if answer not in ("1", "2"):
        print("  输入无效，跳过本条\n")
        return False

    reason = ""
    if answer == "2":
        reason = input("  简单说说为什么不同意（可留空）: ").strip()

    labeled = {
        **rec,
        "human_agrees": (answer == "1"),
        "human_reason": reason,
    }
    out_f.write(json.dumps(labeled, ensure_ascii=False) + "\n")
    out_f.flush()
    print()
    return True


def main():
    pending = _load_pending_records()
    if not pending:
        print("✅ 没有待标注的审计记录（audit/ 目录为空，或已全部标注完）")
        return

    groups = _group_pending(pending)
    print(f"共 {len(pending)} 条待标注记录，归入 {len(groups)} 组\n")
    LABELED_PATH.parent.mkdir(exist_ok=True)

    labeled_count = 0
    with open(LABELED_PATH, "a", encoding="utf-8") as out_f:
        for gi, (group_key, recs) in enumerate(groups, 1):
            # __none_ 前缀是内部去重用的合成key，不应该展示给标注者
            display_key = "（无regulation_id，检索噪音条目）" if str(group_key).startswith("__none_") else group_key
            if len(recs) > 1:
                rounds = {r.get("round", "?") for r in recs}
                # 组内出现多个不同round，是最值得关注的一类分组——直接标出来，
                # 提示标注者这里可能存在"同一法规跨轮次判分不一致"的情况
                round_hint = f"（跨轮次：{'/'.join(sorted(rounds))}）" if len(rounds) > 1 else ""
                print(f"━━ [组 {gi}/{len(groups)}] regulation_id: {display_key}　"
                      f"共 {len(recs)} 条记录 {round_hint} ━━")
            else:
                print(f"━━ [组 {gi}/{len(groups)}] regulation_id: {display_key}　单条记录 ━━")

            for ri, rec in enumerate(recs, 1):
                if len(recs) > 1:
                    print(f"  · 第 {ri}/{len(recs)} 条")
                _print_record(rec)
                if _ask_and_label(rec, out_f):
                    labeled_count += 1

            print()

    print(f"✅ 本次标注完成，新增 {labeled_count} 条到 {LABELED_PATH}")


if __name__ == "__main__":
    main()