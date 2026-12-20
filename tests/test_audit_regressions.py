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
import delivery_state  # noqa: E402
import mail_receiver  # noqa: E402
from command_executor import CommandExecutor  # noqa: E402
from email_sender import EmailSender  # noqa: E402

import smtp_receiver  # noqa: E402


def make_raw(body: str = "@whoami\n", sender: str = "alice@example.com", subject: str = "测试") -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "bot@example.com"
    msg["Subject"] = subject
    msg.set_content(body)
    return msg.as_bytes()


def install_fakes(monkeypatch, calls, state=None):
    # 每个用例独立的状态文件：已处理记录不能污染其它用例，也不能在仓库里留垃圾
    import tempfile
    import uuid

    state_path = os.path.join(tempfile.gettempdir(), f"mcs_state_{uuid.uuid4().hex}.json")
    monkeypatch.setattr(
        delivery_state,
        "_default_state",
        state or delivery_state.DeliveryState(path=state_path),
    )

    def fake_send_reply(self, to_addr, subject, body, original_subject=""):
        calls.append(("send_reply", to_addr, subject, body))
        return True

    def fake_execute(cmd, password=""):
        calls.append(("execute", cmd, password))
        return 0, "alice\n", ""

    monkeypatch.setattr(EmailSender, "send_reply", fake_send_reply)
    monkeypatch.setattr(CommandExecutor, "execute", staticmethod(fake_execute))


def smtp_handle(
    monkeypatch, calls, raw=None, mail_from="alice@example.com", peer=("127.0.0.1", 12345), state=None, fail_reply=False
):
    install_fakes(monkeypatch, calls, state=state)
    if fail_reply:

        def bad_reply(self, *args, **kwargs):
            calls.append(("send_reply_failed",))
            return False

        monkeypatch.setattr(EmailSender, "send_reply", bad_reply)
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


def test_is_sender_allowed_with_display_name(monkeypatch):
    """From 头带显示名时也应能匹配白名单（SMTP 模式会校验 From 头）"""
    import smtp_receiver as sr

    monkeypatch.setattr(config, "ALLOWED_SENDERS", "boss@example.com")
    monkeypatch.setattr(config, "ALLOWED_DOMAINS", "corp.com")
    assert sr._is_sender_allowed("Boss <boss@example.com>") is True
    assert sr._is_sender_allowed("同事 <any@corp.com>") is True
    assert sr._is_sender_allowed("Boss <BOSS@EXAMPLE.COM>") is True
    assert sr._is_sender_allowed("Evil <boss@evil.com>") is False
    assert sr._is_sender_allowed("同事 <any@sub.corp.com>") is False
    assert sr._is_sender_allowed("<>") is False


def test_smtp_handler_accepts_display_name_from_header(monkeypatch):
    """envelope 通过白名单后，带显示名的 From 头不应再被拒"""
    import smtp_receiver as sr

    monkeypatch.setattr(config, "SENDER_WHITELIST_ENABLE", True)
    monkeypatch.setattr(config, "ALLOWED_SENDERS", "alice@example.com")
    monkeypatch.setattr(config, "ALLOWED_DOMAINS", "")
    monkeypatch.setattr(config, "REQUIRE_WHITELIST", False)
    monkeypatch.setattr(config, "RATE_LIMIT_ENABLE", False)
    monkeypatch.setattr(config, "SUDO_NOPASSWD", True)
    monkeypatch.setattr(sr.EmailSender, "send_reply", lambda *a, **k: True)

    raw = make_raw("@whoami\n", sender="Alice <alice@example.com>")
    envelope = type(
        "Env",
        (),
        {
            "content": raw,
            "mail_from": "alice@example.com",
            "rcpt_tos": ["bot@example.com"],
        },
    )()
    session = type("Sess", (), {"peer": ("127.0.0.1", 12345)})()
    handler = sr.MailCommandHandler()
    assert asyncio.run(handler.handle_DATA(None, session, envelope)).startswith("250")


