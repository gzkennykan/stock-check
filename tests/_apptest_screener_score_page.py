"""AppTest 驱动页：用离线缓存预置 session_state，真实调用 tab_screener.render() 走顺势榜/埋伏榜路径。

不直接连实时数据，避免网络依赖；用 data_cache/_combined_cache.csv 的真实快照切片离线验证
两个新榜的渲染路径不抛异常（含 compute_trend_score / compute_ambush_score 计算与 st.dataframe 渲染）。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import pandas as pd
import tabs.tab_screener as ts

_cache = os.path.join(_ROOT, "data_cache", "_combined_cache.csv")
if os.path.exists(_cache):
    df = pd.read_csv(_cache).head(300)
    # 通过环境变量选榜：trend=顺势榜 / ambush=埋伏榜
    mode = os.environ.get("SCREEN_MODE", "trend")
    ts.st.session_state["sc_combined"] = df
    ts.st.session_state["sc_mode"] = ("🚀 顺势榜" if mode == "trend" else "🪤 埋伏榜")
    ts.render()
