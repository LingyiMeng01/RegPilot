# RegPilot 输入解析与澄清架构 技术文档

版本：v1　日期：2026-08

范围：`node_parse_input.py` / `node_clarify_market_category.py` / `node_attribute_gateway.py` /
`graph.py`（`build_parse_graph()` 及两条条件边）/ `config_loader.py`（本子系统相关的候选集生成、
属性解析、disputed_threshold 判定函数）/ `llm_audit.py::record_parse_input_audit()` /
`main.py::resolve_user_input()`（`parse_graph` 唯一驱动方，含 interrupt/resume 循环）/
`state.py`（本子系统读写的字段，仅引用不重复定义）

不涉及：`main_graph`（`input→plan→...→report`）内部节点逻辑（见《RegPilot_检索与规划架构_技术文档_v2》
《RegPilot_过滤架构_技术文档_v2》《RegPilot_DeepDive与决策支持架构_技术文档_v1》）；
`orchestrator_graph`/`market_branch_worker`/`node_compare` 的多市场fan-out、进程级隔离、
跨市场统计对比等编排层话题（计划另立《RegPilot_编排层架构_技术文档_v1》文档，本文档仅在"与
main_graph/编排层的边界"一节说明衔接关系，不展开编排层内部实现）；测试覆盖细节（见
《RegPilot_测试与指标体系_技术文档_v2》§6.5/6.6/6.12）；LLM决策审计（轨道C）整体架构与采样策略
（见《RegPilot_LLM决策审计_技术文档_v2》，本文档只说明
`record_parse_input_audit()` 在本子系统里记录什么、为什么单独成线）。

---

## 一、职责边界：parse_graph 在三层图结构中的位置

系统由三个独立编译的 LangGraph 组成：`parse_graph`（本文档范围）→ `main_graph`（单市场检索/验证/
报告主流程）→ `orchestrator_graph`（多市场编排）。`parse_graph` 是最上游的一层，唯一职责是把用户
的自由文本，转化为下游两层图能够直接消费的标准化输入：`target_markets`（列表）、`product_category`、
`product_attributes`、`attribute_source`、`sales_mode`/`sales_scale`、`disputed_threshold_judgments`、
`unmapped_user_context`。

`main_graph` 拿到的 `target_market`/`product_category` 永远是标准化过的（见 `node_input.py` 的
"只做字符串归一化，不做语义理解"定位）；`orchestrator_graph` 的 Send fan-out 长度、每个市场分支
拿到的 `product_attributes`/`disputed_threshold_judgments` 初始值，同样完全来自 `parse_graph` 的
产出。这意味着 `parse_graph` 一旦解析出错（比如把用户想要的"欧盟+日本"漏解析成只有"欧盟"），
下游两层图无法感知、也无法纠正——它们信任 `parse_graph` 交出的输入是完整且正确的。这是本文档
覆盖的子系统在整个架构里权重最高的原因：它是唯一一个"错了会静默传播、下游查不出"的环节。

`parse_graph` 与另外两层图的编译方式不同：它含多处 `interrupt()`，**必须**携带 `checkpointer`
才能编译——不带 checkpointer 编译出的图，第一次遇到 `interrupt()` 会直接报错（刻意的"快速失败"
设计，不提供一个"看起来能跑、实际中断语义缺失"的降级默认值）。`main_graph`/`orchestrator_graph`
虽然也接受可选的 `checkpointer` 参数，但目的是"运行崩溃后可从最近节点恢复"，与 `parse_graph`
"必须支持中断/恢复才能正常工作"是两种不同性质的依赖。

## 二、两类追问循环的统一驱动机制

### 2.1 为什么 `node_parse_input` 本身不含 `interrupt()`

`parse_graph` 只有一个真正做事的节点 `node_parse_input`，另外两个节点（`clarify_market_category`
/ `attribute_gateway`）只负责"暂停、等答案、把答案拼回 `raw_user_input`、路由回 `parse_input`"，
本身不调用任何 LLM。这是刻意的架构选择，原因是 LangGraph 的 `interrupt()` 恢复语义是**整个节点
函数从头重新执行**。如果 `interrupt()` 调用点直接放在 `node_parse_input` 内部，`resume` 后会把
该节点已经做过的 LLM 抽取调用重新触发一次（这次调用不会被自动缓存重放），既浪费成本又可能产出
与第一次不同的结果。因此含 `interrupt()` 的节点被拆成两个轻量壳节点，各自 `resume` 时重新执行
的只是"拼接字符串 + 自增计数器"这几行代码，代价可忽略。

