import { expect, mock, test } from 'claude-code/testing'

const OPUS = 'claude-opus-5-6'
const OPUS55 = 'claude-opus-5-5'
const OLD = 'claude-opus-4-8'
const SONNET = 'claude-sonnet-5-6'

// Claude Code as far as the mod sees it: a session model, a saved default that /model rewrites after asking the hooks, and a
// state that /clear empties. `during` runs while our /model is queued; `isStopped` is the time between Esc and the next prompt.
function engine($: any, on: any, saved?: string) {
  const it: any = { model: OPUS, saved, ran: [], blocked: '', isStopped: false, isCleared: false, during: undefined, clock: mock.clock(on) }
  const cost = { context_tokens: 0, prompt_cache_warm: true, cache_ttl: '1h', estimated_cache_write_usd: 0, pricing: 'catalog' }
  const ids: Record<string, string> = { default: OPUS, opus: OPUS, sonnet: SONNET, opusplan: SONNET }
  on('classic.PostModelSwitch', () => ({}))
  on('classic.PreModelSwitch', () => ({}))
  on('classic.PostCompact', () => ({}))
  on('turn.complete', (_: any, e: any) => ({ text: e.answer }))
  on('session.end', (_: any, e: any) => ({ sessionId: e.sessionId }))
  on('session.model', () => ({ value: it.model }))
  on('settings.read', () => ({ value: it.saved === undefined ? {} : { model: it.saved } }))
  on('state.set', (_: any, e: any, next: any) => { it.isCleared = false; return next(e) })
  on('state.get', (_: any, e: any, next: any) => (it.isCleared ? { value: { value: undefined, version: 0 } } : next(e)))
  on('command.run', async (_: any, e: any) => {
    if (it.isStopped) throw new Error('the session was stopped and nobody has sent input since')
    it.ran.push(e.args)
    await it.during?.()
    await it.pick(e.args, 'command')
    return {}
  })
  return Object.assign(it, {
    async move(to: string, source: string, requested: string | null = null) {
      const from = it.model
      it.model = to
      await $.classic.PostModelSwitch({ from_model: from, to_model: to, requested_model: requested, source, ...cost })
    },
    async pick(name: string, source: string) {
      const to = ids[name] ?? name
      const requested = name === 'default' ? null : name
      const said = await $.classic.PreModelSwitch({ from_model: it.model, to_model: to, requested_model: requested, source, ...cost })
      if (said.permissionDecision === 'deny') { it.blocked = said.permissionDecisionReason; return }
      if (source === 'command') it.saved = name === 'default' ? undefined : name
      await it.move(to, source, requested)
    },
    flag: () => it.move(OLD, 'auto'),
    async turn(more: object = {}) {
      await $.turn.complete({ answer: 'x', durationMs: 1, isAborted: false, turnId: 't', reason: 'answer', ...more })
      await it.clock.advance(100)
    },
    /** Turns until the session is home. */
    async back() {
      for (let n = 1; n < 20; n++) { await it.turn(); if (it.model === OPUS) return n }
      return -1
    },
  })
}

test('goes back after the flagged turn and leaves the saved default as it was', async ($, on) => {
  const it = engine($, on)
  await it.flag()
  await it.turn({ agentId: 'a-subagent' })
  expect(it.model).toBe(OLD)
  expect(await it.back()).toBe(1)
  expect(it.ran).toEqual(['default'])
  expect(it.saved).toBe(undefined)
})

test('a return that is flagged at once waits twice as long, and an unflagged turn resets that', async ($, on) => {
  const it = engine($, on)
  for (const turns of [1, 2, 4, 8, 8]) {
    await it.flag()
    expect(await it.back()).toBe(turns)
  }
  await it.turn()
  await it.flag()
  expect(await it.back()).toBe(1)
})

test('a second fallback while waiting keeps the wait', async ($, on) => {
  const it = engine($, on)
  for (const turns of [1, 2, 4, 8]) {
    await it.move(OPUS55, 'auto')
    await it.move(OLD, 'auto')
    expect(await it.back()).toBe(turns)
  }
})

