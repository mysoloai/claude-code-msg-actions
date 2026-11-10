import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { TurnCopy } from '../types'

// 每轮 AI 回复的最终文本：copy 按钮取这里的内容
const last = atom({ plugin: 'msg-actions', key: 'last' } as const, null as TurnCopy | null)
const recent = atom({ plugin: 'msg-actions', key: 'recent' } as const, [] as TurnCopy[])

const MAX_TURNS = 30

const ORCA_BIN = 'orca'
const TOOL_DIR = '.claude/local-plugins/msg-actions/tools'

// 工具脚本随插件一起分发，路径按安装位置解析（默认 ~/.claude/local-plugins/msg-actions）
async function toolPath($: EngineInterface, name: string): Promise<string> {
  const home = (await $.env.get('HOME')) || '~'
  return `${home}/${TOOL_DIR}/${name}`
}

// 有 Orca 就走 Orca 终端，没有就退回系统默认终端
async function hasOrca($: EngineInterface): Promise<boolean> {
  try {
    const result = await $.process.run(['bash', '-lc', 'command -v orca'])
    return result.exitCode === 0 && (result.stdout || '').trim() !== ''
  } catch {
    return false
  }
}

async function openSystemTerminal($: EngineInterface, cwd: string, command: string): Promise<void> {
  const result = await $.process.run([
    'python3',
    await toolPath($, 'open_terminal.py'),
    '--cwd',
    cwd,
    '--command',
    command,
  ])
  if (result.exitCode !== 0) {
    const reason = ((result.stderr || '') + (result.stdout || '')).trim().slice(0, 200)
    throw new Error(reason || `打开终端失败（退出码 ${result.exitCode}）`)
  }
}

function normalize(text: string): string {
  return (text || '').replace(/\s+/g, ' ').trim()
}

