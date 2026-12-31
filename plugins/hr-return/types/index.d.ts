export type Pending = {
  /** The model to go back to; '' when there is nothing to undo. */
  home: string
  /** Main turns still to finish on the fallback model. */
  left: number
  /** How many turns the last fallback had to wait. */
  wait: number
  /** True from a return until the next main turn ends unflagged. */
  isBack: boolean
}

declare module 'claude-code' {
  interface PluginState {
    'hr-return': { pending: Pending }
  }
}
