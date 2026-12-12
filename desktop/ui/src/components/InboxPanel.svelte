<script lang="ts">
  import { api, consolePath } from '../lib/api'
  import { errorText, type Words } from '../lib/i18n'
  import type { Project } from '../lib/models'
  import type { Priority } from '../lib/stages'
  let {t, project, items, count, onChange, onPick}: {t: Words, project: Project, items?: Priority[], count?: number,
    onChange: () => void, onPick: (item: Priority) => void} = $props()
  let dialog: HTMLDialogElement, field: HTMLTextAreaElement
  let busy = $state(false), message = $state(''), error = $state(''), text = $state('')
  let pending = $state<boolean>(), submitted = '', receipt = ''
  export function open(mode = '') {
    message = error = ''
    pending = mode === 'pause' ? !project.paused : undefined
    dialog.showModal()
    if (mode === 'goal') field.focus()
  }
  async function write(pause?: boolean) {
    if (busy) return
    busy = true
    error = message = ''
    try {
      if (pause != null) {
        await api('pause', {project: project.id, paused: pause})
        pending = undefined
        message = pause ? t.paused : t.active
      } else {
        if (!text.trim()) return
        if (submitted !== text) { submitted = text; receipt = crypto.randomUUID() }
        await api('goal', {project: project.id, text, request_id: receipt})
        submitted = text = ''
        message = t.goalSaved
      }
      onChange()
    } catch (e) { error = errorText(t,e) }
    finally { busy = false }
  }
</script>
<dialog class="drawer" bind:this={dialog} aria-label={t.inbox}>
  <div class="heading"><h2>{t.inbox}</h2><button class="quiet" aria-label={t.close} onclick={() => dialog.close()}>×</button></div>
  <p>{project.name}</p>
  <form onsubmit={e => {e.preventDefault(); void write()}}>
    <textarea bind:this={field} required maxlength="30000" rows="3" disabled={busy} bind:value={text}
      aria-label={t.newGoal} placeholder={t.goalText}></textarea>
    <div class="actions">
      <button type="button" disabled={busy} onclick={() => pending = !project.paused}>{project.paused ? t.resume : t.pause}</button>
      <button class="primary" disabled={busy || !text.trim()}>{t.newGoal}</button>
    </div>
  </form>
  {#if pending != null}
    <div class="review-box"><p>{pending ? t.pauseHint : t.resumeHint}</p>
      <div class="actions"><button disabled={busy} onclick={() => pending = undefined}>{t.cancel}</button>
        <button disabled={busy || pending === !!project.paused} onclick={() => write(pending)}>{pending ? t.pause : t.resume}</button></div>
    </div>
  {/if}
  {#if error}<p role="alert">{error}</p>{/if}
  {#if message}<p class="verified" role="status">{message}</p>{/if}
  <h3>{t.inbox}　{items?.length ?? '—'} / {count ?? '—'}</h3>
  {#if !items}<p>{t.notMeasured}</p>
  {:else}
    {#each items as item}
      <button class="queue-row" onclick={() => { dialog.close(); onPick(item) }}>
        <small>{t[item.kind]}</small>{item.title || item.id}
      </button>
    {:else}<p>{t.clearInbox}</p>{/each}
  {/if}
  <a class="console" href={consolePath()}>{t.console} ↗</a>
</dialog>
