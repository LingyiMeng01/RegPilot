# RegPilot LLM决策审计 技术文档

版本：v2　日期：2026-08　范围：`src/utils/llm_audit.py`（四条记录线的全部实现）/ `scripts/label_audit.py` / `scripts/eval_llm_judgment.py` / `tests/test_llm_judgment_quality.py` / 四条线在各自业务节点（`node_validate.py`/`node_reflect.py`/`node_deep_dive.py`/`node_parse_input.py`）内的调用现场
前置依赖：`config_loader.py` 的 `get_market_slug()`/`get_category_slug()`/`get_regulation_meta()`；`main.py` 的 `run_id`/`run_id_hint` 命名体系与 `reset_call_log()`/`reset_audit_sample_state()`

**与 v1 的结构差异说明**（帮助读者理解为什么文档变了，不是变更日志，只陈述当前事实）：v1 版本标题为"判分审计"，正文以 `record_relevance_audit()` 单一记录函数、三个记录现场为主体，其余线索仅顺带提及。v2 版本覆盖当前实际存在的四条独立记录线（relevance判分 / gap诊断 / deep_dive充分性 / parse_input抽取），标题相应更名为"LLM决策审计"，正文结构从"以一条线为主体、其余简述"改写为"总览层（四线共享的设计原则）+ 四条线各自一节（各自记录函数/字段/采样策略）"。这是应代码实际演进（`llm_audit.py` 从一个 `record_relevance_audit()` 扩展到四个 `record_*_audit()` 函数）做的结构性重写，不是文字润色。

**与其他文档的边界**（本文档是四条记录线**字段格式与采样策略**的唯一权威来源；下列话题在别处已有权威定义，本文档不重复，按线索列出）：

| 记录线 | 触发现场归属 | 字段schema权威归属 |
|---|---|---|
| relevance判分 | 《过滤架构技术文档v2》§2.2（何时调用score_relevance） | 本文档（§三） |
| gap诊断 | 《过滤架构技术文档v2》§2.3（gap-driven重试编排本身） | 本文档（§四） |
| deep_dive充分性 | 《Deep Dive与决策支持架构技术文档v1》§三（sufficiency循环本身） | 本文档（§五） |
| parse_input抽取 | 《输入解析与澄清架构技术文档v1》§三/§五（抽取协议与审计线定位） | 《输入解析与澄清架构技术文档v1》§五（**非对称**，本文档只讲总览层定位与标注/统计侧如何消费，不重复字段shape，见§六说明） |

四条线共同的采样哲学、容错设计、"记录点跟着谁知道这件事走"原则，权威定义在本文档 §二，其余文档如需引用，只引用结论，不重复论证过程。

---

## 一、问题背景

回归测试（mock LLM调用，只验证下游规则处理，见《测试与指标体系v2》轨道A）和业务监控（只统计结果分布，轨道B）都刻意不回答"LLM/规则的判断本身准不准"这个问题，这是有意的架构分工。

轨道C（本文档描述的LLM决策审计）填补的正是这个空白。它起初只服务一个具体debug场景——核心法规EMC/LVD/IEC 62368-1被relevance判分误伤——把"一次性打印排查"沉淀为长期可复用的判分质量评估能力。随着系统从固定拓扑 workflow 向"有界自主"的决策支持层演进（`node_reflect` 的 gap-driven 重试、`node_deep_dive` 的 sufficiency 判断循环、`node_parse_input` 的结构化抽取），出现了三个新的"LLM在有限空间内做判断"的现场，每个现场都同样需要"判得准不准"这个问题被持续追踪，而不是只在最初那个 debug 场景里被问过一次。这正是 v1→v2 需要扩容的根本原因：**不是审计能力本身要变，而是需要审计的决策点从一个变成了四个**。

---

## 二、架构定位与四线共享的设计原则

### 2.1 轨道C在三条轨道中的位置

```
轨道A（回归测试）：这次代码改动，有没有破坏已验证过的业务规则？—— 结果必须确定可重复
轨道B（业务监控）：系统真实运行时，整体表现的统计分布是什么？—— 允许波动，关注趋势
轨道C（LLM决策审计）：LLM/规则的判断本身准不准？—— 运行时自动记录 + 事后人工标注驱动
```

三条轨道触发时机、验证目标、允许的波动性完全不同，互不依赖，完整对比见《测试与指标体系v2》§二。本文档只展开轨道C。

### 2.2 四条记录线总览

```
┌──────────────────────────────────────────────────────────────────────────┐
│  轨道 C：LLM决策审计（四条独立记录线，各自对应一个"LLM在有限空间内做判断"的现场）│
│                                                                            │
│   线①  relevance判分     score_relevance() 内部 + 主循环confidence之后       │
│         call_tag: relevance_fast / relevance_full / confidence_boundary /  │
│                    reflect_forced_retain                                   │
│         采样：should_audit() / should_audit_confidence()（唯一有采样判断的线）│
│                                                                            │
│   线②  gap诊断           reflect_item_with_gap_retry() 内部每次重试         │
│         call_tag: reflect_gap_assessment                                   │
│         采样：无条件全量                                                    │
│                                                                            │
│   线③  deep_dive充分性   _assess_sufficiency() 每次调用后                   │
│         call_tag: deep_dive_sufficiency                                    │
│         采样：无条件全量                                                    │
│                                                                            │
│   线④  parse_input抽取   node_parse_input() 每次执行后                      │
│         call_tag: parse_input_extraction                                   │
│         采样：无条件全量                                                    │
│                                                                            │
│         四线共用 record_relevance_audit() 记录格式的①②，                  │
│         独立字段结构的③④ ——见§三~§六各自说明                              │
└──────────────────────────────────────────────────────────────────────────┘
        │
        ▼
audit/*.jsonl（逐条追加，文件归属见§七——不是"四线一份文件"）
        │
        ▼
scripts/label_audit.py（人工标注CLI，四线通用，展示逻辑按call_tag二分）
        │
        ▼
eval/labeled_cases.jsonl（长期积累的标注数据集，唯一权威，入库）
        │
        ▼
scripts/eval_llm_judgment.py（三分组统计：relevance系准确率 / 非LLM衍生记录一致率 /
                              parse_input抽取准确率，三者互不混算）
        │
        ▼
tests/test_llm_judgment_quality.py（回归哨兵：仅relevance系设有基线检查，见§八）
```

