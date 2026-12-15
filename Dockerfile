# syntax=docker/dockerfile:1
# WinnerK 股票查询系统 — 应用镜像（代码 + 依赖）
#
# 只读/挂载说明：
#   * 数据库、SMTP 凭据、LLM 配置都在 data_cache/（.gitignore，不烘焙进镜像），
#     运行时用卷挂载：-v <宿主机 data_cache>:/app/data_cache
#   * 如需容器内跑通达信同步，可只读挂载 vipdoc 并设 STOCK_TDX_VIPDOC=/vipdoc
#   * Windows 专属部分（sync_daily.bat / 计划任务 / 盘后 TDX 下载）仍在宿主机执行；
#     容器只提供 Streamlit 界面与 CLI（tools/）。
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Asia/Shanghai

WORKDIR /app

# libgomp1: lightgbm 运行时依赖；tzdata: 让 TZ=Asia/Shanghai 生效
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates libgomp1 tzdata \
    && rm -rf /var/lib/apt/lists/*

# 依赖层单独缓存：只改业务代码时不必重装依赖
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

COPY . .

# 非 root 运行；data_cache / logs 预建（挂载卷会覆盖）
RUN useradd --create-home --uid 10001 app \
    && mkdir -p /app/data_cache /app/logs \
    && chown -R app:app /app
USER app

EXPOSE 8501
VOLUME ["/app/data_cache"]

# 等到 Streamlit 健康检查通过（/_stcore/health 返回 ok）
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8501/_stcore/health', timeout=3).read().strip() == b'ok' else 1)"

# 容器内没有浏览器，必须由命令行显式打开 headless（不改 .streamlit/config.toml）
CMD ["streamlit", "run", "app.py", \
     "--server.address=0.0.0.0", \
     "--server.port=8501", \
     "--server.headless=true", \
     "--browser.gatherUsageStats=false"]
