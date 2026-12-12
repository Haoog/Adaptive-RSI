<script lang="ts">
  import { api, type FeedStatus } from '../lib/api'
  import type { Words } from '../lib/i18n'
  import { tracks, segments, timeScale, type Run, type Segment } from '../lib/tape'

  let { t, run, title, status, gap }: {
    t: Words, run?: Run, title: string, status: FeedStatus, gap: boolean
  } = $props()
  let focus = $state(''), patch = $state<string | null>()
  let now = $state(0)
  let nodes = $derived(run ? segments(run) : [])
  let selected = $derived(nodes.find(n => n.key === focus))
  let elapsed = $derived(run ? Math.max(0, (run.ended ?? Math.max(now, run.observed_at)) - run.started) : 0)
  let span = $derived(timeScale(elapsed))
  let runId = $derived(run?.id)
  let inspecting = $derived(!!selected)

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
    if (!id || !inspecting) return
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

<svelte:window onkeydown={event => { if (event.key === 'Escape') focus = '' }} />
<section class="tape instrument" aria-label={t.tape}>
  <div class="heading">
    <div><h2>{t.tape}</h2><p>{title || t.emptyTape}</p></div>
    <div class="elapsed"><small>{t.elapsed}</small><strong class="number">{elapsed.toFixed(2)} {t.seconds}</strong></div>
  </div>
  <div class="feed">
    <span class:verified={status === 'live'}>{status === 'live' ? '●' : '◌'} {t[status]}</span>
    {#if gap || run?.tools_truncated || nodes.some(n => n.incomplete)}
      <span class="warning">▧ {t.gap}</span>
    {/if}
    {#if run}<code>{run.id}</code><span class:warning={run.state === 'failed'}>{stateName(run.state)}</span>{/if}
  </div>
  <div class="chart">
    <div class="axis">
      {#if run}
        {#each [0,1,2,3,4,5] as tick}
          <span style:left={tick * 20 + '%'}>{Number((tick * span / 5).toFixed(3))}</span>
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
              style:left={left(n.start) + '%'} style:width={Math.max(0, left(n.end ?? now) - left(n.start)) + '%'}
              title={n.label + ' · ' + duration(n)} aria-label={n.label + ' · ' + duration(n)}
              aria-pressed={focus === n.key} onclick={() => focus = n.key}></button>
          {/each}
        </div>
      </div>
    {/each}
    <div class="head-track">
      {#if run}<div class="playhead" style:left={elapsed / span * 100 + '%'}></div>{/if}
    </div>
  </div>
  <div class="legend"><span>▬ {t.stage}</span><span>╹ {t.tools}</span>
    <small>{run ? nodes.length ? t.timeline + ' · ' + nodes.length : t.noEvidence : t.idle}</small></div>
</section>
{#if selected && run}
  <aside class="inspector" aria-label={t.evidence}>
    <div class="heading"><h2>{t.evidence}</h2><button aria-label={t.close} onclick={() => focus = ''}>×</button></div>
    <h3>{selected.label}</h3>
    <dl>
      <dt>{t.status}</dt><dd class:warning={failed(selected)}>{stateName(selected.status)}</dd>
      <dt>{t.duration}</dt><dd>{duration(selected)}</dd>
      <dt>{t.run}</dt><dd>{run.id}</dd>
    </dl>
    {#if run.result.failure || run.state === 'failed'}
      <h3>{t.reason}</h3><p class="warning">{run.result.failure?.detail || run.result.reason || run.result.failure?.code || run.state}</p>
    {/if}
    <h3>{t.diff}</h3>
    {#if patch}<pre>{patch}</pre>{:else}<p>{patch === undefined ? t.loading : t.noDiff}</p>{/if}
  </aside>
{/if}
