# RegPilot 过滤架构 技术文档

版本：v2　日期：2026-08　范围：node_validate / node_identify / node_reflect / node_report / report_summary_utils / reflect_log_utils

**文档目的**：说明检索结果如何从"原始搜索结果"逐层过滤为"报告可信条目"，记录每一层的判定逻辑、否决权归属、以及每条设计决策"为什么这么做、否决了什么替代方案"。这是后续debug和迭代时判断"某个设计是不是有意为之"的依据，不是版本变更日志。

**与 v1 的结构差异说明**（帮助读者理解为什么文档变了，不是变更日志，只陈述当前事实）：本次升版新增三块内容，均为 v1 成文之后代码侧新增的、落在本文档权威范围内的机制——

1. **第4层（node_reflect）的二次搜索主循环已从"非空即停"升级为 gap-driven 单步重试**（原 §2.3 整体重写为新 §2.3）：LLM 先诊断这次结果具体缺什么类型的信息，再据此拼接有针对性的新查询词重试一次，"足够"的判定标准也从"有结果就行"收紧为"确实升级为 normal"。这是本节点当前最核心的行为，v1 完全没有记录。
2. **disputed_threshold 三态判断对 relevance 打分身份上下文注入产生的覆盖效果**（新增 §2.2.1）：这是消费侧说明，不重复定义三态判断本身的计算逻辑——计算权威在《输入解析与澄清架构技术文档》的 `evaluate_disputed_threshold()`，本文档只说明 `node_validate.py`/`node_reflect.py` 如何读取已确认结果、如何影响 disputed 展示模板的选择。
3. **node_deep_dive.py 作为独立于五层过滤模型之外的信息层，其产出如何渗透进第5层报告展示**（新增 §2.4.1）：deep_dive 数据不参与任何过滤判定，只在 `node_report.render_regulation_item()` 内追加一个展示区块，本文档只声明这条边界，不展开 deep_dive 内部的 sufficiency 判断循环——那部分留给尚未成文的《Deep Dive与决策支持架构技术文档》。
4. **补齐内容缺口**（新增 §2.0）：`node_identify.py` 的核心三层判定逻辑（源头标签直通 / 正则提取法规号匹配 / 未识别显式置空），此前只在架构总览图里带过一句，正文从未展开。 §2.1 详细展开的"近似标题聚类"实际上是 `node_identify.py` 之外、由 `node_reflect.py` 调用 `dedupe.py` 触发的独立机制（详见 §2.0 末尾的边界澄清），不能替代对 `node_identify.py` 自身三层逻辑的说明——这正是本次审核发现的缺口本身。

v1 其余部分（第0/0.5/1层、`determine_status()` 六条硬规则、fast/full 双档路由表、"封顶三兄弟"、近似标题聚类、报告展示层单一权威来源约束）经本次核对与当前代码逐条一致，未改动，本文档原样保留，不重新措辞。

**与其他文档的边界**（本次升版新增，避免读者误以为本文档覆盖了它实际不覆盖的内容；完整的六份文档分工地图见 §6）：
- `disputed_threshold` 三态判断本身（`evaluate_disputed_threshold()` 的实现细节、`node_attribute_gateway` 如何驱动多轮追问）由《RegPilot_输入解析与澄清架构_技术文档_v1》权威定义，本文档只说明 `node_validate`/`node_reflect` 如何**消费**已确认结果做打分模板切换。
- `applies_when`/`disputed_threshold` 二次过滤本身（法规清单在 `node_plan` 阶段如何被两道闸门收窄）、`node_input.py` 的市场/品类字符串归一化，由《RegPilot_检索与规划架构_技术文档_v2》权威定义，本文档只说明过滤后进入 validate/reflect 的条目已经是收窄后的清单，不重复过滤逻辑。
- `node_deep_dive.py` 内部的 sufficiency 判断循环、disputed 抑制三态、成本/幻觉护栏，由《RegPilot_DeepDive与决策支持架构_技术文档_v1》权威定义，本文档只声明"它的产出如何被报告展示层附加展示"这一条边界。
- 多市场编排（`orchestrator_graph`/`market_branch_worker`/`node_compare` 的 fan-out、跨市场统计对比、优先级排序、结构性冲突探测），由《RegPilot_编排层架构_技术文档_v1》权威定义，本文档完全不涉及跨市场话题——本文档描述的五层过滤模型运行在单市场 `main_graph` 内部，编排层如何调度多个 `main_graph` 实例、如何汇总多个实例各自产出的过滤结果，都不属于本文档范围。

---
 
## 1. 架构总览：五层过滤模型
 
```
┌───────────────────────────────────────────────────────────────┐
│ 第0层：域名/来源准入                    node_retrieve            │
│   include_domains 硬过滤（S/A级主动检索目标）                     │
│   + authority_level(S/A/B/C/U) 兜底评级                          │
│   问题：这条结果的来源值不值得信任？                                │
├───────────────────────────────────────────────────────────────┤
│ 第0.5层：付费标准双轨检索                node_retrieve            │
│   轨道A：人工核实锚点表(known_url_anchors) 优先，未命中退化为        │
│          官方目录页窄查询(catalog_query_map)                       │
│   轨道B：B级权威检测机构解读内容(standard_interpretation)           │
│   问题：IEC/UN等付费标准，如何在拿不到正文的前提下证明其存在与状态？   │
├───────────────────────────────────────────────────────────────┤
│ 第1层：身份归属                         node_identify             │
│   1a 源头标签直通（search_query→regulation_id，检索阶段已确定）      │
│   1b 正则提取法规号匹配（EU/US/BR/IEC/ISO等多格式规则表）             │
│   1c 未识别，显式置 None（不是漏写，是诚实标记）                     │
│   问题：这条结果对应规划清单里的哪条核心法规？（与相关性无关）         │
│                                                                   │
│   本层消费的 regulation_list 已经是《检索与规划架构v2》所述          │
│   applies_when/disputed_threshold 两道闸门过滤后的清单——被排除的    │
│   法规不会出现在这里的匹配依据里，见该文档§2.4/2.5，本文档不重复。    │
│                                                                   │
│   近似标题聚类（同domain内标题相似度/结构性信号判定）不属于本层，     │
│   是 node_identify 完成三层判定之后、node_reflect 调用 dedupe.py    │
│   触发的独立去重机制，详见2.1节末尾边界澄清。                       │
├───────────────────────────────────────────────────────────────┤
│ 第2层：标题关键词前置粗筛 → 评估路由     node_retrieve             │
│   不产出任何判定性字段，唯一输出是 eval_tier="fast"|"full" 路由标签  │
│   fast：title_prefilter_passed=False 且 regulation_id 为空         │
│   full：其余所有情况（含身份已确认、粗筛已过、B/C级来源等）           │
│   问题：值不值得为这条结果的相关性判断花一次pro调用？（纯成本路由，    │
│         不判断"是不是噪音"）                                       │
├───────────────────────────────────────────────────────────────┤
│ 第3层：相关性判定 + 状态判定              node_validate            │
│   评估逻辑（fast/full双档路由、四维度加权）见2.3节                   │
│   disputed_threshold 覆盖对身份上下文模板选择的影响（消费侧）见2.3.1节│
│   determine_status() 是全流程唯一硬否决点，硬规则集见2.3节           │
│   问题：这条结果最终该标 normal/attention/expired？                │
├───────────────────────────────────────────────────────────────┤
│ 第4层：二次补全 + 核心法规兜底             node_reflect            │
│   gap-driven 单步重试编排（2026-07新增，见2.4节）                   │
│   问题：能不能找到更好的替代来源？找不到时如何诚实展示？                │
├───────────────────────────────────────────────────────────────┤
│ 第5层：报告展示                          node_report /             │
│                                          report_summary_utils      │
│   数据层产出的每个信号字段是否都诚实、无歧义地传达给了报告读者？       │
│   deep_dive_results 的展示边界（独立信息层，不参与分组/否决）        │
│   见2.5.1节                                                        │
└───────────────────────────────────────────────────────────────┘
```
 
