# RegPilot 检索与规划架构 技术文档

版本：v2　日期：2026-08　范围：node_input（市场/品类归一化）/ node_plan / node_retrieve / config_loader（法规查表 + 属性/阈值相关函数）

**文档目的**：说明用户输入「目标市场+品类+已确认产品属性」之后，系统如何从 `markets.yaml` 权威
配置生成检索计划、如何做属性驱动的适用性过滤、如何执行检索并给结果打上初始身份/权威性标签。
这是《RegPilot_过滤架构_技术文档_v2》五层过滤模型里第0层（域名准入）、第0.5层（付费标准双轨检索）
的源头实现，也是第1层（身份归属）里"源头标签直通"这条最强信号的产生环节。记录每一处设计决策
的成因与当前实际生效范围，不是版本变更日志。

**与 v1 的结构差异说明**（帮助读者理解为什么文档变了，不是变更日志，只陈述当前事实）：v1 版本
`node_plan` 里存在一次独立的 LLM 优先级排序调用（`PLAN_PROMPT_TEMPLATE`/`ENABLE_PLAN_LLM_ANALYSIS`
开关），该调用产出的排序结果从未被 `node_report.py` 消费，已整体移除，替换为
`src/utils/priority_scoring.py` 的确定性加权打分——本文档原 §2.4 因此完全重写。属性驱动过滤
（`applies_when` 二元闸门）与 `disputed_threshold` 二次过滤（三态判断的消费侧）是 v1 版本之后
新增的重量级逻辑，v1 完全未覆盖，本次新增两节说明。v1 §4「已识别的测试覆盖缺口」列出的函数
现已全部有回归测试覆盖，改写为"已解决"记录，不再列入待办。

**与其他文档的边界**（避免重复定义，务必遵守）：
- `disputed_threshold` 三态判断本身（`evaluate_disputed_threshold()` 的实现细节、三态语义、
  `node_attribute_gateway` 如何驱动多轮追问）由《RegPilot_输入解析与澄清架构_技术文档_v1》权威定义，本文档
  只说明 `node_plan` 如何**消费** `node_attribute_gateway` 产出的 `disputed_threshold_judgments`
  做检索计划层面的二次过滤，不重复其计算逻辑。
- `priority_scoring.py` 的四维度打分公式本身（权重设计依据、为什么否决 LLM 排序、权重占位值的
  校准计划）是 `node_plan`（单市场展示排序）与 `node_compare`（跨市场对比排序）共用的唯一权威
  实现，完整设计动机见该模块自身的文档字符串；跨市场场景下的具体用法（`market_tier` 维度如何
  在跨市场对比中产生区分度、与 `sales_mode`/`sales_scale` 的协同）见《RegPilot_编排层架构_
  技术文档_v1》。本文档只描述 `node_plan` 作为单市场调用方的消费方式。
- `node_input.py` 的市场/品类字符串归一化（欧盟成员国映射、英文代码识别、品类别名解析）虽然
  运行在 `main_graph` 内部、物理上不属于本文档标题所指的"检索与规划"两个节点，但它是
  `node_plan` 直接的上游输入来源，且其权威数据（`MARKET_NAME_MAP`/`CATEGORY_REGISTRY` 等）
  同属 `config_loader.py`——与本文档已经收录的其余 `config_loader` 函数是同一个文件、同一套
  "单一权威来源"维护纪律，因此收录进本文档而非另立文档或塞进《RegPilot_输入解析与澄清架构_技术文档_v1》
  （那份文档覆盖的是 `parse_graph` 对自由文本的语义理解，`node_input` 只做字符串格式规范化，
  两者是互补而非重叠的关系，见 §零）。

---

## 零、node_input：市场/品类归一化

`node_input` 是 `main_graph` 的入口节点，位于 `node_plan` 之前。职责很薄——只做市场名/品类名
的字符串归一化（欧盟成员国自动映射、英文市场代码识别、品类别名解析），不做任何语义理解。这条
边界与 `parse_graph`（详见《RegPilot_输入解析与澄清架构_技术文档_v1》）的分工是互补而非重叠：

- `parse_graph::node_parse_input` 面对的是用户的自由文本（"我们想卖充电宝到德国和日本"），
  需要 LLM 从中识别市场/品类/属性等结构化信息，处理的是"理解意图"这个问题；
- `node_input` 面对的是已经识别出来的市场/品类字符串（可能是 `parse_graph` 输出的标准市场
  代码/canonical 品类名，也可能是直接调用 `main_graph` 时传入的原始字符串——如测试、debug、
  或任何跳过 `parse_graph` 的调用路径），需要把"欧盟成员国名""英文代码""中文标准名"等多种
  输入形态统一成后续节点期望的中文标准名，处理的是"格式规范化"这个问题，不涉及任何模糊匹配或
  候选集推断。

`main_graph` 目前仍是单市场设计，`node_input` 因此只处理单个 `target_market` 字符串，不处理
`target_markets`（列表）——多市场场景下，`orchestrator_graph` 的 Send fan-out（见《RegPilot_
编排层架构_技术文档_v1》§3.1）已经把每个市场代码拆分成独立的 payload，每个市场分支各自调用
一次完整的 `main_graph`，`node_input` 在每个分支内部处理的仍然是单个市场字符串，不需要感知
自己身处编排层。

### 0.1 `resolve_market()`：市场名称解析

四级解析顺序，命中即返回（`resolve_category()` 见 0.2 节，两者刻意不共用同一套解析框架，因为
候选集的形状不同——市场是一对一映射，品类是多对一别名归并，详见 0.3 节）：

1. **英文市场代码识别**（大小写不敏感，如 `EU`/`eu`/`Eu`）：通过 `config_loader.
   CODE_TO_MARKET_NAME_MAP` 转换为中文标准名后，**不立即返回**，继续往下走后续三级判断——
   这样欧盟成员国判断、Tier3 风险提示对英文输入同样生效，不需要为英文输入单独维护一套判断
   分支。
