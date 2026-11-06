export type TurnCopy = { turnId: string; answer: string; duration: string }

declare module 'claude-code' {
  interface PluginState {
    'msg-actions': {
      last: TurnCopy | null
      recent: TurnCopy[]
    }
  }
}
