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
REM 确定性优先：已知可用解释器（有 duckdb 1.5.4）放在最前。
REM 原逻辑先探 PATH 的 python —— 但 PATH 在 shell 与计划任务里不一致，
REM 可能选到没有 duckdb 的托管 3.13（2026-10-20 18:00 即在等锁时崩于 GIL fatal）。
set "PY=C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"
if not exist "%PY%" set "PY="
if not defined PY python -c "import duckdb" >nul 2>&1 && set "PY=python"
if not defined PY set "PY=python"

echo [interpreter] %PY%
echo.

REM (0) 前置自检：确认数据库可写打开，避免「应用常驻独占库」导致整条链路静默失败
REM     背景：data/database.py 的 get_connection() 是进程级单例且 close() 为 no-op，
REM     即使调用方传 read_only=True，它也是以 read_only=False 打开——于是 Streamlit
REM     应用从启动到关闭全程独占 data_cache\stock_system.duckdb（DuckDB 单写者）。
REM     计划任务 18:00 触发本脚本时用户很可能正开着应用，第一步即锁冲突；而本文件每步后
REM     都 errorlevel fail-fast，于是后续步骤（record_daily_signals / gen_daily_orders）
REM     全不跑，当天数据静默丢失。
REM     本步只探测不写库（真连接试打开后立刻 close）：被独占时最长等 1800s、每 60s 重试，
REM     用户关掉应用后自愈；超时退出码 5、库缺失/损坏退出码 6，均由下面 errorlevel 拦下。
set "STEP=(0) preflight_db"
%PY% tools\preflight_db.py 2>&1
if errorlevel 1 goto :SYNC_FAIL

REM (0.2) 上游 .day 新鲜度：确认通达信已下载到今日，再动数据库
REM     背景（2026-10-23 实例）：计划任务 18:00 启动，用户 18:02 才下载完盘后数据，
REM     data.sync 边下边读，当日最终只入库 1,058 行（正常约 5,219），
REM     链尾却仍是 [exit code] 0 ---- 静默的半包数据，比直接报错危险得多。
REM     判据：指数 .day（sh000001/sz399001/sz399006）末根 bar 不早于今日，取最小值。
REM     用指数不用个股：指数每交易日必有 bar，个股会停牌/退市，用个股必误报。
REM     行为：有界等待 1800s（每 30s 重试）；仍陈旧则退出码 4 拦下整条链，
REM     宁可不写，也不写不完整的一天。周末/未收盘/非交易日自动跳过（退出码 0）。
set "STEP=(0.2) tdx_freshness"
%PY% tools\check_tdx_freshness.py 2>&1
if errorlevel 1 goto :SYNC_FAIL

REM (0.5) 库完整性自检：等值查 vs 范围查 + 主键索引一致性（只读，不写库）
REM     为什么放最前：库内部索引损坏（ART 索引项 / zone-map 与真实数据不一致）时，
REM     refresh_qfq 会在第 (3) 步 INSERT OR REPLACE 撞主键崩（实测 2026-09-26/27/30
REM     三次），并把库停在「原始价已更新、复权价没更新」的不一致状态。
REM     位置：接在 (0) preflight 之后、(1) 任何写入之前 —— 坏库宁可不写、先修。
REM     退出码：2 体检失败 / 4 索引与数据不一致 / 3 死块超阈，均 >=1 → 由下行拦下。
set "STEP=(0.5) db_integrity"
%PY% tools\check_db_integrity.py --no-bloat-alert --fix-secondary 2>&1
if errorlevel 1 goto :SYNC_FAIL

REM (1) 券商客户端增量同步（秒级，离线，只追加新交易日）
REM     只走增量路径。不要改成全量导入 —— daily_kline 存的是前复权价，
REM     全量导入会用原始价覆盖整条复权历史。全库重灌必须走：
REM     tools\rebuild_kline_from_tdx.py -^> build_adj_factor.py -^> materialize_qfq.py
set "STEP=(1) data.sync tdx"
%PY% -m data.sync --source tdx 2>&1
if errorlevel 1 goto :SYNC_FAIL

REM (1.5) 基准指数日线（index_daily）：从本地通达信 vipdoc 离线补齐
REM     根因：index_daily 从未接进每日链路（data/fetcher.py 库优先、有数据即 return，
REM     表填满后永久冻结），本次把它接上。指数 .day 与个股 .day 同源、由通达信
REM     客户端一起更新，故必须排在 (1) 之后、任何依赖基准的步骤之前。
REM     符号必须是市场限定形式（如 sh000300）；绝不能走 resolve_day_file，它会按
REM     is_target_stock 把指数过滤掉，并可能撞上同码个股（历史污染事故）。
set "STEP=(1.5) build_index_daily tdx"
%PY% tools\build_index_daily.py --source tdx 2>&1
if errorlevel 1 goto :SYNC_FAIL

