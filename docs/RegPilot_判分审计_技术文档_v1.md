# RegPilot 判分审计 技术文档

版本：v1
范围：仅判分审计（轨道C）的设计逻辑，不涉及过滤架构本身（见《RegPilot_过滤架构_技术文档》），
      也不涉及回归测试/业务监控的具体实现（见《RegPilot_测试与指标体系_技术文档》）
涉及文件：`src/utils/llm_audit.py` / `src/nodes/node_validate.py`（埋点调用方之一）/
          `src/nodes/node_reflect.py`（埋点调用方之一）/ `scripts/label_audit.py` /
          `scripts/eval_llm_judgment.py` / `tests/test_llm_judgment_quality.py`
前置依赖：`src/config_loader.py` 需已提供 `get_market_slug()` / `get_category_slug()` / `get_regulation_meta()`；
          `main.py` 需已接入 `run_id` 统一命名与 `reset_call_log()` / `reset_audit_sample_state()`

---

## 一、问题背景

回归测试（mock LLM调用，只验证下游规则处理）和业务监控（只统计结果分布）都刻意不回答"LLM判断本身准不准"这个问题，这是有意的架构分工（详见《RegPilot_测试与指标体系_技术文档》）。

轨道C（判分审计）填补的正是这个空白：面向一次真实debug场景——核心法规EMC/LVD/IEC 62368-1被relevance判分误伤——把"一次性打印排查"沉淀为长期可复用的判分质量评估能力，让"LLM语义评分准不准"这件事有一套持续可积累的人工标注数据支撑，而不是每次靠肉眼扫`report.md`猜。

该debug场景牵出的另一个具体问题是：**同一条法规在 `node_validate` 首轮验证和 `node_reflect` 二次搜索之间，判分是否一致**。审计记录如果分不清"这次判分发生在哪一轮"，就没法回答这个问题，因此本文档第四、六节的"轮次标记"设计正是为此而生。

---

## 二、架构定位

判分审计（轨道C）与回归测试（轨道A）、业务监控（轨道B）是三条并行且不合并的轨道，各自触发时机、验证目标、允许的波动性都不同（详细对比见《RegPilot_测试与指标体系_技术文档》）。轨道C 的定位是：

```
轨道C（判分审计）：LLM的判断本身准不准？ —— 运行时自动记录 + 事后人工标注驱动
```

---

## 三、架构总览

轨道C 有三个独立的记录现场（不是一个），各自对应"谁在什么时候知道这件事"（详见4.3节原则）：

```
┌──────────────────────────────────────────────────────────────────────┐
│  轨道 C：判分审计（LLM Judgment Audit）                                 │
│                                                                        │
│   记录现场①：node_validate.score_relevance() 内部（should_audit判定）    │
│     → trigger_reason: identity_signal_conflict / random_sample /       │
│                        manual_full_sample                              │
│                                                                        │
│   记录现场②：node_validate 主循环，calculate_confidence() 之后           │
│     （should_audit_confidence判定，见4.5节）                            │
│     → trigger_reason: boundary_score_normal_line /                     │
│                        boundary_score_attention_line                   │
│                                                                        │
│   记录现场③：node_reflect._handle_not_found_branch() 强制保留分支        │
│     （直接调用，不经过should_audit系列函数）                             │
│     → trigger_reason: forced_retain_fallback                           │
│                                                                        │
│   三个现场共用 set_audit_round("primary"/"reflect") 标记当前轮次          │
│   （node_validate()/node_reflect() 主函数入口各调用一次，contextvars实现） │
│         │                                                             │
│         ▼                                                             │
│   audit/<run_id>.jsonl（逐条追加，一次运行一个文件，不入库；             │
│                          同时向 <run_dir>/audit.jsonl 写一份排查副本）    │
│         │                                                             │
│         ▼                                                             │
│   scripts/label_audit.py（人工标注CLI，按regulation_id分组交互式确认）    │
│         │                                                             │
│         ▼                                                             │
│   eval/labeled_cases.jsonl（长期积累的标注数据集，唯一权威，入库）         │
│         │                                                             │
│         ▼                                                             │
│   scripts/eval_llm_judgment.py（真实LLM判分准确率 + 衍生记录一致率，       │
│                                  分开统计，见6.3节）                     │
│         │                                                             │
│         ▼                                                             │
│   tests/test_llm_judgment_quality.py（回归哨兵：准确率不低于基线）        │
└──────────────────────────────────────────────────────────────────────┘
```

