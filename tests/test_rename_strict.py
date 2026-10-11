"""M13 动态守卫 —— ``utils.rename_strict`` / ``utils.rename_tolerant`` 的缺键语义。

配套静态守卫见 ``tests/test_no_silent_rename.py``（禁止 tabs/ ui/ 出现裸 rename）。
本文件证明这两个入口**真的承重**：
  * ``rename_strict`` 对**必需键缺失**必须抛 ``KeyError``（消息含 where 与实际列名）；
  * ``rename_strict`` 对 ``optional`` 里声明的缺失键**不得**报错；
  * ``rename_tolerant`` 必须**返回**缺失键集合（供调用方渲染提示），且只重命名存在的键；
  * 承重用例 ``test_key_drift_is_caught`` 复现真实动机：中文→中文的**单位标注**键名漂移
    （``"成交净买额"`` → ``"成交净买额(亿)"``）必须被抓住，而不是静默丢单位。
"""
from __future__ import annotations

import pandas as pd
import pytest

from utils import rename_strict, rename_tolerant


def _df():
    return pd.DataFrame({
        "code": ["000001"], "name": ["平安银行"],
        "price": [10.0], "pct_change": [1.5],
    })


# ─────────────────── rename_strict ───────────────────

def test_rename_strict_renames_all_keys():
    out = rename_strict(_df(), {"code": "代码", "name": "名称"}, where="t")
    assert list(out.columns) == ["代码", "名称", "price", "pct_change"]
    assert out["代码"].tolist() == ["000001"]
    assert out["名称"].tolist() == ["平安银行"]


def test_rename_strict_raises_on_missing_required():
    with pytest.raises(KeyError) as ei:
        rename_strict(_df(), {"code": "代码", "symbol": "代码"}, where="tabs/x.py:9")
    msg = str(ei.value)
    assert "symbol" in msg, "错误消息必须点名缺失的键"
    assert "tabs/x.py:9" in msg, "错误消息必须带上 where 定位"
    assert "code" in msg, "错误消息必须列出实际列名，便于排查"


def test_rename_strict_allows_declared_optional():
    """optional 中声明的键缺失时不得报错，且该键保持不存在的状态。"""
    out = rename_strict(
        _df(),
        {"code": "代码", "industry": "行业", "break_count": "炸板"},
        where="t",
        optional={"industry", "break_count"},
    )
    assert "代码" in out.columns
    assert "行业" not in out.columns       # 缺失的可选键不凭空造列
    assert "炸板" not in out.columns


def test_rename_strict_partial_optional_still_raises():
    """只声明了一部分可选 → 未声明的必需键缺失仍必须报错（不许一 optional 遮百丑）。"""
    with pytest.raises(KeyError) as ei:
        rename_strict(
            _df(),
            {"code": "代码", "industry": "行业", "symbol": "符号"},
            where="t",
            optional={"industry"},
        )
    assert "symbol" in str(ei.value)


def test_rename_strict_does_not_mutate_input():
    df = _df()
    rename_strict(df, {"code": "代码"}, where="t")
    assert list(df.columns) == ["code", "name", "price", "pct_change"]


def test_rename_strict_empty_mapping_ok():
    df = _df()
    out = rename_strict(df, {}, where="t")
    assert list(out.columns) == list(df.columns)


# ─────────────────── rename_tolerant ───────────────────

def test_rename_tolerant_returns_missing_and_renames_rest():
    out, missing = rename_tolerant(
        _df(), {"code": "代码", "industry": "行业"}, where="t"
    )
    assert "代码" in out.columns
    assert "industry" not in out.columns
    assert missing == ["industry"]


def test_rename_tolerant_no_missing():
    out, missing = rename_tolerant(_df(), {"code": "代码"}, where="t")
    assert "代码" in out.columns
    assert missing == []


def test_rename_tolerant_does_not_mutate_input():
    df = _df()
    rename_tolerant(df, {"code": "代码"}, where="t")
    assert list(df.columns) == ["code", "name", "price", "pct_change"]


# ─────────────────── 承重：真实动机（单位标注漂移） ───────────────────

def test_key_drift_is_caught():
    """承重用例：中文→中文的**单位标注**键名漂移必须被抓住。

    场景：展示层声明把 ``"成交净买额"`` 改名为 ``"成交净买额(亿)"``，但上游某天把列名改成了
    ``"成交净买额(元)"``。旧写法（裸 rename）会**静默跳过** → 列名仍是 ``"成交净买额(元)"``，
    用户把「元」读成「亿」（差 1e8 倍）。rename_strict 必须报错。
    """
    df = pd.DataFrame({"code": ["000001"], "成交净买额(元)": [12345678.0]})
    with pytest.raises(KeyError) as ei:
        rename_strict(df, {"成交净买额": "成交净买额(亿)"}, where="tabs/tab12_northbound.py:131")
    assert "成交净买额" in str(ei.value)


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    print(rename_strict(_df(), {"code": "代码"}, where="manual"))
