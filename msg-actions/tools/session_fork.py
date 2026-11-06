#!/usr/bin/env python3
"""session-fork — 从 Claude Code 会话的任意历史用户发言之前分叉出新会话。

在会话 JSONL 层等价复刻「/branch（复制会话） + /rewind（回退到目标发言之前）」组合，
全程可自动执行、源会话零改动：
  复制源 transcript → 截断到目标发言之前（剔除链外的废弃草稿支线，保留并行工具结果支线）
  → 逐行改写 sessionId（camel）为新 UUID 落盘在原项目目录
  → 在 Orca 新标签中 `claude --resume <新ID>` 续聊。
  → 默认【源会话保持不动】（v1.2.0 起）；只有显式加 --rewind-source 才会把源会话回退到
    「发起分叉的那条发言」之前（延迟 detached 执行 + 新发言守护 + 备份）——见 SKILL.md「源会话回退」。

用法:
  session_fork.py list [--count 20] [--grep 词]
  session_fork.py fork --index N [--name 标签标题] [--no-open] [--no-focus]
                 [--rewind-source] [--rewind-delay 30] [--rewind-cut <uuid|#编号>]
  session_fork.py rewind-source --cut-uuid <uuid> [--delay N] [--force] [--no-reopen]
                 # 单独的回退工具（fork 仅在 --rewind-source 时自动排队；此入口供手动/补救）
                 # 回退成功后默认自动「关掉当前标签 → 用回退后的记录重新打开」——见 SKILL.md「回退后自动重开」
通用参数（可放在子命令前后任意位置）:
  --session <会话ID|.jsonl路径>   显式指定源会话
  --probe <token>                一次性定位 token：agent 把 token 原样写进调用命令行，
                                 脚本在近 72h 的会话文件里反查——同项目多会话并发时的精确定位手段
  --json                         机器可读输出

源会话定位顺序: --session → $CLAUDE_CODE_SESSION_ID → --probe → 祖先进程 --session-id → 目录内最新。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shlex
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

PROJECTS = Path.home() / ".claude" / "projects"
PROBE_WINDOW_H = 72


def resume_command(sid: str, task: str | None = None) -> str:
    """构造新标签的启动命令。

    task 非空时作为**位置参数 prompt** 传给 claude（`claude --resume <id> "<prompt>"`），
    新会话开标签后立刻开始执行该任务，不需要人工再输入一句。
    """
    cmd = f"claude --resume {sid}"
    if task:
        cmd += " " + shlex.quote(task)
    return cmd
REWIND_DIR = Path.home() / ".claude" / "session-fork"
REWIND_LOG = REWIND_DIR / "rewind.log"
REWIND_BACKUP_DIR = REWIND_DIR / "backups"
DEFAULT_REWIND_DELAY = 30
REOPEN_DELAY = 3          # 回退完成后、重开标签前的缓冲秒数
ORCA_HANDLE_ENV = "ORCA_TERMINAL_HANDLE"
# 这些前缀开头的是系统注入行（任务通知 / 命令回显 / 纯包装 / 中断标记），不算“用户发言”
META_PREFIXES = ("<task-notification", "<command-", "<local-command", "<system-reminder", "[Request interrupted")


def die(msg: str, code: int = 1):
    print(f"❌ {msg}", file=sys.stderr)
    sys.exit(code)


def warn(msg: str):
    print(f"⚠️ {msg}", file=sys.stderr)


# ------------------------------------------------------------------ 源会话定位
def session_path_by_id(sid: str) -> Path | None:
    hits = sorted(glob.glob(str(PROJECTS / "*" / f"{sid}.jsonl")))
    return Path(hits[0]) if hits else None


def recent_transcripts(hours: int = PROBE_WINDOW_H) -> list[Path]:
    cutoff = time.time() - hours * 3600
    out = []
    for proj in PROJECTS.glob("*"):
        if not proj.is_dir():
            continue
        for f in proj.glob("*.jsonl"):  # 只取项目根下，天然排除 <会话ID>/subagents/
            try:
                if f.stat().st_mtime >= cutoff:
                    out.append(f)
            except OSError:
                pass
    return out


def head_objs(path: Path, n: int = 120):
    out = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for i, ln in enumerate(f):
            if i >= n:
                break
            try:
                out.append(json.loads(ln))
            except Exception:
                continue
    return out


def session_cwd(path: Path) -> str | None:
    for o in head_objs(path):
        if o.get("cwd"):
            return o["cwd"]
    return None


def find_by_probe(probe: str) -> list[Path]:
    hits, token = [], probe.encode()
    for f in recent_transcripts():
        try:
            if token in f.read_bytes():
                hits.append(f)
        except OSError:
            continue
    return hits


def find_by_ancestor() -> str | None:
    """沿进程祖先找 claude 主进程命令行里的 --session-id（env 被剥离时的兜底）。"""
    pid = os.getpid()
    for _ in range(12):
        try:
            ppid = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)],
                                  capture_output=True, text=True).stdout.strip()
            if not ppid:
                return None
            ppid_i = int(ppid)
            cmd = subprocess.run(["ps", "-o", "command=", "-p", str(ppid_i)],
                                 capture_output=True, text=True).stdout
        except (ValueError, OSError):
            return None
        m = re.search(r"--session-id[= ]([0-9a-fA-F-]{36})", cmd)
        if m:
            return m.group(1)
        if ppid_i <= 1:
            return None
        pid = ppid_i
    return None


def resolve_source(args) -> Path:
    if args.session:
        p = Path(args.session).expanduser()
        if p.suffix == ".jsonl" or p.exists():
            if not p.exists():
                die(f"会话文件不存在：{p}")
            return p.resolve()
        found = session_path_by_id(args.session)
        if found:
            return found.resolve()
        die(f"找不到会话 {args.session}（--session 支持会话 ID 或 .jsonl 路径）")
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if sid:
        found = session_path_by_id(sid)
        if found:
            return found.resolve()
        warn(f"$CLAUDE_CODE_SESSION_ID={sid} 无对应文件，继续回退定位")
    if args.probe:
        hits = find_by_probe(args.probe)
        if len(hits) == 1:
            return hits[0].resolve()
        if len(hits) > 1:
            die("probe 命中多个会话文件，请用 --session 显式指定：\n  " + "\n  ".join(map(str, hits)))
        warn("probe 未命中（token 可能不在近 72h 窗口内），继续回退定位")
    sid = find_by_ancestor()
    if sid:
        found = session_path_by_id(sid)
        if found:
            return found.resolve()
    cands = sorted(recent_transcripts(24 * 14), key=lambda f: f.stat().st_mtime, reverse=True)
    if not cands:
        die("找不到任何会话 transcript（~/.claude/projects 下为空？）")
    cwd = os.path.realpath(os.getcwd())
    for f in cands:
        c = session_cwd(f)
        if c and os.path.realpath(c) == cwd:
            warn(f"未定位到确切会话，自动选择项目目录内最新会话：{f.name}（可用 --session 指定）")
            return f.resolve()
    warn(f"未定位到确切会话，自动选择最近会话：{cands[0].name}（可用 --session 指定）")
    return cands[0].resolve()


# ------------------------------------------------------------------ transcript 解析
def load_lines(path: Path):
    lines = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for ln in f.read().splitlines():
            try:
                lines.append((ln, json.loads(ln)))
            except Exception:
                lines.append((ln, None))
    return lines


def extract_user_text(o) -> str:
    c = (o.get("message") or {}).get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(b.get("text") or "" for b in c
                         if isinstance(b, dict) and b.get("type") == "text")
    return ""


def strip_leading_reminders(text: str) -> str:
    """剥掉开头连续的 <system-reminder>...</system-reminder> 包装块。"""
    t = text.lstrip()
    while t.startswith("<system-reminder>"):
        end = t.find("</system-reminder>")
        if end < 0:
            break
        t = t[end + len("</system-reminder>"):].lstrip()
    return t


def collapse(text: str, limit: int = 88) -> str:
    t = " ".join(text.split())
    return t[:limit] + ("…" if len(t) > limit else "")


def local_ts(ts: str) -> str:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%m-%d %H:%M")
    except Exception:
        return "??"


def analyze(path: Path) -> dict:
    lines = load_lines(path)
    by_uuid = {o["uuid"]: o for _, o in lines if o and o.get("uuid")}
    # 活动链：从文件最后一个带 uuid 的节点沿 parentUuid 回溯（与 resume 加载链一致，
    # 天然剔除 rewind 尾巴 / 消息编辑产生的废弃分支）
    active, cur = set(), None
    for _, o in reversed(lines):
        if o and o.get("uuid"):
            cur = o["uuid"]
            break
    while cur and cur in by_uuid and cur not in active:
        active.add(cur)
        cur = by_uuid[cur].get("parentUuid")
    prompts = []
    for i, (_, o) in enumerate(lines, 1):
        if not o or o.get("type") != "user" or o.get("uuid") not in active:
            continue
        if o.get("isMeta") or o.get("toolUseResult") is not None:
            continue
        c = (o.get("message") or {}).get("content")
        if isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
            continue
        text = strip_leading_reminders(extract_user_text(o))
        if not text or text.startswith(META_PREFIXES):
            continue
        prompts.append({
            "index": len(prompts) + 1,
            "line": i,
            "uuid": o["uuid"],
            "parentUuid": o.get("parentUuid"),
            "time": local_ts(o.get("timestamp") or ""),
            "preview": collapse(text),
        })
    return {"path": path, "lines": lines, "by_uuid": by_uuid, "active": active,
            "prompts": prompts, "cwd": session_cwd(path) or str(Path.cwd())}


# ------------------------------------------------------------------ 源会话回退（/rewind 等价物）
def is_prompt_obj(o) -> bool:
    """真实用户发言（排除工具结果 / meta / 系统注入包装行）。"""
    if not o or o.get("type") != "user" or o.get("isMeta") or o.get("toolUseResult") is not None:
        return False
    c = (o.get("message") or {}).get("content")
    if isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
        return False
    text = strip_leading_reminders(extract_user_text(o))
    return bool(text) and not text.startswith(META_PREFIXES)


def find_cut_index(lines, cut_uuid):
    for i, (_, o) in enumerate(lines):
        if o and o.get("uuid") == cut_uuid:
            return i
    return None


def prompts_after(lines, cut_idx):
    """cut_idx 之后（不含）的真实用户发言 uuid 列表。"""
    return [o.get("uuid") for _, o in lines[cut_idx:] if o and is_prompt_obj(o)]


def rewind_log(msg: str):
    REWIND_DIR.mkdir(parents=True, exist_ok=True)
    with open(REWIND_LOG, "a", encoding="utf-8") as f:
        f.write(f"{datetime.now().strftime('%F %T')} {msg}\n")


def resolve_cut(info: dict, spec: str | None):
    """spec: None=最后一条发言；纯数字=#编号；否则按 uuid（全值或前缀）匹配。返回 (uuid|None, preview)。"""
    prompts = info["prompts"]
    if not spec:
        p = prompts[-1] if prompts else None
        return (p["uuid"], p["preview"]) if p else (None, None)
    if spec.isdigit():
        p = next((p for p in prompts if p["index"] == int(spec)), None)
        return (p["uuid"], p["preview"]) if p else (None, None)
    hit = next((p for p in prompts if p["uuid"] == spec or p["uuid"].startswith(spec)), None)
    if hit:
        return (hit["uuid"], hit["preview"])
    for _, o in info["lines"]:
        if o and o.get("uuid") and (o["uuid"] == spec or o["uuid"].startswith(spec)):
            return (o["uuid"], "(非发言节点)")
    return (None, None)


