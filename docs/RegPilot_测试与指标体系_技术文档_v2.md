# RegPilot 测试与指标体系 技术文档

版本：v2

范围：测试基础设施与指标采集体系（轨道A/B），覆盖 plan/retrieve 节点、
      gap-driven 二次补全重试、跨市场比较框架（`node_compare`）、
      deep_dive 决策支持层、parse_graph 内部的市场/品类澄清与产品属性
      澄清网关（含 disputed_threshold 结构化阈值判断全链路）、编排层子进程
      入口纯函数部分、用户输入解析质量指标采集，以及一类"原则上不纳入
      自动化回归"的范围声明。不涉及过滤架构本身（见《RegPilot_过滤架构_
      技术文档_v2》），也不涉及LLM决策审计的埋点设计本身（见《RegPilot_LLM决策
      审计_技术文档_v1》，该文档覆盖轨道C的架构定位，本文档只讲"怎么测"）。

涉及文件：`tests/test_regression.py` / `tests/test_node_parse_input.py` /
          `tests/test_metrics_collector.py` / `tests/test_llm_judgment_quality.py` /
          `record_fixture.py` / `metrics_collector.py` / `aggregate_metrics.py` /
          `validate_config.py` / `src/nodes/node_attribute_gateway.py` /
          `src/nodes/node_clarify_market_category.py` / `src/utils/llm_json.py` /
          `src/utils/priority_scoring.py` / `src/market_branch_worker.py`（纯函数部分）/
          `src/utils/report_summary_utils.py` / `src/nodes/node_report.py`

依赖的架构现状：`node_validate.py` 已实现 `expired_reason` 分类、`_build_identity_context()`
身份确认上下文、`score_relevance()` fast/full双档路由，`score_relevance()`/
`record_relevance_audit()` 均支持 `disputed_threshold_overridden` 标记透传；
`node_reflect.py` 已实现 gap-driven 单步重试闭环并将 `report_truncated` 写回
State，`reflect_item_with_gap_retry()`/`record_gap_assessment_audit()` 同样支持
该标记透传；`node_compare.py` 已实现跨市场优先级排序框架与结构性冲突探测，
其四个打分子函数与 `_weighted_score()` 已迁移至 `src/utils/priority_scoring.py`
（唯一权威实现，详见6.9节迁移说明）；`node_plan.py` 原有的 `ENABLE_PLAN_LLM_ANALYSIS`
开关与对应的 LLM 优先级排序调用已整体移除（该调用产出的 `priority_analysis`
此前从未被 `node_report.py` 消费，属已清理技术债），改为调用
`priority_scoring.score_regulation_priority()`/`build_priority_note()` 做确定性
打分，与 `node_compare.py` 跨市场排序共用同一份定义，全程不再调用 LLM；
`node_deep_dive.py` 已实现 deep_dive 循环，`deep_dive_one_item()` 的
`is_disputed` 判断改由 `disputed_threshold_confirmed_ids`（读自
`plan_metadata`）决定是否抑制展示；`node_plan.py` 新增 disputed_threshold
二次过滤（在 `applies_when` 过滤结果之上）；`config_loader.py` 新增纯函数
`evaluate_disputed_threshold()`（三态判断）与 `get_disputed_threshold_regulations()`；
`node_attribute_gateway.py`/`node_clarify_market_category.py` 独立成文件，
在 `parse_graph`（`main.py::resolve_user_input()` 内部，市场分支 fan-out 之前、
单进程同步执行）内实现产品属性/市场品类的前置澄清；`graph.py` 新增
`_route_after_parse_input()`/`_route_after_attribute_gateway()` 两条条件边；
`validate_config.py` 新增检查7/8（`disputed_threshold` 引用属性必须已注册
且类型为 `numeric`、`boundaries` 长度必须等于 `segments` 长度减一）；
`llm_audit.py` 新增 `record_parse_input_audit()`；`node_parse_input.py` 支持
数值型（`numeric`）属性抽取、`pending_attribute_questions` 驱动的追问上下文
注入、`attribute_clarification_status` 解析与 `opted_out_attributes` 累积、
`parse_llm_exception_count` 计数；`metrics_collector.py` 新增
`record_parse_outcome()`；去重相关函数（`dedupe_by_identity()` 及其辅助函数）
已独立于 `src/utils/dedupe.py`，不再位于 `node_identify.py`；
`src/utils/llm_json.py` 新增，承载 `parse_json_output()`（原
`node_deep_dive._parse_json_output()`）。

---

## 一、问题背景

此前验证方式是"人工跑一次 + 读日志"，存在两个独立问题：

1. **无法量化系统整体表现**：核心法规覆盖率、噪音过滤准确率等关键指标，只能靠肉眼扫
   `run.log` 摘数字，无法沉淀成可对比的历史数据。
2. **无法确认代码改动是否破坏已知逻辑**：每次调整权重/阈值/规则后，只能重新跑一次
   真实流程、肉眼对比 `report.md` 前后差异，效率低且容易漏看回归问题。

这两个问题的根源相同：**系统的不确定性来源（网络检索结果、LLM打分）没有被隔离**，
导致"测试系统逻辑对不对"和"观察系统实际表现"这两件事被混在了同一种验证方式里。

设计目标：把这两件事拆成两套独立机制——前者是确定性的回归测试，后者是可积累的指标采集，两者互不依赖。

随着系统从固定拓扑 workflow 向"有界自主"的决策支持层演进（gap-driven 重试、
跨市场比较、deep_dive、产品属性前置澄清），又出现了第三个问题：**部分能力依赖
真实多进程/真实持久化机制，这类能力本身在定义上就无法在单进程 pytest 环境里
被完整验证**。这不是"暂时没顾上补测试"，而是需要一套独立于"三层隔离"框架之外的
范围声明和替代验证手段——本文档第五节专门处理这个问题。

---

## 二、架构总览：两条独立轨道 + 一类范围声明

```
┌─────────────────────────────────────────────────────────────────┐
│  轨道 A：回归测试（Regression Testing）                            │
│  回答："这次代码改动，有没有破坏已经验证过的业务规则？"                │
│  要求：结果必须确定、可重复                                          │
│                                                                   │
│   record_fixture.py（一次性录制）                                  │
│         │                                                        │
│         ▼                                                        │
│   tests/fixtures/*.json（冻结的输入）                              │
│         │                                                        │
│         ▼                                                        │
│   test_regression.py（每次改代码后反复运行，秒级出结果）              │
│         │  ├─ mock LLM 返回值，消除语义评分的非确定性                │
│         │  └─ 断言业务规则输出，而非具体分数                         │
└─────────────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────────┐
│  轨道 B：业务监控（Runtime Metrics）                                │
│  回答："系统真实运行时，整体表现的统计分布是什么？"                     │
│  要求：允许波动，关注趋势而非单次数值                                 │
│                                                                   │
│   metrics_collector.py（每次真实运行后自动调用，零侵入）              │
│         │                                                        │
│         ▼                                                        │
│   metrics/*.json（逐次积累）                                       │
│         │                                                        │
│         ▼                                                        │
│   aggregate_metrics.py（定期运行，输出均值/标准差/范围）              │
└─────────────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────────┐
│  范围声明：不纳入自动化回归的部分（原则性排除，非覆盖缺口）             │
│  回答："哪些能力在定义上就不能靠同进程pytest验证，该怎么替代验证？"      │
│  要求：排除理由逐条独立成立，替代为手动端到端验证清单                  │
│                                                                   │
│   market_branch_worker.run_single_market()（详见第五节）           │
└─────────────────────────────────────────────────────────────────┘
```

**三者互不依赖，触发时机/验证方式完全不同**：轨道A是开发时行为（改代码→跑测试），
轨道B是运行时行为（用系统→攒数据→定期汇总），范围声明部分是"改代码后跑一次手动
验证清单"（开发时行为，但不产出可重复自动断言）。三者不应被当作同一条流水线的
前后步骤执行，也不应被强行塞进同一套验证机制。

LLM决策审计（轨道C）是与本文档描述的轨道A/B平行的独立机制，回答的是"LLM/规则的
判断本身准不准"这一问题，其埋点设计与架构定位不属于本文档范围，详见《RegPilot_
LLM决策审计_技术文档_v2》；本文档 6.14 节只覆盖对应**测试脚本本身**
（`eval_llm_judgment.py`/`label_audit.py` 的代码逻辑回归测试与质量门禁测试），
不重复其埋点架构说明。

---

## 三、两条轨道的协作关系（迭代时的标准流程）

```
1. 提出代码改动（如调整权重/新增硬规则/新增决策点）
2. 先跑 TestHardRuleInvariants 等纯函数测试类（秒级），确认逻辑符合预期
3. 跑完整 test_regression.py，确认端到端业务规则未被破坏
4. 若改动涉及第五节范围声明覆盖的模块，额外过一遍对应的手动验证清单
5. 合并改动
6. 正常使用系统（业务运行），metrics_collector 自动积累数据
7. 定期（如每周/每次迭代后）跑 aggregate_metrics.py，观察指标趋势是否符合预期
8. 若观察到异常趋势（如覆盖率下降），回到步骤1排查
```

---

## 四、核心设计原则：三层隔离 + 两个延伸原则

不测"这次分数和上次一模一样"（LLM 有天然浮动，这么测永远不稳），而测"给定固定输入 + 固定LLM响应，业务规则判定的结果是否符合预期"——锁定决策结果，不锁定中间分数。这是 agent 系统测试的标准思路，类似 HTTP 录制回放里的 VCR 模式。

| 层 | 不确定性来源 | 隔离方式 | 落地文件 |
|---|---|---|---|
| 1 | Tavily 检索结果本身会变（内容、排序都可能变化） | 录制成静态 JSON fixture，测试只读固定文件，不再触发真实检索 | `scripts/record_fixture.py` |
| 2 | LLM 打分/判断非确定性（即使同样输入也会有采样浮动） | monkeypatch 固定返回值，把 LLM 调用替换为确定性的假实现 | `tests/test_regression.py` 内各 mock 夹具 |
| 3 | 业务规则本身（`determine_status()`/`_assess_gap()`/`compute_priority_ranking()`/`evaluate_disputed_threshold()` 等纯函数逻辑） | 这才是真正要测的东西，不做任何隔离 | `tests/test_regression.py` 各测试类 |

补充一类不属于上述三层、但同样值得纳入回归测试的场景：**某些分支本来就不应该触碰不确定性来源**（如锚点条目跳过LLM打分、内容质量校验决定是否采用某段抓取文本、`generate_conflict_warnings()` 在无冲突时不应调用LLM、`node_attribute_gateway()` 在候选已被数值确认/排除时不应调用 `interrupt()`）。这类测试锁的不是"隔离不确定性之后规则判得对不对"，而是"不确定性来源/中断来源本该被绕开的地方，是否真的被绕开了"——具体见 6.2 节 `TestAnchorSourceBypassesLLM` / `TestPageChromeDetection`，6.9 节 `TestGenerateConflictWarnings::test_empty_conflicts_returns_empty_without_llm_call`，以及 6.12 节 `TestNodeAttributeGateway` 里各条以 `_no_interrupt_guard()` 断言未调用 `interrupt()` 的用例。

`node_parse_input`（输入解析节点，运行于独立 `parse_graph` 内）不适用于上述"三层隔离"框架——它不依赖 Tavily 检索结果，唯一的不确定性来源是 `ask_regpilot` 的返回值本身，因此不需要 fixture（对应第一层），直接 monkeypatch 掉 LLM 返回值即可覆盖全部业务分支。测试独立成 `tests/test_node_parse_input.py`，不并入 `test_regression.py`，详见 6.5 节。

另有一类测试（`TestConfigIntegrity`）比 `node_parse_input` 更进一步——它完全不涉及任何不确定性来源（无网络、无LLM、无fixture），是纯粹的静态配置校验，性质上更接近传统单元测试而非"agent系统测试"，因此不属于三层隔离框架讨论的范畴，只是恰好也维护在 `test_regression.py` 里。

**延伸原则一：调用参数/调用痕迹比返回值更值得断言。** `node_compare.py`/`node_deep_dive.py`/`node_attribute_gateway.py` 里有大量"是否应该调用某个函数/是否应该中断执行"本身就是业务契约的场景（如单市场时不应调用排序/冲突探测、无冲突时不应调用LLM生成警示、属性已被数值确认或排除时不应调用 `interrupt()`）。这类场景如果只断言最终返回值，返回值恰好符合预期可能是"函数被调用了但算出巧合正确的结果"，无法排除"函数根本没被调用/中断根本没被绕开"这种更严重的回归。延伸做法是"包一层计数器"或"断言未调用的哨兵替身"，参见 6.9 节 `TestNodeCompareIntegration` 与 6.12 节 `TestNodeAttributeGateway::_no_interrupt_guard()` 的方法论说明。

**延伸原则二：两种数据形状不能混用同一个测试工厂函数。** 当同一份代码在不同阶段消费结构不同的数据（如 `record_parse_input_audit()` 的两种 `outcome` 分别对应完全不同字段集合的 `parsed_summary`），测试构造数据时必须显式区分两种 schema，不能用同一个工厂函数兼顾、靠 `**overrides` 打补丁掩盖差异。这与 `state.py` 里 `make_raw_item()`/`make_regulation_item()` 不能混用的纪律是同一原则在测试代码里的延伸，详见 6.12 节 `TestRecordParseInputAudit` 两种 `parsed_summary` shape 的分别验证。

---

## 五、范围声明：不纳入自动化回归的部分

### 5.1 为什么需要单独一节