`node_parse_input` 本身**不含** `interrupt()`，可以安全地在每次 `resume` 后重新执行——它每次都是
对累积到当前为止的**全部**用户输入文本做一次全新的、完整的重新解析（市场列表、品类、产品属性、
销售上下文、未映射内容一次性抽全，同一份 prompt 同时覆盖首次输入和两类追问答案）。这正是"自我
纠错能力"的来源：用户前面说错/说漏的内容可以在后续轮次里被自然纠正，不需要额外设计"修正"这个
动作本身。

### 2.2 两类追问循环对比

两类追问循环共享同一套"回答→拼回原文→整体重新解析"的模式，但触发条件、驱动节点、上限完全独立：

| 维度 | 市场/品类追问 | disputed_threshold 属性澄清 |
|---|---|---|
| 触发条件 | LLM 抽取后 `target_markets` 为空或 `product_category` 为空 | 某条法规的 `disputed_threshold` 依赖的产品属性尚未知晓（`evaluate_disputed_threshold()` 返回 `unconfirmed`） |
| 驱动节点 | `node_clarify_market_category` | `node_attribute_gateway` |
| 上限常量 | `MAX_CLARIFICATION_ROUNDS`（3轮，定义于 `graph.py`） | `MAX_ATTRIBUTE_CLARIFICATION_ROUNDS`（5轮，定义于 `node_attribute_gateway.py`） |
| 超限后的降级行为 | 保持 `needs_clarification=True`，路由到 `END`，交给 `main.py::resolve_user_input()` 抛出 `RuntimeError` 终止 | 剩余属性强制转入 `unconfirmed`，等价于"该机制不存在时"的原有行为，流程正常继续，不会卡死 |
| 单批提问上限 | 无（一次只追问一件事：缺市场还是缺品类，或两者都缺） | `MAX_ATTRIBUTE_QUESTIONS_PER_BATCH`（20条，安全阀，当前真实数据下只有1条 LVD 会触发） |
| interrupt() payload 结构 | `{"stage": "market_category", "reasons": [...]}` | `{"stage": "attribute_clarification", "round": int, "questions": [...]}` |
| resume 载荷类型 | 用户下一轮输入原文（`str`） | 用户对本轮全部问题的一段自然语言回答（`str`，非按属性拆分的字典） |

两条循环的终止条件设计不对称是有意的：市场/品类是**流程能否继续的前提**（没有市场/品类，
`main_graph`/`orchestrator_graph` 根本无法确定检索范围），超限即终止整个流程；`disputed_threshold`
属性澄清是**精细化判断的加分项**（没问清楚时，法规照常按原有 `disputed` 展示逻辑走开放流程，
不影响法规是否出现在报告里，只影响"是否用确定性数值判断代替语义猜测"这一层），因此超限时降级
为原有行为而不是终止流程，符合"这套机制不存在时系统应该怎么运行"这条向后兼容基准线。

### 2.3 图结构与循环路径

```mermaid
flowchart TD
    ENTRY([main.py::resolve_user_input 首次invoke]) --> PI

    subgraph parse_graph["parse_graph（必须带 checkpointer）"]
        PI[parse_input<br/>统一解析：市场/品类/属性/<br/>销售上下文/未映射内容]
        CMC[clarify_market_category<br/>轻量中断节点，仅拼接原文+计数]
        AG[attribute_gateway<br/>disputed_threshold三态判断<br/>+轻量中断]

        PI -->|needs_clarification=True<br/>且未达MAX_CLARIFICATION_ROUNDS| CMC
        PI -->|解析成功<br/>needs_clarification=False| AG
        PI -->|needs_clarification=True<br/>已达轮数上限| END1([END：仍需澄清])
        CMC -->|interrupt 拿到用户下一轮输入<br/>拼回 raw_user_input，resume后| PI
        AG -->|pending_attribute_questions 非空<br/>interrupt 拿到用户回答，resume后| PI
        AG -->|pending_attribute_questions 为空<br/>本轮无需追问/已达轮数上限| END2([END：解析完成])
    end

    END1 --> RAISE[main.py 抛出 RuntimeError 终止]
    END2 --> NEXT[main.py 构建 run_id<br/>调用 main_graph 或 orchestrator_graph]
```

关键点：`clarify_market_category → parse_input` 是无条件边（一旦进入必然回到 `parse_input`）；
`attribute_gateway` 的出边是条件边，取决于本轮解析完之后**是否还有新的待澄清属性**——这个判断
在 `node_attribute_gateway` 内部完成（详见 §4），不是简单的"问过一次就一定再问一次"。

`_route_after_parse_input()` 的超限判断用 `clarification_round`（已完成的追问循环次数，从0开始）
而非"已消耗的用户输入轮数"，两者相差1（首轮输入在调用方 `invoke()` 时已经提供，不经过
`clarify_market_category` 节点计数）。`MAX_CLARIFICATION_ROUNDS=3` 语义是"最多3轮用户输入"，因此
该节点允许的追问循环上限是 `MAX_CLARIFICATION_ROUNDS-1` 次（1次首轮 + 最多2次追问 = 3轮）。

