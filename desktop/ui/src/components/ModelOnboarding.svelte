<script lang="ts">
  import { tick, onMount } from 'svelte'
  import { api } from '../lib/api'
  import { errorText, type Words } from '../lib/i18n'
  import { choices, gateways, type Gateway, type Config, type Discovery, type Source, type PickRoute, type Routes } from '../lib/models'
  import EngineCards from './EngineCards.svelte'
  import RoleMatrix from './RoleMatrix.svelte'

  let { t, discovery, config, revision, onSaved, onRefresh, initial }: {
    t: Words, discovery: Discovery, config: Config, revision: number, initial?: Gateway,
    onSaved: () => Promise<void>, onRefresh: () => Promise<void>
  } = $props()
  let sources = $derived(choices(discovery, config))
  let busy = $state(false), problem = $state(''), generation = $state(0)
  let editor = $state<RoleMatrix>()!
  let pick = $state<PickRoute>(), draft = $state<Routes>()
  async function refresh(changed = false) {
    busy = true
    try {
      const current = editor.capture()
      await onRefresh()
      await tick()
      draft = current.custom && revision === current.revision + Number(changed) ? current.routes : undefined
      problem = ''
      pick = undefined
      generation++
    } catch (e) { problem = errorText(t,e) }
    finally { busy = false }
  }
  let dialog: HTMLDialogElement
  let name = $state(''), base_url = $state(''), protocol = $state('chat_completions')
  let mode = $state('session'), key = $state(''), env_key = $state(''), customModel = $state('')
  let providerError = $state(''), syncAll = $state(true)

  function preset(item:Gateway) {
    name = item.name || t.gateway
    env_key = item.env
    base_url = item.base_url
    protocol = item.protocol
    customModel = item.name === 'Magpie' ? discovery.items.find(row => row.id === 'magpie')?.models[0] || item.model : item.model
    mode = !item.env ? 'none' : discovery.items.some(row => row.id === item.env && row.present) ? 'env' : 'session'
    key = providerError = ''
    dialog.showModal()
  }
  onMount(() => {if (initial) preset(initial)})
  function addProvider(item?: Source) {
    const known = gateways.find(g => g.env && g.env === item?.id)
    if (known) return preset(known)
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
      const current = editor.capture()
      const { id } = await api<{ id: string }>('model-center/provider', {
        provider: { name, base_url, protocol, env_key: mode === 'env' ? env_key : '' },
        authentication: { mode, value: mode === 'session' ? key : '' }
      })
      key = ''
      await onRefresh()
      await tick()
      // Adding a provider advances the global revision once. Do not rebase an
      // earlier draft over another window's changes.
      const changed = revision !== current.revision + 1
      draft = !changed && current.routes.implementation?.provider ? current.routes : undefined
      pick = changed ? undefined : {role:draft ? current.active : 'implementation', provider:id, model:customModel.trim()}
      if (syncAll && !changed) {
        draft = Object.fromEntries(['planning','implementation','review','analysis','evolution'].map(role =>
          [role,{provider:id,model:customModel.trim(),effort:'default',fallback:null}]))
        pick = undefined
      }
      problem = changed ? t.conflict : ''
      generation++
      dialog.close()
    } catch (error) {
      providerError = errorText(t, error)
    } finally {
      busy = false
    }
  }
</script>

<section class="onboarding">
  <div class="heading">
    <div><h1>{t.connect}</h1><p>{t.intro}</p></div>
    <button class="quiet" disabled={busy} onclick={() => refresh()}>↻ &nbsp;{t.refresh}</button>
  </div>
  <EngineCards {t} {discovery} {revision} bind:busy {refresh} provider={preset}/>
  <div class="instrument routing-panel">
    {#key generation}
      <RoleMatrix bind:this={editor} {t} {discovery} {config} {revision} {pick} {draft} {onSaved} bind:busy
        preset={!draft && !discovery.configured ? 'balanced' : undefined}/>
    {/key}
  </div>
  {#if problem}<p role="alert">{problem}</p>{/if}
  {#if !sources.some(item => item.execution_ready)}<p>{t.empty} · {t.emptyHint}</p>{/if}
  <div class="source-tools">
    <small>{t.configScope} · {t.found} {sources.length}</small>
    {#each sources.filter(item => !item.execution_ready && item.kind !== 'cli') as item (item.id)}
      <button disabled={busy} onclick={() => addProvider(item)}>
        {item.label} · {t.configure}
      </button>
    {/each}
    <button class="quiet" disabled={busy} onclick={() => addProvider()}>{t.add}</button>
  </div>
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
    <label class="permission"><input type="checkbox" bind:checked={syncAll}/>{t.fillAll}</label>
    {#if providerError}<p role="alert">{providerError}</p>{/if}
    <div class="actions"><button type="button" onclick={() => dialog.close()}>{t.cancel}</button>
      <button class="primary" disabled={busy}>{t.save}</button></div>
  </form>
</dialog>
