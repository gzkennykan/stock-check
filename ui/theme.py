"""
ui/theme.py — 全站设计 token + Plotly 统一模板 + 全局 CSS。

用法：
    from ui.theme import base_fig, apply_theme, kline_fig, apply_global_css, UP, DOWN

设计约定（国内习惯：红涨绿跌）：
    UP   = 涨 / 正收益 / 看多 / 买入     (红)
    DOWN = 跌 / 负收益 / 看空 / 卖出     (绿)
"""
import plotly.graph_objects as go
import plotly.io as pio

Template = go.layout.Template

# ─────────────────────────── 颜色 token ───────────────────────────
UP = "#E4393F"       # 涨 / 正收益 / 看多
DOWN = "#2E9E44"     # 跌 / 负收益 / 看空
FLAT = "#8B98A5"     # 平 / 中性
WARN = "#F59E0B"     # 警示 / 超买超卖 / 观察
INFO = "#3B82F6"     # 信息 / 信号 / 底部区域
ACCENT = "#1A6FE8"   # 交互高亮 / 主按钮 / focus ring

TEXT = "#1F2933"     # 主文本
TEXT_2 = "#506173"   # 次级文本
MUTED = "#8795A1"    # 说明 / 注脚
BG = "#FFFFFF"       # 卡片
BG_APP = "#F5F7FA"   # 页面底
BORDER = "#E3E8EE"   # 分隔 / 描边
GRID = "#EEF2F6"     # 图表网格线

# 频率/分类色板（多序列图按此顺序取色）
COLORWAY = [UP, INFO, DOWN, WARN, "#7C5CFC", "#14B8A6", "#F97316", "#0EA5E9"]

# 连续色标（红=强/高，绿=弱/低；CN语境）
SCORE_RYG = [[0, DOWN], [0.5, "#FFFFFF"], [1, UP]]          # 评分/动量热图
CORR_RYG = [[0, DOWN], [0.5, "#FFFFFF"], [1, UP]]           # 相关性（绿↔红，红=强）

# 涨跌语义底色（表格单元格 / 徽标背景；CN 红涨绿跌）
UP_TINT = "#FDECEE"
UP_TINT_STRONG = "#F7CFD3"
DOWN_TINT = "#EAF6EC"
DOWN_TINT_STRONG = "#CBE7D2"
FLAT_TINT = "#F3F5F7"

# 5 档分歧色阶（负↔正；CN：绿↔红）
DIVERGING_5 = [[0.0, DOWN], [0.3, "#7FC48F"], [0.6, "#F5F5F5"], [0.8, "#EFA0A5"], [1.0, UP]]

# 12 档涨跌渐变（跌停端 → 平 → 涨停端；用于收益分布条等离散渐变）
DIVERGING_12 = [DOWN, "#55B06B", "#7FC48F", "#A6D5B2", "#CBE7D2", "#E8F3EA",
                "#FBE6E8", "#F8CDD1", "#EFA3AA", "#E77D87", "#DC5A64", UP]

# 非语义类别色板（饼图/散点分类取色；严禁用于表达涨跌）
CATEGORICAL = ["#1E88E5", "#F59E0B", "#7C5CFC", "#14B8A6", "#94A3B8", "#F97316", "#0EA5E9", "#D946EF"]


def rgba(color: str, alpha: float) -> str:
    """把 #RRGGBB / #RGB token 转成带透明度的 rgba() 字符串，专用于图表填充面积。
    目的：让填充色与线色同源，禁止再手写 rgba 字面量。"""
    c = str(color).lstrip("#")
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    r, g, b = int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
    return f"rgba({r},{g},{b},{float(alpha)})"


# 字体（中文优先 + 数字等宽对齐）
FONT_STACK = "system-ui,-apple-system,'PingFang SC','Microsoft YaHei','Segoe UI',sans-serif"

RADIUS = 12
SPACE = [4, 8, 12, 16, 24, 32]

# 字号阶梯（页面标题 / 章节 / 正文 / 表格 / 注脚）
FONT_DISPLAY = 28
FONT_H1 = 20
FONT_H2 = 16
FONT_BODY = 14
FONT_TABLE = 13
FONT_CAPTION = 12

# 圆角 / 阴影 token（卡片、弹层统一）
RADIUS_SM = 8
RADIUS_XL = 16
SHADOW_SM = "0 1px 2px rgba(16,24,40,.06), 0 1px 3px rgba(16,24,40,.10)"
SHADOW_MD = "0 4px 12px rgba(16,24,40,.10)"


