<script lang="ts">
  import { onMount, tick } from 'svelte'
  import ModelOnboarding from './components/ModelOnboarding.svelte'
  import ProjectDropzone from './components/ProjectDropzone.svelte'
  import ExecutionTape from './components/ExecutionTape.svelte'
  import LineageFilm from './components/LineageFilm.svelte'
  import RepoSection from './components/RepoSection.svelte'
  import RoutingGauge from './components/RoutingGauge.svelte'
  import CommandPalette from './components/CommandPalette.svelte'
  import QuickSwitch from './components/QuickSwitch.svelte'
  import InboxPanel from './components/InboxPanel.svelte'
  import Icon from './components/Icon.svelte'
  import { api, consolePath, follow, nativeLanguage, syncTray, RequestError, type FeedStatus } from './lib/api'
  import { languages, errorText, type Language } from './lib/i18n'
  import { presets, type Discovery, type Workspace } from './lib/models'
  import { stages, type Command, type Stage, type Summary, type Priority } from './lib/stages'
  import type { Run } from './lib/tape'

  let language = $state<Language>(localStorage.getItem('vernier.language') === 'en' ? 'en' : 'zh')
  let light = $state(localStorage.getItem('vernier.theme') === 'light')
  let t = $derived(languages[language])
  let workspace = $state<Workspace>(), discovery = $state<Discovery>(), summary = $state<Summary>()
  let onboarding = $state(true), drawer = $state(false), problem = $state(''), online = $state(false)
  let project = $state(''), stage = $state<Stage>('tape'), node = $state('')
  let selected = $derived(workspace?.projects.find(p => p.id === project))
  let active = $derived((selected?.config || workspace?.config)?.models.implementation)
  let run = $state<Run>(), pinned = $state(''), gap = $state(false), revision = $state(0)
  let detailError = $state(''), summaryError = $state(''), status = $state<FeedStatus>('connecting')
  let live = $derived(online && !!selected && !onboarding && status === 'live')
  let runs = $derived(workspace?.runs.filter(r => r.project === project) ?? [])
  let windowLength = $derived(runs.slice(0,24).reduce((max,r) => Math.max(max,(r.ended ?? r.started)-r.started), 1))
  let current = $derived(runs.find(r => r.id === pinned) || runs.find(r => r.ended == null) || runs[0])
  let count = $derived(summary?.priority_counts ? Object.values(summary.priority_counts).reduce((sum,n) => sum+n,0)
    : summary?.priorities.length)
  let menu: CommandPalette, quick = $state<QuickSwitch>()!, inbox = $state<InboxPanel>()!
  let requestRefresh = $state<() => void>(() => {})
  let version = 0
  const title = (row: Workspace['runs'][number]) => row.task_title || workspace?.tasks.find(task => task.id === row.task)?.title || row.id
  const readState = (id: string) => api<Workspace>('state?sections=core&limit=100&project=' + encodeURIComponent(id))
  function show(next: Stage, focus = '') {
    onboarding = drawer = false
    stage = next
    node = focus
  }
  function openProject(id: string) {
    if (project !== id) {
      summary = run = undefined
      pinned = node = summaryError = detailError = ''
      status = 'connecting'
      gap = false
    }
    project = id
    show(stage)
  }
  function pick(item: Priority) {
    if (item.kind === 'pending_learning') show('lineage','draft:'+item.id)
    else if (item.kind === 'needs_reverify') show('lineage','knowledge:'+item.id)
    else {
      const target = runs.find(row => item.kind === 'human_takeover' ? row.id === item.id : row.task === item.id)
      if (target) {pinned = target.id; show('tape')}
      else location.assign(consolePath())
    }
  }
  const actions = $derived.by(() => {
    const list: Command[] = []
    if (project) {
      for (const name of stages) list.push({label:t[name], group:t.observe, keywords:name, run:() => show(name)})
      for (const [mode,label] of [['',t.inbox],['goal',t.newGoal],['pause',selected?.paused ? t.resume : t.pause]]) {
        list.push({label,group:selected?.name || t.projects,keywords:mode,run:async () => {
          onboarding = drawer = false
          await tick()
          inbox?.open(mode)
        }})
      }
    }
    for (const p of workspace?.projects || []) list.push({label:p.name,group:t.projects,keywords:p.path,run:() => openProject(p.id)})
    if (discovery && !discovery.legacy) {
      list.push({label:t.newProject,group:t.projects,run:() => openProject('')})
      for (const p of presets) list.push({label:t[p],group:t.presets,keywords:p,run:() => quick.open(p)})
      list.push({label:t.models,group:t.engine,run:() => quick.open()})
    }
    list.push({label:light ? t.dark : t.light,group:t.commands,run:() => light = !light},
      {label:t.language,group:t.commands,run:() => language = language === 'en' ? 'zh' : 'en'},
      {label:t.console,group:t.commands,keywords:t.consoleHint,run:() => location.assign(consolePath())})
    return list
  })
  function shortcut(event: KeyboardEvent) {
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
      event.preventDefault()
      if (!event.repeat) menu.toggle()
    } else if (event.key === 'Escape') drawer = false
  }
  $effect(() => {
    document.documentElement.lang = language === 'zh' ? 'zh-CN' : 'en'
    document.documentElement.dataset.theme = light ? 'light' : 'dark'
    document.title = t.brand + ' · Adaptive RSI'
    localStorage.setItem('vernier.language', language)
    localStorage.setItem('vernier.theme', light ? 'light' : 'dark')
    nativeLanguage(language)
  })
  async function load(initial = false) {
    const ticket = ++version
    try {
      const enginesRequest = api<Discovery>('models/discover' + (initial ? '' : '?force=1')).catch(error => {
        if (error instanceof RequestError && error.status === 404) return { configured: true, items: [], legacy: true }
        throw error
      })
      const [data, engines] = await Promise.all([readState(project), enginesRequest])
      if (ticket !== version) return
      workspace = data
      discovery = engines
      online = true
      problem = ''
      if (initial) {
        project = data.selected_project || ''
        onboarding = !engines.configured && !data.projects.some(p => p.overrides?.models)
      } else requestRefresh()
    } catch (e) {
      online = false
      problem = errorText(t, e)
      if (!initial) throw e
    }
  }
  onMount(() => { void load(true) })
  $effect(() => {
    const id = project, legacy = discovery?.legacy
    if (onboarding || !id) return
    let stopped = false, pending = false, fetching = false
    let timer: ReturnType<typeof setTimeout> | undefined
    async function refresh() {
      if (stopped) return
      if (fetching) { pending = true; return }
      fetching = true
      try {
        const [data, observed] = await Promise.all([readState(id), legacy ? undefined :
          api<Summary>('observatory/summary?project=' + encodeURIComponent(id)).catch(e => {
            if (!stopped) summaryError = errorText(t,e)
            return undefined
          })])
        if (stopped) return
        workspace = data
        if (data.selected_project !== id) { openProject(data.selected_project || ''); return }
        summary = observed
        if (observed) summaryError = ''
        revision++
        online = true
        problem = ''
      } catch (e) {
        if (!stopped) {
          online = false
          problem = errorText(t,e)
          gap = true
          timer = setTimeout(() => {timer = undefined; void refresh()},3000)
        }
      } finally {
        fetching = false
        if (pending && !stopped) { pending = false; schedule() }
      }
    }
    function schedule() {
      if (fetching) { pending = true; return }
      if (!stopped && !timer) timer = setTimeout(() => { timer = undefined; void refresh() }, 200)
    }
    requestRefresh = () => { clearTimeout(timer); timer = undefined; void refresh() }
    const close = follow(id,schedule,(next,missing) => {status = next; gap = missing})
    void refresh()
    return () => { stopped = true; clearTimeout(timer); close() }
  })
  $effect(() => {
    const id = current?.id
    revision
    if (!id || stage !== 'tape' || onboarding) return
    let stale = false
    api<Run>('run?tools=1&id=' + encodeURIComponent(id)).then(value => {
      if (stale || value.id !== id) return
      value.observed_at ??= Date.now() / 1000
      run = value
      detailError = ''
    }).catch(e => {if (!stale) detailError = errorText(t,e)})
    return () => {stale = true}
  })
  $effect(() => {
    const latest = runs.filter(r => r.ended != null).sort((a,b) => b.ended! - a.ended!)[0]
    void syncTray(runs.filter(r => r.ended == null).length,
      summary?.priority_counts?.human_takeover ?? summary?.priorities.filter(p => p.kind === 'human_takeover').length ?? 0,
      latest?.state || '', online && !!summary).catch(() => {})
  })
