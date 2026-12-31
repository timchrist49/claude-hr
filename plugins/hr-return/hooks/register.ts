import type { EngineInterface, Register } from 'claude-code'
import type { Pending } from '../types'

// A conversation that still holds the flagged message is usually flagged again on the same model, and each round trip
// re-reads the whole conversation. So a return that is flagged at once doubles the turns before the next one.
const MAX_WAIT = 8
const NOTHING: Pending = { home: '', left: 0, wait: 1, isBack: false }
const PENDING = { plugin: 'hr-return', key: 'pending' } as const

// The argument of our own /model while it runs, '' otherwise: tells our switch from one the person makes.
let asked = ''

const bare = (model: string) => model.replace(/\[1m\]$/, '')
const family = (model: string) => /fable|mythos|opus|sonnet|haiku/.exec(model)?.[0] ?? model
const isOurs = (requested: string | null) => asked !== '' && (requested ?? 'default') === asked
// Claude Code has no word for "flagged" here. Its other automatic switch, opusplan, always crosses between Opus and Sonnet;
// a flagged request stays in its family or leaves Fable.
const isFlagSwitch = (from: string, to: string) =>
  family(from) === family(to) || ['fable', 'mythos'].includes(family(from))

async function pending($: EngineInterface): Promise<Pending> {
  const { value } = await $.state.get(PENDING)
  return typeof value?.home === 'string' && typeof value.left === 'number' && typeof value.wait === 'number'
    ? { ...NOTHING, ...value }
    : NOTHING
}

async function goHome($: EngineInterface, from: Pending): Promise<void> {
  if (from.home === '' || asked !== '') return
  // /model saves its argument as the default for new sessions, so ask for what is saved already: nothing changes there.
  const { model } = await $.settings.read({ source: 'user' })
  asked = typeof model === 'string' && model !== '' ? model : 'default'
  try {
    // Dropped or refused: the model below says so, and Claude Code keeps its own "switched to ..." line on screen.
    await $.command.run({ command: 'model', args: asked }).catch(() => undefined)
    const isHome = bare(await $.session.model()) === bare(from.home)
    await $.state.set(PENDING, isHome ? { ...NOTHING, wait: from.wait, isBack: true } : NOTHING, { lasts: 'transcript' })
  } finally {
    asked = ''
  }
}

export const register: Register = on => {
  on('classic.PostModelSwitch', async ($, e, next) => {
    if (e.source === 'auto' && isFlagSwitch(e.from_model, e.to_model)) {
      const was = await pending($)
      const wait = was.isBack ? Math.min(was.wait * 2, MAX_WAIT) : 1
      await $.state.set(PENDING, { home: was.home || e.from_model, left: wait, wait, isBack: false }, { lasts: 'transcript' })
    } else if (e.source !== 'auto' && e.source !== 'resume' && !isOurs(e.requested_model)) {
      await $.state.set(PENDING, NOTHING, { lasts: 'transcript' }) // the person chose a model: theirs stands
    }
    return next(e)
  })

  on('classic.PreModelSwitch', async ($, e, next) => {
    const answer = await next(e)
    if (!isOurs(e.requested_model) || answer.block || answer.permissionDecision !== undefined) return answer
    const { home } = await pending($)
    if (bare(e.to_model) === bare(home)) return { ...answer, permissionDecision: 'allow' as const } // no "cache is still warm" question
    return {
      ...answer,
      permissionDecision: 'deny' as const,
      permissionDecisionReason: `this session was not on your saved default model, and going back would change that default. To go back: /model ${home}`,
    }
  })

  on('turn.complete', async ($, e, next) => {
    if (e.agentId === undefined) {
      const now = await pending($)
      if (now.home !== '') {
        const left = now.left - 1
        await $.state.set(PENDING, { ...now, left }, { lasts: 'transcript' })
        // A command cannot run inside the turn that waits on this hook. Read again then: an earlier return may have run by now.
        if (left <= 0) $.clock.after(50, async () => goHome($, await pending($)))
      } else if (now.isBack) {
        await $.state.set(PENDING, NOTHING, { lasts: 'transcript' })
      }
    }
    return next(e)
  })

  // The flagged text is gone from the conversation: no reason to wait.
  on('classic.PostCompact', async ($, e, next) => {
    const now = await pending($)
    $.clock.after(50, () => goHome($, now))
    return next(e)
  })
  on('session.end', async ($, e, next) => {
    const now = await pending($)
    if (e.reason === 'clear') $.clock.after(50, () => goHome($, now))
    return next(e)
  })
}
