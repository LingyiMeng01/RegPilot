# RegPilot Schema 速查索引

> 本文档不是权威定义，只是索引。字段的唯一权威来源永远是代码/配置文件本身：
> - `src/state.py`（`RawRegulationItem` / `RegulationItem` / `RegPilotState`）
> - `src/config_loader.py`（`CATEGORY_REGISTRY` / `MARKET_NAME_MAP` 及各 `get_*()` 函数）
> - `config/markets.yaml`（顶部 Schema 权威注释块）
>
> 三处发生冲突时，以上述源文件的当前内容为准，本文档需要同步更新——
> 这也是为什么本文档只做索引和跳转说明，不复制字段细节的正文。

---

## 1. 三张权威表分别管什么

| 权威源 | 管辖范围 | 典型使用者 |
|---|---|---|
| `state.py` | 节点之间传递的数据结构（运行时字段） | 所有节点 |
| `config_loader.py` | 市场/品类名称解析、markets.yaml 的读取封装 | node_input, node_plan, node_validate, node_reflect, node_report |
| `markets.yaml` | 法规/市场/品类的静态配置数据本身 | 通过 config_loader 间接被所有节点读取 |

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

### 2.3 `RegPilotState`
- 权威定义：`state.py` 底部，按"第0层\~第6层+预留字段"分层组织
- 每层对应哪个节点写入，直接看源码里的层级注释，不在此重复

---

## 3. config_loader.py：名称解析与查表函数索引

### 3.1 两张唯一权威名单
| 名单 | 用途 | 解析函数 |
|---|---|---|
| `MARKET_NAME_MAP` | 中文市场名 → yaml市场代码（一对一） | 无需解析函数，直接查表；反向查 `CODE_TO_MARKET_NAME_MAP` |
| `CATEGORY_REGISTRY` | 中文名/canonical/英文别名 → canonical_key（多对一） | `resolve_category_alias()` |

新增市场只改 `MARKET_NAME_MAP`；新增品类/别名只改 `CATEGORY_REGISTRY`，两处均为单一权威定义，不要在别处新建映射表。

### 3.2 查表函数一览（按调用方分组）

**供 node_input 使用：**
- `get_market_tier_groups()` — tier1/2/3市场分组 + tier3 risk_note
- `resolve_category_alias()` — 品类输入归一化

**供 node_plan 使用：**
- `load_market_config()` — 读取单个市场完整配置
- `get_regulation_dicts()` — 组装 id/name/name_zh/search_query/category 全字段列表
- `get_seed_queries()`
- `get_regulation_query_coverage()` — 方向C：判断专项词是否已被seed覆盖，可跳过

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
- `get_regulation_meta()` — 按(market, regulation_id)查 name/category/notes/status，供身份上下文注入

**供 node_reflect 使用：**
- `get_cross_market_official_sources()` — universal_requirements 二次搜索用域名白名单
- `get_recognized_third_party_domains()` — 被动识别名单（不可用于 include_domains）

**供 node_report / 通用文件命名使用：**
- `get_market_slug()` / `get_category_slug()`

**供 node_parse_input 使用：**
- `get_llm_market_candidates()` / `get_llm_category_candidates()`

> 每个函数的详细行为、边界情况、"为什么这样设计"，直接看函数自身 docstring——
> 都写得很细，本索引不重复转述，只做"我该找哪个函数"的路由。

---

## 4. markets.yaml：静态配置结构

完整字段全集定义见 **`markets.yaml` 文件顶部的 Schema 权威注释块**（2026-07新增，覆盖市场级字段、`regulations[]`/`universal_requirements[]`条目字段、`official_sources[]`字段、`CROSS_MARKET`/`SEARCH_CONFIG`/`RECENCY_MODEL_OVERRIDES`/`PRODUCT_KEYWORDS` 四个顶层特殊key）。

本节只列这份配置里**容易被忽略的跨字段依赖关系**（这些是查完schema定义后仍然容易踩坑的地方）。

**2026-07 起，其中4条已由 `scripts/validate_config.py` 提供自动化校验**，开发期/CI期运行：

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
| `RECENCY_MODEL_OVERRIDES` 未登记的域名 | 默认视为 `living`（持续维护），不是"未知/报错"，新增市场时默认不需要碰这张表 | ⚪ 无需校验（这是设计好的默认行为，不是遗漏风险） |
| `PRODUCT_KEYWORDS` 的 key | 必须与 `CATEGORY_REGISTRY` 的 `canonical_key` 一致，否则 `get_product_keywords()` 退化到子串包含匹配兜底 | ✅ `validate_config.py` 已覆盖（提醒性质，不是错误，退化本身是安全兜底） |

新增校验规则时：在 `scripts/validate_config.py` 的 `validate_markets_config()` 内新增一个检查分支，并同步在上表补一行。

---

## 5. 维护规则（本文档自身）

1. 本文档只做索引，任何字段级细节的修改**只改权威源**（`state.py`/`config_loader.py`/`markets.yaml`头注释），本文档最多同步一次"函数分组"或"跨字段依赖"这类索引性内容
2. 新增查表函数时，在第3节对应"供XX节点使用"分组下补一行，不需要展开说明（说明写在函数docstring里）
3. 新增顶层yaml特殊key（如未来的 `PRODUCT_PARAMS_SCHEMA` 等）时，先在 `markets.yaml` 头注释登记，再在本文档第1节表格补一行
