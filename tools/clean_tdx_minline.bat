@echo off
chcp 936 >nul
setlocal enabledelayedexpansion
title 清理通达信分钟线原始文件

echo ============================================================
echo   清理通达信 1 分钟线原始文件 (.lc1)
echo   数据现状:分钟策略已证伪,minute.duckdb 已清理 —— 原始 .lc1 与库均可不保留
echo   (如需重新启用,须先从通达信「盘后数据下载」重新下载 1 分钟线并重建 minute.duckdb)
echo ============================================================
echo.
echo   *** 请先完全退出通达信/中信证券客户端，再运行本脚本 ***
echo   （客户端占用文件时 del 会静默失败）
echo.
pause

set BASE=C:\zd_zxzq_gm\vipdoc
set BEFORE=0
set AFTER=0

echo.
echo --- 删除前统计 ---
for %%M in (sh sz bj ds) do (
    if exist "%BASE%\%%M\minline" (
        for /f %%C in ('dir /b "%BASE%\%%M\minline\*.lc1" 2^>nul ^| find /c /v ""') do (
            echo   %%M\minline : %%C 个
        )
    )
)

echo.
echo --- 执行删除 ---
for %%M in (sh sz bj ds) do (
    if exist "%BASE%\%%M\minline" (
        del /f /q /a "%BASE%\%%M\minline\*.lc1"
        echo   %%M 处理完毕
    )
)

echo.
echo --- 删除后统计 ---
for %%M in (sh sz bj ds) do (
    if exist "%BASE%\%%M\minline" (
        for /f %%C in ('dir /b "%BASE%\%%M\minline\*.lc1" 2^>nul ^| find /c /v ""') do (
            echo   %%M\minline : %%C 个
        )
    )
)

echo.
echo 若上面仍显示非零，说明文件被占用 —— 请彻底退出通达信后重新运行。
echo.
pause
