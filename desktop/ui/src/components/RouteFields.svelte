<script lang="ts">
  import type { Words } from '../lib/i18n'
  import { effortsFor, modelRoute, readOnlyEngine, selection, type Route, type Source } from '../lib/models'
  import { locked, type Role } from '../lib/stages'

  let { t, role, caption, sources, route, onchange }: {
    t: Words, role: Role, caption: string, sources: Source[], route: Route, onchange: (value: Route) => void
  } = $props()
  let source = $derived(sources.find(s => s.provider === route.provider && s.execution_ready))
  let levels = $derived(effortsFor(source,route.model))
  let typing = $state(false)
  let field = $state<HTMLInputElement>()
  function engine(id: string) {
    const item = sources.find(s => s.id === id)
    if (!item || locked(item,role)) return
    typing = false
    onchange(modelRoute(item, item.models[0] || '', route))
  }
  function choose(model: string) {
    typing = model === ''
    if (typing) {
      requestAnimationFrame(() => { field?.focus(); field?.select() })
    } else onchange(modelRoute(source,model,route))
  }
</script>

<select aria-label={caption+' · '+t.engine} value={source?.id || ''} onchange={e => engine(e.currentTarget.value)}
  aria-invalid={!source || !!locked(source,role)} title={source?.path || source?.label}>
  {#if !source}<option value="" disabled>{route.provider || t.engine}</option>{/if}
  {#each sources as item (item.id)}
    <option value={item.id} disabled={!!locked(item, role) || !item.provider}>
      {item.label}{!item.execution_ready ? ' · '+t.disabled : readOnlyEngine(item) ? ' · '+t.readOnly : ''}
    </option>
  {/each}
</select>
<div class="model-field">
  {#if typing || !source?.models.length || !source.models.includes(route.model)}
    <input aria-label={caption+' · '+t.model} bind:this={field} maxlength="256" spellcheck="false"
      placeholder={source?.provider === 'opencode' ? 'provider/model' : t.manual} value={route.model}
      aria-invalid={!selection(source, route.model)} oninput={e => onchange(modelRoute(source,e.currentTarget.value,route))}/>
    {#if source?.models.length}
      <select class="catalog-menu" aria-label={caption+' · '+t.catalog} value=""
        onchange={e => choose(e.currentTarget.value)}>
        <option disabled value=""></option>
        {#each source.models as id}<option value={id}>{id}</option>{/each}
      </select>
    {/if}
  {:else}
    <select aria-label={caption+' · '+t.model} value={route.model} title={route.model}
      onchange={e => choose(e.currentTarget.value)}>
      {#each source.models as id}<option value={id}>{id}</option>{/each}
      <option value="">{t.manual}…</option>
    </select>
  {/if}
</div>
<select class="effort" aria-label={caption+' · '+t.effort} value={route.effort}
  onchange={e => onchange({...route,effort:e.currentTarget.value})}>
  {#each levels.includes(route.effort) ? levels : [route.effort, ...levels] as value}<option {value}>{value}</option>{/each}
</select>