---

## 四、核心设计原则

### 4.1 零侵入：不改业务函数签名

`score_relevance()` 是 `node_validate.py` 与 `node_reflect.py` 共用的评分函数（`node_reflect.py` 直接 `import` 复用，不是复制一份）。审计埋点插在该函数内部两个成功返回分支之前，**不新增任何函数参数、不改变返回值结构**——一处埋点自动覆盖两个业务节点的调用现场。

`run_id` 通过环境变量 `REGPILOT_RUN_ID` 传递而非函数参数透传，理由相同：不在 `score_relevance()` 调用链上扩散函数签名改动，避免改动面扩散到多个文件的函数签名。

**轮次标记同样遵循这条原则**：`score_relevance()` 被 `node_validate.py`（首轮）和 `node_reflect.py`（二次搜索）共用，审计记录需要区分调用来自哪一轮。做法是用 `contextvars.ContextVar` 维护"当前轮次"上下文——`node_validate()`/`node_reflect()` 主函数入口各调用一次 `set_audit_round("primary")`/`set_audit_round("reflect")`，`record_relevance_audit()` 内部读取 `get_audit_round()` 写入 `round` 字段。用 `contextvars` 而非普通模块级变量，是为未来可能出现的并发/批量跑多市场场景（协程/线程隔离）预留空间。

**签名变更的边界说明**：`score_relevance()` 现有 `regulation_meta` 参数（用于relevance判分时注入身份上下文，修复EMC/WEEE/LVD等核心法规被relevance误判的问题），这是**业务逻辑本身需要的参数**，不是审计埋点导致的——审计埋点依然遵循"零侵入"，没有为了记录任何信息而新增或修改函数参数。本节"不新增任何函数参数"这条纪律约束的是审计埋点的实现方式，不是对整个 `score_relevance()` 函数签名的冻结承诺。

### 4.2 单一权威来源

审计记录的字段格式唯一定义在 `llm_audit.py` 的 `record_relevance_audit()` 内；`label_audit.py` / `eval_llm_judgment.py` 只读该格式，不重新定义。这与 `metrics_collector.py` "指标定义唯一来源"是同一条架构纪律在审计层的延伸。

### 4.3 记录点跟着"谁知道这件事"走，不强行归并到一处

`score_relevance()` 返回时，下游 `determine_status()` 尚未执行，记录现场①拿不到最终 `status`/`confidence`。这是刻意的简化：审计的核心价值是"snippet → LLM判分"这一步的准确性，下游状态可以在人工标注时通过 `regulation_id` 回查 `report.md` 对照；为此在 `score_relevance()` 和 `determine_status()` 之间搭一条数据传递链路不划算，会让 `score_relevance()` 承担"只管打分、不管下游怎么用"之外的额外职责。

但这不等于"审计系统永远不记录confidence"——记录现场②关心的正是加权后的 confidence 是否落在阈值临界点，这件事只有 `node_validate.py` 主循环在 `calculate_confidence()` 算完之后才知道；`is_forced_retain` 则是 `node_reflect.py` 在二次搜索彻底失败后才知道的信息，`score_relevance()` 执行时这件事还没发生。三个现场的共同原则是：**记录点放在信息产生的位置，而不是强行归并到一个函数里**——`should_audit()` 不知道 confidence，就不该由它判断跟 confidence 相关的事情；`score_relevance()` 不知道二次搜索的结果，就不该由它记录强制保留。

同一条法规可能因此产生多条独立记录（比如同时触发身份信号冲突 + 边界分值 + 强制保留兜底），不做去重合并——合并会丢失"这条item身兼多种风险信号"这一信息本身对标注者的价值。标注端如何应对"一条法规多条记录"的展示问题，见6.2节的分组设计。

