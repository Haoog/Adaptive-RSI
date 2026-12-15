import { api } from './api.js'
import type { Route, Source } from './models.js'

export const stages = ['tape', 'lineage', 'repo', 'routing'] as const
export type Stage = typeof stages[number]
export const roleKeys = ['planning', 'implementation', 'review', 'analysis', 'evolution'] as const
export type Role = typeof roleKeys[number]
export type Priority = {
  settlement_code?: 'settlement_unknown'|'settlement_executed',
  id: string, title: string, task?: string,
  kind: 'candidate' | 'awaiting_approval' | 'policy_ready' | 'human_takeover' | 'blocked' | 'needs_reverify' | 'pending_learning'
}
type RouteScore = {provider: string, model: string, quality_lower_bound: number | null, expected_cost_usd: number | null}
export type Decision = {
  role: string, selected_provider: string | null, selected_model: string | null, reason: string,
  mode: 'suggestion_only'|'authorized', assignment_probability: number, unknown_rate: number | null,
  quality_lower_bound: number | null, expected_cost_usd: number | null, suggestion?: RouteScore,
  excluded: {provider:string, model:string, reason:string}[]
}
type SleepBrief = {last_run_at: number, summary: {new_evidence?: {drafts: number, diagnoses: number}, disputes: number}}
export type Summary = { project: string, priorities: Priority[], priority_counts?: Record<Priority['kind'], number>, track: { current_stage?: string, run?: { id: string } },
  routing_decisions?: Decision[], sleep_consolidation?: SleepBrief,
  cross_model_assets?: { knowledge: number, guardrails: number } }
export const marks = ['recorded', 'confirmed', 'used', 'proven'] as const
type PolicyStatus = 'frontier'|'pending_evidence'|'stable'|'dominated'|'rejected'|'retired'
type Votes = {win:number, loss:number, tie:number}
type Ledgers = {shadow: Votes & {pending:number}, evolution: Votes & {inconclusive:number}, guardrails:{prevented:number}}
export function hasEvidence(ledgers: Ledgers) {
  return Object.values(ledgers).some(section => Object.values(section).some(value => value > 0))
}
export type Vertex = {
  frontier_status?: PolicyStatus, evaluation_status?: PolicyStatus,
  production_status?: 'stable'|'retired'|'rolled_back'|'inactive',
  parent_id?: string | null, rollback_parent?: string | null, restored_parent?: string | null,
  id: string, kind: string, state: typeof marks[number], created?: number, name?: string, title?: string,
  rule?: string, task_id?: string, run_id?: string, commit_sha?: string, evidence?: Record<string, unknown>
}
export type Edge = {source: string, target: string, kind: string}
export type Graph = {nodes: Vertex[], edges: Edge[], summary: Record<Vertex['state'], number>,
  ledgers?: Ledgers, trace_diagnoses?: {id:string, earliest_divergence_stage:string, status:'proposed'|'pending_investigation',
    hypothesis:string, simple_baseline:{rule:string}, verification_plan:string}[]}
export function latestRole(summary?: Summary): Role {
  return summary?.routing_decisions?.find(row => roleKeys.includes(row.role as Role))?.role as Role || 'planning'
}
export function decisionFor(summary: Summary | undefined, role: Role) {
  return summary?.routing_decisions?.find(row => row.role === role)
}
export function decisionNumbers(row: Decision | RouteScore) {
  return {
    quality: row.quality_lower_bound == null ? null : (row.quality_lower_bound * 100).toFixed(1) + '%',
    cost: row.expected_cost_usd == null ? null : '$' + row.expected_cost_usd.toFixed(4)
  }
}
export type Edits = {rule: string, reason: string, validation_gap: string}
type RecordBase = { id: string, created: number, status: string }
export type Draft = RecordBase & Edits & {branch: string, commit_sha: string, paths: string[] | null}
export type Knowledge = RecordBase & {title: string, branch: string, content: string, hit_count: number, proven_count: number}
export type Guard = RecordBase & {name: string, tier: 'observe'|'advise'|'enforce', true_catches: number,
  false_positives: number, replay?: {digest?: string, mistakes: number, detected: number, correct: number,
  exceptions: number, false_positives: number}}
export type Learning = {learning_candidates: Draft[], project_knowledge: Knowledge[], guardrail_assets: Guard[]}

