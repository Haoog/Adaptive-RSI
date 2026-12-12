<script lang="ts">
  import { api, consolePath, type FeedStatus } from '../lib/api'
  import type { Words } from '../lib/i18n'
  import { tracks, segments, replay, timeScale, type Run, type Segment } from '../lib/tape'

  let { t, run, title, status, signal, gap, onNext }: {
    t: Words, run?: Run, title: string, status: FeedStatus, signal: boolean, gap: boolean, onNext: () => void
  } = $props()
  let focus = $state(''), patch = $state<string | null>()
  let now = $state(0)
  let nodes = $derived(run ? segments(run) : [])
  let elapsed = $derived(run ? Math.max(0, (run.ended ?? Math.max(now, run.observed_at)) - run.started) : 0)
  let cursor = $state<number>(), inspecting = $state(false)
  let offset = $derived(Math.min(cursor ?? elapsed, elapsed))
  let evidence = $derived(replay(nodes, (run?.started ?? 0) + offset))
  let selected = $derived(evidence.find(n => n.key === focus) || evidence.filter(n => !n.tool).sort((a,b) => b.start-a.start)[0])
  let final = $derived(run?.ended != null && offset >= elapsed)
  let pulses = $derived(evidence.filter(n => n.tool))
  function seek(seconds: number, key = '') {
    cursor = Math.max(0,Math.min(seconds,elapsed))
    focus = key
    inspecting = true
  }
  function reset() {cursor = undefined; inspecting = false; focus = ''}
  let span = $derived(timeScale(elapsed))
  let slider = $state<HTMLInputElement>()!
  let bounds = $state<DOMRect>()
  function drag(event: PointerEvent) {
    if (!bounds) return
    seek((event.clientX - bounds.left) / bounds.width * span)
  }
  let runId = $derived(run?.id)


  $effect(() => {
    const snapshot = run
    if (!snapshot || snapshot.ended != null || status !== 'live') return
    const start = performance.now()
    now = snapshot.observed_at
    const timer = setInterval(() => { now = snapshot.observed_at + (performance.now() - start) / 1000 }, 200)
    return () => clearInterval(timer)
  })
  $effect(() => {
    const id = runId
    if (!id || !inspecting || !final) return
    let stale = false
    patch = undefined
    api<string>('patch?id=' + encodeURIComponent(id)).then(value => {
      if (!stale) patch = value
    }).catch(() => { if (!stale) patch = null })
    return () => { stale = true }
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
    return ['running','completed','failed','cancelled','unpaired'].includes(state) ? t[state as keyof Words] : state
  }
  const failed = (node: Segment) => ['fail', 'failed', 'cancelled', 'rejected', 'blocked'].includes(node.status)
</script>

<svelte:window onkeydown={event => { if (event.key === 'Escape' && !document.querySelector('dialog[open]')) reset() }} />
<section class="tape instrument" class:inspecting aria-label={t.tape}>
  <div class="heading">
    <div><h2>{title || t.emptyTape}</h2><p>{run ? t.playhead : t.idle}</p></div>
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
    <h3>{t.tools} · {pulses.length}</h3>
    {#each pulses.slice(-8).reverse() as pulse}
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
      <h3>{t.diff}</h3>
      {#if patch}<pre>{patch}</pre>{:else}<p>{patch === undefined ? t.loading : t.noDiff}</p>{/if}
    {:else}<p>{t.finalOnly}</p>{/if}
    <h3>{t.next}</h3><button onclick={onNext}>{t.inbox}</button> <a href={consolePath()}>{t.console} ↗</a>
  </aside>
{/if}