### 2.3 四条线共享的设计原则

以下五条原则贯穿全部四条线，是本文档的核心论证，四节各自小节末尾只引用结论，不重复证明。

**原则一：零侵入，不改业务函数签名**。审计埋点插入在业务函数内部已有的返回分支之前，不新增/不修改任何业务函数的参数结构（`disputed_threshold_overridden` 这类确实需要透传的新参数属于业务逻辑本身的需要，不是审计诉求，见§三的边界说明）。`run_id` 一律通过环境变量 `REGPILOT_RUN_ID` 获取，不在调用链上扩散函数签名改动。

**原则二：单一权威来源**。四条线的记录字段格式唯一定义在本文档；`label_audit.py`/`eval_llm_judgment.py` 只读这份定义，不重新定义任何字段。与 `metrics_collector.py`"指标定义唯一来源"是同一条架构纪律在审计层的延伸。

**原则三：记录点跟着"谁知道这件事"走，不强行归并到一处**。四条线各自的记录现场都分布在"信息真正产生的位置"，而不是硬塞进某个统一入口。典型例子：relevance线的记录现场①（`score_relevance()` 内部）拿不到最终 `status`/`confidence`（那要等 `determine_status()` 执行完才知道），因此边界分值判断被拆成独立的记录现场②（`calculate_confidence()` 之后）；强制保留兜底的记录现场③放在 `node_reflect._handle_not_found_branch()`，因为那里才是"二次搜索确实失败了"这件事第一次被确认的地方。这条原则同样解释了为什么 deep_dive/gap/parse_input 三线不共用同一个记录函数——它们各自"知道"的信息结构完全不同（见§九"是否要合并成单一函数"的否决记录）。

**原则四：容错优先于严格**。四个 `record_*_audit()` 函数内部均包裹 try/except，任何写入异常只打印警告，不向上抛出，不拖累已经跑完的主业务流程。这与 `main.py` 里 `collect_run_metrics()` 的保护策略是同一原则。

**原则五：采样策略按线索差异化，理由收敛为同一条判据（本次v2新增的提炼）**。v1版本这条原则散落在relevance线自己的章节里，本次收拢成独立小节：

| 线索 | 采样方式 | 判据 |
|---|---|---|
| relevance判分 | `should_audit()`/`should_audit_confidence()`，含随机采样10% | 单次运行调用量大（每条检索结果都可能触发一次评分），全量记录会导致 `audit/` 目录迅速膨胀，且大部分"判对了"的case没有标注价值 |
| gap诊断 / deep_dive充分性 / parse_input抽取 | 无条件全量 | 三线共同点：**调用量天然受硬上限约束，量级小**——gap诊断每条法规最多 `MAX_REFLECT_RETRIES+1`（=3）次；deep_dive充分性每条法规最多 `MAX_DEEP_DIVE_RETRIES+1`（=3）次；parse_input每次会话最多 `MAX_CLARIFICATION_ROUNDS(3)+MAX_ATTRIBUTE_CLARIFICATION_ROUNDS(5)≈8`次。量级与relevance线的"每条检索结果"级别完全不在一个数量级上，抽样在这三线上不产生"减少标注负担"的实际收益，反而会漏掉真正该复核的那几条 |

**唯一的判据是"调用量级是否大到需要抽样"，不是"重要性高低"或"任务类型"**——四线里没有哪一条天然比另一条更"该被重视"，纯粹是工程决策：量大才需要抽样，量小直接全量记录成本可忽略。这条统一判据是v2相比v1的一处提炼，v1文档把"强制保留兜底本身已经是100%值得记录的信号"当作 `forced_retain_fallback` 单独免于采样的理由，这个说法在v1语境下成立（它当时是relevance线内部唯一一个不经过 `should_audit()` 的特例），但放进四线统一框架下看，"强制保留兜底调用量小"才是更本质的解释——`forced_retain_fallback` 只在核心法规二次搜索彻底失败时触发，量级与gap/deep_dive/parse_input三线同一数量级，选择全量记录的理由与它们完全一致，不需要单独发明一套"信号价值"叙事。

---

## 三、线①：relevance判分审计（`record_relevance_audit()`）

本节内容与v1文档§三~§七核心一致，做以下调整：剥离v1里与四线无关的措辞（如标题"判分审计"整体改为限定"relevance判分"），补充与其余三线的横向对照，其余保持v1已验证过的设计记录，不重新论证。

### 3.1 三个独立记录现场

relevance线内部又细分三个记录现场，这是四条线里**唯一**存在多现场细分的一条（其余三线各自只有一个记录现场，见§四~§六）：

| 现场 | 位置 | `trigger_reason` | 判断依据 |
|---|---|---|---|
| ① | `score_relevance()` 内部（`_maybe_audit()`） | `identity_signal_conflict` / `random_sample` / `manual_full_sample` | `should_audit()` |
| ② | `node_validate.py` 主循环，`calculate_confidence()` 之后（`_maybe_audit_boundary()`） | `boundary_score_normal_line` / `boundary_score_attention_line` | `should_audit_confidence()` |
| ③ | `node_reflect._handle_not_found_branch()` 强制保留分支 | `forced_retain_fallback` | 直接调用，不经过 `should_audit()` 系列函数 |

**为什么边界分值判断（现场②）不能塞进现场①内部**：现场①在 `score_relevance()` 内被调用时，能拿到的 `score` 只是 `relevance_score` 本身（`RELEVANCE_SCORE_MAP` 决定它只可能取0/30/60/100四个值），根本不是加权后的 `confidence`——后者是 `calculate_confidence()` 在 `score_relevance()` 返回之后才算出来的，物理上拿不到。若强行塞进 `should_audit()`，这条边界判断条件将永远不会命中（0/30/60/100没有一个落在`[70,80]`或`[45,55]`区间内），且不报错，是静默失效的死代码——这是v1版本已经修复过的一个真实bug，v2保留这条记录作为设计取舍的解释依据，不是待办。