def do_rewind(src: Path, cut_uuid: str, allow: set, force: bool = False) -> dict:
    """把源会话截断到 cut_uuid 这条发言【之前】。备份 → 原子替换；有意料外新发言则放弃。"""
    lines = load_lines(src)
    cut = find_cut_index(lines, cut_uuid)
    if cut is None:
        rewind_log(f"SKIP {src.name}: cut={cut_uuid[:8]} 不存在（可能已回退过）")
        return {"ok": False, "reason": "cut-missing"}
    new_prompts = [u for u in prompts_after(lines, cut) if u not in allow]
    if new_prompts and not force:
        rewind_log("SKIP %s: 回退窗口内检测到新发言 %s（--force 可强制）"
                   % (src.name, ",".join(u[:8] for u in new_prompts)))
        return {"ok": False, "reason": "new-prompts", "new_prompts": new_prompts}
    kept, dropped = lines[:cut], len(lines) - cut
    REWIND_BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    bak = REWIND_BACKUP_DIR / f"{src.stem}.{datetime.now().strftime('%Y%m%d-%H%M%S')}.jsonl.bak"
    with open(src, encoding="utf-8", errors="replace") as f:
        bak.write_text(f.read(), encoding="utf-8")
    tmp = src.with_name(src.name + ".rewind.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        for raw, _ in kept:
            f.write(raw + "\n")
    os.chmod(tmp, os.stat(src).st_mode & 0o777)
    os.replace(tmp, src)
    rewind_log(f"OK {src.name}: 回退到 {cut_uuid[:8]} 之前；保留 {len(kept)} 行 / 删除 {dropped} 行；备份 {bak.name}")
    return {"ok": True, "kept_lines": len(kept), "dropped_lines": dropped, "backup": str(bak)}


def spawn_rewind_later(src: Path, cut_uuid: str, delay: int, allow: set, force: bool = False,
                       reopen: bool = False) -> dict:
    """spawn detached 执行器：bash sleep N 后直接执行（子进程以 --delay 0 + 显式白名单运行，
    保证「新发言守护」用的是【排队时刻】的白名单，而不是执行时刻的现场）。"""
    REWIND_DIR.mkdir(parents=True, exist_ok=True)
    logf = open(REWIND_LOG, "a", encoding="utf-8")
    cmd = [sys.executable, str(Path(__file__).resolve()), "rewind-source",
           "--session", str(src), "--cut-uuid", cut_uuid, "--delay", "0",
           "--allow-users", ",".join(sorted(allow))]
    if force:
        cmd.append("--force")
    # 显式把重开意图传给子进程：不能只传 --reopen，否则 --no-reopen 会在子进程里丢回默认(开启)
    cmd.append("--reopen" if reopen else "--no-reopen")
    if reopen:
        cmd += ["--reopen-delay", "3"]
    inner = " ".join(shlex.quote(a) for a in cmd)
    subprocess.Popen(["/bin/bash", "-c", f"sleep {delay}; exec {inner}"],
                     start_new_session=True, stdout=logf, stderr=logf, cwd=str(src.parent))
    rewind_log(f"QUEUE {src.name}: {delay}s 后回退到 {cut_uuid[:8]} 之前（白名单 {len(allow)} 条"
               f"{'，随后重开标签' if reopen else ''}）")
    return {"queued": True, "delay": delay, "cut_uuid": cut_uuid, "allowed": sorted(allow),
            "reopen": reopen}


def schedule_rewind(src: Path, cut_uuid: str, delay: int, force: bool = False,
                    reopen: bool = False) -> dict:
    """fork 流程用：把「排队时刻已存在的发言」记为白名单后，排队延迟回退。"""
    lines = load_lines(src)
    cut = find_cut_index(lines, cut_uuid)
    if cut is None:
        die(f"回退目标不存在：cut={cut_uuid}")
    allow = set(prompts_after(lines, cut))
    return spawn_rewind_later(src, cut_uuid, delay, allow, force, reopen=reopen)


# ------------------------------------------------------------------ 回退后自动重开（关旧标签 → resume 新标签）
def current_orca_handle() -> str:
    return (os.environ.get(ORCA_HANDLE_ENV) or "").strip()


def current_env_session() -> str:
    return (os.environ.get("CLAUDE_CODE_SESSION_ID") or "").strip()


def reopen_eligible(sid: str) -> bool:
    """仅当「在 Orca 标签里」且「回退的就是当前会话」时才自动重开——防止误关别人的标签。"""
    return bool(current_orca_handle()) and current_env_session() == sid


def spawn_reopen(cwd: str, sid: str, old_handle: str, delay: int = REOPEN_DELAY,
                 title: str | None = None) -> dict:
    """detached：延迟后新建 resume 标签 → 聚焦 → 关旧标签。回退进程随后退出，不受影响。"""
    REWIND_DIR.mkdir(parents=True, exist_ok=True)
    logf = open(REWIND_LOG, "a", encoding="utf-8")
    cmd = [sys.executable, str(Path(__file__).resolve()), "_reopen",
           "--session-id", sid, "--cwd", cwd, "--old-handle", old_handle]
    if title:
        cmd += ["--title", title]
    inner = " ".join(shlex.quote(a) for a in cmd)
    subprocess.Popen(["/bin/bash", "-c", f"sleep {delay}; exec {inner}"],
                     start_new_session=True, stdout=logf, stderr=logf, cwd=cwd)
    rewind_log(f"REOPEN-QUEUE {sid[:8]}: {delay}s 后重开标签（旧 {old_handle[:16]}…）")
    return {"queued": True, "delay": delay, "old_handle": old_handle}


def cmd_reopen(args):
    """内部子命令：先建 resume 新标签并聚焦，成功后再关旧标签（建失败则旧标签保留）。"""
    sid, cwd, old = args.session_id, args.cwd, args.old_handle
    resume_cmd = resume_command(sid)
    title = args.title or f"回退@{datetime.now().strftime('%H:%M')}"
    argv = ["orca", "terminal", "create", "--worktree", f"path:{cwd}",
            "--title", title, "--command", resume_cmd, "--json"]
    if getattr(args, "dry_run", False):
        print(json.dumps({"dry_run": True, "create_argv": argv, "close_handle": old},
                         ensure_ascii=False, indent=2))
        return
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=25)
    except FileNotFoundError:
        rewind_log(f"REOPEN-FAIL {sid[:8]}: orca 未安装（旧标签保留）")
        die("orca 未安装（旧标签保留）", 2)
    except subprocess.TimeoutExpired:
        rewind_log(f"REOPEN-FAIL {sid[:8]}: create 超时（旧标签保留）")
        die("orca create 超时（旧标签保留；可 orca terminal list 核实）", 3)
    try:
        j = json.loads(r.stdout)
    except Exception:
        rewind_log(f"REOPEN-FAIL {sid[:8]}: create 输出无法解析 {(r.stdout or r.stderr).strip()[:120]}")
        die("orca create 输出无法解析（旧标签保留）", 3)
    handle = ((j.get("result") or {}).get("terminal") or {}).get("handle", "")
    if j.get("ok") is not True or not handle:
        rewind_log(f"REOPEN-FAIL {sid[:8]}: create 未返回 handle {json.dumps(j, ensure_ascii=False)[:200]}")
        die("orca create 失败（旧标签保留）", 3)
    subprocess.run(["orca", "terminal", "switch", "--terminal", handle, "--json"],
                   capture_output=True, text=True, timeout=15)
    if old and old != handle:
        try:
            subprocess.run(["orca", "terminal", "close", "--terminal", old, "--tab", "--json"],
                           capture_output=True, text=True, timeout=20)
        except Exception as e:
            rewind_log(f"REOPEN-WARN {sid[:8]}: 关旧标签异常 {e}")
    # 关旧标签可能把焦点拉回去，最后再聚焦一次新标签
    subprocess.run(["orca", "terminal", "switch", "--terminal", handle, "--json"],
                   capture_output=True, text=True, timeout=15)
    rewind_log(f"REOPEN-OK {sid[:8]}: 新标签 {handle[:16]}…，旧标签已关")
    print(json.dumps({"ok": True, "new_handle": handle, "closed": old}, ensure_ascii=False))


