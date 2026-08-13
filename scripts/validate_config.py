"""
scripts/validate_config.py

开发期配置完整性校验工具——检查 config/markets.yaml 中容易被忽略的跨字段依赖，
不在节点运行时调用，不影响 pipeline 的"读取失败要softly兜底"设计原则。

背景：这类问题的本质是可以在开发期/测试期发现的，不应该留到运行期靠人工巡查
才发现（参考 REACH 曾从最终报告静默消失的debug经历——根因是 seed 覆盖判断的
一个边界条件，但如果当初有一层"配置完整性校验"，能提前拦住的疏漏其实不止那一种）。

覆盖的检查（对应 SCHEMA_REFERENCE.md 第4节"跨字段依赖"表）：
    1. regulation/universal_requirement 条目缺失 id
       → search_query→regulation_id 映射链路会静默失效，不报错但身份标签体系整体失效
    2. status=disputed 但缺少 notes 说明
       → node_validate 评分双模板分支需要 notes 里的存疑原因，报告里才有话可展示
    3. document_type=purchasable_standard 但缺少 catalog_query
       → 轨道A双轨检索逻辑（官方目录页确认）不会被触发，退化为无限重试注定0结果的全文搜索
    4. PRODUCT_KEYWORDS 的 key 未在 CATEGORY_REGISTRY 注册
       → 不是错误，但会静默退化为子串包含匹配兜底，值得提醒对齐
    5. applies_when 引用的属性必须在 PRODUCT_ATTRIBUTE_SCHEMA 中注册
       → 拼写保护，硬错误
    6. CATEGORY_DEFAULT_ATTRIBUTES 的属性名/枚举值合法性
    7. disputed_threshold.attribute 必须已注册且 type=numeric（2026-08新增）
       → 否则 node_attribute_gateway 的三态判断无法读到正确的数值属性
    8. disputed_threshold.boundaries 长度必须等于 segments 长度减1（2026-08新增）
       → 长度不匹配会导致区间遍历越界或漏判某个分段

已有校验、本脚本不重复实现：
    known_url_anchors 在 CROSS_MARKET 和某市场 regulations 中重复定义同一 id
    → config_loader.get_known_url_anchors() 内部已有显式 ValueError，
      本脚本直接调用该函数并捕获异常，复用既有校验，不新写第二套判断逻辑。

用法（在项目根目录下执行，两种方式等价）：
    python scripts/validate_config.py
    python -m scripts.validate_config
    退出码：0 = 通过，1 = 发现问题（问题列表打印到 stdout，可直接接入CI）

新增市场/新增校验规则时：
    - 新增市场：本脚本自动覆盖，无需修改
    - 新增校验规则：在 validate_markets_config() 内新增一个检查分支，
      并同步更新 SCHEMA_REFERENCE.md 第4节的对照表
"""

import sys
import os
import yaml

# 保证 `python scripts/validate_config.py`（非 -m 方式，sys.path[0] 会是
# scripts/ 目录而非项目根目录）也能找到 src 包，与 `python -m scripts.validate_config`
# 行为一致，不强制约定唯一的调用方式。
_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from src.config_loader import CONFIG_PATH, CATEGORY_REGISTRY, get_known_url_anchors

# 顶层特殊key，不是市场代码，遍历market时需要跳过
_NON_MARKET_TOP_KEYS = {
    "CROSS_MARKET", "SEARCH_CONFIG", "RECENCY_MODEL_OVERRIDES", "PRODUCT_KEYWORDS",
    "PRODUCT_ATTRIBUTE_SCHEMA", "CATEGORY_DEFAULT_ATTRIBUTES",
}


def _collect_applies_when_attrs(condition) -> list[str]:
    """从 applies_when 的任意一种支持结构里，提取被引用的属性名列表。"""
    if isinstance(condition, list):
        return list(condition)
    if isinstance(condition, dict):
        if "attr" in condition:
            return [condition["attr"]]
        if "any" in condition:
            return list(condition["any"])
        if "all" in condition:
            return list(condition["all"])
    return []