2. **欧盟成员国名称映射**：`EU_MEMBER_STATES`（27个成员国中文名）命中时统一映射为"欧盟"，
   并返回一条提示信息（`"📌 {name} 是欧盟成员国，已自动对应欧盟法规体系。"`）。`EU_MEMBER_
   STATES_EN_MAP` 提供英文全称（不含 ISO 两字母代码，避免与未来可能新增的市场代码产生歧义）
   到中文名的翻译入口，本身不是第二份权威定义——它的 value 必须是 `EU_MEMBER_STATES` 里已
   存在的中文名，新增/修改成员国只改 `EU_MEMBER_STATES` 这一处中文集合，英文对照表跟着补
   一行即可。
3. **标准市场名单命中**：命中 `ALL_SUPPORTED_MARKETS`（`TIER1_MARKETS | TIER2_MARKETS |
   TIER3_MARKETS` 的并集，由 `config_loader.get_market_tier_groups()` 派生）时直接返回，
   若该市场是 Tier3 则附带 `TIER3_WARNING` 提示。
4. **均不匹配** → 抛出 `ValueError`，错误信息里同时列出支持的市场清单（含欧盟成员国示例、
   英文代码清单），不是一句"不支持"就结束。

**为什么不新增第二份英文市场名单**：`TIER1_MARKETS`/`TIER2_MARKETS`/`TIER3_MARKETS` 和
`EU_MEMBER_STATES` 是唯一的"中文市场分层/成员国"权威定义，因为它们承载的分层信息（Tier3
风险提示等）只有这里维护。英文输入只是"翻译"成中文后复用同一套分支，不重复判断市场是否合法、
属于哪个 tier——避免"中文名单更新了、英文名单忘了同步"这类一致性风险，是《RegPilot_检索与规划架构_技术文档_v2》
其余章节反复出现的"单一权威来源"原则同一条纪律在这里的落地。

### 0.2 `resolve_category()`：品类名称解析

实际解析逻辑完全委托给 `config_loader.resolve_category_alias()`（§0.3）——`node_input.py`
本身不维护任何品类别名判断，只负责"查不到时怎么报错"这个和 UI/CLI 呈现相关的职责（列出
`SUPPORTED_CATEGORIES` 中文标准名 + 全部别名供用户参考），与 `resolve_market()` 的分工方式
完全一致：**权威数据在 `config_loader.py`，`node_input.py` 只做查表结果的错误信息渲染**。

### 0.3 支撑函数：`config_loader.py`

| 函数/常量 | 职责 |
|---|---|
| `MARKET_NAME_MAP` | 中文市场名 → yaml 市场代码，一对一，唯一权威定义 |
| `CODE_TO_MARKET_NAME_MAP` | 反向派生（`{v: k for k, v in MARKET_NAME_MAP.items()}`），不是第二份权威定义 |
| `CATEGORY_REGISTRY` | `{canonical_key: {"name_zh": ..., "aliases": [...]}}`，多对一（一个品类有多个可接受的输入别名），与市场的一对一映射结构不同 |
| `resolve_category_alias()` | 归一化输入（ASCII 部分大小写不敏感、非ASCII只做strip）后查 `CATEGORY_ALIAS_LOOKUP`（从 `CATEGORY_REGISTRY` 派生），返回 `(canonical_key, name_zh)` 或 `None` |
| `get_market_tier_groups()` | 遍历 `markets.yaml` 汇总每个市场的 `tier`/`risk_note`，按中文市场名分组返回 `{tier1, tier2, tier3, tier3_warning}` |

**市场与品类为什么用两套不同结构（呼应 0.1/0.2 两节"不共用同一套解析框架"的声明）**：市场
输入基本是标准化的国家/地区名，一对一映射足够；品类的自然语言表达天然是多对一的（"充电宝"在
英文里至少有 `power bank`/`powerbank`/`portable charger` 等常见说法），一对一映射会导致
用户传入任何非 canonical 写法都直接报错。这不是历史遗留的不一致，是两类输入本身的数据形状
不同，做成同一套结构反而是错误抽象。

### 0.4 `node_input()` 主函数与下游衔接

`node_input()` 读取 `state["target_market"]`/`state["product_category"]`，依次调用
`resolve_market()`/`resolve_category()`，把结果原样写回同名字段，只做替换，不新增/删除任何
State 字段——`product_attributes`/`attribute_source`/`disputed_threshold_judgments`/
`unmapped_user_context` 等字段均已由上游 `parse_graph` 解析完毕并随 State 传入，`node_input`
不读取也不改写它们，职责严格限定在 `target_market`/`product_category` 这两个字符串字段上。

**与 `node_plan`/`config_loader.load_market_config()` 的关系**：`load_market_config()`
内部同样会用 `MARKET_NAME_MAP.get(market_code, market_code).upper()` 做一次归一化（见
二、2.1节 `node_plan` 对该函数的调用说明），这意味着即使 `node_input` 被跳过（如单独调用
`node_plan` 做单元测试），`load_market_config()` 依然能正确解析市场代码或中文标准名——但
它**不做**欧盟成员国映射、不打印 Tier3 风险提示、报错信息也远不如 `resolve_market()` 详细。
`node_input` 存在的价值正是在检索开始之前，用一条更宽容、更友好的入口尽早拦截无效输入，而
不是让一个格式不规范的市场名一路传到 `node_plan`/`node_retrieve` 才因为查不到配置而报出一个
不知所云的错误。

---

## 一、架构总览：两个节点的职责边界

