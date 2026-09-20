"""st.metric 配色约定回归测试（CN 红涨绿跌）。

背景（本机 streamlit 1.57.0 实测，streamlit/elements/metric.py）：
  * ``delta_color`` 默认 ``"normal"`` → 负=RED / 非负=GREEN（**美股习惯**），与 CN 相反；
    ``"inverse"`` → 负=GREEN / 非负=RED，即 CN 的「涨/正=红」；``"off"`` → 恒定 GRAY。
  * 正负判定是 ``_is_negative_delta`` = ``str(delta).startswith("-")``，
    **只看字符串首字符**。于是两类隐性错误很容易发生且肉眼难察：
      ① 传了 delta 却没给 delta_color → 全站按美股配色（绿涨红跌）；
      ② delta 字符串首位不是正负号（前缀如 ``"20日: "`` / ``"¥"``，或纯文本 ``"超卖"``
         ``"看多"``）→ 正负判定恒为 False → 颜色**恒定不变**，涨跌看起来同色。
  * Streamlit 无法表达「幅度→颜色」，所以恒正量（占比 %、行数）着 inverse 会永远红 → 应 ``"off"``。

本测试不依赖网络、不依赖 DuckDB。
"""
import ast
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

_SKIP_DIRS = {"__pycache__", ".git", ".workbuddy", "tests", "node_modules", ".venv", "venv"}
_SIGN_CHARS = ("+", "-")


def _iter_py_files():
    for dirpath, dirnames, filenames in os.walk(_ROOT):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for fn in filenames:
            if fn.endswith(".py"):
                yield os.path.join(dirpath, fn)


def _is_st_metric_call(node: ast.Call) -> bool:
    """匹配 ``st.metric(...)`` / ``streamlit.metric(...)``。"""
    f = node.func
    return (
        isinstance(f, ast.Attribute)
        and f.attr == "metric"
        and isinstance(f.value, ast.Name)
        and f.value.id in ("st", "streamlit")
    )


def _has_delta_arg(node: ast.Call) -> bool:
    """delta 可作关键字，也可作第 3 个位置参数。"""
    if any(kw.arg == "delta" for kw in node.keywords):
        return True
    return len(node.args) >= 3


def _delta_node(node: ast.Call):
    for kw in node.keywords:
        if kw.arg == "delta":
            return kw.value
    if len(node.args) >= 3:
        return node.args[2]
    return None


def _leading_literal(delta_node) -> "str | None":
    """取 delta 表达式在运行期**最前面**那段字面量；无法判定时返回 None。

    f-string 的第一个 literal chunk 若为空串，说明运行期以表达式开头（如
    ``f"{x:+.1f}%"``），无法静态判定，返回 None 表示跳过。
    """
    if delta_node is None:
        return None
    if isinstance(delta_node, ast.Constant):
        return delta_node.value if isinstance(delta_node.value, str) else None
    if isinstance(delta_node, ast.JoinedStr):
        for part in delta_node.values:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                return part.value
            break  # 第一个非字面量部件 → 运行期以它开头，无法静态判定
        return ""
    return None


def _scan():
    """返回 (missing_color, const_color)，元素为 "相对路径:行号 说明"。"""
    missing_color, const_color = [], []
    for path in _iter_py_files():
        try:
            src = open(path, encoding="utf-8").read()
        except (UnicodeDecodeError, OSError):
            continue
        if "st.metric" not in src and "streamlit.metric" not in src:
            continue
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        rel = os.path.relpath(path, _ROOT).replace("\\", "/")
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and _is_st_metric_call(node)):
                continue
            if not _has_delta_arg(node):
                # 无 delta 时 delta_color 是空操作，不算问题
                continue
            colors = [kw.value for kw in node.keywords if kw.arg == "delta_color"]
            if not colors:
                missing_color.append(f"{rel}:{node.lineno} 传了 delta 但未指定 delta_color")
                continue
            color = colors[0]
            if isinstance(color, ast.Constant) and color.value == "inverse":
                head = _leading_literal(_delta_node(node))
                if head and not head.startswith(_SIGN_CHARS):
                    const_color.append(
                        f"{rel}:{node.lineno} delta_color='inverse' 但 delta 以 {head!r} 开头，"
                        f"正负判定会恒为 False → 颜色恒定"
                    )
    return missing_color, const_color


def test_every_metric_with_delta_specifies_delta_color():
    """凡传 delta 的 st.metric 都必须显式表态配色（禁止默认走美股配色）。"""
    missing, _ = _scan()
    assert not missing, (
        "以下 st.metric 传了 delta 却未指定 delta_color，会静默按美股配色（绿涨红跌）：\n  "
        + "\n  ".join(missing)
        + "\n修法：涨跌/盈亏/资金流类用 delta_color=\"inverse\"；"
        "恒正量(占比%/行数)或文本状态用 \"off\"（必要时再加 delta_arrow=\"off\"）。"
    )


def test_inverse_delta_has_leading_sign():
    """delta_color='inverse' 的 delta 不得带前缀字面量，否则颜色恒定。"""
    _, const_color = _scan()
    assert not const_color, (
        "以下 st.metric 用了 inverse 但 delta 字符串以非正负号字符开头，"
        "Streamlit 只看首字符 → 颜色恒定，涨跌同色：\n  " + "\n  ".join(const_color)
        + "\n修法：把前缀移出 delta（放进 label/help），或改用 delta_arrow=\"off\"。"
    )


def test_streamlit_color_mapping_is_cn_semantics():
    """锁死「inverse 即 CN 涨=红」这一前提；streamlit 升级若改语义此测立即失败。"""
    from streamlit.elements.metric import _determine_delta_color_and_direction
    from streamlit.proto.Metric_pb2 import Metric as _MP

    color = {v: k for k, v in _MP.MetricColor.items()}
    direction = {v: k for k, v in _MP.MetricDirection.items()}

    cases = [
        ("inverse", "+1.23%", "RED", "UP"),      # 涨=红
        ("inverse", "-1.23%", "GREEN", "DOWN"),  # 跌=绿
        ("inverse", "+120 元", "RED", "UP"),     # 盈利=红
        ("inverse", "-120 元", "GREEN", "DOWN"),  # 亏损=绿
        ("off", "85%", "GRAY", "UP"),            # 恒正占比：灰
        ("off", "超卖", "GRAY", "UP"),            # 文本状态：灰
        ("normal", "+1.23%", "GREEN", "UP"),     # 对照：美股默认，本项目应避免
    ]
    for delta_color, delta, exp_c, exp_d in cases:
        r = _determine_delta_color_and_direction(delta_color, delta)
        assert (color[r.color], direction[r.direction]) == (exp_c, exp_d), (
            f"delta_color={delta_color!r} delta={delta!r} "
            f"→ {color[r.color]}/{direction[r.direction]}，期望 {exp_c}/{exp_d}"
        )


def test_prefix_swallows_sign_documented():
    """反证：带前缀的旧写法确实恒定配色（这是 test_inverse_delta_has_leading_sign 的由来）。"""
    from streamlit.elements.metric import _determine_delta_color_and_direction
    from streamlit.proto.Metric_pb2 import Metric as _MP

    color = {v: k for k, v in _MP.MetricColor.items()}
    # 两种旧写法（前缀吃掉负号）都判成非负 → 与 "+3.2%" 同色
    for bad in ("20日: -3.2%", "¥-120"):
        got = color[_determine_delta_color_and_direction("inverse", bad).color]
        ref = color[_determine_delta_color_and_direction("inverse", "+3.2%").color]
        assert got == ref == "RED", f"{bad!r} 未复现恒定配色（got={got}, ref={ref}）"