### 3.2 记录字段

沿用v1定义，未变化：

| 字段 | 说明 |
|---|---|
| `run_id` | 与 `metrics/<run_id>.json`、`runs/<run_id>/` 共用同一命名（见§七） |
| `round` | `primary`（node_validate首轮）或 `reflect`（node_reflect二次搜索），供标注时判断同一法规跨轮次判分是否一致 |
| `call_tag` | `relevance_fast` / `relevance_full` / `confidence_boundary` / `reflect_forced_retain` |
| `trigger_reason` | 见3.1节表 |
| `regulation_id` / `name` / `source_url` / `domain` / `authority_level` | 供标注时核实来源，不需要回查 `report.md`/`run.log` |
| `snippet` | `relevance_full` 截断至500字符（与业务侧full通道prompt截断长度一致）；其余截断至300字符 |
| `llm_raw_output` | LLM原始输出（未解析前）；`confidence_boundary`/`reflect_forced_retain` 无真实LLM调用，填占位说明文本 |
| `llm_parsed_score` / `llm_parsed_desc` | 解析后的分数与描述；`confidence_boundary` 场景下这里存的是加权后的confidence，不是relevance_score，标注/统计时需注意区分 |
| `disputed_threshold_overridden` | 布尔，标记这条判分记录对应的法规是否已被数值阈值确认适用（`node_attribute_gateway` 产出）。`True`时该记录不再走disputed争议措辞的标注提示，见3.4节 |
| `timestamp` | ISO格式，兼作去重的部分依据 |

### 3.3 采样策略（`should_audit()` / `should_audit_confidence()`）

沿用v1，见§二2.3的横向表格；三种触发条件（`identity_signal_conflict`/`random_sample`/`manual_full_sample`）与两种边界触发条件（`boundary_score_normal_line`/`boundary_score_attention_line`）的判断逻辑均未变化。

### 3.4 `disputed_threshold_overridden`：本次v2需要正式收录的新字段

**背景**：`markets.yaml` 部分法规通过 `status: disputed` 标注已知的适用范围争议（如 `LVD_2014_35`）。relevance打分时，若该法规已被 `node_attribute_gateway` 的数值阈值判断确认适用（见《输入解析与澄清架构v1》§四），打分环节不再走disputed措辞的模板（`IDENTITY_CONTEXT_DISPUTED_TEMPLATE`），而是当作普通已确认法规对待——这一覆盖机制的完整定义权威在《过滤架构v2》§2.2.1，本文档只关心它在审计记录上留下的痕迹。

`node_validate.py`/`node_reflect.py` 两处调用点在算出 `is_overridden` 布尔值之后，将其透传给 `score_relevance(disputed_threshold_overridden=...)`，进而写入 `_maybe_audit()`/`_maybe_audit_boundary()` 产生的审计记录。这条标记只服务标注环节：`label_audit.py` 的 `_print_record()` 依据这个字段决定是否展示"该法规存在已知争议"的提示（见§十一2）——`disputed_threshold_overridden=True` 时，即使 `markets.yaml` 里该法规 `status=="disputed"`，也不再提示"这可能是对争议的合理低分判断"，因为这次判分实际走的是非disputed模板，继续提示争议会误导标注者。

**参数默认值**：`disputed_threshold_overridden: bool = False`，旧调用点（不了解此参数的调用方）行为不受影响。

---

## 四、线②：gap诊断审计（`record_gap_assessment_audit()`）

### 4.1 触发现场

`reflect_item_with_gap_retry()`（`node_reflect.py`）每一次 `_assess_gap()` 调用之后，无条件调用一次 `record_gap_assessment_audit()`——不经过 `should_audit()` 判断（理由见§二2.3）。这是gap-driven单步重试机制自身的一部分，重试编排逻辑本身权威在《过滤架构v2》§2.3，本文档只负责这条审计记录的字段设计。

### 4.2 记录函数是对 `record_relevance_audit()` 的字段复用包装

`record_gap_assessment_audit()` 内部**直接调用** `record_relevance_audit()`，不是独立的写入实现——这是刻意的字段复用，不是懒得写新函数：

```python
def record_gap_assessment_audit(
    *, run_id, regulation_id, name, snippet, llm_raw_output,
    gap_type, missing_entity, attempt, loop_detected,
    source_url="", domain="", authority_level="",
    run_dir=None, disputed_threshold_overridden=False,
) -> None:
    trigger_reason = "gap_assessment_loop_detected" if loop_detected else "gap_assessment_normal"
    record_relevance_audit(
        run_id=run_id,
        call_tag="reflect_gap_assessment",
        regulation_id=regulation_id,
        name=name,
        snippet=snippet,
        llm_raw_output=llm_raw_output,
        score=float(attempt),                       # ← 字段复用，语义已改变，见下表
        desc=f"{gap_type}:{missing_entity}",         # ← 字段复用，语义已改变，见下表
        trigger_reason=trigger_reason,
        round_tag="reflect",                          # 固定值，不依赖contextvar，见4.4节
        source_url=source_url, domain=domain, authority_level=authority_level,
        run_dir=run_dir,
        disputed_threshold_overridden=disputed_threshold_overridden,
    )
```

**这带来一个必须显式记录的语义漂移**：`llm_parsed_score`/`llm_parsed_desc` 这两个字段在relevance线里的含义是"解析后的相关性分数/描述"，在gap诊断线里被复用为完全不同的含义：

| 字段（jsonl里的物理列名不变） | relevance线的含义 | gap诊断线的含义 |
|---|---|---|
| `llm_parsed_score` | relevance分数（0/30/60/100）或加权confidence | 本次是第几次重试（`attempt`，从1开始） |
| `llm_parsed_desc` | "直接相关"等四档文字描述 | `"{gap_type}:{missing_entity}"`，如 `"scope_clarification:充电宝低压设备是否在适用范围内"` |