```
┌───────────────────────────────────────────────────────────────┐
│ node_plan：读配置、做属性过滤、定检索计划                          │
│   输入：target_market, product_category, product_attributes,     │
│         disputed_threshold_judgments, sales_mode, sales_scale     │
│   输出：regulation_list（含priority_score/priority_note）/        │
│         search_keywords / keyword_regulation_map /               │
│         regulation_category_map / plan_metadata                  │
│   职责：法规清单从 markets.yaml 加载（不由 LLM 生成或增删），      │
│         先后经过 applies_when 属性过滤、disputed_threshold 二次   │
│         过滤两道闸门，剩余法规再做搜索词去重合并、确定性优先级打分  │
├───────────────────────────────────────────────────────────────┤
│ node_retrieve：执行检索、打初始标签                               │
│   输入：search_keywords, plan_metadata, keyword_regulation_map   │
│   输出：retrieved_regulations                                    │
│   职责：调用 Tavily 检索，域名白名单硬过滤 + 权威等级评定，        │
│         按"源头标签资格校验"规则决定每条结果是否继承 regulation_id， │
│         对付费标准类法规执行双轨检索（人工锚点/官方目录页窄查询     │
│         + 常规检索并行）                                          │
└───────────────────────────────────────────────────────────────┘
```

**两节点分工的边界原则**：`node_plan` 只产出"计划"（清单、搜索词、映射表），不发起任何检索请求；
`node_retrieve` 只消费这份计划，不重新判断"该搜哪些法规"。两者之间只通过 State 传递数据，互不
直接调用，符合项目"节点间禁止直接调用"的既定原则。

**过滤顺序的重要性**：`node_plan` 内部现在是一条三级闸门链——`applies_when` 属性过滤 →
`disputed_threshold` 二次过滤 → 方向C搜索词覆盖判断（跳过已被seed覆盖的法规专项词）——三者
执行顺序不可颠倒。前两级决定"这条法规本轮到底要不要检索"，第三级只决定"要检索的法规里，哪些
可以省一次专项搜索词"。如果顺序颠倒（比如先做方向C覆盖判断再做属性过滤），会导致被属性排除的
法规仍然被计入"是否已被seed覆盖"的判断分母，产生与实际检索行为不一致的透明化日志。

## 二、node_plan：YAML优先架构

### 2.1 法规清单的唯一数据源

`regulation_dicts` 由 `get_regulation_dicts(market_config)` 从 `markets.yaml` 组装，字段包含
`id/name/name_zh/search_query/category/applies_when/is_cross_market` 等全字段。LLM 在整个规划
节点里**不参与法规清单的生成或增删**，只在清单经过全部过滤之后做锦上添花的确定性排序（见2.7节）
——这是从机制上消除"LLM凭记忆编造法规"这类幻觉风险的根本设计，不是靠prompt约束（prompt约束
不可靠，机制约束才可靠）。这条原则贯穿本节所有新增的过滤逻辑：`applies_when`/`disputed_threshold`
两道闸门都是纯规则判断，不引入任何语义猜测。

### 2.2 搜索词生成：方向C覆盖判断

法规/标准并不是每条都需要单独生成专项搜索词——如果市场级 `seed_queries`（通用词）已经能搜到
这条法规，再额外花一次专项搜索属于浪费检索配额。`get_regulation_query_coverage(market_config)`
负责判断哪些法规可以跳过专项词：

**判断流程（`_extract_match_tokens()` → `_is_covered_by_seed()`）**：

1. 从每条法规/标准的 `name` 字段提取候选token，三类信号按提取顺序：
   - **编号**（如 `2014/35`、`62368-1`）：正则 `(?<!\d)\d{3,6}(?:[/-]\d{1,6})?(?!\d)`，最强信号
   - **缩写词**（如 `LVD`、`EMC`、`RoHS`）：连续2-10个英文字母且至少2个大写字母，排除市场代码
     本身、英文停用词（`IS/AS/OR`等）、标准发布机构前缀（`IEC/ISO/IEEE`等）
   - **本土文字片段**（韩文/日文假名/泰文等）：排除汉字
2. **同市场内token唯一性过滤**：如果某个token被多条法规同时提取到，该token不参与覆盖判断
3. **编号优先的覆盖判定规则**（2026-07-02修复）：如果一批token里存在编号token，覆盖判断只认
   编号命中，缩写词单独命中不算数——REACH 从最终报告消失的历史根因

跳过的法规记入 `skipped_regulations`，写入 `plan_metadata.skipped_regulation_queries` 作为透明化
日志。这条覆盖判断本身在本次改造中**未变化**，唯一需要注意的是：它现在只作用于经过 2.4/2.5 两道
属性闸门过滤后剩余的法规清单，不是原始 yaml 全量清单（详见 2.4 节末尾"过滤后重新收窄覆盖判断范围"
说明）。

### 2.3 `keyword_regulation_map`：身份标签的源头传递

**问题背景**：`node_reflect.py` 需要从检索结果的标题/URL用正则反推"这条结果属于规划清单里的
哪条法规"，标题格式五花八门导致覆盖不全。

**根本修复思路**：法规身份在生成搜索词的那一刻就已经确定，`markets.yaml` 里每条法规的
`search_query` 字段本来就是"专门为这条法规生成的"，`_build_keyword_regulation_map()` 直接记录
"这个搜索词属于哪个 `regulation_id`"，后续节点只需要透传这份映射，不用再猜。

**覆盖范围的显式边界**：该映射表**只覆盖专项搜索词**（`regulation_queries`）。市场级 `seed_queries`
通用词天生没有唯一归属，不适合记入这张一对一映射表，这类结果的身份判定交给 `node_identify` 的
正则兜底环节。

与 2.4/2.5 节的关系：`_build_keyword_regulation_map()` 消费的 `regulation_dicts` 同样是**过滤后**
的清单（见 `node_plan()` 主函数内 `regulation_dicts = applicable_regs` 这一行），因此被
`applies_when`/`disputed_threshold` 排除的法规，其 `search_query` 不会出现在这张映射表里，
`node_retrieve`/`node_identify` 天然不会为这些法规打上身份标签——过滤生效的边界一路延伸到身份
解析层，不需要在下游节点重复判断"这条法规是否适用"。

