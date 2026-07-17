# RegPilot 测试与指标体系 技术文档

版本：v1
范围：仅测试基础设施与指标采集体系（轨道A/B）的设计逻辑，不涉及过滤架构本身
      （见《RegPilot_过滤架构_技术文档》），也不涉及判分审计（轨道C，见
      《RegPilot_判分审计_技术文档_v1》）
涉及文件：`record_fixture.py` / `test_regression.py` / `test_node_parse_input.py` /
          `metrics_collector.py` / `aggregate_metrics.py` / `validate_config.py`
依赖的架构现状：`node_validate.py` 已实现 `expired_reason` 分类、`_build_identity_context()`
身份确认上下文、`score_relevance()` fast/full双档路由；`node_reflect.py` 已将
`report_truncated` 写回 State；去重相关函数（`dedupe_by_identity()`及其辅助函数）已独立于
`src/utils/dedupe.py`，不再位于 `node_identify.py`。详见第七节。

---

## 一、问题背景

此前验证方式是"人工跑一次 + 读日志"，存在两个独立问题：

1. **无法量化系统整体表现**：核心法规覆盖率、噪音过滤准确率等关键指标，只能靠肉眼扫
   `run.log` 摘数字，无法沉淀成可对比的历史数据。
2. **无法确认代码改动是否破坏已知逻辑**：每次调整权重/阈值/规则后，只能重新跑一次
   真实流程、肉眼对比 `report.md` 前后差异，效率低且容易漏看回归问题。

这两个问题的根源相同：**系统的不确定性来源（网络检索结果、LLM打分）没有被隔离**，
导致"测试系统逻辑对不对"和"观察系统实际表现"这两件事被混在了同一种验证方式里。

设计目标：把这两件事拆成两套独立机制——前者是确定性的回归测试，后者是可积累的指标采集，两者互不依赖。

---

## 二、架构总览：两条独立轨道

```
┌─────────────────────────────────────────────────────────────────┐
│  轨道 A：回归测试（Regression Testing）                            │
│  回答："这次代码改动，有没有破坏已经验证过的业务规则？"                │
│  要求：结果必须确定、可重复                                          │
│                                                                   │
│   record_fixture.py（一次性录制）                                  │
│         │                                                        │
│         ▼                                                        │
│   tests/fixtures/*.json（冻结的输入）                              │
│         │                                                        │
│         ▼                                                        │
│   test_regression.py（每次改代码后反复运行，秒级出结果）              │
│         │  ├─ mock LLM 返回值，消除语义评分的非确定性                │
│         │  └─ 断言业务规则输出，而非具体分数                         │
└─────────────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────────┐
│  轨道 B：业务监控（Runtime Metrics）                                │
│  回答："系统真实运行时，整体表现的统计分布是什么？"                     │
│  要求：允许波动，关注趋势而非单次数值                                 │
│                                                                   │
│   metrics_collector.py（每次真实运行后自动调用，零侵入）              │
│         │                                                        │
│         ▼                                                        │
│   metrics/*.json（逐次积累）                                       │
│         │                                                        │
│         ▼                                                        │
│   aggregate_metrics.py（定期运行，输出均值/标准差/范围）              │
└─────────────────────────────────────────────────────────────────┘
```

**两条轨道互不依赖，触发时机完全不同**：轨道A是开发时行为（改代码→跑测试），轨道B是运行时行为（用系统→攒数据→定期汇总）。不要把两者当作同一条流水线的前后步骤执行。

判分审计（轨道C）是与本文档描述的两条轨道平行的第三条独立机制，回答的是"LLM的判断本身准不准"这一问题，不属于本文档范围，详见《RegPilot_判分审计_技术文档_v1》。

---

## 三、两条轨道的协作关系（迭代时的标准流程）

```
1. 提出代码改动（如调整权重/新增硬规则）
2. 先跑 TestHardRuleInvariants 相关测试（秒级），确认纯函数逻辑符合预期
3. 跑完整 test_regression.py，确认端到端业务规则未被破坏
4. 合并改动
5. 正常使用系统（业务运行），metrics_collector 自动积累数据
6. 定期（如每周/每次迭代后）跑 aggregate_metrics.py，观察指标趋势是否符合预期
7. 若观察到异常趋势（如覆盖率下降），回到步骤1排查
```

---

## 四、核心设计原则：三层隔离

不测"这次分数和上次一模一样"（LLM 有天然浮动，这么测永远不稳），而测"给定固定输入 + 固定LLM响应，业务规则判定的结果是否符合预期"——锁定决策结果，不锁定中间分数。这是 agent 系统测试的标准思路，类似 HTTP 录制回放里的 VCR 模式。

| 层 | 不确定性来源 | 隔离方式 | 落地文件 |
|---|---|---|---|
| 1 | Tavily 检索结果本身会变（内容、排序都可能变化） | 录制成静态 JSON fixture，测试只读固定文件，不再触发真实检索 | `scripts/record_fixture.py` |
| 2 | LLM 打分非确定性（即使同样输入也会有采样浮动） | monkeypatch 固定返回值，把 LLM 调用替换为确定性的假实现 | `tests/test_regression.py` 内 `mock_llm_always_relevant` |
| 3 | 业务规则本身（`determine_status()` 等纯函数逻辑） | 这才是真正要测的东西，不做任何隔离 | `tests/test_regression.py` 各测试类 |

补充一类不属于上述三层、但同样值得纳入回归测试的场景：**某些分支本来就不应该触碰不确定性来源**（如锚点条目跳过LLM打分、内容质量校验决定是否采用某段抓取文本）。这类测试锁的不是"隔离不确定性之后规则判得对不对"，而是"不确定性来源本该被绕开的地方，是否真的被绕开了"——具体见 6.2 节 `TestAnchorSourceBypassesLLM` / `TestPageChromeDetection` 两组测试。

