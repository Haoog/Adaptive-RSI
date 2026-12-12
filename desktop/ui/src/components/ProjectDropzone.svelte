<script lang="ts">
  import { api, folder, native, watchDrop } from '../lib/api'
  import { errorText, type Words } from '../lib/i18n'

  type Check = { path: string, id?: string, existing: boolean, archived?: boolean, paused: boolean }
  let { t, onAdded, local }: { t: Words, local:boolean, onAdded: (id: string) => void } = $props()
  let path = $state(''), problem = $state('')
  let preview = $state<Check>(), busy = $state(false), dragging = $state(false)
  let ticket = 0
  function edit(value: string) {
    path = value
    ++ticket
    preview = undefined
    problem = ''
  }
  async function inspect(value: string) {
    if (busy) return
    edit(value.trim())
    if (!local && !path.startsWith('/')) { problem = t.remoteHint; return }
    const request = ticket
    try {
      const result = await api<Check>('projects/preview', { path })
      if (ticket === request) preview = result
    } catch (err) {
      if (ticket === request) problem = t.projectError + ' ' + errorText(t, err)
    }
  }
  async function register() {
    if (!preview || busy || preview.archived) return
    if (preview.existing && preview.id) return onAdded(preview.id)
    busy = true
    try {
      const project = await api<{ id: string }>('projects', { path: preview.path, enabled: false })
      onAdded(project.id)
    } catch (err) { problem = errorText(t, err) }
    finally { busy = false }
  }
  function drop(event: DragEvent) {
    event.preventDefault()
    dragging = false
    if (!local) { problem = t.remoteHint; return }
    const transfer = event.dataTransfer
    const file = transfer?.files[0] as (File & {path?: string}) | undefined
    const value = file?.path || transfer?.getData('text/uri-list') || transfer?.getData('text/plain')
    if (!value) { edit(''); problem = t.browserDrop; return }
    try {
      void inspect(value.startsWith('file://') ? decodeURIComponent(new URL(value).pathname) : value)
    } catch { edit(''); problem = t.browserDrop }
  }
  $effect(() => {
    if (!local) return
    return watchDrop(value => { if (local) void inspect(value) })
  })
</script>

<section class="dropzone instrument" class:dragging aria-label={t.newProject}
  ondragover={event => { event.preventDefault(); dragging = local }} ondragleave={() => dragging = false} ondrop={drop}>
  <svg width="56" height="44" viewBox="0 0 56 44" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
    <path d="M3 34V7Q3 4 6 4H20L25 10H48Q52 10 52 14V16M3 36L8 17H54L49 39H6Q3 39 3 34Z"/>
    <path d="M29 21V35M22 28H36" stroke="var(--orange)"/>
  </svg>
  <h2>{local ? t.drop : t.remotePath}</h2><p>{local ? t.paste : t.remoteHint}</p>
  <form onsubmit={event => { event.preventDefault(); void inspect(path) }}>
    <input aria-label={t.path} disabled={busy} placeholder="/…" value={path} oninput={e => edit(e.currentTarget.value)} />
    {#if native()}<button type="button" disabled={busy || !local} onclick={async () => {
      if (!local) return
      try { const value = await folder(); if (value && local) await inspect(value) }
      catch (e) { problem = errorText(t, e) }
    }}>{t.browse}</button>{/if}
    <button disabled={busy || !path.trim()}>{t.preview}</button>
  </form>
  {#if preview}
    <code>{preview.path}</code>
    <p>{preview.existing ? [t.duplicate, preview.archived ? t.archived : preview.paused ? t.paused : t.active].join(' · ') : t.pausedHint}</p>
    <button class="primary" disabled={busy || preview.archived} onclick={register}>{preview.existing ? t.open : t.confirm}</button>
  {:else}<small>{t.pausedHint}</small>{/if}
  {#if problem}<p role="alert">{problem}</p>{/if}
</section>
