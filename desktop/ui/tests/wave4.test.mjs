import test from 'node:test'
import assert from 'node:assert/strict'
import { setTimeout as delay } from 'node:timers/promises'
import { api, follow, RequestError, localPathsAllowed, runtimeInfo } from '../build/tests/api.js'
import { errorText, languages } from '../build/tests/i18n.js'
import { fillMatrix, gateways } from '../build/tests/models.js'
import { approval, artifactPath, patchParts, sensitiveReview, verifyPatch, coalesce, deliveryLayers, diffFailure, goalBody, inboxTarget, parseDiff, refreshLevel, waitReasons } from '../build/tests/workflows.js'
import { capabilities, discoverModels, needsRefresh, queueWindow, taskWrites } from '../build/tests/workflows.js'

test('preview failures distinguish missing artifacts, limits and authentication', () => {
  assert.equal(diffFailure(new RequestError(400,'patch_too_large')), 'oversized')
  assert.equal(diffFailure(new RequestError(400,'Run has no artifacts in this state directory')), 'missingArtifact')
  assert.equal(diffFailure(new RequestError(403,'Missing artifact')), 'networkError')
  assert.equal(diffFailure(new TypeError('Failed to fetch')), 'networkError')
})
test('diff parses literal header-like changes inside hunks and separates files', () => {
  const diff = ['diff --git a/f b/f','--- a/f','+++ b/f','@@ -9 +12 @@','--- old','+++ new',
    'diff --git a/x b/x','new file mode 100644','--- /dev/null','+++ b/x','@@ -0,0 +1 @@','+added'].join('\n')
  const [before, added] = parseDiff(diff)
  assert.deepEqual([before.path,before.additions,before.deletions,before.rows[4].left,before.rows[5].right],['f',1,1,9,12])
  assert.deepEqual([added.path,added.state,added.additions,added.deletions],['x','added',1,0])
})
const gate = {snapshotReady:true,patchVerified:true,loading:false,busy:false,reviewedRevision:'r1'}
const blocked = [{snapshotReady:false},{patchVerified:false},{loading:true},{busy:true},
  {failure:'missingArtifact'},{failure:'networkError'},{failure:'oversized'},{reviewedRevision:'r2'}]
const original = {id:'run-a',state:'awaiting_approval',task_status:{state:'awaiting_approval'},result:{patch_hash:'hash'},
  candidate_review:{run_id:'run-a',revision:'r1',kind:'original',patch_hash:'hash'},
  delivery_record:{revision:'r1',state:'awaiting_approval',can_approve:true,candidate:{patch:'hash'}},
  delivery_policy:{auto_merge:true}}

