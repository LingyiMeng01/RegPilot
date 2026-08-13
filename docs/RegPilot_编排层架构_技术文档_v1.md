# RegPilot 编排层架构 技术文档

版本：v1　日期：2026-08　范围：`orchestrator_graph.py`（fan-out/join/finalize 图结构）/
`market_branch_worker.py`（进程级隔离设计、`run_single_market()` 执行流程）/ `node_compare.py`
（跨市场统计对比、确定性优先级排序、结构性冲突探测、警示文案生成）/ `OrchestratorState`（字段与
reducer 设计）/ `main.py::main_orchestrator()`（作为驱动入口的衔接说明，不重复 `resolve_user_input()`
本身的实现，那部分权威在《RegPilot_输入解析与澄清架构_技术文档_v1》）。

**文档目的**：说明用户输入解析完成、拿到标准化的 `target_markets`（一个或多个）之后，系统如何调度
多个市场分支并行执行、如何隔离各分支的进程级状态、如何把各分支产出的独立结果汇总成跨市场统计对比/
优先级排序/结构性冲突警示。记录每一处架构决策的成因，不是版本变更日志。

**与相邻文档的边界**（本文档是编排层的**权威**文档；下列话题在别处已有权威定义，本文档不重复，只
做必要的消费侧/衔接说明）：

| 话题 | 权威文档                                              | 本文档的关系                                                                                                                                                                      |
|---|---------------------------------------------------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `resolve_user_input()` 如何驱动 `parse_graph` 完成市场/品类/属性澄清、`interrupt()`/`Command(resume=...)` 循环机制本身 | 《RegPilot_输入解析与澄清架构_技术文档_v1》                      | 本文档只说明 `main_orchestrator()` 拿到 `parse_result` 之后如何构造 `OrchestratorState` 初始值并调用编排图，不重复 parse 阶段本身如何工作                                                                      |
| `disputed_threshold_judgments` 跨三层图的完整生命周期（含 `node_attribute_gateway` 如何产生判断） | 《RegPilot_输入解析与澄清架构_技术文档_v1》§三 / `Overview.md` §三 | 本文档只说明该字段在 `_fan_out_to_markets()` 这一步为什么必须显式透传、遗漏会导致什么后果（见 §3.3），不重复其产生逻辑                                                                                                  |
| `priority_scoring.py` 四维度加权公式本身（权重设计依据、为什么否决LLM排序） | `src/utils/priority_scoring.py` 模块自身文档字符串         | 本文档只说明 `node_compare.compute_priority_ranking()` 作为跨市场调用方如何复用这套公式、`market_tier` 维度为何只在跨市场场景才产生区分度（见 §4.2），不重新定义打分公式                                                         |
| deep_dive 数据作为只读上下文如何被 `_build_deep_dive_context()`/`generate_conflict_warnings()` 消费、三条否决权边界 | 《RegPilot_DeepDive与决策支持架构_技术文档_v1》§七              | 本文档在 §4.4 讲 `generate_conflict_warnings()` 整体设计时只反向引用该节结论，不重复展开 deep_dive 数据具体怎么拼进 prompt                                                                                   |
| `run_single_market()` 为什么不纳入自动化回归（`ProcessPoolExecutor` 的pickle硬限制 / 跨进程全局状态隔离的定义性要求）——两层排除理由本身 | 本文档 §2（本文档是这条架构决策的权威来源）                           | 《RegPilot_测试与指标体系_技术文档_v2》§5 引用本文档的结论作为"为什么测不了"的论据，测试文档本身不重复架构动机，只讲替代验证手段（手动清单）                                                                                             |
| 多市场对比报告的 Markdown 渲染细节（`render_comparison_report()` 内部如何拼接表格/区块） | 《RegPilot_Reporting统计体系_技术文档_v2》                  | 本文档只说明 `node_compare()` 产出了哪些结构化数据（`comparison_summary`/`priority_ranking`/`conflict_warnings`）供渲染消费，不展开渲染函数内部实现——与《RegPilot_过滤架构_技术文档_v2》不展开 `node_report.py` 渲染细节是同一条分工原则 |
| 报告展示层单一统计口径（`build_report_summary_stats()`） | 《RegPilot_Reporting统计体系_技术文档_v2》                  | 本文档 §4.1 说明 `node_compare._stats_row()` 如何复用这套口径做跨市场对比，不重新定义统计口径本身                                                                                                          |

---

## 一、架构总览：三层图结构中的位置

系统由三个独立编译的 LangGraph 组成：`parse_graph`（输入解析）→ `main_graph`（单市场检索/验证/
补全/深挖/报告）→ `orchestrator_graph`（本文档范围，多市场编排）。本文档只覆盖第三层，以及第三层
如何调度、汇总第二层的多个独立实例。

```
main.py::main_orchestrator()
        │
        ▼
resolve_user_input()  ←── 完整跑完 parse_graph，产出已解析好的
        │                  target_markets / product_attributes /
        │                  disputed_threshold_judgments 等（见《RegPilot_输入解析与澄清架构_技术文档_v1》）
        ▼
build_orchestrator_run_id(product_category)  ←── "multi_<category_slug>_<时间戳>" 格式
        │
        ▼
orchestrator_graph.invoke(initial_state)
        │
        ├─ _fan_out_to_markets()：为每个市场生成一个 Send 任务（§3.1）
        │       │
        │       ▼
        │   run_market（Send目标节点，图结构层面并行调度，§3.2）
        │       │
        │       ▼
        │   ProcessPoolExecutor.submit(run_single_market, ...)（进程级隔离，§2）
        │       │
        │       ▼
        │   独立OS进程内完整跑一次 main_graph
        │
        ▼
join_markets（barrier汇合节点，§3.4）
        │
        ▼
node_compare（统计对比 + 优先级排序 + 冲突探测 + 警示文案，§4）
        │
        ▼
node_finalize（渲染落盘，权威归属见 §6"文档边界"表格最后一行）
```

