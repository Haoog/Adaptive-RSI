import test from 'node:test'
import assert from 'node:assert/strict'
import { setTimeout as delay } from 'node:timers/promises'
import { RequestError, localPathsAllowed, runtimeInfo } from '../build/tests/api.js'
import { languages } from '../build/tests/i18n.js'
import { fillMatrix, gateways } from '../build/tests/models.js'
import { approval, coalesce, deliveryLayers, diffFailure, goalBody, inboxTarget, parseDiff, refreshLevel, waitReasons } from '../build/tests/workflows.js'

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
test('only the displayed candidate revision can authorize a PR, independent of merge state', () => {
  const run = {id:'run-a',state:'awaiting_approval',task_status:{state:'awaiting_approval'},result:{},
    delivery_record:{revision:'r1',state:'awaiting_approval'},delivery_policy:{auto_merge:true}}
  const request = approval(run)
  run.delivery_record.revision = 'r2'
  assert.deepEqual(request,{run:'run-a',revision:'r1'})
  assert.equal(approval({...run,delivery_record:null}),null)
  assert.equal(approval({...run,task_status:{state:'queued'}}),null)
  assert.equal(approval({...run,result:{human_takeover:true}}),null)
  run.delivery_record.state='approved'
  assert.equal(approval(run),null)
  assert.deepEqual(deliveryLayers(run),{pr:'approved',auto:true,merged:false})
  run.result.remote_merged = true
  assert.equal(deliveryLayers(run).merged,true)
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
    {kind:'remote',name:'http://127.0.0.1:123'}, {connected:false,kind:'local'}, {mode:'other'}])
    assert.equal(localPathsAllowed(info),false)
  assert.equal(localPathsAllowed({kind:'local',connected:true}),true)
  assert.deepEqual(await runtimeInfo(),{mode:'browser'})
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
    'policy_ready','approvalPR','autoMerge','remoteMerged','noKnowledge','noGuard','sessionHint','writeRisk'])
    assert.ok(zh[key].trim() && en[key].trim() && zh[key]!==en[key])
  for(const words of [zh,en]) {
    assert.equal(words.brand,'Adaptive RSI')
    assert.doesNotMatch(Object.values(words).join(' '),/Vernier|刻度/)
  }
})
