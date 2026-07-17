# RegPilot Reporting 统计体系 技术文档

范围：仅覆盖报告展示层（第一部分概览表 / 第二部分正文分组 / 第三部分补全说明明细）的统计口径与一致性保证机制，不涉及法规如何被过滤/判定（见《RegPilot_过滤架构_技术文档》），不涉及测试/指标采集（见《RegPilot_测试与指标体系_技术文档》）
涉及文件：`report_summary_utils.py` / `reflect_log_utils.py` / `node_report.py` / `node_reflect.py`（`reflect_log`/`reflect_funnel` 写入侧）/ `state.py`

---

## 一、问题背景

报告的统计数字来自两类完全不同的原始数据：

- **条目维度**：`supplemented_regulations`（`RegulationItem` 列表），每条记录一个法规的最终状态、可信度、各类标记字段（`is_forced_retain`/`source_category`/`is_anchor_source` 等）
- **日志维度**：`reflect_log`（补全节点产出的过程流水账），记录每条条目在二次搜索阶段发生了什么（替换/丢弃/强制保留/跳过等）

这两类数据在报告里被**三个不同位置**同时消费：第一部分概览表的统计数字、第二部分正文按状态分组渲染、第三部分补全说明的明细列表。此前这三处各自实现了一套判定条件（如各自手写 `r["action"] == "replaced"` 或 `is_forced_retain and source_category == ...` 的组合判断），一旦某个分类规则需要调整，很容易漏改其中一处，导致概览表与正文明细的数字互相对不上——这类"同一件事有两个不同答案"的问题，比明显的报错更难发现，也更损害报告的可信度。

`report_summary_utils.py` 与 `reflect_log_utils.py` 是这个问题的根治方案：把"条目该怎么分组""日志该怎么分类"这两套判定规则各自收拢成唯一的纯函数，报告里的一切统计数字和渲染分组，只准调用这两个模块产出的结果，不允许在 `node_report.py` 内重新手写任何独立的过滤条件。

---

## 二、架构总览：两个数据源维度

```
                    supplemented_regulations          reflect_log
                    (RegulationItem 列表)              (处理过程流水账)
                            │                                │
                            ▼                                ▼
              categorize_active_regulations()      categorize_reflect_log()
              （report_summary_utils.py）            （reflect_log_utils.py）
                            │                                │
                            └───────────┬────────────────────┘
                                        ▼
                          build_report_summary_stats()
                          （report_summary_utils.py，
                           内部调用上面两个分类函数）
                                        │
                                        ▼
                          node_report.py 三个消费点
              ┌─────────────────────┼─────────────────────┐
              ▼                     ▼                     ▼
      第一部分：概览表           第二部分：正文按       第三部分：补全说明
      （数字统计）              状态分组渲染            （reflect_log明细）
```

**关键约束**（`report_summary_utils.py` 文件头原文）：概览表用到的每一个数字都必须来自 `build_report_summary_stats()`，`node_report.py` 里不允许再对 `regulations`/`reflect_log` 做任何独立的 count/filter 来产出概览数字。第二部分正文分组同样只能调用 `categorize_active_regulations()`，不允许重新手写 `is_forced_retain`/`source_category` 的组合判断。

---

## 三、`categorize_reflect_log()`：日志维度唯一分类源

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

两者共同的语义是"核心法规最终没有可靠来源，强制保留占位提醒用户"，只是触发路径不同（前者是"搜了但没搜到",后者是"从头到尾就没搜到过任何东西"）。合并成同一个展示分组，避免用户需要分别理解两种"强制保留"的差异。

### 3.5 三处独立调用，不需要改造为共享结果

`categorize_reflect_log()` 在一次报告生成过程中被独立调用三次：`node_reflect.py` 生成漏斗表一次，`build_report_summary_stats()` 内部一次，`node_report.render_reflect_log()` 渲染第三部分明细一次。

这是纯函数的合理用法，**不构成技术债，不需要改造为"只调用一次、结果作为参数传递"**：三处调用方传入的是同一个 `reflect_log` 列表，函数无副作用、不依赖任何外部状态，必然返回内容完全相同的分类结果，不存在"三处结果不一致"的风险。数据量级是几十到上百条记录，重复计算的性能开销可以忽略。反过来，如果强行改造成共享结果传递，需要在三处调用方之间新增参数传递路径，`render_reflect_log()` 等函数将无法再独立于调用链单独测试，是一次没有必要的额外耦合。

---

## 四、`categorize_active_regulations()`：条目维度分组唯一来源

### 4.1 分组优先级

对 `active_regs`（`status` 为 `normal` 或 `attention` 的条目）按四个组别切分，**互斥优先级**：

```
forced_retain > standard_interpretation > normal_attention
```

`normal` 单独一组，与上述三组不重叠——`normal` 条目不可能是 `forced_retain` 或 `standard_interpretation`，这一点由 `node_reflect`/`node_validate` 的写入逻辑保证（`forced_retain` 条目的 `status` 恒为 `attention`，见第五节 5.4）。

| 分组 | 判定条件 |
|---|---|
| `normal` | `status == "normal"` |
| `forced_retain` | `is_forced_retain == True` |
| `standard_interpretation` | `status == "attention"` 且非 `forced_retain` 且 `source_category == "standard_interpretation"` |
| `normal_attention` | `status == "attention"` 且非 `forced_retain` 且 `source_category != "standard_interpretation"` |

### 4.2 唯一权威来源约束