**核心原则（贯穿全部五层，任何后续迭代不得违反）**：
 
1. **每层只有一个否决权持有者**：唯一硬否决点是 `node_validate.determine_status()`。gap-driven 重试（第4层新增机制）、deep_dive 信息层的加入均不改变这条原则——两者都只影响"要不要再多花一次配额去找更好的来源/更多细节"或"附加展示什么"，不产生第二个否决点。
2. **弱信号不能覆盖强信号**：该原则同时适用于"评估路由"（`eval_tier`）和"最终否决"（`determine_status()` 硬规则二）。relevance 是 LLM 对一段短 snippet 的语义判断，本质是弱信号；`regulation_id`（源头标签直通/正则匹配）是强身份信号，不应被弱信号清零。
3. **YAML是唯一数据源**：市场/法规定义、`disputed` 状态、`PRODUCT_KEYWORDS` 等都只在 `markets.yaml` 里维护，不在节点代码里硬编码判断分支。`disputed_threshold` 三态判断的计算权威同样不在本文档范围内的任何节点里重新实现（见 §2.3.1）。
4. **评估必须真实，成本优化只能作用于评估方式，不能作用于是否评估**：省钱手段是换更便宜的模型和更短的prompt，而不是砍掉评估动作本身。
   **唯一例外**：`is_anchor_source == True` 的条目不适用此原则——这类条目没有"页面正文"可供评估，snippet 是人工核实备注文字，不是法规内容本身，跳过 `score_relevance()` 不是为了省成本，而是因为"评估"这个动作对它而言本来就没有真实对象。相关性判定的依据是人工核实这个动作本身，不是LLM语义判断。**这条例外只适用于 `is_anchor_source=True`，其余所有条目（包括B级来源、二次搜索候选、gap-driven重试产生的新候选）仍必须走真实LLM评估，不得以任何理由扩大短路范围。**
5. **数据层产出的信号必须在展示层可见**：`score_detail`/`RegulationItem` 里任何用于区分条目性质的字段（如 `identity_protected`、`is_forced_retain`、`is_anchor_source`、`source_category`、`confidence_capped`），一旦在数据层写入，就必须在 `node_report.py` 有对应的、视觉上可区分的展示逻辑，不允许"字段存在但无人读取"这种状态长期留存。这一原则同样适用于身份判定层——`identify_log` 里的 `unidentified` 计数、`orphaned` 条目提示（见2.0.3节）本身就是该原则在第1层的落地：一条法规检索到了结果但没能判出身份，不能悄悄消失，必须在终端日志里可见。**本次升版新增两类需要遵守此原则的信号**：① `disputed_threshold_overridden`（LLM决策审计维度，标记这条LLM决策记录对应的法规是否已被数值阈值确认适用，不再走 disputed 展示模板）——该字段的记录格式权威在《LLM决策审计》文档，本文档只保证消费侧正确传递，不在此重复记录格式；② `deep_dive_results` 的 `sufficiency_status` 三态（`sufficient`/`insufficient_capped`/`disputed_suppressed`/`skipped_low_priority`）——`node_report._render_deep_dive_block()` 已实现对应展示（见2.5.1节），该函数内部逻辑权威在 deep_dive 自身文档，本文档只确认"确实被展示了"这条契约成立。
---
 
## 2. 各层实现细节
 
### 2.0 第1层核心机制：node_identify.py（本次新增）
 
**在本节之前需要先澄清一个容易被架构总览图误导的边界**：第一节总览图里的"1a/1b/1c"三行，描述的是"第1层：身份归属"这个**逻辑层**内部的信息流转全貌，不是 `node_identify.py` 这一个**文件**内部的三个函数。`node_identify.py` 自身只实现前两级判定（源头标签直通、正则提取法规号匹配）加一个显式的"未识别"兜底状态；近似标题聚类（原总览图里俗称的"1c"）实际发生在 `node_reflect.py` 调用 `dedupe.py::dedupe_by_identity()` 的时候，晚于 `node_identify.py` 执行，且不产出 `regulation_id`，只影响去重坑位分配（详见 §2.1）。本节只讲 `node_identify.py` 文件本身的三层判定，§2.1 讲近似标题聚类，两节合起来才是完整的"第1层：身份归属"。
 
#### 2.0.1 为什么需要这个独立节点（历史背景）
 
这是 2026-06-30 重构的核心环节。重构前，"这条检索结果属于哪部法规"这个判断分散在 `node_reflect.py` 里用正则从标题/URL反推，而标题格式五花八门（CELEX编号 / 人类可读缩写 / 纯说明性网页标题），导致像 "Radio Equipment Directive (RED)" 这种没有数字的标题提不出法规号，被误判为"非核心法规"在过滤时丢弃——这正是 RED 反复从报告中消失的根因。
 
重构后，身份判定只在这一个节点发生一次，下游节点（validate/reflect/report）只读 `regulation_id` 字段，不再做任何形式的重新推断。这是"身份一旦确立，全程只读"这条项目级纪律（见 `Overview.md` §五）在第1层的具体落地，与 `disputed_threshold_judgments` 只由 `node_attribute_gateway` 写入一次是同一条纪律的两处应用。
 
#### 2.0.2 判定优先级：两层判定，命中即停
 
**第1层：源头标签直通**
 
`node_retrieve.py` 对专项搜索词（`search_query` 来自 `markets.yaml`）搜出的结果，已经在检索阶段直接写入了 `regulation_id`（见《检索与规划架构v2》§2.3 `keyword_regulation_map`，以及 `node_retrieve.py` 的"源头标签资格校验"机制）。`identify_one_item()` 在这一层只是确认透传：
 
```python
if item.get("regulation_id"):
    return item, "source_tag"
```
 
零成本、零误判——身份在生成搜索词的那一刻就已经确定，这里不需要、也不应该重新判断一遍。
 
**第2层：正则提取法规号匹配**
 
对第1层未命中的结果（通常来自 `seed_queries` 通用词，没有唯一归属），复用 `node_retrieve.py` 的 `extract_regulation_number()`，从标题+URL里提取法规号，与 `_build_known_regulation_number_map(regulation_list)` 构建的"法规号→regulation_id"反查表比对，命中则赋值：
 
```python
def _build_known_regulation_number_map(regulation_list: list) -> dict[str, str]:
    number_to_id: dict[str, str] = {}
    for reg in regulation_list:
        reg_id = reg.get("id", "")
        if not reg_id:
            continue
        text = f"{reg.get('name', '')} {reg.get('search_query', '')}"
        reg_num = extract_regulation_number(text)
        if reg_num:
            number_to_id[reg_num] = reg_id
    return number_to_id
```
 
**这张映射表与 `node_plan._build_keyword_regulation_map()` 的区别**（两者容易被误认为是同一件事，必须分清）：
 
| | 覆盖范围 | 匹配方式 |
|---|---|---|
| `node_plan._build_keyword_regulation_map()` | 只覆盖专项搜索词 | 精确字符串匹配（"搜索词字符串→id"） |
| `node_identify._build_known_regulation_number_map()` | 覆盖所有能提取出号码的法规，**包括 `seed_queries` 搜出的结果** | 结构化数字匹配（"法规号→id"），只要标题/URL里有法规号就能命中，不要求该结果来自哪个搜索词 |
 
