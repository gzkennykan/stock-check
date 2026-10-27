# -*- coding: utf-8 -*-
"""SMTP 发信工具守卫。

为什么要有这些用例
------------------
1. 这条通道是无人值守发信的唯一可靠路径，坏了没人会发现（邮件不会报错，只会"没收到"）。
2. 配置里有**授权码**，工具任何输出都不得泄漏它 —— 这条必须有断言钉住。
3. 这些用例**不联网**、不发信：只测构建/配置/退出码，发送路径用 monkeypatch 拦掉。

🔴 证伪力：把 html_to_text 改成不清标签 → 用例 1 红；
          把 --dry-run 改成仍然调用 send → 用例 dry-run 红；
           打印配置时带上 password → 用例「不泄漏授权码」红。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import tools.send_mail_smtp as sm  # noqa: E402

SECRET = "unit-test-secret-not-real"


def _cfg(**over):
    cfg = {"host": "smtp.qq.com", "port": 465, "user": "a@qq.com",
           "password": SECRET, "from_name": "测试", "default_to": "b@qq.com"}
    cfg.update(over)
    return cfg


def _write_cfg(tmp_path, **over):
    p = tmp_path / "smtp.json"
    p.write_text(json.dumps(_cfg(**over), ensure_ascii=False), encoding="utf-8")
    return p


# ─────────────────────────── 纯函数 ───────────────────────────

def test_html_to_text_strips_tags():
    text = sm.html_to_text("<p>第一行</p><br><b>第二行</b><table><tr><td>A</td></tr></table>")
    assert "<" not in text and ">" not in text, f"标签未清干净：{text!r}"
    assert "第一行" in text and "第二行" in text and "A" in text


def test_html_to_text_drops_script_style():
    text = sm.html_to_text("<style>p{color:red}</style><script>alert(1)</script>正文")
    assert "color:red" not in text and "alert" not in text
    assert "正文" in text


def test_build_message_is_multipart_with_both_parts():
    msg = sm.build_message(_cfg(), "主题", "<p>你好</p>")
    assert msg["Subject"] == "主题"
    assert msg["To"] == "b@qq.com"           # 取 default_to
    kinds = {p.get_content_type() for p in msg.walk()}
    assert "text/plain" in kinds and "text/html" in kinds, f"缺 part：{kinds}"


def test_build_message_uses_explicit_to_and_text():
    msg = sm.build_message(_cfg(), "s", "<p>hi</p>", to="c@qq.com", text="纯文本")
    assert msg["To"] == "c@qq.com"
    plain = [p for p in msg.walk() if p.get_content_type() == "text/plain"][0]
    assert "纯文本" in plain.get_content()


def test_mask_hides_account():
    m = sm.mask("kennykan@qq.com")
    assert m.startswith("ke") and m.endswith("@qq.com")
    assert "nnykan" not in m, f"掩码不足：{m}"


# ─────────────────────────── 配置 ───────────────────────────

def test_load_config_missing_file_raises(tmp_path):
    with pytest.raises(sm.ConfigError):
        sm.load_config(tmp_path / "nope.json")


def test_load_config_missing_field_raises(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"host": "smtp.qq.com", "port": 465,
                             "user": "a@qq.com"}), encoding="utf-8")
    with pytest.raises(sm.ConfigError) as ei:
        sm.load_config(p)
    assert "password" in str(ei.value)


def test_load_config_rejects_unknown_port(tmp_path):
    with pytest.raises(sm.ConfigError):
        sm.load_config(_write_cfg(tmp_path, port=25))


def test_load_config_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("SMTP_PASSWORD", "from-env")
    cfg = sm.load_config(_write_cfg(tmp_path))
    assert cfg["password"] == "from-env"


def test_load_config_does_not_leak_secret_in_error(tmp_path):
    """配置出错时也不许把授权码带进异常文本。"""
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"host": "smtp.qq.com", "port": 999,
                             "user": "a@qq.com", "password": SECRET}),
                 encoding="utf-8")
    with pytest.raises(sm.ConfigError) as ei:
        sm.load_config(p)
    assert SECRET not in str(ei.value)


# ─────────────────────────── CLI 退出码 ───────────────────────────

def test_main_returns_6_when_config_missing(tmp_path, capsys):
    rc = sm.main(["--config", str(tmp_path / "nope.json"), "--check"])
    assert rc == sm.EXIT_CONFIG
    assert "CONFIG ERROR" in capsys.readouterr().out


def test_dry_run_never_connects(tmp_path, monkeypatch, capsys):
    html = tmp_path / "m.html"
    html.write_text("<p>hi</p>", encoding="utf-8")

    def _boom(*a, **k):
        raise AssertionError("dry-run 不应连接/发送")

    monkeypatch.setattr(sm, "send", _boom)
    monkeypatch.setattr(sm, "check_login", _boom)
    rc = sm.main(["--config", str(_write_cfg(tmp_path)), "--html", str(html),
                  "--subject", "s", "--dry-run"])
    assert rc == sm.EXIT_OK
    assert "dry-run" in capsys.readouterr().out


def test_main_reports_login_failure_as_4(tmp_path, monkeypatch, capsys):
    def _fail(cfg):
        raise smtplib_error()

    monkeypatch.setattr(sm, "check_login", _fail)
    rc = sm.main(["--config", str(_write_cfg(tmp_path)), "--check"])
    assert rc == sm.EXIT_FAILED
    assert "LOGIN FAILED" in capsys.readouterr().out


def test_main_never_prints_password(tmp_path, monkeypatch, capsys):
    """🔴 安全守卫：任何路径下 stdout 都不得出现授权码。"""
    calls = []

    def _ok(cfg):
        calls.append(cfg)

    monkeypatch.setattr(sm, "check_login", _ok)
    sm.main(["--config", str(_write_cfg(tmp_path)), "--check"])
    out = capsys.readouterr().out
    assert calls, "未走到登录分支，用例失效"
    assert SECRET not in out, f"授权码被打印了：{out!r}"


def smtplib_error():
    import smtplib
    return smtplib.SMTPAuthenticationError(535, b"auth failed")


if __name__ == "__main__":       # pragma: no cover
    import subprocess
    raise SystemExit(subprocess.call([sys.executable, "-m", "pytest", __file__, "-q"]))