### 2.4 `pending_attribute_questions` 的上下文注入

`node_attribute_gateway` 触发新一轮 `interrupt()` 时，会把本轮打包的问题列表写入
`pending_attribute_questions`（`{"regulation_id", "regulation_name", "attribute", "question"}`
的列表）。这个字段存在的唯一目的：`node_parse_input` 在紧接着的下一次执行中读取它，把"当前正在
追问什么"注入 prompt 上下文——否则 LLM 拿到用户一句"80"或"不知道"，完全没有依据判断这是在回答
哪个问题。

`node_parse_input` 消费完该字段后必须显式清空（写回 `None`），避免残留到下一次已经不需要它的
执行里（比如用户在回答属性问题的同时又补充了一个新市场，下一轮解析这个市场时，不应该继续携带
上一轮已经解决的属性追问上下文）。

`_build_pending_attribute_context_block()`（`node_parse_input.py`）负责把该字段渲染成两部分：
一段面向 LLM 的追问上下文文本，以及供后续校验用的 `attribute` 标识列表——后者用于防止 LLM 幻觉
出一个本轮根本没问过的属性状态（见 §3.4）。

## 三、结构化抽取的字段与协议

`node_parse_input` 用同一次 LLM 调用（`json_mode=True`，`call_tag="parse_input"`）一次性抽取
市场、品类、产品属性、销售上下文、未映射内容五类信息，不拆成多次调用——用户一句话里这些信息
天然混杂在一起，拆开问只会增加成本且丢失上下文关联。

### 3.1 市场/品类：闭集选择 + 幻觉防护

候选集来自 `config_loader.get_llm_market_candidates()` / `get_llm_category_candidates()`，两者
都是从唯一权威定义（`MARKET_NAME_MAP` / `CATEGORY_REGISTRY`）派生，不额外维护第二份候选清单。

LLM 输出后，**无论输出内容是什么，都要经过候选集白名单过滤**才能生效：`market_codes` 逐个检查
是否落在 `{c["code"] for c in market_candidates}` 内，不在集合内的值被静默丢弃（不是报错，因为
一次输出里可能既有合法市场也有幻觉市场，丢弃幻觉部分、保留合法部分是正确行为）；`category_canonical`
同理，不在候选集内则视为 `None`。这是本节点最基础的防幻觉机制：不信任 LLM 输出本身合法，只信任
"LLM 输出 ∩ 候选集"。

三种"识别失败"情况需要分别给出不同的澄清文案，不能用同一句话覆盖：

| LLM 判断 | 语义 | 给用户的提示 |
|---|---|---|
| `market_out_of_scope=True` | 用户说得很清楚，但这个地区本身不在支持范围内 | 列出当前支持的完整市场清单 |
| `market_suggestion` 非空 | 用户表达方式没对上候选清单，但大概率对应某个具体候选 | "您想说的是「XX」吗？" |
| 两者都不满足 | 完全无法判断用户在说什么 | 通用引导文案 |

品类的多值检测是独立判断：`multiple_categories_detected=True` 时直接判定需要澄清（当前系统仅
支持单一品类分析），不落入上述三种单值判断路径——这与市场天然支持多值（一次可以查多个市场）
形成对比，是两个字段语义不对称的直接体现。

### 3.2 产品属性/销售上下文："提到就抽取，不提就不追问"协议

候选清单分别来自 `_build_attribute_candidates_for_prompt()`（只暴露 `PRODUCT_ATTRIBUTE_SCHEMA`
里 `status=active` 的属性，`reserved` 属性没有任何品类的默认值配置，暴露出来对下游没有实际效果，
只会让 prompt 变长）和 `_build_sales_context_candidates_for_prompt()`（`SALES_CONTEXT_SCHEMA` 全量
暴露，无 active/reserved 区分）。

未被用户提及的属性/销售上下文字段**不追问**，缺失部分完全依赖后续的默认值兜底
（`resolve_product_attributes()`，产品属性有 `CATEGORY_DEFAULT_ATTRIBUTES` 品类默认值；销售上下文
没有类似兜底，缺失就是 `None`）。这是有意的产品设计取舍，不是遗漏：属性数量级远大于市场/品类，
每个缺失都追问会导致交互轮次爆炸；市场/品类没有"合理默认值"这个概念（不存在"大多数用户其实想
问欧盟"这种假设），而产品属性天然有品类默认值兜底，两者的追问必要性因此不对称。

