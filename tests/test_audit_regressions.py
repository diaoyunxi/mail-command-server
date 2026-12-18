"""审查回归用例：守卫 SUDO_NOPASSWD 配置导出、两种接收模式的命令执行链路与开关一致性。

运行：pytest tests/test_audit_regressions.py -q
"""

from __future__ import annotations

import asyncio
import os
import sys
from email.message import EmailMessage

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import config  # noqa: E402
import mail_receiver  # noqa: E402
import smtp_receiver  # noqa: E402
from command_executor import CommandExecutor  # noqa: E402
from email_sender import EmailSender  # noqa: E402


def make_raw(body: str = "@whoami\n", sender: str = "alice@example.com", subject: str = "测试") -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "bot@example.com"
    msg["Subject"] = subject
    msg.set_content(body)
    return msg.as_bytes()


def install_fakes(monkeypatch, calls):
    def fake_send_reply(self, to_addr, subject, body, original_subject=""):
        calls.append(("send_reply", to_addr, subject, body))
        return True

    def fake_execute(cmd, password=""):
        calls.append(("execute", cmd, password))
        return 0, "alice\n", ""

    monkeypatch.setattr(EmailSender, "send_reply", fake_send_reply)
    monkeypatch.setattr(CommandExecutor, "execute", staticmethod(fake_execute))


def smtp_handle(monkeypatch, calls, raw=None, mail_from="alice@example.com", peer=("127.0.0.1", 12345)):
    install_fakes(monkeypatch, calls)
    handler = smtp_receiver.MailCommandHandler()
    envelope = type(
        "Env",
        (),
        {"content": raw if raw is not None else make_raw(), "mail_from": mail_from, "rcpt_tos": ["bot@example.com"]},
    )()
    session = type("Sess", (), {"peer": peer})()
    return asyncio.run(handler.handle_DATA(None, session, envelope))


# ---------------------------------------------------------------- 配置导出


def test_sudo_nopasswd_is_exported_from_config():
    """文档与 .env 模板声明了 SUDO_NOPASSWD，两个接收器都会读它，必须是模块属性。"""
    assert hasattr(config, "SUDO_NOPASSWD")
    assert isinstance(config.SUDO_NOPASSWD, bool)


def test_env_template_declares_sudo_nopasswd():
    import re

    template = open(os.path.join(ROOT, "config.py"), encoding="utf-8").read()
    assert re.search(r"^SUDO_NOPASSWD=", template, re.MULTILINE)


def test_security_switches_are_exported():
    for key in ("SENDER_WHITELIST_ENABLE", "RATE_LIMIT_ENABLE", "CMD_WHITELIST_ENABLE", "CMD_BLOCK_META_ENABLE"):
        assert hasattr(config, key), key


# ---------------------------------------------------------------- SMTP 模式主链路


def test_smtp_mode_executes_commands(monkeypatch):
    """含 @ 命令的邮件必须真正执行，而不是因 AttributeError 只回「处理异常」。"""
    calls = []
    code = smtp_handle(monkeypatch, calls)
    assert code.startswith("250")
    executed = [c for c in calls if c[0] == "execute"]
    replies = [c for c in calls if c[0] == "send_reply"]
    assert len(executed) == 1
    assert executed[0][1] == "whoami"
    assert [r[2] for r in replies] == ["命令执行结果"]
    assert not any("处理异常" in str(r[2]) for r in replies)


def test_pop3_imap_mode_executes_commands(monkeypatch):
    calls = []
    install_fakes(monkeypatch, calls)
    ok = mail_receiver.MailProcessor().process(make_raw(), "alice@example.com", ["bot@example.com"])
    assert ok is True
    executed = [c for c in calls if c[0] == "execute"]
    replies = [c for c in calls if c[0] == "send_reply"]
    assert len(executed) == 1
    assert [r[2] for r in replies] == ["命令执行结果"]
    assert not any("处理异常" in str(r[2]) for r in replies)


