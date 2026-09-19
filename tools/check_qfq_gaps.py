import sys, io
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
import duckdb
con = duckdb.connect(r"D:\stock_system re\data_cache\stock_system.duckdb", read_only=True)

print("=== 决定性检验：跳空>20% 的交易日里，adj 因子是否发生过变化 ===")
print("（若 adj 无变化 → 与除权无关，属市场行为：退市整理/新股首日/停牌复牌）")
print("（若 adj 有变化 → 说明该次除权没被正确消化，属真漏网）")
q = """
WITH k AS (
  SELECT symbol, trade_date, close,
         LAG(close) OVER (PARTITION BY symbol ORDER BY trade_date) AS prev_close,
         ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY trade_date) AS rn
  FROM daily_kline
),
f AS (
  SELECT trim(symbol) AS symbol, trade_date, factor FROM adjust_factor
),
j AS (
  SELECT k.symbol, k.trade_date, k.prev_close, k.close, k.rn,
         ABS(k.close/NULLIF(k.prev_close,0)-1) AS gap,
         f.factor AS fa, LAG(f.factor) OVER (PARTITION BY k.symbol ORDER BY k.trade_date) AS fa_prev
  FROM k LEFT JOIN f ON f.symbol=trim(k.symbol) AND f.trade_date=k.trade_date
  WHERE k.prev_close IS NOT NULL AND k.prev_close > 0
)
SELECT
  count(*) AS total_gap20,
  count(*) FILTER (WHERE fa IS NOT NULL AND fa_prev IS NOT NULL AND abs(fa-fa_prev) > 1e-9) AS adj_changed,
  count(*) FILTER (WHERE fa IS NULL OR fa_prev IS NULL) AS adj_missing,
  count(*) FILTER (WHERE fa IS NOT NULL AND fa_prev IS NOT NULL AND abs(fa-fa_prev) <= 1e-9) AS adj_same
FROM j WHERE gap > 0.20
"""
cols = [d[0] for d in con.description] if False else None
for r in con.execute(q).fetchall():
    print("  跳空>20pct 总行数={} | 因子变化(疑似漏网除权)={} | 因子缺失={} | 因子未变(市场行为)={}".format(*r))

print()
print("=== 因子发生变化却仍跳空>20% 的样本（真·漏网，前 15）===")
q2 = """
WITH k AS (
  SELECT symbol, trade_date, close,
         LAG(close) OVER (PARTITION BY symbol ORDER BY trade_date) AS prev_close
  FROM daily_kline
),
f AS (SELECT trim(symbol) AS symbol, trade_date, factor FROM adjust_factor),
j AS (
  SELECT k.symbol, k.trade_date, k.prev_close, k.close,
         ABS(k.close/NULLIF(k.prev_close,0)-1) AS gap, f.factor AS fa,
         LAG(f.factor) OVER (PARTITION BY k.symbol ORDER BY k.trade_date) AS fa_prev
  FROM k LEFT JOIN f ON f.symbol=trim(k.symbol) AND f.trade_date=k.trade_date
  WHERE k.prev_close IS NOT NULL AND k.prev_close > 0
)
SELECT symbol, trade_date, round(prev_close,3), round(close,3), round(gap*100,2),
       round(fa_prev,6), round(fa,6)
FROM j
WHERE gap > 0.20 AND fa IS NOT NULL AND fa_prev IS NOT NULL AND abs(fa-fa_prev) > 1e-9
ORDER BY gap DESC LIMIT 15
"""
rows = con.execute(q2).fetchall()
if not rows:
    print("    （无）")
for r in rows:
    print("   ", r)

print()
print("=== 剔除退市股后，跳空>20% 的只数 ===")
q3 = """
WITH last AS (
  SELECT trim(symbol) AS symbol, MAX(trade_date) AS last_date,
         (SELECT MAX(trade_date) FROM daily_kline) AS db_max
  FROM daily_kline GROUP BY 1
),
k AS (
  SELECT trim(symbol) AS symbol, trade_date, close,
         LAG(close) OVER (PARTITION BY trim(symbol) ORDER BY trade_date) AS prev_close,
         ROW_NUMBER() OVER (PARTITION BY trim(symbol) ORDER BY trade_date) AS rn
  FROM daily_kline
),
g AS (
  SELECT k.symbol, MAX(ABS(k.close/NULLIF(k.prev_close,0)-1)) AS max_gap
  FROM k JOIN last l ON l.symbol=k.symbol
  WHERE k.prev_close IS NOT NULL AND k.prev_close>0 AND k.rn>3
    AND l.last_date >= l.db_max - 10      -- 仍在交易（非退市/停牌）
  GROUP BY 1
)
SELECT count(*) FILTER (WHERE max_gap>0.20) AS over20,
       count(*) FILTER (WHERE max_gap>0.11) AS over11,
       count(*) AS total FROM g
"""
for r in con.execute(q3).fetchall():
    print("   仍在交易股中：>20pct 的 {} 只，>11pct 的 {} 只，合计 {} 只".format(*r))

print()
print("=== 仍在交易且 >20% 跳空的前 12 名 ===")
q4 = """
WITH last AS (
  SELECT trim(symbol) AS symbol, MAX(trade_date) AS last_date,
         (SELECT MAX(trade_date) FROM daily_kline) AS db_max
  FROM daily_kline GROUP BY 1
),
k AS (
  SELECT trim(symbol) AS symbol, trade_date, close,
         LAG(close) OVER (PARTITION BY trim(symbol) ORDER BY trade_date) AS prev_close,
         ROW_NUMBER() OVER (PARTITION BY trim(symbol) ORDER BY trade_date) AS rn
  FROM daily_kline
),
gg AS (
  SELECT k.symbol, k.trade_date, k.prev_close, k.close,
         ABS(k.close/NULLIF(k.prev_close,0)-1) AS gap
  FROM k WHERE k.prev_close IS NOT NULL AND k.prev_close>0 AND k.rn>3
),
mx AS (SELECT symbol, MAX(gap) AS max_gap FROM gg GROUP BY 1)
SELECT gg.symbol, gg.trade_date, round(gg.prev_close,3), round(gg.close,3), round(gg.gap*100,2)
FROM gg JOIN mx ON mx.symbol=gg.symbol AND mx.max_gap=gg.gap
JOIN last l ON l.symbol=gg.symbol
WHERE mx.max_gap>0.20 AND l.last_date >= l.db_max - 10
ORDER BY mx.max_gap DESC LIMIT 12
"""
for r in con.execute(q4).fetchall():
    print("   ", r)

con.close()