REM (2) 券商端没有新数据时，用 AKShare 在线补；取数基准=库内最新日（日历无关，周末自然空集）
REM     --skip-closed：周六/周日直接跳过，省掉 5000+ 只的空转 HTTP 请求
REM     【重要】经 tools\run_akshare_step.py 包装（2026-10-16 事故）：那天 akshare 崩在第 1612 只
REM     （Fatal Python error: PyEval_SaveThread，栈顶 ssl.read），旧写法 fail-fast 把
REM     (3)(3.5)(5)(7)(8) 全跳了 —— fund_flow / industry_spot / signal_records 全缺且无告警。
REM     akshare 只是「补 TDX 没有的部分」，所以判据改成「当日行情是否完整」：
REM     >= 前一交易日 95% 就容忍崩溃、链继续；否则照旧拦下（宁可失败也不写残缺的一天）。
set "STEP=(2) data.sync akshare"
%PY% tools\run_akshare_step.py 2>&1
if errorlevel 1 goto :SYNC_FAIL

REM (3) 前复权增量刷新 —— 必须在 (1)(2) 之后
REM     daily_kline 存的是前复权价，而前复权以「最新」为锚：某只股票一旦发生
REM     新的分红/送转，整条历史都要按新锚点重算。本步补齐新交易日因子行，并
REM     重算「自上次刷新以来发生新除权」的股票。跳过这步，除权当天起该股历史即错。
set "STEP=(3) refresh_qfq"
%PY% tools\refresh_qfq.py 2>&1
if errorlevel 1 goto :SYNC_FAIL
REM (3.5) 全市场资金流快照（同花顺源）—— 必须在 (1)(2) 之后、(5) 之前
REM     归属日取「库内最新交易日」而非 wall-clock；且只在判定「已收盘」时写入，
REM     盘中/周末/长假打开应用不会写出非交易日或盘中脏快照（判定逻辑见
REM     data\fund_flow.py 的 decide_snapshot_write）。收盘后跑本步即权威快照写入口。
REM     注意：长假/周末会正常跳过（status=skipped）并打印原因，属预期行为，不是失败。
REM     注意：接口是外部 HTTP；失败【不】阻断整条链路（下面 errorlevel 只告警、
REM     不 goto），否则一次同花顺抽风会让 (5)(6) 选股/下单全不跑（历史上正是这么坏的）。
set "STEP=(3.5) fund_flow_snapshot"
%PY% tools\sync_fund_flow_snapshot.py 2>&1
if errorlevel 1 echo [WARN] fund_flow snapshot failed (non-fatal, chain continues)


REM (4) minute-bar incremental sync (5m/15m) -> data_cache\minute.duckdb
REM     PREREQUISITE (manual, GUI only): in TDX open 盘后数据下载 -> 沪深京分钟线,
REM     tick 1分钟线数据, set the date range to TODAY, run it, THEN this script.
REM     NOTE: 5分钟线 must NOT be relied on - TDX only ever writes .lc1 to disk and
REM           synthesises 5/15/30/60m on the fly. We aggregate from 1m ourselves.
REM     Idempotent: PK (symbol, market, period, ts) + INSERT OR REPLACE, so re-running
REM           on the same day adds no duplicate rows.
REM     Also rebuilds adj_latest/adj_daily + view min_kline_qfq AFTER import, otherwise
REM           a new ex-date would leave the qfq ratio stale and the signals wrong.
REM     --clean deletes the C-drive .lc1 afterwards (keeps C: free). Drop it if you
REM           want to keep the raw files.
REM     [2026-09-30 停用] 分钟策略（尾盘动量）已证伪；现行日线策略不需要分钟数据。
REM     minute.duckdb 曾涨到 4.6 GB（仅 69 个交易日 / 3963 万行 / 约 67 MB 每天），已清理。
REM     要重新启用：先在 TDX 盘后数据下载里补 1 分钟线，再解开下面这行的 REM 并重跑本步。
REM     NOTE: uncommenting the line below does NOT mean it is fixed - the .lc1
REM           files must first be downloaded from the TDX GUI (after-close data
REM           download menu); without them the script exits non-zero by design.
REM %PY% tools\sync_minute_daily.py --clean 2>&1

REM (5) record today selection signals into signal_records for the post-validation loop (T+N stats)
REM     must run AFTER (3) qfq refresh: the loop uses the same qfq close basis as daily_kline
REM     idempotent: PK (signal_date, symbol, source) + INSERT OR REPLACE -> re-run adds no duplicate rows
set "STEP=(5) record_daily_signals"
%PY% tools\record_daily_signals.py 2>&1
if errorlevel 1 goto :SYNC_FAIL