### 4.4 容错优先于严格

`record_relevance_audit()` 内部包裹 try/except，任何写入异常只打印警告，不向上抛出。审计是可观测性组件，不是业务逻辑的一部分，其自身故障不应该拖累已经跑完的主流程（与 `main.py` 中 `collect_run_metrics()` 的 try/except 保护是同一原则）。

### 4.5 边界分值判断为何独立于 `should_audit()`，不能塞进 `score_relevance()` 内部

这是一处需要单独记录的设计取舍，供后续维护者理解"为什么这里长这样"：

"边界分值"这条触发条件如果写在 `should_audit()` 内部，判断依据是把传入的 `score` 参数拿去跟 `THRESHOLD_NORMAL=75`/`THRESHOLD_ATTENTION=50` 做±5边界比较。但 `should_audit()` 在记录现场①（`score_relevance()` 内部）被调用时，能拿到的 `score` 只是 `relevance_score` 本身（`RELEVANCE_SCORE_MAP` 决定了它只可能取 0/30/60/100 四个值），根本不是加权后的 `confidence`——后者是 `calculate_confidence()` 在 `score_relevance()` 返回之后才算出来的，`score_relevance()` 内部物理上拿不到。若强行塞进 `should_audit()`，这条边界判断条件将永远不会命中（0/30/60/100 没有一个落在 `[70,80]` 或 `[45,55]` 区间内），且不报错，是静默失效的死代码。

因此拆成两个独立函数：

- `should_audit()`：只保留它自己能自洽判断的三种情况（`identity_signal_conflict` / `random_sample` / `manual_full_sample`），在记录现场①内调用。
- `should_audit_confidence(confidence)`：只做边界分值判断，由 `node_validate.py` 主循环在 `calculate_confidence()` 算完之后单独调用（记录现场②），传入真正的 `confidence`。

这不是新发明一套逻辑，而是4.3节"记录点跟着谁知道这件事走"这条原则的具体应用。

---

## 五、采样策略

不做全量记录——全量记录会导致 `audit/` 目录迅速膨胀，且大部分"LLM判对了"的case没有标注价值，人工标注时间才是这套系统的真正瓶颈，不是存储成本。触发条件按记录现场拆开如下：

**`should_audit()`（记录现场①，`score_relevance()` 内部）：**

| 触发条件 | `trigger_reason` | 判断依据 |
|---|---|---|
| 强身份/官方信号 vs 判分冲突 | `identity_signal_conflict` | `has_regulation_id` 或 `authority_level∈{S,A}` 或 `source_category=="official_source"`，且 `relevance_score<=0` |
| 随机采样 | `random_sample` | 10% 概率，且每次运行至少保底采样 `MIN_SAMPLE_PER_RUN`（默认2）条，避免小样本运行时随机数不利导致一条都采不到 |
| 手动全开 | `manual_full_sample` | 环境变量 `REGPILOT_AUDIT_SAMPLE=1`，用于针对性debug时临时全量记录 |

**`should_audit_confidence()`（记录现场②，`node_validate.py` 主循环 `calculate_confidence()` 之后）：**

| 触发条件 | `trigger_reason` | 判断依据 |
|---|---|---|
| 边界分值 | `boundary_score_normal_line` / `boundary_score_attention_line` | 加权后的 `confidence` 落在 `THRESHOLD_NORMAL`/`THRESHOLD_ATTENTION` 临界 ±5 分内（详见4.5节） |

**独立记录现场③（`node_reflect._handle_not_found_branch()`，不经过 `should_audit` 系列函数）：**

| 触发条件 | `trigger_reason` | 判断依据 |
|---|---|---|
| 强制保留兜底触发 | `forced_retain_fallback` | `node_reflect` 二次搜索仍未找到替代，核心法规被强制保留 |

**覆盖范围说明**：触发条件覆盖的是"系统没把握"的三类隐性风险场景——身份信号强但判分低、分数虽未触发硬规则但在决策边界上摇摆、核心法规两轮搜索均失败。三者互相独立，不合并判断。