覆盖范围与 `extract_regulation_number()` 本身一致（该函数的完整规则表见《检索与规划架构v2》§3.5）：EU/UK斜杠格式、EU CELEX、美国CFR、巴西编号/年份格式等。日韩等无数字化格式的法规号无法通过此层识别，是已知的、诚实标注的覆盖盲区，不是bug。
 
**第3层：未识别，显式置 None**
 
前两层都未命中 → `regulation_id` 显式置 `None`，**不是丢弃，是诚实标记"未分类"**。这类结果仍会进入 validate/reflect 流程，只是 `is_planned` 判断为 `False`，走原有的"非核心法规"逻辑路径（`relevance > 0` 才保留）——它们没有被这一层删除，只是没有拿到身份标签，后续每一层是否保留它们，各自独立判断。
 
```python
updated = raw_item_from_dict({**item, "regulation_id": None})
return updated, "unidentified"
```
 
#### 2.0.3 为什么不在这一层做"同 regulation_id 多候选择优"
 
这是 `node_identify.py` 里一条容易被误读为"遗漏"、实际是刻意留白的设计决策，代码注释里有完整论证，本节收录其结论：
 
**根因（2026-07-03定位）**：`node_retrieve` 的"源头标签直通"是按【搜索关键词】打标，不是按【内容相关性】打标——一个专项搜索词搜出的多条结果，即便部分内容与该法规无关（如域名受限时 Tavily 返回的同域名弱相关页面），也会被无差别打上同一个 `regulation_id`。此时 relevance 尚未计算（`node_validate` 还没跑），用 `authority_score` 去重无法区分"真正相关"和"同域名但内容不相关"，曾导致真实 REACH 结果被无关页面挤掉、进而在报告里张冠李戴。
 
**正确的合并时机是 relevance 算出来之后**——`node_reflect.py` 调用 `dedupe_by_identity(..., score_field="confidence")` 承担这个职责，`confidence` 内含 relevance 维度，才有能力正确排除"同域名但不相关"的候选。这与 §2.1 描述的近似标题聚类是同一个 `dedupe_by_identity()` 函数、同一次调用的两种不同判定路径（一种走 `regulation_id` 精确匹配的桶分配，一种走近似标题聚类的兜底桶分配），但触发条件互斥。
 
`node_identify()` 主函数因此只做诊断性提示，不做任何合并动作：
 
```python
multi_candidate_ids = {rid: c for rid, c in id_counts.items() if c > 1}
if multi_candidate_ids:
    print(f"   ℹ️  {len(multi_candidate_ids)} 个 regulation_id 存在多条候选，"
          f"将全部送入 validate 打分，由 reflect 阶段按 confidence 择优：")
```
 
#### 2.0.4 orphaned 条目暴露机制
 
去重后仍无 `regulation_id` 的条目（第3层"未识别"的产出），`node_identify()` 会显式打印出来，而不是让它们悄悄流入下游、最终从报告里消失了才被发现：
 
```python
orphaned = [i for i in identified if not i.get("regulation_id")]
if orphaned:
    print(f"   ⚠️  {len(orphaned)} 条去重后仍无 regulation_id，将按'非规划法规'规则处理：")
    for o in orphaned:
        print(f"      - {format_source_line(o.get('name', ''), o.get('source_url', ''))}")
```
 
这是"数据层产出的信号必须在展示层可见"这条核心原则（§1 原则5）在第1层的落地——只是这里的"展示层"是终端日志而非最终报告，方便开发者在运行过程中就能判断"是不是本该被识别却漏了的重要法规（如 REACH/WEEE）"，而不是等它们从最终报告里悄悄消失了才去猜（这正是 §2.0.1 描述的 RED 历史 bug 的同一类症状，本机制是为了让同类问题下次能被更早发现）。
 
#### 2.0.5 `identify_log` 与统计口径
 
`node_identify()` 为每条结果记录一行 `identify_log`（`{"name", "regulation_id", "source"}`），`source` 取值 `source_tag`/`regex`/`unidentified` 三选一，对应上述三层判定。主函数结束时打印三层各自命中数：
 
```python
print(
    f"✅ 身份解析节点完成 — "
    f"源头直标: {source_tag_count} 条｜"
    f"正则兜底命中: {regex_count} 条｜"
    f"未识别: {unidentified_count} 条"
)
```
 
这份日志目前只服务开发期人工核对，未接入 `metrics_collector.py`/`report_summary_utils.py` 任何自动化统计口径——`identity_match_rate_pct`（见《测试与指标体系v2》轨道B）统计的是 `validated_regulations` 里拥有 `regulation_id` 的条目占比，数据来源是 `node_validate` 消费后的结果，与这里的 `identify_log` 是两个独立的统计现场，口径类似但不是同一份数据，不应混用。
 
### 2.1 第1层扩展：近似标题聚类（`src/utils/dedupe.py`）
 
**模块位置说明**：本节涉及的全部函数原本写在 `node_identify.py` 内，现已迁移至独立模块 `src/utils/dedupe.py`；`node_identify.py` 不再拥有/调用这组函数，只保留 §2.0 描述的身份解析（source_tag直通+正则匹配）职责。这组函数的唯一生产调用方是 `node_reflect.py`（在 `dedupe_by_identity(..., score_field="confidence")` 处调用，去重时机在relevance算出之后，理由见2.4节，以及 §2.0.3 的"为什么不在node_identify这一层做多候选择优"）。
 
**问题背景**：`dedupe_by_identity()` 对"`regulation_id` 缺失+正则法规号提取失败"的条目（即 §2.0.2 第3层的"未识别"产出），若一律退化为按 `source_url` 单独占坑，会导致同一机构页面的标题变体（如某官网首页的不同截断/语言版本）各占一坑，白白触发多次二次搜索、放大 `node_reflect` 层的误关联风险。
 
**判定范围（硬性前提，不可配置）**：只在**同一domain**内比较，跨domain的相似标题一律不参与本层判定——两个国家各有一条"电池技术法规"标题相似度可能很高，但绝对不能合并，这条前提不因任何调优需求放开。
 
**两级判定，命中即停**（对应函数 `_is_near_duplicate_title()` / `_structural_duplicate_signal()`）：
1. **字符串相似度**：仅当两个标题经 `_dominant_script()` 判定为同一文字系统时启用，用token级Jaccard（`TITLE_JACCARD_THRESHOLD=0.78`）+ 字符序列比（`TITLE_CHAR_RATIO_THRESHOLD=0.80`）双指标同时满足才判定为近似重复，判定为"高"置信度。`_dominant_script()` 按Unicode区块表覆盖拉丁/阿拉伯语/中日韩/韩文/泰文等本项目10+市场可能出现的文字系统。
2. **结构性信号**：文字系统不同、字符串相似度天然不可靠时的兜底（如阿拉伯语原文标题 vs 拉丁转写标题），用"同批次检索（`keyword_used`相同）+ 同检索日期（`retrieved_date`相同）"联合命中判定，标记为"中"置信度，供后续复查优先关注。
**阈值校准原则**："宁可漏合并（多花点检索配额），不可错合并（丢失真实法规差异）"，阈值卡在正例最低分与反例最高分之间且偏向反例一侧。
 
**完整度tie-break**（`_completeness_rank()`）：合并时保留内容更完整的一条，排序优先级为 `source_url` 有无 → `snippet` 长度 → 结构化字段命中数 → 标题长度；同一套排序逻辑也用于其他既有dedupe场景的tie-break（`_better_candidate()` 统一了这个比较）。
 