test('approval requires the verified displayed version and eligible run, task and receipt', () => {
  const run = structuredClone(original)
  const request = approval(run,gate)
  assert.equal(approval(run),null)
  for(const change of blocked) assert.equal(approval(run,{...gate,...change}),null)
  for(const change of [{delivery_record:null},{candidate_review:null},{state:'blocked'},{task_status:{state:'queued'}},
    {result:{...run.result,human_takeover:true}},{result:{...run.result,candidate_static_review:{}}},{result:{patch_hash:'other'}},
    {candidate_review:{...run.candidate_review,run_id:'other'}}]) assert.equal(approval({...run,...change},gate),null)
  for(const state of ['approved','invalidated','reconciliation','recorded',undefined])
    assert.equal(approval({...run,delivery_record:{...run.delivery_record,state}},gate),null)
  run.delivery_record.revision = 'r2'
  assert.equal(approval(run,gate),null)
  assert.deepEqual(request,{run:'run-a',revision:'r1'})
  run.delivery_record.state='approved'
  assert.deepEqual(deliveryLayers(run),{pr:'approved',auto:true,merged:false})
  run.result.remote_merged = true
  assert.equal(deliveryLayers(run).merged,true)
})
test('an invalidated grant only permits review of a distinct eligible sealed replay', () => {
  const candidate = {generation:'B',commit:'head'}
  const run = {...original,candidate_review:{...original.candidate_review,kind:'replay',...candidate},
    delivery_record:{...original.delivery_record,state:'invalidated',candidate:{patch:'hash',...candidate},
      approval:{version:{candidate:{generation:'A'}}}}}
  assert.deepEqual(approval(run,gate),{run:'run-a',revision:'r1'})
  for(const change of [{can_approve:false},{state:'reconciliation'},{state:'approved'},{approval:null},
    {approval:{version:{candidate}}},{candidate:{...candidate,patch:'hash',commit:'other'}}])
    assert.equal(approval({...run,delivery_record:{...run.delivery_record,...change}},gate),null)
})
test('sensitive review authorizes checks only and requires a reason and the current blocked patch', () => {
  const run = {id:'run-a',task:'t',state:'blocked',task_status:{state:'blocked'},
    candidate_review:{...original.candidate_review,kind:'static_review',paths:['auth.py'],can_review:true},
    result:{candidate_static_review:{patch_hash:'hash'}}}
  assert.deepEqual(sensitiveReview(run,gate,'  read it  '),{task:'t',candidate_review:'run-a',reason:'read it'})
  assert.equal(approval(run,gate),null)
  for(const change of blocked) assert.equal(sensitiveReview(run,{...gate,...change},'yes'),null)
  for(const reason of ['   ','x'.repeat(2001)]) assert.equal(sensitiveReview(run,gate,reason),null)
  for(const change of [{delivery_record:{state:'reconciliation'}},{task_status:{state:'queued'}},
    {candidate_review:{...run.candidate_review,can_review:false}},{result:{candidate_static_review:{patch_hash:'B'}}}])
    assert.equal(sensitiveReview({...run,...change},gate,'yes'),null)
})
test('both reads and every chunk carry the review revision, any drift aborts the download',async t=>{
  const calls = []
  let drift = false
  t.mock.method(globalThis,'fetch',async url=>{
    calls.push(url)
    const revision = new URL(url,'http://localhost').searchParams.get('revision')
    return new Response(JSON.stringify({version:revision+':'+(drift && url.endsWith('=1')?'B':'A'),size:2,data:btoa('a')}))
  })
  assert.equal(artifactPath('diff-files','r&','v='),'diff-files?id=r%26&revision=v%3D')
  assert.throws(()=>artifactPath('patch','r',''),/patch_changed/)
  const parts = await patchParts('r&','v=')
  assert.equal(await new Blob(parts).text(),'aa')
  assert.deepEqual(calls,[0,1].map(offset=>'/api/patch?id=r%26&revision=v%3D&offset='+offset))
  drift = true
  await assert.rejects(patchParts('r','v'),/patch_changed/)
  for(const code of [409,428]) assert.equal(diffFailure(new RequestError(code,'candidate_revision_conflict')),'reviewAgain')
  assert.equal(diffFailure(new RequestError(409,'candidate_evidence_mismatch')),'evidenceMismatch')
})
test('browser fingerprint removes exactly the pipeline newline',async()=>{
  const {createHash} = await import('node:crypto')
  const text = '中文\r\n+ a  ', hash = createHash('sha256').update(JSON.stringify(text)).digest('hex')
  assert.equal(await verifyPatch(text+'\n',hash),true)
  for(const other of [text+'\n\n',text.trim(),'',text.replace('a','b')]) assert.equal(await verifyPatch(other,hash),false)
})
test('all inbox destinations are scoped and candidate ids never enter task lookup', () => {
  for(const kind of ['policy_ready','candidate']) assert.deepEqual(inboxTarget({kind,id:'same'}),{stage:'lineage',node:'candidate:same'})
  assert.equal(inboxTarget({kind:'needs_reverify',id:'k'}).node,'knowledge:k')
  assert.equal(inboxTarget({kind:'pending_learning',id:'d'}).node,'draft:d')
  assert.equal(inboxTarget({kind:'awaiting_approval',id:'t'}).review,true)
  assert.equal(inboxTarget({kind:'human_takeover',id:'r'}).run,'r')
  assert.equal(inboxTarget({kind:'blocked',id:'t'}).task,'t')
})
test('native path controls fail closed until runtime identity is local, including SSH loopback', async () => {
  for(const info of [{},{kind:'remote'},{mode:'remote'},{kind:'local',scope:'ssh:instance:x'},
    {mode:'browser'}, {mode:'browser',kind:'local',connected:true}, {kind:'local'},
    {kind:'local',connected:true,scope:'https://remote.invalid'}, {kind:'local',connected:true,scope:'ssh:instance:x'},
    {mode:'browser',name:'http://localhost',connected:true}, {mode:'ssh',kind:'local',connected:true},
    {kind:'remote',name:'http://127.0.0.1:123'}, {connected:false,kind:'local'}, {mode:'other'}])
    assert.equal(localPathsAllowed(info),false)
  assert.equal(localPathsAllowed({kind:'local',connected:true}),true)
  assert.equal(localPathsAllowed({kind:'local',connected:true,scope:'http://127.0.0.1:9090'}),true)
  assert.deepEqual(await runtimeInfo(),{mode:'browser'})
})

