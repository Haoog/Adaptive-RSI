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

import { replay } from '../build/tests/tape.js'
import { evidenceChain, filmLayout, matrix, metrics, locked, search, decide, promote, revoke, stages,
  layers, marks, roleKeys } from '../build/tests/stages.js'

test('replay clips a later failure and hides future pulses without mutating evidence', () => {
  const nodes = [{key:'review', start:20,end:26,status:'failed',duration:6000},
    {key:'tool', start:22,end:25,status:'completed',tool:true}]
  assert.deepEqual(replay(nodes,21),[{key:'review',start:20,end:21,status:'running',duration:1000}])
  assert.equal(replay(nodes,23)[1].duration,1000)
  assert.deepEqual(replay(nodes,26),nodes)
})

test('directed lineage follows ancestors and descendants only, even across a join and cycle', () => {
  const edges = [['root','draft'],['root','sibling'],['draft','proof'],['other','proof'],['proof','end'],['end','proof']]
    .map(([source,target]) => ({source,target}))
  assert.deepEqual(evidenceChain(edges,'draft'), new Set(['draft','root','proof','end']))
  const data = {nodes:[{id:'draft:1'},{id:'draft:2'},{id:'root'}], edges:[{source:'root',target:'draft:1'},{source:'root',target:'draft:2'}]}
  const learning = {learning_candidates:[{id:1,created:5},{id:2,created:1}], project_knowledge:[], guardrail_assets:[]}
  const layout = filmLayout(data,learning)
  assert.deepEqual(layout,filmLayout({...data,nodes:[...data.nodes].reverse()},learning))
  const [root,older,newer] = layout.nodes
  assert.ok(root.x < older.x && older.y < newer.y)
  assert.equal(layout.links.length,2)
})

test('missing repository layers never borrow heat, layout stays in directory order', () => {
  const repo = {layers:{git_activity:{available:true}, confirmed_defects:{available:false}},
    modules:['z','a'].map((module,i) => ({module,files:[],layers:{git_activity:i,confirmed_defects:55}}))}
  const on = matrix(repo,'git_activity'), off = matrix(repo,'confirmed_defects')
  assert.deepEqual(on.map(m => m.module),off.map(m => m.module))
  assert.equal(on[0].intensity,1)
  assert.equal(on[1].intensity,0)
  assert.ok(off.every(m => m.hatched && m.value === null && m.intensity === null))
  assert.equal(languages.zh.confirmed_defects,'关联失败')
})

test('route metrics distinguish missing prices from a known zero and reject write-only mismatches', () => {
  const row = {calls:3,unknown_calls:3,model_seconds:4,priced_calls:0,unpriced_calls:3,estimated_usd:0,tokens:0}
  assert.deepEqual(metrics(row),{calls:3,tokens:null,seconds:4,first:null,price:null,missing:1})
  assert.equal(metrics({...row,priced_calls:2,unpriced_calls:1}).price,0)
  assert.equal(metrics({...row,calls:0}).missing,null)
  assert.equal(metrics({...row,first_response_seconds:0.7}).first,0.7)
  const cli = {provider:'claude_code',execution_ready:true,capabilities:{allowed_roles:['planning']}}
  assert.equal(locked(cli,'implementation'),'readOnly')
  assert.equal(locked(cli,'planning'),'')
  for (const provider of ['pi','claude_code']) {
    assert.equal(locked({...cli,provider},'implementation'),'readOnly')
    assert.equal(locked({...cli,provider,capabilities:{allowed_roles:['implementation']}},'implementation'),'')
  }
  assert.equal(locked(cli,'planning',{health:{paused:true}}),'cooldown')
})

test('command palette ranks subsequences in either language without invoking a command', () => {
  let done = false
  const commands = ['仓库剖面','Profile','Project film'].map(label => ({label,group:'view',run:() => done = true}))
  assert.equal(search(commands,'pRf')[0].label,'Profile')
  assert.equal(search(commands,'仓 面')[0].label,'仓库剖面')
  assert.deepEqual(search(commands,'xyz'),[])
  assert.equal(done,false)
  for (const key of [...marks,...layers,...stages,...roleKeys,'newGoal','inbox','revoke','promoteEnforce','editDraft']) {
    assert.ok(languages.en[key] && languages.zh[key])
  }
})

