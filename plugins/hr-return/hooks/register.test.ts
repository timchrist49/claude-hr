import { expect, mock, test } from 'claude-code/testing'

const OPUS = 'claude-opus-5-6'
const OLD = 'claude-opus-4-8'
const SONNET = 'claude-sonnet-5-6'

// Claude Code as far as the mod sees it: a session model, a saved default, and a /model that asks the hooks first.
function engine($: any, on: any, saved?: string) {
  const it: any = { model: OPUS, ran: [] as string[], blocked: '', clock: mock.clock(on) }
  const cost = { context_tokens: 0, prompt_cache_warm: true, cache_ttl: '1h', estimated_cache_write_usd: 0, pricing: 'catalog' }
  const ids: Record<string, string> = { default: OPUS, opus: OPUS, sonnet: SONNET }
  on('classic.PostModelSwitch', () => ({}))
  on('classic.PreModelSwitch', () => ({}))
  on('turn.complete', (_: any, e: any) => ({ text: e.answer }))
  on('session.end', (_: any, e: any) => ({ sessionId: e.sessionId }))
  on('session.model', () => ({ value: it.model }))
  on('settings.read', () => ({ value: saved === undefined ? {} : { model: saved } }))
  on('command.run', async (_: any, e: any) => { it.ran.push(e.args); await it.pick(e.args, 'command'); return {} })
  return Object.assign(it, {
    async move(to: string, source: string, requested: string | null) {
      const from = it.model
      it.model = to
      await $.classic.PostModelSwitch({ from_model: from, to_model: to, requested_model: requested, source, ...cost })
    },
    async pick(name: string, source: string) {
      const to = ids[name] ?? name
      const requested = name === 'default' ? null : name
      const said = await $.classic.PreModelSwitch({ from_model: it.model, to_model: to, requested_model: requested, source, ...cost })
      if (said.permissionDecision === 'deny') it.blocked = said.permissionDecisionReason
      else await it.move(to, source, requested)
    },
    flag: () => it.move(OLD, 'auto', null),
    async turn(agentId?: string) {
      await $.turn.complete({ answer: 'x', durationMs: 1, isAborted: false, turnId: 't', reason: 'answer', ...(agentId ? { agentId } : {}) })
      await it.clock.advance(100)
    },
  })
}

test('goes back after the flagged turn and leaves the saved default as it was', async ($, on) => {
  const it = engine($, on)
  await it.flag()
  await it.turn('a-subagent')
  expect(it.model).toBe(OLD)
  await it.turn()
  expect(it.model).toBe(OPUS)
  expect(it.ran).toEqual(['default'])
})

test('a return that is flagged at once waits twice as long, and an unflagged turn resets that', async ($, on) => {
  const it = engine($, on)
  for (const turns of [1, 2, 4, 8, 8]) {
    await it.flag()
    for (let i = 1; i < turns; i++) { await it.turn(); expect(it.model).toBe(OLD) }
    await it.turn()
    expect(it.model).toBe(OPUS)
  }
  await it.turn()
  await it.flag()
  await it.turn()
  expect(it.model).toBe(OPUS)
})

test('two turns that end before the switch back runs cause one switch', async ($, on) => {
  const it = engine($, on)
  await it.flag()
  for (const turnId of ['a', 'b']) await $.turn.complete({ answer: 'x', durationMs: 1, isAborted: false, turnId, reason: 'answer' } as any)
  await it.clock.advance(100)
  expect(it.model).toBe(OPUS)
  expect(it.ran).toEqual(['default'])
})

test('/clear goes back at once', async ($, on) => {
  const it = engine($, on)
  await it.flag(); await it.turn(); await it.flag()
  await $.session.end({ reason: 'clear', sessionId: 's', resume: { id: 's' } } as any)
  await it.clock.advance(100)
  expect(it.model).toBe(OPUS)
})

test('a model the person picks stands', async ($, on) => {
  const it = engine($, on)
  await it.flag()
  await it.pick('sonnet', 'picker')
  await it.turn()
  expect(it.model).toBe(SONNET)
  expect(it.ran).toEqual([])
})

test('opusplan going between Opus and Sonnet is not a flag', async ($, on) => {
  const it = engine($, on)
  await it.move(SONNET, 'auto', null)
  await it.turn()
  expect(it.ran).toEqual([])
})

test('a session on another model than the saved default stays, and is told how to go back', async ($, on) => {
  const it = engine($, on, 'sonnet')
  await it.flag()
  await it.turn()
  expect(it.model).toBe(OLD)
  expect(it.blocked).toContain(`/model ${OPUS}`)
  await it.turn()
  expect(it.ran).toEqual(['sonnet'])
})