test('server capabilities gate queue, authorization, review and reconciliation independently', async t => {
  const all = ['desktop-queue','single-goal','candidate-review-version','settlement-reconcile',
    'task-revisions','event-cursor','project-preview']
  assert.ok(Object.values(capabilities(all)).every(Boolean))
  for (const flags of [undefined, 'desktop-queue', ['single-goal'], ['desktop-queue'], ['models/discover']]) {
    const enabled = capabilities(flags)
    assert.equal(enabled.single,false)
    assert.equal(enabled.queue,Array.isArray(flags) && flags.includes('desktop-queue'))
    assert.deepEqual(goalBody('p','goal','id',enabled.single ? true : undefined), {project:'p',text:'goal',request_id:'id'})
  }
  const partial = capabilities(['candidate-review-version','project-preview'])
  assert.equal(partial.reviews,true)
  assert.equal(partial.preview,true)
  assert.equal(partial.settlement,false)
  assert.equal(partial.revisions,false)
  let status = 200
  t.mock.method(globalThis,'fetch',async url => {
    assert.match(url,/^\/api\/models\/discover/)
    if (!status) return new Promise(()=>{})
    return new Response(JSON.stringify({configured:true,items:[]}),{status})
  })
  assert.equal((await discoverModels()).unavailable,undefined)
  assert.equal(capabilities([]).single,false)
  const available = capabilities(all)
  for (status of [404,500,0]) {
    const discovery = await discoverModels(true,10)
    assert.equal(discovery.unavailable,status === 404 ? 'missing' : 'failed')
    assert.ok(discovery.configured && available.queue && available.single && available.preview)
  }
})

test('a gap clears only after a full read from the reconnected epoch catches up', async () => {
  const statuses=[], levels=[]
  let receive, fail
  const batch=coalesce(level=>levels.push(level),5)
  const close=follow('p',batch.push,(status,gap)=>statuses.push([status,gap]),(_p,_cursor,frame,error)=>{
    receive=frame; fail=error
    return ()=>{}
  })
  const snapshot=(runtime_epoch,latest_seq,event='snapshot')=>receive({event,data:{project:'p',runtime_epoch,latest_seq}})
  try {
    snapshot('a',1)
    const delayed=close.beginSnapshot()
    fail(false)
    close.beginSnapshot()({runtime_epoch:'a',latest_seq:1})
    assert.deepEqual(statuses.at(-1),['polling',true])
    snapshot('a',10)
    delayed({runtime_epoch:'a',latest_seq:10})
    const repaired=close.beginSnapshot()
    repaired({runtime_epoch:'a',latest_seq:9})
    assert.deepEqual(statuses.at(-1),['live',true])
    receive({event:'update',data:{project:'p',runtime_epoch:'a',seq:11,kind:'call'}})
    repaired({runtime_epoch:'a',latest_seq:10})
    assert.deepEqual(statuses.at(-1),['live',true])
    await delay(20)
    assert.deepEqual(levels,[3])
    close.beginSnapshot()({runtime_epoch:'a',latest_seq:14})
    assert.deepEqual(statuses.at(-1),['live',false])
    receive({event:'update',data:{project:'p',runtime_epoch:'a',seq:12,kind:'task'}})
    await delay(20)
    assert.deepEqual(levels,[3,3])
    snapshot('b',0,'resync')
    repaired({runtime_epoch:'a',latest_seq:100})
    close.beginSnapshot()({runtime_epoch:'a',latest_seq:100})
    assert.deepEqual(statuses.at(-1),['live',true])
    close.beginSnapshot()({runtime_epoch:'b',latest_seq:0})
    assert.deepEqual(statuses.at(-1),['live',false])
  } finally {close(); batch.stop()}
})

test('calibration detects missed updates, replacement and config drift without refreshing for another project',()=>{
  const saved={runtime_epoch:'epoch',latest_seq:22,project_seq:19,config_revision:3,global_config_revision:1}
  assert.equal(needsRefresh(saved,{...saved,latest_seq:99}),false)
  for(const change of [{runtime_epoch:'new'},{latest_seq:20},{project_seq:21},{config_revision:4},{global_config_revision:2}])
    assert.equal(needsRefresh(saved,{...saved,...change}),true)
})

