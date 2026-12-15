import { api, RequestError, type Frame } from './api.js'
import type { Priority } from './stages.js'
import type { Run } from './tape.js'

export type Readiness = {
  ready: boolean, repository: boolean, execution_verified: boolean,
  items: {code:string, ready:boolean, detail:string, role?:string, reason?:string}[],
  checks: {argv:string[], cwd?:string}[]
}
export type Task = { id:string, title:string, source:string, state:string, reasons:string[], run_once:boolean,
  dependency?:string, run?:string, available:number }
export type Queue = { project:string, tasks:Task[], has_more:boolean }

export const goalBody = (project:string, text:string, request_id:string, once:boolean) =>
  ({project, text, request_id, run_once:once})

export function waitReasons(task: Task, readiness?: Readiness) {
  const reasons = task.reasons.slice()
  if (readiness && task.state === 'queued' && !task.source.startsWith('system_')) {
    if (!readiness.checks.length) reasons.push('missing_checks')
    if (readiness.items.some(item => item.code === 'model' && !item.ready)) reasons.push('model_unavailable')
  }
  return reasons.length > 1 ? reasons.filter(r => r !== 'ready') : reasons
}

export function inboxTarget(item: Priority) {
  switch (item.kind) {
    case 'candidate':
    case 'policy_ready': return {stage:'lineage', node:'candidate:' + item.id} as const
    case 'pending_learning': return {stage:'lineage', node:'draft:' + item.id} as const
    case 'needs_reverify': return {stage:'lineage', node:'knowledge:' + item.id} as const
    case 'human_takeover': return {stage:'tape', run:item.id, review:true} as const
    default: return {stage:'tape', task:item.id, review:item.kind === 'awaiting_approval'} as const
  }
}

export function refreshLevel(frame?: Frame) {
  if (frame?.event !== 'update') return 3
  switch (frame.data.kind) {
    case 'native_tool':
    case 'call': return 1
    case 'change': return 2
    default: return 3
  }
}

// A burst schedules one trailing refresh at its highest required level. Polling
// and resync always repair the full snapshot, including a missed run transition.
export function coalesce(refresh: (level:number) => void, delay = 400) {
  let level = 0, timer: ReturnType<typeof setTimeout> | undefined
  return {
    push(frame?:Frame) {
      level = Math.max(level, refreshLevel(frame))
      timer ??= setTimeout(() => {
        const next = level
        timer = undefined
        level = 0
        refresh(next)
      }, delay)
    },
    stop() { clearTimeout(timer); timer = undefined; level = 0 }
  }
}

export type DiffFile = {path:string, line:number, additions:number, deletions:number}
export function diffFailure(error:unknown):'oversized'|'missingArtifact'|'networkError' {
  if (error instanceof RequestError && [401,403].includes(error.status)) return 'networkError'
  const message = error instanceof Error ? error.message : String(error)
  if (/patch_too_large|oversized|exceeds .*size limit/i.test(message)) return 'oversized'
  if (/no artifacts|missing (?:patch|artifact)|artifacts? (?:missing|unavailable)|run not found/i.test(message)) return 'missingArtifact'
  return 'networkError'
}

export function parseDiff(patch:string, index: DiffFile[] = []) {
  const lines = patch.split('\n')
  const starts = lines.flatMap((line,i) => line.startsWith('diff --git ') ? [i] : [])
  if (!starts.length && patch.trim()) starts.push(0)
  const byLine = new Map(index.map(f => [f.line,f]))
  return starts.map((start,i) => {
    const section = lines.slice(start, starts[i+1])
    const hunkStart = section.findIndex(l => l.startsWith('@@'))
    const header = section.slice(0, hunkStart < 0 ? section.length : hunkStart)
    const match = byLine.get(start+1)
    const path = match?.path && match.path !== 'unknown' ? match.path :
      (header.find(l => l.startsWith('rename to '))?.slice(10) ||
       header.find(l => l.startsWith('+++ b/'))?.slice(6) ||
       header.find(l => l.startsWith('--- a/'))?.slice(6) || section[0].split(' b/').at(-1) || '—')
    const state = header.some(l => l.startsWith('new file') || l === '--- /dev/null') ? 'added' :
      header.some(l => l.startsWith('deleted file') || l === '+++ /dev/null') ? 'deleted' :
      header.some(l => l.startsWith('rename to ')) ? 'renamed' : 'modified'
    let old = 0, next = 0, additions = 0, deletions = 0, hunk = false
    const rows = section.map(text => {
      const range = /^@@ -(\d+)(?:,\d+)? \+(\d+)/.exec(text)
      if (range) { old = +range[1]; next = +range[2]; hunk = true }
      const kind = !hunk || range || !/^[ +\-]/.test(text) ? 'meta' :
        text[0] === '+' ? 'add' : text[0] === '-' ? 'del' : 'context'
      if (kind === 'add') additions++
      if (kind === 'del') deletions++
      return {text, kind, left: ['del','context'].includes(kind) ? old++ : '',
        right: ['add','context'].includes(kind) ? next++ : ''}
    })
    return {path,state,additions,deletions,rows}
  })
}

export const runPath = (id:string) => 'run?desktop=1&tools=1&id=' + encodeURIComponent(id)
export function approval(run:Run) {
  const revision = run.delivery_record?.revision
  if (run.state !== 'awaiting_approval' || !revision || run.result.human_takeover ||
      run.task_status?.state !== 'awaiting_approval' || run.delivery_record?.state === 'approved') return null
  return {run:run.id,revision}
}
export function deliveryLayers(run:Run) {
  const record = run.delivery_record, result = run.result
  return {
    pr:result.pr || record?.receipt?.pr || record?.state || 'notMeasured',
    auto:run.delivery_policy?.auto_merge,
    merged:result.remote_merged === true || !!result.merged_sha || record?.receipt?.remote_merged === true
  }
}

export async function downloadPatch(id:string) {
  type Chunk = {size:number,version:string,data:string}
  const parts: BlobPart[] = []
  let offset = 0, total = 0, version = ''
  do {
    const chunk = await api<Chunk>('patch?id='+encodeURIComponent(id)+'&offset='+offset)
    if (offset && (total !== chunk.size || version !== chunk.version)) throw Error('patch_changed')
    version = chunk.version
    total = chunk.size
    const part = Uint8Array.from(atob(chunk.data), s => s.charCodeAt(0))
    if (!part.length || offset+part.length > total) throw Error('patch_changed')
    parts.push(part)
    offset += part.length
  } while (offset < total)
  const url = URL.createObjectURL(new Blob(parts,{type:'application/octet-stream'}))
  const link = document.createElement('a')
  link.href = url
  link.download = id+'.patch'
  link.click()
  setTimeout(() => URL.revokeObjectURL(url),30000)
}
