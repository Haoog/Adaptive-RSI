<script lang="ts">
  import { api } from '../lib/api'
  import { errorText, type Words } from '../lib/i18n'
  import { readOnlyEngine, choices, presets, roles, selection, savePayload, type Config, type Discovery,
    type Preset, type Preview, type Source, type Route } from '../lib/models'

  let { t, discovery, config, onSaved, onRefresh }: {
    t: Words, discovery: Discovery, config: Config,
    onSaved: () => Promise<void>, onRefresh: () => Promise<void>
  } = $props()

  let sources = $derived(choices(discovery, config))
  let selected = $state('')
  let source = $derived(sources.find(item => item.id === selected))
  let model = $state('')
  let preset = $state<Preset>('balanced')
  let current = $derived(selection(source, model))
  let preview = $state<Preview>()
  let problem = $state(''), previewError = $state(''), checked = $state('')
  let busy = $state(false), attempt = $state(0)
  let instrument: HTMLDivElement
  let listElement = $state<HTMLDivElement>()
  let inputElement = $state<HTMLInputElement>()
  let scaleElement = $state<HTMLDivElement>()
  let guide = $state('')
  let dialog: HTMLDialogElement
  let name = $state(''), base_url = $state(''), protocol = $state('chat_completions')
  let mode = $state('session'), key = $state(''), env_key = $state(''), customModel = $state('')
  let providerError = $state('')

  function choose(item: Source, preferred = '') {
    if (!item.execution_ready) {
      addProvider(item)
      return
    }
    selected = item.id
    model = preferred || item.models[0] || ''
    problem = ''
  }
  $effect(() => {
    if (!source) {
      const first = sources.find(s => s.execution_ready && !readOnlyEngine(s) && s.provider === config.models.implementation.provider)
        || sources.find(s => s.execution_ready && !readOnlyEngine(s))
      if (first) choose(first, first.models.includes(config.models.implementation.model) ? config.models.implementation.model : '')
    }
  })

  $effect(() => {
    const choice = current, level = preset, refresh = attempt
    preview = undefined
    previewError = ''
    checked = ''
    problem = ''
    if (!choice) return
    let stale = false
    const timer = setTimeout(() => {
      api<Preview>('models/preset/preview', { selection: choice, preset: level })
        .then(data => { if (!stale) preview = data })
        .catch(err => { if (!stale) previewError = errorText(t, err) })
    }, refresh ? 50 : 100)
    return () => { stale = true; clearTimeout(timer) }
  })

  // Measure the visible selection after layout. Route the line around the
  // controls, through the gutter, then into the left edge of the scale.
  $effect(() => {
    if (!current || !listElement || !scaleElement || !inputElement) { guide = ''; return }
    const list = listElement, scale = scaleElement, input = inputElement
    function measure() {
      const box = instrument.getBoundingClientRect()
      const ruler = scale.getBoundingClientRect()
      const clip = list.getBoundingClientRect()
      const card = list.querySelector('.selected')?.getBoundingClientRect()
      const start = card && card.top >= clip.top && card.bottom <= clip.bottom ? card : input.getBoundingClientRect()
      const x = start.left - box.left - 1, y = start.top - box.top + start.height / 2
      const end = ruler.left - box.left - 1, bottom = ruler.top - box.top + 14
      guide = box.width ? `M ${x} ${y} h -10 V ${bottom - 26} H ${end} V ${bottom}` : ''
    }
    measure()
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure)
    observer?.observe(instrument)
    list.addEventListener('scroll', measure)
    return () => { observer?.disconnect(); list.removeEventListener('scroll', measure) }
  })

  async function apply(probe: boolean) {
    if (busy || !preview) return
    busy = true
    problem = checked = ''
    try {
      if (probe) {
        const { provider, model, effort } = preview.values.models.implementation
        await api('model-center/probe', { provider, model, effort })
        checked = t.verified
      } else {
        await api('config', savePayload(preview))
        await onSaved()
      }
    } catch (error) {
      problem = (probe ? t.probeError + ' · ' : '') + errorText(t, error)
    } finally {
      busy = false
    }
  }

  function addProvider(item?: Source) {
    name = item?.kind === 'env' ? item.id.replace('_API_KEY', '') : item?.label || ''
    env_key = item?.kind === 'env' ? item.id : ''
    mode = env_key ? 'env' : item?.port ? 'none' : 'session'
    base_url = item?.port ? 'http://127.0.0.1:' + item.port + '/v1' : ''
    key = customModel = providerError = ''
    protocol = item?.id === 'ANTHROPIC_API_KEY' ? 'anthropic' : 'chat_completions'
    dialog.showModal()
  }
  async function saveProvider(event: SubmitEvent) {
    event.preventDefault()
    if (busy) return
    busy = true
    try {
      const { id } = await api<{ id: string }>('model-center/provider', {
        provider: { name, base_url, protocol, env_key: mode === 'env' ? env_key : '' },
        authentication: { mode, value: mode === 'session' ? key : '' }
      })
      key = ''
      await onRefresh()
      selected = 'saved/' + id
      model = customModel
      dialog.close()
    } catch (error) {
      providerError = errorText(t, error)
    } finally {
      busy = false
    }
  }
  function describe(route: Route): string {
    return [route.provider, route.model, route.effort].join(' / ') +
      (route.fallback ? ' · ' + t.fallback + ' ' + describe(route.fallback) : '')
  }
