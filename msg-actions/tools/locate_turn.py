#!/usr/bin/env python3
"""定位某个渲染实例（TurnDuration 的 requestId）在会话 transcript 里的位置。

输出 "<该轮之前有几条真人发言> <真人发言总数>"，例如 "3 7"：
这一轮结束后还有 4 条发言，应从第 4 条之前截断。定位不到时什么都不打印。

性能：先按字节找 uuid（不做 JSON 解析），只对 type=user 的行做解析来数发言。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys


def project_dir(cwd: str) -> str:
    # 目录编码规则：'/' 和 '_' 都变成 '-'
    return cwd.replace("/", "-").replace("_", "-")


def resolve_transcript(session_id: str, cwd: str) -> str | None:
    root = os.path.expanduser("~/.claude/projects")
    exact = os.path.join(root, project_dir(cwd), f"{session_id}.jsonl")
    if os.path.exists(exact):
        return exact
    matches = glob.glob(os.path.join(root, "*", f"{session_id}.jsonl"))
    return matches[0] if matches else None


def is_prompt(obj: dict) -> bool:
    if obj.get("type") != "user":
        return False
    content = (obj.get("message") or {}).get("content")
    if isinstance(content, list):
        if any(isinstance(block, dict) and block.get("type") == "tool_result" for block in content):
            return False
        text = "".join(
            block.get("text", "") for block in content if isinstance(block, dict) and block.get("type") == "text"
        )
        return bool(text.strip())
    return bool((content or "").strip())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--session", required=True)
    ap.add_argument("--cwd", required=True)
    ap.add_argument("--request", required=True)
    args = ap.parse_args()

    path = resolve_transcript(args.session, args.cwd)
    if not path:
        return 0

    with open(path, encoding="utf-8") as handle:
        text = handle.read()

    # ① 字节级找目标行：定位不到再看是否被前缀/后缀裁剪过
    needle = f'"uuid":"{args.request}"'
    offset = text.find(needle)
    if offset < 0:
        return 0
    target_line = text.count("\n", 0, offset) + 1

    # ② 只解析 type=user 的行来数发言
    before = 0
    total = 0
    for number, line in enumerate(text.splitlines(), 1):
        if '"type":"user"' not in line and '"type": "user"' not in line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not is_prompt(obj):
            continue
        total += 1
        if number <= target_line:
            before += 1

    print(f"{before} {total}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
