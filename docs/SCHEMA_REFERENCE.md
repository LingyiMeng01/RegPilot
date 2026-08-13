# RegPilot Schema 速查索引

> 本文档不是权威定义，只是索引。字段的唯一权威来源永远是代码/配置文件本身：
> - `src/state.py`（`RawRegulationItem` / `RegulationItem` / `RegPilotState` / `OrchestratorState`）
> - `src/config_loader.py`（`CATEGORY_REGISTRY` / `MARKET_NAME_MAP` 及各 `get_*()`/`resolve_*()`/`evaluate_*()` 函数）
> - `config/markets.yaml`（顶部 Schema 权威注释块）
>
> 三处发生冲突时，以上述源文件的当前内容为准，本文档需要同步更新——
> 这也是为什么本文档只做索引和跳转说明，不复制字段细节的正文。
>
> 各机制**为什么这样设计**（架构动机、否决权边界、跨节点消费关系）不在本文档展开，
> 权威归属见对应技术文档（`Overview.md` 第四节有完整的技术文档地图）。本文档只回答
> "这个字段/函数在哪、归谁管、我该去哪查细节"，不回答"为什么"。

---

## 1. 四张权威表分别管什么

| 权威源 | 管辖范围 | 典型使用者 |
|---|---|---|
| `state.py` 之 `RegPilotState` | `parse_graph`/`main_graph` 共用的单市场运行时字段（用户输入解析结果、检索/验证/补全/深挖/报告全链路） | `parse_graph` 全部节点 + `main_graph` 全部节点 |
| `state.py` 之 `OrchestratorState` | 编排层（多市场 fan-out/汇总）专用运行时字段，与 `RegPilotState` 是两套独立定义，不共享、不互相裁剪 | `orchestrator_graph.py` 内部节点（`run_market`/`node_compare`/`node_finalize`） |
| `config_loader.py` | 市场/品类名称解析、产品属性与销售上下文schema解析、disputed_threshold三态判断、markets.yaml 的读取封装 | `node_input`/`node_parse_input`/`node_plan`/`node_retrieve`/`node_validate`/`node_reflect`/`node_attribute_gateway`/`node_compare`/`node_deep_dive`/`node_report` |
| `markets.yaml` | 法规/市场/品类/产品属性/销售上下文的静态配置数据本身 | 通过 config_loader 间接被所有节点读取 |

`RegPilotState`/`OrchestratorState` 两套 State 为什么不合并、字段如何在两者之间流转（如
`disputed_threshold_judgments` 跨三层图的完整生命周期），权威归属 `Overview.md` 第三节，本文档
不重复，只做索引。

---

## 2. state.py：运行时数据结构

### 2.1 `RawRegulationItem`（检索节点输出）
- 权威定义：`state.py` 顶部 TypedDict + `_RAW_ITEM_DEFAULTS`
- 唯一合法构造方式：`make_raw_item(**overrides)`；透传/局部修改场景用 `raw_item_from_dict(d)`
- **禁止**：任何节点用 dict 字面量直接拼这个结构
- 关键字段速查（完整列表见源码）：
  - `regulation_id`：法规身份ID，仅 `node_identify` 写入，下游只读
  - `title_prefilter_passed`：标题粗筛结果，仅影响是否跳过LLM打分，不影响最终判定
  - `is_anchor_source`：是否来自 `known_url_anchors` 人工锚点表

### 2.2 `RegulationItem`（验证节点输出）
- 权威定义：`state.py` 中段 TypedDict + `_REGULATION_ITEM_DEFAULTS`
- 唯一合法构造方式：`make_regulation_item(**overrides)`（**注意**：`authority` 字段无默认值捷径，必须显式传入，哪怕是 `"未知机构"`）
- 关键字段速查：
  - `status`：`normal` / `attention` / `expired`
  - `is_forced_retain` + `retain_reason`：核心法规兜底强制保留标记，仅 `node_reflect` 写入
  - `merged_from`：去重时被合并掉的候选标题列表，仅 `node_reflect` 写入
  - `score_detail`：四维度评分明细 + `identity_protected`/`confidence_capped`/`raw_confidence`/
    `cap_reasons` 等封顶相关字段，仅 `node_validate`/`node_reflect` 写入

