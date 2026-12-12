<script lang="ts">
  import { api } from '../lib/api'
  import { errorText, type Words } from '../lib/i18n'
  import { matrix, layers, type Layer, type Repo } from '../lib/stages'
  let {t, project, revision}: {t: Words, project: string, revision: number} = $props()
  let repo = $state<Repo>(), key = $state<Layer>('git_activity'), directory = $state('')
  let problem = $state(''), retry = $state(0)
  let cells = $derived(repo ? matrix(repo,key) : [])
  let layer = $derived(repo?.layers[key])
  let expanded = $derived(cells.find(m => m.module === directory))
  $effect(() => {
    revision; retry
    let stale = false
    api<Repo>('observatory/repo-map?project='+encodeURIComponent(project)).then(value => {
      if (!stale) {repo = value; problem = ''}
    }).catch(e => { if (!stale) problem = errorText(t,e) })
    return () => {stale = true}
  })
</script>
<section class="instrument section-map">
  <div class="heading"><h2>{t.repoHint}</h2><code>{repo?.repository_sha?.slice(0,10) || '—'}</code></div>
  <div class="segmented">
    {#each layers as layerName}
      <button aria-pressed={key === layerName} onclick={() => key = layerName}>{t[layerName]}</button>
    {/each}
  </div>
  {#if problem}<p role="alert">{problem} <button onclick={() => retry++}>{t.retry}</button></p>{/if}
  {#if repo && layer}
    <div class="legend"><span>{t.directories}　{cells.length}</span><span>{t.files}　{cells.reduce((a,m) => a+m.files.length,0)}</span>
      <span>{t[key]}　{layer.available ? layer.count : '—'}</span>
      {#if key === 'git_activity'}<small>{t.commitLimit} {repo.git_commit_limit}</small>{/if}
    </div>
    {#if !layer.available}<p class="hatched missing">{layer.reason === 'git_unavailable' ? t.noGit : t.unavailable}</p>{/if}
    <div class="matrix" class:failure-map={key === 'confirmed_defects'}>
      {#each cells as cell (cell.module)}
        <button class:hatched={cell.hatched} class:large={cell.files.length > 15}
          style:--heat={(cell.intensity ?? 0) * .42} aria-pressed={directory === cell.module}
          onclick={() => directory = cell.module === directory ? '' : cell.module}>
          <span class="heat" aria-hidden="true"></span>
          <b>{cell.module}/</b>{#key key}<strong>{cell.value ?? '—'}</strong>{/key}
          <small>{cell.files.length} {t.files}</small>
          <span class="blocks" aria-hidden="true">
            {#each cell.files.slice(0,40) as file}
              <i class:on={layer.available && file.layers[key] > 0}></i>
            {/each}
          </span>
        </button>
      {/each}
    </div>
    <div class="tree">
      {#each cells as cell (cell.module)}
        <button aria-expanded={cell.module === directory} onclick={() => directory = cell.module === directory ? '' : cell.module}>
          <span>{cell.module === directory ? '⌄' : '›'}　{cell.module}/</span>
          <small>{cell.files.length} {t.files}</small><code>{cell.value ?? '—'}</code>
        </button>
        {#if expanded === cell}
          {#each cell.files as file}
            <div><code>{file.path}</code><b>{layer.available ? file.layers[key] : '—'}</b></div>
          {/each}
        {/if}
      {/each}
    </div>
  {:else if !problem}<p>{t.loading}</p>{/if}
</section>
