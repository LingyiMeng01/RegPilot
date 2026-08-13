# RegPilot Deep Dive 与决策支持架构 技术文档

版本：v1　日期：2026-08　范围：`node_deep_dive.py`（`should_deep_dive()` / sufficiency 判断循环 /
disputed 抑制三态 / 结构化抽取护栏），及其在 `node_compare.py` 里作为只读上下文被消费的方式（简述，
不展开 `node_compare.py` 自身职责）。

**文档目的**：说明系统如何从"这条法规适用/需要核实"这一判断，进一步走到"具体要测哪几项、走什么
认证流程、大概找谁做、预估周期和费用区间"这一层——这是《README》里"从信息汇总到决策支持"这一跃迁
在代码层面的落地。记录 `node_deep_dive.py` 内部每一处设计决策的成因与当前实际生效范围，不是版本
变更日志。

**与相邻文档的边界**（本文档是这套机制的**生产侧**权威文档；下列话题在别处已有权威定义，本文档不
重复，只做必要的消费侧交代）：

| 话题                                                                                                                                               | 权威文档                                 | 本文档的关系 |
|--------------------------------------------------------------------------------------------------------------------------------------------------|--------------------------------------|---|
| deep_dive 产出在报告展示层如何被渲染（`render_regulation_item(deep_dive_results=...)` / `_render_deep_dive_block()` 四态分支文案 / `deep_dive_completed_count` 概览统计） | 《RegPilot_过滤架构_技术文档_v2》§2.5.1        | 本文档只负责"这些字段是怎么算出来的"（生产侧），不重复"怎么展示"（消费侧），这是编写过滤架构文档时就预留好的边界 |
| `disputed_threshold` 三态判断本身（`evaluate_disputed_threshold()` 的实现细节、`node_attribute_gateway` 如何驱动多轮追问、三态语义）                                        | 《RegPilot_输入解析与澄清架构_技术文档_v1》§四       | 本文档只说明 `deep_dive_one_item()` 如何**消费**已确认结果（`disputed_threshold_confirmed_ids`）驱动内部的 `is_disputed` 抑制判断，不重新实现三态判断 |
| `node_plan.py` 如何做 disputed_threshold 二次过滤、产出 `plan_metadata.disputed_threshold_confirmed_regulations` 列表                                        | 《RegPilot_检索与规划架构_技术文档_v2》§2.5       | 本文档只读取这份已经算好的列表，不重复其生成逻辑 |
| `node_compare.py` 的跨市场优先级排序框架、结构性冲突探测本身                                                                                                          | 《RegPilot_编排层架构_技术文档_v1》§4.2         | 本文档 §5 只简要说明 deep_dive 数据作为**只读上下文**如何被 `_build_deep_dive_context()`/`generate_conflict_warnings()` 消费，不展开 `node_compare.py` 其余职责；该文档在其 §4.2/§4.3/§4.4 引用本节结论，不重复 |
| `record_deep_dive_audit()` 的完整字段schema、采样策略                                                                                                      | 《RegPilot_LLM决策审计_技术文档_v2》§五         | 本文档 §6 只说明审计埋点在 deep_dive 循环里**何时触发、传什么语义**，不重复字段级定义 |
| `TestShouldDeepDive`/`TestDeepDiveOneItem`/`TestDeepDiveIsDisputed`/`TestNodeDeepDive`/`TestRecordDeepDiveAudit` 等测试覆盖点与验证方式                     | 《RegPilot_测试与指标体系_技术文档_v2》§6.10      | 交叉引用关系，测试文档讲"怎么测"，本文档讲"为什么这么设计"，不重复断言细节 |
| `deep_dive_completed_count` 在 Reporting 统计体系文档里的展示位置                                                                                             | 《RegPilot_Reporting统计体系_技术文档_v2》§5.6 | `deep_dive_completed_count` 字段已在 `report_summary_utils.build_report_summary_stats()` 与 `node_compare._stats_row()` 里实际存在并被概览表消费， |

---

## 一、这一层解决什么问题

`main_graph` 走到 `reflect` 之后，`supplemented_regulations` 里的每条法规已经有了明确的 `status`
（normal/attention/expired）和 `confidence`——但这只回答了"这条法规是否有效、要不要核实"，没有回答
用户真正关心的下一个问题：**这条法规具体要测什么、走什么流程、找谁做、大概多久多少钱**。