### 2.4 属性驱动过滤：`applies_when` 二元闸门

**背景**：并非所有市场法规都对所有产品形态无条件适用——最典型的是"无线充电"这一属性：
`EU_RED_2014_53`（RED指令）、`UK_RED_2017`、`AU_AS_NZS_4268`、`IN_WPC` 四条法规均通过
`applies_when: ["has_wireless_charging"]` 声明"只有产品含无线充电模块时才适用"。此前这类法规
的状态字段是 `conditional`（人工标注但不做机制化过滤），本轮改造后 `conditional` 状态已被
`applies_when` 显式判定取代，法规清单在生成阶段就已经做了适用性收窄，不再依赖 `status` 字段
承担过滤职责。

**数据流**：

```
product_attributes（读取 state，缺失时现算默认值）
        │
        ▼
config_loader.filter_regulations_by_attributes(regulation_dicts, product_attributes)
        │
        ├─→ applicable_regs（保留，applies_when 条件满足或未配置该字段）
        └─→ attribute_excluded_regs（排除，条件不满足）
```

**属性来源的两级优先级**（`node_plan()` 主函数）：

```python
product_attributes = state.get("product_attributes")
attribute_source = state.get("attribute_source")
if product_attributes is None:
    product_attributes, attribute_source = resolve_product_attributes(category, None)
```

优先读取上游（`node_parse_input`/编排层）已解析好的值；未提供时（如直接单独调用 `node_plan` 做
单元测试、或任何跳过 `node_parse_input` 的调用路径）退化为按品类默认值现算，保持向后兼容。**无论
走哪个分支，最终生效的 `product_attributes`/`attribute_source` 都会随 `return` 写回 State**——
这是本轮修正的一处技术债：此前兜底分支算出的值只在函数局部使用，不回写 State，导致"跳过
`node_parse_input` 直接调用 `main_graph`"这条路径下，报告层的属性透明展示会静默拿到 `None`。

`resolve_product_attributes()`/`filter_regulations_by_attributes()` 自身的实现细节（品类默认值
合并规则、三种 `applies_when` 条件结构——list-OR简写/`{"attr","equals"}`枚举精确匹配/显式
`{"any"}`/`{"all"}`）属于 `config_loader.py` 的权威定义，本文档不重复，只强调消费侧纪律：

**不要在 `node_plan.py` 里重新实现任何形式的属性匹配逻辑**——`_attribute_condition_matches()`
是唯一权威判定函数，未知/异常条件结构时保守放行（不因配置结构错误静默排除法规），这条"宁可漏判
不可误判"原则与方向C覆盖判断的设计哲学一致，不需要在 `node_plan` 侧重新校验一遍。

**过滤后重新收窄覆盖判断范围**：`applicable_regs` 确定之后，`node_plan()` 用一次集合运算把
`regulation_queries`/`skipped_regulations`（2.2节方向C的产出）同步收窄到只保留适用法规各自的
`search_query`：

```python
applicable_queries = {r["search_query"] for r in applicable_regs if r.get("search_query")}
regulation_queries = [q for q in all_uncovered_queries if q in applicable_queries]
skipped_regulations = [s for s in all_skipped_regulations if s["search_query"] in applicable_queries]
```

被属性排除的法规，其 `search_query` **既不进 `regulation_queries`（需要检索）也不进
`skipped_regulations`（已被seed覆盖）**——这是第三种性质不同的排除原因，不是"不需要专项词"，
而是"这条法规本身就不适用这个产品"，单独记入 `plan_metadata.attribute_excluded_regulations`，
不与 `skipped_regulation_queries` 混淆。三类排除各自独立记账，是"兜底透明化"原则在属性过滤层的
落地，供报告层分别展示不同性质的排除原因（见 `node_report.py` 的属性透明展示行）。

### 2.5 disputed_threshold 二次过滤：三态判断的消费侧

**背景**：`markets.yaml` 里存在"适用性随连续数值变量变化"的 disputed 法规（当前唯一真实案例：
`LVD_2014_35`，依据 `voltage_v` 是否达到75V阈值判定是否适用）。这类判断不适合用 `applies_when`
的二元闸门表达——属性缺失时 `applies_when` 直接判 `False`（排除），但 `disputed_threshold` 需要
的是三态（确定适用/确定不适用/未确认），属性缺失时应该是"未确认"而非"排除"，语义相反，因此两套
机制独立实现，不共用同一判定函数（详见《RegPilot_输入解析与澄清架构_技术文档_v1》§四）。

**判断的产生方与消费方分离**：三态判断本身（`evaluate_disputed_threshold()`）由 `parse_graph`
内部的 `node_attribute_gateway` 在 `plan` 之前完成，可能触发多轮 `interrupt()` 向用户追问。
`node_plan` 只读取已经算好的结果（`state["disputed_threshold_judgments"]`），做一次确定性的
集合运算，**不重新调用 `evaluate_disputed_threshold()`，不感知追问过程本身**：

```python
disputed_threshold_judgments = state.get("disputed_threshold_judgments") or {}
dt_excluded_ids = {rid for rid, j in disputed_threshold_judgments.items() if j["outcome"] == "not_applies"}
dt_confirmed_ids = {rid for rid, j in disputed_threshold_judgments.items() if j["outcome"] == "applies"}

dt_excluded_regs = [r for r in applicable_regs if r.get("id") in dt_excluded_ids]
applicable_regs = [r for r in applicable_regs if r.get("id") not in dt_excluded_ids]
dt_confirmed_regs = [r for r in applicable_regs if r.get("id") in dt_confirmed_ids]
```

三态各自的处理方式：