**单市场与多市场统一走同一条路径**：哪怕用户只提到一个市场，也是 `Send` fan-out 长度为1的特例，
不为"单市场"单独维护一条捷径逻辑（§3.1 展开说明）。这是"单一权威实现"原则在编排层的落地——只
维护一套 `run_market` 节点逻辑，不允许存在第二套"单市场专用"的调用路径与之并行漂移。

---

## 二、为什么用进程级隔离而非线程/协程（架构决策权威说明）

**这是本文档最重要的一条架构决策，也是《RegPilot_测试与指标体系_技术文档_v2》§5"范围声明"论证"为什么测不了"的
唯一权威来源**——测试文档不重复这里的架构动机，只引用结论。

### 2.1 问题背景：三处进程级全局可变状态

现有实现里以下三处状态都是**进程级全局可变状态**，靠 `REGPILOT_RUN_ID`/`REGPILOT_RUN_DIR` 环境
变量 + 每次运行开始时调用对应的 `reset_*()` 函数归零：

| 全局状态 | 所在模块 | 归零方式 |
|---|---|---|
| `sys.stdout`/`sys.stderr` 的全局替换（`_Tee`） | `main.py` / `market_branch_worker.py`（各自独立复制一份实现，见2.3节） | 每次运行开始时重新赋值 |
| 审计采样计数器（`_run_sample_state`） | `src/utils/llm_audit.py` | `reset_audit_sample_state()` |
| LLM 调用日志（`_call_log`） | `src/llm_client.py` | `reset_call_log()` |

这套设计对"一个进程只跑一个市场"这一前提成立：单市场直连场景（`main.py::main()`）里，这些全局
状态天然只服务当次运行，不存在冲突。但多市场场景下，如果在**同一进程内**用线程或 `asyncio` 并发
跑多个市场分支，这些全局状态会互相踩踏——具体表现为：

- **日志混淆**：A市场的 `print()` 输出可能被 B市场的 `_Tee` 实例捕获，写进 B市场的 `run.log`，
  因为 `sys.stdout` 是进程唯一的，谁最后一次赋值谁生效，不存在"线程本地"的 `sys.stdout`。
- **审计采样计数器被跨市场共享**：`MIN_SAMPLE_PER_RUN`（保底采样条数）的语义是"每次运行至少
  采样N条"，如果多个市场共享同一个计数器，会出现"因为A市场先跑，B市场的保底采样条数被提前占用"
  这种计数错乱，导致某个市场的LLM决策审计样本量系统性偏低而不自知。

### 2.2 选择进程级隔离而非重构全局状态

**两个可选方向**：
1. **重构这三处全局状态为显式传参**（每个函数调用都携带 run_id/run_dir/审计计数器作为参数）
2. **用操作系统进程边界做隔离**（每个市场分支跑在独立进程里，进程间天然不共享内存）

**选择方向2的理由**：方向1需要改动 `main.py`/`llm_client.py`/`llm_audit.py` 的既有实现——这些
模块的现有调用方式（`os.getenv("REGPILOT_RUN_ID", ...)` 式的隐式读取）已经在单市场场景下稳定运行、
被大量测试覆盖，重构成显式传参意味着要同步修改所有调用点的函数签名，风险面远大于收益。方向2不需要
改动这三个模块的任何一行代码——每个 OS 进程有独立的 `sys.stdout`/环境变量/模块级全局变量，天然不
互相踩踏。

这不是权宜之计，而是刻意的架构判断：**让本次编排层改动不牵连现有审计/指标体系的既有实现**，与
项目一贯的"改动一处不牵连其余"原则一致。代价是每个市场分支多一次进程启动开销，在当前 10 个市场
量级下被认为是合理的架构取舍（详见 §7 已知局限）。若未来需要更细粒度的单进程内并发（比如市场数量
扩展到需要严格控制总进程数的规模），需要先完成全局状态显式化重构，那是独立的技术债，不与当前编排
层雏形混在一起做。

### 2.3 `_Tee` 独立复制而非共享 import

`market_branch_worker.py` 内的 `_Tee` 类与 `main.py` 内的实现完全一致，但刻意独立复制一份，不
`import` `main.py`——子进程执行入口应自成一体，不依赖"顺手带过来"的模块间耦合。虽然当前 `main.py`
在被 import 时没有会产生副作用的顶层代码，但保持独立更安全，避免未来 `main.py` 顶层新增任何初始化
逻辑时，被子进程意外重复执行。

### 2.4 两层并行，两个不同的机制在起作用

1. **图结构层面**：LangGraph 的 `Send` API 负责"调度哪些市场分支、结果如何合并回 State"。同一
   superstep 内的多个 `Send` 目标是并行调度的（不同线程分别调用 `run_market`）。
2. **进程级隔离**：每个 `run_market` 节点内部用 `ProcessPoolExecutor(max_workers=1)` 把真正的
   工作（跑一次完整 `main_graph`）提交到一个独立操作系统进程执行。

完整链路上，市场之间确实是并行的（多线程调度 + 每市场独立子进程），但"真正干活"的并行度由**进程
边界保证正确性**（隔离全局状态），而非线程本身提供计算并行——这不是为了榨取额外的性能，是隔离性
要求（§2.1/2.2 已展开），性能收益是这套设计的副产品，不是设计初衷。

---

## 三、`orchestrator_graph.py`：图结构与调度

### 3.1 `_fan_out_to_markets()`：单/多市场统一入口

