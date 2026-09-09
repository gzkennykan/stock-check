@echo off
title Stock Check
cd /d "%~dp0"

REM ============================================================
REM  一键可靠启动：让 Streamlit 在服务就绪后自动打开浏览器。
REM  关键：去掉 --server.headless true 并删除手动 start "" 开浏览器，
REM  避免"浏览器先连未就绪的服务"导致的 Invalid HTTP request received。
REM  保留端口清理，确保重复点击也能一次成功。
REM ============================================================

REM 清理占用 8501 的残留进程(重复启动时不用手动关后台)
for /f "tokens=5" %%p in ('netstat -ano ^| findstr ":8501" ^| findstr "LISTENING"') do taskkill /F /PID %%p >nul 2>&1
taskkill /F /IM streamlit.exe >nul 2>&1

echo 正在启动 WinnerK股票查询系统（服务就绪后会自动打开浏览器）...
streamlit run app.py --server.port 8501 --browser.gatherUsageStats false
pause
