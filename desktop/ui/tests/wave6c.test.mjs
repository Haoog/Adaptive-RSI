import test from 'node:test'
import assert from 'node:assert/strict'
import { checkUpdate, downloadUpdate, installUpdate, updateStatus, cancelUpdate, updating,
  previewDiagnostics, exportDiagnostics, saveDiagnostics, openLogs } from '../build/tests/api.js'
import { inboxNotifications, notificationPriority } from '../build/tests/notifications.js'
import { inboxTarget } from '../build/tests/workflows.js'
import { languages, updateErrorText } from '../build/tests/i18n.js'

function bridge(t, handle) {
  const calls = []
  globalThis.isTauri = true
  globalThis.window = {__TAURI_INTERNALS__:{async invoke(command,args) {
    calls.push([command,args])
    return handle(command,args)
  }}}
  t.after(() => {delete globalThis.window; delete globalThis.isTauri})
  return calls
}
const ready = {state:'ready',version:'0.6.2',authorization_revision:7,
  authorization:{policy:'automatic',scope:'minor',window:'night'}}

test('signed check and download require a separate manual install with verified, newer authorization',async t => {
  const calls = bridge(t,(command,{action,revision}) => {
    assert.equal(command,'native_update')
    switch (action) {
      case 'status': return {state:'idle'}
      case 'check': return {state:'available',version:ready.version}
      case 'download': return ready
      case 'authorize': return {...ready,authorization_revision:revision}
      case 'install': return {state:'restarting'}
      default: assert.fail(action)
    }
  })
  const update = await checkUpdate(true)
  assert.equal(update.channel,'signed')
  await assert.rejects(installUpdate(update),/update_not_downloaded/)
  const downloaded = await downloadUpdate(update)
  assert.equal(downloaded.state,'ready')
  assert.deepEqual(calls.map(([,a]) => a.action),['status','check','download'])
  assert.equal((await installUpdate(downloaded)).state,'restarting')
  assert.deepEqual(calls.slice(-2),[
    ['native_update',{action:'authorize',revision:8,policy:'automatic',versionScope:'minor',installationWindow:'night'}],
    ['native_update',{action:'install',automatic:false,installationWindow:'any',revision:8}]
  ])
})

test('drift in any approved setting, revision or package stops before replacement',async t => {
  let result
  const calls = bridge(t,() => result)
  const value = {...ready,channel:'signed'}
  for (const change of [{authorization_revision:7},{authorization_revision:9},{state:'available'},{version:'0.6.3'},
    ...[{scope:'stable'},{policy:'manual'},{window:'any'}].map(row => ({authorization:{...ready.authorization,...row}}))]) {
    result = {...ready,authorization_revision:8,...change}
    await assert.rejects(installUpdate(value),/update_(authorization|target)_changed/)
  }
  await assert.rejects(installUpdate({...value,authorization_revision:undefined}),/authorization_failed/)
  assert.ok(calls.every(([cmd,args]) => cmd === 'native_update' && args.action === 'authorize'))
})

test('in-flight transfers and drain waits resume through status and cancel without a second check',async t => {
  let status = {state:'downloading',bytes:250,total:null}
  const calls = bridge(t,() => status)
  assert.equal((await checkUpdate(true)).percent,undefined)
  status.total = 1000
  assert.equal((await updateStatus('signed')).percent,25)
  status = {state:'waiting_idle',reasons:['worker']}
  const waiting = await checkUpdate(true)
  assert.ok(updating(waiting))
  assert.deepEqual(waiting.reasons,['worker'])
  await cancelUpdate()
  assert.deepEqual(calls.map(([,a]) => a.action),['status','status','status','cancel'])
})

test('only a missing signing capability permits a separate manual macOS DMG download',async t => {
  let missing = 'updater_key_missing'
  const calls = bridge(t,(command,args) => {
    if (command === 'native_update') {
      if (missing.startsWith('Command')) throw Error(missing)
      if (args.action === 'status') return {state:'idle'}
      throw missing
    }
    if (command === 'check_desktop_update') return {version:'0.6.3',downloading:!args.force,percent:42}
    assert.equal(command,'download_desktop_update')
  })
  await assert.rejects(checkUpdate(false),/updater_key_missing/)
  assert.ok(calls.every(([cmd]) => cmd === 'native_update'))
  for (missing of ['updater_key_missing','Command native_update not found','update_unsupported_platform']) {
    const manual = await checkUpdate(true)
    assert.equal(manual.channel,'dmg')
    assert.equal(manual.state,'available')
    assert.deepEqual(calls.at(-1),['check_desktop_update',{force:true}])
    await assert.rejects(installUpdate({...manual,state:'ready'}),/update_not_downloaded/)
    assert.equal((await downloadUpdate(manual)).percent,42)
    assert.deepEqual(calls.slice(-2),[['download_desktop_update',{}],['check_desktop_update',{force:false}]])
  }
})