**合并留痕（可审计）**：`dedupe_by_identity(merge_audit_log=[])` 把每次聚类判定（domain/候选标题/命中的簇/判定依据/置信度）追加进传入的列表；`node_reflect.py` 的 `_log_title_dedup_merges()` 把这些记录转换成 `reflect_log` 条目（`action="title_dedup_merged"`），`kept` 字段为 `None`（不是 `False`——这类记录不对应正文独立条目，语义上不是"丢弃"）；`categorize_reflect_log()` 有对应的 `title_dedup_merged` 分类；`node_report.py` 有对应展示块；`report_summary_utils.py` 有对应的 `title_dedup_merged_count` 概览统计。
 
**已知局限**：合并审计记录里的"当初判定相似时的对照标题"，不保证是最终择优后的胜出者（3条以上候选聚类时可能不同）——审计时需要对照正文条目的 `merged_from` 字段一起看，两者不是同一件事的重复展示。
 
### 2.2 与 §2.0/§2.1 的分工小结
 
第1层的完整数据流：`node_identify()` 先跑两层规则判定（§2.0.2），产出 `regulation_id`（可能为 `None`）；下游 `node_reflect.py` 在 relevance 算出之后调用 `dedupe_by_identity()`，此时对**有** `regulation_id` 的条目做同ID多候选择优（呼应 §2.0.3 留白的判断），对**无** `regulation_id` 的条目做近似标题聚类兜底（§2.1）。两条路径共用同一个函数、同一次调用，但触发条件互斥，不要把它们理解成两个独立的调用现场。
 
### 2.3 第3层：相关性判定 + 状态判定（`node_validate.py`）
 
**2.3.0 语义相关性评分机制（`score_relevance()`，fast/full双档路由 + 身份注入）**
 
本小节说明 relevance 分数（0/30/60/100四档）本身是怎么打出来的；打完分之后如何据此否决/封顶，见下方"硬规则集"和"封顶三兄弟"。
 
*fast/full 双档路由*（"弱信号不能覆盖强信号"原则在成本路由层的体现，见第1节核心原则2）：
 
| `title_prefilter_passed` | `regulation_id` | 通道 | 说明 |
|---|---|---|---|
| False | 空 | **fast**（`MODEL_FAST`） | 唯一触发fast的组合 |
| False | 非空 | full（`MODEL_FULL`） | 强身份信号覆盖弱粗筛信号 |
| True | 空 | full | 粗筛通过，无需省成本 |
| True | 非空 | full | 原有行为，向后兼容 |
| （`node_reflect.py` 二次搜索/gap-driven重试） | — | **恒定 full** | `raw` 不带上述两字段，代入公式恒为False；有意设计（二次确认应更严谨），非字段遗漏 |
 
fast 解析失败不给兜底值，直接升级 full 重评，不允许静默降级；两通道输出同一套1/2/3/4量表，不产出代理数值。
 
*身份上下文注入（`_build_identity_context()`）*：纯函数，无LLM调用，可独立单测（`TestIdentityContextTemplate`）。`regulation_meta` 来自 `config_loader.get_regulation_meta(market, regulation_id)`，`node_validate` 主循环与 `node_reflect.reflect_one_item()` 两处调用口径一致（后者用外层 `item` 的身份查表，与 `raw` 本身是否带 `regulation_id` 是两件独立的事，互不影响路由判断）。为 `None` 时 `identity_context` 渲染为空字符串，prompt 与未接入前逐字节一致。
 
*disputed 特例（LVD_2014_35案例）*：
 
| 法规状态 | 模板 | 措辞倾向 |
|---|---|---|
| 非disputed（如EMC/WEEE） | `IDENTITY_CONTEXT_TEMPLATE` | 引导"适用性已确认，应选1" |
| `status: disputed`（如LVD），且未被数值阈值确认适用 | `IDENTITY_CONTEXT_DISPUTED_TEMPLATE` | 仅确认身份，不引导选1，允许摘要支持时选2/4 |
| `status: disputed`，但已被数值阈值确认适用（见2.3.1节） | `IDENTITY_CONTEXT_TEMPLATE`（`status`已被覆盖为`None`，等同非disputed） | 与非disputed法规一致，引导选1 |
 
原因：disputed法规（如LVD电压阈值不覆盖低压设备）判出 `relevance=0` 可能本身就是正确判断而非LLM误判；若套用引导选1的模板，会把合理的谨慎判断强行掰成误判。第三种情况（详见2.3.1节）是这条设计原则的自然延伸——一旦"是否适用"这件事已经被结构化数值判断确定，就不再需要 relevance 打分环节继续用语义猜测的方式谨慎处理，应当当作普通已确认法规对待。
 
**与 `identity_protected`（本节后文"封顶三兄弟"）的关系**：同一条身份信号在评分流水线前后两环节的应用——本小节是**打分前**（影响 relevance 本身的prompt引导）；`identity_protected` 是**打分后**（`relevance<=0` 时的封顶/降级）。两者配合而非重复：前者让LLM有机会给出合理低分，后者保证低分不会导致核心法规被直接丢弃。
 
**2.3.1 disputed_threshold 覆盖机制：对身份上下文模板选择的影响（消费侧）**
 
**权威边界声明**：本节只说明 `node_validate`/`node_reflect` 如何**消费** `node_attribute_gateway`（`parse_graph` 内部节点，运行于 `plan` 之前）产出的判断结果，不重新定义三态判断本身。`evaluate_disputed_threshold()` 的完整实现（单阈值两段式判断、三态语义、多轮追问机制）权威定义在《RegPilot_输入解析与澄清架构_技术文档_v1》§四；`node_plan.py` 如何用这一判断结果做二次过滤、生成 `plan_metadata.disputed_threshold_confirmed_regulations` 列表，权威定义在《RegPilot_检索与规划架构_技术文档_v2》§2.5。本节只回答一个问题：**这份已经算好的清单，进入 validate/reflect 之后被怎么用**。
 
**消费方式（`node_validate.py` 主循环与 `node_reflect.py` 完全同构，各自独立读取一次）**：
 
```python
disputed_threshold_confirmed_ids = {
    r["id"] for r in plan_metadata.get("disputed_threshold_confirmed_regulations", [])
}
# ... 对每条 item：
regulation_meta = get_regulation_meta(market, item["regulation_id"])
is_overridden = bool(regulation_meta and item["regulation_id"] in disputed_threshold_confirmed_ids)
if is_overridden:
    regulation_meta = {**regulation_meta, "status": None}   # 覆盖，等同"非disputed"
```
 
**效果**：`regulation_meta["status"]` 从 `"disputed"` 被临时覆盖为 `None`，`_build_identity_context()` 因此不会再选中 `IDENTITY_CONTEXT_DISPUTED_TEMPLATE`（见2.3.0节上方表格第三行）——这条法规虽然在 `markets.yaml` 里永久标注着 `disputed`，但因为用户已经提供了确定性的数值证据（如电压值），这次评分环节不再需要"谨慎、允许选2/4"的语义猜测式处理，直接按普通已确认法规对待。
 
**这个覆盖只影响 prompt 措辞引导，不改变任何硬规则**：`determine_status()` 的六条硬规则、`RELEVANCE_SCORE_MAP` 四档取值、fast/full路由判断，均不读取 `disputed_threshold_confirmed_ids`，覆盖发生的位置严格限定在"选哪个模板喂给LLM"这一步。即使某条已被确认适用的 disputed 法规最终 relevance 打分依然是低分，也照常走硬规则二（`has_regulation_id=True` 时降级 attention 而非直接 expired），身份保护机制不受本次覆盖影响。
 