`node_parse_input`（输入解析节点，独立 `parse_graph`，见《RegPilot_初版架构及项目描述》相关说明）不适用于上述"三层隔离"框架——它不依赖 Tavily 检索结果，唯一的不确定性来源是 `ask_regpilot` 的返回值本身，因此不需要 fixture（对应第一层），直接 monkeypatch 掉 LLM 返回值即可覆盖全部业务分支。测试独立成 `tests/test_node_parse_input.py`，不并入 `test_regression.py`，详见 6.5 节。

另有一类测试（`TestConfigIntegrity`，见 6.2 节末）比 `node_parse_input` 更进一步——它完全不涉及任何不确定性来源（无网络、无LLM、无fixture），是纯粹的静态配置校验，性质上更接近传统单元测试而非"agent系统测试"，因此不属于三层隔离框架讨论的范畴，只是恰好也维护在 `test_regression.py` 里（原因见 6.2 节说明）。

---

## 五、关键设计原则

- **测试锁定结果，不锁定中间过程**：LLM 分数天然浮动，测试只应该断言业务规则判定的最终结果是否正确。
- **三层隔离，每层各司其职**：网络不确定性、LLM不确定性、业务规则本身，三者用不同机制隔离，不要混在一起测。
- **该走LLM的地方要真走，不该走的地方要真不走**：三层隔离解决的是"LLM打分本身不稳定"，但还有一类回归风险是"某类条目本不该触发LLM调用，却被误触发了"（或反过来）——比如人工核实过的锚点条目，语义相关性判断对它没有意义，若被误接回评分流程，不是"判分不准"，而是拿一段与法规内容无关的元信息去问LLM，得到的结论天然不可信。这类不变量用"断言调用次数/断言未被调用"来锁，而不是断言返回值。
- **路由/分档类逻辑要断言"走了哪条路径"，不能只断言最终分数**：如果两条路径最终产出同一套量表（如 fast/full 通道都输出1/2/3/4），只测分数无法发现"走错了通道"这类回归——必须直接断言被调用的 model/call_tag 等路由痕迹。
- **指标定义单一权威来源**：`metrics_collector.py` 是指标口径的唯一实现，其余脚本只读不重算。
- **指标定义应被真实数据反哺，而非先验设计**：先上线采集能力，再讨论要不要加新指标；空想的指标定义常常在真实数据面前发现无区分度。

---

## 六、文件职责与实现

### 6.1 `record_fixture.py`（轨道A · 一次性录制）

**职责**：真实执行 `node_input → node_plan → node_retrieve → node_identify`，把这一段的输出（不确定性最大的部分：网络检索结果）原样存成静态 JSON。

**为什么止步于 `node_identify`，不包含 `node_validate`**：`node_validate` 及之后的节点会调用 LLM 做语义评分，这部分的不确定性由 `test_regression.py` 的 mock 机制单独处理，不应该被录进 fixture——否则 fixture 里会混入"这次录制时 LLM 恰好怎么打分"这种同样不稳定的信息，使 fixture 本身失去"固定输入"的意义。三层隔离必须在各自的边界内完成，不能把第二层的不确定性泄漏进第一层的产物里。

**产出**：`tests/fixtures/<market>_<category>.json`，包含：
- `regulation_list`：规划节点产出的核心法规清单（含 `id` 字段）
- `identified_regulations`：已完成身份识别的检索结果
- `identify_log` / `plan_metadata` / `regulation_category_map`：下游节点依赖的配套数据

文件命名用市场代码+品类英文 canonical 名拼装（如 `eu_powerbank.json`），不用用户原始中文输入——市场/品类的显示名（中文）和文件系统标识（ASCII canonical）是两件事，不应该共用同一个字符串，这样才能保证文件名稳定可预测，不随输入的中英文形式变化。

**何时需要重新录制**：

| 场景 | 是否需要重录 |
|---|---|
| 调整 `node_validate.py` 权重/阈值/硬规则 | 否 |
| 调整 `node_reflect.py` 补全逻辑 | 否 |
| 新增一个市场/品类 | 是（需为新组合单独录制） |
| `RawRegulationItem` / `regulation_list` 结构变更（新增/删除字段） | 是（全部fixture需重录） |
| Tavily API 返回格式变化、检索关键词策略调整 | 是 |

**`tests/fixtures/*.json` 是数据资产，不是代码**，建议纳入版本控制（git），原因：
- 团队协作时，其他人无需自己的 Tavily/LLM 凭证即可跑通回归测试；
- fixture 本身的变化历史（比如某次因检索关键词调整重录）具有可追溯价值。

### 6.2 `test_regression.py`（轨道A · 反复运行）

**职责**：读取 fixture，mock 掉 LLM 调用，验证业务规则的判定结果，不测中间分数，只测几类"业务不变量"是否成立：

