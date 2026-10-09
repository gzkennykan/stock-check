"""
ui/components.py — 语义化 Streamlit 组件。

统一 HTML 风格（badge / conclusion_card / diagnosis_section），
以及修正标准 st.metric 红涨绿跌语义的 metric_cn。
"""
import sys

import streamlit as st

from .theme import (
    UP, DOWN, FLAT, WARN, INFO, TEXT, TEXT_2, MUTED, BG, BORDER, RADIUS,
    FONT_H1, FONT_TABLE, FONT_CAPTION,
)


# ─────────────────────────── 状态徽章 ───────────────────────────

_BADGE = {
    "bull": ("看涨", UP, "rgba(228,57,63,0.10)"),
    "bear": ("看跌", DOWN, "rgba(46,158,68,0.10)"),
    "flat": ("中性", FLAT, "rgba(139,152,165,0.12)"),
    "warn": ("观察", WARN, "rgba(245,158,11,0.12)"),
    "info": ("信号", INFO, "rgba(59,130,246,0.10)"),
}


def badge(kind: str, text: str = None, *, score: float = None) -> None:
    """渲染一个带底色的语义 pill。

    kind: bull/bear/flat/warn/info；score: 可选，拼到文本后。
    """
    label, fg, bg = _BADGE.get(kind, _BADGE["flat"])
    txt = text or label
    if score is not None:
        fg = UP if score >= 70 else (WARN if score >= 55 else DOWN)
        txt = f"{txt} {score:.1f}"
    st.markdown(
        f'<span style="display:inline-block;padding:3px 10px;border-radius:999px;'
        f'background:{bg};color:{fg};font-weight:600;font-size:12px">{txt}</span>',
        unsafe_allow_html=True,
    )


def score_badge(score: float) -> None:
    """按分数自动评级出徽章（>=70看涨 / 55-70信号 / 40-55观察 / <40看跌）。"""
    if score >= 70:
        badge("bull", score=score)
    elif score >= 55:
        badge("info", score=score)
    elif score >= 40:
        badge("warn", score=score)
    else:
        badge("bear", score=score)


# ─────────────────────────── 指标卡（红涨绿跌） ───────────────────────────

def metric_cn(label: str, value, *, delta: float = None, good: str = "up",
              help: str = "涨/多为好 → good='up'; 跌/空为好 → good='down'") -> None:
    """指标卡，delta 箭头颜色按红涨绿跌。

    Streamlit st.metric 默认 delta 正=绿↑（美股习惯），这里修正为 CN 语义。
    """
    if delta is None:
        st.metric(label, value)
        return
    # good="up"  → 数值增为"好"（涨幅/盈利/净流入）→ inverse（正=红）
    # good="down"→ 数值增为"坏"（回撤/负债/成本）    → normal（正=绿）
    # 注：Streamlit 只按 delta 正负着色，无法表达"幅度→色"；此处 delta 恒为带符号数值，故安全。
    st.metric(label, value, delta=f"{delta:+.2f}",
              delta_color="inverse" if good == "up" else "normal")
    if help:
        st.caption(help)


# ─────────────────────────── 结论前置卡 ───────────────────────────

def conclusion_card(verdict: str, points: list[str], *, tone: str = "info",
                    title: str = "结论") -> None:
    """每个结果页正文第 1 行：一句判断 + 最多 5 条支撑点。"""
    color = _BADGE.get(tone, _BADGE["info"])[1]
    # ⚠️ 上限必须 >= decision_card() 的要点数，否则尾部要点被静默截断
    # （2026-10-09 新增第 5 条「漂移归因」时，靠 test_significance_card_renders_
    #  all_points_with_theme_tokens 的「逐条都在」断言才发现该风险）。
    dots = "".join(f'<li style="margin:3px 0">{p}</li>' for p in points[:5])
    st.markdown(
        f'<div style="border:1px solid {BORDER};border-left:4px solid {color};'
        f'border-radius:{RADIUS}px;background:{BG};padding:14px 16px;margin-bottom:12px">'
        f'<b style="color:{TEXT};font-size:15px">{title}</b>'
        f'<div style="margin:6px 0;font-size:14px"><b style="color:{color}">{verdict}</b></div>'
        f'<ul style="margin:0;padding-left:18px;color:{TEXT_2};font-size:13px">{dots}</ul>'
        f'</div>',
        unsafe_allow_html=True,
    )


# ─────────────────────────── 决策口径裁定卡 ───────────────────────────

