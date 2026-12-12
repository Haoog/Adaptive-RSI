import test from 'node:test'
import assert from 'node:assert/strict'
import { setTimeout as delay } from 'node:timers/promises'
import { api, follow } from '../build/tests/api.js'
import { choices, presets, roles, selection, savePayload } from '../build/tests/models.js'
import { languages } from '../build/tests/i18n.js'
import { segments, timeScale } from '../build/tests/tape.js'

test('three presets preserve the exact five-role server preview and its revision', () => {
  assert.deepEqual(presets, ['fast_saver', 'balanced', 'deep_flagship'])
  assert.deepEqual(roles, ['planner', 'implementer', 'reviewer', 'analyzer', 'evolution'])
  const values = { models: { planning: { model: 'x', effort: 'default' } } }
  for (const preset of presets) {
    assert.deepEqual(savePayload({ preset, revision: 7, values, stale: true }), { revision: 7, values })
  }
})

test('missing, disabled and incomplete engine selections cannot start preview', () => {
  const ready = { id: 'opencode', provider: 'opencode', models: [], execution_ready: true, present: true }
  const blocked = { ...ready, id: 'claude', execution_ready: false }
  const config = { models: {}, providers: [{ id: 'local', name: 'Local' }] }
  const list = choices({ items: [blocked, ready, { id: 'missing', present: false }] }, config)
  assert.deepEqual(list.map(s => s.id), ['opencode', 'saved/local', 'claude'])
  assert.equal(selection(blocked, 'test/model'), null)
  assert.equal(selection(ready, 'model'), null)
  assert.equal(selection(ready, 'test/model?key'), null)
  assert.deepEqual(selection(ready, ' test/model '), { provider: 'opencode', model: 'test/model' })
})

test('English and Chinese cover all keys, roles, presets and tracks', () => {
  const { zh, en } = languages
  assert.deepEqual(Object.keys(zh).sort(), Object.keys(en).sort())
  for (const key of [...Object.keys(zh), ...roles, ...presets]) {
    assert.ok(zh[key].trim() && en[key].trim(), key)
    if (key === 'language') assert.equal(en[key], '中文')
    else assert.doesNotMatch(en[key], /[\u4e00-\u9fff]/)
  }
})

test('HTTP writes carry CSRF and a failed save never replays automatically', async t => {
  const requests = []
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    requests.push([url, init])
    if (url.endsWith('/contract')) return new Response('{"csrf":"fixture"}')
    return new Response('{"reason_code":"config_revision_conflict"}', { status: 400 })
  })
  await assert.rejects(api('config', { revision: 1 }), /config_revision_conflict/)
  assert.equal(requests.length, 2)
  assert.equal(requests[1][1].headers['X-RSI-CSRF'], 'fixture')
  assert.equal(requests[1][1].method, 'POST')
})

test('stream failures poll once per interval, resume from last id and fence stale callbacks', async () => {
  const attempts = [], seen = [], states = []
  const stop = follow('p', f => seen.push(f?.data.seq ?? 'refresh'),
    (state, gap) => states.push([state, gap]), (project, cursor, receive, failed) => {
      const attempt = { project, cursor, receive, failed, closed: false }
      attempts.push(attempt)
      return () => { attempt.closed = true }
    }, 10)
  const snapshot = { event: 'snapshot', data: { runtime_epoch: 'a', project: 'p', latest_seq: 4 } }
  const frame = seq => ({ event: 'update', data: { runtime_epoch: 'a', project: 'p', seq } })
  try {
    const a = attempts[0]
    a.receive(snapshot)
    a.receive(frame(5))
    a.receive(frame(5))
    a.receive(frame(3))
    a.receive({ event: 'update', data: { runtime_epoch: 'a', project: 'q', seq: 8 } })
    assert.deepEqual(seen, ['refresh', 5])
    a.failed(true)
    a.receive(frame(7))
    await delay(35)
    assert.ok(a.closed && seen.length >= 4)
    assert.equal(attempts.length, 2)
    const b = attempts[1]
    assert.deepEqual(b.cursor, { epoch: 'a', seq: 5 })
    b.receive(snapshot)
    b.receive(frame(6))
    const length = seen.length
    await delay(25)
    assert.equal(seen.length, length)
    assert.equal(seen.at(-1), 6)
    assert.deepEqual(states.at(-1), ['live', true])
    b.receive({ event: 'resync', data: { runtime_epoch: 'b', project: 'p', latest_seq: 0 } })
    b.receive(frame(99))
    b.receive({ event: 'update', data: { runtime_epoch: 'b', project: 'p', seq: 1 } })
    assert.equal(seen.at(-1), 1)
  } finally { stop() }
  assert.ok(attempts.at(-1).closed)
})

test('native EventSource reconnects keep their browser-managed Last-Event-ID', async t => {
  let source
  globalThis.EventSource = class extends EventTarget {
    static CLOSED = 2
    constructor(url) { super(); this.url = url; source = this }
    close() { this.closed = true }
  }
  t.after(() => { delete globalThis.EventSource })
  const updates = []
  const stop = follow('p', f => updates.push(f?.event || 'poll'), () => {}, undefined, 10)
  try {
    const frame = new MessageEvent('snapshot', { data: '{"runtime_epoch":"epoch","latest_seq":5,"project":"p"}' })
    source.dispatchEvent(frame)
    source.onerror()
    assert.ok(!source.closed)
    source.dispatchEvent(frame)
    await delay(25)
    assert.deepEqual(updates, ['snapshot', 'poll', 'snapshot'])
  } finally { stop() }
  assert.ok(source.closed)
})

test('parallel tool invocations pair by ID and partial histories retain a gap', () => {
  const tool = { tool: 'search', stage: 'implementation' }
  const run = { ended: 9, phases: [{ phase: 'evaluation', started: 0, ended: 3 }], stages: [],
    tools: [
      { ...tool, seq: 1, invocation: 'a', status: 'started', created: 1 },
      { ...tool, seq: 2, invocation: 'b', status: 'started', created: 2 },
      { ...tool, seq: 3, invocation: 'b', status: 'failed', created: 3, duration_ms: 987 },
      { ...tool, seq: 4, invocation: 'a', status: 'completed', created: 4 },
      { ...tool, seq: 5, invocation: 'c', status: 'completed', created: 5 }
    ] }
  const [phase, a, b, c] = segments(run)
  assert.equal(phase.track, 2)
  assert.equal(a.end, 4)
  assert.equal(b.duration, 987)
  assert.equal(b.status, 'failed')
  assert.ok(c.incomplete)
  assert.equal(timeScale(24), 25)
})