**审计维度的配套标记（`disputed_threshold_overridden`）**：两处评分调用点（`node_validate` 主循环、`node_reflect.reflect_one_item()`）在计算出 `is_overridden` 之后，都会把这个布尔值透传给 `score_relevance(disputed_threshold_overridden=...)`，进而写入 `record_relevance_audit()`/`record_gap_assessment_audit()` 的审计记录（见2.4节 gap-driven 重试部分的同名参数）。这条标记只服务于 `label_audit.py` 标注环节——防止标注者对一条"已经被数值证据确认适用"的记录仍然误报"这可能是对争议的合理低分判断"。该字段的完整记录格式与标注流程权威定义在《RegPilot_LLM决策审计_技术文档_v2》，本文档不重复。
 
**不要做的事（本节新增边界，呼应§4）**：不要在 `node_validate.py`/`node_reflect.py` 里直接调用 `evaluate_disputed_threshold()` 重新计算三态——计算权威只在 `node_attribute_gateway`，重复计算会产生两处判断结果漂移的风险（比如 `node_attribute_gateway` 判断时 `product_attributes` 尚不完整，本层又用一份不同的 `product_attributes` 重新算一次）；不要让这个覆盖机制扩散到 `determine_status()` 内部——它只影响模板选择，不是第二个否决点。
 
**硬规则集（`determine_status()`）——处理顺序即代码执行顺序，硬规则优先于阈值判断**：
 
1. C级来源 → `expired`。来源不可信时，加权后的数字本身也没有意义。
2. `relevance_score <= 0` 且 `has_regulation_id == False` → `expired`；`has_regulation_id == True` → `attention`。区别于"信息不足"（30分，本来就进attention，不触发本规则）：本规则只处理"relevance明确判0但身份已确认"这一种组合，是"弱信号不能覆盖强信号"原则在否决层的具体落实。
3. `level_score <= 5`（URL黑名单，导航页/功能页）→ `expired`，不受身份信号影响——身份信号只对抗"relevance误杀"，不对抗"URL本身就是导航页"这个结构性事实。
4. B级来源且 `confidence < 65` → `expired`（`source_category == "standard_interpretation"` 例外降级为 `attention`）。
5. U级来源（域名特征像检测机构但不在 `recognized_third_party` 名单里）→ 强制 `attention`，不判normal也不直接expired。这类域名本质是"识别不出来，不代表不可信"，交给人工核实，同时提示需要考虑把域名正式补进 `markets.yaml` 的 `recognized_third_party`。
6. `relevance_score == 60.0` 且 `level_score <= 60.0`（"间接相关"但非强制性文件）且 `confidence >= THRESHOLD_NORMAL` → 强制 `attention`，不允许直接进normal。
**主循环前置短路（与硬规则同级，在 `determine_status()` 之前生效，不是该函数内部规则）**：
`is_anchor_source == True` → 跳过 `score_relevance()`（进而跳过 `determine_status()`），relevance/confidence 硬编码为固定值。这个短路与C级来源的前置过滤是同一层级的实现方式（都是在main循环里 `score_relevance()` 调用之前拦截，而非写在 `determine_status()` 函数体内）。
 
**封顶三兄弟（`score_detail` 字段，`node_validate.py` 主循环内计算）**：
- `raw_confidence`：加权公式算出的原始分数，封顶是否发生都照常写入，保持字段始终存在。
- `confidence_capped`：布尔值，`confidence < raw_confidence` 时为真。
- `cap_reasons`：命中的全部封顶原因列表（可能不止一个，如 `identity_protected` 且 `needs_human_review` 同时命中），不是只记第一个命中的原因。
封顶场景共三种，用 `HUMAN_REVIEW_CAP`（74）统一封顶而非清零为0.0：`identity_protected`（核心法规relevance误判）、非英文官方来源需人工核实、LLM解析失败。三者共用同一套"封顶而非清零"模式，理由是避免"官方原文却显示可信度0.00"这种误导性展示。
 
`identity_protected` 字段：`node_validate.py` 主循环与 `node_reflect.reflect_one_item()` 两处都会写入，口径一致（`rel_score <= 0 and has_regulation_id/is_planned`），两处必须同步维护，不能只改一处。
 
### 2.4 第4层：二次补全（`node_reflect.py`）—— gap-driven 单步重试
 
**定位声明（避免误读为"agent自主决策"）**：这里做的事情本质仍是一个分类器——LLM在预先定义好的 `gap_type` 有限空间里做单步判断，程序按判断结果拼接查询词，重试次数受硬上限约束。这是"决策质量/成本优化"，不是"自主规划"或"多轮反思"的agent特征证据（完整判断标准见 `Overview.md` 第五节"如何判断某个节点是否值得升级为LLM决策"，本文档不重复该框架，只描述本节点内部具体怎么落地）。
 
**问题背景**：原 `for _ in range(MAX_REFLECT_ROUNDS)` 循环只判断"这次搜索有没有拿到非空结果"，非空即停——但"找到了候选、可信度仍不够"（依然是attention）恰恰是最值得重试介入的场景，旧循环无法区分"运气不好换个词再搜"和"这次结果本身缺哪种类型的信息，需要针对性补搜"，重试用的查询词往往是对第一次的简单重复，命中率提升有限。
 
**编排结构（`reflect_item_with_gap_retry()`）**：
 
```
第一次搜索（build_reflect_query() 生成的原始查询词）
        │
        ▼
_is_result_sufficient()？── 是 ──→ 返回结果，结束
        │ 否
        ▼
_assess_gap()：LLM单步诊断"这次结果具体缺什么类型的信息"
        │
        ├─ 返回None（LLM异常/非法输出）→ 立即终止，交由强制保留兜底
        │
        ▼
gap_type ∈ {authority_confirmation, scope_clarification, recency_check}
        │
        ▼
原地打转检测：本次 (gap_type, missing_entity标准化) 是否与上一次相同？
        │
        ├─ 相同 → 判定原地打转，立即终止
        │
        ▼
_build_gap_driven_query()：在原查询词基础上追加对应修饰片段，重新搜索
        │
        ▼
_is_result_sufficient()？── 是 ──→ 返回结果，结束
        │ 否，且未达 MAX_REFLECT_RETRIES → 回到"原地打转检测"继续下一轮
        │ 已达 MAX_REFLECT_RETRIES → 终止，交由强制保留兜底
```
 
**"足够"的判定标准（`_is_result_sufficient()`）比旧版更严格**：不是"有非空结果就算数"，而是"确实把状态升级为 normal"（`best.get("status") == "normal"`）。非空但仍 attention 的候选，恰恰是最值得继续重试的场景，不应该被当作"已解决"提前放行——这是相比旧循环最核心的行为差异，直接影响"补全成功率"这个指标的口径（详见《RegPilot_测试与指标体系_技术文档_v2》§6.8）。
 
**`gap_type` 三选一枚举与查询修饰片段（`_GAP_TYPE_QUERY_MODIFIERS`）**：
 
| gap_type | 语义 | 查询修饰片段 |
|---|---|---|
| `authority_confirmation` | 缺少官方生效/权威确认（来源不是官方，或官方来源未明确确认该法规当前有效） | `official gazette confirmation` |
| `scope_clarification` | 缺少适用范围的官方说明（不确定该法规是否真的适用于当前产品/场景） | `applicability scope official guidance` |
| `recency_check` | 缺少时效性确认（担心找到的版本已过期，需要确认是否为最新修订版） | `latest amendment update` |
 
先上线三种，覆盖面不够时再扩展——`record_gap_assessment_audit()` 对每次判断无条件全量记录（不经过 `should_audit()` 采样判断，理由见下方"审计"小节），供标注时判断"LLM是不是被迫在三选一里凑了个勉强答案"，积累够样本后再决定要不要扩展枚举，而不是现在凭空猜。
 
