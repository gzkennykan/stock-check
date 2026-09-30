@echo off
REM ============================================
REM  Daily order plan generator - double click to run
REM
REM  ENCODING: this file MUST stay GBK + CRLF.
REM    cmd.exe decodes a .bat using the CONSOLE codepage; a UTF-8 .bat gets
REM    mis-decoded (GBK lead bytes swallow the line break and the line tail
REM    is executed as a bogus command). Do not re-save this file as UTF-8.
REM
REM  USAGE:
REM    double-click              read-only plan (slots = DEFAULT_SLOTS, default 200)
REM    gen_orders.bat --slots 50          change position slots
REM    gen_orders.bat --init-cash 300000  change initial capital
REM    gen_orders.bat --commit            write this plan as PENDING orders (filled next run)
REM    gen_orders.bat --reset             clear the paper trade_ledger (careful)
REM ============================================

cd /d "%~dp0"

REM Python's stdout may contain non-GBK chars; force UTF-8.
set "PYTHONIOENCODING=utf-8"

REM The python on PATH is the managed 3.13 build WITHOUT duckdb.
REM Probe it, and fall back to the known-good 3.12 full path.
set "PY="
python -c "import duckdb" >nul 2>&1 && set "PY=python"
if not defined PY set "PY=C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"

echo.
echo ========================================
echo   WinnerK - daily order plan
echo   %date% %time%
echo ========================================
echo.
echo [interpreter] %PY%
echo.

if not "%~1"=="" goto :WITHARGS
%PY% tools\gen_daily_orders.py
goto :DONE

:WITHARGS
%PY% tools\gen_daily_orders.py %*

:DONE
echo.
echo ========================================
echo  buy  list -> backtest\_orders_buy_*.csv
echo  sell list -> backtest\_orders_sell_*.csv
echo ========================================
pause
