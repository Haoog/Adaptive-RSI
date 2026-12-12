<script lang="ts">
  import { api } from '../lib/api'
  import { errorText, type Words } from '../lib/i18n'
  import { choices, roles, type Discovery, type Project, type Route } from '../lib/models'
  import { locked, metrics, roleKeys, type Role, type Center, type Summary, type Usage } from '../lib/stages'
  let {t, project, discovery, revision, summary, switchTo}: {t: Words, project: Project,
    discovery: Discovery, revision: number, summary?: Summary,
    switchTo: (role: Role, provider: string, model: string) => void} = $props()
  let center = $state<Center>(), usage = $state<Usage>(), selected = $state<Role>('planning')
  let problem = $state(''), retry = $state(0)
  let route = $derived(project.config.models[selected])
  let stats = $derived(usage && metrics(usage.summary))
  let sources = $derived(choices(discovery,project.config))
  let other = $derived(sources.flatMap(source => {
    const provider = source.provider
    if (!provider) return []
    const info = center?.providers.find(p => p.id === provider)
    const list = info?.catalog?.models || []
    const models = new Set([...source.models, ...list.filter(m => m.enabled !== false && !m.missing &&
      !['image','embedding','embeddings','audio','rerank'].includes(m.kind || '')).map(m => m.id)])
    return [...models].filter(model => !(provider === route.provider && model === route.model)).map(model => ({
      provider, model, lock:locked(source,selected,info), price:list.find(m => m.id === model)?.unit_price
    }))
  }))
  const health = (r: Route) => {
    const item = center?.providers.find(p => p.id === r.provider)
    if (!item?.health) return t.notMeasured
    if (item.credential_status === 'missing') return t.noCredential
    if (item.health.paused || (item.health.retry_at ?? 0) > Date.now()/1000) return t.cooldown
    return item.health.failures ? t.failed + ' × ' + item.health.failures : t.normal
  }
  $effect(() => {
    revision; retry
    let stale = false
    const query = '?project=' + encodeURIComponent(project.id)
    Promise.all([api<Center>('model-center'+query),api<Usage>('usage'+query)]).then(([c,u]) => {
      if (!stale) {center = c; usage = u; problem = ''}
    }).catch(e => {if (!stale) problem = errorText(t,e)})
    return () => { stale = true }
  })
</script>
<section class="instrument gauge">
  <div class="heading"><h2>{t.routeHint}</h2><small>{t.stage} · {summary?.track.current_stage || '—'}</small></div>
  {#if problem}<p role="alert">{problem} <button onclick={() => retry++}>{t.retry}</button></p>{/if}
  <div class="routes">
    {#each roleKeys as key,i}
      {@const row = project.config.models[key]}
      {@const active = summary?.track.current_stage === key}
      <button class:active aria-pressed={selected === key} onclick={() => selected = key}>
        <b>{t[roles[i]]}</b>
        <span><code>{row.model}</code><small>{row.provider} · {row.effort}</small></span>
        <span class="trace" class:bend={!!row.fallback}><i></i></span>
        <span class="fallback"><small>{row.fallback ? t.fallback : t.noFallback}</small>
          {#if row.fallback}<code>{row.fallback.model}</code><small>{row.fallback.provider} · {row.fallback.effort}</small>{/if}</span>
        <small class:verified={health(row) === t.normal}>{health(row)}</small>
      </button>
    {/each}
  </div>
  {#if stats && usage}
    <div class="heading"><h3>{t.week} · {project.name}</h3><small>{t.missingUsage}　{usage.summary.unknown_calls} / {stats.calls}</small></div>
    <div class="meters">
      {#each [[t.calls,stats.calls],['tokens',stats.tokens?.toLocaleString()], [t.firstResponse,stats.first == null ? null : stats.first+' s'],
        [t.totalTime,stats.seconds == null ? null : stats.seconds.toFixed(1)+' s'],
        [t.estimate,stats.price == null ? t.unknown : '$'+stats.price.toFixed(4)],
        [t.unknownShare,stats.missing == null ? null : (stats.missing*100).toFixed(1)+'%']] as pair}
        <div><small>{pair[0]}</small><b>{pair[1] ?? t.notMeasured}</b></div>
      {/each}
    </div>
  {/if}
  <div class="heading"><h3>{t.compare} · {t[roles[roleKeys.indexOf(selected)]]}</h3>
    <small>{project.overrides?.models?.[selected] ? t.projectRoute : t.globalRoute}</small></div>
  <p>{t.current}　<code>{route.provider} / {route.model}</code>　{t.health} · {health(route)}</p>
  {#if route.fallback}<small>{t.fallbackHint}</small>{/if}
  {#each usage?.roles.filter(r => r.role === selected) || [] as r}
    <small>{r.provider} / {r.model} · {r.effort}　{r.calls} {t.calls}　{r.unknown_calls === r.calls ? '—' : r.tokens} tokens</small>
  {/each}
  <div class="alternatives">
    {#each other as item}
      <button disabled={!!item.lock} onclick={() => switchTo(selected,item.provider,item.model)}>
        <span><code>{item.provider} / {item.model}</code><small>{item.lock ? t[item.lock] : t.notChosen}</small></span>
        <small>{item.price == null ? t.unknown : item.price + ' ' + t.perMillion}　{item.lock ? '—' : '↗'}</small>
      </button>
    {:else}<p>{t.emptyRoute}</p>{/each}
  </div>
</section>
