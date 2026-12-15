<script lang="ts">
  import SettlementReview from './SettlementReview.svelte'
  import { onMount } from 'svelte'
  import { api, openPR, RequestError } from '../lib/api'
  import { errorText, type Words } from '../lib/i18n'
  import type { Run } from '../lib/tape'
  import { approval, artifactPath, sensitiveReview, verifyPatch, deliveryLayers, diffFailure, downloadPatch, parseDiff, runPath, type DiffFile } from '../lib/workflows'
  import { taskWrites, versioned, type Features } from '../lib/workflows'
  let { t, id, project, paused, features, onClose, onChange }: {
    t: Words, id:string, project:string, paused:boolean, features:Features, onClose:()=>void, onChange:()=>void
  } = $props()
  let dialog:HTMLDialogElement
  let snapshot = $state<Run>(), error = $state(''), loading = $state(false)
  let files = $state.raw<ReturnType<typeof parseDiff>>([]), selected = $state(0), limit = $state(600)
  let failure = $state<ReturnType<typeof diffFailure>>(), busy = $state(false), saved = $state(false)
  let action = $state(''), note = $state(''), cancelRevision = $state(''), affected = $state(0)
  const writeBody = taskWrites()
  let writable = $derived(features.revisions && !!snapshot && versioned(snapshot) && snapshot.expected_run_id === id)
  let file = $derived(files[selected])
  let checks = $derived(snapshot?.candidate_review?.evaluation?.checks || snapshot?.result.evaluation?.checks || snapshot?.result.checks || {})
  let layers = $derived(snapshot && deliveryLayers(snapshot))
  let reason = $state(''), reviewedRevision = $state(''), patchVerified = $state(false)
  let candidate = $derived(snapshot?.candidate_review)
  let sensitive = $derived(candidate?.kind === 'static_review' || !!snapshot?.result.candidate_static_review)
  let gate = $derived({snapshotReady: snapshot?.id === id && snapshot?.project === project && !saved,
    loading, failure, busy, patchVerified, reviewedRevision})
  let grant = $derived(features.reviews && snapshot ? approval(snapshot, gate) : null)
  let review = $derived(features.reviews && writable && snapshot ? sensitiveReview(snapshot, gate, reason) : null)
  let taskState = $derived(snapshot?.task_status?.state || '')
  let mutable = $derived(!!snapshot?.task_status && !snapshot.task_status.source.startsWith('system_') &&
    ['queued','planning','executing','evaluating','awaiting_approval','deferred','blocked','failed','insufficient_evidence','rejected','interrupted','expired','cancelled','obsolete'].includes(taskState))
  let retryable = $derived(['failed','blocked','waiting_budget','interrupted','cancelled','insufficient_evidence','deferred','rejected','expired','obsolete'].includes(taskState))
  const label = (key:string) => t[key as keyof Words] || key
  const pretty = (value:unknown) => JSON.stringify(value,null,2)
  async function load() {
    if (loading || busy) return
    loading = true
    snapshot = failure = undefined
    files = []
    action = error = reason = reviewedRevision = ''
    patchVerified = false
    saved = false
    limit = 600
    selected = 0
    try {
      const run = await api<Run>(runPath(id))
      if (run.id !== id || run.project !== project) throw Error('runtime_changed')
      snapshot = run
      if (!features.reviews || run.settlement || (!run.candidate_review?.patch_hash && ['failed','interrupted'].includes(run.state))) return
      const current = run.candidate_review
      if (!current?.revision || current.run_id !== id) throw Error('patch_changed')
      const [index, patch] = await Promise.all([
        api<DiffFile[]>(artifactPath('diff-files',id,current.revision)),
        api<string>(artifactPath('patch',id,current.revision))
      ])
      if (!patch.trim()) { failure = 'missingArtifact'; return }
      if (current.patch_hash && (!index.length || !await verifyPatch(patch,current.patch_hash))) {
        failure = 'evidenceMismatch'
        return
      }
      files = parseDiff(patch,index)
      if (current.patch_hash && files.length !== index.length) { invalidate(Error('candidate_evidence_mismatch')); return }
      if (current.patch_hash && files.length) {
        reviewedRevision = current.revision
        patchVerified = true
      }
    } catch (e) { failure = diffFailure(e) }
    finally { loading = false }
  }
  onMount(() => { dialog.showModal(); void load() })

  async function prepare(next:string) {
    if (busy || loading || !snapshot || (next === 'deliver' && !grant)) return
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
    const authorization = grant, reviewed = review
    if (!run || busy || loading || !action || saved || run.settlement || (action.startsWith('retry') && sensitive)) return
    if ((action === 'deliver' && !authorization) || (action === 'static_review' && !reviewed) ||
        (action === 'retryOnce' && !features.single) || (!['deliver','cancel'].includes(action) && !writable)) return
    busy = true
    error = ''
    const task = run.task
    try {
      if (action === 'deliver') {
        await api('deliver',authorization!)
      } else if (action === 'static_review') {
        await api('retry?revision='+encodeURIComponent(reviewedRevision), writeBody(task,run,reviewed!))
      } else if (action === 'revise') {
        await api('task/revise',writeBody(task,run,{supplement:note}))
      } else if (action === 'retry' || action === 'retryOnce') {
        await api('retry',writeBody(task,run,action === 'retryOnce' ? {run_once:true} : {}))
      } else if (action === 'cancel') {
        const latest = await api<{runs:{id:string}[]}>('task-runs?limit=1&project='+encodeURIComponent(project)+'&task='+encodeURIComponent(task))
        const current = await api<Run>(runPath(id))
        if (latest.runs[0]?.id !== id || current.task_status?.state !== taskState ||
            current.candidate_review?.revision !== run.candidate_review?.revision) throw Error(t.reviewAgain)
        await api('cancel',{task,cascade:false,revision:cancelRevision})
      }
      action = ''
      saved = true
      onChange()
      await refreshReceipt()
    } catch (e) {
      if (e instanceof RequestError && e.message === 'task_revision_conflict') error = errorText(t,e)
      else if ((action === 'deliver' || action === 'static_review') && e instanceof RequestError &&
          [404,409,413,428].includes(e.status)) invalidate(e)
      else error = errorText(t,e)
      action = ''
    }
    finally { busy = false }
  }
  function invalidate(e:unknown) {
    failure = diffFailure(e)
    patchVerified = false
    reviewedRevision = ''
    files = []
    action = ''
  }
  async function refreshReceipt() {
    const updated = await api<Run>(runPath(id))
    if (updated.project !== project || updated.id !== id ||
        updated.candidate_review?.revision !== candidate?.revision) invalidate(Error('patch_changed'))
    else snapshot = updated
  }
  async function download() {
    busy = true
    try { await downloadPatch(id,candidate?.revision || '') }
    catch(e) {invalidate(e)}
    finally {busy = false}
  }
