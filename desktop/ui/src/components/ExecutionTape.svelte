<script lang="ts">
  import { api, type FeedStatus } from '../lib/api'
  import { errorText, type Words } from '../lib/i18n'
  import { tracks, segments, replay, timeScale, type Checkpoint, type Tool, type Run, type Segment } from '../lib/tape'

  let { t, run, title, status, signal, gap, onNext, onReview, onDraft }: {
    t: Words, run?: Run, title: string, status: FeedStatus, signal: boolean, gap: boolean, onNext: () => void, onReview:(id:string)=>void, onDraft:(id:string)=>void
  } = $props()
  let focus = $state('')
  let now = $state(0)
  let nodes = $derived(run ? segments(run) : [])
  let elapsed = $derived(run ? Math.max(0, (run.ended ?? Math.max(now, run.observed_at)) - run.started) : 0)
  let cursor = $state<number>(), inspecting = $state(false)
  let offset = $derived(Math.min(cursor ?? elapsed, elapsed))
  let evidence = $derived(replay(nodes, (run?.started ?? 0) + offset))
  let selected = $derived(evidence.find(n => n.key === focus) || evidence.filter(n => !n.tool).sort((a,b) => b.start-a.start)[0])
  let final = $derived(run?.ended != null && offset >= elapsed)

  function seek(seconds: number, key = '') {
    point = undefined
    cursor = Math.max(0,Math.min(seconds,elapsed))
    focus = key
    inspecting = true
  }
  function reset() {point = undefined; cursor = undefined; inspecting = false; focus = ''}
  let span = $derived(timeScale(elapsed))
  let slider = $state<HTMLInputElement>()!
  let bounds = $state<DOMRect>()
  function drag(event: PointerEvent) {
    if (!bounds) return
    seek((event.clientX - bounds.left) / bounds.width * span)
  }
  let older = $state.raw<Tool[]>([]), more = $state<boolean>(), loading = $state(false), problem = $state('')
  let point = $state<Checkpoint>()
  let tools = $derived.by(() => {
    const all = new Map(older.map(tool => [tool.seq,tool]))
    for (const tool of run?.tools || []) all.set(tool.seq,tool)
    return Array.from(all.values()).sort((a,b) => a.seq-b.seq)
  })
  let calls = $derived(run?.calls || [])
  let sessions = $derived(calls.some(c => ['codex','openai','codex_login','claude_code','pi'].includes(c.protocol || c.provider)))
  let trace = $derived(run?.learning_trace)
  let changes = $derived(run?.result.files || run?.result.changed_files || [])
  let canReview = $derived(run && (changes.length || run.result.patch_hash || ['awaiting_approval','delivered','pr_open','merged','failed','blocked','interrupted'].includes(run.state)))
  let expanded = $state(false)
  async function loadOlder() {
    if (loading || !run || !tools.length) return
    loading = true
    try {
      const page = await api<{tools:Tool[],tools_truncated:boolean}>('run-tools?'+new URLSearchParams({
        project:run.project,id:run.id,before:String(tools[0].seq)}))
      older = [...page.tools,...tools]
      more = page.tools_truncated
      problem = ''
    } catch(e) {problem = errorText(t,e)}
    finally {loading = false}
  }


  $effect(() => {
    const snapshot = run
    if (!snapshot || snapshot.ended != null || status !== 'live') return
    const start = performance.now()
    now = snapshot.observed_at
    const timer = setInterval(() => { now = snapshot.observed_at + (performance.now() - start) / 1000 }, 200)
    return () => clearInterval(timer)
  })
  function left(time: number) {
    return Math.max(0, Math.min(100, (time - (run?.started ?? 0)) / span * 100))
  }
  function duration(n: Segment) {
    if (n.incomplete && n.duration === undefined) return t.unpaired
    const value = n.duration ?? Math.max(0, (n.end ?? now) - n.start) * 1000
    return value < 1000 ? Math.round(value) + ' ms' : (value / 1000).toFixed(2) + ' ' + t.seconds
  }
  function stateName(state: string) {
    return Object.hasOwn(t,state) ? t[state as keyof Words] : state
  }
  const failed = (node: Segment) => ['fail', 'failed', 'cancelled', 'rejected', 'blocked'].includes(node.status)
</script>