`node_deep_dive` 就是承接这一跃迁的节点，在 `main_graph` 拓扑里位于 `reflect` 和 `report` 之间
（`reflect → deep_dive → report`，见 `graph.py`）。它对每条已确认适用、身份明确的法规执行一次独立的
"信息充分性判断循环"：检索现有信息是否已经够回答上述问题，不够则自主生成下一步查询词、继续补充检索，
直到信息足够或撞到硬上限为止，最终产出结构化的测试项/认证流程/责任人说明/预估周期/预估费用。

**与其他两个"判断循环"节点的对照**（同属"有界自主"范畴，但风险等级和开放度刻意不同，见 `Overview.md`
第五节判据）：

| 维度 | `node_reflect` 的 gap-driven 重试 | `node_deep_dive` 的 sufficiency 循环 |
|---|---|---|
| 判断对象 | 这条候选是否足以支撑"这条法规是否有效"这个身份/时效判断 | 已收集信息是否足以回答"测试项/流程/费用" |
| 查错代价 | 高——错误结论会导致法规身份误判，进而影响 `determine_status()` 的最终否决 | 低——查错只是"多花一次检索配额"或"这条法规的深挖结果标 insufficient_capped"，不影响 `status`/`confidence` 本身 |
| `next_query` 生成方式 | 封闭映射：LLM 只在 `gap_type` 三选一枚举里做分类，程序按枚举结果拼接预设修饰词 | 开放式：LLM 直接生成任意查询词字符串，不经过枚举映射 |
| 允许的开放度更高的原因 | — | 正是因为查错代价低，才被允许把"下一步搜什么"这件事完全交给LLM自由生成，而不是像 reflect 那样收窄进三选一封闭空间——这是《RegPilot_过滤架构_技术文档_v2》附录"已否决的中间方案"里明确记录的风险分级判断，本文档不重复该记录，只引用结论 |

**否决权边界（贯穿全文档，任何后续迭代不得违反）**：`node_deep_dive` 的一切判断都不改变
`determine_status()` 已经算出的 `status`/`confidence`，也不改变 `categorize_active_regulations()`
的分组结果。它只新增两个独立字段——`deep_dive_results`/`deep_dive_log`——是纯粹的附加信息层，
不是过滤链路的延伸。这条边界在《RegPilot_过滤架构_技术文档_v2》§2.5.1/§4 已经从展示侧的角度重申过，本文档从生产侧
再次确认：本节点内部没有任何一行代码会回写 `status`/`confidence`/`is_forced_retain` 等既有字段。

---

## 二、值不值得深挖：`should_deep_dive()`（纯规则，零LLM）

```python
def should_deep_dive(item, market) -> tuple[bool, str | None]:
    regulation_id = item.get("regulation_id")
    if not regulation_id:
        return False, "无regulation_id，非规划范围内法规，不深挖"
    if item.get("is_forced_retain"):
        return False, "强制保留占位条目，来源本身不可信，不深挖"
    return True, None
```

**为什么是纯规则，不调用LLM**：这一步的候选空间本身可完全枚举——"有没有身份"、"是不是强制保留占位"
都是已经写入 State 的确定性布尔字段，不存在"依赖上下文的多解判断"这个引入LLM决策点的前提（判据见
`Overview.md` 第五节）。写死规则比引入LLM更诚实，也更省成本。

**两条排除条件的语义**：

- **无 `regulation_id`**：deep_dive 回答的是"这条具体法规怎么落地"，没有身份就没有"这条"可言——
  这与 `node_reflect`/`node_compare` 对无身份噪音条目的排除是同一条纪律（"弱信号/无信号不参与需要
  身份锚点的下游判断"）。
- **`is_forced_retain=True`**：来源本身可信度存疑（两轮搜索都没找到可靠来源），对这样的来源做深挖
  等于在不可信的地基上盖结构化结论，风险和"给强制保留条目算优先级分数"（`node_compare.py` 里已经
  修复过的同类问题）是同一类错误，因此在最前面就拦掉。

