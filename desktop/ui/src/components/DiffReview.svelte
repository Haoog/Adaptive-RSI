<script lang="ts">
  import { onMount } from 'svelte'
  import { api, openPR } from '../lib/api'
  import { errorText, type Words } from '../lib/i18n'
  import type { Run } from '../lib/tape'
  import { approval, deliveryLayers, diffFailure, downloadPatch, parseDiff, runPath, type DiffFile } from '../lib/workflows'
  let { t, id, project, paused, onClose, onChange }: {
    t: Words, id:string, project:string, paused:boolean, onClose:()=>void, onChange:()=>void
  } = $props()
  let dialog:HTMLDialogElement
  let snapshot = $state<Run>(), error = $state(''), loading = $state(false)
  let files = $state.raw<ReturnType<typeof parseDiff>>([]), selected = $state(0), limit = $state(600)
  let failure = $state<ReturnType<typeof diffFailure>>(), busy = $state(false), saved = $state(false)
  let action = $state(''), note = $state(''), cancelRevision = $state(''), affected = $state(0)
  let request = '', submitted = ''
  let file = $derived(files[selected])
  let checks = $derived(snapshot?.result.evaluation?.checks || snapshot?.result.checks || {})
  let layers = $derived(snapshot && deliveryLayers(snapshot))
  let grant = $derived(snapshot && approval(snapshot))
  let taskState = $derived(snapshot?.task_status?.state || '')
  let mutable = $derived(!!snapshot?.task_status && !snapshot.task_status.source.startsWith('system_') &&
    ['queued','planning','executing','evaluating','awaiting_approval','deferred','blocked','failed','insufficient_evidence','rejected','interrupted','expired','cancelled','obsolete'].includes(taskState))
  let retryable = $derived(['failed','blocked','waiting_budget','interrupted','cancelled','insufficient_evidence','deferred','rejected','expired','obsolete'].includes(taskState))
  const label = (key:string) => t[key as keyof Words] || key
  const pretty = (value:unknown) => JSON.stringify(value,null,2)
  let encoded = $derived(encodeURIComponent(id))
  async function load() {
    if (loading || busy) return
    loading = true
    snapshot = failure = undefined
    files = []
    action = error = ''
    saved = false
    limit = 600
    selected = 0
    try {
      const run = await api<Run>(runPath(id))
      if (run.id !== id || run.project !== project) throw Error('runtime_changed')
      snapshot = run
      const [index, patch] = await Promise.all([
        api<DiffFile[]>('diff-files?id='+encoded).catch(e => {
          if (e.status === 404) return []
          throw e
        }),
        api<string>('patch?id='+encoded)
      ])
      files = parseDiff(patch,index)
      if (!files.length) failure = 'missingArtifact'
    } catch (e) { failure = diffFailure(e) }
    finally { loading = false }
  }
  onMount(() => { dialog.showModal(); void load() })

  async function prepare(next:string) {
    if (busy || !snapshot) return
    error = action = ''
    if (next === 'cancel') {
      busy = true
      try {
        const plan = await api<{revision:string,affected:unknown[]}>('task-cancel-preview?project='+
          encodeURIComponent(project)+'&id='+encodeURIComponent(snapshot.task))
        cancelRevision = plan.revision
        affected = plan.affected.length
      } catch (e) { error = errorText(t,e); return }
      finally { busy = false }
    }
    action = next
  }
  async function write() {
    const run = snapshot
    if (!run || busy || !action || saved) return
    busy = true
    error = ''
    const task = run.task
    try {
      if (action === 'deliver') {
        if (!grant) throw Error(t.reviewAgain)
        await api('deliver',grant)
      } else {
        // Task operations act on the latest attempt. A historical run must
        // never silently cancel or revise a newer attempt.
        const latest = await api<{runs:{id:string}[]}>('task-runs?limit=1&project='+encodeURIComponent(project)+'&task='+encodeURIComponent(task))
        const current = await api<Run>(runPath(id))
        if (latest.runs[0]?.id !== id || current.task_status?.state !== taskState ||
            current.delivery_record?.revision !== run.delivery_record?.revision) throw Error(t.reviewAgain)
        if (action === 'revise') {
          if (submitted !== note) { submitted = note; request = crypto.randomUUID() }
          await api('task/revise',{task,supplement:note,request_id:request})
        } else if (action === 'retry') await api('retry',{task})
        else if (action === 'cancel') await api('cancel',{task,cascade:false,revision:cancelRevision})
      }
      action = ''
      saved = true
      onChange()
      await refreshReceipt()
    } catch (e) { error = errorText(t,e); action = '' }
    finally { busy = false }
  }
  async function refreshReceipt() {
    const updated = await api<Run>(runPath(id))
    if (updated.project === project && updated.id === id) snapshot = updated
  }
  async function download() {
    busy = true
    try { await downloadPatch(id) }
    catch(e) {error = t[diffFailure(e)]}
    finally {busy = false}
  }
</script>

