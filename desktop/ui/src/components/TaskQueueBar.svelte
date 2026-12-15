<script lang="ts">
  import { api } from '../lib/api'
  import { errorText, type Words } from '../lib/i18n'
  import { waitReasons, type Features, type Readiness, type Queue, type Task } from '../lib/workflows'
  let {t, features, discoveryReady, project, revision, configRevision, active, paused, live, focus, onModel, onGoal, onTask}: {
    features:Features, discoveryReady:boolean,
    t:Words, project:string, revision:number, configRevision:string, active:boolean, paused:boolean, live:boolean, focus:string,
    onModel:()=>void, onGoal:()=>void, onTask:(task:Task)=>void
  } = $props()
  let tasks = $state<Task[]>([]), report = $state<Readiness>()
  let error = $state(''), queueError = $state(''), refresh = $state(0), pages = $state(1)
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
  $effect(() => {
    revision; refresh
    const limit = pages, path = 'desktop/queue'+query
    let stale = false
    async function read() {
      const rows = new Map<string, Task>()
      for (let i=0; i<limit; i++) {
        const page = await api<Queue>(path+'&offset='+i*200)
        if (stale) return
        for (const row of page.tasks) rows.set(row.id,row)
        if (!page.has_more || i === limit-1) {
          tasks = Array.from(rows.values())
          if (!tasks.length && !active && !more) expanded = true
          more = page.has_more
          queueError = ''
          break
        }
      }
    }
    let retry:ReturnType<typeof setTimeout>
    void read().catch(e => {
      if (!stale) {
        queueError = errorText(t,e)
        retry = setTimeout(() => refresh++, 15000)
      }
    })
    return () => {stale = true; clearTimeout(retry)}
  })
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
    {#if more}<button onclick={() => pages++}>{t.loadMore}</button>{/if}
  {/if}
</section>