# ─────────────────────────── Plotly 全局模板 ───────────────────────────
# 用自定义 "winnerk" 模板统一全站图表骨架；默认设为它，显式 template 也统一替换。
_WINNERK_LAYOUT = dict(
    paper_bgcolor="rgba(0,0,0,0)",
    plot_bgcolor=BG,
    font=dict(family=FONT_STACK, color=TEXT, size=13),
    colorway=COLORWAY,
    margin=dict(l=48, r=24, t=40, b=40),
    hoverlabel=dict(bgcolor=BG, font_size=12, font_family=FONT_STACK),
    legend=dict(orientation="h", yanchor="bottom", y=-0.22,
                xanchor="center", x=0.5, font=dict(size=11, color=TEXT_2)),
    xaxis=dict(showgrid=False, zeroline=False, linecolor=BORDER,
               tickfont=dict(color=TEXT_2)),
    yaxis=dict(showgrid=True, gridcolor=GRID, zeroline=False,
               linecolor=BORDER, tickfont=dict(color=TEXT_2)),
)

pio.templates["winnerk"] = Template(layout=_WINNERK_LAYOUT)
pio.templates.default = "winnerk"


# ─────────────────────────── Plotly 模板 ───────────────────────────

def base_fig(height: int = 360, title: str = None) -> go.Figure:
    """统一图表底座：去掉 plotly_white，用自定义 token。"""
    return go.Figure().update_layout(
        template=None,
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor=BG,
        font=dict(family=FONT_STACK, color=TEXT, size=13),
        colorway=COLORWAY,
        height=height,
        title=dict(text=title, x=0.02, font=dict(size=16, color=TEXT)),
        margin=dict(l=48, r=24, t=40 if title else 24, b=40),
        hovermode="x unified",
        hoverlabel=dict(bgcolor=BG, font_size=12, font_family=FONT_STACK),
        legend=dict(orientation="h", yanchor="bottom", y=-0.22,
                    xanchor="center", x=0.5, font=dict(size=11, color=TEXT_2)),
        xaxis=dict(showgrid=False, zeroline=False, linecolor=BORDER,
                   tickfont=dict(color=TEXT_2)),
        yaxis=dict(showgrid=True, gridcolor=GRID, zeroline=False,
                   linecolor=BORDER, tickfont=dict(color=TEXT_2)),
        dragmode="pan",
    )


def apply_theme(fig: go.Figure, **kwargs) -> go.Figure:
    """把任意 figure 覆盖成统一主题，kwargs 直接透传给 update_layout。"""
    fig.update_layout(
        template=None,
        colorway=COLORWAY,
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor=BG,
        font=dict(family=FONT_STACK, color=TEXT),
        **kwargs,
    )
    return fig


def kline_fig(height: int = 460) -> go.Figure:
    """K线主图模板：隐藏 rangeslider、网格更轻。"""
    fig = base_fig(height)
    fig.update_layout(
        xaxis=dict(rangeslider=dict(visible=False), showgrid=False),
        yaxis=dict(gridcolor=GRID),
    )
    return fig


# ─────────────────────────── Streamlit 全局 CSS ───────────────────────────

