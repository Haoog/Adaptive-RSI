import { api, RequestError, type EventCursor, type Frame } from './api.js'
import type { Discovery } from './models.js'
import type { Priority } from './stages.js'
import type { Run } from './tape.js'

export type Readiness = {
  ready: boolean, repository: boolean, execution_verified: boolean,
  items: {code:string, ready:boolean, detail:string, role?:string, reason?:string}[],
  checks: {argv:string[], cwd?:string}[]
}
export type Task = { id:string, title:string, source:string, state:string, reasons:string[], run_once:boolean,
  dependency?:string, run?:string, available:number }
export type Queue = { project:string, tasks:Task[], has_more:boolean, next_cursor?:string|null }

// Keep a single live head over a pinned traversal. A burst of refreshes
// replaces the overlay without growing the list or advancing the cursor.
export function queueWindow() {
  let pinned = false, offset = 0
  let page: Queue | undefined, head: Task[] = []
  const loaded = new Map<string, Task>()
  function display() {
    const rows = new Map(head.map(row => [row.id, row]))
    for (const [id, row] of loaded) if (!rows.has(id)) rows.set(id, row)
    return {tasks: Array.from(rows.values()), more: !!page?.has_more}
  }
  return {
    headQuery: () => pinned ? '&head=1' : '',
    receive(data: Queue, append = false) {
      if (pinned && !append) {
        head = data.tasks
      } else {
        if (!append) { loaded.clear(); offset = 0 }
        page = data
        offset += data.tasks.length
        for (const row of data.tasks) loaded.set(row.id, row)
      }
      return display()
    },
    next() {
      if (!page?.has_more) return null
      pinned = true
      return page.next_cursor ? '&cursor=' + encodeURIComponent(page.next_cursor) : '&offset=' + offset
    }
  }
}

export function capabilities(names?:unknown) {
  const flags = new Set(Array.isArray(names) ? names : [])
  const queue = flags.has('desktop-queue')
  return {queue, single:queue && flags.has('single-goal'), preview:flags.has('project-preview'),
    reviews:flags.has('candidate-review-version'), settlement:flags.has('settlement-reconcile'),
    revisions:flags.has('task-revisions'), cursor:flags.has('event-cursor')}
}
export type Features = ReturnType<typeof capabilities>

export async function discoverModels(force=false, timeout=8000):Promise<Discovery> {
  const controller = new AbortController()
  let timer:ReturnType<typeof setTimeout> | undefined
  try {
    const result = await Promise.race([
      api<Discovery>('models/discover'+(force ? '?force=1' : ''), undefined, controller.signal),
      new Promise<never>((_,reject) => {
        timer = setTimeout(() => {controller.abort(); reject(Error('timeout'))}, timeout)
      })
    ])
    if (!Array.isArray(result.items) || typeof result.configured !== 'boolean') throw Error('invalid_discovery')
    return result
  } catch (error) {
    return {configured:true, items:[], unavailable:error instanceof RequestError && error.status === 404 ? 'missing' : 'failed'}
  } finally {clearTimeout(timer)}
}

export const goalBody = (project:string, text:string, request_id:string, once?:boolean) =>
  ({project, text, request_id, ...(once === undefined ? {} : {run_once:once})})

export type TaskVersion = {expected_run_id?:string, task_revision?:string}
export function versioned(row:TaskVersion) {
  return typeof row.expected_run_id === 'string' && !!row.task_revision
}

// Keep the receipt across transport retries without rebasing the user's input.
export function taskWrites() {
  let previous = '', request_id = ''
  return (task:string, row:TaskVersion, fields:object) => {
    if (!versioned(row)) throw Error('task_revision_conflict')
    const body = {task,...fields,expected_run_id:row.expected_run_id,task_revision:row.task_revision}
    const signature = JSON.stringify(body)
    if (signature !== previous) {request_id = crypto.randomUUID(); previous = signature}
    return {...body,request_id}
  }
}