**为什么允许这种复用而不是给 `record_relevance_audit()` 加字段/或让gap诊断写自己的独立schema**：这是《过滤架构v2》"已否决的中间方案"记录里明确的取舍——四条线里relevance/gap两线共享同一个物理写入函数和jsonl文件结构，deep_dive/parse_input两线因为字段结构本质不同（没有单一分数概念）才各自独立。gap诊断本质上仍是"给一个候选打一个可比较大小的标量+一段描述"这个模式（分数换成了"第几轮"，描述换成了"缺口类型:缺口描述"），复用同一套字段结构比新增一套平行schema更经济，代价是需要在文档里显式声明这种语义漂移，避免标注者/统计脚本误读。

### 4.3 字段表（gap诊断线独有部分）

| 字段 | 说明 |
|---|---|
| `call_tag` | 固定为 `reflect_gap_assessment` |
| `trigger_reason` | `gap_assessment_normal`（正常生成新查询，继续重试）/ `gap_assessment_loop_detected`（判定为原地打转，即将转入强制保留分支） |
| `gap_type` | `authority_confirmation` / `scope_clarification` / `recency_check` 三选一（`_GAP_TYPE_QUERY_MODIFIERS` 枚举，见《过滤架构v2》§2.3） |
| `missing_entity` | 一句话描述具体缺口，不超过30字 |
| `attempt` | 第几次重试（从1开始），映射进 `llm_parsed_score` |
| `loop_detected` | 决定 `trigger_reason` 取值的布尔输入 |
| `disputed_threshold_overridden` | 同3.4节语义，透传给下游`record_relevance_audit()`——gap-driven重试产生的新候选同样需要正确应用disputed覆盖机制，否则一条已被数值阈值确认适用的法规，首轮验证不走disputed模板、二次搜索的重试轮次却意外走了disputed模板，会产生前后矛盾的评分口径 |

### 4.4 `round_tag` 固定为 `"reflect"`，不依赖 contextvar

gap-driven重试只发生在 `node_reflect.py` 的二次搜索阶段，不存在 primary 轮次的调用现场，因此显式传入 `round_tag="reflect"`，不依赖 `set_audit_round()` 设置的当前 contextvar 值——虽然此时 contextvar 也确实是 `"reflect"`，显式传入更清楚，避免未来调用点顺序调整导致隐式依赖出错。这与线①三个记录现场里 `round_tag=None` 默认读取 contextvar 的做法不同，是刻意的差异化处理，不是遗漏。

### 4.5 标注展示（label_audit.py 侧）

`_print_record()` 对 `call_tag` 不做特殊分支（gap诊断记录字段结构与relevance记录一致，只是语义不同），标注者看到的 `llm_parsed_score`/`llm_parsed_desc` 需要按§4.2表格自行按语境解读——`label_audit.py` 当前**没有**针对gap诊断记录做专属的展示提示（如"这是第N次重试，缺口类型是X"这样的友好措辞），只是原样展示 `llm_parsed_score: 1分（scope_clarification:...）`。这是本文档§十一记录的一处现状，不是理想设计，见已知边界。

---

## 五、线③：deep_dive充分性审计（`record_deep_dive_audit()`）

### 5.1 触发现场

`_assess_sufficiency()`（`node_deep_dive.py`）每次调用后，无条件调用一次 `record_deep_dive_audit()`——不经过 `should_audit()`。sufficiency判断循环本身的编排逻辑权威在《Deep Dive与决策支持架构v1》§三，本文档只负责这条审计记录的字段设计。

### 5.2 字段结构：与relevance线完全独立，不复用 `record_relevance_audit()`

**为什么不像gap诊断那样复用**：`record_deep_dive_audit()` 记的是"sufficiency判断本身"（`sufficient`/`next_query`/`reasoning` 三个字段），没有 `llm_parsed_score`/`llm_parsed_desc` 这类相关性打分特有的单一分数概念——硬套 `record_relevance_audit()` 会导致一半字段永远是占位值。这条边界与 `record_deep_dive_audit()` 不复用 `record_relevance_audit()` 是同一决策，也是原则三（"记录点跟着谁知道这件事走"）在字段层面的延伸：deep_dive判断的是"信息够不够"这个开放式二元问题+一个自由文本查询词，relevance判断的是"1/2/3/4选一"，两者字段形状本质不同，不应该被强行套进同一个schema。

```python
def record_deep_dive_audit(
    *, run_id, call_tag, regulation_id, market, iteration,
    sufficient, next_query, reasoning, trigger_reason,
    round_tag=None, run_dir=None,
) -> None:
```

与 `record_relevance_audit()` 共用**同一份 `audit/<run_id>.jsonl` 文件**（不新开文件），靠 `call_tag` 区分记录类型——与"round字段而非拆文件区分primary/reflect轮次"是同一设计选择：同一次run的审计记录集中在一处，方便人工按run_id一次性核查完整判分/判断轨迹。

### 5.3 字段表

| 字段 | 说明 |
|---|---|
| `call_tag` | 固定为 `deep_dive_sufficiency` |
| `trigger_reason` | `gap_assessment_normal`（正常判断，无论充分与否）/ `gap_assessment_loop_detected`（原地打转）/ `gap_assessment_parse_failed`（LLM异常或非法JSON）——**注意命名沿用了 `gap_assessment_*` 前缀**，见5.4节 |
| `market` / `regulation_id` / `iteration` | 定位信息：哪个市场、哪条法规、第几轮 |
| `sufficient` | `bool \| None`，`None`表示本次调用解析失败 |
| `next_query` | 下一步查询词（开放式生成，不经过枚举映射），可能为`None` |
| `reasoning` | 一句话判断依据，截断至500字符 |

### 5.4 命名沿用问题：`trigger_reason` 前缀为什么是 `gap_assessment_*` 而非 `deep_dive_*`

