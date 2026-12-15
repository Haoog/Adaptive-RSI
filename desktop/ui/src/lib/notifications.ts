import { notify } from './api.js'
import type { Words } from './i18n.js'
import type { Priority, Summary } from './stages.js'

// Native notification extras only carry project and task. A takeover's id is
// a run id, so use its task for IPC and recover the run from the scoped inbox.
function taskFor(item:Priority) {
  if (item.kind === 'human_takeover') return item.task
  if (item.kind === 'awaiting_approval' || item.kind === 'blocked') return item.id
}

export function notificationPriority(summary:Pick<Summary,'project'|'priorities'>|undefined, project:string, task:string) {
  if (!task || summary?.project !== project) return
  return summary.priorities.find(item => taskFor(item) === task)
}

const MAX_ATTEMPTS = 3, WINDOW_MS = 60000, MAX_PROJECTS = 32
export function inboxNotifications(send = notify, now = Date.now) {
  const seen = new Map<string,Set<string>>()
  let attempts:number[] = []
  return async (instance:string, summary:Summary, name:string, focused:boolean, t:Words) => {
    const {project,priorities} = summary
    const scope = JSON.stringify([instance,project])
    const previous = seen.get(scope)
    const current = new Set<string>()
    const time = now()
    attempts = attempts.filter(at => time - at < WINDOW_MS)
    const pending:Promise<void>[] = []
    let failed = false
    for (const item of priorities) {
      const task = taskFor(item)
      if (!task) continue
      const status = item.settlement_code || item.kind
      const key = JSON.stringify([task,item.id,status])
      if (current.has(key)) continue
      current.add(key)
      // Seed a focused window silently. Count overflow as seen so polling never
      // replays a backlog. A resolved item may still become actionable again.
      if ((!previous && focused) || previous?.has(key) || attempts.length >= MAX_ATTEMPTS) continue
      attempts.push(time)
      pending.push(send({title:t.brand+' · '+name,body:t[status],task,project}).catch(() => {
        seen.get(scope)?.delete(key)
        failed = true
      }))
    }
    seen.delete(scope)
    seen.set(scope,current)
    if (seen.size > MAX_PROJECTS) seen.delete(seen.keys().next().value!)
    await Promise.all(pending)
    return !failed
  }
}
