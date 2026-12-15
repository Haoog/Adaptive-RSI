<script lang="ts">
  import { goalBody, type Features } from '../lib/workflows'
  import { api, consolePath } from '../lib/api'
  import { errorText, type Words } from '../lib/i18n'
  import type { Project } from '../lib/models'
  import type { Priority } from '../lib/stages'
  let {t, features, project, items, count, onChange, onPick, onGoal}: {t: Words, features:Features, project: Project, items?: Priority[], count?: number,
    onChange: () => void, onGoal:(task:string)=>void, onPick: (item: Priority) => void} = $props()
  let dialog: HTMLDialogElement, field: HTMLTextAreaElement
  let busy = $state(false), message = $state(''), error = $state(''), text = $state('')
  let pending = $state<boolean>(), submitted = '', receipt = ''
  let once = $state(true), offset = $state(25), extras = $state<Priority[]>([]), loading = $state(false)
  let rows = $derived.by(() => {
    const entries = new Map<string, Priority>()
    for (const item of [...(items || []),...extras]) {
      const key = item.kind+':'+item.id
      if (!entries.has(key)) entries.set(key,item)
    }
    return Array.from(entries.values())
  })
  let generation = 0
  export function open(mode = '') {
    message = error = ''
    if (!text) once = true
    extras = []
    offset = 25
    generation++
    loading = false
    pending = mode === 'pause' ? !project.paused : undefined
    dialog.showModal()
    if (mode === 'goal') field.focus()
  }
  async function more() {
    const ticket = generation
    loading = true
    try {
      const page = await api<{priorities:Priority[]}>('observatory/inbox?project='+encodeURIComponent(project.id)+'&offset='+offset)
      if (generation !== ticket) return
      extras = [...extras,...page.priorities]
      offset += 25
      if (!page.priorities.length) { onChange(); open() }
    } catch (e) { if (generation === ticket) error = errorText(t,e) }
    finally { if (generation === ticket) loading = false }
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
        const mode = features.single ? once : undefined
        const signature = JSON.stringify([text,mode])
        if (submitted !== signature) { submitted = signature; receipt = crypto.randomUUID() }
        const result = await api<{id:string}>('goal',goalBody(project.id,text,receipt,mode))
        dialog.close()
        onGoal(result.id)
        submitted = text = ''
        once = true
        message = t.goalSaved
      }
      onChange()
    } catch (e) { error = errorText(t,e) }
    finally { busy = false }
  }
</script>
<dialog class="drawer" bind:this={dialog} aria-label={t.inbox} oncancel={e => {if (busy) e.preventDefault()}}>
  <div class="heading"><h2>{t.inbox}</h2><button class="quiet" aria-label={t.close} disabled={busy} onclick={() => dialog.close()}>×</button></div>
  <p>{project.name}</p>
  <form onsubmit={e => {e.preventDefault(); void write()}}>
    <textarea bind:this={field} required maxlength="30000" rows="3" disabled={busy} bind:value={text}
      aria-label={t.newGoal} placeholder={t.goalText}></textarea>
    {#if features.single}
    <fieldset disabled={busy} class="mode">
      <legend>{t.mode}</legend>
      <label><input type="radio" name="mode" bind:group={once} value={true}/>{t.once}</label>
      <label><input type="radio" name="mode" bind:group={once} value={false}/>{t.continuous}</label>
      <small>{once ? t.onceHint : t.continuousHint}</small>
    </fieldset>
    {:else}<p>{t.queueOnly}</p>{/if}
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
  <h3>{t.inbox}　{rows.length} / {count ?? '—'}</h3>
  {#if !items}<p>{t.notMeasured}</p>
  {:else}
    {#each rows as item}
      <button class="queue-row" disabled={busy} onclick={() => { dialog.close(); onPick(item) }}>
        <small>{t[item.settlement_code || item.kind]}</small>{item.title || item.id}
      </button>
    {:else}<p>{t.clearInbox}</p>{/each}
    {#if rows.length < (count ?? 0)}<button disabled={loading} onclick={more}>{t.loadMore}</button>{/if}
  {/if}
  <a class="console" href={consolePath()}>{t.console} ↗</a>
</dialog>