**这条协议与 disputed_threshold 强制追问是两套独立机制**，边界必须清楚：
- 本协议管的是 `mentioned_attributes`（enum/boolean/numeric 通用），提到就收，没提到就用默认值
  或保持缺失，**不会主动打断流程去问**。
- `node_attribute_gateway` 管的是"某条 `disputed_threshold` 法规的适用性判断依赖某个数值属性，
  且该属性当前完全未知"这一种更窄的情况，**会主动打断流程追问**（见 §4）。
- 两者共用同一个 `mentioned_attributes`/`product_attributes` 数据管道——用户在回答
  `attribute_gateway` 的追问时提供的值，同样通过本节的抽取协议解析、写入
  `product_attributes`，`attribute_gateway` 不自己解析用户回答（详见 §4 的"答案回灌统一"设计）。

### 3.3 数值型属性抽取规则

`type=="numeric"` 的属性（当前唯一真实案例：`voltage_v`，驱动 `LVD_2014_35` 的电压阈值判断）
与 boolean/enum 共用同一套"提到就抽取"协议，但校验规则更严格：

- 必须是真实数字，且**显式排除 `bool`**——Python 里 `isinstance(True, (int, float))` 为
  `True`，若不单独判断排除，LLM 把"是否知道电压"这类问题的布尔回答误抽成 `voltage_v=1` 这种
  语义错误的值会被静默接受。
- 模糊表述（如"大约100V左右"）被直接丢弃，不做单位换算、不做模糊估算——prompt 显式要求"只接受
  数字+单位的明确表述，如`20V`"，抽不准就不抽，宁可留给 `disputed_threshold` 三态判断走
  `unconfirmed` 分支（该分支的产品设计本就是为了兜住"用户提了但不够精确"的输入），也不在这一层
  引入猜测——与项目"评估必须真实，不允许静默降级为默认判定"这条贯穿全系统的原则一致。

### 3.4 `attribute_clarification_status`：拒答判定

该字段只在 `pending_attribute_questions` 非空时才需要 LLM 填写（prompt 通过
`_build_pending_attribute_context_block()` 按需注入，为空时该字段固定输出 `{}`）。判定规则：

1. **只信任本轮真的问过的属性**——LLM 幻觉出一个不在 `pending_attrs`（本轮追问列表）范围内的
   属性状态时，直接忽略，不计入 `opted_out_attributes`。这条防幻觉规则与 §3.1 市场/品类的候选集
   过滤是同一种设计模式的重复应用。
2. **有值优先于矛盾的拒绝标记**——同一轮用户既给出了数值又被 LLM 标记 `user_declined=True`
   （这种矛盾信号在实践中会出现，比如用户先说"不知道"又立刻补了个数字），以有值为准，不计入拒答。
   判断依据是"该属性是否出现在 `mentioned_attributes` 里"，不是重新调用一次 LLM 做仲裁。
3. **声称拒绝且确实无值** → 计入 `opted_out_attributes`，跨轮次**只增不减**（用一次 `set` 并集
   运算实现，不存在"之前拒答过，后来又被移出名单"的路径——除非用户后续主动提供了该值，这属于
   "有值时怎么判"的范畴，与"要不要问"是两件独立的事，见下条）。
4. **回答仍然模糊**（既非明确数值也非明确拒绝）→ 既不计入拒答也不计入已解决，保留继续追问的
   机会，不会因为一次含糊回答就永久放弃该属性。

`opted_out_attributes` 只影响 `node_attribute_gateway` "要不要问"这个决策，不影响
`evaluate_disputed_threshold()` "有值时怎么判"这个决策——如果用户已经进入拒答名单，但后续因为
某种原因（如未来支持从其他信息间接推断）确实拿到了该属性的值，最终判断仍以实际值为准。

### 3.5 `unmapped_user_context`：展示边界

用户输入中提到、但未命中市场/品类/属性/销售上下文任何一个候选清单的内容片段，与其余字段同一次
LLM 调用中一并产出，不重复调用 LLM。这是一个**纯展示字段**，唯一消费方是 `node_report.py` 的
"用户提及但系统未据此判断"展示行。

**严禁**被 `applies_when`/`disputed_threshold`/`should_deep_dive` 等任何判断逻辑读取——这条边界
在 `state.py` 字段文档字符串和本节点代码注释里重复声明，是刻意的双重存档：如果只在一处声明，
未来某次改动完全可能在不知情的情况下让某个判断逻辑"顺手"读取了这个字段，而这个字段本身没有经过
任何候选集校验，允许它参与判断等于给幻觉开了后门。

## 四、disputed_threshold 三态判断与 node_attribute_gateway 的协同