这是一处需要明确记录的实现细节，避免读者误以为是笔误：`_assess_sufficiency()` 产出的 `trigger_reason` 复用了与gap诊断线（§四）相同的三段式命名（`gap_assessment_normal`/`gap_assessment_loop_detected`/`gap_assessment_parse_failed`），而不是独立命名成 `deep_dive_sufficiency_normal` 之类。这是《Deep Dive与决策支持架构v1》§八已经说明过的刻意命名统一——两个节点的审计记录在人工标注时可以用同一套心智模型理解"这次判断是正常/打转/失败"，不需要为deep_dive单独学一套新术语。命名统一但记录函数/字段结构完全独立（§5.2已说明不复用relevance schema）——**命名复用与函数复用是两件独立的事，不要因为 `trigger_reason` 字符串相同就误以为两条线共用了记录逻辑**。

### 5.5 标注展示

`label_audit.py` 的 `_print_record()` 同样不对 `deep_dive_sufficiency` 做专属分支，直接走默认展示逻辑——但由于字段结构（`sufficient`/`next_query`/`reasoning`）与relevance线（`name`/`snippet`/`llm_parsed_score`）完全不同，默认展示逻辑（读取 `rec['name']`/`rec['snippet']`）会因缺字段直接 `KeyError`。这是本文档发现的一处**实际bug**，不是设计取舍，见§十一1"待修复"记录——当前状态下deep_dive线的记录实际上**无法通过 `label_audit.py` 正常标注**，这也是为什么 `eval_llm_judgment.py` 至今没有为这条线设计准确率统计分组（§六2的现状核实结论）。

---

## 六、线④：parse_input抽取审计（`record_parse_input_audit()`）——非对称边界

### 6.1 本节遵循的边界原则（问题2的确认结果）

与线②③不同，这条线的字段级设计（`trigger_reason`三态推导、`outcome`两态shape的完整定义、`parsed_summary`不统一shape的理由、为什么不复用 `record_relevance_audit()`）已经在《输入解析与澄清架构v1》§五被**完整、正确地记录过**，本文档不重复该内容，只做以下三件事：① 声明这条线在轨道C整体框架里的定位（属于"无条件全量"一类，理由见§二2.3）；② 说明 `label_audit.py`/`eval_llm_judgment.py` 如何消费这条线的记录（这是《输入解析与澄清架构v1》没有覆盖的部分，权威理应在本文档）；③ 反向指引读者去权威文档查字段细节，不誊抄。

**这是v2相比v1的一处新增边界声明，且方向与线②③相反**——线②③是"其余文档只简述，字段schema权威在本文档"，线④是"字段schema权威在其余文档，本文档只讲标注/统计侧消费方式"。这个非对称不是疏漏，是因为线④（parse_input）在字段设计定稿时，《输入解析与澄清架构》文档已经先一步把这部分讲得非常完整，重复誊抄一份只会制造"两处定义、后续谁改了另一处没同步"的维护负担，与本项目一贯"单一权威来源"原则冲突。

### 6.2 标注展示（`label_audit.py` 侧，本文档权威部分）

`_print_parse_input_record()` 是 `label_audit.py` 专为这条线新增的独立展示函数，不复用relevance线的默认展示逻辑——原因与deep_dive线本该有专属展示函数但实际没做（§5.5记录的bug）形成对比：parse_input线是**唯一**四条线里真正做了"字段结构不同就配独立展示函数"这件事的线，行为符合项目原则，deep_dive线的现状是执行不到位，不是设计不需要。

`_print_parse_input_record()` 按 `outcome` 分支展示（`resolved`展示市场/品类/属性识别结果；`needs_clarification`展示过滤前候选/缺失字段/澄清理由），标注问题从"这个判断合理吗"换成"LLM从用户这句话里抽取出的信息是否准确反映了用户的真实意图"——沿用现有"[1]同意 [2]不同意 [3]跳过"三态交互，不做成结构化多选（与项目现有"单人标注场景不做过度结构化"原则一致，见《判分审计v1》§九第4条已记录的取舍，v2继续沿用）。

**分组归属**：`regulation_id` 为空的记录里，parse_input线记录与"检索噪音条目"（relevance线里同样regulation_id为空的情况）共用同一个"每条各自成组"的分组规则（见《判分审计v1》§6.2"分组设计动机"），但展示时按组内第一条记录的 `call_tag` 区分文案标签——`"（parse_input解析记录）"` vs `"（无regulation_id，检索噪音条目）"`，避免"检索噪音条目"这个说法套在parse_input记录上造成误导。这是本文档新增记录的一处标注侧细节，v1文档写作时parse_input线尚不存在，未覆盖。

### 6.3 统计（`eval_llm_judgment.py` 侧，本文档权威部分）

`eval_llm_judgment()` 按 `call_tag == PARSE_INPUT_CALL_TAG`（`"parse_input_extraction"`）单独切出一组，产出独立的 `parse_extraction_accuracy_pct` 指标，**不与 `llm_judgment_accuracy_pct`（relevance系）或 `derived_trigger_agreement_pct`（confidence边界/强制保留兜底）混算**——这是"分组统计"这条设计原则（v1§6.3已论证）的第三次应用，理由完全一致：parse_input评估的是"抽取准不准"，与"relevance判分准不准"是完全不同维度的问题，混进同一个百分比会污染指标含义。

按 `call_tag` 而非 `trigger_reason` 分组（区别于relevance系用 `DERIVED_TRIGGER_REASONS` 这个 `trigger_reason` 集合做分组）——理由是 `trigger_reason` 的取值集合未来可能增长（比如新增第四种解析场景），按 `call_tag` 分组更稳健，不需要每次新增 `trigger_reason` 时同步维护一份枚举集合。这是eval_llm_judgment.py代码里实际采用的做法，本文档如实记录，不是本文档的设计建议。

---

## 七、四线的文件归属地图（本次v2新增，问题5的正式落地）

