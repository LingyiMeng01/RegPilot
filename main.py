"""
RegPilot — AI Regulatory Intelligence Agent
入口文件：调用完整 LangGraph 工作流，生成合规报告
"""
import sys
import os
import json
import logging
import uuid
from datetime import datetime
from pathlib import Path
from src.llm_client import reset_call_log
from src.utils.llm_audit import reset_audit_sample_state
from src.config_loader import get_market_slug, get_category_slug, CODE_TO_MARKET_NAME_MAP
from src.orchestrator_graph import build_orchestrator_graph, build_orchestrator_run_id
from src.graph import build_parse_graph, build_graph, MAX_CLARIFICATION_ROUNDS  # ← 改动：
# parse_graph 不再提供不带checkpointer的模块级实例，改为导入 build_parse_graph 工厂函数；
# MAX_CLARIFICATION_ROUNDS 迁移到 graph.py（parse_graph 内部条件边需要用到），
# 本文件不再自己定义一份。

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command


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


def _get_simulated_attribute_answer(questions: list[dict]) -> str:
    """
    属性澄清专用模拟应答函数（占位，真实接入时替换）。

    ← 2026-08 改动：返回单个字符串而非按属性分组的字典——答案现在整体
    回灌进 raw_user_input，由 node_parse_input 统一解析，不需要调用方
    预先按属性拆分。这里模拟用户用一句自然语言同时回答本轮全部问题。
    """
    print("\n" + "=" * 50)
    print("🚩 系统需要以下产品参数才能判断法规适用性：")
    for q in questions:
        print(f"   - ({q.get('regulation_name', '')}) {q.get('question', '')}")
    print("=" * 50)
    return "工作电压是80V"  # 模拟回答


def _extract_interrupt_payload(compiled_graph, config: dict) -> dict | None:
    """
    提取当前待处理中断的payload，无待处理中断则返回 None。

    ⚠️ 需要你本地核对：不同 LangGraph 小版本对"如何读取待处理中断"的
    推荐API有差异（有的版本 invoke() 返回值里直接带 "__interrupt__" 键，
    有的需要 get_state(config).tasks[i].interrupts）。下面用的是
    get_state().tasks 这条更长期稳定的官方文档路径，如果你安装的版本
    行为不一致，请先手动跑一次触发中断的最小case验证这个函数的判断逻辑
    （与此前 market_branch_worker.py::_extract_pending_interrupt() 的
    实现思路一致，本函数是重构后唯一保留的版本）。
    """
    snapshot = compiled_graph.get_state(config)
    if not snapshot.next:
        return None
    for task in snapshot.tasks:
        if getattr(task, "interrupts", None):
            payload = task.interrupts[0].value
            return payload if isinstance(payload, dict) else {"raw": payload}
    return None