- **`TestHardRuleInvariants`**：直接测试 `determine_status()` / `infer_expired_reason()` 纯函数，不依赖 fixture、不依赖 mock。这是成本最低、最应该优先扩展的部分——每新增一条硬规则，应同步在这里加一条测试；同时有一条 `test_infer_expired_reason_matches_determine_status`，专门锁住"打标签的逻辑"和"判定状态的逻辑"两份独立维护的代码不会走偏。
- **`TestCoreRegulationCoverage`**：依赖 fixture + LLM mock，验证核心法规覆盖率是否100%（规划清单里的法规，最终是否都拿到了 normal/attention 状态，或者至少有强制保留占位说明）；强制保留条目是否都有 `retain_reason`，不能是静默兜底；`test_forced_retain_has_explicit_reason` 同时锁定"`forced_retain` 条目 `status` 恒为 `attention`"这条设计不变量（见《RegPilot_Reporting统计体系_技术文档》§4.1/§5.4，`categorize_active_regulations()` 四组互斥优先级分组成立的前提）——此前只能靠通读代码确认，未被测试兜底，2026-07补上。
- **`TestIdentityContextTemplate`**：对应 `node_validate._build_identity_context()`（配套 EMC/WEEE/LVD relevance误判修复），纯函数测试，不依赖fixture、不依赖LLM mock。覆盖三种情况：`regulation_meta=None` 时渲染为空字符串（向后兼容核心保证）；非disputed法规（如EMC/WEEE）渲染出确定性陈述"适用性已经确认过了"；`status=="disputed"`（如LVD_2014_35）渲染出争议警示"存在已知争议"+"谨慎判断"、且不得出现"适用性已经确认过了"这类误导性确定陈述。另有一条测试确认两套模板渲染结果确实不同，防止未来被误合并简化。
- **`TestIdentityBucketInvariants`**：对应 `src/utils/dedupe._identity_bucket_key()` / `dedupe_by_identity()`，验证"同一 `regulation_id`、不同 `source_category` 的候选各自独立保留，不会被去重逻辑二选一"——这是 REACH 双锚点（条例本体 + SVHC动态清单）场景能正常工作的前提。同时反向验证同一 `source_category`（含None）的候选仍正常去重，以及 IEC/UN 原有的 official/standard_interpretation 双轨去重行为不受影响，防止"按 `source_category` 实际值分桶"这次改动意外放松了原有去重逻辑。
- **`TestTitleSimilarityCalibration`**：`src/utils/dedupe._is_near_duplicate_title()` 的阈值校准测试，样本全部取自沙特充电宝case的真实 `run.log` 标题（不是虚构文本）。正例（同页面标题截断变体）与负例（同域名但确实是不同法规/不同品类的SASO标准）各至少一组，`test_threshold_gap_between_positive_and_negative_samples` 额外锁定"正例相似度明显高于负例、阈值卡在两者之间"这条设计原则本身，而不只测最终布尔结果——防止未来有人调低阈值时，只看到断言失败却不知道是阈值本身被误改还是判定逻辑坏了。样本量小，嵌入 `test_regression.py` 更符合单文件维护的偏好，未单独开校准脚本文件。
- **`TestDominantScriptDetection`**：对应 `src/utils/dedupe._dominant_script()`，验证拉丁/阿拉伯语/中日韩三类代表性样本能被正确识别，以及跨文字系统的一对标题会被 `_is_near_duplicate_title()` 正确跳过字符串相似度判断（而不是勉强算出一个天然偏低、看似"确实不相似"的分数）。
- **`TestStructuralDuplicateSignal`**：对应 `src/utils/dedupe._structural_duplicate_signal()`——文字系统不同时的兜底判定，只测"同批次检索+同检索日期"这个联合条件的三种组合（都命中/仅其一命中）。
- **`TestCompletenessRankTieBreak`**：对应 `src/utils/dedupe._completeness_rank()` / `_better_candidate()`，锁定"内容更完整"的显式排序优先级（`source_url`有无 → `snippet`长度 → ...），以及 `score_field` 不同时完整度不参与比较（分数仍是第一判据，不会被tie-break规则意外覆盖）。
- **`TestTitleDedupeMergeEndToEnd`**：`dedupe_by_identity()` 端到端验证——同域名近似标题正确聚类为1条且 `merge_audit_log` 记录判定依据；跨域名即使标题完全相同也不合并（硬性前提）；`node_reflect._log_title_dedup_merges()` 正确把聚类结果转成 `action="title_dedup_merged"` 的 `reflect_log` 条目，且 `kept` 字段为 `None`（不是 `False`——`kept=None` 表示"这不是一次相关性判定"，`kept=False` 表示"判定为不相关"，两者语义不同；`categorize_reflect_log()` / `node_report.py` 所有读取 `kept` 字段处均同时限定 `action=="not_found"`，不会读取本类记录，故不影响任何现有统计口径）。
- **`TestReflectLogAndSummaryStatsForTitleDedup`**：验证 `title_dedup_merged` 类记录正确接入 `categorize_reflect_log()` / `build_report_summary_stats()` 这两个唯一权威统计口径，不会被只认 `action=="not_found"` 的既有分组逻辑误吞或漏统计；同时验证 `confidence_capped_count` 正确排除了 `identity_protected=True` 的条目，避免与身份保护那一行概览数字重复计数。
- **`TestFunnelConsistency`**（2026-07新增）：端到端验证漏斗表（`reflect_funnel`）、`build_report_summary_stats()`、`supplemented_regulations` 三处消费点在同一次真实运行里数字确实一致，而不只是代码结构上共享同一个 `categorize_reflect_log()` 调用（详见《RegPilot_Reporting统计体系_技术文档》§6.1）。此前的"漏斗表与正文对不上"这类回归（问题5/6/7）只能靠人工读 `report.md` 发现，这组测试补上了对应的自动化断言：`test_funnel_final_count_matches_supplemented_regulations` 锁定"最终条目数"步数与实际列表长度一致；`test_funnel_replaced_count_matches_summary_stats` 锁定漏斗表"已替换"步数与概览统计 `replaced_count` 一致，但这条测试依赖的 `mock_llm_always_relevant` 会让二次搜索恒返回空结果，"已替换"计数在该 fixture 下永远是 0，两处相等是平凡成立；`test_funnel_and_summary_consistent_when_replacement_actually_occurs` 补上了非平凡场景——不依赖 fixture 文件，手工构造一条 `status="attention"` 的条目 + 脚本化返回"更优候选"的 Tavily client，并 monkeypatch `determine_status`/`get_authority_level`/`ask_regpilot` 工程化地把 `replaced_count` 锁定为确定的非零值（1），验证两处数字在这种更有说服力的场景下依然一致。
- **`TestReportIntegrity`**：报告截断回归哨兵，验证 `finish_reason == "stop"` 时 `report_truncated` 确实被设为 `False`，防止之前修复过的截断 bug 再次出现。
- **`TestAnchorSourceBypassesLLM`**：锁定 `node_validate.py` 里的锚点短路分支：`is_anchor_source=True` 的条目不会触发任何 `ask_regpilot` 调用——这类条目的 `snippet` 是人工核实备注文字而非法规正文，语义相关性判断对它没有意义，误接回评分流程会产生看似"LLM判断"、实则毫无依据的结论。测试只断言"调用次数为0"和 `score_detail` 里对应字段被标记为 `rule_skip`，不断言具体分值，避免以后调整分值时误伤这条测试；同时锁定"锚点条目 `status` 恒为 `attention`"这条设计不变量（2026-07补上，理由同上）。
- **`TestPageChromeDetection`**：对应 `node_reflect.py` 的 `_looks_like_page_chrome()`。分两头测：已知的页面骨架特征（导航菜单、cookie弹窗、Markdown图片语法）要被正确识别为"不像正文"；真实法规正文不能被误判为垃圾内容而被无谓丢弃。同时有一条端到端测试，验证 `reflect_one_item()` 在 `raw_content` 被判定为页面骨架、`content` 摘要相对干净时，最终确实使用了 `content` 而非 `raw_content` 作为 snippet。
- **`TestScoreRelevanceFastFullRouting`**：对应 `node_validate.score_relevance()` 的 fast/full 双档路由（触发判据：`title_prefilter_passed=False` 且 `regulation_id` 为空时走 fast 通道 `deepseek-v4-flash`，其余三种组合一律走 full 通道 `deepseek-v4-pro`，用于在粗筛未过滤且身份未确认时降低成本）。四种组合穷尽覆盖，直接断言 `_ask_llm_choice` 收到的 `model`/`call_tag` 参数，而非只看最终分数——两个通道共用同一套1/2/3/4量表，只测分数无法发现"走错了通道"这类回归。另覆盖 fast 通道解析失败后升级到 full 通道重新评估的路径，以及 fast+full 两通道均解析失败时返回 `parse_failed` 状态与30分兜底值（非真实评估结果，不应被下游误认）的路径。
- **`TestFastTierNeverBypassesVeto`**：验证 fast 通道不构成 `determine_status()` 之外的隐性否决点——fast通道只在 `regulation_id` 为空时触发，而"relevance=0时降级attention而非expired"的身份保护只在 `regulation_id` 非空时生效，两个条件互斥，因此 fast 通道判定 relevance=0 时必然落到"无身份保护"的分支，与 full 通道在同等身份状态下行为一致。锁定这个互斥关系，防止未来往 fast 通道加身份相关逻辑时无意破坏这个假设。
- **`TestConfigIntegrity`**（2026-07新增）：唯一一组不依赖fixture/mock/LLM的测试，纯静态校验 `config/markets.yaml` 的跨字段依赖完整性（`id`缺失/`disputed`缺`notes`/`purchasable_standard`缺`catalog_query`/`PRODUCT_KEYWORDS`键名未在`CATEGORY_REGISTRY`注册，以及复用`config_loader.get_known_url_anchors()`已有的`known_url_anchors`冲突检测）。校验逻辑本身维护在独立脚本 `scripts/validate_config.py`（可单独运行，见6.6节），这里只是 `import` 后调用同一个函数断言空列表——**校验规则只有一份实现，`test_regression.py` 不重复维护判断逻辑**，只负责"确保改配置的人不会忘记跑校验"。这组测试运行速度是毫秒级，属于本文件里最快的一组。

