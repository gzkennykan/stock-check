# -*- coding: utf-8 -*-
"""用标准 SMTP 发信 —— 绕开「连接器启用态不落盘」的坑。

为什么需要它
------------
qq-mail 连接器的「启用」只活在**当前会话内存**里（`connector-states.json` 的
`connectors` 恒为 `{}`，mtime 长期停在 2026-10-19）。于是**任何新会话**——包括
19:00 那个无人值守的候选邮件自动化——都会从空连接器列表起跑，`mcp__qq-mail__*`
根本不在工具索引里，邮件必然发不出去（国庆后没有一封是自动化自己发出的）。

SMTP 是标准协议，不依赖会话状态，因此是唯一能真正无人值守的通道。

凭据放哪
--------
`data_cache/smtp_config.json`（**`data_cache/` 已在 .gitignore 里，不入库**）：

    {
      "host": "smtp.qq.com",
      "port": 465,
      "user": "kennykan@qq.com",
      "password": "<QQ 邮箱 SMTP 授权码，不是登录密码>",
      "from_name": "A股决策系统",
      "default_to": "kennykan@qq.com"
    }

也可用环境变量覆盖：``SMTP_HOST / SMTP_PORT / SMTP_USER / SMTP_PASSWORD``。

🔴 本工具**绝不打印密码**；错误信息里也只会出现掩码后的账号。

退出码
------
* 0 —— 已发出（或 ``--check`` 登录成功 / ``--dry-run`` 构建成功）
* 4 —— 发送失败（认证失败 / 网络 / 收件人被拒）
* 6 —— 配置缺失或非法（没有配置文件、字段不全）

用法
----
    python tools/send_mail_smtp.py --check
    python tools/send_mail_smtp.py --html data_cache/x.html --subject "标题" --text data_cache/x.txt
"""
from __future__ import annotations

import argparse
import html as _htmlmod
import json
import os
import re
import smtplib
import ssl
import sys
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

EXIT_OK = 0
EXIT_FAILED = 4
EXIT_CONFIG = 6

CONFIG_PATH = Path(os.environ.get("STOCK_SMTP_CONFIG")
                   or (_ROOT / "data_cache" / "smtp_config.json"))

REQUIRED_KEYS = ("host", "port", "user", "password")


# ─────────────────────────── 配置 ───────────────────────────
def load_config(path: Path | None = None) -> dict:
    """读配置；缺失/字段不全 → 抛 :class:`ConfigError`（不打印密码）。"""
    p = Path(path) if path else CONFIG_PATH
    if not p.exists():
        raise ConfigError(f"配置文件不存在：{p}")
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - JSON 坏了也算配置错误
        raise ConfigError(f"配置文件不是合法 JSON：{p}（{exc!r}）") from exc

    cfg = {
        "host": os.environ.get("SMTP_HOST") or raw.get("host"),
        "port": int(os.environ.get("SMTP_PORT") or raw.get("port") or 465),
        "user": os.environ.get("SMTP_USER") or raw.get("user"),
        "password": os.environ.get("SMTP_PASSWORD") or raw.get("password"),
        "from_name": raw.get("from_name") or "",
        "default_to": raw.get("default_to") or raw.get("user"),
    }
    missing = [k for k in REQUIRED_KEYS if not cfg.get(k)]
    if missing:
        raise ConfigError(f"配置缺字段：{', '.join(missing)}")
    if cfg["port"] not in (465, 587):
        # QQ 邮箱只认这两个；别的端口要显式改，避免静默走明文
        raise ConfigError(f"端口只支持 465(SSL) / 587(STARTTLS)，实得 {cfg['port']}")
    return cfg


class ConfigError(Exception):
    """配置缺失或非法。"""


def mask(addr: str) -> str:
    """掩码账号，日志里不出现完整地址。"""
    if not addr or "@" not in addr:
        return "***"
    name, _, domain = addr.partition("@")
    keep = name[:2]
    return f"{keep}{'*' * max(1, len(name) - 2)}@{domain}"


# ─────────────────────────── 构建 ───────────────────────────
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t]+")