test('feed, network, permission and signature failures never select DMG',async t => {
  let failure = ''
  const calls = bridge(t,(_,args) => {
    if (args.action === 'status') return {state:'idle'}
    if (failure === 'update_download_or_signature_failed') return {state:'error',error_code:failure}
    throw Error(failure)
  })
  for (failure of ['update_check_failed','update_connection_failed','invalid_update_feed',
    'native_update forbidden','update_download_or_signature_failed','update_authorization_changed']) {
    await assert.rejects(checkUpdate(true),new RegExp(failure))
    await assert.rejects(downloadUpdate({channel:'signed',state:'available',version:'2.0.0'}),new RegExp(failure))
  }
  assert.ok(calls.every(([cmd]) => cmd === 'native_update'))
})

const data = {format:1,version:'0.6.0',created:123,sqlite_version:'3.42',
  included:['version','row_counts','invalid_evidence_count','sqlite_version'],
  row_counts:{projects:2,tasks:3,runs:4,cases:5},invalid_evidence_count:1}
const body = JSON.stringify(data,null,2), snapshot = 'a'.repeat(32)
function diagnostics(t, reply) {
  const reads = []
  bridge(t,(command,args) => {
    if (command === 'runtime_info') return {connection_generation:3,connected:true}
    if (command === 'open_runtime_log_directory') return reads.push('logs')
    assert.equal(command,'request')
    assert.equal(args.connectionGeneration,3)
    reads.push([args.path,args.body])
    const [status,result] = reply(args.path)
    return {status,body:JSON.stringify(result)}
  })
  return reads
}

test('diagnostics require consent, pin the reviewed snapshot and download its exact JSON under a fixed name',async t => {
  const reads = diagnostics(t,path => [200,path.startsWith('diagnostics/preview') ? {body,snapshot} : {body,filename:'other'}])
  const preview = await previewDiagnostics()
  assert.deepEqual(preview.data,data)
  await assert.rejects(exportDiagnostics(preview,false),/consent_required/)
  assert.deepEqual(reads,[['diagnostics/preview?snapshot=true',null]])
  const exported = await exportDiagnostics(preview,true)
  assert.deepEqual(reads.at(-1),['diagnostics/export',{consent:true,snapshot}])
  assert.equal(exported,body)
  let clicked = false, blob
  const link = {click(){clicked = true}}
  globalThis.document = {createElement:() => link}
  t.after(() => {delete globalThis.document})
  t.mock.method(URL,'createObjectURL',data => {blob = data; return 'blob:test'})
  t.mock.method(globalThis,'setTimeout',() => 0)
  saveDiagnostics(exported)
  assert.ok(clicked)
  assert.equal(link.download,'adaptive-rsi-diagnostics.json')
  assert.equal(blob.type,'application/json')
  assert.equal(await blob.text(),body)
  await openLogs()
  assert.equal(reads.at(-1),'logs')
})

test('expired, changed or malformed diagnostics never produce an export, legacy previews stay local',async t => {
  let response = [200,{body,snapshot}]
  const reads = diagnostics(t,() => response)
  const preview = await previewDiagnostics()
  response = [409,{error_code:'diagnostic_preview_expired'}]
  await assert.rejects(exportDiagnostics(preview,true),/diagnostic_preview_expired/)
  response = [200,{body:body+' '}]
  await assert.rejects(exportDiagnostics(preview,true),/diagnostic_preview_changed/)
  for (const invalid of [{body},{snapshot,body:'{}'},{...data,secret:'hidden'},{...data,row_counts:{}}]) {
    response = [200,invalid]
    await assert.rejects(previewDiagnostics(),/invalid_diagnostic_preview/)
  }
  response = [200,data]
  const legacy = await previewDiagnostics()
  const previous = reads.length
  assert.equal(await exportDiagnostics(legacy,true),body)
  assert.equal(reads.length,previous)
})

test('a runtime change after consent cannot send the reviewed snapshot to the next service',async t => {
  let generation = 3
  const calls = bridge(t,command => command === 'runtime_info' ?
    {connection_generation:generation,connected:true} : {status:200,body:JSON.stringify({body,snapshot})})
  const preview = await previewDiagnostics()
  generation++
  await assert.rejects(exportDiagnostics(preview,true),/runtime_changed/)
  assert.equal(calls.filter(([cmd]) => cmd === 'request').length,1)
})