function adjacency(edges: Edge[], reverse: boolean) {
  const links = new Map<string, string[]>()
  for (const {source, target} of edges) {
    const [a, b] = reverse ? [target, source] : [source, target]
    if (!links.has(a)) links.set(a, [])
    links.get(a)!.push(b)
  }
  return links
}

// A path through the selection can run along ancestors or descendants, but
// never along a shortcut between them that bypasses the selected evidence.
export function evidenceTrail(edges: Edge[], selected: string) {
  const ancestry = edges.filter(edge => edge.kind !== 'policy_rollback')
  function walk(reverse: boolean) {
    const links = adjacency(ancestry, reverse)
    const distance = new Map([[selected,0]])
    for (const [id,depth] of distance) {
      for (const next of links.get(id) || []) {
        if (!distance.has(next)) distance.set(next,depth + 1)
      }
    }
    return distance
  }
  const parents = walk(true), children = walk(false)
  const nodes = new Set([...parents.keys(),...children.keys()])
  const lead = Math.min(4, Math.max(0, ...parents.values()))
  for (const edge of edges) {
    if (edge.kind === 'policy_rollback' && (edge.source === selected || edge.target === selected)) {
      nodes.add(edge.source)
      nodes.add(edge.target)
    }
  }
  function delay(edge: Edge) {
    if (edge.kind === 'policy_rollback') return nodes.has(edge.source) && nodes.has(edge.target) ? lead * 110 : null
    const before = parents.get(edge.target), after = children.get(edge.source)
    if (before != null) return Math.max(0,lead - before - 1) * 110
    if (after != null) return (lead + Math.min(4,after)) * 110
    return null
  }
  return {nodes, delay}
}

export function evidenceChain(edges: Edge[], selected: string) {
  return evidenceTrail(edges,selected).nodes
}

export function filmLayout(graph: Graph, learning: Learning) {
  const dates = new Map<string, number>()
  for (const [prefix, rows] of [['draft', learning.learning_candidates], ['knowledge', learning.project_knowledge],
      ['guard', learning.guardrail_assets]] as const) {
    for (const row of rows) dates.set(prefix + ':' + row.id, row.created)
  }
  const columns = new Map<string, number>()
  // Restorations point backwards and cannot participate in the ancestry sort.
  const ancestry = graph.edges.filter(edge => edge.kind !== 'policy_rollback')
  const parents = adjacency(ancestry, true), children = adjacency(ancestry, false)
  const pending = new Map(graph.nodes.map(n => [n.id, parents.get(n.id)?.length || 0]))
  const ready = graph.nodes.filter(n => !pending.get(n.id)).map(n => n.id)
  for (const id of ready) {
    for (const child of children.get(id) || []) {
      columns.set(child, Math.max(columns.get(child) ?? 0, (columns.get(id) ?? 0) + 1))
      pending.set(child, (pending.get(child) ?? 1) - 1)
      if (!pending.get(child)) ready.push(child)
    }
  }
  const rows = new Map<number, number>()
  const nodes = graph.nodes.map(n => ({ ...n, created: n.created ?? dates.get(n.id) }))
    .sort((a,b) => (a.created ?? 0) - (b.created ?? 0) || a.id.localeCompare(b.id))
    .map(n => {
      const col = columns.get(n.id) ?? 0, row = rows.get(col) ?? 0
      rows.set(col, row + 1)
      const retired = ['retired','dominated','rejected'].includes(n.frontier_status || '')
      return { ...n, retired, x: 90 + col * 176, y: 42 + row * 94 }
    })
  const points = new Map(nodes.map(n => [n.id, n]))
  const links = graph.edges.flatMap(edge => {
    const a = points.get(edge.source), b = points.get(edge.target)
    if (!a || !b) return []
    if (edge.kind === 'policy_rollback') {
      const y = Math.min(a.y,b.y) - 40
      return [{ ...edge, retired: false, path: `M${a.x},${a.y} C${a.x},${y} ${b.x},${y} ${b.x},${b.y}` }]
    }
    const mid = (a.x + b.x) / 2
    return [{ ...edge, retired: b.retired, path: `M${a.x},${a.y} C${mid},${a.y} ${mid},${b.y} ${b.x},${b.y}` }]
  })
  return {nodes, links, width: nodes.reduce((w,n) => Math.max(w,n.x + 90), 0),
    height: nodes.reduce((h,n) => Math.max(h,n.y + 56), 0)}
}