</script>
<svelte:window onkeydown={shortcut}/>
<header>
  <div class="brand">
    <svg width="27" height="26" viewBox="0 0 27 26" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
      <path d="M2 5V19M7 5V12M12 5V16M17 5V12M22 5V19"/>
      <path stroke="var(--orange)" d="M7 22H24M12 19V25"/>
    </svg>
    <b>{t.brand}</b><span>Adaptive RSI</span>
  </div>
  <div class="connection"><i class:online={live && !selected?.paused} class:paused={live && selected?.paused}></i>{t.runtime} · {online ? t.online : t.offline}
    {#if project && !onboarding}<span class:verified={live}>⌁ {online ? t[status] : t.offline}</span>{/if}</div>
  {#if workspace && !onboarding}
    <button class="switch" disabled={discovery?.legacy} aria-label={t.models} title={t.models} onclick={() => quick.open()}>
      <Icon name="model" size={16}/><b>{active?.model || t.models}</b>⌄
    </button>
  {:else if workspace && (discovery?.configured || workspace.projects.length)}
    <button class="quiet" onclick={() => openProject(project)}>‹ {t.back}</button>
  {/if}
  <div class="controls">
    <button onclick={() => menu.toggle()} aria-label={t.commands}><kbd>⌘K</kbd></button>
    <button onclick={() => language = language === 'zh' ? 'en' : 'zh'}>{t.language}</button>
    <button class="theme" aria-label={light ? t.dark : t.light} onclick={() => light = !light}><Icon name={light ? 'moon' : 'sun'}/></button>
  </div>
</header>
{#if discovery?.legacy || problem}
  <div class="notice" role="alert">{problem || t.legacy} <a href={consolePath()}>{t.console} ↗</a>
    {#if problem}<button onclick={() => location.reload()}>{t.reload}</button>{/if}</div>
{/if}
{#if !workspace || !discovery}
  {#if !problem}<p class="loading">{t.loading}</p>{/if}
{:else}
  <QuickSwitch bind:this={quick} {t} {discovery} {workspace} {project} onChange={() => load()} setup={() => onboarding = true}/>
  {#if onboarding}
    <main>
      <ModelOnboarding {t} {discovery} config={workspace.config} revision={workspace.global_config_revision} onSaved={async () => {await load(); openProject(project || workspace?.selected_project || '')}} onRefresh={() => load()}/>
      <a class="setup-console" href={consolePath()}>{t.console} ↗</a>
    </main>
  {:else}
    <div class="workspace">
      {#if drawer}<button class="shade" aria-label={t.close} onclick={() => drawer = false}></button>{/if}
      <nav aria-label={t.projects} class:drawer>
        <button class="rail-toggle" aria-label={t.toggleNav} aria-expanded={drawer} onclick={() => drawer = !drawer}><Icon name="panel"/><span>{t.projects}</span></button>
        <button class="inbox" disabled={!selected} title={t.inbox} aria-label={t.inbox} onclick={() => { drawer = false; inbox.open() }}>
          <Icon name="inbox"/><span>{t.inbox}</span><b>{count ?? '—'}</b>
        </button>
        <h2>{t.observe}</h2>
        <div class="stage-list">
          {#if project}<div class="rail-marker" style:transform={'translateY('+stages.indexOf(stage)*100+'%)'}></div>{/if}
        {#each stages as name}
          <button class:active={!!project && stage === name} disabled={!project} aria-label={t[name]} title={t[name]}
            onclick={() => show(name)}><Icon {name}/><span>{t[name]}</span></button>
        {/each}
        </div>
        <h2>{t.projects}</h2>
        <div class="project-list">
          {#each workspace.projects as item}
            <button class:active={item.id === project} title={item.name+' · '+item.path} aria-label={item.name} onclick={() => openProject(item.id)}>
              <Icon name="folder"/><span>{item.name}</span><i class:online={!item.paused}></i>
            </button>
          {/each}
        </div>
        <button class="new" title={t.newProject} aria-label={t.newProject} disabled={discovery.legacy} onclick={() => openProject('')}><Icon name="plus"/><span>{t.newProject}</span></button>
        <a class="console" href={consolePath()} title={t.consoleHint} aria-label={t.console}><Icon name="console"/><span>{t.console} ↗</span></a>
      </nav>
      <main>
      {#key project}
        {#if !project}
          {#if !discovery.legacy}<ProjectDropzone {t} onAdded={openProject}/>{/if}
        {:else}
          <div class="project-title">
            <h1>{t[stage]}</h1><span class="slash">/</span><b title={selected?.path}>{selected?.name || t.loading}</b>
            {#if selected}
              <button class="tag" onclick={() => inbox.open('pause')}>{selected.paused ? 'Ⅱ '+t.paused : '▷ '+t.active}</button>
              <button class="goal" onclick={() => inbox.open('goal')}><Icon name="plus" size={15}/>{t.newGoal}</button>
            {/if}
          </div>
          {#if summaryError}<p role="alert">{summaryError} <button onclick={requestRefresh}>{t.retry}</button></p>{/if}
          {#if selected}
            <InboxPanel bind:this={inbox} {t} project={selected} items={summary?.priorities} {count} onChange={requestRefresh} onPick={pick}/>
            {#key stage}
            <div class="stage-surface">
            {#if stage === 'tape'}
              {#if detailError}<p role="alert">{detailError} <button onclick={requestRefresh}>{t.retry}</button></p>{/if}
              {#key current?.id}
                <ExecutionTape {t} run={run?.id === current?.id ? run : undefined} status={online ? status : 'polling'} signal={live && !selected.paused} title={current ? title(current) : ''} {gap} onNext={() => inbox.open()}/>
              {/key}
              <div class="heading"><h3>{t.recent}</h3>{#if pinned}<button class="quiet" onclick={() => pinned = ''}>{t.liveRun} ↗</button>{/if}</div>
              <div class="recent">
                {#each runs.slice(0,24) as row}
                  {@const length = row.ended != null ? Math.max(0,row.ended-row.started) : undefined}
                  <button aria-pressed={current?.id === row.id} onclick={() => pinned = row.id} title={title(row)}>
                    <b>{title(row)}</b><i class:warning={row.state === 'failed'} class:live={row.ended == null}
                      style:width={length === undefined ? '100%' : 100*length/windowLength+'%'}></i>
                    <small>{t[row.state as keyof typeof t] || row.state} · {length == null ? t.running : length.toFixed(1)+' s'}</small>
                  </button>
                {:else}<small>{t.noRun}</small>{/each}
              </div>
            {:else if stage === 'lineage'}
              <LineageFilm {t} {project} {revision} brief={summary?.sleep_consolidation} initial={node} onChange={requestRefresh}/>
            {:else if stage === 'repo'}
              <RepoSection {t} {project} {revision}/>
            {:else}
              <RoutingGauge {t} project={selected} {discovery} {revision} {summary}
                switchTo={(role,provider,model) => quick.open(undefined,role,provider,model)}/>
            {/if}
            </div>
            {/key}
          {:else}<p>{t.loading}</p>{/if}
        {/if}
      {/key}
      </main>
    </div>
  {/if}
{/if}
<CommandPalette bind:this={menu} {t} commands={actions}/>