const approval = {kind:'awaiting_approval',id:'task-a',title:'private draft'}
const blocked = {kind:'blocked',id:'task-b'}
const takeover = {kind:'human_takeover',id:'run-c',task:'task-c'}
const inbox = (...priorities) => ({project:'p',priorities})

test('the focused baseline stays quiet, new actions notify once and clicks resolve the real project task or takeover run',async t => {
  const calls = bridge(t,() => {})
  const notify = inboxNotifications()
  const send = (...rows) => notify('server',inbox(...rows),'Demo',true,languages.en)
  await send(blocked)
  assert.equal(calls.length,0)
  const items = [approval,blocked,takeover,{kind:'candidate',id:'unrelated'}]
  await send(...items)
  await send(...items,{...approval,updated:99})
  assert.deepEqual(calls,[
    ['notify',{project:'p',task:'task-a',title:'Adaptive RSI · Demo',body:languages.en.awaiting_approval}],
    ['notify',{project:'p',task:'task-c',title:'Adaptive RSI · Demo',body:languages.en.human_takeover}]
  ])
  const target = task => notificationPriority(inbox(...items),'p',task)
  assert.equal(inboxTarget(target('task-a')).review,true)
  assert.equal(inboxTarget(target('task-c')).run,'run-c')
  assert.equal(target('run-c'),undefined)
  assert.equal(notificationPriority(inbox(...items),'other','task-a'),undefined)
  const settlement = {...blocked,settlement_code:'settlement_unknown'}
  await send(settlement)
  assert.equal(calls.at(-1)[1].body,languages.en.settlement_unknown)
  assert.equal(notificationPriority(inbox(settlement),'p','task-b'),settlement)
})

test('background arrivals use a rolling app-wide cap with no overflow replay, including concurrent refreshes',async () => {
  let time = 0
  const sent = [], notify = inboxNotifications(async msg => {sent.push(msg)},() => time)
  const batch = Array.from({length:50},(_,i) => ({...blocked,id:String(i)}))
  const send = (rows,project='p') => notify('A',{project,priorities:rows},'Demo',false,languages.zh)
  await Promise.all([send(batch),send(batch)])
  assert.equal(sent.length,3)
  time = 59999
  await send([approval],'q')
  assert.equal(sent.length,3)
  time = 60000
  await send(batch)
  await send([approval],'q')
  assert.equal(sent.length,3)
  await send([...batch,approval])
  assert.equal(sent.length,4)
  await send([])
  await send([approval])
  assert.equal(sent.length,5)
})

test('a failed notification is retryable without duplicating successful peers or leaking across instances',async () => {
  const sent = [], notify = inboxNotifications(async msg => {
    sent.push(msg.task)
    if (sent.length === 1) throw Error('denied')
  })
  const send = instance => notify(instance,inbox(approval,blocked),'Demo',false,languages.zh)
  assert.equal(await send('A'),false)
  assert.equal(await send('A'),true)
  assert.deepEqual(sent,['task-a','task-b','task-a'])
  const instances = [], scoped = inboxNotifications(async msg => {instances.push(msg.task)})
  for (const instance of ['A','A','B']) await scoped(instance,inbox(approval),'Demo',false,languages.zh)
  assert.deepEqual(instances,['task-a','task-a'])
})

test('desktop native actions, confirmations, phases, and errors have bilingual labels',() => {
  const {zh,en} = languages
  for (const key of ['notificationError','exportDiagnostics','diagnosticsHint','diagnosticRuns','invalidEvidence',
    'diagnosticsConsent','exportJSON','previewingDiagnostics','previewError','previewExpired','previewChanged',
    'exportError','diagnosticsSaved','openLogs','logError','checkUpdate','signedUpdate','manualDMG','manualHint',
    'downloadSigned','downloadingUpdate','verifyingUpdate','signedReady','restartUpdate','drainHint','clientHint',
    'waitingUpdate','installingUpdate','restartingUpdate','releaseNotes','signatureError','authorizationError',
    'targetError','drainError','cancelError','updateCancelled','updateDiskError','updateUnsupported','updateStatusError']) {
    assert.ok(zh[key].trim() && en[key].trim() && zh[key] !== en[key],key)
    assert.doesNotMatch(en[key],/\p{Script=Han}/u)
  }
  assert.equal(zh.manualDMG,'手动 DMG 下载')
  assert.equal(en.manualDMG,'Manual DMG download')
  for (const t of [zh,en]) {
    assert.equal(updateErrorText(t,'update_wait_cancelled'),t.updateCancelled)
    assert.equal(updateErrorText(t,'update_download_or_signature_failed'),t.signatureError)
    assert.equal(updateErrorText(t,'update_drain_failed'),t.drainError)
    assert.equal(updateErrorText(t,'update_authorization_changed'),t.authorizationError)
  }
})