const human = (project: string, id: string) => ({project, id, source: 'human:console'})
export const decide = (project: string, id: string, decision: 'confirm'|'dismiss', edits?: Edits) =>
  api('observatory/learning/decide', {...human(project,id), decision,
    ...(decision === 'confirm' && edits ? {edits} : {})})
export async function revoke(project: string, id: string, reason: string) {
  if (!reason.trim() || reason.length > 2000) throw Error('invalid_reason')
  return api('observatory/knowledge/revoke', {...human(project,id), reason: reason.trim()})
}
export async function promote(project: string, id: string, tier: 'advise'|'enforce', digest?: string) {
  if (tier === 'enforce' && !/^[a-f0-9]{64}$/.test(digest ?? '')) throw Error('invalid_replay')
  return api('observatory/guardrails/promote', {...human(project,id), tier,
    ...(tier === 'enforce' ? {replay_digest: digest} : {})})
}

export const layers = ['git_activity','confirmed_defects','knowledge','guardrails'] as const
export type Layer = typeof layers[number]
type Counts = Record<Layer, number>
export type Repo = {
  repository_sha: string | null, git_commit_limit: number,
  layers: Record<Layer, {available: boolean, count: number, reason?: string}>,
  modules: {module: string, layers: Counts, files: {path: string, layers: Counts}[]}[]
}
export function matrix(repo: Repo, key: Layer) {
  const layer = repo.layers[key]
  const max = repo.modules.reduce((highest,m) => Math.max(highest, m.layers[key]), 1)
  return [...repo.modules].sort((a,b) => a.module.localeCompare(b.module)).map(m => ({
    ...m, hatched: !layer.available, value: layer.available ? m.layers[key] : null,
    intensity: layer.available ? Math.sqrt(m.layers[key] / max) : null
  }))
}

export type Totals = { calls: number, tokens: number, model_seconds: number, unknown_calls: number,
  first_response_seconds?: number, estimated_usd: number | null, unpriced_calls: number, priced_calls: number }
export type Usage = { summary: Totals, roles: (Totals & Route & {role: string})[] }
export type Engine = { id: string, credential_status: string, health?: {paused: boolean, failures: number, retry_at?: number},
  engine_capabilities?: Source['capabilities'],
  catalog?: {models: {id: string, enabled?: boolean, missing?: boolean, configured?: boolean, kind?: string, unit_price?: number,
    efforts?: string[], capabilities?: {efforts?: string[]}}[]} }
export type Center = {providers: Engine[]}
export function metrics(row: Totals) {
  return {calls: row.calls, tokens: row.calls > row.unknown_calls ? row.tokens : null,
    first: row.first_response_seconds ?? null, seconds: row.calls ? row.model_seconds : null,
    price: row.priced_calls ? row.estimated_usd : null,
    missing: row.calls ? row.unpriced_calls / row.calls : null}
}
export function locked(source: Source, role: Role, engine?: Engine): ''|'readOnly'|'noCredential'|'cooldown'|'disabled' {
  if (source.capabilities?.allowed_roles && !source.capabilities.allowed_roles.includes(role)) return 'readOnly'
  if (['claude_code','pi'].includes(source.provider || '') && !source.capabilities?.allowed_roles && role === 'implementation') return 'readOnly'
  if (engine?.credential_status === 'missing') return 'noCredential'
  if (engine?.health?.paused || (engine?.health?.retry_at ?? 0) > Date.now()/1000) return 'cooldown'
  if (!source.execution_ready) return 'disabled'
  return ''
}

export type Command = {label: string, group: string, keywords?: string, run: () => void}
export function search(commands: Command[], query: string) {
  const letters = [...query.trim().toLowerCase().replace(/\s/g,'')]
  if (!letters.length) return commands
  return commands.flatMap(command => {
    const text = [command.label, command.group, command.keywords || ''].join(' ').toLowerCase()
    let last = -1, score = 0
    for (const letter of letters) {
      const pos = text.indexOf(letter, last + 1)
      if (pos < 0) return []
      score += pos - last - 1 + (pos === last + 1 ? 0 : 5)
      last = pos
    }
    return [{command,score}]
  }).sort((a,b) => a.score - b.score).map(r => r.command)
}
