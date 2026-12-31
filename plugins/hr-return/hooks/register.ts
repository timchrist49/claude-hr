import type { EngineInterface, Register } from 'claude-code'
import type { Pending } from '../types'

// A conversation that still holds the flagged message is usually flagged again on the same model, and each round trip
// re-reads the whole conversation. So a return that is flagged at once doubles the turns before the next one.
const MAX_WAIT = 8
const NOTHING: Pending = { home: '', on: '', left: 0, wait: 1, isBack: false }
const PENDING = { plugin: 'hr-return', key: 'pending' } as const

// The argument of our own /model while it runs, '' otherwise: tells our switch from one the person makes.
let asked = ''

const bare = (model: string) => model.replace(/\[1m\]$/, '')
const family = (model: string) => /fable|mythos|opus|sonnet|haiku/.exec(model)?.[0] ?? model
const isOurs = (requested: string | null) => asked !== '' && (requested ?? 'default') === asked
const version = (model: string) => {
  const found = /-(\d{1,2})(?:-(\d{1,2}))?(?!\d)/.exec(model)
  return found ? Number(found[1]) * 100 + Number(found[2] ?? 0) : 0
}
// Claude Code has no word for "flagged" here. A flagged request goes to an older model of its family, or leaves Fable. Its other
// automatic switches do not: opusplan crosses between Opus and Sonnet, and Esc on a flagged message goes back up.
const isFlagSwitch = (from: string, to: string) =>
  family(from) === family(to) ? version(to) < version(from) : ['fable', 'mythos'].includes(family(from))

// Kept with the conversation, so a resumed session still finds its way back.
async function keep($: EngineInterface, value: Pending): Promise<void> {
  await $.state.set(PENDING, value, { lasts: 'transcript' })
}

async function pending($: EngineInterface): Promise<Pending> {
  const { value } = await $.state.get(PENDING)
  return typeof value?.home === 'string' && typeof value.left === 'number' && typeof value.wait === 'number'
    ? { ...NOTHING, ...value }
    : NOTHING
}

async function savedModel($: EngineInterface): Promise<string> {
  const { model } = await $.settings.read({ source: 'user' })
  return typeof model === 'string' && model !== '' ? model : 'default'
}

async function goHome($: EngineInterface): Promise<void> {
  const now = await pending($)
  if (now.home === '' || asked !== '') return
  // /model saves its argument as the default for new sessions, so ask for what is saved already: nothing changes there.
  asked = await savedModel($)
  try {
    if (bare(await $.session.model()) !== bare(now.on)) return await keep($, NOTHING) // resumed or rewound onto another model
    await $.command.run({ command: 'model', args: asked })
    const isHome = bare(await $.session.model()) === bare(now.home)
    await keep($, isHome ? { ...NOTHING, wait: now.wait, isBack: true } : NOTHING)
  } catch {
    // Claude Code drops commands after Esc until the next prompt: still pending, so the next turn's end tries again.
  } finally {
    asked = ''
  }
}

export const register: Register = on => {
  on('classic.PostModelSwitch', async ($, e, next) => {
    if (e.source === 'auto' && isFlagSwitch(e.from_model, e.to_model)) {
      const was = await pending($)
      const wait = was.isBack ? Math.min(was.wait * 2, MAX_WAIT) : was.wait
      await keep($, { home: was.home || e.from_model, on: e.to_model, left: wait, wait, isBack: false })
    } else if (e.source !== 'resume' && !isOurs(e.requested_model)) {
      await keep($, NOTHING) // the person, or Claude Code itself, chose a model: that stands
    }
    return next(e)
  })

  on('classic.PreModelSwitch', async ($, e, next) => {
    const answer = await next(e)
    if (!isOurs(e.requested_model) || answer.block || answer.permissionDecision !== undefined) return answer
    const { home } = await pending($)
    // Allowed without the "cache is still warm" question, and only while it changes neither the target nor the saved default.
    if (bare(e.to_model) === bare(home) && (await savedModel($)) === asked) return { ...answer, permissionDecision: 'allow' as const }
    const permissionDecisionReason =
      home === ''
        ? 'you picked a model meanwhile, so hr-return leaves it'
        : `hr-return: going back would change your saved default model. To go back: /model ${asked.startsWith('opusplan') ? asked : home}`
    return { ...answer, permissionDecision: 'deny' as const, permissionDecisionReason }
  })

  on('turn.complete', async ($, e, next) => {
    if (e.agentId === undefined) {
      const now = await pending($)
      if (now.home !== '') {
        await keep($, { ...now, left: now.left - 1 })
        if (now.left <= 1) $.clock.after(50, () => goHome($)) // a command cannot run inside the turn that waits on this hook
      } else if (now.isBack) {
        await keep($, NOTHING)
      }
    }
    return next(e)
  })

  // The flagged text is gone from the conversation: no reason to wait.
  on('classic.PostCompact', async ($, e, next) => {
    if (e.agent_id === undefined) $.clock.after(50, () => goHome($)) // not a sub-agent compacting its own
    return next(e)
  })
  on('session.end', async ($, e, next) => {
    const now = await pending($)
    if (e.reason === 'clear' && now.home !== '') {
      $.clock.after(50, async () => {
        await keep($, now) // /clear empties the state too
        await goHome($)
      })
    }
    return next(e)
  })
}
