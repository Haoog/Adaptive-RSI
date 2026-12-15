<script lang="ts">
  import { api } from '../lib/api'
  import { errorText, type Words } from '../lib/i18n'
  import { decide, evidenceTrail, filmLayout, hasEvidence, marks, promote, revoke,
    type Graph, type Summary, type Learning, type Edits, type Vertex } from '../lib/stages'
  let { t, project, revision, initial, onChange, brief }: {t: Words, project: string, revision: number,
    initial: string, brief?: Summary['sleep_consolidation'], onChange: () => void} = $props()
  type Candidate = {id:string,project:string,status:string,content:unknown,comparison:unknown,evidence:unknown}
  let candidate = $state<Candidate>()
  let confirmPolicy = $state(false)
  $effect(() => {
    const id = selected.startsWith('candidate:') ? selected.slice(10) : ''
    candidate = undefined
    confirmPolicy = false
    retry
    if (!id) return
    let stale = false
    api<Candidate>('candidate?project='+encodeURIComponent(project)+'&id='+encodeURIComponent(id))
      .then(value => { if (!stale && value.id === id && value.project === project) candidate = value })
      .catch(e => { if (!stale) problem = errorText(t,e) })
    return () => { stale = true }
  })
  type WindowGraph = Graph & {learning?:Learning, totals:{pending:number,active:number}, next_offset?:number}
  let data = $state<{graph:WindowGraph, learning:Learning}>()
  let offsets = $state([0])
  let selected = $state(''), loadError = $state(''), problem = $state(''), saved = $state(false)
  let editing = $state(false), busy = $state(false), reason = $state(''), retry = $state(0)
  let edits = $state<Edits>({rule:'', reason:'', validation_gap:''})
  let layout = $derived(data && filmLayout(data.graph, data.learning))
  let trail = $derived(evidenceTrail(layout?.links || [], selected))
  let vertex = $derived(layout?.nodes.find(n => n.id === selected))
  let draft = $derived(data?.learning.learning_candidates.find(n => 'draft:' + n.id === selected))
  let fact = $derived(data?.learning.project_knowledge.find(n => 'knowledge:' + n.id === selected))
  let guard = $derived(data?.learning.guardrail_assets.find(n => 'guard:' + n.id === selected))
  const caption = (n: Vertex) => n.rule || n.name || n.title || (n.kind === 'commit' ? n.commit_sha?.slice(0,9)
    : n.kind === 'task' ? n.task_id : n.kind) || n.id
  $effect(() => { resetSelection(initial) })
  $effect(() => {
    revision; retry
    const query = new URLSearchParams({project})
    if (selected && !selected.startsWith('candidate:')) {
      query.set('focus', selected)
      query.set('offset', String(offsets.at(-1)))
    }
    let stale = false
    api<WindowGraph>('observatory/lineage?' + query).then(graph => {
      if (!stale) {
        data = {graph, learning:graph.learning ?? {learning_candidates:[], project_knowledge:[], guardrail_assets:[]}}
        loadError = ''
      }
    }).catch(e => { if (!stale) loadError = errorText(t,e) })
    return () => { stale = true }
  })
  function select(id: string) {
    if (!busy) resetSelection(id)
  }
  function resetSelection(id: string) {
    selected = id
    offsets = [0]
    editing = saved = false
    reason = problem = ''
  }
  async function write(action: () => Promise<unknown>) {
    if (busy || loadError) return
    busy = true
    saved = false
    problem = ''
    try {
      await action()
      saved = true
      editing = false
      retry++
      onChange()
    } catch (e) { problem = errorText(t,e) }
    finally { busy = false }
  }