</script>

<section class="onboarding">
  <div class="heading">
    <div><h1>{t.connect}</h1><small>{t.configScope}</small><p>{t.intro}</p></div>
    <button class="quiet" disabled={busy} onclick={() => onRefresh().catch(err => problem = errorText(t, err))}>↻ &nbsp;{t.refresh}</button>
  </div>
  <div class="instrument" bind:this={instrument}>
    {#if guide}
      <svg class="guide" aria-hidden="true">
        {#key selected + model}<path d={guide} pathLength="1" />{/key}
      </svg>
    {/if}
    <div class="picker">
      <section class="sources">
        <h2>{t.engine} <span class="number">{sources.length}</span></h2>
        {#each sources as item (item.id)}
          <button class="engine" class:selected={source === item} aria-pressed={source === item}
            disabled={busy || item.status === 'detected_not_enabled' || readOnlyEngine(item)} onclick={() => choose(item)}>
            <span class="engine-glyph" aria-hidden="true">{item.kind === 'cli' ? '›_' : item.port ? '⌬' : '◇'}</span>
            <span><b>{item.label}</b><small>{item.status === 'detected_not_enabled' ? t.disabled : readOnlyEngine(item) ? t.readOnly : t[item.kind]}</small></span>
            <span class="number">{item.execution_ready ? item.models.length : item.status === 'detected_not_enabled' ? '—' : '＋'}</span>
          </button>
        {/each}
        {#if !sources.length}<p>{t.empty}</p>{/if}
      </section>
      <section class="models">
        {#if source}
          <div class="heading"><h2>{source.label}</h2><span class="tag">{t[source.kind]}</span></div>
          {#if source.path || source.port}
            <code class="source-path">{source.path || '127.0.0.1:' + source.port}</code>
          {/if}
          <div class="model-list" bind:this={listElement}>
            {#each source.models as id}
              <button class="model" class:selected={id === model} aria-pressed={id === model}
                disabled={busy} onclick={() => model = id}><span class="radio"></span>{id}</button>
            {/each}
          </div>
          {#if !source.models.length}<p>{t.noModels}</p>{/if}
          <input bind:this={inputElement} aria-label={t.manual} placeholder={source.provider === 'opencode' ? 'provider/model' : t.manual}
            disabled={busy} bind:value={model} maxlength="256" />
          <small>{t.notInferred}</small>
        {:else}
          <h2>{t.empty}</h2><p>{t.emptyHint}</p>
          <button class="primary" onclick={() => addProvider()}>{t.configure}</button>
        {/if}
      </section>
    </div>
    <div class="calibration" class:armed={!!current}>
      <div class="scale" bind:this={scaleElement}>
        {#key selected + model}<span class="needle"></span>{/key}
        {#each presets as name}
          <button disabled={busy} class:chosen={name === preset} aria-pressed={name === preset}
            onclick={() => preset = name}>{t[name]}{#if name === 'balanced'}<small>{t.recommended}</small>{/if}</button>
        {/each}
      </div>
      <button class="primary apply" disabled={busy || !preview} onclick={() => apply(false)}>{busy ? t.wait : t.apply}</button>
    </div>
    <p class="hint">{!current ? t.invalid : preview?.diff.planner.supported_efforts.length === 1 ? t.defaultOnly :
      preset === 'balanced' ? t.balancedHint : preset === 'fast_saver' ? t.fastHint : t.deepHint}</p>
    <details>
      <summary>{t.showRoles}</summary>
      {#if preview}
        {#each roles as role}
          {@const row = preview.diff[role]}
          <div class="role">
            <b>{t[role]}</b>
            <div><code>{describe(row.before)}</code>
              {#if row.changed}<code>↳ {describe(row.after)}</code>{:else}<small>{t.unchanged}</small>{/if}
              <small>{t.supported} · {row.supported_efforts.join(' / ')}</small></div>
            <small>{row.price_known ? (row.unit_price ?? Object.entries(row.prices).map(([k,v]) => k + ' ' + v).join(' · ')) + ' ' + t.perMillion : t.unknown}</small>
          </div>
        {/each}
      {:else}<p>{previewError || (current ? t.wait : t.invalid)}</p>{/if}
    </details>
  </div>
  <div class="actions">
    <button class="quiet" disabled={busy} onclick={() => addProvider()}>{t.add}</button>
    {#if checked}<span class="verified" role="status">✓ {checked}</span>{/if}
    {#if preview?.values.providers}<small>{t.registerFirst}</small>{/if}
    <button disabled={busy || !preview || !!preview.values.providers} onclick={() => apply(true)}>{t.probe}</button>
  </div>
  {#if previewError || problem}
    <p role="alert">{previewError || problem} <button onclick={() => attempt++}>{t.retryPreview}</button></p>
  {/if}
</section>

<dialog bind:this={dialog} onclose={() => key = ''}>
  <form onsubmit={saveProvider}>
    <h2>{t.addTitle}</h2>
    <label>{t.name}<input required maxlength="100" bind:value={name} /></label>
    <label>{t.endpoint}<input type="url" required placeholder="https://…/v1" bind:value={base_url} /></label>
    <label>{t.protocol}<select bind:value={protocol}>
      {#each ['chat_completions', 'responses', 'anthropic', 'gemini', 'ollama', 'codex'] as value}
        <option {value}>{value}</option>
      {/each}
    </select></label>
    {#if protocol === 'anthropic'}<small>{t.httpKey}</small>{/if}
    <label>{t.credential}<select bind:value={mode}>
      <option value="session">{t.session}</option><option value="env">{t.environment}</option><option value="none">{t.none}</option>
    </select></label>
    {#if mode === 'session'}
      <label>{t.key}<input type="password" autocomplete="new-password" required maxlength="8192" bind:value={key} /></label>
    {:else if mode === 'env'}
      <label>{t.environment}<input required pattern="[A-Z_][A-Z0-9_]*" bind:value={env_key} /></label>
    {/if}
    <label>{t.manual}<input required maxlength="256" bind:value={customModel} /></label>
    {#if providerError}<p role="alert">{providerError}</p>{/if}
    <div class="actions"><button type="button" onclick={() => dialog.close()}>{t.cancel}</button>
      <button class="primary" disabled={busy}>{t.save}</button></div>
  </form>
</dialog>
