<script lang="ts">
  import { onMount, tick } from 'svelte'
  import ModelOnboarding from './components/ModelOnboarding.svelte'
  import ProjectDropzone from './components/ProjectDropzone.svelte'
  import ExecutionTape from './components/ExecutionTape.svelte'
  import LineageFilm from './components/LineageFilm.svelte'
  import RepoSection from './components/RepoSection.svelte'
  import RoutingGauge from './components/RoutingGauge.svelte'
  import DiagnosticsDialog from './components/DiagnosticsDialog.svelte'
  import UpdateDialog from './components/UpdateDialog.svelte'
  import { inboxNotifications, notificationPriority } from './lib/notifications'
  import CommandPalette from './components/CommandPalette.svelte'
  import QuickSwitch from './components/QuickSwitch.svelte'
  import InboxPanel from './components/InboxPanel.svelte'
  import TaskQueueBar from './components/TaskQueueBar.svelte'
  import TaskDetail from './components/TaskDetail.svelte'
  import DiffReview from './components/DiffReview.svelte'
  import { capabilities, coalesce, discoverModels, inboxTarget, needsRefresh, runPath, type Task } from './lib/workflows'
  import { native, localPathsAllowed, runtimeInfo, switchRuntime, type RuntimeInfo } from './lib/api'
  import Icon from './components/Icon.svelte'
  import { api, consolePath, follow, nativeLanguage, syncTray, RequestError, type EventCursor, type FeedStatus } from './lib/api'
  import { languages, errorText, type Language } from './lib/i18n'
  import { presets, type Discovery, type Gateway, type Workspace } from './lib/models'
  import { stages, type Command, type Stage, type Summary, type Priority } from './lib/stages'
  import type { Run } from './lib/tape'

  let language = $state<Language>(localStorage.getItem('vernier.language') === 'en' ? 'en' : 'zh')
  let light = $state(localStorage.getItem('vernier.theme') === 'light')
  let t = $derived(languages[language])
  let workspace = $state<Workspace>(), summary = $state<Summary>()
  let loaded = $derived(!!workspace)
  let discovery = $state<Discovery>({configured:true, items:[]}), discovering = $state(true)
  let features = $state(capabilities()), discoveryReady = $derived(!discovering && !discovery.unavailable)
  let initialGateway = $state<Gateway>()
  let onboarding = $state(true), drawer = $state(false), problem = $state(''), online = $state(false)
  let project = $state(''), stage = $state<Stage>('tape'), node = $state('')
  let selected = $derived(workspace?.projects.find(p => p.id === project))
  let active = $derived((selected?.config || workspace?.config)?.models.implementation)
  let run = $state<Run>(), pinned = $state(''), gap = $state(false), revision = $state(0)
  let detailError = $state(''), summaryError = $state(''), status = $state<FeedStatus>('connecting')
  let live = $derived(online && !!selected && !onboarding && status === 'live')
  let runs = $derived(workspace?.runs.filter(r => r.project === project) ?? [])
  let windowLength = $derived(runs.slice(0,24).reduce((max,r) => Math.max(max,(r.ended ?? r.started)-r.started), 1))
  let info = $state<RuntimeInfo>({}), reviewId = $state(''), taskId = $state(''), focusTask = $state('')
  let outside = $state<Workspace['runs'][number]>(), tapeRevision = $state(0), stageRevision = $state(0)
  let current = $derived(focusTask ? runs.find(r => r.task === focusTask) :
    runs.find(r => r.id === pinned) || (pinned && outside?.id === pinned ? outside : undefined)
    || runs.find(r => r.ended == null) || runs[0])
  let currentId = $derived(current?.id)
  let count = $derived(summary?.priority_counts ? Object.values(summary.priority_counts).reduce((sum,n) => sum+n,0)
    : summary?.priorities.length)
  let menu: CommandPalette, quick = $state<QuickSwitch>()!, inbox = $state<InboxPanel>()!
  let requestRefresh = $state<() => void>(() => {})
  let version = 0, navigation = 0, discoveryVersion = 0
  let instance: HTMLDialogElement
  let target = $state('local'), address = $state(''), switching = $state(false), connectionError = $state('')
  let notice = $state(''), closingApp = $state(false)
  let diagnostics:DiagnosticsDialog, updates = $state<UpdateDialog>()
  const notifyInbox = inboxNotifications()
  let connection = $derived(info.mode === 'browser' ? t.browser : !info.connected ? t.offline :
    localPathsAllowed(info) ? t.local : info.scope?.startsWith('ssh:') ? t.ssh : t.remote)
  const macDesktop = native() && /Mac/.test(navigator.platform)
  const title = (row: Workspace['runs'][number]) => row.task_title || workspace?.tasks.find(task => task.id === row.task)?.title || row.id
  const readState = (id: string) => api<Workspace>('state?sections=core&desktop=1&limit=100&project=' + encodeURIComponent(id))
  function show(next: Stage, focus = '') {
    onboarding = drawer = false
    stage = next
    node = focus
  }
  function openProject(id: string) {
    if (project !== id) {
      navigation++
      focusTask = reviewId = taskId = ''
      outside = undefined
      summary = run = undefined
      pinned = node = summaryError = detailError = ''
      status = 'connecting'
      gap = false
    }
    project = id
    show(stage)
  }
  function selectRun(id:string) {
    navigation++
    focusTask = ''
    pinned = id
    show('tape')
  }
  function submitted(id:string) {
    selectRun('')
    focusTask = id
    notice = t.goalSaved
  }
  async function inspectTask(id:string, review=false, fallbackTitle='') {
    const ticket = ++navigation, owner = project
    try {
      const history = await api<{runs:Workspace['runs']}>('task-runs?'+new URLSearchParams({project:owner,task:id,limit:'1'}))
      if (navigation !== ticket || owner !== project) return
      const row = history.runs[0]
      if (!row) { taskId = id; return }
      outside = {...row,task_title:fallbackTitle}
      selectRun(row.id)
      if (review || row.state === 'awaiting_approval') reviewId = row.id
    } catch (e) { if (ticket === navigation) notice = errorText(t,e) }
  }
  function selectTask(task:Task) {
    if (['queued','failed','interrupted','insufficient_evidence'].includes(task.state) || !task.run) {navigation++; taskId = task.id; return}
    void inspectTask(task.id,['awaiting_approval','pr_open','blocked'].includes(task.state),task.title)
  }
  function pick(item: Priority) {
    if (item.settlement_code) {navigation++; taskId = item.id; return}
    const target = inboxTarget(item)
    if (target.stage === 'lineage') {
      navigation++
      show('lineage',target.node)
    } else if (target.run) {
      selectRun(target.run)
      reviewId = target.run
    } else if (target.task) void inspectTask(target.task,target.review || item.kind === 'blocked',item.title)
  }
  async function connectInstance() {
    if (switching) return
    switching = true
    connectionError = ''
    try { await switchRuntime(target,address) }
    catch {connectionError = t.instanceError; switching = false}
    finally {address = ''}
  }
  function command(event:Event) {
    if (closingApp) return
    const name = (event as CustomEvent).detail?.command
    if (name === 'check-update') updates?.open()
    if (name === 'export-diagnostics') diagnostics.open()
  }
  async function notification(event:Event) {
    const data = (event as CustomEvent).detail
    if (!data?.project || closingApp) return
    const ticket = ++navigation
    if (!workspace?.projects.some(p => p.id === data.project)) await load()
    if (ticket !== navigation || !workspace?.projects.some(p => p.id === data.project)) return
    reviewId = taskId = ''
    openProject(data.project)
    const target = navigation
    await tick()
    if (target !== navigation || project !== data.project) return
    if (data.kind && data.id) pick(data)
    else if (data.run) {
      const value = await api<Run>(runPath(data.run))
      if (target !== navigation || value.project !== project || project !== data.project) return
      outside = value
      selectRun(value.id)
      if (value.state === 'awaiting_approval') reviewId = value.id
    } else if (data.task) {
      const items = summary?.project === project ? summary :
        await api<Pick<Summary,'project'|'priorities'>>('observatory/inbox?project='+encodeURIComponent(project)).catch(() => undefined)
      if (target !== navigation || project !== data.project) return
      const item = notificationPriority(items,project,data.task)
      if (item) pick(item)
      else await inspectTask(data.task)
    } else inbox?.open()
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
    if (features.preview) list.push({label:t.newProject,group:t.projects,run:() => openProject('')})
    if (discoveryReady) {
      for (const p of presets) list.push({label:t[p],group:t.presets,keywords:p,run:() => quick.open(p)})
      list.push({label:t.models,group:t.engine,run:() => quick.open()})
    }
    list.push({label:t.exportDiagnostics,group:t.commands,keywords:'export-diagnostics',run:() => diagnostics.open()})
    if (native()) list.push({label:t.checkUpdate,group:t.commands,keywords:'check-update',run:() => updates?.open()})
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
    document.title = t.brand
    localStorage.setItem('vernier.language', language)
    localStorage.setItem('vernier.theme', light ? 'light' : 'dark')
    nativeLanguage(language)
  })
  async function readFeatures() {
    const contract = await api<{descriptor?:{capabilities?:string[]}}>('contract').catch(() => undefined)
    features = capabilities(contract?.descriptor?.capabilities)
  }
  async function discover(force=false) {
    const ticket = ++discoveryVersion
    discovering = true
    const result = await discoverModels(force)
    if (ticket !== discoveryVersion) return
    discovery = result
    discovering = false
  }
  async function load(initial = false) {
    const ticket = ++version
    const engines = discover(!initial)
    try {
      const data = await readState(project)
      if (ticket !== version) return
      workspace = data
      online = true
      problem = ''
      if (initial) {
        project = data.selected_project || ''
        onboarding = false
      } else requestRefresh()
      await engines
      if (initial && ticket === version && !navigation && !discovery.configured &&
          !data.projects.some(p => p.overrides?.models)) onboarding = true
    } catch (e) {
      if (ticket !== version) return
      online = false
      problem = errorText(t, e)
      if (!initial) throw e
    }
  }
  onMount(() => {
    const start = runtimeInfo().then(value => {info = value; void readFeatures(); return load(true)})
      .catch(e => { problem = errorText(t,e) })
    if (!native()) return
    const notify = (event:Event) => void start.then(() => notification(event)).catch(e => notice = errorText(t,e))
    const closing = () => {closingApp = true; notice = t.shutdown}
    window.addEventListener('rsi-native-command', command)
    window.addEventListener('rsi-notification-open', notify)
    window.addEventListener('rsi-app-shutdown', closing)
    return () => {
      window.removeEventListener('rsi-native-command', command)
      window.removeEventListener('rsi-notification-open', notify)
      window.removeEventListener('rsi-app-shutdown', closing)
    }
  })
  $effect(() => {
    const id = project, setup = onboarding || !id
    if (!loaded) return
    let stopped = false, pending = 0, fetching = false
    let confirmed:EventCursor|undefined, checkingCursor = false, modelsChanged = false
    let timer: ReturnType<typeof setTimeout> | undefined
    async function refresh(level=3) {
      if (stopped) return
      if (level === 1) { tapeRevision++; return }
      if (fetching) { pending = Math.max(level,pending); return }
      fetching = true
      const acknowledge = close.beginSnapshot()
      try {
        const [data, observed] = await Promise.all([readState(id), setup || level < 3 ? undefined :
          api<Summary>('observatory/summary?project=' + encodeURIComponent(id)).catch(e => {
            if (!stopped) summaryError = e instanceof RequestError && e.status === 404 ? '' : errorText(t,e)
            return undefined
          })])
        if (stopped) return
        const previousCursor = confirmed ?? workspace?.event_cursor
        workspace = data
        if (id && data.selected_project !== id) { openProject(data.selected_project || ''); return }
        if (level === 3) {
          summary = observed
          if (native() && !closingApp && observed && observed.project === id) {
            const name = data.projects.find(p => p.id === id)?.name || ''
            const focused = document.visibilityState === 'visible' && document.hasFocus()
            void notifyInbox(data.instance || info.scope || '',observed,name,focused,t).then(ok => {
              if (!ok && !stopped && !closingApp) notice = t.notificationError
            })
          }
          if (observed || setup) summaryError = ''
          const cursor = data.event_cursor
          if (previousCursor && cursor && cursor.runtime_epoch !== previousCursor.runtime_epoch) void readFeatures()
          if (modelsChanged || (previousCursor && cursor && (cursor.global_config_revision !== previousCursor.global_config_revision ||
              cursor.config_revision !== previousCursor.config_revision))) {
            modelsChanged = false
            void discover()
          }
          if (!summaryError && (cursor || !features.cursor)) {
            confirmed = cursor
            acknowledge(cursor)
          }
          stageRevision++
        }
        revision++
        tapeRevision++
        online = true
        problem = ''
      } catch (e) {
        if (!stopped) {
          online = false
          problem = errorText(t,e)
          clearTimeout(timer)
          timer = setTimeout(() => {timer = undefined; void refresh()},3000)
        }
      } finally {
        fetching = false
        if (pending && !stopped) { const next = pending; pending = 0; void refresh(next) }
      }
    }
    const batch = coalesce(level => { if (!stopped) void refresh(level) })
    requestRefresh = () => { clearTimeout(timer); timer = undefined; void refresh() }
    const close = follow(id,(frame,repair) => {
      if (frame?.data.kind === 'models' || frame?.data.kind === 'config' || frame?.event === 'resync') modelsChanged = true
      batch.push(frame,repair)
    },(next,missing) => {status = next; gap = missing})
    const calibration = setInterval(async () => {
      if (checkingCursor || status === 'polling') return
      if (!features.cursor) {void readFeatures(); batch.push(); return}
      if (status !== 'live' || gap || summaryError || detailError) {batch.push(); return}
      checkingCursor = true
      try {
        const scope = id || workspace?.selected_project || ''
        const cursor = await api<EventCursor>('events?cursor=1&project='+encodeURIComponent(scope))
        if (!stopped && needsRefresh(confirmed,cursor)) batch.push()
      } catch {if (!stopped) batch.push()}
      finally {checkingCursor = false}
    },60000)
    void refresh()
    return () => { stopped = true; batch.stop(); clearTimeout(timer); clearInterval(calibration); close() }
  })
  $effect(() => {
    const id = currentId, owner = project
    if (!id || stage !== 'tape' || onboarding) return
    let stale = false, pending = false, fetching = false
    detailError = ''
    async function detail(identifier:string) {
      if (fetching) {pending = true; return}
      fetching = true
      try {
        const value = await api<Run>(runPath(identifier))
        if (stale || value.id !== identifier || value.project !== owner) return
        value.observed_at ??= Date.now() / 1000
        run = value
        detailError = ''
      } catch(e) {if (!stale) detailError = errorText(t,e)}
      finally {
        fetching = false
        if (!stale && pending) {pending = false; void detail(identifier)}
      }
    }
    $effect(() => {tapeRevision; void detail(id)})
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
<header data-tauri-drag-region class:mac={macDesktop}>
  <div class="brand" data-tauri-drag-region>
    <svg width="27" height="26" viewBox="0 0 27 26" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
      <path d="M2 5V19M7 5V12M12 5V16M17 5V12M22 5V19"/>
      <path stroke="var(--orange)" d="M7 22H24M12 19V25"/>
    </svg>
    <b>{t.brand}</b>
  </div>
  <button class="connection quiet" disabled={!native()} aria-label={t.instance} title={info.name || connection}
    onclick={() => {connectionError = ''; target = localPathsAllowed(info) ? 'local' : info.scope?.startsWith('ssh:') ? 'ssh' : 'remote'; instance.showModal()}}><i class:online={live && !selected?.paused} class:paused={live && selected?.paused}></i>{connection}{native() ? ' ⌄' : ''}
    {#if project && !onboarding}<span class:verified={live}>⌁ {online ? t[status] : t.offline}</span>{/if}</button>
  {#if workspace && !onboarding}
    <button class="switch" disabled={!discoveryReady} aria-label={t.models} title={t.models} onclick={() => quick.open()}>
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
<dialog bind:this={instance} aria-label={t.instance} onclose={() => address = ''} oncancel={e => {if (switching) e.preventDefault()}}>
  <form onsubmit={e => {e.preventDefault(); void connectInstance()}}>
    <h2>{t.instance}</h2>
    <p>{connection} · {info.name || ''}</p>
    <select bind:value={target} aria-label={t.instance} disabled={switching} onchange={() => address = ''}>
      <option value="local">{t.local}</option><option value="remote">{t.remote}</option><option value="ssh">{t.ssh}</option>
    </select>
    {#if target !== 'local'}
      <label>{t.instanceURL}<input required type="password" autocomplete="off" bind:value={address}
        placeholder={target === 'ssh' ? 'http://127.0.0.1:…/?token=…' : 'https://…/?token=…'}/></label>
    {/if}
    {#if connectionError}<p role="alert">{connectionError}</p>{/if}
    <div class="actions"><button type="button" disabled={switching} onclick={() => instance.close()}>{t.cancel}</button>
      <button class="primary" disabled={switching}>{switching ? t.wait : t.change}</button></div>
  </form>
</dialog>
{#if notice}
  <div class="runtime-notice" role="status">{notice}
    <button class="quiet" aria-label={t.close} onclick={() => notice = ''}>×</button>
  </div>
{/if}
{#if discovery.unavailable || problem}
  <div class="notice" role="alert">{problem || (discovery.unavailable === 'missing' ? t.legacy : t.discoveryFailed)} <a href={consolePath()}>{t.console} ↗</a>
    {#if problem}<button onclick={() => location.reload()}>{t.reload}</button>
    {:else}<button disabled={discovering} onclick={() => discover(true)}>{t.retry}</button>{/if}</div>
{/if}
{#if !workspace}
  {#if !problem}<p class="loading">{t.loading}</p>{/if}
{:else}
  <QuickSwitch bind:this={quick} {t} {discovery} {workspace} {project} onChange={() => load()} setup={item => { initialGateway = item; onboarding = true }}/>
  {#if onboarding}
    <main>
      <ModelOnboarding {t} initial={initialGateway} {discovery} config={workspace.config} revision={workspace.global_config_revision} onSaved={async () => {await load(); openProject(project || workspace?.selected_project || '')}} onRefresh={() => load()}/>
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
        <button class="new" title={t.newProject} aria-label={t.newProject} disabled={!features.preview} onclick={() => openProject('')}><Icon name="plus"/><span>{t.newProject}</span></button>
        <a class="console" href={consolePath()} title={t.consoleHint} aria-label={t.console}><Icon name="console"/><span>{t.console} ↗</span></a>
      </nav>
      <main>
      {#key project}
        {#if !project}
          {#if features.preview}<ProjectDropzone {t} local={localPathsAllowed(info)} onAdded={openProject}/>
          {:else}<a href={consolePath()}>{t.console} ↗</a>{/if}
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
            <InboxPanel bind:this={inbox} {t} {features} project={selected} items={summary?.priorities} {count} onChange={requestRefresh} onPick={pick} onGoal={submitted}/>
            {#if features.queue}
              <TaskQueueBar {t} {features} {discoveryReady} {project} {revision} configRevision={workspace.config_revision+'-'+workspace.global_config_revision}
                active={!!current} paused={!!selected.paused} {live} focus={focusTask} onModel={() => quick.open()} onGoal={() => inbox.open('goal')} onTask={selectTask}/>
            {/if}
            {#if taskId}
              {#key taskId}<TaskDetail {t} {features} id={taskId} {project} onClose={() => taskId = ''} onChange={requestRefresh}/>{/key}
            {/if}
            {#if reviewId}
              {#key reviewId}<DiffReview {t} {features} id={reviewId} {project} paused={selected.paused} onClose={() => reviewId = ''} onChange={requestRefresh}/>{/key}
            {/if}
            {#key stage}
            <div class="stage-surface">
            {#if stage === 'tape'}
              {#if detailError}<p role="alert">{detailError} <button onclick={requestRefresh}>{t.retry}</button></p>{/if}
              {#key current?.id}
                <ExecutionTape {t} run={run?.id === current?.id ? run : undefined} status={online ? status : 'polling'} signal={live && (!selected.paused || current?.ended === null)} title={current ? title(current) : ''} gap={gap || !online} onNext={() => inbox.open()}
                  onReview={id => reviewId = id} onDraft={id => show('lineage','draft:'+id)}/>
              {/key}
              <div class="heading"><h3>{t.recent}</h3>{#if pinned || focusTask}<button class="quiet" onclick={() => selectRun('')}>{t.liveRun} ↗</button>{/if}</div>
              <div class="recent">
                {#each runs.slice(0,24) as row}
                  {@const length = row.ended != null ? Math.max(0,row.ended-row.started) : undefined}
                  <button aria-pressed={current?.id === row.id} onclick={() => selectRun(row.id)} title={title(row)}>
                    <b>{title(row)}</b><i class:warning={row.state === 'failed'} class:live={row.ended == null}
                      style:width={length === undefined ? '100%' : 100*length/windowLength+'%'}></i>
                    <small>{t[row.state as keyof typeof t] || row.state} · {length == null ? t.running : length.toFixed(1)+' s'}</small>
                  </button>
                {:else}<small>{t.noRun}</small>{/each}
              </div>
            {:else if stage === 'lineage'}
              <LineageFilm {t} {project} revision={stageRevision} brief={summary?.sleep_consolidation} initial={node} onChange={requestRefresh}/>
            {:else if stage === 'repo'}
              <RepoSection {t} {project} revision={stageRevision}/>
            {:else}
              <RoutingGauge {t} project={selected} {discovery} revision={stageRevision} {summary}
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
<DiagnosticsDialog bind:this={diagnostics} {t}/>
{#if native() && !closingApp}<UpdateDialog bind:this={updates} {t} {info} macOS={macDesktop}/>{/if}
<CommandPalette bind:this={menu} {t} commands={actions}/>