# ------------------------------------------------------------------ Orca 新标签
def open_orca(cwd: str, title: str, new_id: str, focus: bool, task: str | None = None):
    """→ (True, "") 成功 / (False, 错误) 失败 / (None, 提示) 结果不明。"""
    resume_cmd = resume_command(new_id, task)
    # 注意：不要给 create 传 --focus —— 实测（2026-10-15）带 --focus 会稳定触发
    # "Timed out waiting for terminal handle after creation"（2/2 复现），且该情况下
    # 标签并未真的创建（与旧注释「通常已开出」相反）。聚焦改为两步走：
    # create 成功拿到 handle 后，再调 `orca terminal switch --terminal <handle>`。
    argv = ["orca", "terminal", "create", "--worktree", f"path:{cwd}", "--title", title,
            "--command", resume_cmd, "--json"]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=25)
    except FileNotFoundError:
        return False, "orca 未安装"
    except subprocess.TimeoutExpired:
        return None, "orca 创建超时（标签是否已开出请以 orca terminal list 核实）"
    try:
        j = json.loads(r.stdout)
    except Exception:
        return False, (r.stdout or r.stderr).strip()[:160]
    if j.get("ok") is not True:
        return False, json.dumps(j, ensure_ascii=False)[:160]
    if focus:
        handle = ((j.get("result") or {}).get("terminal") or {}).get("handle", "")
        if handle:
            try:
                subprocess.run(["orca", "terminal", "switch", "--terminal", handle, "--json"],
                               capture_output=True, text=True, timeout=15)
            except Exception:
                pass  # 聚焦失败不影响：标签已创建
    return True, ""


