#!/usr/bin/env python3
"""
自动更新模块
启动时检查GitHub仓库是否有新版本，如有则拉取更新并重启
包含分支名校验、GitHub Token认证、健康检查和重启次数限制
"""

import glob
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import config

logger = logging.getLogger(__name__)


def _which_or_default(cmd, default=None):
    """解析命令的完整路径，失败时返回默认值"""
    path = shutil.which(cmd)
    return path if path else default


# 合法分支名字符集：仅允许字母、数字、下划线、连字符、点号、斜杠
SAFE_BRANCH_PATTERN = re.compile(r"^[a-zA-Z0-9_\-\./]+$")

# 重启计数文件路径（用于防止无限重启循环）
_RESTART_COUNT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".restart_count")

# 允许 urlopen 使用的安全协议白名单（防止 file:// 等协议被利用）
_ALLOWED_URL_SCHEMES = ("http", "https")


def _safe_urlopen(req, timeout: int = 15):
    """
    安全地发起 URL 请求：仅允许 http/https 协议后再调用 urlopen

    说明:
        直接调用 urlopen 时，攻击者可能构造 file:// 等协议读取本地文件
        （Bandit B310 / CWE-22）。此处先校验目标 URL 的协议，
        非 http/https 时记录 warning 并抛出异常，由调用方按原有语义
        捕获后返回空字符串。

    Args:
        req: urllib.request.Request 对象或 URL 字符串
        timeout: 请求超时秒数

    Returns:
        urlopen 返回的响应对象

    Raises:
        ValueError: 当目标 URL 的协议不是 http/https 时
    """
    # 兼容 Request 对象与普通字符串两种入参
    target_url = req.full_url if hasattr(req, "full_url") else str(req)
    scheme = urllib.parse.urlsplit(target_url).scheme.lower()
    if scheme not in _ALLOWED_URL_SCHEMES:
        logger.warning(
            "拒绝非 http/https 协议的 URL 请求 (scheme=%s): %s",
            scheme or "无",
            target_url,
        )
        raise ValueError(f"不支持的 URL 协议: {scheme!r}，仅允许 http/https")
    return urllib.request.urlopen(req, timeout=timeout)


def _resolve_git_path() -> str:
    """解析 git 可执行文件的完整路径，防止 PATH 劫持 (S607)"""
    import shutil

    return shutil.which("git") or "/usr/bin/git"


GIT_PATH = _resolve_git_path()


