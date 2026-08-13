# RegPilot Reporting 统计体系 技术文档

版本：v2　日期：2026-08　范围：`report_summary_utils.py` / `reflect_log_utils.py` / `node_report.py`（渲染与展示层全部函数）/ `node_reflect.py`（`reflect_log`/`reflect_funnel` 写入侧）/ `node_compare.py`（`render_comparison_report()`/`_COMPARE_FIELDS`，仅渲染部分）/ `state.py`

**文档目的**：说明处理结果如何被计数、分类、汇总、渲染进单市场报告与多市场对比报告的展示层，记录每一处统计口径的权威来源与一致性保证机制。这是后续新增展示行/新增消费点时判断"该不该新写一套过滤条件"的依据，不是版本变更日志。

**与 v1 的结构差异说明**（帮助读者理解为什么文档变了，不是变更日志，只陈述当前事实）：v1 版本只覆盖"报告展示层第一/二/三部分"这一个消费场景，数据源被描述为两类（条目维度/日志维度）。本次升版后，报告展示层实际消费的数据源已扩展到四类——新增的 `plan_metadata` 直传行（属性/disputed_threshold 透明化展示）与 `regulation_list` 优先级打分展示（`render_priority_reference()`）此前从未被本文档记录；`deep_dive_completed_count` 字段已在代码里落地但 v1 未收录；`node_compare.render_comparison_report()`（多市场对比报告的整体渲染，与 `_COMPARE_FIELDS` 字段选择）经《RegPilot_编排层架构_技术文档_v1》§6 边界表明确指派给本文档，是本次升版新增的第二个消费场景（单市场报告之外）。v1 记录的"两类数据源、三处消费点、`categorize_reflect_log()`/`categorize_active_regulations()` 单一权威来源"这一核心机制未变，v2 原样保留并在此基础上扩展。