`test_regression.py` 的既有假设是"给定固定输入+固定mock，结果必须确定可重复"。多市场并行编排层（`orchestrator_graph.py`/`market_branch_worker.py`）引入后，出现了一类代码——`market_branch_worker.run_single_market()`——依赖**真实操作系统进程边界**这一属性，无法在单进程 pytest 环境里被完整验证。这不是"当前没时间写"，而是"就算花时间写了，测出来的东西也证明不了它本该证明的事情"。这类范围排除需要被显式记录，否则后续维护者会误以为是覆盖率缺口去补，浪费精力且得到虚假的安全感。

**排除范围比这类问题理论上可能覆盖的范围要小**：产品属性/市场品类的澄清追问（`node_attribute_gateway.py`/`node_clarify_market_category.py`）同样使用 LangGraph 的 `interrupt()` 机制，但它运行在 `parse_graph` 里——单进程、同步执行、发生在市场分支 fan-out **之前**，不经过 `ProcessPoolExecutor`。这意味着它的 `interrupt()` 调用可以在 pytest 里直接 `monkeypatch.setattr("langgraph.types.interrupt", ...)` 测通，不需要真实 checkpointer 往返、也不需要子进程，因此**不落入本节的排除范围**，正常纳入自动化回归（见 6.12 节）。本节排除的只是"必须经过真实进程边界"这一件事，不是"用到了 `interrupt()`"这件事本身。

### 5.2 两层排除理由（逐条独立成立）

**① `ProcessPoolExecutor` 提交任务要求可 pickle——语言机制硬限制，非工程量问题**

`orchestrator_graph.py` 内部通过 `ProcessPoolExecutor.submit(run_single_market, ...)`
把每个市场分支派发到独立子进程。Python 标准库 `multiprocessing`/`ProcessPoolExecutor`
提交任务时必须能 `pickle` 这个可调用对象，而 `pickle` 只能序列化"可以按模块路径重新
import 到"的顶层对象。测试里常用的"局部定义的假函数/闭包/lambda"天然不满足这个条件——
如果真的经过 `ProcessPoolExecutor` 提交，用测试里现场造的假 `run_single_market` 替换，
会在真实场景下序列化失败。唯一绕过方式是连 `ProcessPoolExecutor` 本身也换成假的同步
执行器，但那样测出来的只是"函数调用参数对不对"，测不到这个设计真正要保证的"跨进程
隔离"这件事本身。

**② 跨进程全局状态隔离——属性定义本身要求真实进程边界**

`market_branch_worker.py` 顶部要保护的核心属性是"`_Tee`/审计采样计数器/`llm_client`
调用日志等进程级全局可变状态，在多市场并行运行时互不污染"。这个隔离性质是"不同 OS
进程天然互不共享内存"这一操作系统级事实，不是可以在同一个 pytest 进程里用任何 mock
手段模拟出来的属性——验证"两个东西天然不共享内存"这件事，前提就是要有两个真实的
内存空间，任何同进程内的替身都无法在定义上满足这个前提。

### 5.3 具体排除范围

| 模块/函数 | 排除理由（对应上方①②） |
|---|---|
| `market_branch_worker.run_single_market()` | ①②——由 `orchestrator_graph.py` 通过 `ProcessPoolExecutor` 提交，且是跨进程状态隔离要保护的直接对象 |

与之相对，`orchestrator_graph.py` 里不依赖上述限制的纯函数部分（`build_orchestrator_run_id()`）仍正常纳入自动化回归，详见6.10节——范围排除只针对"必须经过真实进程边界"的那部分代码，不是整个编排层模块的豁免。

`market_branch_worker.py` 同样适用这条边界，需要单独说明：`run_single_market()` 这个子进程入口函数整体排除（表格已列出），但其内部调用的 `_finalize_market_result()` 是可以脱离子进程独立验证的纯函数——只做指标收集调用与文件写入，接受任意 `final_state` 字典即可测试，不依赖真实子进程边界。这个函数的测试对象是"这段你们自己写的收尾逻辑对不对"，与①②两层排除理由无关，因此不在排除范围内，正常纳入自动化回归，详见6.11节。

### 5.4 替代验证手段：手动端到端验证清单

以下清单每次涉及编排层（`orchestrator_graph.py`/`market_branch_worker.py`）的改动后，人工跑一遍，替代自动化回归无法覆盖的部分。建议在 `runs/` 或独立的验证记录里保留每次跑的 `run_id`/耗时/结果摘要，便于回溯"上一次验证通过是什么时候、验证的是哪个版本"。

| 步骤 | 验证内容 | 预期结果 | 对应排除理由 |
|---|---|---|---|
| 1 | `main_orchestrator()` 多市场（≥2个），至少一个含 `disputed_threshold` 法规且用户输入未提供该属性值 | `parse_graph` 阶段正确触发一次属性澄清追问，答案回灌后市场分支正常 fan-out，各市场分支互不阻塞、互不等待彼此 | ①——验证子进程派发在正常路径下按预期工作 |
| 2 | 检查同一次多市场运行产出的 `runs/<orchestrator_run_id>/<market_code>/run.log`（每个市场各一份） | 各市场日志内容互不混入彼此的输出行；`audit/<run_id>__<market>.jsonl` 各市场分支的审计采样计数器互不共享（不会出现"因为A市场先跑，B市场保底采样条数被提前占用"的现象） | ②——验证跨进程全局状态隔离在并发场景下真的生效 |
| 3 | 人为让某一个市场分支的 `main_graph.invoke()` 抛出异常（如临时改一处会崩溃的代码） | 该市场分支返回 `status: "error"`，其余市场分支不受影响、正常产出报告；`node_compare()` 层能正确跳过该失败分支（对应 `TestComputePriorityRanking::test_failed_market_branch_skipped` 断言的契约，在真实多进程场景下再次确认） | ①②——验证部分市场失败时整体行为符合设计 |

**这份清单不追求自动化，追求"每次改动后不遗漏这两类风险"**。如果未来这部分编排层逻辑趋于稳定、改动频率大幅降低，可以考虑评估是否有必要进一步压缩清单，但目前维持现状。

---

## 六、文件职责与实现

### 6.1 `record_fixture.py`（轨道A · 一次性录制）

**职责**：真实执行 `node_input → node_plan → node_retrieve → node_identify`，把这一段的输出（不确定性最大的部分：网络检索结果）原样存成静态 JSON。

**为什么止步于 `node_identify`，不包含 `node_validate`**：`node_validate` 及之后的节点会调用 LLM 做语义评分，这部分的不确定性由 `test_regression.py` 的 mock 机制单独处理，不应该被录进 fixture——否则 fixture 里会混入"这次录制时 LLM 恰好怎么打分"这种同样不稳定的信息，使 fixture 本身失去"固定输入"的意义。三层隔离必须在各自的边界内完成，不能把第二层的不确定性泄漏进第一层的产物里。

**产出**：`tests/fixtures/<market>_<category>.json`，包含：
- `regulation_list`：规划节点产出的核心法规清单（含 `id` 字段）
- `identified_regulations`：已完成身份识别的检索结果
- `identify_log` / `plan_metadata` / `regulation_category_map`：下游节点依赖的配套数据

文件命名用市场代码+品类英文 canonical 名拼装（如 `eu_powerbank.json`），不用用户原始中文输入——市场/品类的显示名（中文）和文件系统标识（ASCII canonical）是两件事，不应该共用同一个字符串，这样才能保证文件名稳定可预测，不随输入的中英文形式变化。

**何时需要重新录制**：

| 场景 | 是否需要重录 |
|---|---|
| 调整 `node_validate.py` 权重/阈值/硬规则 | 否 |
| 调整 `node_reflect.py` 补全逻辑（含 gap-driven 重试） | 否 |
| 调整 `node_compare.py`/`node_deep_dive.py`/`node_attribute_gateway.py` | 否——这几个节点在 `node_identify` 之后或运行于 `parse_graph`（fixture 覆盖的是 `main_graph` 早期节点），与 fixture 覆盖范围无关 |
| 新增一个市场/品类 | 是（需为新组合单独录制） |
| `RawRegulationItem` / `regulation_list` 结构变更（新增/删除字段） | 是（全部fixture需重录） |
| Tavily API 返回格式变化、检索关键词策略调整 | 是 |

**`tests/fixtures/*.json` 是数据资产，不是代码**，建议纳入版本控制（git），原因：
- 团队协作时，其他人无需自己的 Tavily/LLM 凭证即可跑通回归测试；
- fixture 本身的变化历史（比如某次因检索关键词调整重录）具有可追溯价值。

### 6.2 `test_regression.py`（轨道A · 反复运行，核心业务规则部分）

**职责**：读取 fixture，mock 掉 LLM 调用，验证业务规则的判定结果，不测中间分数，只测几类"业务不变量"是否成立：

- **`TestConfigIntegrity`**：唯一一组不依赖fixture/mock/LLM的测试，纯静态校验 `config/markets.yaml` 的跨字段依赖完整性，复用 `scripts/validate_config.py` 的核心函数，不重复维护判断逻辑。
- **`TestCoreRegulationCoverage`**：依赖 fixture + LLM mock，验证核心法规覆盖率是否100%（规划清单里的法规，最终是否都拿到了 normal/attention 状态，或者至少有强制保留占位说明）；强制保留条目是否都有 `retain_reason`，不能是静默兜底；`test_forced_retain_has_explicit_reason` 同时锁定"`forced_retain` 条目 `status` 恒为 `attention`"这条设计不变量。
- **`TestHardRuleInvariants`**：直接测试 `determine_status()` / `infer_expired_reason()` 纯函数，不依赖 fixture、不依赖 mock。这是成本最低、最应该优先扩展的部分——每新增一条硬规则，应同步在这里加一条测试；同时有一条 `test_infer_expired_reason_matches_determine_status`，专门锁住"打标签的逻辑"和"判定状态的逻辑"两份独立维护的代码不会走偏。
- **`TestIdentityContextTemplate`**：对应 `node_validate._build_identity_context()`（配套 EMC/WEEE/LVD relevance误判修复），纯函数测试，不依赖fixture、不依赖LLM mock。覆盖三种情况：`regulation_meta=None` 时渲染为空字符串（向后兼容核心保证）；非disputed法规（如EMC/WEEE）渲染出确定性陈述"适用性已经确认过了"；`status=="disputed"`（如LVD_2014_35）渲染出争议警示"存在已知争议"+"谨慎判断"、且不得出现"适用性已经确认过了"这类误导性确定陈述。另有一条测试确认两套模板渲染结果确实不同，防止未来被误合并简化。
- **`TestIdentityBucketInvariants`**：对应 `src/utils/dedupe._identity_bucket_key()` / `dedupe_by_identity()`，验证"同一 `regulation_id`、不同 `source_category` 的候选各自独立保留，不会被去重逻辑二选一"——这是 REACH 双锚点（条例本体 + SVHC动态清单）场景能正常工作的前提。
- **`TestTitleSimilarityCalibration`**：`src/utils/dedupe._is_near_duplicate_title()` 的阈值校准测试，样本全部取自沙特充电宝case的真实 `run.log` 标题。正例（同页面标题截断变体）与负例（同域名但确实是不同法规/不同品类的SASO标准）各至少一组，`test_threshold_gap_between_positive_and_negative_samples` 额外锁定"正例相似度明显高于负例、阈值卡在两者之间"这条设计原则本身。
- **`TestDominantScriptDetection`**：对应 `src/utils/dedupe._dominant_script()`，验证拉丁/阿拉伯语/中日韩三类代表性样本能被正确识别，以及跨文字系统的一对标题会被 `_is_near_duplicate_title()` 正确跳过字符串相似度判断。
- **`TestStructuralDuplicateSignal`**：对应 `src/utils/dedupe._structural_duplicate_signal()`——文字系统不同时的兜底判定，只测"同批次检索+同检索日期"这个联合条件的三种组合。
- **`TestCompletenessRankTieBreak`**：对应 `src/utils/dedupe._completeness_rank()` / `_better_candidate()`，锁定"内容更完整"的显式排序优先级。
- **`TestTitleDedupeMergeEndToEnd`**：`dedupe_by_identity()` 端到端验证——同域名近似标题正确聚类为1条且 `merge_audit_log` 记录判定依据；跨域名即使标题完全相同也不合并；`node_reflect._log_title_dedup_merges()` 正确把聚类结果转成 `action="title_dedup_merged"` 的 `reflect_log` 条目，且 `kept` 字段为 `None`。
- **`TestReflectLogAndSummaryStatsForTitleDedup`**：验证 `title_dedup_merged` 类记录正确接入 `categorize_reflect_log()` / `build_report_summary_stats()` 这两个唯一权威统计口径。
- **`TestFunnelConsistency`**：端到端验证漏斗表（`reflect_funnel`）、`build_report_summary_stats()`、`supplemented_regulations` 三处消费点在同一次真实运行里数字确实一致，含一条工程化构造"确实发生替换"场景的非平凡断言。
- **`TestReportIntegrity`**：报告截断回归哨兵，验证 `finish_reason == "stop"` 时 `report_truncated` 确实被设为 `False`。
- **`TestAnchorSourceBypassesLLM`**：锁定 `node_validate.py` 里的锚点短路分支：`is_anchor_source=True` 的条目不会触发任何 `ask_regpilot` 调用，同时锁定"锚点条目 `status` 恒为 `attention`"这条设计不变量。
- **`TestPageChromeDetection`**：对应 `node_reflect.py` 的 `_looks_like_page_chrome()`。分两头测：已知的页面骨架特征要被正确识别为"不像正文"；真实法规正文不能被误判为垃圾内容。同时有一条端到端测试，验证 `reflect_one_item()` 在 `raw_content` 被判定为页面骨架时，最终确实使用了 `content` 而非 `raw_content` 作为 snippet。
- **`TestScoreRelevanceFastFullRouting`**：对应 `node_validate.score_relevance()` 的 fast/full 双档路由，四种组合穷尽覆盖，直接断言 `_ask_llm_choice` 收到的 `model`/`call_tag` 参数，而非只看最终分数。
- **`TestFastTierNeverBypassesVeto`**：验证 fast 通道不构成 `determine_status()` 之外的隐性否决点。

