#!/usr/bin/env bash
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
python3 - "$here/msg-actions" <<'PY'
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

source = Path(sys.argv[1])
if not (source / ".claude-plugin/plugin.json").is_file():
    sys.exit("找不到插件源码，请在完整的仓库或解压后的目录中运行 install.sh。")

config = Path.home() / ".claude"
plugins = config / "local-plugins"
destination = plugins / "msg-actions"
settings = (config / "settings.json").resolve()
data = json.loads(settings.read_text(encoding="utf-8")) if settings.exists() else {}
env = data.setdefault("env", {})
paths = [item for item in env.get("CLAUDE_CODE_PLUGIN_DIRS", "").split(os.pathsep) if item]
if str(plugins) not in paths:
    paths.append(str(plugins))
env["CLAUDE_CODE_PLUGIN_DIRS"] = os.pathsep.join(paths)

plugins.mkdir(parents=True, exist_ok=True)
shutil.copytree(source, destination, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"))

settings.parent.mkdir(parents=True, exist_ok=True)
with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=settings.parent, delete=False) as handle:
    temp = Path(handle.name)
    try:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        handle.close()
        os.replace(temp, settings)
    finally:
        temp.unlink(missing_ok=True)

print(f"已安装到 {destination}，重启 Claude Code 后生效。")
PY
