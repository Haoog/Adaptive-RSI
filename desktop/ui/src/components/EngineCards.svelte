<script lang="ts">
  import { api } from '../lib/api'
  import { errorText, type Words } from '../lib/i18n'
  import { gateways, roles, type Gateway, type Discovery } from '../lib/models'
  import { roleKeys } from '../lib/stages'

  let {t,discovery,revision,busy=$bindable(false),refresh,provider}: {
    t:Words, discovery:Discovery, revision:number, busy?:boolean, refresh:(changed?:boolean)=>Promise<void>,
    provider:(item:Gateway)=>void
  } = $props()
  const engines = [
    {id:'claude_code', name:'Claude Code', install:'npm install -g @anthropic-ai/claude-code@latest', key:'CLAUDE_CODE_OAUTH_TOKEN', model:'sonnet'},
    {id:'pi', name:'pi', install:'npm install -g --ignore-scripts @earendil-works/pi-coding-agent', key:'PI_ANTHROPIC_API_KEY', model:'claude-sonnet-4-6'}
  ]
  let selected = $state(''), model = $state(''), error = $state(''), result = $state('')
  let entry = $derived(engines.find(item => item.id === selected))
  let source = $derived(discovery.items.find(item => item.provider === selected && item.kind === 'cli'))
  let allowed = $derived(source?.capabilities?.allowed_roles || [])
  let write = $derived(allowed.includes('implementation'))
  async function run(action:string) {
    if (busy || !entry) return
    busy = true
    error = result = ''
    try {
      if (action === 'probe') {
        await api('model-center/probe',{provider:selected,model:model.trim(),effort:'default'})
        result = t.verified+' · '+model
      } else {
        if (action === 'write') await api('config',{revision,values:{cli_writes:{[selected]:!write}}})
        await refresh(action === 'write')
      }
    } catch(e) { error = errorText(t,e) }
    finally { busy = false }
  }
</script>

<section class="engines" aria-label={t.configScope}>
  <div class="engine-cards">
    {#each engines as item}
      {@const row = discovery.items.find(s => s.provider === item.id && s.kind === 'cli')}
      <button disabled={busy} aria-expanded={selected === item.id} onclick={() => {
        selected = selected === item.id ? '' : item.id
        model = row?.models[0] || item.model
        result = error = ''
      }}>
        <b>{item.name}</b><small>{!row?.path ? t.installer : !row.execution_ready ? t.noCredential :
          row.capabilities?.allowed_roles?.includes('implementation') ? t.writesEnabled : t.readOnly} ⌄</small>
      </button>
    {/each}
    {#each gateways as item}
      <button disabled={busy} onclick={() => provider(item)}><b>{item.name || t.gateway}</b><small>API ↗</small></button>
    {/each}
  </div>
  {#if entry}
    <div class="cli-detail">
      <div class="heading">
        <b>{entry.name}　·　{t.configScope}</b>
        <button disabled={busy} onclick={() => run('refresh')}>↻ {t.refreshChecks}</button>
      </div>
      <p>{source?.path ? t.path : t.installer}　<code>{source?.path || entry.install}</code></p>
      <p class:warning={source?.credential_status !== 'configured'}>
        {source?.credential_status === 'configured' ? t.credentialReady : t.noCredential}　<code>{entry.key}</code>
      </p>
      {#if source?.credential_status !== 'configured'}<small>{t.credentialHint}</small>{/if}
      {#if selected === 'claude_code'}<small>{t.httpKey}　ANTHROPIC_API_KEY</small>{/if}
      <p>{write ? t.writesEnabled : t.readOnly} · {roleKeys.flatMap((role,i) => allowed.includes(role) ? [t[roles[i]]] : []).join(' / ')}</p>
      <label class="permission">
        <input type="checkbox" disabled={busy || !source} checked={write}
          onchange={e => { e.currentTarget.checked = write; void run('write') }}/>
        {t.writeScope}
      </label>
      <small>{t.writeRisk}</small>
      <div class="toolbar">
        <input aria-label={t.manual} bind:value={model} disabled={busy} maxlength="256" oninput={() => result = ''}/>
        <button disabled={busy || !source?.execution_ready || !model.trim()} onclick={() => run('probe')}>{t.probe}</button>
      </div>
      {#if error}<p role="alert">{error}</p>{/if}
      {#if result}<p class="verified" role="status">{result}</p>{/if}
    </div>
  {/if}
</section>
