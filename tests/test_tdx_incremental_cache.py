"""增量同步「无变化短路」指纹缓存回归测试 + 启动锁重试预算测试。

覆盖 AppTest 覆盖不到的核心逻辑：import_vipdoc_to_db_incremental 的短路判定。
用 monkeypatch 隔离 DuckDB（不建真连接、不依赖网络），仅用临时目录里的假 .day 文件。

要点：
  * no-change：指纹未变且库中已有数据 → 跳过读文件；imported/skipped 语义不变。
  * new-data：文件变化 → 正常识别并入库（不误跳过）；随后再次运行 → 短路。
  * 兜底：缓存损坏 / 缓存删除 / 版本不符 / vipdoc 路径变化 → 一律降级为全量读。
  * 复用 app.py 的 _LOCK_RETRY_DELAYS 预算 ≤3s（防 15s 放大器回归）。
"""
import ast
import json
import os
import struct
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import config  # noqa: E402
import data.database as dbmod  # noqa: E402
import data.tdx_reader as tdxr  # noqa: E402

TDX_DAY_SIZE = 32
_FMT = "<IIIIIfII"


def _rec(date: int, o: float, h: float, l: float, c: float, vol: int = 100) -> bytes:
    """构造一条合法 .day 记录（价格 ×100 存整数）。"""
    return struct.pack(_FMT, date, int(o * 100), int(h * 100),
                       int(l * 100), int(c * 100), 1000.0, vol, 0)


def _write_day(path: Path, records: list[bytes]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(records))


@pytest.fixture
def env(tmp_path, monkeypatch):
    """隔离环境：缓存落到 tmp_path；DB 访问全部打桩；统计文件读取次数。"""
    # 指纹缓存写到临时目录（避免污染真实 data_cache）
    monkeypatch.setattr(config, "DATA_DIR", tmp_path, raising=False)

    state = {"latest": {}, "inserts": []}
    # is_target_stock 现为 (symbol, market=None) 双参数签名，此处放行所有代码
    monkeypatch.setattr(dbmod, "is_target_stock", lambda s, market=None: True)

    def _fake_latest():
        return dict(state["latest"])

    def _fake_insert(sym, df, source="tdx"):
        state["inserts"].append((sym, len(df)))
        state["latest"][sym] = str(df.index.max().date())
        return len(df)

    def _fake_insert_batch(records):
        """批量写入口（insert_kline 的收敛版）：逐条登记，语义与逐只插入一致。

        自 Step 2b 起 import_vipdoc_to_db_incremental 改为「先收集后批量写」，
        主路径调用 insert_kline_batch；insert_kline 仅作为批量失败时的回退。
        两者都打桩，测试仍在验证同一件事：短路判定 + 有变化才入库。
        """
        total = 0
        for rec in records:
            sym = rec["symbol"]
            df = rec["df"]
            state["inserts"].append((sym, len(df)))
            state["latest"][sym] = str(df.index.max().date())
            total += len(df)
        return total

    monkeypatch.setattr(dbmod, "get_all_latest_dates", _fake_latest)
    monkeypatch.setattr(dbmod, "insert_kline", _fake_insert)
    monkeypatch.setattr(dbmod, "insert_kline_batch", _fake_insert_batch)

    counts = {"tail": 0, "full": 0}
    _orig_tail = tdxr.parse_day_file_tail
    _orig_full = tdxr.parse_day_file

    def _c_tail(path, n_records=5):
        counts["tail"] += 1
        return _orig_tail(path, n_records)

    def _c_full(path):
        counts["full"] += 1
        return _orig_full(path)

    monkeypatch.setattr(tdxr, "parse_day_file_tail", _c_tail)
    monkeypatch.setattr(tdxr, "parse_day_file", _c_full)

    # 默认 vipdoc：sh600000 两条记录
    root = tmp_path / "vipdoc"
    day = root / "sh" / "lday" / "sh600000.day"
    _write_day(day, [_rec(20250101, 10, 11, 9, 10.5), _rec(20250102, 10.5, 12, 10, 11.8)])

    return SimpleNamespace(root=root, day=day, state=state, counts=counts,
                           tmp_path=tmp_path)


# ────────────────────────── scan_vipdoc 指纹 ──────────────────────────

def test_scan_vipdoc_includes_mtime_and_size(env):
    """scan_vipdoc 必须带 mtime_ns / size（短路判定的基础）。"""
    files = tdxr.scan_vipdoc(str(env.root))
    assert len(files) == 1
    f = files[0]
    assert f["symbol"] == "600000" and f["market"] == "sh"
    assert isinstance(f["mtime_ns"], int) and f["mtime_ns"] > 0
    assert f["size"] == TDX_DAY_SIZE * 2