**`disputed` 状态法规不在这一层被跳过**——这是一条需要单独强调的设计原则：

```python
# 注：disputed 状态法规不再在这里跳过——原设计误把"要不要展示确定性
# 结论"和"要不要跑深挖循环搜集证据"混在同一个判断点
```

"要不要展示确定性结论"和"要不要跑深挖循环搜集证据"是两件独立的事。后者应该无条件进入循环——哪怕
最终因为适用性存疑而抑制展示（见 §四），检索本身仍然值得做，因为一旦用户后续通过
`node_attribute_gateway` 确认了适用性（`disputed_threshold_confirmed_ids` 命中），已经检索到的信息
不应该被浪费。抑制发生在循环**内部**（`deep_dive_one_item()`），不发生在这个前置判断点——这条边界
由测试 `TestShouldDeepDive::test_disputed_not_skipped_here` 锁定（见《RegPilot_测试与指标体系_技术文档_v2》§6.10）。

**函数结构保留了扩展挂钩点**：`should_deep_dive` 目前只有两条排除规则，但函数签名和返回值形态
（`bool, str|None`）为未来其他"低优先级/不值得深挖"信号预留了空间，不需要改变调用方
（`node_deep_dive()` 主循环）的消费方式。

---

## 三、Sufficiency 判断循环：LLM单步开放式输出

### 3.1 两阶段调用：判断充分性 → 结构化抽取

单条法规的深挖不是"搜一次、总结一次"，而是两个职责独立的LLM调用：

1. **`_assess_sufficiency()`**：给定当前已收集的信息（`accumulated_context`），判断是否足以回答
   "测试项/流程/找谁做/周期/费用"这一组问题。输出 `{"sufficient": bool, "next_query": str|None,
   "reasoning": str}`。
2. **`_extract_structured_findings()`**：仅在 `sufficient=True` 之后调用一次，把已收集信息整理成
   结构化字段（`test_items`/`certification_process`/`responsible_party_note`/
   `estimated_timeline_range`/`estimated_cost_range`）。

**为什么拆成两次调用而不是一次搞定**：判断"够不够"和"抽取具体内容"是两个不同性质的任务——前者
是一个持续迭代的循环控制信号（每轮都要问），后者是终态的一次性整理动作（只在循环结束时问一次）。
合并成一次调用会导致每一轮重试都要求LLM重新生成一遍完整的结构化字段，即使内容还不够也要"先编一版
占位结果"，这与《RegPilot_过滤架构_技术文档_v2》"评估必须真实，不允许静默降级为默认判定"的核心原则冲突——宁可到最后
一步才产出结构化字段，也不要在信息不足的中间轮次里产出任何看起来像结论的东西。

### 3.2 循环编排：`deep_dive_one_item()`

```
第1轮：_assess_sufficiency(accumulated_context)
        │
        ├─ sufficient=True → 跳出循环，进入抽取阶段
        │
        ├─ assessment 解析失败（None）→ 立即终止（不重试）
        │
        ├─ next_query 与上一轮规范化后相同 → 判定原地打转，立即终止
        │
        └─ iteration > MAX_DEEP_DIVE_RETRIES 或 next_query 为空 → 终止
                │
                ▼
        执行 _search_for_deep_dive(next_query) 补充检索，累积进 accumulated_context
                │
                ▼
        第2轮：_assess_sufficiency(新的 accumulated_context) ── 循环回到上面判断 ──
```

**四类终止条件，穷尽覆盖，任一命中即停**（与 `node_reflect` 的 gap-driven 重试终止条件设计同源，
但具体阈值和判断对象不同）：

| 终止条件 | 触发时机 | 语义 |
|---|---|---|
| 判定充分 | `assessment.get("sufficient") is True` | 正常收尾，进入结构化抽取 |
| 评估解析失败 | `_assess_sufficiency()` 返回 `None`（LLM异常/非法JSON） | 没有依据判断是否该继续，不做盲目重试，直接终止——"评估必须真实"原则的延伸 |
| 原地打转 | 连续两次 `next_query` 规范化（`_normalize_query()`，去除大小写/多余空格）后完全相同 | 提前终止，不浪费剩余重试配额 |
| 硬上限 | `iteration > MAX_DEEP_DIVE_RETRIES`（=2，即最多"首次判断+2轮重试"）或 LLM 未给出 `next_query` | 保险丝角色，不给LLM覆盖这个边界的权限 |

