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

export type RuntimeInfo = {kind?:string, mode?:string, connected?:boolean, scope?:string, owned?:boolean,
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
export type DesktopUpdate = {
  channel:'signed'|'dmg', state:'idle'|'checking'|'latest'|'available'|'downloading'|'verifying'|'ready'|
    'waiting_idle'|'installing'|'restarting'|'opened'|'error',
  version?:string, notes?:string, error_code?:string, percent?:number, reasons?:unknown[],
  authorization_revision?:number, authorization?:{policy:string, scope:string, window:string}
}
type SignedSnapshot = Omit<DesktopUpdate,'channel'> & {bytes?:number, total?:number, stage?:string}
type LegacyUpdate = {version:string, notes?:string, check_error?:boolean, percent:number,
  opened:boolean, downloading:boolean, error:string, error_code?:string}

async function signed(action:'status'|'check'|'download'|'authorize'|'install'|'cancel',
    args:Record<string,unknown> = {}):Promise<DesktopUpdate> {
  const value = await invoke<SignedSnapshot>('native_update',{action,...args})
  if (!value?.state) throw Error('invalid_update_status')
  if (value.state === 'error' && action !== 'status') throw Error(value.error_code || 'update_failed')
  const result:DesktopUpdate = {...value,channel:'signed'}
  if (value.state === 'downloading') {
    if (value.stage === 'verifying') result.state = 'verifying'
    else if (value.total && value.total > 0 && value.bytes != null)
      result.percent = Math.min(100,Math.round(100*value.bytes/value.total))
  }
  return result
}
async function manualDMG(force:boolean):Promise<DesktopUpdate> {
  const row = await invoke<LegacyUpdate|null>('check_desktop_update',{force})
  if (!row) return {channel:'dmg',state:'latest'}
  const state = row.check_error || row.error ? 'error' : row.opened ? 'opened' :
    row.downloading ? 'downloading' : 'available'
  return {...row,channel:'dmg',state}
}
export const updating = (value:DesktopUpdate) =>
  ['checking','downloading','verifying','waiting_idle','installing','restarting'].includes(value.state)

export async function checkUpdate(macOS:boolean):Promise<DesktopUpdate> {
  try {
    const current = await signed('status')
    if (updating(current)) return current
    if (current.error_code === 'updater_key_missing' || current.error_code === 'update_unsupported_platform')
      throw Error(current.error_code)
    return await signed('check')
  } catch (error) {
    // Only a missing capability allows the separate, macOS-only installer.
    // Transport, feed, verification and authorization failures stay on the signed path.
    const code = error instanceof Error ? error.message : String(error)
    if (!macOS || !(['updater_key_missing','update_unsupported_platform'].includes(code) ||
      /^command [`'"]?native_update[`'"]? not found$/i.test(code))) throw error
    return manualDMG(true)
  }
}
export const updateStatus = (channel:DesktopUpdate['channel']) =>
  channel === 'dmg' ? manualDMG(false) : signed('status')
export const cancelUpdate = () => signed('cancel')
export async function downloadUpdate(value:DesktopUpdate) {
  if (value.state !== 'available' || !value.version) throw Error('update_target_changed')
  if (value.channel !== 'dmg') return signed('download')
  await invoke('download_desktop_update')
  return manualDMG(false)
}
export async function installUpdate(value:DesktopUpdate) {
  if (value.channel !== 'signed' || value.state !== 'ready' || !value.version) throw Error('update_not_downloaded')
  // Keep the existing policy. Manual consent applies to this version and this revision only.
  const settings = value.authorization, revision = (value.authorization_revision ?? -1) + 1
  if (!settings || !Number.isSafeInteger(revision) || revision <= 0) throw Error('update_authorization_failed')
  const {policy,scope,window} = settings
  const applied = await signed('authorize',{revision,policy,versionScope:scope,installationWindow:window})
  if (applied.authorization_revision !== revision || !applied.authorization || applied.authorization.policy !== policy ||
      applied.authorization.scope !== scope || applied.authorization.window !== window)
    throw Error('update_authorization_changed')
  if (applied.state !== 'ready' || applied.version !== value.version) throw Error('update_target_changed')
  // Rust owns prepare/renew/commit, cancellation and release of the drain lease.
  return signed('install',{automatic:false,installationWindow:'any',revision})
}

export type NativeNotification = {title:string,body:string,task:string,project:string}
export const notify = (message:NativeNotification) => invoke<void>('notify',message)

type DiagnosticData = {
  format:1, version:string, created:number, included:string[], sqlite_version:string,
  row_counts:Record<'projects'|'tasks'|'runs'|'cases',number>, invalid_evidence_count:number
}
export type DiagnosticPreview = {snapshot?:string,body:string,data:DiagnosticData}
export async function previewDiagnostics():Promise<DiagnosticPreview> {
  const result = await api<{snapshot:string,body:string}|DiagnosticData>('diagnostics/preview?snapshot=true')
  const legacy = 'format' in result
  const snapshot = legacy ? undefined : result.snapshot
  const body = legacy ? JSON.stringify(result,null,2) : result.body
  if (!legacy && (typeof snapshot !== 'string' || !snapshot || typeof body !== 'string'))
    throw Error('invalid_diagnostic_preview')
  const data:DiagnosticData = JSON.parse(body)
  const fields = ['version','row_counts','invalid_evidence_count','sqlite_version']
  const tables = ['projects','tasks','runs','cases'] as const
  if (data?.format !== 1 || typeof data.version !== 'string' || typeof data.sqlite_version !== 'string' ||
      !Number.isFinite(data.created) || !Array.isArray(data.included) || data.included.some(k => !fields.includes(k)) ||
      Object.keys(data).some(k => !['format','created','included',...fields].includes(k)) ||
      !data.row_counts || Object.keys(data.row_counts).length !== tables.length ||
      ![...tables.map(k => data.row_counts[k]),data.invalid_evidence_count].every(n => Number.isSafeInteger(n) && n >= 0))
    throw Error('invalid_diagnostic_preview')
  return {snapshot,body,data}
}
export async function exportDiagnostics(preview:DiagnosticPreview, consent:boolean) {
  if (consent !== true) throw Error('diagnostic_consent_required')
  // Older services cannot pin a preview. Never ask them to recompute the data.
  if (preview.snapshot) {
    const result = await api<{body:string}>('diagnostics/export',{consent,snapshot:preview.snapshot})
    if (result.body !== preview.body) throw Error('diagnostic_preview_changed')
  }
  return preview.body
}
export function saveDiagnostics(body:string) {
  const url = URL.createObjectURL(new Blob([body],{type:'application/json'}))
  const link = document.createElement('a')
  link.download = 'adaptive-rsi-diagnostics.json'
  link.href = url
  try {link.click()} finally {setTimeout(() => URL.revokeObjectURL(url),30000)}
}
export const openLogs = () => invoke('open_runtime_log_directory')
export function openPR(url:string) {
  const parsed = new URL(url)
  if (parsed.protocol !== 'https:' || parsed.username || parsed.password) throw Error('invalid_url')
  if (native()) return invoke('open_url',{url})
  window.open(url,'_blank','noopener,noreferrer')
}