# ────────────────────────── no-change 短路 ──────────────────────────

def test_no_change_short_circuits_and_cache_created(env):
    env.state["latest"]["600000"] = "2025-01-02"  # 库中已最新

    r1 = tdxr.import_vipdoc_to_db_incremental(str(env.root))
    assert r1 == {"imported": 0, "stocks": [], "errors": [], "skipped": 1}
    assert env.counts["tail"] == 1, "首次无缓存必须全量读一次"

    cache_file = env.tmp_path / "tdx_scan_cache.json"
    assert cache_file.exists()
    cached = json.loads(cache_file.read_text(encoding="utf-8"))
    assert cached["version"] == tdxr._SCAN_CACHE_VERSION
    assert "sh/lday/sh600000.day" in cached["files"], cached["files"]

    # 第二次：指纹未变 → 短路，不再读文件
    r2 = tdxr.import_vipdoc_to_db_incremental(str(env.root))
    assert r2 == {"imported": 0, "stocks": [], "errors": [], "skipped": 1}
    assert env.counts["tail"] == 1, "短路后不应再读任何文件"


def test_cross_market_same_code_get_distinct_keys(env):
    """同一 6 位代码在沪深各有一文件（sh000001 / sz000001）→ 缓存键须按路径区分，
    否则二者互相覆盖，其中一份每次都被重读（曾用 symbol 做键时实测 46 份被重读）。"""
    env.state["latest"]["600000"] = "2025-01-02"
    env.state["latest"]["000001"] = "2025-01-02"
    _write_day(env.root / "sh" / "lday" / "sh000001.day",
               [_rec(20250101, 10, 11, 9, 10.5), _rec(20250102, 10.5, 12, 10, 11.8)])
    _write_day(env.root / "sz" / "lday" / "sz000001.day",
               [_rec(20250101, 20, 21, 19, 20.5), _rec(20250102, 20.5, 22, 20, 21.8)])

    r1 = tdxr.import_vipdoc_to_db_incremental(str(env.root))
    assert r1["skipped"] == 3 and env.counts["tail"] == 3
    cached = json.loads((env.tmp_path / "tdx_scan_cache.json").read_text(encoding="utf-8"))
    assert {"sh/lday/sh000001.day", "sz/lday/sz000001.day"} <= set(cached["files"].keys())

    r2 = tdxr.import_vipdoc_to_db_incremental(str(env.root))
    assert r2["skipped"] == 3
    assert env.counts["tail"] == 3, "沪深同代码各为一键，第二次必须全部短路、零重读"


# ────────────────────────── new-data 识别（关键） ──────────────────────────

def test_new_data_detected_then_short_circuited(env):
    env.state["latest"]["600000"] = "2025-01-02"
    tdxr.import_vipdoc_to_db_incremental(str(env.root))
    assert env.counts["tail"] == 1

    # 追加一条新交易日记录 → size 与 mtime 均变化
    with open(env.day, "ab") as fh:
        fh.write(_rec(20250103, 11.8, 12.5, 11.5, 12.2))

    r2 = tdxr.import_vipdoc_to_db_incremental(str(env.root))
    assert r2["imported"] == 1, f"新数据必须被识别，实际 {r2}"
    assert r2["skipped"] == 0 and r2["errors"] == []
    assert env.counts["tail"] == 2, "文件变化必须重新读取"
    assert env.state["inserts"][-1] == ("600000", 1)
    assert r2["stocks"][0]["end"] == "2025-01-03"

    # 再次运行：指纹已更新 → 短路
    r3 = tdxr.import_vipdoc_to_db_incremental(str(env.root))
    assert r3["imported"] == 0 and r3["skipped"] == 1
    assert env.counts["tail"] == 2, "入库后应短路，不再读"


def test_new_stock_without_db_data_is_read_even_if_fingerprint_unchanged(env):
    """库中完全没有该股票 → 即使指纹与缓存一致，也必须读（全量），不得短路。"""
    env.state["latest"]["600000"] = "2025-01-02"
    tdxr.import_vipdoc_to_db_incremental(str(env.root))  # 建缓存
    assert env.counts["tail"] == 1

    env.state["latest"].clear()  # 模拟 DB 被清空/该股票数据丢失
    r = tdxr.import_vipdoc_to_db_incremental(str(env.root))
    assert env.counts["full"] == 1, "无 DB 数据时必须走全量读"
    assert r["imported"] == 1  # 全量入库


# ────────────────────────── 兜底：必须降级为全量 ──────────────────────────