def test_rate_limiter_window():
    import time

    limiter = smtp_receiver.RateLimiter(2, window_seconds=60)
    assert limiter.is_allowed("a") is True
    assert limiter.is_allowed("a") is True
    assert limiter.is_allowed("a") is False
    assert limiter.is_allowed("b") is True
    limiter._timestamps["a"] = [time.time() - 120]
    assert limiter.is_allowed("a") is True


# ---------------------------------------------------------------- AI 评审意见回归


def test_disabled_sender_whitelist_forces_loopback(monkeypatch):
    """REQUIRE_WHITELIST 时禁用发件人白名单＝没有 ACL，必须强制回环绑定"""
    monkeypatch.setattr(config, "REQUIRE_WHITELIST", True)
    monkeypatch.setattr(config, "SENDER_WHITELIST_ENABLE", False)
    monkeypatch.setattr(config, "ALLOWED_SENDERS", "boss@example.com")
    monkeypatch.setattr(config, "ALLOWED_DOMAINS", "")
    monkeypatch.setattr(config, "ALLOWED_CLIENT_IPS", "")
    r = smtp_receiver.SmtpReceiver(host="0.0.0.0")  # noqa: S104 - 测试有意模拟外部绑定
    r._check_whitelist_config()
    assert r.host == "127.0.0.1"


def test_client_ip_acl_is_another_effective_control(monkeypatch):
    """配置了可信客户端 IP 白名单时，即使发件人白名单被禁用也允许对外绑定"""
    monkeypatch.setattr(config, "REQUIRE_WHITELIST", True)
    monkeypatch.setattr(config, "SENDER_WHITELIST_ENABLE", False)
    monkeypatch.setattr(config, "ALLOWED_SENDERS", "boss@example.com")
    monkeypatch.setattr(config, "ALLOWED_DOMAINS", "")
    monkeypatch.setattr(config, "ALLOWED_CLIENT_IPS", "203.0.113.5")
    r = smtp_receiver.SmtpReceiver(host="0.0.0.0")  # noqa: S104 - 测试有意模拟外部绑定
    r._check_whitelist_config()
    assert r.host == "0.0.0.0"  # noqa: S104
    assert smtp_receiver._is_trusted_execution_context("203.0.113.5") is True
    assert smtp_receiver._is_trusted_execution_context("203.0.113.6") is False


def test_envelope_sender_is_not_authentication(monkeypatch, tmp_path):
    """外部主机伪造 MAIL FROM 命中白名单也不能执行命令"""
    monkeypatch.setattr(config, "REQUIRE_WHITELIST", True)
    monkeypatch.setattr(config, "SENDER_WHITELIST_ENABLE", True)
    monkeypatch.setattr(config, "ALLOWED_SENDERS", "boss@example.com")
    monkeypatch.setattr(config, "ALLOWED_DOMAINS", "")
    monkeypatch.setattr(config, "ALLOWED_CLIENT_IPS", "")
    state = delivery_state.DeliveryState(path=str(tmp_path / "state.json"))
    calls = []
    code = smtp_handle(monkeypatch, calls, mail_from="boss@example.com", peer=("203.0.113.9", 12345), state=state)
    assert code.startswith("550")
    assert not [c for c in calls if c[0] == "execute"]


def test_trusted_ip_allows_envelope_sender(monkeypatch, tmp_path):
    """可信客户端 IP 白名单中的主机可以正常执行命令"""
    monkeypatch.setattr(config, "REQUIRE_WHITELIST", True)
    monkeypatch.setattr(config, "SENDER_WHITELIST_ENABLE", True)
    monkeypatch.setattr(config, "ALLOWED_SENDERS", "alice@example.com")
    monkeypatch.setattr(config, "ALLOWED_CLIENT_IPS", "203.0.113.5")
    state = delivery_state.DeliveryState(path=str(tmp_path / "state.json"))
    calls = []
    code = smtp_handle(monkeypatch, calls, peer=("203.0.113.5", 12345), state=state)
    assert code.startswith("250")
    assert len([c for c in calls if c[0] == "execute"]) == 1


