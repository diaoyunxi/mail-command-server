"""回归用例：健康检查失败后必须回退到更新前的 commit。"""

import os
import sys
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import auto_updater  # noqa: E402
from auto_updater import AutoUpdater  # noqa: E402


def _ok_result():
    return SimpleNamespace(returncode=0, stdout="", stderr="")


def test_check_and_update_passes_local_commit(monkeypatch):
    updater = AutoUpdater(repo="owner/repo", branch="main")
    monkeypatch.setattr(updater, "_get_remote_commit", lambda: "n" * 40)
    monkeypatch.setattr(updater, "_get_local_commit", lambda: "o" * 40)
    seen = []
    monkeypatch.setattr(updater, "_apply_update", lambda prev=None: seen.append(prev) or True)
    assert updater.check_and_update() is True
    assert seen == ["o" * 40]


def test_health_check_failure_resets_to_previous_commit(monkeypatch):
    updater = AutoUpdater(repo="owner/repo", branch="main")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return _ok_result()

    monkeypatch.setattr(auto_updater.subprocess, "run", fake_run)
    monkeypatch.setattr(updater, "_health_check", lambda: False)

    assert updater._apply_update("o" * 40) is False
    assert calls[0] == [auto_updater.GIT_PATH, "pull", "origin", "main"]
    assert calls[-1] == [auto_updater.GIT_PATH, "reset", "--hard", "o" * 40]


def test_rollback_without_previous_commit_keeps_checkout(monkeypatch):
    updater = AutoUpdater(repo="owner/repo", branch="main")
    with mock.patch.object(auto_updater.subprocess, "run", return_value=_ok_result()) as run:
        updater._rollback()
    assert run.call_args.args[0] == [auto_updater.GIT_PATH, "checkout", "--", "."]