<svelte:window onkeydown={event => { if (event.key === 'Escape' && !document.querySelector('dialog[open]')) reset() }} />
<section class="tape instrument" class:inspecting aria-label={t.tape}>
  <div class="heading">
    <div><h2>{title || t.emptyTape}</h2><p>{run ? t.playhead : t.idle}</p></div>
    {#if run && canReview}<button class="primary" onclick={() => onReview(run!.id)}>{t.diffReview} ↗</button>{/if}
    <div class="elapsed">
      {#if (!run || run.ended != null) && cursor == null}
        <svg class="heartbeat" class:signal width="120" height="24" viewBox="0 0 120 24" aria-hidden="true">
          <path d="M0 12H120"/>
          {#if signal}<path class="wave" pathLength="1"
            d="M0 12H29Q34 12 36 10T42 12H49L52 15L56 2L60 22L64 9L68 12H73Q77 12 80 9T87 12H120"/>{/if}
        </svg>
      {/if}
      {#if run}<small>{cursor == null ? t.elapsed : t.cursor}</small><strong class="number">{offset.toFixed(2)} {t.seconds}</strong>{/if}
    </div>
  </div>
  <div class="feed">
    <span class:verified={status === 'live'}>{status === 'live' ? '●' : '◌'} {t[status]}</span>
    {#if gap || run?.tools_truncated || nodes.some(n => n.incomplete)}
      <span class="warning">▧ {t.gap}</span>
    {/if}
    {#if run}<code>{run.id}</code><span class:warning={final && run.state === 'failed'}>{stateName(final ? run.state : selected?.status || 'running')}</span>{/if}
  </div>
  <div class="chart">
    <div class="axis">
      {#if run}
        {#each [0,1,2,3,4,5] as tick}
          <span class:end-tick={tick === 5} style:left={tick * 20 + '%'}>{Number((tick * span / 5).toFixed(3))}</span>
        {/each}
      {/if}
    </div>
    {#each tracks as name, i}
      <div class="track">
        <div class="track-name"><span class="number">0{i + 1}</span>{t[name]}</div>
        <div class="lane">
          {#each nodes.filter(n => n.track === i) as n (n.key)}
            <button class="segment" class:tool={n.tool} class:failed={failed(n)} class:incomplete={n.incomplete}
              class:point={n.start === n.end} class:current={n.end === undefined}
              class:flowing={signal && cursor == null && n.end == null && n.status === 'running' && !n.incomplete}
              style:left={left(n.start) + '%'} style:width={Math.max(0, left(n.end ?? now) - left(n.start)) + '%'}
              title={n.label + ' · ' + duration(n)} aria-label={n.label + ' · ' + duration(n)}
              aria-pressed={focus === n.key} onclick={() => seek((n.end ?? n.start) - (run?.started || 0),n.key)}></button>
          {/each}
        </div>
      </div>
    {/each}
    <div class="head-track">
      {#if run}
        <div class="head-position" class:dragging={!!bounds} style:transform={'translateX('+offset / span * 100+'%)'}>
        <button class="playhead" aria-label={t.cursor}
          onpointerdown={e => { bounds = slider.getBoundingClientRect(); e.currentTarget.setPointerCapture(e.pointerId) }}
          onpointermove={drag} onlostpointercapture={() => bounds = undefined}
          onclick={() => cursor == null ? seek(elapsed) : slider.focus()}></button>
        </div>
        <input class="scrub" bind:this={slider} aria-label={t.playhead} type="range" min="0" max={span} step={Math.min(0.01,span/500)}
          value={offset} oninput={e => seek(e.currentTarget.valueAsNumber)}
          onclick={e => seek(e.currentTarget.valueAsNumber)}/>
      {/if}
    </div>
  </div>
  <div class="legend"><span>▬ {t.stage}</span><span>╹ {t.tools}</span>
    {#if cursor != null}<button onclick={reset}>{t.follow}</button>{/if}
    {#if run}<button class="quiet" onclick={() => inspecting = true}>{t.inspect} ↗</button>{/if}
    <small>{run ? nodes.length ? t.timeline + ' · ' + nodes.length : t.noEvidence : t.emptyTape}</small></div>
  {#if run}
    {#if trace}
      {@const e = trace.events}
      {@const confirmed = e.confirmed || 0}
      <div class="learning-trace">
        <b>{t.trace}</b>
        <span>{t.discovered} {trace.discovered}</span> →
        <span>{t.draft} {trace.drafts.length}</span> → <span>{t.confirmed} {confirmed}</span> →
        <span>{t.referenced} {e.hit || 0}</span> → <span>{t.prevented} {e.prevented_regression || 0}</span>
        {#if !confirmed && !e.recorded}<small>{t.noKnowledge}</small>{/if}
        {#if !e.guardrail_hit && !e.prevented_regression}<small>{t.noGuard}</small>
        {:else if !e.prevented_regression}<small>{t.guardHits} {e.guardrail_hit} · {t.noStop}</small>{/if}
        {#each trace.drafts as draft}<button class="quiet" onclick={() => onDraft(draft.id)}>{t.draft} · {draft.id.slice(0,8)} ↗</button>{/each}
      </div>
    {/if}
    {#if sessions}<p><span class="tag">session_only</span> {t.sessionHint}</p>{/if}
    <details bind:open={expanded} class="run-log">
      <summary>{t.runLog} · {run.phases.length + run.stages.length} / {tools.length}{(more ?? run.tools_truncated) ? '+' : ''}</summary>
      {#if expanded}
        <h3>{t.actualCalls}</h3>
        <div class="learning-trace">
          {#each calls as call,i}
            {#if i}→{/if}
            <span class:warning={call.state === 'failed'}>{call.fallback ? t.fallbackUsed+' · ' : ''}{stateName(call.role)} · {call.provider} / {call.model} · {call.effort} · {stateName(call.state)}</span>
          {:else}<small>{t.notMeasured}</small>{/each}
        </div>
        <h3>{t.checkpoints}</h3>
        <small>{t.snapshotHint}{run.graph_truncated ? ' · '+t.gap : ''}</small>
        <div class="toolbar">
          {#each (run.graph_checkpoints || []).filter(cp => cp.run === run?.id && Number.isFinite(cp.created)) as cp}
            <button aria-pressed={point?.seq === cp.seq} onclick={() => {seek(cp.created-run!.started); point = cp}}>
              {cp.seq} · {cp.node} / {cp.status}
            </button>
          {:else}<small>{t.notMeasured}</small>{/each}
        </div>
        {#if point}<pre>{JSON.stringify(point,null,2)}</pre>{/if}
        <h3>{t.stage}</h3>
        {#each run.phases as phase}
          <p>{new Date(phase.started*1000).toLocaleTimeString()} · {phase.phase} · {phase.duration == null ? '—' : phase.duration+' s'}</p>
        {/each}
        {#each run.stages as row}
          <details><summary>{row.stage} · {row.decision || '—'}</summary><pre>{JSON.stringify(row,null,2)}</pre></details>
        {/each}
        <h3>{t.tools} · {tools.length}</h3>
        {#if more ?? run.tools_truncated}<button disabled={loading} onclick={loadOlder}>{t.loadMore}</button>{/if}
        {#if problem}<p role="alert">{problem}</p>{/if}
        <div class="tool-list">
          {#each tools as row (row.seq)}
            <details><summary>{new Date(row.created*1000).toLocaleTimeString()} · {row.stage || '—'} · {row.tool} · {stateName(row.status || 'unpaired')}</summary>
              <pre>{JSON.stringify(row,null,2)}</pre></details>
          {:else}<small>{t.notMeasured}</small>{/each}
        </div>
        <h3>{t.changedFiles} · {changes.length}</h3>
        {#each changes as path}<code>{path}</code><br/>{/each}
        {#if run.result.failure}<pre class="warning">{JSON.stringify(run.result.failure,null,2)}</pre>{/if}
        {#each run.result.evaluation?.failures || run.result.failures || [] as fault}
          <details><summary class="warning">{fault.failure_kind} · {fault.summary} · {fault.fingerprint}</summary>
            <pre>{JSON.stringify(fault,null,2)}</pre></details>
        {/each}
      {/if}
    </details>
  {/if}
</section>
{#if inspecting && run}
  <aside class="inspector" aria-label={t.evidence}>
    <div class="heading"><h2>{t.evidence}</h2><button class="quiet" aria-label={t.close} onclick={reset}>×</button></div>
    <h3>{selected?.label || t.cursor} · {offset.toFixed(2)} {t.seconds}</h3>
    <dl>
      <dt>{t.status}</dt><dd>{stateName(final ? run.state : selected?.status || 'running')}</dd>
      <dt>{t.duration}</dt><dd>{selected ? duration(selected) : '—'}</dd>
      <dt>{t.run}</dt><dd>{run.id}</dd>
    </dl>
    <h3>{t.tools} · {evidence.filter(node => node.tool).length}</h3>
    {#each evidence.filter(node => node.tool).reverse() as pulse}
      <p class:warning={failed(pulse)}>{pulse.label} · {duration(pulse)} · {stateName(pulse.status)}</p>
    {/each}
    {#if final}
      {#if run.result.failure || run.state === 'failed'}
        <h3>{t.reason}</h3><p class="warning">{run.result.failure?.detail || run.result.reason || run.result.failure?.code || run.state}</p>
      {/if}
      <h3>{t.checks}</h3>
      {#each Object.entries(run.result.evaluation?.checks || {}) as [branch, checks]}
        <small>{branch}</small>
        {#each checks as check}
          <p class:warning={check.passed === false}>{check.name || '—'} · {check.passed == null ? t.notMeasured : check.passed ? t.pass : t.fail}</p>
          {#if check.error}<pre>{check.error}</pre>{/if}
        {/each}
      {:else}<small>{t.notMeasured}</small>{/each}
      {#if canReview}<button onclick={() => onReview(run!.id)}>{t.diffReview} ↗</button>{/if}
    {:else}<p>{t.finalOnly}</p>{/if}
    <h3>{t.next}</h3><button onclick={onNext}>{t.inbox}</button>
  </aside>
{/if}
