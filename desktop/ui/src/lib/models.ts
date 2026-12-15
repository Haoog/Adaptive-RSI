import { locked, roleKeys, type Center, type Engine, type Role } from './stages.js'
import type { EventCursor } from './api.js'

export const presets = ['fast_saver', 'balanced', 'deep_flagship'] as const
export type Preset = typeof presets[number]
export const roles = ['planner', 'implementer', 'reviewer', 'analyzer', 'evolution'] as const
export type Route = { provider: string, model: string, effort: string, fallback?: Route | null }
export type Provider = { id: string, name: string, protocol?: string, base_url: string }
export type Config = { cli_writes?: Record<string,boolean>, models: Record<string, Route>, providers: Provider[] }
export type Source = {
  id: string, kind: 'cli' | 'loopback' | 'env' | 'saved', label: string, provider?: string,
  catalog?: Engine['catalog'], capabilities?: { allowed_roles?: string[] }, protocol?: string, write_status?: string,
  credential_source?:string, credential_status?:string, status: string, present: boolean, execution_ready: boolean, models: string[], path?: string, port?: number
}
export type Discovery = { items: Source[], configured: boolean, unavailable?: 'missing'|'failed' }
export type Preview = {
  revision: number, preset: Preset, values: Pick<Config, 'models'> & Partial<Config>,
  diff: Record<typeof roles[number], { before: Route, after: Route, supported_efforts: string[],
    changed: boolean, price_known: boolean, unit_price: number | null, prices: Record<string, number> }>
}
export type Project = { name: string, path: string, paused: boolean, id: string, config: Config, overrides?: Partial<Config> }
export type Workspace = {
  instance?:string,
  event_cursor?:EventCursor,
  config: Config, config_revision: number, global_config_revision: number, projects: Project[], selected_project: string | null,
  runs: {id: string, state: string, started: number, task: string, task_title?: string, project: string, ended: number | null}[],
  tasks: {id: string, title: string}[]
}

export type Routes = Config['models']
export type PickRoute = { role: Role, provider: string, model: string }

export function choices(discovery: Discovery, config: Config, center?: Center): Source[] {
  const items = discovery.items.filter(item => item.present)
  for (const p of config.providers) {
    if (items.some(item => item.provider === p.id && item.execution_ready)) continue
    items.push({ id: 'saved/' + p.id, kind: 'saved', provider: p.id, label: p.name, models: [],
      protocol: p.protocol, present: true, execution_ready: true, status: 'saved' })
  }
  const routes = Object.values(config.models).flatMap(r => r.fallback ? [r, r.fallback] : [r])
  return items.map(item => {
    if (!item.provider || !item.execution_ready) return item
    const engine = center?.providers.find(p => p.id === item.provider)
    const catalog = engine?.catalog
    const known = catalog?.models || []
    const configured = routes.filter(r => r.provider === item.provider).map(r => r.model)
    const blocked = new Set(known.filter(unusable).map(m => m.id))
    const models = [...new Set([...known.map(m => m.id), ...item.models, ...configured])].filter(id => !blocked.has(id))
    return { ...item, models, catalog, capabilities: engine?.engine_capabilities ?? item.capabilities }
  }).sort((a, b) => Number(b.execution_ready) - Number(a.execution_ready))
}

function unusable(entry: NonNullable<Source['catalog']>['models'][number]) {
  return entry.enabled === false || (entry.missing && !entry.configured) || ['embedding','embeddings','audio','image','rerank'].includes(entry.kind || '')
}

export function readOnlyEngine(source?: Source) {
  return (source?.provider === 'claude_code' || source?.provider === 'pi')
    && !source.capabilities?.allowed_roles?.includes('implementation')
}

export function selection(source: Source | undefined, model: string) {
  const id = model.trim()
  if (!source?.provider || !source.execution_ready || !/^[a-zA-Z0-9._/:-]{1,256}$/.test(id)) return null
  if (source.provider === 'opencode' && !id.includes('/')) return null
  if (source.provider === 'pi' && !/^[a-zA-Z0-9][a-zA-Z0-9._-]*$/.test(id)) return null
  if (source.catalog?.models.some(m => m.id === id && unusable(m))) return null
  return { provider: source.provider, model: id }
}

export function savePayload(preview: Pick<Preview, 'revision'|'values'>) {
  return { revision: preview.revision, values: preview.values }
}

export function effortsFor(source: Source | undefined, model: string) {
  if (!source || ['gemini','anthropic','ollama','claude_code','pi'].includes(source.protocol || '')
    || ['claude_code','pi','magpie','lmstudio','ollama'].includes(source.provider || '')) return ['default']
  const entry = source.catalog?.models.find(m => m.id === model.trim())
  if (entry?.efforts?.length || source.provider === 'opencode') {
    const variants = entry?.efforts || []
    return ['default', ...variants.filter(v => v !== 'default' && !(v === 'ultra' && /luna/i.test(model)))]
  }
  if (entry?.capabilities?.efforts?.length) return entry.capabilities.efforts
  if (/claude/i.test(model)) return ['low','medium','high','max']
  if (/gpt-\d|\bo[134]\b|luna/i.test(model)) return ['default','low','medium','high','xhigh','max']
  return ['default']
}