def test_sudo_nopasswd_drops_password_in_both_modes(monkeypatch):
    """SUDO_NOPASSWD=true 时两种模式都应忽略邮件中提供的密码。"""
    body = "@sudo whoami\nsecret123\n"
    monkeypatch.setattr(config, "SUDO_NOPASSWD", True)
    calls = []
    smtp_handle(monkeypatch, calls, raw=make_raw(body=body))
    smtp_calls = [c for c in calls if c[0] == "execute"]
    assert smtp_calls and smtp_calls[0][2] == ""

    calls = []
    install_fakes(monkeypatch, calls)
    mail_receiver.MailProcessor().process(make_raw(body=body), "alice@example.com", [])
    pop3_calls = [c for c in calls if c[0] == "execute"]
    assert pop3_calls and pop3_calls[0][2] == ""


def test_sudo_nopasswd_false_keeps_password(monkeypatch):
    monkeypatch.setattr(config, "SUDO_NOPASSWD", False)
    calls = []
    smtp_handle(monkeypatch, calls, raw=make_raw(body="@sudo whoami\nsecret123\n"))
    executed = [c for c in calls if c[0] == "execute"]
    assert executed and executed[0][2] == "secret123"


def test_no_command_sends_nothing(monkeypatch):
    calls = []
    code = smtp_handle(monkeypatch, calls, raw=make_raw(body="普通邮件正文\n"))
    assert code.startswith("250")
    assert calls == []


# ---------------------------------------------------------------- 开关一致性


def test_smtp_mode_respects_sender_whitelist_switch(monkeypatch):
    """SENDER_WHITELIST_ENABLE=false 时 SMTP 模式应与 pop3/imap 模式一样放行。"""
    monkeypatch.setattr(config, "ALLOWED_SENDERS", "boss@example.com")
    monkeypatch.setattr(config, "ALLOWED_DOMAINS", "")
    monkeypatch.setattr(config, "SENDER_WHITELIST_ENABLE", True)
    calls = []
    code = smtp_handle(monkeypatch, calls)
    assert code == "550 Sender not allowed"
    assert not [c for c in calls if c[0] == "execute"]

    monkeypatch.setattr(config, "SENDER_WHITELIST_ENABLE", False)
    calls = []
    code = smtp_handle(monkeypatch, calls)
    assert code.startswith("250")
    assert len([c for c in calls if c[0] == "execute"]) == 1


def test_smtp_mode_respects_rate_limit_switch(monkeypatch):
    """RATE_LIMIT_ENABLE=false 时 SMTP 模式应不限流。"""
    monkeypatch.setattr(config, "RATE_LIMIT_PER_MINUTE", 1)
    monkeypatch.setattr(config, "RATE_LIMIT_ENABLE", True)
    calls = []
    handler = smtp_receiver.MailCommandHandler()
    install_fakes(monkeypatch, calls)
    envelope = type(
        "Env",
        (),
        {"content": make_raw(), "mail_from": "alice@example.com", "rcpt_tos": ["bot@example.com"]},
    )()
    session = type("Sess", (), {"peer": ("127.0.0.1", 12345)})()
    assert asyncio.run(handler.handle_DATA(None, session, envelope)).startswith("250")
    assert asyncio.run(handler.handle_DATA(None, session, envelope)) == "450 Too many requests, please try again later"

    # 关闭后同一 limiter 不再拦截
    monkeypatch.setattr(config, "RATE_LIMIT_ENABLE", False)
    assert asyncio.run(handler.handle_DATA(None, session, envelope)).startswith("250")


# ---------------------------------------------------------------- 基础安全逻辑


def test_is_sender_allowed_domain_and_exact(monkeypatch):
    import smtp_receiver as sr

    monkeypatch.setattr(config, "ALLOWED_SENDERS", "boss@example.com")
    monkeypatch.setattr(config, "ALLOWED_DOMAINS", "corp.com")
    assert sr._is_sender_allowed("boss@example.com")
    assert sr._is_sender_allowed("any@corp.com")
    assert sr._is_sender_allowed("any@sub.corp.com") is False
    assert sr._is_sender_allowed("") is False
    assert sr._is_sender_allowed("boss@evil.com") is False


def test_rate_limiter_window():
    import time

    limiter = smtp_receiver.RateLimiter(2, window_seconds=60)
    assert limiter.is_allowed("a") is True
    assert limiter.is_allowed("a") is True
    assert limiter.is_allowed("a") is False
    assert limiter.is_allowed("b") is True
    limiter._timestamps["a"] = [time.time() - 120]
    assert limiter.is_allowed("a") is True