**终止条件（四选一，任一命中即停，无先后依赖）**：
1. `_is_result_sufficient()` 判定为真（找到了真正 normal 级别的候选）
2. 达到 `MAX_REFLECT_RETRIES`（=2）硬上限——保险丝角色，不给LLM覆盖这个边界的权限
3. 连续两次 gap 判断的 `(gap_type, missing_entity标准化后)` 完全相同，判定为原地打转，提前终止，不浪费剩余重试配额
4. `_assess_gap()` 本身返回 `None`（LLM调用异常或输出非法枚举值/空 `missing_entity`）——没有依据生成更好的查询，不做盲目重试，直接终止交由强制保留兜底处理，这是"评估必须真实，不允许静默降级为默认判定"原则（第1节核心原则4）在 gap-driven 场景的延伸
**否决权边界（与第1节核心原则1一致）**：本机制的判断只影响"要不要再多花一次检索+LLM配额"，不影响最终 `determine_status()` 的否决结果——即使提前终止，返回的仍然是 `reflect_one_item()` 按现有四维度评分逻辑算出的结果，`_handle_found_branch()`/`_handle_not_found_branch()` 的判定逻辑完全不变，不新增否决点。
 
**与 disputed_threshold 覆盖机制的交互**：`reflect_item_with_gap_retry()` 新增 `disputed_threshold_confirmed_ids` 参数，原样透传给内部每一次 `reflect_one_item()` 调用——gap-driven 重试产生的新候选同样需要正确应用2.3.1节描述的模板覆盖，否则一条已被数值阈值确认适用的法规，在首轮验证时不走 disputed 模板、但在二次搜索的重试轮次里却意外走了 disputed 模板，会产生前后矛盾的评分口径。
 
**审计（`record_gap_assessment_audit()`）**：无条件记录每一次 gap 判断，不经过 `should_audit()` 的采样判断——与"强制保留兜底触发"（`forced_retain_fallback`）是同一条设计原则（详见《RegPilot_LLM决策审计_技术文档_v2》）：调用量本身就小（每条法规最多 `MAX_REFLECT_RETRIES+1` 次），审查价值高于抽样成本，抽样反而会漏掉真正该复核的那几条。字段复用既有的 `record_relevance_audit()` 记录格式（`llm_parsed_score` 存本次重试序号、`llm_parsed_desc` 存 `"{gap_type}:{missing_entity}"`，`trigger_reason` 区分 `gap_assessment_normal`/`gap_assessment_loop_detected`），本文档不重复该函数的字段级定义，权威在《RegPilot_LLM决策审计_技术文档_v2》。
 
**未变化的既有机制（本次核对与当前代码一致，原样保留）**：
 
*核心法规兜底路径*（`reflect_one_item()`，参数 `is_planned` 即 `regulation_id` 非空）：
- 二次搜索候选 `relevance<=0` 但 `is_planned=True` 时仍保留候选（放宽门槛），并调用 `determine_status()` 时传入 `has_regulation_id=is_planned`，确保"打印保留候选"与"是否真的被return语句放行"两处判断口径一致，不出现"打印说保留、实际被过滤丢弃"的矛盾。
- 彻底找不到替代时（`_handle_not_found_branch()`），核心法规强制保留原条目并标注 `is_forced_retain=True`。
*已知结论复用（黑名单机制）*：`reflect_one_item()` 的 `known_irrelevant_urls` 参数——二次搜索候选若其 `source_url` 在同一次运行第一轮 `validated_regulations` 里已被明确判定 `status=="expired"` 且 `relevance<=0`，直接排除出候选池，不采信本次重新打分。目的是避免同一文档在同一次运行内被两次矛盾判定，进而绕过 `is_planned` 豁免机制误顶替正确条目。黑名单在 `node_reflect()` 主函数里构建，覆盖 gap-driven 重试产生的每一次候选。
 
*raw_content 校验*：`reflect_one_item()` 优先用 Tavily 的 `raw_content`（页面原始抓取全文）而非 `content`（摘要），因为信息量更大能减少因snippet过短导致的误判低分；但 `raw_content` 未经清洗，可能抓到页面骨架（导航栏/cookie弹窗）而非正文——新增页面骨架特征校验（`_looks_like_page_chrome()`），命中则回退到 `content` 摘要。
 
*审计链路（reflect_log）*：`_handle_found_branch()` 的 `reflect_log` 记录带 `matched_name` 字段（二次搜索命中的新标题），`node_report.render_reflect_log()` 同步渲染，解决"只记原标题、命中新标题去向无从追溯"的断链问题。
 
### 2.5 第5层：报告展示（`node_report.py` / `report_summary_utils.py`）
 
**分组与计数的唯一数据源**：`report_summary_utils.categorize_active_regulations()` 是正文渲染分组（📘标准解读/🔴强制保留/⚠️普通关注）与概览表统计计数**唯一共享**的判定逻辑来源，任何调用方都不允许重新手写 `is_forced_retain`/`source_category` 的组合判断，只能调用这个函数。分组优先级（互斥）：`forced_retain > standard_interpretation > normal_attention`。
 
**`identity_protected` 展示**（`render_regulation_item()`）：为真时追加 `🛡️` 身份保护提示，文案明确"身份已确认、relevance判断存疑、分数已封顶、非来源本身低质量"，与紧邻的 `🔴强制保留`（`is_forced_retain`）、`📘标准解读来源`（`source_category`）提示在措辞上刻意区分，避免视觉/语义混淆。**不新增独立正文分组**：`identity_protected` 描述的是"为什么这条attention条目分数不高"，而不是一个独立于 `status` 之外的新分类维度，条目仍按 `status` 落入原有的 `normal_attention` 分组，`🛡️` 只是该条目内部的补充说明，与其他 `render_regulation_item()` 内部提示的处理方式一致。
 
**`confidence_capped` 展示**：只在 `confidence_capped=True` 且 `identity_protected=False` 时展示（`⏫`标记），避免与身份保护那一行重复计数——`identity_protected` 已经单独有概览行，这里只补上另外两种封顶原因（语言壁垒/解析失败）此前完全不可见的问题。
 
**统计口径分两类，`report_summary_utils.py` 内部统一屏蔽给调用方**：条目维度（读 `RegulationItem` 字段，如 `is_forced_retain`）与日志维度（读 `reflect_log`，经 `categorize_reflect_log()` 分类）。`node_report.py` 里不允许再对 regulations/reflect_log 做任何独立的count/filter来产出概览数字。
 
`node_report.py` 里的 `classify_regulation()` 五层分类逻辑与 `generate_action_suggestions()`/`_postprocess_action_suggestions()` 行动建议生成流水线，权威归属《RegPilot_Reporting统计体系_技术文档_v2》，本文档不重复展开——这两块虽然物理上位于 `node_report.py` 内，但性质上属于"报告内容如何组织/生成"，不属于"过滤链路各层如何判定"，与本文档的关注点是平行关系，不是本文档范围的延伸。
 
**2.5.1 deep_dive 信息层的展示边界**
 
**权威边界声明**：`node_deep_dive.py` 内部如何判断"值不值得深挖"、如何驱动 sufficiency 判断循环、disputed 法规的展示抑制三态（`disputed_suppressed`/正常/`insufficient_capped`）如何产生，均不属于本文档范围，权威定义在《RegPilot_DeepDive与决策支持架构_技术文档_v1》。本节只声明它的产出在第5层报告展示里是如何被消费的，确保"数据层信号必须在展示层可见"这条核心原则（第1节原则5）对这个新数据源同样成立。
 
