# Claude Code Msg Actions

给 Claude Code CLI 的每轮回复加上 **复制** 和 **分叉** 两个按钮。用过 Codex 图形界面的人会很熟悉这两个动作。

- **复制**把本轮回复的可见正文放进剪贴板，方便贴到笔记或文档里。
- **分叉**从所选回复开一条独立对话。比如在 AI 列完方案 A 和 B 时分叉，原窗口接着聊 A，新窗口从同一处试 B。两条会话仍共享当前工作目录。

```text
✻ Cooked for 47s
[ 复制 ] [ 分叉 ]
```

## 安装

需要支持本地 mods（hooks modules 和 `ui.render`）的 Claude Code，以及 Python 3.10 或更新版本。分叉会优先打开 Orca 标签页，也可以用 macOS Terminal 或常见的 Linux 图形终端。

```sh
git clone https://github.com/mysoloai/claude-code-msg-actions.git
cd claude-code-msg-actions
bash install.sh
```

也可以在 GitHub 下载源码 ZIP，解压后运行同一个脚本。安装器将插件放到 `~/.claude/local-plugins/msg-actions`，并在 `~/.claude/settings.json` 中追加插件目录。

重启 Claude Code 后，在 fullscreen 渲染器下点击按钮。使用 classic 渲染器时，输入 `/cc-copy` 复制最近一轮，或输入 `/cc-fork` 从当前对话末尾分叉。按钮的鼠标交互依赖宿主支持。

## 数据与权限

复制调用 Claude Code 的剪贴板功能。历史分叉会读取当前会话的本地记录，并为新会话保存一份截至分叉点的副本。插件自身在本地执行这些操作，新会话沿用 Claude Code 的默认权限处理。

## 许可证

[PolyForm Noncommercial 1.0.0](LICENSE)。可以自用、修改和再分发，不能用于商业用途。