```python
def _fan_out_to_markets(state: OrchestratorState):
    orchestrator_run_id = state["orchestrator_run_id"]
    return [
        Send("run_market", {
            "market_code": market_code,
            "product_category": state["product_category"],
            "product_attributes": state.get("product_attributes") or {},
            "attribute_source": state.get("attribute_source") or {},
            "disputed_threshold_judgments": state.get("disputed_threshold_judgments") or {},
            "unmapped_user_context": state.get("unmapped_user_context"),
            "orchestrator_run_id": orchestrator_run_id,
        })
        for market_code in state["target_markets"]
    ]
```

这是编排层的条件入口（`set_conditional_entry_point`），对 `state["target_markets"]` 列表逐个生成
一个 `Send` 任务，长度为1时等价于直接跑一次，无额外开销——单市场场景不走任何"捷径"分支，与多市场
共用完全相同的调度路径，符合"单一权威实现"原则（`Overview.md` §二已提前声明这条原则，本文档是
其落地的详细实现）。

**已删除的旧机制（简要说明，帮助理解当前拓扑为什么长这样，非本文档主要内容）**：此前存在一个
独立的 `"parse"` 节点（直接调用 `node_parse_input`，不含市场/品类追问循环、不含属性澄清网关）及
配套的 `_entry_router()` 兜底分支，已随本轮重构删除。原因：唯一真实调用方
`main.py::main_orchestrator()` 恒先完整跑完 `resolve_user_input()` 才调用本图，`target_markets`/
`orchestrator_run_id` 调用时必然已就绪，这条"parse"兜底路径在当前代码库里从未被触发；且市场/品类
追问循环、属性澄清网关现在整体收拢进了 `parse_graph`，这条兜底路径就算被调用也无法提供完整的澄清
能力，是一条"看起来支持、实际行为不完整"的误导性代码，一并清理，不保留"以防万一"的占位实现。
`_get_pending_hitl()`/`_route_after_run_market()`/`_route_after_parse()`/
`node_collect_hitl_answers()` 等函数同样已随法规适用性澄清机制整体前移到 `parse_graph` 而删除
——多市场编排层现在只负责"接收已澄清完毕的输入，fan-out 到各市场分支子图"，不再需要在编排层
内部处理任何跨市场的澄清收集/暂停逻辑。如果未来确实需要一个不经 `resolve_user_input()` 预处理、
只传 `raw_user_input` 就能跑通的编排层入口，应重新设计（复用 `parse_graph` 而非重新引入一个残缺
的 `node_parse_input` 直连分支），不是恢复本次删除的旧代码。

### 3.2 `run_market()`：Send 目标节点 + 容错边界

```python
def run_market(payload: dict) -> dict:
    market_code = payload["market_code"]
    try:
        with ProcessPoolExecutor(max_workers=1) as executor:
            future = executor.submit(run_single_market, market_code, ...)
            result = future.result()
    except Exception as e:
        result = {"market_code": market_code, "status": "error", "error": str(e), "stage": "process_pool"}

    is_error = result.get("status") != "ok"
    return {
        "market_results": {market_code: result},
        "partial_failures": ([{"market_code": ..., "error": ..., "stage": ...}] if is_error else []),
        "orchestrator_run_id": payload["orchestrator_run_id"],
    }
```

**`future.result()` 必须被 try/except 包裹的原因**：`run_single_market()` 内部的 try/except
只覆盖了"`main_graph.invoke()` 执行失败"这一种故障（`stage="graph_invoke"`），但子进程可能在
进入该 try 块之前就崩溃（配置加载异常、目录创建权限问题）——这类异常会原样从 `future.result()`
重新抛出。如果这里不兜底，会直接砸穿整个 `orchestrator_graph.invoke()`，使一个市场分支的故障
演变成全局崩溃，与"显示但标注失败，其余市场正常展示"的既定设计目标直接冲突。两类失败统一转成
同一结构，只是 `stage` 字段区分（`"graph_invoke"` vs `"process_pool"`），便于事后判断故障发生
在流程内部还是流程外部。

### 3.3 `_fan_out_to_markets()` 必须显式透传的字段（真实 bug 记录）

`product_attributes` / `attribute_source` / `disputed_threshold_judgments` / `unmapped_user_context`
四个字段需要随 `Send` payload 一起传给每个市场分支，否则该市场分支内的 `node_plan()` 会读到空
字典，`disputed_threshold` 的排除/确认结果全部静默丢失、报告里"用户提及但未参与判断"展示区恒为
空——这是本轮重构过程中真实出现过的 bug（`orchestrator_graph.py`/`market_branch_worker.py`/
`main.py` 内多处"← 修复：此前遗漏"注释即为修复记录）。

**为什么这类字段容易被漏传，根因分析**：这四个字段有一个共同特征——**它们不参与图结构本身的路由
决策**。`_fan_out_to_markets()` 唯一真正被路由逻辑读取的字段是 `state["target_markets"]`（决定
生成几个 `Send` 任务）；其余字段只是"payload 里要不要捎带"的问题，编译器/类型检查不会因为漏传
一个不影响路由的字段而报错，`orchestrator_graph.invoke()` 也会正常跑完、正常产出报告——只是报告
内容不完整。这与"路由用得到的字段"（如 `target_markets`）形成对照：路由用得到的字段一旦缺失，
图会在更早的阶段就明显出错（`Send` 列表为空、图直接跳到 `join_markets`），容易被发现；不参与路由
的字段缺失是**静默的**，只有仔细核对最终报告内容才能发现。这条根因分析同样适用于
`OrchestratorState`/`RegPilotState` 之间任何"透传但不路由"的字段，是新增此类字段时需要额外警惕
的一类风险，不只是这四个字段的孤立问题。

**新增编排层字段时的检查清单**：需要同时检查 `_fan_out_to_markets()`（组装 `Send` payload）和
`run_single_market()`（子进程入口函数签名，见 §5.2）两处的参数列表——两处必须保持同步，`payload`
里放了但 `run_single_market()` 签名没有对应形参，或反之，都会导致同样性质的静默丢失。

### 3.4 `_join_markets()`：barrier 汇合节点

