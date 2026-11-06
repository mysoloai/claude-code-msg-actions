#!/usr/bin/env python3
"""在没有 Orca 的环境里，用一个可用终端打开命令。

优先 macOS 的 Terminal.app，其次 Linux 常见终端模拟器。
命令写进临时脚本再由终端执行，避免多层引号。
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile


def make_script(command: str, cwd: str) -> str:
    # .command 后缀 + 可执行位：macOS 用 `open` 拉起即可由终端执行，不需要「自动化」权限
    handle, path = tempfile.mkstemp(prefix="msg-actions-run-", suffix=".command")
    with os.fdopen(handle, "w", encoding="utf-8") as f:
        f.write("#!/bin/bash\n")
        f.write(f"cd {shell_quote(cwd)} || exit 1\n")
        f.write(command + "\n")
        f.write("echo\necho '[msg-actions] 会话已结束，本窗口可关闭'\n")
    os.chmod(path, 0o755)
    return path


def shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def open_macos(script: str) -> tuple[bool, str]:
    # `open` 不需要 AppleScript 自动化授权；系统会用默认终端执行 .command
    try:
        result = subprocess.run(["open", script], capture_output=True, text=True, timeout=20)
    except Exception as exc:
        return False, str(exc)
    return result.returncode == 0, (result.stderr or "").strip()


def open_linux(script: str) -> tuple[bool, str]:
    candidates = [
        ["x-terminal-emulator", "-e", "bash", script],
        ["gnome-terminal", "--", "bash", script],
        ["konsole", "-e", "bash", script],
        ["xterm", "-e", "bash", script],
    ]
    for argv in candidates:
        if not shutil.which(argv[0]):
            continue
        try:
            result = subprocess.run(argv, capture_output=True, text=True, timeout=30)
            if result.returncode == 0:
                return True, ""
        except Exception:
            continue
    return False, "没有可用的终端模拟器（x-terminal-emulator / gnome-terminal / konsole / xterm 均不可用）"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cwd", required=True)
    ap.add_argument("--command", required=True)
    args = ap.parse_args()

    script = make_script(args.command, args.cwd)
    if sys.platform == "darwin":
        ok, err = open_macos(script)
    else:
        ok, err = open_linux(script)

    if not ok:
        print(err or "打开终端失败", file=sys.stderr)
        return 1
    print(script)
    return 0


if __name__ == "__main__":
    sys.exit(main())