# ------------------------------------------------------------------ 子命令
def cmd_list(args):
    src = resolve_source(args)
    info = analyze(src)
    prompts = info["prompts"]
    shown = [p for p in prompts if not args.grep or args.grep in p["preview"]][-args.count:]
    if args.json:
        print(json.dumps({"session": src.stem, "path": str(src), "cwd": info["cwd"],
                          "total_prompts": len(prompts), "messages": shown,
                          "note": "分叉点=在所选发言之前；index 为从会话第 1 条起的绝对编号"},
                         ensure_ascii=False, indent=2))
        return
    print(f"会话 {src.stem}")
    print(f"  文件     {src}")
    print(f"  工作目录 {info['cwd']}")
    print(f"  你的发言共 {len(prompts)} 条，以下按时间升序（分叉点 = 选中这条「之前」）：")
    if not shown:
        print("  （没有匹配的发言）")
    for p in shown:
        print(f"  #{p['index']:<3} {p['time']}  {p['preview']}")
    print("提示：fork --index <编号> 分叉；看更早的发言用 --count N 或 --grep 词")


def cmd_fork(args):
    if args.index is None:
        die("fork 需要 --index <编号>（跑 list 查看）")
    src = resolve_source(args)
    info = analyze(src)
    prompts = info["prompts"]
    tgt = next((p for p in prompts if p["index"] == args.index), None)
    if tgt is None:
        die(f"没有 #{args.index} 这条发言（本会话共 {len(prompts)} 条）。先跑 list 查看编号。")
    if tgt["index"] <= 1:
        die("这是第 1 条发言，它之前没有可保留的对话（分叉会得到近空会话）。请从第 2 条起选。")

    # 裁剪规则（transcript 是 DAG，并行工具调用/消息编辑/rewind 都会留下“挂在链外的支线”）：
    #   - 链外「工具结果」支线 = 正常上下文（结果行挂在自己的 tool_use 节点下，本就不在单链上），
    #     必须保留，否则 tool_use 配对断裂、resume 加载出错；
    #   - 链外「用户发言」支线 = 未送达的草稿（消息编辑前版本 / rewind 残留），必须连子树剔除，
    #     否则它会成为新会话的“最后一条待回复消息”；
    #   - 其余（链上节点、无 uuid 的元数据行、链外 attachment/system 支线）原样保留。
    cut = tgt["line"]
    prefix = info["lines"][: cut - 1]
    children: dict = {}
    for _, o in info["lines"]:
        if o and o.get("uuid") and o.get("parentUuid"):
            children.setdefault(o["parentUuid"], []).append(o["uuid"])

    def is_user_prompt_node(o) -> bool:
        if o.get("type") != "user":
            return False
        c = (o.get("message") or {}).get("content")
        if isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
            return False
        return True

    drop, stack = set(), [o["uuid"] for _, o in prefix
                          if o and o.get("uuid") not in info["active"] and is_user_prompt_node(o)]
    while stack:
        u = stack.pop()
        if u in drop:
            continue
        drop.add(u)
        stack.extend(children.get(u, []))
    kept = [(raw, o) for raw, o in prefix
            if o is None or "uuid" not in o or o["uuid"] not in drop]
    dropped = sum(1 for _, o in prefix if o and o.get("uuid") in drop)
    # 清掉指向“已不存在消息”的代码快照行（file-history-snapshot 的 messageId 是快照时刻的消息）——
    # 留着会在新会话 /rewind 的代码回滚菜单里成为指向不存在消息的幽灵条目，一并剔除
    kept_uuids = {o["uuid"] for _, o in kept if o and o.get("uuid")}
    pruned = []
    for raw, o in kept:
        if (o is not None and o.get("type") == "file-history-snapshot"
                and o.get("messageId") and o["messageId"] not in kept_uuids):
            dropped += 1
            continue
        pruned.append((raw, o))
    kept = pruned

    # 校验 1：保留段必须含助手消息
    if not any(o and o.get("type") == "assistant" for _, o in kept):
        die("裁剪后没有助手消息（近空会话），请换一个更靠后的分叉点。")
    # 校验 2：tool_use / tool_result 必须成对（否则 resume 加载报错）
    use, res = set(), set()
    for _, o in kept:
        c = (o.get("message") or {}).get("content")
        if not isinstance(c, list):
            continue
        for b in c:
            if not isinstance(b, dict):
                continue
            if o.get("type") == "assistant" and b.get("type") == "tool_use":
                use.add(b.get("id"))
            if o.get("type") == "user" and b.get("type") == "tool_result":
                res.add(b.get("tool_use_id"))
    if use - res or res - use:
        die(f"分叉点校验失败：工具调用/结果不配对（缺 {len(use - res)} 个结果，多 {len(res - use)} 个结果）。"
            "请在「完整回合」的发言之前分叉（避免选在工具执行中途）。")
    # 尾部形态提示（不拦截）
    tail = next((o for _, o in reversed(kept) if o and o.get("type") in ("user", "assistant")), None)
    tail_warn = None
    if tail and tail.get("type") == "user":
        c = (tail.get("message") or {}).get("content")
        is_tool = isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c)
        tail_warn = "前缀以工具结果结尾（未跟助手回复）" if is_tool else "前缀以另一条你的发言结尾"

    # 落盘：新 UUID + 逐行改写 sessionId（camel；与 /branch 产物行为一致，snake session_id 原样保留）
    new_id = str(uuid.uuid4())
    out = src.parent / f"{new_id}.jsonl"
    if out.exists():
        die("新会话文件已存在（UUID 冲突），重试一次即可。")
    tmp = out.with_name(out.name + ".tmp")
    src_sid = src.stem
    # 给新会话追加一条署名 ai-title（会话标题取最新一条）：Claude Code 会把终端标签标题动态
    # 改成「会话标题」，会覆盖 orca --title——不追加的话分叉标签与原会话同名、难以分辨
    title = args.name or f"分叉@{datetime.now().strftime('%H:%M')}"
    title_line = {"type": "ai-title", "aiTitle": title, "sessionId": new_id}
    kept.append((json.dumps(title_line, ensure_ascii=False, separators=(",", ":")), title_line))
    with open(tmp, "w", encoding="utf-8") as f:
        for raw, o in kept:
            if o is not None and o.get("sessionId") == src_sid:
                o = dict(o)
                o["sessionId"] = new_id
                f.write(json.dumps(o, ensure_ascii=False, separators=(",", ":")) + "\n")
            else:
                f.write(raw + "\n")
    os.chmod(tmp, os.stat(src).st_mode & 0o777)
    os.replace(tmp, out)

    # 打开新标签
    task = getattr(args, "task", None)
    resume_cmd = resume_command(new_id, task)
    tab_state, tab_note = None, None
    if not args.no_open:
        tab_state, tab_note = open_orca(info["cwd"], title, new_id,
                                        focus=not args.no_focus, task=task)

    # 源会话回退（v1.2.0 起默认关闭：源会话保持不动；仅在显式 --rewind-source 时排队）
    # 把「发起分叉的这条发言」及其后（含本次分叉处理）从源会话里去掉——源会话也等价做一次 /rewind
    rewind = None
    rewind_on = args.rewind_source and not args.keep_source and not args.no_open
    if rewind_on:
        cut_uuid, cut_prev = resolve_cut(info, args.rewind_cut)
        if not cut_uuid:
            warn("找不到回退目标发言，跳过源会话回退（可用 --rewind-cut 指定）")
        else:
            try:
                reopen_on = (not getattr(args, "no_reopen", False)) and reopen_eligible(src.stem)
                schedule_rewind(src, cut_uuid, args.rewind_delay, reopen=reopen_on)
                rewind = {"cut_uuid": cut_uuid, "cut_preview": cut_prev,
                          "delay": args.rewind_delay, "reopen": reopen_on}
            except Exception as e:
                warn(f"源会话回退排队失败：{e}")

    result = {"new_session": new_id, "new_path": str(out),
              "forked_before_index": tgt["index"], "forked_before_preview": tgt["preview"],
              "source_session": src_sid, "source_path": str(src),
              "kept_lines": len(kept), "dropped_branch_lines": dropped,
              "rewind": rewind,
              "task": task,
              "tab": tab_state, "tab_note": tab_note, "resume_command": resume_cmd}
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    print(f"✅ 已从会话 {src_sid[:8]}… 分叉出新会话 {new_id[:8]}…")
    print(f"   分叉点：在 #{tgt['index']}「{tgt['preview']}」之前（该发言不在新会话里）")
    print(f"   新会话文件：{out}")
    print(f"   原会话未改动：{src}")
    if dropped:
        print(f"   （顺带剔除 {dropped} 行废弃分支节点）")
    if tail_warn:
        print(f"   ⚠️ {tail_warn}")
    if args.no_open:
        print(f"   未开标签（--no-open）。手动打开：{resume_cmd}")
    elif tab_state is True:
        print(f"   已在 Orca 新标签「{title}」打开{'并聚焦' if not args.no_focus else ''}，可直接继续对话")
    if task and not args.no_open:
        print(f"   ▶ 已自动开始任务：{task[:80]}")
    elif tab_state is None:
        print(f"   ⚠️ {tab_note}\n   如未见新标签，手动打开：{resume_cmd}")
    else:
        print(f"   ⚠️ 自动打开标签失败：{tab_note}\n   手动打开：{resume_cmd}")
    if rewind:
        print(f"   ⏳ 源会话回退已排队：约 {rewind['delay']}s 后把 {src_sid[:8]}… 回退到"
              f"「{rewind['cut_preview']}」之前")
        print(f"      （期间该会话如有新发言会自动放弃；备份在 ~/.claude/session-fork/backups/；"
              f"建议改在新标签继续聊，日志 ~/.claude/session-fork/rewind.log）")
        if rewind.get("reopen"):
            print("   ↻ 回退完成后自动关闭当前旧标签并用回退后的记录重新打开"
                  "（--no-reopen 可关闭；旧标签会被关掉）")
    elif not args.no_open:
        print("   源会话保持不动（默认不回退；如需回退源会话，加 --rewind-source）")