```python
def _join_markets(state: OrchestratorState) -> dict:
    return {}
```

纯粹的汇合节点，不做任何业务逻辑，只是利用"多个 `Send` 实例指向同一个无条件下游节点时，LangGraph
会等全部实例完成才调度该节点"这条 barrier 语义，把 `run_market` 的并行分支强制汇合成单一执行点，
再由下游节点统一处理——避免让 `node_compare` 直接挂在 `run_market` 后面时，出现"某个分支单独完成
就独立触发下游、看不到其他分支最新状态"的竞态。

必须返回空字典：`market_results`/`partial_failures` 已经通过各自的 reducer（见 §3.5）在
`run_market` 阶段合并完毕，这里不需要也不能再重复写一遍。

### 3.5 `OrchestratorState` 的 reducer 设计

`market_results`/`partial_failures` 由并行的 `run_market` 分支各自写入一部分，需要 LangGraph
标准的 map-reduce/fan-in 模式做合并：

| 字段 | reducer | 语义 |
|---|---|---|
| `market_results` | `Annotated[Dict[str, Dict[str, Any]], operator.or_]` | 字典合并，等价于 `{**a, **b}`——每个市场分支写入自己 `market_code` 对应的 key，互不覆盖 |
| `partial_failures` | `Annotated[List[Dict[str, Any]], operator.add]` | 列表拼接——失败市场各自追加一条记录 |
| `orchestrator_run_id` | `Annotated[Optional[str], _last_write_wins]` | 见下方说明 |

`_last_write_wins()` 的归并规则是"新值非空则用新值，否则保留旧值"——这不代表这个字段真的有"多个
不同候选值需要合并"的语义，多个并行 `Send` 分支都会把**相同**的 `run_id` 写回状态（各分支从同一
次 `_fan_out_to_markets()` 计算里拿到的值本就相同），这里纯粹是为了满足 LangGraph 对"并行写同一
channel 必须提供 reducer"的机制性要求。

### 3.6 `build_orchestrator_run_id()`

```python
def build_orchestrator_run_id(product_category: str) -> str:
    category_slug = get_category_slug(product_category)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"multi_{category_slug}_{timestamp}"
```

格式固定为 `multi_<category_slug>_<时间戳>`，与单市场 `main.py::_build_run_id()` 产出的
`<market_slug>_<category_slug>_<时间戳>` 格式并列——`multi_` 前缀本身就是"这是一次编排层运行"
的标识，不需要额外字段区分。`category_slug` 复用 `config_loader.get_category_slug()`（唯一权威
派生函数），不新增第二份品类命名逻辑。

`orchestrator_graph.py` 里 `from src.config_loader import get_category_slug` 创建的是本模块
自己的名字，测试/调试时 monkeypatch 需要 patch 到 `orchestrator_graph_mod.get_category_slug`，
patch `config_loader.get_category_slug` 对该调用点不生效——这与项目其余节点"具名 import 的依赖
要 patch 到调用方模块自己的命名空间"是同一类约定（见《RegPilot_测试与指标体系_技术文档_v2》§6.13）。

---

## 四、`node_compare.py`：跨市场统计对比、优先级排序、冲突探测

### 4.1 统计对比：复用单市场统计口径

```python
def _stats_row(market_code: str, result: dict) -> dict:
    ...
    stats = build_report_summary_stats(regulations, reflect_log, deep_dive_results=deep_dive_results)
    return {"market_code": market_code, "ok": True, "stats": stats, ...}
```

`_stats_row()` 对每个成功市场分支调用 `report_summary_utils.build_report_summary_stats()`——与
单市场报告完全同一份统计口径，不重新定义"什么算 normal/什么算 forced_retain"。某个市场分支失败
（`result["status"] != "ok"`）时，对应行只携带 `error`/`stage`，不产出任何统计数字——这是"显示
但标注失败"原则在数据层的体现：失败市场的统计列在展示层不会展示任何数字（渲染细节见 §6 边界表格，
归属 Reporting 文档），但不会因为一个市场失败就让整体对比报告无法生成。

`build_comparison_summary()` 是这一层的纯函数入口，输出结构化的 `{market_count, ok_count,
failed_count, rows}`，供落盘为 `comparison_summary.json`（`node_finalize()` 消费）供后续阶段
（如未来的跨市场推理）复用，不需要重新解析 Markdown。

### 4.2 确定性优先级排序：`compute_priority_ranking()`

**排序对象的过滤条件（两处真实 debug 修复记录）**：

```python
for reg in final_state.get("supplemented_regulations", []):
    if reg.get("status") not in ("normal", "attention"):
        continue
    if reg.get("is_forced_retain"):        # ← 修复1
        continue
    regulation_id = reg.get("regulation_id")
    if not regulation_id:                   # ← 修复2
        continue
```

- **修复1**：`is_forced_retain=True` 条目的 `status` 恒为 `"attention"`（`node_reflect.py` 的
  设计不变量），单靠 `status in (normal, attention)` 拦不住这类条目混入排序表。一条"两轮搜索都
  没找到可信来源、请勿直接采信"的占位记录，不应该和真正确认过的法规一起参与优先级打分、并排出现
  在排序表里——这与该字段的既定语义直接冲突，必须显式排除。
- **修复2**：没有 `regulation_id` 的条目是非规划范围内的检索噪音（`seed_queries` 带回、未被身份
  识别环节确认归属），不应该以"中性默认分"混进"核心法规优先级排序"表——这类噪音没有
  `markets.yaml` 里的法律状态/生效日期可查，`get_regulation_meta()` 对它们必然返回 `None`，强行
  给它们打一个中性默认分并排到排序表里，会让用户误以为这是一条值得优先处理的核心法规。
  `detect_structural_conflicts()`（§4.3）已经对同样的情况做了相同过滤，两处过滤口径必须保持一致。