**LLM mock 的设计原则**：不追求"和真实LLM打分完全一致"，而是固定返回一个可预测的档位（如"1 - 直接相关"），让测试聚焦在**不依赖LLM的硬规则分支**上。如果某条测试需要验证依赖特定LLM返回值的路径，在该测试函数内部单独覆盖 mock 返回值，不影响其他测试用的默认 mock。`TestAnchorSourceBypassesLLM` 是这一原则的反向应用：不是"固定LLM返回什么"，而是断言"LLM根本没被调用"。

**共享 mock 夹具 `mock_llm_always_relevant` 的一处副作用需要显式绕开**：该夹具固定把 `ask_regpilot` 返回值设为字符串 `"1"`。`"1"` 本身是合法 JSON（`json.loads` 会解析成整数 `1`），但 `_assess_gap()`（6.8节）内部紧接着调用 `parsed.get("gap_type")` 时，整数没有 `.get()` 方法，会抛 `AttributeError`，被 try/except 捕获后返回 `None`——也就是说，在这个共享 fixture 下，gap-driven 重试永远在第一次尝试就因"gap判断失败"终止。凡是需要验证 gap 判断**成功**走完流程的场景，均改为对 `node_reflect.ask_regpilot` 单独打自己的 mock，只有一条测试（验证LLM调用异常场景）直接利用这一行为本身。

**运行方式**：
```bash
pytest tests/test_regression.py -v
```

### 6.3 `metrics_collector.py`（轨道B · 自动采集）

**职责**：从一次真实运行的最终 `RegPilotState` 中提取结构化指标，写入 `metrics/<run_id>.json`；另有独立入口 `record_parse_outcome()`，从 `parse_graph` 的输出中提取用户输入解析质量指标，写入 `metrics/parse_input_success/` 或 `metrics/parse_input_failures/`。两个入口只读不写业务 State，对现有节点零侵入。

**设计原则**：只做"从 State 提取数字"，不做统计口径的最终解释权威。这是"YAML唯一数据源"同一条架构原则在指标层的延伸：指标定义唯一来源=这个文件，其余脚本只读不重算。

**核心指标定义（`collect_run_metrics()`）**（唯一权威定义在本文件内，不在其他地方重复实现）：

| 指标 | 定义 | 用途                         |
|---|---|----------------------------|
| `core_regulation_coverage_pct` | 规划清单法规中，最终状态为 normal/attention 的占比；规划清单为空时返回 `None` 而非0，避免分母为0时的误导性百分比 | 面试/portfolio headline 指标之一 |
| `noise_filter_breakdown` | expired 条目按触发的硬规则（`expired_reason`）分类统计，未打标签的归为 `"untagged"` | 面试/portfolio headline 指标之二 |
| `identity_match_rate_pct` | 拥有 `regulation_id` 的条目占比；无 `validated_regulations` 时为 `None` | 继续追踪，不作为对外 headline 指标     |
| `forced_retain_count` | `is_forced_retain=True` 的条目数 | 系统健康度信号，理想值应趋近0            |
| `parse_failure_count` | `validated_regulations` 中 `score_detail.parse_failed=True` 的条目数——统计的是relevance打分阶段LLM输出解析失败，与下方 `parse_llm_exception_count`（用户输入解析阶段的基础设施故障计数）是完全不同维度的两件事，中文名字相似但不可混用 | LLM决策质量健康度信号               |
| `report_truncated` | 报告生成是否发生截断，缺省时为 `None`（诚实兜底，不是 `False`） | 产品级bug回归哨兵                 |

**用户输入解析质量指标定义（`record_parse_outcome()`）**：

| 字段 | 说明 |
|---|---|
| `outcome` | `"resolved"`（成功解析）或 `"needs_clarification_exhausted"`（追问耗尽仍未解析成功），二选一，决定落盘到哪个目录 |
| `clarification_rounds_used` / `parse_llm_exception_count` | 均取自传入的 parse_graph 输出 state，缺省时默认为0 |
| `target_markets` / `product_category`（仅 `resolved`） | 最终解析结果，成功场景专属字段 |
| `last_raw_user_input` / `clarification_reasons` / `parse_missing_fields`（仅 `needs_clarification_exhausted`） | 失败场景专属字段，两类 `outcome` 字段集合互斥，不共用同一份 schema |

**接入方式**：`collect_run_metrics()` 在 `market_branch_worker._finalize_market_result()` 内自动调用；`record_parse_outcome()` 在 `main.py::resolve_user_input()` 内部单一调用点，无论最终成功还是追问耗尽都调用一次，`main()`/`main_orchestrator()` 两条入口天然共享同一份解析质量记录，不需要分别改造。

一次调用写两个位置：`metrics/<run_id>.json`（跨run统计分析的唯一权威数据源）与可选
`<run_dir>/metrics.json`（同一份数据的另一视图，方便按 run_id 一次性找齐单次运行的
全部产物），不会出现两处数字对不上的情况。

**`tests/test_metrics_collector.py`（轨道A · 覆盖 `metrics_collector.py`）**：

`metrics_collector.py` 是纯函数式的"从 state 提取数字、写文件"，不依赖 Tavily/LLM，不需要三层隔离框架里 fixture/mock LLM 那两层，唯一的不确定性来源是"往磁盘写文件"这件事本身，用 `monkeypatch + tmp_path` 隔离——与 `test_regression.py` 里 `llm_audit.AUDIT_DIR` 的隔离方式同构。`METRICS_DIR`/`PARSE_SUCCESS_DIR`/`PARSE_FAILURE_DIR` 三个常量需要一起 monkeypatch，不能只替换 `METRICS_DIR`：后两者是模块加载时已经算好的独立 `Path` 对象（`METRICS_DIR / "parse_input_success"` 这类写法在 import 时求值一次），不是运行时动态拼接，改了 `METRICS_DIR` 不会级联更新它们。

| 测试类 | 覆盖点 |
|---|---|
| `TestCollectRunMetricsCoreCoverage` | `core_regulation_coverage_pct`：全覆盖100%、部分缺失按比例、`expired`状态不算covered、规划清单为空时诚实返回 `None` |
| `TestCollectRunMetricsOtherHeadlineFields` | `noise_filter_breakdown`分组、`identity_match_rate_pct`计算与空值兜底、`forced_retain_count`、`parse_failure_count`与`parse_llm_exception_count`互不污染（断言后者不出现在 `collect_run_metrics()` 返回结构里）、`report_truncated`透传与`None`默认值 |
| `TestCollectRunMetricsDualWrite` | `METRICS_DIR`主文件、`run_dir`可选副本内容与主文件完全一致、不传`run_dir`时不产生副本、`run_id`缺省时按时间戳兜底 |
| `TestRecordParseOutcomeResolved` | 成功场景只写`PARSE_SUCCESS_DIR`、字段内容正确、字段缺失时计数器默认0 |
| `TestRecordParseOutcomeExhausted` | 追问耗尽场景只写`PARSE_FAILURE_DIR`、失败专属字段、默认值兜底 |
| `TestRecordParseOutcomeFileContentMatchesReturnValue` | 落盘内容与函数返回值逐字节一致，防止"两份数据源漂移" |

**运行方式**：
```bash
pytest tests/test_metrics_collector.py -v
```

### 6.4 `aggregate_metrics.py`（轨道B · 定期汇总）

**职责**：读取 `metrics/*.json`，输出均值、标准差、范围。设计动机：单次运行的数字没有意义，因为不知道它是稳定值还是噪声。这个脚本要回答的问题不是"数字是多少"，而是"数字稳不稳"。

支持按 `run_id` 前缀过滤，方便只看某个市场+品类组合的历史趋势。

**Parse阶段质量汇总**：`print_parse_phase_summary()` 扫描 `metrics/parse_input_success/` 与 `metrics/parse_input_failures/` 两个目录，输出彻底失败率、成功会话的平均追问轮数/异常次数统计。调用点放在常规指标的早退检查**之前**，保证即便 `metrics/*.json` 尚为空（系统还没跑出过一次完整报告），这部分统计仍能正常展示——两套统计彼此独立，不共用同一个空值早退判断。

**运行方式**：
```bash
python scripts/aggregate_metrics.py                        # 汇总全部历史记录
python scripts/aggregate_metrics.py --prefix eu_powerbank   # 按 run_id 前缀过滤
```

**输出解读**：标准差大不代表系统有问题——`identity_match_rate_pct` 预期本身就会随检索结果措辞变化而波动；但 `core_regulation_coverage_pct` 如果标准差偏大，说明核心法规兜底机制可能存在不稳定因素，需要排查。

### 6.5 `test_node_parse_input.py`（轨道A · 独立于三层隔离框架）

**职责**：验证 `node_parse_input` 把用户自由文本解析为标准市场/品类（及产品属性/销售上下文）的路由逻辑是否正确，覆盖的是"LLM结构化输出之后的后处理判定分支"，不测LLM本身抽取准不准（那属于轨道C LLM决策审计的范畴）。

**为什么不复用 `mock_llm_always_relevant` 夹具**：那个夹具是为 `node_validate`/`node_reflect` 的语义评分场景设计的，固定返回一个"1"这种单值分类结果；`node_parse_input` 需要的 mock 是一整个结构化JSON对象，两者的 mock 形状完全不同，本文件单独写了 `_mock_response()` / `_mock_failure()` / `_base_payload()` 三个局部辅助函数，`_base_payload()` 提供默认合法响应骨架，避免每个测试都要把与该测试无关的字段重复敲一遍。

**Schema 演进说明（多市场支持重构）**：`node_parse_input` LLM 响应结构用 `market_codes: list[str]` 单一数组字段承载单/多市场两种情况——多市场不是"需要澄清"的错误场景，而是正常支持的输入，直接进入编排层的 fan-out 逻辑；`mentioned_attributes`（含数值型属性，见下方numeric抽取说明）/ `mentioned_sales_context` 两个可选抽取字段用于产品属性/销售上下文的"提到就抽取、没提到不追问"协议；`attribute_clarification_status` 字段专用于响应 `pending_attribute_questions` 驱动的本轮追问（详见下方"属性澄清答案回灌"说明），与 `mentioned_attributes` 是两条独立的信息通道。

**属性澄清答案回灌（数值型属性 + 追问上下文注入 + 拒答累积）**：

- **数值型（`numeric`）属性抽取**：与 boolean/enum 共用同一套"提到就抽取、没提到不追问"协议，但校验规则换成"必须是真实数字，且显式排除 bool"——Python 里 `isinstance(True, (int, float))` 为 `True`，必须单独判断排除，否则 LLM 把"是否知道电压"这类问题的布尔回答误抽成 `voltage_v=1` 这种语义错误的值。模糊表述（如"大约100V左右"）同样被丢弃，不做单位换算/模糊估算。
- **`pending_attribute_questions` 驱动的 prompt 上下文注入**：state 里存在待回答的属性追问时，追问内容（属性名+问题文本）被拼进发给LLM的prompt，处理完毕后该字段清空为 `None`，避免下一次调用重复注入同一批已问过的问题。
- **`attribute_clarification_status` 解析**：只信任 `pending_attribute_questions` 范围内确实问过的属性（防幻觉，LLM 幻觉出一个本轮没问过的属性状态时被忽略）；"有值"优先于"声称拒绝回答"这个矛盾信号（同一轮既给出数值又标记 `user_declined=True` 时，以有值为准，不计入拒答）；声称拒绝且确实无值时计入 `opted_out_attributes`，该字段跨轮次累积（只增不减）；回答仍模糊（既非数值也非明确拒绝）时既不计入拒答也不计入已解决，保留继续追问的机会。
- **`record_parse_input_audit()` 三处调用点**：`trigger_reason` 依据*进入*本次执行时的 state 上下文推导（`initial_parse`/`market_category_clarification_parse`/`attribute_clarification_response_parse` 三选一），`outcome` 依据本次执行的输出推导（`resolved`/`needs_clarification`）；LLM调用异常/非法JSON两条基础设施故障分支**不**经过这条审计线（走 `parse_llm_exception_count` 计数），因为"解析准不准"与"调用本身有没有跑成功"是完全不同维度的评估对象，混入会污染LLM决策质量的判断对象。
- **`parse_llm_exception_count` 计数器**：只在LLM调用/JSON解析异常分支自增，缺失时默认0；普通的"缺市场/品类"澄清（非LLM异常）不触碰这个计数器，它专门统计基础设施故障，不是"解析没成功"的泛化计数。

**覆盖的分支**：

