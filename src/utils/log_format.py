"""
日志格式化工具 — log_format.py
职责：统一各节点终端日志/诊断输出的字符串处理，是唯一实现，避免重复维护。

══════════════════════════════════════════════
为什么独立成模块（而不是留在 node_validate.py 里被其他节点 import）
══════════════════════════════════════════════

  重构前 _truncate_title 定义在 node_validate.py，node_reflect.py 反向 import 它，
  形成"节点依赖节点"的耦合，违反本项目"节点间禁止直接调用，只通过 State 通信"
  的架构原则。这里抽成独立工具模块，所有节点平级依赖它，不再互相依赖。

可扩展方向：
  - 如果未来需要按输出目的地（终端 vs 报告文件 vs 结构化日志）区分格式，
    可以在这里加 format_for_report() / format_for_json_log() 等变体
"""


def truncate_title(text: str, max_len: int = 100) -> str:
    """
    截断标题用于日志展示，按词边界截断，避免单词中间硬断。

    规则：
      - 不超过 max_len 直接返回
      - 超过则在 max_len 范围内找最后一个空格处截断（按词边界），并加省略号
      - 找不到合适的空格（如整段是无空格的长字符串/URL编码）时退化为硬截断
    """
    if not text or len(text) <= max_len:
        return text
    truncated = text[:max_len]
    last_space = truncated.rfind(" ")
    # 空格位置太靠前（<max_len的一半）按词边界截断会丢太多内容，此时退化为硬截断
    if last_space > max_len * 0.5:
        truncated = truncated[:last_space]
    return truncated.rstrip() + "..."


def format_source_line(name: str, url: str, max_name_len: int = 100) -> str:
    """
    诊断类日志专用：标题截断，URL 完整保留，不截断。

    用于"未识别法规""强制保留占位"等需要人工点开核实来源的场景——
    URL 一旦被截断就失去了核实价值（打不开），宁可日志行长一点也不能切。
    """
    return f"{truncate_title(name, max_name_len)}  |  {url}"