export function modelRoute(source: Source | undefined, model: string, previous?: Route): Route {
  const levels = effortsFor(source, model)
  return {provider:source?.provider || '', model,
    effort:previous && levels.includes(previous.effort) ? previous.effort : levels[0],
    fallback:previous?.fallback ?? null}
}

export function initialRoutes(config: Config, sources: Source[], fill: boolean, pick?: PickRoute): Routes {
  const current = config.models.implementation
  const ready = sources.filter(s => !locked(s, 'implementation') && s.provider)
  const first = ready.find(s => s.provider === current.provider && s.models.includes(current.model))
    || ready.find(s => s.models.length) || ready[0]
  const model = first?.provider === current.provider && first.models.includes(current.model) ? current.model : first?.models[0] || ''
  const models = fill ? Object.fromEntries(roleKeys.map(key => [key, modelRoute(first, model)])) : {...config.models}
  if (pick) {
    const source = sources.find(s => s.provider === pick.provider && s.execution_ready)
    if (source && !locked(source, pick.role)) models[pick.role] = modelRoute(source, pick.model, models[pick.role])
  }
  return models
}

export function editRoute(models: Routes, key: Role, route: Route | null, backup = false): Routes {
  return {...models, [key]:backup ? {...models[key], fallback:route} : route ?? models[key]}
}

export function validRoute(route: Route, key: Role, sources: Source[]) {
  const source = sources.find(s => s.provider === route.provider && s.execution_ready)
  return !!source && !locked(source, key) && !!selection(source,route.model)
    && !!route.effort && (!['claude_code','pi'].includes(route.provider) || route.effort === 'default')
}

// Every manual preview is an explicit five-role selection. Never reapply a
// heuristic to one of the other four rows when the user changes a route.
export function matrixSelection(models: Routes, sources: Source[]) {
  const routes: Routes = {}
  for (const key of roleKeys) {
    const route = models[key], fallback = route?.fallback
    if (!route || !validRoute(route,key,sources) ||
      (fallback && (fallback.fallback || !validRoute(fallback,key,sources)))) return null
    routes[key] = {...route, model:route.model.trim(),
      fallback:fallback ? {...fallback, model:fallback.model.trim()} : null}
  }
  return {roles:routes}
}

export function crossReview(models: Routes) {
  const a = models.implementation, b = models.review
  if (!a?.provider || !b?.provider || !a.model.trim() || !b.model.trim()) return null
  return a.provider !== b.provider || a.model.trim() !== b.model.trim()
}

export function wires(models: Routes) {
  const origins = new Map<string, number>()
  return roleKeys.map((key, i) => {
    const route = models[key]
    if (!route?.provider || !route.model.trim()) return null
    const id = route.provider + '/' + route.model.trim()
    const origin = origins.get(id) ?? i
    origins.set(id, origin)
    const from = origin * 56 + 28, to = i * 56 + 28
    return { id, origin, from, to, path:'M5 '+from+' C49 '+from+' 35 '+to+' 79 '+to }
  })
}

export function matrixWrite(preview: Preview, revision: number, project = '') {
  if (preview.revision !== revision) throw Error('config_revision_conflict')
  if (!project) return {path:'config', body:savePayload(preview)}
  if (preview.values.providers) throw Error('registerFirst')
  return {path:'model-center/routes', body:{project, models:preview.values.models, revision}}
}

export const gateways = [
  {name:'OpenAI', base_url:'https://api.openai.com/v1', protocol:'responses', model:'gpt-5', env:'OPENAI_API_KEY'},
  {name:'Anthropic', base_url:'https://api.anthropic.com/v1', protocol:'anthropic', model:'claude-sonnet-4-6', env:'ANTHROPIC_API_KEY'},
  {name:'Gemini', base_url:'https://generativelanguage.googleapis.com/v1beta', protocol:'gemini', model:'gemini-2.5-flash', env:'GEMINI_API_KEY'},
  {name:'DeepSeek', base_url:'https://api.deepseek.com', protocol:'chat_completions', model:'deepseek-chat', env:'DEEPSEEK_API_KEY'},
  {name:'OpenRouter', base_url:'https://openrouter.ai/api/v1', protocol:'chat_completions', model:'openai/gpt-5', env:'OPENROUTER_API_KEY'},
  {name:'Magpie', base_url:'http://127.0.0.1:3425/v1', protocol:'chat_completions', model:'gpt-6.3-astra', env:''},
  {name:'', base_url:'', protocol:'chat_completions', model:'', env:'MODEL_API_KEY'}
]
export type Gateway = typeof gateways[number]

export function fillMatrix(source:Source, model:string) {
  if (!selection(source,model) || roleKeys.some(role => locked(source,role))) return null
  return Object.fromEntries(roleKeys.map(role => [role,modelRoute(source,model.trim())]))
}
