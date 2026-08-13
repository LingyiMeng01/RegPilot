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
regulation_id 为空的记录不参与分组，逐条单独展示——它们之间没有关联性，
强行分组没有意义。这类记录当前有两种来源，展示时会分别打上不同标签
（见 main() 内的 display_key 判断，按 call_tag 区分）：
  - 检索噪音条目（relevance系记录，不在规划清单内）
  - parse_input_extraction 记录（2026-08新增，见下方"两类审计对象"说明）

════════════════════════════════════════════════════════════════════
三类审计对象（2026-08起，本脚本同时服务三条独立的审计线）              # ← 由"两类"改为"三类"
════════════════════════════════════════════════════════════════════
1. relevance/gap 系（call_tag: relevance_fast/relevance_full/
   confidence_boundary/reflect_forced_retain/reflect_gap_assessment）：
   评估"LLM/规则对某条法规的判分是否合理"，字段以 regulation_id+snippet+
   分数为中心，用 _print_record() 的默认分支展示（reflect_gap_assessment
   的"分数"字段语义已换成"第几次重试"，见_print_record()内对应提示）。
2. parse_input_extraction：评估"LLM从用户原话里抽取的市场/品类/属性/
   销售上下文是否准确"，没有 regulation_id/snippet/分数这类概念，用
   _print_parse_input_record() 单独展示。
3. deep_dive_sufficiency（2026-08新增）：评估"信息是否已经足够回答测试项/
   流程/费用这组问题"的充分性判断本身，字段结构（sufficient/next_query/
   reasoning）与前两类均不同，用 _print_deep_dive_record() 单独展示——
   此前缺失这个专属展示函数会导致标注到这类记录时直接 KeyError 崩溃。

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


def _print_parse_input_record(rec: dict) -> None:
    """
    call_tag=="parse_input_extraction" 的专属展示逻辑（2026-08新增）。

    字段结构与 relevance 系记录（regulation_id+snippet+单一分数）完全不同——
    没有 name/snippet/llm_parsed_score/llm_parsed_desc，不能复用 _print_record()
    主体逻辑，否则会因缺字段直接 KeyError。标注问题也不同："LLM判分对不对"
    换成了"LLM从用户这句话里抽取出的市场/品类/属性/销售上下文/未映射内容，
    是否准确反映了用户的真实意图"——一次多字段联合判断，不做成结构化多选，
    沿用现有"[1]同意 [2]不同意 [3]跳过"，不同意时的自由文本理由用来指出
    具体哪个字段错了（与项目现有"单人标注场景不做过度结构化"原则一致）。
    """
    print(f"  轮次: {rec.get('round', '(未知)')}")
    print(f"  场景: {rec.get('trigger_reason', '(未知)')} | 结果: {rec.get('outcome', '(未知)')}")
    if rec.get("attribute_clarification_round") is not None:
        print(f"  属性追问轮次: {rec['attribute_clarification_round']}")
    print(f"  用户原话: {rec.get('raw_user_input', '')!r}")
    print(f"  LLM原始输出: {rec.get('llm_raw_output', '')!r}")
    summary = rec.get("parsed_summary") or {}
    if rec.get("outcome") == "resolved":
        print(f"  解析结果: 市场={summary.get('target_markets')} "
              f"品类={summary.get('product_category')} "
              f"识别属性={summary.get('mentioned_attributes')} "
              f"销售模式={summary.get('sales_mode')} 销售规模={summary.get('sales_scale')}")
        if summary.get("unmapped_user_context"):
            print(f"  未映射内容: {summary['unmapped_user_context']!r}")
        if summary.get("newly_declined_attributes"):
            print(f"  本轮新增拒答属性: {summary['newly_declined_attributes']}")
    else:
        print(f"  解析结果: 市场候选(过滤前)={summary.get('market_codes_raw')} "
              f"品类候选(过滤前)={summary.get('category_canonical_raw')} "
              f"缺失字段={summary.get('missing')}")
        if summary.get("reasons"):
            print(f"  澄清理由: {summary['reasons']}")
    print("  ℹ️ 请核对：LLM从用户原话中抽取的信息是否准确、有无遗漏或误判，"
          "而非评判某个具体判分是否合理")