这是v1文档完全没有覆盖、v2必须新增的一节——v1时代只有relevance/gap两线，且两者永远运行在同一个 `main_graph` 执行流程内，共享同一个 `run_id`，读者不需要操心"哪条线的记录落在哪个文件里"这个问题。现在四线运行在不同的图/不同的执行阶段，`REGPILOT_RUN_ID` 环境变量在整个会话生命周期里被设置了不止一次，四线记录的物理归属因此产生了分裂，必须显式讲清楚。

### 7.1 单市场场景（`main()` 入口）

```
resolve_user_input(run_id_hint)
  ├─ REGPILOT_RUN_ID 临时设为 run_id_hint
  ├─ parse_graph 内部 node_parse_input() → record_parse_input_audit()
  └─ 写入 audit/<run_id_hint>.jsonl   ← 只含 parse_input_extraction 记录

（resolve_user_input 返回后）
  ├─ REGPILOT_RUN_ID 被覆盖为最终 run_id（<market_slug>_<category_slug>_<时间戳>）
  ├─ main_graph 内部 node_validate/node_reflect/node_deep_dive
  └─ 写入 audit/<run_id>.jsonl   ← 含 relevance系(①②③) + gap诊断(线②) + deep_dive(线③)
                                    三条线交织在同一份文件，靠 call_tag/round 区分
```

**产出两个文件**：`audit/<run_id_hint>.jsonl`（parse_input线，1个）+ `audit/<run_id>.jsonl`（relevance+gap+deep_dive三线，1个）。

### 7.2 多市场编排场景（`main_orchestrator()` 入口）

```
resolve_user_input(run_id_hint)   ← 同7.1，编排层同样先跑一次统一的parse_graph
  └─ audit/<run_id_hint>.jsonl   ← parse_input线，全局唯一1份，不按市场拆分
                                    （因为市场/品类本身要到这一步才能确定，
                                    parse阶段天然是"多市场共享的前置步骤"）

orchestrator_run_id = build_orchestrator_run_id(...)
Send fan-out → 每个市场分支在独立子进程内：
  ├─ sub_run_id = f"{orchestrator_run_id}__{market_code}"
  ├─ REGPILOT_RUN_ID 设为 sub_run_id（market_branch_worker.run_single_market()）
  ├─ 该市场分支内的 node_validate/node_reflect/node_deep_dive
  └─ 写入 audit/<orchestrator_run_id>__<market_code>.jsonl
       ← 该市场分支的 relevance+gap+deep_dive 三线交织在同一份文件
       ← 市场之间物理隔离，与《编排层架构技术文档》记录的
          "进程级隔离保护sys.stdout/审计采样计数器互不污染"是同一机制的自然延伸，
          不是审计系统单独设计的隔离
```

**产出 1 + N 个文件**（N=市场分支数）：`audit/<run_id_hint>.jsonl`（parse_input线，全局唯一）+ 每个市场各一份 `audit/<orchestrator_run_id>__<market_code>.jsonl`（relevance+gap+deep_dive三线）。

### 7.3 关键结论（供 `label_audit.py`/`eval_llm_judgment.py` 使用者理解现状）

`label_audit.py` 用 `AUDIT_DIR.glob("*.jsonl")` **扫描整个 `audit/` 目录**，不区分文件来源——这意味着一次多市场会话产生的 `1+N` 个文件全部会被同一次 `label_audit.py` 运行扫到、混在一起按 `regulation_id` 分组展示（parse_input线因为 `regulation_id` 恒为 `None`，各自单独成组，不会与relevance系记录混进同一组）。这个"扫描整个目录、不按run_id/市场过滤"的行为是**有意的**——标注是跨run累积的行为，不需要限定在某一次运行范围内，见《判分审计v1》§6.2"去重依据"设计（`(run_id, regulation_id, call_tag, timestamp)` 四元组本身已经隐含了跨文件去重的能力，不需要额外的文件级过滤）。

---

## 八、`tests/test_llm_judgment_quality.py`：回归哨兵现状（如实记录，非理想化描述）

**四条独立线现已均配备基线回归测试方法**：`TestLLMJudgmentQuality.test_judgment_accuracy_above_baseline()`（relevance系）/ `TestGapAssessmentJudgmentQuality.test_gap_assessment_agreement_above_baseline()` / `TestDeepDiveJudgmentQuality.test_deep_dive_agreement_above_baseline()` / `TestParseExtractionQuality.test_parse_extraction_accuracy_above_baseline()`，分别验证各自的准确率/一致率不低于对应的 `BASELINE_*` 常量。另有 `TestAuditLineClassificationCoverage::test_no_unclassified_records()`——不是准确率门禁，是结构性哨兵，断言 `unclassified_labeled==0`，只要有任意标注数据即执行，不受下方"双重跳过保护"约束。

**双重跳过保护**：四条线的准确率门禁测试均遵循同一套模式——各自的标注量（`llm_call_labeled`/`gap_assessment_labeled`/`deep_dive_labeled`/`parse_extraction_labeled`）低于 `MIN_CASES_THRESHOLD`（默认10）时跳过；对应 `BASELINE_*` 未设置（`None`）时也跳过。当前四个 `BASELINE_*` 常量均为 `None`（代码里的 `TODO` 占位），意味着即使标注量达标，四条测试目前也都会因为基线未设定而跳过——**这四条测试实际上均从未真正执行过断言**，处于"框架已就绪、等待首次真实标注数据"的状态。

---

## 九、附录：已否决的中间方案（决策记录，避免后续迭代重复踩坑）

1. **方案A（已否决）：给四条线各自实现独立的写入函数，不做任何字段复用**。否决理由：relevance/gap两线的记录问题本质同构（"给一个候选打一个可比较大小的量+一段描述"），完全独立实现会产生四套平行的写入/双写/容错逻辑，其中至少三套是彼此的重复代码。当前方案（gap线包装复用relevance线，deep_dive/parse_input因结构本质不同才独立）是复用可行处、不可行处不勉强复用的折中，见§四2完整论证。

2. **方案B（已否决）：给deep_dive/parse_input线也套用 `should_audit()` 的采样判断，与relevance线统一采样策略**。否决理由：三线调用量天然受硬上限约束、量级远小于relevance线（每条检索结果都可能触发一次的量级），全量记录成本可忽略，抽样反而会漏掉真正该复核的记录，见§二2.3"唯一判据"论证。

