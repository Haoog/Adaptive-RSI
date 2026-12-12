<script lang="ts">
  import { api } from '../lib/api'
  import { errorText, type Words } from '../lib/i18n'
  import { readOnlyEngine, choices, presets, roles, selection, savePayload, type Discovery, type Preset, type Preview, type Workspace, type Source } from '../lib/models'
  import { roleKeys, locked, type Role } from '../lib/stages'
  let { t, discovery, workspace, project, onChange, setup }: { t: Words, discovery: Discovery,
    workspace: Workspace, project: string, onChange: () => Promise<void>, setup: () => void } = $props()
  let dialog: HTMLDialogElement
  let shown = $state(false), level = $state<Preset>('balanced'), engine = $state(''), model = $state('')
  let role = $state<Role|'all'>('all'), preview = $state<Pick<Preview, 'values'|'revision'>>(), busy = $state(false), error = $state('')
  let sources = $state<Source[]>([])
  let source = $derived(sources.find(s => s.id === engine))
  let current = $derived(selection(source, model))
  let target = $derived(role === 'all' ? '' : project)
  let blocked = $derived(source && locked(source, role === 'all' ? 'implementation' : role))
  export function open(preset: Preset = 'balanced', selectedRole?: Role, provider?: string, id?: string) {
    if (busy) return
    sources = choices(discovery, selectedRole ? workspace.projects.find(p => p.id === project)?.config || workspace.config
      : workspace.config).filter(s => s.execution_ready)
    level = preset
    role = selectedRole || 'all'
    const route = workspace.config.models.implementation
    const first = sources.find(s => s.provider === (provider || route.provider)) || (provider ? undefined : sources[0])
    if (readOnlyEngine(first) && project && role === 'all') role = 'planning'
    engine = first?.id || ''
    model = id || (first?.provider === route.provider ? route.model : first?.models[0] || '')
    shown = true
    dialog.showModal()
  }
  $effect(() => {
    const choice = current, preset = level, scope = target, key = role
    preview = undefined
    error = ''
    if (!shown || !choice || blocked || (key !== 'all' && !scope)) return
    let stale = false
    const timer = setTimeout(async () => {
      try {
        // Read-only backends cannot preview a preset that also assigns implementation.
        // Single-role edits keep the other four routes read from the same revision.
        if (key !== 'all') {
          const state = await api<Workspace>('state?sections=core&project=' + encodeURIComponent(scope))
          const config = state.projects.find(p => p.id === scope)?.config
          if (!config || state.selected_project !== scope) throw Error('runtime_changed')
          if (stale) return
          const proposal = ['claude_code', 'pi'].includes(choice.provider) ? undefined
            : await api<Preview>('models/preset/preview', {project:scope, selection:choice, preset})
          if (proposal?.values.providers) throw Error(t.registerFirst)
          if (proposal && proposal.revision !== state.config_revision) throw Error('config_revision_conflict')
          const next = proposal?.values.models[key] || {...choice, effort:'default'}
          if (!stale) preview = {revision:state.config_revision, values:{models:{...config.models,
            [key]:{...next,fallback:config.models[key].fallback}}}}
        } else {
          const result = await api<Preview>('models/preset/preview', {selection:choice, preset})
          if (!stale) preview = result
        }
      } catch (e) { if (!stale) error = errorText(t,e) }
    }, 90)
    return () => { stale = true; clearTimeout(timer) }
  })
  async function apply() {
    if (!preview || busy) return
    busy = true
    try {
      if (role === 'all') await api('config', savePayload(preview))
      else await api('model-center/routes', {project, models:preview.values.models, revision:preview.revision})
      await onChange()
      dialog.close()
    } catch (e) { error = errorText(t,e) }
    finally { busy = false }
  }
</script>
<dialog bind:this={dialog} aria-label={t.models} onclose={() => shown = false}>
  <div class="heading"><h2>{t.models}</h2><button class="quiet" aria-label={t.close} onclick={() => dialog.close()}>×</button></div>
  <label>{t.engine}<select disabled={busy} value={engine} onchange={e => {
    engine = e.currentTarget.value
    model = sources.find(s => s.id === engine)?.models[0] || ''
    if (readOnlyEngine(sources.find(s => s.id === engine)) && project && (role === 'all' || role === 'implementation')) role = 'planning'
  }}>{#each sources as item}<option value={item.id}>{item.label}</option>{/each}</select></label>
  {#if !source}<small>{t.emptyHint}</small>{/if}
  {#if source?.provider === 'claude_code' || source?.provider === 'pi'}
    <p>{#if readOnlyEngine(source)}{t.readOnly} · {/if}{source.provider === 'pi' ? t.piCredential : t.oauth}</p>
  {/if}
  <label>{t.model}<input disabled={busy} list="model-ids" bind:value={model} maxlength="256" placeholder={t.manual}/></label>
  <datalist id="model-ids">{#each source?.models || [] as id}<option value={id}></option>{/each}</datalist>
  <label>{t.scope}<select disabled={busy} bind:value={role}>
    <option value="all">{t.configScope}</option>
    {#if project}{#each roleKeys as key,i}<option value={key}>{t[roles[i]]} · {t.roleOnly}</option>{/each}{/if}
  </select></label>
  {#if !readOnlyEngine(source)}
    <div class="segmented">{#each presets as p}
      <button aria-pressed={p === level} disabled={busy} onclick={() => level = p}>{t[p]}</button>
    {/each}</div>
  {/if}
  {#if role === 'all'}<p>{t.presetScope}</p>{/if}
  {#if blocked}<p class="warning">{t[blocked]}</p>
  {:else if preview}
    {#each roleKeys as key,i}
      {#if role === 'all' || key === role}
        {@const next = preview.values.models[key]}
        <div class="heading route-preview"><small>{t[roles[i]]}</small><code>{next.model} · {next.effort}</code></div>
        {#if next.fallback}<small>{t.fallback} · {next.fallback.provider} / {next.fallback.model}</small>{/if}
      {/if}
    {/each}
  {/if}
  {#if error}<p role="alert">{error}</p>{/if}
  <div class="actions"><button disabled={busy} onclick={() => {dialog.close(); setup()}}>{t.more}</button>
    <button class="primary" disabled={busy || !preview || !!blocked} onclick={apply}>{t.change}</button></div>
</dialog>