def resolve_user_input(run_id_hint: str) -> dict:
    """
    编排输入解析：驱动带 checkpointer 的 parse_graph，完成"市场/品类追问"
    与"disputed_threshold属性澄清"两类多轮追问，直至 graph 运行到 END。

    ← 2026-08 重构：此前是 main.py 内部的 Python for 循环，每轮重新
    invoke() 一次不带 checkpointer 的 parse_graph；现在改为图内部
    interrupt()/Command(resume=...) 驱动，两类追问在同一次 graph 会话里
    连续完成，parse阶段结束时 product_attributes 已经包含全部已确认的
    disputed_threshold 判断结果。

    run_id_hint：本次 parse 阶段 checkpoint 的 thread_id，此时还不知道
    最终的 market/category（那正是本函数要解析出来的东西），用一个
    调用方生成的临时ID即可——parse checkpoint 的生命周期只服务于 parse
    阶段本身，与后续 main_graph/orchestrator_graph 的最终 run_id 无关。

    达到 MAX_CLARIFICATION_ROUNDS 上限仍未解析成功：抛出异常终止
    （占位行为——真实生产场景下这里应该是把控制权交还给前端/CLI，
    让用户在更长时间跨度内继续补充，而不是硬终止；现在没有真实交互式
    输入源，用"超限终止"模拟这个边界条件）。

    已知遗留：runs/_parse_tmp/ 下的临时 checkpoint 文件当前不会被主动
    清理，会随运行次数累积。属于运维层面的技术债，本轮不处理。

    ← 2026-08新增：把 REGPILOT_RUN_ID 临时设为本次 parse 阶段的占位ID，
    供 node_parse_input.py 内部的 record_parse_input_audit() 按既有约定
    （os.getenv("REGPILOT_RUN_ID", ...)）读取——此时最终的
    <market_slug>_<category_slug>_<时间戳> run_id 还未算出（市场/品类
    本身就是这次解析要产出的结果），不能等到那时候才有审计记录能落地。
    函数返回后，main()/main_orchestrator() 会用最终 run_id 覆盖这个
    环境变量（不冲突），因此 parse 阶段审计记录会落在
    audit/<run_id_hint>.jsonl，与后续 regulation 阶段的
    audit/<最终run_id>.jsonl 是两个文件——这是"parse阶段身份尚未确定"
    这一架构现实的直接体现，label_audit.py 按目录扫描 audit/*.jsonl，
    两个文件都能扫到，不受影响。
    """
    os.environ["REGPILOT_RUN_ID"] = run_id_hint
    checkpoint_path = f"runs/_parse_tmp/{run_id_hint}.db"
    Path(checkpoint_path).parent.mkdir(parents=True, exist_ok=True)
    config = {"configurable": {"thread_id": run_id_hint}}

    with SqliteSaver.from_conn_string(checkpoint_path) as checkpointer:
        parse_graph_instance = build_parse_graph(checkpointer=checkpointer)

        first_turn = _get_next_user_turn(0)
        result = parse_graph_instance.invoke(
            {"raw_user_input": first_turn, "clarification_round": 0, "parse_llm_exception_count": 0},
            config=config,
        )

        while True:
            payload = _extract_interrupt_payload(parse_graph_instance, config)
            if payload is None:
                break  # graph 已跑到 END，不再暂停

            stage = payload.get("stage")

            if stage == "market_category":
                for reason in payload.get("reasons", []):
                    print(f"❓ {reason}")
                round_idx = parse_graph_instance.get_state(config).values.get("clarification_round", 0)
                next_turn = _get_next_user_turn(round_idx + 1)
                result = parse_graph_instance.invoke(Command(resume=next_turn), config=config)

            elif stage == "attribute_clarification":
                answer_text = _get_simulated_attribute_answer(payload.get("questions", []))
                result = parse_graph_instance.invoke(Command(resume=answer_text), config=config)

            else:
                raise RuntimeError(f"parse_graph 产生了未知的中断payload：{payload}")

    # ── parse阶段质量记录（单一调用点，无论成功/彻底失败都要记）──
    # 必须在这里调用，而不是分别塞进 main()/main_orchestrator()：那样
    # 两个入口各自需要从 parse_result 里把 clarification_round/
    # parse_llm_exception_count 摘出来、塞进各自的 initial_state，才能
    # 让 collect_run_metrics() 间接读到——但这两个计数器本质上是"这次
    # resolve_user_input() 会话本身跑得顺不顺"，跟后续 main_graph/
    # orchestrator_graph 具体处理哪个市场毫无关系，不应该被迫混进
    # RegPilotState/OrchestratorState 的字段流转链路。在这里统一记录，
    # main()/main_orchestrator() 都不需要改动 initial_state 构造。
    record_parse_outcome(run_id_hint, result)

    if result.get("needs_clarification"):
        raise RuntimeError(
            f"⚠️ 已追问 {MAX_CLARIFICATION_ROUNDS} 轮仍未解析出有效市场/品类，"
            f"建议人工介入核实用户意图。最后一次输入：「{result.get('raw_user_input', '')}」"
        )
    return result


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


from src.utils.metrics_collector import collect_run_metrics, record_parse_outcome


def _build_run_id(market: str, category: str) -> str:
    """
    run_id 格式：<market_slug>_<category_slug>_<时间戳>，如 eu_portablepowerbank_20260708_143012。
    market_slug / category_slug 复用 config_loader 的唯一权威映射，不在本文件重复维护。
    """
    market_slug = get_market_slug(market)
    category_slug = get_category_slug(category)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"{market_slug}_{category_slug}_{timestamp}"


def _build_parse_run_id_hint() -> str:
    """
    resolve_user_input() 用的临时 checkpoint thread_id——parse阶段还不知道
    最终 market/category，用时间戳+短随机后缀足够避免同一秒内多次启动
    互相冲突（真实生产场景下由前端/CLI会话ID替代，这里是占位实现）。
    """
    return f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"