**与其他文档的边界**（本次升版新增/修订，避免读者误以为本文档覆盖了它实际不覆盖的内容；完整边界地图见 §十一）：
- `identity_protected`/`confidence_capped`/`is_forced_retain`/`source_category`/`is_anchor_source`/`merged_from`/**deep_dive展示区块**（`_render_deep_dive_block()`）等"单条目内部追加展示"的信号，权威归属《RegPilot_过滤架构_技术文档_v2》§2.5/§2.5.1。本文档只负责"跨条目的聚合口径"（分组、计数、多市场对比），不涉及单条目内部该展示哪些字段这一层——这条边界本次做了显式声明，避免与《DeepDive技术文档v1》§十的记录混淆：`deep_dive_completed_count`（**计数**，本文档权威）与深挖信息展示区块本身（**单条目展示**，过滤架构权威）是两个不同层次的事情，不要因为都叫"deep_dive相关"就误判归属。
- `plan_metadata` 里 `attribute_excluded_regulations`/`disputed_threshold_excluded_regulations`/`disputed_threshold_confirmed_regulations` 三个列表本身**如何产生**，权威归属《RegPilot_检索与规划架构_技术文档_v2》§2.4/§2.5；本文档只说明这些已经算好的列表如何被 `assemble_report()` 读取并渲染成概览表的独立展示行。
- `unmapped_user_context` 字段本身的语义边界（"纯展示字段，严禁参与任何判断逻辑"），权威归属《RegPilot_输入解析与澄清架构_技术文档_v1》§3.5；本文档只说明它如何被渲染进概览表。
- `regulation_list` 上的 `priority_score`/`priority_note` 打分公式本身，权威归属《RegPilot_检索与规划架构_技术文档_v2》§2.7（`priority_scoring.py`）；本文档只说明 `render_priority_reference()` 如何展示这批已经算好的分数，不重复打分逻辑。
- 多市场对比报告里"跨市场优先级排序"（`compute_priority_ranking()`）与"结构性冲突探测"（`detect_structural_conflicts()`）**这两块数据本身如何产生**，权威归属《RegPilot_编排层架构_技术文档_v1》§4.2/§4.3；本文档只负责 `render_comparison_report()` 这个渲染函数如何把已经算好的 `priority_rows`/`conflict_warnings`/`comparison_summary` 拼成 Markdown，不重复排序公式或冲突判定逻辑。

---

## 一、问题背景

报告的统计数字来自四类完全不同的原始数据（v1 时代只有前两类，本次升版新增后两类）：

- **条目维度**：`supplemented_regulations`（`RegulationItem` 列表），每条记录一个法规的最终状态、可信度、各类标记字段
- **日志维度**：`reflect_log`（补全节点产出的过程流水账），记录每条条目在二次搜索阶段发生了什么
- **plan_metadata 直传维度**（本次新增归类）：`node_plan.py` 产出的 `plan_metadata` 字典里若干个"已经算好的排除/确认清单"（属性排除、disputed_threshold 排除/确认），以及 `product_attributes`/`attribute_source`/`unmapped_user_context` 等 state 顶层字段，这些数据**不需要**、也**不应该**被塞进 `categorize_active_regulations()`/`categorize_reflect_log()` 的判定框架——它们描述的不是"这条法规该怎么分组"，而是"用户输入侧发生了什么、系统对属性做了哪些假设"，是完全独立的第三类问题
- **regulation_list 打分维度**（本次新增归类）：`node_plan.py` 产出的 `regulation_list`（yaml 条目 + `priority_score`/`priority_note` 打分字段），与 `RegulationItem` 不是同一张表，只是按 `regulation_id` 存在对应关系

这四类数据在报告里被**多个不同位置**同时消费：单市场报告的概览表统计数字、正文按状态分组渲染、补全说明明细、属性/disputed_threshold 透明化展示行、优先级参考小节，以及本次升版新增的多市场对比报告（表格化跨市场统计对比 + 优先级排序 + 冲突警示）。前两类数据（条目/日志维度）此前各自在多处手写过判定条件，一旦分类规则调整就容易漏改其中一处——这是 v1 已经根治的问题，`report_summary_utils.py`/`reflect_log_utils.py` 把"条目该怎么分组""日志该怎么分类"各自收拢成唯一的纯函数。后两类数据（plan_metadata/regulation_list）本身结构简单、消费方唯一，不存在同一类"多处独立判定"的风险，因此不需要也没有对应的"唯一分类函数"，本文档对它们的记录重点是"边界声明"而非"一致性机制"。

---

## 二、架构总览：四类数据源

```
      supplemented_regulations       reflect_log          plan_metadata /          regulation_list
      (RegulationItem 列表)          (处理过程流水账)        state 顶层字段            (yaml条目+打分字段)
            │                             │                     │                         │
            ▼                             ▼                     │                         │
  categorize_active_regulations() categorize_reflect_log()      │                         │
  （report_summary_utils.py）      （reflect_log_utils.py）      │                         │
            │                             │                     │                         │
            └───────────┬─────────────────┘                     │                         │
                        ▼                                       │                         │
          build_report_summary_stats()                          │                         │
          （report_summary_utils.py，                            │                         │
           内部调用上面两个分类函数）                              │                         │
                        │                                       │                         │
                        ▼                                       ▼                         ▼
          node_report.py 五个消费点                    assemble_report()内联读取    render_priority_reference()
   ┌──────────┬──────────┬──────────┐                  （无独立分类函数，见§五）        （见§六）
   ▼          ▼          ▼          ▼
第一部分   第二部分   第三部分   （新增小节，非独立"部分"）
概览表     正文分组   补全说明   属性/disputed_threshold透明化展示行 + 优先级参考

                        │
                        ▼（本次升版新增第二消费场景）
          node_compare.render_comparison_report()
          （跨市场对比报告：_COMPARE_FIELDS按列展示 build_report_summary_stats()
           的输出 + priority_ranking + conflict_warnings，见§七）
```

**关键约束（沿用v1，未变）**：概览表用到的每一个、来自条目/日志维度的数字都必须来自 `build_report_summary_stats()`，`node_report.py` 里不允许再对 `regulations`/`reflect_log` 做任何独立的 count/filter 来产出这类数字。第二部分正文分组同样只能调用 `categorize_active_regulations()`。

**本次升版新增约束**：`plan_metadata` 直传行与优先级参考小节**不受**上述约束——它们的数据源本身就是单一来源（`node_plan.py` 已经算好的列表/打分字段），不存在"多处独立判定"的风险，因此没有必要也不应该为它们发明新的分类函数。`assemble_report()` 内联读取这些字段是被允许的、符合设计的行为，不是对"单一权威来源"原则的破坏——该原则约束的是"同一件事的判定逻辑不能在多处重复实现"，而这四类展示行各自只有一个数据来源、一个读取点，天然不存在"多处判定"的风险。

---

## 三、`categorize_reflect_log()`：日志维度唯一分类源

本节内容与 v1 §三完全一致，核对代码（`reflect_log_utils.py`）未发现任何变化，原样保留，不重新措辞。

### 3.1 职责与输入输出

`reflect_log_utils.py` 里的这个纯函数，把 `node_reflect.py` 产出的原始 `reflect_log`（每条形如 `{"action": "replaced", "original_name": ..., ...}` 的字典列表）按 `action` 字段和 `survived_final_dedup` 字段，分类成 `ReflectLogCategories`（一个 `TypedDict`）定义的若干互斥或半互斥分组。函数不做任何打印或字符串拼接，只返回结构化分类结果，调用方（`node_reflect.py` 的漏斗表、`node_report.py` 的概览统计与正文明细渲染）各自按需取用，不重新实现过滤条件。

### 3.2 `kept` 字段的三态语义

`reflect_log` 每条记录里的 `kept` 字段有三种取值，语义完全不同：

| 取值 | 语义 | 适用的 `action` |
|---|---|---|
| `True` | 确实保留在最终报告中 | `not_found`（保留分支） |
| `False` | 确实丢弃，报告里彻底消失 | `not_found`（移除分支） |
| `None` | "保留/丢弃"这个概念对该记录不适用 | `title_dedup_merged` |

`title_dedup_merged` 记录描述的是"近似标题聚类合并"这一个动作——候选内容本身没有独立的正文条目对应，已经被归并进代表候选，谁最终胜出由条目上的 `merged_from` 字段体现。这类记录如果标 `kept=False`，会让读者误以为发生了一次"丢弃"，实际上它既不是保留也不是丢弃，是一次分组合并动作，因此显式用 `None` 区分。`categorize_reflect_log()`/`node_report.py` 里所有读取 `kept` 字段的判断分支，都同时限定了 `action == "not_found"`，因此不会误读到 `title_dedup_merged` 记录的 `kept` 字段。

### 3.3 分类字段一览

| 字段 | 语义 |
|---|---|
| `replaced_raw` / `replaced_survived` | 二次搜索后真正升级为 `normal`（去重前 / 活过法规号去重后） |
| `replaced_no_upgrade_raw` / `replaced_no_upgrade_survived` | 找到候选但仍 `attention`（去重前 / 去重后） |
| `merged_away` | `replaced`/`replaced_no_upgrade`/`not_found_kept_all` 里被法规号去重合并掉的部分 |
| `not_found_removed` | 未找到替代，已从报告移除 |
| `not_found_kept` | 未找到替代但保留（普通 `attention`，非强制保留） |
| `forced_retain_kept` | 未找到替代但保留（核心法规强制保留），合并两个来源见 3.4 |
| `skipped` | C 级来源前置过滤跳过，未做二次搜索 |
| `anchor_fallback` | 命中人工核实锚点表兜底的条目 |
| `title_dedup_merged` | 近似标题聚类合并（见 3.2） |

### 3.4 `forced_retain_kept` 的合并逻辑

这个分组合并了两个触发路径完全不同、但语义相同的记录来源：

1. 主循环 `not_found` 分支里 `is_forced_retain=True` 的记录（二次搜索确实执行了，但没找到可信替代）
2. `fill_missing_planned_regulations()` 产出的 `missing_placeholder` 记录（检索与补全全程 0 结果，从未进入过 `should_reflect()` 判断）

两者共同的语义是"核心法规最终没有可靠来源，强制保留占位提醒用户"，只是触发路径不同（前者是"搜了但没搜到"，后者是"从头到尾就没搜到过任何东西"）。合并成同一个展示分组，避免用户需要分别理解两种"强制保留"的差异。

### 3.5 三处独立调用，不需要改造为共享结果

`categorize_reflect_log()` 在一次报告生成过程中被独立调用三次：`node_reflect.py` 生成漏斗表一次，`build_report_summary_stats()` 内部一次，`node_report.render_reflect_log()` 渲染第三部分明细一次。

这是纯函数的合理用法，**不构成技术债，不需要改造为"只调用一次、结果作为参数传递"**：三处调用方传入的是同一个 `reflect_log` 列表，函数无副作用、不依赖任何外部状态，必然返回内容完全相同的分类结果，不存在"三处结果不一致"的风险。数据量级是几十到上百条记录，重复计算的性能开销可以忽略。反过来，如果强行改造成共享结果传递，需要在三处调用方之间新增参数传递路径，`render_reflect_log()` 等函数将无法再独立于调用链单独测试，是一次没有必要的额外耦合。

**本次升版补充**：`node_compare._stats_row()`（§七）是这个函数的第四个消费方——每个成功市场分支各调用一次 `build_report_summary_stats()`（内部间接触发一次 `categorize_reflect_log()`），与单市场场景下三处独立调用是同一条纪律的延伸，不因为消费方数量增加而改变结论：调用方各自独立传入同一份市场分支自己的 `reflect_log`，互不干扰，仍不构成需要共享结果的理由。

---

## 四、`categorize_active_regulations()`：条目维度分组唯一来源

本节内容与 v1 §四完全一致，核对代码未发现变化，原样保留。

### 4.1 分组优先级

对 `active_regs`（`status` 为 `normal` 或 `attention` 的条目）按四个组别切分，**互斥优先级**：

```
forced_retain > standard_interpretation > normal_attention
```

`normal` 单独一组，与上述三组不重叠——`normal` 条目不可能是 `forced_retain` 或 `standard_interpretation`，这一点由 `node_reflect`/`node_validate` 的写入逻辑保证（`forced_retain` 条目的 `status` 恒为 `attention`，见第六节 6.4）。

| 分组 | 判定条件 |
|---|---|
| `normal` | `status == "normal"` |
| `forced_retain` | `is_forced_retain == True` |
| `standard_interpretation` | `status == "attention"` 且非 `forced_retain` 且 `source_category == "standard_interpretation"` |
| `normal_attention` | `status == "attention"` 且非 `forced_retain` 且 `source_category != "standard_interpretation"` |

### 4.2 唯一权威来源约束

`node_report.py` 第二部分正文分组渲染（📘 标准释义来源 / ⚠️ 建议核实条目 / 🔴 强制保留占位）与第六节的概览计数（`forced_retain_count`/`standard_interpretation_count` 等），**共享同一次 `categorize_active_regulations()` 调用结果**（`assemble_report()` 内部先调用一次，取出的四个分组变量同时用于渲染和传入 `build_report_summary_stats()` 的内部逻辑）。任何调用方都不允许重新手写这个组合判断。

**本次升版补充**：`node_report._collect_severity_name_sets()`/`_collect_severity_id_sets()`（行动建议后处理，反查每条建议引用法规的风险等级）同样直接复用 `assemble_report()` 已经算好的 `active_groups`（通过 `_postprocess_action_suggestions()` 传参），不重新调用 `categorize_active_regulations()`——这是v1成文时已存在的代码事实，v1文档未点明这一处共享关系，本次核对代码后补充记录：这是第三/第四个共享同一次分组结果的消费点，进一步印证"分组只做一次，各处引用"这条纪律的贯彻范围比 v1 文档字面描述的更广。

---

## 五、`build_report_summary_stats()`：概览表字段权威表

### 5.1 全字段一览

| 字段 | 数据来源维度 | 说明 |
|---|---|---|
| `normal_count` | 条目 | `status == "normal"` 计数 |
| `attention_count` | 条目 | `status == "attention"` 计数 |
| `active_total` | 条目 | `normal_count + attention_count` |
| `expired_count` | 条目 | `status == "expired"` 计数（进附录A，不进正文） |
| `review_count` | 条目 | 见 5.2 |
| `language_review_count` | 条目 | 见 5.2 |
| `source_reliability_review_count` | 条目 | 见 5.2 |
| `parse_failed_count` | 条目 | `score_detail.parse_failed == True` 计数 |
| `missing_source_count` | 条目 | 见 5.3 |
| `forced_retain_count` | 条目 | 见 5.4 |
| `standard_interpretation_count` | 条目 | `categorize_active_regulations()` 分组计数 |
| `anchor_source_count` | 条目 | `is_anchor_source == True` 计数 |
| `identity_protected_count` | 条目 | `score_detail.identity_protected == True` 计数 |
| `dynamic_list_reference_count` | 条目 | `source_category == "dynamic_list_reference"` 计数 |
| `replaced_count` | 日志 | `cats["replaced_survived"]` 计数 |
| `removed_no_replacement` | 日志 | `cats["not_found_removed"]` 计数 |
| `confidence_capped_count` | 条目 | 见 5.5 |
| `title_dedup_merged_count` | 日志 | `cats["title_dedup_merged"]` 计数 |
| **`deep_dive_completed_count`** | **条目外部信息层（`deep_dive_results`）** | **见 5.6（本次升版新增收录）** |

### 5.2 `review_count` 三分拆解

`needs_human_review` 有两条互斥触发路径（详见《RegPilot_过滤架构_技术文档_v2》§2.3），性质完全不同，混在一个数字里会让概览表文案失真：

- **路径①（语言问题）**：官方来源但页面语言非英文 → `language_review_count`
- **路径②（来源可靠性问题）**：非官方但被 B/A 级权威采信 → `source_reliability_review_count`
- **`parse_failed_count`**：LLM 解析失败，与上述两条路径完全独立

`review_count` 是三者的**并集**（同一条目若同时命中多个条件只算一次），供不需要拆分展示的调用方使用；概览表实际展示时用的是三个拆分后的子计数，不是 `review_count` 本身。

### 5.3 `missing_source_count` 是 `forced_retain_count` 的子集

`missing_source_count` 统计 `score_detail.source_missing == True` 的条目——即"检索与补全阶段在限定官方域名内均未返回任何可索引结果"的核心法规占位记录（`fill_missing_planned_regulations()` 产出）。这类记录必然同时满足 `is_forced_retain == True`，因此 `missing_source_count` 是 `forced_retain_count` 的**语义子集**，不是并列的独立分类；概览表对应行的文案也明确写了"已并入下方 🔴 强制保留分组"。

### 5.4 `forced_retain`：语义与来源

`forced_retain`（`is_forced_retain` 字段）标记"这条法规系统认为出口该品类必须核实，但两次搜索都没能找到一个真正可信的来源，因此保留一条低质量结果或空白占位，而不是让它从报告里悄悄消失"。触发场景（互斥）：

1. 核心法规二次搜索确实返回了候选，但没有一条通过可信度门槛 → `node_reflect._handle_not_found_branch()` 原样保留原条目，标 `is_forced_retain=True`
2. 核心法规检索+补全全程 0 结果 → `fill_missing_planned_regulations()` 生成空白占位条目，附加 `score_detail.source_missing=True`（见 5.3）
3. **例外**：命中人工核实锚点表（`known_url_anchors`）的核心法规不适用上述两条——锚点来源本身可信，不套用"强制保留、请勿采信"的话术，`is_forced_retain` 显式置 `False`

这个字段目前已经是显式写入（由 `node_reflect.py` 唯一写入，其余节点只读），不存在需要从别的字段反推的情况。`is_forced_retain` 条目的 `status` 在所有触发路径上均被显式设为 `"attention"`（从不会是 `expired`），这是 `categorize_active_regulations()` 第四节分组优先级成立的前提，属于设计不变量。

> `forced_retain` 完整的设计动机、否决权归属、与 `identity_protected`/`is_anchor_source` 等相邻字段的边界规则，见《RegPilot_过滤架构_技术文档_v2》§2.3（"封顶三兄弟"）与 §4（架构边界）。

### 5.5 `confidence_capped_count` 与 `identity_protected` 的互斥关系

`score_detail.confidence_capped` 为真时，代表当前展示的 `confidence` 数字已按 `HUMAN_REVIEW_CAP`（74）封顶，不是加权公式的真实产出，触发原因共三种（详见《RegPilot_过滤架构_技术文档_v2》§2.3"封顶三兄弟"）：身份保护降级（`identity_protected`）、语言壁垒（`needs_human_review`）、LLM 解析失败。

`identity_protected_count` 已单独有一行概览展示（🛡️），因此 `confidence_capped_count` **显式排除** `identity_protected == True` 的条目，只统计另外两种封顶原因（语言壁垒/解析失败），避免同一条目在概览表里被两行重复计数。

### 5.6 `deep_dive_completed_count`（本次升版新增收录）

**代码现状确认**：`build_report_summary_stats()` 签名已支持第三个可选参数 `deep_dive_results: dict | None = None`（默认 `None`，不影响任何既有调用方——`node_reflect.py`/其他历史调用点若未传这个参数，函数行为与 v1 时代完全一致）。字段定义：

```python
dd_results = deep_dive_results or {}
deep_dive_completed_count = sum(
    1 for dd in dd_results.values() if dd.get("sufficiency_status") == "sufficient"
)
```

统计 `sufficiency_status == "sufficient"` 的条目数——即真正拿到完整测试项/流程/费用估算结构化结果的法规数量，**不含** `skipped_low_priority`/`insufficient_capped`/`disputed_suppressed` 三种未完成或被抑制状态。

**数据来源维度的特殊性**：与其余字段不同，`deep_dive_completed_count` 既不是纯条目维度也不是纯日志维度，是"条目外部的第三方信息层"——`deep_dive_results` 是一个独立的 `{regulation_id: {...}}` 字典，产生于 `node_deep_dive.py`，不是 `RegulationItem` 自身的字段，也不来自 `reflect_log`。这个字段的计数逻辑本身很薄（一行 `sum()`），之所以仍然收进 `build_report_summary_stats()` 而不是像 §六 的 `plan_metadata` 直传行那样单独处理，是因为它天然只有"计数"这一件事要做（不涉及展示措辞、不涉及排除/确认列表这种复杂结构），归进统一统计口径函数比单独开一条内联读取更符合"概览表数字都从一个函数拿"的既有纪律。

**消费点**（v1 时代完全没有，本次是v2首次记录）：

1. `node_report.assemble_report()` 概览表第一部分，展示行文案："已完成深挖（测试项/流程/费用预估）｜{deep_dive_completed_count} 条"——不像其余多数字段那样用"是/否 + 共N条"的条件式文案，是直接展示数字，因为"0条"本身就是一个有意义、不需要额外说明的状态（不像 `forced_retain_count=0` 那样需要显式展示"否"来确认"没有强制保留"这件好事）。
2. `node_compare._stats_row()`（§七），跨市场对比报告的 `_COMPARE_FIELDS` 之一，标签"🔍已完成深挖"。

**已解决的历史记录**（原v1"待办"事项的更新，详见 §九）：v1 文档成文时这个字段虽已在代码里实现，但未被文档收录，《RegPilot_DeepDive与决策支持架构_技术文档_v1》§十已将"`deep_dive_completed_count` 尚未同步进本文档"列为已知边界。本次升版正式补齐，该项待办可标记为已解决。

**不要做的事（本节新增边界）**：不要在本函数之外的任何位置（包括 `node_compare.py`）重新用 `dd.values()` 独立统计一遍 `sufficiency_status=="sufficient"` 的数量——`_stats_row()` 必须调用本函数取得这个数字，不允许在跨市场对比场景下另起一套计数逻辑，这与 §七 反复强调的"复用同一份统计口径"原则一致。

---

## 六、`plan_metadata` 直传展示行（本次升版新增章节）

### 6.1 为什么这类展示行不经过 `build_report_summary_stats()`

第一节已经说明这四行数据的产生方不是"条目/日志经过某种过滤规则算出来的"，而是 `node_plan.py`（属性/disputed_threshold 两道闸门）和 `node_parse_input.py`（用户输入解析）已经算好、原样透传到 State 的**结果清单本身**。它们回答的问题是"系统对用户输入做了什么假设、排除了什么"，而不是"这条法规该分到哪个组"——后者才是 `categorize_active_regulations()` 的职责范围。

把这类数据强行塞进 `build_report_summary_stats()` 会造成两个问题：① 这个函数的签名会因为不相关的关注点持续膨胀；② 这类数据本身没有"多处独立判定"的风险（`node_plan.py`/`node_parse_input.py` 各自只产生一次，`assemble_report()` 只读取一次），不存在需要"单一权威函数"去防止口径漂移的场景——单一权威来源原则要解决的是"同一件事被写两遍、后来各自漂移"的风险，这四行数据从产生到消费只经过一次读取，天然不存在这个风险。

### 6.2 四行展示的字段与数据来源

| 展示行 | 数据来源 | 权威定义所在文档 |
|---|---|---|
| 产品属性确认（品类默认值部分） | `state["product_attributes"]` + `state["attribute_source"]`，筛出 `attribute_source[k]=="category_default"` 的部分 | 《RegPilot_检索与规划架构_技术文档_v2》§2.4（`resolve_product_attributes()`），《RegPilot_输入解析与澄清架构_技术文档_v1》§3.2（"提到就抽取，不提就不追问"协议） |
| 根据产品属性判断可能不适用（`applies_when` 排除） | `plan_metadata["attribute_excluded_regulations"]` | 《RegPilot_检索与规划架构_技术文档_v2》§2.4 |
| 用户提及但系统未据此判断的内容 | `state["unmapped_user_context"]` | 《RegPilot_输入解析与澄清架构_技术文档_v1》§3.5 |
| 根据用户提供的数值参数判断不适用/确定适用（disputed_threshold 三态判断的两个终态） | `plan_metadata["disputed_threshold_excluded_regulations"]` / `plan_metadata["disputed_threshold_confirmed_regulations"]` | 《RegPilot_输入解析与澄清架构_技术文档_v1》§四（三态判断本身）/《RegPilot_检索与规划架构_技术文档_v2》§2.5（`node_plan` 如何据此二次过滤） |

### 6.3 截断/计数规则统一（真实 debug 修复记录，v1未记录）

`assemble_report()` 对以上后三行（属性排除/disputed_threshold排除/disputed_threshold确认）统一采用"最多展示前5条名称 + 超出部分用'共 N 条'+'等'概括"的截断规则：

```python
excluded_desc = "、".join(r["name"] for r in attribute_excluded_regulations[:5])
excluded_suffix = "等" if len(attribute_excluded_regulations) > 5 else ""
```

**这不是从设计之初就统一的**——`attribute_excluded_summary_row` 此前曾经没有做数量截断、也没有像同一张表里其他行那样给出"共 N 条"计数，导致某个品类命中较多 `applies_when` 排除条件时（比如未来扩展到耳机/门锁等品类，一次排除7、8条法规是完全可能的场景），这一行会变得很长，破坏概览表可读性，且和同一张表里其他行（如 `forced_retain_count`）"是，共 X 条"的措辞风格不统一。修复后三行统一对齐这套截断+计数模式，理由完全一致：避免品类扩展后条目变多时表格行失控变长，同时保持全表措辞风格一致。

`unmapped_context_row`（用户未映射内容）**不适用**这套截断规则——它本身是一段用户原话摘录，不是一个"法规名称列表"，没有"共N条"这个计数维度，原样展示（`state["unmapped_user_context"]` 本身就是字符串而非列表）。

### 6.4 各行只在有内容时才出现，无内容时不展示空占位

四行都遵循"数据非空才拼接对应 Markdown 行，否则该行完全不出现在概览表里"的规则（不是展示"无"或空字符串占位）——与本文档 §七 消费点1对"失败市场列不展示任何数字"（而不是展示占位符）是同一条设计哲学在不同场景下的应用：宁可让某一行整体消失，不展示一个可能引起"这里是不是本该有数据但漏了"疑惑的空白占位。

### 6.5 不要做的事（本节新增边界）

不要为这四行展示引入新的"分类函数"——它们各自只有一个数据来源、一次读取，不存在需要防范的"多处判定漂移"风险。若未来某一行的判断逻辑变得复杂（比如从"截断展示前5条"演变成"需要按严重程度分组展示"），届时再评估是否需要抽出独立函数，现在没有这个必要。

---

## 七、`render_priority_reference()`：法规优先级参考展示（本次升版新增章节）

### 7.1 数据源与消费边界

**权威边界重申**：本节只讲这个展示小节怎么渲染，`priority_score`/`priority_note` 的打分公式本身（四维度加权、权重设计依据、为什么否决LLM排序）权威归属《RegPilot_检索与规划架构_技术文档_v2》§2.7（`src/utils/priority_scoring.py`）。

```python
def render_priority_reference(regulation_list: list[dict] | None, top_n: int = 5) -> str:
    if not regulation_list:
        return ""
    scored = [r for r in regulation_list if r.get("priority_score") is not None]
    if not scored:
        return ""
    ...
```

**数据源说明（务必与本文档其余渲染函数的数据源区分，这是本节最容易被误读的一点）**：这里读的是 `node_plan.py` 产出的**原始法规配置字典列表**（yaml条目字段 + 打分字段，如 `id`/`name`/`status`/`priority_score`/`priority_note`），**不是** `render_regulation_section()` 等函数消费的 `RegulationItem`（经过 validate/reflect 之后的检索结果条目）。两张表按 `regulation_id` 存在对应关系，但字段集合完全不同，本函数不应该、也无法从 `regulation_list` 里读取 `confidence`/`source_url` 这类只存在于 `RegulationItem` 上的字段。

### 7.2 向后兼容设计

`regulation_list` 为空、或其中条目不带 `priority_score` 字段（例如读取的是本次改动之前生成的旧 State 快照，或直接单独调用 `node_plan` 做单元测试时跳过了打分步骤）时返回空字符串——调用方直接跳过该小节，不展示占位表格或报错。这与本文档其余小节"数据非空才展示"的一致哲学呼应（§6.4）。

### 7.3 渲染内容

```
### 法规优先级参考（确定性打分，非最终结论）

> 排序依据：法规强制性、生效紧迫度、市场层级、销售上下文四维加权，全程规则计算，
> 不经 LLM 判断；权重为占位值，会随真实运行数据陆续校准。此排序仅供参考处理优先
> 顺序，不改变下方第二部分任何条目的可信度分组。

- **{法规名}**（优先级分数={score}）：{priority_note}
- ...（最多展示 top_n=5 条）
```

**这一小节不影响任何否决/分组结果**——`render_priority_reference()` 只截断展示前 N 条（默认5），不重新排序（`regulation_list` 传入时已经是按 `priority_score` 降序排好的），不改变第二部分正文的 `normal`/`attention`/`forced_retain` 分组结果，这是本文档消费的 `regulation_list` 打分数据与 `RegulationItem` 分组结果**互不影响**的直接体现，与《RegPilot_检索与规划架构_技术文档_v2》§2.7 里"这一小节不改变下方任何条目的可信度分组"的既有声明一致。

### 7.4 唯一消费方

`node_report.assemble_report()` 是当前唯一调用方，插在第二部分正文渲染之前（"法规优先级参考"小节 → 正文按 normal/📘/⚠️/🔴 四段展示），供用户在看到详细条目列表之前先获得一个"哪些更该优先处理"的快速参考。

---

## 八、一致性保证机制

### 8.1 四处消费点共享同一份计算（本次升版扩展）

| 消费点 | 使用的函数 |
|---|---|
| `node_reflect.py` 漏斗表（`funnel_steps`） | 直接调用 `categorize_reflect_log(reflect_log)` |
| `node_report.py` 概览表（第一部分） | `build_report_summary_stats()`（内部调用 `categorize_active_regulations()` 与 `categorize_reflect_log()`） |
| `node_report.py` 正文分组（第二部分） | `categorize_active_regulations()`（与概览表共享同一次调用结果） |
| `node_report.py` 明细列表（第三部分） | `categorize_reflect_log(reflect_log)` |
| **`node_compare._stats_row()`（本次升版新增，跨市场对比场景）** | **`build_report_summary_stats(regulations, reflect_log, deep_dive_results=...)`——与单市场报告完全同一份口径，见 §九** |

四处（本次扩展为五处）消费点归根结底只依赖两个纯函数（条目/日志维度）加一个第三方信息层参数（`deep_dive_results`），任何分类规则的调整只需要改 `report_summary_utils.py`/`reflect_log_utils.py` 内部实现，不需要在多个渲染文件里同步修改多处过滤条件。

这套共享机制目前有端到端回归测试兜底：`test_regression.py::TestFunnelConsistency` 验证同一次真实运行里，漏斗表与概览统计确实读到相同数字（含一条工程化构造"确实发生替换"场景的非平凡断言，避免验证退化成 0==0 的平凡相等），详见《RegPilot_测试与指标体系_技术文档_v2》§6.2。

### 8.2 `survived_final_dedup` 回填

沿用v1，未变化。`reflect_log` 的即时记录（补全循环内 `_handle_found_branch()`/`_handle_not_found_branch()` 写入）反映的是"候选级快照"——一条记录写着"已替换为 normal"，不代表这个候选最终真的出现在正文里，它仍可能在后续的**法规号去重**（`dedupe_by_identity()`）阶段被同一 `regulation_id` 下更高分的候选合并掉。

因此 `node_reflect()` 主函数在完成法规号去重后，回填 `survived_final_dedup` 字段：取去重后最终结果集合的 `source_url` 集合，逐条比对 `reflect_log` 里带 `source_url` 且实际可能被追加进 `final_list` 的记录（`replaced`/`replaced_no_upgrade`/`not_found` 且 `kept=True`），标记其是否真的存活。`categorize_reflect_log()` 的 `*_survived` 系列字段依据这个回填结果过滤，保证展示给用户的"已替换"清单里，每一条都确实能在正文中查到对应条目。

`title_dedup_merged` 记录不参与这次回填，因为它描述的是聚类分组这一步本身，不对应一个"是否存活"的正文条目。

### 8.3 与 `metrics_collector.py` 的边界声明

沿用v1，未变化。`metrics_collector.py` 属于《RegPilot_测试与指标体系_技术文档_v2》定义的"轨道B：业务监控"，与本文档描述的报告展示层统计**是两条刻意独立的机制**，不共享 `categorize_active_regulations()`/`categorize_reflect_log()`。这不是遗漏，而是既定架构分工：`report_summary_utils.py` 回答"这次报告该怎么展示"，`metrics_collector.py` 回答"系统长期运行的统计趋势是什么"，两者服务的问题不同，指标口径的权威定义各自独立。

完整的两条轨道隔离设计动机，见《RegPilot_测试与指标体系_技术文档_v2》§二、§五。

---

## 九、多市场对比报告渲染（本次升版新增章节，权威归属确认见文档头部）

### 9.1 归属确认

《RegPilot_编排层架构_技术文档_v1》§6 边界表已明确将"多市场对比报告的 Markdown 渲染细节（`render_comparison_report()` 内部如何拼接表格/区块）"指派给本文档，编排层文档本身只负责"产出了哪些结构化数据（`comparison_summary`/`priority_ranking`/`conflict_warnings`）供渲染消费"（其 §4.1/§4.5 已说明），不展开渲染函数内部实现。本节是这条归属划分的正式落地——`render_comparison_report()` 虽然物理上写在 `node_compare.py` 文件里，但职责性质与 `node_report.assemble_report()` 完全同构（都是"把已经算好的结构化数据拼成 Markdown"），因此渲染细节归入本文档，与该文件里 `compute_priority_ranking()`/`detect_structural_conflicts()`/`generate_conflict_warnings()`（数据生产逻辑）分属两份不同文档，是"同一文件按职责切两半"的既有分工模式（与《RegPilot_过滤架构_技术文档_v2》不展开 `node_report.py` 渲染细节、只声明消费边界是同一条原则的镜像应用）。

### 9.2 `_stats_row()`：单市场统计口径的跨市场复用

```python
def _stats_row(market_code: str, result: dict) -> dict:
    if result.get("status") != "ok":
        return {"market_code": market_code, "ok": False, "error": ..., "stage": ...}
    final_state = result["final_state"]
    regulations = final_state.get("supplemented_regulations", [])
    reflect_log = final_state.get("reflect_log", [])
    deep_dive_results = final_state.get("deep_dive_results") or {}
    stats = build_report_summary_stats(regulations, reflect_log, deep_dive_results=deep_dive_results)
    return {"market_code": market_code, "ok": True, "target_market_display": ..., "stats": stats, ...}
```

**核心原则：复用同一份口径，不重新定义"什么算normal/什么算forced_retain"**。每个市场分支各自调用一次 `build_report_summary_stats()`，与单市场报告消费方式完全一致——这保证了"欧盟单独跑一份报告"和"欧盟作为多市场对比的一列"两种场景下，同一批数据算出来的 `normal_count`/`forced_retain_count` 等数字必然相同，不存在"单市场报告说3条normal，对比报告却说2条"这种口径分裂。

**失败市场的处理（"显示但标注失败"原则在数据层的体现）**：某市场分支失败（`result["status"] != "ok"`）时，对应行只携带 `error`/`stage`，不产出任何统计数字——不是"数字全填0"或"数字全填None占位"，是整个 `stats` 键都不出现在该行结果里。这与 §6.4 "无内容整行不展示"是同一条设计哲学的延伸：展示层（`render_comparison_report()`）据此判断该市场列不渲染任何数字行，只在报告顶部单独列出失败原因。

### 9.3 `_COMPARE_FIELDS`：跨市场对比表格的字段选择

```python
_COMPARE_FIELDS = [
    ("active_total", "正文条目数"),
    ("normal_count", "✅正常"),
    ("attention_count", "⚠️建议核实"),
    ("forced_retain_count", "🔴强制保留"),
    ("standard_interpretation_count", "📘标准解读来源"),
    ("expired_count", "❌已过期（附录）"),
    ("deep_dive_completed_count", "🔍已完成深挖"),
]
```

这是 `build_report_summary_stats()` 全部字段（§五）里精选出的**7个**用于跨市场横向对比的字段，不是全量字段的搬运——概览表在单市场场景下展示近20行细分统计（语言问题/来源可靠性/身份保护/分数封顶等），但这些细分信号在跨市场对比语境下价值有限（用户更关心"总量级/正常占比/强制保留占比"这几个宏观数字能不能横向对比，而非逐条核对每个市场的分数封顶原因），因此 `_COMPARE_FIELDS` 是刻意收窄后的展示集合，不是遗漏。

**新增字段的检查清单**：若未来 `build_report_summary_stats()` 新增字段且认为该字段值得跨市场对比，需要显式在 `_COMPARE_FIELDS` 里补一行——不会自动同步。反之，`_COMPARE_FIELDS` 里任何字段都必须已经存在于 `build_report_summary_stats()` 的返回结构里，不允许在这里引用一个统计口径函数不产出的字段（这条约束由《RegPilot_测试与指标体系_技术文档_v2》§6.9 `TestNodeCompareIntegration`/相关测试间接验证，本文档不重复断言细节）。

### 9.4 `render_comparison_report()`：整体渲染结构

```python
def render_comparison_report(
    summary: dict, product_category: str,
    priority_rows: list | None = None, conflict_warnings: str = "",
) -> str:
```

**单市场场景同样走这条渲染路径，不维护第二套逻辑**（与《RegPilot_编排层架构_技术文档_v1》§一"单市场与多市场统一走同一条 Send fan-out 路径"是数据调度层的同一条原则在渲染层的对应体现）：`is_multi = summary["market_count"] > 1` 只影响标题措辞（"多市场对比报告" vs "合规情报报告"）和是否以"对比"字样呈现，不影响渲染逻辑本身——`market_count==1` 时，表格只有一列，`priority_rows`/`conflict_warnings` 通常为空（`node_compare()` 在单市场时不调用排序/冲突探测，见《RegPilot_编排层架构_技术文档_v1》§4.5），因此这部分区块自然跳过，不需要专门的"单市场简化渲染"分支。

**渲染顺序（从宏观到细节）**：

1. **失败市场提示**（若有）：列在最前，用 `>` 引用块警示格式，说明哪些市场失败、失败阶段
2. **统计对比表格**：按 `_COMPARE_FIELDS` 逐行展示，列为各成功市场
3. **跨市场优先级排序**（若 `priority_rows` 非空）：独立小节，展示排序序号/市场/法规/状态/生效日期/分数，附带"权重为占位值"的说明——这段说明文案与本文档 §七 单市场优先级参考小节的措辞风格保持一致（都强调"确定性打分，非最终结论"），但数据源不同（这里是跨市场 `compute_priority_ranking()` 的产出，§七 是单市场 `node_plan` 的产出），两者互不复用彼此的渲染代码，只是措辞哲学一致
4. **需要关注的信号**（若 `conflict_warnings` 非空）：独立小节，直接展示 LLM 组织好的警示文案（数据生产权威见《RegPilot_编排层架构_技术文档_v1》§4.4）
5. **各市场完整报告链接**：列出每个成功市场的报告相对路径

**为什么 `priority_rows`/`conflict_warnings` 为空时对应区块直接跳过，不展示空表格/占位文案**：这是 §6.4/§9.2 已经反复应用的"无内容整行/整块不展示"哲学的第三次应用——单市场场景下这两块本就没有意义（"排序"和"跨市场冲突"概念在只有一个市场时不成立），展示一个空表格或"暂无冲突"的占位文案不会带来任何信息价值，只会增加报告噪音。

### 9.5 不要做的事（本节新增边界）

- 不要在 `render_comparison_report()` 内部重新计算任何统计数字——所有数字必须来自 `_stats_row()` 已经调用过 `build_report_summary_stats()` 产出的 `stats` 字典，渲染函数只做格式化，不做任何 count/filter。
- 不要让 `_COMPARE_FIELDS` 与单市场概览表的字段集合"自动保持一致"——两者是刻意不同的展示集合（单市场需要完整细节，跨市场需要精选摘要），新增字段时需要分别判断是否值得出现在两处，不存在"改一处另一处自动同步"的机制，也不需要这种机制。
- 不要把跨市场优先级排序/冲突警示的**数据生产**逻辑（`compute_priority_ranking()`/`detect_structural_conflicts()`/`generate_conflict_warnings()`）误读为本文档权威——这三个函数的完整设计权威在《RegPilot_编排层架构_技术文档_v1》§4.2/§4.3/§4.4，本文档只消费它们的输出结果做渲染。

---

## 十、已知限制与待办

**已解决，不再列入待办**（本次升版更新）：

1. ~~`deep_dive_completed_count` 尚未同步进本文档~~ —— 已在 §5.6 正式收录，该字段的产生逻辑、消费点（单市场概览表 + 跨市场对比表格）均已记录。这条待办原本记录在《RegPilot_DeepDive与决策支持架构_技术文档_v1》§十，现已解决，两份文档均应视为该项已完成。

**当前无新增待办**。此前排查中曾怀疑"人工核实锚点条目二次搜索失败时可能残留 `expired` 状态混入报告"，v1 已核实 `node_validate.py` 对 `is_anchor_source=True` 的条目有硬性前置短路（跳过评分，`status` 恒为 `attention`），该问题不成立，不构成实际限制，本次升版核对代码后确认结论未变。

---

## 十一、文档边界地图（本次升版新增，防止未来迭代出现重复定义或权威缺失）

本节列出与本文档描述的报告展示层相邻、容易被误认为"应该在这里讲"的话题，逐条声明权威归属。

| 话题 | 权威文档 | 本文档的关系 |
|---|---|---|
| 单条目内部的补充展示信号（`identity_protected`/`confidence_capped`/`is_forced_retain`/`source_category`/`is_anchor_source`/`merged_from`/deep_dive展示区块） | 《RegPilot_过滤架构_技术文档_v2》§2.5/§2.5.1 | 本文档只负责跨条目的聚合口径（分组计数、跨市场对比），不涉及单条目内部该展示什么、怎么措辞 |
| `plan_metadata` 里各排除/确认列表**如何产生**（`applies_when`/`disputed_threshold` 二次过滤本身） | 《RegPilot_检索与规划架构_技术文档_v2》§2.4/§2.5 | 本文档 §六 只消费这些已经算好的列表做展示，不重复过滤逻辑 |
| `disputed_threshold` 三态判断本身（`evaluate_disputed_threshold()`）、`node_attribute_gateway` 多轮追问机制 | 《RegPilot_输入解析与澄清架构_技术文档_v1》§四 | 本文档 §六 只说明消费侧如何展示已确认结果，不重新实现三态判断 |
| `unmapped_user_context` 字段的语义边界（"纯展示，严禁参与判断"） | 《RegPilot_输入解析与澄清架构_技术文档_v1》§3.5 | 本文档 §六 只说明如何渲染这个字段，边界声明本身不在本文档重复 |
| `priority_score`/`priority_note` 打分公式本身（权重设计、四维度计算） | `src/utils/priority_scoring.py`（权威实现）/《RegPilot_检索与规划架构_技术文档_v2》§2.7 | 本文档 §七 只说明如何展示这批已经算好的分数 |
| 跨市场优先级排序（`compute_priority_ranking()`）与结构性冲突探测（`detect_structural_conflicts()`）**数据本身如何产生** | 《RegPilot_编排层架构_技术文档_v1》§4.2/§4.3 | 本文档 §九 只消费这些已算好的数据做 Markdown 渲染（`render_comparison_report()`），不重复排序公式或冲突判定逻辑 |
| 跨市场警示文案生成的LLM调用契约（`generate_conflict_warnings()` 何时被调用、护栏设计） | 《RegPilot_编排层架构_技术文档_v1》§4.4 | 本文档 §九 只说明渲染时如何展示已生成的文案文本 |
| deep_dive 数据作为只读上下文如何被 `_build_deep_dive_context()`/`generate_conflict_warnings()` 消费 | 《RegPilot_DeepDive与决策支持架构_技术文档_v1》§七 | 与本文档完全无关——那是跨市场警示文案生成阶段的内部实现，本文档不涉及 |
| `deep_dive_one_item()`/`should_deep_dive()` 等 deep_dive 循环本身的判断逻辑 | 《RegPilot_DeepDive与决策支持架构_技术文档_v1》全篇 | 本文档 §5.6 只认领 `deep_dive_completed_count` 这一个计数字段，不涉及深挖循环内部任何判断 |
| 本文档描述的各机制（四类数据源、多市场渲染）的测试覆盖点 | 《RegPilot_测试与指标体系_技术文档_v2》§6.2（`TestFunnelConsistency`）/§6.9（`TestNodeCompareIntegration`/`TestStatsRowDeepDiveIntegration`/`TestRenderComparisonReport`） | 交叉引用关系，测试文档讲"怎么测"，本文档讲"测什么、为什么这么设计"，不重复断言细节 |

---

## 十二、`classify_regulation()`：五层法规分类逻辑（本次新增章节）

### 12.1 这一层解决什么问题

第二部分正文渲染需要把 `supplemented_regulations` 按"用户在哪个环节需要处理"分组展示
（安全认证/电磁兼容/有害物质/电池法规/回收义务/运输底层/标签标识/平台准入/其他），但
`RegulationItem` 本身没有这个字段——`markets.yaml` 里法规条目的 `category` 字段（如
`"[产品专项]"`）是以"法规属性"为维度的分类，与报告展示分组不是同一套命名体系（详见 12.3
节）。更麻烦的是，`RegulationItem` 的 `name`（标题）来自 Tavily 检索结果，与 yaml 里写的
法规官方名称往往对不上——同一部法规，yaml 写的是 `"Battery Regulation (EU) 2023/1542"`，
Tavily 返回的可能是 `"Batteries - Environment - European Commission"`，直接用标题做字符串
匹配成功率很低。`classify_regulation()` 就是解决"给定一条检索结果，判断它该归入报告的哪个
展示分组"这个问题的五层判定函数，**能用规则解决的不调LLM**，与 `node_validate.py` 一贯的
成本控制原则一致（第一节原则4"评估必须真实，成本优化只能作用于评估方式"在这里的推论是"分类
优先用确定性匹配，规则匹配不到才退化到LLM"）。

### 12.2 五层判定优先级（命中即停）

| 层级 | 判定依据 | 数据源 | 说明 |
|---|---|---|---|
| 第-1层 | `regulation_id` 精确匹配 | `regulation_list`（按 `id` 查） | 全流程精度最高的身份信号，详见12.3.1节 |
| 第零层 | `regulation_list` 名称/法规号间接匹配 | `regulation_list`（按 `name` 子串双向包含，退化到法规号比对） | 零LLM、零关键词，仅次于身份信号的第二精准信号 |
| 第一层 | `regulation_category_map`（YAML `category_map`）精准匹配 | `node_plan.py` 产出的 `regulation_category_map` | 覆盖所有YAML已知法规，同样是名称匹配+法规号间接匹配两步 |
| 第二层 | `CATEGORY_KEYWORDS` 关键词匹配 | 模块级常量 | 覆盖补全节点（`node_reflect`）引入的常见官方页面，这些页面不在原始 `regulation_list`/`category_map` 里 |
| 第三层 | LLM 兜底（`_CLASSIFY_PROMPT_TEMPLATE`） | 无 | 仅在前四层均未命中时触发，典型场景：Commission work programme、Access2Markets 通用产品页等零关键词特征的页面 |

**第0/1层内部的两步匹配顺序（名称优先，法规号兜底）**：两层内部逻辑结构相同——先尝试标题
子串双向包含匹配（`reg_name.lower() in name_lower or name_lower in reg_name.lower()`），
名称对不上时退化为 `_extract_reg_number()` 法规号比对（详见《RegPilot_检索与规划架构_技术文档_v2》
§3.5 `REGULATION_NUMBER_RULES` 的姊妹实现——`node_report.py` 内部维护了一份独立的
`_REG_NUMBER_PATTERN`，覆盖范围与检索侧规则表大体一致但服务不同目的，两者不共用同一份正则，
详见12.2.1节）。

#### 12.2.1 `_REG_NUMBER_PATTERN` 与检索侧 `REGULATION_NUMBER_RULES` 的关系

`node_report.py` 维护的 `_REG_NUMBER_PATTERN` 是一个单一的复合正则（`re.VERBOSE` 模式下用
`|` 拼接欧盟/美国/日本/澳新/沙特/印度/泰国/巴西/国际标准/通用兜底十类格式），与《RegPilot_检索与规划
架构_技术文档_v2》§3.5 描述的 `node_retrieve.py::REGULATION_NUMBER_RULES`（规则表结构，
每条格式一个独立的 `(标签, 正则, 归一化函数)` 三元组）**不是同一份实现**，服务目的也不同：
检索侧的规则表要支撑"法规号→regulation_id"的反查表构建与去重合并（`node_identify`/
`dedupe_by_identity`），需要精确的归一化函数把不同格式统一到同一 key 空间；本文档描述的
`_REG_NUMBER_PATTERN` 只用于"从标题里提不提取得出一个法规号字符串，再去 `regulation_list`/
`category_map` 里找同一个号码"，只需要提取出能比较的字符串，不需要跨格式归一化到同一 key
空间。两处正则各自独立维护，**修改一处不需要同步另一处**，但如果未来发现某个市场的法规号
格式在检索侧规则表里已经支持、报告分类侧却匹配不到，需要分别检查两份正则各自是否覆盖了该
格式——这不是"漏同步"的bug，是两套系统本来就没有绑定关系。

### 12.3 `_yaml_category_to_report_group()`：两套命名体系的转译层

```python
def _yaml_category_to_report_group(yaml_cat: str) -> str:
    mapping = {
        "[产品专项]": "安全认证",
        "[通用兜底]": "安全认证",
        "[电磁兼容]": "电磁兼容",
        "[有害物质]": "有害物质",
        "[回收义务]": "回收义务",
        "[运输底层]": "运输底层",
    }
    return mapping.get(yaml_cat, "其他")
```

`markets.yaml` 里的 `category` 字段（第-1/0/1层的判定结果最终都会落到这个字段上）是以"法规
属性"为维度分类的（`"[产品专项]"`/`"[电磁兼容]"`/`"[有害物质]"`/`"[回收义务]"`/`"[运输
底层]"`/`"[通用兜底]"`，定义见 `markets.yaml` Schema 权威注释块，权威归属《RegPilot_检索与规划架构_
技术文档_v2》），报告展示分组是以"用户在哪个环节需要处理"为维度分类的（"安全认证"/"电磁
兼容"/"有害物质"/"电池法规"/"回收义务"/"运输底层"/"标签标识"/"平台准入"/"其他"）。两套命名
体系不完全一一对应——`"[产品专项]"` 和 `"[通用兜底]"` 都归入"安全认证"，"电池法规"/"标签
标识"/"平台准入"三个展示分组在 yaml `category` 里完全没有对应值（只能通过第二层关键词匹配
命中），找不到映射关系时归入"其他"。

**这是刻意保留的转译层，不是待消除的技术债**：yaml `category` 字段的设计目的是描述法规
本身的法律属性，报告展示分组的设计目的是指导用户"下一步该找哪类专业机构处理"，两个问题的
最优分类方式本来就不需要一致。强行让两套体系合并成一套，要么污染 yaml 语义（yaml 是配置源，
不该为了报告渲染方便而携带展示层措辞），要么削弱报告展示的可读性（用户不关心"这是不是产品
专项法规"，只关心"我该找谁处理"）。

### 12.4 `group_by_category()`：固定分组顺序

```python
ordered_categories = ["安全认证", "电磁兼容", "有害物质", "电池法规",
                      "回收义务", "运输底层", "标签标识", "平台准入", "其他"]
```

分组顺序固定写死，不按数量/字母排序，保证报告结构稳定——用户跨多次运行对比同一市场的报告
时，同类信息永远出现在同一个相对位置，不会因为某次多了一条"回收义务"法规就导致章节顺序整体
漂移。空分组不展示（`{cat: items for cat, items in groups.items() if items}`），不占位。

### 12.5 `CATEGORY_KEYWORDS`：关键词表设计原则（历史教训）

```python
CATEGORY_KEYWORDS = {
    "安全认证":   ["safety", "PSE", "UL", "KC", "RCM", "BIS", "TISI", "GPSR", "SASO", "ANATEL", "G-Mark"],
    "电磁兼容":   ["EMC", "FCC", "KCC", "ACMA", "electromagnetic"],
    "有害物质":   ["RoHS", "REACH", "SVHC", "hazardous"],
    "电池法规":   ["battery", "Battery", "lithium", "IEC 62133", "62133"],
    "回收义务":   ["WEEE", "Producer Responsibility", "recycl", "waste"],
    "运输底层":   ["UN 38.3", "UN38.3", "IATA", "transport", "shipping"],
    "标签标识":   ["label", "marking", "UKCA", "标识"],
    "平台准入":   ["Amazon", "platform", "marketplace"],
}
```

**"EPR" 写成 "Producer Responsibility" 这一处，是一次真实 bug 修复的直接产物**：早期版本
直接用缩写 `"EPR"` 作为回收义务分组的关键词，会误匹配标题/摘要里出现的 `"Entrepreneurship"`
（子串包含 `"epr"`，大小写不敏感匹配下命中）——一条与创业/企业家精神相关的欧委会页面被错误
分进了"回收义务"分组。修复方式是把关键词换成完整短语 `"Producer Responsibility"`，既保留
了对 EPR（生产者延伸责任）语义的覆盖，又不会被短子串意外命中。**这条历史教训确立了一条通用
纪律**：新增关键词时要评估该词/词根是否是常见英文单词的子串，宁可用完整短语也不要图省事用
缩写，尤其是2-3个字母的缩写。

**刻意不收录 "CE" 这个关键词**：`"CE"` 两字母词太宽泛（可能出现在任意包含这两个字母的普通
单词里），"marking" 已经能覆盖 "CE marking" 场景的匹配需求，不需要为了多一个关键词而承担
误匹配的风险。这与上一条"EPR"教训是同一条纪律的另一次应用——不是遗漏，是评估后主动放弃。

### 12.6 第-1层（`regulation_id` 精确匹配）的引入背景：一次"弱信号覆盖强信号"的重演与修复

```python
if regulation_id and regulation_list:
    for reg in regulation_list:
        if reg.get("id") == regulation_id:
            cat = reg.get("category", "")
            if cat:
                return _yaml_category_to_report_group(cat)
            break  # 命中id但category为空，视为数据缺失，不当作分类失败继续找
```

`regulation_id` 由 `node_identify` 写入后全程只读（见《RegPilot_过滤架构_技术文档_v2》§2.0"身份一旦
确立，全程只读"这条项目级纪律），是全流程精度最高的身份信号。**这一层是本次分类逻辑重构新增
的最高优先级判定，此前完全没有用到这个字段**——法规号去重合并后，存活条目的标题可能变成合并
候选里 confidence 更高的那条（例如修订案"Directive 2022/2380"替代原法规"2014/53"标题，见
`dedupe_by_identity()`/`_completeness_rank()`，权威归属《RegPilot_过滤架构_技术文档_v2》§2.1），此时
第0/1层依赖的标题/法规号字符串匹配会失效（标题变成了修订案的，法规号也可能不同），但
`regulation_id` 本身从未变过。此前的分类逻辑完全没有检查这个最强信号，等于让"弱信号覆盖
强信号"这个 `node_validate.py` 早就修复过的同类问题（见《RegPilot_过滤架构_技术文档_v2》§1 核心原则2
"弱信号不能覆盖强信号"），在分类这一层重演了一次。补上第-1层之后，即使标题因合并而漂移，
只要 `regulation_id` 未变，分类结果依然稳定正确。

**命中id但`category`字段为空时不继续往下层找**（`break` 而非 `continue`）：这是有意的
"诚实失败"设计——命中了最强信号（身份已确认），但 yaml 里这条法规确实没填 `category`，
说明这是数据录入疏漏，不是分类逻辑本身的问题。继续用标题/关键词/LLM往下猜，反而可能给出一个
和身份信号矛盾的分类结果（比如身份确认是电池法规，标题关键词却误判成安全认证）。正确的处理
方式是让这条法规按"其他"兜底展示（因为 `classify_regulation()` 最终仍会走到关键词/LLM兜底，
因为 `break` 只是跳出内层 `for` 循环，不是提前 `return`），同时通过《RegPilot_检索与规划架构_技术
文档_v2》记录的 `validate_config.py` 校验（未来若扩展该检查项）暴露出这条数据缺口，而不是
用一个可能矛盾的猜测结果掩盖数据问题。

### 12.7 LLM 兜底层（`_CLASSIFY_PROMPT_TEMPLATE`）

仅在前四层均未命中时触发，触发频率低（典型触发场景：Commission work programme、
Access2Markets 通用产品页等，估计占比20-30%，具体比例未做过正式统计）。调用参数显式声明，
不依赖 `llm_client.py` 默认值：`model="deepseek-v4-flash"`（单类别名称输出的纯分类任务，
不需要 `v4-pro` 的推理能力）、`thinking=False`（避免 `reasoning_content` 抢占小 `max_tokens`
预算导致 `content` 为空——与《RegPilot_过滤架构_技术文档_v2》记录过的历史 bug 是同一类问题）、
`temperature=0`（强约束单选任务，减少类别名跑偏概率）、`max_tokens=20`（类别名称最长4~5个
中文字符，留出安全余量）、`call_tag="report_category_classify"`（供成本/中间指标报告按
`call_tag` 分组统计，权威归属《RegPilot_LLM决策审计_技术文档_v2》，本文档不重复其埋点设计）。
返回值不在 `CATEGORY_KEYWORDS.keys()` ∪ `{"其他"}` 范围内、或调用异常时，一律兜底为
`"其他"`——不允许 LLM 输出一个不在预设分组清单里的自由文本类别名污染报告结构。

`ENABLE_LLM_CLASSIFY` 模块级开关（默认 `True`）可以整体关闭第三层，跳过LLM兜底，节省成本/
加快调试——关闭后前四层未命中的条目直接落"其他"分组，不改变分类结果的正确性上限，只影响
"其他"分组的条目数量。

### 12.8 架构边界（本节新增）

- **不要**在 `classify_regulation()` 之外的任何位置（如 `node_plan.py`/`node_validate.py`）
  重新实现法规分类判断——这是唯一权威实现，五层优先级顺序不可颠倒，尤其是第-1层
  （`regulation_id` 精确匹配）必须排在最前面，否则会重演12.6节描述的"弱信号覆盖强信号"问题。
- **不要**让 `_yaml_category_to_report_group()` 的映射表和 yaml `category` 字段的可选值
  失去同步——`markets.yaml` Schema 权威注释块（权威归属《RegPilot_检索与规划架构_技术文档_v2》）
  新增/修改 `category` 可选值时，需要同步检查这张映射表是否需要补一行，否则新的 yaml
  `category` 值会静默落到"其他"分组。
- **不要**为了让第0/1层"多命中几条"而放松标题子串匹配的双向包含逻辑，或引入模糊相似度
  匹配——分类判定的代价是"分错组"（用户在错误的章节标题下看到某条法规），比检索侧的近似
  标题聚类（合并候选，权威归属《RegPilot_过滤架构_技术文档_v2》§2.1）代价更低但也更没有必要放松
  精确匹配的门槛，字符串双向包含已经足够宽松。
- **不要**往 `CATEGORY_KEYWORDS` 里添加短于4个字符、且不是专有名词/法规缩写的关键词——参考
  12.5节"EPR"教训，评估子串误匹配风险是新增关键词前的必要步骤。

---

## 十三、行动建议生成流水线（本次新增章节）

### 13.1 两层结构总览："模板骨架 + LLM 润色"

第四部分行动建议由 `generate_action_suggestions()` 产出，采用两层结构，不是让 LLM 直接读
法规清单自由发挥：

```
_build_report_findings(reflect_log)          ← 第一层：确定性事实骨架（纯函数，不调LLM）
        │
        ▼
ACTION_PROMPT_TEMPLATE.format(..., report_findings=...)
        │
        ▼
ask_regpilot(..., temperature=0.3, thinking=True, reasoning_effort="high")   ← 第二层：LLM润色
        │
        ▼
_postprocess_action_suggestions()             ← 后处理：格式校验+风险标注+截断兜底
        │
        ▼
(final_text, report_truncated)
```

**为什么不让 LLM 直接读原始法规清单生成建议**：`reflect_log` 记录的"哪些法规补全失败被
移除""哪些核心法规检索全程0结果""哪些强制保留占位"这类异常信号，是行动建议里最需要被
准确传达的部分（用户最该优先处理的往往正是这些"系统没能确认清楚"的条目），如果完全交给
LLM 自己从法规清单里判断"哪些值得关注"，容易漏掉这些通过状态字段间接编码的信息（LLM 看到
的是文本化的法规名称列表，不天然知道"这条是二次搜索都没找到来源的"）。`_build_report_
findings()` 把这类确定性事实预先提炼成结构化文本骨架，LLM 只负责组织语言、补充行业经验，
不允许凭空编造"异常发现"本身。

### 13.2 `_build_report_findings()`：从 `reflect_log` 提取事实骨架

按优先级从高到低提取四类信号（数据源均为 `reflect_log`，判定条件与 §三
`categorize_reflect_log()` 描述的分类口径**不完全相同**——见13.2.1节的边界说明）：

| 提取顺序 | 判定条件 | 语义 |
|---|---|---|
| 1 | `action=="not_found"` 且 `not kept` | 补全失败、已从报告正文移除，需人工通过官方渠道补充核实 |
| 2 | `action=="missing_placeholder"` | 规划核心法规检索与补全全程0结果，报告中已标注但无原文链接 |
| 3 | `action=="not_found"` 且 `kept` 且非 `is_forced_retain` | 来源可信但时效存疑，已保留在报告中，建议人工核实 |
| 4 | `action=="not_found"` 且 `kept` 且 `is_forced_retain` | 核心法规两轮搜索均失败、按预设清单强制保留，来源可信度低，需单独提醒用户务必自行核实 |

四类均为空时返回固定文案 `"（本次检索结果质量良好，无异常发现）"`，不是空字符串——ACTION_
PROMPT_TEMPLATE 里 `{report_findings}` 占位符需要一个有意义的输入，空字符串会让 prompt
显得像是漏填了这一段。

#### 13.2.1 与 `categorize_reflect_log()` 判定口径的差异（刻意，不是漏同步）

`_build_report_findings()` 不调用 §三 描述的 `categorize_reflect_log()`，而是在函数内部
独立对 `reflect_log` 做过滤——这是本文档目前唯一一处"没有复用单一权威分类函数"的地方，
需要单独说明为什么不违反"单一权威来源"原则（第二节已确立的核心约束）：

`categorize_reflect_log()` 产出的是**面向正文/概览渲染**的分类（`replaced_survived`/
`not_found_kept`/`forced_retain_kept` 等，见§三），其中"是否存活"（`survived_final_
dedup`）是关键判定维度之一——正文渲染只关心"最终活下来、真的出现在报告里"的条目。而
`_build_report_findings()` 服务的是"给LLM一份诊断异常的事实清单"，**不需要**"是否存活
过法规号去重"这个维度——即使一条`not_found`记录后来在法规号去重时被合并掉（不再对应一个
独立的正文条目），它"曾经补全失败过"这个事实依然值得写进行动建议的诊断骨架里（比如提醒
用户"这类法规存在补全困难，建议重点关注"），不应该因为去重结果而被过滤掉。这是两个不同
消费目的对同一份 `reflect_log` 做的不同切片，不是重复实现同一件事——**如果未来这两处判定
条件出现拆分需求之外的意外趋同或矛盾，才需要考虑抽取共享逻辑；目前保持独立是有意的设计，
不是待办事项**。

### 13.3 `[[reg:REGULATION_ID]]` 精确标记：风险标注与LLM解耦

**问题背景**：行动建议提到某条具体法规时，需要附加风险提示（"⚠️涉及条目建议人工核实"这类
措辞），但如果这句提示由LLM自己判断"要不要写、写成什么样"，会产生两个问题：① 同一严重
等级的措辞可能在不同建议里表述不一致；②LLM 可能遗漏本该标注的条目，或误标不该标注的条目。
解决方式是把"判断风险等级、生成措辞"这件事完全从LLM职责里拿走，改成程序化的反查机制。

**LLM 侧的唯一职责**：在提及某条法规时，紧跟着插入 `[[reg:REGULATION_ID]]` 标记
（`REGULATION_ID` 取自法规清单或异常发现中标出的原值，逐字复制，不翻译不改写）。这些标记
"仅供系统内部做精确匹配，最终不会展示给用户"——prompt 里显式告知 LLM 不需要考虑标记本身
是否影响可读性，降低LLM为了"让输出更好看"而擅自调整/省略标记的概率。

**后处理侧的反查机制**（`_postprocess_action_suggestions()`）：

```python
tags = _REG_TAG_PATTERN.findall(line)          # 提取 [[reg:ID]] 标记
line = _REG_TAG_PATTERN.sub("", line).rstrip()  # 从展示文本里剥离标记本身
...
hit_severities = {id_severity[t] for t in tags if t in id_severity}
for severity_key, suffix_text in ACTION_SEVERITY_SUFFIX:
    if severity_key in hit_severities:
        matched_suffix = suffix_text
        break  # 命中最高优先级即停止，不叠加多个标注
```

`_collect_severity_id_sets()` 汇总 `regulation_id → 风险等级` 的精确映射，四档优先级从低
到高依次赋值、后写覆盖前写（保证一个 id 若命中多档时最终落在最高优先级）：

```
attention < standard_interpretation < forced_retain < missing_source
```

`ACTION_SEVERITY_SUFFIX` 是唯一的措辞来源——四条预设文案与四档风险等级一一对应，**所有
行动项末尾的风险提示只能来自这张表**，不允许LLM或任何渲染路径自行拼写标注文字，从机制上
保证同一严重等级的措辞完全一致（这与《RegPilot_过滤架构_技术文档_v2》里"任何数据层信号的展示措辞
必须来自代码而非LLM自由生成"是同一条原则在行动建议层的应用）。

**模糊名称匹配兜底**（`_collect_severity_name_sets()`/`_name_matches()`）：LLM 偶尔可能
违反prompt指令漏加 `[[reg:ID]]` 标记，此时退化为按法规名称模糊匹配（全名匹配优先，退化到
提取"长度≥4的英文词/法规号"这类关键token做部分匹配）。这是"宁可误差，不可漏标"的兜底——
即使模糊匹配可能不如精确ID匹配准确，也好过因为LLM漏打标记就让该条建议完全不标注任何风险
提示。**主路径始终是精确ID标记**，模糊匹配只在 `tags` 为空时才会被触发。

**剥离LLM残留的旧式手写标注**（`_LEGACY_SUFFIX_PATTERN`）：正则匹配并清除LLM可能违反
prompt指令、自行残留的旧式手写风险提示（如"（建议核实）"），避免和系统统一添加的
`ACTION_SEVERITY_SUFFIX` 重复出现在同一行。这条防护针对的是LLM"没完全遵守指令、习惯性
加了一句"的情况，不是说这类情况经常发生，而是"万一发生"时不应该产生视觉上重复的展示效果。

### 13.4 `was_truncated`：预算爬升重试与截断兜底

**问题背景（一次真实的截断bug）**：`thinking=True` 模式下 `reasoning_content` 和正文共用
`max_tokens` 预算，此前的真实故障是 `4096` 预算在某次推理里被 `reasoning` 挤占，正文恰好
在 `[[reg:ID]]` 标记闭合前被截断——`content` 非空但不完整，此前的诊断逻辑只捕获"`content`
为空"的截断，捕获不到这种"部分内容"截断，问题被悄悄吞掉直接进了报告。

**修复：预算爬升重试**（`_ACTION_MAX_TOKENS_LADDER = (4096, 6144, 8192)`）：

```python
for i, budget in enumerate(_ACTION_MAX_TOKENS_LADDER):
    suggestions, finish_reason = ask_regpilot(..., max_tokens=budget, return_meta=True, ...)
    if finish_reason != "length":
        break   # 正常结束（或调用彻底失败），不再往上爬升预算
    ever_truncated = True
    ...
```

通过 `return_meta=True` 拿到 `finish_reason`，命中 `"length"` 就判定为不可信结果，用更高
的 `max_tokens` 重试，而不是把半截文本直接交给后处理。`ever_truncated` 独立于最终
`finish_reason` 记录——即使最后一次重试成功恢复了完整内容，只要爬升过程中任意一次命中过
`"length"`，这次生成就被标记为"曾经不可信"，这个事实本身值得被指标记录下来（哪怕最终靠
重试兜底成功了）。

**最后一档仍截断时的兜底**（`_postprocess_action_suggestions(was_truncated=True)`）：截断
必然发生在生成的最后位置，只有最后一行（很可能是半截的）不可信，之前已完整生成的行不受
影响——整行丢弃最后一条可能不完整的建议，而不是依赖正则清理残留标记去"猜"哪部分是完整
内容。`_DANGLING_TAG_PATTERN`（匹配行尾任意不完整的 `[[`/`[[reg:`/`[[reg:half_id` 前缀）
是双重保险——即便 `was_truncated` 探测失效（如 API 未如实上报 `finish_reason`），仍能清理
掉裸露的未闭合标记，确保不会把 `[[reg:` 这种残片原样展示给用户。

**`report_truncated` 写回 State，供 `metrics_collector.py` 统计**：`generate_action_
suggestions()` 返回 `(final_text, was_truncated)` 二元组，`node_report()` 把第二项写入
`state["report_truncated"]`，作为回归哨兵指标（权威归属《RegPilot_测试与指标体系_技术文档_v2》
`TestReportIntegrity`），不需要人工肉眼扫 `report.md` 找未闭合的 markdown。这条字段与
§二"数据源"表格里未列出的第五类信息（"LLM生成过程本身的质量信号"）有关，但 `report_
truncated` 是唯一一个从"生成过程"渗透进最终 State 的信号，其余生成质量问题（如fallback
降级）不产生任何可持久化的标志位，仅体现在报告正文的固定提示文案里（见13.5节）。

### 13.5 Fallback 模板降级：与"截断"是两种不同的故障类型

LLM 调用异常，或返回空内容时，`generate_action_suggestions()` 降级为纯模板拼接——按
`normal_items`/`attention_items`/`removed_items` 的计数生成固定句式的行动建议（如
`"**[优先认证]**：共检索到 N 条有效法规，建议按报告第二部分的法规清单逐项确认认证状态。"`），
不调用任何LLM。

**Fallback 路径明确返回 `was_truncated=False`**——这是刻意的区分，不是遗漏：`"LLM不可用
降级到模板"` 和 `"输出被截断"` 是两种性质完全不同的故障（前者是"这次生成完全没有真实LLM
产出"，后者是"LLM确实产出了内容，但内容不完整"），如果 fallback 场景也标记
`report_truncated=True`，会让 `metrics_collector.py` 把"LLM服务不可用"误判成"输出被截断"
这两个本该分开追踪的健康度信号混为一谈。

Fallback 文案开头固定加一行提示 `"_（注：行动建议由模板生成，LLM 服务暂时不可用）_"`，对
用户透明说明当前建议不是LLM生成的——与本项目"数据层信号必须在展示层可见"这条核心原则
一致，即使是"生成方式本身降级了"这件事，也不应该对报告读者隐藏。

### 13.6 与 `node_compare.generate_conflict_warnings()` 的关系：反幻觉护栏模式的复用源头

`node_compare.py` 的跨市场警示文案生成函数 `generate_conflict_warnings()`（权威归属
《RegPilot_编排层架构_技术文档_v1》§4.4）在自己的文档字符串里明确写着"复用
`node_report.generate_action_suggestions()` 同一套反幻觉护栏模式（system_prompt 强制
'不得引用清单外内容、不得编造数字'）"——**本节描述的两层结构（事实骨架+LLM润色）+
system_prompt 强约束这套模式，是这类"LLM组织已有结构化数据成文案"场景在本项目里最早的
落地，`node_compare.generate_conflict_warnings()` 是后来者对同一模式的复用，不是本节反过来
参考了 `node_compare.py`**。理解这条先后关系有助于判断未来新增类似"LLM把结构化数据组织成
可读文案"的场景时，应该以哪一处实现作为参照模板：`generate_action_suggestions()` 的两层
结构+反幻觉护栏才是这套模式的原型。

两者的关键差异（避免误以为可以完全照搬）：本节描述的 `[[reg:ID]]` 精确标记+程序化风险
反查机制，是 `generate_action_suggestions()` 独有的、`generate_conflict_warnings()` 并未
采用同款机制——后者的护栏更简单（只要求"不得引用清单外内容/不得编造数字"，不涉及给每条
警示反查风险等级并追加统一措辞），因为跨市场警示文案的引用对象（法规名称+市场代码+状态）
本身已经足够明确，不需要额外的ID标记反查层。这个差异不是疏漏，是两个场景本身对"精确追溯
到具体条目"的需求强度不同。

### 13.7 架构边界（本节新增）

- **不要**让 LLM 自己判断行动建议里该不该加风险提示、加什么样的提示文案——`ACTION_
  SEVERITY_SUFFIX` 是唯一措辞来源，任何新增的风险等级都应该走"新增判定条件 → 新增
  `_collect_severity_*_sets()` 归类逻辑 → 新增预设文案"这条路径，不允许在 prompt 里要求
  LLM"自己判断要不要提醒用户"。
- **不要**在 fallback 降级路径里返回 `was_truncated=True`（或反过来在真实截断场景返回
  `False`）——两者是完全不同的故障类型，混淆会污染 `metrics_collector.py` 的健康度统计
  口径（详见13.5节）。
- **不要**为了让LLM"少受约束、多发挥"而放宽 `[[reg:ID]]` 精确标记的要求，改成纯粹依赖
  `_name_matches()` 模糊匹配——模糊匹配是兜底，不是设计目标，精确ID标记始终应该是LLM侧的
  首要要求。
- **不要**把 `_build_report_findings()` 的判定条件"顺手"改成直接调用 `categorize_reflect_
  log()`——两者服务不同消费目的（13.2.1节已说明差异），除非未来出现真实的判定口径矛盾，
  否则保持两处独立实现是有意为之，不是技术债。
- **不要**假设 `node_compare.generate_conflict_warnings()` 和本节描述的机制是同一套
  实现——两者只是共享设计哲学（反幻觉护栏），具体的标记/反查机制并不通用，混淆会导致
  维护时在错误的文件里找错误的函数（详见13.6节）。