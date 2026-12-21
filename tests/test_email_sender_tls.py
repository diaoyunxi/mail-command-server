"""外发 SMTP 连接方式回归用例：SMTP_OUT_TLS 关闭时应使用明文连接。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import email_sender  # noqa: E402


class FakeSMTP:
    def __init__(self, host, port, timeout=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.starttls_called = False
        self.sent = []

    def noop(self):
        return 250, b"OK"

    def starttls(self):
        self.starttls_called = True

    def login(self, user, password):
        pass

    def sendmail(self, from_addr, to_addrs, msg):
        self.sent.append((from_addr, list(to_addrs), msg))

    def quit(self):
        pass


@pytest.fixture
def smtp_stubs(monkeypatch):
    plain = []
    ssl = []

    def make_plain(host, port, timeout=None):
        obj = FakeSMTP(host, port, timeout)
        plain.append(obj)
        return obj

    def make_ssl(host, port, timeout=None):
        obj = FakeSMTP(host, port, timeout)
        ssl.append(obj)
        return obj

    monkeypatch.setattr(email_sender.smtplib, "SMTP", make_plain)
    monkeypatch.setattr(email_sender.smtplib, "SMTP_SSL", make_ssl)
    return plain, ssl


def _sender(use_tls: bool, port: int) -> email_sender.EmailSender:
    sender = email_sender.EmailSender()
    sender.use_tls = use_tls
    sender.port = port
    return sender


def test_tls_disabled_uses_plain_smtp(smtp_stubs):
    plain, ssl = smtp_stubs
    server = _sender(False, 587)._get_connection()
    assert server is plain[0]
    assert server.starttls_called is False
    assert ssl == []


def test_send_reply_succeeds_with_tls_disabled(smtp_stubs):
    plain, _ = smtp_stubs
    sender = _sender(False, 587)
    sender.user = "bot@example.com"
    sender.password = "secret"
    assert sender.send_reply("user@example.com", "命令执行结果", "body", "原主题") is True
    assert plain[0].sent[0][1] == ["user@example.com"]


def test_tls_enabled_still_uses_starttls(smtp_stubs):
    plain, ssl = smtp_stubs
    server = _sender(True, 587)._get_connection()
    assert server.starttls_called is True
    assert ssl == []


def test_port_465_uses_implicit_tls_even_when_starttls_disabled(smtp_stubs):
    plain, ssl = smtp_stubs
    server = _sender(False, 465)._get_connection()
    assert server is ssl[0]
    assert plain == []
