"""主题配置回归测试：覆盖 AppTest 走不到的 NewSession 主题消息构建路径。

背景：config.toml 里把 baseRadius/buttonRadius 写成整数 8 曾导致
app_session.py:1131 setattr 抛 TypeError，NewSession 消息无法构造，
浏览器端整个应用打不开——而 AppTest 不经过该路径，测不出来。

本测试刻意直接调用 streamlit.runtime.app_session._populate_theme_msg
（即 NewSession 消息构建时用到的那段逻辑），从而真正覆盖该盲区。
不依赖网络、不依赖 DuckDB。
"""
import os
import sys

# 关键：必须在 import streamlit 之前把 cwd 切到项目根，
# streamlit 才会加载项目的 .streamlit/config.toml（其 config 为启动期单例）。
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from streamlit import config  # noqa: E402
from streamlit.runtime.app_session import (  # noqa: E402
    CustomThemeConfig,
    _populate_theme_msg,
)


def test_populate_theme_msg_ok():
    """构造主题消息不得抛异常，且半径键须为带单位字符串。"""
    msg = CustomThemeConfig()
    _populate_theme_msg(msg, "theme")  # 曾因 int 半径在此抛 TypeError

    assert msg.base_radius == "12px", f"base_radius={msg.base_radius!r}"
    assert msg.button_radius == "12px", f"button_radius={msg.button_radius!r}"
    # 分流色板须被灌满 10 色（required_length=10）
    assert len(list(msg.chart_diverging_colors)) == 10, (
        f"chart_diverging_colors={list(msg.chart_diverging_colors)}"
    )


def test_diverging_colors_length_10():
    """chartDivergingColors 若已配置则必须正好 10 个色值。"""
    diverging = config.get_option("theme.chartDivergingColors")
    if diverging is not None:
        assert len(diverging) == 10, f"应为 10 色，实际 {len(diverging)}: {diverging}"

    categorical = config.get_option("theme.chartCategoricalColors")
    assert categorical is not None and len(categorical) >= 1, (
        f"chartCategoricalColors={categorical}"
    )


def test_theme_types():
    """防止再次写错类型：半径必须 str，字号若设置则必须 int。

    注意 baseFontSize 允许未设置（None）——Streamlit 默认 16px，
    本项目刻意不显式设置（曾设 14px 偏小，已回退）。
    但一旦设置就必须是 int，写成 "14" 字符串同样会在 NewSession 构建时抛错。
    """
    assert isinstance(config.get_option("theme.baseRadius"), str), (
        "theme.baseRadius 必须是带单位字符串，如 '12px'"
    )
    assert isinstance(config.get_option("theme.buttonRadius"), str), (
        "theme.buttonRadius 必须是带单位字符串，如 '12px'"
    )
    font_size = config.get_option("theme.baseFontSize")
    assert font_size is None or isinstance(font_size, int), (
        f"theme.baseFontSize 必须未设置或为 int，实际 {font_size!r}"
    )