`config_loader.evaluate_disputed_threshold()` 是纯函数（不调用 LLM——数值比较是确定性事实，不是
需要语义判断的场景），给定 `disputed_threshold` 配置和当前已知的 `product_attributes`，产出三态
之一：`applies`（确定适用）/ `not_applies`（确定不适用）/ `unconfirmed`（属性值未知）。该函数的
完整实现细节（单阈值两段式判断、多段阈值的窄实现说明）属于 `config_loader.py` 自身职责，本文档
不重复，只说明它如何被 `node_attribute_gateway` 消费。

`node_attribute_gateway` 每次执行的逻辑是一次完整的重新判断，不是"针对某一个属性做一次性追问"：

1. 用 `_collect_candidates()` 汇总所有目标市场里配置了 `disputed_threshold` 的法规（读
   `config_loader.get_disputed_threshold_regulations()`）。
2. 对每条候选调用 `evaluate_disputed_threshold()`，按结果三分：
   - 非 `unconfirmed` → 直接写入 `disputed_threshold_judgments`，不追问。
   - `unconfirmed` 但该属性已在 `opted_out_attributes` 里 → 同样直接写入（`outcome="unconfirmed"`），
     不追问，且 `source` 字段显式置 `None`（不落到任何默认字符串，因为这条判断根本没有真实来源）。
   - `unconfirmed` 且未拒答 → 加入 `pending` 列表，本轮需要追问。
3. `pending` 为空 → 本轮结束，路由到 `END`（見 §2.3 图中 `AG → END2`）。
4. `pending` 非空但已达 `MAX_ATTRIBUTE_CLARIFICATION_ROUNDS` 上限 → 剩余全部强制转
   `unconfirmed`，路由到 `END`。
5. 否则 → 打包本轮问题（受 `MAX_ATTRIBUTE_QUESTIONS_PER_BATCH` 限制，超出部分推迟到下一轮）,
   调用 `interrupt()`。

**"答案回灌统一"设计**（2026-08 改造，取代此前版本）：`node_attribute_gateway` 拿到用户对
`interrupt()` 的回答后，**不自己解析**这段话，而是原样拼进 `raw_user_input`，路由回
`node_parse_input` 走一次完整解析。这是本子系统内部最重要的一次架构决策，原因：

- 旧版本（已废弃）在本节点内部用一个 for 循环包住多次 `interrupt()`，每轮自己调用一次窄范围
  LLM 判断"这个数字是不是用户想说的电压"——问题是用户答案里可能包含超出这个窄问题范围的信息
  （新市场、其他属性），完全被忽略；且与 `node_parse_input` 已有的完整抽取能力重复维护了一份
  解析逻辑。
- 现在的设计下，法规身份在生成搜索词的那一刻就已经确定这一原则的姊妹版本：**用户意图的解析
  永远只有一处权威实现**（`node_parse_input`），`node_attribute_gateway` 只负责"要不要问、问
  什么"这个编排层面的决策，不参与"用户到底说了什么"这个理解层面的判断。

这也让"原地打转检测"这个此前需要单独设计的机制变得不再必要：旧版本需要比较"用户连续两轮是否
给出相同原话"来判断是否该终止，因为窄范围解析容易在同一个问题上反复卡住；现在答案先经过完整
解析才回到本节点，"这轮到底解决没解决"直接由 `product_attributes` 是否新增了值来判断，不需要
文本层面的重复检测。真正的终止机制只剩 §2.2 表格里的两条（拒答 / 轮数上限），完全对称，任何一条
命中都让该属性维持"这套机制不存在时"的原有行为。

## 五、审计：`record_parse_input_audit()`

`node_parse_input` 是下游一切判断（市场/品类/属性/`disputed_threshold`）的源头输入，审查价值
高于抽样成本，因此这条审计线**无条件全量记录**，不经过LLM决策审计（轨道C）通用的 `should_audit()`
采样判断——单次会话最多 `MAX_CLARIFICATION_ROUNDS(3) + MAX_ATTRIBUTE_CLARIFICATION_ROUNDS(5) ≈ 8`
次调用，量级与 `forced_retain_fallback`/`reflect_gap_assessment` 同级，抽样反而会漏掉真正该复核
的那几条。LLM决策审计（轨道C）的整体架构、三个记录现场划分、`label_audit.py` 标注流程等，见《RegPilot_LLM
决策审计_技术文档_v2》文档，本节只说明这条线自身的字段设计。

**`trigger_reason` 与 `outcome` 是两套独立的判断维度，不能合并**：

- `trigger_reason`（`initial_parse` / `market_category_clarification_parse` /
  `attribute_clarification_response_parse`）依据**进入本次执行时**的 state 上下文推导——
  `pending_attribute_questions` 是否非空、`clarification_round` 是否大于0。
- `outcome`（`resolved` / `needs_clarification`）依据**本次执行的输出**推导。