def _print_deep_dive_record(rec: dict) -> None:
    """
    call_tag=="deep_dive_sufficiency" 的专属展示逻辑（2026-08新增，修复
    _print_record() 默认分支因缺少 name/snippet/llm_parsed_score/
    llm_parsed_desc 四个字段而崩溃的问题）。

    字段结构与 relevance 系记录完全不同（无单一分数概念），标注问题也不同：
    "这次充分性判断（信息够不够、该不该继续搜）是否合理"，而不是"这个分数打得
    对不对"。sufficient=None 时代表本次LLM调用本身解析失败，标注时应核对
    reasoning 是否如实反映了这一点，而非评判某次检索内容本身。

    完整字段定义权威见《LLM决策审计技术文档v2》§五。
    """
    print(f"  轮次: {rec.get('round', '(未知)')}")
    print(f"  场景: {rec.get('trigger_reason', '(未知)')}")
    print(f"  市场: {rec.get('market', '(未知)')} | 第{rec.get('iteration', '?')}轮")

    sufficient = rec.get("sufficient")
    if sufficient is True:
        sufficient_label = "充分（判定信息已足够）"
    elif sufficient is False:
        sufficient_label = "不充分（判定需要继续检索）"
    else:
        sufficient_label = "解析失败（LLM输出无法解析，sufficient为None）"
    print(f"  充分性判断: {sufficient_label}")
    print(f"  下一步查询词: {rec.get('next_query') or '(无，判定已充分或解析失败)'}")
    print(f"  判断依据: {rec.get('reasoning', '')!r}")

    if rec.get("trigger_reason") == "gap_assessment_loop_detected":
        print("  ⚠️ 注意：本次判定为原地打转（连续两次生成相同查询词），"
              "请核对这个终止判断是否合理，而非核对某次搜索内容本身")
    elif rec.get("trigger_reason") == "gap_assessment_parse_failed":
        print("  ⚠️ 注意：本次LLM输出解析失败，请核对是否属于真实的解析异常，"
              "而非可以被容忍的格式微小偏差")

    print("  ℹ️ 请核对：这次「信息够不够、该不该继续搜」的判断本身是否合理，"
          "而非评判某一次检索结果的内容质量")


def _print_record(rec: dict) -> None:
    if rec.get("call_tag") == "parse_input_extraction":
        _print_parse_input_record(rec)
        return
    if rec.get("call_tag") == "deep_dive_sufficiency":          # ← 新增
        _print_deep_dive_record(rec)                             # ← 新增
        return                                                   # ← 新增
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
    if rec["call_tag"] == "reflect_gap_assessment":               # ← 新增
        print("  ℹ️ 提示：上方「LLM判分」栏此处语义已换成"           # ← 新增
              "「第N次重试（分）：gap_type:missing_entity（描述）」，"  # ← 新增
              "并非真实相关性分数，标注时请核对gap诊断本身是否合理")   # ← 新增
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
        if meta and meta.get("status") == "disputed" and not rec.get("disputed_threshold_overridden"):
            print(f"  ⚠️ 业务侧已知争议：该法规适用范围存在争议——{meta.get('notes') or '（markets.yaml未填写具体说明）'}")
            print("     标注时请一并考虑：relevance=0 有可能是对已知争议的合理判断，不一定是LLM误判")
        elif meta and meta.get("status") == "disputed" and rec.get("disputed_threshold_overridden"):
            # ← 新增（2026-08，修复此前的误导性gap）：该法规虽然 markets.yaml
            # 里标注 disputed，但打分那一刻已被数值阈值机制（disputed_threshold）
            # 确认适用，本次判分实际走的是非disputed模板——不应再提示"这可能是
            # 对争议的合理低分判断"，否则会误导标注者把一条本该按"确定适用"
            # 正常评判的记录，错误地往"争议豁免"的方向解读。
            print(f"  ℹ️ 该法规 markets.yaml 标注为争议法规，但本次判分时已被用户提供的"
                  f"数值参数确认适用（disputed_threshold机制），判分走的是非争议模板")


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
            # __none_ 前缀是内部去重用的合成key，不应该展示给标注者；
            # None分组目前有两种来源（检索噪音条目 / parse_input解析记录），
            # 按组内第一条记录的 call_tag 区分文案，避免"检索噪音条目"这个
            # 说法套在 parse_input_extraction 记录上造成误导。
            if str(group_key).startswith("__none_"):
                display_key = (
                    "（parse_input解析记录）"
                    if recs[0].get("call_tag") == "parse_input_extraction"
                    else "（无regulation_id，检索噪音条目）"
                )
            else:
                display_key = group_key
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