</script>

<dialog class="diff-review" bind:this={dialog} aria-label={t.diffReview} onclose={onClose}
  oncancel={e => {if (busy) e.preventDefault()}}>
  <div class="heading">
    <h2>{t.diffReview}　<code>{id}</code></h2>
    <div class="toolbar">
      <button disabled={loading || busy} onclick={load}>↻ {t.refreshChecks}</button>
      <button disabled={!features.reviews || busy || loading || !candidate?.revision} onclick={download}>{t.download} .patch</button>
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
  {#if snapshot?.settlement}
    {#if !features.settlement}<p>{t.writeUnavailable}</p>
    {:else if snapshot.settlement.run === id}
      <SettlementReview {t} task={snapshot.task} receipt={snapshot.settlement} bind:busy
        allowOnce={features.single && paused && !!snapshot.task_status && !snapshot.task_status.source.startsWith('system_') && taskState !== 'cancelled'}
        onSaved={() => {dialog.close(); onChange()}}/>
    {:else}<p class="warning">{t.reviewAgain}</p>{/if}
  {:else if snapshot && layers}
    {#if candidate?.kind === 'replay'}
      <div class="review-box">
        <small>{t.baseline}　<code>{candidate.base}</code></small>
        <small>{t.patchHash}　<code>{candidate.patch_hash}</code></small>
        <small>{t.replayCommit}　<code>{candidate.commit}</code></small>
        {#if snapshot.delivery_record?.can_approve}<p>{t.replayPending}</p>{/if}
      </div>
    {/if}
    {#if sensitive}
      <div class="review-box">
        <h3>{t.sensitivePaths}</h3>
        <ul>{#each candidate?.paths || [] as path}<li><code>{path}</code></li>{/each}</ul>
        <small>{t.patchHash}　<code>{candidate?.patch_hash}</code></small>
        <p>{t.sensitiveHint}</p>
        {#if features.reviews && writable && candidate?.can_review && !saved}
          <textarea bind:value={reason} rows="3" maxlength="2000" placeholder={t.reviewReason}
            aria-label={t.reviewReason} disabled={busy || loading}></textarea>
          <button class="primary" disabled={!review} onclick={() => { action = 'static_review'; void write() }}>{t.reviewChecks}</button>
        {/if}
      </div>
    {/if}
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
    <div class="review-box">
      <small>{t.revision}　<code>{candidate?.revision || '—'}</code></small>
      {#if candidate?.kind === 'original' && candidate.patch_hash}
        <small>{t.patchHash}　<code>{candidate.patch_hash}</code></small>
      {/if}
    </div>
    {#if paused}<p>{t.pausedDelivery}</p>{/if}
    {#if saved}<p class="verified" role="status">✓ {t.actionSaved}</p>
    {:else}
      {#if !features.reviews || !writable}<p>{t.writeUnavailable}</p>{/if}
      <div class="toolbar">
        {#if features.reviews && !sensitive}<button class="primary" disabled={!grant} onclick={() => prepare('deliver')}>{t.approvalPR}</button>{/if}
        <button disabled={!writable || !mutable || busy} onclick={() => prepare('revise')}>{t.revise}</button>
        {#if features.single && writable && paused && retryable && !sensitive && !snapshot.task_status?.source.startsWith('system_')}
          <button disabled={busy || loading} onclick={() => prepare('retryOnce')}>{t.retryOnce}</button>
        {/if}
        {#if !sensitive}<button disabled={!writable || !retryable || busy || loading} onclick={() => prepare('retry')}>{t.retry}</button>{/if}
        <button disabled={busy || !['queued','planning','executing','evaluating','blocked','waiting_budget','deferred','insufficient_evidence','failed','interrupted','awaiting_approval'].includes(taskState)}
          onclick={() => prepare('cancel')}>{t.cancelTask}</button>
      </div>
      {#if action && action !== 'static_review'}
        <div class="review-box">
          {#if action === 'revise'}<textarea bind:value={note} rows="3" maxlength="10000" placeholder={t.supplement} aria-label={t.supplement}></textarea>
          {:else if action === 'cancel'}<p>{t.cancelHint} · {affected}</p>
          {:else if action === 'deliver'}<p>{t.approvalHint} · {grant?.revision}</p>
          {:else}<p>{action === 'retryOnce' ? t.retryOnce : t.retry} · {snapshot.task}</p>{/if}
          <div class="toolbar">
            <button disabled={busy} onclick={() => action = ''}>{t.cancel}</button>
            <button class="primary" disabled={busy || loading || action === 'deliver' && !grant || action === 'revise' && !note.trim()} onclick={write}>{t.confirmAction}</button>
          </div>
        </div>
      {/if}
    {/if}
  {/if}
  {#if error}<p role="alert">{error}</p>{/if}
</dialog>