**循环耗尽后的最终状态**：`sufficiency_status` 初始化为 `"insufficient_capped"`，只有真正走到"充分"
分支才会被改写为 `"sufficient"`（随后可能因为 disputed 抑制或抽取解析失败被进一步改写，见下方状态
流转表）。这意味着任何一种终止条件命中时的默认落点都是"信息不完整"这个诚实状态，不存在"循环异常
退出却误报为已完成"的路径。

### 3.3 开放式 `next_query` 生成为什么被允许

与 `node_reflect` 的 gap-driven 重试形成对照：那边把"下一步查什么"收窄进 `gap_type` 三选一的封闭
枚举，程序按枚举结果拼接预设修饰词，LLM 不直接生成查询字符串本身。这里则允许 LLM 直接输出任意
`next_query` 字符串。

原因见本文档 §一 的对照表：deep_dive 查错的代价是"多花一次检索配额"或"该法规深挖结果标记为信息
不完整"，不会像 reflect 的身份/时效判定那样错误地影响 `determine_status()` 的最终否决。风险等级
更低，因此允许把"决策空间是否存在分支、分支选择是否依赖具体上下文"这个判据（`Overview.md` 第五节）
兑现为更高的开放度——`next_query` 生成天然依赖当次已检索到的具体内容，不是预设模板问题列表能覆盖的，
这正是"存在多个合理分支、分支选择依赖上下文"这一前提成立的场景。

### 3.4 原地打转检测的实现细节

```python
def _normalize_query(q: str | None) -> str:
    if not q:
        return ""
    return re.sub(r"\s+", " ", q.strip().lower())
```

只做大小写和空白规范化的字符串比较，不做语义层面的相似度判断——这与 `node_reflect` 的 gap 判断
原地打转检测（比较 `(gap_type, missing_entity规范化后)` 元组）思路一致，都是"用最简单可靠的信号
判断是否在打转"，不引入额外的LLM调用去判断"这两次查询是不是本质相同"，因为那本身又是一次需要
评估准确性的判断，边际复杂度收益不成比例。

---

## 四、disputed 三态消费：`is_disputed` 判断与 `disputed_suppressed` 抑制

**权威边界重申**：本节只讲 deep_dive 侧如何**消费**已经算好的 `disputed_threshold_judgments` 结果，
三态判断（`applies`/`not_applies`/`unconfirmed`）本身的计算权威在《RegPilot_输入解析与澄清架构_技术文档_v1》，
`node_plan.py` 如何据此产出 `plan_metadata.disputed_threshold_confirmed_regulations` 列表的权威在
《RegPilot_检索与规划架构_技术文档_v2》§2.5。这条消费逻辑目前没有被其他文档记录过——《RegPilot_过滤架构_技术文档_v2》§2.3.1
记录的是 validate/reflect 侧的 relevance 打分身份上下文模板覆盖，是完全独立的另一处消费点。

### 4.1 `is_disputed` 的计算

```python
regulation_meta = config_loader.get_regulation_meta(target_market, regulation_id)
is_disputed = (
    bool(regulation_meta and regulation_meta.get("status") == "disputed")
    and regulation_id not in disputed_threshold_confirmed_ids
)
```

`disputed_threshold_confirmed_ids` 由 `node_deep_dive()` 主函数从
`plan_metadata.disputed_threshold_confirmed_regulations` 读出、组装成集合后传入
`deep_dive_one_item()`——这些法规虽然 `markets.yaml` 里永久标注 `status: disputed`（如
`LVD_2014_35`），但已经在更早的 `parse_graph` 阶段被 `node_attribute_gateway` 的数值阈值判断
确认适用，`is_disputed` 因此为 `False`，不触发下方的抑制逻辑。

**三态穷尽覆盖**（对应《RegPilot_测试与指标体系_技术文档_v2》§6.10 `TestDeepDiveIsDisputed` 的三个测试方法，本文档
只说明设计意图，不重复断言）：