### 2.3 `RegPilotState`
- 权威定义：`state.py` 中段，按"第0层\~第6层+预留字段"分层组织
- 分层清单（各层对应哪个节点写入，直接看源码里的层级注释，不在此重复）：
  - 第0层：`parse_graph` 输入解析结果（`raw_user_input`/`needs_clarification`/
    `clarification_reasons`/`clarification_round`/`parse_llm_exception_count`）
  - 第1层：用户输入 + 属性驱动新增字段（`target_market`/`target_markets`/`product_category`/
    `product_attributes`/`attribute_source`/`unmapped_user_context`/
    `disputed_threshold_judgments`/`sales_mode`/`sales_scale`）——`target_markets` 是本轮
    多市场支持新增的列表字段，`target_market` 是单市场向后兼容便利字段（`len==1` 时等于
    `target_markets[0]`，否则为 `None`）
  - 第2层：规划结果（`regulation_list`/`search_keywords`/`keyword_regulation_map`/
    `plan_metadata`/`regulation_category_map`）——`regulation_list` 每条现在带
    `priority_score`/`priority_note`（确定性打分，见 §3.2 `priority_scoring` 分组）；
    `plan_metadata` 内含 `attribute_excluded_regulations`/
    `disputed_threshold_excluded_regulations`/`disputed_threshold_confirmed_regulations`
    三个新列表，字段全集速查见源码本字段的行内 schema 注释
  - 第3层：检索结果（`retrieved_regulations`）
  - 第3.5层：身份解析结果（`identified_regulations`/`identify_log`）
  - 第4层：验证结果（`validated_regulations`）
  - 第5层：补全结果（`supplemented_regulations`/`reflect_log`/`reflect_funnel`）
  - 第5.5层：Deep Dive 结果（`deep_dive_results`/`deep_dive_log`）——本轮新增整层，
    `deep_dive_results` 为 `{regulation_id: {test_items/certification_process/
    responsible_party_note/estimated_timeline_range/estimated_cost_range/
    sufficiency_status/gap_iterations/skip_reason}}`
  - 第6层：最终报告（`final_report`/`report_truncated`）
  - 预留字段：`product_params`/`certification_cost`/`regulation_authority_level`（V2待启用，
    当前不生效）

### 2.4 `OrchestratorState`（编排层专用，独立于 `RegPilotState`）
- 权威定义：`state.py` 底部，紧接 `RegPilotState` 之后
- **不是** `RegPilotState` 的裁剪或扩展，是完全独立的字段集合——编排层不修改、不重新解释
  `RegPilotState` 内部字段；每个市场分支产出的完整 `RegPilotState` 作为不透明字典存入
  `market_results[market_code]`，`node_compare` 直接消费其内部字段，不做二次转换
- 字段分层速查：
  - 透传给市场分支的输入（与 `RegPilotState` 第0/1层同名字段的编排层副本）：
    `raw_user_input`/`target_markets`/`product_category`/`product_attributes`/
    `attribute_source`/`sales_mode`/`sales_scale`/`disputed_threshold_judgments`/
    `unmapped_user_context`/`needs_clarification`/`clarification_reasons`/
    `parse_missing_fields`/`pending_attribute_questions`/`attribute_clarification_round`/
    `opted_out_attributes`
  - fan-out/汇总专用：`orchestrator_run_id`、`market_results`（
    `Annotated[Dict[str, Dict[str, Any]], operator.or_]`）、`partial_failures`（
    `Annotated[List[Dict[str, Any]], operator.add]`）
  - 汇总产出：`comparison_summary`/`priority_ranking`/`conflict_warnings`/`final_report`