def cmd_rewind_source(args):
    """把源会话回退到 --cut-uuid 发言【之前】（等价 /rewind）。供手动/补救；fork 会自动排队。"""
    src = resolve_source(args)
    if not args.cut_uuid:
        die("rewind-source 需要 --cut-uuid <发言 uuid>（回退到该发言『之前』；可先 list 查看）")
    lines = load_lines(src)
    cut = find_cut_index(lines, args.cut_uuid)
    if cut is None:
        die(f"回退目标不存在：{args.cut_uuid[:8]}…（可能已回退过）")
    explicit_allow = (set(x for x in args.allow_users.split(",") if x)
                      if args.allow_users is not None else None)
    # 自动重开：默认在「Orca 标签内 + 回退的是当前会话」时开启；--no-reopen 关闭，--reopen 显式要求
    reopen_on = (not getattr(args, "no_reopen", False)) and reopen_eligible(src.stem)
    reopen_delay = max(1, getattr(args, "reopen_delay", REOPEN_DELAY))
    cwd = session_cwd(src) or str(Path.cwd())
    if args.delay and args.delay > 0:
        allow = explicit_allow if explicit_allow is not None else set(prompts_after(lines, cut))
        r = spawn_rewind_later(src, args.cut_uuid, args.delay, allow, args.force, reopen=reopen_on)
        if args.json:
            print(json.dumps(r, ensure_ascii=False, indent=2))
            return
        print(f"⏳ 已排队：约 {args.delay}s 后把会话 {src.stem[:8]}… 回退到 {args.cut_uuid[:8]} 之前"
              f"（期间如有新发言会自动放弃；备份保留在 {REWIND_BACKUP_DIR}；日志 {REWIND_LOG}）")
        if reopen_on:
            print(f"   ↻ 回退完成后约 3s 自动关闭当前标签并用回退后的记录重新打开"
                  f"（--no-reopen 可关闭；旧标签会被关掉）")
        return
    # 立即执行：无窗口 → 白名单=当前全部（等价不设守护）；显式传了 --allow-users 则按值判定
    allow = explicit_allow if explicit_allow is not None else set(prompts_after(lines, cut))
    res = do_rewind(src, args.cut_uuid, allow, force=args.force)
    if res["ok"] and reopen_on:
        spawn_reopen(cwd, src.stem, current_orca_handle(), delay=reopen_delay)
        res = dict(res, reopen={"queued": True, "delay": reopen_delay})
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    if res["ok"]:
        print(f"✅ 已回退 {src.name}：保留 {res['kept_lines']} 行 / 删除 {res['dropped_lines']} 行")
        print(f"   备份：{res['backup']}")
        if res.get("reopen"):
            print(f"   ↻ 约 {reopen_delay}s 后自动关闭当前标签并用回退后的记录重新打开"
                  f"（--no-reopen 可关闭；旧标签会被关掉）")
    elif res["reason"] == "new-prompts":
        print("⚠️ 未回退：回退窗口内检测到新发言（--force 可强制）。新发言 uuid："
              + ",".join(u[:8] for u in res["new_prompts"]))
    else:
        print("⚠️ 未回退：目标发言不存在（可能已回退过）")