| 场景 | `is_disputed` | 展示效果 |
|---|---|---|
| disputed 且未被数值阈值确认（`unconfirmed` 或从未触发澄清） | `True` | 即使信息充分也抑制结构化结论（见4.2节） |
| disputed 但已被数值阈值确认适用（`regulation_id ∈ disputed_threshold_confirmed_ids`） | `False` | 正常放行，与非disputed法规一致 |
| 非disputed法规 | `False`（恒定） | 不受 `disputed_threshold_confirmed_ids` 取值影响——`unconfirmed`/传空集合等价 |

### 4.2 抑制逻辑：`disputed_suppressed` 状态的产生

```python
if sufficiency_status == "sufficient":
    if is_disputed:
        sufficiency_status = "disputed_suppressed"
        findings = None
    else:
        findings = _extract_structured_findings(...)
        if findings.get("_extraction_parse_failed"):
            sufficiency_status = "insufficient_capped"
```

**关键设计**：抑制判断发生在"已经判定充分"**之后**，不是在循环开始前就跳过整条法规——即使法规
适用性存疑，检索循环仍然完整走完（应验 §二 里"要不要展示结论"和"要不要跑循环搜集证据"分离的
设计原则）。只是在信息真的收集充分的那一刻，系统主动选择不生成确定性的测试项/流程/费用结论，
把 `sufficiency_status` 改写为 `disputed_suppressed`，`findings` 保持 `None`，因此这条循环也
省下了一次结构化抽取调用（成本副产品，不是主要设计动机）。

**为什么不能把"信息看似充分"包装成"测试项是这些"**：法规适用性本身仍存在争议（比如充电宝工作
电压是否达到 LVD 的 75V 门槛尚未确认），如果这时候还生成一份"测试项：XX、XX；预估周期：X周"这样
的确定性清单，会给用户一个错误的确定性印象——用户可能会据此直接安排认证测试，而这条法规原本可能
根本不适用。这与《RegPilot_过滤架构_技术文档_v2》里 relevance 打分环节对 disputed 法规"允许LLM给出合理低分而非强行
引导选1"是同一条设计哲学的下游延续：**知道多少、就展示多少确定性，不允许因为"看起来信息够了"而
超额承诺结论的确定性**。

### 4.3 状态流转全貌（`sufficiency_status` 四值穷尽）

| 值 | 触发条件 | `test_items` 等字段                                                  |
|---|---|-------------------------------------------------------------------|
| `sufficient` | 判定充分，且非disputed（或已被数值阈值确认），结构化抽取成功 | 完整填充                                                              |
| `disputed_suppressed` | 判定充分，但 `is_disputed=True` | 恒为 `None`，展示层给出"适用性存疑，不生成确定性结论"提示（见《RegPilot_过滤架构_技术文档_v2》§2.5.1） |
| `insufficient_capped` | 循环耗尽仍未判定充分；或判定充分但结构化抽取解析失败 | 部分/占位（`NO_DATA_PLACEHOLDER`），展示层追加"建议直接联系认证机构"提示                  |
| `skipped_low_priority` | `should_deep_dive()` 判定不值得深挖（见 §二） | 全部为 `None`/占位，`skip_reason` 说明原因                                  |

---

## 五、检索复用与官方域名限定

`_search_for_deep_dive()` 复用 `node_reflect.get_tavily_client()`（同一个 Tavily 客户端构造函数，
不是重新写一份初始化逻辑），检索时限定 `include_domains` 为当前市场 `official_sources` 的域名列表
——这与 `node_retrieve`/`node_reflect` 一贯的"域名白名单优先于全网搜索"原则一致，deep_dive 检索
不应该比正式的法规检索更宽松。

检索失败（网络异常/API错误）返回空字符串，不抛异常向上传播——deep_dive 是锦上添花的信息补充层，
单次检索失败不应该中断整条法规的处理，这与其他节点里"容错优先于严格，但仅限旁路组件"的原则一致
（deep_dive 本身正是这类旁路组件的典型案例：它的失败不影响 `status`/`confidence` 主流程）。

**monkeypatch 目标提醒**（供后续维护者，与《RegPilot_测试与指标体系_技术文档_v2》§6.10 的记录一致，本文档不重复展开）：
`node_deep_dive.py` 内部 `from src.nodes.node_reflect import get_tavily_client` 创建的是本模块
自己的具名引用，测试/调试时需要 patch `node_deep_dive_mod.get_tavily_client`，patch
`node_reflect.get_tavily_client` 对这条调用路径不生效。

