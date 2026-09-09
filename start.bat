@echo off
title Stock Check
cd /d "%~dp0"

REM ============================================================
REM  One-click reliable launch.
REM  Streamlit opens the browser itself once the server is ready
REM  (no --server.headless true, no manual browser-open -> no race).
REM  Clean up stale process on port 8501 so repeated clicks work.
REM  NOTE: keep this file ASCII-only (English comments). cmd reads
REM  .bat as GBK; UTF-8 Chinese comments break parsing -> no response.
REM ============================================================

for /f "tokens=5" %%p in ('netstat -ano ^| findstr ":8501" ^| findstr "LISTENING"') do taskkill /F /PID %%p >nul 2>&1
taskkill /F /IM streamlit.exe >nul 2>&1

echo Starting WinnerK ... (browser will open automatically when ready)
streamlit run app.py --server.port 8501 --browser.gatherUsageStats false
pause
