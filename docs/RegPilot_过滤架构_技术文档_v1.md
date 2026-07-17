# RegPilot 过滤架构 技术文档

日期：2026-07-11　范围：node_validate / node_identify / node_reflect / node_report / report_summary_utils / reflect_log_utils

**文档目的**：说明检索结果如何从"原始搜索结果"逐层过滤为"报告可信条目"，记录每一层的判定逻辑、否决权归属、以及每条设计决策"为什么这么做、否决了什么替代方案"。这是后续debug和迭代时判断"某个设计是不是有意为之"的依据，不是版本变更日志。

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
│   1c 同domain内近似标题聚类——1a/1b均未命中时的兜底，见2.1节，        │
│      不产生regulation_id，只影响去重坑位分配                       │
│   问题：这条结果对应规划清单里的哪条核心法规？（与相关性无关）         │
├───────────────────────────────────────────────────────────────┤
│ 第2层：标题关键词前置粗筛 → 评估路由     node_retrieve             │
│   不产出任何判定性字段，唯一输出是 eval_tier="fast"|"full" 路由标签  │
│   fast：title_prefilter_passed=False 且 regulation_id 为空         │
│   full：其余所有情况（含身份已确认、粗筛已过、B/C级来源等）           │
│   问题：值不值得为这条结果的相关性判断花一次pro调用？（纯成本路由，    │
│         不判断"是不是噪音"）                                       │
├───────────────────────────────────────────────────────────────┤
│ 第3层：相关性判定 + 状态判定              node_validate            │
│   评估逻辑（fast/full双档路由、四维度加权）见2.2节                   │
│   determine_status() 是全流程唯一硬否决点，硬规则集见2.2节           │
│   问题：这条结果最终该标 normal/attention/expired？                │
├───────────────────────────────────────────────────────────────┤
│ 第4层：二次补全 + 核心法规兜底             node_reflect            │
│   问题：能不能找到更好的替代来源？找不到时如何诚实展示？                │
├───────────────────────────────────────────────────────────────┤
│ 第5层：报告展示                          node_report /             │
│                                          report_summary_utils      │
│   数据层产出的每个信号字段是否都诚实、无歧义地传达给了报告读者？       │
└───────────────────────────────────────────────────────────────┘
```

**核心原则（贯穿全部五层，任何后续迭代不得违反）**：

1. **每层只有一个否决权持有者**：唯一硬否决点是 `node_validate.determine_status()`。
2. **弱信号不能覆盖强信号**：该原则同时适用于"评估路由"（`eval_tier`）和"最终否决"（`determine_status()` 硬规则二）。relevance 是 LLM 对一段短 snippet 的语义判断，本质是弱信号；`regulation_id`（源头标签直通/正则匹配）是强身份信号，不应被弱信号清零。
3. **YAML是唯一数据源**：市场/法规定义、`disputed` 状态、`PRODUCT_KEYWORDS` 等都只在 `markets.yaml` 里维护，不在节点代码里硬编码判断分支。
4. **评估必须真实，成本优化只能作用于评估方式，不能作用于是否评估**：省钱手段是换更便宜的模型和更短的prompt，而不是砍掉评估动作本身。
   **唯一例外**：`is_anchor_source == True` 的条目不适用此原则——这类条目没有"页面正文"可供评估，snippet 是人工核实备注文字，不是法规内容本身，跳过 `score_relevance()` 不是为了省成本，而是因为"评估"这个动作对它而言本来就没有真实对象。相关性判定的依据是人工核实这个动作本身，不是LLM语义判断。**这条例外只适用于 `is_anchor_source=True`，其余所有条目（包括B级来源、二次搜索候选）仍必须走真实LLM评估，不得以任何理由扩大短路范围。**
5. **数据层产出的信号必须在展示层可见**：`score_detail`/`RegulationItem` 里任何用于区分条目性质的字段（如 `identity_protected`、`is_forced_retain`、`is_anchor_source`、`source_category`、`confidence_capped`），一旦在数据层写入，就必须在 `node_report.py` 有对应的、视觉上可区分的展示逻辑，不允许"字段存在但无人读取"这种状态长期留存。

---

## 2. 各层实现细节

### 2.1 第1层扩展：近似标题聚类（`src/utils/dedupe.py`）

**模块位置说明**：本节涉及的全部函数原本写在 `node_identify.py` 内，现已迁移至独立模块 `src/utils/dedupe.py`；`node_identify.py` 不再拥有/调用这组函数，只保留身份解析（source_tag直通+正则匹配）的职责。这组函数的唯一生产调用方是 `node_reflect.py`（在 `dedupe_by_identity(..., score_field="confidence")` 处调用，去重时机在relevance算出之后，理由见2.3节）。

**问题背景**：`dedupe_by_identity()` 对"`regulation_id` 缺失+正则法规号提取失败"的条目，若一律退化为按 `source_url` 单独占坑，会导致同一机构页面的标题变体（如某官网首页的不同截断/语言版本）各占一坑，白白触发多次二次搜索、放大 `node_reflect` 层的误关联风险。

**判定范围（硬性前提，不可配置）**：只在**同一domain**内比较，跨domain的相似标题一律不参与本层判定——两个国家各有一条"电池技术法规"标题相似度可能很高，但绝对不能合并，这条前提不因任何调优需求放开。

**两级判定，命中即停**（对应函数 `_is_near_duplicate_title()` / `_structural_duplicate_signal()`）：
1. **字符串相似度**：仅当两个标题经 `_dominant_script()` 判定为同一文字系统时启用，用token级Jaccard（`TITLE_JACCARD_THRESHOLD=0.78`）+ 字符序列比（`TITLE_CHAR_RATIO_THRESHOLD=0.80`）双指标同时满足才判定为近似重复，判定为"高"置信度。`_dominant_script()` 按Unicode区块表覆盖拉丁/阿拉伯语/中日韩/韩文/泰文/天城文等本项目10+市场可能出现的文字系统。
2. **结构性信号**：文字系统不同、字符串相似度天然不可靠时的兜底（如阿拉伯语原文标题 vs 拉丁转写标题），用"同批次检索（`keyword_used`相同）+ 同检索日期（`retrieved_date`相同）"联合命中判定，标记为"中"置信度，供后续复查优先关注。

**阈值校准原则**："宁可漏合并（多花点检索配额），不可错合并（丢失真实法规差异）"，阈值卡在正例最低分与反例最高分之间且偏向反例一侧。

**完整度tie-break**（`_completeness_rank()`）：合并时保留内容更完整的一条，排序优先级为 `source_url` 有无 → `snippet` 长度 → 结构化字段命中数 → 标题长度；同一套排序逻辑也用于其他既有dedupe场景的tie-break（`_better_candidate()` 统一了这个比较）。

**合并留痕（可审计）**：`dedupe_by_identity(merge_audit_log=[])` 把每次聚类判定（domain/候选标题/命中的簇/判定依据/置信度）追加进传入的列表；`node_reflect.py` 的 `_log_title_dedup_merges()` 把这些记录转换成 `reflect_log` 条目（`action="title_dedup_merged"`），`kept` 字段为 `None`（不是 `False`——这类记录不对应正文独立条目，语义上不是"丢弃"）；`categorize_reflect_log()` 有对应的 `title_dedup_merged` 分类；`node_report.py` 有对应展示块；`report_summary_utils.py` 有对应的 `title_dedup_merged_count` 概览统计。

**已知局限**：合并审计记录里的"当初判定相似时的对照标题"，不保证是最终择优后的胜出者（3条以上候选聚类时可能不同）——审计时需要对照正文条目的 `merged_from` 字段一起看，两者不是同一件事的重复展示。

### 2.2 第3层：相关性判定 + 状态判定（`node_validate.py`）

**2.2.0 语义相关性评分机制（`score_relevance()`，fast/full双档路由 + 身份注入）**

本小节说明 relevance 分数（0/30/60/100四档）本身是怎么打出来的；打完分之后如何据此否决/封顶，见下方"硬规则集"和"封顶三兄弟"。

*fast/full 双档路由*（"弱信号不能覆盖强信号"原则在成本路由层的体现，见第1节核心原则2）：

| `title_prefilter_passed` | `regulation_id` | 通道 | 说明 |
|---|---|---|---|
| False | 空 | **fast**（`MODEL_FAST`） | 唯一触发fast的组合 |
| False | 非空 | full（`MODEL_FULL`） | 强身份信号覆盖弱粗筛信号 |
| True | 空 | full | 粗筛通过，无需省成本 |
| True | 非空 | full | 原有行为，向后兼容 |
| （`node_reflect.py` 二次搜索） | — | **恒定 full** | `raw` 不带上述两字段，代入公式恒为False；有意设计（二次确认应更严谨），非字段遗漏 |

fast 解析失败不给兜底值，直接升级 full 重评，不允许静默降级；两通道输出同一套1/2/3/4量表，不产出代理数值。

*身份上下文注入（`_build_identity_context()`）*：纯函数，无LLM调用，可独立单测（`TestIdentityContextTemplate`）。`regulation_meta` 来自 `config_loader.get_regulation_meta(market, regulation_id)`，`node_validate` 主循环与 `node_reflect.reflect_one_item()` 两处调用口径一致（后者用外层 `item` 的身份查表，与 `raw` 本身是否带 `regulation_id` 是两件独立的事，互不影响路由判断）。为 `None` 时 `identity_context` 渲染为空字符串，prompt 与未接入前逐字节一致。

*disputed 特例（LVD_2014_35案例）*：

| 法规状态 | 模板 | 措辞倾向 |
|---|---|---|
| 非disputed（如EMC/WEEE） | `IDENTITY_CONTEXT_TEMPLATE` | 引导"适用性已确认，应选1" |
| `status: disputed`（如LVD） | `IDENTITY_CONTEXT_DISPUTED_TEMPLATE` | 仅确认身份，不引导选1，允许摘要支持时选2/4 |

原因：disputed法规（如LVD电压阈值不覆盖低压设备）判出 `relevance=0` 可能本身就是正确判断而非LLM误判；若套用引导选1的模板，会把合理的谨慎判断强行掰成误判。

**与 `identity_protected`（本节后文"封顶三兄弟"）的关系**：同一条身份信号在评分流水线前后两环节的应用——本小节是**打分前**（影响 relevance 本身的prompt引导）；`identity_protected` 是**打分后**（`relevance<=0` 时的封顶/降级）。两者配合而非重复：前者让LLM有机会给出合理低分，后者保证低分不会导致核心法规被直接丢弃。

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

### 2.3 第4层：二次补全（`node_reflect.py`）

**核心法规兜底路径**（`reflect_one_item()`，参数 `is_planned` 即 `regulation_id` 非空）：
- 二次搜索候选 `relevance<=0` 但 `is_planned=True` 时仍保留候选（放宽门槛），并调用 `determine_status()` 时传入 `has_regulation_id=is_planned`，确保"打印保留候选"与"是否真的被return语句放行"两处判断口径一致，不出现"打印说保留、实际被过滤丢弃"的矛盾。
- 彻底找不到替代时（`_handle_not_found_branch()`），核心法规强制保留原条目并标注 `is_forced_retain=True`。

**已知结论复用（黑名单机制）**：`reflect_one_item()` 的 `known_irrelevant_urls` 参数——二次搜索候选若其 `source_url` 在同一次运行第一轮 `validated_regulations` 里已被明确判定 `status=="expired"` 且 `relevance<=0`，直接排除出候选池，不采信本次重新打分。目的是避免同一文档在同一次运行内被两次矛盾判定，进而绕过 `is_planned` 豁免机制误顶替正确条目。黑名单在 `node_reflect()` 主函数里构建。

**raw_content 校验**：`reflect_one_item()` 优先用 Tavily 的 `raw_content`（页面原始抓取全文）而非 `content`（摘要），因为信息量更大能减少因snippet过短导致的误判低分；但 `raw_content` 未经清洗，可能抓到页面骨架（导航栏/cookie弹窗）而非正文——新增页面骨架特征校验，命中则回退到 `content` 摘要。

**审计链路**：`_handle_found_branch()` 的 `reflect_log` 记录新增 `matched_name` 字段（二次搜索命中的新标题），`node_report.render_reflect_log()` 同步渲染，解决"只记原标题、命中新标题去向无从追溯"的断链问题。

### 2.4 第5层：报告展示（`node_report.py` / `report_summary_utils.py`）

**分组与计数的唯一数据源**：`report_summary_utils.categorize_active_regulations()` 是正文渲染分组（📘标准解读/🔴强制保留/⚠️普通关注）与概览表统计计数**唯一共享**的判定逻辑来源，任何调用方都不允许重新手写 `is_forced_retain`/`source_category` 的组合判断，只能调用这个函数。分组优先级（互斥）：`forced_retain > standard_interpretation > normal_attention`。

**`identity_protected` 展示**（`render_regulation_item()`）：为真时追加 `🛡️` 身份保护提示，文案明确"身份已确认、relevance判断存疑、分数已封顶、非来源本身低质量"，与紧邻的 `🔴强制保留`（`is_forced_retain`）、`📘标准解读来源`（`source_category`）提示在措辞上刻意区分，避免视觉/语义混淆。**不新增独立正文分组**：`identity_protected` 描述的是"为什么这条attention条目分数不高"，而不是一个独立于 `status` 之外的新分类维度，条目仍按 `status` 落入原有的 `normal_attention` 分组，`🛡️` 只是该条目内部的补充说明，与其他 `render_regulation_item()` 内部提示的处理方式一致。

**`confidence_capped` 展示**：只在 `confidence_capped=True` 且 `identity_protected=False` 时展示（`⏫`标记），避免与身份保护那一行重复计数——`identity_protected` 已经单独有概览行，这里只补上另外两种封顶原因（语言壁垒/解析失败）此前完全不可见的问题。

**统计口径分两类，`report_summary_utils.py` 内部统一屏蔽给调用方**：条目维度（读 `RegulationItem` 字段，如 `is_forced_retain`）与日志维度（读 `reflect_log`，经 `categorize_reflect_log()` 分类）。`node_report.py` 里不允许再对 regulations/reflect_log 做任何独立的count/filter来产出概览数字。

---

## 3. 附录：已否决的中间方案（决策记录，避免后续迭代重复踩坑）

在最终确定"双档LLM评估"方案之前，讨论过两个被否决的中间方案：

1. **方案A（已否决）：`noise_confirmed` 布尔字段直接产出expired，跳过LLM评估。**
   否决理由：字符串关键词匹配无法覆盖"标题不含品类词但确实相关"（如使用上位法律概念/技术术语表述）、"多语言/机翻标题关键词覆盖不全"、"摘要截断导致关键信息在200字符之后"等场景，属于纯粹的关键词覆盖率赌博，而非真实语义判断，在合规场景下不能容忍其误杀风险。

2. **方案B（已否决）：机制1（S级来源豁免）+ 机制2（抽样审计误杀率）。**
   否决理由：S级豁免只解决了S级来源的误杀问题，对A/B级里因关键词覆盖不全被误杀的中间地带条目没有保护；抽样审计的根本问题不是抽样比例大小，而是"允许部分条目完全不经真实评估就定性"这件事本身在合规场景下不可接受——哪怕实测假阴性率为0，也无法为"未来某次遇到覆盖盲区"的风险背书。

**最终采纳方案（双档LLM评估）的核心优势**：把"省成本"和"保证评估真实性"两个目标彻底解耦——省钱手段是换更便宜的模型和更短的prompt，而不是砍掉评估动作本身，两条路径的产出都进入同一套加权计算和硬规则否决体系，没有特殊代理路径。

---

## 4. 架构边界（防止后续迭代破坏现有设计）

- **不要**在第2层重新引入任何形式的终态判定——无论是"标题关键词打分代理值"，还是"`noise_confirmed`布尔否决"，两者都违反"第2层不应有否决权"的边界，且都属于用非LLM的启发式判断替代真实语义评估，在合规场景下不可接受。
- **不要**为"省成本"引入抽样审计或置信度豁免机制去部分跳过真实评估——任何允许部分条目不经真实评估就定性的设计，在合规场景下都不能接受，不因假阴性率实测结果好坏而改变这一结论。
- **不要**让fast通道的解析失败静默降级为固定分数或默认判定——必须升级到full通道重新评估，这是"评估必须真实"原则在异常路径上的具体落实。
- **不要**为了图省事把 `PRODUCT_KEYWORDS` 按市场拆分维护——新增品类时只需要在 `PRODUCT_KEYWORDS` 加一个key，不需要碰任何节点代码，"YAML-first"原则不变。
- **不要**把 `has_regulation_id` 保护滥用到硬规则三（URL黑名单）或硬规则四（B级低分）——这两条硬规则判断的是结构性事实（导航页/第三方低质来源），身份确认不能改变这些事实本身，只有硬规则二（relevance的语义误判）属于"评估力度问题"，适合用身份信号做保护性降级。
- **不要**让 `identity_protected` 降级把状态提到 `normal`——身份确认不等于内容真的相关，仍应保留人工核实这一步，只是不该被静默清零/丢弃。
- **不要**在 `node_report.py` 里为任何概览计数独立写一个绕过 `build_report_summary_stats()` 的 `count()`——即使该函数暂时不支持某个字段，也应该等它支持后再接入展示层汇总数字，而不是在渲染逻辑里开一个例外口子。
- **不要**把 `identity_protected` 的展示当成新的独立分组维度——它只是 `attention` 状态内部的一条说明，处理方式应与 `needs_human_review`/`source_missing` 等其他 `render_regulation_item()` 内部提示保持一致的实现模式（读取字段→追加说明行），不要为它单独设计一套分组/排序逻辑。
- **不要**在 `report_summary_utils.py` 里为任何已有布尔字段的计数重新定义一套过滤条件——必须直接读数据层已经计算好的字段（如 `score_detail.identity_protected`），不允许在展示层重新用原始条件反推，避免和数据层的判定口径出现漂移（"单一数据源"原则在具体字段上的延伸）。
- `call_tag` 埋点是纯旁路设施，新增LLM调用点时应顺手打标签，但不强制，不影响现有调用方为前提。

---

## 5. 待决策 / 暂不实施事项

1. **身份识别覆盖率提升**（`node_identify.py`）：接入LLM兜底做第3层身份判断，需额外设计歧义冲突消解规则（同一结果被判定同时匹配两个`regulation_id`时如何处理），成本高于"+1次LLM调用"的粗略估算，建议独立立项评估。
2. **product_category 归一化**：`node_plan.py` 目前直接读取 `state["product_category"]` 原样使用，没有"用户输入→标准品类代码"的归一化映射层。建议增加该层，避免用户输入的自然语言品类描述（而非标准代码）导致后续匹配不稳定。
3. **独立成本/中间指标报告**：`llm_client.py` 的埋点部分已完成——`get_call_log()`/`reset_call_log()` 接口和按 `call_tag` 分组的调用记录（token消耗、延迟、`finish_reason`、失败重试）均已落地，失败场景也会记录一条方便统计失败率。**尚未完成的是汇总层**：跨run的聚合、可视化、趋势分析尚未构建，待指标定义被更多真实运行数据校准后再实施。
4. **funnel统计口径**：`node_reflect.py` 已将漏斗统计单独抽成 `funnel_steps`，与 `render_funnel_table()` 渲染逻辑解耦，重构本身已完成。代码静态核对未发现明显计数不一致迹象，但此前评估记录中提到的"13 vs 11"具体场景无法通过静态审查复现，建议下次实际跑一次pipeline时保留对应 `run.log`，才能定位是数据问题还是已随重构修复的历史问题。
5. **未识别高置信度条目的中间路径**：像"来自官方域名、内容直接相关"但未拿到 `regulation_id` 的强制性技术法规，是否应有一条"高置信度但未确认识别码"的中间路径（如允许通过正则/标题强匹配提升到`normal`），而非一律锁死在 `attention` 封顶——这是产品判断题，不是bug，需要单独讨论，不应该和纯展示层改动混在一起处理。

**已解决，不再列入待办**：`dedupe_by_identity()` 及其全部辅助函数（`_normalize_title`/`_dominant_script`/`_is_near_duplicate_title`/`_structural_duplicate_signal`/`_completeness_rank`/`_better_candidate`/`_identity_bucket_key`）已从 `node_identify.py` 迁移至独立模块 `src/utils/dedupe.py`，`node_identify.py` 现在只保留身份解析（source_tag直通+正则匹配两层）的职责，"身份解析节点"与"去重工具函数"混杂的技术债已清理。