**`market_tier` 维度为什么只在跨市场场景才产生区分度**：《RegPilot_检索与规划架构_技术文档_v2》§2.7 已经说明
`node_plan.py` 单市场展示排序里 `market_tier` 对全部法规是同一个值（本市场自己的 tier），不产生
区分度；本文档补齐跨市场视角——`compute_priority_ranking()` 遍历的是**多个**市场分支的
`supplemented_regulations`，每个市场分支各自从 `config_loader.load_market_config(market_code)`
读出自己的 `tier`，这才是 `market_tier` 这一维真正开始起作用的场景：一条法规如果同时出现在
Tier1 市场（如欧盟）和 Tier3 市场（如泰国）的分支里，两条记录的 `market_tier` 分数不同，直接
影响它们在同一张跨市场排序表里的相对位置。这正是 `priority_scoring.py` 把该维度设计为
"跨市场对比场景保留"的落地场景——`node_plan`（单市场）与 `node_compare`（跨市场）是同一套
公式的两个调用方，调用方式完全一致（同样调用 `_mandatory_strength_score()` /
`_effective_urgency_score()` / `_market_tier_score()` / `_sales_context_score()` /
`_weighted_score()`），区别只在于喂给公式的 `market_tier` 值在单市场场景下是常量、跨市场场景下
是变量。

**`sales_mode`/`sales_scale` 的读取来源**：`node_compare()` 从 `state.get("sales_mode")`/
`state.get("sales_scale")` 读取，与 `node_plan.py` 读取的是**同一套 State key**——单市场展示的
优先级分数与跨市场对比场景使用的是同一份用户输入定义，不存在"同一用户输入在两个场景下被两套逻辑
分别解读"的风险。`sales_context_score` 在跨市场排序里对所有市场分支的所有法规是同一个值（用户
只填一次销售模式/规模，不按市场区分），这与 `market_tier` 恰好互补——`market_tier` 因市场而异，
`sales_context` 因市场不变，两者共同构成跨市场排序区别于单市场排序的完整图景。

**否决权边界**：本函数只影响排序展示顺序，不改变任何条目的 `status`，不是新的否决点——与
`node_plan.py` 的单市场优先级打分是同一条纪律。

### 4.3 结构性冲突探测：`detect_structural_conflicts()`

```python
by_regulation: dict[str, list[dict]] = {}
for market_code, result in market_results.items():
    if result.get("status") != "ok":
        continue
    for reg in result["final_state"].get("supplemented_regulations", []):
        rid = reg.get("regulation_id")
        if not rid:
            continue
        by_regulation.setdefault(rid, []).append({...})

conflicts = [
    {"regulation_id": rid, "name": ..., "instances": instances}
    for rid, instances in by_regulation.items()
    if len(instances) >= 2 and len({inst["status"] for inst in instances}) > 1
]
```

**只识别能直接从已有字段读出的事实性冲突**：同一 `regulation_id`（多为跨市场底层标准，如
`IEC_62368_1`/`UN_38_3`）在不同市场分支里的最终 `status` 不一致（如EU判normal，US判attention）。
同一份底层标准理论上不该在不同市场"忽然不可信"，出现不一致本身就是结构性事实，值得人工核对——
**这是规则判断，不是"多个都说得通、依赖权衡"的多解判断，因此不用LLM**，与《RegPilot_过滤架构_技术文档_v2》"评估
必须真实"原则里"规则能解决的不引入LLM"是同一条纪律的应用。

只出现在1个市场分支的法规不参与判断（`len(instances) < 2` 时跳过）——冲突这个概念本身要求至少
两个可比较的实例；某市场分支失败（`status != "ok"`）时该分支的数据不参与探测，与优先级排序
（§4.2）保持一致的"失败分支不产生噪音数据"处理方式。

### 4.4 警示文案生成：`generate_conflict_warnings()`

**LLM角色边界**：与项目一贯的"Rules first, LLM only as fallback"纪律一致——`conflicts`（规则
探测）和 `priority_rows`（确定性加权公式）都不由LLM产生，`generate_conflict_warnings()` 里的
LLM 只负责"把已经算好的结构化数据组织成人类可读的警示文案"，复用 `node_report.py` 里
`generate_action_suggestions()` 同一套反幻觉护栏模式（system_prompt 强制"不得引用清单外内容、
不得编造数字"）。

**调用契约收紧（真实 debug 修复记录）**：本函数命名为"冲突警示"，调用契约收紧为 `conflicts` 非空
才有意义被调用——`priority_rows` 单独存在时不构成"警示"，只是正常的排序结果，已经由（渲染阶段，
权威归属见§6边界表格）单独展示，不需要再花一次LLM调用重复组织成"警示"文案。此前的实现只要
`priority_rows` 非空就会触发一次LLM调用，导致多市场运行只要有正常排序结果、哪怕完全没有跨市场
状态冲突，也会照样消耗一次不必要的LLM调用。`node_compare()` 节点侧调用方已经在 `conflicts` 非空
时才调用本函数；函数内部仍保留"`conflicts` 为空直接返回空字符串"的兜底，是为了让本函数自身的
契约在被其他调用方直接调用时也保持正确，不依赖调用方总是记得先判断。

**deep_dive 只读上下文（反向引用，不重复展开）**：`generate_conflict_warnings()` 的 prompt 第三
部分是从各市场分支 `deep_dive_results` 里挑选出的相关法规周期/费用预估信息，具体如何挑选
（`_build_deep_dive_context()`）、三条否决权边界（不参与排序公式/不改变冲突探测结果/缺失时静默
跳过），完整说明见《RegPilot_DeepDive与决策支持架构_技术文档_v1》§七，本文档不重复。

### 4.5 `node_compare()` 主函数：调用条件与数据落地