def main():
    ap = argparse.ArgumentParser(description="从 Claude Code 会话的任意历史发言之前分叉出新会话")
    ap.add_argument("cmd", choices=["list", "fork", "rewind-source", "_reopen"],
                    help="list=列出发言；fork=分叉；rewind-source=把源会话回退到某发言之前")
    ap.add_argument("--index", type=int, help="fork: 目标发言编号（list 输出里的 #N）")
    ap.add_argument("--count", type=int, default=20, help="list: 显示最近 N 条（默认 20）")
    ap.add_argument("--grep", help="list: 按关键词过滤显示")
    ap.add_argument("--name", help="fork: 新标签标题（默认 分叉@HH:MM）")
    ap.add_argument("--task", help="fork: 新会话开标签后自动执行的任务（作为首条 prompt 传入，无需人工再输入）")
    ap.add_argument("--no-open", action="store_true", help="fork: 只落盘，不开 Orca 标签（测试用）")
    ap.add_argument("--no-focus", action="store_true", help="fork: 开标签但不聚焦")
    ap.add_argument("--keep-source", action="store_true",
                    help="fork: 显式声明不回退源会话（默认即不回退；保留用于兼容/显式声明）")
    ap.add_argument("--rewind-source", action="store_true",
                    help="fork: 显式开启「分叉后回退源会话」（非默认；与 --keep-source 同时使用时后者优先）")
    ap.add_argument("--rewind-delay", type=int, default=DEFAULT_REWIND_DELAY,
                    help=f"fork: 源会话回退延迟秒（默认 {DEFAULT_REWIND_DELAY}）")
    ap.add_argument("--rewind-cut", help="fork: 回退到这条发言之前（uuid 或 #编号；默认=最后一条发言）")
    ap.add_argument("--cut-uuid", help="rewind-source: 回退到该 uuid 发言之前")
    ap.add_argument("--delay", type=int, default=0, help="rewind-source: 延迟 N 秒执行（0=立即）")
    ap.add_argument("--allow-users", help="rewind-source: 白名单 uuid（逗号分隔），窗口内已存在的发言")
    ap.add_argument("--force", action="store_true", help="rewind-source: 忽略新发言守护，强制回退")
    ap.add_argument("--reopen", action="store_true",
                    help="rewind-source/fork: 显式要求回退后自动关旧标签并重新打开（默认在 Orca 内已是开启）")
    ap.add_argument("--no-reopen", action="store_true",
                    help="rewind-source/fork: 不回退后重开标签（保持旧行为）")
    ap.add_argument("--reopen-delay", type=int, default=DEFAULT_REWIND_DELAY,
                    help=f"rewind-source: 回退完成后多少秒关标签重开（默认 {DEFAULT_REWIND_DELAY}；"
                         f"延迟回退子进程固定用 3）")
    # 内部子命令 _reopen 参数
    ap.add_argument("--session-id", help="_reopen: 要 resume 的会话 ID")
    ap.add_argument("--cwd", help="_reopen: 新标签的工作目录")
    ap.add_argument("--old-handle", help="_reopen: 要关闭的旧标签 handle")
    ap.add_argument("--title", help="_reopen: 新标签标题")
    ap.add_argument("--dry-run", action="store_true", help="_reopen: 只打印将执行的命令")
    ap.add_argument("--session", help="源会话 ID 或 .jsonl 路径（默认自动定位当前会话）")
    ap.add_argument("--probe", help="一次性定位 token（需原样出现在调用命令行里）")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    args = ap.parse_args()
    if args.cmd == "list":
        cmd_list(args)
    elif args.cmd == "fork":
        cmd_fork(args)
    elif args.cmd == "rewind-source":
        cmd_rewind_source(args)
    else:
        if not (args.session_id and args.cwd and args.old_handle):
            die("_reopen 需要 --session-id / --cwd / --old-handle")
        cmd_reopen(args)


if __name__ == "__main__":
    main()
