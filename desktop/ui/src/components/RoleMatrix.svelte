<script lang="ts">
  import { onMount } from 'svelte'
  import { api } from '../lib/api'
  import { errorText, type Words } from '../lib/i18n'
  import { choices, crossReview, fillMatrix, editRoute, initialRoutes, matrixSelection, matrixWrite, modelRoute, presets,
    roles, selection, validRoute, wires, type Config, type Discovery, type PickRoute, type Preset,
    type Preview, type Route, type Routes, type Source } from '../lib/models'
  import { locked, roleKeys, type Center, type Role } from '../lib/stages'
  import RouteFields from './RouteFields.svelte'

  let {t, discovery, config, revision, project = '', preset, pick, draft, onSaved, busy = $bindable(false)}: {
    t: Words, discovery: Discovery, config: Config, revision: number, project?: string,
    preset?: Preset, pick?: PickRoute, draft?: Routes, onSaved: () => Promise<void>, busy?: boolean
  } = $props()

  let sources = $state<Source[]>([]), routes = $state<Routes>({})
  let level = $state<Preset>(), custom = $state(false), pending = $state(true)
  let preview = $state<Preview>(), problem = $state(''), checked = $state('')
  let active = $state<Role>('implementation'), expanded = $state<Role>()
  let focusBackup = $state(false)
  let cross = $derived(crossReview(routes)), lines = $derived(wires(routes))
  let index = $derived(roleKeys.indexOf(active))
  let target = $derived(focusBackup ? routes[active]?.fallback : routes[active])
  let source = $derived(sources.find(s => s.execution_ready && s.provider === target?.provider))
  let needsSave = $derived(target?.provider === 'magpie' && !config.providers.some(p => p.id === 'magpie'))
  let fills = $state(0)
  let sequence = 0, timer: ReturnType<typeof setTimeout> | undefined
  let baseRevision: number

  export function capture() {
    return {routes, active, custom, revision:baseRevision}
  }

  onMount(() => {
    baseRevision = revision
    const initial = {config, discovery, preset, pick, draft}
    let closed = false
    async function start() {
      const center = await api<Center>('model-center' + (project ? '?project='+encodeURIComponent(project) : ''))
        .catch(() => undefined)
      if (closed) return
      sources = choices(initial.discovery,initial.config,center)
      const base = initial.draft ? {...initial.config,models:initial.draft} : initial.config
      routes = initialRoutes(base,sources,!!initial.preset,initial.pick)
      active = initial.pick?.role || 'implementation'
      custom = !!initial.pick || !!initial.draft
      refresh(initial.preset)
    }
    void start()
    return () => { closed = true; sequence++; clearTimeout(timer) }
  })

  // A pending fill may never replace a newer edit, including an incomplete manual ID.
  function refresh(fill?: Preset) {
    const ticket = ++sequence
    clearTimeout(timer)
    preview = undefined
    problem = checked = ''
    pending = false
    const seed = routes.implementation
    const engine = sources.find(s => s.execution_ready && s.provider === seed.provider)
    const choice = fill ? selection(engine,seed.model) : matrixSelection(routes,sources)
    if (!choice || !engine || locked(engine,'implementation')) { problem = t.invalid; return }
    if (fill) level = fill
    pending = true
    timer = setTimeout(async () => {
      try {
        const data = await api<Preview>('models/preset/preview', {
          ...(project ? {project} : {}), preset:fill || level || 'balanced', selection:choice
        })
        if (ticket !== sequence) return
        if (data.revision !== baseRevision) throw Error('config_revision_conflict')
        if (project && data.values.providers) { problem = t.registerFirst; return }
        if (fill) {
          fills++
          routes = data.values.models
          expanded = undefined
          focusBackup = custom = false
        }
        if (!matrixSelection(routes,sources)) { problem = t.invalid; return }
        preview = data
      } catch (e) { if (ticket === sequence) problem = errorText(t,e) }
      finally { if (ticket === sequence) pending = false }
    }, fill ? 0 : 110)
  }

  function focus(key: Role, fallback = false) {
    active = key
    focusBackup = fallback
    checked = ''
  }
  function update(key: Role, value: Route | null, fallback = false) {
    focus(key, fallback && !!value)
    routes = editRoute(routes,key,value,fallback)
    custom = true
    refresh()
  }
  function syncAll() {
    const matrix = source && target && fillMatrix(source,target.model)
    if (!matrix) return
    routes = matrix
    fills++
    custom = true
    expanded = undefined
    focusBackup = false
    refresh()
  }
  function openFallback(key: Role) {
    expanded = expanded === key ? undefined : key
    focus(key, expanded === key && !!routes[key].fallback)
  }
  function addFallback(key: Role) {
    const row = routes[key]
    const available = sources.filter(s => s.provider && !locked(s,key))
    const next = available.find(s => s.provider !== row.provider && s.models.length)
      || available.find(s => s.provider === row.provider)
    update(key, modelRoute(next, next?.models.find(id => next.provider !== row.provider || id !== row.model) || ''), true)
  }
  async function apply(probe: boolean) {
    if (busy) return
    busy = true
    checked = ''
    if (preview) problem = ''
    try {
      if (probe && target && !needsSave && validRoute(target, active, sources)) {
        const {provider, model, effort} = target
        await api('model-center/probe', {provider, model:model.trim(), effort, ...(project ? {project} : {})})
        checked = t.verified + ' · ' + model
      } else if (!probe && preview) {
        const write = matrixWrite(preview,baseRevision,project)
        await api(write.path,write.body)
        await onSaved()
      }
    } catch (error) {
      problem = (probe ? t.probeError + ' · ' : '') + errorText(t,error)
    } finally { busy = false }
  }