</script>
<svelte:window onkeydown={e => { if (e.key === 'Escape' && !document.querySelector('dialog[open]')) select('') }}/>
<section class="instrument film" class:inspecting={!!vertex}>
  <div class="heading"><h2>{t.filmHint}</h2><small>{t.chain}</small></div>
  {#if loadError}<p role="alert">{loadError} <button onclick={() => retry++}>{t.retry}</button></p>{/if}
  {#if selected && !vertex && !selected.startsWith('candidate:')}
    <button disabled={busy} onclick={() => select('')}>{t.close}</button>
  {/if}
  {#if selected.startsWith('candidate:')}
    <section class="policy-focus" aria-label={t.policy_ready}>
      <div class="heading"><b>{t.policy_ready} · {selected.slice(10)}</b><button disabled={busy} onclick={() => select('')}>{t.close}</button></div>
      {#if candidate}
        <pre>{JSON.stringify(candidate.content,null,2)}</pre>
        <details><summary>{t.evidence} · {candidate.status}</summary><pre>{JSON.stringify(candidate.comparison,null,2)}</pre><pre>{JSON.stringify(candidate.evidence,null,2)}</pre></details>
        {#if candidate.status === 'ready' && !saved}
          <p>{t.policyWarning}</p>
          {#if confirmPolicy}
            <button disabled={busy} onclick={() => confirmPolicy = false}>{t.cancel}</button>
            <button class="primary" disabled={busy} onclick={() => write(() => api('evolution/promote',{candidate:candidate!.id}))}>{t.confirmAction}</button>
          {:else}<button disabled={busy} onclick={() => confirmPolicy = true}>{t.promotePolicy}</button>{/if}
        {/if}
      {:else if !problem}<p>{t.loading}</p>{/if}
      {#if saved}<p class="verified">{t.actionSaved}</p>{/if}
      {#if problem}<p role="alert">{problem} <button onclick={() => retry++}>{t.retry}</button></p>{/if}
    </section>
  {/if}
  {#if layout && data}
    <div class="mark-key">
      {#each marks as mark}<span><i class={mark}></i>{t[mark]} <b>{data.graph.summary[mark]}</b></span>{/each}
    </div>
    {@const ledgers = data.graph.ledgers}
    {#if ledgers && hasEvidence(ledgers)}
      <div class="ledgers">
        {#each [ledgers.shadow, ledgers.evolution] as votes,i}
          <div><small>{i ? t.realPairs : t.shadowVotes}</small>
            <b>{votes.win} / {votes.loss} / {votes.tie}</b>
            <small>{t.voteKey} · {i ? t.unresolved : t.pendingVotes} {i ? ledgers.evolution.inconclusive : ledgers.shadow.pending}</small>
          </div>
        {/each}
        <div><small>{t.guardStops}</small><b>{ledgers.guardrails.prevented}</b></div>
      </div>
    {/if}
    {#if brief?.summary.new_evidence}
      <p>{t.sleepBrief} · {new Date(brief.last_run_at * 1000).toLocaleDateString()}　
        {t.newDrafts} {brief.summary.new_evidence.drafts} · {t.diagnoses} {brief.summary.new_evidence.diagnoses} · {t.disputes} {brief.summary.disputes}</p>
    {/if}
    {#if data.graph.trace_diagnoses?.length}
      <details>
        <summary>{t.diagnoses} · {data.graph.trace_diagnoses.length}</summary>
        {#each data.graph.trace_diagnoses as trace (trace.id)}
          <p><b>{t[trace.status]} · {trace.earliest_divergence_stage}</b>　{trace.hypothesis}</p>
          <small>{t.rule} · {trace.simple_baseline.rule}</small>
          <small>{trace.verification_plan}</small>
        {/each}
      </details>
    {/if}
    <div class="film-window">
      {#if layout.nodes.length}
        <div class="film-grid" style:width={layout.width+'px'} style:height={layout.height+'px'}>
          <svg aria-hidden="true" width={layout.width} height={layout.height}>
            {#each layout.links as link}
              {@const delay = vertex ? trail.delay(link) : null}
              {@const lit = delay !== null}
              <path class:rollback={link.kind === 'policy_rollback'} class:retired={link.retired} class:dim={!!vertex && !lit} class:lit d={link.path}/>
              {#if lit}
                {#key selected}<path class="pulse" pathLength="1" d={link.path} style:animation-delay={delay+"ms"}/>{/key}
              {/if}
            {/each}
          </svg>
          {#each layout.nodes as n (n.id)}
            <button class="vertex" class:retired={n.retired} class:dim={!!vertex && !trail.nodes.has(n.id)} class:linked={!!vertex && trail.nodes.has(n.id)} aria-pressed={n.id === selected}
              style:left={n.x+'px'} style:top={n.y+'px'} title={caption(n) + ' · ' + n.kind}
              onclick={() => select(n.id === selected ? '' : n.id)}>
              <i class={n.state}></i>
              {#if n.state === 'proven'}<strong>{t.proof}</strong>{/if}
              <b>{caption(n)}</b>
              {#if n.frontier_status}
                {@const production = n.production_status !== 'inactive' && n.production_status}
                <small class="policy-badge" class:verified={n.production_status === 'stable'}>
                  {production ? t.productionStatus : 'ε-Pareto'} · {t[production || n.frontier_status]}
                </small>
              {:else}<small>{n.created ? new Date(n.created*1000).toISOString().slice(0,10) : n.kind}</small>{/if}
            </button>
          {/each}
        </div>
      {:else}<p class="empty-state">{t.filmEmpty}</p>{/if}
    </div>
    <div class="legend"><span>{t.pending_learning} &nbsp;{data.graph.totals?.pending ?? '—'}</span>
      <span>{t.guardrails} &nbsp;{data.graph.totals?.active ?? '—'}</span>
      {#if offsets.length > 1}
        <button disabled={busy} onclick={() => offsets = offsets.slice(0,-1)}>← {offsets.length - 1}</button>
      {/if}
      {#if data.graph.next_offset}
        {@const next = data.graph.next_offset}
        <button disabled={busy || next <= offsets[offsets.length - 1]} onclick={() => offsets = [...offsets,next]}>{t.loadMore} →</button>
      {/if}
    </div>
  {:else if !loadError}<p>{t.loading}</p>{/if}
</section>
{#if vertex}
  <aside class="inspector" aria-label={t.evidence}>
    <div class="heading"><h2>{t.evidence}</h2><button class="quiet" aria-label={t.close} disabled={busy} onclick={() => select('')}>×</button></div>
    <small>{t[vertex.state]} · {vertex.kind}</small>
    <h3>{caption(vertex)}</h3>
    {#if vertex.evaluation_status && vertex.production_status}
      <p>ε-Pareto · {t[vertex.evaluation_status]}</p>
      <p>{t.productionStatus} · {t[vertex.production_status]}</p>
      {#if vertex.parent_id}<p>{t.policyParent} · <code>{vertex.parent_id}</code></p>{/if}
      {#if vertex.restored_parent}<p>{t.restoredParent} · <code>{vertex.restored_parent}</code></p>
      {:else if vertex.rollback_parent && vertex.production_status === 'stable'}
        <p>{t.rollbackParent} · <code>{vertex.rollback_parent}</code></p>
      {/if}
    {:else if vertex.frontier_status}<p>{t.policyStatus} · {t[vertex.frontier_status]}</p>{/if}
    <code>{selected}</code>
    {#if vertex.commit_sha}<p>{t.source} · {vertex.commit_sha}</p>{/if}
    {#if vertex.run_id}<p>{t.run} · {vertex.run_id}</p>{/if}
    {#if vertex.evidence}<pre>{JSON.stringify(vertex.evidence,null,2)}</pre>{/if}
    <fieldset disabled={busy || !!loadError}>
    {#if draft}
      {@const row = draft}
      <p>{row.branch} · {row.status}</p>
      <code>{row.paths?.join('\n') || '—'}</code>
      {#if editing && row.status === 'pending'}
        <form onsubmit={e => { e.preventDefault(); void write(() => decide(project,row.id,'confirm',edits)) }}>
          {#each ['rule','reason','validation_gap'] as key,i}
            <label>{[t.rule,t.basis,t.validationGap][i]}
              <textarea rows="4" required maxlength={i ? 1800 : 800} bind:value={edits[key as keyof Edits]}></textarea>
            </label>
          {/each}
          <div class="actions"><button type="button" onclick={() => editing = false}>{t.cancel}</button>
            <button class="primary" disabled={Object.values(edits).some(v => !v.trim())}>{t.editDraft}</button></div>
        </form>
      {:else}
        <h3>{t.basis}</h3><p>{row.reason}</p><h3>{t.validationGap}</h3><p>{row.validation_gap}</p>
        {#if row.status === 'pending' && !saved}
          <div class="actions">
            <button class="primary" onclick={() => write(() => decide(project,row.id,'confirm'))}>{t.acceptDraft}</button>
            <button onclick={() => { edits = {rule:row.rule,reason:row.reason,validation_gap:row.validation_gap}; editing = true }}>{t.editDraft}</button>
            <button class="quiet" onclick={() => write(() => decide(project,row.id,'dismiss'))}>{t.dismiss}</button>
          </div>
        {/if}
      {/if}
    {:else if fact}
      {@const row = fact}
      <p>{row.content}</p><small>{row.branch} · {row.status}</small>
      <p>{t.used} {row.hit_count}　{t.proven} {row.proven_count}</p>
      {#if !saved && ['confirmed','needs_reverify','compressed'].includes(row.status)}
        <form onsubmit={e => { e.preventDefault(); void write(() => revoke(project,row.id,reason)) }}>
          <label>{t.revokeReason}<textarea bind:value={reason} required maxlength="2000" rows="3"></textarea></label>
          <small>{t.revokeHint}</small><button class="warning" disabled={!reason.trim()}>{t.revoke}</button>
        </form>
      {/if}
    {:else if guard}
      {@const row = guard}
      {@const replay = row.replay}
      {@const enforce = row.tier === 'advise'}
      {@const missing = enforce && !/^[a-f0-9]{64}$/.test(replay?.digest || '')}
      <h3>{t.reviewed} · {row.tier === 'observe' ? t.observeTier : t[row.tier]}</h3>
      <p>{row.status} · {t.catches} {row.true_catches} · {t.runtimeFalse} {row.false_positives}</p>
      <h3>{t.replayEvidence}</h3>
      {#if replay}
        <dl><dt>{t.catches}</dt><dd>{replay.detected} / {replay.mistakes}</dd>
          <dt>{t.correct}</dt><dd>{replay.correct}</dd><dt>{t.exceptions}</dt><dd>{replay.exceptions}</dd>
          <dt>{t.falsePositive}</dt><dd>{replay.false_positives}</dd></dl>
        <pre>{replay.digest || '—'}</pre>
      {:else}<p>{t.noReplay}</p>{/if}
      {#if row.status === 'active' && row.tier !== 'enforce'}
        {#if missing}<p class="warning">{t.digestMissing}</p>{/if}
        <button disabled={missing} onclick={() => write(() => promote(project,row.id,enforce ? 'enforce' : 'advise',replay?.digest))}>
          {enforce ? t.promoteEnforce : t.promoteAdvise}
        </button>
      {/if}
    {/if}
    </fieldset>
    {#if saved}<p class="verified" role="status">✓ {t.updated}</p>{/if}
    {#if problem}<p role="alert">{problem}</p>{/if}
  </aside>
{/if}