**边界分值判断的实现约束**：`llm_audit.py` 不 `import node_validate.py` 的阈值常量（`THRESHOLD_NORMAL`/`THRESHOLD_ATTENTION`），而是在模块内复制一份数值。这是唯一例外于"单一数据源"原则的地方——审计模块必须独立于业务模块，不能反向依赖（`node_validate.py` 已经 `import llm_audit`，反向引用会形成循环导入）。若未来 `node_validate.py` 调整这两个阈值，需要同步手动更新 `llm_audit.py` 内的副本，这是当前架构下刻意接受的一处小代价。

---

## 六、文件职责与实现

### 6.1 `src/utils/llm_audit.py`（埋点 + 采样判定 + 记录 + 轮次标记）

**职责**：
- `should_audit()`：纯函数，判断记录现场①的三种触发条件，输出触发原因字符串或 `None`
- `should_audit_confidence()`：纯函数，判断记录现场②的边界分值触发条件（见4.5节）
- `set_audit_round()` / `get_audit_round()`：基于 `contextvars` 的轮次标记读写，`node_validate()`/`node_reflect()` 主函数入口各调用一次 `set_audit_round()`
- `record_relevance_audit()`：追加写入 `audit/<run_id>.jsonl` 一行，同时向 `<run_dir>/audit.jsonl` 写一份单次运行排查副本（`run_dir` 未显式传入时从环境变量 `REGPILOT_RUN_DIR` 兜底读取；`REGPILOT_RUN_DIR` 未设置时该副本步骤直接跳过，只写主文件，不报错）；内部容错（见4.4节）；`round_tag` 参数默认为 `None`，此时自动读取 `get_audit_round()` 的当前值，也可显式传入覆盖（`node_reflect.py` 的强制保留兜底记录显式传 `round_tag="reflect"`，不依赖隐式推断）
- `reset_audit_sample_state()` / `_run_sample_state()`：进程内运行级采样计数器，保证 `MIN_SAMPLE_PER_RUN` 在单次运行内生效，需在每次运行开始时调用 `reset_audit_sample_state()` 清空，否则连续多次运行（同一进程内）会导致保底采样计数错误累积——与 `llm_client.reset_call_log()` 需要在每次运行前调用是同一类问题、同一种解法

**记录字段**（唯一权威定义在本文件内）：

| 字段 | 说明 |
|---|---|
| `run_id` | 与 `metrics/<run_id>.json`、`runs/<run_id>/` 共用同一命名（见第七节） |
| `round` | `primary`（node_validate首轮）或 `reflect`（node_reflect二次搜索），供标注时判断同一法规跨轮次判分是否一致 |
| `call_tag` | `relevance_fast` / `relevance_full` / `confidence_boundary` / `reflect_forced_retain` |
| `trigger_reason` | 见第五节触发条件表 |
| `regulation_id` | 从原始条目透传，可能为 `None`（非规划范围内的检索结果） |
| `name` | 法规/页面标题 |
| `source_url` / `domain` / `authority_level` | 供标注时核实来源、判断权威等级，不需要回查 `report.md`/`run.log` |
| `snippet` | 按 `call_tag` 区分截断长度：`relevance_full` 截断至500字符（与业务侧full通道prompt截断长度一致）；`relevance_fast` 及非LLM调用现场（`confidence_boundary`/`reflect_forced_retain`）仍为300字符 |
| `llm_raw_output` | LLM原始输出（未解析前）；`confidence_boundary`/`reflect_forced_retain` 场景下无真实LLM调用，填占位说明文本 |
| `llm_parsed_score` / `llm_parsed_desc` | 解析后的分数与描述；`confidence_boundary` 场景下这里存的是加权后的 confidence，不是relevance_score，标注/统计时需注意区分（详见6.3节） |
| `timestamp` | ISO格式，兼作去重的部分依据 |

### 6.2 `scripts/label_audit.py`（人工标注CLI）

**职责**：扫描 `audit/*.jsonl` 中尚未标注的记录，**按 `regulation_id` 分组**展示（同一 `regulation_id` 下的多条记录一起看，按记录原始出现顺序而非字母序排列），人工输入"同意/不同意/跳过"，追加写入 `eval/labeled_cases.jsonl`。

