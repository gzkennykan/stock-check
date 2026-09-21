"""行业 + 市值中性化（给实时评分用）。

为什么需要
----------
两个实时评分（顺势分 / 埋伏分）都建立在**横截面分位**上，因此天然带着两个暴露：

- **行业**：同一行业内的股票共享基本面驱动（电力设备整体景气时全行业资金流入都强），
  全市场横截面分位会把「这个行业今天都强」误判成「这只股票强」；
- **市值**：大市值股票资金流入的**绝对值**大、换手率天然低、波动小。即使资金档已经改用
  size-neutral 的「流量 / 市值」比值，残余的市值暴露仍会系统性地抬高或压低某些档。

做法
----
对分数 ``s`` 做一次 OLS：``s ~ 常数 + 行业哑变量 + log10(市值)``，取**残差**。
残差 = 扣掉「行业平均 + 市值趋势」之后剩下的个股特有部分，即中性分。
最后把残差按横截面百分位映射回 0-100，与原始分同量纲、同 UI 语义（原始分本身也是
0-100，且各档就是百分位打分，口径一致）。

两个刻意的设计选择
------------------
1. **用百分位映射而不是线性缩放**：残差含极值，线性缩放会被少数异常值压缩动态范围；
   百分位对单调变换不变，稳健。
2. **不把小组并进「其它」**：行业成员数很少（如 3 只）的组，其组均值由少数样本估计，
   残差会趋近 0 → 中性分趋近 50。这是**如实反映「该组样本不足以区分个股」**，
   强行合并成一个杂类「其它」反而会让互不相关的行业共享同一个均值，更失真。

已知限制
--------
``industry`` 目前来自实时快照的行业字段，**不带日期维度**（`industry_stocks` 无
point-in-time），所以历史回看时会用到今天的行业分类 —— 这是本项目已登记的遗留问题
（TECH_NOTES「行业前视」），本模块不引入新的前视，但也不修复它。
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

__all__ = ["NeutralizeResult", "neutralize_score", "neutralize_series"]

_UNKNOWN_INDUSTRY = "未知"


@dataclass
class NeutralizeResult:
    """中性化结果与元信息（元信息用于 UI caption 与测试断言）。"""

    score: pd.Series
    used_industry: bool = False
    used_size: bool = False
    n_industry_groups: int = 0
    n_rows: int = 0
    n_fitted: int = 0
    dropped: list[str] = field(default_factory=list)

    def describe(self) -> str:
        """人话描述本次中性化实际生效的项（供 UI 显示，避免「以为开了其实没开」）。"""
        parts = []
        parts.append(f"行业({self.n_industry_groups}组)" if self.used_industry else "行业(未启用)")
        parts.append("市值" if self.used_size else "市值(未启用)")
        s = " + ".join(parts)
        if self.dropped:
            s += f"；降级: {', '.join(self.dropped)}"
        return s


def _clean_industry(df: pd.DataFrame, industry_col: str) -> pd.Series:
    """行业列清洗：空/NaN/字符串 'nan' 一律归到「未知」组，不做丢弃。"""
    s = df[industry_col].astype("string").str.strip()
    s = s.replace({"nan": _UNKNOWN_INDUSTRY, "None": _UNKNOWN_INDUSTRY,
                   "": _UNKNOWN_INDUSTRY, "<NA>": _UNKNOWN_INDUSTRY})
    return s.fillna(_UNKNOWN_INDUSTRY).astype(str)


def _build_design(df: pd.DataFrame, *, industry_col: str, size_col: str,
                  by_industry: bool, by_size: bool):
    """构造设计矩阵，返回 (X, names, used_industry, used_size, n_groups, dropped)。"""
    n = len(df)
    dropped: list[str] = []
    cols = [np.ones(n)]
    names = ["const"]

    used_size = False
    if by_size:
        if size_col and size_col in df.columns:
            mc = pd.to_numeric(df[size_col], errors="coerce")
            finite = mc.where(np.isfinite(mc) & (mc > 0))
            if finite.notna().sum() >= 10:
                log_size = np.log10(finite)
                # 缺失市值用当期中位数填充：既不让该行掉出回归，也不让它主导斜率
                log_size = log_size.fillna(log_size.median())
                cols.append(log_size.to_numpy(dtype=float))
                names.append("log_size")
                used_size = True
            else:
                dropped.append(f"市值列 {size_col} 有效值不足")
        else:
            dropped.append(f"缺列 {size_col}")
    else:
        dropped.append("市值中性化被关闭")

    used_industry = False
    n_groups = 0
    if by_industry:
        if industry_col and industry_col in df.columns:
            ind = _clean_industry(df, industry_col)
            n_groups = int(ind.nunique())
            if n_groups >= 2:
                dummies = pd.get_dummies(ind, prefix="ind", drop_first=True, dtype=float)
                for c in dummies.columns:
                    cols.append(dummies[c].to_numpy(dtype=float))
                    names.append(c)
                used_industry = True
            else:
                dropped.append(f"行业列 {industry_col} 只有一个取值")
        else:
            dropped.append(f"缺列 {industry_col}")
    else:
        dropped.append("行业中性化被关闭")

    return np.column_stack(cols), names, used_industry, used_size, n_groups, dropped


def neutralize_score(s: pd.Series, df: pd.DataFrame, *,
                     industry_col: str = "industry",
                     size_col: str = "market_cap",
                     by_industry: bool = True,
                     by_size: bool = True) -> NeutralizeResult:
    """对横截面分数做行业 + 市值中性化，返回 0-100 中性分。

    参数
    ----
    s : pd.Series
        横截面分数（0-100），索引须与 ``df`` 对齐（不一致时按 ``df.index`` 重对齐）。
    df : pd.DataFrame
        同一横截面，须含行业列与市值列。
    by_industry / by_size : bool
        是否启用对应中性化项。**两项都不可用时**返回原始分数的百分位排名（等价的
        单调变换，不做伪中性化），并在 ``dropped`` 里说明原因。

    返回
    ----
    NeutralizeResult.score : pd.Series
        0-100 中性分。原始分数缺失的行填 50（中性），不填 0（0 会把它打成最差，属隐性偏差）。
    """
    if not isinstance(s, pd.Series):
        s = pd.Series(s, index=df.index)
    s = s.reindex(df.index)

    n_rows = len(df)
    X, _names, used_ind, used_size, n_groups, dropped = _build_design(
        df, industry_col=industry_col, size_col=size_col,
        by_industry=by_industry, by_size=by_size,
    )

    y = pd.to_numeric(s, errors="coerce").astype(float)
    valid = y.notna()

    # 设计矩阵只有常数项 → 没有可中性化的维度：如实用百分位排名（信息无损的单调变换）
    if X.shape[1] <= 1:
        out = y.rank(pct=True, method="average") * 100.0
        return NeutralizeResult(
            score=out.fillna(50.0),
            used_industry=False, used_size=False,
            n_industry_groups=n_groups, n_rows=n_rows, n_fitted=int(valid.sum()),
            dropped=dropped or ["无可用的中性化维度"],
        )

    if int(valid.sum()) <= X.shape[1]:
        # 样本不足以估计回归系数：不做伪中性化，退回百分位排名并说明
        out = y.rank(pct=True, method="average") * 100.0
        return NeutralizeResult(
            score=out.fillna(50.0),
            used_industry=False, used_size=False,
            n_industry_groups=n_groups, n_rows=n_rows, n_fitted=int(valid.sum()),
            dropped=dropped + [f"有效样本 {int(valid.sum())} ≤ 参数个数 {X.shape[1]}"],
        )

    Xv = X[valid.to_numpy()]
    yv = y.to_numpy()[valid.to_numpy()]
    # lstsq 对秩亏稳健（行业哑变量 drop_first 后仍可能与常数项共线）
    beta, _res, _rank, _sv = np.linalg.lstsq(Xv, yv, rcond=None)
    resid_v = yv - Xv @ beta

    resid = pd.Series(np.nan, index=df.index, dtype=float)
    resid.loc[valid] = resid_v

    score = resid.rank(pct=True, method="average") * 100.0
    return NeutralizeResult(
        score=score.fillna(50.0),
        used_industry=used_ind, used_size=used_size,
        n_industry_groups=n_groups, n_rows=n_rows, n_fitted=int(valid.sum()),
        dropped=dropped,
    )


def neutralize_series(s: pd.Series, df: pd.DataFrame, **kwargs) -> pd.Series:
    """``neutralize_score`` 的薄封装，只要分数不要元信息。"""
    return neutralize_score(s, df, **kwargs).score