// 从「这一轮结束处」分叉：新会话保留到本轮为止，丢弃其后的所有内容。
// 定位顺序：① 直接查会话 JSONL（按 requestId 找行，覆盖历史轮次）；② 回退到本地缓存的 answer 文本匹配。
async function forkFromTurn($: EngineInterface, turnId: string): Promise<'forked' | 'last-turn' | 'unknown'> {
  const cwd = await $.session.cwd()
  const sessionId = await $.session.id()

  let usersUpTo = -1
  let userCount = -1

  // ① 会话文件里按行定位（不依赖内存缓存，历史轮次也能覆盖）
  const located = await $.process.run([
    'python3',
    await toolPath($, 'locate_turn.py'),
    '--session',
    sessionId,
    '--cwd',
    cwd,
    '--request',
    turnId,
  ])
  if (located.exitCode === 0) {
    const parts = (located.stdout || '').trim().split(/\s+/)
    if (parts.length === 2 && parts[0] !== '' && parts[1] !== '') {
      usersUpTo = Number(parts[0])
      userCount = Number(parts[1])
    }
  }

  // 定位脚本明确报告「目标不在活动链」：可解释的失败，不能回退到猜测位置
  if (located.exitCode === 2) {
    const reason = (located.stderr || '').trim()
    throw new Error(
      reason.includes('OFF_CHAIN')
        ? '这一轮不在当前会话的活动链上（可能已被 rewind/编辑），请从当前活动链上的消息分叉'
        : reason.slice(0, 200) || '定位会话轮次失败（退出码 2）',
    )
  }

  // ② 回退：用本地记录里的 answer 文本在会话消息里定位
  if (!(usersUpTo >= 0 && userCount >= 0)) {
    const record = (await read($, recent)).find(turn => turn.turnId === turnId)
    if (!record) return 'unknown'
    const target = normalize(record.answer)
    if (!target) return 'unknown'

    const messages = await $.session.messages()
    const same = (m: { role: string; text?: string }) =>
      m.role === 'assistant' && normalize(m.text || '') === target
    const head = target.slice(0, 60)
    const prefix = (m: { role: string; text?: string }) =>
      m.role === 'assistant' && normalize(m.text || '').startsWith(head)

    let hit = -1
    for (let i = messages.length - 1; i >= 0; i -= 1) {
      if (same(messages[i])) {
        hit = i
        break
      }
    }
    if (hit < 0) {
      for (let i = messages.length - 1; i >= 0; i -= 1) {
        if (prefix(messages[i])) {
          hit = i
          break
        }
      }
    }
    if (hit < 0) return 'unknown'

    // 只数「真人发言」：工具结果也可能以 user 角色出现，必须排除，否则编号会偏
    const isPrompt = (m: { role: string; text?: string; toolResults?: unknown }) =>
      m.role === 'user' && !m.toolResults && normalize(m.text || '') !== ''

    userCount = messages.filter(isPrompt).length
    usersUpTo = messages.slice(0, hit + 1).filter(isPrompt).length
  }

  if (usersUpTo >= userCount) return 'last-turn'      // 本轮之后没有新发言：整份拷贝即可

  // 截断到「下一轮用户发言」之前
  const index = usersUpTo + 1
  if (index <= 1) return 'unknown'

  const orca = await hasOrca($)

  // 没有 Orca：先截断，再用系统默认终端打开（多花 ~0.9s，但到哪都能用）
  if (!orca) {
    const result = await $.process.run([
      'python3',
      await toolPath($, 'session_fork.py'),
      'fork',
      '--index',
      String(index),
      '--session',
      sessionId,
      '--no-open',
      '--json',
    ])
    if (result.exitCode !== 0) {
      const reason = (result.stderr || result.stdout || '').trim().slice(0, 200)
      throw new Error(reason || `session-fork 退出码 ${result.exitCode}`)
    }
    let newSession = ''
    try {
      newSession = String(JSON.parse(result.stdout || '{}').new_session || '')
    } catch {
      newSession = ''
    }
    if (!newSession) throw new Error('会话分叉脚本没有返回新会话 id')
    await openSystemTerminal(
      $,
      cwd,
      `claude --resume ${newSession} --name "fork-$(date +%H:%M)"`,
    )
    return 'forked'
  }

  // 有 Orca：开标签（~1s）和截断落盘（~0.9s）并行，标签先出来，脚本写好后它自己 exec claude
  const idFile = `/tmp/msg-actions-fork-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`
  const waitForId =
    `for i in $(seq 1 400); do [ -s ${idFile} ] && break; sleep 0.05; done; ` +
    `sid=$(cat ${idFile} 2>/dev/null); rm -f ${idFile}; ` +
    `if [ -n "$sid" ] && [ "$sid" != "FAIL" ]; then exec claude --resume "$sid" --name "fork-$(date +%H:%M)"; ` +
    `else echo "分叉失败或超时，请重试"; fi`

  const writeId = (value: string) =>
    $.process.run(['bash', '-lc', `printf %s ${value} > ${idFile}`]).catch(() => undefined)

  const tabPromise = $.process
    .run([
      ORCA_BIN,
      'terminal',
      'create',
      '--worktree',
      `path:${cwd}`,
      '--title',
      'Claude (fork)',
      '--command',
      waitForId,
      '--json',
    ])
    .catch(() => {
      throw new Error('未找到 orca 命令；分叉需要在 Orca 终端里运行')
    })

  const forkPromise = $.process
    .run([
      'python3',
      await toolPath($, 'session_fork.py'),
      'fork',
      '--index',
      String(index),
      '--session',
      sessionId,
      '--no-open',
      '--json',
    ])
    .then(async result => {
      if (result.exitCode !== 0) {
        await writeId('FAIL')
        const reason = (result.stderr || result.stdout || '').trim().slice(0, 200)
        throw new Error(reason || `session-fork 退出码 ${result.exitCode}`)
      }
      let newSession = ''
      try {
        newSession = String(JSON.parse(result.stdout || '{}').new_session || '')
      } catch {
        newSession = ''
      }
      await writeId(newSession || 'FAIL')
      if (!newSession) throw new Error('会话分叉脚本没有返回新会话 id')
      return newSession
    })

  await Promise.all([tabPromise, forkPromise])
  return 'forked'
}

async function forkAtEnd($: EngineInterface): Promise<void> {
  const cwd = await $.session.cwd()
  // 精确到当前会话 id：目录里有多个 Claude 时也不会叉错
  const sessionId = await $.session.id()
  const command = `claude --resume ${sessionId} --fork-session --name "fork-$(date +%H:%M)"`

  if (!(await hasOrca($))) {
    await openSystemTerminal($, cwd, command)
    return
  }

  let result
  try {
    result = await $.process.run([
      ORCA_BIN,
      'terminal',
      'create',
      '--worktree',
      `path:${cwd}`,
      '--title',
      'Claude (fork)',
      '--command',
      command,
      '--json',
    ])
  } catch {
    throw new Error('orca 调用失败；可改用 /cc-fork 重试')
  }
  if (result.exitCode !== 0) {
    const reason = (result.stderr || '').trim().slice(0, 200)
    throw new Error(reason || `orca 退出码 ${result.exitCode}`)
  }
}