def main():
    """
    单市场直连入口（调试/单市场场景）。

    ← 2026-08 重构：main_graph（input→...→report）不再包含任何 interrupt()
    调用（deep_dive阶段的HITL真中断已删除，法规适用性澄清整体前移到
    resolve_user_input() 内部的 parse_graph）。因此本函数不再需要检查
    snapshot.next / 处理 Command(resume=...) 续跑——build_graph() 一次
    invoke() 即可直接跑到 report。checkpointer 仍然保留（提供"运行崩溃后
    可从最近节点恢复"的能力，与本次重构无关）。
    """
    # ── 先跑输入解析（独立 parse_graph），拿到标准化市场/品类/已确认属性后再构建 run_id ──
    parse_result = resolve_user_input(run_id_hint=_build_parse_run_id_hint())

    market_code = parse_result["target_markets"][0]
    initial_state = {
        "target_market": CODE_TO_MARKET_NAME_MAP.get(market_code, market_code),
        "product_category": parse_result["product_category"],
        "product_attributes": parse_result.get("product_attributes"),
        "attribute_source": parse_result.get("attribute_source"),
        "disputed_threshold_judgments": parse_result.get("disputed_threshold_judgments"),  # ← 修复：此前遗漏
        "unmapped_user_context": parse_result.get("unmapped_user_context"),
    }

    run_id = _build_run_id(initial_state["target_market"], initial_state["product_category"])
    run_dir = setup_run_logging(run_id)
    logger = logging.getLogger("regpilot")

    os.environ["REGPILOT_RUN_ID"] = run_id
    os.environ["REGPILOT_RUN_DIR"] = str(run_dir)
    reset_call_log()
    reset_audit_sample_state()

    logger.info("=" * 50)
    logger.info(f"🚀 RegPilot 启动中... run_id={run_id}")
    logger.info("=" * 50)

    logger.info(f"\n📋 目标市场：{initial_state['target_market']}")
    logger.info(f"📦 产品类别：{initial_state['product_category']}")
    logger.info("\n" + "=" * 50)

    # ── 带 checkpointer 的图实例（保留崩溃恢复能力，见函数docstring）──
    checkpoint_path = str(run_dir / "checkpoint.db")
    config = {"configurable": {"thread_id": run_id}}

    with SqliteSaver.from_conn_string(checkpoint_path) as checkpointer:
        market_graph = build_graph(checkpointer=checkpointer)
        final_state = market_graph.invoke(initial_state, config=config)

    # ── 指标收集（不影响主流程）──
    # 复用本次运行已有的 run_id / run_dir：metrics/<run_id>.json 是
    # 跨run做统计分析的唯一权威数据源（aggregate_metrics.py 扫描这里），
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

    ← 2026-08 重构：orchestrator_graph 同样不再包含任何 interrupt() 调用
    （原 node_collect_hitl_answers / 各市场分支的 paused_for_hitl 机制已
    随 deep_dive HITL 一并删除，见 orchestrator_graph.py / market_branch_worker.py
    改动说明）。多轮追问（市场/品类 + 属性澄清）全部在 resolve_user_input()
    内部完成，本函数拿到的 parse_result 已经是完全解析好的结果。
    """
    parse_result = resolve_user_input(run_id_hint=_build_parse_run_id_hint())

    orchestrator_run_id = build_orchestrator_run_id(parse_result["product_category"])

    checkpoint_dir = Path("runs") / orchestrator_run_id
    checkpoint_dir.mkdir(parents=True, exist_ok=True)
    checkpoint_path = str(checkpoint_dir / "orchestrator_checkpoint.db")
    config = {"configurable": {"thread_id": orchestrator_run_id}}

    with SqliteSaver.from_conn_string(checkpoint_path) as checkpointer:
        graph_instance = build_orchestrator_graph(checkpointer=checkpointer)
        initial_state = {
            "target_markets": parse_result["target_markets"],
            "product_category": parse_result["product_category"],
            "product_attributes": parse_result.get("product_attributes"),
            "attribute_source": parse_result.get("attribute_source"),
            "sales_mode": parse_result.get("sales_mode"),
            "sales_scale": parse_result.get("sales_scale"),
            "disputed_threshold_judgments": parse_result.get("disputed_threshold_judgments"),  # ← 修复：此前遗漏，导致每个市场分支node_plan()读到空字典
            "unmapped_user_context": parse_result.get("unmapp_user_context"),  # ← 修复：同上
            "orchestrator_run_id": orchestrator_run_id,
        }
        result = graph_instance.invoke(initial_state, config=config)

        # ← 2026-08 纠错：此前误判 main_orchestrator() 缺少
        # collect_run_metrics() 调用，在这里加了一段按市场循环收集指标的
        # 代码。核对 market_branch_worker.py 后发现是误判——
        # run_single_market()（被 orchestrator_graph.run_market() 通过
        # ProcessPoolExecutor 调用）内部的 _finalize_market_result() 早已
        # 对每个市场分支调用了
        # collect_run_metrics(final_state, run_id=f"{orchestrator_run_id}
        # __{market_code}", run_dir=runs/<orchestrator_run_id>/<market_code>)
        # ——run_id/run_dir 与此处曾经加的代码逐字节一致，属于纯重复计算
        # +重复I/O（会导致同一份 metrics/<run_id>.json 被写两次，run.log
        # 出现两条"指标已写入"日志），违反"单一权威来源"原则，已撤销。
        #
        # main_orchestrator() 这一层不需要、也不应该再补任何
        # collect_run_metrics() 调用——每个市场分支的指标收集职责完全
        # 属于 run_single_market()，编排层只负责调度和汇总报告
        # （node_finalize()），不重复消费 final_state 做指标提取。

        print("\n" + "=" * 50)
        print("📊 RegPilot 多市场编排报告")
        print("=" * 50)
        print(result.get("final_report", "（无报告内容，请检查 orchestrator_run_id 对应目录）"))
    # with块结束，函数体到此完整结束，不再需要 return / raise


if __name__ == "__main__":
    # main()                  # 单市场直接调用主流程（保留原有行为，一次只处理一个市场）
    main_orchestrator()        # 多市场编排入口，单/多市场输入均可，二选一运行