**分组设计动机**：同一条法规可能因为不同 `trigger_reason` 产生多条审计记录，也可能横跨 `primary`/`reflect` 两轮各产生一条。分组展示能让标注者一次性看到"这条法规到底发生了什么"，而不是被打散成互不相关的记录逐条追问。分组内如果出现多个不同 `round` 取值，标题栏会标出"（跨轮次：primary/reflect）"提示——这是本轨道最初想回答的问题（同一法规两轮判分是否一致）在标注界面上的直接体现。`regulation_id` 为空的记录（不在规划清单内的检索噪音）不参与分组，逐条单独展示，因为它们彼此没有关联性。

**争议法规提示（`markets.yaml` disputed 字段联动）**：标注展示时，若命中的 `regulation_id` 对应的 `markets.yaml` 条目 `status == "disputed"`（如 `LVD_2014_35`），CLI 会额外打印一行 notes 提示，并提醒标注者"`relevance=0` 有可能是对已知业务争议的合理判断，不一定是LLM误判"。查表通过 `config_loader.get_regulation_meta(market_code, regulation_id)` 完成，`market_code` 由 `run_id` 首段反推（`run_id` 格式固定为 `<market_slug>_<category_slug>_<时间戳>`，取第一段转大写即还原市场代码）；查表失败不影响标注流程本身（容错优先于严格，与 `record_relevance_audit()` 同一原则）。这套反推逻辑是按当前10个市场代码规律做的轻量假设，非通用解析器——若未来 `market_slug` 本身可能包含下划线（如新增复合地区代码），需要改成显式传参。

**非LLM调用记录的展示提示**：`call_tag` 为 `confidence_boundary`/`reflect_forced_retain` 的记录，`llm_raw_output` 是占位文本而非真实LLM输出，CLI会额外打印一行提示，告知标注者这条问的是"综合结果是否合理"而非"LLM单次判分是否准确"，避免标注者按统一标准误判（这类记录的标注结果不计入 `llm_judgment_accuracy_pct`，详见6.3节）。

**去重依据**：`(run_id, regulation_id, call_tag, timestamp)` 四元组。选择 `timestamp` 而非仅 `regulation_id` 参与去重键，是因为同一条法规可能在同一次运行中被多次触发采样（如fast通道升级到full通道各记一次，或primary/reflect各触发一次），需要精确到具体这一次调用去重，而不是整条法规去重（那样会漏标同一法规的多次判分记录）。分组展示只影响标注时的呈现方式，不改变去重逻辑本身。

**交互设计取舍**：不强制标注理由（"不同意"时理由输入可留空），优先保证标注这件事本身能顺畅进行下去——考虑到当前是单人标注场景（非多人协作），过度结构化的强制字段收益不高（详见第八节"已知边界"）。

**`audit/` 与 `eval/labeled_cases.jsonl` 的版本管理关系**：`audit/<run_id>.jsonl` 是每次运行产生的原始全量记录，随运行次数持续增长、可由代码重新生成、且可能包含未经筛选的噪音记录（如 `regulation_id` 为空的检索噪音），因此不纳入版本库（`.gitignore` 排除）。`eval/labeled_cases.jsonl` 是经过 `label_audit.py` 人工审阅、确认标签后沉淀下来的**结果**，体量小、增长可控、且是 `eval_llm_judgment.py` 与 `test_llm_judgment_quality.py` 唯一依赖的输入——它不是原始记录的复制品，而是"哪些判分被人工确认过、结论是什么"这件事本身的权威记录，脱离具体某一次运行、脱离 `audit/` 目录也能独立使用。这条边界是刻意设计：原始数据可重新产生、不必保留；人工标注的判断结果不可重新产生、必须保留并随代码库一起演进，因此被视为与代码同等地位的**版本化数据资产**。

### 6.3 `scripts/eval_llm_judgment.py`（准确率计算）

**职责**：读取 `eval/labeled_cases.jsonl`，将记录按 `trigger_reason` 分成两组分别统计，并打印分歧case明细供人工审阅。