- **reducer 用法**：`market_results`/`partial_failures` 是并行 `Send` 分支各自写入一部分，
  必须提供 LangGraph reducer 才能合并（前者字典合并，后者列表拼接）；`orchestrator_run_id`
  用 `_last_write_wins()` 归并，语义是"多个分支写入相同值，满足机制性要求"，不是真的存在
  多候选需要择优。三者的 reducer 定义与为什么这样选，权威归属《RegPilot_编排层架构_技术文档_v1》
  §3.5，本文档只索引字段本身。

---

## 3. config_loader.py：名称解析与查表函数索引

### 3.1 两张唯一权威名单

| 名单 | 用途 | 解析函数 |
|---|---|---|
| `MARKET_NAME_MAP` | 中文市场名 → yaml市场代码（一对一） | 无需解析函数，直接查表；反向查 `CODE_TO_MARKET_NAME_MAP` |
| `CATEGORY_REGISTRY` | 中文名/canonical/英文别名 → canonical_key（多对一） | `resolve_category_alias()` |

新增市场只改 `MARKET_NAME_MAP`；新增品类/别名只改 `CATEGORY_REGISTRY`，两处均为单一权威定义，不要在别处新建映射表。

> **`PRODUCT_ATTRIBUTE_SCHEMA`/`SALES_CONTEXT_SCHEMA` 不在本表**：这两张表是"属性名→
> type/status/values/desc"的**属性定义表**，不是"输入字符串→标准key"的**别名解析表**，
> 语义上与本节的两张名单不是同一类东西，因此不并入此表，也没有对应的 `resolve_*_alias()`
> 函数。两张表本身归入 §4（markets.yaml 顶层特殊key），访问函数归入下方 §3.2 对应分组。

### 3.2 查表函数一览（按调用方分组）

**供 node_input 使用：**
- `get_market_tier_groups()` — tier1/2/3市场分组 + tier3 risk_note
- `resolve_category_alias()` — 品类输入归一化

**供 node_parse_input 使用：**
- `get_llm_market_candidates()` / `get_llm_category_candidates()` — 市场/品类闭集候选清单
- `get_product_attribute_schema()` — 产品属性schema，只暴露 `status=active` 属性供LLM抽取候选
- `get_sales_context_schema()` — 销售上下文schema（`sales_mode`/`sales_scale`），全量暴露，无active/reserved区分
- `resolve_product_attributes()` — 合并"品类默认值+用户显式指定值"，产出 `(final_attributes, attribute_source)`

**供 node_plan 使用：**
- `load_market_config()` — 读取单个市场完整配置
- `get_regulation_dicts()` — 组装 id/name/name_zh/search_query/category/applies_when 全字段列表
- `get_seed_queries()`
- `get_regulation_query_coverage()` — 方向C：判断专项词是否已被seed覆盖，可跳过
- `filter_regulations_by_attributes()` — `applies_when` 二元闸门过滤，产出 `(applicable, excluded)`
- `resolve_product_attributes()` — 未从 State 拿到属性时的兜底现算路径（与 node_parse_input 共用同一函数）

**供 node_retrieve 使用：**
- `get_known_url_anchors()` — 人工锚点表（优先于现场检索）
- `get_catalog_query_map()` — purchasable_standard 类目录页检索词
- `get_purchasable_standard_ids()`
- `get_search_max_results()` — 三档检索条数
- `get_product_keywords()` — 标题前置粗筛关键词

**供 node_validate 使用：**
- `get_official_domain_map()` — 域名→机构中文名
- `get_authority_level_map()` — 域名→权威等级兜底表
- `get_document_model_for_domain()` — living/versioned/static 时效模型判断
- `get_regulation_meta()` — 按(market, regulation_id)查 name/category/notes/status/effective_date，供身份上下文注入（另供 node_reflect/node_compare/node_deep_dive 使用，见下方各分组说明）

**供 node_reflect 使用：**
- `get_cross_market_official_sources()` — universal_requirements 二次搜索用域名白名单
- `get_recognized_third_party_domains()` — 被动识别名单（不可用于 include_domains）
- `get_regulation_meta()` — 同 node_validate，供 `reflect_one_item()` 内 relevance 打分身份上下文注入