def validate_markets_config() -> list[str]:
    """
    校验 markets.yaml 的跨字段依赖完整性。
    返回问题描述列表，空列表 = 通过。不抛异常（known_url_anchors 冲突除外，
    该异常来自已有的 get_known_url_anchors()，这里捕获后转成同样格式的字符串，
    保持调用方只需要处理"一份list[str]"这一种返回形态）。
    """
    issues: list[str] = []

    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        all_config = yaml.safe_load(f)

    # ── 检查1+2+3：逐市场遍历 regulations + universal_requirements ──
    for market_key, market_data in all_config.items():
        if market_key in _NON_MARKET_TOP_KEYS or not isinstance(market_data, dict):
            continue

        items = market_data.get("regulations", []) + market_data.get("universal_requirements", [])
        for reg in items:
            name = reg.get("name", "<unnamed>")
            reg_id = reg.get("id")

            # 检查1：id 缺失
            if not reg_id:
                issues.append(
                    f"[{market_key}] 「{name}」缺少 id，search_query→regulation_id "
                    f"映射链路将静默失效（不报错，身份标签体系整体失效）"
                )

            # 检查2：status=disputed 但缺少 notes
            # 用 (reg.get(x) or "") 而非 reg.get(x, "")：字段显式写成 yaml null
            # 时 key 是存在的（value=None），.get(key, 默认值) 不会生效，
            # 直接 .strip() 会 AttributeError——这是本脚本开发时实测过的坑，
            # 不是理论风险，其余同类判断一并按此写法处理。
            if reg.get("status") == "disputed" and not (reg.get("notes") or "").strip():
                issues.append(
                    f"[{market_key}] 「{name}」status=disputed 但缺少 notes 说明，"
                    f"node_validate 双模板分支/报告展示都需要这段存疑原因"
                )

            # 检查3：document_type=purchasable_standard 但缺少 catalog_query
            if reg.get("document_type") == "purchasable_standard" and not (reg.get("catalog_query") or "").strip():
                issues.append(
                    f"[{market_key}] 「{name}」document_type=purchasable_standard 但缺少 "
                    f"catalog_query，轨道A双轨检索不会被触发，将退化为无限重试全文搜索"
                )

    # ── CROSS_MARKET.universal_requirements 同样需要检查2/3（检查1对它们同样适用，
    #    但 CROSS_MARKET 不是"市场"，需要单独遍历，不能被上面的市场循环覆盖）──
    cross_market = all_config.get("CROSS_MARKET", {})
    for reg in cross_market.get("universal_requirements", []):
        name = reg.get("name", "<unnamed>")
        if not reg.get("id"):
            issues.append(f"[CROSS_MARKET] 「{name}」缺少 id")
        if reg.get("status") == "disputed" and not (reg.get("notes") or "").strip():
            issues.append(f"[CROSS_MARKET] 「{name}」status=disputed 但缺少 notes 说明")
        if reg.get("document_type") == "purchasable_standard" and not (reg.get("catalog_query") or "").strip():
            issues.append(f"[CROSS_MARKET] 「{name}」document_type=purchasable_standard 但缺少 catalog_query")

    # ── 检查4：PRODUCT_KEYWORDS 的 key 是否在 CATEGORY_REGISTRY 中注册 ──
    keyword_keys = set(all_config.get("PRODUCT_KEYWORDS", {}).keys())
    registry_keys = set(CATEGORY_REGISTRY.keys())
    for key in sorted(keyword_keys - registry_keys):
        issues.append(
            f"PRODUCT_KEYWORDS 的 key「{key}」未在 CATEGORY_REGISTRY 中注册，"
            f"get_product_keywords() 将退化为子串包含匹配兜底（不是错误，建议对齐）"
        )

    # ── 检查5：applies_when 引用的属性必须在 PRODUCT_ATTRIBUTE_SCHEMA 中注册 ──
    # 硬错误（拼写保护）：与已知的 known_url_anchors id 冲突检测同级，
    # 不区分 active/reserved——只要属性名不存在于schema，大概率是拼写错误。
    attr_schema = all_config.get("PRODUCT_ATTRIBUTE_SCHEMA", {})
    registered_attrs = set(attr_schema.keys())

    for market_key, market_data in all_config.items():
        if market_key in _NON_MARKET_TOP_KEYS or not isinstance(market_data, dict):
            continue
        items = market_data.get("regulations", []) + market_data.get("universal_requirements", [])
        for reg in items:
            condition = reg.get("applies_when")
            if not condition:
                continue
            for attr in _collect_applies_when_attrs(condition):
                if attr not in registered_attrs:
                    issues.append(
                        f"[{market_key}] 「{reg.get('name', '<unnamed>')}」applies_when 引用了"
                        f"未注册属性「{attr}」，请先在 PRODUCT_ATTRIBUTE_SCHEMA 登记，"
                        f"否则可能是拼写错误导致该条件永远判定失败"
                    )

    # ── 检查6：CATEGORY_DEFAULT_ATTRIBUTES 的属性名/枚举值合法性 ──
    for cat, attrs in all_config.get("CATEGORY_DEFAULT_ATTRIBUTES", {}).items():
        if not isinstance(attrs, dict):
            continue
        for attr, value in attrs.items():
            if attr not in registered_attrs:
                issues.append(
                    f"[CATEGORY_DEFAULT_ATTRIBUTES/{cat}] 属性「{attr}」未在 "
                    f"PRODUCT_ATTRIBUTE_SCHEMA 中注册"
                )
                continue
            values_enum = attr_schema[attr].get("values")
            if values_enum and value not in values_enum:
                issues.append(
                    f"[CATEGORY_DEFAULT_ATTRIBUTES/{cat}] 属性「{attr}」取值「{value}」"
                    f"不在允许的枚举范围 {values_enum} 内"
                )

    # ── 检查7：disputed_threshold.attribute 必须已注册且 type=numeric ──
    # ── 检查8：disputed_threshold.boundaries 长度必须等于 segments 长度减1 ──
    for market_key, market_data in all_config.items():
        if market_key in _NON_MARKET_TOP_KEYS or not isinstance(market_data, dict):
            continue
        for reg in market_data.get("regulations", []):
            dt = reg.get("disputed_threshold")
            if not dt:
                continue
            name = reg.get("name", "<unnamed>")
            attr = dt.get("attribute")
            if attr not in registered_attrs:
                issues.append(
                    f"[{market_key}] 「{name}」disputed_threshold.attribute 引用了"
                    f"未注册属性「{attr}」，请先在 PRODUCT_ATTRIBUTE_SCHEMA 登记"
                )
            elif attr_schema.get(attr, {}).get("type") != "numeric":
                issues.append(
                    f"[{market_key}] 「{name}」disputed_threshold.attribute「{attr}」"
                    f"在 PRODUCT_ATTRIBUTE_SCHEMA 中未标注 type: numeric"
                )
            # 检查8：boundaries 长度必须等于 segments 长度减1
            # （N个分段之间恰好有N-1个分界点，与 node_attribute_gateway.py
            # 三态判断的区间遍历逻辑强绑定，长度不匹配会导致该逻辑越界
            # 或漏判某个区间，必须在开发期拦住，不能留到运行期才暴露）
            boundaries = dt.get("boundaries") or []
            segments = dt.get("segments") or []
            if len(boundaries) != len(segments) - 1:
                issues.append(
                    f"[{market_key}] 「{name}」disputed_threshold.boundaries 长度"
                    f"（{len(boundaries)}）与 segments 长度（{len(segments)}）不匹配，"
                    f"应满足 boundaries长度 = segments长度 - 1"
                )

    # ── 复用已有校验：known_url_anchors 跨market重复定义同一id ──
    # get_known_url_anchors() 内部本身就会读取整份 markets.yaml 并在冲突时抛
    # ValueError，这里只是把它接入统一的"issues列表"返回形态，不重新实现判断逻辑。
    try:
        get_known_url_anchors()
    except ValueError as e:
        issues.append(str(e))

    return issues