| 测试类 | 验证内容 |
|---|---|
| `TestSuccessfulParse` | 单市场单品类正常命中候选集，正确写入标准字段 |
| `TestMultipleMarketsSupported` | 多市场被正常解析为 `target_markets` 列表，不触发澄清 |
| `TestMultipleCategoryDetection` | 品类仍是单值语义，检测到多个品类依然触发澄清 |
| `TestHallucinationGuard` | LLM 返回候选集外的值（幻觉）被后处理过滤，幻觉值与合法值混在同一数组中时只丢弃幻觉部分 |
| `TestOutOfScopeVsSuggestion` | 区分"明确不支持的地区/品类"与"表达方式没对上但大概率有对应候选"两种不同性质的失败 |
| `TestLLMFailureFallback` | LLM调用异常、返回非法JSON 两类情况均兜底为通用澄清文案 |
| `TestPartialSuccess` | 市场命中、品类未命中时，`parse_missing_fields` 只应包含品类 |
| `TestAttributeAndSalesContextExtraction` | `mentioned_attributes`/`mentioned_sales_context` 提及内容正确透传；候选集外的幻觉值被静默丢弃 |
| `TestNumericAttributeExtraction` | 合法数值抽取、bool误判排除、模糊字符串拒绝、未提及时完全缺失（不是0/None占位） |
| `TestPendingAttributeContextInjection` | 空/非空两态的 prompt 注入、追问内容确实拼进发给LLM的prompt、消费后 `pending_attribute_questions` 清空 |
| `TestAttributeClarificationStatus` | 声称拒绝且无值→计入opted_out；有值优先于矛盾的拒绝标记；非本轮追问的属性状态被忽略；跨轮次累积；回答模糊时既不算拒绝也不算解决 |
| `TestParseInputAuditRecording` | `trigger_reason`三态推导、`outcome`二态选择、LLM异常/非法JSON分支不经过审计 |
| `TestParseLlmExceptionCounter` | 从缺失/已有值递增、正常"需要澄清"路径不误触发递增 |

**Mock 目标说明**：`node_parse_input.py` 直接 `from src.llm_client import ask_regpilot`，与 `node_validate`/`node_reflect` 复用同一命名空间的情况不同，但 `src/nodes/__init__.py` 同样存在"包属性被重新绑定为函数引用"的问题（见6.13节），因此本文件依然用 `importlib.import_module("src.nodes.node_parse_input")` 取真实子模块，与 `test_regression.py` 保持一致的写法。

**运行方式**：
```bash
pytest tests/test_node_parse_input.py -v
```

### 6.6 `scripts/validate_config.py`（配置完整性校验 · 独立于三层隔离框架）

**职责**：静态校验 `config/markets.yaml` 的跨字段依赖完整性，覆盖以下容易被忽略的配置疏漏（详见 `SCHEMA_REFERENCE.md` 第4节对照表）：

1. `id` 缺失 → `search_query`→`regulation_id` 映射链路静默失效
2. `status: disputed` 但缺 `notes`
3. `document_type: purchasable_standard` 但缺 `catalog_query`
4. `PRODUCT_KEYWORDS` 键名未在 `CATEGORY_REGISTRY` 注册
5. **`disputed_threshold.attribute` 引用的属性名必须已在 `PRODUCT_ATTRIBUTE_SCHEMA` 注册，且类型必须为 `numeric`**——引用未注册属性或非数值类型属性都是硬错误，前者是拼写保护，后者是因为 `evaluate_disputed_threshold()` 的判断逻辑本身要求 `product_attributes` 里对应值是可比较大小的数字
6. **`disputed_threshold.boundaries` 长度必须等于 `segments` 长度减一**——N个边界值恰好把数轴切成N+1段，长度不匹配意味着分段定义本身自相矛盾

另外复用 `config_loader.get_known_url_anchors()` 已有的跨market重复定义校验，不重复实现。

**为什么独立成脚本而非只写在测试里**：这是一个开发期工具，定位与 `record_fixture.py` 一致——需要能在改动 `markets.yaml` 后立刻单独运行、快速拿到反馈，不需要跑完整测试套件；同时它也需要能被接入CI，独立的退出码（0/1）语义比"藏在某个pytest用例里"更适合脚本化调用。`test_regression.py::TestConfigIntegrity` 只是 `import` 这个脚本的核心函数 `validate_markets_config()` 后断言，不重新实现任何一条检查规则；`disputed_threshold` 相关的检查5/6单独用 `TestValidateConfigDisputedThreshold` 覆盖（见6.12节），不并入 `TestConfigIntegrity`。

**运行方式**：
```bash
python scripts/validate_config.py        # 或 python -m scripts.validate_config
```
退出码：0=通过，1=发现问题（问题清单打印到stdout，可直接接入CI）。

### 6.7 `node_plan.py` / `node_retrieve.py` 测试覆盖

**背景**：`TestCoreRegulationCoverage` 虽然名称相关，但断言起点是已经跑过 plan/retrieve 的 fixture 结果，验证的是 validate/reflect 阶段行为，不触及 plan/retrieve 本身的逻辑正确性。

**新增数据源：`tests/fixtures/markets_test.yaml`**——与 `record_fixture.py` 录制的检索结果 fixture性质不同，这是一份**手写的最小化市场配置**，只包含2个虚构市场和一批专门设计用来触发特定判断分支的法规条目。测试内部通过 `monkeypatch.setattr(config_loader, "CONFIG_PATH", TEST_YAML_PATH)` 切换数据源。

**为什么不直接用生产 `markets.yaml`**：这组测试要断言的是"给定特定边界场景，业务规则判断是否正确"，如果直接用生产配置，断言会绑定当前10个市场的具体法规数据；生产配置未来变化可能悄悄改变测试实际覆盖的场景，而不是被测规则本身发生了变化——这是"三层隔离"哲学的延伸，隔离的对象是"生产配置数据本身的可变性"。这条原则不是无差别套用：涉及 `disputed_threshold` 的节点测试（6.12节 `TestNodeAttributeGateway`）反而刻意**不**扩展这份测试yaml，直接用生产配置里唯一真实的 `LVD_2014_35` 用例，理由见6.12节说明。

**测试类**：

| 测试类 | 覆盖目标 |
|---|---|
| `TestRegulationQueryCoverage` | `get_regulation_query_coverage()` / `_is_covered_by_seed()`：编号优先于缩写词的判定规则、同市场内共享token排除、seed覆盖判定的编号/缩写词两条路径 |
| `TestKeywordRegulationMap` | `node_plan._build_keyword_regulation_map()`：只覆盖专项搜索词、seed通用词不入表、已被seed覆盖的法规不生成映射 |
| `TestNodePlanPriorityScoring` | `node_plan()` 的确定性优先级打分（2026-07 替换原 `ENABLE_PLAN_LLM_ANALYSIS` 开关+LLM排序机制，详见6.9节迁移说明）：`ask_regpilot`/开关本身均已确认不再存在（回归锁，防止未来悄悄把LLM排序加回来）；`regulation_list` 按 `priority_score` 降序排列；每条法规的 `priority_score`/`priority_note` 字段均已写入；打分结果与 `src/utils/priority_scoring.py` 权威模块逐一核对一致；`sales_mode`/`sales_scale` 补充后分数确实发生变化 |
| `TestNodePlanDisputedThresholdFilter` | `node_plan()` 新增的 disputed_threshold 二次过滤（在 `applies_when` 过滤结果之上）三态穷尽覆盖：`not_applies` 从 `regulation_list` 中排除并记入 `plan_metadata.disputed_threshold_excluded_regulations`；`applies` 保留（不改变适用身份）并记入 `plan_metadata.disputed_threshold_confirmed_regulations`；`unconfirmed`（`disputed_threshold_judgments` 里完全没有该法规记录）不受任何影响，两个新列表都不出现该条目 |
| `TestTitleCleaning` | `node_retrieve.clean_title()` / `parse_celex()`：四种标题噪音情况+CELEX编号解析，纯函数测试 |
| `TestTitlePrefilter` | `node_retrieve.check_title_prefilter()`：命中/未命中/空关键词表兜底/大小写不敏感 |
| `TestPurchasableStandardConfig` | `get_purchasable_standard_ids()` / `get_catalog_query_map()` / `get_known_url_anchors()`：跨市场+市场专属双源合并、`_NON_MARKET_TOP_LEVEL_KEYS` 排除逻辑生效 |
| `TestSourceTagEligibility` | `node_retrieve.search_one_keyword()` 内部标签资格校验：官方域名打标路径、B级付费标准解读打标路径、未命中不打标、C级降级收回已有标签 |
| `TestDualTrackRetrieval` | `node_retrieve()` 端到端：跨市场标准与市场专属法规的双轨检索结构对称性 |
| `TestReportCategoryClassificationByRegulationId` | `node_report.py` 按 `regulation_id` 优先查询分类映射，替代纯关键词匹配的回归锁 |
| `TestFilterRegulationsByAttributes` | `config_loader.filter_regulations_by_attributes()` / `_attribute_condition_matches()`：无 `applies_when` 恒适用（含空列表）、list-OR/equals枚举/any/all三种条件结构、属性缺失与显式False在equals条件下的区分、未知条件结构保守放行、混合场景partition保序 |
| `TestResolveProductAttributes` | `config_loader.resolve_product_attributes()`：品类默认值兜底、用户显式属性覆盖并正确标记来源、`None`值不构成覆盖、未注册默认值品类诚实返回空、品类别名先归一化再查表、无法识别的品类输入不报错 |

**新增测试替身：`_ScriptedTavilyClient`**——与 `mock_llm_always_relevant` 夹具内定义的假客户端（固定返回空结果）不同，这是一个按 `query` 字符串路由到预设响应的可配置替身，服务 `node_retrieve` 场景，因为需要验证"轨道A/轨道B是否都真的发起了检索"。它与 `markets_test.yaml` 配合使用，内置 `self.calls` 记录列表供断言调用是否发生。

**一处需要留意的隔离细节**：`node_retrieve.py` 的 `AUTHORITY_LEVEL_MAP` 是模块导入时执行的模块级语句，不是函数内部按需读取——涉及权威等级判定的用例，需额外用 `monkeypatch.setattr(node_retrieve_mod, "AUTHORITY_LEVEL_MAP", {...})` 显式覆盖为与测试yaml对齐的最小版本，避免生产数据泄漏进断言。

**运行方式**：
```bash
pytest tests/test_regression.py::TestRegulationQueryCoverage -v
pytest tests/test_regression.py::TestNodePlanDisputedThresholdFilter -v
pytest tests/test_regression.py::TestDualTrackRetrieval -v
pytest tests/test_regression.py::TestFilterRegulationsByAttributes -v
pytest tests/test_regression.py::TestResolveProductAttributes -v
pytest tests/test_regression.py::TestExtractRegulationNumber -v
```

### 6.8 `node_reflect.py`：gap-driven 单步重试测试覆盖

**背景**：`node_reflect.py` 的二次补全逻辑是 gap-driven 单步重试闭环——LLM 判断"当前候选缺什么类型的信息"（`_assess_gap()`），据此拼接更有针对性的检索词重新搜索一次（`_build_gap_driven_query()`），并判断新结果是否足以支撑判断（`_is_result_sufficient()`），整套循环由 `reflect_item_with_gap_retry()` 编排，仍受最大重试次数和原地打转检测双重上限约束，最终无法满足时回落到既有的强制保留兜底分支（`_handle_not_found_branch()`）。`reflect_item_with_gap_retry()` 同时接受 `disputed_threshold_confirmed_ids` 参数，传给内部 `score_relevance()` 调用以驱动 `disputed_threshold_overridden` 审计标记透传（详见6.12节）。

**测试替身：`_ScriptedSequentialClient`**——与 `TestSourceTagEligibility`/`TestDualTrackRetrieval` 使用的 `_ScriptedTavilyClient`（按 `query` 字符串路由）不同，这是一个**按调用顺序**路由的替身：第N次调用返回预设列表里第N项结果（调用次数超过脚本长度时复用最后一项）。之所以不用字符串路由，是因为 gap-driven 重试场景里"这次检索用的 query 本身是什么"正是被断言的对象之一，用它做路由 key 会让断言逻辑本末倒置。

**与 `reflect_one_item()` 一致的测试思路**：`reflect_item_with_gap_retry()` 的 `client` 参数同样显式传入（详见6.13节），本节测试直接构造 client 传参调用，绝大多数用例不需要 monkeypatch `get_tavily_client()`；唯一例外是一条端到端集成测试，因为它经由 `node_reflect()` 主函数入口，client 在主函数内部创建。

**`TestReflectGapDrivenRetry` 覆盖范围**：

| 分组 | 验证内容 |
|---|---|
| `_assess_gap()` 三选一枚举校验 | 合法JSON正确解析；LLM幻觉出枚举外的 `gap_type` 返回 `None`；`missing_entity` 为空字符串返回 `None`；LLM调用异常返回 `None`，不向上抛出 |
| `_build_gap_driven_query()` | 按 `gap_type` 正确拼接对应的查询修饰词 |
| `_is_result_sufficient()` | 只有 `status=="normal"` 才判定为"足够" |
| 完整重试循环 | 第二次尝试确实使用了拼接后的新查询；触达最大重试次数后停止；连续两次拿到规范化后相同的查询词时判定原地打转提前终止；每一次尝试都调用了 `record_gap_assessment_audit()`；复用共享fixture的"`"1"`解析失败"副作用验证LLM判断失败时立即停止；第一次即足够时不触发任何重试 |
| 集成 | 重试耗尽后正确回落到既有的 `_handle_not_found_branch()` 强制保留分支 |

**运行方式**：
```bash
pytest tests/test_regression.py::TestReflectGapDrivenRetry -v
```

### 6.9 `node_compare.py`：跨市场优先级排序框架 + 结构性冲突探测

