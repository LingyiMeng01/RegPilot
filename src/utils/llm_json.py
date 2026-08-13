"""
LLM 输出JSON解析工具 — src/utils/llm_json.py

背景：这段5行左右的"剥离```json围栏 + json.loads + 容错返回None"逻辑，
原先在 node_deep_dive.py（_parse_json_output）和 node_attribute_gateway.py
（同名私有函数）里各自维护一份完全相同的实现。项目历史上已明确记录过
"跨节点直接import私有函数"是不该走的路（dedupe_by_identity/
extract_regulation_number 迁移案例），但"两处各自复制一份"同样不是长期
可接受的状态——第三处需要同样逻辑时，正确做法是抽成 src/utils/ 下的
共享模块，而不是继续复制第三份。这正是这次抽取的诱因。

抽取范围只到"字符串→dict解析"这一步，不包含任何业务语义（不判断
sufficient/ambiguous等业务字段），保持这个模块的职责单一、可被任何
"调用LLM要求返回JSON字符串"的场景复用，不与具体某个节点的业务耦合。
"""

import json
import re


def parse_json_output(raw: str) -> dict | None:
    """
    容错JSON解析：DeepSeek json_mode下理论上保证合法JSON，但仍做一层
    ```json 围栏剥离防御（历史坑：早期版本SDK/prompt组合下偶尔仍会在
    JSON前后包一层markdown代码块围栏）。

    解析失败（输入为空/非法JSON）返回 None，调用方必须走"解析失败"分支，
    不能静默兜底出一个可能错误的结论——这条纪律对所有调用方一致，不因
    业务场景不同而放宽。
    """
    if not raw:
        return None
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
    try:
        return json.loads(cleaned)
    except (json.JSONDecodeError, TypeError):
        return None