**为什么要分组统计**：`confidence_boundary`（记录现场②）和 `forced_retain_fallback`（记录现场③）不是真实LLM调用现场——前者问的是"加权公式/阈值设计合不合理"，后者问的是"二次搜索兜底策略合不合理"，这两个问题和"LLM语义判断准不准"是完全不同维度的问题。如果混在一起算同一个百分比，`llm_judgment_accuracy_pct` 这个指标名字承诺的含义就会被污染——比如阈值设计本身存疑导致这类记录被标"不同意"，会拉低"LLM判分准确率"，但拉低的原因和LLM判分能力毫无关系。

实现上用 `DERIVED_TRIGGER_REASONS = {"boundary_score_normal_line", "boundary_score_attention_line", "forced_retain_fallback"}` 这个集合区分两类，`eval_llm_judgment()` 返回值包含：

| 字段 | 含义 |
|---|---|
| `total_labeled` | 已标注总数（两组之和） |
| `llm_call_labeled` / `derived_labeled` | 真实LLM调用现场 / 非LLM衍生记录 各自的已标注数量 |
| `llm_judgment_accuracy_pct` | 只统计真实LLM调用现场，含义回归"LLM语义判断准确率"本身 |
| `derived_trigger_agreement_pct` | 非LLM调用现场（confidence边界/强制保留兜底）单独统计，命名刻意不叫"accuracy"，避免和上面那个指标混淆 |
| `disagreement_cases_by_reason` | 按 `trigger_reason` 统计的分歧case数量分布（不区分两组，因为这里只是分布计数，不涉及百分比含义混淆的问题） |

**核心函数 `eval_llm_judgment()`** 被 `tests/test_llm_judgment_quality.py` 直接复用（同一份计算逻辑，避免脚本和测试各自实现一套不一致的统计口径）。

**最小样本量保护**：真实LLM判分标注量（`llm_call_labeled`）低于 `MIN_CASES_FOR_STATS`（默认10）时仍会输出数字，但打印警告提示"仅供参考，不建议作为结论依据"，不阻止查看（脚本面向人工浏览，容错策略不必与自动化测试一致）。

### 6.4 `tests/test_llm_judgment_quality.py`（回归哨兵）

**职责**：`TestLLMJudgmentQuality.test_judgment_accuracy_above_baseline()` 验证 `llm_judgment_accuracy_pct` 不低于 `BASELINE_ACCURACY`。

**与业务规则回归测试物理隔离的原因**：业务规则回归测试的核心前提是"LLM调用被mock，结果必须确定可重复"；本测试类的LLM调用是真实历史标注数据（非mock），且允许准确率有小幅波动。混入同一文件会破坏"结果必须确定"这一前提对其余测试类的适用性保证，必须物理分文件。

**双重跳过保护**：真实LLM判分标注量（`llm_call_labeled`，不含 `confidence_boundary`/`forced_retain_fallback` 这类衍生记录）不足 `MIN_CASES_THRESHOLD`（默认10）时跳过；`BASELINE_ACCURACY` 未设置（`None`）时也跳过。前者刻意不用 `total_labeled`（总数）判断，是因为一次运行如果触发了大量边界分值/强制保留记录，会让"真实LLM判分其实只标了3条"这种样本不足的情况被误判为"已达标"。后者防止在没有真实基线数据支撑的情况下凭空断言一个理想化的准确率数字——`BASELINE_ACCURACY` 的正确设定方式是先跑 `eval_llm_judgment.py` 拿到首次真实数字，人工核对分歧case确认合理后，再手动填入常量。

---

## 七、run_id 统一命名

`audit/<run_id>.jsonl`、`metrics/<run_id>.json`、`runs/<run_id>/` 三处产出共用同一套 `run_id`，格式为 `<market_slug>_<category_slug>_<时间戳>`（如 `eu_portablepowerbank_20260708_143012`）。

