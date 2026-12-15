<script lang="ts">
  import type { Words } from '../lib/i18n'
  import { type Gateway, type Discovery, type PickRoute, type Preset, type Workspace } from '../lib/models'
  import type { Role } from '../lib/stages'
  import EngineCards from './EngineCards.svelte'
  import RoleMatrix from './RoleMatrix.svelte'

  let { t, discovery, workspace, project, onChange, setup }: { t: Words, discovery: Discovery,
    workspace: Workspace, project: string, onChange: () => Promise<void>, setup: (gateway?:Gateway) => void } = $props()
  let dialog: HTMLDialogElement
  let shown = $state(false), busy = $state(false), scope = $state('')
  let initial = $state<Preset>(), pick = $state<PickRoute>()
  // A live SSE refresh must not silently rebase a draft on a newer revision.
  let snapshot = $state<Workspace>()
  let selected = $derived(snapshot?.projects.find(p => p.id === scope))

  export function open(preset?: Preset, role?: Role, provider?: string, model?: string) {
    if (busy) return
    snapshot = workspace
    pick = role && provider && model ? {role,provider,model} : undefined
    scope = pick ? project : ''
    initial = preset
    shown = true
    dialog.showModal()
  }
  function changeScope(next: string) {
    pick = initial = undefined
    scope = next
  }
  let generation = $state(0)
  async function rediscover() {
    await onChange()
    snapshot = workspace
    generation++
  }
  async function saved() {
    await onChange()
    dialog.close()
  }
</script>

<dialog class="quick glass" bind:this={dialog} aria-label={t.models} onclose={() => shown = false}
  oncancel={e => {if (busy) e.preventDefault()}}>
  <div class="heading">
    <h2>{t.models}</h2>
    <select disabled={busy} value={scope} aria-label={t.scope} onchange={e => changeScope(e.currentTarget.value)}>
      <option value="">{t.configScope}</option>
      {#if project}<option value={project}>{t.projectRoute} · {workspace.projects.find(p => p.id === project)?.name}</option>{/if}
    </select>
    <button class="quiet" disabled={busy} aria-label={t.close} onclick={() => dialog.close()}>×</button>
  </div>
  {#if shown && snapshot}
    <EngineCards {t} {discovery} revision={snapshot.global_config_revision} bind:busy refresh={rediscover}
      provider={item => {dialog.close(); setup(item)}}/>
    {#key scope+generation}
      {#if scope && (!selected || snapshot.selected_project !== scope)}
        <p role="alert">{t.runtimeChanged}</p>
      {:else}
        <RoleMatrix {t} {discovery} config={selected?.config || snapshot.config} project={scope}
          revision={scope ? snapshot.config_revision : snapshot.global_config_revision}
          preset={initial} {pick} bind:busy onSaved={saved}/>
      {/if}
    {/key}
  {/if}
  <button class="quiet more" disabled={busy} onclick={() => {dialog.close(); setup()}}>{t.more} ↗</button>
</dialog>
