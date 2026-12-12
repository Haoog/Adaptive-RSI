<script lang="ts">
  import { onMount } from 'svelte'
  import ModelOnboarding from './components/ModelOnboarding.svelte'
  import ProjectDropzone from './components/ProjectDropzone.svelte'
  import ExecutionTape from './components/ExecutionTape.svelte'
  import { api, follow, RequestError, type FeedStatus } from './lib/api'
  import { languages, errorText, type Language } from './lib/i18n'
  import type { Discovery, Workspace } from './lib/models'
  import type { Run } from './lib/tape'

  let language = $state<Language>(localStorage.getItem('vernier.language') === 'en' ? 'en' : 'zh')
  let light = $state(localStorage.getItem('vernier.theme') === 'light')
  let t = $derived(languages[language])
  let workspace = $state<Workspace>(), discovery = $state<Discovery>()
  let view = $state<'connect' | 'workspace'>('connect')
  let project = $state(''), adding = $state(false), problem = $state('')
  let selected = $derived(workspace?.projects.find(p => p.id === project))
  let active = $derived((selected?.config || workspace?.config)?.models.implementation)
  let run = $state<Run>(), title = $state(''), gap = $state(false)
  let status = $state<FeedStatus>('connecting')
  let menu: HTMLDialogElement
  let version = 0

  $effect(() => {
    document.documentElement.lang = language === 'zh' ? 'zh-CN' : 'en'
    document.documentElement.dataset.theme = light ? 'light' : 'dark'
    document.title = t.brand + ' · Adaptive RSI'
    localStorage.setItem('vernier.language', language)
    localStorage.setItem('vernier.theme', light ? 'light' : 'dark')
  })
  function shortcut(event: KeyboardEvent) {
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
      event.preventDefault()
      if (menu.open) menu.close()
      else if (!document.querySelector('dialog[open]')) menu.showModal()
    }
  }
  function openProject(id: string) {
    menu.close()
    if (view === 'workspace' && project === id && !adding && id) return
    view = 'workspace'
    project = id
    adding = !id
    run = undefined
    title = problem = ''
  }
  function switchModel() {
    menu.close()
    view = 'connect'
    problem = ''
  }
  const readState = (id: string) => api<Workspace>('state?sections=core&limit=20&project=' + encodeURIComponent(id))
  async function load(initial = false) {
    const ticket = ++version
    problem = ''
    try {
      const enginesRequest = api<Discovery>('models/discover' + (initial ? '' : '?force=1')).catch(error => {
        if (error instanceof RequestError && error.status === 404) return { configured: true, items: [], legacy: true }
        throw error
      })
      const [data, engines] = await Promise.all([readState(project), enginesRequest])
      if (ticket !== version) return
      workspace = data
      discovery = engines
      if (initial) {
        project = data.selected_project || ''
        if (engines.configured || data.projects.some(p => p.overrides?.models)) view = 'workspace'
      }
    } catch (e) {
      problem = errorText(t, e)
      if (!initial) throw e
    }
  }
  async function saved() {
    await load()
    openProject(project || workspace?.selected_project || '')
  }
  onMount(() => { void load(true) })

  $effect(() => {
    const id = project
    if (view !== 'workspace' || adding || !id) return
    let stopped = false, pending = false, fetching = false
    let timer: ReturnType<typeof setTimeout> | undefined
    async function refresh() {
      if (stopped) return
      if (fetching) { pending = true; return }
      fetching = true
      try {
        const data = await readState(id)
        if (stopped) return
        if (data.selected_project !== id) {
          workspace = data
          openProject(data.selected_project || '')
          return
        }
        const runs = data.runs.filter(row => row.project === id)
        const row = runs.find(row => row.ended == null) || runs[0]
        const detail = row ? await api<Run>('run?tools=1&id=' + encodeURIComponent(row.id)) : undefined
        if (stopped) return
        workspace = data
        if (detail) detail.observed_at ??= Date.now() / 1000
        run = detail
        title = row?.task_title || data.tasks.find(task => task.id === row?.task)?.title || row?.id || ''
        problem = ''
      } catch (e) {
        if (!stopped) {
          problem = errorText(t, e)
          gap = true
          timer = setTimeout(refresh, 3000)
        }
      } finally {
        fetching = false
        if (pending && !stopped) { pending = false; void refresh() }
      }
    }
    function schedule() {
      clearTimeout(timer)
      if (fetching) pending = true
      else if (!stopped) void refresh()
    }
    const close = follow(id, schedule, (next, missing) => { status = next; gap = missing })
    schedule()
    return () => { stopped = true; clearTimeout(timer); close() }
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
  {#if workspace && view === 'workspace'}
    <button class="switch" disabled={discovery?.legacy} title={t.models} onclick={switchModel}><span>◇</span> {active?.model || t.models}⌄</button>
  {:else if discovery?.configured || workspace?.projects.some(p => p.overrides?.models)}
    <button class="quiet" onclick={() => openProject(project)}>‹ {t.back}</button>
  {/if}
  <div class="controls">
    <button onclick={() => menu.showModal()} aria-label={t.commands}><kbd>⌘K</kbd></button>
    <button onclick={() => language = language === 'zh' ? 'en' : 'zh'}>{t.language}</button>
    <button class="theme" aria-label={light ? t.dark : t.light} onclick={() => light = !light}>{light ? '☾' : '☼'}</button>
  </div>
</header>
{#if discovery?.legacy}<div class="notice">{t.legacy}</div>{/if}
{#if problem}<div class="notice" role="alert">{problem} <button onclick={() => location.reload()}>{t.reload}</button></div>{/if}
{#if !workspace || !discovery}
  {#if !problem}<p class="loading">{t.loading}</p>{/if}
{:else if view === 'connect'}
  <main>
    <ModelOnboarding {t} {discovery} config={workspace.config} onSaved={saved} onRefresh={() => load()}/>
  </main>
{:else}
  <div class="workspace">
    <nav aria-label={t.projects}>
      <h2>{t.projects}</h2>
      {#each workspace.projects as item}
        <button class:active={!adding && item.id === project} title={item.path} onclick={() => openProject(item.id)}>
          <span>{item.paused ? 'Ⅱ' : '▷'}</span>{item.name}
        </button>
      {/each}
      <button class="new" disabled={discovery.legacy} onclick={() => openProject('')}>＋ {t.newProject}</button>
    </nav>
    <main>
      {#if adding || !project}
        {#if !discovery.legacy}<ProjectDropzone {t} onAdded={openProject}/>{/if}
      {:else}
        <div class="project-title"><h1>{selected?.name || t.projects}</h1>
          {#if selected}<span class="tag">{selected.paused ? t.paused : t.active}</span>{/if}</div>
        {#key project + run?.id}<ExecutionTape {t} {run} {status} {title} {gap}/>{/key}
      {/if}
    </main>
  </div>
{/if}
<dialog class="commands" bind:this={menu}>
  <div class="heading"><h2>{t.commands}</h2><button aria-label={t.close} onclick={() => menu.close()}>×</button></div>
  <button disabled={discovery?.legacy} onclick={switchModel}>◇ &nbsp; {t.models}</button>
  <button disabled={discovery?.legacy} onclick={() => openProject('')}>＋ &nbsp; {t.newProject}</button>
  {#each workspace?.projects ?? [] as item}
    <button onclick={() => openProject(item.id)}>› &nbsp; {item.name}</button>
  {/each}
</dialog>