`market_slug`/`category_slug` 通过 `config_loader.get_market_slug()` / `get_category_slug()` 派生，分别复用 `MARKET_NAME_MAP` 和 `NAME_ZH_TO_CANONICAL` 这两个已有的唯一权威映射表，不在 `main.py` 或 `llm_audit.py` 内新增第二份市场/品类映射——这是"markets.yaml/config_loader 唯一数据源"原则在文件命名场景的延伸应用。

注意 `round`（primary/reflect）是独立于 `run_id` 命名体系之外的概念——同一次运行（同一个 `run_id`）内部，`node_validate` 和 `node_reflect` 都会往同一个 `audit/<run_id>.jsonl` 文件里追加记录，靠 `round` 字段而非文件名区分轮次，不需要也不应该为不同轮次拆成不同文件（那样会破坏"一次运行一个文件"的简洁性，且不利于按 `regulation_id` 跨轮次对照）。

---

## 八、当前架构依赖的字段/函数清单

本文档描述的审计体系依赖以下代码结构已经存在：

1. **`src/utils/llm_audit.py`**：`should_audit()` / `should_audit_confidence()` / `record_relevance_audit()` / `set_audit_round()` / `get_audit_round()` / `reset_audit_sample_state()` 均已实现；`record_relevance_audit()` 支持 `round_tag` / `source_url` / `domain` / `authority_level` / `run_dir` 参数。
2. **`src/nodes/node_validate.py`**：`score_relevance()` 支持 `regulation_meta` 参数（供 `_build_identity_context()` 注入身份上下文）；`_maybe_audit()` / `_maybe_audit_boundary()` 分别对接记录现场①②；`node_validate()` 入口调用 `set_audit_round("primary")`；锚点来源（`is_anchor_source=True`）分支跳过 `score_relevance()`，不产生记录现场①②的审计记录。
3. **`src/nodes/node_reflect.py`**：`_handle_not_found_branch()` 在核心法规二次搜索仍失败、且非人工核实锚点来源（`is_anchor_source=False`）时，显式调用 `record_relevance_audit(call_tag="reflect_forced_retain", round_tag="reflect", ...)`；`node_reflect()` 入口调用 `set_audit_round("reflect")`。
4. **`src/config_loader.py`**：`get_regulation_meta(market_code, regulation_id)` 已实现，供 `label_audit.py` 查询 `disputed` 状态；`get_market_slug()` / `get_category_slug()` 已实现。
5. **`markets.yaml`**：部分法规条目（如 `LVD_2014_35`）标注 `status: disputed` 及 `notes`，供 `label_audit.py` 标注时提示。

若上述任一项缺失：记录现场②会因为 `_maybe_audit_boundary()` 未被调用而完全不产生 `confidence_boundary` 类记录；`label_audit.py` 的争议提示分支会静默跳过（`get_regulation_meta` 查表失败被容错吞掉，不报错但也不提示）；`score_relevance()` 若缺少 `regulation_meta` 参数，`node_reflect.py` 对应调用点会因关键字参数不存在而直接报错（不是运行时静默降级）。

---

## 九、已知边界（供后续维护者参考）

1. **`is_forced_retain` 触发条件依赖独立记录现场，非 `should_audit()` 统一判定**：见4.3节，`forced_retain_fallback` 这一触发条件不经过 `should_audit()` 的采样判断（强制保留本身已经是100%值得记录的信号），直接调用 `record_relevance_audit()`。第五节的触发条件表因此分成了三组（记录现场①②③），不是单一 `should_audit()` 函数能完整覆盖的，阅读代码时需注意这一处例外。

2. **`llm_audit.py` 内的阈值常量副本可能与 `node_validate.py` 实际值不同步**：见第五节末尾说明，这是刻意接受的架构代价（规避循环导入），需要人工维护同步，没有自动化保护机制。

3. **同一条item可能同时触发多个记录现场，产生多条独立记录，不做去重合并**：比如一条item既符合 `identity_signal_conflict`（记录现场①），加权后 `confidence` 又恰好落在边界（记录现场②），会各自独立写一条记录。这是有意设计（详见4.3节），不去重合并的理由是：合并会丢失"这条item身兼多种风险信号"这一信息本身对标注者也是有价值的线索。`label_audit.py` 的分组展示（见6.2节）缓解了标注体验上的冗余感，但没有改变底层"一条item可能对应多条记录"这个事实。