**范围说明**：下方"四个打分子函数 + 加权归一化"这组测试针对的是
`src/utils/priority_scoring.py`（唯一权威实现），不是 `node_compare.py`
私有逻辑——`node_plan.py`（单市场，见6.7节 `TestNodePlanPriorityScoring`）
与本节 `compute_priority_ranking()`（跨市场）都是这套公式的调用方。放在
本节而不是6.7节，是因为这套打分逻辑最初是为跨市场对比设计的，`node_plan`
是后来的复用方；6.7节的 `TestNodePlanPriorityScoring` 不重复测试打分公式
本身的正确性，只测"node_plan 是否正确调用了它、排序方向对不对"。

**背景**：多市场比较场景下，`node_compare.py` 承担两件事——① 把各市场分支产出的法规条目按优先级（强制性强弱、生效紧迫度、市场层级、销售场景相关度四个维度加权）统一排序；② 探测同一 `regulation_id` 在不同市场分支里状态不一致的结构性冲突，并在存在冲突时调用LLM生成一段面向用户的警示文案。

**测试数据策略：不复用 `markets_test.yaml`，直接 mock `config_loader.get_regulation_meta()`/`load_market_config()`**。`node_compare.py` 不拥有YAML解析逻辑，只是这两个函数的调用方——`compute_priority_ranking()`/`detect_structural_conflicts()` 要测的是"给定 `regulation_meta` 之后，加权公式/冲突判定对不对"，与法规元数据从哪来无关。直接 mock 这两个函数使断言更聚焦。

**四个打分子函数 + 加权归一化（纯函数）**：

**2026-07 迁移说明**：`_mandatory_strength_score()`/`_effective_urgency_score()`/
`_market_tier_score()`/`_sales_context_score()`/`_weighted_score()` 已从
`node_compare.py` 迁移至 `src/utils/priority_scoring.py`（改为该模块的公开权威
实现）——原因是 `node_plan.py` 移除 `ENABLE_PLAN_LLM_ANALYSIS` 开关对应的 LLM
优先级排序调用后，改用同一套确定性公式做单市场展示层的"哪条法规更该优先
处理"打分，与 `node_compare.py` 的跨市场对比排序不应各自维护一份、迟早漂移。
这与 `_parse_json_output()` 迁移至 `src/utils/llm_json.py`（见6.10节）是同一
类重构：两处调用方共用一段逻辑，抽成共享模块后一并改为 import 复用，行为
不变。测试对象相应改为 `priority_scoring_mod.<函数名>`，不再通过
`node_compare_mod` 间接测——`node_compare.py` 现在只是这几个函数的调用方
之一（通过 `from src.utils.priority_scoring import ...` 把名字带入自己的
命名空间，`node_compare_mod._mandatory_strength_score` 等旧写法仍然可访问，
但不应继续由它的测试文件承担这几个纯函数本身的正确性责任）。

| 测试类 | 覆盖目标 |
|---|---|
| `TestPriorityScoringDimensions` | `priority_scoring_mod._mandatory_strength_score`（已知/未知status→默认50）、`_effective_urgency_score`（已生效/90天内/180天内/365天内/更远/无日期/非法日期字符串→中性50，用相对当前时间的偏移量构造日期）、`_market_tier_score`（1/2/3/未知→默认60）、`_sales_context_score`（都缺失→`None`而非0——0分会被下游误当成"低优先级"这个有实际意义的分数处理） |
| `TestWeightedScoreNormalization` | `priority_scoring_mod._weighted_score()`：全维度都有值时按 `PRIORITY_WEIGHTS` 加权；`sales_context=None` 时权重按比例归一化到其余三维；全部维度都是 `None` → 中性兜底50 |

**`compute_priority_ranking()` 端到端（`TestComputePriorityRanking`）——含两处调用现场发现的 debug 修复回归锁**：

| 测试方法 | 验证内容 |
|---|---|
| `test_forced_retain_excluded` | **回归锁定debug修复1**：`is_forced_retain=True` 条目的 `status` 恒为 `attention`，单靠 `status in (normal, attention)` 拦不住这类条目混入排序表，必须显式排除 |
| `test_missing_regulation_id_excluded` | **回归锁定debug修复2**：无 `regulation_id` 的检索噪音不应混入排序表 |
| `test_expired_excluded` | `status==\"expired\"` 条目被排除 |
| `test_failed_market_branch_skipped` | 某市场分支 `status != \"ok\"`（如超时/失败）时被静默跳过，不因单个市场失败而抛出异常中断整体排序 |
| `test_sorted_descending_by_score` | 结果按 `priority_score` 降序排列 |

**`detect_structural_conflicts()`（`TestDetectStructuralConflicts`）**：同 `regulation_id` 跨市场 `status` 不一致时命中；一致时不命中；只出现在1个市场时不命中；无 `regulation_id` 时跳过；某市场分支失败时跳过。

**`_build_deep_dive_context()`（`TestBuildDeepDiveContext`，纯函数）**：`relevant_ids` 是"冲突条目"∪"优先级排序前5名"的并集；不在 `relevant_ids` 内的 deep_dive 条目被过滤掉；某市场无 `deep_dive_results` 字段或该市场分支失败时静默跳过；`relevant_ids` 为空时返回占位符"（无）"。

**`generate_conflict_warnings()`（`TestGenerateConflictWarnings`）**：

| 测试方法 | 验证内容 |
|---|---|
| `test_empty_conflicts_returns_empty_without_llm_call` | `conflicts=[]` 时直接返回空字符串，**且断言 `ask_regpilot` 未被调用**——不只测返回值，而是锁定"无冲突不触发LLM"这条契约本身 |
| `test_non_empty_conflicts_calls_llm_with_correct_call_tag` | `conflicts` 非空时调用 `ask_regpilot` 且 `call_tag=="compare_conflict_warning"` |
| `test_deep_dive_summary_included_in_prompt` | 传入的 `deep_dive_summary` 文本确实出现在调用参数的 `user_question` 里 |
| `test_llm_exception_returns_empty_string` | `ask_regpilot` 抛异常时捕获并返回空字符串，不向上抛出 |

**`node_compare()` 端到端集成（`TestNodeCompareIntegration`）——含调用痕迹回归锁，采用"包一层计数器"断言调用痕迹**：

用一个只做计数、不做真实逻辑的替身函数包裹被测函数，断言调用次数是否符合预期，而不只是看最终返回值——返回值空可能是函数被调用了但凑巧算出空结果，计数器为0则证明压根没走到调用这一步。

| 测试方法 | 验证内容 |
|---|---|
| `test_single_market_skips_ranking_and_conflicts` | 单市场（`market_count==1`）时，`compute_priority_ranking`/`detect_structural_conflicts` 均**未被调用**（计数器为0） |
| `test_multi_market_no_conflicts_skips_llm_call` | **回归锁定debug修复**：多市场但无冲突时，排序框架仍正常产出非空结果，但 `generate_conflict_warnings` **未被调用** |
| `test_multi_market_with_conflicts_produces_warnings` | 多市场且存在冲突时，排序、冲突列表、警示文案三者均非空 |
| `test_summary_dict_and_top_level_fields_consistent` | **回归锁定debug修复**：返回值顶层字段与 `comparison_summary` 内嵌字段必须是同一份数据（用 `is` 而非仅 `==` 断言引用一致） |

**`_stats_row()` 的 `deep_dive_results` 接入（`TestStatsRowDeepDiveIntegration`）**：`_stats_row()` 正确把 `final_state["deep_dive_results"]` 传给 `build_report_summary_stats()`：给定含条目的 `deep_dive_results` 时，返回的 `stats["deep_dive_completed_count"]` 应非零；`deep_dive_results` 缺失或为 `None` 时该计数为0，不报错。这个字段是当前 `build_report_summary_stats()` 唯一由 `deep_dive_results` 驱动的统计字段——法规适用性澄清（原HITL机制的展示层统计）已随对应机制一起整体前移到 `parse_graph` 阶段（见6.12节），不再在报告展示层产出任何计数。

**`render_comparison_report()` 轻量烟雾测试（`TestRenderComparisonReport`）**：锁定"数据层信号在展示层可见"这条项目一贯原则——`priority_rows`/`conflict_warnings` 为空时对应区块不出现，非空时对应区块出现且内容可见。

**运行方式**：
```bash
pytest tests/test_regression.py::TestNodePlanPriorityScoring -v
pytest tests/test_regression.py::TestPriorityScoringDimensions -v
pytest tests/test_regression.py::TestComputePriorityRanking -v
pytest tests/test_regression.py::TestNodeCompareIntegration -v
pytest tests/test_regression.py::TestStatsRowDeepDiveIntegration -v
```

### 6.10 `node_deep_dive.py` / `graph.py` / `orchestrator_graph.py`（纯函数部分）

**`should_deep_dive()`（纯规则，`TestShouldDeepDive`）**：无 `regulation_id` 时跳过；`is_forced_retain=True` 时跳过；`test_disputed_not_skipped_here` 锁定一条设计原则——`disputed` 状态法规不应在这一层被跳过，"要不要展示确定性结论"与"要不要跑深挖循环搜集证据"是两件独立的事，后者应无条件进入循环，disputed 法规的深挖抑制发生在 `deep_dive_one_item()` 内部；普通条目正常判定为值得深挖。

