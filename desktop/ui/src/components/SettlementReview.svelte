<script lang="ts">
  import {api} from '../lib/api'
  import {errorText, type Words} from '../lib/i18n'
  import type {Settlement} from '../lib/tape'

  let {t, task, receipt, allowOnce, busy = $bindable(false), onSaved}: {
    t:Words, task:string, receipt:Settlement, allowOnce:boolean, busy:boolean, onSaved:()=>void
  } = $props()
  let resolution = $state(''), reason = $state(''), once = $state(false), error = $state('')
  let request = '', signature = ''
  let canQueue = $derived(receipt.pending === 1 && !receipt.manual_takeover && resolution !== 'confirmed_executed')

  async function save() {
    if (busy || !resolution || !reason.trim()) return
    busy = true
    error = ''
    try {
      const body = {task,call_id:receipt.call_id,expected_run_id:receipt.run,resolution,reason:reason.trim(),
        run_once:!!allowOnce && canQueue && once}
      const next = JSON.stringify(body)
      if (next !== signature) { request = crypto.randomUUID(); signature = next }
      const result = await api<{saved:boolean,call_id:string}>('task/settlement/resolve',{...body,request_id:request})
      if (!result.saved || result.call_id !== receipt.call_id) throw Error('settlement_conflict')
      onSaved()
    } catch (e) { error = errorText(t,e) }
    finally { busy = false }
  }
</script>

<section class="review-box">
  <h3 class="warning">{t[receipt.code]}</h3>
  {#if receipt.pending}
    <p>{t.settlementHint}</p>
    <p>{t.receiptCount} · {receipt.pending}　{receipt.provider} / {receipt.model} · {receipt.role}</p>
    <small>{new Date(receipt.created * 1000).toLocaleString()} · {t.run} {receipt.run}</small>
    <p>{t.callRef} <code>{receipt.call_id}</code></p>
    {#if receipt.provider_request_id}<p>{t.providerRef} <code>{receipt.provider_request_id}</code></p>{/if}
    <label>{t.settlementChoice}
      <select bind:value={resolution} disabled={busy}>
        <option value="">{t.settlementChoice}</option>
        <option value="confirmed_not_executed">{t.notExecuted}</option>
        <option value="confirmed_executed">{t.executed}</option>
        <option value="retry_authorized">{t.acceptCharge}</option>
      </select>
    </label>
    <label>{t.settlementReason}<textarea rows="2" maxlength="2000" disabled={busy} bind:value={reason}></textarea></label>
    {#if receipt.pending > 1}<p>{t.settlementRemaining}</p>
    {:else if canQueue}
      <p>{t.settlementQueue}</p>
      {#if allowOnce}<label><input type="checkbox" disabled={busy} bind:checked={once}/> {t.retryOnce}</label>{/if}
    {:else}<p>{t.settlement_executed}</p>{/if}
    <button class="primary" disabled={busy || !resolution || !reason.trim()} onclick={save}>{t.saveSettlement}</button>
    {#if error}<p role="alert">{error}</p>{/if}
  {/if}
</section>

<style>
  label { display:block; margin: 10px 0 }
  input[type="checkbox"] { width:auto; height:auto; margin:0 }
</style>