**LLM mock 的设计原则**：不追求"和真实LLM打分完全一致"，而是固定返回一个可预测的档位（如"1 - 直接相关"），让测试聚焦在**不依赖LLM的硬规则分支**上。如果某条测试需要验证"LLM判无关时触发硬熔断"这类依赖特定LLM返回值的路径，在该测试函数内部单独覆盖 mock 返回值，不影响其他测试用的默认 mock。`TestAnchorSourceBypassesLLM` 是这一原则的反向应用：不是"固定LLM返回什么"，而是断言"LLM根本没被调用"。

设计取舍：`infer_expired_reason()` 故意不合并进 `determine_status()`，而是复制一份规则顺序单独判断——这是为了不让 `determine_status()` 本身被"给个原因字符串"这种无关逻辑污染，代价是两份逻辑要分开维护，用上面提到的一致性测试锁住这个代价。

**运行方式**：
```bash
pytest tests/test_regression.py -v
```

### 6.3 `metrics_collector.py`（轨道B · 自动采集）

**职责**：从一次真实运行的最终 `RegPilotState` 中提取结构化指标，写入 `metrics/<run_id>.json`。只读 State，不修改 State，对现有节点零侵入。

**设计原则**：只做"从 State 提取数字"，不做统计口径的最终解释权威。比如"核心法规覆盖率"具体怎么算，是这一个文件的实现细节；如果口径需要调整，只改这一个文件，不用碰任何节点代码。这是"YAML唯一数据源"同一条架构原则在指标层的延伸：指标定义唯一来源=这个文件，其余脚本只读不重算。

**接入方式**：在 `main.py` 或 `graph.py` 中，`node_report` 执行完毕后调用一次：
```python
from src.utils.metrics_collector import collect_run_metrics
final_state = graph.invoke(initial_state)
collect_run_metrics(final_state)
```

一次调用写两个位置：
- `metrics/<run_id>.json`：固定位置，是跨run做统计分析的唯一权威数据源，不受 `main.py` 目录结构变化影响；
- 可选 `<run_dir>/metrics.json`：与同一次运行的 report.md/run.log 放在一起，方便排查某一次具体运行问题时按 run_id 一次性找齐，这是同一份数据的两个视图，不是两份独立统计口径，不会出现两处数字对不上的情况。

**核心指标定义**（唯一权威定义在本文件内，不在其他地方重复实现）：

| 指标 | 定义 | 用途 |
|---|---|---|
| `core_regulation_coverage_pct` | 规划清单法规中，最终状态为 normal/attention 的占比 | 面试/portfolio headline 指标之一，取代"身份识别命中率"作为对外可讲的核心质量数字 |
| `noise_filter_breakdown` | expired 条目按触发的硬规则（`expired_reason`）分类统计 | 面试/portfolio headline 指标之二（"噪音过滤准确率"的数据支撑） |
| `identity_match_rate_pct` | 拥有 `regulation_id` 的条目占比 | 继续追踪，但明确不作为对外 headline 指标 |
| `forced_retain_count` | `is_forced_retain=True` 的条目数 | 系统健康度信号：越高说明检索质量越差，理想值应趋近0 |
| `report_truncated` | 报告生成是否发生截断 | 产品级bug回归哨兵，不再需要肉眼扫report.md |