**`parse_json_output()`/`_normalize_query()`（纯函数，`TestParseJsonOutput`/`TestNormalizeQuery`）**：`_parse_json_output()` 已从 `node_deep_dive.py` 迁移至 `src/utils/llm_json.py`（改名为公开函数 `parse_json_output`）——`node_attribute_gateway.py` 的LLM答案解析同样需要这段"剥离```json围栏+json.loads"逻辑，两处各自维护一份重复实现不再可接受，抽成共享模块后两处一并改为 import 复用，行为不变。测试对象相应改为 `llm_json_mod.parse_json_output()`，不再通过 `node_deep_dive_mod` 间接测——`node_deep_dive.py` 现在只是这个共享函数的众多调用方之一，不应该继续由它的测试文件承担这个纯函数本身的正确性责任。覆盖场景：合法JSON、带 ` ```json ` 代码围栏、空字符串、非法JSON、`None` 输入均按预期返回；查询词大小写/多余空格归一化，`None` 归一化为空字符串。

**`_search_for_deep_dive()`（`TestSearchForDeepDive`）**：monkeypatch `node_deep_dive_mod.get_tavily_client`（而非 `node_reflect.get_tavily_client`——`node_deep_dive.py` 内部 `from src.nodes.node_reflect import get_tavily_client` 创建的是本模块自己的名字，patch必须对着这边才生效）。正常检索结果被正确拼接为文本；空结果返回空字符串；检索异常时捕获返回空字符串，不向上抛出。

**`deep_dive_one_item()` 单条法规完整循环（`TestDeepDiveOneItem`）**：

| 测试方法 | 验证内容 |
|---|---|
| `test_sufficient_on_first_try_stops_immediately` | 第一轮即判定 `sufficient` 时只调用1次sufficiency评估+1次结构化提取，不进入重试 |
| `test_max_retries_exhausted_returns_insufficient_capped` | 触达 `MAX_DEEP_DIVE_RETRIES` 硬上限后，结果判定为 `insufficient_capped` |
| `test_loop_detected_stops_retry` | 连续两次返回规范化后相同的 `next_query` 时判定为原地打转并立即终止 |
| `test_assessment_parse_failure_stops_immediately` | `_assess_sufficiency` 返回值无法解析为合法JSON时立即终止，不重试 |
| `test_disputed_law_suppresses_structured_extraction` | `disputed` 法规且未被 `disputed_threshold_confirmed_ids` 确认时，即便最终判定 `sufficient=True`，也不应调用 `_extract_structured_findings`，最终 `sufficiency_status` 应改判为 `disputed_suppressed`，`test_items` 字段为 `None`——本条锁定的是"disputed且未确认"这一种历史行为（`disputed_threshold_confirmed_ids` 传空集合，语义等价于该机制不存在时的行为），三态穷尽覆盖见 `TestDeepDiveIsDisputed` |

**`TestDeepDiveIsDisputed`**：对应 `deep_dive_one_item()` 内部 `is_disputed` 判断——`is_disputed = bool(regulation_meta and status=="disputed") and regulation_id not in disputed_threshold_confirmed_ids`，三态穷尽覆盖：

| 测试方法 | 验证内容 |
|---|---|
| `test_disputed_and_unconfirmed_suppresses_extraction` | disputed且未被数值阈值确认适用（`disputed_threshold_confirmed_ids` 传空集合）→ 抑制展示 |
| `test_disputed_but_confirmed_allows_normal_extraction` | disputed但已被数值阈值确认适用（`regulation_id` 在 `disputed_threshold_confirmed_ids` 集合内）→ 正常放行，`sufficiency_status=="sufficient"`，结构化提取被调用 |
| `test_non_disputed_unaffected_regardless_of_confirmed_ids` | 非disputed法规不受 `disputed_threshold_confirmed_ids` 取值影响，恒正常放行 |

**`node_deep_dive()` 主循环（`TestNodeDeepDive`）**：`status=="expired"` 或 `is_forced_retain=True` 的条目被主循环前置过滤条件完全拦下，连 `should_deep_dive()` 都不会被调用；`regulation_id` 为空的低优先级条目不写入任何占位结果；正常条目触发 `deep_dive_one_item()` 调用并将结果正确聚合进 `deep_dive_results`/`deep_dive_log`。

**`llm_audit.py` 新增函数（`TestRecordDeepDiveAudit`）——测试隔离风格与既有约定的差异说明**：这组测试改用 `monkeypatch.setattr(llm_audit, "AUDIT_DIR", tmp_path / "audit")` 隔离，与本文件里 `TestReflectGapDrivenRetry` 一类测试沿用的"真实写入 `audit/` 目录、spy包裹原函数"风格不同，原因是避免 pytest 运行污染仓库里的真实 `audit/` 目录。两种风格并存，互不冲突，不要求把既有测试也改成这个风格。字段含 `call_tag`/`round`/`sufficient`/`next_query`；`round_tag` 未显式传入时正确读取当前 `contextvar`；写入异常时函数正常返回而非向上抛出，不拖垮主流程。

**`graph.py` 结构性断言（`TestGraphTopology`）**：

- `main_graph`：编译后的节点集合包含 `deep_dive`；`reflect→deep_dive→report` 边序列正确；`build_graph(checkpointer=...)` 可接受 checkpointer 参数且不报错（本组测试仅验证参数能被接受、无checkpointer场景编译不报错；真实 checkpointer 场景下的行为不属于第五节范围声明覆盖的对象，`main_graph` 目前不含任何 `interrupt()` 调用点，不存在"续跑"这一使用场景，因此也不需要手动验证清单额外覆盖）。
- `parse_graph`：编译后的节点集合包含 `parse_input`/`clarify_market_category`/`attribute_gateway`；`clarify_market_category→parse_input` 回边存在（追问答案回灌后重新解析）；`build_parse_graph(checkpointer=...)` 同样支持可选 checkpointer 参数。

**`orchestrator_graph.py` 纯函数部分**：

`_get_pending_hitl()`/`_route_after_run_market()`/`_entry_router()`/`_route_after_parse()`/`node_collect_hitl_answers()` 等函数已随法规适用性澄清机制整体前移到 `parse_graph` 而删除——多市场编排层现在只负责"接收已澄清完毕的 `target_markets`/`product_attributes`/`disputed_threshold_judgments`，fan-out 到各市场分支子图"，不再需要在编排层内部处理任何跨市场的澄清收集/暂停逻辑。当前仍保留的纯函数只有 `build_orchestrator_run_id()`（`TestBuildOrchestratorRunId`：生成的 run_id 格式包含 `multi_` 前缀与品类 slug；`orchestrator_graph.py` 里 `from src.config_loader import get_category_slug` 创建的是本模块自己的名字，monkeypatch 需要 patch 到 `orchestrator_graph_mod`，不是 `config_loader`）。

**运行方式**：
```bash
pytest tests/test_regression.py::TestShouldDeepDive -v
pytest tests/test_regression.py::TestParseJsonOutput -v
pytest tests/test_regression.py::TestDeepDiveOneItem -v
pytest tests/test_regression.py::TestDeepDiveIsDisputed -v
pytest tests/test_regression.py::TestNodeDeepDive -v
pytest tests/test_regression.py::TestGraphTopology -v
pytest tests/test_regression.py::TestBuildOrchestratorRunId -v
```

### 6.11 `market_branch_worker.py`：子进程入口纯函数部分

**范围边界（呼应第五节）**：`run_single_market()` 本身不在本节覆盖范围——排除理由见第五节，这里不重复展开，改用第五节的手动验证清单覆盖。本节只覆盖其内部调用、但可脱离子进程独立验证的纯函数——`_finalize_market_result()`。

**`_finalize_market_result()`（`TestFinalizeMarketResult`）**：指标收集（`collect_run_metrics()`）+ 报告/快照文件落盘，返回 `{"market_code":..., "status": "ok", "final_state": {...}}`。测试直接构造 `tmp_path` 作为 `run_dir`、任意字典作为 `final_state` 传参调用，不需要真实子进程。

| 测试方法 | 验证内容 |
|---|---|
| `test_success_writes_report_and_snapshot_returns_ok_status` | 正常场景下 `report.md`/`state_snapshot.json` 正确落盘，返回值符合预期结构 |
| `test_metrics_collection_failure_does_not_propagate` | `collect_run_metrics()` 抛异常时被内部 try/except 捕获，不向上抛出，报告文件仍正常落盘、函数仍返回 `status: "ok"` |
| `test_file_write_failure_does_not_propagate_still_returns_ok` | `final_state` 缺少 `final_report` 键导致文件写入阶段抛 `KeyError` 时，同样被内部 try/except 捕获，不阻断函数返回 |

**运行方式**：
```bash
pytest tests/test_regression.py::TestFinalizeMarketResult -v
```

### 6.12 `parse_graph` 内部：disputed_threshold 结构化阈值判断全链路

**背景**：法规适用性存在"依赖某个连续数值变量"这类情况（如 LVD_2014_35 是否适用取决于充电宝工作电压是否达到75V阈值），原先这类判断完全依赖 relevance 打分环节的语义猜测。现在改为结构化三态判断：给定用户在解析阶段提供的属性数值，`evaluate_disputed_threshold()` 直接算出 `applies`/`not_applies`/`unconfirmed` 三态之一；`unconfirmed` 时由 `node_attribute_gateway.py` 在市场分支 fan-out **之前**主动向用户追问，问出结果或达到追问上限/用户明确拒答后才放行进入检索环节——法规适用性的确定性判断被前移到了"生成检索计划之前"，而不是"跑完检索、靠一段短 snippet 判断相关性"这个更晚、更不可靠的环节。

覆盖范围：`config_loader.evaluate_disputed_threshold()`（纯函数）→ `node_attribute_gateway.py`（parse_graph内部澄清网关）→ `node_clarify_market_category.py`（市场/品类轻量中断节点，与属性澄清网关共用同一套 `interrupt()` 机制但职责不同）→ `graph.py` 两条条件边（`_route_after_parse_input()` / `_route_after_attribute_gateway()`）→ `validate_config.py` 检查5/6（见6.6节）→ `disputed_threshold_overridden` 标记在审计链路上的透传（`record_relevance_audit()`/`record_gap_assessment_audit()`）→ `record_parse_input_audit()` 自身字段结构。`node_plan.py` 的二次过滤见 6.7 节 `TestNodePlanDisputedThresholdFilter`；`node_deep_dive.py` 的 `is_disputed` 三态见 6.10 节 `TestDeepDiveIsDisputed`——两处按"就近原则"放在各自节点既有测试旁边，不塞进本节重复。

**`TestEvaluateDisputedThreshold`**：`evaluate_disputed_threshold(disputed_threshold: dict, product_attributes: dict) -> tuple[str, dict]` 是纯函数，直接吃字典参数，不读任何 yaml 文件。覆盖：用户值落在每个分段区间时正确返回对应 `outcome`（`applies`/`not_applies`）；边界值精确落在分段线上时的判断（含边界归属方向）；`product_attributes` 里缺少该属性对应值时返回 `unconfirmed`；属性值存在但类型非数值（如字符串）时同样返回 `unconfirmed`，不抛异常。

**`TestValidateConfigDisputedThreshold`**：对应 `validate_config.py` 检查5/6。用 `tmp_path` 构造最小化yaml，monkeypatch `validate_config` 模块自身绑定的 `CONFIG_PATH`——该模块用 `from src.config_loader import CONFIG_PATH` 直接导入了一份独立绑定，patch `config_loader.CONFIG_PATH` 对它不生效（与 `llm_audit.py` 阈值常量副本同一类问题，是刻意接受的架构代价）。

| 测试方法 | 验证内容 |
|---|---|
| `test_unregistered_attribute_is_hard_error` | 引用未在 `PRODUCT_ATTRIBUTE_SCHEMA` 注册的属性名 → 硬错误 |
| `test_registered_but_not_numeric_type_is_hard_error` | 引用的属性已注册但类型非 `numeric`（如 `boolean`）→ 硬错误 |
| `test_boundaries_segments_length_mismatch_is_hard_error` | `boundaries` 长度与 `segments` 长度减一不匹配 → 硬错误 |
| `test_well_formed_disputed_threshold_produces_no_issues` | 格式良好的配置不产生任何issue |

**`TestNodeAttributeGateway`**：对应 `node_attribute_gateway.py`——disputed_threshold三态判断在 `parse_graph` 内部的前置澄清流程编排。除"批次切分"一条外，均使用生产 `markets.yaml` 里唯一的真实 disputed_threshold 用例（EU市场的 `LVD_2014_35`，`attribute=voltage_v`，阈值75），不额外构造测试yaml——`node_attribute_gateway.py` 本身只通过 `config_loader.load_market_config()`/`get_disputed_threshold_regulations()` 间接读取市场配置，用真实数据更贴近实际运行路径。所有不该触发 `interrupt()` 的场景，用 `_no_interrupt_guard()`（把 `langgraph.types.interrupt` 打桩成一遇调用就 `AssertionError` 的哨兵）显式断言未调用，而不只是看返回值——这是延伸原则一在本节点的直接应用。

| 测试方法 | 验证内容 |
|---|---|
| `test_no_candidates_in_target_markets_returns_empty_judgments` | 目标市场没有任何 disputed_threshold 法规时，直接返回空判断集合，不调用 `interrupt()` |
| `test_known_value_applies_confirmed_without_interrupt` | 用户已提供的属性值落在"适用"分段时，直接判定 `applies`，不追问 |
| `test_known_value_not_applies_excluded_without_interrupt` | 落在"不适用"分段时，直接判定 `not_applies`，不追问 |
| `test_opted_out_attribute_skips_pending_lands_unconfirmed` | 该属性已在 `opted_out_attributes` 里（此前明确拒答过）时，直接落 `unconfirmed`，`source` 字段为 `None`（不落到任何默认字符串），不再重复追问 |
| `test_unconfirmed_not_opted_out_triggers_interrupt_and_accumulates_answer` | 未确认且未拒答时，正确打包 `interrupt()` payload（`stage`/`round`/`questions` 结构）；`interrupt()` 返回的用户回答被拼接进 `raw_user_input`；`attribute_clarification_round` 自增；本轮已算出的 `disputed_threshold_judgments` 不回写 State（需要新一轮解析后重新计算即可，不需要提前持久化半成品判断） |
| `test_round_limit_reached_forces_unconfirmed_without_interrupt` | 达到 `MAX_ATTRIBUTE_CLARIFICATION_ROUNDS` 上限时强制落 `unconfirmed`，不再追问 |
| `test_batch_and_overflow_split_when_pending_exceeds_max_per_batch` | 候选数超过 `MAX_ATTRIBUTE_QUESTIONS_PER_BATCH` 时正确切分批次——这条对 `_collect_candidates()` 直接打桩注入25个虚构候选，与生产配置能否凑出这么多 `disputed_threshold` 条目解耦 |

**`TestNodeClarifyMarketCategory`**：对应 `node_clarify_market_category.py`——轻量中断节点，只做"拼接用户下一轮原话到 `raw_user_input` + `clarification_round` 自增"，不做任何解析。覆盖：`interrupt()` payload 正确携带 `clarification_reasons`；`clarification_reasons` 缺失时默认为空列表；`clarification_round` 从已有值正确递增。

**`TestRouteAfterParseInput`**：对应 `graph._route_after_parse_input()` 三分支条件边——解析成功路由到 `attribute_gateway`；解析失败且追问轮数未超限路由到 `clarify_market_category`；解析失败且已达轮数上限路由到 `END`；`clarification_round` 缺省时按0处理，不误判为已超限。

**`TestRouteAfterAttributeGateway`**：对应 `graph._route_after_attribute_gateway()` 二分支条件边——存在待处理的 `pending_attribute_questions` 时路由回 `parse_input`（重新解析用户追问答案）；为 `None` 或空列表时路由到 `END`（空列表在Python里是falsy，与 `None` 行为一致，不应被误判为"有待澄清"）。

**`TestDisputedThresholdOverriddenAudit`**：对应 `disputed_threshold_overridden` 标记在审计链路上的透传——`score_relevance()` → `record_relevance_audit()`（`node_validate.py`调用点），`reflect_item_with_gap_retry()` → `record_gap_assessment_audit()`（`node_reflect.py`调用点）。只测"标记有没有被正确透传"，不重复测 `should_audit()` 自身的采样判断（已由既有测试覆盖）。

| 测试方法 | 验证内容 |
|---|---|
| `test_score_relevance_passes_flag_through_to_record_relevance_audit` | 强制 `should_audit()` 必定触发，隔离"是否被采样"这个独立判断，验证一旦触发，`disputed_threshold_overridden=True` 被原样传给 `record_relevance_audit()` |
| `test_score_relevance_default_flag_is_false` | 不传该参数时默认为 `False` |
| `test_gap_assessment_audit_flag_true_when_regulation_id_confirmed` | `regulation_id` 在 `disputed_threshold_confirmed_ids` 集合内时，gap-driven重试路径上产出的审计记录同样带 `disputed_threshold_overridden=True` |
| `test_gap_assessment_audit_flag_false_when_regulation_id_not_confirmed` | 不在集合内时为 `False` |

**`TestRecordParseInputAudit`**：对应 `llm_audit.record_parse_input_audit()`——`node_parse_input()` 的唯一审计入口，用 `outcome` 字段区分两种不同shape的 `parsed_summary`，不拆成两个函数（延伸原则二的应用）。本类只单测该函数自身的字段结构与写入行为，不测 `node_parse_input.py` 三处调用点各自应该传入哪个 `trigger_reason`——那部分是该节点自身解析分支的正确性问题，由 6.5 节 `test_node_parse_input.py` 的集成测试覆盖，不在本文件重复。

| 测试方法 | 验证内容 |
|---|---|
| `test_resolved_outcome_writes_full_parsed_summary_shape` | `outcome="resolved"` 时写入完整字段集合（`target_markets`/`product_category`/`mentioned_attributes`等）；`regulation_id` 恒为 `None`（本记录不以单条法规为中心） |
| `test_needs_clarification_outcome_writes_alternate_shape` | `outcome="needs_clarification"` 时字段集合完全不同（`missing`/`reasons`等），不与成功场景的字段混合/拍平 |
| `test_attribute_clarification_round_field_present` | `attribute_clarification_round` 参数正确写入记录 |
| `test_round_tag_defaults_to_current_contextvar` | `round_tag` 未显式传入时读取当前 `contextvar` |
| `test_write_failure_does_not_raise` | 写入异常（如磁盘故障）时函数正常返回而非向上抛出，与 `record_relevance_audit()`/`record_deep_dive_audit()` 同一原则 |

**运行方式**：
```bash
pytest tests/test_regression.py::TestEvaluateDisputedThreshold -v
pytest tests/test_regression.py::TestValidateConfigDisputedThreshold -v
pytest tests/test_regression.py::TestNodeAttributeGateway -v
pytest tests/test_regression.py::TestNodeClarifyMarketCategory -v
pytest tests/test_regression.py::TestRouteAfterParseInput -v
pytest tests/test_regression.py::TestRouteAfterAttributeGateway -v
pytest tests/test_regression.py::TestDisputedThresholdOverriddenAudit -v
pytest tests/test_regression.py::TestRecordParseInputAudit -v
```

### 6.13 实现细节备注（供后续维护者参考，跨6.x节通用）

以下内容与各节测试设计逻辑无直接关系，属于当前实现中需要留意的技术细节，集中记录于此避免重复排查。

**模块导入方式**：`src/nodes/__init__.py` 里为了给 `graph.py` 提供函数级导入，写了类似 `from .node_validate import node_validate` 的语句——这会把 `src.nodes` 包对象上对应属性从"子模块引用"重新绑定成"函数引用"。因此 `import src.nodes.node_validate as node_validate` 这类写法（`import a.b.c as x` 底层走属性链）会拿到函数而不是模块，导致 `node_validate.ask_regpilot` 等属性访问报 `AttributeError`。测试文件中统一改用 `importlib.import_module("src.nodes.xxx")` 直接从 `sys.modules` 按路径取真实子模块，绕开属性链。`src.utils.dedupe`/`src.utils.llm_json` 独立成模块后不受此问题影响（不在 `src/nodes/__init__.py` 的导入链上），可直接 `import` 或用 `importlib.import_module`，两种写法等价。

**`reflect_one_item()`/`reflect_item_with_gap_retry()` 的依赖以参数传入，不是模块级函数**：与 `get_tavily_client()`（模块级函数，需要 monkeypatch 才能替换）不同，这两个函数的 Tavily client 是显式参数传入的。针对这类函数写测试时，直接构造一个假 client 实例传参即可，不需要 monkeypatch 任何模块属性；`item` 参数类型是 `RegulationItem`（需要 `make_regulation_item()` 构造，且必须显式传 `authority`），不是 `RawRegulationItem`，两者不要混用同一个工厂函数构造测试数据。

**`config_loader` 模块级函数在不同节点里是"各自的本地名字"**：`node_compare.py`/`node_deep_dive.py`/`orchestrator_graph.py`/`validate_config.py` 均以 `from src.config_loader import xxx` 或 `import src.config_loader as config_loader` 的方式引入依赖，monkeypatch 时需要 patch 到**调用方模块自己的命名空间**，而不是 `config_loader` 原始模块——例如 `orchestrator_graph.py` 里 `from src.config_loader import get_category_slug` 创建的是 `orchestrator_graph` 模块自己的名字，`monkeypatch.setattr(orchestrator_graph_mod, "get_category_slug", ...)` 才生效，patch `config_loader.get_category_slug` 对该调用点不生效。这与"`node_deep_dive.py` 要 patch 自己的 `get_tavily_client` 而非 `node_reflect.get_tavily_client`"是同一类坑，凡是"引入方式为具名 `from X import Y`"的依赖都要留意 patch 目标。

**`interrupt()` 的 monkeypatch 目标是字符串路径 `"langgraph.types.interrupt"`**：`node_attribute_gateway.py`/`node_clarify_market_category.py` 内部用的都是局部 `from langgraph.types import interrupt`（函数体内导入），这种写法在函数调用时才动态查找 `langgraph.types` 模块当前的 `interrupt` 属性，因此 `monkeypatch.setattr("langgraph.types.interrupt", ...)` 这种字符串路径patch方式即可生效，不需要（也不能）patch 到调用方模块自己的命名空间——这与上一条"config_loader类依赖要patch到调用方模块"的结论恰好相反，区别在于依赖的引入方式是"模块顶部具名导入"还是"函数体内局部导入"，写测试前需要先看清楚具体是哪一种。

### 6.14 `test_llm_judgment_quality.py` / `eval_llm_judgment.py`：LLM决策质量门禁测试（轨道C配套）

**范围声明**：本节只覆盖测试脚本本身的代码逻辑（分组是否正确、门禁断言是否生效），
不重复轨道C的埋点架构、采样策略、字段格式定义——那部分权威在《RegPilot_LLM决策
审计_技术文档_v2》，本节只引用其结论，不重新论证。

**背景（已修复的两处真实问题，完整记录见《RegPilot_LLM决策审计_技术文档_v2》§十一1/3）**：

1. `label_audit.py::_print_record()` 此前对 `deep_dive_sufficiency` 线记录
   （字段是 `sufficient`/`next_query`/`reasoning`，与relevance系的
   `name`/`snippet`/`llm_parsed_score` 完全不同）会直接 `KeyError`，deep_dive
   线记录事实上无法被标注。已新增 `_print_deep_dive_record()` 专属展示函数修复。
2. `eval_llm_judgment.py` 此前按 `trigger_reason ∈ DERIVED_TRIGGER_REASONS`
   分组，`reflect_gap_assessment`/`deep_dive_sufficiency` 两线的
   `trigger_reason` 取值不在这个集合内，被误并入 `llm_judgment_accuracy_pct`
   （relevance系"LLM决策准不准"），污染了这个指标的含义。已改为按 `call_tag`
   分组（`RELEVANCE_LLM_CALL_TAGS`/`DERIVED_CALL_TAGS`/`GAP_ASSESSMENT_CALL_TAG`
   /`DEEP_DIVE_CALL_TAG`/`PARSE_INPUT_CALL_TAG` 五组穷尽），并新增
   `unclassified_labeled` 兜底计数——任何不落入这五组的 call_tag 会被单独
   统计，`main()` 打印警告，防止未来新增第五条审计线时再次静默漏分组。

**新增测试覆盖（`tests/test_llm_judgment_quality.py`）**：

| 测试类 | 覆盖目标 | 对应 `eval_llm_judgment()` 返回字段 |
|---|---|---|
| `TestLLMJudgmentQuality`（既有，relevance系） | `llm_judgment_accuracy_pct` 不低于 `BASELINE_ACCURACY` | `llm_call_labeled` / `llm_judgment_accuracy_pct` |
| `TestGapAssessmentJudgmentQuality`（新增） | `gap_assessment_agreement_pct` 不低于 `BASELINE_GAP_ASSESSMENT_ACCURACY` | `gap_assessment_labeled` / `gap_assessment_agreement_pct` |
| `TestDeepDiveJudgmentQuality`（新增） | `deep_dive_agreement_pct` 不低于 `BASELINE_DEEP_DIVE_ACCURACY` | `deep_dive_labeled` / `deep_dive_agreement_pct` |
| `TestParseExtractionQuality`（新增） | `parse_extraction_accuracy_pct` 不低于 `BASELINE_PARSE_EXTRACTION_ACCURACY` | `parse_extraction_labeled` / `parse_extraction_accuracy_pct` |
| `TestAuditLineClassificationCoverage`（新增，结构性哨兵，非准确率门禁） | `unclassified_labeled == 0`，不受 `MIN_CASES_THRESHOLD`/`BASELINE_*` 约束 | `unclassified_labeled` |

四个准确率门禁测试遵循与既有relevance系完全一致的双重跳过保护（样本量未达
`MIN_CASES_THRESHOLD` 跳过；对应 `BASELINE_*` 为 `None` 跳过）。各自的
`BASELINE_*` 常量当前均为占位值，等待首次真实标注数据积累后按各自数字设定，
设定方式与既有 `BASELINE_ACCURACY` 一致（先跑 `eval_llm_judgment.py` 拿真实
数字，人工核对分歧case确认数字合理后再填入，不凭空设理想值）。

`TestAuditLineClassificationCoverage` 不受样本量/基线约束的原因：它检验的是
"分组代码本身有没有漏掉审计线"，不是"判断准不准"，属于结构性正确性问题，
只要有标注数据就该立刻暴露，不应该等到样本量达标才执行。

**运行方式**：
```bash
pytest tests/test_llm_judgment_quality.py -v
```

---

## 七、当前架构依赖的字段/函数清单

本文档描述的测试/指标体系依赖以下代码结构已经存在：

1. **`node_validate.py`**：`determine_status()` 支持 `infer_expired_reason()` 推断，`score_detail` 中写入 `expired_reason` 字段；`_build_identity_context()` 按 `regulation_meta.status` 是否为 `"disputed"` 分模板渲染；`score_relevance()` 支持 fast/full 双档路由与 `disputed_threshold_overridden` 参数（透传给 `record_relevance_audit()`，默认 `False`）。
2. **`node_reflect.py`**：`_assess_gap()`/`_build_gap_driven_query()`/`_is_result_sufficient()`/`reflect_item_with_gap_retry()` 已实现，后者支持 `disputed_threshold_confirmed_ids` 参数；`_GAP_TYPE_QUERY_MODIFIERS`/`GAP_ASSESSMENT_PROMPT_TEMPLATE` 模块级常量存在；既有 `_handle_not_found_branch()` 强制保留兜底分支未受影响。
3. **`node_compare.py`**：`_mandatory_strength_score()`/`_effective_urgency_score()`/`_market_tier_score()`/`_sales_context_score()`/`_weighted_score()`/`compute_priority_ranking()`/`detect_structural_conflicts()`/`_build_deep_dive_context()`/`generate_conflict_warnings()`/`node_compare()`/`_stats_row()`/`render_comparison_report()` 均已实现；`PRIORITY_WEIGHTS` 模块级常量存在；`_COMPARE_FIELDS` 只包含仍然存在的统计字段（`deep_dive_completed_count`，不含已删除的字段）；`node_compare()` 返回值顶层字段与 `comparison_summary` 内嵌字段共享同一份数据引用。
4. **`node_deep_dive.py`**：`should_deep_dive()`/`_normalize_query()`/`_search_for_deep_dive()`/`deep_dive_one_item()`/`node_deep_dive()` 均已实现；`MAX_DEEP_DIVE_RETRIES` 模块级常量存在；`get_tavily_client` 为本模块自有的具名引用；JSON解析改为从 `src/utils/llm_json.py` 导入 `parse_json_output()`；`deep_dive_one_item()` 接受 `disputed_threshold_confirmed_ids` 参数，`is_disputed` 判断为 `bool(regulation_meta and status=="disputed") and regulation_id not in disputed_threshold_confirmed_ids`。
5. **`src/utils/llm_json.py`**：独立模块，`parse_json_output()` 公开函数，容错解析（剥离```json围栏+json.loads），解析失败返回 `None`；`node_deep_dive.py`/`node_attribute_gateway.py` 均从此模块导入，不再各自维护重复实现。
6. **`config_loader.py`**：`evaluate_disputed_threshold(disputed_threshold, product_attributes)` 纯函数，返回 `(outcome, judgment_dict)`，`outcome ∈ {"applies", "not_applies", "unconfirmed"}`；`get_disputed_threshold_regulations(market_config)` 纯函数，从 `market_config["regulations"]` 中筛出配置了 `disputed_threshold` 的条目。
7. **`node_plan.py`**：新增 disputed_threshold 二次过滤，`plan_metadata` 含 `disputed_threshold_excluded_regulations`/`disputed_threshold_confirmed_regulations` 两个新列表。
8. **`node_attribute_gateway.py`**：独立文件，`node_attribute_gateway()` 实现产品属性前置澄清；`MAX_ATTRIBUTE_CLARIFICATION_ROUNDS`/`MAX_ATTRIBUTE_QUESTIONS_PER_BATCH` 模块级常量存在；已知值直接判定不追问、`opted_out_attributes` 命中时跳过不追问且 `source` 字段为 `None`、未确认且未拒答时打包 `interrupt()` 一次性问出（携带 `stage`/`round`/`questions`）、达轮数上限强制收尾、候选超过单批上限时切分批次的逻辑均已实现；`interrupt` 为函数体内局部导入（`from langgraph.types import interrupt`）。
9. **`node_clarify_market_category.py`**：独立文件，`node_clarify_market_category()` 实现市场/品类轻量中断节点，只做原话拼接+轮次自增，不做解析；同样使用函数体内局部导入的 `interrupt`。
10. **`graph.py`**：`main_graph` 编译后包含 `deep_dive` 节点，边序列含 `reflect→deep_dive→report`，不含任何 `interrupt()` 调用点；`parse_graph` 编译后包含 `parse_input`/`clarify_market_category`/`attribute_gateway` 三个节点，`clarify_market_category→parse_input` 回边存在；`_route_after_parse_input()`/`_route_after_attribute_gateway()` 两条条件边函数已实现；`build_graph()`/`build_parse_graph()` 均支持可选 `checkpointer` 参数。
11. **`orchestrator_graph.py`**：`build_orchestrator_run_id()` 纯函数已实现且可独立测试；不再包含任何跨市场澄清收集/暂停相关的路由函数（该职责已整体前移到 `parse_graph`）。
12. **`market_branch_worker.py`**：`_finalize_market_result()` 纯函数已实现，可脱离 `run_single_market()` 子进程入口独立测试；`run_single_market()` 不再包含任何 `interrupt()` 相关的暂停/续跑逻辑，`resume_single_market()` 已不存在。
13. **`llm_audit.py`**：在既有 `should_audit()`/`should_audit_confidence()`/`record_relevance_audit()` 基础上，新增 `record_gap_assessment_audit()`/`record_deep_dive_audit()`/`record_parse_input_audit()`；`record_relevance_audit()`/`record_gap_assessment_audit()` 均支持 `disputed_threshold_overridden` 参数（默认 `False`）；均支持 `round_tag` 未传入时读取当前 `contextvar`；内部容错（写入异常不向上抛出）。
14. **`report_summary_utils.py`**：`build_report_summary_stats()` 支持可选 `deep_dive_results` 参数（默认 `None`），返回字典含 `deep_dive_completed_count` 字段，法规适用性澄清相关的展示层统计字段已随对应机制前移到 `parse_graph` 而不再产出。
15. **`node_parse_input.py` / `state.py`**：LLM 响应 schema 支持 `market_codes: list[str]`；`mentioned_attributes` 支持数值型（`numeric`）属性抽取（显式排除 `bool`）；新增 `attribute_clarification_status` 字段解析；`RegPilotState` 含 `target_markets`/`target_market`（单市场向后兼容便利字段）/`product_attributes`/`sales_mode`/`sales_scale`/`pending_attribute_questions`/`attribute_clarification_round`/`opted_out_attributes`/`disputed_threshold_judgments`/`parse_llm_exception_count` 等字段。
16. **`metrics_collector.py`**：`collect_run_metrics()` 已实现；`record_parse_outcome()` 已实现，`METRICS_DIR`/`PARSE_SUCCESS_DIR`/`PARSE_FAILURE_DIR` 三个模块级常量存在，后两者是导入时基于 `METRICS_DIR` 求值一次的独立 `Path` 对象。
17. **去重逻辑独立模块化**：`dedupe_by_identity()` 及其辅助函数位于 `src/utils/dedupe.py`，唯一调用方是 `node_reflect.py`；`node_identify.py` 不再拥有这组函数。
18. **`markets.yaml`**：部分法规条目（如 `LVD_2014_35`）标注 `status: disputed` 及 `disputed_threshold`（`attribute`/`boundaries`/`segments` 三字段），供 `get_regulation_meta()`/`evaluate_disputed_threshold()`/`get_disputed_threshold_regulations()` 读取；`PRODUCT_ATTRIBUTE_SCHEMA` 存在，`voltage_v` 为当前唯一 `status=active, type=numeric` 的属性。
19. **`scripts/validate_config.py`**：依赖 `config_loader.CONFIG_PATH`/`CATEGORY_REGISTRY`/`get_known_url_anchors()` 三者存在；新增检查5/6对应 `disputed_threshold` 的属性注册与类型校验、`boundaries`/`segments` 长度一致性校验；`test_regression.py::TestConfigIntegrity` 依赖该脚本可被正常导入。
20. **`tests/fixtures/markets_test.yaml`**：`node_plan`/`node_retrieve` 相关测试类（6.7节）的唯一数据源，字段结构需与生产 `markets.yaml` 保持同构。

