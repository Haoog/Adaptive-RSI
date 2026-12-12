export const presets = ['fast_saver', 'balanced', 'deep_flagship'] as const
export type Preset = typeof presets[number]
export const roles = ['planner', 'implementer', 'reviewer', 'analyzer', 'evolution'] as const
export type Route = { provider: string, model: string, effort: string, fallback?: Route | null }
export type Provider = { id: string, name: string, protocol?: string, base_url: string }
export type Config = { models: Record<string, Route>, providers: Provider[] }
export type Source = {
  id: string, kind: 'cli' | 'loopback' | 'env' | 'saved', label: string, provider?: string,
  capabilities?: { allowed_roles?: string[] }, protocol?: string, write_status?: string,
  status: string, present: boolean, execution_ready: boolean, models: string[], path?: string, port?: number
}
export type Discovery = { items: Source[], configured: boolean, legacy?: boolean }
export type Preview = {
  revision: number, preset: Preset, values: Pick<Config, 'models'> & Partial<Config>,
  diff: Record<typeof roles[number], { before: Route, after: Route, supported_efforts: string[],
    changed: boolean, price_known: boolean, unit_price: number | null, prices: Record<string, number> }>
}
export type Project = { name: string, path: string, paused: boolean, id: string, config: Config, overrides?: Partial<Config> }
export type Workspace = {
  config: Config, config_revision: number, global_config_revision: number, projects: Project[], selected_project: string | null,
  runs: {id: string, state: string, started: number, task: string, task_title?: string, project: string, ended: number | null}[],
  tasks: {id: string, title: string}[]
}

export function choices(discovery: Discovery, config: Config): Source[] {
  const items = discovery.items.filter(item => item.present)
  for (const p of config.providers) {
    if (items.some(item => item.provider === p.id && item.execution_ready)) continue
    const models = [...new Set(Object.values(config.models).filter(r => r.provider === p.id).map(r => r.model))]
    items.push({ id: 'saved/' + p.id, kind: 'saved', provider: p.id, label: p.name, models,
      present: true, execution_ready: true, status: 'saved' })
  }
  return items.sort((a, b) => Number(b.execution_ready) - Number(a.execution_ready))
}

export function readOnlyEngine(source?: Source) {
  return (source?.provider === 'claude_code' || source?.provider === 'pi')
    && !source.capabilities?.allowed_roles?.includes('implementation')
}

export function selection(source: Source | undefined, model: string) {
  const id = model.trim()
  if (!source?.provider || !source.execution_ready || !/^[a-zA-Z0-9._/:-]{1,256}$/.test(id)) return null
  if (source.provider === 'opencode' && !id.includes('/')) return null
  return { provider: source.provider, model: id }
}

export function savePayload(preview: Pick<Preview, 'revision'|'values'>) {
  return { revision: preview.revision, values: preview.values }
}