| outcome | 处理 | 语义 |
|---|---|---|
| `not_applies` | 从 `applicable_regs` 剔除，记入 `plan_metadata.disputed_threshold_excluded_regulations` | 性质等同 `attribute_excluded`，只是判据从布尔/equals条件换成数值阈值 |
| `applies` | **不从清单挪走**，记入 `plan_metadata.disputed_threshold_confirmed_regulations` | 只改变下游展示模板（`node_validate`/`node_reflect` 不再使用 disputed 语义评分模板），不改变其"适用"身份 |
| `unconfirmed` | 不做任何过滤 | 该法规维持原有 `disputed` 状态，走既有开放流程（relevance 打分环节仍可能给出低分，属合理判断而非误判，见《RegPilot_过滤架构_技术文档_v2》disputed特例说明），既不出现在排除列表也不出现在确认列表 |

**执行顺序**：`disputed_threshold` 二次过滤发生在 `applies_when` 过滤**之后**（在其结果
`applicable_regs` 之上继续过滤），因为两者是独立的过滤维度，理论上互不冲突（当前 yaml 里没有
一条法规同时配置了 `applies_when` 和 `disputed_threshold`），但顺序仍然固定为"先二元闸门、再
三态判断"——这与 `disputed_threshold` 本身的设计定位一致：它是比 `applies_when` 更精细的例外
处理机制，理应在更粗粒度的过滤完成之后才生效。

**下游影响**：`dt_confirmed_ids` 会被透传给 `node_validate.py`/`node_reflect.py`/
`node_deep_dive.py`，用于覆盖 `regulation_meta.status`（临时置 `None`），使这些法规不再触发
`IDENTITY_CONTEXT_DISPUTED_TEMPLATE` 或 `deep_dive` 的 `disputed_suppressed` 抑制分支——这部分
是下游节点的消费逻辑，属于《RegPilot_过滤架构_技术文档_v2》与《RegPilot_DeepDive与决策支持架构_技术文档_v1》的范围，
本文档只说明 `node_plan` 如何把这个信号打包进 `plan_metadata` 供下游读取。

**不要**在 `node_plan.py` 里直接调用 `evaluate_disputed_threshold()`——三态判断的计算权威在
`node_attribute_gateway`，`node_plan` 只做"读已有判断结果、做集合过滤"这一件事，重新计算会产生
两处判断逻辑漂移的风险（比如 `node_attribute_gateway` 判断时 `product_attributes` 尚不完整，
`node_plan` 阶段又用了一份不同的 `product_attributes` 重新算一次，可能得出不一致的结论）。

### 2.6 法规分类映射：数据源修正（2026-07）

`_build_category_map()` 从"已完成属性过滤的"法规清单构建「法规名 → 分类」映射字典，供
`node_report` 做分类时优先查询。**此前的实现直接读 `market_config.get("regulations", [])`
（未经属性过滤的原始 yaml 清单）**，会导致被 `applies_when` 排除的法规（如充电宝品类不含无线
充电时的 `EU_RED_2014_53`）依然出现在分类映射里——虽然这类法规实际不会被检索到、不会进入报告，
不构成错误结果，但属于"存在但用不到"的冗余数据，且与 `keyword_regulation_map`（已经是用过滤后
清单构建）的口径不一致，容易在后续做"属性过滤覆盖率"之类统计时被误用。现已改为消费
`filter_regulations_by_attributes()`/`disputed_threshold` 二次过滤之后的 `regulation_dicts`，
与 `keyword_regulation_map` 保持同一份数据源。

### 2.7 确定性优先级打分

**LLM排序调用已整体移除**（v1 版本的 `PLAN_PROMPT_TEMPLATE`/`ENABLE_PLAN_LLM_ANALYSIS` 开关
及配套的 `_build_row_key_map()` 防幻觉设计已不存在于当前代码），原因：

1. 该调用产出的 `priority_analysis` 从未被 `node_report.py` 消费，是一次纯粹烧钱不产生任何
   下游效果的调用（v1 文档已记录的技术债，本次直接解决而非继续挂起开关）。
2. 该调用的设计思路（"让LLM直接判断哪条法规更该优先处理"）与项目后来在 `node_compare.py` 里
   确立的跨市场优先级排序框架原则直接冲突——那边明确否决了"LLM给优先级印象分"的方案，坚持
   排序必须由确定性加权公式产生。保留 v1 的 LLM 排序等于让一个已被自己项目否决的设计思路继续
   存活在另一个节点里。

**替代实现**：`node_plan.py::_apply_priority_scoring()` 对每条经过全部过滤后的法规调用
`src/utils/priority_scoring.py::score_regulation_priority()`，原地写入 `priority_score`/
`priority_note` 两个字段，并按 `priority_score` 降序返回新列表：

```python
def _apply_priority_scoring(regulation_dicts, market_tier, sales_mode, sales_scale):
    scored = []
    for reg in regulation_dicts:
        score, dims = score_regulation_priority(
            reg_status=reg.get("status"),
            effective_date=reg.get("effective_date"),
            market_tier=market_tier,
            sales_mode=sales_mode,
            sales_scale=sales_scale,
        )
        reg["priority_score"] = score
        reg["priority_note"] = build_priority_note(dims)
        scored.append(reg)
    return sorted(scored, key=lambda r: r["priority_score"], reverse=True)
```

`market_tier` 在单市场场景下对全部法规是同一个值（本市场自己的 tier），因此该维度在单市场内部
排序中**不产生区分度**，这是预期行为，不是 bug——`mandatory_strength`（法规status）/
`effective_urgency`（生效日期紧迫度）/`sales_context`（如果提供了销售模式/规模）三维才是单市场
场景下真正驱动排序的因素；`market_tier` 这一维是为跨市场对比场景保留的（`node_compare.py` 消费
同一套公式时，不同市场分支的 `market_tier` 才会真正产生区分度）。

`sales_mode`/`sales_scale` 读取 `state.get("sales_mode")`/`state.get("sales_scale")`，与
`node_compare.py::node_compare()` 里 `state.get("sales_mode")`/`state.get("sales_scale")` 是
同一套 State key——单市场展示的优先级分数与跨市场对比场景使用的是同一份定义、同一份输入，不存在
"同一用户输入在两个场景下被两套逻辑分别解读"的风险。