---

## 六、成本/幻觉护栏

### 6.1 `NO_DATA_PLACEHOLDER`：禁止编造具体数字

```python
NO_DATA_PLACEHOLDER = "未搜到具体信息，建议咨询认证机构"
```

`DEEP_DIVE_EXTRACTION_PROMPT_TEMPLATE` 里显式约束：

> `estimated_timeline_range` / `estimated_cost_range` 这两个字段只能照抄以上信息中明确出现的
> 具体数字/描述；以上信息中没有出现具体周期或费用时，字段值必须填 `{no_data_placeholder}`，
> 禁止自行估算或凭经验编造任何数字。

这是"具体数字/费用/周期这类信息一旦说错代价是真金白银"这条风险认知在 prompt 层面的落地——与
项目里"`regulation_id` 不能被LLM生成"是同一类护栏原则的延伸：**结构化抽取阶段禁止编造具体数字，
抽不到就用统一占位文案，不允许"看起来像是查到了"的伪信息进入报告**。`_extract_structured_findings()`
解析失败时同样统一走这个占位值，不是每次失败各自发挥。

### 6.2 这条护栏与 `node_compare.generate_conflict_warnings()` 的呼应

`node_compare.py` 在生成跨市场警示文案时，同样对 `deep_dive_summary` 只读上下文提出了"若某字段
标注为'未搜到具体信息'，必须如实转述该状态，不得替换为具体数字"的要求（见该文件
`CONFLICT_WARNING_PROMPT_TEMPLATE`）——这条约束的存在前提正是本节点先诚实产出了 `NO_DATA_PLACEHOLDER`
占位值，而不是让下游节点自己再去判断"这个数字是不是编的"。护栏在**产生数据的这一层**就设好，
下游只需要"如实转述"，不需要重新判断真伪，这是分层护栏设计的正确顺序。

### 6.3 与"评估必须真实"原则的整体关系

| 场景 | 护栏落地方式 |
|---|---|
| sufficiency 判断本身解析失败 | 不重试、不兜底猜测，直接终止（§3.2） |
| 结构化抽取解析失败 | `sufficiency_status` 改判 `insufficient_capped`，字段填占位值，不是"看起来正常"的假结果 |
| disputed 法规即使信息充分 | 主动抑制确定性结论，不因为"信息看起来够了"就超额承诺（§4.2） |
| 具体周期/费用无来源支撑 | 统一占位文案，不允许LLM自由估算（§6.1） |

四条护栏共同构成"deep_dive 宁可展示不完整，也不展示看起来完整但不可靠"的一致立场，这与主流程
`node_validate`/`node_reflect` 对"parse_failed"/"source_missing"的诚实标注是同一条项目级纪律
在决策支持层的延伸，不是这个节点独有的新设计。

---

## 七、与 `node_compare.py` 的消费关系（简述）

多市场对比场景下，`node_compare._build_deep_dive_context()` 会从各市场分支的 `deep_dive_results`
里，只挑出与本次警示文案相关的法规（出现在结构性冲突列表或优先级排序前5名里的
`regulation_id`），拼成一段只读文本追加进 `generate_conflict_warnings()` 的 prompt。

**边界（与"排序公式确定性"原则同源，供后续维护参考，完整职责归属见《RegPilot_编排层架构_技术文档_v1》§4.2/§4.3/§4.4）**：

- deep_dive 数据**不参与** `compute_priority_ranking()` 的加权公式——区间估算不是精确数，参与
  打分公式会让排序结果"看起来精确但底层模糊"。
- deep_dive 数据**不改变** `detect_structural_conflicts()` 的探测结果——冲突判定仍然只看跨市场
  `status` 是否一致这一条结构性事实，与 deep_dive 完全无关。
- `deep_dive_results` 缺失该法规的 `regulation_id`（该法规 `should_deep_dive()` 判定跳过、或
  对应市场分支尚未跑过 deep_dive 节点）时，`_build_deep_dive_context()` 静默跳过，不报错、不
  影响 `conflict_warnings` 的正常生成——deep_dive 数据是"有则更好、没有也不影响主流程"的增量
  信息，不是必需依赖。

