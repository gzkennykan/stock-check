@echo off
chcp 65001 >nul
REM ============================================
REM  Daily data sync for WinnerK
REM  Usage: double-click, or add to Windows Task Scheduler (daily 15:30)
REM  NOTE: keep REM comments ASCII-only (cmd parses .bat as GBK;
REM        non-ASCII comments can break parsing). Chinese only in echo.
REM ============================================

cd /d "%~dp0"

echo.
echo ========================================
echo  股票系统 - 每日数据同步
echo  时间: %date% %time%
echo ========================================
echo.

REM ---- Pick a Python that actually has duckdb ----
REM 本机 PATH 上的 python 是托管版 3.13.12，**没有 duckdb**，直接调用会失败。
REM 所以先探测，探测失败再回退到已知可用的 3.12 全路径。
set "PY="
python -c "import duckdb" >nul 2>&1 && set "PY=python"
if not defined PY set "PY=C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"

echo 使用解释器: %PY%
echo.

REM (1) 券商客户端增量同步（秒级，离线，只追加新交易日）
REM     只走增量路径。**不要**改成全量导入 —— daily_kline 存的是前复权价，
REM     全量导入会用原始价覆盖整条复权历史。全库重灌必须走：
REM     tools\rebuild_kline_from_tdx.py -^> build_adj_factor.py -^> materialize_qfq.py
%PY% -m data.sync --source tdx 2>&1

REM (2) 券商端没有新数据时，用 AKShare 在线补最近 3 天
%PY% -m data.sync --source akshare -n 3 2>&1

REM (3) 前复权增量刷新 —— 必须在 (1)(2) 之后
REM     daily_kline 存的是前复权价，而前复权以「最新」为锚：某只股票一旦发生
REM     新的分红/送转，整条历史都要按新锚点重算。本步补齐新交易日因子行，并
REM     重算「自上次刷新以来发生新除权」的股票。跳过这步，除权当天起该股历史即错。
%PY% tools\refresh_qfq.py 2>&1

echo.
echo ========================================
echo  同步完成
echo ========================================
pause