export function needsRefresh(snapshot:EventCursor|undefined, cursor:EventCursor) {
  return !snapshot || snapshot.runtime_epoch !== cursor.runtime_epoch || snapshot.latest_seq > cursor.latest_seq ||
    snapshot.project_seq !== cursor.project_seq || snapshot.config_revision !== cursor.config_revision ||
    snapshot.global_config_revision !== cursor.global_config_revision
}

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
    push(frame?:Frame, repair=false) {
      level = Math.max(level, repair ? 3 : refreshLevel(frame))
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
export function diffFailure(error:unknown):'oversized'|'missingArtifact'|'networkError'|'reviewAgain'|'evidenceMismatch' {
  if (error instanceof RequestError && [401,403].includes(error.status)) return 'networkError'
  const message = error instanceof Error ? error.message : String(error)
  if (message === 'candidate_evidence_mismatch') return 'evidenceMismatch'
  if (message === 'patch_changed' || (error instanceof RequestError && [409,428].includes(error.status))) return 'reviewAgain'
  if (error instanceof RequestError && error.status === 404) return 'missingArtifact'
  if (error instanceof RequestError && error.status === 413) return 'oversized'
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
export type ReviewState = {
  snapshotReady:boolean, patchVerified:boolean, loading:boolean, busy:boolean, failure?:string,
  reviewedRevision:string
}
function reviewed(run:Run, state?:ReviewState) {
  const candidate = run.candidate_review
  return !!(state?.snapshotReady && state.patchVerified && !state.loading && !state.failure && !state.busy &&
    !run.result.human_takeover && candidate?.run_id === run.id && candidate.patch_hash &&
    candidate.revision && state.reviewedRevision === candidate.revision)
}

export function approval(run:Run, state?:ReviewState) {
  const record = run.delivery_record, candidate = run.candidate_review
  if (!reviewed(run,state) || !record?.can_approve || !candidate || run.result.candidate_static_review ||
      !['original','replay'].includes(candidate.kind) ||
      run.state !== 'awaiting_approval' || run.task_status?.state !== 'awaiting_approval' ||
      record.revision !== candidate.revision || record.candidate?.patch !== candidate.patch_hash ||
      run.result.patch_hash !== candidate.patch_hash || run.result.pr || record.receipt) return null
  if (candidate.kind === 'replay') {
    const previous = record.approval?.version?.candidate
    if (!candidate.generation || record.candidate?.generation !== candidate.generation ||
        !candidate.commit || record.candidate.commit !== candidate.commit ||
        record.state !== 'invalidated' || !previous || previous.generation === candidate.generation) return null
  } else if (record.state !== 'awaiting_approval' || record.approval || record.candidate?.generation) return null
  return {run:run.id,revision:candidate.revision}
}

export function sensitiveReview(run:Run, state:ReviewState, reason:string) {
  const candidate = run.candidate_review
  if (!reviewed(run,state) || !candidate?.can_review || candidate.kind !== 'static_review' ||
      !candidate.paths?.length || candidate.patch_hash !== run.result.candidate_static_review?.patch_hash ||
      run.delivery_record || run.state !== 'blocked' || run.task_status?.state !== 'blocked' ||
      !reason.trim() || reason.length > 2000) return null
  return {task:run.task,candidate_review:run.id,reason:reason.trim()}
}

export function artifactPath(route:'patch'|'diff-files', id:string, revision:string) {
  if (!revision) throw Error('patch_changed')
  return route+'?id='+encodeURIComponent(id)+'&revision='+encodeURIComponent(revision)
}

export async function verifyPatch(patch:string, hash?:string) {
  if (!hash || !patch.trim()) return false
  // Match fingerprint() on the exact string the pipeline stored, including embedded CRs.
  const content = JSON.stringify(patch.endsWith('\n') ? patch.slice(0,-1) : patch)
  const digest = await crypto.subtle.digest('SHA-256',new TextEncoder().encode(content))
  return Array.from(new Uint8Array(digest), b => b.toString(16).padStart(2,'0')).join('') === hash
}

export function deliveryLayers(run:Run) {
  const record = run.delivery_record, result = run.result
  return {
    pr:result.pr || record?.receipt?.pr || record?.state || 'notMeasured',
    auto:run.delivery_policy?.auto_merge,
    merged:result.remote_merged === true || !!result.merged_sha || record?.receipt?.remote_merged === true
  }
}

export async function patchParts(id:string, revision:string) {
  type Chunk = {size:number,version:string,data:string}
  const parts: BlobPart[] = []
  let offset = 0, total = 0, version = ''
  do {
    const chunk = await api<Chunk>(artifactPath('patch',id,revision)+'&offset='+offset)
    if (!Number.isSafeInteger(chunk.size) || !chunk.version?.startsWith(revision + ':') || (offset &&
        (total !== chunk.size || version !== chunk.version))) throw Error('patch_changed')
    version = chunk.version
    total = chunk.size
    const part = Uint8Array.from(atob(chunk.data), s => s.charCodeAt(0))
    if (!part.length || offset+part.length > total) throw Error('patch_changed')
    parts.push(part)
    offset += part.length
  } while (offset < total)
  return parts
}

export async function downloadPatch(id:string, revision:string) {
  const parts = await patchParts(id,revision)
  const url = URL.createObjectURL(new Blob(parts,{type:'application/octet-stream'}))
  const link = document.createElement('a')
  link.href = url
  link.download = id+'.patch'
  link.click()
  setTimeout(() => URL.revokeObjectURL(url),30000)
}
