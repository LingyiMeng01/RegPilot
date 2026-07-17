# RegPilot 合规情报报告（结构示例·节选）

> 以下为沙特阿拉伯市场充电宝品类的一次真实运行结果节选。为控制篇幅，**每个小节只保留1-2条代表性条目**，但保留报告的完整结构与全部标注类型，用于展示 RegPilot 输出的信息密度与风险透明度。完整报告需本地运行 `python main.py` 后在 `runs/<run_id>/report.md` 查看；该目录为运行时产出，不纳入版本库（见 `.gitignore`）。

---

## 第一部分：概览

| 项目 | 内容 |
|------|------|
| 目标市场 | 沙特阿拉伯 |
| 产品类别 | 充电宝 |
| 正文法规条目数 | 17 条 |
| 数据质量 | ✅ 正常 0 条 / ⚠️ 建议核实 17 条 |
| 语言问题（官方来源非英文，需核实翻译） | 是，共 6 条 |
| 核心法规强制保留（来源可信度低） | 是，共 6 条，见下方 🔴 标记，请勿直接采信 |
| 人工核实锚点确认（非实时检索） | 是，共 3 条，见下方 📌 标记 |
| 分数封顶（语言壁垒/解析失败，展示分非加权公式真实产出） | 是，共 1 条，见下方 ⏫ 标记 |

*（完整概览表共14项标注，涵盖来源可靠性、解析失败、身份保护降级、近似标题聚类合并等维度，此处仅节选最具代表性的几项）*

---

## 第二部分：法规清单

### ⚠️ 建议核实条目

> 以下条目来源可信，但存在时效或相关性风险，建议通过官方渠道确认后使用。

### 安全认证
#### [PDF] Technical Regulation of Electrical Batteries
- **发布机构**：SASO（沙特标准、计量和质量组织）
- **可信度**：⚠️ 建议核实（74.00）
- **原文链接**：[https://saso.gov.sa/en/Laws-And-Regulations/Technical_regulations/Documents/TR-Electric-Batteries.pdf](https://saso.gov.sa/en/Laws-And-Regulations/Technical_regulations/Documents/TR-Electric-Batteries.pdf)
- 🌐 **语言提示**：原文为 `ar` 语言，建议通过认证机构或当地代理确认

#### IEC 62133-2:2017 — Secondary cells and batteries containing alkaline or other non-acid electrolytes — Part 2: Lithium systems
- **发布机构**：IEC（国际电工委员会）
- **可信度**：⚠️ 建议核实（85.00）
- **原文链接**：[https://webstore.iec.ch/publication/32662](https://webstore.iec.ch/publication/32662)
- 📌 **来源标注**：本条目为系统维护的人工核实锚点（非本次实时检索结果），已定期人工复核有效性，可信度高，但仍建议核对官网是否有更新版本

*（同小节还包含"有害物质""运输底层""标签标识"等分类，及 ⏰ 时效提示、⏫ 分数封顶提示等标注类型，完整版共11条）*

### 🔴 未找到可靠来源（核心法规强制保留占位）

> 以下条目为出口该品类的必检法规，系统检索及二次搜索均未找到可信来源，按预设清单强制保留原始检索结果以提醒用户不要漏检。**这类条目的来源本身可信度低，不代表已完成合规确认，请务必自行前往官方渠道核实。**

#### SASO Technical Regulation for Electric Batteries
- **发布机构**：⚠️ 未检索到官方来源
- **可信度**：⚠️ 建议核实（N/A，核心法规强制保留，请人工核实）
- 🚫 **系统提示**：本条为规划节点认定的核心法规，但检索与补全阶段在限定的官方域名范围内均未返回任何可索引结果，**当前没有可展示的原文链接**，请直接通过官方渠道人工查找确认
- 🔴 **系统提示（强制保留占位）**：规划节点认定的核心法规，检索与补全阶段官方域名限定下均未返回任何结果，无可用来源候选，**请勿直接采信当前来源，务必自行前往官方渠道核实**

*（该分组完整版共6条，均为核心法规检索0结果或候选可信度不足的占位情形）*

---

## 第三部分：补全说明

### 处理过程漏斗

| 处理阶段 | 数量 |
|------|------|
| 验证后待补全条目（expired+attention） | 42 条 |
| 已替换（二次搜索找到更优来源，升级为normal） | 0 条 |
| 已补充候选但仍建议核实（confidence不足以升级） | 9 条 |
| 跳过（C级来源/确认无关，未做二次搜索） | 23 条 |
| 未找到替代-已移除 | 3 条 |
| 未找到替代-强制保留占位（核心法规） | 6 条 |
| 检索全程0结果占位补全（新增，非去除） | 5 条 |
| 最终条目数 | 17 条 |

*（完整漏斗表共13个阶段，逐阶段对应 `node_reflect` 处理流程，详见《Reporting统计体系技术文档》）*

### 明细

**已补充候选来源，但仍建议核实**（confidence不足以判定正常，共 9 条）：
- Technical Regulation of Electrical Batteries（原状态：attention，二次搜索后：attention）→ [PDF] Technical Regulation of Electrical Batteries　[https://saso.gov.sa/en/Laws-And-Regulations/Technical_regulations/Documents/TR-Electric-Batteries.pdf](https://saso.gov.sa/en/Laws-And-Regulations/Technical_regulations/Documents/TR-Electric-Batteries.pdf)

*（其余8条格式相同，完整版展示原状态→二次搜索后状态的完整映射）*

**未找到替代**（已从报告中移除，共 3 条）：
- The Gulf Mark (G Mark) for Low Voltage Electrical Products And Appliances

*（其余2条略）*

**🔴 未找到可靠来源，强制保留占位**（核心法规，共 6 条）：
- SASO Technical Regulation for Electric Batteries（检索全程0结果，不代表来源可信，请人工核实）

*（其余5条略，与第二部分🔴分组条目一一对应）*

**跳过补全**（C级来源，已过滤，共 23 条）：
- Power Bank UN38.3 Certification: Mandatory Pass for Global Export & Testing Guide

*（其余22条略，均为非官方博客/第三方测评类页面，被相关性判定过滤）*

---

## 第四部分：行动建议

**[行动项]**：检索0结果的SASO电池技术法规、IECEE证书及G-Mark需优先自查官方来源。（注：涉及法规系统检索全程未获得任何来源，请务必优先通过官方渠道人工查证）

**[行动项]**：必检标准EN 62133-2:2017来源可信度低，请自行通过IEC官网核实有效性。（注：涉及条目来源可信度低，系统按白名单强制保留占位，请务必人工核实，不可直接采信）

*（完整版共4条行动建议，由 `node_report` 基于强制保留/0结果/时效风险等信号自动生成）*

---

## 免责声明

本报告由 RegPilot AI 合规情报系统自动生成，数据来源为公开官方网站的实时检索结果。

- 所有法规信息均标注原文链接，建议以官方渠道发布的最新版本为准
- ⚠️ 标注的条目存在来源时效或相关性风险，建议通过认证机构或法律顾问进一步核实
- 本报告不构成法律意见，不对因使用本报告内容产生的任何损失承担责任

*Powered by RegPilot — AI Regulatory Intelligence Agent*