### 6.4 `aggregate_metrics.py`（轨道B · 定期汇总）

**职责**：读取 `metrics/*.json`，输出均值、标准差、范围。设计动机：单次运行的数字没有意义，因为不知道它是稳定值还是噪声。这个脚本要回答的问题不是"数字是多少"，而是"数字稳不稳"——把波动幅度本身变成可见的量。

支持按 `run_id` 前缀过滤，方便只看某个市场+品类组合的历史趋势，而不是所有运行混在一起看均值（不同市场/品类的核心法规数量、覆盖率基线本身就不该混算）。

**运行方式**：
```bash
python scripts/aggregate_metrics.py                        # 汇总全部历史记录
python scripts/aggregate_metrics.py --prefix eu_powerbank   # 按 run_id 前缀过滤
```

**输出解读**：标准差大不代表系统有问题——`identity_match_rate_pct` 预期本身就会随检索结果措辞变化而波动；但 `core_regulation_coverage_pct` 如果标准差偏大，说明核心法规兜底机制可能存在不稳定因素，需要排查。

### 6.5 `test_node_parse_input.py`（轨道A · 独立于三层隔离框架）

**职责**：验证 `node_parse_input` 把用户自由文本解析为标准市场/品类的路由逻辑是否正确，覆盖的是"LLM结构化输出之后的后处理判定分支"，不测LLM本身抽取准不准（那属于轨道C判分审计的范畴，且当前判分审计只覆盖法规相关性打分，未来若要评估输入解析准确率，应作为轨道C的新场景独立扩展，不在本文件范围）。

**为什么不复用 `mock_llm_always_relevant` 夹具**：那个夹具是为 `node_validate`/`node_reflect` 的语义评分场景设计的，固定返回一个"1"这种单值分类结果；`node_parse_input` 需要的 mock 是一整个结构化JSON对象（`market_code`/`category_canonical`/`multiple_markets_detected`等多字段组合），两者的 mock 形状完全不同，复用会让夹具签名变得笨重，因此为本文件单独写了 `_mock_response()` / `_mock_failure()` 两个局部辅助函数。

**覆盖的分支**：

| 测试类 | 验证内容 |
|---|---|
| `TestSuccessfulParse` | 单市场单品类正常命中候选集，正确写入标准中文名 |
| `TestMultipleValueDetection` | 检测到多市场/多品类时正确中断（当前系统不支持多值） |
| `TestHallucinationGuard` | LLM 返回候选集外的值（幻觉）被后处理过滤为未识别，不会被当作合法结果直接写入 State——这是防止"LLM在闭集选择任务里仍然编造答案"这类失败模式流入下游节点的关键防线 |
| `TestOutOfScopeVsSuggestion` | 区分"明确不支持的地区/品类"（如实告知支持清单）与"表达方式没对上但大概率有对应候选"（给出确认式建议）两种不同性质的失败，措辞不应混用 |
| `TestLLMFailureFallback` | LLM调用异常、返回非法JSON 两类情况均兜底为通用澄清文案，不静默假设一个默认市场/品类 |
| `TestPartialSuccess` | 市场命中、品类未命中时，`parse_missing_fields` 只应包含品类，不能误报市场也缺失（防止"一刀切"式的错误归因） |

**Mock 目标说明**：`node_parse_input.py` 直接 `from src.llm_client import ask_regpilot`，与 `node_validate`/`node_reflect` 复用同一命名空间的情况不同，但 `src/nodes/__init__.py` 同样存在"包属性被重新绑定为函数引用"的问题（见第十节），因此本文件依然用 `importlib.import_module("src.nodes.node_parse_input")` 取真实子模块，与 `test_regression.py` 保持一致的写法。

**运行方式**：
```bash
pytest tests/test_node_parse_input.py -v
```

### 6.6 `scripts/validate_config.py`（配置完整性校验 · 独立于三层隔离框架）

**职责**：静态校验 `config/markets.yaml` 的跨字段依赖完整性，覆盖4类容易被忽略的配置疏漏（详见 `SCHEMA_REFERENCE.md` 第4节对照表）：

1. `regulations[]` / `universal_requirements[]` 条目缺失 `id` → `search_query`→`regulation_id` 映射链路静默失效
2. `status: disputed` 但缺少 `notes` 说明 → `node_validate` 双模板分支无话可展示
3. `document_type: purchasable_standard` 但缺少 `catalog_query` → 轨道A双轨检索不会触发
4. `PRODUCT_KEYWORDS` 的 key 未在 `CATEGORY_REGISTRY` 注册 → 静默退化为子串匹配兜底（提醒性质，非错误）

另外复用 `config_loader.get_known_url_anchors()` 已有的 `known_url_anchors` 跨market重复定义校验（该函数内部已有显式 `ValueError`，本脚本不重复实现，只是捕获后统一转成同样的"issues列表"格式）。

**为什么独立成脚本而非只写在测试里**：这是一个**开发期工具**，定位与 `record_fixture.py` 一致——需要能在改动 `markets.yaml` 后立刻单独运行、快速拿到反馈，不需要跑完整测试套件；同时它也需要能被接入CI，独立的退出码（0/1）语义比"藏在某个pytest用例里"更适合脚本化调用。`唯一权威实现`原则要求判断逻辑只写一份——`test_regression.py::TestConfigIntegrity`（见6.2节）只是 `import` 这个脚本的核心函数 `validate_markets_config()` 后断言，不重新实现任何一条检查规则。

**运行方式**：
```bash
python scripts/validate_config.py        # 或 python -m scripts.validate_config
```
退出码：0=通过，1=发现问题（问题清单打印到stdout，可直接接入CI）。