test('learning mutations bind console identity, project, review digest and CSRF, never replay a rejected write', async t => {
  const writes = []
  t.mock.method(globalThis,'fetch',async (url,init) => {
    if (url === '/api/contract') return new Response('{"csrf":"fixture"}')
    assert.equal(init.method,'POST')
    assert.equal(init.headers['X-RSI-CSRF'],'fixture')
    writes.push([url,JSON.parse(init.body)])
    return writes.length === 6 ? new Response('{"error_code":"validation_error","error":"Independent human confirmation required"}',{status:400}) : new Response('{}')
  })
  const edits = {rule:'rule',reason:'why',validation_gap:'gap'}
  await decide('p','d','confirm')
  await decide('p','d','confirm',edits)
  await decide('p','d','dismiss',edits)
  await assert.rejects(revoke('p','k','  '),/invalid_reason/)
  await revoke('p','k',' obsolete ')
  await promote('p','g','advise','ignored')
  await assert.rejects(promote('p','g','enforce','bad'),/invalid_replay/)
  await assert.rejects(promote('p','g','enforce','e'.repeat(64)),/Independent human confirmation/)
  const base = {source:'human:console',project:'p'}
  assert.deepEqual(writes,[
    ['/api/observatory/learning/decide',{...base,id:'d',decision:'confirm'}],
    ['/api/observatory/learning/decide',{...base,id:'d',decision:'confirm',edits}],
    ['/api/observatory/learning/decide',{...base,id:'d',decision:'dismiss'}],
    ['/api/observatory/knowledge/revoke',{...base,id:'k',reason:'obsolete'}],
    ['/api/observatory/guardrails/promote',{...base,id:'g',tier:'advise'}],
    ['/api/observatory/guardrails/promote',{...base,id:'g',tier:'enforce',replay_digest:'e'.repeat(64)}]
  ])
})

import { decisionFor, decisionNumbers, hasEvidence, latestRole } from '../build/tests/stages.js'
import { readFileSync } from 'node:fs'

test('policy branches preserve parent order and dim only retired, dominated and vetoed descendants', () => {
  const states = ['stable','frontier','pending_evidence','retired','dominated','rejected']
  const nodes = states.map((frontier_status,i) => ({id:'policy:'+i,kind:'pareto_policy',frontier_status,created:i}))
  const edges = nodes.slice(1).map(n => ({kind:'policy_parent',source:nodes[0].id,target:n.id}))
  const film = filmLayout({nodes,edges},{learning_candidates:[],project_knowledge:[],guardrail_assets:[]})
  assert.deepEqual(film.nodes.map(n => n.retired),[false,false,false,true,true,true])
  assert.deepEqual(film.links.map(l => l.retired),[false,false,true,true,true])
  assert.ok(film.nodes.slice(1).every(n => n.x > film.nodes[0].x))
  assert.deepEqual(evidenceChain(edges,nodes[3].id),new Set(['policy:3','policy:0']))
  const votes = {win:0,loss:0,tie:0}
  const ledgers = {shadow:{...votes,pending:0},evolution:{...votes,inconclusive:0},guardrails:{prevented:0}}
  assert.equal(hasEvidence(ledgers),false)
  ledgers.shadow.win++
  assert.equal(hasEvidence(ledgers),true)
  assert.equal(ledgers.evolution.win,0)
  assert.equal(ledgers.guardrails.prevented,0)
  for (const key of [...states,'realPairs','guardStops','shadowVotes']) {
    assert.ok(languages.en[key] && languages.zh[key])
  }
})

test('routing gauge shows the newest matching assignment separately from any suggestion', () => {
  const decision = {role:'review',mode:'suggestion_only',selected_model:'preset',reason:'cheaper_suggestion',
    quality_lower_bound:null,expected_cost_usd:null,suggestion:{model:'cheap',quality_lower_bound:.875,expected_cost_usd:0},
    excluded:[{model:'bad',reason:'capability'}]}
  const previous = {...decision,mode:'authorized',selected_model:'old'}
  const summary = {routing_decisions:[{...decision,role:'analysis'},decision,previous]}
  assert.equal(latestRole(summary),'analysis')
  assert.equal(latestRole(undefined),'planning')
  assert.equal(decisionFor(undefined,'review'),undefined)
  assert.equal(decisionFor(summary,'planning'),undefined)
  const row = decisionFor(summary,'review')
  assert.equal(row.selected_model,'preset')
  assert.deepEqual(decisionNumbers(row),{quality:null,cost:null})
  assert.deepEqual(decisionNumbers(row.suggestion),{quality:'87.5%',cost:'$0.0000'})
  assert.equal(decisionFor({routing_decisions:[previous]},'review').mode,'authorized')
  for (const key of [row.mode,previous.mode,row.reason,row.excluded[0].reason,'expectedCost','qualityBound']) {
    assert.ok(languages.en[key] && languages.zh[key])
  }
})