def test_corrupt_cache_falls_back_to_full_read(env):
    env.state["latest"]["600000"] = "2025-01-02"
    (env.tmp_path / "tdx_scan_cache.json").write_text(
        "{ this is not valid json", encoding="utf-8")

    r = tdxr.import_vipdoc_to_db_incremental(str(env.root))
    assert r["skipped"] == 1 and r["errors"] == []
    assert env.counts["tail"] == 1, "缓存损坏必须全量读，而非静默跳过"


def test_missing_cache_falls_back_to_full_read(env):
    env.state["latest"]["600000"] = "2025-01-02"
    assert not (env.tmp_path / "tdx_scan_cache.json").exists()

    r = tdxr.import_vipdoc_to_db_incremental(str(env.root))
    assert r["skipped"] == 1
    assert env.counts["tail"] == 1


def test_cache_version_mismatch_falls_back_to_full_read(env):
    env.state["latest"]["600000"] = "2025-01-02"
    (env.tmp_path / "tdx_scan_cache.json").write_text(json.dumps({
        "version": 999,
        "vipdoc_root": str(env.root),
        "files": {"600000": [0, 0]},
    }), encoding="utf-8")

    r = tdxr.import_vipdoc_to_db_incremental(str(env.root))
    assert r["skipped"] == 1
    assert env.counts["tail"] == 1, "版本不符必须全量读"


def test_vipdoc_path_change_falls_back_to_full_read(env):
    env.state["latest"]["600000"] = "2025-01-02"
    tdxr.import_vipdoc_to_db_incremental(str(env.root))
    assert env.counts["tail"] == 1

    # 新根目录，文件内容/大小/mtime 与旧文件**完全一致**（指纹相同）
    root2 = env.tmp_path / "vipdoc2"
    day2 = root2 / "sh" / "lday" / "sh600000.day"
    day2.parent.mkdir(parents=True, exist_ok=True)
    day2.write_bytes(env.day.read_bytes())
    st = env.day.stat()
    os.utime(day2, ns=(st.st_atime_ns, st.st_mtime_ns))

    r = tdxr.import_vipdoc_to_db_incremental(str(root2))
    assert env.counts["tail"] == 2, "vipdoc 路径变化必须全量读（缓存按路径隔离）"
    assert r["skipped"] == 1


def test_removed_file_pruned_from_cache_without_error(env):
    env.state["latest"]["600000"] = "2025-01-02"
    day2 = env.root / "sh" / "lday" / "sh600001.day"
    _write_day(day2, [_rec(20250101, 5, 6, 4, 5.5)])
    env.state["latest"]["600001"] = "2025-01-01"

    r1 = tdxr.import_vipdoc_to_db_incremental(str(env.root))
    assert r1["skipped"] == 2 and r1["errors"] == []
    cached = json.loads((env.tmp_path / "tdx_scan_cache.json").read_text(encoding="utf-8"))
    assert set(cached["files"].keys()) == {"sh/lday/sh600000.day", "sh/lday/sh600001.day"}

    day2.unlink()  # 文件被删除
    r2 = tdxr.import_vipdoc_to_db_incremental(str(env.root))
    assert r2["skipped"] == 1 and r2["errors"] == [], f"删文件不应报错: {r2}"
    cached2 = json.loads((env.tmp_path / "tdx_scan_cache.json").read_text(encoding="utf-8"))
    assert set(cached2["files"].keys()) == {"sh/lday/sh600000.day"}, "消失的文件应从缓存中剔除"


def test_atomic_save_leaves_no_tmp_file(env):
    env.state["latest"]["600000"] = "2025-01-02"
    tdxr.import_vipdoc_to_db_incremental(str(env.root))
    leftovers = [p.name for p in env.tmp_path.glob("tdx_scan_cache.json.*.tmp")]
    assert leftovers == [], f"原子写入不应残留临时文件: {leftovers}"


# ────────────────────────── 锁重试预算（app.py 源级校验） ──────────────────────────

def test_lock_retry_budget_within_3s():
    """app.py 的启动锁重试总睡眠必须 ≤3s（防 15s 放大器回归）。"""
    src = (_ROOT / "app.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    delays = None
    for node in tree.body:
        targets = []
        if isinstance(node, ast.Assign):
            targets = [t for t in node.targets if isinstance(t, ast.Name)]
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target]
        for t in targets:
            if t.id == "_LOCK_RETRY_DELAYS":
                delays = ast.literal_eval(node.value)

    assert delays is not None, "app.py 缺少 _LOCK_RETRY_DELAYS 常量"
    assert len(delays) >= 1, f"_LOCK_RETRY_DELAYS={delays}"
    assert sum(delays) <= 3.0, f"锁重试总睡眠 {sum(delays)}s 应 ≤3s"
    assert all(d > 0 for d in delays), f"延迟必须为正: {delays}"
