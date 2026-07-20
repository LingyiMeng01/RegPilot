"""
RegPilot — AI Regulatory Intelligence Agent
入口文件：调用完整 LangGraph 工作流，生成合规报告
"""
import sys
import os
import json
import logging
from datetime import datetime
from pathlib import Path
from src.llm_client import reset_call_log
from src.utils.llm_audit import reset_audit_sample_state
from src.config_loader import get_market_slug, get_category_slug, CODE_TO_MARKET_NAME_MAP  # ← 新增 CODE_TO_MARKET_NAME_MAP
from src.orchestrator_graph import orchestrator_graph  # ← 新增
from src.graph import parse_graph  # ← 新增：解析 graph 单独导入，先于 run_id 构建调用

MAX_CLARIFICATION_ROUNDS = 3  # ← 新增：最大追问轮数，超过则终止并提示人工介入


def _get_next_user_turn(turn_idx: int) -> str:
    """
    输入源占位函数：模拟用户分轮次输入。
    真实接入 CLI/前端时，只替换这个函数的实现（比如改成 input() 或读取前端请求），
    resolve_user_input() 的循环控制逻辑不需要改动。
    """
    simulated_turns = ["我们想出口一批产品", "带无线充电的power bank", "卖到欧盟和美国"]
    if turn_idx >= len(simulated_turns):
        raise IndexError("模拟输入已耗尽")
    return simulated_turns[turn_idx]


def resolve_user_input() -> dict:
    """
    编排输入解析：调用 parse_graph，若需要澄清则追加下一轮用户输入重新解析，
    直到解析成功或达到 MAX_CLARIFICATION_ROUNDS 上限。

    达到上限仍未解析成功：当前判定为需要人工介入，抛出异常终止（占位行为——
    真实生产场景下这里应该是把控制权交还给前端/CLI，让用户在更长时间跨度内
    继续补充，而不是硬终止；现在没有真实交互式输入源，用"超限终止"模拟这个
    边界条件，接入真实输入源时把 raise 换成"返回控制权"即可，循环结构不用大改）。
    """
    accumulated_input = ""
    for turn_idx in range(MAX_CLARIFICATION_ROUNDS):
        next_turn = _get_next_user_turn(turn_idx)
        accumulated_input = f"{accumulated_input} {next_turn}".strip()

        parse_result = parse_graph.invoke({"raw_user_input": accumulated_input})

        if not parse_result.get("needs_clarification"):
            return parse_result

        for reason in parse_result["clarification_reasons"]:
            print(f"❓ {reason}")

    raise RuntimeError(
        f"⚠️ 已追问 {MAX_CLARIFICATION_ROUNDS} 轮仍未解析出有效市场/品类，"
        f"建议人工介入核实用户意图。最后一次输入：「{accumulated_input}」"
    )

class _Tee:
    """
    stdout/stderr 复制器：同时写入原始终端流和日志文件，逐次 flush。

    设计动机（2026-07-03 定位的问题）：
      节点代码全部用裸 print()，不经过 logging。此前只有 logging 的
      FileHandler 会落盘，print() 只进终端——终端输出能被 Tee-Object
      之类的外部工具录下来，但那是"进程外抓取"，不保证同步落盘，
      进程被强行中断时缓冲区内容会丢失（已复现：run.log 只有 httpx
      请求日志，一条节点 print 都没有）。

      这里改为在 Python 进程内部接管 sys.stdout/stderr，让每一次
      write() 都同时写终端 + 写文件 + 立即 flush，不依赖任何外部
      重定向工具，也不需要逐个改造节点里的 print() 调用。
    """
    def __init__(self, *streams):
        self._streams = streams

    def write(self, data):
        for s in self._streams:
            s.write(data)
            s.flush()   # 每次写入立即落盘，避免进程被杀时丢失缓冲内容

    def flush(self):
        for s in self._streams:
            s.flush()

    # logging.StreamHandler 会探测 stream 是否有这些属性/方法，
    # 缺失时某些环境下会报 AttributeError，这里透传给第一个真实流
    def isatty(self):
        return self._streams[0].isatty() if hasattr(self._streams[0], "isatty") else False

    def fileno(self):
        return self._streams[0].fileno()


OUTPUT_DIR = Path("runs")


def setup_run_logging(run_id: str) -> Path:
    """
    为本次运行创建独立目录，接管 stdout/stderr，使 print() 和 logging
    的输出统一实时落盘到 run.log，同时仍然实时显示在终端。
    """
    run_dir = OUTPUT_DIR / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    log_path = run_dir / "run.log"
    log_file = open(log_path, "a", encoding="utf-8", buffering=1)  # 行缓冲

    # ── 接管 stdout/stderr：所有 print() 自动双写 + 立即flush ──
    # 必须在 logging.basicConfig 之前完成，这样 StreamHandler(sys.stdout)
    # 拿到的已经是被 Tee 接管后的对象
    sys.stdout = _Tee(sys.__stdout__, log_file)
    sys.stderr = _Tee(sys.__stderr__, log_file)

    # ── 只保留 StreamHandler，不再用 FileHandler ──
    # 原因：FileHandler 和 Tee 都会写文件，若两者都在，logger.info() 的
    # 内容会在 run.log 里出现两次（一次经StreamHandler→Tee，一次经FileHandler）。
    # 现在 Tee 已经统一负责落盘，StreamHandler 只需要把日志送进 stdout 即可。
    logging.basicConfig(
        level=logging.INFO,
        format="%(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
        force=True,  # 防止 import 链上游模块已调用过 basicConfig 导致本次配置不生效
    )

    # ── 第三方库请求级日志噪音抑制 ──
    # httpx/httpcore/openai 内部按 INFO 级别打印每次 HTTP 请求，
    # root logger 设为 INFO 后会被放出来，刷屏且掩盖节点自己的 print 进度。
    for noisy_logger in ("httpx", "httpcore", "openai"):
        logging.getLogger(noisy_logger).setLevel(logging.WARNING)

    return run_dir