// 按钮带 turnId：优先从该轮结束处分叉；命令入口没带 turnId，就从当前末尾分叉。
async function forkInNewTab($: EngineInterface, turnId?: string): Promise<string> {
  if (turnId) {
    const outcome = await forkFromTurn($, turnId)
    if (outcome === 'forked') return '已从该轮结束处打开分叉会话'
    // 定位不到就明确失败，不能悄悄退化成「从末尾拷贝」——那会带上用户想丢掉的内容
    if (outcome === 'unknown') throw new Error(`定位不到这一轮（requestId=${turnId}），未执行分叉`)
  }
  await forkAtEnd($)
  return '已从当前末尾打开分叉会话'
}

export const register: Register = on => {
  // 斜杠命令兜底：classic 渲染器下鼠标点击不派发给插件，键盘入口必须能用
  on('session.start', async ($, e, next) => {
    await $.command.register({
      name: 'cc-copy',
      description: '复制最近一轮 AI 回复',
    })
    await $.command.register({
      name: 'cc-fork',
      description: '从当前对话末尾分叉新会话',
    })

    return next(e)
  })

  on('command.run', { command: 'cc-copy' }, async $ => {
    const text = (await read($, last))?.answer ?? ''
    if (!text) return { text: '没有可复制的 AI 内容' }
    const result = await $.ui.copy({ text })
    return { text: result.isCopied ? '已复制最近一轮 AI 回复' : `复制失败：${result.reason}` }
  })

  on('command.run', { command: 'cc-fork' }, async $ => {
    try {
      return { text: await forkInNewTab($) }
    } catch (error) {
      return { text: `分叉失败：${String(error)}` }
    }
  })

  on('turn.complete', async ($, e, next) => {
    // 主循环的轮次才记；子 agent 的轮次（e.agentId 存在）不参与
    if (!e.agentId && e.answer) {
      const turn: TurnCopy = {
        turnId: e.turnId,
        answer: e.answer,
        duration: String(e.durationMs),
      }
      await update($, last, () => turn)
      await update($, recent, list => [...list, turn].slice(-MAX_TURNS))
    }

    return next(e)
  })

  // 每轮结束的耗时行：保留引擎自己的绘制，在后面追加 copy / fork 两个图标按钮
  on('ui.render', { component: 'TurnDuration' }, async ($, e, next) => {
    const { Box, Button, Text } = $.ui.resolve(e)
    const theirs = await next(e)

    const pickAnswer = async (): Promise<string> => {
      const turns = await read($, recent)
      const byId = turns.find(turn => turn.turnId === e.requestId)
      if (byId) return byId.answer
      const byDuration = [...turns]
        .reverse()
        .find(turn => turn.duration === String(e.props.durationMs))
      if (byDuration) return byDuration.answer
      const latest = await read($, last)
      return latest?.answer ?? ''
    }

    const copy = Button({
      key: 'copy',
      label: '复制',
      onPress: async press => {
        const text = await pickAnswer()
        if (!text) {
          $.ui.toast('这一轮没有可复制的 AI 内容')
          return
        }
        const result = await $.ui.copy({ text, surface: press.surface })
        $.ui.toast(result.isCopied ? '已复制本轮 AI 回复' : `复制失败：${result.reason}`)
      },
    })

    const fork = Button({
      key: 'fork',
      label: '分叉',
      onPress: async () => {
        // 先给反馈：后面要对 transcript 做定位和截断，约 1s 才出新标签
        $.ui.toast('正在从当前位置分叉，请稍等…')
        try {
          const message = await forkInNewTab($, e.requestId)
          $.ui.toast(message)
        } catch (error) {
          $.ui.toast(`分叉失败：${String(error)}`)
        }
      },
    })

    // 引擎那行占满整行宽度，按钮放它下面；同一行会被挤出屏幕
    return Box({
      flexDirection: 'column',
      children: [
        theirs,
        Box({ children: [copy, Text({ children: [' '] }), fork] }),
      ],
    })
  })
}