**不接入节点运行时**：与本文档轨道A/B的其余工具一致，只在开发期/CI期生效，不在 `main.py`/`graph.py` 的实际pipeline执行路径中被调用——保持"markets.yaml 读取失败要softly兜底"这条运行时架构原则不变，配置问题的发现应该在开发期完成，而不是让pipeline在运行时因为一条法规配置疏漏而中断。

### 6.7 `node_plan.py` / `node_retrieve.py` 测试覆盖（2026-07新增，轨道A）

**背景**：《RegPilot 检索与规划架构技术文档》撰写过程中静态核查确认，`node_plan.py`/`node_retrieve.py` 内部函数此前完全没有回归测试覆盖——`TestCoreRegulationCoverage` 虽然名称相关，但断言起点是已经跑过 plan/retrieve 的 fixture 结果，验证的是 validate/reflect 阶段行为，不触及 plan/retrieve 本身的逻辑正确性。本节记录补齐后的测试类。

**新增数据源：`tests/fixtures/markets_test.yaml`**——与 `record_fixture.py` 录制的检索结果 fixture（数据来自真实网络检索）性质不同，这是一份**手写的最小化市场配置**，只包含2个虚构市场（`TESTMARKET_A`/`TESTMARKET_B`）和一批专门设计用来触发特定判断分支的法规条目（如"有编号无缩写词"/"两条法规共享同一缩写词"/"专项词已被seed覆盖"等边界场景）。测试内部通过 `monkeypatch.setattr(config_loader, "CONFIG_PATH", TEST_YAML_PATH)` 切换数据源。

**为什么不直接用生产 `markets.yaml`**：这组测试要断言的是"给定特定边界场景，业务规则判断是否正确"，如果直接用生产配置，断言会绑定当前10个市场的具体法规数据；生产配置未来变化（新增法规、改写 `search_query`）可能悄悄改变测试实际覆盖的场景，而不是被测规则本身发生了变化——这与 `record_fixture.py` 产出的 fixture 需要"隔离网络不确定性"是同一种"三层隔离"哲学的延伸，只是这次隔离的对象是"生产配置数据本身的可变性"。

**新增测试类**：

| 测试类 | 覆盖目标 |
|---|---|
| `TestRegulationQueryCoverage` | `get_regulation_query_coverage()` / `_is_covered_by_seed()`：编号优先于缩写词的判定规则、同市场内共享token排除、seed覆盖判定的编号/缩写词两条路径 |
| `TestKeywordRegulationMap` | `node_plan._build_keyword_regulation_map()`：只覆盖专项搜索词、seed通用词不入表、已被seed覆盖的法规不生成映射 |
| `TestNodePlanLLMSwitch` | `node_plan()` 的 `ENABLE_PLAN_LLM_ANALYSIS` 开关：关闭时不调用 `ask_regpilot`、开启且LLM返回合法JSON时正确重排序、开启但LLM返回非法JSON时降级为yaml原始清单 |
| `TestTitleCleaning` | `node_retrieve.clean_title()` / `parse_celex()`：四种标题噪音情况+CELEX编号解析，纯函数测试 |
| `TestTitlePrefilter` | `node_retrieve.check_title_prefilter()`：命中/未命中/空关键词表兜底/大小写不敏感 |
| `TestPurchasableStandardConfig` | `get_purchasable_standard_ids()` / `get_catalog_query_map()` / `get_known_url_anchors()`：跨市场+市场专属双源合并、`_NON_MARKET_TOP_LEVEL_KEYS` 排除逻辑生效 |
| `TestSourceTagEligibility` | `node_retrieve.search_one_keyword()` 内部标签资格校验：官方域名打标路径、B级付费标准解读打标路径、未命中不打标、C级降级收回已有标签 |
| `TestDualTrackRetrieval` | `node_retrieve()` 端到端：跨市场标准与市场专属法规的双轨检索结构对称性（锚点命中跳过检索、无锚点走catalog_query窄查询、轨道A与轨道B在同一关键词下都会被调用） |

**新增测试替身：`_ScriptedTavilyClient`**——与 `mock_llm_always_relevant` 夹具内定义的 `_FakeTavilyClient`（固定返回空结果，服务 `node_reflect` 场景）不同，这是一个按 `query` 字符串路由到预设响应的可配置替身，服务 `node_retrieve` 场景——因为 `TestDualTrackRetrieval` 需要验证"轨道A用catalog_query搜、轨道B用常规keyword搜、两者都真的发起了"，固定返回值的替身做不到这一点。它与 `markets_test.yaml` 配合使用：yaml里每条法规的 `search_query`/`catalog_query` 字段即为路由key，且内置 `self.calls` 记录列表，供断言"某条查询是否真的被调用过"（用于区分"锚点命中、不发起搜索"与"走了检索"两种路径）。

**一处需要留意的隔离细节**：`node_retrieve.py` 的 `AUTHORITY_LEVEL_MAP` 是模块导入时执行的模块级语句（`AUTHORITY_LEVEL_MAP = _config_loader.get_authority_level_map()`），不是函数内部按需读取——这意味着仅 `monkeypatch` `config_loader.CONFIG_PATH` 不会让 `AUTHORITY_LEVEL_MAP` 跟着切换到测试yaml的数据。`TestSourceTagEligibility`/`TestDualTrackRetrieval` 里涉及权威等级判定的用例，额外用 `monkeypatch.setattr(node_retrieve_mod, "AUTHORITY_LEVEL_MAP", {...})` 显式覆盖为与测试yaml对齐的最小版本，避免生产数据泄漏进断言。

**运行方式**：
```bash
pytest tests/test_regression.py::TestRegulationQueryCoverage -v
pytest tests/test_regression.py::TestDualTrackRetrieval -v
```

---

## 七、当前架构依赖的字段/函数清单

本文档描述的测试/指标体系依赖以下代码结构已经存在：