3. **方案C（已否决）：合并四条线的记录函数为一个统一的 `record_llm_decision_audit()` 通用函数，靠 `decision_type` 参数区分**。否决理由：这正是原则三（"记录点跟着谁知道这件事走"）要否决的做法——四条线知道的信息结构本质不同（relevance知道分数+描述，gap知道诊断类型+重试轮次，deep_dive知道充分性布尔值+开放查询词，parse_input知道多字段联合抽取结果），强行统一成一个函数签名，要么牺牲类型清晰度（所有字段都变成可选，大量字段常年是`None`占位），要么被迫塞进一个巨大的 `**kwargs`，两者都违反"记录点跟着谁知道这件事走"这条原则在函数设计层面的推论。

---

## 十、架构边界（防止后续迭代破坏现有设计）

- **不要**把relevance线的三个记录现场合并成一个——现场①②③各自拿到的信息在不同的代码执行时刻才产生，合并会导致某些字段在合并后的单一现场里永远拿不到（详见3.1节及`should_audit_confidence()`独立于`should_audit()`存在的理由）。
- **不要**给gap/deep_dive/parse_input三线加装 `should_audit()` 式的采样判断——三线调用量级不支持"需要抽样"这个前提，见§二2.3、§九方案B。
- **不要**把gap诊断线的 `record_gap_assessment_audit()` 拆成独立字段结构、脱离 `record_relevance_audit()` 的复用——字段复用是刻意的经济决策，见§四2；但也**不要**反过来把deep_dive/parse_input线强行套进 `record_relevance_audit()` 的字段结构——那两线的信息结构本质不同，硬套会产生大量占位字段，见§五2、§九方案C。
- **不要**把 `llm_audit.py` 内的阈值常量副本（`_THRESHOLD_NORMAL`/`_THRESHOLD_ATTENTION`）与 `node_validate.py` 反向import同步——这是刻意接受的架构代价（规避循环导入），需要人工维护同步。
- **不要**假设四条线写入同一份 `audit/<run_id>.jsonl` 文件——parse_input线独立成文件，且多市场场景下relevance/gap/deep_dive三线也是按市场分支各自独立成文件，见§七完整地图。
- **不要**在不确认 `label_audit.py`/`eval_llm_judgment.py` 实际实现的前提下假设某条线"应该已经有"标注/统计支持——本文档§十一记录了deep_dive线标注侧的实际缺口，这是本轮核实代码后才发现的现状，不是文档编写前可以凭经验推测的。

---

## 十一、已知边界（供后续维护者参考，本次v2新核实/新记录内容）

1. **【已修复】`label_audit.py` 已新增 `_print_deep_dive_record()` 专属展示函数**：`_print_record()` 现在按 `call_tag=="deep_dive_sufficiency"` 分发到该函数，不再走会因缺字段崩溃的默认分支。修复方式与 `_print_parse_input_record()` 的既有模式一致——字段结构不同的审计线各自配一个专属展示函数，不强行复用为relevance系设计的默认分支。deep_dive线记录现在可以正常进入标注流程。

2. **gap诊断线的标注展示未做专属优化**：与deep_dive线不同，gap诊断线不会崩溃（因为字段复用了relevance线的schema），但展示的 `llm_parsed_score: 1分（scope_clarification:...）` 这类文案对标注者不够直观（"1分"实际是"第1次重试"，容易被误读成真实分数），见4.5节。是否需要补一个专属展示函数，取决于实际标注体验，当前不是已确认的设计承诺。

3. **【已修复】分组依据已从 `trigger_reason` 改为 `call_tag`**：`eval_llm_judgment.py` 现按 `RELEVANCE_LLM_CALL_TAGS`/`DERIVED_CALL_TAGS`/`GAP_ASSESSMENT_CALL_TAG`/`DEEP_DIVE_CALL_TAG`/`PARSE_INPUT_CALL_TAG` 五组穷尽分类，`reflect_gap_assessment`/`deep_dive_sufficiency` 不再被误并入 `llm_judgment_accuracy_pct`，各自独立产出 `gap_assessment_agreement_pct`/`deep_dive_agreement_pct`。新增 `unclassified_labeled` 兜底统计——任何不落入已知五组的 call_tag 会被单独计数，`main()` 打印警告，防止未来新增第五条审计线时再次静默漏分组。`test_llm_judgment_quality.py` 已补齐三条新基线回归测试（`TestGapAssessmentJudgmentQuality`/`TestDeepDiveJudgmentQuality`/`TestParseExtractionQuality`）及一条结构性哨兵测试（`TestAuditLineClassificationCoverage::test_no_unclassified_records`，断言 `unclassified_labeled==0`，不受 BASELINE/MIN_CASES_THRESHOLD 约束），三条新线的基线常量当前均为 `None` 占位，等待首次真实标注数据积累后设定，见§八。

4. **`BASELINE_ACCURACY` 尚未设定，relevance系回归测试实际从未真正执行过断言**：见§八，当前处于"框架就绪、等待首次真实标注数据"状态。

5. **标注一致性未做结构化约束**：当前单人标注场景下，"不同意"理由是自由文本，未来若扩展为多人协作，不同人的判断标准可能不一致，会导致准确率类指标失真。届时需要考虑改为结构化的分歧原因分类。

6. **`eval/labeled_cases.jsonl` 存在"标注时机代表性"风险**：如果标注恰好集中在某一类问题多发的时间段，各准确率指标可能不能代表长期真实水平，建议标注工作分散在多次不同批次的运行之后进行。

7. **`llm_audit.py` 内的阈值常量副本可能与 `node_validate.py` 实际值不同步**：刻意接受的架构代价，需要人工维护同步，没有自动化保护机制（v1已记录，v2状态未变）。

8. **同一条item可能同时触发多个记录现场（relevance线内部），不做去重合并**：v1已记录的设计取舍，v2状态未变，见3.1节。