test('last tape label stays on one line inside the right boundary', () => {
  const template = readFileSync(new URL('../src/components/ExecutionTape.svelte',import.meta.url),'utf8')
  const css = readFileSync(new URL('../src/styles/vernier.css',import.meta.url),'utf8')
  assert.match(template,/class:end-tick=\{tick === 5\}/)
  assert.match(css,/\.axis span\s*\{[^}]*white-space:\s*nowrap/)
  assert.match(css,/\.axis \.end-tick\s*\{[^}]*translateX\(-100%\)[^}]*text-align:\s*right/)
})

import { crossReview, editRoute, effortsFor, initialRoutes, matrixSelection, matrixWrite, modelRoute,
  validRoute, wires } from '../build/tests/models.js'

function matrixFixture() {
  const engine = (provider, models) => ({id:provider,provider,label:provider,kind:'cli',execution_ready:true,present:true,models})
  const config = {providers:[{id:'saved', name:'My API', protocol:'responses'}],
    models:Object.fromEntries(roleKeys.map(key=>[key,{provider:'openai',model:'gpt-main',effort:'high',fallback:null}]))}
  const discovery = {items:[engine('openai',['gpt-main','gpt-other']),engine('opencode',['vendor/coder']),
    engine('pi',['opus']),engine('claude_code',['sonnet']),engine('ollama',['local:3b'])]}
  const center = {providers:[{id:'saved',catalog:{models:[{id:'gpt-archive',efforts:['low','high']},
    {id:'disabled',enabled:false},{id:'gone',missing:true},{id:'audio',kind:'audio'}]}}]}
  return {config, sources:choices(discovery, config, center)}
}

test('a preset followed by one manual edit submits exactly five routes at the original revision', () => {
  const {config,sources} = matrixFixture()
  const seed = initialRoutes(config,sources,true)
  const proposal = {...seed,analysis:modelRoute(sources[4],'local:3b'),evolution:modelRoute(sources[4],'local:3b')}
  const next = editRoute(proposal,'review',modelRoute(sources[3],'sonnet'))
  const selection = matrixSelection(next,sources)
  assert.deepEqual(Object.keys(selection.roles),roleKeys)
  assert.equal(selection.roles.review.provider,'claude_code')
  assert.equal(proposal.review.provider,'openai')
  for (const key of roleKeys.filter(k => k !== 'review')) assert.deepEqual(selection.roles[key],proposal[key])
  const preview = {revision:13, values:{models:selection.roles}}
  assert.deepEqual(matrixWrite(preview,13),{path:'config',body:preview})
  assert.deepEqual(matrixWrite(preview,13,'p'),{path:'model-center/routes',body:{revision:13,models:selection.roles,project:'p'}})
  assert.throws(()=>matrixWrite(preview,14),/config_revision_conflict/)
  assert.throws(()=>matrixWrite(preview,14,'p'),/config_revision_conflict/)
  assert.throws(()=>matrixWrite({...preview,values:{...preview.values,providers:[]}},13,'p'),/registerFirst/)
})

test('five independent providers, custom ID, supported effort and backup survive a gauge edit', () => {
  const {config,sources} = matrixFixture()
  assert.deepEqual(sources[5].models,['gpt-archive'])
  assert.deepEqual(effortsFor(sources[5],'gpt-archive'),['default','low','high'])
  assert.deepEqual(effortsFor(sources[3],'sonnet'),['default'])
  assert.deepEqual(effortsFor(sources[0],'gpt-6-luna'),['default','low','medium','high','xhigh','max'])
  for (const id of ['disabled','gone','audio']) assert.equal(selection(sources[5],id),null)
  let draft = initialRoutes(config,sources,false)
  for (const [i, sourceIndex] of [5,1,2,4,0].entries()) {
    const source = sources[sourceIndex]
    draft = editRoute(draft,roleKeys[i],modelRoute(source,source.models[0]))
  }
  draft = editRoute(draft,'planning',{...draft.planning,effort:'low'})
  draft = editRoute(draft,'review',modelRoute(sources[5],'custom/review'),true)
  const clone = structuredClone(draft)
  const next = initialRoutes({...config,models:draft},sources,false,{role:'review',provider:'claude_code',model:'opus'})
  const {roles:submitted} = matrixSelection(next,sources)
  assert.deepEqual(roleKeys.map(key=>submitted[key].provider),['saved','opencode','claude_code','ollama','openai'])
  assert.equal(submitted.review.model,'opus')
  assert.equal(submitted.review.fallback.model,'custom/review')
  assert.equal(submitted.planning.effort,'low')
  assert.deepEqual(clone,draft)
  assert.equal(editRoute(next,'review',null,true).review.fallback,null)
  assert.equal(matrixSelection({...draft,analysis:undefined},sources),null)
})