test('revise, retry and sensitive review post the displayed task and run versions with stable receipts',async t=>{
  const bodies=[], write = taskWrites()
  t.mock.method(globalThis,'fetch',async (url,options)=>{
    if(url === '/api/contract') return new Response('{"csrf":"fixture"}')
    bodies.push(JSON.parse(options.body))
    return new Response('{"error_code":"task_revision_conflict"}',{status:409})
  })
  assert.throws(()=>write('t',{},{}),/task_revision_conflict/)
  for(const [path,fields] of [['task/revise',{supplement:'edit'}],['retry',{run_once:true}],
      ['retry?revision=verified',{candidate_review:'r',reason:'checked'}]]) {
    const row={expected_run_id:path==='task/revise'?'':'r',task_revision:'v1'}
    const payload=write('t',row,fields)
    await assert.rejects(api(path,payload),error=>{
      for (const t of Object.values(languages)) assert.equal(errorText(t,error),t.task_revision_conflict)
      return error.status===409
    })
    assert.deepEqual(bodies.at(-1),{task:'t',...row,...fields,request_id:payload.request_id})
    assert.ok(payload.request_id)
    assert.deepEqual(write('t',row,fields),payload)
    assert.notEqual(write('t',{...row,task_revision:'v2'},fields).request_id,payload.request_id)
  }
})
test('stream bursts coalesce; strongest level wins and shutdown cancels queued work',async () => {
  const levels=[], batch=coalesce(level=>levels.push(level),8)
  const event=kind=>({event:'update',data:{kind}})
  for(let i=0;i<500;i++)batch.push(event(i%2?'native_tool':'call'))
  await delay(20)
  assert.deepEqual(levels,[1])
  batch.push(event('native_tool'))
  batch.push(event('stage'))
  batch.push(event('call'))
  await delay(20)
  assert.deepEqual(levels,[1,3])
  assert.equal(refreshLevel(event('change')),2)
  assert.equal(refreshLevel({event:'resync'}),3)
  assert.equal(refreshLevel(),3)
  batch.push(event('run'))
  batch.stop()
  await delay(20)
  assert.deepEqual(levels,[1,3])
})
test('goals never grant delivery rights and preflight reports simultaneous blockers', () => {
  assert.deepEqual(goalBody('p','do it','key',true),{project:'p',text:'do it',request_id:'key',run_once:true})
  assert.equal(goalBody('p','do it','key',false).run_once,false)
  const report={checks:[],items:[{code:'model',ready:false}]}
  assert.deepEqual(waitReasons({source:'goal',state:'queued',reasons:['ready']},report),['missing_checks','model_unavailable'])
  assert.deepEqual(waitReasons({source:'goal',state:'queued',reasons:['paused','dependency']},report),
    ['paused','dependency','missing_checks','model_unavailable'])
})
test('gateway presets fill only supported models across the five independent slots', () => {
  assert.deepEqual(gateways.map(p=>p.name),['OpenAI','Anthropic','Gemini','DeepSeek','OpenRouter','Magpie',''])
  for (const item of gateways.slice(0,-1)) {
    assert.ok(new URL(item.base_url).host)
    const source={provider:'saved',protocol:item.protocol,execution_ready:true}
    const rows=fillMatrix(source,item.model)
    assert.equal(Object.keys(rows).length,5)
    assert.ok(Object.values(rows).every(row=>row.model===item.model && !row.fallback))
  }
  assert.equal(fillMatrix({provider:'pi',execution_ready:true,capabilities:{allowed_roles:['review']}},'claude'),null)
})
test('all new workflow strings have Chinese and English copy and the same product identity', () => {
  const {zh,en}=languages
  for (const key of ['firstRun','once','continuous','oversized','networkError','missingArtifact','remoteHint',
    'queueOnly','writeUnavailable','task_revision_conflict','discoveryFailed',
    'sensitivePaths','reviewReason','reviewChecks','sensitiveHint','reviewAgain','evidenceMismatch','replayPending','policy_ready','approvalPR','autoMerge','remoteMerged','noKnowledge','noGuard','sessionHint','writeRisk'])
    assert.ok(zh[key].trim() && en[key].trim() && zh[key]!==en[key])
  for(const words of [zh,en]) {
    assert.equal(words.brand,'Adaptive RSI')
    assert.doesNotMatch(Object.values(words).join(' '),/Vernier|刻度/)
  }
})

test('queue refresh replaces one head without replaying or moving a pinned traversal', () => {
  const window = queueWindow()
  const page = (ids, next_cursor) => ({tasks:ids.map(id => ({id})), has_more:!!next_cursor, next_cursor})
  assert.equal(window.headQuery(), '')
  window.receive(page(['a','b'], 'frozen+1'))
  assert.equal(window.next(), '&cursor=frozen%2B1')
  assert.equal(window.headQuery(), '&head=1')
  window.receive(page(['new','a'], 'live1'))
  window.receive(page(['fresh','b'], 'live2'))
  const rows = window.receive(page(['c','d'], 'frozen2'), true)
  assert.deepEqual(rows.tasks.map(t => t.id), ['fresh','b','a','c','d'])
  assert.equal(window.next(), '&cursor=frozen2')
  assert.equal(window.receive(page(['e'], null), true).more, false)
  assert.equal(window.next(), null)
  const legacy = queueWindow()
  legacy.receive({tasks:[{id:'one'}], has_more:true})
  assert.equal(legacy.next(), '&offset=1')
})