def test_redelivery_does_not_repeat_side_effect(monkeypatch, tmp_path):
    """同一封邮件重投时不能重复执行命令"""
    state = delivery_state.DeliveryState(path=str(tmp_path / "state.json"))
    calls = []
    install_fakes(monkeypatch, calls, state=state)
    raw = make_raw()
    p = mail_receiver.MailProcessor(state=state)
    assert p.process(raw, "alice@example.com", []) is True
    assert p.process(raw, "alice@example.com", []) is True
    assert len([c for c in calls if c[0] == "execute"]) == 1


def test_failed_reply_is_retried_without_reexecution(monkeypatch, tmp_path):
    """回复失败后重投只补发缓存结果，不再执行副作用"""
    state = delivery_state.DeliveryState(path=str(tmp_path / "state.json"))
    calls = []
    install_fakes(monkeypatch, calls, state=state)

    def bad_reply(self, *args, **kwargs):
        calls.append(("send_reply_failed",))
        return False

    monkeypatch.setattr(EmailSender, "send_reply", bad_reply)
    raw = make_raw()
    p = mail_receiver.MailProcessor(state=state)
    assert p.process(raw, "alice@example.com", []) is False
    assert len([c for c in calls if c[0] == "execute"]) == 1

    retry_calls = []
    install_fakes(monkeypatch, retry_calls, state=state)
    assert p.process(raw, "alice@example.com", []) is True
    assert not [c for c in retry_calls if c[0] == "execute"]
    assert any(c[0] == "send_reply" for c in retry_calls)


def test_smtp_failed_reply_is_visible_for_retry(monkeypatch, tmp_path):
    """SMTP 回复失败不能返回 250 把请求吃掉"""
    state = delivery_state.DeliveryState(path=str(tmp_path / "state.json"))
    calls = []
    code = smtp_handle(monkeypatch, calls, state=state, fail_reply=True)
    assert code.startswith("451")
    assert state.get_pending(delivery_state.message_id(make_raw())) is not None


def test_command_queue_executes_in_arrival_order():
    """FIFO 单 worker 队列保证并发提交的命令按到达顺序执行"""
    import command_queue

    q = command_queue.CommandQueue()
    order = []
    futures = [q.submit(lambda i=i: (order.append(i), i)[1]) for i in range(5)]
    assert [f.result() for f in futures] == [0, 1, 2, 3, 4]
    assert order == [0, 1, 2, 3, 4]


def test_pop3_keeps_mail_when_reply_fails(monkeypatch, tmp_path):
    """POP3 处理失败时保留邮件，不调用 DELE"""
    state = delivery_state.DeliveryState(path=str(tmp_path / "state.json"))
    deleted = []

    class FakeServer:
        def user(self, _):
            pass

        def pass_(self, _):
            pass

        def stat(self):
            return 1, 100

        def uidl(self):
            return b"", [b"1 uid-1"]

        def retr(self, _):
            return b"", [make_raw().replace(b"\n", b"\r\n")], 100

        def dele(self, idx):
            deleted.append(idx)

        def quit(self):
            pass

    monkeypatch.setattr(mail_receiver.poplib, "POP3", lambda *a, **k: FakeServer())
    monkeypatch.setattr(config, "MAIL_IN_TLS", False)
    calls = []
    install_fakes(monkeypatch, calls, state=state)
    monkeypatch.setattr(EmailSender, "send_reply", lambda *a, **k: False)
    monkeypatch.setattr(config, "MAIL_IN_USER", "u")
    monkeypatch.setattr(config, "MAIL_IN_PASS", "p")
    r = mail_receiver.Pop3Receiver()
    r.processor.state = state
    r._poll()
    assert deleted == []