</script>

<fieldset class="role-editor" disabled={busy} aria-label={t.showRoles}>
  <div class="calibration">
    <div class="scale">
      <span class="needle" class:unset={!level} style:transform={'translateX('+Math.max(0,presets.indexOf(level || 'balanced'))*100+'%)'}></span>
      {#each presets as name}
        <button class:chosen={name === level} aria-pressed={name === level}
          onclick={() => refresh(name)}>{t[name]}</button>
      {/each}
    </div>
    <div class="fill-note">
      <b class:custom>{custom ? t.custom : level ? t.presets : t.current}</b>
      <small>{custom || !level ? t.customHint : level === 'fast_saver' ? t.fastHint : level === 'balanced' ? t.balancedHint : t.deepHint}</small>
    </div>
  </div>
  {#if routes.implementation}
    <div class="grid-labels route-grid" aria-hidden="true">
      <span>{t.engine}</span><span>{t.model}</span><span></span><span>{t.chooseRole}</span><span>{t.effort}</span><span>{t.fallback}</span>
    </div>
    <div class="role-bank">
      <div class="active-strip" style:transform={'translateY('+index*100+'%)'}></div>
      <svg class="wiring" viewBox="0 0 84 280" preserveAspectRatio="xMidYMid meet" aria-hidden="true">
        {#each lines as line,i}
          {#if line}
            <g class:ice={i === 2 && cross} class:lit={index === i}>
              <path d={line.path}/>
              {#if line.origin === i}<circle cx="5" cy={line.from} r="3.3"/>{/if}
              <circle cx="79" cy={line.to} r="2.5"/>
              {#key line.id}<path class="pulse" pathLength="1" d={line.path}/>{/key}
            </g>
          {/if}
        {/each}
      </svg>
      {#each roleKeys as key,i (key)}
        {@const row = routes[key]}
        {@const caption = t[roles[i]]}
        <div class="route-grid matrix-row" role="group" aria-label={caption} onfocusin={() => focus(key)}>
          {#key fills}
            <RouteFields {t} role={key} {caption} {sources} route={row} onchange={route => update(key, route)}/>
          {/key}
          <button class="role-label quiet" aria-pressed={active === key} onclick={() => focus(key)}>
            <span class="number">0{i+1}</span>{caption}
          </button>
          <button class="backup-toggle" aria-expanded={expanded === key} title={row.fallback?.model || t.noFallback}
            aria-label={caption+' · '+t.fallback} class:configured={!!row.fallback} onclick={() => openFallback(key)}>
            {row.fallback ? '●' : '＋'}<span>{row.fallback?.model || t.fallback}</span>
          </button>
        </div>
      {/each}
    </div>
    {#if expanded}
      {@const key = expanded}
      {@const backup = routes[key].fallback}
      {@const caption = t[roles[roleKeys.indexOf(key)]]+' · '+t.fallback}
      <div class="backup-panel" role="group" aria-label={caption} onfocusin={() => focus(key,!!backup)}>
        <b>{caption}</b>
        {#if backup}
          <RouteFields {t} role={key} {caption} {sources} route={backup} onchange={route => update(key,route,true)}/>
          <button class="quiet" onclick={() => update(key,null,true)}>{t.remove}</button>
        {:else}
          <small>{t.fallbackHint}</small><button onclick={() => addFallback(key)}>＋ {t.fallback}</button>
        {/if}
      </div>
    {/if}
    <div class="review-bar">
      <span class="review-badge" class:cross={cross === true} role="status">
        <svg width="19" height="15" viewBox="0 0 19 15" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.4">
          <path d="M1 3 H4 C9 3 10 12 15 12 H18 M15 9 L18 12 L15 15 M1 12 H4 Q6 12 8 9 M11 6 Q13 3 15 3 H18 M15 0 L18 3 L15 6"/>
        </svg>
        {cross === null ? t.invalid : cross ? t.crossReview : t.selfReview}
      </span>
      <small>{t.freeSave}</small>
    </div>
    {#if target}
      <div class="route-detail">
        <span>{t[roles[index]]}{focusBackup ? ' · '+t.fallback : ''}</span>
        <code>{target.provider} / {target.model} · {target.effort}</code>
        {#if source?.provider === 'pi' || source?.provider === 'claude_code'}
          <small>{source.provider === 'pi' ? t.piCredential : t.oauth}</small>
        {:else if preview && !focusBackup}
          {@const detail = preview.diff[roles[index]]}
          <small>{detail.price_known ? (detail.unit_price ?? Object.entries(detail.prices).map(([k,v]) => k+' '+v).join(' · '))+' '+t.perMillion : t.unknown}</small>
        {/if}
      </div>
    {/if}
    {#if checked}<small class="verified" role="status">✓ {checked}</small>{/if}
    {#if needsSave}<small>{t.registerFirst}</small>{/if}
    {#if problem}<p role="alert">{problem} <button class="quiet" onclick={() => refresh()}>{t.retryPreview}</button></p>{/if}
    <div class="actions matrix-actions">
      <small>{t.probeTarget} · {t[roles[index]]}{focusBackup ? ' · '+t.fallback : ''}</small>
      <button disabled={!source || !target || !fillMatrix(source,target.model)} onclick={syncAll}>{t.fillAll}</button>
      <button disabled={pending || !target || needsSave || !validRoute(target,active,sources)} onclick={() => apply(true)}>{t.probe}</button>
      <button class="primary" disabled={pending || !preview} onclick={() => apply(false)}>{busy ? t.wait : t.apply}</button>
    </div>
  {:else}<p>{t.loading}</p>{/if}
</fieldset>