**供 node_attribute_gateway 使用（parse_graph 内部，本轮新增）：**
- `get_disputed_threshold_regulations()` — 从市场配置筛出配置了 `disputed_threshold` 的法规条目
- `evaluate_disputed_threshold()` — 纯函数三态判断（`applies`/`not_applies`/`unconfirmed`），
  唯一计算权威，`node_plan`/`node_validate`/`node_reflect`/`node_deep_dive` 均只读其结果
  （经 `plan_metadata` 透传），禁止任何下游节点重新调用此函数

**供 node_compare 使用（编排层，本轮新增）：**
- `load_market_config()` — 跨市场排序时按市场取 `tier`
- `get_regulation_meta()` — 同 node_validate，供 `compute_priority_ranking()` 取 `status`/`effective_date`

**供 node_deep_dive 使用（本轮新增）：**
- `load_market_config()` — 取当前市场 `official_sources` 作为深挖检索域名白名单
- `get_regulation_meta()` — 同 node_validate，供 `is_disputed` 判断取 `status`

**供 node_report / 通用文件命名使用：**
- `get_market_slug()` / `get_category_slug()`

> 每个函数的详细行为、边界情况、"为什么这样设计"，直接看函数自身 docstring——
> 都写得很细，本索引不重复转述，只做"我该找哪个函数"的路由。
>
> `get_category_default_attributes()` 未在上方按调用方单独列出——它只被
> `resolve_product_attributes()` 内部调用，不存在其他直接调用方，因此归入
> "resolve_product_attributes() 的内部依赖"而非独立一行；同理
> `_attribute_condition_matches()` 是 `filter_regulations_by_attributes()` 的内部依赖，均不单独列出。

---

## 4. markets.yaml：静态配置结构

完整字段全集定义见 **`markets.yaml` 文件顶部的 Schema 权威注释块**，覆盖市场级字段、
`regulations[]`/`universal_requirements[]` 条目字段（含本轮新增的 `applies_when`/
`disputed_threshold`）、`official_sources[]` 字段，以及 **7 个**顶层特殊key：
`CROSS_MARKET`/`SEARCH_CONFIG`/`RECENCY_MODEL_OVERRIDES`/`PRODUCT_KEYWORDS`（原有4个）+
`PRODUCT_ATTRIBUTE_SCHEMA`/`CATEGORY_DEFAULT_ATTRIBUTES`/`SALES_CONTEXT_SCHEMA`（本轮新增3个）。
7个key的排除逻辑集中在 `config_loader._NON_MARKET_TOP_LEVEL_KEYS` 一处，新增第8个顶层特殊key
时只改这一个常量，不要在遍历市场代码的函数里各自硬编码排除列表。

**新增3个顶层特殊key速查**（仿照原有4个的写法，字段全集见 markets.yaml 头部注释，此处只做定位）：

| 顶层key | 用途 | 访问函数 |
|---|---|---|
| `PRODUCT_ATTRIBUTE_SCHEMA` | 产品属性定义表（`status: active/reserved`、`type: boolean/enum/numeric`），驱动 `applies_when`（boolean/enum）与 `disputed_threshold`（numeric）两套过滤/判断机制 | `get_product_attribute_schema()` |
| `CATEGORY_DEFAULT_ATTRIBUTES` | 品类→默认属性集合，用户未显式指定的属性由此兜底填补 | `get_category_default_attributes()`（内部依赖，见§3.2末尾说明） |
| `SALES_CONTEXT_SCHEMA` | 销售上下文定义表（`sales_mode`/`sales_scale`），只影响 `node_compare` 跨市场排序权重，不参与法规适用性过滤，无品类默认值兜底概念 | `get_sales_context_schema()` |

本节只列这份配置里**容易被忽略的跨字段依赖关系**（这些是查完schema定义后仍然容易踩坑的地方）。

**当前共 6 条依赖关系已由 `scripts/validate_config.py` 提供自动化校验**（原4条 + 本轮新增2条
disputed_threshold 相关校验），开发期/CI期运行：

```bash
python scripts/validate_config.py       # 或 python -m scripts.validate_config
```