这与 `graph.py` 里的图路由判断（`_route_after_parse_input()`/`_route_after_attribute_gateway()`）
表面上都在读 state、都涉及"这次解析发生在什么阶段"，但服务目的完全不同：图路由决定"下一步该去
哪个节点"，只关心输出；这里的 `trigger_reason` 是审计标签，只关心输入上下文，二者不应合并成一份
读取逻辑——合并后一旦其中一方语义变化（比如未来图路由新增分支条件），另一方会被悄悄带偏。

`parsed_summary` 字段的 shape 随 `outcome` 完全不同（`resolved` 时是
`{target_markets, product_category, mentioned_attributes, sales_mode, sales_scale,
unmapped_user_context, newly_declined_attributes}`；`needs_clarification` 时是
`{market_codes_raw, category_canonical_raw, missing, reasons}`），两种 shape 不做统一，因为两种
场景下"值得标注者核对什么"根本不同——这是测试文档里"两种数据形状不能混用同一个测试工厂函数"
这条延伸原则的源头案例。

`record_parse_input_audit()` 与 `record_relevance_audit()`（LLM决策审计主线）不共用，理由同
`record_deep_dive_audit()` 的既有先例：relevance 审计记录的是"regulation_id+snippet→单一分数"，
这里记录的是"用户整句话→市场/品类/属性/销售上下文/未映射内容多字段联合抽取结果"，字段结构本质
不同，硬套会导致大量字段常年是无意义占位值。

LLM调用异常/非法JSON两条**基础设施故障**分支不经过这条审计线，走 `parse_llm_exception_count`
计数——"解析准不准"与"调用本身有没有跑成功"是完全不同维度的评估对象，混入会污染LLM决策质量的
判断对象，与 `parse_failure_count`（relevance打分阶段解析失败计数，见《RegPilot_测试与指标体系_技术文档_v2》）刻意
使用不同字段名是同一条纪律的延伸。

## 六、main.py::resolve_user_input()：parse_graph 的驱动方

`parse_graph` 自身不驱动多轮循环——真正的"暂停→展示问题→等答案→resume"这个交互过程，由
`main.py::resolve_user_input()` 用一个 `while True` 循环驱动，是本子系统与"人"这一侧交互的唯一
入口。理解这个函数是理解"中断/恢复到底怎么运作"的关键，因此放在本文档而非未来的编排层文档里
说明（编排层文档届时只需要引用本节结论：`main_orchestrator()` 调用 `resolve_user_input()` 拿到
的 `parse_result` 已经是完全解析好的结果，编排层不再关心中断/恢复本身如何发生）。

### 6.1 checkpoint 与 thread_id

`resolve_user_input(run_id_hint)` 的 `run_id_hint` 是本次 parse 阶段 checkpoint 的
`thread_id`——此时还不知道最终的 market/category（那正是本函数要解析出来的东西），因此用调用方
生成的临时ID（`_build_parse_run_id_hint()`：时间戳+短随机后缀）。checkpoint 文件路径固定为
`runs/_parse_tmp/{run_id_hint}.db`，与最终 `main_graph`/`orchestrator_graph` 的正式 checkpoint
（`runs/{run_id}/checkpoint.db`）是两个完全独立的 SQLite 文件——parse checkpoint 的生命周期只
服务于 parse 阶段本身，与后续图的最终 `run_id` 无关。

已知遗留：`runs/_parse_tmp/` 下的临时 checkpoint 文件不会被主动清理，会随运行次数累积，属于
运维层面的技术债（见 §八）。

### 6.2 `REGPILOT_RUN_ID` 占位机制

`resolve_user_input()` 一开始就把 `REGPILOT_RUN_ID` 环境变量临时设为 `run_id_hint`，供
`node_parse_input.py` 内部的 `record_parse_input_audit()` 按既有约定（`os.getenv(...)`）读取。
这是因为最终的 `<market_slug>_<category_slug>_<时间戳>` 格式 run_id 此时还算不出来（市场/品类
本身就是这次解析要产出的结果），不能等到那时候才让审计记录有地方落地。

函数返回后，`main()`/`main_orchestrator()` 会用最终 run_id 覆盖这个环境变量（不冲突）。因此 parse
阶段的审计记录会落在 `audit/<run_id_hint>.jsonl`，与后续 regulation 阶段的
`audit/<最终run_id>.jsonl` 是两个不同文件——这是"parse阶段身份尚未确定"这一架构现实的直接体现，
`label_audit.py` 按目录扫描 `audit/*.jsonl`，两个文件都能扫到，不受影响。

### 6.3 中断载荷提取与恢复循环