**消费方式**：
- `render_regulation_item(item, deep_dive_results=...)` 在渲染完一条 `RegulationItem` 的全部既有信号（身份保护/强制保留/来源类型等）之后，如果该条目的 `regulation_id` 在 `deep_dive_results` 里有对应记录，追加调用 `_render_deep_dive_block(dd)` 展示一个独立的"🔍 深挖信息"子区块。
- `_render_deep_dive_block()` 按 `sufficiency_status` 分支：`skipped_low_priority` 只说明跳过原因；`disputed_suppressed` 展示"已搜集到信息但适用性存疑，不生成确定性结论"的提示，不展示任何测试项/流程字段；`sufficient`/`insufficient_capped` 展示实际收集到的测试项/认证流程/责任人/预估周期/预估费用，`insufficient_capped` 额外追加"信息可能不完整，建议直接联系认证机构"的提示。
- `report_summary_utils.build_report_summary_stats()` 新增可选参数 `deep_dive_results`（默认 `None`，向后兼容旧调用方），产出 `deep_dive_completed_count`（`sufficiency_status=="sufficient"` 的条目数）供概览表展示。
**否决权边界（与第1节核心原则1一致，本节重申）**：deep_dive 数据**不改变**任何条目的 `status`/`confidence`，**不影响** `categorize_active_regulations()` 的分组结果，只是在已经分好组、渲染好基础信息的条目上追加一个独立展示区块。即使一条法规的 deep_dive 判定是 `disputed_suppressed`，它在 `status`/分组层面的展示（比如仍然是 `attention` + disputed提示）不受影响，两层信号各自独立、互不覆盖。
 
**不要做的事（本节新增边界）**：不要让 `node_report.py`/`report_summary_utils.py` 读取 `deep_dive_results` 内部字段去反推或修改任何过滤判定——deep_dive 是纯粹的"附加信息"，第5层对它的唯一职责是"如实展示"，不承担任何二次判断职责。
 
---
 
## 3. 附录：已否决的中间方案（决策记录，避免后续迭代重复踩坑）
 
在最终确定"双档LLM评估"方案之前，讨论过两个被否决的中间方案：
 
1. **方案A（已否决）：`noise_confirmed` 布尔字段直接产出expired，跳过LLM评估。**
   否决理由：字符串关键词匹配无法覆盖"标题不含品类词但确实相关"（如使用上位法律概念/技术术语表述）、"多语言/机翻标题关键词覆盖不全"、"摘要截断导致关键信息在200字符之后"等场景，属于纯粹的关键词覆盖率赌博，而非真实语义判断，在合规场景下不能容忍其误杀风险。
2. **方案B（已否决）：机制1（S级来源豁免）+ 机制2（抽样审计误杀率）。**
   否决理由：S级豁免只解决了S级来源的误杀问题，对A/B级里因关键词覆盖不全被误杀的中间地带条目没有保护；抽样审计的根本问题不是抽样比例大小，而是"允许部分条目完全不经真实评估就定性"这件事本身在合规场景下不可接受——哪怕实测假阴性率为0，也无法为"未来某次遇到覆盖盲区"的风险背书。
**最终采纳方案（双档LLM评估）的核心优势**：把"省成本"和"保证评估真实性"两个目标彻底解耦——省钱手段是换更便宜的模型和更短的prompt，而不是砍掉评估动作本身，两条路径的产出都进入同一套加权计算和硬规则否决体系，没有特殊代理路径。
 
**gap-driven 重试方案的否决对比**：在确定当前"单步诊断+定向重试"方案之前，曾考虑过"固定多轮盲搜"（不做 gap 诊断，单纯把同一查询词重复搜N次）——否决理由是重复搜索同一查询词命中率提升有限，且无法解释"这次为什么要重试"，不利于审计留痕；也考虑过"完全开放式 next_query 生成"（不限定 `gap_type` 枚举，让LLM自由生成任意诊断结论）——否决理由是开放式诊断结论无法沉淀成可复用的查询修饰规则库，且难以被 `record_gap_assessment_audit()` 结构化记录用于后续标注统计，与 deep_dive 的 sufficiency 判断（那里确实采用开放式 `next_query`，因为查错代价更低，见其自身文档）风险等级不同，不应套用同一套开放度。
 
---
 
## 4. 架构边界（防止后续迭代破坏现有设计）
 
- **不要**在第1层（`node_identify.py`）里做同 `regulation_id` 多候选的择优合并——此时 relevance 尚未计算，`authority_score` 无法区分"真正相关"和"同域名但内容不相关"，合并时机必须留到 `node_reflect.py` 的 `dedupe_by_identity(score_field="confidence")`（详见 §2.0.3）。
- **不要**把近似标题聚类（§2.1）误认为是 `node_identify.py` 文件内部的逻辑——它是 `node_reflect.py` 调用 `dedupe.py` 触发的独立机制，晚于身份解析节点执行（详见 §2.0 开头的边界澄清）。
- **不要**在第2层重新引入任何形式的终态判定——无论是"标题关键词打分代理值"，还是"`noise_confirmed`布尔否决"，两者都违反"第2层不应有否决权"的边界，且都属于用非LLM的启发式判断替代真实语义评估，在合规场景下不可接受。
- **不要**为"省成本"引入抽样审计或置信度豁免机制去部分跳过真实评估——任何允许部分条目不经真实评估就定性的设计，在合规场景下都不能接受，不因假阴性率实测结果好坏而改变这一结论。
- **不要**让fast通道的解析失败静默降级为固定分数或默认判定——必须升级到full通道重新评估，这是"评估必须真实"原则在异常路径上的具体落实。
- **不要**为了图省事把 `PRODUCT_KEYWORDS` 按市场拆分维护——新增品类时只需要在 `PRODUCT_KEYWORDS` 加一个key，不需要碰任何节点代码，"YAML-first"原则不变。
- **不要**把 `has_regulation_id` 保护滥用到硬规则三（URL黑名单）或硬规则四（B级低分）——这两条硬规则判断的是结构性事实（导航页/第三方低质来源），身份确认不能改变这些事实本身，只有硬规则二（relevance的语义误判）属于"评估力度问题"，适合用身份信号做保护性降级。
- **不要**让 `identity_protected` 降级把状态提到 `normal`——身份确认不等于内容真的相关，仍应保留人工核实这一步，只是不该被静默清零/丢弃。
- **不要**在 `node_report.py` 里为任何概览计数独立写一个绕过 `build_report_summary_stats()` 的 `count()`——即使该函数暂时不支持某个字段，也应该等它支持后再接入展示层汇总数字，而不是在渲染逻辑里开一个例外口子。
- **不要**把 `identity_protected` 的展示当成新的独立分组维度——它只是 `attention` 状态内部的一条说明，处理方式应与 `needs_human_review`/`source_missing` 等其他 `render_regulation_item()` 内部提示保持一致的实现模式（读取字段→追加说明行），不要为它单独设计一套分组/排序逻辑。
- **不要**在 `report_summary_utils.py` 里为任何已有布尔字段的计数重新定义一套过滤条件——必须直接读数据层已经计算好的字段（如 `score_detail.identity_protected`），不允许在展示层重新用原始条件反推，避免和数据层的判定口径出现漂移（"单一数据源"原则在具体字段上的延伸）。
- **不要**在 `node_validate.py`/`node_reflect.py` 里直接调用 `evaluate_disputed_threshold()` 重新计算三态判断——计算权威只在 `node_attribute_gateway`（`parse_graph` 内部），本文档范围内的节点只做"读已有判断结果、切换展示模板"这一件事（详见2.3.1节）。
- **不要**让 gap-driven 重试的终止条件互相替代——四个终止条件（足够/达上限/原地打转/诊断失败）分别对应不同的风险场景，不能因为其中一个"看起来能覆盖"就删掉另一个（详见2.4节）。
- **不要**让 `deep_dive_results` 的任何字段反向影响 `status`/`confidence`/`categorize_active_regulations()` 的分组结果——deep_dive 是附加信息层，不是过滤链路的一部分（详见2.5.1节）。
- `call_tag` 埋点是纯旁路设施，新增LLM调用点时应顺手打标签，但不强制，不影响现有调用方为前提。
---
 