<dialog class="diff-review" bind:this={dialog} aria-label={t.diffReview} onclose={onClose}
  oncancel={e => {if (busy) e.preventDefault()}}>
  <div class="heading">
    <h2>{t.diffReview}　<code>{id}</code></h2>
    <div class="toolbar">
      <button disabled={loading || busy} onclick={load}>↻ {t.refreshChecks}</button>
      <button disabled={busy || loading} onclick={download}>{t.download} .patch</button>
      <button disabled={busy} aria-label={t.close} onclick={() => dialog.close()}>×</button>
    </div>
  </div>
  {#if loading}<p>{t.loading}</p>{/if}
  {#if failure}<p role="alert">{t[failure]} <button disabled={busy} onclick={load}>{t.retry}</button></p>{/if}
  {#if file}
    <div class="diff-grid">
      <div class="file-tree">
        <b>{t.files} · {files.length}</b>
        {#each files as entry,i}
          {@const directory = entry.path.split('/').slice(0,-1).join('/')}
          {#if directory && directory !== files[i-1]?.path.split('/').slice(0,-1).join('/')}<small>{directory}/</small>{/if}
          <button aria-pressed={selected === i} title={entry.path} onclick={() => {selected = i; limit = 600}}>
            {entry.path.split('/').at(-1)}
            <small>{label(entry.state)}　<span class="verified">+{entry.additions}</span> / <span class="warning">−{entry.deletions}</span></small>
          </button>
        {/each}
      </div>
      {#key selected}
        <div class="patch">
          <b>{file.path}</b>
          {#each file.rows.slice(0,limit) as row}
            <div class={'diff-row '+row.kind}><span>{row.left}</span><span>{row.right}</span><code>{row.text}</code></div>
          {/each}
          {#if file.rows.length > limit}<button onclick={() => limit += 600}>{t.loadMore}</button>{/if}
        </div>
      {/key}
    </div>
  {/if}
  {#if snapshot && layers}
    <div class="comparison">
      {#each ['baseline','candidate'] as side}
        <section>
          <h3>{label(side)} · {t.checks}</h3>
          {#each Object.entries(checks).filter(([key,rows]) => key.split('_').includes(side) && Array.isArray(rows)) as [name,rows]}
            <small>{name}</small>
            {#each rows as row}
              <details><summary class:warning={row.passed === false}>{row.passed == null ? t.notMeasured : row.passed ? t.pass : t.fail}
                · {row.name || row.argv?.join(' ') || '—'}</summary><pre>{pretty(row)}</pre></details>
            {:else}<small>{t.notMeasured}</small>{/each}
          {:else}<small>{t.notMeasured}</small>{/each}
        </section>
      {/each}
    </div>
    {#if snapshot.result.failure}
      <h3>{t.reason}</h3><pre class="warning">{typeof snapshot.result.failure === 'string' ? snapshot.result.failure : pretty(snapshot.result.failure)}</pre>
    {:else if snapshot.result.reason}
      {@const ok = ['awaiting_approval', 'delivered', 'merged', 'in_review', 'completed'].includes(snapshot.state)}
      <h3>{ok ? t.evalResult : t.reason}</h3><pre class:warning={!ok} class:verified={ok}>{typeof snapshot.result.reason === 'string' ? snapshot.result.reason : pretty(snapshot.result.reason)}</pre>
    {/if}
    {#each snapshot.result.evaluation?.failures || snapshot.result.failures || [] as fault}
      <details><summary class="warning">{fault.failure_kind} · {fault.summary} · {fault.fingerprint}</summary>
        <pre>{pretty(fault)}</pre></details>
    {/each}
    <h3>{t.findings}</h3>
    {#each snapshot.result.review?.findings ?? [] as finding}
      <p><b>{finding.severity} · {finding.path}:{finding.line}　{finding.title}</b>　{finding.reason} {finding.suggestion || ''}</p>
    {:else}<small>{snapshot.result.review ? t.noFindings : t.notMeasured}</small>{/each}
    <div class="delivery-layers">
      <div><small>01　{t.approvalPR}</small>
        {#if /^https:\/\/github\.com\//.test(layers.pr)}
          <button onclick={() => Promise.resolve(openPR(layers!.pr)).catch(e => error = errorText(t,e))}>{t.openPR} ↗</button>
        {:else}{label(layers.pr)}{/if}
      </div>
      <div><small>02　{t.autoMerge}</small>{layers.auto == null ? t.notMeasured : layers.auto ? t.authorized : t.unauthorized}</div>
      <div><small>03　{t.remoteMerged}</small>{layers.merged ? t.merged : t.unconfirmed}</div>
    </div>
    <small>{t.revision}　<code>{snapshot.delivery_record?.revision || '—'}</code></small>
    {#if paused}<p>{t.pausedDelivery}</p>{/if}
    {#if saved}<p class="verified" role="status">✓ {t.actionSaved}</p>
    {:else}
      <div class="toolbar">
        <button class="primary" disabled={!grant || busy || loading} onclick={() => prepare('deliver')}>{t.approvalPR}</button>
        <button disabled={!mutable || busy} onclick={() => prepare('revise')}>{t.revise}</button>
        <button disabled={!retryable || busy} onclick={() => prepare('retry')}>{t.retry}</button>
        <button disabled={busy || !['queued','planning','executing','evaluating','blocked','waiting_budget','deferred','insufficient_evidence','failed','interrupted','awaiting_approval'].includes(taskState)}
          onclick={() => prepare('cancel')}>{t.cancelTask}</button>
      </div>
      {#if action}
        <div class="review-box">
          {#if action === 'revise'}<textarea bind:value={note} rows="3" maxlength="10000" placeholder={t.supplement} aria-label={t.supplement}></textarea>
          {:else if action === 'cancel'}<p>{t.cancelHint} · {affected}</p>
          {:else if action === 'deliver'}<p>{t.approvalHint} · {grant?.revision}</p>
          {:else}<p>{t.retry} · {snapshot.task}</p>{/if}
          <div class="toolbar">
            <button disabled={busy} onclick={() => action = ''}>{t.cancel}</button>
            <button class="primary" disabled={busy || action === 'revise' && !note.trim()} onclick={write}>{t.confirmAction}</button>
          </div>
        </div>
      {/if}
    {/if}
  {/if}
  {#if error}<p role="alert">{error}</p>{/if}
</dialog>