test('two turns that end before the switch back runs cause one switch', async ($, on) => {
  const it = engine($, on)
  await it.flag()
  for (const turnId of ['a', 'b']) await $.turn.complete({ answer: 'x', durationMs: 1, isAborted: false, turnId, reason: 'answer' } as any)
  await it.clock.advance(100)
  expect(it.model).toBe(OPUS)
  expect(it.ran).toEqual(['default'])
})

test('after Esc on the flagged turn, the next turn goes back', async ($, on) => {
  const it = engine($, on)
  await it.flag()
  it.isStopped = true
  await it.turn({ isAborted: true, reason: 'aborted' })
  expect(it.model).toBe(OLD)
  it.isStopped = false
  expect(await it.back()).toBe(1)
})

test('Esc that undoes the flagged message puts the model back by itself, and the next flag still works', async ($, on) => {
  const it = engine($, on)
  for (const isRewound of [false, true]) {
    await it.flag()
    it.isCleared = isRewound // the undo takes the state written in that turn along
    await it.move(OPUS, 'auto')
    await it.turn()
    expect(it.model).toBe(OPUS)
    await it.flag()
    expect(await it.back()).toBe(1)
    await it.turn()
  }
  expect(it.blocked).toBe('')
})

test('leaving Fable is a flag, whatever the versions', async ($, on) => {
  const it = engine($, on, 'claude-fable-5-1')
  it.model = 'claude-fable-5-1'
  await it.move(OLD, 'auto')
  await it.turn()
  expect(it.model).toBe('claude-fable-5-1')
})

test('/clear and /compact go back at once, a sub-agent compacting does not', async ($, on) => {
  const it = engine($, on)
  const waiting = async () => { await it.flag(); expect(it.model).toBe(OLD) }
  await waiting(); await it.turn(); await waiting()
  await $.classic.PostCompact({ trigger: 'auto', compact_summary: 's', agent_id: 'a1' } as any)
  await it.clock.advance(100)
  expect(it.model).toBe(OLD)
  await $.classic.PostCompact({ trigger: 'manual', compact_summary: 's' } as any)
  await it.clock.advance(100)
  expect(it.model).toBe(OPUS)
  await waiting()
  await $.session.end({ reason: 'clear', sessionId: 's', resume: { id: 's' } } as any)
  it.isCleared = true
  await it.clock.advance(100)
  expect([it.model, it.blocked]).toEqual([OPUS, ''])
})

test('a model the person picks stands, also while our switch is queued', async ($, on) => {
  const it = engine($, on)
  await it.flag()
  await it.pick('sonnet', 'picker')
  await it.turn()
  expect([it.model, it.ran]).toEqual([SONNET, []])
  await it.pick('opus', 'picker')
  await it.flag()
  it.during = async () => { it.during = undefined; await it.pick('sonnet', 'picker') }
  await it.turn()
  expect(it.model).toBe(SONNET)
  expect(it.blocked).toContain('you picked a model')
})

test('a session resumed on another model is left there', async ($, on) => {
  const it = engine($, on)
  await it.flag()
  await it.move(SONNET, 'resume')
  await it.turn()
  expect([it.model, it.ran]).toEqual([SONNET, []])
})

test('opusplan going between Opus and Sonnet is not a flag', async ($, on) => {
  const it = engine($, on, 'opusplan')
  await it.move(SONNET, 'auto')
  await it.turn()
  expect(it.ran).toEqual([])
})

test('never changes the saved default: says how to go back instead', async ($, on) => {
  const it = engine($, on, 'sonnet')
  await it.flag()
  await it.turn()
  expect([it.model, it.saved]).toEqual([OLD, 'sonnet'])
  expect(it.blocked).toContain(`/model ${OPUS}`)
  await it.turn()
  expect(it.ran).toEqual(['sonnet']) // told once

  it.model = OPUS
  it.saved = 'opus'
  await it.flag()
  it.during = () => { it.saved = 'sonnet' } // another terminal saves a new default while our command waits
  await it.turn()
  expect([it.model, it.saved]).toEqual([OLD, 'sonnet'])
})