若上述任一项缺失：`metrics_collector.py` 中 `noise_filter_breakdown` 会将全部 expired 条目归为 `"untagged"`，`report_truncated` 恒为 `None`；`test_node_parse_input.py` 全部用例会在 import 阶段直接报错；引用 `src.utils.dedupe`/`src.utils.llm_json` 的测试类会因模块不存在而在 import 阶段报错；`test_regression.py::TestConfigIntegrity` 会因导入失败而导致整个文件无法收集（collection error）；`test_llm_judgment_quality.py` 会在数据文件不存在时优雅 `pytest.skip`（不属于上述报错情形，是设计好的降级路径）；`markets_test.yaml` 缺失或结构不同构时，对应测试类会在断言阶段失败（不是import阶段），报错信息会指向具体的 `KeyError`/断言不等，而非无法收集；`node_attribute_gateway.py`/`node_clarify_market_category.py` 若从 `src/nodes/__init__.py` 的导入链上缺失，对应全部测试类会在 import 阶段直接报错，与 `test_node_parse_input.py` 的失败模式一致。

---

## 八、终端命令速查表

```bash
# 1. 录制一组市场×品类的检索 fixture
python scripts/record_fixture.py --market EU --category 充电宝 --out-name eu_powerbank

# 2. 跑全部回归测试（详细模式）
pytest tests/ -v

# 只跑某个测试类（核心业务规则部分）
pytest tests/test_regression.py::TestHardRuleInvariants -v
pytest tests/test_regression.py::TestAnchorSourceBypassesLLM -v
pytest tests/test_regression.py::TestPageChromeDetection -v
pytest tests/test_regression.py::TestScoreRelevanceFastFullRouting -v
pytest tests/test_regression.py::TestConfigIntegrity -v

# 只跑输入解析节点的测试（不依赖fixture，独立运行）
pytest tests/test_node_parse_input.py -v

# 只跑 metrics_collector.py 的测试（不依赖fixture/LLM，独立运行）
pytest tests/test_metrics_collector.py -v

# 只跑检索与规划节点的测试（依赖 tests/fixtures/markets_test.yaml，不依赖真实网络/LLM）
pytest tests/test_regression.py::TestRegulationQueryCoverage -v
pytest tests/test_regression.py::TestKeywordRegulationMap -v
pytest tests/test_regression.py::TestNodePlanPriorityScoring -v
pytest tests/test_regression.py::TestNodePlanDisputedThresholdFilter -v
pytest tests/test_regression.py::TestTitleCleaning -v
pytest tests/test_regression.py::TestTitlePrefilter -v
pytest tests/test_regression.py::TestPurchasableStandardConfig -v
pytest tests/test_regression.py::TestSourceTagEligibility -v
pytest tests/test_regression.py::TestDualTrackRetrieval -v
pytest tests/test_regression.py::TestFilterRegulationsByAttributes -v
pytest tests/test_regression.py::TestResolveProductAttributes -v
pytest tests/test_regression.py::TestExtractRegulationNumber -v

# 只跑 Reporting 统计相关测试
pytest tests/test_regression.py::TestReflectLogAndSummaryStatsForTitleDedup -v
pytest tests/test_regression.py::TestFunnelConsistency -v
pytest tests/test_regression.py::TestReportIntegrity -v

# 只跑 gap-driven 重试测试
pytest tests/test_regression.py::TestReflectGapDrivenRetry -v

# 只跑 node_compare 排序+冲突探测测试
pytest tests/test_regression.py::TestPriorityScoringDimensions -v
pytest tests/test_regression.py::TestWeightedScoreNormalization -v
pytest tests/test_regression.py::TestComputePriorityRanking -v
pytest tests/test_regression.py::TestDetectStructuralConflicts -v
pytest tests/test_regression.py::TestBuildDeepDiveContext -v
pytest tests/test_regression.py::TestGenerateConflictWarnings -v
pytest tests/test_regression.py::TestNodeCompareIntegration -v
pytest tests/test_regression.py::TestStatsRowDeepDiveIntegration -v
pytest tests/test_regression.py::TestRenderComparisonReport -v

# 只跑 deep_dive/graph拓扑/orchestrator纯函数测试
pytest tests/test_regression.py::TestShouldDeepDive -v
pytest tests/test_regression.py::TestParseJsonOutput -v
pytest tests/test_regression.py::TestNormalizeQuery -v
pytest tests/test_regression.py::TestSearchForDeepDive -v
pytest tests/test_regression.py::TestDeepDiveOneItem -v
pytest tests/test_regression.py::TestDeepDiveIsDisputed -v
pytest tests/test_regression.py::TestNodeDeepDive -v
pytest tests/test_regression.py::TestRecordDeepDiveAudit -v
pytest tests/test_regression.py::TestGraphTopology -v
pytest tests/test_regression.py::TestBuildOrchestratorRunId -v

# 只跑 market_branch_worker.py 子进程入口纯函数测试
pytest tests/test_regression.py::TestFinalizeMarketResult -v

# 只跑 parse_graph / disputed_threshold 全链路测试
pytest tests/test_regression.py::TestEvaluateDisputedThreshold -v
pytest tests/test_regression.py::TestValidateConfigDisputedThreshold -v
pytest tests/test_regression.py::TestNodeAttributeGateway -v
pytest tests/test_regression.py::TestNodeClarifyMarketCategory -v
pytest tests/test_regression.py::TestRouteAfterParseInput -v
pytest tests/test_regression.py::TestRouteAfterAttributeGateway -v
pytest tests/test_regression.py::TestDisputedThresholdOverriddenAudit -v
pytest tests/test_regression.py::TestRecordParseInputAudit -v

# 只跑LLM决策质量评估脚本测试
pytest tests/test_llm_judgment_quality.py -v

# 单独跑配置完整性校验（不经过pytest，开发期快速自查/CI）
python scripts/validate_config.py

# 3. 接入 collect_run_metrics() 后，跑一次完整pipeline产生 metrics/*.json
python main.py

# 4. 汇总所有已产生的指标（含Parse阶段质量汇总）
python scripts/aggregate_metrics.py

# 只看某个前缀（如某市场+品类组合）的汇总
python scripts/aggregate_metrics.py --prefix eu_powerbank
```