**理由文案同样规则驱动**：`build_priority_note(dims)` 取"加权贡献"（分数×权重）最大的维度对应
一句预设短语，不调用LLM。这保证"分数说什么、理由就说什么"的一致性——v1 版本的LLM生成文案无法
保证这一点（LLM可能算出的排序理由和它自己写的文案不完全对得上）。四条预设短语与打分维度一一
对应，完整定义见 `priority_scoring.py`，本文档不重复。

`node_report.py::render_priority_reference()` 是当前唯一的消费方（渲染报告"法规优先级参考"小节，
展示前 N 条），向后兼容 `regulation_list` 不带 `priority_score` 字段的旧 State 快照（此时该小节
静默跳过，不展示占位表格或报错）。

## 三、node_retrieve：检索执行与初始标签

本节相较 v1 版本无实质性架构变化，双轨检索、源头标签资格校验、标题清洗、标题前置粗筛机制均保持
不变，完整设计动机见 v1 原文（合并保留于本节）。唯一需要补充说明的是法规号识别规则表的顺序修正。

### 3.1 三档检索量配置

`get_search_max_results()` 从 `SEARCH_CONFIG.max_results` 读取三档检索条数配置，找不到配置块时
兜底为旧硬编码值（=5）：

| 档位 | 适用场景 | 设计考量 |
|---|---|---|
| `keyword_specific` | 命中 `keyword_regulation_map` 且非跨市场 | 域名精准，无需加量 |
| `seed_generic` | 未命中映射（seed 通用词） | 适度加量，覆盖面广 |
| `cross_market` | 命中 `cross_market_ids` | 域名窄、付费墙多，加量换质量 |

### 3.2 域名白名单机制

`include_domains` 只取 `official_sources` 中 S/A 级域名传给 Tavily 做 API 层面的硬过滤；B级
域名（TÜV、UL等第三方检测机构）不进入 `include_domains`，允许其在全网搜索时自然出现但不作为
主动检索目标。

`AUTHORITY_LEVEL_MAP` 唯一数据源是 `markets.yaml`（`get_authority_level_map()` 动态加载），
只有7个额外关联域名（`eess.iec.ch`/`etsi.org`/`iata.org`/`jisc.go.jp`/`bsigroup.com`/
`iecee.org`/`oehha.ca.gov`）仍手工维护在代码里，不在任何市场 `official_sources` 主清单内。

### 3.3 双轨检索：从跨市场标准扩展到市场专属法规

**轨道A**：`known_url_anchors` 人工核实锚点表优先命中，未命中则退化为 `catalog_query_map`
官方目录页窄查询。**轨道B**：常规检索（`include_domains` 不限定，允许B级权威检测机构的解读
内容自然出现，标记为 `standard_interpretation`）。

该机制已从最早只服务 `cross_market_ids`（IEC/UN等全球标准）扩展到市场专属法规——`REACH_1907_2006`
是目前市场专属法规里唯一配置了 `known_url_anchors` 的案例。`get_purchasable_standard_ids()`/
`get_catalog_query_map()`/`get_known_url_anchors()` 均遍历 `CROSS_MARKET.universal_requirements`
**以及**各市场自己的 `regulations[]`/`universal_requirements[]`，三个顶层特殊key的排除逻辑统一
抽成模块级常量 `_NON_MARKET_TOP_LEVEL_KEYS`。

**当前功能边界仍然成立**：`document_type: purchasable_standard` 扩展到市场专属法规的代码路径
已完全打通，但截至本次改版，`markets.yaml` 里除 `CROSS_MARKET.universal_requirements` 外，
**仍无任何市场专属法规条目实际配置了 `document_type: purchasable_standard`**——该能力仍处于
"已实现但尚无真实生产用例"的状态（对应 §五 待办4，本轮核对后确认未变化）。

### 3.4 源头标签资格校验

两条互斥路径：**路径①**（官方来源，`is_official=True`）→ 高置信度打标；**路径②**（付费标准的
权威解读，`is_purchasable_standard=True` 且域名是B级识别名单里的权威检测机构）→ 允许打标但标记
`source_category="standard_interpretation"`。两条路径均不满足时，`regulation_id`/`source_category`
留空，交给 `node_identify` 处理。

`Tavily include_domains` 实际生效性硬校验：代码层不信任API承诺，对"域名不在本次实际传入的
`include_domains` 里"的结果做二次判断，命中第三方启发式规则标为U级，真正意义不明的野生域名降为
C级——降级为C级的同时必须同步收回身份标签。

### 3.5 标题清洗与法规号提取

`clean_title()` 处理Tavily返回标题的四种噪音情况，`parse_celex()` 解析CELEX编号为可读标题。

**法规号识别规则表顺序修正（2026-07-10，本次改版新增记录）**：`node_retrieve.py` 内
`REGULATION_NUMBER_RULES`（供 `extract_regulation_number()` 使用，是 `node_identify` 第2层
正则匹配、`dedupe_by_identity()` fallback提取、`node_report.py` 法规号间接匹配的共同依赖）
的规则顺序做过一次修正：`SA_SASO`/`IN_IS`/`ABNT_NBR` 三条"某国标准采纳了某个IEC编号"的复合
格式规则，原先排在通用 `IEC` 规则**之后**，因 `pattern.search()` 是子串搜索、外层循环命中第一条
即返回，导致"SASO IEC 62133"/"IS/IEC 62133"/"ABNT NBR IEC 62133"这类复合格式会被更宽泛的通用
IEC 规则提前当作子串"IEC 62133"匹配掉，市场专属标准引用被误并进全球通用IEC条目。修复方式是将
三条更具体的规则移到通用 IEC 规则**之前**——更具体的格式应优先于更宽泛的格式，这是规则表顺序
设计的通用原则，未来新增"某国标准引用IEC/ISO编号"类复合格式规则时同样要放在对应通用规则之前。
该修复此前完全没有测试覆盖，是历史遗留的静默bug，现已由 `TestExtractRegulationNumber` 回归锁定
（见《RegPilot_测试与指标体系_技术文档_v2》§6.7）。

