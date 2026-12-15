import { Channel, invoke, isTauri } from '@tauri-apps/api/core'
import { getCurrentWindow } from '@tauri-apps/api/window'

let csrf = ''
let generation: number | undefined
export const native = () => typeof window !== 'undefined' && isTauri()
export const folder = () => invoke<string | null>('choose_folder')
export function watchDrop(onPath: (path: string) => void) {
  if (!native()) return
  const ready = getCurrentWindow().onDragDropEvent(({ payload }) => {
    if (payload.type === 'drop' && payload.paths.length === 1) onPath(payload.paths[0])
  })
  return () => { void ready.then(unlisten => unlisten()) }
}

async function runtime() {
  const info = await invoke<{ connection_generation: number, connected: boolean }>('runtime_info')
  if (!info.connected) throw new Error('disconnected')
  generation ??= info.connection_generation
  // A preview and the subsequent write must target the very same runtime.
  if (generation !== info.connection_generation) throw new Error('runtime_changed')
  return generation
}

export class RequestError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

export async function api<T>(path: string, body?: object, signal?:AbortSignal): Promise<T> {
  let status: number, text: string
  if (native()) {
    const response = await invoke<{ status: number, body: string }>('request', {
      connectionGeneration: await runtime(), path, body: body ?? null, requestId: crypto.randomUUID()
    })
    status = response.status
    text = response.body
  } else {
    if (body && !csrf) csrf = (await api<{ csrf: string }>('contract')).csrf
    const response = await fetch('/api/' + path, {
      signal,
      method: body ? 'POST' : 'GET', credentials: 'same-origin', redirect: 'error',
      headers: body ? { 'Content-Type': 'application/json', 'X-RSI-CSRF': csrf } : {},
      body: body ? JSON.stringify(body) : undefined
    })
    status = response.status
    text = await response.text()
    if (status === 403 || status === 401) csrf = ''
  }
  if (status < 200 || status >= 300) {
    const problem = text.startsWith('{') ? JSON.parse(text) : {}
    throw new RequestError(status, problem.catalog_error || problem.reason_code || (problem.error_code === 'validation_error' && problem.error) || problem.error_code || problem.error || String(status))
  }
  return path.startsWith('patch?') && !path.includes('&offset=') ? text as T : JSON.parse(text)
}

export type Frame = {
  event: 'snapshot' | 'update' | 'resync',
  data: { runtime_epoch: string, project: string, kind?: string, run?: string, stage?: string, status?: string, latest_seq?: number, seq?: number, created?: number }
}
export type FeedStatus = 'connecting' | 'live' | 'polling'
export type EventCursor = {runtime_epoch:string, latest_seq:number, project_seq:number,
  config_revision:number, global_config_revision:number}
type Cursor = { epoch?: string, seq?: number }
type Connect = (project: string, cursor: Cursor, receive: (frame: Frame) => void,
  failed: (closed: boolean) => void) => () => void

const connect: Connect = (project, cursor, receive, failed) => {
  if (native()) {
    const requestId = crypto.randomUUID()
    const onEvent = new Channel<Frame>()
    onEvent.onmessage = receive
    let closed = false
    void runtime().then(connectionGeneration => {
      if (closed) return
      return invoke('subscribe_events', { requestId, project, connectionGeneration, onEvent,
        since: cursor.seq ?? null, runtimeEpoch: cursor.epoch ?? null })
    }).then(() => failed(true), () => failed(true))
    return () => {
      closed = true
      void invoke('unsubscribe_events', { requestId }).catch(() => {})
    }
  }
  const query = new URLSearchParams({ project })
  if (cursor.seq !== undefined) query.set('since', String(cursor.seq))
  if (cursor.epoch) query.set('runtime_epoch', cursor.epoch)
  const source = new EventSource('/api/events/stream?' + query)
  for (const event of ['snapshot', 'update', 'resync'] as const) {
    source.addEventListener(event, message => {
      try {
        receive({ event, data: JSON.parse((message as MessageEvent).data) })
      } catch {
        source.close()
        failed(true)
      }
    })
  }
  // EventSource sends Last-Event-ID on its own reconnects. Keep it alive
  // while polling, replacing it only after a terminal HTTP error.
  source.onerror = () => failed(source.readyState === EventSource.CLOSED)
  return () => source.close()
}