def apply_global_css() -> None:
    """注入全局 CSS：外框清理 + 内容限宽 + 侧边栏/卡片骨架 + 排版层次。

    在 app.py 顶部调用一次（保持无参签名）。所有颜色 / 圆角 / 字号均引用本
    模块 token，唯一例外是 focus ring（需 ACCENT 的透明变体，写一次 rgba）。

    选择器按 **Streamlit 1.57.0 实测校准**（Python inspect + bundle 交叉验证 +
    真机 Chromium DOM 实测）：
      .block-container → [data-testid="stMainBlockContainer"]
      [data-testid="stMetric"] / stExpander / stDataFrame / stDataFrameResizable
      导航：[data-testid="stPageLink-NavLink"]（当前页高亮由 ui/sidebar.py 动态注入）
      次级按钮：[data-testid="stBaseButton-secondary"]
      外壳：stAppDeployButton / stMainMenu / stStatusWidget / stToolbar …
      ⚠️ 不依赖任何 st-emotion-cache-* 哈希类名（构建一变即失效）。

    🔴 安全红线（真机已验证的 DOM 事实，勿删）：
      [data-testid="stExpandSidebarButton"]（侧边栏收起后的展开箭头）
      **嵌在 [data-testid="stToolbar"] 内部**，而本函数把 stToolbar 设为
      pointer-events:none 以放开顶部点击。故必须：
        1) 绝不整体隐藏 [data-testid="stToolbar"]；
        2) 用保底规则把展开/收起控件恢复为 pointer-events:auto。
      否则用户一旦收起侧边栏将永远无法再展开（严重可用性事故）。
    """
    import streamlit as st
    st.markdown(
        f"""
        <style>
        /* ================= 字体栈 + 数字等宽（保留既有行为） ================= */
        html, body, [class*="css"], [data-testid="stMetricValue"],
        [data-testid="stMetricDelta"], [data-testid="stDataFrame"] * {{
            font-family: {FONT_STACK};
        }}
        [data-testid="stDataFrame"] *,
        [data-testid="stMetricValue"],
        [data-testid="stMetricDelta"] {{
            font-variant-numeric: tabular-nums;
        }}

        /* ================= B1 外框清理：隐藏 Streamlit 自带外壳 ================= */
        [data-testid="stAppDeployButton"],
        #MainMenu,
        [data-testid="stMainMenu"],
        [data-testid="stStatusWidget"],
        [data-testid="stDecoration"],
        .stDecoration,
        footer,
        [data-testid="stFooter"] {{
            display: none !important;
        }}

        /* 顶栏本身保留（内含侧边栏展开箭头），仅去底色/描边/阴影 */
        header[data-testid="stHeader"] {{
            background: transparent !important;
            border: none !important;
            box-shadow: none !important;
        }}

        /* 工具条是 width:100% + pointer-events:auto，会整条拦截顶部点击（这正是
           Streamlit 必须给内容留 96px 净空的根因）。Deploy/⋮/状态标已隐藏，让这
           条 60px 横带继续吃点击纯属浪费 → 整条设为穿透；仅靠下方保底规则给
           侧边栏展开/收起控件单独恢复可点击。 */
        [data-testid="stToolbar"] {{
            pointer-events: none !important;
        }}

        /* 保底：任何情况下都不许把侧边栏展开/收起控件隐藏或弄哑。
           注意 pointer-events:auto 是必须的 —— 上面把 stToolbar 设成穿透后，
           展开箭头只有靠这条才能继续点得动。 */
        [data-testid="stSidebarCollapseButton"],
        [data-testid="stSidebarCollapsedControl"],
        [data-testid="stExpandSidebarButton"] {{
            visibility: visible !important;
            display: flex !important;
            opacity: 1 !important;
            pointer-events: auto !important;
        }}

        /* ================= B2 内容限宽 + 顶部留白收紧 ================== */
        /* 顶栏是 position:absolute 浮层，Streamlit 默认给内容 6rem(96px) 顶 padding
           来避让。但我们已把顶栏工具条设成 pointer-events:none（见 B1），不再有
           点击拦截问题，故把上 padding 收到 2.5rem(40px)，页面标题不再悬空。 */
        [data-testid="stMainBlockContainer"],
        .block-container {{
            max-width: 1180px !important;
            margin-left: auto !important;
            margin-right: auto !important;
            padding-left: 2rem !important;
            padding-right: 2rem !important;
            padding-top: 2.5rem !important;
        }}

        /* ================= B3 侧边栏 ================= */
        [data-testid="stSidebar"] {{
            background: {BG};
            border-right: 1px solid {BORDER};
        }}

        /* 分组标题（ui/sidebar.py 渲染成 <strong>）：小号 / MUTED / 500 / 上方留白 */
        [data-testid="stSidebar"] [data-testid="stMarkdownContainer"] p strong {{
            font-size: {FONT_CAPTION}px;
            font-weight: 500;
            color: {MUTED};
            letter-spacing: .04em;
        }}
        [data-testid="stSidebar"] [data-testid="stMarkdownContainer"] p:has(strong) {{
            margin-top: 1.1rem;
            margin-bottom: .25rem;
        }}

        /* 导航链接：统一圆角 / 内边距 / hover 底色 */
        [data-testid="stSidebar"] [data-testid="stPageLink-NavLink"] {{
            border-radius: {RADIUS_SM}px;
            padding: 6px 10px;
            margin: 2px 0;
            color: {TEXT_2};
            transition: background-color .15s ease, color .15s ease;
        }}
        [data-testid="stSidebar"] [data-testid="stPageLink-NavLink"] span,
        [data-testid="stSidebar"] [data-testid="stPageLink-NavLink"] p {{
            color: inherit;
        }}
        [data-testid="stSidebar"] [data-testid="stPageLink-NavLink"]:hover {{
            background: {BG_APP};
            color: {TEXT};
        }}
        /* 当前页高亮：⚠️ 不能用 [aria-current="page"]。
           真机实测（Chromium+CDP）确认：本应用 app.py 用 st.navigation(position="hidden")
           + 手排 st.sidebar.page_link()，走的渲染分支**不会**输出 aria-current；
           该属性只有 st.navigation 自带导航才有。因此当前页高亮改由
           ui/sidebar.py::render_page_nav 用 st.container(key=...) 输出的
           .st-key-* 挂载点动态注入（见该函数内 _inject_current_nav_highlight）。 */

        /* ================= B4 卡片骨架（精致感主要来源） ================= */
        [data-testid="stMetric"] {{
            background: {BG};
            border: 1px solid {BORDER};
            border-radius: {RADIUS}px;
            padding: 14px 16px;
            box-shadow: {SHADOW_SM};
        }}

        [data-testid="stExpander"] {{
            border: 1px solid {BORDER} !important;
            border-radius: {RADIUS}px !important;
            background: {BG};
            box-shadow: {SHADOW_SM};
            overflow: hidden;
        }}
        /* 去掉展开器默认的双层边框 */
        [data-testid="stExpander"] details {{
            border: none !important;
            background: transparent;
        }}
        [data-testid="stExpander"] summary {{
            border: none !important;
        }}

        [data-testid="stDataFrame"],
        [data-testid="stDataFrameResizable"] {{
            border: 1px solid {BORDER};
            border-radius: {RADIUS}px;
            overflow: hidden;
        }}

        /* st.container(border=True)：1.57 无独立 testid，其圆角/描边由
           theme.baseRadius(=12px) 与 borderColor(=BORDER) 驱动；此规则仅为
           向前兼容保留（当前版本为空操作）。 */
        [data-testid="stVerticalBlockBorderWrapper"] {{
            border: 1px solid {BORDER};
            border-radius: {RADIUS}px;
            background: {BG};
        }}

        /* ================= B4b 首页快捷入口卡片（方案 B） =================
           挂载点：tabs/tab_home.py 用 st.container(key=f"quicklink-{{url_path}}")
           输出的官方 .st-key-quicklink-* 类（真机 DOM 已确认）。
           作用域限定 [data-testid="stMain"]，避免影响侧边栏导航项。
           放在 B4 之后：内容区 page_link 无既有基础规则（theme.py 里的
           stPageLink-NavLink 规则全部作用域在 Sidebar），同权重下后出现者胜。 */
        /* position: relative 使标题链接的 ::after 以整张卡为定位基准，实现整卡可点。 */
        [data-testid="stMain"] [class*="st-key-quicklink-"] {{
            position: relative;
            background: {BG};
            border: 1px solid {BORDER};
            border-radius: {RADIUS}px;
            box-shadow: {SHADOW_SM};
            padding: 14px 16px;
            min-height: 88px;
            height: 100%;
            transition: border-color .15s ease, box-shadow .15s ease, transform .15s ease;
        }}
        [data-testid="stMain"] [class*="st-key-quicklink-"]:hover {{
            border-color: {ACCENT};
            box-shadow: {SHADOW_MD};
        }}
        /* 标题：抹掉 Streamlit 默认链接外观，改成卡片标题观感 */
        [data-testid="stMain"] [class*="st-key-quicklink-"] [data-testid="stPageLink-NavLink"] {{
            padding: 0;
            margin: 0;
            background: transparent !important;
            color: {TEXT} !important;
            font-weight: 500;
        }}
        [data-testid="stMain"] [class*="st-key-quicklink-"] [data-testid="stPageLink-NavLink"] p,
        [data-testid="stMain"] [class*="st-key-quicklink-"] [data-testid="stPageLink-NavLink"] span {{
            color: inherit !important;
        }}
        [data-testid="stMain"] [class*="st-key-quicklink-"] [data-testid="stPageLink-NavLink"]:hover {{
            color: {ACCENT} !important;
        }}
        /* Streamlit 的 .stElementContainer 自带 position:relative，会成为 <a>::after 的
           定位基准（= <a> 自身大小），导致热区撑不满卡片。故在卡片内把它还原为 static，
           使最近的已定位祖先回到卡片容器（上面刚设 relative）→ ::after 才能铺满整卡。 */
        [data-testid="stMain"] [class*="st-key-quicklink-"] [data-testid="stElementContainer"] {{
            position: static;
        }}
        /* 整卡点击热区（stretched link）：<a> 保持 static，其 ::after 相对已定位的卡片
           容器 inset:0 铺满整卡；点 ::after 等价于点该 <a> → 整卡可导航。
           z-index:1 必需：说明行所在的 .stMarkdown/<p> 是 static 但在实测里会盖在
           z-index:auto 的覆盖层之上，导致点说明行不跳转；提权后整卡（含说明行）统一可点。
           代价：说明行文字被透明覆盖层压住后不可再选中/复制（已知且可接受）。 */
        [data-testid="stMain"] [class*="st-key-quicklink-"] [data-testid="stPageLink-NavLink"]::after {{
            content: "";
            position: absolute;
            inset: 0;
            border-radius: inherit;
            z-index: 1;
        }}
        /* 说明行：MUTED + 小一号字 */
        [data-testid="stMain"] [class*="st-key-quicklink-"] [data-testid="stCaptionContainer"] p {{
            color: {MUTED} !important;
            font-size: {FONT_CAPTION}px;
        }}
        /* 窄视口（≤1024px）下若某张卡的说明换行成 2 行，会把它撑到 ~104px 而其余仍是
           88px → 一行卡片下沿不齐。这里用 :has() 精确限定「含快捷入口卡的列」，把列内容层
           与 Streamlit 的 stLayoutWrapper 撑满行高；配合卡片 height:100%，使 4 卡恒等高
           （不裁文案、不缩短描述）。用 > 直接子代链，避免误伤卡片内部嵌套的 stLayoutWrapper。 */
        [data-testid="stMain"] [data-testid="stColumn"]:has([class*="st-key-quicklink-"]) > [data-testid="stVerticalBlock"],
        [data-testid="stMain"] [data-testid="stColumn"]:has([class*="st-key-quicklink-"]) > [data-testid="stVerticalBlock"] > [data-testid="stLayoutWrapper"] {{
            height: 100%;
        }}

        /* ================= B5 标题层级归一（仅主内容区） ================= */
        /* 用 [data-testid="stMain"] 作用域天然排除侧边栏；字重只用 400/500 */
        [data-testid="stMain"] h1,
        [data-testid="stMain"] h2 {{
            font-size: {FONT_H1}px;
            font-weight: 500;
            line-height: 1.35;
        }}
        [data-testid="stMain"] h3,
        [data-testid="stMain"] h4,
        [data-testid="stMain"] h5,
        [data-testid="stMain"] h6 {{
            font-size: {FONT_H2}px;
            font-weight: 500;
            line-height: 1.4;
        }}

        /* 侧边栏标题（st.sidebar.title → h1）：单独收敛，避免被上面规则误伤；
           并把侧边栏内的 h2-h6 一并压到次级字号，维持「标题>分组>链接」层次，
           防止侧边栏小标题比应用名还大而显得错位。 */
        [data-testid="stSidebar"] h1 {{
            font-size: 16px;
            font-weight: 500;
            color: {TEXT};
            padding: .25rem 0;
        }}
        [data-testid="stSidebar"] h2,
        [data-testid="stSidebar"] h3,
        [data-testid="stSidebar"] h4,
        [data-testid="stSidebar"] h5,
        [data-testid="stSidebar"] h6 {{
            font-size: {FONT_TABLE}px;
            font-weight: 500;
            color: {TEXT_2};
            margin: .55rem 0 .2rem;
        }}

        /* ================= B6 细节打磨 ================= */
        hr {{
            border: none;
            border-top: 1px solid {BORDER};
            margin: 0.9rem 0;
        }}

        /* 次级按钮：1px 描边 + 圆角，hover / 键盘聚焦时描边转主色 */
        [data-testid="stBaseButton-secondary"] {{
            border: 1px solid {BORDER};
            border-radius: {RADIUS}px;
        }}
        [data-testid="stBaseButton-secondary"]:hover,
        [data-testid="stBaseButton-secondary"]:focus-visible {{
            border-color: {ACCENT};
            color: {ACCENT};
        }}

        /* 细滚动条：轨道透明，滑块浅灰圆角，hover 加深 */
        ::-webkit-scrollbar {{
            width: 8px;
            height: 8px;
        }}
        ::-webkit-scrollbar-track {{
            background: transparent;
        }}
        ::-webkit-scrollbar-thumb {{
            background: {BORDER};
            border-radius: 8px;
        }}
        ::-webkit-scrollbar-thumb:hover {{
            background: {MUTED};
        }}

        /* 统一 focus ring（此处 ACCENT 需透明度变体，故写一次 rgba 字面量） */
        :focus-visible {{
            outline: 2px solid rgba(26,111,232,.35);
            outline-offset: 1px;
        }}
        </style>
        """,
        unsafe_allow_html=True,
    )