1. **`node_validate.py`**：`determine_status()` 支持 `infer_expired_reason()` 推断，`score_detail` 中写入 `expired_reason` 字段（C级过滤分支为 `"c_level_source"`）；`_build_identity_context()` 按 `regulation_meta.status` 是否为 `"disputed"` 分模板渲染；`score_relevance()` 支持 fast/full 双档路由。
2. **`node_report.py`**：`generate_action_suggestions()` 返回 `tuple[str, bool]`（含是否截断），`node_report()` 写入 `state["report_truncated"]`；`RegPilotState` 含该字段。
3. **`node_parse_input.py` / `state.py`**：`RegPilotState` 含 `raw_user_input` / `needs_clarification` / `clarification_reasons` / `parse_missing_fields` 四个字段；`config_loader.py` 含 `get_llm_market_candidates()` / `get_llm_category_candidates()` / `get_regulation_meta()`。
4. **去重逻辑独立模块化**：`dedupe_by_identity()` 及其辅助函数（`_identity_bucket_key` / `_is_near_duplicate_title` / `_dominant_script` / `_structural_duplicate_signal` / `_completeness_rank` / `_better_candidate`）位于 `src/utils/dedupe.py`，唯一调用方是 `node_reflect.py`；`node_identify.py` 不再拥有这组函数。
5. **`markets.yaml`**：部分法规条目（如 `LVD_2014_35`）标注 `status: disputed`，供 `get_regulation_meta()` 读取传递给 `_build_identity_context()`。
6. **`scripts/validate_config.py`**：依赖 `config_loader.CONFIG_PATH` / `CATEGORY_REGISTRY` / `get_known_url_anchors()` 三者存在；`test_regression.py::TestConfigIntegrity` 依赖该脚本可被 `from scripts.validate_config import validate_markets_config` 正常导入（`scripts/` 需有 `__init__.py`，否则包导入失败）。
7. **`node_plan.py`**：`ENABLE_PLAN_LLM_ANALYSIS` 模块级开关存在且可被 `monkeypatch` 覆盖；`_build_row_key_map()` / `_build_keyword_regulation_map()` 两个内部函数签名不变。
8. **`node_retrieve.py`**：`AUTHORITY_LEVEL_MAP` 为模块级变量（非函数内部惰性计算）；`search_one_keyword()` 保留 `is_purchasable_standard` / `product_keywords` 参数；`get_tavily_client()` 可被 `monkeypatch` 替换为测试替身。
9. **`config_loader.py`**：`_NON_MARKET_TOP_LEVEL_KEYS` 模块级常量存在；`get_purchasable_standard_ids()` / `get_catalog_query_map()` / `get_known_url_anchors()` 均遍历 `CROSS_MARKET` 与各市场 `regulations[]`/`universal_requirements[]`（双源合并，非只读 `CROSS_MARKET`）。
10. **`tests/fixtures/markets_test.yaml`**：`node_plan`/`node_retrieve` 相关新增测试类（6.7节）的唯一数据源，字段结构需与生产 `markets.yaml` 保持同构（同样的市场/法规/`CROSS_MARKET`顶层结构），否则 `config_loader` 系列函数在测试yaml上的行为可能与生产环境不一致而失去测试意义。

若上述任一项缺失：`metrics_collector.py` 中 `noise_filter_breakdown` 会将全部 expired 条目归为 `"untagged"`，`report_truncated` 恒为 `None`；`test_node_parse_input.py` 全部用例会在 import 阶段直接报错（`ModuleNotFoundError`/`AttributeError`），不是运行时静默跳过；引用 `src.utils.dedupe` 的测试类会因模块不存在而在 import 阶段报错；`test_regression.py::TestConfigIntegrity` 会因 `from scripts.validate_config import validate_markets_config` 失败而在 import 阶段报错，导致整个 `test_regression.py` 无法收集（collection error），而非单个用例失败——这也是为什么该 import 语句被放在文件顶部导入区而非测试函数内部，让依赖缺失第一时间可见。`markets_test.yaml` 缺失或字段结构与生产yaml不同构时，6.7节新增的测试类会因 `config_loader` 系列函数读取不到预期字段而在断言阶段失败（不是import阶段），报错信息会指向具体的 `KeyError`/断言不等，而非无法收集。

---

## 八、终端命令速查表

```bash
# 1. 录制一组市场×品类的检索 fixture
python scripts/record_fixture.py --market EU --category 充电宝 --out-name eu_powerbank

# 2. 跑全部回归测试（详细模式）
pytest tests/ -v

# 只跑某个测试类
pytest tests/test_regression.py::TestHardRuleInvariants -v
pytest tests/test_regression.py::TestAnchorSourceBypassesLLM -v
pytest tests/test_regression.py::TestPageChromeDetection -v
pytest tests/test_regression.py::TestScoreRelevanceFastFullRouting -v
pytest tests/test_regression.py::TestConfigIntegrity -v

# 只跑输入解析节点的测试（不依赖fixture，独立运行）
pytest tests/test_node_parse_input.py -v

# 只跑检索与规划节点的测试（依赖 tests/fixtures/markets_test.yaml，不依赖真实网络/LLM）
pytest tests/test_regression.py::TestRegulationQueryCoverage -v
pytest tests/test_regression.py::TestKeywordRegulationMap -v
pytest tests/test_regression.py::TestNodePlanLLMSwitch -v
pytest tests/test_regression.py::TestTitleCleaning -v
pytest tests/test_regression.py::TestTitlePrefilter -v
pytest tests/test_regression.py::TestPurchasableStandardConfig -v
pytest tests/test_regression.py::TestSourceTagEligibility -v
pytest tests/test_regression.py::TestDualTrackRetrieval -v

# 只跑 Reporting 统计相关测试（对应《RegPilot_Reporting统计体系_技术文档》）
pytest tests/test_regression.py::TestReflectLogAndSummaryStatsForTitleDedup -v
pytest tests/test_regression.py::TestFunnelConsistency -v
pytest tests/test_regression.py::TestReportIntegrity -v

# 单独跑配置完整性校验（不经过pytest，开发期快速自查/CI）
python scripts/validate_config.py

# 3. 接入 collect_run_metrics() 后，跑一次完整pipeline产生 metrics/*.json
python main.py

# 4. 汇总所有已产生的指标
python scripts/aggregate_metrics.py

# 只看某个前缀（如某市场+品类组合）的汇总
python scripts/aggregate_metrics.py --prefix eu_powerbank
```