`_extract_interrupt_payload(compiled_graph, config)` 用 `get_state(config).tasks` 这条 LangGraph
官方文档路径读取当前待处理的中断（而非依赖 `invoke()` 返回值里的 `"__interrupt__"` 键——不同
LangGraph 小版本对此的推荐API有差异，`get_state().tasks` 是更长期稳定的路径）。返回 `None` 表示
graph 已跑到 `END`，循环终止；否则按 `payload["stage"]` 分派：

```python
while True:
    payload = _extract_interrupt_payload(parse_graph_instance, config)
    if payload is None:
        break
    stage = payload.get("stage")
    if stage == "market_category":
        # 打印 reasons，模拟获取用户下一轮输入，Command(resume=next_turn)
    elif stage == "attribute_clarification":
        # 打印 questions，模拟获取用户回答，Command(resume=answer_text)
    else:
        raise RuntimeError(f"parse_graph 产生了未知的中断payload：{payload}")
```

两个 `stage` 分支分别对应 §2.2 表格里两条循环的 `interrupt()` payload 结构，`resume` 载荷类型
也严格对应（原文字符串 / 整段回答字符串）。未知 `stage` 直接抛出异常而非静默忽略——这是刻意的
快速失败，任何新增的中断类型如果忘记在这里补分支，应该在开发期就暴露，而不是让流程卡死在一个
无人处理的中断上。

### 6.4 模拟输入函数

`_get_next_user_turn(turn_idx)` 和 `_get_simulated_attribute_answer(questions)` 当前是占位/模拟
实现（前者按预设列表轮流返回固定文本，后者固定返回"工作电压是80V"），真实接入 CLI `input()` 或
前端请求时只需替换这两个函数的实现，`resolve_user_input()` 的循环控制逻辑不需要改动——具体占位
文本与替换方式见 `main.py` 内相应注释，本文档不展开。

### 6.5 超限终止与 parse 阶段质量记录

达到 `MAX_CLARIFICATION_ROUNDS` 上限仍未解析出有效市场/品类时，`resolve_user_input()` 抛出
`RuntimeError` 终止（占位行为——真实生产场景下这里应该是把控制权交还给前端/CLI，让用户在更长
时间跨度内继续补充，而非硬终止；当前没有真实交互式输入源，用"超限终止"模拟这个边界条件）。

`record_parse_outcome(run_id_hint, result)`（`metrics_collector.py`）在**返回之前**统一调用一次，
无论最终成功还是追问耗尽都记录——这是单一调用点设计：`main()`/`main_orchestrator()` 两条入口
共享同一份 `resolve_user_input()` 实现，天然共享这一份记录，不需要在两个入口分别把
`clarification_round`/`parse_llm_exception_count` 摘出来塞进各自的 `initial_state`。该函数属于
《RegPilot_测试与指标体系_技术文档_v2》文档定义的轨道B（业务监控），本文档不重复其字段设计，只说明调用时机在这里
（`resolve_user_input()` 返回前）而非 `main()`/`main_orchestrator()` 内部。

## 七、架构边界（防止后续迭代破坏现有设计）

- **不要**把 `interrupt()` 调用点放回 `node_parse_input` 内部——会导致 resume 时重复触发已执行
  过的 LLM 调用，浪费成本且可能产出不一致结果，见 §2.1。
- **不要**让 `node_attribute_gateway`（或任何其他节点）自己解析用户对追问的回答——用户意图的
  解析永远只有一处权威实现（`node_parse_input`），见 §4 的"答案回灌统一"设计。
- **不要**让 `unmapped_user_context` 被任何 `applies_when`/`disputed_threshold`/`should_deep_dive`
  判断逻辑读取——它是纯展示字段，见 §3.5。
- **不要**把图路由判断（`_route_after_parse_input()` 等）和审计 `trigger_reason` 判断合并成同一份
  state 读取逻辑——两者关心的时间点（输出 vs 输入）不同，见 §5。
- **不要**在 `mentioned_attributes` 抽取协议之外，为未提及的属性主动追问——市场/品类与产品属性
  的追问必要性不对称是有意设计，见 §3.2。
- **不要**让数值型属性抽取做单位换算或模糊估算——抽不准就不抽，交给 `unconfirmed` 分支兜底，
  见 §3.3。
- **不要**合并 `record_parse_input_audit()` 与 `record_relevance_audit()`——字段结构本质不同，
  见 §5。

## 八、已知局限 / 待决策事项

1. **`runs/_parse_tmp/` 临时 checkpoint 文件不会被主动清理**：会随运行次数持续累积，是运维层面
   的技术债，本轮未处理（见 §6.1）。
2. **模拟输入函数尚未接入真实交互层**：`_get_next_user_turn()`/`_get_simulated_attribute_answer()`
   当前用固定文本模拟多轮对话，真实 CLI/前端接入方式已在 `main.py` 内注释说明，接入本身不在本轮
   范围（见 §6.4）。