```python
if summary["market_count"] > 1 and summary["ok_count"] > 0:
    priority_rows = compute_priority_ranking(...)
    conflicts = detect_structural_conflicts(market_results)
    if conflicts:
        deep_dive_summary = _build_deep_dive_context(market_results, conflicts, priority_rows)
        conflict_warnings = generate_conflict_warnings(conflicts, priority_rows, ..., deep_dive_summary=deep_dive_summary)
```

**单市场时跳过排序/冲突探测**：`market_count == 1` 时，"排序"和"跨市场冲突"这两个概念本身不
成立，`compute_priority_ranking`/`detect_structural_conflicts` 均不被调用（计数器为0，见
《RegPilot_测试与指标体系_技术文档_v2》§6.9 `TestNodeCompareIntegration::test_single_market_skips_ranking_and_conflicts`
的验证方式，本文档不重复断言细节）——不是"跑了但返回空列表"，是根本不调用，避免单市场场景下
产生没有意义的空计算开销。

**返回值顶层字段与 `comparison_summary` 内嵌字段共享同一份数据（真实 debug 修复记录）**：

```python
summary["priority_ranking"] = priority_rows
summary["conflict_warnings"] = conflict_warnings
summary["structural_conflicts"] = conflicts
return {
    "comparison_summary": summary,
    "priority_ranking": priority_rows,
    "conflict_warnings": conflict_warnings,
}
```

此前 `priority_ranking`/`conflict_warnings` 只写入 `OrchestratorState` 的两个独立顶层字段，
`node_finalize()` 落盘 `comparison_summary.json` 时只序列化 `state["comparison_summary"]`，这两块
数据实际上不会进入磁盘文件——与 `build_comparison_summary()` 自己文档字符串里"落盘为
`comparison_summary.json` 供后续阶段的优先级排序/跨市场推理复用，不需要重新解析 Markdown"的承诺
自相矛盾。现在把它们同时并入 `summary` 字典本身，随 `comparison_summary` 一起落盘——渲染阶段仍
按原有方式从 `state` 顶层字段读取用于渲染，两处是同一份数据的两个视图，用同一个变量赋值
（`priority_rows`/`conflict_warnings`），不会出现数字对不上的问题。

---

## 五、`market_branch_worker.py`：子进程入口

### 5.1 `run_single_market()`：模块级函数的硬性约束

```python
def run_single_market(
    market_code, product_category, product_attributes, attribute_source,
    disputed_threshold_judgments, unmapped_user_context, orchestrator_run_id,
    runs_root="runs",
) -> dict[str, Any]:
```

**必须是模块级函数，不能是闭包/嵌套函数/lambda**：`ProcessPoolExecutor.submit()` 提交任务时必须
能 `pickle` 这个可调用对象，而 `pickle` 只能序列化"可以按模块路径重新 import 到"的顶层对象——
这是 Python 标准库 `multiprocessing` 的语言机制硬限制，不是可以靠更精巧的写法绕过的工程问题
（详见《RegPilot_测试与指标体系_技术文档_v2》§5.2①，本文档是该论据的架构权威来源，测试文档只引用结论）。

**参数列表与 `_fan_out_to_markets()` 的 payload 必须同步**：`disputed_threshold_judgments`/
`unmapped_user_context` 两个参数是本轮修复新增（此前遗漏，见 §3.3 已展开的根因分析），新增
编排层字段时两处（`_fan_out_to_markets()` 组装的 payload、本函数的形参列表）必须同时检查。

**返回结构**：

```python
成功：{"market_code": ..., "status": "ok", "final_state": {...完整RegPilotState...}}
失败：{"market_code": ..., "status": "error", "error": str, "stage": str}
```

`target_market` 传入 `main_graph` 时用中文标准名（如"欧盟"）而非市场代码（"EU"）——
`load_market_config()` 两种输入都能正确解析，但 `node_report.py` 会把 `target_market` 原样展示
在报告"目标市场"一栏，传中文名能保持与现有单市场报告一致的展示质量。

**HITL机制迁移后的简化**：`main_graph`（`input→...→report`）不再包含任何 `interrupt()` 调用点
——法规适用性澄清已整体前移到 `parse_graph` 内部（编排层顶层的市场/品类追问 + 属性澄清网关，见
《RegPilot_输入解析与澄清架构_技术文档_v1》），因此本函数不再需要检查/返回 `"paused_for_hitl"` 状态，配套的
`resume_single_market()` 已一并删除——这是历史机制简化的直接后果，不是本轮编排层设计的新增内容，
简要提及帮助理解当前函数为什么比早期版本更简单。

### 5.2 `_finalize_market_result()`：可独立测试的收尾逻辑

```python
def _finalize_market_result(final_state, run_dir, sub_run_id, market_code) -> dict[str, Any]:
    try:
        collect_run_metrics(final_state, run_id=sub_run_id, run_dir=run_dir)
    except Exception as e:
        logger.warning(...)
    try:
        (run_dir / "report.md").write_text(final_state["final_report"], ...)
        (run_dir / "state_snapshot.json").write_text(...)
    except Exception as e:
        logger.warning(...)
    return {"market_code": market_code, "status": "ok", "final_state": final_state}
```

**从 `run_single_market()` 拆出为独立函数的原因**：`run_single_market()` 整体不纳入自动化回归
（§2.1/2.2 的架构决策决定了它测不了），但它内部"指标收集 + 报告落盘"这一段收尾逻辑本身是纯粹
的数据处理，不依赖真实子进程边界——接受任意 `final_state` 字典即可测试。拆出为独立函数使这部分
逻辑可以脱离子进程入口单独验证（《RegPilot_测试与指标体系_技术文档_v2》§6.11 `TestFinalizeMarketResult`），是
"排除范围应该尽量小、不是整个模块都不能测"这条原则的具体实践（详见《RegPilot_测试与指标体系_技术文档_v2》§5.3
"排除范围比这类问题理论上可能覆盖的范围要小"）。