def get_reserved_attribute_warnings() -> list[str]:
    """
    非硬错误：applies_when 引用了 status=reserved 的属性——该属性尚无任何
    品类的默认值配置，实际运行时 product_attributes 里大概率不存在这个key，
    等价于恒为False，该条件永远不会判定为true。不计入 issues（不影响CI退出码），
    仅供人工巡查是否为"提前占位但忘记同步补默认值"的疏漏。
    """
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        all_config = yaml.safe_load(f)
    attr_schema = all_config.get("PRODUCT_ATTRIBUTE_SCHEMA", {})
    reserved_attrs = {k for k, v in attr_schema.items() if v.get("status") == "reserved"}

    warnings = []
    for market_key, market_data in all_config.items():
        if market_key in _NON_MARKET_TOP_KEYS or not isinstance(market_data, dict):
            continue
        items = market_data.get("regulations", []) + market_data.get("universal_requirements", [])
        for reg in items:
            condition = reg.get("applies_when")
            if condition:
                hit = reserved_attrs & set(_collect_applies_when_attrs(condition))
                if hit:
                    warnings.append(
                        f"[{market_key}] 「{reg.get('name', '<unnamed>')}」applies_when 引用了 "
                        f"reserved 状态属性 {hit}，该属性尚无品类默认值配置，实际运行时永远不会判定为true"
                    )
            # 镜像上面 applies_when 的检查逻辑：disputed_threshold.attribute
            # 引用 reserved 属性时，product_attributes 里同样大概率取不到
            # 这个key，三态判断会持续落在"unconfirmed"分支，永远无法被
            # 数值判定确认/排除——同样只是提醒，不计入 issues。
            dt = reg.get("disputed_threshold")
            if dt and dt.get("attribute") in reserved_attrs:
                warnings.append(
                    f"[{market_key}] 「{reg.get('name', '<unnamed>')}」disputed_threshold.attribute "
                    f"引用了 reserved 状态属性「{dt.get('attribute')}」，该属性尚无品类默认值配置，"
                    f"实际运行时该法规的阈值判断会永远停留在 unconfirmed"
                )
    return warnings


def main() -> int:
    issues = validate_markets_config()
    reserved_warnings = get_reserved_attribute_warnings()

    if reserved_warnings:
        print(f"⚠️  {len(reserved_warnings)} 条 reserved 属性占位提醒（不影响退出码）：\n")
        for w in reserved_warnings:
            print(f"  - {w}")
        print()

    if not issues:
        print("✅ markets.yaml 配置完整性校验通过，未发现跨字段依赖问题。")
        return 0

    print(f"❌ 发现 {len(issues)} 个配置完整性问题：\n")
    for i, issue in enumerate(issues, 1):
        print(f"{i}. {issue}")
    return 1


if __name__ == "__main__":
    sys.exit(main())