这条消费关系目前只有这一处（`node_compare.py` 内部注释），本文档不展开 `node_compare.py` 排序
框架/冲突探测本身的实现，那部分职责权威归属于《RegPilot_编排层架构_技术文档_v1》（该文档
§4.2/§4.3/§4.4 引用本节结论，不重复）。

---

## 八、审计埋点（简述，字段格式权威见《RegPilot_LLM决策审计_技术文档_v2》）

`record_deep_dive_audit()` 在 `_assess_sufficiency()` 每次调用后无条件记录一次
（`call_tag="deep_dive_sufficiency"`），不经过LLM决策审计（轨道C）通用的 `should_audit()` 采样判断
——与 `forced_retain_fallback`/`reflect_gap_assessment` 是同一条设计原则：调用量本身受
`MAX_DEEP_DIVE_RETRIES` 约束（每条法规最多 3 次），审查价值高于抽样成本。

`trigger_reason` 按判断结果三分：`gap_assessment_normal`（正常判断，无论充分与否）/
`gap_assessment_loop_detected`（判定原地打转）/`gap_assessment_parse_failed`（LLM异常或非法
JSON）——命名沿用与 `node_reflect` gap-driven 重试相同的前缀（`gap_assessment_*`），是刻意的
命名统一，两个节点的审计记录在人工标注时可以用同一套心智模型理解"这次判断是正常/打转/失败"，
不需要为 deep_dive 单独学一套新术语。

字段本身的完整schema（`sufficient`/`next_query`/`reasoning`/`round_tag` 等）与写入位置的容错设计，
权威定义在《RegPilot_LLM决策审计_技术文档_v2》，本文档不重复维护第二份字段定义。

---

## 九、架构边界（防止后续迭代破坏现有设计）

- **不要**让 `node_deep_dive.py` 里的任何判断改写 `status`/`confidence`/`is_forced_retain` 等
  既有字段——这是本文档 §一 反复强调的否决权边界，deep_dive 只新增独立字段，不参与过滤链路。
- **不要**把"要不要展示确定性结论"和"要不要跑深挖循环搜集证据"合并成同一个前置判断点——
  `should_deep_dive()` 不检查 disputed 状态，抑制逻辑必须留在循环内部（§二/§四）。
- **不要**在 sufficiency 判断失败/原地打转/达到硬上限时静默补一份"看起来正常"的结构化结果——
  终态必须诚实落在 `insufficient_capped`（或对应状态），字段值走 `NO_DATA_PLACEHOLDER`。
- **不要**在 `node_deep_dive.py` 里直接调用 `evaluate_disputed_threshold()` 重新计算三态判断——
  计算权威只在 `node_attribute_gateway`（`parse_graph` 内部），本节点只做"读已有判断结果、
  计算 `is_disputed` 布尔值"这一件事（与《RegPilot_过滤架构_技术文档_v2》§2.3.1 对 validate/reflect 侧的同一条
  禁令一致，是这条项目级纪律的第三处应用）。
- **不要**让结构化抽取阶段的 prompt 允许"合理估算"或"行业经验补充"具体数字/费用/周期——这一层
  的护栏比 `node_report.generate_action_suggestions()`（允许"可以结合行业经验补充认证周期"）
  更严格，因为这里产出的是被明确标注为"结构化落地信息"的字段，用户更容易直接采信，容错空间必须
  更小。
- **不要**为了让 `_build_deep_dive_context()` 的展示更丰富，把 deep_dive 数据接入
  `compute_priority_ranking()` 的加权公式或 `detect_structural_conflicts()` 的探测逻辑——
  两条边界见 §七，是刻意维持的独立信息层。
- **不要**修改 `_normalize_query()` 引入语义相似度判断——原地打转检测刻意保持字符串规范化比较
  的简单实现，见 §3.4 的理由说明。

---

## 十、已知边界与待办

1. **`MAX_DEEP_DIVE_RETRIES=2` 是占位值，尚无真实多市场运行数据校准**：与 `priority_scoring.py`
   的权重占位值是同一类"框架先上线观察，具体数值待真实样本反哺"的处理方式，不代表当前数字有
   经过实证调优。
