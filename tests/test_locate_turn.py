#!/usr/bin/env python3
"""locate_turn.py 与 session_fork.py 计数口径一致性回归测试。

历史 bug：UI 按钮用 locate_turn.py 的计数计算 fork index，但旧实现按
JSONL 全量行数数用户发言，session_fork.py 只数活动链；有 rewind/编辑
废弃分支时 index 偏大，报「没有 #N 这条发言（本会话共 M 条）」。

运行：python3 tests/test_locate_turn.py
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TOOLS = REPO / "msg-actions" / "tools"
LOCATE = TOOLS / "locate_turn.py"


def line(uuid, parent, typ, text, request_id=None):
    obj = {
        "type": typ,
        "uuid": uuid,
        "parentUuid": parent,
        "message": {
            "role": "user" if typ == "user" else "assistant",
            "content": [{"type": "text", "text": text}],
        },
        "timestamp": "2026-11-10T10:00:00Z",
    }
    if request_id:
        obj["requestId"] = request_id
    return json.dumps(obj, ensure_ascii=False)


def build_session(tmp: str) -> Path:
    """活动链 u1→a1→u2→a2；x1→xa 是 rewind 留下的废弃草稿分支。"""
    lines = [
        line("u1", None, "user", "第一条发言"),
        line("a1", "u1", "assistant", "回答一", request_id="req-a1"),
        line("x1", "a1", "user", "被 rewind 的草稿发言"),
        line("xa", "x1", "assistant", "废弃回答", request_id="req-xa"),
        line("u2", "a1", "user", "第二条发言"),
        line("a2", "u2", "assistant", "回答二", request_id="req-a2"),
    ]
    p = Path(tmp) / "session.jsonl"
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


def run_locate(path: Path, request: str):
    return subprocess.run(
        [sys.executable, str(LOCATE), "--session", str(path), "--cwd", str(path.parent),
         "--request", request],
        capture_output=True, text=True,
    )


class LocateTurnTest(unittest.TestCase):
    def test_active_chain_count_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = build_session(tmp)
            r = run_locate(p, "a1")
            self.assertEqual(r.returncode, 0, r.stderr)
            # 活动链只有 u1/u2 两条；旧实现会把废弃分支的 x1 也算进去（3 条）
            self.assertEqual(r.stdout.strip(), "1 2")

    def test_off_chain_target_explicit_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = build_session(tmp)
            r = run_locate(p, "xa")
            self.assertEqual(r.returncode, 2)
            self.assertIn("OFF_CHAIN", r.stderr)
            self.assertEqual(r.stdout.strip(), "")

    def test_missing_target_returns_empty_for_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = build_session(tmp)
            r = run_locate(p, "not-exist")
            self.assertEqual(r.returncode, 0)
            self.assertEqual(r.stdout.strip(), "")

    def test_counts_match_session_fork_analyze(self):
        sys.path.insert(0, str(TOOLS))
        import session_fork
        with tempfile.TemporaryDirectory() as tmp:
            p = build_session(tmp)
            info = session_fork.analyze(p)
            self.assertEqual(len(info["prompts"]), 2)
            r = run_locate(p, "u2")
            self.assertEqual(r.returncode, 0, r.stderr)
            before, total = r.stdout.strip().split()
            self.assertEqual(int(total), len(info["prompts"]))
            self.assertEqual(int(before), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