不接入节点运行时（保持"读取失败softly兜底"的架构原则不变），发现问题时打印清单并以退出码1结束，可直接接入CI流水线。

| 依赖关系 | 说明 | 防护状态 |
|---|---|---|
| `id` 缺失 → `search_query`→`regulation_id` 映射链路静默失效 | 不报错，只是身份标签体系整体失效，务必对照 `get_regulation_dicts()` 字段规则核对 | ✅ `validate_config.py` 已覆盖 |
| `known_url_anchors` 不可在 `CROSS_MARKET` 和某市场 `regulations[]` 中同时定义同一 `id` | 是刻意设计，不是bug | ✅ 已有校验（`config_loader.get_known_url_anchors()` 内置 `ValueError`，`validate_config.py` 直接复用，未重复实现） |
| `status: disputed` | 触发 `node_validate` 评分双模板分支，必须同时在 `notes` 里写清楚存疑原因（供报告展示） | ✅ `validate_config.py` 已覆盖 |
| `document_type: purchasable_standard` 与 `catalog_query` | 必须成对出现，否则轨道A双轨检索逻辑不会被触发 | ✅ `validate_config.py` 已覆盖 |
| `PRODUCT_KEYWORDS` 的 key | 必须与 `CATEGORY_REGISTRY` 的 `canonical_key` 一致，否则 `get_product_keywords()` 退化到子串包含匹配兜底 | ✅ `validate_config.py` 已覆盖（提醒性质，不是错误，退化本身是安全兜底） |
| `disputed_threshold.attribute` 引用的属性名 | 必须已在 `PRODUCT_ATTRIBUTE_SCHEMA` 注册，且类型必须为 `numeric`——引用未注册属性或非数值类型属性均为硬错误 | ✅ `validate_config.py` 已覆盖（本轮新增） |
| `disputed_threshold.boundaries` 与 `segments` 长度 | `boundaries` 长度必须等于 `segments` 长度减一（N个边界值把数轴切成N+1段） | ✅ `validate_config.py` 已覆盖（本轮新增） |
| `RECENCY_MODEL_OVERRIDES` 未登记的域名 | 默认视为 `living`（持续维护），不是"未知/报错"，新增市场时默认不需要碰这张表 | ⚪ 无需校验（这是设计好的默认行为，不是遗漏风险） |

新增校验规则时：在 `scripts/validate_config.py` 的 `validate_markets_config()` 内新增一个检查分支，并同步在上表补一行，同时更新本节引言处的计数。

---

## 5. 维护规则（本文档自身）

1. 本文档只做索引，任何字段级细节的修改**只改权威源**（`state.py`/`config_loader.py`/`markets.yaml`头注释），本文档最多同步一次"函数分组"或"跨字段依赖"这类索引性内容
2. 新增查表函数时，在第3节对应"供XX节点使用"分组下补一行，不需要展开说明（说明写在函数docstring里）；一个函数被多个节点复用时，在主分组详细列出，其余调用方以"（另供XX使用）"的形式追加说明，不重复列全部字段
3. 新增顶层yaml特殊key（如未来的 `PRODUCT_PARAMS_SCHEMA` 等）时，**先在 `markets.yaml` 头注释登记，再在本文档第4节表格补一行**——这一步此前曾被跳过（`PRODUCT_ATTRIBUTE_SCHEMA`/`CATEGORY_DEFAULT_ATTRIBUTES`/`SALES_CONTEXT_SCHEMA` 当初只登记进了 markets.yaml 头注释，未同步进本文档），本次已补齐，后续新增顶层key不得重演同样的遗漏
4. `state.py` 新增 `RegPilotState`/`OrchestratorState` 字段时，在第2节对应分层下补一行；新增独立的 State 类型（如未来可能的第三套 State）时，比照 §1"四张权威表"的写法在表格里新增一行，不要把新 State 类型的字段索引硬塞进已有小节
5. 校验规则（`validate_config.py`）新增检查项时，第4节依赖关系表补一行，并同步更新表格上方的校验条数计数——避免重蹈本次修订前"表格实际5条勾选、正文却写着4条"的计数漂移