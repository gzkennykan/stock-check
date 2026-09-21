@echo off
REM ============================================
REM  Daily data sync for WinnerK
REM  Usage: double-click, or Windows Task Scheduler (daily 18:00)
REM
REM  ENCODING: this file is deliberately GBK + CRLF.
REM    cmd.exe decodes a .bat using the CONSOLE codepage, and a "chcp 65001"
REM    line inside the script does NOT change how the REST of the file is
REM    read. A UTF-8 .bat therefore gets mis-decoded: GBK lead bytes swallow
REM    the line break and the line tail is executed as a bogus command.
REM    Do not re-save this file as UTF-8, and do not add chcp here.
REM
REM  LOG ENCODING: logs\sync_daily.log is UTF-8.
REM    PYTHONIOENCODING forces Python's redirected output to UTF-8, so every
REM    line the :SYNC section sends to the log is ASCII. Chinese text is only
REM    printed on the interactive console, never into the log.
REM
REM  SCHEDULER INVOCATION (IMPORTANT)
REM  The scheduled task MUST pass the --scheduled argument:
REM      "D:\stock_system re\sync_daily.bat" --scheduled
REM  Reasons:
REM    1) Under the scheduler a console window IS allocated, so a bare
REM       "pause" blocks forever. The task would then never finish, and
REM       every later run would be silently skipped.
REM    2) Nobody reads stdout there, so output is appended to the log
REM       instead of being shown.
REM  Double-clicking with no arguments keeps the original behaviour.
REM

cd /d "%~dp0"

REM Python's stdout is redirected to a file in the scheduled path; force
REM UTF-8 so non-GBK characters such as emoji cannot raise UnicodeEncodeError.
set "PYTHONIOENCODING=utf-8"

if /i "%~1"=="--scheduled" goto :SCHEDULED
goto :INTERACTIVE

REM ============================================================
REM  Scheduled path: run the work with all output appended to a log
REM  Only ASCII is written here, so the log stays valid UTF-8.
REM ============================================================
:SCHEDULED
if not exist "%~dp0logs" mkdir "%~dp0logs"
REM %DATE% carries a localised weekday (non-ASCII, GBK on this machine),
REM which would corrupt the UTF-8 log. Take the numeric part only.
>> "%~dp0logs\sync_daily.log" echo.
>> "%~dp0logs\sync_daily.log" echo ======= start %DATE:~0,10% %TIME% =======
call :SYNC >> "%~dp0logs\sync_daily.log" 2>&1
set "RC=%ERRORLEVEL%"
>> "%~dp0logs\sync_daily.log" echo [exit code] %RC%
exit /b %RC%

REM ============================================================
REM  Interactive path (double-click): unchanged behaviour
REM ============================================================
:INTERACTIVE
echo.
echo ========================================
echo  股票系统 - 每日数据同步
echo  时间: %date% %time%
echo ========================================
echo.
call :SYNC
set "RC=%ERRORLEVEL%"
echo.
echo ========================================
echo  同步完成
echo ========================================
pause
exit /b %RC%

REM ============================================================
REM  The actual work. Keep this section ASCII-only: its stdout is what
REM  lands in the log.
REM ============================================================
:SYNC
REM ---- Pick a Python that actually has duckdb ----
REM 本机 PATH 上的 python 是托管版 3.13.12，没有 duckdb，直接调用会失败。
REM 所以先探测，探测失败再回退到已知可用的 3.12 全路径。
set "PY="
python -c "import duckdb" >nul 2>&1 && set "PY=python"
if not defined PY set "PY=C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"

echo [interpreter] %PY%
echo.

REM (1) 券商客户端增量同步（秒级，离线，只追加新交易日）
REM     只走增量路径。不要改成全量导入 —— daily_kline 存的是前复权价，
REM     全量导入会用原始价覆盖整条复权历史。全库重灌必须走：
REM     tools\rebuild_kline_from_tdx.py -^> build_adj_factor.py -^> materialize_qfq.py
%PY% -m data.sync --source tdx 2>&1

REM (2) 券商端没有新数据时，用 AKShare 在线补；取数基准=库内最新日（日历无关，周末自然空集）
REM     --skip-closed：周六/周日直接跳过，省掉 5000+ 只的空转 HTTP 请求
%PY% -m data.sync --source akshare -n 3 --skip-closed 2>&1

REM (3) 前复权增量刷新 —— 必须在 (1)(2) 之后
REM     daily_kline 存的是前复权价，而前复权以「最新」为锚：某只股票一旦发生
REM     新的分红/送转，整条历史都要按新锚点重算。本步补齐新交易日因子行，并
REM     重算「自上次刷新以来发生新除权」的股票。跳过这步，除权当天起该股历史即错。
%PY% tools\refresh_qfq.py 2>&1
REM (4) record today selection signals into signal_records for the post-validation loop (T+N stats)
REM     must run AFTER (3) qfq refresh: the loop uses the same qfq close basis as daily_kline
REM     idempotent: PK (signal_date, symbol, source) + INSERT OR REPLACE -> re-run adds no duplicate rows
%PY% tools\record_daily_signals.py 2>&1
exit /b %ERRORLEVEL%