此规则表与 §2.2 方向C覆盖判断使用的 `_extract_match_tokens()`（`config_loader.py`）是**两套
独立的正则系统**，服务不同目的（前者用于跨结果的法规号身份匹配/去重，后者用于判断专项搜索词
是否已被seed覆盖），互不影响，不要混淆维护。

### 3.6 标题前置粗筛（成本路由，非相关性裁决）

`check_title_prefilter()` 判断标题+摘要前200字符是否包含品类关键词，仅决定是否值得为该结果
调用一次 `node_validate` 的LLM语义评分（`eval_tier="fast"|"full"` 路由标签），不做任何丢弃动作。
未配置该品类关键词时保守返回 `True`。

## 四、已识别的测试覆盖缺口（已解决，不再列入待办）

v1 版本本节记录的以下函数当时均无回归测试覆盖：`extract_regulation_number()`、
`get_regulation_query_coverage()`、`clean_title()`/`parse_celex()`、`check_title_prefilter()`、
`_build_keyword_regulation_map()`、`get_known_url_anchors()`/`get_purchasable_standard_ids()`/
`get_catalog_query_map()`、`node_retrieve.py` 双轨检索的两条对称分支。

**现状**：以上全部已有对应测试类覆盖，详见《RegPilot_测试与指标体系_技术文档_v2》§6.7（`TestRegulationQueryCoverage`
/`TestKeywordRegulationMap`/`TestTitleCleaning`/`TestTitlePrefilter`/`TestPurchasableStandardConfig`
/`TestSourceTagEligibility`/`TestDualTrackRetrieval`/`TestExtractRegulationNumber`）。本轮新增的
属性驱动过滤/`disputed_threshold`二次过滤/确定性优先级打分同样已有回归测试覆盖（`TestFilterRegulationsByAttributes`
/`TestResolveProductAttributes`/`TestNodePlanDisputedThresholdFilter`/`TestNodePlanPriorityScoring`）。
不再作为本文档的待办事项列出，本节保留仅为记录"这类问题曾经存在过、现已系统性解决"，供后续维护者
理解测试基础设施的演进过程。

## 五、已识别的待办与扩展点

**已解决，不再列入待办**（记录仅为历史可追溯性）：
1. ~~LLM优先级排序功能待接入展示层~~ —— 已彻底移除该功能，不是"接入"而是"废弃"，替换为确定性
   加权打分，见 §2.7。
2. ~~`node_plan.py` 的LLM调用缺少 `call_tag` 埋点~~ —— 随该LLM调用整体移除，问题不复存在。

**仍未解决**：

3. **`product_category` 归一化**：`node_plan.py` 目前直接使用 `state["product_category"]`
   原样传递给 `get_product_keywords()`/`resolve_product_attributes()` 等下游函数，尚无"用户
   自然语言输入→标准品类代码"的归一化映射层（该项与《RegPilot_过滤架构_技术文档_v2》"待决策事项"中的记录
   一致，非本文档新增发现，本次核对后确认仍未解决）。
4. **市场专属付费标准当前无真实用例**：`document_type: purchasable_standard` 扩展到市场专属
   法规的代码路径已打通（见 §3.3），但截至本次改版仍无实际配置验证，待真实场景出现时作为该
   能力的首次生产验证（本次核对后确认状态未变化）。

**本次改版新增待办**：

5. **`CATEGORY_DEFAULT_ATTRIBUTES` 仅覆盖充电宝一个品类**：`markets.yaml` 中耳机/门锁/手表/
   路由器四个品类的默认属性集合已预留但注释掉（见 markets.yaml 该常量上方注释），扩展到这些
   品类前需要先补齐对应的 `regulations[]`/`applies_when` 配置，属性驱动过滤机制本身已就绪，
   不需要改动任何节点代码。
6. **`applies_when` 与 `disputed_threshold` 尚无同时作用于同一法规的真实案例**：当前 yaml 里
   两种过滤条件互斥出现在不同法规上（`applies_when` 用于无线充电类判断，`disputed_threshold`
   仅用于 `LVD_2014_35` 电压判断），§2.5 描述的"先二元闸门、再三态判断"执行顺序尚无法通过真实
   生产数据验证两者共同作用的边界情况，仅有理论设计保证不冲突，建议未来扩展品类时优先设计一个
   同时命中两种条件的测试法规，验证组合场景。

## 六、架构边界（防止后续迭代破坏现有设计）

- **不要**让LLM在规划节点里生成或增删法规——法规清单必须100%来自 `markets.yaml`，LLM 已不再
  参与任何排序/分类环节，`priority_score`/`priority_note` 全部由确定性公式产生。
- **不要**让 `keyword_regulation_map` 覆盖 `seed_queries` 通用词——通用词天生没有唯一归属。
- **不要**把"关键词命中身份映射"直接等同于"结果属于该法规"——必须经过源头标签资格校验。
- **不要**在新增顶层yaml特殊key时遗漏更新 `_NON_MARKET_TOP_LEVEL_KEYS`。
- **不要**为"节省一次检索"而跳过市场专属法规的轨道A窄查询兜底。
- **不要**信任 Tavily `include_domains` 的硬过滤承诺。
- **不要**在 `node_plan.py` 里重新实现属性匹配逻辑——`filter_regulations_by_attributes()`/
  `_attribute_condition_matches()` 是唯一权威判定，未知条件结构保守放行的规则不要在调用侧
  重新校验一遍。
