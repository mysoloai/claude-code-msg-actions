#!/usr/bin/env python3
"""定位某个渲染实例（TurnDuration）在会话 transcript 里的位置。

输出 "<该轮结束处之前(含)的真人发言数> <活动链真人发言总数>"，例如 "3 7"。

计数口径与 session_fork.py 完全一致：只数 **活动链** 上的用户发言
（从最后一个带 uuid 的节点沿 parentUuid 回溯），剔除 rewind / 消息编辑
留下的废弃分支；meta / tool_result / 系统注入包装行同样排除。
两处口径必须一致，否则 UI 传出的 index 会超出 session_fork 的编号范围
（历史 bug：本会话活动链 42 条，旧实现按全量行数出 60 条，按钮传 #57 报错）。

退出码：
  0  正常：找到目标并打印计数；或目标 uuid 不在文件里（打印空，调用方回退）
  2  目标 uuid 在文件里但不在活动链上（废弃分支）——调用方应明确失败，
     不要用猜测位置分叉
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import session_fork  # noqa: E402  同目录脚本，复用其活动链与发言筛选口径


def resolve_transcript(session: str) -> Path | None:
    """与 session_fork 的 --session 解析保持一致：先按路径，再按会话 ID 全局查找。"""
    p = Path(session).expanduser()
    if p.suffix == ".jsonl" or p.exists():
        return p.resolve() if p.exists() else None
    return session_fork.session_path_by_id(session)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--session", required=True, help="会话 ID 或 .jsonl 路径")
    ap.add_argument("--cwd", default="", help="兼容旧调用；解析以 --session 为准")
    ap.add_argument("--request", required=True, help="目标消息的 uuid")
    args = ap.parse_args()

    path = resolve_transcript(args.session)
    if not path:
        return 0

    try:
        info = session_fork.analyze(path)
    except Exception as exc:  # 解析失败按“定位不到”处理，让调用方回退
        print(f"⚠️ analyze failed: {exc}", file=sys.stderr)
        return 0

    active = info["active"]
    prompts = info["prompts"]

    target_line = None
    target_off_chain = False
    for number, (_, obj) in enumerate(info["lines"], 1):
        if not obj or obj.get("uuid") != args.request:
            continue
        target_line = number
        target_off_chain = args.request not in active
        break

    if target_line is None:
        # 不在文件里：交给调用方用渲染侧消息回退定位
        return 0

    if target_off_chain:
        print(f"OFF_CHAIN {args.request}", file=sys.stderr)
        return 2

    before = sum(1 for p in prompts if p["line"] <= target_line)
    print(f"{before} {len(prompts)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