class AutoUpdater:
    """自动更新器：检查GitHub远程仓库更新并应用"""

    def __init__(self, repo: str | None = None, branch: str | None = None):
        self.repo = repo or config.GITHUB_REPO
        self.branch = branch or config.UPDATE_BRANCH
        self.project_dir = os.path.dirname(os.path.abspath(__file__))

    def check_and_update(self) -> bool:
        """
        检查并执行更新
        Returns:
            如果执行了更新返回True，否则返回False
        """
        if not self.repo:
            logger.info("未配置GitHub仓库，跳过自动更新检查")
            return False

        logger.info("检查更新: %s/%s", self.repo, self.branch)

        remote_commit = self._get_remote_commit()
        if not remote_commit:
            logger.warning("获取远程版本失败，跳过更新")
            return False

        local_commit = self._get_local_commit()
        if not local_commit:
            logger.warning("获取本地版本失败，跳过更新")
            return False

        if remote_commit == local_commit:
            logger.info("当前已是最新版本: %s", local_commit[:8])
            return False

        logger.info("发现新版本: 本地 %s -> 远程 %s", local_commit[:8], remote_commit[:8])
        return self._apply_update(local_commit)

    def _get_remote_commit(self) -> str:
        """
        通过GitHub API获取远程最新commit hash
        支持通过 GITHUB_TOKEN 环境变量认证，访问私有仓库并提升速率限制
        Returns:
            commit SHA 字符串，失败返回空字符串
        """
        try:
            api_url = f"https://api.github.com/repos/{self.repo}/commits/{self.branch}"
            headers = {
                "Accept": "application/vnd.github.v3+json",
                "User-Agent": "MailCommandBot-Updater/1.0",
            }
            # 如果配置了 GitHub Token，添加认证头
            token = config.GITHUB_TOKEN.strip()
            if token:
                headers["Authorization"] = f"token {token}"
            # 校验 URL scheme，防止 file:// 等非 HTTP 协议 (CWE-918, B310)
            if not api_url.lower().startswith(("http://", "https://")):
                logger.warning("拒绝非 HTTP(S) 协议 URL: %s", api_url)
                return ""
            req = urllib.request.Request(api_url, headers=headers)
            with _safe_urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return data.get("sha", "")
        except urllib.error.HTTPError as e:
            logger.warning("GitHub API HTTP 错误 %d: %s", e.code, e.reason)
            return ""
        except urllib.error.URLError as e:
            logger.warning("GitHub API 网络错误: %s", e.reason)
            return ""
        except Exception as e:
            logger.warning("获取远程commit失败: %s", e)
            return ""

    def _get_local_commit(self) -> str:
        """获取本地git仓库当前commit hash"""
        try:
            result = subprocess.run(
                [GIT_PATH, "rev-parse", "HEAD"],
                cwd=self.project_dir,
                capture_output=True,
                text=True,
                check=True,
                timeout=300,
            )
            return result.stdout.strip()
        except subprocess.CalledProcessError as e:
            logger.warning("获取本地commit失败 (返回码 %d): %s", e.returncode, e.stderr.strip())
            return ""
        except FileNotFoundError:
            logger.warning("git 命令不存在")
            return ""
        except Exception as e:
            logger.warning("获取本地commit失败: %s", e)
            return ""

    def _apply_update(self, previous_commit: str = "") -> bool:
        """
        执行git pull更新
        包含分支名校验，防止参数注入
        Args:
            previous_commit: 更新前的 HEAD，健康检查失败时用于回退
        Returns:
            是否更新成功
        """
        # 分支名校验：限制为合法字符集，防止参数注入
        if not self.branch or not SAFE_BRANCH_PATTERN.match(self.branch):
            logger.error("非法分支名，拒绝更新: %s", self.branch)
            return False

        try:
            logger.info("开始执行更新 (分支: %s)...", self.branch)
            # 设置 git 安全环境变量，防止读取系统级配置和终端交互提示
            os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
            os.environ["GIT_TERMINAL_PROMPT"] = "0"
            result = subprocess.run(  # nosec B603 - 静态 git 路径与固定子命令，branch 已在上方校验
                [GIT_PATH, "pull", "origin", self.branch],
                cwd=self.project_dir,
                capture_output=True,
                text=True,
                check=False,
                timeout=300,
            )
            if result.returncode != 0:
                logger.error("git pull 失败 (返回码 %d): %s", result.returncode, result.stderr.strip())
                return False

            logger.info("更新成功: %s", result.stdout.strip())

            # 更新后健康检查：编译所有 Python 文件确认语法无误
            if not self._health_check():
                logger.error("更新后健康检查失败，回滚更新")
                self._rollback(previous_commit)
                return False

            return True

        except FileNotFoundError:
            logger.error("git 命令不存在，无法执行更新")
            return False
        except Exception as e:
            logger.error("执行更新失败: %s", e)
            return False

    def _health_check(self) -> bool:
        """
        更新后健康检查：编译所有 Python 文件确认语法无误
        Returns:
            所有文件语法检查是否通过
        """
        try:
            py_files = glob.glob(os.path.join(self.project_dir, "**", "*.py"), recursive=True)
            # 排除虚拟环境和测试目录
            py_files = [f for f in py_files if "/venv/" not in f and "/.venv/" not in f and "/__pycache__/" not in f]
            if not py_files:
                logger.warning("未找到 Python 文件，跳过健康检查")
                return True

            for py_file in py_files:
                result = subprocess.run(
                    [sys.executable, "-m", "py_compile", py_file],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=300,
                )
                if result.returncode != 0:
                    logger.error(
                        "文件 %s 语法检查失败: %s",
                        os.path.basename(py_file),
                        result.stderr.strip(),
                    )
                    return False

            logger.info("健康检查通过 (%d 个文件)", len(py_files))
            return True

        except Exception as e:
            logger.error("健康检查过程异常: %s", e)
            return False

    def _rollback(self, previous_commit: str = "") -> None:
        """回滚到更新前的版本。

        git pull 会推进 HEAD，`git checkout -- .` 只丢弃工作区改动，
        并不能让 HEAD 回到更新前；健康检查失败时若只做 checkout，
        新版本（含语法错误）仍留在仓库中，重启后会直接加载坏代码。
        因此已知更新前 commit 时用 reset --hard 回到该提交。
        """
        try:
            logger.info("正在回滚更新...")
            if previous_commit:
                # commit 来自 _get_local_commit() 的 git rev-parse 输出，作为
                # git 子命令参数列表传入，不经过 shell。
                cmd = [GIT_PATH, "reset", "--hard", previous_commit]
            else:
                cmd = [GIT_PATH, "checkout", "--", "."]
            result = subprocess.run(  # nosec B603 - 静态 git 路径与固定子命令
                cmd,
                cwd=self.project_dir,
                capture_output=True,
                text=True,
                check=False,
                timeout=300,
            )
            if result.returncode != 0:
                logger.error("回滚命令失败 (返回码 %d): %s", result.returncode, result.stderr.strip())
            else:
                logger.info("回滚完成")
        except Exception as e:
            logger.error("回滚失败: %s", e)

    def restart(self) -> bool:
        """
        重启当前进程（含重启次数限制）
        Returns:
            是否允许重启（超过最大重启次数时返回 False）
        """
        # 读取并检查重启次数
        count = self._read_restart_count()
        if count >= config.MAX_RESTART_COUNT:
            logger.error(
                "重启次数已达上限 (%d/%d)，拒绝重启，请人工排查",
                count,
                config.MAX_RESTART_COUNT,
            )
            return False

        # 增加重启计数
        self._increment_restart_count()

        logger.info("正在重启服务... (第 %d/%d 次)", count + 1, config.MAX_RESTART_COUNT)
        time.sleep(1)

        python = sys.executable
        args = [python, *sys.argv]
        os.execv(python, args)
        # execv 不会返回，如果到达这里说明重启失败
        return False

    @staticmethod
    def _read_restart_count() -> int:
        """读取重启计数"""
        try:
            if os.path.exists(_RESTART_COUNT_FILE):
                with open(_RESTART_COUNT_FILE, encoding="utf-8") as f:
                    return int(f.read().strip())
        except (OSError, ValueError):
            pass
        return 0

    @staticmethod
    def _increment_restart_count() -> None:
        """增加重启计数（使用临时文件 + os.rename 实现原子写入）"""
        try:
            count = AutoUpdater._read_restart_count() + 1
            # 写入临时文件，然后原子性重命名，防止写入过程中崩溃导致文件损坏
            tmp_file = _RESTART_COUNT_FILE + ".tmp"
            with open(tmp_file, "w", encoding="utf-8") as f:
                f.write(str(count))
            os.rename(tmp_file, _RESTART_COUNT_FILE)
        except OSError as e:
            logger.warning("无法写入重启计数文件: %s", e)
            # 清理可能残留的临时文件
            try:
                tmp = _RESTART_COUNT_FILE + ".tmp"
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass

    @staticmethod
    def reset_restart_count() -> None:
        """重置重启计数（服务正常运行超过一定时间后调用）"""
        try:
            if os.path.exists(_RESTART_COUNT_FILE):
                if os.path.exists(_RESTART_COUNT_FILE):
                    os.remove(_RESTART_COUNT_FILE)
                logger.info("重启计数已重置")
        except OSError as e:
            logger.warning("无法删除重启计数文件: %s", e)


def check_update_on_start():
    """启动时检查更新的便捷函数"""
    if not config.CHECK_UPDATE_ON_START:
        return

    updater = AutoUpdater()
    updated = updater.check_and_update()
    if updated:
        logger.info("代码已更新，即将重启以应用新版本")
        if not updater.restart():
            logger.error("自动重启失败，服务将以更新后的代码继续运行")