def significance_card(*, title: str = "决策口径裁定") -> None:
    """置换检验「决策口径」裁定卡。

    文案与数字由 ``analysis.significance.decision_card()`` 提供（唯一事实来源），
    本函数**只渲染**，不硬编码任何数值 —— 保证 UI 与 CLI 工具口径一致。

    用途：挂在任何展示「信号 / 规则有效性」结论的页面顶部，防止把
    ``score_rank`` 对照的 z 误读成「选股无 alpha」。
    """
    from analysis.significance import decision_card

    verdict, points = decision_card()
    conclusion_card(verdict=verdict, points=points, tone="warn", title=title)


# ─────────────────────────── 四分区诊断卡 ───────────────────────────

def _items_html(items) -> str:
    rows = []
    for it in items:
        if len(it) == 3:
            label, value, pct = it
            bg = UP if pct > 0.66 else (WARN if pct > 0.4 else DOWN)
            width = max(4, min(100, abs(pct) * 100))
            rows.append(
                f'<div style="margin:6px 0">'
                f'<div style="display:flex;justify-content:space-between;font-size:13px;color:{TEXT_2}">'
                f'<span>{label}</span><b style="color:{TEXT}">{value}</b></div>'
                f'<div style="height:6px;border-radius:999px;background:#EEF2F6;margin-top:4px">'
                f'<div style="height:6px;border-radius:999px;background:{bg};width:{width:.0f}%"></div>'
                f'</div></div>'
            )
        else:
            label, value = it
            rows.append(
                f'<div style="display:flex;justify-content:space-between;font-size:13px;'
                f'color:{TEXT_2};margin:3px 0"><span>{label}</span><b style="color:{TEXT}">{value}</b></div>'
            )
    return "".join(rows)


def diagnosis_section(title: str, icon: str, score: float, max_score: float,
                      items) -> None:
    """一个带进度条的四分区诊断卡，替代成堆的 st.write 冒号列表。

    items: [(label, value), ...] 或 [(label, value, pct_basis), ...]
    """
    pct = score / max_score if max_score else 0
    color = UP if pct > 0.66 else (WARN if pct > 0.4 else DOWN)
    st.markdown(
        f'<div style="border:1px solid {BORDER};border-radius:{RADIUS}px;'
        f'padding:16px;background:{BG};margin-bottom:12px">'
        f'<div style="display:flex;justify-content:space-between;align-items:center">'
        f'<b style="font-size:14px">{icon} {title}</b>'
        f'<span style="color:{color};font-weight:700">{score:.0f}/{max_score:.0f}</span></div>'
        f'<div style="height:6px;border-radius:999px;background:#EEF2F6;margin:10px 0">'
        f'<div style="height:6px;border-radius:999px;background:{color};width:{pct*100:.0f}%"></div>'
        f'</div>{_items_html(items)}</div>',
        unsafe_allow_html=True,
    )


# ─────────────────────────── 三态（空/加载/错误） ───────────────────────────

def empty_state(icon: str, title: str, hint: str = None, action: str = None,
                *, on_click=None, key: str = None) -> bool:
    """居中空状态。返回 True 表示用户点了 action 按钮。"""
    st.markdown(f'<div style="text-align:center;padding:32px;color:{MUTED}">'
                f'<div style="font-size:40px">{icon}</div>'
                f'<b style="color:{TEXT_2};font-size:15px">{title}</b>'
                f'{"<div style=font-size:13px;margin-top:4px>" + hint + "</div>" if hint else ""}'
                f'</div>', unsafe_allow_html=True)
    if action:
        return st.button(action, key=key, on_click=on_click)
    return False


def loading_state(text: str, expected_secs: int = None) -> st.delta_generator.DeltaGenerator:
    """长任务加载态：普通 spinner 或带预计时间的 st.status。"""
    if expected_secs and expected_secs > 5:
        return st.status(f"{text}（预计约 {expected_secs}s）", expanded=True)
    return st.spinner(text)


def error_retry(error, retry_cb, *, key: str = None) -> None:
    """顶部错误提示 + 重试按钮。"""
    st.error(f"⚠️ {str(error)[:120]}")
    st.button("重试", key=key, on_click=retry_cb)


# ─────────────────────────── 新手上路 ───────────────────────────

def render_onboarding() -> None:
    """首启引导：告诉用户三条最快上手路径，能看到结果后收起。"""
    if st.session_state.get("onboarded"):
        return
    with st.expander("👋 快速上手（首启提示，可收起）", expanded=True):
        st.markdown(
            "**3 条最快上手路径**\n\n"
            "1. **看某只票** → 侧边栏「全局搜索」输代码/名称（或点「⭐ 快捷选股」），切到 `量化工具箱 → 个股诊断` 看四维诊断。\n\n"
            "2. **今天挑股** → `📋 选股工作流 → 🚀 一键自动选股`，顶部看 7 步闭环进度条 + 候选池。\n\n"
            "3. **验证策略** → `🧪 单策略回测` 或 `策略模板 · 信号验证`，看命中率 / 超额。\n"
        )
        if st.button("✅ 我知道了", key="onboard_done"):
            st.session_state.onboarded = True
            st.rerun()


