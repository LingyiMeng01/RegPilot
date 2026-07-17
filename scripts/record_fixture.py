"""
scripts/record_fixture.py

用法：
    python -m scripts.record_fixture --market 欧盟 --category 充电宝
    python -m scripts.record_fixture --market EU --category "portable power bank"

--market 支持 node_input.py 校验的中文市场名（或欧盟成员国名）、
或英文市场代码（大小写不敏感，如 EU/US/JP）。当前支持列表：
    印度 / 巴西 / 日本 / 欧盟 / 沙特阿拉伯 / 泰国 / 澳大利亚 / 美国 / 英国 / 韩国
    （或任意欧盟成员国，如"德国""法国"）

--category 支持中文品类名或英文 canonical 名（大小写不敏感）：
    充电宝(portable power bank) / 耳机(earphone) /
    智能手表(smartwatch) / 电动滑板车(electric scooter)

默认输出文件名使用 canonical 英文标识拼装（如 eu_portable_power_bank.json），
与用户输入的中英文形式无关，保证文件名稳定可预测；如需自定义，用 --out-name。
"""

import argparse
import json
import sys
from pathlib import Path
from datetime import datetime

from src.nodes.node_input import node_input, resolve_market, resolve_category
from src.nodes.node_plan import node_plan
from src.nodes.node_retrieve import node_retrieve
from src.nodes.node_identify import node_identify
from src.config_loader import MARKET_NAME_MAP, NAME_ZH_TO_CANONICAL


def record(market: str, category: str, out_name: str = None) -> Path:
    # 前置校验：复用 node_input 同一份 resolve_market()/resolve_category()
    # 做校验，提前给出可操作的报错信息，而不是让 ValueError 从 node_input()
    # 内部抛出、堆栈深三层才能看到真实原因。校验逻辑本身完全不重复实现，
    # 只是提前调用一次同一对函数——不引入第二套市场/品类名单维护成本。
    try:
        resolved_market, _market_note = resolve_market(market)
        resolved_category, _category_note = resolve_category(category)
    except ValueError as e:
        print(f"❌ 输入不合法：{e}", file=sys.stderr)
        sys.exit(1)

    state = {"target_market": market, "product_category": category}
    state = node_input(state)
    state = node_plan(state)
    state = node_retrieve(state)
    state = node_identify(state)

    fixture = {
        "recorded_at": datetime.now().isoformat(),
        "target_market": market,
        "product_category": category,
        "regulation_list": state.get("regulation_list", []),
        "plan_metadata": state.get("plan_metadata", {}),
        "regulation_category_map": state.get("regulation_category_map", {}),
        "identified_regulations": state.get("identified_regulations", []),
        "identify_log": state.get("identify_log", []),
    }

    out_dir = Path("tests/fixtures")
    out_dir.mkdir(parents=True, exist_ok=True)

    # 默认文件名改用 canonical 英文标识拼装（市场代码 + 品类英文名），
    # 不再直接拼接用户原始输入字符串——这是此前"tests/fixtures/欧盟_充电宝.json"
    # 与测试期望的 "eu_powerbank.json" 对不上问题的根本修复：市场/品类的
    # 显示名（中文）和文件系统标识（ASCII canonical）是两件事，不应该
    # 共用同一个字符串。--out-name 手动覆盖能力不受影响，仍可显式指定。
    market_code = MARKET_NAME_MAP.get(resolved_market, resolved_market)
    canonical_category = NAME_ZH_TO_CANONICAL.get(resolved_category, resolved_category)
    default_name = f"{market_code}_{canonical_category}".lower().replace(" ", "_")
    out_name = out_name or default_name
    out_path = out_dir / f"{out_name}.json"
    out_path.write_text(json.dumps(fixture, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"✅ Fixture已保存：{out_path}")
    print(f"   共 {len(fixture['identified_regulations'])} 条检索结果，"
          f"{len(fixture['regulation_list'])} 条规划核心法规")
    return out_path


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--market", required=True, help="中文市场名或英文代码（大小写不敏感），如：欧盟/EU、美国/US、日本/JP")
    parser.add_argument("--category", required=True, help="中文品类名或英文canonical名（大小写不敏感），如：充电宝/portable power bank")
    parser.add_argument("--out-name", default=None)
    args = parser.parse_args()
    record(args.market, args.category, args.out_name)