REM (6) 生成次日开盘的下单清单（--commit：写 PENDING 纸面挂单，绝不真下单）
REM     已验证有效的策略是「大涨后缩量回踩」：置换检验 z=+19.68（8/8 变体通过），
REM     而「放量上涨」z=-1.17 已证伪。实测 alpha 在择时不在选股，收益呈彩票型，
REM     必须分散持仓（20 仓回撤 -38.7%，200 仓 -17.8%，400 仓 -9.3%）。
REM     清单写到 backtest\_orders_{buy,sell}_YYYYMMDD.csv，并把买/卖计划写成
REM     status='PENDING' 的**纸面**挂单（mode=paper）；次日运行时按真实开盘价
REM     结算为 FILLED。绝不下真单、绝不碰券商。
REM     【重要】2026-11-30 起默认加 --commit：此前日链自 2026-10-08 起再没提交过
REM     任何挂单，台账被冻在 09-30 那一批（80 只全触发止损也卖不掉），现金/持仓/
REM     每仓目标全是冻结值，却每天照常打印 —— 属「看起来在工作」的静默失真。
REM     不做 reset：那 80 笔是真实持仓，如实结算比抹掉更可信。
REM     注意：无论加不加 --commit，本步都会先结算上一批 PENDING 挂单（写 trade_ledger）。
REM     仓位上限(slots) 不来自任何文件；本步不传 --slots，故一律用 DEFAULT_SLOTS=200。
REM     想临时改仓位上限：用 gen_orders.bat --slots N，不要在每日链路里硬编码。
set "STEP=(6) gen_daily_orders (observe: no ledger writes)"
REM    观察期（2026-12-12 起）：不传 --commit -> 只打印/导出清单，**不写 trade_ledger**。
REM    依据：36 个信号日累计 -12.79%，同期市场 +5.60%（差 -18.39pp）。
REM    恢复执行只需把下面的 --commit 加回来。
%PY% tools\gen_daily_orders.py 2>&1
if errorlevel 1 goto :SYNC_FAIL
REM ============================================================
REM  The two steps below are deliberately NON-BLOCKING.
REM ============================================================
REM (7) 市场附件表刷新：北向 / 两融 / 龙虎榜 / 行业快照 / 个股新闻
REM     背景：这批表的刷新入口原本只在 UI 页面里（用户手动点开页面才取数），
REM     没人点就永远不更新 —— 实测 northbound_flow 曾停更 40 个交易日、
REM     margin_data 5 个、industry_spot 4 个。本步把它们接进每日链路。
REM     全部是外部 HTTP；失败【不】阻断整条链路，理由同 (3.5)：一次上游
REM     抽风不应让 (5)(6) 的选股与下单清单全不跑。
REM     退出码 0 = 全部完成；4 = 有项失败（下行只告警，不跳转）。
set "STEP=(7) sync_market_extras"
%PY% tools\sync_market_extras.py 2>&1
if errorlevel 1 echo [WARN] sync_market_extras had failures (non-fatal, chain continues)

REM (8) 数据新鲜度巡检：把「看着有数据、其实过期」变成日志里看得见的一行
REM     只读、不写库；基准日取库内最新交易日（与日历无关，长假不误报）。
REM     注意：历史陈旧表会让它恒返回 4（EXIT_STALE）。这里**必须**只告警 ——
REM     若把它改成阻断式，日链会每天失败，告警反而彻底失敏。
set "STEP=(8) check_data_freshness"
%PY% tools\check_data_freshness.py 2>&1
if errorlevel 1 echo [WARN] data freshness: stale tables detected (non-fatal, chain continues)

REM (9) 备份不可重建的关键表（signal_records / trade_ledger / watchlist）
REM     只导这三张（合计约 9 千行 / 0.15 MB）；daily_kline 等大表能从 TDX/腾讯重拉，
REM     每天全库备份 672 MB 换不来价值（见 tools/backup_key_tables.py 顶部说明）。
REM     必须在 (5) 之后：signal_records 正是 (5) 写入的。
REM     非阻断：备份失败只告警，不影响已完成的数据同步。
set "STEP=(9) backup_key_tables"
%PY% -m tools.backup_key_tables 2>&1
if errorlevel 1 echo [WARN] backup_key_tables failed (non-fatal, chain continues)

echo [OK] all sync steps finished
exit /b 0

:SYNC_FAIL
set "RC=%ERRORLEVEL%"
echo [FAILED] sync step %STEP% failed (exit code %RC%)
exit /b 1