export function follow(project: string, refresh: (frame?: Frame, repair?:boolean) => void,
    status: (state: FeedStatus, gap: boolean) => void, open: Connect = connect, interval = 3000) {
  let seq: number | undefined, epoch: string | undefined, attempt = 0
  let poll: ReturnType<typeof setInterval> | undefined
  let retry: ReturnType<typeof setTimeout> | undefined
  let close = () => {}
  let gap = false, connected = false, recovery = 0, target = 0
  status('connecting', false)
  function start() {
    const ticket = ++attempt
    retry = undefined
    function failed(closed: boolean) {
      if (ticket !== attempt) return
      connected = false
      recovery++
      gap = true
      if (!poll) {
        status('polling', true)
        refresh()
        poll = setInterval(refresh, interval)
      }
      if (closed && !retry) {
        ++attempt
        close()
        retry = setTimeout(start, interval * 2)
      }
    }
    try {
      close = open(project, { epoch, seq }, frame => {
        const { event, data } = frame
        if (ticket !== attempt || data.project !== project || !data.runtime_epoch) return
        if (event === 'update') {
          if (data.runtime_epoch !== epoch || data.seq === undefined || data.seq <= (seq ?? -1)) return
          seq = data.seq
        } else {
          const reset = event === 'resync' || !!epoch && epoch !== data.runtime_epoch
          recovery++
          if (reset) gap = true
          target = data.latest_seq ?? 0
          if (reset || seq === undefined) seq = data.latest_seq
          epoch = data.runtime_epoch
        }
        clearInterval(poll)
        poll = undefined
        connected = true
        status('live', gap)
        refresh(frame, gap)
      }, failed)
    } catch {
      failed(true)
    }
  }
  start()
  function stop() {
    ++attempt
    connected = false
    close()
    clearInterval(poll)
    clearTimeout(retry)
  }
  // Capture this before starting the full read. A delayed response from a
  // previous connection must not acknowledge a subsequent disconnect/reset.
  function beginSnapshot() {
    const ticket = recovery
    return (cursor?:EventCursor) => {
      if (ticket !== recovery || !connected || !gap) return
      const required = Math.max(target, seq ?? 0)
      if (cursor && (cursor.runtime_epoch !== epoch || !Number.isSafeInteger(cursor.latest_seq) ||
          cursor.latest_seq < required)) return
      // Advance through the announced gap, including skipped project IDs.
      // Keep accepting later frames that raced the other snapshot reads.
      seq = required
      gap = false
      status('live', false)
    }
  }
  return Object.assign(stop, {beginSnapshot})
}

export const consolePath = () => native() ? '/console.html' : '/'
export async function syncTray(running: number, takeover: number, latest: string, connected: boolean) {
  if (native() && generation !== undefined) {
    await invoke('set_tray_status', { running, takeover, latest, connected, connectionGeneration: generation })
  }
}
export function nativeLanguage(language: string) {
  if (native()) void invoke('set_native_language', { language }).catch(() => {})
}

export type RuntimeInfo = {kind?:string, mode?:string, connected?:boolean, scope?:string,
  name?:string, connection_generation?:number}
export function localPathsAllowed(info:RuntimeInfo) {
  return info.connected === true && info.kind === 'local' && (!info.mode || info.mode === 'local') &&
    (!info.scope || /^http:\/\/127\.0\.0\.1:\d+$/.test(info.scope))
}
export async function runtimeInfo():Promise<RuntimeInfo> {
  if (!native()) return {mode:'browser'}
  const info = await invoke<RuntimeInfo>('runtime_info')
  if (info.connected) generation ??= info.connection_generation
  return info
}
export async function switchRuntime(mode:string, input:string) {
  const args = {url:mode === 'local' ? null : input.trim(), sshTunnel:mode === 'ssh'}
  if (!native() || !await invoke<boolean>('validate_connection_target',args)) throw Error('invalid_connection')
  await invoke('connect',args)
  // Drop old drafts, connection generation, requests and SSE cursors together.
  location.reload()
}
export type DesktopUpdate = {version:string,check_error?:boolean,percent:number,opened:boolean,downloading:boolean,error:string}
export const checkUpdate = (force=true) => invoke<DesktopUpdate|null>('check_desktop_update',{force})
export const downloadUpdate = () => invoke('download_desktop_update')
export const openLogs = () => invoke('open_runtime_log_directory')
export function openPR(url:string) {
  const parsed = new URL(url)
  if (parsed.protocol !== 'https:' || parsed.username || parsed.password) throw Error('invalid_url')
  if (native()) return invoke('open_url',{url})
  window.open(url,'_blank','noopener,noreferrer')
}