3. **超限终止行为是占位实现**：`RuntimeError` 硬终止只是为了在没有真实交互式输入源的情况下模拟
   "追问耗尽"这个边界条件，真实生产场景下应该是把控制权交还给前端/CLI 而非终止进程（见 §6.5）。
4. **`disputed_threshold` 判断维度当前仅覆盖 `voltage_v` 一个属性**：生产配置中只有 `LVD_2014_35`
   一条法规配置了 `disputed_threshold`，`node_attribute_gateway` 的批次切分逻辑
   （`MAX_ATTRIBUTE_QUESTIONS_PER_BATCH=20`）因此尚无真实多属性并发追问的生产验证，仅在测试里
   通过直接打桩注入虚构候选覆盖（见《RegPilot_测试与指标体系_技术文档_v2》§6.12 `TestNodeAttributeGateway`）。是否
   扩展到其他数值型判断维度，依赖后续品类/市场扩展的实际需要再评估，属产品判断题，非当前缺口。
5. **`_extract_interrupt_payload()` 依赖的 LangGraph API 路径需要本地核对版本一致性**：不同
   LangGraph 小版本对"如何读取待处理中断"的推荐 API 有差异，代码注释里已标注这一点，升级
   LangGraph 版本后应先手动跑一次触发中断的最小 case 验证（见 §6.3）。
6. **单市场/多市场统一 fan-out 的具体实现**：本文档只说明 `parse_graph` 产出的
   `target_markets`/`disputed_threshold_judgments` 等字段如何被 `orchestrator_graph` 消费的
   衔接关系（§一），不涉及 Send fan-out 本身的图结构、进程级隔离原因、跨市场统计对比的确定性
   边界——这些内容规划在独立的《RegPilot_编排层架构_技术文档_v1》文档中，待该文档产出后可在此处补充交叉引用。

## 九、当前架构依赖的字段/函数清单

| 类别 | 名称 | 来源                                                                |
|---|---|-------------------------------------------------------------------|
| 图构建 | `build_parse_graph(checkpointer=...)` / `_route_after_parse_input()` / `_route_after_attribute_gateway()` / `MAX_CLARIFICATION_ROUNDS` | `graph.py` |
| 节点函数 | `node_parse_input()` | `node_parse_input.py`|
| 节点函数 | `node_clarify_market_category()` | `node_clarify_market_category.py`|
| 节点函数 | `node_attribute_gateway()` / `MAX_ATTRIBUTE_QUESTIONS_PER_BATCH` / `MAX_ATTRIBUTE_CLARIFICATION_ROUNDS` | `node_attribute_gateway.py`|
| 候选集生成 | `get_llm_market_candidates()` / `get_llm_category_candidates()` | `config_loader.py`|
| 属性/上下文 | `get_product_attribute_schema()` / `get_sales_context_schema()` / `resolve_product_attributes()` | `config_loader.py`|
| disputed_threshold | `evaluate_disputed_threshold()` / `get_disputed_threshold_regulations()` | `config_loader.py`|
| 审计 | `record_parse_input_audit()` | `llm_audit.py`|
| 驱动方 | `resolve_user_input()` / `_extract_interrupt_payload()` / `_build_parse_run_id_hint()` / `_get_next_user_turn()` / `_get_simulated_attribute_answer()` | `main.py`|
| 指标 | `record_parse_outcome()` | `metrics_collector.py`（调用时机见 §6.5，字段设计见《RegPilot_测试与指标体系_技术文档_v2》）|
| State字段 | `raw_user_input` / `needs_clarification` / `clarification_reasons` / `parse_missing_fields` / `clarification_round` / `parse_llm_exception_count` / `target_markets` / `target_market` / `product_category` / `product_attributes` / `attribute_source` / `sales_mode` / `sales_scale` / `unmapped_user_context` / `disputed_threshold_judgments` / `pending_attribute_questions` / `attribute_clarification_round` / `opted_out_attributes` | `state.py`（权威定义，本文档仅引用）|

若上述任一项缺失：`resolve_user_input()` 会在 `build_parse_graph()` 调用处直接报错（图节点未
注册）；`record_parse_input_audit()` 若从 `llm_audit.py` 缺失，`node_parse_input.py` 对应调用点
会因函数不存在而直接报错（不是运行时静默降级）；`disputed_threshold_judgments` 若未从
`parse_graph` 正确透传给 `main.py` 后续构造的 `initial_state`，会导致下游 `node_plan.py` 读到
空字典，`disputed_threshold` 的排除/确认结果全部静默丢失（此前的真实 bug 记录，已在 `main.py`/
`orchestrator_graph.py` 的多处"← 修复"注释中修复，详见对应文件）。