from src.graph import graph
from src.utils.metrics_collector import collect_run_metrics


# ← 新增函数：整个函数是新加的，放在 main() 定义之前
def _build_run_id(market: str, category: str) -> str:
    """
    run_id 格式：<market_slug>_<category_slug>_<时间戳>，如 eu_portablepowerbank_20260708_143012。
    market_slug / category_slug 复用 config_loader 的唯一权威映射，不在本文件重复维护。
    """
    market_slug = get_market_slug(market)
    category_slug = get_category_slug(category)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"{market_slug}_{category_slug}_{timestamp}"


def main():
    # ── 先跑输入解析（独立 parse_graph），拿到标准化市场/品类后再构建 run_id ──
    parse_result = resolve_user_input()

    # ← 改动：node_parse_input 现在写入 target_markets（列表），
    #   单市场主流程显式取第一个，并把市场代码转回中文名（保持报告展示质量
    #   与此前一致，load_market_config也同时兼容中文名/代码两种输入）。
    market_code = parse_result["target_markets"][0]
    initial_state = {
        "target_market": CODE_TO_MARKET_NAME_MAP.get(market_code, market_code),
        "product_category": parse_result["product_category"],
        "product_attributes": parse_result.get("product_attributes"),  # ← 新增
    }

    run_id = _build_run_id(initial_state["target_market"], initial_state["product_category"])
    run_dir = setup_run_logging(run_id)
    logger = logging.getLogger("regpilot")

    # ← 新增三行：审计/调用日志的运行级重置 + run_id 透传
    os.environ["REGPILOT_RUN_ID"] = run_id
    os.environ["REGPILOT_RUN_DIR"] = str(run_dir)
    reset_call_log()
    reset_audit_sample_state()

    logger.info("=" * 50)
    logger.info(f"🚀 RegPilot 启动中... run_id={run_id}")
    logger.info("=" * 50)

    # ← 删除：原来这里有一份 initial_state = {...}，已经挪到函数最上面了，
    #    这里不要重复定义

    logger.info(f"\n📋 目标市场：{initial_state['target_market']}")
    logger.info(f"📦 产品类别：{initial_state['product_category']}")
    logger.info("\n" + "=" * 50)

    final_state = graph.invoke(initial_state)

    # ── 指标收集（不影响主流程）──
    # 复用本次运行已有的 run_id / run_dir：metrics/<run_id>.json 是
    # 跨run统计分析的权威数据源（aggregate_metrics.py 扫描这里），
    # runs/<run_id>/metrics.json 是同一份数据的副本，方便按 run_id
    # 一次性找齐 report.md / run.log / state_snapshot.json / metrics.json
    # 四个文件排查具体某次运行的问题。
    # try/except 包裹：可观测性组件本身出错，不应该让已经跑完的
    # 主流程（报告已生成）被连带判定为失败。
    try:
        collect_run_metrics(final_state, run_id=run_id, run_dir=run_dir)
    except Exception as e:
        logger.warning(f"⚠️ 指标收集失败（不影响主流程，报告已正常生成）：{e}")

    report_path = run_dir / "report.md"
    report_path.write_text(final_state["final_report"], encoding="utf-8")

    snapshot_path = run_dir / "state_snapshot.json"
    snapshot_path.write_text(
        json.dumps(final_state, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )

    logger.info("\n" + "=" * 50)
    logger.info("📊 RegPilot 合规报告")
    logger.info("=" * 50)
    logger.info(final_state["final_report"])

    logger.info(f"\n✅ 报告已保存至：{report_path}")
    logger.info(f"✅ 日志已保存至：{run_dir / 'run.log'}")
    logger.info(f"✅ State 快照已保存至：{snapshot_path}")


def main_orchestrator():
    """
    多市场（或单市场，二者统一走同一路径）编排入口。

    与 main() 的区别：main() 直接调用单市场 main_graph，适合已确定只处理
    一个市场的场景；main_orchestrator() 面向"用户输入可能提到1个或多个
    市场"的场景，市场数量的判断、并行调度均由 orchestrator_graph 内部完成，
    调用方不需要预先知道会跑几个市场。

    多轮追问逻辑与 resolve_user_input() 同构（复用 MAX_CLARIFICATION_ROUNDS/
    _get_next_user_turn()），因为 orchestrator_graph 的 parse 节点与单市场
    parse_graph 用的是同一个 node_parse_input，行为一致。
    """
    accumulated_input = ""
    for turn_idx in range(MAX_CLARIFICATION_ROUNDS):
        next_turn = _get_next_user_turn(turn_idx)
        accumulated_input = f"{accumulated_input} {next_turn}".strip()

        result = orchestrator_graph.invoke({"raw_user_input": accumulated_input})

        if not result.get("needs_clarification"):
            print("\n" + "=" * 50)
            print("📊 RegPilot 多市场编排报告")
            print("=" * 50)
            print(result.get("final_report", "（无报告内容，请检查 orchestrator_run_id 对应目录）"))
            return

        for reason in result.get("clarification_reasons", []):
            print(f"❓ {reason}")

    raise RuntimeError(
        f"⚠️ 已追问 {MAX_CLARIFICATION_ROUNDS} 轮仍未解析出有效市场/品类，建议人工介入。"
    )


if __name__ == "__main__":
    # main()                  # 单市场直接调用主流程（保留原有行为，一次只处理一个市场）
    main_orchestrator()        # 多市场编排入口（本次新增），单/多市场输入均可，二选一运行