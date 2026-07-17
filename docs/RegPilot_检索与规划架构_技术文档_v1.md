# RegPilot 检索与规划架构 技术文档

日期：2026-07-12　范围：node_plan / node_retrieve / config_loader（法规查表相关函数）

**文档目的**：说明用户输入「目标市场+品类」之后，系统如何从 `markets.yaml` 权威配置生成检索计划、如何执行检索并给结果打上初始身份/权威性标签。这是《RegPilot 过滤架构技术文档》五层过滤模型里第0层（域名准入）、第0.5层（付费标准双轨检索）的源头实现，也是第1层（身份归属）里"源头标签直通"这条最强信号的产生环节。记录每一处设计决策的成因与当前实际生效范围，不是版本变更日志。

---

## 一、架构总览：两个节点的职责边界

```
┌───────────────────────────────────────────────────────────────┐
│ node_plan：读配置、定检索计划                                     │
│   输入：target_market, product_category                         │
│   输出：regulation_list / search_keywords /                     │
│         keyword_regulation_map / regulation_category_map /      │
│         plan_metadata                                            │
│   职责：法规清单从 markets.yaml 加载（不由 LLM 生成或增删），      │
│         搜索词做"专项词 vs 通用词"去重合并，同时把每个专项搜索词    │
│         与它所属的 regulation_id 记录下来，供后续节点直接透传      │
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

**两节点分工的边界原则**：`node_plan` 只产出"计划"（清单、搜索词、映射表），不发起任何检索请求；`node_retrieve` 只消费这份计划，不重新判断"该搜哪些法规"。两者之间只通过 State 传递数据，互不直接调用，符合项目"节点间禁止直接调用"的既定原则。

---

## 二、node_plan：YAML优先架构

### 2.1 法规清单的唯一数据源

`regulation_list` 由 `get_regulation_dicts(market_config)` 从 `markets.yaml` 组装，字段包含 `id/name/name_zh/search_query/category` 等全字段。LLM 在整个规划节点里**不参与法规清单的生成或增删**，只在清单已经确定之后做锦上添花的排序分析（见2.4节）——这是从机制上消除"LLM凭记忆编造法规"这类幻觉风险的根本设计，不是靠prompt约束（prompt约束不可靠，机制约束才可靠）。

### 2.2 搜索词生成：方向C覆盖判断

法规/标准并不是每条都需要单独生成专项搜索词——如果市场级 `seed_queries`（通用词）已经能搜到这条法规，再额外花一次专项搜索属于浪费检索配额。`get_regulation_query_coverage(market_config)` 负责判断哪些法规可以跳过专项词：

**判断流程（`_extract_match_tokens()` → `_is_covered_by_seed()`）**：

1. 从每条法规/标准的 `name` 字段提取候选token，三类信号按提取顺序：
   - **编号**（如 `2014/35`、`62368-1`）：正则 `(?<!\d)\d{3,6}(?:[/-]\d{1,6})?(?!\d)`，最强信号
   - **缩写词**（如 `LVD`、`EMC`、`RoHS`）：连续2-10个英文字母且至少2个大写字母，排除市场代码本身、英文停用词（`IS/AS/OR`等）、标准发布机构前缀（`IEC/ISO/IEEE`等）
   - **本土文字片段**（韩文/日文假名/泰文等）：排除汉字——`name` 字段规范只存官方语言原文，中文说明已移至独立的 `name_zh` 字段，`name` 里出现汉字理论上不该发生；保留排除逻辑是防御性设计，防止 yaml 维护时误写入中文括注导致"标志"/"认证"这类通用说明词被当成误判token，风险性质与英文停用词完全一致
2. **同市场内token唯一性过滤**：如果某个token被多条法规同时提取到（如两条不同法规名称里都含有相同缩写词），该token不参与覆盖判断——多法规共享的token无法证明"seed覆盖的是这一条"，不是可靠证据
3. **编号优先的覆盖判定规则**（`_is_covered_by_seed()`，2026-07-02 修复）：如果一批token里存在编号token，覆盖判断**只认编号命中**，缩写词单独命中不算数。原因：专项搜索词存在的核心意义是把编号带入搜索关键词供 `node_identify` 打身份标签，如果编号本身没被seed覆盖、却因为缩写词命中就被判定"已覆盖并跳过"，这条法规的专项词会被错误跳过，导致该法规从检索源头开始就再无机会被正确打标——这正是历史上 REACH 从最终报告消失的根因。只有法规完全没有编号token时，才退回缩写词/本土文字token判断。

跳过的法规记入 `skipped_regulations`（含 `name/search_query/matched_token`），写入 `plan_metadata.skipped_regulation_queries` 作为透明化日志，供人工抽查这条启发式规则的判断依据——**这条规则是V1启发式，不保证100%准确**，`skipped_regulation_queries` 就是它的安全网。

### 2.3 `keyword_regulation_map`：身份标签的源头传递

**问题背景**：在这套机制出现之前，`node_reflect.py` 需要从检索结果的标题/URL用正则反推"这条结果属于规划清单里的哪条法规"。标题格式五花八门导致覆盖不全——例如 `"Radio Equipment Directive (RED)"` 这类无数字标题根本提不出编号。

**根本修复思路**：法规身份在生成搜索词的那一刻就已经确定，不需要事后靠正则猜。`markets.yaml` 里每条法规的 `search_query` 字段本来就是"专门为这条法规生成的"，`_build_keyword_regulation_map()` 直接记录"这个搜索词属于哪个 `regulation_id`"，后续节点只需要透传这份映射，不用再猜。

**覆盖范围的显式边界**：该映射表**只覆盖专项搜索词**（`regulation_queries`，即方向C判断后仍需要生成专项词的那部分）。市场级 `seed_queries` 通用词天生没有唯一归属——一个通用词可能同时搜出好几部法规的结果，不适合记入这张一对一映射表，这类结果的身份判定交给 `node_identify` 的正则兜底环节（属于过滤架构文档"第1层：身份归属"里的1b路径）。

### 2.4 LLM优先级排序：当前状态与开关

`node_plan()` 在法规清单确定之后，调用一次 LLM（`PLAN_PROMPT_TEMPLATE`）对清单做优先级排序和一句话理由标注（`priority_analysis`），排序结果决定 `regulation_list` 在 State 里的呈现顺序。

**防幻觉设计**：LLM 回填排序结果时使用 `_build_row_key_map()` 生成的稳定行内编号（优先用真实 `regulation_id`，否则退化为 `ROW_{index}`），而不是让 LLM 原样复述法规名称——这样彻底不依赖对法规名称字符串做正则剥离/匹配去核对LLM是否"抄对了"，LLM 只需要原样回传编号即可完成任务，找不到匹配编号的条目自动追加到列表末尾，防止 LLM 漏返。

**当前状态（已识别的技术债，2026-07 记录）**：`priority_analysis` 与排序后的顺序目前**未被 `node_report.py` 消费**——核查确认 `plan_metadata`/`priority_analysis` 未出现在报告渲染逻辑的任何读取路径里；`regulation_list` 在 `node_report.py` 内唯一的用途是"名称→分类兜底匹配"（第零层匹配，按名称字符串查找，与列表顺序无关）。也就是说，这次 LLM 调用当前只消耗延迟和 token，产出不会影响最终报告的任何可见内容。

**处理方式**：新增模块级开关 `ENABLE_PLAN_LLM_ANALYSIS`（默认 `True`）。设为 `False` 时直接跳过 `ask_regpilot()` 调用，走与原 `except` 分支完全一致的降级路径（`regulation_list = regulation_dicts`，`priority_analysis = []`）。这不是删除功能，也不是注释掉代码，而是把"已实现但未接入展示层"的状态显式化——保留这段代码是因为其中的防幻觉设计（row_key映射）本身有复用价值，且团队计划未来在支持多品类/多市场对比时重新设计排序规则，届时可能需要在现有实现基础上分叉，而不是从零重新推导一遍同样的设计。**这不构成对过滤架构文档"数据层产出的信号必须在展示层可见"原则的违反**——因为该功能当前处于开关关闭、不产出信号的状态，原则约束的是"产出了却不展示"，不约束"暂不产出"。

### 2.5 品类分类映射与LLM调用埋点现状

`_build_category_map()` 从 `markets.yaml` 的 `regulations` 列表构建"法规名→分类"映射，写入 State 供 `node_report` 优先查询，替代纯关键词匹配，从根源解决 `EPR` 误匹配 `Entrepreneurship` 这类子字符串误判风险。

**埋点现状说明**：`llm_client.py` 已具备按 `call_tag` 分组的调用日志能力（`get_call_log()`/`reset_call_log()`），但 `node_plan.py` 当前这次优先级分析调用**没有传入 `call_tag`**，因此不进入任何成本/指标统计。鉴于该调用本身已通过 `ENABLE_PLAN_LLM_ANALYSIS` 开关可控，且默认仍为开启状态，建议后续启用时补充 `call_tag="plan_priority_ranking"`，与其余生成类调用（如 `action_suggestion`）统一纳入指标口径，避免"能关闭但看不见花了多少"的观测盲区。

---

## 三、node_retrieve：检索执行与初始标签

### 3.1 三档检索量配置

`get_search_max_results()` 从 `SEARCH_CONFIG.max_results` 读取三档检索条数配置，找不到配置块时兜底为旧硬编码值（=5），保证 yaml 漏配置不会导致节点崩溃：

| 档位 | 适用场景 | 设计考量 |
|---|---|---|
| `keyword_specific` | 命中 `keyword_regulation_map` 且非跨市场 | 域名精准，无需加量 |
| `seed_generic` | 未命中映射（seed 通用词） | 适度加量，覆盖面广 |
| `cross_market` | 命中 `cross_market_ids` | 域名窄、付费墙多，加量换质量 |

三档划分依据的是 `node_retrieve.py` 主循环里已有的关键词分类信号，没有引入新的判断逻辑。

### 3.2 域名白名单机制

`include_domains` 只取 `official_sources` 中 S/A 级域名传给 Tavily 做 API 层面的硬过滤；B级域名（TÜV、UL等第三方检测机构）不进入 `include_domains`，允许其在全网搜索时自然出现但不作为主动检索目标——这样既保证官方来源优先，又不完全排除权威第三方的解读内容（该设计是第0.5层"轨道B"得以工作的前提，见3.4节）。

`AUTHORITY_LEVEL_MAP`（域名→权威等级兜底表）现在唯一数据源是 `markets.yaml`（由 `get_authority_level_map()` 动态加载），只有4个不在任何市场 `official_sources` 里的额外关联域名（`eess.iec.ch`/`etsi.org`/`iata.org`/`jisc.go.jp`/`bsigroup.com`/`iecee.org`/`oehha.ca.gov`）仍手工维护在代码里。此前手工维护曾经漏掉8个域名（`acma.gov.au`/`erac.gov.au`/`esma.gov.ae`/`saber.sa`/`meity.gov.in`/`etda.or.th`/`webstore.iec.ch`/`unece.org`），是"改了yaml、代码里那份没同步"的典型bug，动态加载后从机制上消除了这类风险。

### 3.3 双轨检索：从跨市场标准扩展到市场专属法规

**问题背景**：IEC/UN等跨市场标准正文普遍有付费墙，搜索引擎索引不到官方原文，如何在拿不到正文的前提下证明其存在与状态？过滤架构文档第0.5层给出的方案是双轨：

- **轨道A**：`known_url_anchors` 人工核实锚点表优先命中，未命中则退化为 `catalog_query_map` 官方目录页窄查询
- **轨道B**：常规检索（`include_domains` 不限定，允许B级权威检测机构的解读内容自然出现，标记为 `standard_interpretation`）

**扩展背景（2026-07）**：该机制最早只在 `cross_market_ids` 分支内生效，服务 IEC/UN 这类全球标准。但"人工锚点/官方目录页兜底"这个能力和"是否跨市场"并无必然联系——市场专属法规同样可能长期检索效果不佳，需要同等级别的兜底。典型案例是 EU 市场的 `REACH_1907_2006`：该法规在多轮跑代码过程中一直检索效果不佳，因而率先采用了人工锚点方案。目前市场专属法规里**只有 REACH 一例**配置了 `known_url_anchors`，后续若其他市场专属法规出现同样问题，计划采用相同方案。

**代码改动范围**：
1. `config_loader.get_purchasable_standard_ids()` / `get_catalog_query_map()` 扩展为遍历 `CROSS_MARKET.universal_requirements` **以及**各市场自己的 `regulations[]`/`universal_requirements[]`，不再只读跨市场配置——`markets.yaml` 顶部 Schema 注释里 `document_type`/`catalog_query` 本来就定义在"regulations[] / universal_requirements[] 通用"字段这一节，此前代码实现落后于文档承诺，这次是补齐而非新增语义。
2. `get_known_url_anchors()` 同样扩展为双源合并（`CROSS_MARKET.known_url_anchors` + 各市场 `regulations[]` 条目自带的 `known_url_anchors` 字段），若同一 `regulation_id` 在两处重复定义，显式抛 `ValueError`——比静默覆盖更安全，避免维护者没注意到配置冲突。
3. `node_retrieve.py` 主循环 `elif kw_regulation_id:`（市场专属法规分支）补齐与 `cross_market_ids` 分支对称的轨道A逻辑：锚点命中直接使用；未命中且 `is_purchasable` 为真时，用 `catalog_query_map` 做窄查询确认；两种情况处理完毕后仍继续执行下方通用检索（轨道B），两条分支结构完全对称。

**三个顶层特殊key的排除逻辑统一**：`get_known_url_anchors()`/`get_purchasable_standard_ids()`/`get_catalog_query_map()`（以及后续核查发现同样受影响的 `get_official_domain_map()`/`get_authority_level_map()`）原先各自手写一份 `("CROSS_MARKET", "SEARCH_CONFIG", "RECENCY_MODEL_OVERRIDES", "PRODUCT_KEYWORDS")` 排除元组，容易在新增第5个顶层特殊key时漏改其中一处——`PRODUCT_KEYWORDS` 本身就是这类遗漏的真实案例（先加进yaml、之后才发现某处函数没有排除它，只是因为 `PRODUCT_KEYWORDS` 的value结构里恰好没有 `regulations`/`official_sources` 字段，`.get(..., [])` 兜底返回空列表才没有实际造成数据污染，纯属侥幸而非设计使然）。现已抽成模块级常量 `_NON_MARKET_TOP_LEVEL_KEYS`，所有需要"遍历所有市场代码条目"的函数统一引用，新增顶层特殊key时只改一处。

**当前功能边界**：`document_type: purchasable_standard` 扩展到市场专属法规这条路径在代码层面已经完全打通，但截至本文档撰写时，`markets.yaml` 里除 `CROSS_MARKET.universal_requirements` 外，**尚无任何市场专属法规条目实际配置了 `document_type: purchasable_standard`**——该能力目前是"已实现但尚无真实生产用例"的状态，等未来某个市场专属标准确实需要付费获取时直接可用，不需要再改代码。

### 3.4 源头标签资格校验

`search_one_keyword()` 内部对每条检索结果是否继承 `regulation_id`/`source_category`，遵循两条互斥路径：

- **路径①（官方来源）**：`is_official=True`（域名命中官方白名单）→ 高置信度打标 `regulation_id`，`source_category="official_source"`，适用绝大多数普通法规
- **路径②（付费标准的权威解读，2026-07-04新增）**：`is_purchasable_standard=True` 且结果域名是B级识别名单里的权威检测机构（TÜV/CSA/Intertek等）→ 同样允许打标，但标记为 `source_category="standard_interpretation"`（非官方原文）。原因：付费标准官方域名本身搜不到可索引内容是预期常态，B级检测机构的解读文章是能拿到的最佳结果，不该被当作噪音清空标签，否则该法规会从源头就无法被追踪，最终触发 `node_reflect` 的"全程0结果占位"兜底

两条路径均不满足时，`regulation_id`/`source_category` 都留空，交给 `node_identify` 的正则兜底/未识别环节按内容重新判断——**这条关键词命中 `keyword_regulation_map` 不等于这条结果就属于该法规**，`kw_regulation_id` 描述的是"这个关键词属于哪部法规"，不是"这条结果属于哪部法规"，专项词搜出的结果里经常混入弱相关噪音，不能无差别打标。

**Tavily `include_domains` 实际生效性硬校验**：Tavily 文档承诺 `include_domains` 是硬过滤，但实测在指定域名内容稀疏时（如IEC/ISO/UNECE多为付费墙，可索引内容很少）仍可能返回白名单外域名（真实案例：`UN 38.3`/`EN 62133-2` 检索结果混入 `intertek.com`/`iteh.ai`）。代码层不信任API承诺，对"域名不在本次实际传入的 `include_domains` 里"的结果做二次判断：已被 `official_sources` 或 `AUTHORITY_LEVEL_MAP` 正式识别的（S/A/B级）不误伤；命中第三方启发式规则（域名含 `test/cert/lab/inspection` 等关键词）标为U级，交给 `node_validate` 走人工核实路径；真正意义不明的野生域名才降为C级——降级为C级的同时必须同步收回身份标签，否则会出现"这条结果不可信却标注着属于某条核心法规"的自相矛盾状态，被 `node_reflect` 当成有效候选带入报告。

### 3.5 标题清洗与法规号提取

`clean_title()` 处理Tavily返回标题的四种噪音情况：空标题走URL路径提取兜底；纯文件名（含扩展名无空格，如 `.xml`/`.pdf`）优先尝试从EUR-Lex查询参数提取CELEX编号并解析为可读标题（`parse_celex()`，如 `32012L0019` → `Directive 2012/19/EU`），其他市场URL走路径提取兜底；`[PDF]/[DOC]` 前缀标题先剥离前缀，剩余内容若命中欧委会内部文件元数据风格（`COM(年份)`/`Brussels,日期` 等模式）则回退路径提取，否则返回剥离后的正文；正常标题原样返回。

### 3.6 标题前置粗筛（成本路由，非相关性裁决）

`check_title_prefilter()` 判断标题+摘要前200字符是否包含品类关键词，仅决定是否值得为该结果调用一次 `node_validate` 的LLM语义评分（`eval_tier="fast"|"full"` 路由标签），**不做任何丢弃动作，不影响 `regulation_id`/最终状态判定**——这两件事分别由 `node_identify` 和 `node_validate` 的硬规则独立负责，详见过滤架构文档第2层。未配置该品类关键词时保守返回 `True`（不跳过LLM），避免新品类因关键词表暂缺而被整批错误跳过评估。

---

## 四、已识别的测试覆盖缺口

`test_regression.py` 现有16个测试类均未直接覆盖 `node_plan.py`/`node_retrieve.py` 内部函数。`TestCoreRegulationCoverage` 虽然名称相关，但断言起点是 `load_fixture()` 加载的、已经跑过 plan/retrieve 的既有结果状态，验证的是 validate/reflect 阶段行为，不触及 plan/retrieve 本身的逻辑正确性。

以下函数目前**没有回归测试覆盖**，且均为改动历史较长、规则密集的逻辑：

- `extract_regulation_number()` 及相关法规号提取规则（多法域格式规则表）
- `get_regulation_query_coverage()`（方向C覆盖判断，含"编号优先于缩写词"的REACH修复规则）
- `clean_title()` / `parse_celex()`（标题清洗四种情况）
- `check_title_prefilter()`
- `_build_keyword_regulation_map()`
- `get_known_url_anchors()` / `get_purchasable_standard_ids()` / `get_catalog_query_map()`（2026-07 双源合并扩展）
- `node_retrieve.py` 双轨检索的两条对称分支（`cross_market_ids` / 市场专属 `elif kw_regulation_id`）

这是本文档撰写过程中静态核查确认的现状记录，回归测试补齐计划在本文档完成后另行推进，不在本文档范围内展开。

---

## 五、已识别的待办与扩展点

1. **LLM优先级排序功能待接入展示层**：`ENABLE_PLAN_LLM_ANALYSIS` 当前默认开启但产出未被消费（详见2.4节），需要在多品类/多市场对比排序规则明确后，决定是在 `node_report.py` 补充展示还是关闭该开关。
2. **`node_plan.py` 的LLM调用缺少 `call_tag` 埋点**：与 `llm_client.py` 已有的按标签分组统计机制不一致，建议启用展示时一并补上（详见2.5节）。
3. **`product_category` 归一化**：`node_plan.py` 目前直接使用 `state["product_category"]` 原样传递给 `get_product_keywords()` 等下游函数，尚无"用户自然语言输入→标准品类代码"的归一化映射层（该项与过滤架构文档"待决策事项"中的记录一致，非本文档新增发现）。
4. **市场专属付费标准当前无真实用例**：`document_type: purchasable_standard` 扩展到市场专属法规的代码路径已打通（3.3节），但尚无实际配置验证，待真实场景出现时作为该能力的首次生产验证。

---

## 六、架构边界（防止后续迭代破坏现有设计）

- **不要**让LLM在规划节点里生成或增删法规——法规清单必须100%来自 `markets.yaml`，LLM 只能对已确定清单做排序/分类这类不改变清单内容的分析。
- **不要**让 `keyword_regulation_map` 覆盖 `seed_queries` 通用词——通用词天生没有唯一归属，强行纳入映射表会产生错误的高置信度身份标签。
- **不要**把"关键词命中身份映射"直接等同于"结果属于该法规"——必须经过源头标签资格校验（3.4节路径①/②），否则专项词搜出的弱相关噪音会被错误打标。
- **不要**在新增顶层yaml特殊key时遗漏更新 `_NON_MARKET_TOP_LEVEL_KEYS`——这是本文档记录的 `PRODUCT_KEYWORDS` 真实遗漏案例的直接教训。
- **不要**为"节省一次检索"而跳过市场专属法规的轨道A窄查询兜底——`is_purchasable` 一旦为真但缺少锚点，必须走 `catalog_query` 确认，否则该标记只在打分阶段生效、检索阶段形同虚设。
- **不要**信任 Tavily `include_domains` 的硬过滤承诺——必须保留代码层的二次域名校验（3.4节），这是已被生产数据证伪的假设。

---

## 七、当前架构依赖的字段/函数清单

| 类别 | 名称 | 来源 |
|---|---|---|
| State字段（node_plan写入） | `regulation_list` / `search_keywords` / `keyword_regulation_map` / `regulation_category_map` / `plan_metadata` | `state.py` |
| State字段（node_retrieve写入） | `retrieved_regulations` | `state.py` |
| 配置函数 | `load_market_config()` / `get_regulation_dicts()` / `get_seed_queries()` / `get_regulation_query_coverage()` | `config_loader.py` |
| 配置函数 | `get_known_url_anchors()` / `get_purchasable_standard_ids()` / `get_catalog_query_map()` / `get_search_max_results()` / `get_product_keywords()` | `config_loader.py` |
| 配置函数 | `get_official_domain_map()` / `get_authority_level_map()` / `get_cross_market_official_sources()` | `config_loader.py` |
| 模块常量 | `_NON_MARKET_TOP_LEVEL_KEYS` | `config_loader.py` |
| node_plan内部函数 | `_build_row_key_map()` / `_build_category_map()` / `_build_keyword_regulation_map()` | `node_plan.py` |
| node_retrieve内部函数 | `clean_title()` / `parse_celex()` / `check_title_prefilter()` / `search_one_keyword()` / `_build_anchor_item()` / `_get_authority_level_for_domain()` | `node_retrieve.py` |
| 开关 | `ENABLE_PLAN_LLM_ANALYSIS` | `node_plan.py` |
