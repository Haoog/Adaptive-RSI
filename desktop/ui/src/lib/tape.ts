export const tracks = ['planning', 'implementation', 'acceptance', 'review', 'delivery'] as const
export type Tool = { invocation?: string, seq: number, stage?: string, tool: string, created: number,
  duration_ms?: number, status?: string }
export type Failure = {summary?:string,failure_kind?:string,detail?:string,code?:string,stage?:string,fingerprint?:string,frames?:unknown[]}
type Checks = Record<string,{name?:string,passed?:boolean,error?:string,exit_code?:number,argv?:string[],stderr?:string}[]>
export type Checkpoint = {run:string,seq:number,branch:string,node:string,created:number,status:string,
  input_digest:string,output_ref:string,parent_ids:number[],attempt:number}
export type Settlement = {
  code:'settlement_unknown'|'settlement_executed', pending:number, manual_takeover:number, created:number,
  provider:string, model:string, role:string, call_id:string, run:string, provider_request_id?:string
}
export type Run = {
  expected_run_id?:string, task_revision?:string,
  settlement?:Settlement,
  id: string, task:string, project:string, state: string, started: number, ended: number | null, observed_at: number,
  task_status?: {state:string, source:string},
  phases: {phase: string, started: number, ended: number | null, duration?: number | null}[],
  stages: {stage: string, decision?: string, created: number, summary?:string, reason?:string, failure?:Failure}[],
  tools?: Tool[], tools_truncated?: boolean,
  calls?: {role:string,provider:string,model:string,protocol?:string,fallback?:boolean,state:string,created:number,effort:string,seconds:number}[],
  graph_checkpoints?:Checkpoint[], graph_truncated?:boolean,
  learning_trace?:{discovered:number,events:Record<string,number>,drafts:{id:string,status:string,knowledge_id?:string}[]},
  candidate_review?:{run_id:string,revision:string,kind:'original'|'replay'|'static_review',generation?:string,
    commit?:string,base?:string,patch_hash?:string,paths:string[],can_review:boolean,evaluation?:{checks?:Checks}},
  delivery_record?:{revision?:string, state?:string, can_approve?:boolean, receipt?:{pr?:string, remote_merged?:boolean},
    candidate?:{patch?:string,generation?:string,commit?:string}, approval?:{version?:{candidate?:{generation?:string}}}},
  delivery_policy?:{auto_merge?:boolean,mode:string},
  result: { candidate_static_review?:{paths:string[],patch_hash:string}, evaluation?: {checks?:Checks,failures?:Failure[]}, checks?:Checks, failures?:Failure[], files?:string[], patch_hash?:string, pr?:string, human_takeover?:boolean,
    merged_sha?:string, remote_merged?:boolean, summary?:string, changed_files?:string[],
    review?:{findings?:{severity:string,path:string,line:number,title:string,reason:string,suggestion?:string}[]},
    reason?: string, failure?: Failure, stage?: string }
}
export type Segment = { key: string, track: number, label: string, start: number, end?: number,
  status: string, tool?: boolean, incomplete?: boolean, duration?: number }

function lane(stage: string) {
  if (/review/.test(stage)) return 3
  if (/accept|test|check|evaluat|validat|verif/.test(stage)) return 2
  if (/implement|coding|executing/.test(stage)) return 1
  if (/deliver|releas|deploy|merg|approval|pr_open/.test(stage)) return 4
  if (/prepar|plan|analysis/.test(stage)) return 0
  return -1
}

export function segments(run: Run): Segment[] {
  const nodes: Segment[] = []
  const phases = run.phases.filter(p => lane(p.phase) >= 0 && Number.isFinite(p.started))
  for (const [i, p] of phases.entries()) {
    const last = i === phases.length - 1
    const status = last && run.ended != null ? run.state : p.ended == null ? 'running' : 'completed'
    nodes.push({ key: 'phase-' + i, track: lane(p.phase), label: p.phase, start: p.started,
      end: p.ended ?? run.ended ?? undefined, status, incomplete: p.duration === -1,
      duration: p.duration != null && p.duration >= 0 ? 1000 * p.duration : undefined })
  }
  for (const [i, stage] of run.stages.entries()) {
    if (lane(stage.stage) < 0) continue
    nodes.push({ key: 'stage-' + i, track: lane(stage.stage), label: stage.stage,
      start: stage.created, end: stage.created, status: stage.decision || 'completed' })
  }
  const pending = new Map<string, Segment>()
  for (const e of run.tools ?? []) {
    if (!Number.isFinite(e.created)) continue
    const matched = e.invocation && pending.get(e.invocation)
    if (e.status !== 'started' && matched) {
      matched.end = e.created
      matched.status = e.status || 'unpaired'
      matched.duration = e.duration_ms
      pending.delete(e.invocation!)
      continue
    }
    const phase = phases.find(p => p.started <= e.created && (!p.ended || p.ended >= e.created))
    const track = lane(e.stage || phase?.phase || '')
    if (track < 0) continue
    const started = e.status === 'started'
    const node: Segment = { key: 'tool-' + e.seq, label: e.tool, track, tool: true,
      start: e.created, end: started ? undefined : e.created, duration: e.duration_ms,
      status: started ? 'running' : e.status || 'unpaired', incomplete: !started || !e.invocation }
    if (e.invocation && started) pending.set(e.invocation, node)
    nodes.push(node)
  }
  if (run.ended != null) for (const node of pending.values()) {
    node.incomplete = true
    node.end = node.start
    node.status = 'unpaired'
  }
  return nodes
}

export function timeScale(elapsed: number) {
  if (elapsed <= 0) return 1
  const unit = 10 ** Math.floor(Math.log10(elapsed / 5))
  return ( [1, 2, 5, 10].find(n => n * unit * 5 >= elapsed) ?? 10 ) * unit * 5
}

// Clip intervals at the cursor. An eventual failure is not evidence of an
// earlier failure. Live and unpaired events retain their real timestamps.
export function replay(nodes: Segment[], at: number): Segment[] {
  return nodes.filter(n => n.start <= at).map(n => n.end != null && n.end <= at ? n : {
    ...n, end: at, status: 'running', duration: Math.max(0, at - n.start) * 1000
  })
}