9. **`is_anchor_source=True` 的条目不产生relevance线审计记录**：v1已记录，v2状态未变——`node_validate.py` 的锚点短路分支让这类条目在进入 `score_relevance()` 之前就已经跳过。

---

## 十二、run_id 统一命名（沿用v1，补充多市场场景说明）

`audit/*.jsonl`、`metrics/*.json`、`runs/*/` 三处产出共用同一套 `run_id` 命名体系：

- 单市场：`<market_slug>_<category_slug>_<时间戳>`（如 `eu_portablepowerbank_20260708_143012`）
- 多市场编排层每个市场分支：`<orchestrator_run_id>__<market_code>`（如 `multi_portablepowerbank_20260810_170000__EU`）
- parse阶段临时ID：`_build_parse_run_id_hint()` 生成的时间戳+短随机后缀，与上述两类run_id完全独立，生命周期只服务parse阶段本身

`market_slug`/`category_slug` 通过 `config_loader.get_market_slug()`/`get_category_slug()` 派生，唯一权威映射表分别是 `MARKET_NAME_MAP`/`NAME_ZH_TO_CANONICAL`，不新增第二份市场/品类映射。

`round`（primary/reflect）是独立于 `run_id` 命名体系之外的概念——同一个文件内部靠 `round` 字段而非拆文件区分轮次，不因为轮次不同就拆成不同文件（那样会破坏"一次运行一份归属清晰的文件"的设计，且不利于按 `regulation_id` 跨轮次对照）。

---

## 十三、当前架构依赖的字段/函数清单

1. **`src/utils/llm_audit.py`**：`should_audit()` / `should_audit_confidence()` / `record_relevance_audit()` / `record_gap_assessment_audit()` / `record_deep_dive_audit()` / `record_parse_input_audit()` / `set_audit_round()` / `get_audit_round()` / `reset_audit_sample_state()` 均已实现。
2. **`src/nodes/node_validate.py`**：`score_relevance()` 支持 `regulation_meta`/`disputed_threshold_overridden` 参数；`_maybe_audit()`/`_maybe_audit_boundary()` 分别对接记录现场①②；主循环开头调用 `set_audit_round("primary")`。
3. **`src/nodes/node_reflect.py`**：`_handle_not_found_branch()` 调用记录现场③；`reflect_item_with_gap_retry()`/`_assess_gap()` 驱动gap诊断线；主函数开头调用 `set_audit_round("reflect")`。
4. **`src/nodes/node_deep_dive.py`**：`_assess_sufficiency()` 驱动deep_dive充分性线；主函数开头调用 `set_audit_round("deep_dive")`。
5. **`src/nodes/node_parse_input.py`**：两处调用点（成功分支/需澄清分支）共用 `record_parse_input_audit()`，用 `outcome` 字段区分。
6. **`src/config_loader.py`**：`get_regulation_meta()`（供 `label_audit.py` 查询disputed状态）、`get_market_slug()`/`get_category_slug()`。
7. **`scripts/label_audit.py`**：`_print_record()`（relevance/gap线共用默认分支）/ `_print_parse_input_record()`（parse_input线专属）/ `_print_deep_dive_record()`（deep_dive线专属，已修复此前的 `KeyError`，见§十一1）/ `_extract_market_code()`（从run_id反推市场代码，供disputed提示查表）。
8. **`scripts/eval_llm_judgment.py`**：`RELEVANCE_LLM_CALL_TAGS`/`DERIVED_CALL_TAGS`/`GAP_ASSESSMENT_CALL_TAG`/`DEEP_DIVE_CALL_TAG`/`PARSE_INPUT_CALL_TAG` 五组按 `call_tag` 穷尽分组（已修复此前按 `trigger_reason` 分组导致gap/deep_dive线被误并入relevance系的问题，见§十一3）/ `unclassified_labeled` 兜底统计 / `eval_llm_judgment()` 五分组统计。
9. **`tests/test_llm_judgment_quality.py`**：`TestLLMJudgmentQuality`/`TestGapAssessmentJudgmentQuality`/`TestDeepDiveJudgmentQuality`/`TestParseExtractionQuality` 四个基线门禁测试类（**均处于BASELINE未设定、实际跳过状态，见§八**）/ `TestAuditLineClassificationCoverage`（结构性哨兵，不受BASELINE约束）。
10. **`markets.yaml`**：部分法规条目（如 `LVD_2014_35`）标注 `status: disputed` 及 `notes`，供disputed提示查表。

若上述任一项缺失：记录现场②会因 `_maybe_audit_boundary()` 未被调用而完全不产生 `confidence_boundary` 类记录；四条线中任一条的 `record_*_audit()` 若从 `llm_audit.py` 缺失，对应业务节点会因函数不存在而直接报错（不是运行时静默降级）；`label_audit.py`/`eval_llm_judgment.py` 若不了解某条线的 `call_tag`，该线记录会被误归入错误的统计分组（见§十一3已发现的真实案例）或标注阶段直接崩溃（见§十一1已发现的真实案例）。

---

## 十四、终端命令速查表

```bash
# 正常运行（relevance线自动按采样策略记录；gap/deep_dive/parse_input三线自动全量记录）
python main.py
python main.py  # 或 main_orchestrator() 多市场入口，见 main.py 底部注释切换

# relevance线临时全量记录（debug专用）
REGPILOT_AUDIT_SAMPLE=1 python main.py

# 人工标注（扫描整个audit/目录，四线记录一并展示，按regulation_id分组；
# deep_dive线记录已修复，见§十一1）
python scripts/label_audit.py

# 计算五组独立准确率/一致率（relevance系 / 非LLM衍生记录一致率 / gap诊断 /
# deep_dive充分性 / parse_input抽取；分组依据已改为call_tag，见§十一3）
python scripts/eval_llm_judgment.py

# 判分质量回归测试（四条线均已配备基线检查，但BASELINE_*尚未设定，
# 当前实际跳过，不产生真实断言，见§八）
pytest tests/test_llm_judgment_quality.py -v
```