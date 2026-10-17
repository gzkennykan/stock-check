@echo off
chcp 936 >nul
setlocal enabledelayedexpansion
cd /d "%~dp0"
set "PY=C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"
set "TOOL=tools\backfill_fund_flow_em.py"

echo ================================================================
echo  东财资金流回补  fund_flow_daily_em
echo  - 与同花顺 fund_flow_daily 物理隔离，本工具只写东财表
echo  - 每股约 120 个交易日；5800 只约需 2~3 小时（限流 1 秒/只）
echo  - 全程不要打开 Streamlit 应用（它会独占库文件）
echo ================================================================
echo.

if not exist "%PY%" (
    echo [err] 找不到解释器：%PY%
    pause
    exit /b 2
)

REM 东财 push2his 需直连：清空可能存在的代理变量（有则先提示，便于你判断）
if defined HTTP_PROXY echo [note] 检测到 HTTP_PROXY=%HTTP_PROXY%，已临时清空（东财需直连）
if defined HTTPS_PROXY echo [note] 检测到 HTTPS_PROXY=%HTTPS_PROXY%，已临时清空（东财需直连）
set "HTTP_PROXY="
set "HTTPS_PROXY="
set "ALL_PROXY="
set "http_proxy="
set "https_proxy="
set "all_proxy="

echo [1/5] 前置检查：数据库是否可写 ...
"%PY%" -c "import duckdb; duckdb.connect('data_cache/stock_system.duckdb', read_only=False).close()"
if errorlevel 1 (
    echo.
    echo [err] 数据库不可写。请先【关闭 Streamlit 应用】再重新双击本文件。
    pause
    exit /b 2
)
echo       通过：库可写。
echo.

echo [2/5] 试跑 5 只（--dry-run 只取数不写库）...
"%PY%" "%TOOL%" --dry-run --limit 5
if errorlevel 1 (
    echo.
    echo [err] 试跑失败 —— 看上面第一条 [FAIL] 的原因，分三种：
    echo       * ProxyError          = 还有代理/VPN 在拦，关掉系统代理或 VPN
    echo       * RemoteDisconnected  = 东财对该出口 IP 限流【最常见】
    echo                               停 2~4 小时再试，或换手机热点；不要连续重试
    echo       * KeyError / 列名不符  = 上游改版，请把报错原文发维护者
    pause
    exit /b 2
)
echo.

choice /c yn /m "[3/5] 继续真写库试跑 20 只（约 30 秒）"
if errorlevel 2 goto :full

"%PY%" "%TOOL%" --limit 20
if errorlevel 1 (
    echo [warn] 20 只试跑有失败项（退出码 !errorlevel!），可继续，但请留意是否被限流。
)
echo.

:full
choice /c yn /m "[4/5] 开始全量回补（约 2~3 小时，期间别开应用）"
if errorlevel 2 goto :verify

"%PY%" "%TOOL%" --all
set "FULL_RC=!errorlevel!"
echo.
echo 全量退出码 = !FULL_RC!   （0=全成功 4=部分失败 5=被限流熔断）
if "!FULL_RC!"=="5" (
    echo [warn] 触发熔断：大概率被限流。建议等 30 分钟以上再重跑同一命令（会跳过已入库的）。
)

choice /c yn /m "是否再跑一次补漏（断点续跑，幂等，只补缺失）"
if not errorlevel 2 (
    "%PY%" "%TOOL%" --all
)
echo.

:verify
echo [5/5] 回补结果核验
"%PY%" -c "import duckdb; c=duckdb.connect('data_cache/stock_system.duckdb', read_only=True); n=c.execute('SELECT COUNT(*) FROM fund_flow_daily_em').fetchone()[0]; d=c.execute('SELECT MIN(trade_date), MAX(trade_date) FROM fund_flow_daily_em').fetchone(); s=c.execute('SELECT COUNT(DISTINCT symbol) FROM fund_flow_daily_em').fetchone()[0]; c.close(); print('  行数     = ' + str(n)); print('  日期范围 = ' + str(d[0]) + ' ~ ' + str(d[1])); print('  股票数   = ' + str(s)); print('  每股均值 = ' + (str(round(n/s, 1)) if s else '0') + ' 行')"
echo.
echo 提示：本表为【独立表】，不参与现有打分链路；下一步用它做 IC 研究。
pause