---

## 九、已知边界与待办事项

1. **待积累数据**：`aggregate_metrics.py` 累计运行足够次数后，观察 `identity_match_rate_pct` 的真实波动范围，判断当前掌握的数字是否具有代表性。
2. **fixture 覆盖不足**：仅有 EU 市场的 fixture，需补充至少一组非EU市场（如日本/美国），验证 `core_regulation_coverage_pct` 在跨市场场景下是否依然稳定在100%附近。
3. **LLM语义评分准确性的独立评估机制（轨道C）已实现，当前局限**（详见《RegPilot_判分审计_技术文档_v1》）：
   - `eval/labeled_cases.jsonl` 尚未积累到 `MIN_CASES_THRESHOLD`（10条）以上，`tests/test_llm_judgment_quality.py` 会自动跳过；
   - `BASELINE_ACCURACY` 尚未设定，需首次积累够数据、人工核对分歧case合理后再手动填入；
   - 当前为单人标注，标注一致性未做结构化约束。
4. **fixture 的代表性依赖录制时机**：如果录制时 Tavily 恰好返回了一批不典型的结果，fixture 会固化这种不典型性。建议同一市场/品类保留 2-3 份不同时间点录制的 fixture，而非只依赖一份。
5. **完全确定性复现尚未实现**：当前 mock 只覆盖了 LLM 分类调用与二次检索客户端，若需要"每次运行数字完全一致"，需要进一步 mock `ask_regpilot` 的全部调用点并固定返回值，本版本未做到这一步。
6. **`TestPageChromeDetection` 的关键词表非通用**：`_looks_like_page_chrome()` 目前只覆盖 EUR-Lex 页面实测到的骨架特征（cookie弹窗、功能菜单、Markdown图片语法），命中新的页面结构（其他官方来源域名、其他语言的页面骨架文案）需要补充关键词，测试本身不会自动发现"漏检了一种新的垃圾内容形态"，仍依赖后续实测案例反哺。
7. **`authority_level=="C"` 分支的判定逻辑目前分散在 `node_validate.py` 与 `node_reflect.py` 的多处调用点**，尚未统一收拢，属已知的、有意推迟的技术债，暂不影响当前测试覆盖的正确性。
8. **`scripts/validate_config.py` 目前只覆盖4类已知的跨字段依赖**，是从实际踩过的坑反推出来的，不是穷举式schema校验；新发现一类"配置写错但不报错"的疏漏时，应该在这个脚本里补一条检查分支，而不是假设现有4类已经覆盖全部风险。
9. **`markets_test.yaml` 需要与 `markets.yaml` 的结构同步演进**（2026-07新增）：`config_loader.py` 若未来新增顶层字段或改变 `regulations[]`/`universal_requirements[]` 的必填字段规则，`markets_test.yaml` 需要同步更新，否则 6.7节的测试类会通过（因为测试数据本身内部自洽），但无法反映生产schema的最新要求——这与 `record_fixture.py` 的 fixture 需要在字段结构变更时重录（见6.1节表格）是同一类维护成本，需要人工记得同步，暂无自动检测机制。
10. **`node_plan.py`/`node_retrieve.py` 的测试尚未纳入 `TestConfigIntegrity` 式的"改配置忘记跑校验会被日常回归拦下"机制**：6.7节新增测试类只在显式指定运行或跑全量 `pytest tests/` 时才会执行，未与 `markets.yaml` 本身的变更建立类似 `scripts/validate_config.py` 那样的强制关联，仍依赖开发者记得跑全量测试。

---

## 十、实现细节备注（供后续维护者参考）

以下内容与测试/指标体系的设计逻辑无直接关系，属于当前实现中需要留意的技术细节，记录在此避免后续维护者重复排查。

**模块导入方式**：`src/nodes/__init__.py` 里为了给 `graph.py` 提供函数级导入，写了 `from .node_validate import node_validate`——这会把 `src.nodes` 包对象上 `node_validate` 这个属性，从"子模块引用"重新绑定成"函数引用"。

因此，`import src.nodes.node_validate as node_validate` 这类写法（`import a.b.c as x` 底层走属性链 `getattr(a.b, 'c')`）会拿到函数而不是模块，导致 `node_validate.ask_regpilot`、`node_validate.determine_status` 等属性访问报 `AttributeError`。

测试文件中应改用 `importlib.import_module("src.nodes.node_validate")` 直接从 `sys.modules` 按路径取真实子模块，绕开属性链，使 `graph.py`（需要函数引用）与测试代码（需要模块引用）互不干扰。若后续新增测试文件需要以模块方式导入其他节点，应遵循同一写法。同理，`src.utils.dedupe` 独立成模块后不受此问题影响（它不在 `src/nodes/__init__.py` 的导入链上），可以直接 `import src.utils.dedupe as dedupe` 或用 `importlib.import_module`，两种写法在这里等价。

**`reflect_one_item()` 的依赖以参数传入，不是模块级函数**：与 `get_tavily_client()`（模块级函数，需要 monkeypatch 才能替换）不同，`reflect_one_item(client, item, official_sources, product_category, target_market, include_domains, regulation_list=None, is_planned=False, purchasable_ids=None)` 的 Tavily client 是显式参数传入的。针对这个函数写测试时，直接构造一个假 client 实例传参即可，不需要 monkeypatch 任何模块属性；`item` 参数类型是 `RegulationItem`（需要 `make_regulation_item()` 构造，且必须显式传 `authority`），不是 `RawRegulationItem`，与 `node_validate()` 入口吃的数据结构不同，两者不要混用同一个工厂函数构造测试数据。