---

## 九、已知边界与待办事项

1. **待积累数据**：`aggregate_metrics.py` 累计运行足够次数后，观察 `identity_match_rate_pct` 的真实波动范围，判断当前掌握的数字是否具有代表性；`parse_input_success/`/`parse_input_failures/` 同样需要积累足够次数才能判断彻底失败率/平均追问轮数是否稳定。
2. **fixture 覆盖不足**：仅有 EU 市场的 fixture，需补充至少一组非EU市场，验证 `core_regulation_coverage_pct` 在跨市场场景下是否依然稳定在100%附近。
3. **LLM决策审计（轨道C）已知局限**（详见《RegPilot_LLM决策审计_技术文档_v2》）：`eval/labeled_cases.jsonl` 尚未积累到 `MIN_CASES_THRESHOLD`（10条）以上，`test_llm_judgment_quality.py` 四条线（relevance/gap诊断/deep_dive充分性/parse_input抽取）的准确率门禁测试均会自动跳过；四条线各自的 `BASELINE_*` 常量均尚未设定；当前为单人标注，标注一致性未做结构化约束。
4. **`disputed_threshold` 判断维度当前仅覆盖 `voltage_v` 一个属性**：生产配置中只有 `LVD_2014_35` 一条法规配置了 `disputed_threshold`，是否需要扩展到其他数值型判断维度，依赖后续品类/市场扩展的实际需要再评估，当前不是测试覆盖缺口，是产品判断题。
5. **fixture 的代表性依赖录制时机**：如果录制时 Tavily 恰好返回了一批不典型的结果，fixture 会固化这种不典型性。建议同一市场/品类保留 2-3 份不同时间点录制的 fixture。
6. **完全确定性复现尚未实现**：当前 mock 只覆盖了 LLM 分类调用与二次检索客户端，若需要"每次运行数字完全一致"，需要进一步 mock `ask_regpilot` 的全部调用点并固定返回值，本版本未做到这一步。
7. **`TestPageChromeDetection` 的关键词表非通用**：`_looks_like_page_chrome()` 目前只覆盖 EUR-Lex 页面实测到的骨架特征，命中新的页面结构需要补充关键词，测试本身不会自动发现"漏检了一种新的垃圾内容形态"。
8. **`authority_level=="C"` 分支的判定逻辑目前分散在 `node_validate.py` 与 `node_reflect.py` 的多处调用点**，尚未统一收拢，属已知的、有意推迟的技术债，暂不影响当前测试覆盖的正确性。
9. **`scripts/validate_config.py` 目前只覆盖有限几类已知的跨字段依赖**，是从实际踩过的坑反推出来的，不是穷举式schema校验。
10. **`markets_test.yaml` 需要与 `markets.yaml` 的结构同步演进**：`config_loader.py` 若未来新增顶层字段或改变必填字段规则，`markets_test.yaml` 需要同步更新，暂无自动检测机制。
11. **`node_plan.py`/`node_retrieve.py`/`node_compare.py`/`node_deep_dive.py`/`node_attribute_gateway.py` 等模块的测试尚未纳入类似 `TestConfigIntegrity` 那样"改动会被日常回归自动拦下"的强制关联机制**：均只在显式指定运行或跑全量 `pytest tests/` 时才会执行，仍依赖开发者记得跑全量测试。
12. **第五节手动验证清单目前依赖人工执行与人工记录**：暂无自动化提醒机制（如"编排层代码改动后必须附验证记录"的 CI 门禁），是否需要引入这类流程约束，视团队协作规模扩大后的实际需要再评估，当前单人开发场景下优先级不高。
13. **属性追问轮数上限 `MAX_ATTRIBUTE_CLARIFICATION_ROUNDS` 达到后的降级行为（强制落 `unconfirmed`）目前只有单元测试覆盖，未有真实多轮交互场景下的完整验证**：与市场/品类追问轮数上限的降级路径性质相同，属于"逻辑本身已测通，真实交互体验有待后续实际使用中观察"的常规产品迭代节奏，不是已知缺陷。

---

## 十、实现细节备注

见6.13节，已并入文件职责小节统一维护，不再单独设章节，避免与6.x节内容重复。

---