## 5. 待决策 / 暂不实施事项
 
1. **身份识别覆盖率提升**（`node_identify.py`）：接入LLM兜底做第3层身份判断（即把当前"未识别，显式置None"的兜底状态升级为一次LLM结构化分类调用），需额外设计歧义冲突消解规则（同一结果被判定同时匹配两个`regulation_id`时如何处理），成本高于"+1次LLM调用"的粗略估算，建议独立立项评估。这与 §2.0.2 描述的日韩等无数字化格式法规号覆盖盲区是同一个待办的两种表述角度。
2. **独立成本/中间指标报告**：`llm_client.py` 的埋点部分已完成——`get_call_log()`/`reset_call_log()` 接口和按 `call_tag` 分组的调用记录（token消耗、延迟、`finish_reason`、失败重试）均已落地，失败场景也会记录一条方便统计失败率。**尚未完成的是汇总层**：跨run的聚合、可视化、趋势分析尚未构建，待指标定义被更多真实运行数据校准后再实施。
3. **funnel统计口径**：`node_reflect.py` 已将漏斗统计单独抽成 `funnel_steps`，与 `render_funnel_table()` 渲染逻辑解耦，重构本身已完成，且已适配 gap-driven 重试后的新口径（漏斗表与明细共用同一份 `categorize_reflect_log()` 结果，见《RegPilot_测试与指标体系_技术文档_v2》§6.2 `TestFunnelConsistency`）。代码静态核对未发现明显计数不一致迹象。
4. **未识别高置信度条目的中间路径**：像"来自官方域名、内容直接相关"但未拿到 `regulation_id` 的强制性技术法规，是否应有一条"高置信度但未确认识别码"的中间路径（如允许通过正则/标题强匹配提升到`normal`），而非一律锁死在 `attention` 封顶——这是产品判断题，不是bug，需要单独讨论，不应该和纯展示层改动混在一起处理。
5. **`_GAP_TYPE_QUERY_MODIFIERS` 三种枚举是否需要扩展**：当前只覆盖 `authority_confirmation`/`scope_clarification`/`recency_check` 三种缺口类型，是否有第四种典型缺口场景尚未覆盖，依赖 `record_gap_assessment_audit()` 积累的真实标注数据判断，当前样本量不足以下结论（详见《RegPilot_LLM决策审计_技术文档_v2》已知边界）。
6. **`authority_level=="C"` 分支的判定逻辑目前分散在 `node_validate.py` 与 `node_reflect.py` 的多处调用点**，尚未统一收拢，属已知的、有意推迟的技术债，暂不影响当前测试覆盖的正确性。
**已解决，不再列入待办**：`dedupe_by_identity()` 及其全部辅助函数（`_normalize_title`/`_dominant_script`/`_is_near_duplicate_title`/`_structural_duplicate_signal`/`_completeness_rank`/`_better_candidate`/`_identity_bucket_key`）已从 `node_identify.py` 迁移至独立模块 `src/utils/dedupe.py`，`node_identify.py` 现在只保留身份解析（source_tag直通+正则匹配两层，见§2.0）的职责，"身份解析节点"与"去重工具函数"混杂的技术债已清理。`node_identify.py` 1a/1b 核心判定逻辑此前未被任何文档详细覆盖的问题，本次升版已通过新增 §2.0 解决。
 
---
 
## 6. 文档边界地图（防止未来迭代出现重复定义或权威缺失）
 
本节列出与本文档描述的五层过滤链路相邻、容易被误认为"应该在这里讲"的话题，逐条声明权威归属，避免后续维护者在错误的文档里补内容。
 
| 话题                                                                                                                                  | 权威文档                                   | 本文档的关系 |
|-------------------------------------------------------------------------------------------------------------------------------------|----------------------------------------|---|
| `node_input.py` 市场/品类字符串归一化，`applies_when`/`disputed_threshold` 二次过滤如何收窄法规清单                                                       | 《RegPilot_检索与规划架构_技术文档_v2》             | 本文档消费其过滤后的清单（regulation_list 已经是收窄后的），不重复过滤逻辑 |
| `disputed_threshold` 三态判断的计算本身（`evaluate_disputed_threshold()`）、`node_attribute_gateway` 多轮追问机制                                     | 《RegPilot_输入解析与澄清架构_技术文档_v1》           | 本文档2.3.1节只讲消费侧——如何读取已确认结果切换展示模板，不重新实现三态判断 |
| `node_deep_dive.py` 内部 sufficiency 判断循环、disputed 抑制三态产生逻辑、成本/幻觉护栏设计                                                                 | 《RegPilot_DeepDive与决策支持架构_技术文档_v1》     | 本文档2.5.1节只声明其产出如何被 `node_report.py` 展示，不涉及内部判断逻辑 |
| 多市场 fan-out 调度、跨市场统计对比、优先级排序、结构性冲突探测                                                                                                | 《RegPilot_编排层架构_技术文档_v1》               | 本文档完全不涉及——五层过滤模型运行在单市场 `main_graph` 内部，编排层如何调度/汇总多个 `main_graph` 实例不属于本文档范围 |
| `classify_regulation()` 五层分类逻辑、`generate_action_suggestions()`/`_postprocess_action_suggestions()` 行动建议生成流水线                          | 《RegPilot_Reporting统计体系_技术文档_v2》       | 两者物理上都在 `node_report.py` 内，但性质是"报告内容如何组织/生成"而非"过滤链路怎么判定"，与本文档关注点平行，见2.5节末尾说明 |
| 本文档描述的各机制（node_identify三层判定、gap-driven重试、disputed_threshold覆盖、五层过滤各硬规则）的测试覆盖点与验证方式                                                                    | 《RegPilot_测试与指标体系_技术文档v2》§6.7/6.8/6.12 | 交叉引用关系，测试文档描述"怎么测"，本文档描述"测什么、为什么这么设计"，不重复 |
| LLM决策审计记录的字段格式定义（`record_relevance_audit()`/`record_gap_assessment_audit()` 的完整schema、采样策略、`disputed_threshold_overridden` 字段的记录规范） | 《RegPilot_LLM决策审计_技术文档_v2》             | 本文档只说明这些审计埋点在过滤链路里**何时被触发、传什么参数**，不重复记录格式/采样策略/标注流程 |
 
**判断原则（供未来新增第七个相邻话题时参考）**：如果一个话题的答案是"这条数据从哪来、怎么算出来的"，权威归属看这份数据的**产生方**在哪个节点/哪份文档；如果答案是"这条数据在过滤链路里被怎么用、影响了哪层的判定或展示"，才属于本文档范围。本文档是**消费侧**文档，不是**产生侧**文档——这条边界原则本身也适用于判断本文档未来是否需要因为相邻模块变化而升版：只要变化只发生在"怎么算出来"这一侧且不改变"过滤链路怎么用它"，本文档不需要动；一旦变化影响了过滤链路的消费方式（如v1→v2的 disputed_threshold 覆盖、deep_dive 展示接入、node_identify 内部逻辑说明），才需要升版。