两处 try/except 分别独立包裹指标收集和文件写入：其中一个失败不应该拖累另一个——指标收集失败不
应该导致报告文件写不出来，文件写入失败也不应该掩盖指标收集本来是成功的这一事实，两者的失败模式
需要能被分别观测。

---

## 六、`main.py::main_orchestrator()`：驱动入口的衔接说明

```python
def main_orchestrator():
    parse_result = resolve_user_input(run_id_hint=_build_parse_run_id_hint())
    orchestrator_run_id = build_orchestrator_run_id(parse_result["product_category"])
    ...
    with SqliteSaver.from_conn_string(checkpoint_path) as checkpointer:
        graph_instance = build_orchestrator_graph(checkpointer=checkpointer)
        initial_state = {
            "target_markets": parse_result["target_markets"],
            "product_category": parse_result["product_category"],
            "product_attributes": parse_result.get("product_attributes"),
            "attribute_source": parse_result.get("attribute_source"),
            "sales_mode": parse_result.get("sales_mode"),
            "sales_scale": parse_result.get("sales_scale"),
            "disputed_threshold_judgments": parse_result.get("disputed_threshold_judgments"),
            "unmapped_user_context": parse_result.get("unmapped_user_context"),
            "orchestrator_run_id": orchestrator_run_id,
        }
        result = graph_instance.invoke(initial_state, config=config)
```

`main_orchestrator()` 拿到的 `parse_result` 已经是 `resolve_user_input()`（完整驱动
`parse_graph` 走完市场/品类追问和属性澄清两类多轮循环，权威实现见《RegPilot_输入解析与澄清架构_技术文档_v1》）
的最终产出——本文档不重复该函数内部如何处理 `interrupt()`/`Command(resume=...)` 循环，只说明
编排层如何消费其输出：`initial_state` 的字段集合与 `_fan_out_to_markets()` 需要透传的四个字段
（§3.3）加上路由用到的 `target_markets`、以及仅供 `node_compare` 使用而不参与 `Send` payload
的 `sales_mode`/`sales_scale`（这两个字段只影响跨市场排序权重，各市场分支内部的检索/验证/补全
逻辑不需要它们，因此不出现在 `_fan_out_to_markets()` 的 payload 里，这是"哪些字段该透传给市场
分支、哪些字段只留在编排层顶层"这一区分的具体例子）。

**指标收集职责的纠错记录**：本函数**不**调用 `collect_run_metrics()`——每个市场分支的指标收集
职责完全属于 `run_single_market()`/`_finalize_market_result()`（§5.2），编排层这一层只负责调度
和汇总报告，不重复消费 `final_state` 做指标提取。这条边界此前曾被误判为"缺失"而短暂加过一段
重复代码（`main.py` 内注释保留了这段纠错记录），核对 `market_branch_worker.py` 后确认属于误判，
已撤销——保留这条记录是为了防止未来有人重新犯同样的误判。

**checkpointer 的作用**：与单市场 `main.py::main()` 一致，编排层图本身不再包含任何
`interrupt()` 调用（原 `node_collect_hitl_answers`/各市场分支的 `paused_for_hitl` 机制已随
deep_dive HITL 一并删除），checkpointer 提供的是"运行崩溃后可从最近节点恢复"能力，与本文档描述
的编排调度本身无关。

---

## 七、已知局限与待办

1. **并发成本控制尚无自动化限流机制**：三个市场并行意味着 LLM 调用量（尤其是 fast/full tier 的
   relevance scoring）瞬时并发增加，如果使用的是有速率限制的 DeepSeek API endpoint，并发请求
   可能触发限流。当前建议是先用2个市场测试并发稳定性，再扩展到3+，这是一条工程建议，尚未落地为
   代码层面的自动化限流/退避机制（如动态调整 `ProcessPoolExecutor` 的 `max_workers` 或引入全局
   请求速率控制）。是否需要正式实现，取决于后续品类/市场扩展后的真实并发规模，当前 10 个市场
   量级下尚未观察到需要强制干预的证据。
2. **进程启动开销未做量化评估**：§2.2 已声明"代价是每个市场分支多一次进程启动开销，在当前 10个
   市场量级下可接受"，但这个判断目前是定性的，没有实测数据支撑（比如"3个市场并行 vs 顺序执行"的
   真实耗时对比）。若未来市场数量大幅扩展，需要重新评估这条判断是否仍然成立。
3. **单进程内更细粒度并发尚无设计**：§2.2 已指出，若未来需要突破"一个进程一个市场"的模型（比如
   希望用线程池代替进程池以降低开销），前提是先完成 `_Tee`/审计采样计数器/LLM调用日志三处全局
   状态的显式传参重构，这是一项独立的、尚未排期的技术债，不是当前编排层设计的缺陷，而是刻意
   延后的架构升级路径。
4. **市场分支部分失败时的重试机制尚未实现**：当前设计是"某市场分支失败，其余市场正常展示，失败
   原因显式列出"（§3.2），但没有"自动重试失败市场"这一层——用户需要手动针对失败市场重新发起
   请求。是否值得为编排层增加针对单个失败分支的重试逻辑，属于产品判断题，当前不是已确认的设计
   承诺。
5. **`comparison_summary.json` 的 schema 演进尚无版本化机制**：`node_compare()` 产出的
   `summary` 字典结构（`rows`/`priority_ranking`/`conflict_warnings`/`structural_conflicts`
   等字段）目前没有显式的 schema 版本标记，未来字段增减时，依赖该文件的下游消费方（如未来可能
   出现的前端展示层）需要自行判断兼容性，当前规模下尚未构成实际问题，先记录在此。

---

## 八、架构边界（防止后续迭代破坏现有设计）

