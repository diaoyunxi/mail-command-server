#!/usr/bin/env python3
"""命令邮件的投递状态持久化。

解决的问题：
1. 重投（SMTP 连接丢失后客户端重试、POP3/IMAP 处理完但删除/标记前崩溃）
   会让命令重复执行，副作用重复发生。
2. 命令已执行但回复邮件发送失败时，不能直接删信/标记已读，也不能在重投时
   再次执行命令；应把已算出的回复保存下来，重投时补发。

状态分两级：
- pending[mid]：命令已执行、回复失败，保存回复载荷，重投时只补发回复
- done：回复已成功送达（或确认无需回复），重投时直接跳过

文件为 JSON，写入采用临时文件 + os.replace 原子替换，避免崩溃时写坏状态。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import threading
from email import policy
from email.parser import BytesParser

import config

logger = logging.getLogger(__name__)

# 最多保留的已完成 ID 数，防止状态文件无限增长
MAX_DONE_RECORDS = 5000


def message_id(raw_data: bytes) -> str:
    """从 Message-ID 头取稳定 ID；缺失时用内容 hash 兜底。"""
    try:
        msg = BytesParser(policy=policy.default).parsebytes(raw_data)
        mid = (msg.get("Message-ID") or "").strip()
        if mid:
            return mid
    except Exception as e:
        logger.debug("解析 Message-ID 失败，改用内容摘要: %s", e)
    return "sha256:" + hashlib.sha256(raw_data or b"").hexdigest()


class DeliveryState:
    """线程安全的投递状态存储。"""

    def __init__(self, path: str | None = None):
        self.path = (
            path
            or getattr(config, "DELIVERY_STATE_FILE", "")
            or os.path.join(os.path.dirname(os.path.abspath(__file__)), ".delivery_state.json")
        )
        self._lock = threading.Lock()
        self._data: dict[str, dict] = {"done": [], "pending": {}}
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data.get("done"), list) and isinstance(data.get("pending"), dict):
                self._data = {"done": data["done"], "pending": data["pending"]}
        except (FileNotFoundError, ValueError, TypeError, OSError):
            logger.info("投递状态文件不存在或损坏，使用空状态: %s", self.path)

    def _save_locked(self) -> None:
        try:
            directory = os.path.dirname(self.path) or "."
            os.makedirs(directory, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=directory, prefix=".delivery_state.", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(self._data, fh, ensure_ascii=False)
                os.replace(tmp, self.path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        except OSError as e:
            logger.error("持久化投递状态失败: %s", e)

    def is_done(self, mid: str) -> bool:
        with self._lock:
            return mid in self._data["done"]

    def get_pending(self, mid: str) -> dict | None:
        with self._lock:
            payload = self._data["pending"].get(mid)
            return dict(payload) if isinstance(payload, dict) else None

    def set_pending(self, mid: str, payload: dict) -> None:
        with self._lock:
            self._data["pending"][mid] = payload
            self._save_locked()

    def mark_done(self, mid: str) -> None:
        with self._lock:
            self._data["pending"].pop(mid, None)
            done = self._data["done"]
            if mid not in done:
                done.append(mid)
            if len(done) > MAX_DONE_RECORDS:
                self._data["done"] = done[-MAX_DONE_RECORDS:]
            self._save_locked()


_default_state: DeliveryState | None = None
_default_lock = threading.Lock()


def get_state() -> DeliveryState:
    global _default_state
    with _default_lock:
        if _default_state is None:
            _default_state = DeliveryState()
        return _default_state
