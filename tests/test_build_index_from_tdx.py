# -*- coding: utf-8 -*-
"""A5 回归护栏 —— 指数日线从本地通达信 vipdoc 离线取数（`--source tdx`）。

背景（为什么要有这个守卫）
--------------------------
`index_daily` 此前从未接进每日链路，一旦接入就必须走**离线 .day 直读**路径：
``<vipdoc>/<mkt>/lday/<market_sym>.day``，其中 ``mkt = market_sym[:2]``。

🔴 绝不能再回到 `data.tdx_reader.resolve_day_file()`：该函数先过
``is_target_stock`` 会把**指数**过滤掉；更糟的是对裸 6 位码会命中**同码个股**
（实测 ``resolve_day_file(vipdoc, "000905")`` → ``sz000905.day`` = 厦门港务，
而非中证500），历史上曾把指数点位写进 4 只个股共 4,984 行 K 线。

本文件用 ``tmp_path`` 造**合成 vipdoc**（32 字节/条的 .day），断言：
1. ``_fetch_index_full_from_tdx`` 解析出的形状 / 列 / 日期正确；
2. 路径按**市场前缀**拼接（放一个 ``sz`` 诱饵，证明读的是 ``sh``）；
3. **不走** ``resolve_day_file``（把它 monkeypatch 成「一调用就 raise」）；
4. 文件缺失时抛清晰异常（含完整路径）；
5. 缺 ``2026-06-19`` 健全性检查承重（人为塞入该休市日 → 必抛）。

全部用例**不碰生产库**：只测纯取数函数，不触发任何 DB 连接。
"""
from __future__ import annotations

import struct
from pathlib import Path

import pandas as pd
import pytest

import data.tdx_reader as tdx_reader
import tools.build_index_daily as bid

# TDX 日线单条记录：<IIIIIfII（与 data/tdx_reader.py:28 同源）
_REC = struct.Struct("<IIIIIfII")


def _pack(date_int: int, o: float, h: float, l: float, c: float,
          amount: float = 1.0e9, volume: int = 123456, rsv: int = 0) -> bytes:
    """把一条日线打包成 32 字节（价格 ×100 存 uint32）。"""
    return _REC.pack(date_int,
                     int(round(o * 100)), int(round(h * 100)),
                     int(round(l * 100)), int(round(c * 100)),
                     float(amount), int(volume), int(rsv))


def _write_day(path: Path, records: list[bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(records))
    return path


# 合成 sh000300：三根合法 K 线
_SH_ROWS = [
    _pack(20260921, 4500.0, 4545.0, 4490.0, 4539.57),
    _pack(20260922, 4540.0, 4590.0, 4530.0, 4571.20),
    _pack(20260923, 4571.0, 4600.0, 4555.0, 4588.88),
]
_EXPECTED_DATES = ["2026-09-21", "2026-09-22", "2026-09-23"]


def _make_vipdoc(root: Path) -> Path:
    """造一个合成 vipdoc：sh 放真身，sz 放诱饵（同码不同值）。"""
    _write_day(root / "sh" / "lday" / "sh000300.day", _SH_ROWS)
    _write_day(root / "sz" / "lday" / "sz000300.day",
               [_pack(20260921, 9.0, 9.5, 8.8, 9.40)])  # 诱饵：厦门港务式个股价
    return root


@pytest.fixture()
def vipdoc(tmp_path, monkeypatch):
    """合成 vipdoc + 把 get_tdx_vipdoc_path 指向它（同时挂 resolve_day_file 陷阱）。"""
    root = _make_vipdoc(tmp_path / "vipdoc")
    monkeypatch.setattr(bid, "get_tdx_vipdoc_path", lambda: root)

    def _boom(*a, **k):  # pragma: no cover - 被调用即说明回归到错误路径
        raise AssertionError(
            "tdx 取数不得调用 data.tdx_reader.resolve_day_file（指数会被过滤/撞同码个股）"
        )

    monkeypatch.setattr(tdx_reader, "resolve_day_file", _boom)
    return root


def test_parses_day_file_shape_and_dates(vipdoc):
    """形状/列/日期正确：index=DatetimeIndex 升序，含 OHLCV(+amount)。"""
    df = bid._fetch_index_full_from_tdx("sh000300")

    assert isinstance(df.index, pd.DatetimeIndex)
    assert [str(d.date()) for d in df.index] == _EXPECTED_DATES
    assert df.index.is_monotonic_increasing
    for col in ("open", "high", "low", "close", "volume"):
        assert col in df.columns, f"缺少列 {col}"
    # 价格按 /100 还原
    assert df.loc[pd.Timestamp("2026-09-23"), "close"] == pytest.approx(4588.88)
    assert df.loc[pd.Timestamp("2026-09-21"), "close"] == pytest.approx(4539.57)


def test_path_uses_market_prefix_not_sz_decoy(vipdoc):
    """路径按市场前缀拼：读到的是 sh 的真值，而不是 sz 同码诱饵。"""
    df = bid._fetch_index_full_from_tdx("sh000300")
    assert len(df) == 3, "读到了诱饵/错误文件（行数不符）"
    assert df["close"].max() > 4000, "读到的像是 sz000300 厦门港务个股价"
    # 反证：诱饵文件本身解析出来是另一个数量级
    decoy = tdx_reader.parse_day_file(vipdoc / "sz" / "lday" / "sz000300.day")
    assert decoy["close"].max() < 100


def test_does_not_use_resolve_day_file(vipdoc):
    """承重：resolve_day_file 被换成 raise，仍能跑通 → 证明根本没用它。"""
    df = bid._fetch_index_full_from_tdx("sh000300")
    assert not df.empty


def test_missing_file_raises_with_full_path(vipdoc):
    """文件缺失 → FileNotFoundError，且消息含完整 .day 路径。"""
    with pytest.raises(FileNotFoundError) as ei:
        bid._fetch_index_full_from_tdx("sh000001")
    msg = str(ei.value)
    assert "sh000001.day" in msg
    assert "sh" in msg and "lday" in msg


def test_missing_vipdoc_raises(tmp_path, monkeypatch):
    """vipdoc 根为 None → RuntimeError（清晰异常，不静默）。"""
    monkeypatch.setattr(bid, "get_tdx_vipdoc_path", lambda: None)
    with pytest.raises(RuntimeError) as ei:
        bid._fetch_index_full_from_tdx("sh000300")
    assert "vipdoc" in str(ei.value)


def test_illegal_symbol_rejected(vipdoc):
    """非法市场限定符号 → ValueError，不猜市场。"""
    with pytest.raises(ValueError):
        bid._fetch_index_full_from_tdx("000300")   # 缺市场前缀


def test_sanity_guard_rejects_holiday_probe(tmp_path, monkeypatch):
    """健全性检查承重：人为塞入 2026-06-19（端午休市）→ 必抛 RuntimeError。"""
    root = tmp_path / "vipdoc_bad"
    _write_day(root / "sh" / "lday" / "sh000300.day", [
        _pack(20260619, 4500.0, 4510.0, 4490.0, 4505.0),   # 不应存在的休市日
        _pack(20260922, 4540.0, 4590.0, 4530.0, 4571.20),
    ])
    monkeypatch.setattr(bid, "get_tdx_vipdoc_path", lambda: root)
    with pytest.raises(RuntimeError) as ei:
        bid._fetch_index_full_from_tdx("sh000300")
    assert "2026-06-19" in str(ei.value)


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    print("run via pytest")