def html_to_text(html: str) -> str:
    """把 HTML 粗剥成纯文本（作为 multipart/alternative 的降级正文）。"""
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", html)
    text = re.sub(r"(?i)<br\s*/?>|</p>|</tr>|</div>", "\n", text)
    text = re.sub(r"(?i)</t[dh]>", "\t", text)
    text = _TAG_RE.sub("", text)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    lines = [_WS_RE.sub(" ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def build_message(cfg: dict, subject: str, html: str,
                  to: str | None = None, text: str | None = None) -> EmailMessage:
    """构造 multipart/alternative 邮件（纯文本 + HTML 双份）。"""
    addr = to or cfg.get("default_to") or cfg["user"]
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((cfg.get("from_name") or "", cfg["user"])) if cfg.get("from_name") else cfg["user"]
    msg["To"] = addr
    msg.set_content(text if text else (html_to_text(html) or "（本邮件为 HTML 格式）"))
    msg.add_alternative(html, subtype="html")
    return msg


# ─────────────────────────── 发送 ───────────────────────────
def _smtp_connect(cfg: dict):
    ctx = ssl.create_default_context()
    if cfg["port"] == 465:
        return smtplib.SMTP_SSL(cfg["host"], 465, timeout=30, context=ctx)
    conn = smtplib.SMTP(cfg["host"], 587, timeout=30)
    conn.starttls(context=ctx)
    return conn


def send(cfg: dict, msg: EmailMessage) -> None:
    with _smtp_connect(cfg) as conn:
        conn.login(cfg["user"], cfg["password"])
        conn.send_message(msg)


def check_login(cfg: dict) -> None:
    with _smtp_connect(cfg) as conn:
        conn.login(cfg["user"], cfg["password"])


# ─────────────────────────── CLI ───────────────────────────
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="SMTP 发信（HTML + 纯文本双份）")
    ap.add_argument("--html", default="", help="HTML 正文文件")
    ap.add_argument("--text", default="", help="纯文本正文文件（可选，缺省由 HTML 粗剥）")
    ap.add_argument("--subject", default="", help="邮件主题")
    ap.add_argument("--to", default="", help="收件人（默认取配置 default_to）")
    ap.add_argument("--config", default="", help="配置文件路径（默认 data_cache/smtp_config.json）")
    ap.add_argument("--check", action="store_true", help="只验证登录，不发信")
    ap.add_argument("--dry-run", action="store_true", help="只构建邮件并打印大小，不连接")
    a = ap.parse_args(argv)

    try:
        cfg = load_config(Path(a.config) if a.config else None)
    except ConfigError as exc:
        print(f"[smtp] CONFIG ERROR: {exc}")
        return EXIT_CONFIG

    print(f"[smtp] user={mask(cfg['user'])} host={cfg['host']}:{cfg['port']}")

    if a.check:
        try:
            check_login(cfg)
        except Exception as exc:  # noqa: BLE001 - 需把真实原因报出来
            print(f"[smtp] LOGIN FAILED: {type(exc).__name__}: {exc}")
            return EXIT_FAILED
        print("[smtp] login OK")
        return EXIT_OK

    # --html 与 --text 至少给一个：空仓通知这类纯文本邮件不该被迫先造一个 HTML
    # （2026-11-13：只给 --text 被这里拒绝，rc=6，空仓邮件发不出去）。
    if not a.subject:
        print("[smtp] ERROR: --subject 必填")
        return EXIT_CONFIG
    if not a.html and not a.text:
        print("[smtp] ERROR: --html 与 --text 至少给一个")
        return EXIT_CONFIG
    html = ""
    if a.html:
        html_path = Path(a.html)
        if not html_path.exists():
            print(f"[smtp] ERROR: HTML 文件不存在：{html_path}")
            return EXIT_CONFIG
        html = html_path.read_text(encoding="utf-8", errors="replace")
    text = None
    if a.text:
        tp = Path(a.text)
        if tp.exists():
            text = tp.read_text(encoding="utf-8", errors="replace")
        elif not a.html:      # 唯一的正文来源不存在 → 必须报错，不能发空信
            print(f"[smtp] ERROR: 纯文本文件不存在：{tp}")
            return EXIT_CONFIG
    if not html:
        # 只给 --text：补一个极简 HTML 版，避免 add_alternative("") 产出空 HTML 段
        body = _htmlmod.escape(text or "").replace("\n", "<br>")
        html = ("<div style=\"font-family:Segoe UI,Arial,sans-serif;font-size:14px;"
                f"color:#222;line-height:1.7\">{body}</div>")

    msg = build_message(cfg, a.subject, html, to=a.to or None, text=text)
    size = len(msg.as_bytes())
    print(f"[smtp] to={mask(a.to or cfg.get('default_to') or cfg['user'])} "
          f"subject={a.subject!r} bytes={size}")

    if a.dry_run:
        print("[smtp] dry-run: 未连接")
        return EXIT_OK

    try:
        send(cfg, msg)
    except Exception as exc:  # noqa: BLE001 - 认证/网络/收件人拒收都要可见
        print(f"[smtp] SEND FAILED: {type(exc).__name__}: {exc}")
        return EXIT_FAILED

    print("[smtp] sent")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
