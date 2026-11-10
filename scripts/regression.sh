#!/usr/bin/env bash
# 项目回归门禁（合并 worktree 前由 git-merge-worktree 调用，也可手动执行）。
set -euo pipefail

cd "$(dirname "$0")/.."

echo "[regression] locate_turn 计数口径与活动链一致性 ..."
python3 tests/test_locate_turn.py

echo "[regression] PASS"
