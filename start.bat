@echo off
title Stock Check
cd /d "%~dp0"

REM ============================================================
REM  一键可靠启动：清残留 -> 起 server -> 等就绪 -> 开浏览器
REM  解决首启失败("Invalid HTTP request received"): 浏览器只在 server
REM  健康后就绪后才打开, 且自动清理占用 8501 的残留进程。
REM ============================================================

echo [1/3] 清理占用 8501 的残留 Streamlit 进程...
for /f "tokens=5" %%p in ('netstat -ano ^| findstr ":8501" ^| findstr "LISTENING"') do (
    taskkill /F /PID %%p >nul 2>&1
)
taskkill /F /IM streamlit.exe >nul 2>&1

echo [2/3] 启动 Streamlit 服务器 (日志看 "WinnerK Server" 窗口)...
start "WinnerK Server" /min cmd /c "streamlit run app.py --server.port 8501 --server.headless true --browser.gatherUsageStats false"

echo [3/3] 等待服务器就绪...
set /a tries=0
:wait
set /a tries+=1
timeout /t 1 /nobreak >nul
curl -s http://localhost:8501/_stcore/health 2>nul | findstr /i "ok" >nul
if not errorlevel 1 goto ready
if %tries% lss 40 goto wait

echo 服务器 40 秒内未就绪，请查看 "WinnerK Server" 窗口的错误信息。
pause
exit /b

:ready
echo 服务器已就绪，正在打开浏览器...
start "" http://localhost:8501
pause
