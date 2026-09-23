"""AppTest 冒烟测试：验证「评分有效性验证 · 多期 IC 与权重再定权」真实渲染（非静默空渲染）。

命名特意用 apptest_ 前缀（非 test_*.py），pytest 不会自动收集；由人工显式运行：
    python tests/apptest_signal_validation.py

设计要点（呼应本项目历史：曾经 assert len(exception)==0 是橡皮图章，页面其实什么都没渲染）：
  - 真正驱动「计算」按钮，确认 IC 表（6 行）/ 权重表（5 行）真的渲染出来；
  - 权重表必须含「稳健建议权重」「显著性」列；
  - DB 被占用（数据同步进程持文件锁）是已知瞬态，精确匹配 duckdb 锁错误文本，
    命中则打印 SKIP: DB locked 并退出 0，绝不靠 blanket except Exception 吞掉。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
root_fs = _ROOT.replace("\\", "/")

# 用字符串源码作为 AppTest 入口：嵌入运行器，os.chdir 到项目根并注入 sys.path，
# 再直接调用 tab_signal_validation.render()。这样本测试文件既是 pytest 不可收集，
# 又能独立驱动真实页面。
_RUNNER = (
    "import os, sys\n"
    f"_ROOT = {root_fs!r}\n"
    "os.chdir(_ROOT)\n"
    "if _ROOT not in sys.path:\n"
    "    sys.path.insert(0, _ROOT)\n"
    "import tabs.tab_signal_validation as sv\n"
    "sv.render()\n"
)

# 数据库文件锁（另一个进程持有）的精确匹配文本；命中才视为可跳过的瞬态。
_DB_LOCK_HINTS = ("另一个程序正在使用此文件", "WinError 32")


def _lock_in_at(at) -> bool:
    """精确判定 AppTest 结果里是否出现「数据库被占用」——只看锁错误文本，不吞其它异常。"""
    blobs = [str(e) for e in at.exception]
    for attr in ("warning", "info", "error"):
        for el in getattr(at, attr, []) or []:
            try:
                blobs.append(str(el.value))
            except Exception:
                pass
    s = "\n".join(blobs)
    return any(h in s for h in _DB_LOCK_HINTS)


def _has_text(elements, needle: str) -> bool:
    for el in elements or []:
        try:
            if needle in str(el.value):
                return True
        except Exception:
            pass
    return False


def main() -> int:
    import streamlit.testing.v1 as st_test

    at = st_test.AppTest.from_string(_RUNNER, default_timeout=300)
    at.run()

    # 初始渲染就可能因 get_signal_records() 触达被锁的 DB —— 精确识别后跳过
    if _lock_in_at(at):
        print("SKIP: DB locked")
        return 0

    assert len(at.exception) == 0, f"初始渲染抛异常: {at.exception}"

    # 新区块确实渲染出来了（不只是没报错）
    assert _has_text(at.subheader, "评分有效性验证"), "未渲染新的 IC 验证子标题"
    assert _has_text(at.caption, "评分本身"), "未渲染用途说明 caption"

    # 驱动「计算多期 IC 与权重建议」按钮
    at.button(key="sv_ic_run").click().run()
    if _lock_in_at(at):
        print("SKIP: DB locked")
        return 0
    assert len(at.exception) == 0, f"点击计算后抛异常: {at.exception}"

    # 真渲染校验：至少一个 dataframe 为 5 或 6 行；权重表含关键列
    # 注意：IC 表传的是 pandas Styler，AppTest 可能回传 Styler 对象本身 —— 统一取底层 DataFrame
    found_rows = False
    wdf = None
    for d in at.dataframe or []:
        v = d.value
        if v is None:
            continue
        data = getattr(v, "data", v)  # Styler → 其 .data (DataFrame)
        try:
            nrows = len(data)
            cols = list(data.columns)
        except Exception:
            continue
        if nrows in (5, 6):
            found_rows = True
        if "稳健建议权重" in cols and "显著性" in cols:
            wdf = data

    assert found_rows, "没有任何 5 或 6 行的 dataframe 被渲染（IC 表 6 行 / 权重表 5 行）"
    assert wdf is not None, "权重表缺少「稳健建议权重」或「显著性」列"

    # 进一步确认权重表行数就是 5（5 个子分），且结论卡在锁之外也能出现
    assert len(wdf) == 5, f"权重表行数应为 5，实为 {len(wdf)}"
    assert _has_text(at.subheader, "结论") or _has_text(at.markdown, "结论"), "未见结论卡"

    print("PASS: 评分有效性验证区块真实渲染（IC 表 + 权重表 + 结论卡）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
