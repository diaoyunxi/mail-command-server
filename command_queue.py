#!/usr/bin/env python3
"""按到达顺序串行执行命令邮件。

SMTP（异步事件循环 + 线程池）与 POP3/IMAP（后台轮询线程）可能同时把命令
交给执行器；依赖状态的命令若并发执行，会以完成顺序而非收信顺序改变系统状态。
单 worker 的 FIFO 队列保证所有命令按提交（即到达）顺序逐个执行。
"""

from __future__ import annotations

import logging
import queue
import threading
from concurrent.futures import Future

logger = logging.getLogger(__name__)


class CommandQueue:
    def __init__(self):
        self._queue: queue.Queue = queue.Queue()
        self._worker = threading.Thread(target=self._run, name="command-queue", daemon=True)
        self._worker.start()

    def _run(self) -> None:
        while True:
            future, fn, args = self._queue.get()
            try:
                future.set_result(fn(*args))
            except BaseException as e:  # 不能让一个失败任务拖死 worker
                future.set_exception(e)
            finally:
                self._queue.task_done()

    def submit(self, fn, *args) -> Future:
        """提交一个按 FIFO 顺序执行的任务，返回可取结果的 Future。"""
        future: Future = Future()
        self._queue.put((future, fn, args))
        return future


_instance: CommandQueue | None = None
_lock = threading.Lock()


def get_queue() -> CommandQueue:
    global _instance
    with _lock:
        if _instance is None:
            _instance = CommandQueue()
        return _instance
