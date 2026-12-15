<script lang="ts">
  import { exportDiagnostics, native, openLogs, previewDiagnostics, saveDiagnostics, type DiagnosticPreview } from '../lib/api'
  import type { Words } from '../lib/i18n'
  let {t}: {t:Words} = $props()
  let dialog:HTMLDialogElement
  let preview = $state<DiagnosticPreview>(), consent = $state(false), busy = $state(false)
  let error = $state(''), status = $state(''), logs = $state('')
  let version = 0

  export function open() {
    if (dialog.open) return
    dialog.showModal()
    logs = ''
    void refresh()
  }
  function reset() {
    version++
    preview = undefined
    consent = busy = false
    error = status = ''
  }
  async function refresh() {
    reset()
    const ticket = version
    busy = true
    status = t.previewingDiagnostics
    try {
      const data = await previewDiagnostics()
      if (ticket === version) preview = data
    } catch {
      if (ticket === version) error = t.previewError
    } finally {
      if (ticket === version) { busy = false; status = '' }
    }
  }
  async function download() {
    if (busy || !preview || !consent) return
    const ticket = version
    busy = true
    status = error = ''
    try {
      const body = await exportDiagnostics(preview,consent)
      if (ticket !== version || !dialog.open || !consent) return
      saveDiagnostics(body)
      status = t.diagnosticsSaved
    } catch (e) {
      if (ticket !== version) return
      preview = undefined
      const code = e instanceof Error ? e.message : String(e)
      error = code === 'diagnostic_preview_expired' ? t.previewExpired :
        code === 'diagnostic_preview_changed' ? t.previewChanged : t.exportError
    } finally {
      if (ticket === version) { consent = busy = false }
    }
  }
</script>
<dialog bind:this={dialog} aria-label={t.exportDiagnostics} onclose={() => { if (!dialog.open) reset() }}>
  <div class="heading">
    <h2>{t.exportDiagnostics}</h2>
    <button class="quiet" aria-label={t.close} onclick={() => dialog.close()}>×</button>
  </div>
  <p>{t.diagnosticsHint}</p>
  {#if preview}
    {@const data = preview.data}
    <strong>Adaptive RSI {data.version} · SQLite {data.sqlite_version}</strong>
    <p>{t.diagnosticRuns} {data.row_counts.runs} · {t.invalidEvidence} {data.invalid_evidence_count}</p>
    <pre>{preview.body}</pre>
    <label><input type="checkbox" bind:checked={consent} disabled={busy}/>{t.diagnosticsConsent}</label>
  {/if}
  {#if error}<p role="alert">{error}</p>{/if}
  {#if status}<p role="status">{status}</p>{/if}
  <div class="actions">
    <button disabled={busy} onclick={refresh}>{t.retryPreview}</button>
    <button class="primary" disabled={busy || !preview || !consent} onclick={download}>{t.exportJSON}</button>
  </div>
  {#if native()}
    <button class="quiet" onclick={() => openLogs().then(() => logs = t.logsOpened, () => logs = t.logError)}>{t.openLogs}</button>
    {#if logs}<small role="status">{logs}</small>{/if}
  {/if}
</dialog>
<style>
  dialog { width: min(540px,94vw) }
  pre { max-height: 32vh; overflow: auto; background: var(--sunken); padding: 12px; border: 1px solid var(--edge) }
  label { display: flex; align-items: baseline; gap: 8px; color: var(--text) }
  input { width: auto; accent-color: var(--orange) }
  .actions + button { margin-top: 12px; padding-left: 0; color: var(--verified) }
</style>
