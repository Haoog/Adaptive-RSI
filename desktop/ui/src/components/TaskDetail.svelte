<script lang="ts">
  import SettlementReview from './SettlementReview.svelte'
  import type {Settlement} from '../lib/tape'
  import {api} from '../lib/api'
  import {errorText, type Words} from '../lib/i18n'
  let {t,id,project,onChange,onClose}: {t:Words,id:string,project:string,onChange:()=>void,onClose:()=>void} = $props()
  let task = $state<{state:string,title:string,source:string,body:string,project_paused:boolean,settlement?:Settlement}>(), reasons = $state<string[]>([])
  let error = $state(''), busy = $state(false), note = $state(''), cancel = $state('')
  let dialog:HTMLDialogElement
  let request = '', previous = ''
  $effect(() => {
    const query = '?'+new URLSearchParams({project,id})
    dialog.showModal()
    let stale = false
    type Blockers = {nodes:{id:string,reasons:{code:string}[]}[],shared_reasons:{code:string}[]}
    Promise.all([api<NonNullable<typeof task>>('task'+query),api<Blockers>('task-blockers'+query)])
      .then(([row,b]) => {
        if (stale) return
        task = row
        reasons = [...(b.nodes.find(n => n.id === id)?.reasons || []),...b.shared_reasons].map(r => r.code)
      }).catch(e => { if (!stale) error = errorText(t,e) })
    return () => {stale = true}
  })
  async function apply(action:string, once=false) {
    if (busy) return
    busy = true
    error = ''
    try {
      if (action === 'cancel' && !cancel) {
        const plan = await api<{revision:string}>('task-cancel-preview?'+new URLSearchParams({project,id}))
        cancel = plan.revision
        return
      }
      if (action === 'task/revise' && previous !== note) {previous = note; request = crypto.randomUUID()}
      await api(action,action === 'task/revise' ? {task:id,supplement:note,request_id:request} :
        action === 'cancel' ? {task:id,revision:cancel,cascade:false} : {task:id,...(once ? {run_once:true} : {})})
      dialog.close()
      onChange()
    } catch(e) { error = errorText(t,e); cancel = '' }
    finally {busy = false}
  }
</script>
<dialog bind:this={dialog} onclose={onClose} oncancel={e => { if (busy) e.preventDefault() }} aria-label={t.queue}>
  <div class="heading"><h2>{task?.title || id}</h2><button aria-label={t.close} disabled={busy} onclick={() => dialog.close()}>×</button></div>
  {#if task}
    <p>{t[task.state as keyof Words] || task.state} · {reasons.map(r => t[r as keyof Words] || r).join(' · ')}</p>
    <pre>{task.body}</pre>
    {#if task.settlement}
      <SettlementReview {t} task={id} receipt={task.settlement} bind:busy
        allowOnce={task.project_paused && !task.source.startsWith('system_') && task.state !== 'cancelled'}
        onSaved={() => {dialog.close(); onChange()}}/>
    {:else}
      {#if !task.source.startsWith('system_')}
        <textarea rows="3" placeholder={t.supplement} aria-label={t.supplement} maxlength="10000" bind:value={note}></textarea>
        <button disabled={busy || !note.trim()} onclick={() => apply('task/revise')}>{t.revise}</button>
      {/if}
      {#if task.project_paused && !task.source.startsWith('system_') && ['queued','blocked','failed','deferred','waiting_budget','interrupted','insufficient_evidence'].includes(task.state)}
        <button class="primary" disabled={busy} onclick={() => apply('retry',true)}>{t.retryOnce}</button>
      {/if}
      {#if ['blocked','failed','deferred','waiting_budget','interrupted','insufficient_evidence'].includes(task.state)}
        <button disabled={busy} onclick={() => apply('retry')}>{t.retry}</button>
      {/if}
    {/if}
    {#if cancel}<p>{t.cancelHint}</p>{/if}
    <button disabled={busy} onclick={() => apply('cancel')}>{cancel ? t.confirmAction : t.cancelTask}</button>
  {/if}
  {#if error}<p role="alert">{error}</p>{/if}
</dialog>