- **不要**在 `node_plan.py` 里直接调用 `evaluate_disputed_threshold()`——三态判断的计算权威在
  `node_attribute_gateway`（parse_graph内部），`node_plan` 只做"读已有判断、二次过滤"。
- **不要**让 `_build_category_map()`/`_build_keyword_regulation_map()` 消费未经属性过滤的原始
  `regulation_dicts`——两者必须使用同一份过滤后的清单，保持数据源口径一致（2.6节修正的教训）。
- **不要**颠倒三级闸门的执行顺序（`applies_when` → `disputed_threshold` → 方向C覆盖判断）——
  见 §一"过滤顺序的重要性"。
- **不要**在本文档里重复定义 `priority_scoring.py` 的打分公式本身，或 `disputed_threshold`
  三态判断的计算逻辑——两者的权威定义分别在该模块自身和《RegPilot_输入解析与澄清架构_技术文档_v2》，本文档
  只负责消费侧的说明。
- **不要**为英文市场代码/欧盟成员国名单单独维护第二份判断逻辑——两者都应该先"翻译"成中文
  标准名，再复用 `TIER1/2/3_MARKETS`/`EU_MEMBER_STATES` 这唯一一套分支（见 §零 0.1），不要
  在 `node_input.py` 之外的任何位置重新判断"这是不是欧盟成员国""这个代码合不合法"。
- **不要**让 `resolve_market()`/`resolve_category()` 的报错分支和 `config_loader.
  load_market_config()`（供 `node_plan` 使用）的归一化容错分支互相依赖——前者是"友好拦截，
  报错信息详细"，后者是"归一化兜底，不负责用户体验"，两者各自独立生效即可，不要试图合并成
  一套逻辑或让其中一个反过来调用另一个（见 §零 0.4）。

## 七、当前架构依赖的字段/函数清单

| 类别 | 名称 | 来源 |
|---|---|---|
| node_input内部函数 | `resolve_market()` / `resolve_category()` | `node_input.py` |
| 市场/品类归一化模块常量 | `EU_MEMBER_STATES` / `EU_MEMBER_STATES_EN_MAP` / `TIER1_MARKETS` / `TIER2_MARKETS` / `TIER3_MARKETS` / `ALL_SUPPORTED_MARKETS` / `TIER3_WARNING` / `SUPPORTED_CATEGORIES` | `node_input.py`（后三者派生自 `config_loader.get_market_tier_groups()`） |
| 市场/品类归一化配置函数 | `MARKET_NAME_MAP` / `CODE_TO_MARKET_NAME_MAP` / `CATEGORY_REGISTRY` / `resolve_category_alias()` / `get_market_tier_groups()` | `config_loader.py` |
| State字段（node_plan写入） | `regulation_list`（含priority_score/priority_note）/ `search_keywords` / `keyword_regulation_map` / `regulation_category_map` / `plan_metadata` / `product_attributes` / `attribute_source` | `state.py` |
| State字段（node_plan读取） | `disputed_threshold_judgments`（由 node_attribute_gateway 写入，见《RegPilot_输入解析与澄清架构_技术文档_v2》）/ `sales_mode` / `sales_scale` | `state.py` |
| State字段（node_retrieve写入） | `retrieved_regulations` | `state.py` |
| 配置函数 | `load_market_config()` / `get_regulation_dicts()` / `get_seed_queries()` / `get_regulation_query_coverage()` | `config_loader.py` |
| 配置函数 | `get_known_url_anchors()` / `get_purchasable_standard_ids()` / `get_catalog_query_map()` / `get_search_max_results()` / `get_product_keywords()` | `config_loader.py` |
| 配置函数 | `get_official_domain_map()` / `get_authority_level_map()` / `get_cross_market_official_sources()` | `config_loader.py` |
| 属性过滤函数（新增） | `resolve_product_attributes()` / `filter_regulations_by_attributes()` / `_attribute_condition_matches()` / `get_product_attribute_schema()` / `get_category_default_attributes()` | `config_loader.py` |
| 模块常量 | `_NON_MARKET_TOP_LEVEL_KEYS` | `config_loader.py` |
| node_plan内部函数 | `_build_row_key_map()`（已删除，随LLM排序移除）/ `_build_category_map()` / `_build_keyword_regulation_map()` / `_apply_priority_scoring()`（新增） | `node_plan.py` |
| 优先级打分（新增，跨节点共用） | `score_regulation_priority()` / `build_priority_note()` / `PRIORITY_WEIGHTS` | `src/utils/priority_scoring.py`（权威实现，跨市场用法见《RegPilot_编排层架构_技术文档_v1》） |
| node_retrieve内部函数 | `clean_title()` / `parse_celex()` / `check_title_prefilter()` / `search_one_keyword()` / `_build_anchor_item()` / `_get_authority_level_for_domain()` / `extract_regulation_number()` / `REGULATION_NUMBER_RULES`（顺序已修正，见3.5节） | `node_retrieve.py` |
| 开关 | `ENABLE_PLAN_LLM_ANALYSIS`（已删除） | — |

若上述任一项缺失：`node_plan()` 会在导入阶段直接报错（`from src.utils.priority_scoring import ...`
失败）；`disputed_threshold_judgments` 若未从 State 正确传入，`dt_excluded_ids`/`dt_confirmed_ids`
均为空集合，等价于该机制不存在时的行为（不报错，静默退化）；`product_attributes` 若既未在 State
提供也无法通过 `resolve_product_attributes()` 现算（品类完全未注册默认值），则 `applies_when`
过滤会因属性字典为空而保守排除所有配置了该条件的法规——这不是bug，是"缺失=不满足条件"这条
既有语义的自然结果，需要留意排查时不要误判为过滤逻辑本身出错；`resolve_market()`/
`resolve_category()` 若均未命中，`node_input()` 会直接抛出 `ValueError` 终止
`main_graph.invoke()`，不会静默传入一个无法识别的市场/品类字符串到 `node_plan`。