test('cross-review follows provider/model identity, never effort or fallback, and rewires one endpoint', () => {
  const {config:{models},sources} = matrixFixture()
  const same = editRoute(models,'review',{...models.review,effort:'low',fallback:modelRoute(sources[3],'sonnet')})
  assert.equal(crossReview(same),false)
  const mixed = editRoute(same,'review',modelRoute(sources[0],'gpt-other'))
  assert.equal(crossReview(mixed),true)
  assert.equal(crossReview(editRoute(same,'review',modelRoute(sources[5],'gpt-main'))),true)
  assert.equal(crossReview(editRoute(same,'review',modelRoute(sources[5],''))),null)
  const before = wires(same), after = wires(mixed)
  assert.equal(before[2].origin,0)
  assert.equal(after[2].origin,2)
  assert.deepEqual(after.map((line,i)=>line.id!==before[i].id),[false,false,true,false,false])
  assert.equal(languages.zh.crossReview,'交叉评审已启用')
  assert.equal(languages.zh.selfReview,'同模型自审 · 建议为评审换用不同模型')
  for (const key of ['custom','effort','catalog','probeTarget','crossReview','selfReview','freeSave','customHint','remove']) {
    assert.ok(languages.zh[key] && languages.en[key])
  }
})

test('read-only engines are blocked on both implementation slots, including hand-filled routes', () => {
  const {config:{models},sources} = matrixFixture()
  for (const source of sources.slice(2,4)) {
    const route = modelRoute(source,'opus')
    assert.ok(validRoute(route,'review',sources))
    for (const backup of [true,false]) {
      const edited = editRoute(models,'implementation',route,backup)
      assert.equal(matrixSelection(edited,sources),null)
      const enabled = sources.map(s=>s===source ? {...s,capabilities:{allowed_roles:['implementation']}} : s)
      assert.ok(matrixSelection(edited,enabled))
    }
  }
  assert.equal(selection(sources[2],'vendor/opus'),null)
  assert.equal(matrixSelection(editRoute(models,'implementation',modelRoute(sources[1],'invalid')),sources),null)
})

test('instrument motion is gated on the live feed and uses only compositor properties and SVG dash offset', () => {
  const source = file=>readFileSync(new URL('../src/'+file,import.meta.url),'utf8')
  const css = source('styles/vernier.css')
  assert.match(css, /prefers-reduced-motion: reduce[^]*?animation: none !important; transition: none !important/)
  for (const match of css.matchAll(/@keyframes\s+\w+\s*\{((?:[^{}]|\{[^{}]*\})*)\}/g)) {
    for (const [,property] of match[1].matchAll(/([\w-]+):/g)) {
      assert.ok(['transform','opacity','stroke-dashoffset'].includes(property),property)
    }
  }
  assert.match(source('App.svelte'),/live = \$derived\(online .*status === 'live'/)
  assert.match(source('components/ExecutionTape.svelte'),/class:flowing=\{signal && cursor == null && n.end == null/)
  assert.match(source('components/LineageFilm.svelte'),/class="pulse" pathLength="1" d=\{link.path\}/)
})

import { evidenceTrail } from '../build/tests/stages.js'
test('lineage pulses in causal order and excludes a bypass between two highlighted nodes', () => {
  const edges = [['a','b'],['b','c'],['c','d'],['a','d'],['a','parallel'],['other','d']]
    .map(([source,target])=>({source,target}))
  const trail = evidenceTrail(edges,'c')
  assert.deepEqual(trail.nodes,new Set(['a','b','c','d']))
  assert.deepEqual(edges.map(trail.delay),[0,110,220,null,null,null])
})

test('a restored policy remains before its rolled-back child in the lineage film', () => {
  const nodes = [{id:'a', frontier_status:'stable', evaluation_status:'dominated', production_status:'stable'},
    {id:'b', frontier_status:'rejected', evaluation_status:'frontier', production_status:'rolled_back', restored_parent:'a'}]
  const edges = [{kind:'policy_parent',source:'a',target:'b'}, {kind:'policy_rollback',source:'b',target:'a'}]
  const film = filmLayout({nodes,edges},{learning_candidates:[],project_knowledge:[],guardrail_assets:[]})
  assert.ok(film.nodes[0].x < film.nodes[1].x)
  assert.equal(film.nodes[0].retired,false)
  assert.equal(film.nodes[1].restored_parent,'a')
  assert.notEqual(film.links[0].path,film.links[1].path)
})