4. **标注一致性未做结构化约束**：当前 `label_audit.py` 的"不同意"理由是自由文本，未来若从单人标注扩展为多人协作，不同人的判断标准可能不一致，会导致 `llm_judgment_accuracy_pct` 失真。届时需要考虑改为结构化的分歧原因分类（如从预设选项里选，而非自由文本），当前版本因为是单人使用场景，未做此设计。

5. **`eval/labeled_cases.jsonl` 存在"标注时机代表性"的风险**：如果标注恰好集中在某一类问题多发的时间段，`llm_judgment_accuracy_pct` 可能不能代表长期真实水平（与测试/指标体系中fixture代表性风险是同一类问题）。建议标注工作分散在多次不同批次的运行之后进行，不要只标一次就停止更新。

6. **未与回归测试的fixture机制打通**：`eval/labeled_cases.jsonl` 目前不复用回归测试侧的 fixture 机制，两者数据结构和用途都不同，暂不考虑合并；若未来需要"用标注数据反向生成确定性回归case"，需要单独评估设计。

7. **`derived_trigger_agreement_pct` 暂无配套回归测试**：`tests/test_llm_judgment_quality.py` 目前只对 `llm_judgment_accuracy_pct`（真实LLM判分准确率）设了基线回归检查，`derived_trigger_agreement_pct`（confidence边界/强制保留兜底的一致率）没有对应的 `BASELINE_*` 常量和测试方法。原因是这个指标背后混合了两种不同性质的问题（阈值设计是否合理 / 兜底策略是否合理），是否值得像判分准确率一样设单一基线、还是应该按 `trigger_reason` 拆得更细，目前没有定论，等积累足够标注数据后再评估。如果后续需要，做法是在 `TestLLMJudgmentQuality` 类里新增一个测试方法，复用 `eval_llm_judgment()` 已经返回的 `derived_trigger_agreement_pct` 字段，参照 `test_judgment_accuracy_above_baseline()` 的双重跳过保护模式（先按 `llm_call_labeled` 判样本量，再判 `BASELINE_ACCURACY` 是否为 `None`）实现。

8. **`label_audit.py` 分组展示暂不支持按条件过滤（如只看跨轮次分组）**：当前分组只做"展示层归拢"，会把所有待标注记录悉数展示，标注量大、分组数多时可能需要逐组翻阅。是否要加"只看跨轮次分组"的过滤参数，取决于实际标注体验，等积累几批真实标注数据后再决定是否值得实现，当前不是已确认的设计承诺。

9. **`is_anchor_source=True` 的条目不再产生审计记录**：`node_validate.py` 的锚点短路分支会让这类条目在进入 `score_relevance()` 之前就已经跳过，不再经过记录现场①（`score_relevance()`内部）或记录现场②（`calculate_confidence()`之后），`should_audit()` 的 `identity_signal_conflict` 触发条件对它们不会命中。这是预期行为，不是审计系统故障——起因正是 IEC 62368-1 案例：该条目此前被记录，是因为它被送去做了一次"没有真实评估对象"的LLM打分（snippet是人工核实备注文字，非法规正文）。修复之后它不再产生审计记录，本身就是问题已解决的信号。若后续标注/统计时发现某条走锚点兜底的核心法规"突然从审计数据里消失"，属正常现象，不需要排查审计系统本身。

---

## 十、终端命令速查表

```bash
# 正常运行（审计自动按采样策略记录，无需额外参数）
python main.py

# 临时全量记录（debug专用）
REGPILOT_AUDIT_SAMPLE=1 python main.py

# 人工标注（按regulation_id分组展示）
python scripts/label_audit.py

# 计算LLM判分准确率 + 衍生记录一致率 + 查看分歧case
python scripts/eval_llm_judgment.py

# 判分质量回归测试（需真实LLM判分标注量≥MIN_CASES_THRESHOLD 且已设置 BASELINE_ACCURACY）
pytest tests/test_llm_judgment_quality.py -v
```