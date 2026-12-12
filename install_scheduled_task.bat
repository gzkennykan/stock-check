@echo off
REM ============================================
REM  创建/更新 Windows 定时任务：每日 15:30 自动同步
REM  用法：右键 -^> 以管理员身份运行
REM
REM  ENCODING: 本文件必须是 GBK + CRLF，且不能出现 chcp 命令行。
REM  cmd.exe 用「控制台代码页」解码 .bat，脚本里的 chcp 不会改变后续
REM  内容的解码方式；UTF-8 中文字节被按 GBK 解码会吞掉换行，把行劈成
REM  非法命令。详见 sync_daily.bat 头部的 ENCODING 说明。
REM
REM  本脚本从同目录的 StockSystemDailySync.xml 注册任务。
REM  不要改回旧的 schtasks 命令行写法：旧写法不传 --scheduled，
REM  并把恢复策略设成 IgnoreNew + 72 小时上限，会让任务卡死且被静默跳过。
REM ============================================

set "SCRIPT_DIR=%~dp0"
set "TASK_NAME=StockSystemDailySync"
set "XML_FILE=%SCRIPT_DIR%%TASK_NAME%.xml"

echo 正在创建定时任务: %TASK_NAME%
echo 任务定义文件: %XML_FILE%
echo.

if not exist "%XML_FILE%" goto :NO_XML

schtasks /Create /TN %TASK_NAME% /XML "%XML_FILE%" /F
if %ERRORLEVEL% NEQ 0 goto :CREATE_FAILED

echo.
echo ========================================
echo  定时任务已创建或更新
echo  任务名: %TASK_NAME%
echo  每天 18:00 自动运行，调用 tools\sync_guard.py --scheduled（看护+崩溃重试1次）
echo  管理: taskschd.msc 打开 任务计划程序库
echo ========================================
goto :END

:NO_XML
echo.
echo [失败] 找不到任务定义文件: %XML_FILE%
echo 请在项目根目录确认 StockSystemDailySync.xml 存在。
goto :END

:CREATE_FAILED
echo.
echo 创建失败，请以管理员身份重新运行此脚本。

:END
pause