# ─────────────────────────── 闭环进度条（stepper） ───────────────────────────

def stepper(steps: list[dict]) -> None:
    """横向步骤条：steps=[{label, ok: bool|None, note: str}, ...]，ok=None 表示未执行。"""
    chips = []
    for s in steps:
        label = s["label"]
        note = s.get("note", "")
        ok = s.get("ok")
        if ok is True:
            style = f"background:rgba(228,57,63,0.10);color:{UP};border:1px solid {UP}"
            mark = "✓"
        elif ok is False:
            style = f"background:rgba(46,158,68,0.10);color:{DOWN};border:1px solid {DOWN}"
            mark = "✗"
        else:
            style = "background:#EEF2F6;color:#8795A1"
            mark = "○"
        title = f' title="{note}"' if note else ""
        chips.append(
            f'<span style="display:inline-block;padding:5px 12px;border-radius:999px;'
            f'font-size:12px;margin:2px;{style}"{title}>{mark} {label}</span>'
        )
    st.markdown('<div style="margin:6px 0 14px">' + " ".join(chips) + '</div>',
                unsafe_allow_html=True)


# ─────────────────────────── 统一页面头 ───────────────────────────

def page_header(title: str, desc: str = None, asof: str = None) -> None:
    """统一页面头：标题 + 可选副标题 + 右侧数据截止 pill。

    参数:
        title: 页面主标题（字号 FONT_H1、字重 500、色 TEXT）。
        desc:  副标题，None 或空字符串时不渲染（字号 FONT_TABLE、色 TEXT_2）。
        asof:  数据截止说明，None 或空字符串时不渲染（字号 FONT_CAPTION、色 MUTED），
               如「数据截止 2026-09-16」。

    底部留约 20px 间距；所有颜色/字号均引用 theme token，无字面量色值。
    """
    title_html = (
        f'<div style="font-size:{FONT_H1}px;font-weight:500;color:{TEXT};'
        f'line-height:1.35">{title}</div>'
    )
    desc_html = ""
    if desc:
        desc_html = (
            f'<div style="font-size:{FONT_TABLE}px;color:{TEXT_2};'
            f'margin-top:4px">{desc}</div>'
        )
    asof_html = ""
    if asof:
        asof_html = (
            f'<span style="font-size:{FONT_CAPTION}px;color:{MUTED};'
            f'background:{BG};border:1px solid {BORDER};border-radius:999px;'
            f'padding:3px 10px;white-space:nowrap">{asof}</span>'
        )
    st.markdown(
        f'<div style="display:flex;justify-content:space-between;'
        f'align-items:flex-start;gap:16px;margin-bottom:20px">'
        f'<div style="min-width:0">{title_html}{desc_html}</div>{asof_html}</div>',
        unsafe_allow_html=True,
    )


# ─────────────────────────── 跨页导航（函数式页面必须传对象） ───────────────────────────

def resolve_page(url_path: str):
    """按 url_path 从已注册的 st.navigation PAGES 中取回 StreamlitPage 对象。

    为什么不能用字符串：st.page_link / st.switch_page 对 str 一律按「文件路径」
    解析（匹配 pages_manager 的 script_path），而本仓库页面均为函数式
    st.Page(render_fn)（无文件路径），传字符串必抛 StreamlitAPIException。
    因此跨页导航必须先拿到 StreamlitPage 对象。

    app.py 以主脚本身份运行，其 PAGES 位于 __main__/app 模块命名空间。

    返回:
        匹配到的 StreamlitPage 对象；未注册/未找到时返回 None。
    """
    for mod_name in ("__main__", "app"):
        mod = sys.modules.get(mod_name)
        pages = getattr(mod, "PAGES", None) if mod is not None else None
        if isinstance(pages, dict):
            for group in pages.values():
                for page in group:
                    if getattr(page, "url_path", None) == url_path:
                        return page
    return None


def nav_link(url_path: str, label: str) -> None:
    """跨页导航链接（优先渲染为 st.page_link）。

    取不到注册页对象时**绝不调用** st.switch_page(url_path)（那会抛异常），
    而是渲染一个禁用的按钮 + 提示，保证不存在会抛异常的分支。
    """
    page = resolve_page(url_path)
    if page is not None:
        st.page_link(page, label=label, use_container_width=True)
        return
    st.button(label, key=f"nav_{url_path}", disabled=True,
              use_container_width=True, help="页面注册表未就绪，请使用左侧导航")
    st.caption("⚠️ 页面注册表未就绪，请使用左侧导航")