2. **"合规服务/费用参考数据层"尚未接入**：`node_deep_dive.py` 目前直接从检索内容中抽取周期/
   费用信息，抽不到就诚实占位（见 §六），但还没有一张独立维护的"认证机构名录、费用区间参考表"
   来进一步降低幻觉风险。`Overview.md` §六已将这一点列为"仍然成立的局限"，本文档重申：这类
   数据层如果未来接入，需要与现有 `NO_DATA_PLACEHOLDER` 护栏同等严格的设计，不能降低当前标准。
3. **`_extract_structured_findings()` 的字段抽取粒度较粗**：`test_items` 是一个字符串列表，没有
   进一步结构化为"测试标准编号+测试机构"这类更细粒度的字段，当前版本认为这个粒度足够支撑报告
   展示，是否需要细化留待后续基于真实用户反馈评估，非本轮缺陷。
4. **`_search_for_deep_dive()` 的 `max_results=3` 与 `search_depth="advanced"` 是硬编码值**，
   未接入 `SEARCH_CONFIG` 三档配置体系（该体系目前只服务 `node_retrieve`/`node_reflect`）——
   是否需要让 deep_dive 检索也接入统一的检索量配置，属于产品判断题，当前不是已确认的设计承诺。

---

## 十一、当前架构依赖的字段/函数清单

| 类别                                          | 名称 | 来源 |
|---------------------------------------------|---|---|
| 节点函数                                        | `should_deep_dive()` / `deep_dive_one_item()` / `node_deep_dive()` | `node_deep_dive.py` |
| 内部函数                                        | `_assess_sufficiency()` / `_extract_structured_findings()` / `_search_for_deep_dive()` / `_normalize_query()` | `node_deep_dive.py` |
| 模块常量                                        | `MAX_DEEP_DIVE_RETRIES`（=2） / `NO_DATA_PLACEHOLDER` | `node_deep_dive.py` |
| JSON解析                                      | `parse_json_output()`（容错剥离```json围栏+`json.loads`） | `src/utils/llm_json.py`（与 `node_attribute_gateway.py` 共用，见《RegPilot_检索与规划架构_技术文档_v2》迁移说明） |
| 依赖读取                                        | `get_tavily_client()` | 从 `src.nodes.node_reflect` 引入（具名引用，见§五 monkeypatch 提醒） |
| 依赖读取                                        | `config_loader.get_regulation_meta()` / `config_loader.load_market_config()` | `config_loader.py` |
| State字段（读取）                                 | `supplemented_regulations` / `target_market` / `product_category` / `plan_metadata.disputed_threshold_confirmed_regulations` | `state.py` |
| State字段（写入）                                 | `deep_dive_results`（`{regulation_id: {...}}`） / `deep_dive_log` | `state.py` |
| 审计                                          | `record_deep_dive_audit()` / `set_audit_round()` | `src/utils/llm_audit.py` |
| 下游消费方（展示侧，权威见《RegPilot_过滤架构_技术文档_v2》§2.5.1） | `render_regulation_item()` / `_render_deep_dive_block()` / `build_report_summary_stats(deep_dive_results=...)` | `node_report.py` / `report_summary_utils.py` |
| 下游消费方（跨市场只读上下文，权威见《RegPilot_编排层架构_技术文档_v1》） | `_build_deep_dive_context()` / `generate_conflict_warnings(deep_dive_summary=...)` | `node_compare.py` |

若上述任一项缺失：`node_deep_dive()` 会在导入阶段直接报错（`from src.utils.llm_json import
parse_json_output` 失败，或 `from src.nodes.node_reflect import get_tavily_client` 失败）；
`plan_metadata.disputed_threshold_confirmed_regulations` 若未正确传入，`disputed_threshold_confirmed_ids`
退化为空集合，等价于该机制不存在时的行为（所有 disputed 法规一律走抑制分支，不报错，静默退化，
与《RegPilot_检索与规划架构_技术文档_v2》记录的同类退化行为一致）；`deep_dive_results` 若未正确写回 State，
`node_report.py`/`node_compare.py` 的对应消费方会因取不到值而静默跳过展示，不报错。