`node_report.py` 第二部分正文分组渲染（📘 标准释义来源 / ⚠️ 建议核实条目 / 🔴 强制保留占位）与第五节的概览计数（`forced_retain_count`/`standard_interpretation_count` 等），**共享同一次 `categorize_active_regulations()` 调用结果**（`assemble_report()` 内部先调用一次，取出的四个分组变量同时用于渲染和传入 `build_report_summary_stats()` 的内部逻辑）。任何调用方都不允许重新手写这个组合判断，这是"问题5/6/7"（概览与正文数字对不上）的根本解法。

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

### 5.2 `review_count` 三分拆解

`needs_human_review` 有两条互斥触发路径（详见《过滤架构技术文档》§2.2），性质完全不同，混在一个数字里会让概览表文案失真：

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

> `forced_retain` 完整的设计动机、否决权归属、与 `identity_protected`/`is_anchor_source` 等相邻字段的边界规则，见《RegPilot_过滤架构_技术文档》§2.3（二次补全阶段实现）与 §4（架构边界，"不要让 identity_protected 与 forced_retain 混淆"等约束）。

### 5.5 `confidence_capped_count` 与 `identity_protected` 的互斥关系

`score_detail.confidence_capped` 为真时，代表当前展示的 `confidence` 数字已按 `HUMAN_REVIEW_CAP`（74）封顶，不是加权公式的真实产出，触发原因共三种（详见《过滤架构技术文档》§2.2"封顶三兄弟"）：身份保护降级（`identity_protected`）、语言壁垒（`needs_human_review`）、LLM 解析失败。

`identity_protected_count` 已单独有一行概览展示（🛡️），因此 `confidence_capped_count` **显式排除** `identity_protected == True` 的条目，只统计另外两种封顶原因（语言壁垒/解析失败），避免同一条目在概览表里被两行重复计数。

---

## 六、一致性保证机制

### 6.1 三处消费点共享同一份计算

| 消费点 | 使用的函数 |
|---|---|
| `node_reflect.py` 漏斗表（`funnel_steps`） | 直接调用 `categorize_reflect_log(reflect_log)` |
| `node_report.py` 概览表（第一部分） | `build_report_summary_stats()`（内部调用 `categorize_active_regulations()` 与 `categorize_reflect_log()`） |
| `node_report.py` 正文分组（第二部分） | `categorize_active_regulations()`（与概览表共享同一次调用结果） |
| `node_report.py` 明细列表（第三部分） | `categorize_reflect_log(reflect_log)` |

四处消费点归根结底只依赖两个纯函数，任何分类规则的调整只需要改这两个函数内部实现，不需要在 `node_report.py`/`node_reflect.py` 里同步修改多处过滤条件。

这套共享机制目前有端到端回归测试兜底：`test_regression.py::TestFunnelConsistency` 验证同一次真实运行里，漏斗表与概览统计确实读到相同数字（含一条工程化构造"确实发生替换"场景的非平凡断言，避免验证退化成 0==0 的平凡相等），详见《RegPilot_测试与指标体系_技术文档》§6.2。

### 6.2 `survived_final_dedup` 回填

`reflect_log` 的即时记录（补全循环内 `_handle_found_branch()`/`_handle_not_found_branch()` 写入）反映的是"候选级快照"——一条记录写着"已替换为 normal"，不代表这个候选最终真的出现在正文里，它仍可能在后续的**法规号去重**（`dedupe_by_identity()`）阶段被同一 `regulation_id` 下更高分的候选合并掉。

因此 `node_reflect()` 主函数在完成法规号去重后，回填 `survived_final_dedup` 字段：取去重后最终结果集合的 `source_url` 集合，逐条比对 `reflect_log` 里带 `source_url` 且实际可能被追加进 `final_list` 的记录（`replaced`/`replaced_no_upgrade`/`not_found` 且 `kept=True`），标记其是否真的存活。`categorize_reflect_log()` 的 `*_survived` 系列字段依据这个回填结果过滤，保证展示给用户的"已替换"清单里，每一条都确实能在正文中查到对应条目。

`title_dedup_merged` 记录不参与这次回填（见 3.2），因为它描述的是聚类分组这一步本身，不对应一个"是否存活"的正文条目。

### 6.3 与 `metrics_collector.py` 的边界声明

`metrics_collector.py` 属于测试与指标体系文档定义的"轨道B：业务监控"，与本文档描述的报告展示层统计**是两条刻意独立的机制**，不共享 `categorize_active_regulations()`/`categorize_reflect_log()`。这不是遗漏，而是既定架构分工：`report_summary_utils.py` 回答"这次报告该怎么展示"，`metrics_collector.py` 回答"系统长期运行的统计趋势是什么"（如跨 run 的核心法规覆盖率均值），两者服务的问题不同，指标口径的权威定义各自独立（"指标定义单一权威来源：`metrics_collector.py` 是指标口径的唯一实现，其余脚本只读不重算"）。

完整的两条轨道隔离设计动机，见《RegPilot_测试与指标体系_技术文档》§二、§五。

---

## 七、已知限制与待办

目前没有需要记录的限制或待办事项。此前排查中曾怀疑"人工核实锚点条目二次搜索失败时可能残留 `expired` 状态混入报告"，经核实 `node_validate.py` 对 `is_anchor_source=True` 的条目有硬性前置短路（跳过评分，`status` 恒为 `attention`），该问题不成立，不构成实际限制。
