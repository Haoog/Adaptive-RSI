<script lang="ts">
  import { cancelUpdate, checkUpdate, downloadUpdate, installUpdate, updateStatus, updating,
    type DesktopUpdate, type RuntimeInfo } from '../lib/api'
  import { updateErrorText, type Words } from '../lib/i18n'
  let {t, info, macOS}: {t:Words,info:RuntimeInfo,macOS:boolean} = $props()
  let dialog:HTMLDialogElement
  let value = $state<DesktopUpdate>(), pending = $state(''), failure = $state(''), cancelling = $state(false)
  let active = $derived(!!pending || !!value && updating(value))
  let cancellable = $derived(value?.channel === 'signed' &&
    (value.state === 'downloading' || value.state === 'waiting_idle'))
  let error = $derived(failure || value?.error_code || (value?.state === 'error' ? 'update_failed' : ''))
  let phase = $derived.by(() => {
    switch (value?.state) {
      case 'available': return pending === 'download' ? t.downloadingUpdate : t.updateReady
      case 'latest': return t.noUpdate
      case 'downloading': return t.downloadingUpdate
      case 'verifying': return t.verifyingUpdate
      case 'ready': return pending === 'install' ? t.checkingUpdate : t.signedReady
      case 'waiting_idle': return t.waitingUpdate
      case 'installing': return t.installingUpdate
      case 'restarting': return t.restartingUpdate
      case 'opened': return t.updateOpened
      case 'error': return ''
      default: return pending || value ? t.checkingUpdate : ''
    }
  })
  export function open() {
    if (!dialog.open) dialog.showModal()
    if (!active) void run('check')
  }
  async function run(action:'check'|'download'|'install') {
    if (active) return
    pending = action
    failure = ''
    try {
      if (action === 'check') {
        value = undefined
        value = await checkUpdate(macOS)
      } else if (value) {
        value = await (action === 'download' ? downloadUpdate(value) : installUpdate(value))
      }
    } catch (e) {
      failure = e instanceof Error ? e.message : String(e)
      value = undefined
    } finally { pending = '' }
  }
  async function cancel() {
    if (!cancellable || cancelling) return
    cancelling = true
    try { await cancelUpdate() }
    catch { failure = 'update_cancel_failed' }
    finally { cancelling = false }
  }
  // Both download and install keep their IPC promise open during the operation.
  // Observe status independently so the user can still cancel while work drains.
  $effect(() => {
    const channel = value?.channel
    if (!active || !channel || value?.state === 'restarting') return
    let stale = false
    let timer:ReturnType<typeof setTimeout>
    async function poll() {
      try {
        const next = await updateStatus(channel!)
        if (stale) return
        value = next
        if (failure === 'update_status_failed') failure = ''
      } catch {
        if (stale) return
        failure = 'update_status_failed'
        timer = setTimeout(poll,3000)
      }
    }
    timer = setTimeout(poll,1000)
    return () => { stale = true; clearTimeout(timer) }
  })
</script>
<dialog bind:this={dialog} aria-label={t.checkUpdate}>
  <div class="heading">
    <h2>{t.checkUpdate}</h2>
    <button class="quiet" aria-label={t.close} onclick={() => dialog.close()}>×</button>
  </div>
  {#if value}
    <span class="tag">{value.channel === 'signed' ? t.signedUpdate : t.manualDMG}</span>
    {#if value.channel === 'dmg'}<p>{t.manualHint}</p>{/if}
  {/if}
  <p role="status">{phase} {value?.version || ''}
    {#if value?.state === 'downloading' && value.percent != null} · {value.percent}%{/if}
    {#if value?.state === 'waiting_idle' && value.reasons?.length} · {value.reasons.length}{/if}
  </p>
  {#if error}<p role="alert">{updateErrorText(t,error)}</p>{/if}
  {#if value?.notes}<details><summary>{t.releaseNotes}</summary><pre>{value.notes}</pre></details>{/if}
  {#if value?.state === 'ready' && !pending}
    <p>{info.owned ? t.drainHint : t.clientHint}</p>
  {/if}
  <div class="actions">
    <button onclick={() => dialog.close()}>{t.close}</button>
    {#if cancellable}
      <button disabled={cancelling} onclick={cancel}>{t.cancel}</button>
    {:else if !active && value?.state === 'available' && value.version}
      <button class="primary" onclick={() => run('download')}>{value.channel === 'dmg' ? t.manualDMG : t.downloadSigned}</button>
    {:else if !active && value?.channel === 'signed' && value.state === 'ready'}
      <button class="primary" onclick={() => run('install')}>{t.restartUpdate}</button>
    {:else if !active}
      <button onclick={() => run('check')}>{t.checkUpdate}</button>
    {/if}
  </div>
</dialog>
<style>
  .tag { margin: 12px 0 4px }
  details { padding: 12px 0 0 }
  pre { max-height: 28vh; overflow: auto }
</style>
