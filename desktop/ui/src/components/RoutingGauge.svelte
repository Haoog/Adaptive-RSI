<script lang="ts">
  import { api } from '../lib/api'
  import { errorText, type Words } from '../lib/i18n'
  import { choices, crossReview, roles, type Discovery, type Project, type Route } from '../lib/models'
  import { decisionFor, decisionNumbers, latestRole, locked, metrics, roleKeys, type Role, type Center, type Summary, type Usage } from '../lib/stages'
  let {t, project, discovery, revision, summary, switchTo}: {t: Words, project: Project,
    discovery: Discovery, revision: number, summary?: Summary,
    switchTo: (role: Role, provider: string, model: string) => void} = $props()
  let center = $state<Center>(), usage = $state<Usage>(), picked = $state<Role>()
  let selected = $derived(picked ?? latestRole(summary))
  let problem = $state(''), retry = $state(0)
  let identifier = $derived(project.id)
  let route = $derived(project.config.models[selected])
  let cross = $derived(crossReview(project.config.models))
  let decision = $derived(decisionFor(summary,selected))
  const reasonText = (key: string) => Object.hasOwn(t,key) ? t[key as keyof Words] : key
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
    const query = '?project=' + encodeURIComponent(identifier)
    Promise.all([api<Center>('model-center'+query),api<Usage>('usage'+query)]).then(([c,u]) => {
      if (!stale) {center = c; usage = u; problem = ''}
    }).catch(e => {if (!stale) problem = errorText(t,e)})
    return () => { stale = true }
  })
</script>
<section class="instrument gauge">
  <div class="heading"><h2>{t.routeHint}</h2><small>{t.stage} · {summary?.track.current_stage || '—'}</small></div>
  {#if problem}<p role="alert">{problem} <button onclick={() => retry++}>{t.retry}</button></p>{/if}
  <div class="review-badge" class:cross>{cross ? t.crossReview : t.selfReview}</div>
  <div class="routes">
    <div class="active-strip" style:transform={'translateY('+roleKeys.indexOf(selected)*100+'%)'}></div>
    {#each roleKeys as key,i}
      {@const row = project.config.models[key]}
      {@const path = row.fallback ? 'M4 17H54C72 17 68 6 83 6H96' : 'M4 17H96'}
      {@const active = summary?.track.current_stage === key}
      <button class:active aria-pressed={selected === key} onclick={() => picked = key}>
        <b><span class="number">0{i+1}</span> {t[roles[i]]}</b>
        <span><code>{row.model}</code><small>{row.provider} · {row.effort}</small></span>
        <svg class="trace" viewBox="0 0 100 24" preserveAspectRatio="none" aria-hidden="true">
          <path d={path}/><circle cx="4" cy="17" r="3"/><circle cx="96" cy={row.fallback ? 6 : 17} r="3"/>
          {#if selected === key || active}
            {#key row.provider + '/' + row.model}<path class="pulse" d={path} pathLength="1"/>{/key}
          {/if}
        </svg>
        <span class="fallback"><small>{row.fallback ? t.fallback : t.noFallback}</small>
          {#if row.fallback}<code>{row.fallback.model}</code><small>{row.fallback.provider} · {row.fallback.effort}</small>{/if}</span>
        <small class:verified={health(row) === t.normal}>{health(row)}</small>
      </button>
    {/each}
  </div>
  {#if decision}
    {@const values = decisionNumbers(decision)}
    <div class="route-decision">
      <div class="heading"><h3>{t.routeDecision} · {t[roles[roleKeys.indexOf(selected)]]}</h3>
        <span class="tag" class:verified={decision.mode === 'authorized'}>{t[decision.mode]}</span></div>
      {#if decision.selected_model}<code>{decision.selected_provider} / {decision.selected_model}</code>{/if}
      <p>{reasonText(decision.reason)}</p>
      <div class="decision-metrics">
        <span>{t.qualityBound} <b>{values.quality ?? t.notMeasured}</b></span>
        <span>{t.expectedCost} <b>{values.cost ?? t.unknown}</b></span>
        <span>{t.assignment} <b>{(100*decision.assignment_probability).toFixed(0)}%</b></span>
        <span>{t.unknownRate} <b>{decision.unknown_rate == null ? t.notMeasured : (decision.unknown_rate*100).toFixed(1)+'%'}</b></span>
      </div>
      {#if decision.suggestion}
        {@const suggested = decisionNumbers(decision.suggestion)}
        <p>{t.recommendedRoute}　<code>{decision.suggestion.provider} / {decision.suggestion.model}</code>
          · {t.qualityBound} {suggested.quality ?? t.notMeasured} · {suggested.cost ?? t.unknown}</p>
      {/if}
      {#if decision.excluded.length}
        <details><summary>{t.excluded} · {decision.excluded.length}</summary>
          {#each decision.excluded as item}
            <p><code>{item.provider} / {item.model}</code> · {reasonText(item.reason)}</p>
          {/each}
        </details>
      {/if}
    </div>
  {/if}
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