- **不要**为"单市场"场景维护第二套调用路径——所有市场数量场景统一走 `_fan_out_to_markets()` →
  `run_market` → `join_markets` 这条路径，`Send` 长度为1时天然退化为单市场效果，不需要专门的
  快捷分支（§一/§3.1）。
- **不要**在编排层内部重新实现 `_Tee`/审计采样计数器/LLM调用日志的显式传参方案，除非已经确认
  需要突破"一个进程一个市场"的隔离模型——在此之前，进程级隔离是唯一被验证过的正确隔离方式
  （§2.2/§7.3）。
- **不要**把 `product_attributes`/`attribute_source`/`disputed_threshold_judgments`/
  `unmapped_user_context` 这类"透传但不参与路由"的字段的新增/修改，只改 `_fan_out_to_markets()`
  或只改 `run_single_market()` 签名中的一处——两处必须同步检查，这是本文档记录过的真实 bug 的
  直接教训（§3.3/§5.1）。
- **不要**在 `compute_priority_ranking()`/`detect_structural_conflicts()` 里引入 LLM 做排序或
  冲突判断——两者都是确定性规则计算，LLM 只在 `generate_conflict_warnings()` 里承担"组织已算好
  的数据成文案"这一个角色，不产生任何排序/冲突判断的原始结论（§4.2/§4.3/§4.4）。
- **不要**让 `generate_conflict_warnings()` 在 `conflicts` 为空时被节点侧调用——`priority_rows`
  单独存在不构成"警示"，函数内部虽然保留了空 `conflicts` 时的兜底返回，但节点侧调用条件本身就
  应该收紧到 `conflicts` 非空才触发（§4.4）。
- **不要**把 `is_forced_retain=True` 或无 `regulation_id` 的条目纳入优先级排序表或冲突探测——
  两处过滤口径必须保持一致，这是两个真实 debug 修复共同确立的不变量（§4.2/§4.3）。
- **不要**让 `priority_ranking`/`conflict_warnings` 只写入 `OrchestratorState` 顶层字段而不
  同步进 `comparison_summary` 内部——两者必须是同一份数据的两个视图，落盘时才不会出现数字对不上
  （§4.5）。

---

## 九、当前架构依赖的字段/函数清单

| 类别 | 名称                                                                                                                                                                                                                    | 来源 |
|---|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|---|
| 图构建 | `build_orchestrator_graph(checkpointer=...)` / `_fan_out_to_markets()` / `run_market()` / `_join_markets()` / `node_finalize()`                                                                                       | `orchestrator_graph.py` |
| 纯函数 | `build_orchestrator_run_id()`                                                                                                                                                                                         | `orchestrator_graph.py` |
| 子进程入口 | `run_single_market()`（不纳入自动化回归，见§2/《RegPilot_测试与指标体系_技术文档_v2》§5）                                                                                                                                                      | `market_branch_worker.py` |
| 可独立测试的纯函数 | `_finalize_market_result()`                                                                                                                                                                                           | `market_branch_worker.py` |
| 复制实现（非共享import） | `_Tee`                                                                                                                                                                                                                | `market_branch_worker.py`（独立于 `main.py` 的同名类） |
| 节点函数 | `node_compare()` / `_stats_row()` / `build_comparison_summary()`                                                                                                                                                      | `node_compare.py` |
| 排序框架 | `compute_priority_ranking()`（复用 `src/utils/priority_scoring.py` 的确定性公式，不重新定义）                                                                                                                                         | `node_compare.py` |
| 冲突探测 | `detect_structural_conflicts()`                                                                                                                                                                                       | `node_compare.py` |
| 警示文案 | `generate_conflict_warnings()` / `_build_deep_dive_context()`（后者细节见《RegPilot_DeepDive与决策支持架构_技术文档_v1》§七）                                                                                                                                    | `node_compare.py` |
| State字段 | `target_markets` / `orchestrator_run_id` / `market_results`（reducer: `operator.or_`） / `partial_failures`（reducer: `operator.add`） / `comparison_summary` / `priority_ranking` / `conflict_warnings` / `final_report` | `state.py::OrchestratorState` |
| 驱动入口 | `main_orchestrator()`（不重复 `resolve_user_input()` 本身，见《RegPilot_输入解析与澄清架构_技术文档_v1》）                                                                                                                                    | `main.py` |
| 依赖（进程隔离相关全局状态） | `reset_call_log()` / `_call_log`                                                                                                                                                                                      | `src/llm_client.py` |
| 依赖（进程隔离相关全局状态） | `reset_audit_sample_state()` / `_run_sample_state`                                                                                                                                                                    | `src/utils/llm_audit.py` |
| 依赖 | `collect_run_metrics()`                                                                                                                                                                                               | `src/utils/metrics_collector.py`（调用方是 `_finalize_market_result()`，不是 `main_orchestrator()`，见§6纠错记录） |
| 依赖 | `config_loader.get_category_slug()` / `config_loader.load_market_config()` / `config_loader.get_regulation_meta()`                                                                                                    | `config_loader.py` |

若上述任一项缺失：`orchestrator_graph.py` 会在导入阶段直接报错（`from src.nodes.node_compare
import node_compare, render_comparison_report` 失败，或 `from src.market_branch_worker import
run_single_market` 失败）；`_fan_out_to_markets()` 若遗漏透传 §3.3 所列四个字段之一，对应市场
分支的 `node_plan()` 会读到空字典，相关判断静默退化（不报错），需要仔细核对报告内容才能发现；
`run_single_market()` 若与 `_fan_out_to_markets()` 的 payload 参数列表不同步，会在调用时直接
抛出 `TypeError`（参数数量不匹配），这类错误不会静默发生；`OrchestratorState` 的
`market_results`/`partial_failures` 若缺少对应的 `Annotated[..., reducer]` 声明，LangGraph 会
在编译或运行时报错（"多个并行分支写同一 channel 必须提供合并函数"），同样不会静默发生。