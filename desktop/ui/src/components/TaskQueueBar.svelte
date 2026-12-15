<script lang="ts">
  import { api, RequestError } from '../lib/api'
  import { errorText, type Words } from '../lib/i18n'
  import { queueWindow, waitReasons, type Features, type Readiness, type Queue, type Task } from '../lib/workflows'
  let {t, features, discoveryReady, project, revision, configRevision, active, paused, live, focus, onModel, onGoal, onTask}: {
    features:Features, discoveryReady:boolean,
    t:Words, project:string, revision:number, configRevision:string, active:boolean, paused:boolean, live:boolean, focus:string,
    onModel:()=>void, onGoal:()=>void, onTask:(task:Task)=>void
  } = $props()
  let tasks = $state<Task[]>([]), report = $state<Readiness>()
  let error = $state(''), queueError = $state(''), refresh = $state(0), loading = $state(false)
  let more = $state(false), expanded = $state<boolean>(), checking = $state(true)
  let models = $derived(report?.items.filter(r => r.code === 'model') || [])
  let modelsReady = $derived(models.length > 0 && models.every(r => r.ready))
  let hasGoal = $derived(active || tasks.some(row => !row.source.startsWith('system_')))
  let modeChosen = $derived(!paused || (features.single && (!!focus || tasks.some(row => row.run_once))) || active)
  let steps = $derived([!!report?.repository, modelsReady, !!report?.checks.length, hasGoal, modeChosen, active && live])
  let labels = $derived([t.repository,t.modelReady,t.checkCommands,t.enterGoal,t.mode,t.tracking])
  let open = $derived(expanded ?? (!report?.ready || !report.repository || !tasks.length))
  let query = $derived('?project='+encodeURIComponent(project))
  $effect(() => {
    refresh; configRevision
    let stale = false
    checking = true
    error = ''
    api<Readiness>('readiness'+query+'&desktop=1').then(data => {
      if (!stale) { report = data; if (!data.ready || !data.repository) expanded = true }
    }).catch(e => { if (!stale) { report = undefined; error = errorText(t,e); expanded = true } })
      .finally(() => { if (!stale) checking = false })
    return () => {stale = true}
  })
  $effect(() => {
    if (focus) expanded = true
  })
  let pages = $derived.by(() => { project; refresh; return queueWindow() })
  $effect(() => {
    pages
    loading = more = false
    tasks = []
  })
  function show(result: {tasks:Task[], more:boolean}) {
    tasks = result.tasks
    more = result.more
    queueError = ''
    if (!tasks.length && !active) expanded = true
  }
  $effect(() => {
    revision
    const window = pages
    let stale = false, retry:ReturnType<typeof setTimeout>
    api<Queue>('desktop/queue'+query+window.headQuery()).then(page => {
      if (!stale) show(window.receive(page))
    }).catch(e => {
      if (!stale) {
        queueError = errorText(t,e)
        retry = setTimeout(() => refresh++, 15000)
      }
    })
    return () => { stale = true; clearTimeout(retry) }
  })
  async function loadMore() {
    if (loading) return
    const window = pages, next = window.next()
    if (!next) return
    loading = true
    try {
      const page = await api<Queue>('desktop/queue'+query+next)
      if (window === pages) show(window.receive(page, true))
    } catch (e) {
      if (window !== pages) return
      if (e instanceof RequestError && e.status === 400) refresh++
      else queueError = errorText(t,e)
    } finally { if (window === pages) loading = false }
  }
  const label = (key:string) => t[key as keyof Words] || key
</script>
<section class="cockpit instrument">
  <div class="heading">
    <button class="quiet" aria-expanded={open} onclick={() => expanded = !open}>
      {open ? '⌄' : '›'}　{t.queue} · {tasks.length}{more ? '+' : ''}
    </button>
    <small class:verified={report?.ready && report.repository}>{t.firstRun} · {steps.filter(Boolean).length} / 6</small>
    <button disabled={checking} onclick={() => refresh++}>↻ {checking ? t.wait : t.refreshChecks}</button>
  </div>
  {#if open}
    <ol class="steps">
      {#each labels as name,i}
        <li class:done={steps[i]} title={i === 4 ? paused ? features.single ? t.once : t.queueOnly : t.continuous : name}><span>{steps[i] ? '✓' : '0'+(i+1)}</span>
          {#if i === 1}<button class="quiet" disabled={!discoveryReady} onclick={onModel}>{name} ↗</button>
          {:else if i === 3 || i === 4}<button class="quiet" onclick={onGoal}>{name} ↗</button>
          {:else}{name}{/if}
        </li>
      {/each}
    </ol>
    {#if error || queueError}<p role="alert">{error || queueError}</p>{/if}
    {#if report}
      {#if !report.repository}<p role="alert">{t.projectError}</p>{/if}
      {#if !modelsReady}<p class="warning">{t.model_unavailable}　<button disabled={!discoveryReady} onclick={onModel}>{t.models}</button></p>{/if}
      {#if !report.checks.length}<p class="warning">{t.checkHint}</p>{/if}
      <details>
        <summary>{t.checkCommands} · {report.checks.length}　{report.checks.length ? report.execution_verified ? t.verifiedChecks : t.detectedChecks : t.missing_checks}
          {#each report.items.filter(r => !r.ready && !['model','checks'].includes(r.code)) as row}
            <span class="warning"> · {row.reason || row.code}</span>
          {/each}
        </summary>
        {#each report.checks as check}<pre>{check.cwd || '.'}　{check.argv.join(' ')}</pre>{/each}
        {#each report.items as item}<p class:warning={!item.ready}>{item.role || item.code} · {item.detail}</p>{/each}
      </details>
    {/if}
    <div class="task-list">
      {#each tasks as task (task.id)}
        <button class="task" aria-pressed={focus === task.id} onclick={() => onTask(task)}>
          <span>{task.title}</span><small>{label(task.state)}{features.single && task.run_once ? ' · '+t.once : ''}</small>
          <small>{waitReasons(task,report).map(r => r === 'running' ? t.runningWait : label(r)).join(' · ')}
            {task.dependency || ''} {task.reasons.includes('backoff') ? new Date(task.available*1000).toLocaleString() : ''}</small>
        </button>
      {:else}{#if !queueError}<p>{t.noTasks} <button onclick={onGoal}>{t.enterGoal} ↗</button></p>{/if}{/each}
    </div>
    {#if more}<button disabled={loading} onclick={loadMore}>{loading ? t.wait : t.loadMore}</button>{/if}
  {/if}
</section>
