const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../adaptive_rsi/web/app.js'), 'utf8');
const authSource = fs.readFileSync(path.join(__dirname, '../adaptive_rsi/web/auth.js'), 'utf8');
const experienceSource = fs.readFileSync(path.join(__dirname, '../adaptive_rsi/web/experience.js'), 'utf8');
const usageSource = fs.readFileSync(path.join(__dirname, '../adaptive_rsi/web/usage.js'), 'utf8');
const response = (data, status = 200) => ({ok: status < 400, status, json: async () => data});
const rejected = () => response({error_code: 'update_in_progress'}, 503);
test('structured configuration reasons use localized guidance and safe schema fields', async()=>{
  const page=browser();
  page.context.fetch=async()=>({...response({error:'Generic safe configuration error',error_code:'invalid_configuration',reason_code:'config_field_type',field_path:'limits.concurrency'},400),headers:{get:()=> '0123456789abcdef'}});
  await assert.rejects(page.context.api('config',{values:{}}),error=>
    /字段类型不匹配/.test(error.message)&&error.message.includes('limits.concurrency')&&error.requestId==='0123456789abcdef'&&error.reasonCode==='config_field_type');
});
test('unknown API errors preserve only valid diagnostic IDs and unsafe field paths are omitted', async()=>{
  const page=browser();
  page.context.fetch=async()=>({...response({error:'Unknown safe server failure',error_code:'internal_error',field_path:'<PRIVATE>bad path'},500),headers:{get:()=> '0123456789abcdef'}});
  await assert.rejects(page.context.api('retry',{task:'task'}),error=>
    error.message.includes('诊断标识')&&error.message.includes('0123456789abcdef')&&!error.message.includes('PRIVATE')&&error.evidence.request_id==='0123456789abcdef');
  page.context.fetch=async()=>({...response({error:'Unknown'},500),headers:{get:()=> '<script>not-an-id'}});
  await assert.rejects(page.context.api('retry',{task:'task'}),error=>error.requestId===null&&!error.message.includes('script'));
});
test('malformed error envelopes retain the request ID for diagnostics', async()=>{
  const page=browser();
  for(const data of [null,[],42,'unexpected']){
    page.context.fetch=async()=>({...response(data,500),headers:{get:()=> '0123456789abcdef'}});
    await assert.rejects(page.context.api('retry',{task:'task'}),error=>
      error.requestId==='0123456789abcdef'&&error.evidence.code==='invalid_response'&&error.evidence.request_id===error.requestId);
  }
});
test('a generic structured reason preserves existing specific safe guidance',async()=>{
  const page=browser();
  page.context.fetch=async()=>response({error:"Automation requires the trusted workflow tag's full commit SHA",error_code:'validation_error',reason_code:'config_invalid',field_path:null},400);
  await assert.rejects(page.context.api('config',{values:{}}),error=>error.message.includes('小写'));
});
test('candidate review conflicts and missing revisions prompt a reload in both languages',async()=>{
  const page=browser();
  const i18n=fs.readFileSync(path.join(__dirname,'../adaptive_rsi/web/i18n.js'),'utf8');
  vm.runInContext(i18n.slice(0,i18n.indexOf('const staticText =')),page.context);
  for(const [code,status] of [['candidate_revision_required',428],['candidate_revision_conflict',409],['candidate_evidence_mismatch',409]]){
    page.context.fetch=async()=>response({error_code:code},status);
    for(const [locale,pattern] of [['zh-CN',/重新加载/],['en',/Reload/]]){
      vm.runInContext(`language=${JSON.stringify(locale)}`,page.context);
      await assert.rejects(page.context.api('diff-files?id=run&revision=seen'),err=>
        err.status===status && err.code===code && pattern.test(err.message));
    }
  }
});
test('oversized patch errors are found by error code and localized in both console languages', async()=>{
  const message='Candidate patch exceeds the 2 MiB UI size limit; download it from the run directory instead';
  const page=browser();
  const i18n=fs.readFileSync(path.join(__dirname,'../adaptive_rsi/web/i18n.js'),'utf8');
  const english=vm.runInNewContext(i18n.slice(0,i18n.indexOf('let language'))+';english');
  page.context.fetch=async()=>response({error:message,error_code:'patch_too_large'},413);
  await assert.rejects(page.context.api('patch?id=run'),error=>{
    assert.equal(error.code,'patch_too_large');
    assert.match(error.message,/2 MiB/);
    assert.match(error.message,/该运行的目录/);
    return true;
  });
  const localized='补丁超过 2 MiB 的界面预览上限，请到该运行的目录下载完整补丁。';
  page.context.t=value=>english[value]??value;
  assert.match(page.context.t(localized),/2 MiB preview limit/);
  assert.match(page.context.t(localized),/download it from the run directory/);
});
test('workflow inspection retry errors reach the UI in both languages', async()=>{
  const message='Unable to inspect this workflow right now; retry after the GitHub request succeeds';
  const page=browser();
  const i18n=fs.readFileSync(path.join(__dirname,'../adaptive_rsi/web/i18n.js'),'utf8');
  vm.runInContext(i18n.slice(0,i18n.indexOf('const staticText =')),page.context);
  page.context.fetch=async()=>response({error:message,error_code:'validation_error'},400);
  for(const [locale,expected] of [
    ['zh-CN','暂时无法读取此工作流。请等待 GitHub 请求恢复后重试。'],
    ['en','This workflow could not be inspected temporarily. Wait for GitHub requests to recover, then try again.']
  ]){
    vm.runInContext(`language=${JSON.stringify(locale)}`,page.context);
    await assert.rejects(page.context.api('release-authorize',{project:'a',kind:'release',workflow:'.github/workflows/deploy.yml'}),error=>{
      assert.equal(error.code,'validation_error');
      assert.equal(error.message,expected);
      assert.notEqual(error.message,'Invalid request');
      return true;
    });
  }
});
test('refreshing workflow choices bypasses cached disabled state and explains why it is unavailable', async()=>{
  const page=browser(),calls=[];
  page.node('config-scope').value='project';
  let enabled=false;
  page.context.fetch=async url=>{
    calls.push(url);
    return response({workflows:[
      {workflow:'.github/workflows/deploy.yml',name:'Deploy',compatible:enabled,
        reason_code:enabled?'':'workflow_disabled'},
      {workflow:'.github/workflows/legacy.yml',name:'Legacy',compatible:false,reason_code:'workflow_incompatible'}
    ]});
  };
  const refresh=page.node('release-workflows-refresh').handlers.click;
  assert.equal(typeof refresh,'function');
  await refresh();
  let option=page.node('release-workflow-list').children.find(item=>item.value==='.github/workflows/deploy.yml');
  assert.ok(option.disabled);
  assert.match(option.textContent,/工作流已禁用/);
  const incompatible=page.node('release-workflow-list').children.find(item=>item.value==='.github/workflows/legacy.yml');
  assert.ok(incompatible.disabled);
  assert.match(incompatible.textContent,/工作流不符合自动交付要求/);
  enabled=true;
  await refresh();
  option=page.node('release-workflow-list').children.find(item=>item.value==='.github/workflows/deploy.yml');
  assert.equal(option.disabled,false);
  assert.ok(calls.every(url=>url.includes('refresh=true')));
  const i18n=fs.readFileSync(path.join(__dirname,'../adaptive_rsi/web/i18n.js'),'utf8');
  const translations=vm.runInNewContext(i18n.slice(0,i18n.indexOf('const staticText ='))+
    ';["工作流已禁用，请在 GitHub 仓库中启用后刷新。","暂时无法检查此工作流，请刷新重试。","工作流不符合自动交付要求，请检查所需输入。"].map(key=>english[key])');
  assert.deepEqual(JSON.parse(JSON.stringify(translations)),[
    'This workflow is disabled. Enable it in the GitHub repository, then refresh.',
    'This workflow could not be inspected temporarily. Refresh and try again.',
    'This workflow is incompatible with automatic delivery. Check its required inputs.'
  ]);
});
function descendants(node) {
  return (node.children || []).flatMap(child => child.isConnected === false ? [] : [child, ...descendants(child)]);
}

test('weekly retrospective uses the chosen local SHA and keeps manual preview available', async () => {
  const page = browser(), posts = [], main = 'a'.repeat(40);
  page.document.body = page.node('test-body');
  page.context.language = 'zh-CN';
  page.context.navigator = {};
  let schedule = {};
  page.context.fetch = async (url, options) => {
    assert.match(url, /^\/api\/maintenance-review/);
    if (options.body) {
      const body = JSON.parse(options.body);
      posts.push(body);
      schedule = {enabled: body.schedule, start: body.start || schedule.start, next_at: body.schedule ? 100 : null,
        summary: {base: main, end: main, main, cursor: null, generated_at: 50, commits: []}};
      return response(schedule);
    }
    if (url.includes('&preview=1')) {
      assert.match(url, new RegExp('&start=' + main + '$'));
      return response({commits: []});
    }
    return response({cursor: null, main, schedule, paused: true, signal: {status: 'investigate'}, rules: [], reviews: []});
  };
  page.context.MutationObserver = class { observe() {} };
  const ready = [], listen = page.document.addEventListener;
  page.document.addEventListener = (event, handler) => {
    if (event === 'DOMContentLoaded') ready.push(handler);
    else listen(event, handler);
  };
  vm.runInContext(experienceSource, page.context);
  ready.forEach(handler => handler());
  const button = (root, label) => descendants(root).find(node => node.tagName === 'BUTTON' && node.textContent === label);
  await button(page.node('view-usage'), '主线复盘与已确认规则').handlers.click();
  const dialog = page.document.body.children.find(node => node.tagName === 'DIALOG');
  await button(dialog, '以当前本地主线为起点').handlers.click();
  await button(dialog, '开启每周摘要').handlers.click();
  assert.deepEqual(posts[0], {project: 'a', schedule: true, start: main});
  assert.ok(descendants(dialog).some(node => node.textContent === '项目暂停期间不生成摘要。'));
  assert.ok(descendants(dialog).some(node => node.textContent.startsWith('下次生成')));
  assert.ok(descendants(dialog).some(node => node.textContent.startsWith('上次生成')));
  await button(dialog, '预览下一批主线提交').handlers.click();
  assert.equal(descendants(dialog).filter(node => node.textContent === '这批没有新增主线提交。').length, 2);
  await button(dialog, '关闭每周摘要').handlers.click();
  assert.deepEqual(posts[1], {project: 'a', schedule: false});
  assert.ok(button(dialog, '开启每周摘要'));
});

function editorForm(controls, className) {
  const editor = descendants(controls).find(node => node.className === className);
  return editor && descendants(editor).find(node => node.tagName === 'FORM');
}

function supplementForm(controls) {
  return editorForm(controls, 'task-supplement-editor');
}

async function waitFor(predicate) {
  const deadline = Date.now() + 5000;
  while (!predicate()) {
    assert.ok(Date.now() < deadline, 'asynchronous request reached its expected checkpoint');
    await new Promise(setImmediate);
  }
}
const snapshot = (version = '0.2.0', csrf = 'original-csrf') => ({
  version, csrf, update: {busy: false},
  projects: [{id: 'a', name: 'A', paused: true}, {id: 'b', name: 'B', paused: true}]
});

function browser(savedSession = new Map(), beforeLoad = null) {
  const nodes = new Map(), listeners = new Map(), windowListeners = new Map(), timers = [], local = new Map(), session = savedSession;
  let created = 0, nextTimer = 0;
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, {
      id, _value: '', textContent: '',
      get value() {return this.tagName === 'SELECT' ? this.children.find(option=>option.selected)?.value || '' : this._value;},
      set value(value) {this._value=value;if(this.tagName === 'SELECT')for(const option of this.children)option.selected=option.value===value;},
      get selectedOptions() {return this.children.filter(option=>option.selected);},
      dataset: {}, handlers: {}, options: [], children: [], disabled: false,
      attributes: {}, classList: {toggle() {}, add() {}, remove() {}}, isConnected: true,
      addEventListener(type, handler) { this.handlers[type] = handler; },
      closest() { return this.id.endsWith('-form') ? this : this.form; },
      replaceChildren(...children) { this.options = children; this.children = children; },
      append(...children) { this.children.push(...children); if(this.tagName === 'SELECT')this.options=this.children; },
      prepend(...children) { this.children.unshift(...children); },
      remove() { this.isConnected=false;nodes.delete(this.id); },
      insertBefore(child, sibling) { this.children.splice(this.children.indexOf(sibling), 0, child); },
      querySelectorAll() { return []; },
      querySelector(selector) { return selector==='[data-form-error]'?this.children.find(child=>child.dataset?.formError!==undefined):null; },
      setAttribute(name,value) { this.attributes[name]=value; this[name]=value; },
      hasAttribute(name) { return Object.hasOwn(this.attributes, name) || name==='data-unit-for' && !!this.dataset.unitFor; },
      focus() {}, scrollIntoView() {},
      showModal() { this.open = true; },
      close() { this.open = false; this.handlers.close?.({target:this}); }
    });
    return nodes.get(id);
  };
  const document = {
    getElementById: node,
    querySelectorAll: () => [],
    querySelector: () => null,
    activeElement: null,
    addEventListener(type, handler) { listeners.set(type, handler); },
    createElement: tag => Object.assign(node('element-' + ++created), {tagName: tag.toUpperCase(), ...(tag === 'input' ? {checked: false} : {})}),
    createTextNode: text => ({textContent: text})
  };
  const storage = values => ({
    getItem(key) { return values.has(key) ? values.get(key) : null; },
    setItem(key, value) { values.set(key, String(value)); },
    removeItem(key) { values.delete(key); },
    clear() { values.clear(); }
  });
  const defaultFetch = (_url, {signal} = {}) => new Promise((_resolve, reject) => {
    if (!signal) return;
    if (signal.aborted) reject(new DOMException('Aborted', 'AbortError'));
    else signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), {once: true});
  });
  const context = vm.createContext({
    document, window: {addEventListener(type, handler) { windowListeners.set(type, handler); }}, initialState: snapshot(), structuredClone, URLSearchParams,
    localStorage: storage(local), sessionStorage: storage(session), t: value => value,
    AbortController, DOMException, queueMicrotask, TextEncoder, crypto: require('node:crypto').webcrypto,
    fetch: defaultFetch,
    setInterval() {}, clearInterval() {},
    setTimeout(callback, delay) { const timer = {id: ++nextTimer, callback, delay, active: true}; timers.push(timer); return timer.id; },
    clearTimeout(id) { const timer = timers.find(value => value.id === id); if (timer) timer.active = false; },
    location: {reload() { throw new Error('A version change must retain pending forms'); }},
    lastAction: null
  });
  if (beforeLoad) beforeLoad(context);
  vm.runInContext(source, context);
  // The app starts a boot refresh; abort its isolated request so each test owns its fetches.
  vm.runInContext('refreshController?.abort();refreshSequence++;refreshPromise=null;refreshController=null;refreshProject=null;refreshKey=null;refreshQueued=false;refreshWaiters.splice(0);clearTimeout(refreshPollTimer);', context);
  vm.runInContext('originalSafe=safe; originalRender=render; state=initialState; scopeInitialized=true; projectId="a"; render=()=>{}; safe=fn=>{lastAction=fn();return lastAction;}', context);
  node('project-select').options = [{value: 'a', text: 'A'}, {value: 'b', text: 'B'}];
  return {
    context, node, document, timers, sessionData: session, listeners, windowListeners,
    input(id, form) { const target = node(id); target.form = node(form); listeners.get('input')({target}); target.handlers.input?.({target}); },
    submit(form) { node(form).handlers.submit({target: node(form), preventDefault() {}}); return context.lastAction; },
    async resume() {
      await new Promise(setImmediate);
      const waits = timers.filter(timer => timer.active && timer.delay === 1000);
      assert.equal(waits.length, 1, 'one pending update wait');
      waits[0].active = false; waits[0].callback();
    },
    fireTimer(delay) {
      const timer = timers.find(value => value.active && value.delay === delay);
      assert.ok(timer, `pending ${delay}ms timer`); timer.active = false; timer.callback();
    }
  };
}

test('settings edited during the acknowledgement refresh keep the saved baseline and the draft', async () => {
  const page = browser(), field = page.node('call-limit');
  Object.assign(field, {dataset: {path: 'limits.daily_calls'}, type: 'number', value: '30'});
  page.document.querySelectorAll = selector => selector === '[data-path]' ? [field] : [];
  page.node('config-scope').value = 'project';
  page.node('work-start').value = '0';
  page.node('work-end').value = '24';
  page.node('checks-json').value = '[]';
  vm.runInContext('view="settings"; settingsBaseline={limits:{daily_calls:20},schedule:{working_hours:[0,24]},github:{labels:[]},checks:[]}; renderSettings=()=>{$("call-limit").value="30";}', page.context);
  let finishRefresh;
  page.context.fetch = async (url) => url.split('?')[0].endsWith('/state')
    ? new Promise(resolve => { finishRefresh = () => resolve(response(snapshot())); })
    : response({saved: true, config: {limits: {daily_calls: 30}}});
  const pending = page.submit('settings-form');
  await new Promise(setImmediate);
  assert.equal(vm.runInContext('settingsBaseline?.limits.daily_calls', page.context), 30);
  field.value = '20';
  page.input('call-limit', 'settings-form');
  finishRefresh();
  await pending;
  assert.equal(field.value, '20');
  assert.equal(vm.runInContext('settingsBaseline.limits.daily_calls', page.context), 30);
});

function settingsSavePage(scope = 'project') {
  const page = browser(), field = page.node('weight'), posts = [];
  Object.assign(field, {type: 'number', dataset: {path: 'schedule.weight'}, checked: false});
  const fields = [field, ...['schedule-mode', 'work-start', 'work-end', 'issue-labels', 'checks-json', 'advanced-json'].map(page.node)];
  page.document.querySelectorAll = selector => selector === '[data-path]' ? [field] : [];
  page.node('settings-form').querySelectorAll = selector => selector === 'input,textarea,select' ? fields : selector === '[data-path]' ? [field] : [];
  page.node('config-scope').value = scope;
  const config = {schedule: {weight: 1, working_hours: [0, 24]}, github: {labels: []}, checks: []};
  page.context.initialState.config = structuredClone(config);
  page.context.initialState.projects.forEach(project => { project.config = structuredClone(config); });
  // Only rendering and unrelated refreshes are isolated; app.js owns submit, input,
  // scope/project navigation, baseline acknowledgement and draft persistence/restoration.
  vm.runInContext(`view='settings';renderNavigation=()=>{};renderSettings=()=>{
    settingsBaseline=structuredClone(settingsKey()==='global'?state.config:currentProject().config);
    settingsContext=settingsKey();settingsModes.set(settingsBaseline,'custom');
    $('weight').value=String(settingsBaseline.schedule.weight);$('schedule-mode').value='custom';
    $('work-start').value='0';$('work-end').value='24';$('checks-json').value='[]';
    settingsClean.set(settingsContext,JSON.stringify(settingsValues()));restoreSettingsDraft();
  };render=()=>{if(!settingsBaseline)renderSettings();};render();`, page.context);
  page.context.refresh = async () => {};
  let resolveSave, rejectSave;
  page.context.fetch = async (_url, options) => {
    const post = JSON.parse(options.body); posts.push(post);
    return new Promise((resolve, reject) => { resolveSave = resolve; rejectSave = reject; });
  };
  return Object.assign(page, {
    posts, field,
    edit(value) { field.value = String(value); page.input('weight', 'settings-form'); page.node('settings-form').handlers.input(); },
    project(id) { page.node('project-select').value = id; page.node('project-select').handlers.change(); },
    scope(value) { page.context.changeSettingsScope(value); },
    finish(outcome = 'success') {
      if (outcome === 'network') { rejectSave(new TypeError('connection lost')); return; }
      if (outcome === 'failure') { resolveSave(response({error: 'Project not found'}, 404)); return; }
      if (outcome === 'timeout') { resolveSave(rejected()); return; }
      const post = posts.at(-1), target = post.project === null ? page.context.initialState : page.context.initialState.projects.find(project => project.id === post.project);
      target.config.schedule.weight = post.values.schedule?.weight ?? target.config.schedule.weight;
      resolveSave(response({saved: true, config: structuredClone(target.config)}));
    },
    storedWeight(key) { return vm.runInContext(`draftStore.get('settings',${JSON.stringify(key)})?.values.find(entry=>entry.path==='schedule.weight')`, page.context); }
  });
}

function productionSettingsPage(scope) {
  const page = browser(), fields = [];
  const html = fs.readFileSync(path.join(__dirname, '../adaptive_rsi/web/index.html'), 'utf8').split('<form id="settings-form">')[1].split('</form>')[0];
  for (const match of html.matchAll(/<(input|select|textarea)\b([^>]*)>/g)) {
    const attrs = Object.fromEntries([...match[2].matchAll(/([\w-]+)="([^"]*)"/g)].map(item => [item[1], item[2]]));
    const node = page.node(attrs.id || 'control-' + fields.length);
    Object.assign(node, {id: attrs.id || '', type: attrs.type || match[1], tagName: match[1].toUpperCase(), checked: false, form: page.node('settings-form')});
    for (const [key, value] of Object.entries(attrs)) if (key.startsWith('data-')) node.dataset[key.slice(5).replace(/-([a-z])/g, (_, letter) => letter.toUpperCase())] = value;
    node.hasAttribute = key => Object.hasOwn(attrs, key);
    let value = ''; Object.defineProperty(node, 'value', {get: () => value, set: next => { value = String(next); }});
    const content = html.slice(match.index + match[0].length).split('</' + match[1] + '>')[0];
    node.options = match[1] === 'select' ? [...content.matchAll(/<option value="([^"]*)"/g)].map(item => ({value: item[1]})) : [];
    fields.push(node);
  }
  const select = selector => {
    if (selector === 'input,textarea,select') return fields;
    if (selector === '[data-path]') return fields.filter(node => node.dataset.path);
    if (selector === '[data-unit-for]') return fields.filter(node => node.dataset.unitFor);
    if (selector === '[data-schedule-preset]') return fields.filter(node => node.dataset.schedulePreset);
    if (selector === '[data-unit-for], [data-schedule-preset]') return fields.filter(node => node.dataset.unitFor || node.dataset.schedulePreset);
    const exact = selector.match(/^\[data-(path|unit-for)="([^"]+)"\]$/);
    if (exact) return fields.filter(node => node.dataset[exact[1] === 'path' ? 'path' : 'unitFor'] === exact[2]);
    const prefix = selector.match(/^\[data-path\^="([^"]+)"\]$/);
    return prefix ? fields.filter(node => node.dataset.path?.startsWith(prefix[1])) : [];
  };
  page.document.querySelectorAll = select; page.document.querySelector = selector => select(selector)[0] || null;
  page.node('settings-form').querySelectorAll = select;
  const prior = page.node('settings-form').querySelector.bind(page.node('settings-form'));
  page.node('settings-form').querySelector = selector => select(selector)[0] || prior(selector);
  const config = JSON.parse(require('node:child_process').execFileSync(process.env.PYTHON || 'python3', ['-B', '-c', 'import json; from adaptive_rsi.config import DEFAULTS; print(json.dumps(DEFAULTS))'], {cwd: path.join(__dirname, '..'), encoding: 'utf8'}));
  page.context.initialState.config = structuredClone(config);
  page.context.initialState.projects.forEach(project => { project.config = structuredClone(config); project.overrides = {}; });
  Object.assign(page.context, {URL, navigator: {}, history: {replaceState() {}, pushState() {}}, language: 'zh-CN'});
  page.context.window.addEventListener = () => {}; page.context.window.scrollTo = () => {};
  vm.runInContext(experienceSource, page.context);
  // Keep production renderSettings, refresh, draft restoration and dirty status.
  // Isolate only unrelated panels and their background requests.
  vm.runInContext(`view='settings';renderCapabilities=async()=>{};loadReleaseWorkflows=async()=>{};
    renderNavigation=()=>{};window.RSIExperience.refreshed=()=>{};
    render=()=>{if(!settingsBaseline)renderSettings();};`, page.context);
  page.node('config-scope').value = scope; page.context.renderSettings();
  const server = structuredClone(page.context.initialState), posts = [];
  let acknowledge;
  page.context.fetch = async (url, options) => {
    if (url.includes('/state?')) return response({...structuredClone(server), selected_project: new URLSearchParams(url.split('?')[1]).get('project')});
    const post = JSON.parse(options.body); posts.push(post);
    const target = post.project === null ? server : server.projects.find(project => project.id === post.project);
    page.context.deepMerge(target.config, post.values);
    if (post.project !== null) page.context.deepMerge(target.overrides, post.values);
    const saved = structuredClone(target.config);
    return new Promise(resolve => { acknowledge = () => resolve(response({saved: true, config: saved})); });
  };
  const weight = select('[data-path="schedule.weight"]')[0];
  return Object.assign(page, {server, posts, weight,
    edit(selector, value) {
      const node = select(selector)[0]; node.value = value;
      page.input(node.id || 'control-' + fields.indexOf(node), 'settings-form');
      page.node('settings-form').handlers.input(); page.context.window.RSIProduct.dirtyStatus();
    },
    async navigate(back) {
      if (scope === 'project') { page.node('project-select').value = back ? 'a' : 'b'; page.node('project-select').handlers.change(); }
      else page.context.changeSettingsScope(back ? 'global' : 'project');
      await page.context.refresh();
    },
    finish() { acknowledge(); }
  });
}

for (const scope of ['project', 'global']) {
  for (const external of ['none', 'unrelated-field', 'same-field']) {
    test(`production settings restore after GET sees pending ${scope} save with ${external} conflict`, async () => {
      const page = productionSettingsPage(scope), key = scope === 'project' ? 'a' : 'global';
      const target = scope === 'project' ? page.server.projects[0] : page.server;
      page.edit('[data-path="schedule.weight"]', '2'); const pending = page.submit('settings-form');
      page.edit('[data-path="schedule.weight"]', '1');
      if (external === 'unrelated-field') page.edit('[data-path="limits.retries"]', '7');
      if (external === 'same-field') target.config.schedule.weight = 6;
      if (external === 'unrelated-field') target.config.limits.retries = 8;
      assert.equal(target.config.schedule.weight, external === 'same-field' ? 6 : 2, 'server commits before POST acknowledgement');
      await page.navigate(false); await page.navigate(true);
      assert.equal(vm.runInContext('settingsBaseline.schedule.weight', page.context), external === 'same-field' ? 6 : 2, 'navigation GET observes the committed baseline');
      assert.equal(page.weight.value, external === 'same-field' ? '6' : '1', 'only a baseline change belonging to this save preserves the newer draft');
      if (external === 'unrelated-field') assert.equal(page.document.querySelector('[data-path="limits.retries"]').value, '8', 'unrelated external conflicts retain server values');
      if (external !== 'none') assert.match(page.node('toast').textContent, /冲突字段/);
      page.finish(); await pending;
      if (external === 'same-field') return;
      assert.equal(page.weight.value, '1');
      assert.equal(page.node('save-note').dataset.state, 'dirty');
      const stored = vm.runInContext(`draftStore.get('settings',${JSON.stringify(key)})`, page.context);
      assert.equal(stored.values.find(entry => entry.path === 'schedule.weight').baselineValue, 2);
      assert.equal(stored.values.find(entry => entry.path === 'schedule.weight').value, '1');
    });
  }
}

for (const scope of ['project', 'global']) {
  for (const navigation of ['same', 'project-away', 'project-round-trip', 'scope-away', 'scope-round-trip']) {
    for (const newer of [1, 2, 3]) {
      test(`pending settings save preserves ${scope} weight ${newer} after ${navigation}`, async () => {
        const page = settingsSavePage(scope), key = scope === 'project' ? 'a' : 'global';
        page.edit(2); const pending = page.submit('settings-form');
        page.edit(newer);
        const leave = () => navigation.startsWith('project-') ? page.project('b') : page.scope(scope === 'project' ? 'global' : 'project');
        const back = () => navigation.startsWith('project-') ? page.project('a') : page.scope(scope);
        if (navigation !== 'same') {
          leave();
          // Project navigation shares the global scope; all other destinations own a separate draft.
          if (scope !== 'global' || !navigation.startsWith('project-')) page.edit(4);
          if (navigation.endsWith('round-trip')) back();
        }
        const visibleBefore = page.field.value;
        page.finish(); await pending;
        if (navigation.endsWith('away')) {
          assert.equal(page.field.value, visibleBefore, 'an acknowledgement cannot overwrite the visible scope'); back();
        }
        assert.equal(page.field.value, String(newer));
        assert.equal(vm.runInContext('settingsBaseline.schedule.weight', page.context), 2);
        assert.equal(vm.runInContext('pendingSettingsSaves.size', page.context), 0);
        if (newer === 2) {
          assert.equal(vm.runInContext(`settingsDrafts.has(${JSON.stringify(key)})`, page.context), false);
          assert.equal(page.storedWeight(key), undefined, 'equal acknowledged input is no longer dirty');
        } else {
          assert.equal(page.storedWeight(key).value, String(newer));
          assert.equal(page.storedWeight(key).baselineValue, 2);
        }
        const savedAgain = page.submit('settings-form'); page.finish(); await savedAgain;
        assert.deepEqual(page.posts[1], {project: scope === 'project' ? 'a' : null, values: newer === 2 ? {} : {schedule: {weight: newer}}});
        assert.equal(page.storedWeight(key), undefined, 'a subsequent save clears the draft');
        // Undoing to the new baseline must also clear a fresh draft once pending ownership is gone.
        page.edit(5); page.edit(newer);
        assert.equal(vm.runInContext(`settingsDrafts.has(${JSON.stringify(key)})`, page.context), false);
        assert.equal(page.storedWeight(key), undefined);
        if (navigation !== 'same' && (scope !== 'global' || !navigation.startsWith('project-'))) {
          leave(); assert.equal(page.field.value, '4', 'the other scope retains its independent draft');
        }
      });
    }
  }
}

for (const outcome of ['failure', 'network', 'timeout']) {
  for (const navigation of ['same', 'project-away', 'project-round-trip', 'scope-away']) {
    for (const newer of [1, 3]) {
      test(`pending settings save ${outcome} cleans against the old baseline after ${navigation} with weight ${newer}`, async () => {
        const page = settingsSavePage(); page.edit(2); const pending = page.submit('settings-form');
        // Attach rejection handling before resolving the mock transport.
        const failed = assert.rejects(pending, outcome === 'failure' ? /项目已不存在/ : outcome === 'network' ? /无法连接本地服务/ : /更新尚未完成/);
        page.edit(newer);
        if (navigation.startsWith('project-')) page.project('b');
        if (navigation === 'scope-away') page.scope('global');
        if (navigation === 'project-round-trip') page.project('a');
        const visibleBefore = page.field.value;
        page.finish(outcome);
        if (outcome === 'timeout') {
          // Exercise api()'s real update timeout without waiting two minutes.
          await new Promise(setImmediate);
          vm.runInContext('Date.now=()=>Number.MAX_SAFE_INTEGER', page.context);
          page.context.fetch = async () => response({...snapshot(), update: {busy: true}});
          await page.resume();
        }
        await failed;
        if (outcome === 'timeout') vm.runInContext('Date.now=()=>'+Date.now(), page.context);
        assert.equal(page.field.value, visibleBefore);
        assert.equal(vm.runInContext('pendingSettingsSaves.size', page.context), 0);
        if (navigation === 'scope-away') page.scope('project'); else if (navigation === 'project-away') page.project('a');
        assert.equal(page.field.value, String(newer));
        assert.equal(vm.runInContext('settingsBaseline.schedule.weight', page.context), 1);
        assert.equal(vm.runInContext('settingsDrafts.has("a")', page.context), newer !== 1);
        assert.equal(page.storedWeight('a')?.baselineValue, newer === 1 ? undefined : 1);
        // The failed request must release ownership so retry and ordinary undo work.
        page.context.fetch = async (_url, options) => { page.posts.push(JSON.parse(options.body)); page.context.initialState.projects[0].config.schedule.weight = newer; return response({saved: true, config: {schedule: {weight: newer}}}); };
        await page.submit('settings-form');
        assert.equal(page.posts.length, 2);
        assert.deepEqual(page.posts[1].values, newer === 1 ? {} : {schedule: {weight: newer}});
        page.edit(5); page.edit(newer); assert.equal(page.storedWeight('a'), undefined);
      });
    }
  }
}

test('update check acknowledgment replaces stale failure and disables only update controls', async () => {
  const page=browser();
  vm.runInContext('state.update={state:"error",reason:"old-check-error",busy:false};renderUpdate()',page.context);
  assert.match(page.node('update-status').textContent,/old-check-error/);
  page.context.fetch=async()=>response({started:true,update:{state:'checking',busy:false}});
  page.node('check-update').handlers.click();await page.context.lastAction;
  assert.match(page.node('update-status').textContent,/正在检查更新/);
  assert.doesNotMatch(page.node('update-status').textContent,/old-check-error/);
  assert.equal(page.node('check-update').disabled,true);
  assert.equal(page.node('apply-update').disabled,true);
  assert.equal(vm.runInContext('state.update.busy',page.context),false);
  vm.runInContext('state.update={state:"available",version:"9.0.0",busy:false};renderUpdate()',page.context);
  assert.equal(page.node('check-update').disabled,false);
  assert.equal(page.node('apply-update').disabled,false);
});

test('update check acknowledgment preserves a fast completed result', async () => {
  const page=browser();
  page.context.fetch=async()=>response({started:true,update:{state:'up_to_date',busy:false}});
  page.node('check-update').handlers.click();await page.context.lastAction;
  assert.match(page.node('update-status').textContent,/已是最新稳定版/);
  assert.equal(page.node('check-update').disabled,false);
  assert.equal(page.node('apply-update').disabled,true);
});

test('primary rate limit shows retry time in both languages and enables checking at reset', () => {
  const reset=1792998274;
  for(const locale of ['zh-CN','en']){
    const page=browser();
    const i18n=fs.readFileSync(path.join(__dirname,'../adaptive_rsi/web/i18n.js'),'utf8');
    // Load the real dictionary and translator without static DOM traversal.
    vm.runInContext(i18n.slice(0,i18n.indexOf('const staticText =')),page.context);
    vm.runInContext(`language=${JSON.stringify(locale)};Date.now=()=>${(reset-1)*1000};state.update={state:'error',reason:'GitHub HTTP 403',reason_code:'github_primary_rate_limit',rate_limit_until:${reset},busy:false};renderUpdate();`,page.context);
    const expectedTime=vm.runInContext(`new Date(${reset}*1000).toLocaleString(language)`,page.context);
    assert.ok(page.node('update-status').textContent.includes(expectedTime));
    assert.match(page.node('update-status').textContent,locale==='en'?/anonymous API quota is exhausted/:/匿名 API 额度已用尽/);
    assert.match(page.node('update-status').textContent,locale==='en'?/paused until then/:/暂停更新请求/);
    assert.equal(page.node('check-update').disabled,true);
    assert.equal(page.node('apply-update').disabled,true);
    vm.runInContext(`Date.now=()=>${reset*1000};renderUpdate();`,page.context);
    assert.equal(page.node('check-update').disabled,false);
    assert.match(page.node('update-status').textContent,locale==='en'?/ready to retry/:/已到，可重试/);
    vm.runInContext('state.update={state:"error",reason:"GitHub HTTP 403",busy:false};renderUpdate();',page.context);
    // 无额度标记的 GitHub HTTP 码走结构化说明分支，两种语言都不再直出原文片段。
    assert.match(page.node('update-status').textContent,
      locale==='en'?/GitHub HTTP 403: could not reach the official release feed/:/无法访问 GitHub 发布接口（HTTP 403）/);
    assert.equal(page.node('check-update').disabled,false);
  }
});

test('every fixed updater reason emitted by updates.py is localized for both console languages', () => {
  const py = fs.readFileSync(path.join(__dirname, '../adaptive_rsi/updates.py'), 'utf8');
  const i18n = fs.readFileSync(path.join(__dirname, '../adaptive_rsi/web/i18n.js'), 'utf8');
  const apiBlock = source.slice(source.indexOf('const apiErrors={'), source.indexOf('function reviseForm'));
  const apiErrors = JSON.parse('{' + apiBlock.slice(apiBlock.indexOf('{') + 1, apiBlock.lastIndexOf('}')) + '}');
  const englishBlock = i18n.slice(i18n.indexOf('const english = {'), i18n.indexOf('let language ='));
  const english = JSON.parse(englishBlock.slice(englishBlock.indexOf('{'), englishBlock.lastIndexOf('}') + 1));
  const emitted = new Set();
  // 原因只从这些写入点进入 update-status：恢复模式、检查失败、内联 reason 字面量。
  for (const pattern of [/recovery_required\([^,\n]+,\s*"((?:[^"\\]|\\.)*)"\)/g,
                         /check_failure\([^,\n]+,\s*"((?:[^"\\]|\\.)*)"\)/g,
                         /"reason":\s*"((?:[^"\\]|\\.)*)"/g])
    for (const match of py.matchAll(pattern)) emitted.add(match[1]);
  // apply 的 except 会把 download/release_info/extract_bundle/version/apply 内
  // 抛出的 ValueError 文本原样写入 reason，这些固定文案同样必须可映射。
  const span = (signature, terminator) => {
    const start = py.indexOf(signature);
    assert.ok(start >= 0, 'updates.py contains ' + signature);
    const end = py.slice(start + 1).search(terminator);
    return py.slice(start, end < 0 ? undefined : start + 1 + end);
  };
  for (const name of ['def version(', 'def download(', 'def release_info(', 'def extract_bundle('])
    for (const match of span(name, /\ndef /).matchAll(/ValueError\(\s*"((?:[^"\\]|\\.)*)"/g)) emitted.add(match[1]);
  for (const match of span('    def apply(self, status):', /\n    def |\ndef /).matchAll(/ValueError\(\s*"((?:[^"\\]|\\.)*)"/g)) emitted.add(match[1]);
  assert.ok(emitted.size >= 36, 'reason extraction should cover every updater literal, found ' + emitted.size);
  // "GitHub HTTP <码>" 含动态内容，由 renderUpdate 的结构化分支渲染，不进映射键。
  const structured = reason => /^GitHub HTTP \d+$/.test(reason);
  const unmapped = [...emitted].filter(reason => !structured(reason) && !Object.hasOwn(apiErrors, reason));
  assert.deepEqual(unmapped, [], 'updates.py emits update reasons the console cannot localize');
  // 既有条目的英文值沿用改写风格；其余更新器原因英文界面必须显示原文。
  const restated = new Set(['Restart plan is missing; inspect installations before admitting work']);
  for (const [reason, localized] of Object.entries(apiErrors)) {
    if (!emitted.has(reason)) continue;
    assert.ok(Object.hasOwn(english, localized), 'english dictionary misses the updater reason: ' + reason);
    if (!restated.has(reason)) assert.equal(english[localized], reason, 'English UI must show the original updater reason: ' + reason);
  }
  assert.ok(Object.hasOwn(english, '无法访问 GitHub 发布接口（HTTP {code}），请稍后重试。'),
    'english dictionary misses the structured GitHub HTTP template');
  assert.ok(Object.hasOwn(english, '更新失败原因（原文）：'),
    'english dictionary misses the verbatim-reason prefix');
});

test('update reasons show Chinese guidance in Chinese and the original text in English', () => {
  const i18n = fs.readFileSync(path.join(__dirname, '../adaptive_rsi/web/i18n.js'), 'utf8');
  const cases = [
    [{state: 'error', reason: 'Unable to verify the official release feed'}, '无法访问 GitHub 官方发布源'],
    [{state: 'rolled_back', reason: 'Previous code and database restored and health verified'}, '已恢复旧版本：代码和数据库均已还原'],
    [{state: 'recovery_required', reason: 'Recovery backup is missing or corrupt; refusing an unsafe database rollback'}, '已拒绝回滚数据库'],
    [{state: 'no_release', reason: 'GitHub HTTP 404'}, '无法访问 GitHub 发布接口（HTTP 404）'],
    [{state: 'restarting', reason: 'Verifying restored service'}, '正在验证恢复后的服务'],
    [{state: 'error', reason: '<urlopen error request timed out>'}, '更新失败原因（原文）：'],
  ];
  for (const locale of ['zh-CN', 'en']) for (const [update, zhHint] of cases) {
    const page = browser();
    vm.runInContext(i18n.slice(0, i18n.indexOf('const staticText =')), page.context);
    vm.runInContext(`language=${JSON.stringify(locale)};state.update=${JSON.stringify({...update, busy: false})};renderUpdate();`, page.context);
    const text = page.node('update-status').textContent;
    if (locale === 'zh-CN') {
      assert.ok(text.includes(zhHint), 'Chinese UI should guide on: ' + update.reason + ' — got: ' + text);
      if (update.reason !== '<urlopen error request timed out>' && !/^GitHub HTTP/.test(update.reason))
        assert.ok(!text.includes(update.reason), 'Chinese UI should not show the raw reason: ' + update.reason);
    } else {
      assert.ok(text.includes(update.reason), 'English UI should keep the original reason: ' + update.reason);
    }
  }
});

test('an explicit update rejection retries the original payload with fresh CSRF', async () => {
  const page = browser(), posts = [];
  page.context.fetch = async (url, options) => {
    if (url.split('?')[0].endsWith('/state')) return response(snapshot('0.2.1', 'fresh-csrf'));
    posts.push({body: JSON.parse(options.body), csrf: options.headers['X-RSI-CSRF']});
    return posts.length === 1 ? rejected() : response({saved: true});
  };
  const payload = {project: 'a', values: {schedule: {weight: 3}}};
  const pending = page.context.api('config', payload);
  payload.project = 'b';
  payload.values.schedule.weight = 9;
  await page.resume();
  await pending;
  assert.equal(posts.length, 2);
  assert.deepEqual(posts.map(row => row.body), [
    {project: 'a', values: {schedule: {weight: 3}}},
    {project: 'a', values: {schedule: {weight: 3}}}
  ]);
  assert.equal(posts[1].csrf, 'fresh-csrf');
});

test('an ambiguous connection failure after a write is never replayed', async () => {
  const page = browser();
  let calls = 0;
  page.context.fetch = async () => { calls++; throw new TypeError('connection lost'); };
  await assert.rejects(page.context.api('projects/import', {url: 'https://github.com/example/project'}), /无法连接本地服务/);
  assert.equal(calls, 1);
});

function projectAddPage(source = 'github') {
  const page = browser(new Map(), context => {
    const document = context.document, dialog = document.getElementById('project-dialog');
    const close = document.getElementById('close-project-dialog');
    close.closest = () => dialog;
    const scopes = ['project', 'global'].map(scope => {
      const button = document.getElementById('scope-' + scope);
      button.dataset.settingsScope = scope;
      return button;
    });
    document.querySelectorAll = selector => {
      if (selector === '.close-dialog') return [close];
      if (selector === '[data-settings-scope]') return scopes;
      return [];
    };
    context.Event = Event;
  });
  const {node, context} = page;
  const form = node('project-form'), select = node('project-source');
  form.reset = () => {
    select.value = 'github';
    for (const id of ['project-urls', 'project-directory', 'project-path', 'project-name']) node(id).value = '';
    node('project-enabled').checked = false;
  };
  select.dispatchEvent = event => {
    page.listeners.get(event.type)({target: select});
    select.handlers[event.type]({target: select});
  };
  select.form = form;
  select.value = source;
  select.dispatchEvent(new Event('change'));
  node('add-project').handlers.click();
  vm.runInContext('safe=(fn,form)=>{lastAction=originalSafe(fn,form);return lastAction;}', context);
  return page;
}

const githubProject = name => `https://github.com/example/${name}`;
const projectList = (...ids) => ({...snapshot(), projects: [...snapshot().projects, ...ids.map(id => ({id, name: id, paused: true}))]});

test('GitHub project form distinguishes refused and unconfirmed links and retries only retained links manually', async () => {
  const page = projectAddPage(), {node, context} = page, posts = [];
  const urls = ['first', 'refused', 'lost', 'missing-id', 'last'].map(githubProject);
  let retrying = false;
  node('project-urls').value = urls.join('\n');
  node('project-directory').value = '/tmp/chosen';
  node('project-name').value = 'untouched local name';
  context.fetch = async (url, options) => {
    if (url.startsWith('/api/state?')) return response(projectList('first', 'lost', 'last', ...(retrying ? ['refused', 'missing-id'] : [])));
    assert.equal(url, '/api/projects/import');
    const body = JSON.parse(options.body);
    posts.push(body);
    if (retrying) return response({id: body.url.split('/').pop()});
    if (body.url === urls[1]) return response({error: 'Import directory already exists; register it as a local project instead', error_code: 'validation_error'}, 400);
    if (body.url === urls[2]) throw new TypeError('receipt lost after registration');
    if (body.url === urls[3]) return response({});
    return response({id: body.url.split('/').pop()});
  };
  await page.submit('project-form');
  assert.deepEqual(posts, urls.map(url => ({url, directory: '/tmp/chosen'})));
  assert.equal(node('project-urls').value, urls.slice(1, 4).join('\n'));
  const status = node('import-status').textContent;
  assert.match(status, /已确认接入 2/);
  assert.ok(status.includes(`服务已拒绝：${urls[1]}`));
  assert.ok(status.includes(`导入结果未确认：${urls[2]}`));
  assert.ok(status.includes(`导入结果未确认：${urls[3]}`));
  assert.equal(node('project-directory').value, '/tmp/chosen');
  assert.equal(node('project-name').value, 'untouched local name');
  assert.equal(node('project-dialog').open, true);
  assert.equal(node('project-submit').disabled, false);
  assert.equal(vm.runInContext('projectId', context), 'a');
  retrying = true;
  await page.submit('project-form');
  assert.deepEqual(posts.slice(urls.length), urls.slice(1, 4).map(url => ({url, directory: '/tmp/chosen'})));
  assert.equal(vm.runInContext('projectId', context), 'missing-id');
  assert.equal(node('project-dialog').open, false);
});

test('GitHub project form reports an update rejection and an ambiguous server error in English', async () => {
  const page = projectAddPage(), {node, context} = page, posts = [];
  const links = ['blocked-by-update', 'server-error'].map(githubProject);
  const i18n = fs.readFileSync(path.join(__dirname, '../adaptive_rsi/web/i18n.js'), 'utf8');
  vm.runInContext(i18n.slice(0, i18n.indexOf('const staticText =')) + ';language="en";', context);
  node('project-urls').value = links.join('\n');
  context.fetch = async (url, options) => {
    if (url.startsWith('/api/state')) return response(projectList());
    const {url: link} = JSON.parse(options.body);
    posts.push(link);
    if (posts.length === 1) return response({error: 'Software update in progress', error_code: 'update_in_progress'}, 503);
    if (link === links[0]) return response({id: 'unexpected-retry'});
    return response({error: 'Request could not be completed', error_code: 'internal_error'}, 500);
  };
  const pending = page.submit('project-form');
  await new Promise(setImmediate);
  if (page.timers.some(timer => timer.active && timer.delay === 1000)) await page.resume();
  await pending;
  assert.deepEqual(posts, links);
  assert.equal(node('project-urls').value, links.join('\n'));
  assert.match(node('import-status').textContent, /Confirmed imports for 0 links/);
  assert.ok(node('import-status').textContent.includes(`Rejected by the service: ${links[0]}`));
  assert.ok(node('import-status').textContent.includes(`Import result unconfirmed: ${links[1]}`));
});

for (const partial of [false, true]) test(`GitHub project form keeps ${partial ? 'partial results' : 'confirmed selection'} when the list read fails`, async () => {
  const page = projectAddPage(), {node, context} = page, calls = [];
  const urls = ['first', 'last'].map(githubProject);
  node('project-urls').value = urls.join('\n');
  context.fetch = async (url, options) => {
    if (url.startsWith('/api/state?')) {
      calls.push('list');
      throw new TypeError('list unavailable');
    }
    const {url: link} = JSON.parse(options.body);
    calls.push(link);
    if (partial && link === urls[1]) return response({error: 'Invalid request', error_code: 'invalid_request'}, 400);
    return response({id: link.split('/').pop()});
  };
  await page.submit('project-form');
  assert.deepEqual(calls, [...urls, 'list']);
  assert.equal(node('connection').textContent, '连接中断');
  assert.ok(!node('project-form').querySelector('[data-form-error]'));
  assert.equal(node('project-dialog').open, partial);
  assert.equal(vm.runInContext('projectId', context), partial ? 'a' : 'last');
  assert.equal(node('project-urls').value, partial ? urls[1] : '');
  if (partial) assert.match(node('import-status').textContent, /已确认接入 1/);
  else assert.equal(node('toast').textContent, '项目已接入');
});

for (const change of ['edit', 'reopen', 'source', 'project', 'settings scope']) test(`GitHub project form leaves ${change} alone after the prior batch settles`, async () => {
  const page = projectAddPage(), {node, context} = page, posts = [];
  const urls = ['first', 'last'].map(githubProject);
  const draft = githubProject('new-draft');
  let finishFirst, finishLast;
  const first = new Promise(resolve => {finishFirst = resolve;});
  const last = new Promise(resolve => {finishLast = resolve;});
  node('project-urls').value = urls.join('\n');
  context.fetch = (url, options) => {
    if (url.startsWith('/api/state?')) return Promise.resolve(response(projectList('first', 'last')));
    const {url: link} = JSON.parse(options.body);
    posts.push(link);
    return link === urls[0] ? first : last;
  };
  const pending = page.submit('project-form');
  assert.deepEqual(posts, urls.slice(0, 1));
  assert.match(node('import-status').textContent, /1 \/ 2/);
  if (change === 'reopen') {
    node('close-project-dialog').handlers.click();
    node('onboard-add').handlers.click();
  }
  if (change === 'source') {
    node('project-source').value = 'local';
    node('project-source').dispatchEvent(new Event('change'));
    node('project-path').value = '/draft/local';
  }
  if (change === 'project') {
    node('project-select').value = 'b';
    node('project-select').handlers.change();
  }
  if (change === 'settings scope') {
    vm.runInContext('renderSettings=()=>{};renderNavigation=()=>{};', context);
    node('scope-global').handlers.click();
    node('scope-project').handlers.click();
  }
  if (change === 'edit' || change === 'reopen') {
    node('project-urls').value = draft;
    if (change === 'edit') page.input('project-urls', 'project-form');
  }
  const progress = node('import-status').textContent;
  node('toast').textContent = 'newer feedback';
  finishFirst(response({id: 'first'}));
  await new Promise(setImmediate);
  assert.deepEqual(posts, urls);
  assert.equal(node('import-status').textContent, progress);
  finishLast(change === 'project' ? response({error: 'Invalid request'}, 400) : response({id: 'last'}));
  await pending;
  assert.equal(node('import-status').textContent, '');
  assert.equal(node('toast').textContent, 'newer feedback');
  assert.equal(node('project-dialog').open, true);
  assert.equal(node('project-urls').value, change === 'edit' || change === 'reopen' ? draft : urls.join('\n'));
  assert.equal(node('project-path').value, change === 'source' ? '/draft/local' : '');
  assert.equal(vm.runInContext('projectId', context), change === 'project' ? 'b' : 'a');
});

test('GitHub project form preserves a reopened draft while the successful batch list refresh finishes', async () => {
  const page = projectAddPage(), {node, context} = page;
  let finishList;
  const list = new Promise(resolve => {finishList = resolve;});
  node('project-urls').value = githubProject('added');
  context.fetch = async url => url.startsWith('/api/state?') ? list : response({id: 'added'});
  const pending = page.submit('project-form');
  await new Promise(setImmediate);
  const feedbackBeforeRefresh = node('toast').textContent;
  node('onboard-add').handlers.click();
  node('project-urls').value = githubProject('new-draft');
  page.input('project-urls', 'project-form');
  node('toast').textContent = 'newer feedback';
  finishList(response(projectList('added')));
  await pending;
  assert.equal(node('toast').textContent, 'newer feedback');
  assert.equal(feedbackBeforeRefresh, '项目已接入');
  assert.equal(node('project-dialog').open, true);
  assert.equal(node('project-urls').value, githubProject('new-draft'));
  assert.equal(node('project-submit').disabled, false);
  assert.equal(vm.runInContext('projectId', context), 'added');
});

test('local project form keeps the confirmed existing-project feedback when the list read fails', async () => {
  const page = projectAddPage('local'), {node, context} = page, calls = [];
  node('project-path').value = '/existing/project';
  node('project-name').value = 'unsaved rename';
  node('project-enabled').checked = true;
  context.fetch = async (url, options) => {
    if (url.startsWith('/api/state?')) {
      calls.push('list');
      throw new TypeError('list unavailable');
    }
    assert.equal(url, '/api/projects');
    calls.push(JSON.parse(options.body));
    return response({id: 'b', existing: true, name: 'B', paused: true});
  };
  await page.submit('project-form');
  assert.deepEqual(calls, [{path: '/existing/project', name: 'unsaved rename', enabled: true}, 'list']);
  assert.equal(node('project-dialog').open, false);
  assert.equal(vm.runInContext('projectId', context), 'b');
  assert.match(node('toast').textContent, /该路径已接入.*B.*已暂停.*未修改名称或启用状态/);
  assert.equal(node('connection').textContent, '连接中断');
});

function pathRestorePage() {
  const page = projectAddPage('local'), {node, context, document} = page;
  const posts = [], reads = [], path = '/archived/project';
  const receipt = {project: 'restored', archived: false, paused: true, name: 'Restored project'};
  let restore = () => response(receipt), read = () => response(projectList('restored'));
  document.body = node('body');
  context.window.scrollTo = () => {};
  context.window.__RSI_MACHINE_KEY__ = 'local';
  const draft = () => {
    node('project-source').value = 'local';
    node('project-path').value = path;
    node('project-name').value = 'draft name';
    node('project-enabled').checked = true;
  };
  draft();
  context.fetch = async (url, options) => {
    if (/^\/api\/state(?:\?|$)/.test(url)) {
      assert.equal(options.method, undefined);
      reads.push(url);
      return read(url);
    }
    assert.equal(options.method, 'POST');
    posts.push([url, JSON.parse(options.body)]);
    if (url === '/api/projects') return response({id: receipt.project, existing: true, archived: true, paused: true, name: 'Old name'});
    assert.equal(url, '/api/project/restore');
    return restore();
  };
  const confirmations = () => document.body.children.filter(box => box.className === 'confirm-dialog' && box.open);
  const start = async () => {
    const pending = page.submit('project-form');
    await waitFor(() => confirmations().length);
    return {pending, click: yes => confirmations()[0].children.at(-1).children[Number(yes)].handlers.click()};
  };
  return {...page, posts, reads, receipt, path, draft, start,
    onRestore(handler) { restore = handler; }, onRead(handler) { read = handler; },
    restorePosts: () => posts.filter(([url]) => url === '/api/project/restore'),
    move(view) { vm.runInContext(`showView(${JSON.stringify(view)})`, context); }};
}

for (const [reason, invalidate] of [
  ['form edit', page => { page.node('project-path').value = '/new/draft'; page.input('project-path', 'project-form'); }],
  ['dialog reopen', page => { page.node('close-project-dialog').handlers.click(); page.node('add-project').handlers.click(); }],
  ['project switch', page => { page.node('project-select').value = 'b'; page.node('project-select').handlers.change(); }],
  ['navigation round trip', page => { page.move('settings'); page.move('overview'); }],
  ['runtime switch', page => { page.context.window.__RSI_MACHINE_KEY__ = 'remote'; }],
]) {
  test(`path restore ignores confirmation after ${reason}`, async t => {
    const page = pathRestorePage(), {pending, click} = await page.start();
    invalidate(page);
    click(true);
    await pending;
    t.diagnostic(`restore POST ${page.restorePosts().length}`);
    assert.equal(page.restorePosts().length, 0);
    assert.equal(page.node('project-dialog').open, true);
    assert.equal(page.node('project-name').value, 'draft name');
  });
}

test('path restore cancellation leaves the local form intact', async () => {
  const page = pathRestorePage(), {pending, click} = await page.start();
  click(false);
  await pending;
  assert.equal(page.restorePosts().length, 0);
  assert.equal(page.node('project-dialog').open, true);
  assert.equal(page.node('project-path').value, page.path);
});

test('path restore update rejection requires a new manual confirmation', async t => {
  const page = pathRestorePage();
  page.onRestore(() => rejected());
  const {pending, click} = await page.start();
  click(true);
  await new Promise(setImmediate);
  const replayTimer = page.timers.some(timer => timer.active && timer.delay === 1000);
  if (replayTimer) {
    page.onRestore(() => response(page.receipt));
    await page.resume();
  }
  await pending;
  t.diagnostic(`restore POST ${page.restorePosts().length}, automatic wait ${replayTimer}`);
  assert.equal(page.restorePosts().length, 1);
  assert.equal(replayTimer, false);
  assert.match(page.node('toast').textContent, /服务正在更新.*重试/);
  assert.equal(page.node('project-path').value, page.path);
  page.onRestore(() => response(page.receipt));
  const retry = await page.start();
  retry.click(true);
  await retry.pending;
  assert.deepEqual(page.restorePosts().map(([, body]) => body), Array(2).fill({project: 'restored', confirmation: 'restore-project'}));
});

for (const [reason, change] of [
  ['wrong project', {project: 'b'}], ['missing archive flag', {archived: undefined}],
  ['missing pause flag', {paused: undefined}], ['unpaused project', {paused: false}], ['missing name', {name: undefined}],
]) {
  test(`path restore rejects ${reason} in a successful HTTP response`, async t => {
    const page = pathRestorePage();
    page.onRestore(() => response({...page.receipt, ...change}));
    const {pending, click} = await page.start();
    click(true);
    await pending;
    t.diagnostic(`selected ${vm.runInContext('projectId', page.context)}, list GET ${page.reads.length}`);
    assert.equal(page.restorePosts().length, 1);
    assert.equal(vm.runInContext('projectId', page.context), 'a');
    assert.equal(page.reads.length, 0);
    assert.equal(page.node('project-dialog').open, true);
    assert.equal(page.node('project-name').value, 'draft name');
    assert.match(page.node('toast').textContent, /恢复结果未确认/);
  });
}

test('path restore reports the confirmed paused receipt and keeps a failed list check read-only on retry', async t => {
  const page = pathRestorePage();
  page.onRead(() => { throw new TypeError('list unavailable'); });
  const {pending, click} = await page.start();
  click(true);
  await pending;
  t.diagnostic(`feedback: ${page.node('toast').textContent}`);
  assert.match(page.node('toast').textContent, /已恢复.*保持暂停.*Restored project|Restored project.*已恢复.*保持暂停/);
  assert.equal(page.node('connection').textContent, '连接中断');
  assert.match(page.node('toast').textContent, /重新提交相同路径，仅刷新列表/);
  page.node('add-project').handlers.click();
  page.draft();
  const writes = page.posts.length;
  page.onRead(() => response(projectList('restored')));
  await page.submit('project-form');
  assert.equal(page.posts.length, writes);
  assert.equal(page.reads.length, 2);
  assert.equal(page.node('project-dialog').open, false);
  assert.equal(vm.runInContext('projectId', page.context), 'restored');
});

test('path restore keeps a late valid receipt for an explicit read without taking over the new project', async () => {
  const page = pathRestorePage();
  let finish;
  page.onRestore(() => new Promise(resolve => { finish = () => resolve(response(page.receipt)); }));
  const {pending, click} = await page.start();
  click(true);
  await waitFor(() => finish);
  page.onRead(() => response(snapshot()));
  page.node('project-select').value = 'b';
  page.node('project-select').handlers.change();
  await page.context.lastAction;
  page.node('toast').textContent = 'new project feedback';
  finish();
  await pending;
  assert.equal(vm.runInContext('projectId', page.context), 'b');
  assert.equal(page.node('project-dialog').open, true);
  assert.equal(page.node('project-name').value, 'draft name');
  assert.equal(page.node('toast').textContent, 'new project feedback');
  assert.equal(page.reads.length, 1);
  page.onRead(() => response(projectList('restored')));
  await page.submit('project-form');
  assert.equal(page.posts.length, 2);
  assert.equal(page.reads.length, 2);
  assert.equal(vm.runInContext('projectId', page.context), 'restored');
});

test('path restore reports the receipt in English and preserves the outgoing goal draft', async () => {
  const page = pathRestorePage();
  const i18n = fs.readFileSync(path.join(__dirname, '../adaptive_rsi/web/i18n.js'), 'utf8');
  vm.runInContext(i18n.slice(0, i18n.indexOf('const staticText =')) + ';language="en"', page.context);
  page.node('goal-text').value = 'outgoing goal';
  vm.runInContext('goalDrafts.set("restored","restored goal")', page.context);
  const {pending, click} = await page.start();
  click(true);
  await pending;
  assert.equal(page.node('toast').textContent, 'Project restored and kept paused: Restored project');
  assert.equal(page.node('goal-text').value, 'restored goal');
  page.node('project-select').value = 'a';
  page.node('project-select').handlers.change();
  await page.context.lastAction;
  assert.equal(page.node('goal-text').value, 'outgoing goal');
});

for (const outcome of ['failure', 'snapshot']) {
  test(`path restore ignores late list ${outcome} after a navigation round trip and a reopened draft`, async t => {
    const page = pathRestorePage();
    vm.runInContext('view="settings"', page.context);
    let finish;
    page.onRead(() => new Promise((resolve, reject) => { finish = () => outcome === 'failure'
      ? reject(new TypeError('late disconnect')) : resolve(response(snapshot())); }));
    const {pending, click} = await page.start();
    click(true);
    await waitFor(() => finish);
    page.move('models');
    page.move('settings');
    page.node('add-project').handlers.click();
    page.node('project-path').value = '/current/draft';
    page.input('project-path', 'project-form');
    page.node('connection').textContent = 'new connection feedback';
    page.node('toast').textContent = 'new form feedback';
    finish();
    await pending;
    t.diagnostic(`selected ${vm.runInContext('projectId', page.context)}, connection ${page.node('connection').textContent}`);
    assert.equal(vm.runInContext('projectId', page.context), 'restored');
    assert.equal(page.node('connection').textContent, 'new connection feedback');
    assert.equal(page.node('toast').textContent, 'new form feedback');
    assert.equal(page.node('project-path').value, '/current/draft');
    assert.equal(page.node('project-dialog').open, true);
  });
}

function pausePage() {
  const page = browser(), {context, node} = page;
  const paused = {a: 0, b: 1}, posts = [], reads = [];
  const stateFor = project => ({...snapshot(), selected_project: project, sections: ['core'],
    projects: snapshot().projects.map(item => ({...item, paused: paused[item.id]})),
    config: {sources: {}, github: {}, schedule: {light_minutes: 60, issues_minutes: 60}, delivery: {}},
    tasks: [], runs: [], schedules: [], events: [], task_counts: [],
  });
  const reply = body => { paused[body.project] = Number(body.paused); return response({saved: true}); };
  let post = reply, read = project => response(stateFor(project));
  context.startState = stateFor('a');
  context.fetch = async (url, options) => {
    if (url === '/api/pause') {
      assert.equal(options.method, 'POST');
      const body = JSON.parse(options.body);
      posts.push(body);
      return post(body);
    }
    assert.match(url, /^\/api\/state(?:\?|$)/);
    assert.equal(options.method, undefined);
    const project = new URLSearchParams(url.split('?')[1]).get('project');
    reads.push(project);
    return read(project, options.signal);
  };
  vm.runInContext(`state=startState;language='zh-CN';view='settings';settingsBaseline={};
    readinessCache.set('a',{items:[]});readinessCache.set('b',{items:[]});
    renderSettings=()=>{};render=originalRender;
    safe=(fn,form)=>{lastAction=originalSafe(fn,form);return lastAction;};render()`, context);
  const click = (includeDisabled = false, detail = 1) => {
    if (node('pause-button').disabled && !includeDisabled) return;
    node('pause-button').handlers.click({detail});
    return context.lastAction;
  };
  const select = project => {
    node('project-select').value = project;
    node('project-select').handlers.change();
    return context.lastAction;
  };
  return {...page, posts, reads, stateFor, reply, click, select,
    onPost(handler) { post = handler; }, onRead(handler) { read = handler; }};
}

function pauseCounts(t, page) {
  t.diagnostic(`POST ${page.posts.length}, GET ${page.reads.length}`);
}

test('pause button holds one write through redraw and project switch-back, then permits an explicit reversal', async t => {
  const page = pausePage(), button = page.node('pause-button');
  let finish;
  const hold = new Promise(resolve => { finish = resolve; });
  page.onPost(async body => { await hold; return page.reply(body); });
  const first = page.click(), duplicate = page.click(true);
  await page.context.refresh();
  const afterRedraw = button.disabled;
  await page.select('b');
  const otherProject = button.disabled;
  await page.select('a');
  const afterReturn = button.disabled;
  const afterSwitchClick = page.click(true);
  finish();
  // Release each old handler as well when running the regression against the parent.
  await Promise.all([first, duplicate, afterSwitchClick].filter(Boolean));
  page.onPost(page.reply);
  await page.click();
  pauseCounts(t, page);
  assert.deepEqual(page.posts, [{project:'a', paused:true}, {project:'a', paused:false}]);
  assert.deepEqual([afterRedraw, otherProject, afterReturn], [true, false, true]);
  assert.equal(button.textContent, '暂停运行');
});

for (const destination of ['b', 'a']) {
  test(`pause button suppresses old rejection after switching ${destination === 'b' ? 'away' : 'away and back'}`, async t => {
    const page = pausePage();
    let reject;
    page.onPost(() => new Promise(resolve => { reject = () => resolve(response({error_code:'invalid_request'}, 400)); }));
    const first = page.click();
    await page.select('b');
    if (destination === 'a') await page.select('a');
    vm.runInContext('toast("当前页面反馈")', page.context);
    reject();
    await first;
    pauseCounts(t, page);
    assert.deepEqual(page.posts, [{project:'a', paused:true}]);
    assert.equal(page.node('toast').textContent, '当前页面反馈');
    assert.equal(page.node('pause-button').disabled, false);
  });
}

test('pause button keeps a saved receipt when the read fails and retries with GET before reversing', async t => {
  const page = pausePage(), button = page.node('pause-button'), notice = page.node('toast');
  page.onRead(() => { throw new TypeError('state unavailable'); });
  await page.click();
  const failedRead = {label: button.textContent, notice: notice.textContent};
  const beforeRetry = page.posts.length;
  await page.click();
  const afterFailedRetry = page.posts.length;
  page.onRead(project => response({...page.stateFor(project), runs: [{project:'a', task_title:'旧工作仍在收尾', started:1}]}));
  await page.click();
  const afterRead = {label: button.textContent, running: page.node('current-work').textContent, posts: page.posts.length};
  await page.click();
  pauseCounts(t, page);
  assert.deepEqual([beforeRetry, afterFailedRetry, afterRead.posts], [1, 1, 1]);
  assert.deepEqual(page.posts, [{project:'a', paused:true}, {project:'a', paused:false}]);
  assert.deepEqual(page.reads, ['a', 'a', 'a', 'a']);
  assert.equal(failedRead.label, '刷新运行状态');
  assert.match(failedRead.notice, /调度暂停请求已保存.*运行状态暂未刷新/);
  assert.deepEqual([afterRead.label, afterRead.running], ['开始运行', '旧工作仍在收尾']);
});

test('pause button clears its old failure on retry and requires saved true before reporting success', async t => {
  const page = pausePage(), notice = page.node('toast');
  page.onPost(() => response({error_code:'invalid_request'}, 400));
  await page.click();
  const visibleFailure = !notice.hidden && notice.className === 'error';
  let finish;
  page.onPost(() => new Promise(resolve => { finish = () => resolve(response({saved:false})); }));
  const retry = page.click();
  const hidOldFailure = notice.hidden;
  finish();
  await retry;
  const unconfirmed = {label:page.node('pause-button').textContent, notice:notice.textContent};
  page.onPost(page.reply);
  await page.click();
  pauseCounts(t, page);
  assert.deepEqual(page.posts, [{project:'a', paused:true}, {project:'a', paused:true}]);
  assert.deepEqual(page.reads, ['a']);
  assert.deepEqual([visibleFailure, hidOldFailure], [true, true]);
  assert.deepEqual(unconfirmed, {label:'刷新运行状态', notice:'运行状态变更结果未确认，请先刷新运行状态。'});
  assert.equal(notice.hidden, true);
  assert.equal(page.node('pause-button').textContent, '暂停运行');
});

test('pause button ignores the second click of a double click even after a fast refresh', async t => {
  const page = pausePage();
  await page.click();
  await page.click(false, 2);
  const countAfterDoubleClick = page.posts.length;
  await page.click();
  pauseCounts(t, page);
  assert.equal(countAfterDoubleClick, 1);
  assert.deepEqual(page.posts, [{project:'a', paused:true}, {project:'a', paused:false}]);
});

test('pause button never treats a pre-write snapshot as the confirmed state', async t => {
  const page = pausePage();
  let finishOld;
  page.onRead((project, signal) => {
    if (page.reads.length > 1) return response(page.stateFor(project));
    const old = page.stateFor(project);
    return new Promise(resolve => {
      finishOld = () => resolve(response(old));
      signal.addEventListener('abort', finishOld, {once:true});
    });
  });
  const old = page.context.refresh();
  const write = page.click();
  await new Promise(setImmediate);
  finishOld();
  await Promise.all([old, write]);
  pauseCounts(t, page);
  assert.deepEqual(page.posts, [{project:'a', paused:true}]);
  assert.deepEqual(page.reads, ['a', 'a']);
  assert.equal(page.node('pause-button').textContent, '开始运行');
});

test('pause button does not replay an update rejection after the user changes projects', async t => {
  const page = pausePage();
  page.onPost(body => page.posts.length === 1 ? rejected() : page.reply(body));
  const pending = page.click();
  await new Promise(setImmediate);
  await page.select('b');
  if (page.timers.some(timer => timer.active && timer.delay === 1000)) await page.resume();
  await pending;
  pauseCounts(t, page);
  assert.deepEqual(page.posts, [{project:'a', paused:true}]);
  assert.deepEqual(page.reads, ['b']);
  assert.equal(page.node('pause-button').textContent, '开始运行');
});

test('a failed capability probe reports the connection error rather than an upgrade hint', async () => {
  const page = browser();
  let calls = 0;
  page.context.fetch = async () => { calls++; throw new TypeError('connection lost'); };
  await assert.rejects(vm.runInContext("api('shutdown-status')", page.context), error =>
    /无法连接本地服务/.test(error.message) && error.code !== 'unsupported_capability');
  assert.equal(calls, 2, 'the probe failure must fall through to the real request');
});

test('an outdated contract descriptor still blocks an unsupported feature request', async () => {
  const page = browser();
  let calls = 0;
  page.context.fetch = async url => { calls++; return url === '/api/contract'
    ? response({descriptor: {api_version: 1, capabilities: []}})
    : response({state: 'done'}); };
  await assert.rejects(vm.runInContext("api('shutdown-status')", page.context), error =>
    error.code === 'unsupported_capability' && error.feature === 'shutdown-progress' && /升级服务后重试/.test(error.message));
  assert.equal(calls, 1, 'a negotiated empty capability set must not reach the feature endpoint');
  assert.equal(page.node('capability-notice').hidden, false);
});

test('a periodic refresh seeing the new version retains a queued submission', async () => {
  const page = browser();
  let posts = 0;
  page.context.fetch = async (url) => {
    if (url.split('?')[0].endsWith('/state')) return response(snapshot('0.2.1'));
    return ++posts === 1 ? rejected() : response({saved: true});
  };
  const pending = page.context.api('config', {project: 'a', values: {}});
  await new Promise(setImmediate);
  await page.context.refresh();
  await page.resume();
  await pending;
  assert.equal(posts, 2);
});

for (const switchProject of [false, true]) {
  test(`a delayed goal preserves a newer draft${switchProject ? ' in another project' : ' in the same form'}`, async () => {
    const page = browser(), posts = [];
    page.node('goal-text').value = 'Original task';
    page.context.fetch = async (url, options) => {
      if (url.split('?')[0].endsWith('/state')) return response(snapshot());
      posts.push(JSON.parse(options.body));
      return posts.length === 1 ? rejected() : response({id: 'task'});
    };
    const pending = page.submit('goal-form');
    await waitFor(() => posts.length === 1);
    if (switchProject) vm.runInContext('projectId="b"', page.context);
    page.node('goal-text').value = 'New unsaved task';
    page.input('goal-text', 'goal-form');
    await page.resume();
    await pending;
    assert.equal(page.node('goal-text').value, 'New unsaved task');
    assert.deepEqual(posts[1], {project: 'a', text: 'Original task', request_id: posts[0].request_id});
    assert.match(posts[1].request_id, /^[0-9a-f-]{36}$/);
  });
}

for (const nextValue of [40, 20]) {
test(`delayed settings retain draft ${nextValue} against the acknowledged saved baseline`, async () => {
  const page = browser(), posts = [];
  const field = page.node('call-limit');
  Object.assign(field, {dataset: {path: 'limits.daily_calls'}, type: 'number', value: '30'});
  page.document.querySelectorAll = selector => selector === '[data-path]' ? [field] : [];
  page.node('config-scope').value = 'project';
  page.node('work-start').value = '0';
  page.node('work-end').value = '24';
  page.node('checks-json').value = '[]';
  vm.runInContext('settingsBaseline={limits:{daily_calls:20},schedule:{working_hours:[0,24]},github:{labels:[]},checks:[]}', page.context);
  page.context.fetch = async (url, options) => {
    if (url.split('?')[0].endsWith('/state')) return response(snapshot());
    posts.push(JSON.parse(options.body));
    return posts.length === 1 ? rejected() : response({saved: true, config: {
      limits: {daily_calls: posts.at(-1).values.limits.daily_calls},
      schedule: {working_hours: [0, 24]}, github: {labels: []}, checks: []
    }});
  };
  const pending = page.submit('settings-form');
  await new Promise(setImmediate);
  field.value = String(nextValue);
  page.input('call-limit', 'settings-form');
  await page.resume();
  await pending;
  assert.equal(field.value, String(nextValue));
  assert.equal(vm.runInContext('settingsBaseline.limits.daily_calls', page.context), 30);
  assert.deepEqual(posts[1], {project: 'a', values: {limits: {daily_calls: 30}}});
  await page.submit('settings-form');
  assert.deepEqual(posts[2], {project: 'a', values: {limits: {daily_calls: nextValue}}});
});
}

test('task groups keep failures visible and background jobs available on demand', () => {
  const page = browser();
  const rows = [
    {id: 'queued', source: 'goal', state: 'queued'},
    {id: 'review', source: 'issue', state: 'awaiting_approval'},
    {id: 'failure', source: 'goal', state: 'regressed'},
    {id: 'done', source: 'goal', state: 'verified'},
    {id: 'background', source: 'system_delivery', state: 'failed'}
  ];
  const ids = (group, system = false) => Array.from(page.context.visibleTasks(rows, group, system), row => row.id);
  assert.deepEqual(ids('active'), ['queued']);
  assert.deepEqual(ids('attention'), ['review', 'failure']);
  assert.deepEqual(ids('attention', true), ['review', 'failure', 'background']);
  assert.deepEqual(ids('history'), ['done']);
});

test('duration fields preserve exact minutes across hours and days', () => {
  const page = browser(), unit = page.node('duration-unit');
  page.document.querySelector = () => unit;
  const field = {type: 'number', value: '2', dataset: {duration: 'schedule.light_minutes'}};
  unit.value = '60';
  assert.equal(page.context.fieldValue(field), 120);
  unit.value = '1440';
  field.value = String(120 / 1440);
  assert.equal(page.context.fieldValue(field), 120);
  field.value = '3';
  assert.equal(page.context.fieldValue(field), 4320);
  unit.value = '60';
  field.value = '0.333';
  assert.throws(() => page.context.fieldValue(field));
});

test('delivery summary preserves existing custom settings and disables global authorization', () => {
  const page = browser(), mode = page.node('delivery-mode'), auto = page.node('delivery-auto');
  page.document.querySelector = selector => selector.includes('auto_merge') ? auto : mode;
  page.node('config-scope').value = 'project';
  mode.value = 'local'; auto.checked = true;
  page.context.syncDelivery();
  assert.equal(page.node('delivery-choice').value, 'custom');
  assert.equal(mode.value, 'local');
  assert.equal(auto.checked, true);
  mode.value = 'pr';
  page.context.syncDelivery();
  assert.equal(page.node('delivery-choice').value, 'auto');
  page.node('config-scope').value = 'global';
  page.context.syncDelivery();
  assert.equal(page.node('delivery-choice').disabled, true);
});

for (const kind of ['release', 'deploy']) {
  for (const navigation of ['unchanged', 'same', 'project-away', 'project-round-trip', 'scope-away', 'scope-round-trip', 'clean-project-away', 'clean-scope-away']) {
    test(`${kind} authorization acknowledges only its fields and preserves newer edits after ${navigation}`, async () => {
      const page = browser(), fields = new Map(), posts = [];
      const policy = {enabled: false, workflow: '.github/workflows/old.yml', ref: 'old', sha: 'b'.repeat(40)};
      const config = {schedule: {weight: 1, working_hours: [0, 24]}, github: {labels: []}, checks: [],
        delivery: {mode: 'pr', auto_merge: false, release: {...policy}, deploy: {...policy, health_url: 'https://old.test/health', automatic_rollback: false}}};
      for (const path of ['schedule.weight', ...['release', 'deploy'].flatMap(type => Object.keys(config.delivery[type]).map(name => `delivery.${type}.${name}`))]) {
        const value = path.split('.').reduce((node, key) => node[key], config);
        fields.set(path, Object.assign(page.node(path), {type: typeof value === 'boolean' ? 'checkbox' : typeof value === 'number' ? 'number' : 'text', dataset: {path}}));
      }
      const all = [...fields.values()];
      page.document.querySelectorAll = selector => selector === '[data-path]' ? all : [];
      page.document.querySelector = selector => fields.get(selector.match(/data-path="([^"]+)"/)?.[1]) || null;
      page.node('settings-form').querySelectorAll = selector => ['input,textarea,select', '[data-path]'].includes(selector) ? all : [];
      page.node('settings-form').querySelector = page.document.querySelector;
      page.node('config-scope').value = 'project'; page.node('schedule-mode').value = 'custom';
      page.node('work-start').value = '0'; page.node('work-end').value = '24'; page.node('checks-json').value = '[]';
      page.context.initialState.config = structuredClone(config);
      page.context.initialState.projects.forEach(project => { project.config = structuredClone(config); });
      // Exercise production draft restoration and navigation without unrelated rendering or requests.
      vm.runInContext(`view="settings";syncDelivery=()=>{};renderNavigation=()=>{};
        renderSettings=()=>{settingsBaseline=structuredClone(settingsKey()==="global"?state.config:currentProject().config);settingsContext=settingsKey();settingsModes.set(settingsBaseline,"custom");
          for(const node of document.querySelectorAll('[data-path]')){const value=getPath(settingsBaseline,node.dataset.path);node.value=node.type==="checkbox"?"on":String(value);node.checked=node.type==="checkbox"?value:false;}
          settingsClean.set(settingsContext,JSON.stringify(settingsValues()));restoreSettingsDraft();};
        render=()=>{if(!settingsBaseline)renderSettings();};render();`, page.context);
      page.context.refresh = async () => {};
      const edit = (path, value) => { const node = fields.get(path); if (node.type === 'checkbox') node.checked = value; else node.value = value; page.input(path, 'settings-form'); page.context.stashSettings(); };
      const switchProject = project => { page.node('project-select').value = project; page.node('project-select').handlers.change(); };
      const switchScope = scope => page.context.changeSettingsScope(scope);
      let finish;
      const authorization = {enabled: true, workflow: '.github/workflows/chosen.yml', ref: 'trusted', sha: 'a'.repeat(40)};
      page.context.fetch = async (_url, options) => {
        posts.push(JSON.parse(options.body));
        if (posts.length === 1) return new Promise(resolve => { finish = () => resolve(response({...authorization, health_url: 'https://old.test/health', automatic_rollback: false})); });
        return response({saved: true});
      };
      page.node('release-workflow-list').value = authorization.workflow;
      const pending = page.context.authorizeRelease(kind);
      if (navigation !== 'unchanged') {
        // Returning to the original false value is still a newer explicit disable choice.
        edit(`delivery.${kind}.enabled`, true); edit(`delivery.${kind}.enabled`, false);
        if (!navigation.startsWith('clean-')) edit(`delivery.${kind}.workflow`, '.github/workflows/newer.yml');
      }
      const other = kind === 'release' ? 'deploy' : 'release', cleanReturn = navigation.startsWith('clean-');
      if (!cleanReturn) {
        edit(`delivery.${other}.ref`, 'other-kind-draft');
        edit('delivery.deploy.health_url', 'https://newer.test/health');
        edit('delivery.deploy.automatic_rollback', true);
        edit('schedule.weight', '2');
      } else {
        assert.equal(vm.runInContext('settingsDrafts.has("a")', page.context), false, 'returning to clean removes the draft');
      }
      if (navigation.includes('project-')) switchProject('b');
      if (navigation.includes('scope-')) switchScope('global');
      if (navigation.endsWith('round-trip')) {
        edit('schedule.weight', '4');
        if (navigation.startsWith('project-')) switchProject('a'); else switchScope('project');
      }
      const visibleBefore = JSON.stringify(page.context.settingsValues());
      finish(); await pending;
      if (navigation.endsWith('away')) {
        assert.equal(JSON.stringify(page.context.settingsValues()), visibleBefore, 'acknowledgement must not touch another scope');
        if (navigation.includes('project-')) switchProject('a'); else switchScope('project');
      }
      assert.equal(fields.get(`delivery.${kind}.enabled`).checked, navigation === 'unchanged');
      assert.equal(fields.get(`delivery.${kind}.workflow`).value, navigation === 'unchanged' || cleanReturn ? authorization.workflow : '.github/workflows/newer.yml');
      assert.equal(fields.get(`delivery.${kind}.ref`).value, 'trusted', 'untouched field accepts the acknowledgement');
      assert.equal(fields.get(`delivery.${kind}.sha`).value, authorization.sha);
      assert.equal(fields.get(`delivery.${other}.ref`).value, cleanReturn ? 'old' : 'other-kind-draft');
      assert.equal(fields.get('delivery.deploy.health_url').value, cleanReturn ? 'https://old.test/health' : 'https://newer.test/health');
      assert.equal(fields.get('delivery.deploy.automatic_rollback').checked, !cleanReturn);
      assert.equal(fields.get('schedule.weight').value, cleanReturn ? '1' : '2');
      assert.deepEqual(JSON.parse(vm.runInContext(`JSON.stringify(settingsBaseline.delivery.${kind})`, page.context)), {...config.delivery[kind], ...authorization});
      if (navigation !== 'unchanged') assert.equal(vm.runInContext(`draftStore.get("settings","a").values.find(entry=>entry.path==="delivery.${kind}.enabled").baselineValue`, page.context), true);
      await page.submit('settings-form');
      assert.equal(posts[1].project, 'a');
      const expectedKindPatch = {...(navigation === 'unchanged' ? {} : cleanReturn ? {enabled: false} : {enabled: false, workflow: '.github/workflows/newer.yml'}), ...(kind === 'deploy' && !cleanReturn ? {health_url: 'https://newer.test/health', automatic_rollback: true} : {})};
      assert.deepEqual(posts[1].values.delivery[kind] || {}, expectedKindPatch);
      if (cleanReturn) assert.deepEqual(posts[1].values, {delivery: {[kind]: {enabled: false}}});
      else {assert.equal(posts[1].values.delivery[other].ref, 'other-kind-draft');assert.equal(posts[1].values.schedule.weight, 2);}
      if (navigation.endsWith('round-trip')) {
        if (navigation.startsWith('project-')) switchProject('b'); else switchScope('global');
        assert.equal(fields.get('schedule.weight').value, '4', 'the other scope retains its draft');
      }
    });
  }
}

test('manual reconciliation renders only server candidates and never a free-form run id', () => {
  const page = browser();
  page.context.language = 'zh-CN';
  const row = page.document.createElement('div');
  const operation = {state: 'dispatch_unknown', reconciliation: {
    state: 'awaiting_remote_visibility', candidates: [], checked_at: 1700000000,
    reason: 'GitHub has not published a matching workflow run yet. Wait and query again; manual run IDs are not accepted.'}};
  page.context.renderReleaseReconciliation(row, operation, 'a', {id: 'run'}, 'release', 'operation');
  const panel = row.children[0];
  assert.equal(panel.tagName, 'DIV');
  assert.equal(panel.children.some(child => child.tagName === 'SELECT'), false);
  assert.equal(panel.children.some(child => child.tagName === 'INPUT'), false);
  assert.match(panel.children.map(child => child.textContent || '').join(' '), /不接受手动填写运行编号/);

  const candidates = [
    {id: 101, url: 'https://github.com/example/project/actions/runs/101', status: 'queued', attempt: 1,
     created_at: '2026-10-30T00:00:00Z'},
    {id: 102, url: 'https://github.com/example/project/actions/runs/102', status: 'completed',
     conclusion: 'failure', attempt: 2, updated_at: '2026-10-30T00:05:00Z'},
  ];
  const withCandidates = page.document.createElement('div');
  page.context.renderReleaseReconciliation(withCandidates, {state: 'dispatch_unknown', reconciliation: {
    state: 'manual_inspection_required', candidates, checked_at: 1700000000,
    reason: 'Multiple workflow runs match this operation ID. Compare repository, workflow, ref, exact target SHA and operation ID before selecting one.'}},
    'a', {id: 'run'}, 'release', 'operation');
  const detailed = withCandidates.children[0];
  const select = detailed.children.find(child => child.tagName === 'SELECT');
  assert.deepEqual(select.children.map(option => option.value), ['', '101', '102']);
  assert.deepEqual(detailed.children.find(child => child.tagName === 'UL').children.map(item => item.children[0].href),
    candidates.map(item => item.url));
  assert.equal(detailed.children.some(child => child.tagName === 'INPUT'), false);
});

test('issue sync activity separates scans, real changes and unfinished continuation', () => {
  const page = browser();
  const copy = event => vm.runInContext(`eventCopy(${JSON.stringify(event)})`, page.context);
  const data = values => JSON.stringify(values);
  assert.equal(copy({kind:'issues',message:'Scanned 7 Issues; 2 updates synchronized',
    data:data({complete:true,scanned:7,changed:2})}), '已检查 7 个 Issue，同步 2 条更新');
  assert.equal(copy({kind:'issues',message:'Scanned 7 Issues; 0 updates synchronized',
    data:data({complete:true,scanned:7,changed:0})}), '已检查 7 个 Issue，没有需要同步的变化');
  assert.equal(copy({kind:'issues',message:'Scanned 7 Issues; 2 updates synchronized; sync continues next cycle',
    data:data({complete:false,scanned:7,changed:2})}),
  '已检查 7 个 Issue，同步 2 条更新；本次同步未完成，下一轮继续');
  assert.equal(copy({kind:'issues',message:'Scanned 7 Issues; 0 updates synchronized; sync continues next cycle',
    data:data({complete:false,scanned:7,changed:0})}),
  '已检查 7 个 Issue，暂未发现变化；本次同步未完成，下一轮继续');
  // Historical events keep their old message but no longer imply a finished sync.
  assert.equal(copy({kind:'issues',message:'3 Issue updates synchronized',
    data:data({complete:false,next_page:2,pages_read:1})}),
  '已同步 Issue 更新 · 3；本次同步未完成，下一轮继续');
});

test('inspection entry points follow project, configuration and repository availability', () => {
  const page = browser();
  const buttons = ['light', 'issues'].map(kind => {
    const button = page.node('inspect-' + kind); button.dataset.inspect = kind; return button;
  });
  const config = {
    sources: {inspection: false, issues: false},
    github: {repository: '', labels: []},
    schedule: {light_minutes: 60, issues_minutes: 60, timezone: 'UTC'},
    delivery: {mode: 'local', auto_merge: false},
  };
  Object.assign(page.context.initialState, {
    projects: [{id: 'a', name: 'A', paused: true, config}],
    config, tasks: [], runs: [], task_counts: [], schedules: [], events: [],
    quality: [], usage: [], model_usage: [], candidates: [], update: {},
  });
  page.document.querySelectorAll = selector => selector === '[data-inspect]' ? buttons : [];
  page.node('config-scope').value = 'project';
  vm.runInContext('language="zh-CN";view="settings";settingsBaseline={};readinessCache.set("a",{ready:true,items:[]});originalRender()', page.context);
  assert.equal(buttons[0].disabled, false, 'manual check stays available when its source is disabled');
  assert.equal(buttons[1].disabled, true, 'missing repository cannot schedule Issue sync');
  page.context.initialState.projects[0].config.sources = {inspection: true, issues: true};
  page.context.initialState.projects[0].config.github.repository = 'owner/project';
  vm.runInContext('originalRender()', page.context);
  assert.equal(buttons[0].disabled, false);
  assert.equal(buttons[1].disabled, false);
  page.context.initialState.projects[0].config.github.repository = '';
  vm.runInContext('originalRender()', page.context);
  assert.equal(buttons[0].disabled, false, 'disabling Issue sync never hides manual checks');
  assert.equal(buttons[1].disabled, true, 'Issue sync stays disabled without a repository');
  page.context.initialState.projects[0].configuration_error = 'broken configuration';
  vm.runInContext('originalRender()', page.context);
  assert.equal(buttons[0].disabled, true, 'configuration errors disable manual checks');
  assert.equal(buttons[1].disabled, true);
});

test('no-repository and historical Issue copy use English punctuation and messages', () => {
  const page = browser();
  const i18n = fs.readFileSync(path.join(__dirname, '../adaptive_rsi/web/i18n.js'), 'utf8');
  const english = vm.runInNewContext(i18n.slice(0, i18n.indexOf('let language')) + ';english');
  page.context.t = value => english[value] ?? value;
  assert.equal(page.context.t('请先在项目设置中填写 GitHub 仓库，再安排 Issue 同步。'),
    'Configure a GitHub repository in project settings before scheduling Issue sync.');
  assert.equal(vm.runInContext('t(apiErrors["No GitHub repository configured"])', page.context),
    'Configure a GitHub repository in project settings before scheduling Issue sync.');
  const event = {kind: 'issues', message: '3 Issue updates synchronized',
    data: JSON.stringify({complete: false, next_page: 2, pages_read: 1})};
  assert.equal(vm.runInContext(`eventCopy(${JSON.stringify(event)})`, page.context),
    'Issue updates synchronized · 3; This sync did not finish and will continue next cycle');
});

test('live task details rerender when synced input changes but keep unchanged polls and drafts', async () => {
  const page = experiencePage(), task = {
    id: 'issue-task', project: 'a', title: '旧标题', source: 'issue', state: 'queued',
    body: '旧正文', evidence: '[{"number":7,"updated":"old"}]', updated: 1,
  };
  let metadata = {...task, dependency: null, revisions: []}, polls = 0, renders = 0;
  const originalShow = page.context.showTask;
  page.context.showTask = (...args) => { renders++; return originalShow(...args); };
  page.context.fetch = async url => {
    if (url.includes('task-runs?')) return response([]);
    if (url.includes('/task?')) { polls++; return response(metadata); }
    if (url.includes('/state?')) return response({tasks: []});
    return response({saved: true});
  };
  vm.runInContext("draftStore.set('task-supplement','issue-task','未保存补充草稿')", page.context);
  await page.context.showTask(task);
  await new Promise(setImmediate);
  assert.equal(renders, 1);
  const draft = node => node.tagName === 'TEXTAREA' ? node :
    (node.children || []).map(draft).find(Boolean);
  assert.equal(draft(page.node('detail-body')).value, '未保存补充草稿');
  // A synced Issue revision keeps state=queued but changes the visible input.
  metadata = {...metadata, title: '同步后的标题', body: '同步后的正文',
    evidence: '[{"number":7,"updated":"new"}]', updated: 2};
  const before = polls;
  page.fireTimer(5000);
  await waitFor(() => renders === 2 && polls > before);
  assert.equal(page.node('detail-title').textContent, '同步后的标题');
  assert.match(draft(page.node('detail-body')).value, /未保存补充草稿/);
  const requirements = page.node('detail-body').children.find(node => node.className === 'task-requirements');
  assert.equal(requirements.tagName, 'SECTION', 'task requirements are visible without expanding evidence');
  assert.ok(requirements.children.some(child =>
    child.tagName === 'P' && child.id === 'task-requirements' && child.textContent === '同步后的正文'));
  // Unchanged polls must not rebuild the dialog.
  const settled = polls;
  await waitFor(() => page.timers.some(timer => timer.active && timer.delay === 5000));
  page.fireTimer(5000);
  await waitFor(() => polls > settled);
  await new Promise(setImmediate);
  assert.equal(renders, 2, 'unchanged live polls reuse the rendered detail');
});

test('out-of-order task details cannot attach cancellation for the previous task', async () => {
  const page = browser(), cancellations = [];
  page.context.uiConfirm = async () => true;
  const task = id => ({id, project: 'a', title: 'Task ' + id, body: '', evidence: '[]', state: 'executing'});
  const a = task('a'), b = task('b');
  page.context.initialState.runs = [{id: 'ra', task: 'a', project: 'a'}, {id: 'rb', task: 'b', project: 'a'}];
  let finishA;
  const detail = {config: {models: {}}, result: {}};
  page.context.fetch = async (url, options) => {
    if (url.includes('task-runs?task=a')) return response([{id:'ra',task:'a',project:'a'}]);
    if (url.includes('task-runs?task=b')) return response([{id:'rb',task:'b',project:'a'}]);
    if (url.includes('run?id=ra')) return new Promise(resolve => { finishA = () => resolve(response(detail)); });
    if (url.includes('run?id=rb')) return response(detail);
    if (url.includes('task-cancel-preview?')) return response({affected: [], revision: 'preview-b'});
    if (url.endsWith('/cancel')) {
      const body = JSON.parse(options.body);
      cancellations.push(body);
      return response({saved: true, revision: body.revision, cascade: body.cascade, impact_truncated: false,
        receipts: [{id: body.task, state: 'cancelled', previous_state: 'executing', candidates: [], publications: []}]});
    }
    return response(snapshot());
  };
  const pendingA = page.context.showTask(a);
  await new Promise(setImmediate);
  await page.context.showTask(b);
  finishA(); await pendingA;
  assert.equal(page.node('detail-title').textContent, 'Task b');
  const buttons = descendants(page.node('detail-body')).filter(node => node.tagName === 'BUTTON' && node.textContent === '取消任务');
  assert.equal(buttons.length, 1);
  await buttons[0].handlers.click();
  assert.deepEqual(cancellations, [{task: 'b', cascade: false, revision: 'preview-b', reason: ''}]);
});

async function taskCancellationPage({preview, post, refresh} = {}) {
  const page = browser(), task = fixtureTask('cancel-me', 'executing');
  const previews = [], posts = [], refreshes = [];
  page.document.body = page.node('fixture-body');
  page.context.window.__RSI_MACHINE_KEY__ = 'runtime-a';
  vm.runInContext('safe=(fn,form)=>{lastAction=originalSafe(fn,form);return lastAction;}', page.context);
  page.context.fetch = async (url, options) => {
    const {pathname, searchParams} = new URL(url, 'http://fixture.test');
    if (pathname === '/api/task-runs') return response([]);
    if (pathname === '/api/task-cancel-preview') {
      previews.push(Object.fromEntries(searchParams));
      const plan = {task, revision: 'preview-' + previews.length, limit: 1000, truncated: false,
        affected: [{id: 'child', title: 'Downstream task', state: 'queued', cancellable: true}]};
      return preview ? preview(plan) : response(plan);
    }
    if (pathname === '/api/cancel') {
      const body = JSON.parse(options.body);
      posts.push(body);
      const receipt = {saved: true, revision: body.revision, cascade: body.cascade, impact_truncated: false, receipts: [
        {id: task.id, state: 'cancelled', previous_state: task.state, candidates: [], publications: []},
        {id: 'child', state: body.cascade ? 'cancelled' : 'unchanged', previous_state: 'queued', candidates: [], publications: []},
      ]};
      return post ? post(receipt) : response(receipt);
    }
    assert.equal(pathname, '/api/state');
    refreshes.push(searchParams.get('project'));
    return refresh ? refresh() : response(snapshot());
  };
  await page.context.showTask(task);
  const click = label => {
    const button = buttonWith(page.node('detail-body'), label);
    assert.ok(button && button.tagName === 'BUTTON');
    return button.handlers.click();
  };
  const dialogs = () => descendants(page.document.body).filter(node => node.className === 'confirm-dialog' && node.open);
  const choose = (dialog, label) => buttonWith(dialog, label).handlers.click();
  async function navigate(scope) {
    if (scope === 'task') await page.context.showTask(fixtureTask('other', 'failed'));
    if (scope === 'project') {
      const picker = page.node('project-select');
      picker.value = 'b';
      picker.handlers.change();
      await page.context.lastAction;
    }
    if (scope === 'runtime') page.context.window.__RSI_MACHINE_KEY__ = 'runtime-b';
    page.context.toast('当前界面');
  }
  return {page, previews, posts, refreshes, click, dialogs, choose, navigate, toast: page.node('toast')};
}

test('task cancellation rapid clicks open one preview and require a fresh confirmation after dismissal', async () => {
  const replies = [];
  const f = await taskCancellationPage({preview: plan => new Promise(resolve => replies.push(() => resolve(response(plan))))});
  const pending = f.click('取消任务');
  const duplicates = [f.click('取消任务'), f.click('取消任务')];
  for (const reply of replies) reply();
  await new Promise(setImmediate);
  assert.deepEqual([f.previews.length, f.dialogs().length, f.posts.length], [1, 1, 0], 'preview, open confirmations, POSTs');
  f.choose(f.dialogs()[0], '取消');
  await Promise.all([pending, ...duplicates]);
  assert.equal(f.posts.length, 0);
  const confirmed = f.click('取消任务');
  replies.at(-1)();
  await waitFor(() => f.dialogs().length === 1);
  const dialog = f.dialogs()[0], fields = descendants(dialog);
  const cascade = fields.find(node => node.type === 'checkbox');
  assert.equal(cascade.checked, false);
  assert.ok(fields.some(node => node.textContent.includes('Downstream task')));
  cascade.checked = true;
  fields.find(node => node.tagName === 'TEXTAREA').value = '  原文\n保留  ';
  f.choose(dialog, '确认');
  await confirmed;
  assert.deepEqual(f.posts, [{task: 'cancel-me', cascade: true, revision: 'preview-2', reason: '  原文\n保留  '}]);
  assert.equal(f.toast.textContent, '已申请取消任务');
});

for (const scope of ['task', 'project', 'runtime']) {
  for (const phase of ['preview', 'preview failure', 'confirm', 'POST failure', 'POST receipt']) {
    test(`task cancellation ignores a stale ${phase} after switching ${scope}`, async () => {
      let reply;
      const rejected = response({}, 503);
      const f = await taskCancellationPage({
        preview: phase.startsWith('preview') ? plan => new Promise(resolve => {
          reply = () => resolve(phase === 'preview' ? response(plan) : rejected);
        }) : undefined,
        post: phase.startsWith('POST') ? receipt => new Promise(resolve => {
          reply = () => resolve(phase === 'POST receipt' ? response(receipt) : rejected);
        }) : undefined,
        refresh: phase === 'POST receipt' && scope === 'task' ? () => rejected : undefined,
      });
      const pending = f.click('取消任务');
      if (!phase.startsWith('preview')) await waitFor(() => f.dialogs().length === 1);
      if (phase.startsWith('POST')) {
        f.choose(f.dialogs()[0], '确认');
        await waitFor(() => f.posts.length === 1);
      }
      await f.navigate(scope);
      const refreshCount = f.refreshes.length;
      if (phase === 'confirm') f.choose(f.dialogs()[0], '确认');
      else reply();
      await new Promise(setImmediate);
      assert.deepEqual([f.dialogs().length, f.posts.length, f.toast.textContent],
        [0, phase.startsWith('POST') ? 1 : 0, '当前界面'], 'open confirmations, POSTs, toast');
      await pending;
      assert.equal(f.refreshes.length - refreshCount, phase === 'POST receipt' && scope === 'task' ? 1 : 0);
      assert.equal(f.page.node('detail-dialog').open, scope !== 'project');
      if (scope === 'task') assert.equal(f.page.node('detail-title').textContent, 'Task other');
    });
  }
}

test('task cancellation distinguishes a committed receipt from a refresh failure', async () => {
  let failRefresh;
  const f = await taskCancellationPage({refresh: () => new Promise(resolve => { failRefresh = () => resolve(response({}, 503)); })});
  const pending = f.click('取消任务');
  await waitFor(() => f.dialogs().length === 1);
  f.choose(f.dialogs()[0], '确认');
  await waitFor(() => Boolean(failRefresh));
  const before = f.toast.textContent;
  failRefresh();
  await pending;
  assert.deepEqual([f.posts.length, f.refreshes.length, before, f.toast.textContent, f.page.node('detail-dialog').open],
    [1, 1, '已申请取消任务', '已申请取消任务，但列表刷新失败。', false]);
});

test('task cancellation keeps a later task open when a post-receipt refresh fails', async () => {
  let failRefresh;
  const f = await taskCancellationPage({refresh: () => new Promise(resolve => { failRefresh = () => resolve(response({}, 503)); })});
  const pending = f.click('取消任务');
  await waitFor(() => f.dialogs().length === 1);
  f.choose(f.dialogs()[0], '确认');
  await waitFor(() => Boolean(failRefresh));
  await f.navigate('task');
  failRefresh();
  await pending;
  assert.equal(f.toast.textContent, '当前界面');
  assert.equal(f.page.node('detail-dialog').open, true);
  assert.equal(f.page.node('detail-title').textContent, 'Task other');
});

for (const [post, message] of [
  [() => response({saved: true}), '未收到取消回执，请先刷新列表确认任务状态。'],
  [() => rejected(), '服务正在更新，请稍后重新预览并确认取消。'],
]) {
  test(`task cancellation keeps details open and reports ${message}`, async () => {
    const f = await taskCancellationPage({post});
    const pending = f.click('取消任务');
    await waitFor(() => f.dialogs().length === 1);
    f.choose(f.dialogs()[0], '确认');
    await pending;
    assert.equal(f.toast.textContent, message);
    assert.equal(f.page.node('detail-dialog').open, true);
    assert.deepEqual([f.posts.length, f.refreshes.length], [1, 0]);
  });
}

test('task cancellation requires new confirmation after revision rejection', async () => {
  let rejected = true;
  const f = await taskCancellationPage({post: receipt => rejected
    ? response({error: 'Cancellation preview changed; review it again', error_code: 'validation_error'}, 400)
    : response(receipt)});
  const first = f.click('取消任务');
  await waitFor(() => f.dialogs().length === 1);
  f.choose(f.dialogs()[0], '确认');
  await first;
  assert.equal(f.toast.textContent, '任务或依赖已变化，请重新查看取消预览。');
  assert.equal(f.page.node('detail-dialog').open, true);
  assert.deepEqual([f.posts.length, f.refreshes.length], [1, 0]);
  rejected = false;
  const second = f.click('取消任务');
  await waitFor(() => f.dialogs().length === 1);
  assert.equal(f.posts.length, 1, 'a newer preview still needs explicit confirmation');
  f.choose(f.dialogs()[0], '确认');
  await second;
  assert.deepEqual(f.posts.map(post => [post.revision, post.cascade]), [['preview-1', false], ['preview-2', false]]);
});

test('task cancellation cannot replay an update-rejected confirmation after switching project', async () => {
  const f = await taskCancellationPage({post: () => rejected()});
  const pending = f.click('取消任务');
  await waitFor(() => f.dialogs().length === 1);
  f.choose(f.dialogs()[0], '确认');
  await new Promise(setImmediate);
  await f.navigate('project');
  const retry = f.page.timers.find(timer => timer.active && timer.delay === 1000);
  if (retry) {
    f.page.fireTimer(1000);
    await new Promise(setImmediate);
  } else await pending;
  assert.deepEqual([f.posts.length, f.toast.textContent], [1, '当前界面']);
});

test('task run history loads and appends earlier pages with a visible count', async () => {
  const page = browser(), requests = [];
  page.context.fetch = async url => {
    if (url.includes('task-runs?')) {
      requests.push(url);
      if (url.includes('before=')) return response({runs: [{id: 'r1', task: 'a', project: 'a'}],
        has_more: false, next_before: null});
      return response({runs: [{id: 'r3', task: 'a', project: 'a'}, {id: 'r2', task: 'a', project: 'a'}],
        has_more: true, next_before: '1000.5:r2'});
    }
    if (url.includes('run?id=')) return response({state: 'failed', config: {models: {}}, result: {reason: 'fixture'}});
    return response({});
  };
  await page.context.showTask({id: 'a', project: 'a', title: 'Task a', body: '', evidence: '[]', state: 'failed'});
  const body = page.node('detail-body');
  const runs = () => body.children.filter(node => node.className === 'detail-section' && node.dataset.run)
    .map(node => node.dataset.run);
  const shows = text => descendants(body).some(node => node.tagName === 'P' && node.textContent === text);
  assert.deepEqual(runs(), ['r3', 'r2']);
  assert.ok(shows('已显示最近 2 次运行'), 'the count states how many runs are shown');
  const more = descendants(body).find(node => node.tagName === 'BUTTON' && node.textContent === '加载更早的运行');
  assert.ok(more, 'earlier runs entry is rendered when the server reports more');
  assert.equal(more.hidden, false);
  more.handlers.click();
  await page.context.lastAction;
  assert.equal(requests.length, 2);
  assert.ok(requests[1].includes('before=1000.5%3Ar2'), requests[1]);
  assert.deepEqual(runs(), ['r3', 'r2', 'r1'], 'earlier runs append instead of replacing the first page');
  assert.ok(shows('已显示最近 3 次运行'));
  assert.equal(more.hidden, true, 'the entry disappears when no further page remains');
});

test('a failed first task-runs request keeps a retry entry and renders one outcome after retry', async () => {
  const page = browser(), requests = [];
  let fail = true;
  page.context.fetch = async url => {
    if (url.includes('task-runs?')) {
      requests.push(url);
      if (fail) { fail = false; return response({error: 'temporary outage'}, 500); }
      return response({runs: [{id: 'r1', task: 'a', project: 'a'}], has_more: false, next_before: null});
    }
    if (url.includes('run?id=')) return response({state: 'failed', ended: 1, config: {models: {}},
      result: {reason: 'fixture', summary: '重试后的结果'}});
    return response({});
  };
  const task = {id: 'a', project: 'a', title: 'Task a', body: '', evidence: '[]', state: 'failed'};
  await page.context.showTask(task);
  const body = page.node('detail-body');
  const has = text => descendants(body).some(node => node.tagName === 'P' && node.textContent === text);
  assert.ok(has('运行记录加载失败。'), 'the dialog shows the failure instead of staying blank');
  const retry = descendants(body).find(node => node.tagName === 'BUTTON' && node.textContent === '重试');
  assert.ok(retry, 'the failure exposes a retry entry');
  assert.equal(descendants(body).filter(node => node.id === 'live-task-outcome').length, 0,
    'a failed first page must not fabricate an outcome');
  await retry.handlers.click();
  assert.equal(requests.length, 2, 'the retry issues exactly one more history request');
  const outcomes = descendants(body).filter(node => node.id === 'live-task-outcome');
  assert.equal(outcomes.length, 1, 'the retry inserts a single outcome');
  assert.ok(outcomes[0].children.some(node => node.tagName === 'P' && node.textContent === '重试后的结果'));
  assert.deepEqual(body.children.filter(node => node.className === 'detail-section' && node.dataset.run)
    .map(node => node.dataset.run), ['r1'], 'the retry renders the run history');
  assert.equal(has('运行记录加载失败。'), false, 'the error entry disappears after a successful retry');
  page.context.closeTaskDetail();
  await page.context.showTask(task);
  assert.equal(requests.length, 3);
  assert.equal(descendants(body).filter(node => node.id === 'live-task-outcome').length, 1,
    'reopening the detail still renders a single outcome');
});

test('list rows omit body and evidence so the open detail fetches them once', async () => {
  const page = browser(), requests = [];
  page.context.fetch = async url => {
    requests.push(url);
    if (url.includes('task?id=')) return response({id: 'a', project: 'a', title: 'Task a', body: '补取的正文',
      evidence: '[]', state: 'failed'});
    if (url.includes('task-runs?')) return response({runs: [], has_more: false, next_before: null});
    return response({});
  };
  await page.context.showTask({id: 'a', project: 'a', title: 'Task a', state: 'failed'});
  await new Promise(setImmediate);
  const body = page.node('detail-body');
  const requirements = () => body.children.find(node => node.className === 'task-requirements');
  const paragraph = node => node.children.find(child => child.id === 'task-requirements');
  assert.equal(paragraph(requirements()).textContent, '补取的正文', 'the detail request fills 任务要求');
  assert.equal(body.children.find(node => node.className === 'detail-section').hidden, false,
    'evidence becomes available once the detail row arrives');
  assert.equal(requests.filter(url => url.includes('task?id=')).length, 1);
  const detail = vm.runInContext('detailTask', page.context);
  assert.equal(detail.body, '补取的正文', 'the completed row replaces the partial detailTask');
  await page.context.showTask(detail);
  await new Promise(setImmediate);
  assert.equal(requests.filter(url => url.includes('task?id=')).length, 1,
    'language switches and post-operation redraws reuse the completed detailTask');
  assert.equal(paragraph(requirements()).textContent, '补取的正文', 'redrawing keeps 任务要求 text');
});

test('a late task requirements disconnect cannot show an error over a different task', async () => {
  const page = browser();
  page.node('task-filter').value = 'all';
  const toast = page.node('toast');
  toast.hidden = true;
  page.context.language = 'zh-CN';
  vm.runInContext(`safe=fn=>{lastAction=originalSafe(fn);return lastAction;};
    view='tasks';state={...initialState,selected_project:'a',runs:[],tasks:[
      {id:'old',project:'a',source:'goal',title:'Old task',state:'failed',updated:1},
      {id:'new',project:'a',source:'goal',title:'New task',state:'completed',updated:1}
    ]};renderTasks();`, page.context);
  let disconnectOld, oldRequests = 0;
  page.context.fetch = async url => {
    if (url.startsWith('/api/task?id=old')) {
      if (++oldRequests === 1) return new Promise((_, reject) => {
        disconnectOld = () => reject(new TypeError('fake disconnect'));
      });
      throw new TypeError('fake disconnect');
    }
    if (url.startsWith('/api/task?id=new')) return response({id:'new',project:'a',title:'New task',state:'completed',body:'New requirements',evidence:'[]'});
    if (url.startsWith('/api/task-runs?')) return response([]);
    assert.fail(`unexpected request: ${url}`);
  };
  const open = id => {
    const row = page.node('tasks-list').children.find(node => node.dataset.taskId === id);
    descendants(row).find(node => node.textContent === '查看详情').handlers.click();
    return page.context.lastAction;
  };
  await open('old');
  assert.equal(typeof disconnectOld, 'function');
  page.context.closeTaskDetail();
  await open('new');
  disconnectOld();
  await new Promise(setImmediate);
  assert.equal(page.node('detail-title').textContent, 'New task');
  assert.equal(descendants(page.node('detail-body')).find(node => node.id === 'task-requirements').textContent, 'New requirements');
  assert.equal(toast.hidden, true, `unexpected error over the newly opened task: ${toast.textContent}`);

  page.context.closeTaskDetail();
  await open('old');
  await new Promise(setImmediate);
  assert.equal(toast.hidden, false, 'an error for the current task must still be reported');
  assert.match(toast.textContent, /无法连接本地服务/);
});

test('closing task details while a response waits keeps the dialog closed', async () => {
  const page = browser();
  page.context.initialState.runs = [{id: 'ra', task: 'a', project: 'a'}];
  let finish;
  page.context.fetch = () => new Promise(resolve => { finish = () => resolve(response({config: {models: {}}, result: {}})); });
  const pending = page.context.showTask({id: 'a', title: 'Task a', body: '正文', evidence: '[]', state: 'executing'});
  page.context.closeTaskDetail(); finish(); await pending;
  assert.notEqual(page.node('detail-dialog').open, true);
  assert.equal(descendants(page.node('detail-body')).filter(node => node.tagName === 'BUTTON' && node.textContent === '取消任务').length, 0);
});

test('settings drafts retain independent baselines and duration units across project scopes', () => {
  const page = browser(), field = page.node('limit'), unit = page.node('unit-light_minutes');
  field.dataset.path = 'limits.daily_calls'; field.value = '41'; unit.value = '60';
  page.node('settings-form').querySelectorAll = () => [field, unit];
  page.document.querySelectorAll = () => [];
  page.node('config-scope').value = 'project';
  vm.runInContext('settingsContext="a";settingsBaseline={limits:{daily_calls:40},schedule:{working_hours:[0,24]},github:{labels:[]}};settingsModes.set(settingsBaseline,"inherit")', page.context);
  page.context.stashSettings();
  vm.runInContext('projectId="b";settingsContext="b";settingsBaseline={limits:{daily_calls:30},schedule:{working_hours:[0,24]},github:{labels:[]}};settingsModes.set(settingsBaseline,"inherit")', page.context);
  field.value = '52'; unit.value = '1440'; page.context.stashSettings();
  vm.runInContext('projectId="a";settingsBaseline={limits:{daily_calls:40},schedule:{working_hours:[0,24]},github:{labels:[]}};settingsModes.set(settingsBaseline,"inherit")', page.context);page.context.restoreSettingsDraft();
  assert.equal(field.value, '41'); assert.equal(unit.value, '60');
  assert.equal(vm.runInContext('settingsBaseline.limits.daily_calls', page.context), 40);
  vm.runInContext('projectId="b";settingsBaseline={limits:{daily_calls:30},schedule:{working_hours:[0,24]},github:{labels:[]}};settingsModes.set(settingsBaseline,"inherit")', page.context);page.context.restoreSettingsDraft();
  assert.equal(field.value, '52'); assert.equal(unit.value, '1440');
  assert.equal(vm.runInContext('settingsBaseline.limits.daily_calls', page.context), 30);
});

test('safe settings and schedule mode survive reload without persisting secrets', () => {
  const storage = new Map(), first = browser(storage);
  const baseline = {schedule:{light_minutes:60,issues_minutes:120,timezone:'UTC',working_hours:[0,24],weight:1},sources:{inspection:true,issues:true},github:{labels:[]},checks:[],delivery:{mode:'local',auto_merge:false}};
  const configure = page => {
    const interval=page.node('light-interval'),mode=page.node('schedule-mode'),key=page.node('api-key'),code=page.node('oauth-code');
    const start=page.node('work-start'),end=page.node('work-end'),labels=page.node('issue-labels'),checks=page.node('checks-json');
    Object.assign(interval,{type:'number',value:'120',dataset:{path:'schedule.light_minutes'}});
    Object.assign(mode,{value:'custom'});
    Object.assign(key,{type:'password',value:'NEVER-PERSIST-THIS-API-KEY',dataset:{path:'auth.api_key'}});
    Object.assign(code,{type:'text',value:'NEVER-PERSIST-THIS-OAUTH-CODE'});
    Object.assign(start,{type:'number',value:'8'});Object.assign(end,{type:'number',value:'17'});
    Object.assign(labels,{type:'text',value:'bug, urgent'});Object.assign(checks,{type:'textarea',value:'["RAW-CHECKS-MUST-NOT-PERSIST"]'});
    const form=page.node('settings-form');
    form.querySelectorAll=selector=>selector==='[data-path]'?[interval,key]:selector==='input,textarea,select'?[interval,key,code,mode,start,end,labels,checks]:[];
    page.node('config-scope').value='project';
    vm.runInContext(`settingsContext="a";settingsBaseline=${JSON.stringify(baseline)};settingsModes.set(settingsBaseline,"inherit");settingsClean.set("a","[]")`,page.context);
    return {interval,mode,key,code,start,end,labels,checks};
  };
  const firstFields=configure(first);first.context.stashSettings();
  const stored=JSON.stringify([...storage.values()]);
  assert.doesNotMatch(stored,/NEVER-PERSIST-THIS-(?:API-KEY|OAUTH-CODE)|RAW-CHECKS-MUST-NOT-PERSIST/);
  const entries=JSON.parse(storage.get('rsi-ui-drafts')).entries.settings.a.value.values;
  assert.deepEqual(entries.map(entry=>entry.id).sort(),['issue-labels','light-interval','schedule-mode','work-end','work-start']);
  assert.equal(entries.find(entry=>entry.id==='schedule-mode').baselineValue,'inherit');

  const second=browser(storage),restored=configure(second);
  restored.interval.value='60';restored.mode.value='inherit';restored.start.value='0';restored.end.value='24';restored.labels.value='';restored.checks.value='';
  vm.runInContext('restoreSettingsDraft()',second.context);
  assert.equal(restored.interval.value,'120');
  assert.equal(restored.mode.value,'custom');
  assert.equal(restored.start.value,'8');assert.equal(restored.end.value,'17');assert.equal(restored.labels.value,'bug, urgent');
  assert.equal(restored.checks.value,'');
  assert.equal(vm.runInContext('settingsBaseline.schedule.light_minutes',second.context),60);
});

test('scheduled check times use and label the project timezone', () => {
  const page=browser();page.context.language='en';
  const instant=Date.parse('2026-10-22T00:00:00Z')/1000;
  const utc=vm.runInContext(`scheduleStamp(${instant},"UTC")`,page.context);
  const losAngeles=vm.runInContext(`scheduleStamp(${instant},"America/Los_Angeles")`,page.context);
  assert.notEqual(utc,losAngeles);
  const i18n=fs.readFileSync(path.join(__dirname,'../adaptive_rsi/web/i18n.js'),'utf8');
  const english=vm.runInNewContext(i18n.slice(0,i18n.indexOf('let language'))+';english');
  assert.equal(english['项目时区'],'Project timezone');
});

function paginationPage(offset = 50) {
  const page = browser();
  page.context.language = 'zh-CN';
  page.node('task-filter').value = 'active';
  page.node('show-system-tasks').checked = false;
  vm.runInContext(`taskOffset=${offset};render=()=>renderTasks()`, page.context);
  return page;
}

function taskPage(total, offset, {project = 'a', filter = 'active', system = false} = {}) {
  const count = Math.max(0, Math.min(50, total - offset));
  return {...snapshot(), selected_project: project, sections: ['core'],
    tasks: Array.from({length: count}, (_, i) => ({
      ...fixtureTask(String(offset + i), filter === 'attention' ? 'failed' : 'queued'),
      project, source: system ? 'system_light' : 'goal', updated: 1
    })), runs: [], pagination: {total, offset, limit: 50, has_more: offset + 50 < total}};
}

for (const total of [50, 0]) {
  test(`a shrinking task group refetches page zero before rendering (${total} remaining)`, async () => {
    const page = paginationPage(), requests = [], rendered = [];
    page.context.recordPage = () => rendered.push(page.node('tasks-page').textContent);
    vm.runInContext('render=()=>{renderTasks();recordPage()}', page.context);
    page.context.fetch = async (url, {signal}) => {
      const params = new URLSearchParams(url.split('?')[1]);
      requests.push({params, signal});
      return response(taskPage(total, Number(params.get('offset'))));
    };
    await page.context.refresh();
    assert.deepEqual(requests.map(r => r.params.get('offset')), ['50', '0']);
    assert.equal(requests[0].signal, requests[1].signal, 'correction shares cancellation and timeout');
    for (const {params} of requests) {
      assert.equal(params.get('project'), 'a');
      assert.equal(params.get('filter'), 'active');
      assert.equal(params.get('system'), 'false');
    }
    assert.deepEqual(rendered, [total ? '1–50 / 50' : '0–0 / 0']);
    assert.equal(vm.runInContext('taskOffset', page.context), 0);
    assert.equal(page.node('tasks-prev').disabled, true);
    assert.equal(page.node('tasks-next').disabled, true);
  });
}

test('a valid final page is kept and renders its returned range', async () => {
  const page = paginationPage(); let calls = 0;
  page.context.fetch = async () => { calls++; return response(taskPage(51, 50)); };
  await page.context.refresh();
  assert.equal(calls, 1);
  assert.equal(page.node('tasks-page').textContent, '51–51 / 51');
  assert.equal(vm.runInContext('taskOffset', page.context), 50);
  vm.runInContext('taskOffset=100;renderTasks()', page.context);
  assert.equal(page.node('tasks-page').textContent, '', 'old page must not be relabeled with the requested offset');
  vm.runInContext('state={...state,tasks:[],pagination:{total:50,offset:100,limit:50,has_more:false}};renderTasks()', page.context);
  assert.equal(page.node('tasks-page').textContent, '', 'invalid ranges are never clamped into a fictitious loaded page');
});

for (const navigation of ['project', 'group', 'system']) {
  for (const stage of ['initial', 'correction']) {
    test(`pagination correction respects ${navigation} navigation during ${stage}`, async () => {
      const page = paginationPage(), requests = []; let release, oldSignal;
      page.context.fetch = async (url, {signal}) => {
        const params = new URLSearchParams(url.split('?')[1]); requests.push(params);
        if (requests.length === (stage === 'initial' ? 1 : 2)) {
          oldSignal = signal;
          // A response may complete even after its transport was aborted.
          return new Promise(resolve => { release = () => resolve(response(taskPage(50, Number(params.get('offset'))))); });
        }
        return response(taskPage(50, Number(params.get('offset')), {
          project: params.get('project'), filter: params.get('filter'), system: params.get('system') === 'true'
        }));
      };
      const pending = page.context.refresh(); await new Promise(setImmediate);
      assert.equal(typeof release, 'function');
      if (navigation === 'project') vm.runInContext('projectId="b";taskOffset=0', page.context);
      if (navigation === 'group') vm.runInContext('$("task-filter").value="attention";taskOffset=0', page.context);
      if (navigation === 'system') vm.runInContext('$("show-system-tasks").checked=true;taskOffset=0', page.context);
      const navigated = page.context.refresh();
      assert.equal(oldSignal.aborted, true);
      release(); await Promise.all([pending, navigated]);
      assert.equal(requests.length, stage === 'initial' ? 2 : 3);
      const last = requests.at(-1);
      assert.equal(last.get('project'), navigation === 'project' ? 'b' : 'a');
      assert.equal(last.get('filter'), navigation === 'group' ? 'attention' : 'active');
      assert.equal(last.get('system'), String(navigation === 'system'));
      assert.equal(last.get('offset'), '0');
      assert.equal(page.node('tasks-page').textContent, '1–50 / 50');
      assert.equal(vm.runInContext('state.selected_project', page.context), last.get('project'));
    });
  }
}

test('same-scope refreshes share the corrective GET and an aborted correction releases queued navigation', async () => {
  const page = paginationPage(), requests = []; let correctingSignal;
  page.context.fetch = async (url, {signal}) => {
    const params = new URLSearchParams(url.split('?')[1]); requests.push(params);
    if (requests.length === 1) return response(taskPage(50, 50));
    if (requests.length === 2) {
      correctingSignal = signal;
      return new Promise((_resolve, reject) => signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), {once: true}));
    }
    return response(taskPage(1, 0, {project: 'b'}));
  };
  const pending = page.context.refresh(); await new Promise(setImmediate);
  const duplicate = page.context.refresh(); await new Promise(setImmediate);
  assert.equal(requests.length, 2, 'same scope must not start another correction');
  vm.runInContext('projectId="b";taskOffset=0', page.context);
  const navigated = page.context.refresh();
  await Promise.all([pending, duplicate, navigated]);
  assert.equal(correctingSignal.aborted, true);
  assert.equal(requests.length, 3);
  assert.equal(page.node('tasks-page').textContent, '1–1 / 1');
  assert.equal(vm.runInContext('state.selected_project', page.context), 'b');
});

test('a changed group cannot trigger a correction even before a replacement refresh starts', async () => {
  const page = paginationPage(); let release, calls = 0;
  page.context.fetch = () => { calls++; return new Promise(resolve => { release = () => resolve(response(taskPage(50, 50))); }); };
  const pending = page.context.refresh(); await new Promise(setImmediate);
  page.node('task-filter').value = 'attention';
  release(); await pending;
  assert.equal(calls, 1);
  assert.equal(vm.runInContext('taskOffset', page.context), 50);
  assert.equal(vm.runInContext('state.pagination', page.context), undefined);
});

test('a corrective response with the old offset is discarded without looping or relabeling data', async () => {
  const page = paginationPage(); let calls = 0;
  page.context.fetch = async () => { calls++; return response(taskPage(50, 50)); };
  await page.context.refresh();
  assert.equal(calls, 2);
  assert.equal(vm.runInContext('taskOffset', page.context), 50);
  assert.equal(vm.runInContext('state.pagination', page.context), undefined);
});

test('a timed-out pagination correction cannot apply a late success or start another correction', async () => {
  const page = paginationPage(); let release, calls = 0, signal;
  page.context.fetch = async (_url, options) => {
    calls++; signal = options.signal;
    if (calls === 1) return response(taskPage(50, 50));
    return new Promise(resolve => { release = () => resolve(response(taskPage(50, 0))); });
  };
  const pending = page.context.refresh(); await new Promise(setImmediate);
  page.fireTimer(15000); assert.equal(signal.aborted, true);
  release(); await pending;
  assert.equal(calls, 2);
  assert.equal(vm.runInContext('taskOffset', page.context), 50);
  assert.equal(vm.runInContext('state.pagination', page.context), undefined);
});

test('a failed corrective GET leaves the loaded state intact and releases refresh ownership', async () => {
  const page = paginationPage(); let calls = 0;
  page.context.fetch = async () => {
    if (++calls === 1) return response(taskPage(50, 50));
    throw new Error('offline');
  };
  await assert.rejects(page.context.refresh(), /无法连接本地服务/);
  assert.equal(calls, 2);
  assert.equal(vm.runInContext('taskOffset', page.context), 50);
  assert.equal(vm.runInContext('state.pagination', page.context), undefined);
  assert.equal(vm.runInContext('refreshPromise', page.context), null);
});

test('a slow refresh merges same-scope manual and periodic requests into one GET', async () => {
  const page=browser();let finish,calls=0;
  page.context.fetch=(url,{signal}={})=>{
    if(!url.split('?')[0].endsWith('/state'))return response({});
    calls++;
    return new Promise((resolve,reject)=>{
      finish=()=>resolve(response({...snapshot('new'),selected_project:'a',sections:['core']}));
      signal?.addEventListener('abort',()=>reject(new DOMException('Aborted','AbortError')),{once:true});
    });
  };
  vm.runInContext('view="settings";state={...initialState,selected_project:"a",version:"old"}',page.context);
  const first=vm.runInContext('refresh()',page.context);
  await new Promise(setImmediate);
  const sameScope=vm.runInContext('refresh()',page.context);
  vm.runInContext('scheduleRefreshPoll(5000)',page.context);
  page.fireTimer(5000);
  await new Promise(setImmediate);
  assert.equal(calls,1,'a slow GET must not be invalidated or duplicated');
  finish();await Promise.all([first,sameScope]);
  assert.equal(vm.runInContext('state.version',page.context),'new');
});

test('switching projects aborts the old GET and waits for the new project state', async () => {
  const page=browser(),requests=[];let oldSignal;
  page.context.fetch=(url,{signal}={})=>{
    const project=new URLSearchParams(url.split('?')[1]).get('project');requests.push(project);
    if(project==='a'){
      oldSignal=signal;
      return new Promise((_resolve,reject)=>signal.addEventListener('abort',()=>reject(new DOMException('Aborted','AbortError')),{once:true}));
    }
    return Promise.resolve(response({...snapshot('b'),selected_project:'b',sections:['core']}));
  };
  vm.runInContext('view="settings";state={...initialState,selected_project:"a",version:"old"}',page.context);
  const old=vm.runInContext('refresh()',page.context);await new Promise(setImmediate);
  vm.runInContext('projectId="b"',page.context);
  await vm.runInContext('refresh()',page.context);
  await old;
  assert.equal(oldSignal.aborted,true);
  assert.deepEqual(requests,['a','b']);
  assert.equal(vm.runInContext('state.version',page.context),'b');
  assert.equal(vm.runInContext('projectId',page.context),'b');
});

test('core-only state keeps loaded analytics, then evolution requests missing sections', async () => {
  const page=browser(),urls=[];
  page.context.fetch=async url=>{
    urls.push(url);
    if(url.includes('sections=core%2Ccandidates%2Canalytics'))return response({
      ...snapshot('full'),selected_project:'a',sections:['core','candidates','analytics'],
      candidates:[{id:'c1'}],cases:[{project:'a',split:'development',count:4}],
      quality:[{project:'a'}],usage:[{project:'a',tokens:10}],model_usage:[]
    });
    return response({...snapshot('core'),selected_project:'a',sections:['core']});
  };
  vm.runInContext('view="settings";state={...initialState,selected_project:"a",usage:[{project:"a",tokens:7}],cases:[{project:"a",split:"development",count:3}],candidates:[{id:"old"}]};loadedStateSections.analyticsProject="a";loadedStateSections.analyticsAt=Date.now();loadedStateSections.candidatesProject="a";loadedStateSections.candidatesAt=Date.now()',page.context);
  await vm.runInContext('refresh()',page.context);
  assert.equal(vm.runInContext('state.usage[0].tokens',page.context),7);
  assert.equal(vm.runInContext('state.cases[0].count',page.context),3);
  assert.equal(vm.runInContext('state.candidates[0].id',page.context),'old');
  vm.runInContext('view="evolution";loadedStateSections.analyticsProject=null;loadedStateSections.candidatesProject=null',page.context);
  await vm.runInContext('refresh()',page.context);
  assert.match(urls[1],/sections=core%2Ccandidates%2Canalytics/);
  assert.equal(vm.runInContext('state.cases[0].count',page.context),4);
  assert.equal(vm.runInContext('state.candidates[0].id',page.context),'c1');
});

function textOf(node){return [node.textContent||'',...(node.children||[]).map(textOf)].filter(Boolean).join(' ');}
function buttonWith(node,label){return (node.children||[]).map(child=>child.textContent===label?child:buttonWith(child,label)).find(Boolean);}
function detailsWith(node,label){for(const child of node.children||[]){if(child.textContent===label&&child.tagName==='SUMMARY')return node;const hit=detailsWith(child,label);if(hit)return hit;}return null;}

test('evolution suites show exposure, independent cases and translated controller reasons', () => {
  const page = browser();
  vm.runInContext(`language='zh-CN';view='evolution';projectId='a';state={...initialState,selected_project:'a',config:{evolution:{max_holdout_uses:3}},projects:[{id:'a',name:'A',paused:true,config:{evolution:{max_holdout_uses:3}}}],cases:[{project:'a',split:'development',count:4,uses:0},{project:'a',split:'validation',count:3,uses:6},{project:'a',split:'holdout',count:3,uses:9}],candidates:[{id:'ready-1',project:'a',kind:'strategy',status:'ready',content:{guidance:'Guide'},reason:'Paired quality improved without observed regressions; usage recorded separately',independent_cases:3,trial_count:12,created:100},{id:'exhausted-1',project:'a',kind:'strategy',status:'insufficient_evidence',content:{guidance:'Guide'},reason:'Validation or holdout exposure limit reached; import new cases or raise evolution.max_holdout_uses',independent_cases:0,trial_count:0,created:100}]};loadedStateSections.analyticsProject='a';loadedStateSections.analyticsAt=Date.now();loadedStateSections.candidatesProject='a';loadedStateSections.candidatesAt=Date.now();renderEvolution()`, page.context);
  const suites = page.node('suite-summary').children.map(textOf);
  assert.equal(suites.length, 3);
  assert.match(suites[1], /已用 6\/9/);
  assert.match(suites[1], /配对比较 · 受限复用/);
  assert.match(suites[2], /已用 9\/9/);
  assert.doesNotMatch(suites[0], /已用/);
  const cards = page.node('candidates').children;
  assert.equal(cards.length, 2);
  const ready = textOf(cards[0]);
  assert.match(ready, /3 个独立用例 · 共 12 次配对运行/);
  assert.match(ready, /配对质量有所提升且未观察到退步；用量单独记录。/);
  assert.ok(buttonWith(cards[0], '启用这个策略'), 'ready candidate exposes manual promotion');
  assert.equal(buttonWith(cards[0], '恢复到上一个已验证版本'), undefined);
  const exhausted = textOf(cards[1]);
  assert.match(exhausted, /曝光次数已达上限/);
  assert.match(exhausted, /evolution\.max_holdout_uses/);
  assert.doesNotMatch(exhausted, /Validation or holdout exposure limit reached/);
});

test('fresh holdout availability comes from individual cases in both languages', () => {
  const page=browser();
  const i18n=fs.readFileSync(path.join(__dirname,'../adaptive_rsi/web/i18n.js'),'utf8');
  vm.runInContext(i18n.slice(0,i18n.indexOf('const staticText =')),page.context);
  vm.runInContext(`language='zh-CN';projectId='a';view='evolution';loadedStateSections.analyticsProject='a';
    state={...initialState,config:{evolution:{max_holdout_uses:3}},projects:[],
      cases:[{project:'a',split:'holdout',count:3,uses:3,fresh:0}]};renderEvolution()`,page.context);
  const holdout=()=>textOf(page.node('suite-summary').children[2]);
  assert.match(holdout(),/可用新鲜样本 · 0/);
  assert.match(holdout(),/已用 3\/9/);
  vm.runInContext("language='en';renderEvolution()",page.context);
  assert.match(holdout(),/Fresh cases available · 0/);
  vm.runInContext("state.cases[0].fresh=2;renderEvolution()",page.context);
  assert.match(holdout(),/Fresh cases available · 2/);
  vm.runInContext("delete state.cases[0].fresh;renderEvolution()",page.context);
  assert.match(holdout(),/Fresh cases available · Unknown/i);
});

test('experiment evidence drawer renders the promotion review diff and limitations', async () => {
  const page = browser();
  page.context.fetch = async url => {
    assert.match(String(url), /\/api\/candidate\?id=ready-1&project=a$/);
    return response({comparison: {cohorts: []},
      evidence: {preregistered_plan: {data: {}},
        promotion_review: {baseline: [{id: 'base-1', kind: 'strategy', content: {guidance: 'Old guidance', triggers: []}}],
          proposal: {kind: 'strategy', guidance: 'New guidance', triggers: []},
          changed_kind: 'strategy', plan_hash: 'h', covered_samples: [],
          limitations: ['Only sampled task families, sources and size strata are covered']},
        dataset: {version: 1}}});
  };
  vm.runInContext(`language='zh-CN';view='evolution';projectId='a';loadedStateSections.analyticsProject='a';loadedStateSections.analyticsAt=Date.now();loadedStateSections.candidatesProject='a';loadedStateSections.candidatesAt=Date.now();state={...initialState,selected_project:'a',cases:[{project:'a',split:'development',count:4,uses:0}],candidates:[{id:'ready-1',project:'a',kind:'strategy',status:'ready',content:{guidance:'Guide'},reason:'Paired quality improved without observed regressions; usage recorded separately',independent_cases:3,trial_count:12,created:100}]};renderEvolution()`, page.context);
  const detail = page.node('candidates').children[0].children.find(node => node.tagName === 'DETAILS');
  detail.open = true; detail.handlers.toggle();
  await page.context.lastAction;
  await waitFor(() => detailsWith(detail, '晋升评审：策略差异与适用边界'));
  const diff = detailsWith(detail, '晋升评审：策略差异与适用边界');
  assert.ok(diff, 'promotion review diff block is present');
  const text = textOf(diff);
  assert.match(text, /基线 · 执行策略/);
  assert.match(text, /Old guidance/);
  assert.match(text, /提案 · 执行策略/);
  assert.match(text, /New guidance/);
  assert.match(text, /适用边界与未覆盖场景/);
  assert.match(text, /Only sampled task families, sources and size strata are covered/);
});

test('promotion review without baseline or limitations states the boundary instead of failing', async () => {
  const page = browser();
  page.context.fetch = async url => response({comparison: {cohorts: []},
    evidence: {promotion_review: {baseline: [], proposal: {kind: 'meta_strategy', guidance: '  '}}}});
  vm.runInContext(`language='zh-CN';view='evolution';projectId='a';loadedStateSections.analyticsProject='a';loadedStateSections.analyticsAt=Date.now();loadedStateSections.candidatesProject='a';loadedStateSections.candidatesAt=Date.now();state={...initialState,selected_project:'a',cases:[{project:'a',split:'development',count:4,uses:0}],candidates:[{id:'first-1',project:'a',kind:'meta_strategy',status:'evaluating',content:{guidance:'Guide'},reason:'',independent_cases:0,trial_count:0,created:100}]};renderEvolution()`, page.context);
  const detail = page.node('candidates').children[0].children.find(node => node.tagName === 'DETAILS');
  detail.open = true; detail.handlers.toggle();
  await page.context.lastAction;
  await waitFor(() => detailsWith(detail, '晋升评审：策略差异与适用边界'));
  const diff = detailsWith(detail, '晋升评审：策略差异与适用边界');
  assert.ok(diff, 'promotion review block renders even for a first proposal');
  const text = textOf(diff);
  assert.match(text, /当前没有已启用的基线策略；这次提案将首次建立该类型的策略。/);
  assert.match(text, /提案 · 规划方法/);
  assert.match(text, /无说明/);
  assert.doesNotMatch(text, /适用边界与未覆盖场景/);
});

test('rollback forces candidates and analytics refresh despite the TTL', async () => {
  const page = browser(), requests = [];
  page.context.fetch = async (url, options = {}) => {
    if (url === '/api/rollback') return response({saved: true});
    const sections = new URLSearchParams(url.split('?')[1]).get('sections');
    requests.push(sections);
    return response({...snapshot('next'), selected_project: 'a', sections: sections.split(','),
      candidates: [{id: 'c1', project: 'a', kind: 'strategy', status: 'rolled_back',
        content: {guidance: 'g'}, reason: 'Repeated paired improvement on both splits without observed regressions',
        independent_cases: 1, trial_count: 2, created: 100}],
      cases: [{project: 'a', split: 'development', count: 5, uses: 0}], quality: [], usage: [], model_usage: []});
  };
  vm.runInContext(`language='zh-CN';view='evolution';projectId='a';loadedStateSections.analyticsProject='a';loadedStateSections.analyticsAt=Date.now();loadedStateSections.candidatesProject='a';loadedStateSections.candidatesAt=Date.now();state={...initialState,selected_project:'a',cases:[{project:'a',split:'development',count:4,uses:0}],candidates:[{id:'c1',project:'a',kind:'strategy',status:'stable',content:{guidance:'g'},reason:'Repeated paired improvement on both splits without observed regressions',trial_count:2,created:100}]};renderEvolution()`, page.context);
  const card = page.node('candidates').children[0];
  buttonWith(card, '恢复到上一个已验证版本').handlers.click();
  await page.context.lastAction;
  assert.deepEqual(requests, ['core,candidates,analytics']);
  assert.equal(vm.runInContext('state.cases[0].count', page.context), 5);
  vm.runInContext('renderEvolution()', page.context);
  assert.match(textOf(page.node('candidates').children[0]), /已恢复旧版本/);
});

test('importing an evaluation case forces the suite counts to refresh immediately', async () => {
  const page = browser(), requests = [], posts = [];
  page.node('case-form').reset = () => {};
  page.node('case-json').value = JSON.stringify({family: 'f', split: 'holdout'});
  page.context.fetch = async (url, options = {}) => {
    if (url === '/api/cases') { posts.push(JSON.parse(options.body)); return response({id: 'new-case'}); }
    const sections = new URLSearchParams(url.split('?')[1]).get('sections');
    requests.push(sections);
    return response({...snapshot('next'), selected_project: 'a', sections: sections.split(','),
      candidates: [], cases: [{project: 'a', split: 'development', count: 4, uses: 0},
        {project: 'a', split: 'holdout', count: 4, uses: 9}], quality: [], usage: [], model_usage: []});
  };
  vm.runInContext(`language='zh-CN';view='evolution';projectId='a';loadedStateSections.analyticsProject='a';loadedStateSections.analyticsAt=Date.now();loadedStateSections.candidatesProject='a';loadedStateSections.candidatesAt=Date.now();state={...initialState,selected_project:'a',cases:[{project:'a',split:'development',count:4,uses:0},{project:'a',split:'holdout',count:3,uses:9}],candidates:[]};renderEvolution()`, page.context);
  await page.submit('case-form');
  assert.deepEqual(requests, ['core,candidates,analytics']);
  assert.equal(vm.runInContext('state.cases.find(c=>c.split==="holdout").count', page.context), 4);
  vm.runInContext('renderEvolution()', page.context);
  assert.match(textOf(page.node('suite-summary').children[2]), /4 最终评估集/);
});

for(const staleFails of [false,true]){
test(`an outdated readiness ${staleFails?'failure':'success'} cannot erase the newer result`,async()=>{
  const page=browser(),pending=[];
  page.context.renderReadiness=()=>{};
  page.context.fetch=()=>new Promise(resolve=>pending.push(resolve));
  const older=page.context.checkReadiness(),newer=page.context.checkReadiness(true);
  pending[1](response({ready:true,items:[]}));await newer;
  pending[0](response(staleFails?{error:'outdated readiness error'}:{ready:false,items:[]},staleFails?500:200));await older;
  assert.equal(vm.runInContext('readinessCache.get("a").ready',page.context),true);
  assert.notEqual(page.node('readiness-summary').textContent,'outdated readiness error');
});
}

test('a late readiness error in another project leaves the current check pending',async()=>{
  const page=browser(),pending=[];
  page.context.renderReadiness=()=>{};
  page.context.fetch=()=>new Promise(resolve=>pending.push(resolve));
  const older=page.context.checkReadiness();
  vm.runInContext('projectId="b"',page.context);
  const current=page.context.checkReadiness();
  pending[0](response({error:'outdated project error'},500));await older;
  assert.equal(vm.runInContext('readinessCache.has("a")',page.context),false);
  assert.equal(vm.runInContext('readinessCache.get("b").loading',page.context),true);
  pending[1](response({ready:true,items:[]}));await current;
  assert.equal(vm.runInContext('readinessCache.get("b").ready',page.context),true);
});

test('expired authentication is actionable and never retries a mutation', async () => {
  const page=browser();let calls=0;
  page.context.fetch=async()=>{calls++;return response({error:'internal auth message'},401);};
  await assert.rejects(vm.runInContext('api("goal",{project:"a",text:"keep me"})',page.context),error=>error.code==='session_required'&&error.message.includes('输入已保留'));
  assert.equal(calls,1);
});

test('temporary auth polling failures preserve authorization; explicit expiry stops polling', async () => {
  const visibleText=node=>[node.textContent||'',...(node.children||[]).map(visibleText)].join(' ');
  async function authPage(sessionReply){
    const page=browser();let sessionCalls=0;
    page.context.safe=page.context.originalSafe;
    page.context.fetch=async url=>{
      if(url.endsWith('/api/auth/status'))return response({sessions:[{backend:'codex',provider:null,id:'session-1',state:'awaiting_authorization'}],codex:{available:true,state:'signed_out'}});
      if(url.includes('/api/auth/session?id=session-1')){
        sessionCalls++;
        return sessionCalls===1?response({id:'session-1',backend:'codex',state:'awaiting_authorization',method:'auto'}):sessionReply;
      }
      return response({});
    };
    vm.runInContext(authSource,page.context);
    page.context.window.RSIAuth.show('openai',()=>Promise.resolve());
    await new Promise(setImmediate);await new Promise(setImmediate);
    return {page,sessionCalls:()=>sessionCalls,visibleText};
  }
  const temporary=await authPage(response({error:'gateway unavailable'},503));
  temporary.page.fireTimer(1500);await new Promise(setImmediate);await new Promise(setImmediate);
  const temporaryText=temporary.visibleText(temporary.page.node('mc-auth'));
  assert.match(temporaryText,/授权状态已保留/);
  assert.doesNotMatch(temporaryText,/登录失败/);
  assert.equal(temporary.sessionCalls(),2);

  const terminal=await authPage(response({error_code:'unknown_session',error:'Session no longer exists'},404));
  terminal.page.fireTimer(1500);await new Promise(setImmediate);await new Promise(setImmediate);
  const terminalText=terminal.visibleText(terminal.page.node('mc-auth'));
  assert.match(terminalText,/登录已中断/);
  assert.equal(terminal.page.timers.filter(timer=>timer.active&&timer.delay===1500).length,0);
});

test('provider metadata refreshes after saving a key and after signing out', async () => {
  const page=browser();let providerCalls=0,connected=false;
  page.context.safe=page.context.originalSafe;
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status'))return response({sessions:[],opencode:{available:true,authenticated_providers:connected?['open-go']:[]}});
    if(url.includes('/api/auth/providers?backend=opencode')){
      providerCalls++;
      return response({providers:[{id:'open-go',name:'OpenCode Go',connected,connection_count:connected?2:0,methods:[{index:0,type:'api',supported:true,label:'API Key'}]}]});
    }
    if(url.endsWith('/api/auth/key')){connected=true;return response({});}
    if(url.endsWith('/api/auth/logout')){connected=false;return response({});}
    return response({});
  };
  vm.runInContext(authSource,page.context);
  page.context.window.RSIAuth.show('opencode',()=>Promise.resolve());
  await waitFor(()=>providerCalls===1);
  const currentSelect=()=>descendants(page.node('mc-auth')).find(node=>node.tagName==='SELECT');
  const options=()=>currentSelect().children.map(option=>option.textContent||'');
  await waitFor(()=>options().length>1);
  assert.doesNotMatch(options().join(' '),/已连接/);
  currentSelect().value='open-go';currentSelect().handlers.change();
  const key=descendants(page.node('mc-auth')).find(node=>node.dataset?.authField==='key:open-go');
  key.value='secret-key';
  descendants(page.node('mc-auth')).find(node=>node.tagName==='FORM').handlers.submit({preventDefault(){}});
  await waitFor(()=>/已连接/.test(options().join(' ')));
  assert.equal(providerCalls,2,'saving a key must refresh the provider list without a page reload');
  descendants(page.node('mc-auth')).find(node=>node.textContent==='退出账号').handlers.click();
  await waitFor(()=>!/已连接/.test(options().join(' ')));
  assert.equal(providerCalls,3,'signing out must drop the stale connection count');
});


test('late logout provider response cannot overwrite later successful login',async()=>{
  const page=browser();let providerCalls=0,connected=true,releaseLogout;
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status'))return response({sessions:[],opencode:{available:true,authenticated_providers:connected?['open-go']:[]}});
    if(url.includes('/api/auth/providers?backend=opencode')){
      providerCalls++;const captured=connected;
      if(providerCalls===2)await new Promise(resolve=>{releaseLogout=resolve;});
      return response({providers:[{id:'open-go',name:'OpenCode Go',connected:captured,methods:[{index:0,type:'api',supported:true,label:'API Key'}]}]});
    }
    if(url.endsWith('/api/auth/key')){connected=true;return response({});}
    if(url.endsWith('/api/auth/logout')){connected=false;return response({});}
    return response({});
  };
  vm.runInContext(authSource,page.context);
  page.context.window.RSIAuth.show('opencode',()=>Promise.resolve());
  const nodes=()=>descendants(page.node('mc-auth'));
  const options=()=>nodes().find(n=>n.tagName==='SELECT')?.children.map(n=>n.textContent||'').join(' ')||'';
  await waitFor(()=>providerCalls===1&&nodes().some(n=>n.textContent==='退出账号'));
  nodes().find(n=>n.textContent==='退出账号').handlers.click();const loggingOut=page.context.lastAction;
  await waitFor(()=>providerCalls===2&&typeof releaseLogout==='function');
  const input=nodes().find(n=>n.dataset?.authField==='key:open-go');assert.ok(input);input.value='dummy';
  nodes().find(n=>n.tagName==='FORM').handlers.submit({preventDefault(){}});await page.context.lastAction;
  assert.equal(providerCalls,3);assert.match(options(),/已连接/);
  releaseLogout();await loggingOut;await new Promise(setImmediate);await new Promise(setImmediate);
  assert.match(options(),/已连接/,'older logout response must not overwrite newer login metadata');
});


for(const invalid of [{providers:{}},{},null,{providers:[null]},{providers:[{id:'open-go',name:'OpenCode Go',methods:{}}]},{providers:[{id:'open-go',name:'OpenCode Go',methods:[{}]}]},{providers:[{id:'open-go',name:'OpenCode Go',methods:[{index:0,type:'oauth',label:'test',prompts:[{}]}]}]}])test(`invalid provider refresh preserves cached list: ${JSON.stringify(invalid)}`,async()=>{
  const page=browser();let calls=0,connected=false;
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status'))return response({sessions:[],opencode:{available:true,authenticated_providers:connected?['open-go']:[]}});
    if(url.includes('/api/auth/providers?backend=opencode')){calls++;return response(calls===1?{providers:[{id:'open-go',name:'OpenCode Go',methods:[{index:0,type:'api',supported:true,label:'API Key'}]}]}:invalid);}
    if(url.endsWith('/api/auth/key')){connected=true;return response({});}return response({});
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('opencode',()=>Promise.resolve());
  const nodes=()=>descendants(page.node('mc-auth'));await waitFor(()=>calls===1&&nodes().some(n=>n.tagName==='SELECT'&&n.children.length>1));
  const select=nodes().find(n=>n.tagName==='SELECT');select.value='open-go';select.handlers.change();
  const input=nodes().find(n=>n.dataset?.authField==='key:open-go');input.value='dummy';
  nodes().find(n=>n.tagName==='FORM').handlers.submit({preventDefault(){}});await page.context.lastAction;
  await waitFor(()=>calls===2);await new Promise(setImmediate);
  assert.doesNotThrow(()=>page.context.window.RSIAuth.translate());
  assert.ok(nodes().some(n=>n.tagName==='SELECT'&&n.children.some(o=>o.value==='open-go')),'cached provider remains usable');
  assert.ok(nodes().some(n=>n.dataset?.authField==='key:open-go'),'cached authentication method remains usable');
});

test('stalled provider refresh cannot delay catalog after key save',async()=>{
  const page=browser();let calls=0,connected=false,release,catalog=0;
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status'))return response({sessions:[],opencode:{available:true,authenticated_providers:connected?['open-go']:[]}});
    if(url.includes('/api/auth/providers?backend=opencode')){calls++;if(calls===2)await new Promise(resolve=>{release=resolve;});return response({providers:[{id:'open-go',name:'OpenCode Go',connected,methods:[{index:0,type:'api',supported:true,label:'API Key'}]}]});}
    if(url.endsWith('/api/auth/key')){connected=true;return response({});}return response({});
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('opencode',()=>{catalog++;return Promise.resolve();});
  const nodes=()=>descendants(page.node('mc-auth'));await waitFor(()=>calls===1&&nodes().some(n=>n.tagName==='SELECT'&&n.children.length>1));
  const select=nodes().find(n=>n.tagName==='SELECT');select.value='open-go';select.handlers.change();const input=nodes().find(n=>n.dataset?.authField==='key:open-go');input.value='dummy';
  nodes().find(n=>n.tagName==='FORM').handlers.submit({preventDefault(){}});const saving=page.context.lastAction;await waitFor(()=>calls===2&&typeof release==='function');
  await new Promise(setImmediate);try{assert.equal(catalog,1,'catalog refresh starts without waiting for provider metadata');}finally{release();await saving;}
});


test('OAuth completion refreshes while the initial provider request is still pending',async()=>{
  const page=browser(),session={id:'opencode-A',backend:'opencode',provider:'open-go',state:'awaiting_authorization',method:'auto'};
  let providerCalls=0,sessionCalls=0,connected=false,releaseInitial,catalog=0;
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status'))return response({sessions:connected?[]:[session],opencode:{available:true,authenticated_providers:connected?['open-go']:[]}});
    if(url.includes('/api/auth/session?id=')){sessionCalls++;if(sessionCalls===1)return response(session);connected=true;return response({...session,state:'completed'});}
    if(url.includes('/api/auth/providers?backend=opencode')){providerCalls++;const captured=connected;if(providerCalls===1)await new Promise(resolve=>{releaseInitial=resolve;});return response({providers:[{id:'open-go',name:'OpenCode Go',connected:captured,methods:[]}]});}
    return response({});
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('opencode',()=>{catalog++;return Promise.resolve();});
  await waitFor(()=>providerCalls===1&&typeof releaseInitial==='function'&&page.timers.some(t=>t.active&&t.delay===1500));
  page.fireTimer(1500);for(let i=0;i<5;i++)await new Promise(setImmediate);
  try{assert.equal(providerCalls,2,'successful completion must request current metadata even before first fetch resolves');assert.equal(catalog,1);}
  finally{releaseInitial();for(let i=0;i<5;i++)await new Promise(setImmediate);}
  const options=descendants(page.node('mc-auth')).find(n=>n.tagName==='SELECT').children.map(n=>n.textContent).join(' ');
  assert.match(options,/已连接/,'late initial response cannot replace post-login metadata');
});


test('provider refresh clears a selected provider that disappears',async()=>{
  const page=browser();let calls=0,connected=false;
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status'))return response({sessions:[],opencode:{available:true,authenticated_providers:connected?['open-go']:[]}});
    if(url.includes('/api/auth/providers?backend=opencode')){calls++;return response({providers:calls===1?[{id:'open-go',name:'OpenCode Go',methods:[{index:0,type:'api',supported:true,label:'API Key'}]}]:[{id:'other',name:'Other',methods:[]}]});}
    if(url.endsWith('/api/auth/key')){connected=true;return response({});}return response({});
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('opencode',()=>Promise.resolve());
  const nodes=()=>descendants(page.node('mc-auth'));await waitFor(()=>calls===1&&nodes().some(n=>n.tagName==='SELECT'&&n.children.length>1));
  const select=nodes().find(n=>n.tagName==='SELECT');select.value='open-go';select.handlers.change();nodes().find(n=>n.dataset?.authField==='key:open-go').value='dummy';
  nodes().find(n=>n.tagName==='FORM').handlers.submit({preventDefault(){}});await waitFor(()=>calls===2);await new Promise(setImmediate);
  assert.equal(nodes().find(n=>n.tagName==='SELECT').value,'');
  assert.ok(!nodes().some(n=>n.textContent==='退出账号'),'must not expose logout for a hidden provider');
});

test('provider refresh console expiry is reported without blocking catalog',async()=>{
  const page=browser();let calls=0,connected=false,catalog=0;page.context.safe=page.context.originalSafe;
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status'))return response({sessions:[],opencode:{available:true,authenticated_providers:connected?['open-go']:[]}});
    if(url.includes('/api/auth/providers?backend=opencode')){calls++;return calls===1?response({providers:[{id:'open-go',name:'OpenCode Go',methods:[{index:0,type:'api',supported:true,label:'API Key'}]}]}):response({},401);}
    if(url.endsWith('/api/auth/key')){connected=true;return response({});}return response({});
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('opencode',()=>{catalog++;return Promise.resolve();});
  const nodes=()=>descendants(page.node('mc-auth'));await waitFor(()=>calls===1&&nodes().some(n=>n.tagName==='SELECT'&&n.children.length>1));
  const select=nodes().find(n=>n.tagName==='SELECT');select.value='open-go';select.handlers.change();nodes().find(n=>n.dataset?.authField==='key:open-go').value='dummy';
  nodes().find(n=>n.tagName==='FORM').handlers.submit({preventDefault(){}});await waitFor(()=>calls===2&&/登录已失效/.test(page.node('toast').textContent));
  assert.equal(catalog,1);assert.equal(page.node('toast').hidden,false);
});


test('stale provider expiry response cannot warn after a newer successful request',async()=>{
  const page=browser();let calls=0,connected=true,release;page.context.safe=page.context.originalSafe;
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status'))return response({sessions:[],opencode:{available:true,authenticated_providers:connected?['open-go']:[]}});
    if(url.includes('/api/auth/providers?backend=opencode')){calls++;if(calls===2){await new Promise(resolve=>{release=resolve;});return response({},401);}return response({providers:[{id:'open-go',name:'OpenCode Go',connected,methods:[{index:0,type:'api',supported:true,label:'API Key'}]}]});}
    if(url.endsWith('/api/auth/logout')){connected=false;return response({});}if(url.endsWith('/api/auth/key')){connected=true;return response({});}return response({});
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('opencode',()=>Promise.resolve());
  const nodes=()=>descendants(page.node('mc-auth'));await waitFor(()=>calls===1&&nodes().some(n=>n.textContent==='退出账号'));
  nodes().find(n=>n.textContent==='退出账号').handlers.click();await waitFor(()=>calls===2&&typeof release==='function');
  const input=nodes().find(n=>n.dataset?.authField==='key:open-go');assert.ok(input);input.value='dummy';nodes().find(n=>n.tagName==='FORM').handlers.submit({preventDefault(){}});
  await waitFor(()=>calls===3&&nodes().some(n=>n.textContent==='退出账号'));await new Promise(setImmediate);
  release();await new Promise(setImmediate);await new Promise(setImmediate);
  assert.doesNotMatch(page.node('toast').textContent,/登录已失效/,'obsolete expiry must not warn after successful newer refresh');
});

test('manual provider retry is possible while an obsolete initial request is pending',async()=>{
  const page=browser(),session={id:'opencode-A',backend:'opencode',provider:'open-go',state:'awaiting_authorization',method:'auto'};
  let calls=0,sessionCalls=0,connected=false,release;
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status'))return response({sessions:connected?[]:[session],opencode:{available:true,authenticated_providers:connected?['open-go']:[]}});
    if(url.includes('/api/auth/session?id=')){sessionCalls++;if(sessionCalls===1)return response(session);connected=true;return response({...session,state:'completed'});}
    if(url.includes('/api/auth/providers?backend=opencode')){calls++;if(calls===1)await new Promise(resolve=>{release=resolve;});if(calls===2)return response({},503);return response({providers:[{id:'open-go',name:'OpenCode Go',connected,methods:[]}]});}
    return response({});
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('opencode',()=>Promise.resolve());
  const nodes=()=>descendants(page.node('mc-auth'));await waitFor(()=>calls===1&&typeof release==='function'&&page.timers.some(t=>t.active&&t.delay===1500));
  page.fireTimer(1500);await waitFor(()=>calls===2);await new Promise(setImmediate);await new Promise(setImmediate);
  const retry=nodes().find(n=>n.textContent==='读取可连接的供应商');assert.ok(retry);retry.handlers.click();
  for(let i=0;i<5;i++)await new Promise(setImmediate);
  try{assert.equal(calls,3,'user can retry without waiting for a superseded provider request');}
  finally{release();for(let i=0;i<3;i++)await new Promise(setImmediate);}
  assert.ok(nodes().some(n=>n.tagName==='SELECT'&&n.children.some(o=>o.value==='open-go')));
});


test('provider disappearance keeps an active OAuth session visible and cancellable',async()=>{
  const page=browser(),session={id:'opencode-A',backend:'opencode',provider:'open-go',state:'awaiting_authorization',method:'auto'};
  let calls=0,codexConnected=true;
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status'))return response({sessions:[session],codex:{available:true,state:codexConnected?'authenticated':'signed_out'},opencode:{available:true,authenticated_providers:[]}});
    if(url.includes('/api/auth/session?id='))return response(session);
    if(url.includes('/api/auth/providers?backend=opencode')){calls++;return response({providers:calls===1?[{id:'open-go',name:'OpenCode Go',methods:[]}]:[{id:'other',name:'Other',methods:[]}]});}
    if(url.endsWith('/api/auth/logout')){codexConnected=false;return response({});}
    if(url.endsWith('/api/auth/cancel'))return response({...session,state:'cancelled'});return response({});
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('opencode',()=>Promise.resolve());
  const nodes=()=>descendants(page.node('mc-auth'));await waitFor(()=>calls===1&&nodes().some(n=>n.textContent==='取消登录'));
  page.context.window.RSIAuth.show('openai',()=>Promise.resolve());await waitFor(()=>nodes().some(n=>n.textContent==='退出账号'));
  nodes().find(n=>n.textContent==='退出账号').handlers.click();await waitFor(()=>calls===2);await new Promise(setImmediate);
  page.context.window.RSIAuth.show('opencode',()=>Promise.resolve());await new Promise(setImmediate);
  assert.ok(nodes().some(n=>n.tagName==='SELECT'&&n.value==='open-go'),'active session provider remains visibly selected');
  const cancel=nodes().find(n=>n.textContent==='取消登录');assert.ok(cancel,'active session can still be canceled');cancel.handlers.click();await page.context.lastAction;
  assert.ok(!nodes().some(n=>n.textContent==='取消登录'));
});


test('all missing provider sessions remain selectable and cancellable',async()=>{
  const page=browser(),a={id:'session-A',backend:'opencode',provider:'alpha',state:'awaiting_authorization',method:'auto'},b={id:'session-B',backend:'opencode',provider:'beta',state:'awaiting_authorization',method:'auto'};
  let calls=0,codexConnected=true,cancelled='';
  page.context.fetch=async(url,options={})=>{
    if(url.endsWith('/api/auth/status'))return response({sessions:[codexConnected?a:b],codex:{available:true,state:codexConnected?'authenticated':'signed_out'},opencode:{available:true,authenticated_providers:[]}});
    if(url.includes('/api/auth/session?id='))return response(url.includes('session-A')?a:b);
    if(url.includes('/api/auth/providers?backend=opencode')){calls++;return response({providers:calls===1?[{id:'alpha',name:'Alpha',methods:[]},{id:'beta',name:'Beta',methods:[]}]:[]});}
    if(url.endsWith('/api/auth/logout')){codexConnected=false;return response({});}
    if(url.endsWith('/api/auth/cancel')){cancelled=JSON.parse(options.body).id;return response({...b,state:'cancelled'});}return response({});
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('opencode',()=>Promise.resolve());
  const nodes=()=>descendants(page.node('mc-auth'));await waitFor(()=>calls===1&&nodes().some(n=>n.textContent==='取消登录'));
  page.context.window.RSIAuth.show('openai',()=>Promise.resolve());await waitFor(()=>nodes().some(n=>n.textContent==='退出账号'));
  nodes().find(n=>n.textContent==='退出账号').handlers.click();await waitFor(()=>calls===2);await new Promise(setImmediate);
  page.context.window.RSIAuth.show('opencode',()=>Promise.resolve());await new Promise(setImmediate);
  const select=nodes().find(n=>n.tagName==='SELECT'),option=select.children.find(n=>n.value==='beta');
  assert.ok(option&&!option.disabled,'other missing active session has a selectable option');select.value='beta';select.handlers.change();
  const cancel=nodes().find(n=>n.textContent==='取消登录');assert.ok(cancel);cancel.handlers.click();await page.context.lastAction;assert.equal(cancelled,'session-B');
});

test('non JSON errors give recovery instructions rather than a parser exception', async () => {
  const page=browser();
  page.context.fetch=async()=>({ok:false,status:502,json:async()=>{throw new SyntaxError('HTML error page');}});
  await assert.rejects(vm.runInContext('api("state")',page.context),error=>error.status===502&&/无法识别的结果/.test(error.message));
});

test('one form cannot submit twice while its first write is pending', async () => {
  const page=browser();let release,calls=0;
  page.context.fetch=async url=>{
    if(url.split('?')[0].endsWith('/state'))return response(snapshot());
    calls++;return new Promise(resolve=>release=()=>resolve(response({added:true})));
  };
  vm.runInContext('safe=fn=>{lastAction=originalSafe(fn,$("goal-form"));return lastAction;}',page.context);
  page.node('goal-text').value='one goal';
  const first=page.submit('goal-form');await page.submit('goal-form');
  await waitFor(()=>calls===1);assert.equal(calls,1);release();await first;
  page.node('goal-text').value='next goal';
  const next=page.submit('goal-form');await waitFor(()=>calls===2);assert.equal(calls,2);release();await next;
});

test('form errors stay next to preserved input and clear on retry', async () => {
  const page=browser();
  page.node('goal-text').value='preserve input';
  await vm.runInContext('originalSafe(async()=>{throw new SyntaxError("bad JSON");},$("goal-form"))',page.context);
  const feedback=page.node('goal-form').children[0];
  assert.equal(feedback.role,'alert');assert.match(feedback.textContent,/JSON 格式有误/);
  assert.equal(page.node('goal-text').value,'preserve input');
  assert.equal(page.node('toast').hidden,false);
  await vm.runInContext('originalSafe(async()=>{},$("goal-form"))',page.context);
  assert.equal(feedback.hidden,true);
});

test('toolchain results from the previous project cannot appear in current settings', async () => {
  const page=browser();let finishA,finishB;
  page.context.fetch=url=>new Promise(resolve=>{if(url.endsWith('project=a'))finishA=resolve;else finishB=resolve;});
  const first=vm.runInContext('renderCapabilities()',page.context);
  const second=vm.runInContext('projectId="b";renderCapabilities()',page.context);
  finishB(response({modules:[{language:'B language',manifest:'b.json',status:'executable'}]}));await second;
  finishA(response({modules:[{language:'A language',manifest:'a.json',status:'executable'}]}));await first;
  const rows=page.node('capabilities').children;
  assert.equal(rows.length,1);assert.equal(rows[0].children[0].textContent,'B language');
});

test('unchanged polling retains DOM state, but project or language changes invalidate it', () => {
  const page=browser();
  page.context.language='zh-CN';
  assert.equal(vm.runInContext('changedList($("activity"),[{id:1}])',page.context),true);
  assert.equal(vm.runInContext('changedList($("activity"),[{id:1}])',page.context),false);
  assert.equal(vm.runInContext('projectId="b";changedList($("activity"),[{id:1}])',page.context),true);
  assert.equal(vm.runInContext('language="en";changedList($("activity"),[{id:1}])',page.context),true);
});

test('project settings are the initial default without overriding an explicit global choice', async () => {
  const page=browser();page.context.fetch=async()=>response(snapshot());
  page.node('config-scope').value='global';vm.runInContext('scopeInitialized=false',page.context);
  await vm.runInContext('refresh()',page.context);
  assert.equal(page.node('config-scope').value,'project');
  page.node('config-scope').value='global';vm.runInContext('scopeChosen=true',page.context);
  await vm.runInContext('refresh()',page.context);
  assert.equal(page.node('config-scope').value,'global');
});

test('an import form remains unchanged when polling auto-selects a newly imported project', () => {
  const page=browser();
  vm.runInContext('projectId="";importInputUnchanged=unchangedForm($("project-form"),{projectSensitive:false});projectId="new-project";',page.context);
  assert.equal(vm.runInContext('importInputUnchanged()',page.context),true);
  page.input('project-urls','project-form');
  assert.equal(vm.runInContext('importInputUnchanged()',page.context),false);
});

async function desktopProjectFolder(kind='local') {
  const page=browser(new Map(),({document})=>{
    const close=document.getElementById('project-close');
    close.closest=()=>document.getElementById('project-dialog');
    document.querySelectorAll=selector=>selector==='.close-dialog'?[close]:[];
  });
  const {node,document,context,listeners}=page;
  const choices=[],posts=[],closeEvents=[];
  let reloads=0;
  const dialog=node('project-dialog'),form=node('project-form'),field=node('project-path'),source=node('project-source');
  source.form=field.form=form;
  source.dispatchEvent=event=>{listeners.get(event.type)({target:source});source.handlers[event.type]({target:source});};
  context.Event=Event;
  dialog.tagName='DIALOG';
  dialog.querySelector=selector=>selector==='form'?form:null;
  dialog.close=()=>{dialog.open=false;closeEvents.push(()=>listeners.get('close')({target:dialog}));};
  form.reset=()=>{listeners.get('reset')({target:form});source.value='github';field.value='';};
  const close=node('project-close');
  node('project-enabled').checked=false;
  document.querySelector=()=>node('project-tools');
  document.body=node('body');
  node('toast').hidden=true;
  context.safe=(fn,owner)=>{context.lastAction=context.originalSafe(fn,owner);return context.lastAction;};
  context.refresh=async()=>{};
  context.fetch=async(url,options)=>{posts.push([url,JSON.parse(options.body)]);return response({id:'added'});};
  context.history={replaceState(){}};
  context.location={reload(){reloads++;}};
  context.window.fetch=async()=>{};
  context.window.__TAURI_INTERNALS__={invoke:async(command)=>{
    if(command==='runtime_info')return {kind,connected:true,scope:kind,connection_generation:1};
    if(command==='choose_folder')return new Promise((resolve,reject)=>choices.push({resolve,reject}));
    if(command==='validate_connection_target')return true;
    if(command==='connect')return {scope:'remote',connection_generation:2};
    assert.fail('Unexpected native command: '+command);
  }};
  vm.runInContext(fs.readFileSync(path.join(__dirname,'../adaptive_rsi/web/desktop.js'),'utf8'),context);
  await listeners.get('DOMContentLoaded')();
  const folder=node('local-project-fields').children.find(button=>button.textContent==='选择文件夹');
  const select=value=>{source.value=value;source.dispatchEvent(new Event('change'));};
  node('add-project').handlers.click();select('local');
  return {
    ...page,dialog,field,choices,posts,select,pick:()=>folder.onclick(),
    close:()=>close.handlers.click(),reopen:()=>node('onboard-add').handlers.click(),
    flushClose:()=>closeEvents.shift()(),
    edit(value){field.value=value;page.input('project-path','project-form');},
    async switchRuntime(){
      node('project-tools').children[0].onclick();
      const connection=document.body.children[0].children[0];
      connection.children.find(child=>child.type==='password').value='https://rsi.example.test/?token=fixture';
      connection.onsubmit({preventDefault(){}});
      await new Promise(setImmediate);
      assert.equal(reloads,1);
    }
  };
}

for(const [name,move] of [
  ['reopened dialog before its queued close event',page=>{page.close();page.reopen();}],
  ['source toggled away and back',page=>{page.select('github');page.select('local');}],
  ['manually edited path',page=>page.edit('/manual')],
  ['manual edit back to the original text',page=>{page.edit('/manual');page.edit('/original');}],
  ['switched runtime',page=>page.switchRuntime()],
]){
  for(const outcome of ['path','error']){
    test(`desktop project folder ignores stale ${outcome}: ${name}`,async()=>{
      const page=await desktopProjectFolder();
      page.edit('/original');
      const picking=page.pick();
      assert.equal(page.choices.length,1);
      await move(page);
      const expected=page.field.value;
      if(outcome==='path')page.choices[0].resolve('/late');
      else page.choices[0].reject('Folder selection interrupted');
      await picking;
      assert.equal(page.field.value,expected);
      assert.equal(page.node('toast').hidden,true);
    });
  }
}

test('desktop project folder coalesces repeated clicks and permits reselection after cancellation',async()=>{
  const page=await desktopProjectFolder();
  page.edit('/manual');
  const first=page.pick(),duplicate=page.pick();
  const calls=page.choices.length;
  for(const choice of page.choices)choice.resolve(null);
  await Promise.all([first,duplicate]);
  assert.equal(calls,1);
  assert.equal(page.field.value,'/manual');
  assert.equal(page.node('toast').hidden,true);
  const second=page.pick();page.choices.at(-1).resolve('/chosen');await second;
  assert.equal(page.field.value,'/chosen');
});

test('desktop project folder preserves selection and ordinary project submission',async()=>{
  const page=await desktopProjectFolder();
  const first=page.pick();page.choices.at(-1).resolve('/chosen');await first;
  assert.equal(page.field.value,'/chosen');
  page.close();page.reopen();
  const second=page.pick();page.flushClose();page.choices.at(-1).resolve('/new-choice');await second;
  assert.equal(page.field.value,'/new-choice');
  await page.submit('project-form');
  assert.deepEqual(page.posts,[['/api/projects',{path:'/new-choice',name:null,enabled:false}]]);
  assert.equal(page.dialog.open,false);
  assert.equal(page.field.value,'');
  assert.equal(page.node('project-source').value,'github');
  assert.equal(page.node('toast').textContent,'项目已接入');
});

test('desktop project folder on remote runtime keeps manual paths and skips the native chooser',async()=>{
  const page=await desktopProjectFolder('remote');
  page.edit('/srv/projects/example');await page.pick();
  assert.equal(page.choices.length,0);
  assert.equal(page.node('toast').textContent,'远端项目请填写服务器上的路径。');
  await page.submit('project-form');
  assert.deepEqual(page.posts,[['/api/projects',{path:'/srv/projects/example',name:null,enabled:false}]]);
  assert.equal(page.dialog.open,false);
});

test('goal drafts stay with their project and submit only to that project', async () => {
  const page=browser(),posts=[];
  page.context.refresh=()=>Promise.resolve();
  page.context.fetch=async(url,options)=>{posts.push(JSON.parse(options.body));return response({id:'task'});};
  page.node('goal-text').value='Only project A: update the guide';page.input('goal-text','goal-form');
  page.node('project-select').value='b';page.node('project-select').handlers.change({target:page.node('project-select')});
  assert.equal(page.node('goal-text').value,'');
  page.node('goal-text').value='Only project B: fix a typo';page.input('goal-text','goal-form');
  page.node('project-select').value='a';page.node('project-select').handlers.change({target:page.node('project-select')});
  assert.equal(page.node('goal-text').value,'Only project A: update the guide');
  await page.submit('goal-form');
  assert.deepEqual(posts[0],{project:'a',text:'Only project A: update the guide',request_id:posts[0].request_id});
  assert.match(posts[0].request_id,/^[0-9a-f-]{36}$/);
  assert.equal(page.node('goal-text').value,'');
  assert.equal(vm.runInContext('window.RSIDraftStore.get("goal","a")',page.context),null);
  page.node('project-select').value='b';page.node('project-select').handlers.change({target:page.node('project-select')});
  assert.equal(page.node('goal-text').value,'Only project B: fix a typo');
});

test('ambiguous goals retain separate IDs through failed edits, reload, and project switches', async () => {
  const posts = [], tasks = new Map(); let page = browser(), failure = 'after-commit';
  const connect = () => {
    page.context.refresh = async () => {};
    vm.runInContext('safe=(fn,form)=>{lastAction=originalSafe(fn,form);return lastAction;}', page.context);
    page.context.fetch = async (url, options) => {
      assert.equal(url, '/api/goal');
      const body = JSON.parse(options.body); posts.push(body);
      if (failure === 'before-commit') throw Error('offline');
      tasks.set(body.project + ':' + body.request_id, body.text);
      if (failure === 'after-commit') throw Error('lost acknowledgement');
      return response({id: body.request_id});
    };
  };
  const submit = async text => {page.node('goal-text').value = text; page.input('goal-text', 'goal-form'); await page.submit('goal-form');};
  const switchTo = project => {page.node('project-select').value = project; page.node('project-select').handlers.change();};
  connect();
  await submit('Goal A');
  failure = 'before-commit'; await submit('Goal B');
  const pending = JSON.parse(page.sessionData.get('rsi-submission:a'));
  page = browser(page.sessionData); connect();
  switchTo('b'); failure = ''; await submit('Goal A');
  assert.notEqual(posts[2].request_id, posts[0].request_id, 'the same text in another project has its own ID');
  assert.equal(page.sessionData.has('rsi-submission:b'), false);
  switchTo('a'); await submit('Goal A');
  assert.equal(posts[3].request_id, posts[0].request_id, 'A retry reuses its ID after failed B and reload');
  assert.equal(pending.entries.length, 2);
  assert.ok(pending.entries.every(entry => /^[a-f0-9]{64}$/.test(entry.digest)));
  assert.deepEqual(pending.entries.map(entry => entry.text), ['Goal A', 'Goal B'], 'pending text remains available for visible recovery');
  assert.equal([...tasks.keys()].filter(key => key.startsWith('a:')).length, 1, 'A is created exactly once');
  assert.deepEqual(JSON.parse(page.sessionData.get('rsi-submission:a')).entries.map(entry => entry.id), [posts[1].request_id], 'A success removes only A');
  await submit('Goal B');
  assert.equal(posts[4].request_id, posts[1].request_id);
  assert.equal(page.sessionData.has('rsi-submission:a'), false);
  await submit('Goal A');
  assert.notEqual(posts[5].request_id, posts[0].request_id, 'a new submission after acknowledgement gets a fresh ID');
});

test('legacy pending goals migrate without losing the old ID or recovery text', async () => {
  const session = new Map([['rsi-submission:a', JSON.stringify({text: 'Legacy goal', id: 'legacy-id'})]]);
  const page = browser(session), posts = [];
  page.context.refresh = async () => {};
  page.context.fetch = async (_url, options) => {posts.push(JSON.parse(options.body)); throw Error('offline');};
  page.node('goal-text').value = 'Another goal';
  await assert.rejects(page.submit('goal-form'));
  const saved = JSON.parse(session.get('rsi-submission:a'));
  assert.equal(saved.version, 2); assert.equal(saved.entries.length, 2);
  assert.equal(saved.entries[0].id, 'legacy-id');
  assert.deepEqual(saved.entries.map(entry => entry.text), ['Legacy goal', 'Another goal']);
  page.context.fetch = async (_url, options) => {posts.push(JSON.parse(options.body)); return response({id: 'task'});};
  page.node('goal-text').value = 'Legacy goal'; await page.submit('goal-form');
  assert.equal(posts[1].request_id, 'legacy-id');
  assert.deepEqual(JSON.parse(session.get('rsi-submission:a')).entries.map(entry => entry.id), [posts[0].request_id]);
});

test('32 offline goals remain visibly recoverable after draft replacement and reload, freeing capacity on success', async () => {
  let page = browser(); const posts = [];
  page.context.refresh = async () => {};
  page.context.fetch = async (_url, options) => {posts.push(JSON.parse(options.body)); throw Error('offline');};
  for (let index = 0; index < 32; index++) {
    page.node('goal-text').value = 'Pending ' + index;
    await assert.rejects(page.submit('goal-form'));
  }
  const saved = page.sessionData.get('rsi-submission:a');
  page.node('goal-text').value = 'Replacement draft'; page.input('goal-text', 'goal-form');
  page = browser(page.sessionData); page.context.restoreGoalDraft();
  assert.equal(page.node('goal-text').value, 'Replacement draft');
  await page.context.renderGoalRecovery();
  const panel = page.node('goal-form').children.find(node => node.dataset.goalRecovery !== undefined);
  const select = panel.children[1].children[0], restore = panel.children[2];
  assert.equal(select.children.length, 33, 'all 32 old texts are selectable without remembering them');
  assert.equal(select.children[1].textContent, 'Pending 0');
  page.context.refresh = async () => {};
  page.context.fetch = async (_url, options) => {posts.push(JSON.parse(options.body)); return response({id: 'task'});};
  await assert.rejects(page.submit('goal-form'), /待确认的目标提交过多/);
  assert.equal(posts.length, 32); assert.equal(page.sessionData.get('rsi-submission:a'), saved);
  select.value = select.children[1].value;
  restore.handlers.click(); await page.context.lastAction;
  assert.equal(posts.length, 32, 'restoring a goal requires an explicit submit to send it');
  assert.equal(page.node('goal-text').value, 'Pending 0');
  assert.equal(vm.runInContext('draftStore.get("goal","a")', page.context), 'Pending 0');
  await page.submit('goal-form');
  assert.equal(posts[32].request_id, posts[0].request_id, 'visible recovery uses the original ID at capacity');
  const remaining = JSON.parse(page.sessionData.get('rsi-submission:a')).entries;
  assert.deepEqual(remaining.map(entry => entry.id), posts.slice(1, 32).map(post => post.request_id), 'success removes only the recovered entry');
  page.node('goal-text').value = 'New goal'; await page.submit('goal-form');
  assert.equal(posts.length, 34, 'acknowledgement frees capacity for new content');
});

test('digest-only legacy records explain exact-text recovery and retain their IDs', async () => {
  const digest = require('node:crypto').createHash('sha256').update(JSON.stringify('Original legacy goal')).digest('hex');
  const session = new Map([['rsi-submission:a', JSON.stringify({version: 2, entries: [{digest, id: 'old-digest-id'}]})]]);
  const page = browser(session), posts = [];
  await page.context.renderGoalRecovery();
  const panel = page.node('goal-form').children.find(node => node.dataset.goalRecovery !== undefined);
  assert.ok(panel.children.some(node => node.textContent.includes('没有保留原文')));
  assert.equal(JSON.parse(session.get('rsi-submission:a')).entries[0].id, 'old-digest-id');
  page.context.refresh = async () => {};
  page.context.fetch = async (_url, options) => {posts.push(JSON.parse(options.body)); throw Error('offline');};
  page.node('goal-text').value = 'Original legacy goal';
  await assert.rejects(page.submit('goal-form'));
  assert.equal(posts[0].request_id, 'old-digest-id');
  assert.equal(JSON.parse(session.get('rsi-submission:a')).entries[0].text, 'Original legacy goal');
  const updated = page.node('goal-form').children.find(node => node.dataset.goalRecovery !== undefined);
  assert.equal(updated.children[1].children[0].children[1].textContent, 'Original legacy goal');
});

test('pending goal restoration stays with its project and invalidates stale recovery controls', async () => {
  const page = browser();
  page.context.refresh = async () => {};
  page.context.fetch = async () => {throw Error('offline');};
  page.node('goal-text').value = 'A pending'; await assert.rejects(page.submit('goal-form'));
  const panel = page.node('goal-form').children.find(node => node.dataset.goalRecovery !== undefined);
  const select = panel.children[1].children[0], restore = panel.children[2];
  select.value = select.children[1].value;
  vm.runInContext('projectId="b"', page.context); page.node('goal-text').value = 'B draft';
  await page.context.renderGoalRecovery();
  assert.equal(panel.hidden, true);
  restore.handlers.click(); await page.context.lastAction;
  assert.equal(page.node('goal-text').value, 'B draft');
  vm.runInContext('projectId="a"', page.context); await page.context.renderGoalRecovery();
  assert.equal(panel.hidden, false);
  assert.equal(panel.children[1].children[0].children[1].textContent, 'A pending');
});

const validPendingEntry = {digest: 'a'.repeat(64), id: 'valid-id'};
for (const [name, saved] of [
  ['invalid JSON', '{'], ['null record', 'null'], ['array record', '[]'],
  ['invalid digest', JSON.stringify({version: 2, entries: [{...validPendingEntry, digest: 'bad'}]})],
  ['empty ID', JSON.stringify({version: 2, entries: [{...validPendingEntry, id: ''}]})],
  ['oversized ID', JSON.stringify({version: 2, entries: [{...validPendingEntry, id: 'x'.repeat(101)}]})],
  ['nonstring ID', JSON.stringify({version: 2, entries: [{...validPendingEntry, id: 1}]})],
  ['duplicate ID', JSON.stringify({version: 2, entries: [validPendingEntry, {...validPendingEntry, digest: 'b'.repeat(64)}]})],
  ['duplicate digest', JSON.stringify({version: 2, entries: [validPendingEntry, {...validPendingEntry, digest: 'A'.repeat(64), id: 'other'}]})],
  ['text does not match digest', JSON.stringify({version: 2, entries: [{...validPendingEntry, text: 'Altered text'}]})],
  ['oversized ledger', JSON.stringify({version: 2, entries: Array.from({length: 33}, (_, index) => ({digest: index.toString(16).padStart(64, '0'), id: 'id-' + index}))})],
  ['invalid legacy ID', JSON.stringify({text: 'Original', id: ''})],
]) {
  test(`invalid pending goal ledger (${name}) preserves records and reports a local recovery error`, async () => {
    const session = new Map([['rsi-submission:a', saved]]), page = browser(session); let posts = 0;
    page.context.fetch = async () => {posts++; return response({id: 'unexpected'});};
    vm.runInContext('safe=(fn,form)=>{lastAction=originalSafe(fn,form);return lastAction;}', page.context);
    page.node('goal-text').value = 'Keep draft';
    await page.submit('goal-form');
    assert.equal(posts, 0); assert.equal(session.get('rsi-submission:a'), saved);
    assert.equal(page.node('goal-text').value, 'Keep draft');
    assert.match(page.node('toast').textContent, /无法读取目标提交记录/);
    assert.doesNotMatch(page.node('toast').textContent, /JSON 格式有误/);
    await page.context.renderGoalRecovery();
    const panel = page.node('goal-form').children.find(node => node.dataset.goalRecovery !== undefined);
    assert.match(panel.children[0].textContent, /无法读取目标提交记录/);
  });
}

test('goals are never sent when their recovery IDs cannot be persisted', async () => {
  const page = browser(); let posts = 0;
  page.context.fetch = async () => {posts++; return response({id: 'task'});};
  page.context.sessionStorage.setItem = () => {throw Error('quota exceeded');};
  page.node('goal-text').value = 'Keep input';
  await assert.rejects(page.submit('goal-form'), /quota exceeded/);
  assert.equal(posts, 0); assert.equal(page.node('goal-text').value, 'Keep input');
});

test('a successful goal save clears only its submitted draft and preserves newer input', async () => {
  const page=browser();let finish;
  page.context.refresh=()=>Promise.resolve();
  page.context.fetch=()=>new Promise(resolve=>{finish=()=>resolve(response({id:'created'}));});
  page.node('goal-text').value='Submitted goal';page.input('goal-text','goal-form');
  const pending=page.submit('goal-form');await waitFor(()=>!!finish);
  page.node('goal-text').value='New goal typed while saving';page.input('goal-text','goal-form');
  finish();await pending;
  assert.equal(page.node('goal-text').value,'New goal typed while saving');
  assert.equal(vm.runInContext('window.RSIDraftStore.get("goal","a")',page.context),'New goal typed while saving');
});

for (const newerDraft of [null, 'New A draft', 'Submitted goal']) {
  test(`goal acknowledgement away from its project clears only the submitted draft (${newerDraft === null ? 'unchanged' : newerDraft})`, async () => {
    const page = browser(); let finish;
    page.context.refresh = async () => {};
    page.context.fetch = () => new Promise(resolve => { finish = () => resolve(response({id: 'created'})); });
    const switchTo = project => { page.node('project-select').value = project; page.node('project-select').handlers.change(); };
    const input = value => { page.node('goal-text').value = value; page.input('goal-text', 'goal-form'); };
    input('Submitted goal');
    const pending = page.submit('goal-form');
    await waitFor(() => !!finish);
    switchTo('b'); input('B draft');
    if (newerDraft !== null) {
      switchTo('a'); input('Intermediate A edit'); input(newerDraft); switchTo('b');
    }
    finish(); await pending;
    assert.equal(page.node('goal-text').value, 'B draft');
    assert.equal(vm.runInContext('draftStore.get("goal","b")', page.context), 'B draft');
    assert.equal(vm.runInContext('goalDrafts.get("a")', page.context), newerDraft ?? undefined);
    assert.equal(vm.runInContext('draftStore.get("goal","a")', page.context), newerDraft);
    switchTo('a'); assert.equal(page.node('goal-text').value, newerDraft ?? '');
    const reloaded = browser(page.sessionData);
    reloaded.context.restoreGoalDraft();
    assert.equal(reloaded.node('goal-text').value, newerDraft ?? '');
  });
}

test('expired candidates returned by attention pagination remain visible with a retry action', () => {
  const page = browser();
  page.context.language = 'zh-CN';
  page.node('task-filter').value = 'attention';
  page.node('show-system-tasks').checked = false;
  vm.runInContext('state={...initialState,selected_project:"a",tasks:[{id:"expired",project:"a",source:"goal",title:"Expired candidate",state:"expired",display_state:"expired",updated:1}],runs:[],pagination:{total:1,limit:50,offset:0,has_more:false}};renderTasks()', page.context);
  const row = page.node('tasks-list').children[0];
  assert.equal(row.children[0].children[0].textContent, 'Expired candidate');
  assert.equal(row.children[2].children[0].textContent, '重试');
  assert.equal(vm.runInContext('visibleTasks(state.tasks,"history").length', page.context), 0);
  assert.equal(vm.runInContext('visibleTasks(state.tasks,"active").length', page.context), 0);
  assert.equal(page.node('tasks-page').textContent, '1–1 / 1');
});

test('queued backoff tasks expose an immediate retry entry while ordinary queued tasks do not', () => {
  const page = browser();
  page.context.language = 'zh-CN';
  page.node('task-filter').value = 'active';
  page.node('show-system-tasks').checked = false;
  const available = Math.floor(Date.now() / 1000) + 3600;
  vm.runInContext(`state={...initialState,selected_project:"a",tasks:[
    {id:"backoff",project:"a",source:"goal",title:"Backoff task",state:"queued",display_state:"queued",available:${available},updated:1},
    {id:"plain",project:"a",source:"goal",title:"Plain queue task",state:"queued",display_state:"queued",available:0,updated:1},
    {id:"hours",project:"a",source:"goal",title:"Working hours task",state:"queued",display_state:"queued",wait_reason:"working_hours",available:${available},updated:1}
  ],runs:[],pagination:{total:3,limit:50,offset:0,has_more:false}};renderTasks()`, page.context);
  const rows = page.node('tasks-list').children;
  const labels = title => rows
    .find(row => row.children[0].children[0].textContent === title)
    .children[2].children.map(child => child.textContent);
  assert.deepEqual(labels('Backoff task'), ['立即重试', '查看详情']);
  assert.deepEqual(labels('Plain queue task'), ['查看详情']);
  assert.deepEqual(labels('Working hours task'), ['查看详情']);
});

test('queued retry entry expires when the clock advances with unchanged task data', () => {
  const page=browser();page.context.language='zh-CN';page.node('task-filter').value='active';
  vm.runInContext(`Date.now=()=>1700000000000;state={...initialState,selected_project:'a',tasks:[
    {id:'backoff',project:'a',source:'goal',title:'Backoff task',state:'queued',available:1700000001,updated:1}
  ],runs:[]};renderTasks()`,page.context);
  const labels=()=>page.node('tasks-list').children[0].children[2].children.map(node=>node.textContent);
  assert.ok(labels().includes('立即重试'));
  vm.runInContext('Date.now=()=>1700000001000;renderTasks()',page.context);
  assert.ok(!labels().includes('立即重试'));
});

test('live detail removes expired backoff retry without rebuilding supplement drafts', async () => {
  const task={...fixtureTask('child','queued'),available:1700000001};
  const page=revisionMetadataPage(task,{...task,dependency:null,revisions:[]});
  vm.runInContext('Date.now=()=>1700000000000',page.context);
  const controls=await openExperienceTask(page,task);
  const retry=()=>controls.children.find(node=>node.textContent==='立即重试');
  assert.ok(retry());
  retry().remove=()=>{controls.children=controls.children.filter(node=>node.textContent!=='立即重试');};
  const form=supplementForm(controls),textarea=form.children[0].children[0];
  textarea.value='尚未保存的补充草稿';
  vm.runInContext('Date.now=()=>1700000001000',page.context);
  page.fireTimer(5000);await new Promise(setImmediate);await page.context.lastAction;
  assert.ok(!retry());
  assert.equal(textarea.value,'尚未保存的补充草稿');
  assert.ok(page.node('detail-body').children.includes(controls),'expiry keeps the controls and draft DOM');
});

test('a late settings error cannot mark a different project or a rerendered scope as invalid', async () => {
  for(const change of ['projectId="b"','settingsGeneration++','$("config-scope").value="global"']){
    const page=browser();page.node('config-scope').value='project';
    let fail;page.context.rejectLater=()=>new Promise((_,reject)=>fail=()=>reject(new Error('old scope failure')));
    const pending=vm.runInContext('originalSafe(rejectLater,$("settings-form"))',page.context);
    vm.runInContext(change,page.context);fail();await pending;
    assert.equal(page.node('settings-form').children.length,0);
    assert.match(page.node('toast').textContent,/先前的提交未成功/);
  }
});

test('English UI copy has no accidentally translated Chinese fragments and preserves scheduled-check meaning', () => {
  const i18n=fs.readFileSync(path.join(__dirname,'../adaptive_rsi/web/i18n.js'),'utf8');
  const english=vm.runInNewContext(i18n.slice(0,i18n.indexOf('let language'))+';english');
  for(const [key,value] of Object.entries(english))assert.doesNotMatch(value,/[\u4e00-\u9fff]/,key);
  assert.equal(english['安排检查'],'Schedule check');
  assert.equal(english['Issue 已变化，等待同步后重评'],'Issue changed; waiting for sync and reassessment');
  assert.equal(english['连接超时'],'Connection timed out');
  assert.equal(english['通用'],'General');
  const definitions=[...i18n.matchAll(/^  "((?:[^"\\]|\\.)*)":/gm)].map(match=>match[1]);
  assert.equal(definitions.length,new Set(definitions).size,'english 对象存在重复定义的 key');
});

test('revision and backoff messages are mapped and localized for both console languages', () => {
  const i18n=fs.readFileSync(path.join(__dirname,'../adaptive_rsi/web/i18n.js'),'utf8');
  const english=vm.runInNewContext(i18n.slice(0,i18n.indexOf('let language'))+';english');
  const apiBlock=source.slice(source.indexOf('const apiErrors={'),source.indexOf('function reviseForm'));
  const apiErrors=JSON.parse('{'+apiBlock.slice(apiBlock.indexOf('{')+1,apiBlock.lastIndexOf('}'))+'}');
  for(const message of ['Supplement must contain 1..10000 characters',
    'Pause or finish active work before supplementing this task',
    'Combined requirements exceed 30000 characters'])
    assert.ok(Object.hasOwn(apiErrors,message),'server validation message must be mapped: '+message);
  for(const key of ['立即重试',
    '补充需求不能为空，请输入需要保留或补充的要求。',
    '补充需求不能为空，且不能超过 10000 个字符。请缩短后重试。',
    '该任务正在运行或属于系统自动任务，暂不能补充需求。请等待当前运行结束后再试。',
    '合并后的需求超过 30000 个字符。请缩短补充内容；原始需求不会被截断。'])
    assert.equal(typeof english[key],'string','english dictionary misses: '+key);
  assert.equal(english['立即重试'],'Retry now');
  const compatibilityError='Candidate evidence is incompatible with current configuration';
  const mapped=vm.runInContext(`apiErrors[${JSON.stringify(compatibilityError)}]`,browser().context);
  assert.match(mapped,/重新评估/);
  assert.match(english[mapped],/Reevaluate/);
});

test('schedule-time rejections are mapped and localized for both console languages', () => {
  const i18n=fs.readFileSync(path.join(__dirname, '../adaptive_rsi/web/i18n.js'), 'utf8');
  const english=vm.runInNewContext(i18n.slice(0, i18n.indexOf('let language')) + ';english');
  const apiBlock=source.slice(source.indexOf('const apiErrors={'), source.indexOf('function reviseForm'));
  const apiErrors=JSON.parse('{' + apiBlock.slice(apiBlock.indexOf('{') + 1, apiBlock.lastIndexOf('}')) + '}');
  const runtime=fs.readFileSync(path.join(__dirname, '../adaptive_rsi/runtime.py'), 'utf8');
  const emitted=new Set();
  // 只扫 schedule_task 的方法体：预约拒绝的固定文案由它产生，其他模块的
  // ValueError 走各自的错误路径，不属于本契约。
  const start=runtime.indexOf('def schedule_task(');
  assert.ok(start >= 0, 'runtime.py contains schedule_task');
  const method=runtime.slice(start, runtime.indexOf('\n    def ', start + 1));
  for (const match of method.matchAll(/raise ValueError\(\s*'((?:[^'\\]|\\.)*)'\s*\)/g)) emitted.add(match[1]);
  const server=fs.readFileSync(path.join(__dirname, '../adaptive_rsi/server.py'), 'utf8');
  assert.ok(server.includes('"/api/task/schedule-time"'), 'schedule-time endpoint must be wired');
  assert.ok(server.includes('runtime.schedule_task(body.get("task")'), 'endpoint must call schedule_task');
  for (const message of ['Scheduled local time is nonexistent',
    'Scheduled local time is ambiguous; specify fold', 'Scheduled time must be in the future',
    'Use a naive local time and fold 0 or 1', 'Unknown time zone',
    'Only queued inactive tasks can be scheduled'])
    assert.ok(emitted.has(message), 'runtime must emit the fixed message: ' + message);
  for (const message of emitted)
    assert.ok(Object.hasOwn(apiErrors, message), 'server validation message must be mapped: ' + message);
  for (const [message, localized] of Object.entries(apiErrors)) {
    if (!message.includes('Scheduled') && !['Use a naive local time and fold 0 or 1',
      'Unknown time zone', 'Only queued inactive tasks can be scheduled'].includes(message)) continue;
    assert.ok(Object.hasOwn(english, localized), 'english dictionary misses: ' + localized);
  }
  assert.match(english[apiErrors['Scheduled local time is nonexistent']], /does not exist/);
  assert.match(english[apiErrors['Scheduled local time is ambiguous; specify fold']], /first or second/);
  assert.equal(english['已预约'], 'Reserved');
  assert.equal(english['预约已保存，但列表刷新失败。'], 'Reservation saved, but the list failed to refresh.');
  assert.equal(english['安排检查：此任务将在指定时刻开始运行。'], 'Schedule check: this task starts at the chosen instant.');
});

const detailDescendants = node => (node.children || []).flatMap(child => [child, ...detailDescendants(child)]);

test('queued task detail offers a schedule form that posts the chosen wall time and fold', async () => {
  const page = browser(), posts = [];
  const task = {id: 'sched-1', project: 'a', title: '预约目标', source: 'goal', state: 'queued', body: 'x', evidence: '[]', updated: 1};
  page.context.fetch = async (url, options) => {
    if (options?.method === 'POST') {
      posts.push({url, body: JSON.parse(options.body)});
      return response({local_time: '2027-11-07T01:30', timezone: 'Asia/Shanghai', fold: 1, at: 1});
    }
    if (url.includes('task-runs?')) return response([]);
    if (url.includes('/state?')) return response({...snapshot(), tasks: [], runs: [], schedules: []});
    return response({saved: true});
  };
  await page.context.showTask(task);
  await new Promise(setImmediate);
  const box = detailDescendants(page.node('detail-body')).find(node => node.className === 'task-schedule-editor');
  assert.ok(box, 'queued task detail must offer the schedule form');
  const controls = detailDescendants(box);
  const time = controls.find(node => node.type === 'datetime-local');
  const zone = controls.find(node => node.type === 'text');
  const repeat = controls.find(node => node.tagName === 'SELECT');
  time.value = '2027-11-07T01:30';
  zone.value = ' Asia/Shanghai ';
  repeat.value = '1';
  const reserve = controls.find(node => node.tagName === 'BUTTON' && node.textContent === '预约');
  reserve.handlers.click();
  await page.context.lastAction;
  assert.equal(posts.length, 1);
  assert.equal(posts[0].url, '/api/task/schedule-time');
  assert.deepEqual(posts[0].body, {task: 'sched-1', local_time: '2027-11-07T01:30', timezone: 'Asia/Shanghai', fold: 1});
  assert.match(page.node('toast').textContent, /预约已保存/);
});

test('schedule form omits fold for a single-occurrence time and rejects empty input locally', async () => {
  const page = browser(), posts = [];
  const task = {id: 'sched-2', project: 'a', title: '预约目标二', source: 'goal', state: 'queued', body: 'x', evidence: '[]', updated: 1};
  page.context.fetch = async (url, options) => {
    if (options?.method === 'POST') {
      posts.push({url, body: JSON.parse(options.body)});
      return response({saved: true});
    }
    if (url.includes('task-runs?')) return response([]);
    if (url.includes('/state?')) return response({...snapshot(), tasks: [], runs: [], schedules: []});
    return response({saved: true});
  };
  await page.context.showTask(task);
  await new Promise(setImmediate);
  const box = detailDescendants(page.node('detail-body')).find(node => node.className === 'task-schedule-editor');
  const controls = detailDescendants(box);
  const time = controls.find(node => node.type === 'datetime-local');
  const zone = controls.find(node => node.type === 'text');
  const repeat = controls.find(node => node.tagName === 'SELECT');
  time.value = '2027-03-14T02:30';
  zone.value = 'America/New_York';
  assert.equal(repeat.value, '', 'single occurrence is the default fold choice');
  controls.find(node => node.tagName === 'BUTTON' && node.textContent === '预约').handlers.click();
  await page.context.lastAction;
  assert.equal(posts[0].body.fold, undefined, 'single occurrence must not send a fold');
  // 成功后原详情已关闭；从重新打开的正常入口检查空输入。
  await page.context.showTask(task);
  const reopened = detailDescendants(page.node('detail-body')).find(node => node.className === 'task-schedule-editor');
  page.node('toast').textContent = '';
  detailDescendants(reopened).find(node => node.tagName === 'BUTTON' && node.textContent === '预约').handlers.click();
  await page.context.lastAction;
  assert.equal(posts.length, 1, 'empty input must not reach the API');
  assert.match(page.node('toast').textContent, /请填写本地时间和时区/);
});

test('reason and schedule drafts survive detail rebuilds, clear on save, and stay per task', async () => {
  const page = experiencePage(), posts = [];
  const task = fixtureTask('draft-task', 'queued');
  let metadata = {...task, dependency: null, revisions: []};
  page.context.fetch = async (url, options) => {
    if (options?.method === 'POST') {
      posts.push({url, body: JSON.parse(options.body)});
      if (url.endsWith('/task/revise')) metadata = {...metadata, state: 'deferred'};
      return response({saved: true});
    }
    if (url.includes('/task-runs?')) return response([]);
    if (url.includes('/state?')) return response({tasks: []});
    return response(url.includes('id=other&') ? fixtureTask('other', 'queued') : metadata);
  };
  const fields = () => {
    const body = page.node('detail-body'), all = [body, ...descendants(body)];
    const form = supplementForm(body), box = all.find(node => node.className === 'task-schedule-editor');
    const inputs = descendants(box);
    return {form, box, reason: form.children[1].children[0],
      time: inputs.find(node => node.type === 'datetime-local'),
      zone: inputs.find(node => node.type === 'text'),
      repeat: inputs.find(node => node.tagName === 'SELECT')};
  };
  await openExperienceTask(page, task);
  let current = fields();
  current.reason.value = '保留这条审计原文'; current.reason.handlers.input();
  current.time.value = '2027-11-07T01:30'; current.time.handlers.input();
  current.zone.value = 'Asia/Shanghai'; current.zone.handlers.input();
  current.repeat.value = '1'; current.repeat.handlers.change();
  // 同步 Issue 的标题/正文会改变快照并整块重建详情。
  metadata = {...metadata, title: '同步后的标题', body: '同步后的正文', updated: 2};
  page.fireTimer(5000);
  await waitFor(() => page.node('detail-title').textContent === '同步后的标题');
  await new Promise(setImmediate);
  current = fields();
  assert.equal(current.reason.value, '保留这条审计原文');
  assert.equal(current.time.value, '2027-11-07T01:30');
  assert.equal(current.zone.value, 'Asia/Shanghai');
  assert.equal(current.repeat.value, '1');
  assert.equal(descendants(page.node('detail-body')).filter(node => node.className === 'task-schedule-editor').length, 1,
    'rebuild leaves exactly one schedule editor');
  assert.equal(descendants(page.node('detail-body')).filter(node => node.className === 'task-supplement-editor').length, 1,
    'rebuild leaves exactly one supplement editor');
  // 语言切换同样重建详情，草稿仍需保留。
  await changeDetailLanguage(page); await new Promise(setImmediate);
  current = fields();
  assert.equal(current.reason.value, '保留这条审计原文');
  assert.equal(current.time.value, '2027-11-07T01:30');
  assert.equal(current.zone.value, 'Asia/Shanghai');
  assert.equal(current.repeat.value, '1');
  assert.equal(descendants(page.node('detail-body')).filter(node => node.className === 'task-schedule-editor').length, 1,
    'language rebuild does not duplicate the schedule editor');
  assert.equal(descendants(page.node('detail-body')).filter(node => node.className === 'task-supplement-editor').length, 1,
    'language rebuild does not duplicate the supplement editor');
  // 预约成功只清预约草稿，未提交的审计原文继续保留。
  descendants(current.box).find(node => node.tagName === 'BUTTON' && node.textContent === '预约').handlers.click();
  await page.context.lastAction;
  assert.deepEqual(posts.at(-1).body, {task: 'draft-task', local_time: '2027-11-07T01:30',
    timezone: 'Asia/Shanghai', fold: 1});
  assert.equal(vm.runInContext("draftStore.get('task-schedule','draft-task')", page.context), null);
  assert.equal(vm.runInContext("draftStore.get('task-reason','draft-task')", page.context), '保留这条审计原文');
  // 重新打开不沿用已提交的预约值，但恢复未提交的审计原文。
  await openExperienceTask(page, task);
  current = fields();
  assert.equal(current.reason.value, '保留这条审计原文');
  assert.notEqual(current.time.value, '2027-11-07T01:30');
  assert.equal(current.repeat.value, '');
  // 成功提交补充需求后清除原因草稿，避免下次打开沿用旧原文。
  current.form.children[0].children[0].value = '补充正文';
  current.form.onsubmit({preventDefault() {}});
  await page.context.lastAction;
  assert.deepEqual(posts.at(-1).body, {task: 'draft-task', supplement: '补充正文', reason: '保留这条审计原文'});
  assert.equal(vm.runInContext("draftStore.get('task-reason','draft-task')", page.context), null);
  // 另一个任务不继承前一个任务的未提交内容。
  await openExperienceTask(page, fixtureTask('other', 'queued'));
  current = fields();
  assert.equal(current.reason.value, '');
  assert.equal(current.time.value, '');
  assert.equal(current.repeat.value, '');
});

for (const kind of ['schedule', 'reason']) {
  for (const rebuild of [false, true]) {
    test(`${kind} acknowledgement preserves edits made while the request is pending${rebuild ? ' after detail rebuild' : ''}`, async () => {
      const page = experiencePage(), task = fixtureTask('race-task', 'queued');
      let metadata = {...task, dependency: null, revisions: []}, release, posted;
      page.context.fetch = async (url, options) => {
        if (options?.method === 'POST') {
          posted = JSON.parse(options.body);
          return new Promise(resolve => { release = () => resolve(response({saved: true})); });
        }
        if (url.includes('/task-runs?')) return response([]);
        if (url.includes('/state?')) return response({tasks: []});
        return response(metadata);
      };
      const fields = () => {
        const body = page.node('detail-body'), form = supplementForm(body);
        const box = descendants(body).find(node => node.className === 'task-schedule-editor');
        return {form, reason: form.children[1].children[0],
          time: descendants(box).find(node => node.type === 'datetime-local'),
          zone: descendants(box).find(node => node.type === 'text'), box};
      };
      await openExperienceTask(page, task);
      let current = fields();
      if (kind === 'schedule') {
        current.time.value = '2027-11-07T01:30'; current.time.handlers.input();
        current.zone.value = 'Asia/Shanghai'; current.zone.handlers.input();
        descendants(current.box).find(node => node.tagName === 'BUTTON' && node.textContent === '预约').handlers.click();
      } else {
        current.form.children[0].children[0].value = '补充正文';
        current.reason.value = '提交的原因'; current.reason.handlers.input();
        current.form.onsubmit({preventDefault() {}});
      }
      const pending = page.context.lastAction;
      await waitFor(() => !!release);
      if (rebuild) {
        metadata = {...metadata, title: '更新后的标题', updated: 2};
        page.fireTimer(5000);
        await waitFor(() => page.node('detail-title').textContent === '更新后的标题');
        await new Promise(setImmediate);
        current = fields();
      }
      if (kind === 'schedule') {
        current.time.value = '2027-11-08T02:30'; current.time.handlers.input();
        assert.equal(posted.local_time, '2027-11-07T01:30');
      } else {
        current.reason.value = '新的原因'; current.reason.handlers.input();
        assert.equal(posted.reason, '提交的原因');
      }
      release(); await pending;
      const saved = vm.runInContext(`draftStore.get('task-${kind}', 'race-task')`, page.context);
      if (kind === 'schedule') assert.equal(saved.time, '2027-11-08T02:30');
      else assert.equal(saved, '新的原因');
      await openExperienceTask(page, task);
      current = fields();
      assert.equal(kind === 'schedule' ? current.time.value : current.reason.value,
        kind === 'schedule' ? '2027-11-08T02:30' : '新的原因');
    });
  }
}

function scheduleRequestPage() {
  const page = experiencePage({realRefresh: true}), posts = [], refreshes = [];
  const task = fixtureTask('reservation', 'queued');
  let refreshFails = false;
  page.context.location.hash = '';
  page.context.window.__RSI_MACHINE_KEY__ = 'first';
  vm.runInContext('safe=(fn,form)=>{lastAction=originalSafe(fn,form);return lastAction;}', page.context);
  page.context.fetch = async (url, options) => {
    const machine = page.context.window.__RSI_MACHINE_KEY__;
    if (url === '/api/task/schedule-time') {
      const body = JSON.parse(options.body);
      const receipt = {local_time: body.local_time, timezone: body.timezone, fold: body.fold ?? null,
        at: Date.parse(body.local_time + 'Z') / 1000};
      return new Promise(resolve => posts.push({machine, body, finish: (reply = response(receipt)) => resolve(reply)}));
    }
    if (url.includes('/state?')) {
      const params = new URL(url, 'http://fixture.test').searchParams;
      const project = params.get('project');
      // The dependency editor independently reads candidates with a 200-row page.
      if (params.get('limit') === '50') {
        refreshes.push({machine, project});
        if (refreshFails) throw new Error('offline during list refresh');
      }
      return response({...snapshot(), selected_project: project, tasks: [], runs: []});
    }
    if (url.includes('/task-runs?')) return response([]);
    return response(task);
  };
  const editor = () => {
    const box = descendants(page.node('detail-body')).find(node => node.className === 'task-schedule-editor');
    const controls = descendants(box);
    return {time: controls.find(node => node.type === 'datetime-local'), zone: controls.find(node => node.type === 'text'),
      button: controls.find(node => node.tagName === 'BUTTON' && node.textContent === '预约')};
  };
  const fill = (time = '2035-01-01T12:00') => {
    const fields = editor();
    fields.time.value = time; fields.time.handlers.input();
    fields.zone.value = 'UTC'; fields.zone.handlers.input();
  };
  const click = () => { editor().button.handlers.click(); return page.context.lastAction; };
  const draft = () => page.context.window.RSIDraftStore.get('task-schedule', task.id);
  return {page, task, posts, refreshes, editor, fill, click, draft, failRefresh: () => { refreshFails = true; }};
}

for (const trigger of ['redraw', 'reopen']) {
  test(`schedule submission stays single across ${trigger} and permits a later reservation`, async () => {
    const {page, task, posts, editor, fill, click, draft} = scheduleRequestPage();
    await openExperienceTask(page, task);
    fill();
    const pending = click();
    if (trigger === 'redraw') await changeDetailLanguage(page);
    else {
      page.node('detail-dialog').handlers.cancel({preventDefault() {}});
      await page.context.showTask(task);
    }
    await new Promise(setImmediate);
    const disabled = editor().button.disabled;
    const duplicate = click();
    const pendingCount = posts.length;
    for (const post of posts) post.finish();
    await Promise.all([pending, duplicate]);
    assert.equal(pendingCount, 1, 'POST count while awaiting the first receipt');
    assert.equal(disabled, true);
    assert.equal(draft(), null);
    await openExperienceTask(page, task);
    fill('2035-01-02T13:00');
    const next = click();
    assert.equal(posts.length, 2);
    assert.equal(posts[1].body.local_time, '2035-01-02T13:00');
    posts[1].finish(); await next;
  });
}

test('schedule receipt preserves continued editing in the current editor', async () => {
  const {page, task, posts, editor, fill, click, draft} = scheduleRequestPage();
  await openExperienceTask(page, task);
  fill();
  const pending = click();
  fill('2035-01-02T13:00');
  posts[0].finish(); await pending;
  assert.equal(posts.length, 1);
  assert.equal(draft().time, '2035-01-02T13:00');
  assert.equal(page.node('detail-dialog').open, true);
  assert.equal(editor().button.disabled, false);
  assert.equal(editor().time.value, '2035-01-02T13:00');
  const next = click();
  assert.equal(posts.length, 2);
  assert.equal(posts[1].body.local_time, '2035-01-02T13:00');
  posts[1].finish(); await next;
});

test('schedule receipt preserves a draft edited back to the submitted values', async () => {
  const {page, task, posts, fill, click, draft} = scheduleRequestPage();
  await openExperienceTask(page, task);
  fill();
  const pending = click();
  fill('2035-01-02T13:00');
  fill();
  posts[0].finish(); await pending;
  assert.equal(draft()?.time, '2035-01-01T12:00');
  assert.equal(page.node('detail-dialog').open, true);
});

test('schedule rejection after redraw unlocks the current button and keeps its draft', async () => {
  const {page, task, posts, refreshes, editor, fill, click, draft} = scheduleRequestPage();
  await openExperienceTask(page, task);
  fill();
  const pending = click();
  await changeDetailLanguage(page);
  await new Promise(setImmediate);
  posts[0].finish(response({error: 'Scheduled time must be in the future', error_code: 'validation_error'}, 400));
  await pending;
  assert.equal(posts.length, 1);
  assert.equal(refreshes.length, 0);
  assert.equal(page.node('toast').textContent, '预约时间必须晚于当前时间。');
  assert.equal(draft()?.time, '2035-01-01T12:00');
  assert.equal(editor().button.disabled, false);
  fill('2035-01-02T13:00');
  const next = click();
  assert.equal(posts.length, 2);
  posts[1].finish(); await next;
});

test('late schedule success in the same project still shows its receipt without closing another task', async () => {
  const {page, task, posts, refreshes, fill, click, draft} = scheduleRequestPage();
  await openExperienceTask(page, task);
  fill();
  const pending = click();
  const other = fixtureTask('other', 'queued');
  await page.context.showTask(other);
  posts[0].finish(); await pending;
  assert.equal(posts.length, 1);
  assert.equal(refreshes.length, 1);
  assert.equal(draft(), null);
  assert.equal(page.node('toast').textContent, '预约已保存');
  assert.equal(page.node('detail-dialog').open, true);
  assert.equal(page.node('detail-title').textContent, other.title);
});

test('late schedule success leaves the newly selected project alone', async () => {
  const {page, task, posts, refreshes, fill, click, draft} = scheduleRequestPage();
  await openExperienceTask(page, task);
  fill();
  const pending = click();
  const picker = page.node('project-select');
  picker.value = 'b'; picker.handlers.change();
  await page.context.lastAction;
  const other = {...fixtureTask('other', 'queued'), project: 'b'};
  await page.context.showTask(other);
  page.context.toast('新项目反馈');
  posts[0].finish(); await pending;
  assert.deepEqual({toast: page.node('toast').textContent, refreshes},
    {toast: '新项目反馈', refreshes: [{machine: 'first', project: 'b'}]});
  assert.equal(draft(), null);
  assert.equal(page.node('detail-dialog').open, true);
  assert.equal(page.node('detail-title').textContent, other.title);
});

test('late schedule success cannot clear an identical draft or unlock a request on another runtime', async () => {
  const {page, task, posts, refreshes, editor, fill, click, draft} = scheduleRequestPage();
  await openExperienceTask(page, task);
  fill();
  const old = click();
  page.context.window.__RSI_MACHINE_KEY__ = 'second';
  await page.context.showTask(task);
  fill();
  const next = click();
  page.context.toast('新运行环境反馈');
  assert.deepEqual(posts.map(post => post.machine), ['first', 'second']);
  posts[0].finish(); await old;
  const observed = {draft: draft()?.time, toast: page.node('toast').textContent,
    refreshes: refreshes.slice(), disabled: editor().button.disabled};
  posts[1].finish(); await next;
  assert.deepEqual(observed, {draft: '2035-01-01T12:00', toast: '新运行环境反馈', refreshes: [], disabled: true});
  assert.equal(draft(), null);
  assert.equal(page.node('toast').textContent, '预约已保存');
  assert.deepEqual(refreshes, [{machine: 'second', project: 'a'}]);
});

test('schedule success remains explicit when the subsequent list refresh fails', async () => {
  const {page, task, posts, refreshes, fill, click, draft, failRefresh} = scheduleRequestPage();
  await openExperienceTask(page, task);
  fill();
  failRefresh();
  const pending = click();
  posts[0].finish(); await pending;
  assert.equal(posts.length, 1);
  assert.equal(refreshes.length, 1);
  assert.equal(draft(), null);
  assert.equal(page.node('toast').textContent, '预约已保存，但列表刷新失败。');
});

test('server schedule rejections reach the console with localized guidance', async () => {
  const page = browser();
  page.context.fetch = async () => ({...response({error: 'Scheduled local time is nonexistent',
    error_code: 'validation_error'}, 400), headers: {get: () => '0123456789abcdef'}});
  await assert.rejects(page.context.api('task/schedule-time', {task: 't', local_time: '2027-03-14T02:30:00',
    timezone: 'America/New_York'}), error => /夏令时/.test(error.message) && error.code === 'validation_error');
});

test('non-queued task details offer no schedule form', async () => {
  const page = browser();
  const task = {id: 'detail-h2', project: 'a', title: '待交付任务', source: 'goal', state: 'awaiting_approval', body: 'x', evidence: '[]', updated: 1};
  page.context.fetch = async url => {
    if (url.includes('task-runs?')) return response([]);
    if (url.includes('/state?')) return response({...snapshot(), tasks: [], runs: [], schedules: []});
    return response({saved: true});
  };
  await page.context.showTask(task);
  await new Promise(setImmediate);
  assert.equal(detailDescendants(page.node('detail-body')).filter(node => node.className === 'task-schedule-editor').length, 0);
});

function experiencePage({navigation = false, realRefresh = false} = {}) {
  const page = browser(), ready = [], windowEvents = new Map();
  Object.assign(page.context, {
    URL, navigator: {}, history: {replaceState() {}, pushState() {}},
    location: {origin: 'http://fixture.test', href: 'http://fixture.test/', pathname: '/', search: ''}
  });
  page.context.window.addEventListener = (type, handler) => windowEvents.set(type, handler);
  page.context.window.scrollTo = () => {};
  const listen = page.document.addEventListener;
  page.document.addEventListener = (type, handler) => {
    if (type === 'DOMContentLoaded') ready.push(handler);
    else listen(type, handler);
  };
  // Load the real task-open/action wiring; all requests and timers stay in memory.
  vm.runInContext(experienceSource, page.context);
  if (navigation) ready[0]();
  page.notify = task => windowEvents.get('rsi-notification-open')({detail: task});
  if (!realRefresh) page.context.refresh = async () => {};
  return page;
}

const fixtureTask = (id = 'child', state = 'failed') => ({
  id, project: 'a', title: 'Task ' + id, source: 'goal', state, body: '', evidence: '[]'
});

async function openExperienceTask(page, task) {
  await page.context.showTask(task);
  await page.context.lastAction;
  return page.node('detail-body').children.find(node => node.className === 'task-controls');
}

function revisionMetadataPage(task, metadata) {
  const page = experiencePage();
  page.context.fetch = async (url, options) => {
    if (options?.method === 'POST') return response({saved: true});
    if (url.includes('/task-runs?')) return response([]);
    if (url.includes('/task?')) return response(metadata);
    if (url.includes('/state?')) return response({tasks: []});
    return response(metadata);
  };
  return page;
}

function taskRetryPage(...tasks) {
  const page = experiencePage(), posts = [], metadata = new Map(tasks.map(task => [task.id, task]));
  const offline = response({error: 'Invalid request', error_code: 'validation_error'}, 400);
  let failDetailRead = false;
  page.context.language = 'zh-CN';
  vm.runInContext('Date.now=()=>1700000000000;safe=(fn,form)=>{lastAction=originalSafe(fn,form);return lastAction;}', page.context);
  page.context.fetch = async (url, options) => {
    if (url.endsWith('/api/retry')) {
      const body = JSON.parse(options.body), task = metadata.get(body.task);
      // Model runtime.retry's atomic change to plain queued and delay each reply independently.
      const eligible = task.state === 'failed' || (task.state === 'queued' && task.available > 1700000000);
      if (eligible) metadata.set(task.id, {...task, state: 'queued', available: 0});
      const reply = eligible ? response({saved: true}) : response({error: 'This task cannot be retried', error_code: 'validation_error'}, 400);
      return new Promise(resolve => posts.push({body, status: reply.status, finish: (result = reply) => resolve(result)}));
    }
    if (url.includes('/task-runs?')) return response([]);
    if (url.includes('/state?')) return response({tasks: []});
    const id = new URL(url, 'http://fixture.test').searchParams.get('id');
    return failDetailRead ? offline : response(metadata.get(id));
  };
  const click = button => {
    button.handlers.click();
    return page.context.lastAction;
  };
  return {page, posts, metadata, click, offline, failDetailRead: value => { failDetailRead = value; }};
}

for (const direction of ['list → detail', 'detail → list', 'list redraw']) {
  test(`task retry POST is shared across ${direction}`, async t => {
    const task = direction === 'list redraw'
      ? {...fixtureTask('child', 'queued'), available: 1700000100}
      : {...fixtureTask(), source: 'system_evolve'};
    const f = taskRetryPage(task), {page} = f;
    page.context.listTask = task;
    page.node('task-filter').value = 'all';
    page.node('show-system-tasks').checked = true;
    vm.runInContext('state={...state,tasks:[listTask],runs:[]};renderTasks()', page.context);
    const row = () => page.node('tasks-list').children[0];
    const listLabel = direction === 'list redraw' ? '立即重试' : '重试';
    const open = async () => {
      await f.click(buttonWith(row(), '查看详情'));
      await page.context.lastAction;
      return page.node('detail-body').children.find(node => node.className === 'task-controls');
    };
    const detailLabel = '基于当前输入重新检查';
    const firstButton = direction === 'detail → list'
      ? buttonWith(await open(), detailLabel) : buttonWith(row(), listLabel);
    const pending = f.click(firstButton);
    const firstDisabled = firstButton.disabled;
    let secondButton;
    if (direction === 'list → detail') {
      const committed = f.metadata.get(task.id);
      f.metadata.set(task.id, task); // A detail read can return the last retryable snapshot.
      secondButton = buttonWith(await open(), detailLabel);
      f.metadata.set(task.id, committed);
    } else if (direction === 'detail → list') {
      page.node('detail-dialog').handlers.cancel({preventDefault() {}});
      secondButton = buttonWith(row(), listLabel);
    } else {
      vm.runInContext('state.tasks=[{...listTask,updated:1}];renderTasks()', page.context);
      secondButton = buttonWith(row(), listLabel);
      assert.notEqual(secondButton, firstButton);
    }
    const secondDisabled = secondButton.disabled;
    const duplicate = f.click(secondButton);
    f.posts.forEach(post => post.finish());
    await Promise.all([pending, duplicate]);
    t.diagnostic(JSON.stringify({posts: f.posts.length, statuses: f.posts.map(post => post.status)}));
    assert.equal(f.posts.length, 1);
    assert.deepEqual(f.posts[0].body, direction === 'list → detail'
      ? {task: task.id, force: true} : {task: task.id});
    assert.equal(firstDisabled, true);
    assert.equal(secondDisabled, true);
    assert.equal(secondButton.isConnected, false);
  });
}

test('list retry checks the displayed attempt and sends the matching task revision', async () => {
  const task = {...fixtureTask(), updated: 4}, f = taskRetryPage(task), {page} = f;
  page.context.listTask = task;
  page.node('task-filter').value = 'all';
  vm.runInContext(`state={...state,tasks:[listTask],runs:[{task:listTask.id,id:'attempt',project:'a'}]};renderTasks()`, page.context);
  const button = buttonWith(page.node('tasks-list'), '重试');
  const version = {expected_run_id:'attempt',task_revision:'revision'};
  for (const drift of [{updated:5}, {expected_run_id:'another'}]) {
    f.metadata.set(task.id, {...task,...version,...drift});
    await f.click(button);
    assert.equal(f.posts.length,0);
    assert.match(page.node('toast').textContent,/任务已在其他窗口更新/);
  }
  f.metadata.set(task.id,{...task,...version});
  const pending = f.click(button);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.posts.length,1);
  assert.deepEqual(f.posts[0].body,{task:task.id,force:false,...version});
  f.posts[0].finish();
  await pending;
});

test('task retry POST rejection re-enables both list and detail controls', async () => {
  const task = fixtureTask(), f = taskRetryPage(task), {page} = f;
  page.context.listTask = task;
  page.node('task-filter').value = 'all';
  vm.runInContext('state={...state,tasks:[listTask],runs:[]};renderTasks()', page.context);
  const detail = buttonWith(await openExperienceTask(page, task), '基于当前输入重新检查');
  const list = buttonWith(page.node('tasks-list'), '重试');
  const pending = f.click(detail);
  assert.equal(list.disabled, true);
  f.metadata.set(task.id, task);
  f.posts[0].finish(f.offline);
  await pending;
  assert.equal(detail.disabled, false);
  assert.equal(list.disabled, false);
  page.node('detail-dialog').handlers.cancel({preventDefault() {}});
  const later = f.click(list);
  f.posts[1].finish();
  await later;
  assert.deepEqual(f.posts.map(post => post.body), [{task: task.id}, {task: task.id, force: false}]);
});

test('task retry POST keeps separate pending buttons for the same task in distinct runtime scopes', async () => {
  const task = fixtureTask(), f = taskRetryPage(task), {page} = f;
  page.context.listTask = task;
  page.node('task-filter').value = 'all';
  page.context.window.__RSI_MACHINE_KEY__ = 'local';
  vm.runInContext('state={...state,tasks:[listTask],runs:[]};renderTasks()', page.context);
  const local = f.click(buttonWith(page.node('tasks-list'), '重试'));
  // Desktop reloads on a runtime switch. Exercise the scope keys directly in one VM.
  page.context.window.__RSI_MACHINE_KEY__ = 'remote';
  vm.runInContext('renderTasks()', page.context);
  const remoteButton = buttonWith(page.node('tasks-list'), '重试');
  assert.equal(remoteButton.disabled, false);
  f.metadata.set(task.id, task);
  const remote = f.click(remoteButton);
  assert.equal(f.posts.length, 2);
  page.context.toast('当前运行机器反馈');
  f.posts[0].finish(f.offline);
  await local;
  assert.equal(remoteButton.disabled, true);
  assert.equal(page.node('toast').textContent, '当前运行机器反馈');
  f.posts[1].finish();
  await remote;
  assert.equal(remoteButton.isConnected, false);
});

for (const [state, label, navigation] of [
  ['failed', '基于当前输入重新检查', 'task'],
  ['queued', '立即重试', 'project'],
]) {
  test(`task retry POST is single-flight across repeated activation and ${navigation} navigation (${state})`, async t => {
    const task = {...fixtureTask('child', state), available: 1700000100};
    const other = {...fixtureTask('other'), project: navigation === 'project' ? 'b' : 'a'};
    const f = taskRetryPage(task, other);
    const switchProject = async project => {
      f.page.node('project-select').value = project;
      f.page.node('project-select').handlers.change();
      await f.page.context.lastAction;
    };
    const firstButton = buttonWith(await openExperienceTask(f.page, task), label);
    const first = f.click(firstButton), duplicate = f.click(firstButton);
    const afterRepeat = f.posts.length;
    const pendingDisabled = firstButton.disabled;
    // Simulate a detail response read before the retry was committed, delivered on return.
    const committed = f.metadata.get(task.id);
    if (navigation === 'project') await switchProject('b');
    await openExperienceTask(f.page, other);
    if (navigation === 'project') await switchProject('a');
    f.metadata.set(task.id, task);
    const reopened = buttonWith(await openExperienceTask(f.page, task), label);
    f.metadata.set(task.id, committed);
    const afterReturn = f.click(reopened);
    const reopenedDisabled = reopened.disabled;
    if (navigation === 'project') await switchProject('b');
    const otherControls = await openExperienceTask(f.page, other);
    const draft = supplementForm(otherControls).children[0].children[0];
    draft.value = '较新详情草稿';
    draft.handlers.input();
    const independent = f.click(buttonWith(otherControls, '基于当前输入重新检查'));
    f.page.context.toast('较新详情反馈');
    f.posts.filter(post => post.body.task === task.id).forEach(post => post.finish());
    await Promise.all([first, duplicate, afterReturn]);
    const afterLate = f.page.node('toast').textContent;
    const firstTaskStatuses = f.posts.filter(post => post.body.task === task.id).map(post => post.status);
    t.diagnostic(JSON.stringify({afterRepeat, firstTaskStatuses, afterLate}));
    assert.equal(f.page.node('detail-title').textContent, other.title);
    assert.equal(draft.value, '较新详情草稿');
    const otherPost = f.posts.find(post => post.body.task === other.id);
    assert.equal(otherPost.status, 200);
    otherPost.finish();
    await independent;
    await f.page.context.lastAction;
    const currentControls = f.page.node('detail-body').children.find(node => node.className === 'task-controls');
    assert.equal(supplementForm(currentControls).children[0].children[0].value, draft.value);
    assert.deepEqual(f.posts.map(post => post.body), [{task: task.id}, {task: other.id}]);
    assert.equal(afterRepeat, 1);
    assert.equal(firstTaskStatuses[0], 200);
    assert.equal(afterLate, '较新详情反馈');
    assert.equal(pendingDisabled, true);
    assert.equal(reopenedDisabled, true);
  });
}

test('task retry POST releases a rejected request and ignores its old feedback after reopening', async () => {
  const task = fixtureTask(), f = taskRetryPage(task), label = '基于当前输入重新检查';
  const first = f.click(buttonWith(await openExperienceTask(f.page, task), label));
  f.metadata.set(task.id, task);
  const reopened = buttonWith(await openExperienceTask(f.page, task), label);
  const disabled = reopened.disabled;
  f.page.context.toast('较新详情反馈');
  f.posts[0].finish(f.offline);
  await first;
  assert.equal(f.page.node('toast').textContent, '较新详情反馈');
  assert.equal(reopened.disabled, false);
  const failed = f.click(reopened);
  f.metadata.set(task.id, task);
  f.posts[1].finish(f.offline);
  await failed;
  assert.equal(reopened.disabled, false);
  assert.notEqual(f.page.node('toast').textContent, '较新详情反馈');
  const later = f.click(reopened);
  f.posts[2].finish();
  await later;
  assert.equal(disabled, true);
  assert.deepEqual(f.posts.map(post => post.body), [{task: task.id}, {task: task.id}, {task: task.id}]);
});

test('task retry POST acknowledgement prevents a late metadata read from restoring the old button', async () => {
  const task = fixtureTask(), f = taskRetryPage(task), label = '基于当前输入重新检查';
  const pending = f.click(buttonWith(await openExperienceTask(f.page, task), label));
  const fetch = f.page.context.fetch;
  let finishRead;
  f.page.context.fetch = (url, options) => {
    if (!url.includes('/task?')) return fetch(url, options);
    return new Promise(resolve => { finishRead = () => resolve(response(task)); });
  };
  const reopening = openExperienceTask(f.page, task);
  await waitFor(() => finishRead);
  f.posts[0].finish();
  await pending;
  finishRead();
  const reopened = await reopening;
  assert.equal(buttonWith(reopened, label), undefined);
  f.page.context.fetch = fetch;
  f.page.fireTimer(5000);
  await new Promise(setImmediate);
  assert.equal(vm.runInContext('detailTask.state', f.page.context), 'queued');
  assert.deepEqual(f.posts.map(post => post.body), [{task: task.id}]);
});

test('task retry POST success with a failed detail read only offers to retry the read', async t => {
  const task = {...fixtureTask('child', 'queued'), available: 1700000100};
  const f = taskRetryPage(task);
  const controls = await openExperienceTask(f.page, task);
  const draft = supplementForm(controls).children[0].children[0];
  draft.value = '重试后仍保留的草稿';
  draft.handlers.input();
  const retryButton = buttonWith(controls, '立即重试');
  const pending = f.click(retryButton);
  f.failDetailRead(true);
  f.posts[0].finish();
  await pending;
  const status = f.page.node('detail-live-status');
  t.diagnostic(JSON.stringify({retryStillAvailable: retryButton.isConnected && !retryButton.disabled, toast: f.page.node('toast').textContent}));
  assert.equal(status.hidden, false);
  assert.equal(retryButton.isConnected, false);
  await f.click(retryButton);
  assert.equal(f.posts.length, 1);
  f.failDetailRead(false);
  await f.click(buttonWith(status, '重试'));
  await f.page.context.lastAction;
  assert.equal(status.hidden, true);
  const updated = f.page.node('detail-body').children.find(node => node.className === 'task-controls');
  assert.equal(buttonWith(updated, '立即重试'), undefined);
  assert.equal(supplementForm(updated).children[0].children[0].value, draft.value);
  assert.deepEqual(f.posts.map(post => post.body), [{task: task.id}]);
});

test('an active task accepts a supplement and reports its pending application', async () => {
  for (const state of ['planning', 'executing', 'evaluating', 'awaiting_approval']) {
    const task = fixtureTask('active-' + state, state), posts = [];
    const page = revisionMetadataPage(task, {...task, available: 0, revisions: []});
    page.context.fetch = async (url, options) => {
      if (options?.method === 'POST') {
        posts.push(JSON.parse(options.body));
        return response({saved: true, pending: state !== 'awaiting_approval'});
      }
      if (url.includes('/task-runs?')) return response([]);
      if (url.includes('/task?')) return response({...task, available: 0, revisions: []});
      return response({tasks: []});
    };
    const controls = await openExperienceTask(page, task);
    const form = supplementForm(controls);
    assert.ok(form, `supplement form available during ${state}`);
    form.children[0].children[0].value = 'Extra requirement';
    form.onsubmit({preventDefault() {}});
    await page.context.lastAction;
    assert.equal(posts[0].supplement, 'Extra requirement');
    assert.match(page.node('toast').textContent,
      state === 'awaiting_approval' ? /已保存/ : /已收到.*下一轮/);
  }
});

function pendingSupplementPage(task = fixtureTask('supplement', 'executing')) {
  const page = experiencePage(), posts = [], metadata = {...task};
  const reads = {refresh: 0, detail: 0, fail: false};
  page.context.language = 'zh-CN';
  vm.runInContext('safe=(fn,form)=>{lastAction=originalSafe(fn,form);return lastAction;}', page.context);
  page.context.refresh = async () => { reads.refresh++; };
  page.context.fetch = async (url, options) => {
    if (url.endsWith('/task/revise')) {
      return new Promise(resolve => posts.push({body: JSON.parse(options.body), finish: resolve}));
    }
    if (url.includes('/task-runs?')) return response([]);
    assert.ok(url.includes('/task?'), url);
    reads.detail++;
    if (reads.fail) return response({error_code: 'internal_error'}, 500);
    const query = new URL(url, 'http://fixture.test').searchParams;
    return response({...metadata, id: query.get('id'), project: query.get('project')});
  };
  function editor() {
    const form = supplementForm(page.node('detail-body'));
    const [label, reasonLabel, button] = form.children;
    const fields = [label.children[0], reasonLabel.children[0]];
    return {
      form, button, fields,
      edit(index, value) { fields[index].value = value; page.input(fields[index].id, form.id); },
      submit() { form.onsubmit({target: form, preventDefault() {}}); return page.context.lastAction; },
    };
  }
  return {
    page, task, posts, reads, metadata, editor,
    async open(next = task) { await openExperienceTask(page, next); return editor(); },
  };
}

for (const reopen of [false, true]) {
  test(`supplement POST blocks repeat submits after ${reopen ? 'reopening' : 'rebuilding'} and keeps newer edits`, async t => {
    const f = pendingSupplementPage(), original = await f.open();
    original.edit(0, '原始需求'); original.edit(1, '原始原因');
    const saving = original.submit();
    if (reopen) {
      f.page.context.closeTaskDetail();
      await f.open();
    } else {
      f.metadata.title = '同步后的标题';
      f.page.fireTimer(5000); await new Promise(setImmediate);
      await f.page.context.lastAction;
    }
    const rebuilt = f.editor(), pendingDisabled = rebuilt.button.disabled;
    assert.notEqual(rebuilt.form, original.form);
    assert.deepEqual(rebuilt.fields.map(field => field.value), ['原始需求', '原始原因']);
    if (reopen) {
      rebuilt.edit(1, '中间修改'); rebuilt.edit(1, '原始原因');
    } else {
      rebuilt.edit(0, '较新需求');
    }
    const remaining = reopen ? ['', '原始原因'] : ['较新需求', ''];
    const overlap = rebuilt.submit();
    const overlapCount = f.posts.length;
    f.page.context.toast('较新详情反馈');
    f.posts[0].finish(response({saved: true, pending: true}));
    if (overlapCount > 1) f.posts[1].finish(response({error_code: 'validation_error'}, 400));
    await saving; await overlap;
    t.diagnostic(JSON.stringify({overlapCount, pendingDisabled, toast: f.page.node('toast').textContent}));
    assert.equal(overlapCount, 1);
    assert.equal(pendingDisabled, true);
    assert.equal(rebuilt.button.disabled, false);
    assert.deepEqual(rebuilt.fields.map(field => field.value), remaining);
    const store = f.page.context.window.RSIDraftStore;
    assert.equal(store.get('task-supplement', f.task.id), remaining[0] || null);
    assert.equal(store.get('task-reason', f.task.id), remaining[1] || null);
    assert.equal(f.page.node('toast').textContent, '较新详情反馈');
    assert.equal(f.reads.refresh, 0);
    if (reopen) rebuilt.edit(0, '较新需求');
    const later = rebuilt.submit();
    assert.deepEqual(f.posts.map(post => post.body), [
      {task: f.task.id, supplement: '原始需求', reason: '原始原因'},
      {task: f.task.id, supplement: '较新需求', reason: remaining[1]},
    ]);
    f.posts[1].finish(response({saved: true, pending: true})); await later;
    assert.match(f.page.node('toast').textContent, /已收到.*下一轮/);
  });
}

for (const navigation of ['other task', 'other project', 'other runtime']) {
  for (const accepted of [true, false]) {
    test(`supplement POST ${accepted ? 'acknowledgement' : 'rejection'} leaves ${navigation} feedback and drafts alone`, async t => {
      const f = pendingSupplementPage(), original = await f.open();
      original.edit(0, '原始需求'); original.edit(1, '原始原因');
      const saving = original.submit();
      f.page.context.closeTaskDetail();
      const next = {...f.task};
      if (navigation === 'other task') next.id = 'other';
      if (navigation === 'other project') {
        next.id = 'other'; next.project = 'b';
        const select = f.page.node('project-select');
        select.value = 'b'; select.handlers.change();
        await f.page.context.lastAction;
      }
      if (navigation === 'other runtime') f.page.context.window.__RSI_MACHINE_KEY__ = 'other-machine';
      const current = await f.open(next);
      current.edit(0, '原始需求'); current.edit(1, '原始原因');
      f.page.context.toast('较新详情反馈');
      const refreshes = f.reads.refresh;
      f.posts[0].finish(accepted ? response({saved: true}) : response({error_code: 'validation_error'}, 400));
      await saving;
      const store = f.page.context.window.RSIDraftStore;
      t.diagnostic(JSON.stringify({toast: f.page.node('toast').textContent, lateRefreshes: f.reads.refresh - refreshes,
        supplement: store.get('task-supplement', next.id), reason: store.get('task-reason', next.id)}));
      assert.equal(f.page.node('toast').textContent, '较新详情反馈');
      assert.equal(f.reads.refresh, refreshes);
      assert.equal(store.get('task-supplement', next.id), '原始需求');
      assert.equal(store.get('task-reason', next.id), '原始原因');
      assert.equal(supplementForm(f.page.node('detail-body')), current.form);
      assert.equal(current.button.disabled, false);
    });
  }
}

test('supplement POST failure keeps newer input and allows a manual retry', async () => {
  const f = pendingSupplementPage(), editor = await f.open();
  editor.edit(0, '原始需求'); editor.edit(1, '原始原因');
  const saving = editor.submit();
  editor.edit(0, '较新需求'); editor.edit(1, '较新原因');
  f.posts[0].finish(response({error_code: 'validation_error'}, 400)); await saving;
  assert.equal(editor.button.disabled, false);
  assert.notEqual(f.page.node('toast').className, '');
  const rebuilt = await f.open();
  assert.deepEqual(rebuilt.fields.map(field => field.value), ['较新需求', '较新原因']);
  const retry = rebuilt.submit();
  assert.deepEqual(f.posts[1].body, {task: f.task.id, supplement: '较新需求', reason: '较新原因'});
  f.posts[1].finish(response({saved: true})); await retry;
  assert.match(f.page.node('toast').textContent, /已保存.*重新评估/);
});

test('supplement POST success with a failed detail read preserves the receipt and retries only the read', async t => {
  const f = pendingSupplementPage(), editor = await f.open();
  editor.edit(0, '保留原文'); editor.edit(1, '原始原因');
  const saving = editor.submit();
  editor.edit(1, '较新原因');
  f.reads.fail = true;
  f.posts[0].finish(response({saved: true, pending: true})); await saving;
  const status = f.page.node('detail-live-status');
  t.diagnostic(JSON.stringify({toast: f.page.node('toast').textContent, readRetryVisible: !status.hidden,
    fields: editor.fields.map(field => field.value)}));
  assert.match(f.page.node('toast').textContent, /已收到.*下一轮/);
  assert.equal(status.hidden, false);
  assert.deepEqual(editor.fields.map(field => field.value), ['', '较新原因']);
  const detailReads = f.reads.detail;
  f.reads.fail = false;
  buttonWith(status, '重试').handlers.click(); await f.page.context.lastAction;
  assert.equal(status.hidden, true);
  assert.equal(f.reads.detail, detailReads + 1);
  assert.equal(f.posts.length, 1, 'the refresh retry does not resubmit the confirmed supplement');
});

test('detail retry is offered only for a queued task waiting on backoff', async () => {
  for (const [offset, expected] of [[3600, true], [0, false]]) {
    const task = fixtureTask('child', 'queued');
    const available = Math.floor(Date.now() / 1000) + offset;
    const page = revisionMetadataPage(task, {...task, available, dependency: null, revisions: []});
    const controls = await openExperienceTask(page, task);
    const labels = controls.children.filter(node => node.tagName === 'BUTTON').map(node => node.textContent);
    assert.equal(labels.includes('立即重试'), expected, `available offset ${offset}`);
  }
});

test('a whitespace-only supplement is rejected inside the form without a request', async () => {
  const task = fixtureTask('child', 'failed'), posts = [];
  const page = revisionMetadataPage(task, {...task, available: 0, dependency: null, revisions: []});
  vm.runInContext('safe=(fn,form)=>{lastAction=originalSafe(fn,form);return lastAction;}', page.context);
  page.context.fetch = async (url, options) => {
    if (options?.method === 'POST') { posts.push(JSON.parse(options.body)); return response({saved: true}); }
    if (url.includes('/task-runs?')) return response([]);
    if (url.includes('/task?')) return response({...task, available: 0, dependency: null, revisions: []});
    return response({tasks: []});
  };
  const controls = await openExperienceTask(page, task);
  const form = supplementForm(controls);
  const textarea = form.children[0].children[0];
  textarea.value = '   \n\t ';
  form.onsubmit({preventDefault() {}});
  await page.context.lastAction;
  assert.deepEqual(posts, [], 'blank input must not reach the server');
  const error = form.children.find(node => node.className === 'form-error');
  assert.match(error.textContent, /补充需求不能为空/);
  assert.equal(textarea.value, '   \n\t ', 'the draft stays editable');
});

test('an oversized Issue composition explains the 30000-character limit in the form', async () => {
  const task = fixtureTask('issue-task', 'queued');
  const page = revisionMetadataPage(task, {...task, source: 'issue', available: 0, dependency: null, revisions: []});
  vm.runInContext('safe=(fn,form)=>{lastAction=originalSafe(fn,form);return lastAction;}', page.context);
  page.context.fetch = async (url, options) => {
    if (options?.method === 'POST') return response(
      {error: 'Combined requirements exceed 30000 characters', error_code: 'validation_error'}, 400);
    if (url.includes('/task-runs?')) return response([]);
    if (url.includes('/task?')) return response({...task, source: 'issue', available: 0, dependency: null, revisions: []});
    return response({tasks: []});
  };
  const controls = await openExperienceTask(page, task);
  const form = supplementForm(controls);
  form.children[0].children[0].value = '0123456789';
  form.onsubmit({preventDefault() {}});
  await page.context.lastAction;
  const error = form.children.find(node => node.className === 'form-error');
  assert.match(error.textContent, /合并后的需求超过 30000 个字符/);
  assert.match(error.textContent, /缩短补充内容/);
});

function queueForm(page) {
  return editorForm(page.node('detail-body'), 'task-queue-editor');
}
test('history retry preserves queue edits and intervention reason in the live controls', async () => {
  const page = experiencePage(), task = fixtureTask('child', 'queued'), posts = [];
  let historyRequests = 0;
  const metadata = {...task, dependency:null, urgency:0, available:0, revisions:[]};
  page.context.fetch = async (url, options) => {
    if (options?.method === 'POST') {posts.push({url, body:JSON.parse(options.body)}); return response({saved:true});}
    if (url.includes('/task-runs?')) return ++historyRequests === 1 ? response({error:'temporary outage'},500) : response([]);
    if (url.includes('/state?')) return response({tasks:[fixtureTask('parent'), fixtureTask('newer')]});
    if (url.includes('id=parent&')) return response(fixtureTask('parent'));
    if (url.includes('id=newer&')) return response(fixtureTask('newer'));
    return response(metadata);
  };
  await page.context.showTask(task, undefined, {dependencies:['parent'], urgency:true});
  await waitFor(() => !!queueForm(page) && !!supplementForm(page.node('detail-body')));
  const queue = queueForm(page), supplement = supplementForm(page.node('detail-body'));
  queue.children[0].children[0].value = 'newer';
  queue.children[1].children[0].checked = false;
  supplement.children[0].children[0].value = 'Keep the added requirement';
  supplement.children[1].children[0].value = 'Keep the intervention reason';
  const retry = descendants(page.node('detail-body')).find(node => node.tagName === 'BUTTON' && node.textContent === '重试');
  assert.ok(retry); await retry.handlers.click();
  await waitFor(() => !!queueForm(page) && !!supplementForm(page.node('detail-body')));
  const currentQueue = queueForm(page), currentSupplement = supplementForm(page.node('detail-body'));
  assert.equal(currentQueue.children[0].children[0].value, 'newer');
  assert.equal(currentQueue.children[1].children[0].checked, false);
  assert.equal(currentSupplement.children[1].children[0].value, 'Keep the intervention reason');
  assert.equal(historyRequests, 2);
  currentQueue.onsubmit({preventDefault(){}}); await page.context.lastAction;
  assert.deepEqual(posts.find(post => post.url.endsWith('/task/schedule')).body,
                   {task:'child', dependency:'newer', urgency:0});
});

test('history retry retains an unsaved reason through eventual submission', async () => {
  const page = experiencePage(), task = fixtureTask('child', 'failed'), posts = [];
  let requests = 0;
  const metadata = {...task, available:0, revisions:[]};
  page.context.fetch = async (url, options) => {
    if (options?.method === 'POST') {posts.push({url, body:JSON.parse(options.body)}); return response({saved:true});}
    if (url.includes('/task-runs?')) return ++requests === 1 ? response({error:'outage'},500) : response([]);
    return response(metadata);
  };
  await page.context.showTask(task); await waitFor(() => !!supplementForm(page.node('detail-body')));
  const form = supplementForm(page.node('detail-body'));
  form.children[0].children[0].value = 'An added requirement';
  form.children[0].children[0].handlers.input();
  form.children[1].children[0].value = 'The unsaved reason';
  const retry = descendants(page.node('detail-body')).find(node => node.tagName === 'BUTTON' && node.textContent === '重试');
  assert.ok(retry); await retry.handlers.click();
  await waitFor(() => !!supplementForm(page.node('detail-body')));
  const after = supplementForm(page.node('detail-body'));
  assert.equal(after.children[0].children[0].value, 'An added requirement');
  assert.equal(after.children[1].children[0].value, 'The unsaved reason');
  after.onsubmit({preventDefault(){}}); await page.context.lastAction;
  assert.deepEqual(posts.find(post => post.url.endsWith('/task/revise')).body,
                   {task:'child', supplement:'An added requirement', reason:'The unsaved reason'});
});

test('a history retry keeps asynchronously loading task controls and later edits', async () => {
  const page = experiencePage(), task = fixtureTask('child', 'failed');
  let historyRequests = 0, metadataRequests = 0, finishMetadata, finishRetry;
  page.context.fetch = async url => {
    if (url.includes('/task-runs?')) {
      if (++historyRequests === 1) return response({error:'outage'},500);
      return new Promise(resolve => {finishRetry = () => resolve(response([]));});
    }
    if (url.includes('/task?')) {
      metadataRequests++;
      if (metadataRequests === 1) return new Promise(resolve => {finishMetadata = () => resolve(response({...task,available:0,revisions:[]}));});
      return response({...task,available:0,revisions:[]});
    }
    return response({tasks:[]});
  };
  await page.context.showTask(task);
  await waitFor(() => !!finishMetadata);
  const retry = descendants(page.node('detail-body')).find(node => node.tagName === 'BUTTON' && node.textContent === '重试');
  assert.ok(retry); const pending = retry.handlers.click(); await waitFor(() => !!finishRetry);
  finishMetadata(); await waitFor(() => !!supplementForm(page.node('detail-body')));
  const before = supplementForm(page.node('detail-body'));
  before.children[1].children[0].value = 'Typed during history retry';
  finishRetry(); await pending;
  assert.equal(metadataRequests, 1, 'retry must not restart the task controls request');
  assert.equal(supplementForm(page.node('detail-body')), before);
  assert.equal(before.children[1].children[0].value, 'Typed during history retry');
});

test('history retry stops offering a stale retry after authentication expires', async () => {
  const page = browser(), task = {id:'a',project:'a',title:'Task a',body:'',evidence:'[]',state:'failed'};
  let requests = 0;
  page.context.fetch = async url => {
    if (url.includes('task-runs?')) return ++requests === 1 ? response({error:'outage'},500) : response({error:'expired'},401);
    return response({});
  };
  await page.context.showTask(task);
  const body = page.node('detail-body');
  const retry = descendants(body).find(node => node.tagName === 'BUTTON' && node.textContent === '重试');
  assert.ok(retry);
  await assert.rejects(retry.handlers.click(), error => error.code === 'session_required');
  assert.equal(descendants(body).filter(node => node.tagName === 'BUTTON' && node.textContent === '重试').length, 0);
  await retry.handlers.click();
  assert.equal(requests, 2, 'the detached retry callback cannot bypass expired authentication');
});

test('history retry keeps one failure control across repeated outages', async () => {
  const page = browser(), task = {id:'a',project:'a',title:'Task a',body:'',evidence:'[]',state:'failed'};
  let requests = 0;
  page.context.fetch = async url => url.includes('task-runs?') && ++requests <= 2 ? response({error:'outage'},500) : response([]);
  await page.context.showTask(task);
  const body = page.node('detail-body');
  const retry = descendants(body).find(node => node.tagName === 'BUTTON' && node.textContent === '重试');
  assert.ok(retry); await retry.handlers.click();
  assert.equal(descendants(body).filter(node => node.tagName === 'BUTTON' && node.textContent === '重试').length, 1);
  await retry.handlers.click();
  assert.equal(descendants(body).filter(node => node.tagName === 'BUTTON' && node.textContent === '重试').length, 0);
  await retry.handlers.click();
  assert.equal(requests, 3, 'detached successful retry must not fetch again');
});

test('slow history retry ignores extra clicks and cannot reopen a closed task', async () => {
  const page = browser(), task = {id:'a', project:'a', title:'Task a', body:'', evidence:'[]', state:'failed'};
  let requests = 0, finish;
  page.context.fetch = async url => {
    if (url.includes('task-runs?')) {
      requests++;
      if (requests === 1) return response({error:'temporary outage'},500);
      return new Promise(resolve => {finish = () => resolve(response({runs:[{id:'old',task:'a',project:'a'}],has_more:false}));});
    }
    return response({state:'failed',config:{models:{}},result:{reason:'stale'}});
  };
  await page.context.showTask(task);
  const body = page.node('detail-body');
  const retry = descendants(body).find(node => node.tagName === 'BUTTON' && node.textContent === '重试');
  assert.ok(retry); const pending = retry.handlers.click(); const duplicate = retry.handlers.click();
  assert.equal(requests, 2, 'a pending retry cannot issue an extra request');
  page.context.closeTaskDetail();
  finish(); await Promise.all([pending, duplicate]);
  assert.equal(page.node('detail-dialog').open, false);
  assert.equal(descendants(body).filter(node => node.id === 'live-task-outcome').length, 0);
});

for (const changed of ['task', 'project']) {
  for (const status of [200, 500, 401]) {
    test(`stale history retry ${status} cannot mutate a newer ${changed} view`, async () => {
      const page = browser(), task = {id:'a',project:'a',title:'Task a',body:'',evidence:'[]',state:'failed'};
      let calls=0, finish;
      page.context.fetch = async url => {
        if (url.includes('task-runs?task=a')) {
          if (++calls === 1) return response({error:'outage'},500);
          return new Promise(resolve => {finish=()=>resolve(response(status===200?[]:{error:'stale failure'},status));});
        }
        if (url.includes('task-runs?task=b')) return response([]);
        return response({});
      };
      await page.context.showTask(task);
      const body=page.node('detail-body');
      const retry=descendants(body).find(node => node.tagName==='BUTTON' && node.textContent==='重试');
      const pending=retry.handlers.click();
      if(changed==='task') await page.context.showTask({...task,id:'b',title:'Task b'});
      else vm.runInContext('projectId="b"',page.context);
      const title=page.node('detail-title').textContent, children=[...body.children];
      finish(); await pending;
      assert.equal(page.node('detail-title').textContent,title);
      assert.deepEqual(body.children,children);
      assert.equal(page.node('toast').textContent,'');
    });
  }
}

function changeDetailLanguage(page, language = 'en') {
  Object.assign(page.context, {language: 'zh-CN', english: {}, translateStatic() {}});
  page.node('language-select').value = language;
  page.node('language-select').handlers.change();
  return page.context.lastAction;
}

for (const trigger of ['language', 'supplement']) {
  for (const remove of [false, true]) {
    test(`${trigger} detail rebuild preserves queue ${remove ? 'removal' : 'new selection'} and posts the draft`, async () => {
      const page = experiencePage(), task = fixtureTask('child', 'queued'), posts = [];
      let metadata = {...task, dependency: remove ? {dependency: 'parent'} : null, urgency: remove ? 1 : 0};
      page.context.fetch = async (url, options) => {
        if (options?.method === 'POST') {
          posts.push({url, body: JSON.parse(options.body)});
          if (url.endsWith('/task/revise')) metadata = {...metadata, state: 'deferred'};
          return response({saved: true});
        }
        if (url.includes('/task-runs?')) return response([]);
        if (url.includes('/state?')) return response({tasks: [fixtureTask('parent')]});
        return response(url.includes('id=parent&') ? fixtureTask('parent') : metadata);
      };
      const controls = await openExperienceTask(page, task);
      let form = queueForm(page);
      form.children[0].children[0].value = remove ? '' : 'parent';
      form.children[1].children[0].checked = !remove;
      if (trigger === 'language') await changeDetailLanguage(page);
      else {
        const supplement = supplementForm(controls);
        supplement.children[0].children[0].value = 'Additional requirement';
        supplement.onsubmit({preventDefault() {}}); await page.context.lastAction;
      }
      await new Promise(setImmediate);
      form = queueForm(page);
      assert.equal(form.children[0].children[0].value, remove ? '' : 'parent');
      assert.equal(form.children[1].children[0].checked, !remove);
      assert.equal(posts.filter(post => post.url.endsWith('/task/schedule')).length, 0);
      form.onsubmit({preventDefault() {}}); await page.context.lastAction;
      assert.deepEqual(posts.at(-1).body, {task: task.id, dependency: remove ? null : 'parent', urgency: remove ? 0 : 1});
    });
  }
}

for (const trigger of ['language', 'revision', 'periodic']) {
  for (const serverVisible of [false, true]) {
    test(`queue save rebases post-submit undo across ${trigger} rebuild (server visible: ${serverVisible})`, async () => {
      const page = experiencePage(), task = fixtureTask('child', 'queued'), posts = [];
      let metadata = {...task, dependency: null, urgency: 0}, acknowledge;
      vm.runInContext('safe=(fn,form)=>{lastAction=originalSafe(fn,form);return lastAction;}', page.context);
      page.context.fetch = async (url, options) => {
        if (url.endsWith('/task/schedule')) {
          const submitted = JSON.parse(options.body); posts.push(submitted);
          const commit = () => {metadata = {...metadata, dependency: submitted.dependency ? {dependency: submitted.dependency} : null, urgency: submitted.urgency};};
          if (posts.length > 1) {commit(); return response({saved: true});}
          if (serverVisible) commit();
          return new Promise(resolve => {acknowledge = () => {commit(); resolve(response({saved: true}));};});
        }
        if (url.endsWith('/task/revise')) {metadata = {...metadata, state: 'deferred'}; return response({saved: true});}
        if (url.includes('/task-runs?')) return response([]);
        if (url.includes('/state?')) return response({tasks: [fixtureTask('parent')]});
        return response(url.includes('id=parent&') ? fixtureTask('parent') : metadata);
      };
      await openExperienceTask(page, task);
      let form = queueForm(page);
      form.children[0].children[0].value = 'parent'; form.children[1].children[0].checked = true;
      form.onsubmit({preventDefault() {}}); const pending = page.context.lastAction;
      form.children[0].children[0].value = ''; form.children[1].children[0].checked = false;
      if (trigger === 'language') await changeDetailLanguage(page);
      if (trigger === 'revision') {
        const supplement = supplementForm(page.node('detail-body'));
        supplement.children[0].children[0].value = 'Rebuild during schedule save';
        supplement.onsubmit({preventDefault() {}}); await page.context.lastAction;
      }
      if (trigger === 'periodic') {
        metadata = {...metadata, state: 'deferred'};
        page.fireTimer(5000); await new Promise(setImmediate); await page.context.lastAction;
      }
      await new Promise(setImmediate);
      form = queueForm(page);
      assert.equal(form.children[0].children[0].value, ''); assert.equal(form.children[1].children[0].checked, false);
      assert.equal(form.children[2].disabled, true, 'logical task save remains pending in the rebuilt form');
      form.onsubmit({preventDefault() {}}); await page.context.lastAction;
      assert.equal(posts.length, 1, 'rebuilt form cannot issue a concurrent POST, even by programmatic submit');
      acknowledge(); await pending;
      assert.equal(form.children[2].disabled, false);
      await changeDetailLanguage(page, 'zh-CN'); await new Promise(setImmediate);
      form = queueForm(page);
      assert.equal(form.children[0].children[0].value, '', 'undo remains dirty against acknowledged parent');
      assert.equal(form.children[1].children[0].checked, false);
      form.onsubmit({preventDefault() {}}); await page.context.lastAction;
      assert.deepEqual(posts, [{task: 'child', dependency: 'parent', urgency: 1}, {task: 'child', dependency: null, urgency: 0}]);
      assert.equal(metadata.dependency, null); assert.equal(metadata.urgency, 0);
    });
  }
}

for (const navigation of ['close-reopen', 'other-task-return', 'project-return']) {
  test(`pending task save blocks duplicate POST but ends draft on ${navigation}`, async () => {
    const page = experiencePage(), task = fixtureTask('child', 'queued');
    let metadata = {...task, dependency: null, urgency: 0}, acknowledge, writes = 0;
    page.context.fetch = async (url, options) => {
      if (url.endsWith('/task/schedule')) {
        writes++;
        return new Promise(resolve => {acknowledge = () => {metadata = {...metadata, dependency: {dependency: 'parent'}, urgency: 1}; resolve(response({saved: true}));};});
      }
      if (url.includes('/task-runs?')) return response([]);
      if (url.includes('/state?')) return response({tasks: [fixtureTask('parent')]});
      return response(url.includes('id=other&') ? fixtureTask('other', 'queued') : metadata);
    };
    await openExperienceTask(page, task);
    let form = queueForm(page);
    form.children[0].children[0].value = 'parent'; form.children[1].children[0].checked = true;
    form.onsubmit({preventDefault() {}}); const pending = page.context.lastAction;
    if (navigation === 'other-task-return') await openExperienceTask(page, fixtureTask('other', 'queued'));
    else page.context.closeTaskDetail();
    if (navigation === 'project-return') vm.runInContext('projectId="b"', page.context);
    vm.runInContext('projectId="a"', page.context);
    await openExperienceTask(page, task); form = queueForm(page);
    assert.equal(form.children[0].children[0].value, '', 'new opening does not inherit an unsaved draft');
    assert.equal(form.children[1].children[0].checked, false);
    assert.equal(form.children[2].disabled, true);
    form.onsubmit({preventDefault() {}}); await page.context.lastAction;
    assert.equal(writes, 1);
    acknowledge(); await pending;
    assert.equal(form.children[2].disabled, false);
    assert.equal(form.children[0].children[0].value, '', 'old session acknowledgement does not restore its draft');
  });
}

test('a failed task save releases rebuilt controls and retains post-submit undo', async () => {
  const page = experiencePage(), task = fixtureTask('child', 'queued');
  let rejectSave, writes = 0;
  page.context.fetch = async (url, options) => {
    if (url.endsWith('/task/schedule')) {writes++; return new Promise((_resolve, reject) => {rejectSave = reject;});}
    if (url.includes('/task-runs?')) return response([]);
    if (url.includes('/state?')) return response({tasks: [fixtureTask('parent')]});
    return response(task);
  };
  await openExperienceTask(page, task);
  let form = queueForm(page);
  form.children[0].children[0].value = 'parent'; form.children[1].children[0].checked = true;
  form.onsubmit({preventDefault() {}}); const pending = page.context.lastAction;
  form.children[0].children[0].value = ''; form.children[1].children[0].checked = false;
  await changeDetailLanguage(page); await new Promise(setImmediate);
  rejectSave(Error('offline')); await assert.rejects(pending);
  form = queueForm(page); assert.equal(form.children[2].disabled, false);
  await changeDetailLanguage(page, 'zh-CN'); await new Promise(setImmediate);
  assert.equal(queueForm(page).children[0].children[0].value, '');
  assert.equal(queueForm(page).children[1].children[0].checked, false); assert.equal(writes, 1);
});

test('consecutive language rebuilds retain the draft while controls are still loading', async () => {
  const page = experiencePage(), task = fixtureTask('child', 'queued');
  let hold = false, release;
  page.context.fetch = async url => {
    if (url.includes('/task-runs?')) return response([]);
    if (url.includes('/state?')) return response({tasks: [fixtureTask('parent')]});
    if (hold && url.includes('id=child&')) { hold = false; return new Promise(resolve => {release = () => resolve(response(task));}); }
    return response(url.includes('id=parent&') ? fixtureTask('parent') : task);
  };
  await openExperienceTask(page, task);
  queueForm(page).children[0].children[0].value = 'parent';
  queueForm(page).children[1].children[0].checked = true;
  hold = true;
  await changeDetailLanguage(page);
  assert.equal(typeof release, 'function');
  await changeDetailLanguage(page, 'zh-CN'); await new Promise(setImmediate);
  release(); await new Promise(setImmediate);
  assert.equal(queueForm(page).children[0].children[0].value, 'parent');
  assert.equal(queueForm(page).children[1].children[0].checked, true);
});

test('dependency pages reach the 202nd old failed parent with bounded reads and retain edits across paging and rebuild', async () => {
  const page = experiencePage(), task = fixtureTask('child', 'queued'), requests = [], posts = [];
  const tasks = [task, ...Array.from({length: 200}, (_, i) => fixtureTask('visible-' + i, 'queued')), fixtureTask('old-failed-parent')];
  page.context.fetch = async (url, options) => {
    if (options?.method === 'POST') {posts.push(JSON.parse(options.body)); return response({saved: true});}
    if (url.includes('/task-runs?')) return response([]);
    const params = new URL(url, 'http://fixture.test').searchParams;
    if (url.includes('/state?')) {
      requests.push(url);
      assert.equal(params.get('project'), 'a'); assert.equal(params.get('limit'), '200');
      assert.equal(params.get('filter'), 'all'); assert.equal(params.get('system'), 'false'); assert.equal(params.get('sections'), 'core');
      const offset = Number(params.get('offset'));
      return response({tasks: tasks.slice(offset, offset + 200), pagination: {has_more: offset + 200 < tasks.length, total: tasks.length}});
    }
    return response(fixtureTask(params.get('id'), params.get('id') === 'child' ? 'queued' : 'failed'));
  };
  await openExperienceTask(page, task);
  let form = queueForm(page), select = form.children[0].children[0], pager = form.children[3];
  assert.equal(requests.length, 1, 'opening must not download every page');
  assert.equal(pager.children[0].disabled, true); assert.equal(pager.children[2].disabled, false);
  assert.ok(!select.children.some(option => option.value === 'child'));
  assert.ok(!select.children.some(option => option.value === 'old-failed-parent'));
  pager.children[2].handlers.click(); await page.context.lastAction;
  assert.equal(requests.length, 2); assert.equal(pager.children[2].disabled, true);
  select.value = 'old-failed-parent'; form.children[1].children[0].checked = true;
  pager.children[0].handlers.click(); await page.context.lastAction;
  assert.equal(select.value, 'old-failed-parent'); assert.equal(form.children[1].children[0].checked, true);
  assert.ok(select.children.length <= 202, 'pages replace candidates instead of accumulating the entire queue');
  await page.context.refresh();
  assert.equal(select.value, 'old-failed-parent');
  await changeDetailLanguage(page); await new Promise(setImmediate);
  form = queueForm(page); select = form.children[0].children[0];
  assert.equal(select.value, 'old-failed-parent', 'off-page draft is restored after translation');
  assert.equal(select.children.find(option => option.value === 'old-failed-parent').textContent, 'Task old-failed-parent');
  form.onsubmit({preventDefault() {}}); await page.context.lastAction;
  assert.deepEqual(posts, [{task: 'child', dependency: 'old-failed-parent', urgency: 1}]);
});

for (const navigation of ['stay', 'close', 'project', 'other-task']) {
  test(`pending dependency page preserves ${navigation} scope and edits; failed page can retry`, async () => {
    const page = experiencePage(), task = fixtureTask('child', 'queued');
    let release, fail = true, delayed = false, reads = 0;
    page.context.fetch = async url => {
      if (url.includes('/task-runs?')) return response([]);
      if (url.includes('/state?')) {
        reads++;
        if (url.includes('offset=200')) {
          if (fail) {fail = false; return response({error: 'offline'}, 503);}
          delayed = true; return new Promise(resolve => {release = () => resolve(response({tasks: [fixtureTask('late-parent')], pagination: {has_more: false}}));});
        }
        return response({tasks: [fixtureTask('parent'), fixtureTask('new-parent')], pagination: {has_more: true}});
      }
      return response(url.includes('id=other&') ? fixtureTask('other', 'queued') : task);
    };
    await openExperienceTask(page, task);
    const form = queueForm(page), select = form.children[0].children[0], pager = form.children[3];
    select.value = 'parent';
    pager.children[2].handlers.click(); await assert.rejects(page.context.lastAction);
    assert.equal(pager.children[2].disabled, false); assert.equal(select.value, 'parent');
    pager.children[2].handlers.click(); const pending = page.context.lastAction;
    await new Promise(setImmediate); assert.equal(delayed, true);
    pager.children[2].handlers.click(); await page.context.lastAction;
    assert.equal(reads, 3, 'double clicks do not issue overlapping page reads');
    select.value = 'new-parent'; form.children[1].children[0].checked = true;
    if (navigation === 'close') page.context.closeTaskDetail();
    if (navigation === 'project') {page.context.closeTaskDetail(); vm.runInContext('projectId="b"', page.context);}
    if (navigation === 'other-task') await openExperienceTask(page, fixtureTask('other', 'queued'));
    const before = page.node('detail-body').children.slice();
    release(); await pending;
    if (navigation === 'stay') {
      assert.equal(select.value, 'new-parent'); assert.equal(form.children[1].children[0].checked, true);
      assert.ok(select.children.some(option => option.value === 'late-parent'));
    } else {
      assert.deepEqual(page.node('detail-body').children, before);
      assert.ok(!select.children.some(option => option.value === 'late-parent'), 'late page cannot mutate obsolete controls');
      if (navigation === 'other-task') {
        assert.equal(queueForm(page).children[0].children[0].value, '');
        assert.equal(queueForm(page).children[1].children[0].checked, false);
      }
    }
  });
}

async function liveRetryPage() {
  const page = experiencePage(), task = fixtureTask('live-retry'), other = fixtureTask('other');
  Object.assign(page.context, {language: 'zh-CN', tasksForRetry: [task, other]});
  page.node('task-filter').value = 'all';
  vm.runInContext('state={...state,tasks:tasksForRetry,runs:[]};renderTasks()', page.context);
  let metadataReads = 0;
  const offline = response({error: 'Fixture offline'}, 503);
  let readMetadata = () => response(task), readHistory = () => response([]);
  page.context.fetch = async url => {
    if (url.includes('/task-runs?')) return readHistory();
    if (url.includes('/task?id=other&')) return response(other);
    assert.match(url, /\/task\?id=live-retry&/);
    metadataReads++;
    return readMetadata();
  };
  async function open(row) {
    buttonWith(page.node('tasks-list').children[row], '查看详情').handlers.click();
    await page.context.lastAction;
    await new Promise(setImmediate);
  }
  let now = 1700000000000;
  page.context.retryClock = () => now;
  vm.runInContext('Date.now=retryClock', page.context);
  await open(0);
  // After boot settles, the detail's first poll is the active 5-second timer.
  const backgroundTimers = new Set(page.timers.filter(timer => timer.delay !== 5000));
  readMetadata = () => offline;
  for (let attempt = 0; attempt < 2; attempt++) {
    now += 5000;
    page.fireTimer(5000);
    await new Promise(setImmediate);
  }
  const status = page.node('detail-live-status');
  assert.equal(status.hidden, false);
  assert.match(textOf(status), /详情可能不是最新/);
  return {
    page, status, open, offline,
    get metadataReads() { return metadataReads; },
    get pollDelays() { return page.timers.filter(timer => timer.active && !backgroundTimers.has(timer)).map(timer => timer.delay); },
    holdMetadata() { return new Promise(resolve => { readMetadata = () => new Promise(done => resolve(done)); }); },
    respondMetadata() { readMetadata = () => response(task); },
    holdHistory() { return new Promise(resolve => { readHistory = () => new Promise(done => resolve(done)); }); },
    clickRetry() {
      buttonWith(status, '重试').handlers.click();
      return page.context.lastAction;
    }
  };
}

test('live detail retry preserves stale feedback through failure until fresh history arrives', async () => {
  const f = await liveRetryPage(), copy = textOf(f.status);
  const started = f.holdMetadata(), reads = f.metadataReads;
  const retry = buttonWith(f.status, '重试');
  const failed = f.clickRetry();
  const finish = await started;
  assert.equal(f.status.hidden, false, '点击重试后，回包前仍显示详情可能不是最新');
  assert.equal(textOf(f.status), copy, '重试期间保留上次成功更新时间');
  assert.equal(retry.disabled, true);
  await retry.handlers.click();
  assert.equal(f.metadataReads, reads + 1, '重试进行中只发起一次请求');
  finish(f.offline);
  await failed;
  assert.equal(f.status.hidden, false);
  assert.equal(textOf(f.status), copy);
  assert.equal(buttonWith(f.status, '重试').disabled, false);
  assert.deepEqual(f.pollDelays, [20000]);

  f.respondMetadata();
  const historyStarted = f.holdHistory();
  const recovered = f.clickRetry();
  const finishHistory = await historyStarted;
  assert.equal(f.status.hidden, false, '只收到未变的任务元数据时仍等待运行记录');
  finishHistory(response({}));
  await recovered;
  assert.equal(f.status.hidden, false, '缺少运行记录的回包不算刷新成功');

  const validHistoryStarted = f.holdHistory();
  const successful = f.clickRetry();
  const finishValidHistory = await validHistoryStarted;
  finishValidHistory(response({runs: [], has_more: false}));
  await successful;
  assert.equal(f.status.hidden, true);
  assert.equal(buttonWith(f.status, '重试'), undefined);
  assert.deepEqual(f.pollDelays, [5000]);
});

for (const navigation of ['close', 'switch task']) {
  test(`live detail retry ignores an in-flight failure after ${navigation}`, async () => {
    const f = await liveRetryPage(), started = f.holdMetadata();
    const pending = f.clickRetry();
    const finish = await started;
    if (navigation === 'close') f.page.node('detail-dialog').handlers.cancel({preventDefault() {}});
    else await f.open(1);
    assert.equal(f.status.hidden, true);
    finish(f.offline);
    await pending;
    assert.equal(f.status.hidden, true, '旧重试失败不会恢复过期提示');
    assert.equal(f.page.node('detail-dialog').open, navigation !== 'close');
    if (navigation !== 'close') assert.equal(f.page.node('detail-title').textContent, 'Task other');
    assert.deepEqual(f.pollDelays, navigation === 'close' ? [] : [5000]);
  });
}

test('task detail shows confirmed reuse, invalidation and execution in both languages', async () => {
  const task = fixtureTask('recovery', 'queued');
  const recovery = {
    latest_run: {id: 'run-2', origin: 'manual_retry'}, pending: true,
    checkpoints: [{run: 'run-1', stage: 'planning', created: 1}],
    events: [
      {kind: 'stage_reused', stage: 'planning', from_run: 'run-1'},
      {kind: 'stage_invalidated', stage: 'review', reason: 'input_signature_changed', from_run: 'run-1'},
      {kind: 'stage_started', stage: 'review'},
    ],
  };
  const i18n = fs.readFileSync(path.join(__dirname, '../adaptive_rsi/web/i18n.js'), 'utf8');
  for (const lang of ['zh-CN', 'en']) {
    const page = revisionMetadataPage(task, {...task, recovery});
    page.context.localStorage.setItem('rsi-language', lang);
    vm.runInContext(i18n.slice(0, i18n.indexOf('const staticText =')), page.context);
    const controls = await openExperienceTask(page, task);
    const panel = descendants(controls).find(node => node.id === 'task-recovery');
    const text = descendants(panel).map(node => node.textContent).join(' ');
    assert.equal(panel.hidden, false);
    for (const expected of lang === 'zh-CN'
      ? ['手动重试', 'run-2', '已复用', 'run-1', '阶段输入签名已变化', '本轮实际执行起点', '待重新验证']
      : ['Manual retry', 'run-2', 'Reused', 'run-1', 'The stage input signature changed', 'First stage actually executed', 'Waiting to verify again']) {
      assert.ok(text.includes(expected), expected + ' appears in the task detail');
    }
  }
});

test('runless detail polling updates cancellation controls and preserves supplement drafts', async () => {
  const page = experiencePage(), task = fixtureTask('runless', 'queued');
  let metadata = task, reads = 0;
  page.context.fetch = async url => {
    if (url.includes('/task-runs?')) return response([]);
    if (url.includes('/state?')) return response({tasks: []});
    reads++; return response(metadata);
  };
  const controls = await openExperienceTask(page, task);
  const supplement = supplementForm(controls).children[0].children[0];
  supplement.value = 'Keep this unfinished supplement'; supplement.handlers.input();
  const before = page.node('detail-body').children.slice();
  page.fireTimer(5000); await new Promise(setImmediate);
  assert.deepEqual(page.node('detail-body').children, before, 'unchanged state retains the form nodes');
  assert.equal(supplement.value, 'Keep this unfinished supplement');
  const text = node => [node.textContent, ...(node.children || []).flatMap(text)];
  assert.ok(text(page.node('detail-body')).includes('取消任务'));
  metadata = {...task, state: 'cancelled'};
  page.node('detail-dialog').scrollTop = 42;
  page.fireTimer(5000); await new Promise(setImmediate);
  assert.equal(vm.runInContext('detailTask.state', page.context), 'cancelled');
  assert.ok(text(page.node('detail-body')).includes('基于当前输入重新检查'));
  assert.equal(text(page.node('detail-body')).includes('取消任务'), false);
  const updatedControls = page.node('detail-body').children.find(node => node.className === 'task-controls');
  assert.equal(supplementForm(updatedControls).children[0].children[0].value, supplement.value);
  assert.equal(page.node('detail-dialog').scrollTop, 42);
  assert.equal(page.timers.filter(timer => timer.active && timer.delay === 5000).length, 1, 'one live poll after rebuilding details');
  assert.ok(reads >= 4);
});

for (const dependency of ['draft-parent', '']) {
  test(`runless deferred-to-queued polling preserves queue edits (${dependency || 'remove dependency'})`, async () => {
    const page = experiencePage(), task = fixtureTask('runless', 'deferred'), posts = [], parentReads = [];
    let metadata = {...task, dependency: {dependency: 'saved-parent'}, urgency: dependency ? 0 : 1};
    page.context.fetch = async (url, options) => {
      if (url.endsWith('/task/schedule')) { posts.push(JSON.parse(options.body)); return response({saved: true}); }
      if (url.includes('/task-runs?')) return response([]);
      if (url.includes('/state?')) return response({tasks: metadata.state === 'deferred' ? [fixtureTask('draft-parent')] : []});
      const id = new URL(url, 'http://fixture.test').searchParams.get('id');
      if (id !== task.id) { parentReads.push(id); return response(fixtureTask(id)); }
      return response(metadata);
    };
    const controls = await openExperienceTask(page, task);
    const original = editorForm(controls, 'task-queue-editor');
    original.children[0].children[0].value = dependency;
    original.children[1].children[0].checked = !!dependency;
    metadata = {...metadata, state: 'queued', dependency: {dependency: 'new-server-parent'}};
    page.fireTimer(5000); await new Promise(setImmediate);
    await page.context.lastAction;
    const updated = page.node('detail-body').children.find(node => node.className === 'task-controls');
    const form = editorForm(updated, 'task-queue-editor');
    assert.notEqual(form, original, 'metadata transition rebuilds controls');
    assert.equal(form.children[0].children[0].value, dependency);
    assert.equal(form.children[1].children[0].checked, !!dependency);
    assert.ok(form.children[0].children[0].children.some(option => option.value === 'new-server-parent'), 'current server dependency remains available off-page');
    if (dependency) assert.ok(parentReads.includes(dependency), 'off-page draft dependency is restored as an option');
    form.onsubmit({preventDefault() {}}); await page.context.lastAction;
    assert.deepEqual(posts, [{task: task.id, dependency: dependency || null, urgency: dependency ? 1 : 0}]);
    assert.equal(page.timers.filter(timer => timer.active && timer.delay === 5000).length, 1);
  });
}

for (const failFirst of [false, true]) {
  test(`queue saves block overlapping submits and preserve later edits after ${failFirst ? 'failure' : 'success'}`, async () => {
    const page = experiencePage(), task = fixtureTask('child', 'queued'), posts = [];
    let acknowledge, metadata = {...task, urgency: 0};
    vm.runInContext('safe=(fn,form)=>{lastAction=originalSafe(fn,form);return lastAction;}', page.context);
    page.context.fetch = async (url, options) => {
      if (url.endsWith('/task/schedule')) {
        const body = JSON.parse(options.body); posts.push(body);
        return new Promise((resolve, reject) => {acknowledge = () => {
          if (failFirst && posts.length === 1) {reject(Error('offline')); return;}
          metadata = {...metadata, dependency: body.dependency ? {dependency: body.dependency} : null, urgency: body.urgency};
          resolve(response({saved: true}));
        };});
      }
      if (url.includes('/task-runs?')) return response([]);
      if (url.includes('/state?')) return response({tasks: [fixtureTask('parent')]});
      return response(metadata);
    };
    const controls = await openExperienceTask(page, task);
    const form = editorForm(controls, 'task-queue-editor');
    const dependency = form.children[0].children[0], urgency = form.children[1].children[0], submit = form.children[2];
    dependency.value = 'parent'; urgency.checked = true;
    form.onsubmit({preventDefault() {}}); const first = page.context.lastAction;
    assert.equal(submit.disabled, true);
    dependency.value = ''; urgency.checked = false;
    form.onsubmit({preventDefault() {}}); await page.context.lastAction;
    assert.equal(posts.length, 1, 'even a programmatic submit cannot overlap');
    acknowledge(); await first;
    assert.equal(submit.disabled, false, 'finally releases the button after success or failure');
    assert.equal(dependency.value, ''); assert.equal(urgency.checked, false);
    form.onsubmit({preventDefault() {}}); const later = page.context.lastAction;
    assert.deepEqual(posts[1], {task: 'child', dependency: null, urgency: 0}, 'later manual save uses the newer draft');
    acknowledge(); await later;
    assert.equal(metadata.dependency, null); assert.equal(metadata.urgency, 0);
    assert.equal(submit.disabled, false);
  });
}

for (const editTiming of ['after acknowledgement', 'during save']) {
  test(`queue save rebases drafts while preserving edits ${editTiming}`, async () => {
    const page = experiencePage(), task = fixtureTask('runless', 'deferred'), posts = [];
    let metadata = task, acknowledge;
    page.context.fetch = async (url, options) => {
      if (url.endsWith('/task/schedule')) {
        const submitted = JSON.parse(options.body); posts.push(submitted);
        return new Promise(resolve => { acknowledge = () => {
          metadata = {...metadata, dependency: {dependency: submitted.dependency}, urgency: submitted.urgency};
          resolve(response({saved: true}));
        }; });
      }
      if (url.includes('/task-runs?')) return response([]);
      if (url.includes('/state?')) return response({tasks: [fixtureTask('parent')]});
      return response(metadata);
    };
    const controls = await openExperienceTask(page, task);
    const form = editorForm(controls, 'task-queue-editor');
    const dependency = form.children[0].children[0], urgency = form.children[1].children[0];
    dependency.value = 'parent'; urgency.checked = true;
    form.onsubmit({preventDefault() {}});
    const pending = page.context.lastAction;
    await new Promise(setImmediate);
    if (editTiming === 'during save') { dependency.value = ''; urgency.checked = false; }
    acknowledge(); await pending;
    if (editTiming === 'after acknowledgement') { dependency.value = ''; urgency.checked = false; }
    assert.deepEqual(posts, [{task: task.id, dependency: 'parent', urgency: 1}]);
    assert.equal(dependency.value, '', 'acknowledgement keeps the newer selection');
    assert.equal(urgency.checked, false, 'acknowledgement keeps the newer urgency');
    metadata = {...metadata, state: 'queued'};
    page.fireTimer(5000); await new Promise(setImmediate);
    await page.context.lastAction;
    const updated = page.node('detail-body').children.find(node => node.className === 'task-controls');
    const rebuilt = editorForm(updated, 'task-queue-editor');
    assert.equal(rebuilt.children[0].children[0].value, '', 'returning to the opened value remains an unsaved edit after saving');
    assert.equal(rebuilt.children[1].children[0].checked, false);
  });
}

test('queue acknowledgement rebases a reopened editor before later undo and rebuild', async () => {
  const page = experiencePage(), task = fixtureTask('runless', 'deferred');
  let metadata = task, acknowledge;
  page.context.fetch = async (url, options) => {
    if (url.endsWith('/task/schedule')) {
      const submitted = JSON.parse(options.body);
      return new Promise(resolve => { acknowledge = () => {
        metadata = {...metadata, dependency: {dependency: submitted.dependency}, urgency: submitted.urgency};
        resolve(response({saved: true}));
      }; });
    }
    if (url.includes('/task-runs?')) return response([]);
    if (url.includes('/state?')) return response({tasks: [fixtureTask('parent')]});
    return response(metadata);
  };
  const controls = await openExperienceTask(page, task);
  const form = editorForm(controls, 'task-queue-editor');
  form.children[0].children[0].value = 'parent'; form.children[1].children[0].checked = true;
  form.onsubmit({preventDefault() {}}); const pending = page.context.lastAction;
  await new Promise(setImmediate);
  page.context.closeTaskDetail();
  await openExperienceTask(page, task);
  acknowledge(); await pending;
  const reopened = queueForm(page);
  reopened.children[0].children[0].value = ''; reopened.children[1].children[0].checked = false;
  metadata = {...metadata, state: 'queued'};
  page.fireTimer(5000); await new Promise(setImmediate); await page.context.lastAction;
  const rebuilt = queueForm(page);
  assert.equal(rebuilt.children[0].children[0].value, '');
  assert.equal(rebuilt.children[1].children[0].checked, false);
});

for (const navigation of ['close', 'project', 'other-task']) {
  test(`a queue save acknowledgement cannot affect ${navigation} navigation`, async () => {
    const page = experiencePage(), task = fixtureTask('runless', 'deferred');
    let acknowledge, refreshes = 0;
    page.context.refresh = async () => { refreshes++; };
    page.context.fetch = async (url, options) => {
      if (url.endsWith('/task/schedule')) return new Promise(resolve => { acknowledge = () => resolve(response({saved: true})); });
      if (url.includes('/task-runs?')) return response([]);
      if (url.includes('/state?')) return response({tasks: [fixtureTask('parent')]});
      return response(url.includes('id=other&') ? fixtureTask('other', 'queued') : task);
    };
    const controls = await openExperienceTask(page, task);
    const form = editorForm(controls, 'task-queue-editor');
    form.children[0].children[0].value = 'parent';
    form.children[1].children[0].checked = true;
    form.onsubmit({preventDefault() {}});
    const pending = page.context.lastAction;
    await new Promise(setImmediate);
    if (navigation === 'close') page.context.closeTaskDetail();
    if (navigation === 'project') { page.context.closeTaskDetail(); vm.runInContext('projectId="b"', page.context); }
    if (navigation === 'other-task') await openExperienceTask(page, fixtureTask('other', 'queued'));
    const before = page.node('detail-body').children.slice(), toast = page.node('toast').textContent;
    acknowledge(); await pending;
    assert.deepEqual(page.node('detail-body').children, before);
    assert.equal(refreshes, 0, 'obsolete save does not refresh the new context');
    assert.equal(page.node('toast').textContent, toast, 'obsolete save does not announce success in the new context');
    if (navigation === 'other-task') {
      const other = queueForm(page);
      assert.equal(other.children[0].children[0].value, '');
      assert.equal(other.children[1].children[0].checked, false);
    }
  });
}

for (const scenario of ['success', 'write failure', 'refresh failure', 'refresh failure with undo',
  'refresh timeout', 'discarded refresh', 'refresh failure after reopen', 'refresh failure after switching task',
  'write failure after reopen', 'write failure after switching task']) {
  test(`queue submit separates confirmed saves from ${scenario}`, async t => {
    const page = experiencePage({realRefresh: true}), posts = [];
    page.context.location.hash = '';
    page.context.language = 'zh-CN';
    const task = {...fixtureTask('child', 'queued'), updated: 1}, other = fixtureTask('other', 'queued');
    const candidates = [fixtureTask('parent'), fixtureTask('second-parent')];
    let metadata = task, finishWrite, finishRefresh, refreshes = 0, detailReads = 0;
    const writeFails = scenario.startsWith('write failure');
    vm.runInContext('safe=(fn,form)=>{lastAction=originalSafe(fn,form);return lastAction;}', page.context);
    page.context.fetch = async (url, options) => {
      const {pathname, searchParams} = new URL(url, 'http://fixture.test');
      if (pathname === '/api/task/schedule') {
        const submitted = JSON.parse(options.body);
        posts.push(submitted);
        return new Promise(resolve => {finishWrite = () => {
          if (writeFails) return resolve(response({error: 'schedule write rejected'}, 400));
          metadata = {...metadata, updated: metadata.updated + 1, urgency: submitted.urgency,
            dependency: submitted.dependency ? {dependency: submitted.dependency} : null};
          resolve(response({saved: true}));
        };});
      }
      if (pathname === '/api/state') {
        if (searchParams.get('limit') === '200') return response({tasks: candidates});
        refreshes++;
        return new Promise((resolve, reject) => {
          options.signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), {once: true});
          finishRefresh = (fails = false) => resolve(fails
            ? response({error: 'state read failed'}, 503)
            : response({...snapshot(), selected_project: 'a', tasks: [metadata]}));
        });
      }
      if (pathname === '/api/task-runs') return response([]);
      if (pathname === '/api/task') {
        const id = searchParams.get('id');
        if (id === task.id) {detailReads++; return response(metadata);}
        return response(candidates.find(candidate => candidate.id === id) || other);
      }
      return response([]);
    };
    const submitQueue = () => {
      const form = queueForm(page), button = buttonWith(form, '保存排队设置');
      assert.equal(button.type, 'submit');
      assert.equal(button.disabled, false);
      // The VM has no default click actions. A submit button dispatches its form's submit event.
      form.onsubmit({submitter: button, preventDefault() {}});
      return page.context.lastAction;
    };
    const fields = () => {
      const form = queueForm(page);
      return [form.children[0].children[0], form.children[1].children[0]];
    };
    const values = () => fields().map(field => field.type === 'checkbox' ? field.checked : field.value);
    const navigate = async () => {
      if (scenario.endsWith('reopen')) page.context.closeTaskDetail();
      await openExperienceTask(page, scenario.endsWith('reopen') ? task : other);
      page.context.toast('当前详情提示');
    };
    await openExperienceTask(page, task);
    fields()[0].value = 'parent'; fields()[1].checked = true;
    const submitted = submitQueue();
    if (writeFails && scenario.includes('after')) await navigate();
    finishWrite();
    if (!writeFails) {
      await waitFor(() => finishRefresh);
      if (scenario.includes('after')) await navigate();
      if (scenario.endsWith('with undo')) fields()[1].checked = false;
      if (scenario === 'discarded refresh') vm.runInContext('view="settings"', page.context);
      if (scenario === 'refresh timeout') page.fireTimer(15000);
      else finishRefresh(scenario.startsWith('refresh failure'));
    }
    await submitted;
    const notice = page.node('detail-live-status'), toast = page.node('toast');
    const error = queueForm(page).querySelector('[data-form-error]');
    t.diagnostic(JSON.stringify({posts: posts.length, refreshes, saved: metadata.urgency === 1,
      toast: toast.textContent, formError: error?.textContent, retry: !notice.hidden}));
    assert.deepEqual(posts, [{task: task.id, dependency: 'parent', urgency: 1}]);
    assert.equal(refreshes, writeFails ? 0 : 1);
    assert.equal(buttonWith(queueForm(page), '保存排队设置').disabled, false);
    if (scenario.includes('after')) {
      assert.equal(toast.textContent, '当前详情提示');
      assert.equal(notice.hidden, true);
      assert.equal(error, undefined);
      return;
    }
    if (writeFails) {
      assert.equal(metadata, task);
      assert.equal(error?.textContent, '操作未完成，请稍后重试。');
      assert.equal(toast.className, 'error');
      assert.equal(notice.hidden, true);
      assert.deepEqual(values(), ['parent', true]);
      return;
    }
    assert.equal(toast.textContent, '排队设置已保存');
    assert.equal(toast.className, '');
    assert.equal(error, undefined);
    if (scenario === 'success') assert.equal(page.node('connection').textContent, '已连接');
    if (scenario === 'refresh timeout') assert.equal(page.node('connection').textContent, '连接超时');
    if (scenario === 'discarded refresh') assert.equal(vm.runInContext('state.tasks', page.context), undefined);
    if (!scenario.startsWith('refresh failure')) {
      assert.equal(notice.hidden, true);
      assert.deepEqual(values(), ['parent', true]);
      return;
    }
    assert.equal(notice.hidden, false);
    assert.match(notice.children[0].textContent, /实时刷新中断/);
    const readsBeforeRetry = detailReads, undo = scenario.endsWith('with undo');
    if (undo) metadata = {...metadata, dependency: {dependency: 'second-parent'}, updated: 3};
    buttonWith(notice, '重试').handlers.click();
    await page.context.lastAction;
    await new Promise(setImmediate);
    assert.ok(detailReads > readsBeforeRetry);
    assert.equal(posts.length, 1, 'detail recovery only reads');
    assert.equal(notice.hidden, true);
    assert.deepEqual(values(), [undo ? 'second-parent' : 'parent', !undo]);
    if (undo) {
      finishRefresh = null;
      const later = submitQueue();
      assert.deepEqual(posts[1], {task: task.id, dependency: 'second-parent', urgency: 0});
      finishWrite();
      await waitFor(() => finishRefresh);
      finishRefresh();
      await later;
      assert.equal(metadata.urgency, 0);
      assert.equal(toast.textContent, '排队设置已保存');
    }
  });
}

test('runless metadata rebuilding accepts server queue changes for untouched fields', async () => {
  const page = experiencePage(), task = fixtureTask('runless', 'deferred');
  let metadata = task;
  page.context.fetch = async url => {
    if (url.includes('/task-runs?')) return response([]);
    if (url.includes('/state?')) return response({tasks: []});
    return response(url.includes('id=server-parent&') ? fixtureTask('server-parent') : metadata);
  };
  await openExperienceTask(page, task);
  metadata = {...task, state: 'queued', dependency: {dependency: 'server-parent'}, urgency: 1};
  page.fireTimer(5000); await new Promise(setImmediate);
  await page.context.lastAction;
  const controls = page.node('detail-body').children.find(node => node.className === 'task-controls');
  const form = editorForm(controls, 'task-queue-editor');
  assert.equal(form.children[0].children[0].value, 'server-parent');
  assert.equal(form.children[1].children[0].checked, true);
});

test('runless terminal transition does not restore inapplicable queue controls', async () => {
  const page = experiencePage(), task = fixtureTask('runless', 'deferred');
  let metadata = task, candidateReads = 0;
  page.context.fetch = async url => {
    if (url.includes('/task-runs?')) return response([]);
    if (url.includes('/state?')) { candidateReads++; return response({tasks: [fixtureTask('draft-parent')]}); }
    return response(metadata);
  };
  const controls = await openExperienceTask(page, task);
  const form = editorForm(controls, 'task-queue-editor');
  form.children[0].children[0].value = 'draft-parent';
  form.children[1].children[0].checked = true;
  metadata = {...task, state: 'cancelled'};
  page.fireTimer(5000); await new Promise(setImmediate);
  await page.context.lastAction;
  const updated = page.node('detail-body').children.find(node => node.className === 'task-controls');
  const text = node => [node.textContent, ...(node.children || []).flatMap(text)];
  assert.equal(vm.runInContext('detailTask.state', page.context), 'cancelled');
  assert.equal(text(updated).includes('保存排队设置'), false);
  assert.ok(text(updated).includes('基于当前输入重新检查'));
  assert.equal(candidateReads, 1, 'terminal controls do not load queue candidates');
});

for (const navigation of ['close', 'project', 'other-task']) {
  test(`a runless detail poll cannot overwrite ${navigation} navigation`, async () => {
    const page = experiencePage(), task = fixtureTask('runless', 'queued');
    let polling = false, release;
    page.context.fetch = async url => {
      if (url.includes('/task-runs?')) return response([]);
      if (url.includes('/state?')) return response({tasks: []});
      if (polling && url.includes('id=runless&')) return new Promise(resolve => { release = () => resolve(response({...task, state: 'cancelled'})); });
      return response(url.includes('id=other&') ? fixtureTask('other') : task);
    };
    await openExperienceTask(page, task);
    polling = true; page.fireTimer(5000); await new Promise(setImmediate);
    if (navigation === 'close') page.node('detail-dialog').close();
    if (navigation === 'project') vm.runInContext('projectId="b"', page.context);
    if (navigation === 'other-task') await openExperienceTask(page, fixtureTask('other'));
    const before = page.node('detail-body').children.slice();
    release(); await new Promise(setImmediate);
    assert.deepEqual(page.node('detail-body').children, before);
    assert.equal(page.node('detail-dialog').open, navigation !== 'close');
    assert.equal(vm.runInContext('detailTask?.id', page.context), navigation === 'close' ? undefined : navigation === 'other-task' ? 'other' : 'runless');
  });
}

for (const entry of ['notification', 'deep-link']) {
  for (const stage of ['refresh', 'metadata']) {
    for (const navigation of ['project', 'round-trip', 'other-task', 'view', 'new-notification', 'unchanged']) {
      test(`${entry} loading during ${stage} preserves ${navigation} navigation`, async () => {
        const page = experiencePage({navigation: true}), task = fixtureTask('old');
        page.context.window.RSIDesktop = {};
        let release, refreshCalls = 0, metadataCalls = 0;
        const refreshGate = stage === 'refresh' ? new Promise(resolve => { release = resolve; }) : Promise.resolve();
        page.context.refresh = () => ++refreshCalls <= 2 ? refreshGate : Promise.resolve();
        page.context.fetch = async url => {
          if (url.includes('/task-runs?')) return response([]);
          if (url.includes('/task?id=old&') && ++metadataCalls === 1 && stage === 'metadata') {
            return new Promise(resolve => { release = () => resolve(response(task)); });
          }
          return response(url.includes('id=other&') ? fixtureTask('other') : task);
        };
        if (entry === 'notification') page.notify({id: task.id, task: task.id, project: task.project});
        else {
          page.context.location.hash = '#project=a&task=old';
          page.context.window.RSIExperience.refreshed();
        }
        const pending = page.context.lastAction;
        await new Promise(setImmediate);
        assert.equal(typeof release, 'function');
        const switchTo = project => { page.node('project-select').value = project; page.node('project-select').handlers.change(); };
        if (navigation === 'project' || navigation === 'round-trip') {
          switchTo('b');
          if (navigation === 'round-trip') switchTo('a');
        } else if (navigation === 'other-task') await openExperienceTask(page, fixtureTask('other'));
        else if (navigation === 'view') page.context.showView('settings');
        else if (navigation === 'new-notification') {
          page.notify({task: 'other', project: 'a'});
          await page.context.lastAction;
        }
        release(); await pending; await new Promise(setImmediate);
        const hasTask = ['other-task', 'new-notification', 'unchanged'].includes(navigation);
        assert.equal(page.node('detail-dialog').open || false, hasTask);
        if (hasTask) assert.equal(page.node('detail-title').textContent, navigation === 'unchanged' ? 'Task old' : 'Task other');
        assert.equal(vm.runInContext('projectId', page.context), navigation === 'project' ? 'b' : 'a');
        if (stage === 'refresh' && navigation !== 'unchanged') assert.equal(metadataCalls, 0, 'obsolete navigation must stop before requesting old metadata');
      });
    }
  }
}

test('an urgency-only save preserves an off-page dependency; explicit removal still clears it', async () => {
  const page = experiencePage(), task = fixtureTask('child', 'queued'), posts = [];
  page.context.fetch = async (url, options) => {
    if (url.endsWith('/task/schedule')) {
      posts.push(JSON.parse(options.body));
      return response({saved: true});
    }
    if (url.includes('/task-runs?')) return response([]);
    if (url.includes('/state?')) return response({
      tasks: Array.from({length: 200}, (_, i) => fixtureTask('visible-' + i, 'queued')),
      pagination: {has_more: true}
    });
    if (url.includes('id=outside-page&')) return response(fixtureTask('outside-page'));
    return response({...task, dependency: {dependency: 'outside-page'}, urgency: 0});
  };
  const controls = await openExperienceTask(page, task);
  const form = editorForm(controls, 'task-queue-editor');
  const select = form.children[0].children[0], urgency = form.children[1].children[0];
  assert.equal(select.value, 'outside-page');
  assert.equal(select.children.find(option => option.value === 'outside-page').textContent, 'Task outside-page');
  urgency.checked = true;
  form.onsubmit({preventDefault() {}}); await page.context.lastAction;
  assert.deepEqual(posts[0], {task: 'child', dependency: 'outside-page', urgency: 1});
  select.value = '';
  form.onsubmit({preventDefault() {}}); await page.context.lastAction;
  assert.deepEqual(posts[1], {task: 'child', dependency: null, urgency: 1});
});

for (const actionKind of ['retry', 'supplement']) {
  for (const navigation of ['close', 'project', 'other-task', 'round-trip']) {
    for (const delayedStage of ['mutation', 'metadata']) {
      test(`${actionKind} completion cannot reopen old details after ${navigation} during ${delayedStage}`, async () => {
        const page = experiencePage(), task = fixtureTask(), posts = [];
        let release, actionStarted = false;
        page.context.fetch = async (url, options) => {
          if (options?.method === 'POST') {
            actionStarted = true; posts.push(JSON.parse(options.body));
            if (delayedStage === 'mutation') return new Promise(resolve => { release = () => resolve(response({saved: true})); });
            return response({saved: true});
          }
          if (url.includes('/task-runs?')) return response([]);
          if (actionStarted && url.includes('id=child&') && delayedStage === 'metadata') {
            return new Promise(resolve => { release = () => resolve(response(task)); });
          }
          return response(url.includes('id=other&') ? fixtureTask('other') : task);
        };
        const controls = await openExperienceTask(page, task);
        if (actionKind === 'retry') controls.children.find(node => node.textContent === '基于当前输入重新检查').handlers.click();
        else {
          const form = supplementForm(controls);
          form.children[0].children[0].value = 'More requirements';
          form.onsubmit({preventDefault() {}});
        }
        const pending = page.context.lastAction;
        await new Promise(setImmediate);
        assert.equal(typeof release, 'function');
        if (navigation === 'other-task') await openExperienceTask(page, fixtureTask('other'));
        else {
          page.context.closeTaskDetail();
          if (navigation !== 'close') vm.runInContext('projectId="b"', page.context);
          if (navigation === 'round-trip') vm.runInContext('projectId="a"', page.context);
        }
        release(); await pending;
        assert.equal(posts.length, 1);
        assert.equal(page.node('detail-dialog').open, navigation === 'other-task');
        if (navigation === 'other-task') assert.equal(page.node('detail-title').textContent, 'Task other');
      });
    }
  }
  test(`${actionKind} completion refreshes details when the original task is still open`, async () => {
    const page = experiencePage(), task = fixtureTask();
    let revised = false;
    page.context.fetch = async (url, options) => {
      if (options?.method === 'POST') { revised = true; return response({saved: true}); }
      if (url.includes('/task-runs?')) return response([]);
      return response({...task, title: revised ? 'Updated task' : task.title});
    };
    const controls = await openExperienceTask(page, task);
    if (actionKind === 'retry') controls.children.find(node => node.textContent === '基于当前输入重新检查').handlers.click();
    else {
      const form = supplementForm(controls);
      form.children[0].children[0].value = 'More requirements';
      form.onsubmit({preventDefault() {}});
    }
    await page.context.lastAction;
    assert.equal(page.node('detail-dialog').open, true);
    assert.equal(page.node('detail-title').textContent, 'Updated task');
  });
}

for (const draftWeight of [1, 3]) {
  test(`settings acknowledgement rebases after A-B-A and preserves newer weight ${draftWeight}`, async () => {
    const page = browser(), field = page.node('weight'), posts = [];
    Object.assign(field, {type: 'number', dataset: {path: 'schedule.weight'}});
    page.document.querySelectorAll = selector => selector === '[data-path]' ? [field] : [];
    page.node('settings-form').querySelectorAll = selector => ['input,textarea,select', '[data-path]'].includes(selector) ? [field] : [];
    page.node('config-scope').value = 'project'; page.node('schedule-mode').value = 'inherit';
    page.node('work-start').value = '0'; page.node('work-end').value = '24'; page.node('checks-json').value = '[]';
    const config = {schedule: {weight: 1, working_hours: [0, 24]}, github: {labels: []}, checks: []};
    page.context.initialState.projects.forEach(project => { project.config = structuredClone(config); });
    // Minimal renderer retains the production draft restore and project-switch handlers.
    vm.runInContext(`view="settings";render=()=>{if(!settingsBaseline){
      settingsBaseline=structuredClone(currentProject().config);settingsContext=settingsKey();
      settingsModes.set(settingsBaseline,"inherit");$("weight").value=String(settingsBaseline.schedule.weight);
      settingsClean.set(settingsContext,JSON.stringify(settingsValues()));restoreSettingsDraft();
    }};renderSettings=()=>{settingsBaseline=null;render();};render();`, page.context);
    let release;
    page.context.refresh = async () => {};
    page.context.fetch = async (_url, options) => {
      const post = JSON.parse(options.body); posts.push(post);
      if (posts.length === 1) return new Promise(resolve => { release = () => resolve(response({config: {...config, schedule: {...config.schedule, weight: 2}}})); });
      return response({config: {...config, schedule: {...config.schedule, weight: draftWeight}}});
    };
    field.value = '2'; page.input('weight', 'settings-form');
    const pending = page.submit('settings-form');
    page.node('project-select').value = 'b'; page.node('project-select').handlers.change();
    field.value = '4'; page.input('weight', 'settings-form');
    page.node('project-select').value = 'a'; page.node('project-select').handlers.change();
    field.value = String(draftWeight); page.input('weight', 'settings-form');
    release(); await pending;
    assert.equal(field.value, String(draftWeight));
    assert.equal(vm.runInContext('settingsBaseline.schedule.weight', page.context), 2);
    assert.equal(vm.runInContext('draftStore.get("settings","a").values.find(v=>v.path==="schedule.weight").baselineValue', page.context), 2);
    assert.equal(vm.runInContext('settingsDrafts.get("b").values[0].value', page.context), '4');
    await page.submit('settings-form');
    assert.deepEqual(posts[1], {project: 'a', values: {schedule: {weight: draftWeight}}, inherit: ['schedule.light_minutes','schedule.issues_minutes','sources.inspection','sources.issues']});
  });
}

test('an ordinary settings save accepts canonical response values and finishes visibly saved', async () => {
  const page = experiencePage(), field = page.node('weight');
  Object.assign(field, {type: 'number', value: '2.0', dataset: {path: 'schedule.weight'}});
  page.context.language = 'zh-CN';
  page.node('config-scope').value = 'project'; page.node('schedule-mode').value = 'inherit';
  page.node('work-start').value = '0'; page.node('work-end').value = '24'; page.node('checks-json').value = '[]';
  page.document.querySelectorAll = selector => selector === '[data-path]' ? [field] : [];
  page.node('settings-form').querySelectorAll = selector => ['input,textarea,select', '[data-path]'].includes(selector) ? [field] : [];
  vm.runInContext('view="settings";settingsContext="a";settingsBaseline={schedule:{weight:1,working_hours:[0,24]},github:{labels:[]},checks:[]}', page.context);
  let rerenders = 0;
  page.context.renderSettings = () => {
    rerenders++;
    field.value = '2';
    vm.runInContext('settingsClean.set("a",JSON.stringify(settingsValues()))', page.context);
  };
  page.context.fetch = async () => response({saved: true, config: {schedule: {weight: 2}}});
  await page.submit('settings-form');
  assert.equal(rerenders, 1, 'unchanged submitted input must accept the canonical response');
  assert.equal(page.node('save-note').dataset.state, 'saved');
  assert.match(page.node('save-note').textContent, /设置已保存/);
});

test('an active run stopping error explains when retry and supplement become available', async () => {
  const page = browser();
  page.context.fetch = async () => response({error: 'Wait for the active run to finish stopping before retrying or supplementing this task'}, 400);
  await assert.rejects(page.context.api('retry', {task: 'child'}), /任务仍在停止中，请等当前运行结束后再重试或补充需求。/);
});

function modelScopePage(savedDrafts = new Map(), {connections=false,renderRoutes=false} = {}) {
  const page=browser(new Map(),connections?({document,window})=>{
    window.scrollTo=()=>{};
    const buttons=(attribute,values)=>values.map(value=>{
      const button=document.getElementById('model-test-'+attribute+'-'+value);button.dataset[attribute]=value;return button;
    });
    const selectors={
      '[data-view]':buttons('view',['models','overview']),
      '[data-settings-scope]':buttons('settingsScope',['project','global']),
      '.view':['models','overview'].map(value=>document.getElementById('view-'+value))
    };
    document.querySelectorAll=selector=>selectors[selector]||[];
  }:null),posts=[],globals={planning:{provider:'ollama',model:'scope-coder',effort:'medium',fallback:null}},overrides=new Map([['a',structuredClone(globals)],['b',{}]]);
  let release,held=false,holdNext=false,probeFailure=false;
  const effective=project=>({...structuredClone(globals),...structuredClone(overrides.get(project)||{})});
  const providers=[{id:'ollama',name:'Ollama',protocol:'ollama',health:{},catalog:{models:[{id:'scope-coder',name:'Scope coder'}]}}];
  if(connections)providers.push({id:'openai',name:'OpenAI',health:{},catalog:{models:[{id:'other-coder',name:'Other coder'}]}});
  const modelSnapshot=project=>({project,models:effective(project),global_models:structuredClone(globals),overrides:structuredClone(overrides.get(project)||{}),providers:structuredClone(providers)});
  page.context.english={};page.context.window.addEventListener=()=>{};
  if(!connections)Object.assign(page.context.location,{href:'http://localhost/#modelTab=roles',hash:'#modelTab=roles'});
  const tabs=(connections?['providers','roles']:['roles']).map(name=>{
    const tab=page.node('model-tab-'+name);tab.dataset.mcTab=name;tab.parentElement=page.node('model-tabs');return tab;
  });
  const querySelectorAll=page.document.querySelectorAll;
  page.document.querySelectorAll=selector=>selector==='[data-mc-tab]'?tabs:querySelectorAll(selector);
  if(connections){
    page.document.body=page.node('body');
    page.node('config-scope').value='project';
    page.node('mc-scope').querySelector=()=>page.node('model-test-project-option');
    page.node('toast').hidden=true;
    page.context.renderNavigation=()=>{};
    page.context.safe=fn=>{page.context.lastAction=page.context.originalSafe(fn);return page.context.lastAction;};
  }
  for(const id of ['view-models','mc-provider-list','mc-model-list','mc-role-list','mc-extra-role-list'])page.node(id).removeAttribute=()=>{};
  page.node('mc-probe-effort').querySelector=()=>page.node('mc-probe-effort').children[0];
  page.context.window.RSIDraftStore={get:(_type,key)=>structuredClone(savedDrafts.get(key)),set:(_type,key,value)=>savedDrafts.set(key,structuredClone(value)),remove:(_type,key)=>savedDrafts.delete(key)};
  const probeSignals=[];
  page.context.api=async(path,body,options={})=>{
    if(body){posts.push({path,body:structuredClone(body)});if(path==='model-center/probe')probeSignals.push(options.signal);if(holdNext){holdNext=false;held=true;await new Promise(resolve=>{release=resolve;});held=false;}}
    if(path==='model-center/routes'){
      overrides.set(body.project,Object.fromEntries(Object.entries(body.models).filter(([role,route])=>!body.inherit?.includes(role)&&JSON.stringify(route)!==JSON.stringify(globals[role]))));
      return {saved:true,models:effective(body.project)};
    }
    if(path==='model-center/probe'){if(probeFailure)throw Object.assign(new Error('Probe failed'),{code:probeFailure});return {calls:[{tokens:1}]};}
    if(path.startsWith('model-center'))return modelSnapshot(path.includes('?')?decodeURIComponent(path.split('=')[1]):null);
    throw new Error('Unexpected model request '+path);
  };
  page.context.refresh=async()=>{};
  if(renderRoutes){
    Object.assign(providers[0].catalog.models[0],{enabled:true,efforts:['low','medium','high']});
    providers[1].catalog.models[0].enabled=true;
    for(const role of ['analysis','implementation','review','evolution'])globals[role]=structuredClone(globals.planning);
    for(const id of ['mc-fallback-provider','mc-fallback-model'])page.node(id).tagName='SELECT';
    for(const id of ['mc-advanced-effort','mc-fallback-effort'])page.node(id).querySelector=()=>page.node(id).children[0];
    page.context.history={state:null};
  }
  const modelSource=fs.readFileSync(path.join(__dirname,'../adaptive_rsi/web/model-center.js'),'utf8');
  // Keep production loading, saving, draft persistence and event handlers.
  const stubRendering=renderRoutes?'':`${connections?'':'render='}renderRoles=()=>{updateDirty();persistRouteDraft();};`;
  const instrumented=modelSource.replace('  init();',`  ${stubRendering}
  window.modelScopeTest={openProbe:()=>openProbe(data.providers[0],data.providers[0].catalog.models[0]),otherProbe:()=>openProbe({id:'ollama',name:'Ollama'},{id:'other-coder',name:'Other coder'}),edit:effort=>{routes().planning.effort=effort;renderRoles();},draft:()=>structuredClone(routes())};
  init();`);
  vm.runInContext(instrumented,page.context);
  return {...page,posts,globals,overrides,savedDrafts,probeSignals,
    async show(project){page.context.window.RSIModelCenter.show(project,true);await page.context.lastAction;},
    click(id){page.node(id).handlers.click();return page.context.lastAction;},
    edit(effort){page.context.window.modelScopeTest.edit(effort);},
    draft(){return page.context.window.modelScopeTest.draft();},
    openProbe(){page.context.window.modelScopeTest.openProbe();},
    otherProbe(){page.context.window.modelScopeTest.otherProbe();},
    hold(){holdNext=true;},failProbe(code='probe_failed'){probeFailure=code;},release(){assert(held);release();}
  };
}

async function providerRemovalPage(){
  const page=modelScopePage(new Map(),{connections:true}),requests=[],removed=new Set();
  const api=page.context.api;
  page.context.api=async(path,body,options)=>{
    if(path==='model-center/remove'){
      const result=await new Promise((resolve,reject)=>requests.push({body:structuredClone(body),resolve,reject}));
      if(result?.removed)removed.add(`${body.project}:${body.provider}`);
      return result;
    }
    const result=await api(path,body,options);
    if(!body)result.providers=result.providers
      .map((provider,index)=>({...provider,id:`fixture-${index}`,name:`Fixture ${index}`}))
      .filter(provider=>!removed.has(`${result.project}:${provider.id}`));
    return result;
  };
  page.context.history={state:null};
  const navigate=async(project)=>{
    page.context.location.hash=`#view=models&project=${project}&scope=project&modelTab=providers`;
    page.context.location.href='http://localhost/'+page.context.location.hash;
    page.windowListeners.get('hashchange')();
    await page.context.lastAction;
    await new Promise(setImmediate);
  };
  await navigate('a');
  return {...page,requests,navigate,
    confirm(value){
      const box=page.document.body.children.find(node=>node.className==='confirm-dialog'&&node.open);
      box.children.at(-1).children[value?1:0].handlers.click();
    },
    provider(name){page.node('mc-provider-list').children.find(button=>button.attributes['aria-label']===name).handlers.click();},
    project(id){page.node('project-select').value=id;page.node('project-select').handlers.change();return page.context.lastAction;},
    remove(){return page.click('mc-remove-provider');},
    feedback(){return page.node('mc-feedback').textContent;}
  };
}

const providerRemovalTransitions={
  'provider switch':page=>page.provider('Fixture 1'),
  'project switch':page=>page.project('b'),
  'history back':page=>page.navigate('b')
};

for(const [name,transition] of Object.entries(providerRemovalTransitions))test(`model provider removal discards a pending confirmation after ${name}`,async()=>{
  const page=await providerRemovalPage(),pending=page.remove();
  await transition(page);
  page.confirm(true);
  await new Promise(setImmediate);
  assert.deepEqual(page.requests.map(request=>request.body),[]);
  await pending;
});

test('model provider removal sends one scoped POST and keeps the fallback selection',async()=>{
  const page=await providerRemovalPage(),pending=page.remove();
  const repeatedConfirmation=page.remove();
  assert.equal(page.document.body.children.filter(node=>node.className==='confirm-dialog'&&node.open).length,1);
  page.confirm(true);
  await new Promise(setImmediate);
  const repeatedPost=page.remove();
  await new Promise(setImmediate);
  assert.deepEqual(page.requests.map(request=>request.body),[{project:'a',provider:'fixture-0'}]);
  page.requests[0].resolve({removed:true});
  await Promise.all([pending,repeatedConfirmation,repeatedPost]);
  assert.equal(page.feedback(),'连接已移除。');
  assert.deepEqual(page.node('mc-provider-list').children.map(button=>button.attributes['aria-label']),['Fixture 1']);
  assert.equal(page.node('mc-provider-list').children[0].attributes['aria-pressed'],'true');
});

for(const stage of ['catalog read','state refresh'])test(`model provider removal reports acknowledgement when ${stage} fails`,async()=>{
  const page=await providerRemovalPage(),api=page.context.api,pending=page.remove();
  page.confirm(true);
  await new Promise(setImmediate);
  const failure=new Error('Fixture read failure');
  if(stage==='catalog read')page.context.api=(path,body)=>body?api(path,body):Promise.reject(failure);
  else page.context.refresh=async()=>{throw failure;};
  page.requests[0].resolve({removed:true});
  await pending;
  assert.equal(page.feedback(),'连接已移除，但设置刷新失败。请刷新页面核对连接。');
  assert.equal(page.node('toast').hidden,true);
  if(stage==='state refresh')assert.equal(page.node('mc-provider-list').children.length,1);
});

for(const outcome of ['success','rejection'])test(`model provider removal keeps newer feedback after a delayed ${outcome}`,async()=>{
  const page=await providerRemovalPage(),pending=page.remove();
  page.confirm(true);
  await new Promise(setImmediate);
  assert.deepEqual(page.requests.map(request=>request.body),[{project:'a',provider:'fixture-0'}]);
  page.provider('Fixture 1');
  page.node('mc-scope').value='global';
  await page.node('mc-scope').handlers.change();
  const api=page.context.api;
  page.context.api=async(path,body)=>{
    if(path==='model-center/fetch')throw new Error('Current fixture feedback');
    return api(path,body);
  };
  await page.click('mc-fetch');
  assert.equal(page.feedback(),'Current fixture feedback');
  if(outcome==='success')page.requests[0].resolve({removed:true});
  else page.requests[0].reject(Object.assign(new Error('Fixture rejection'),{code:'provider_in_use'}));
  await pending;
  assert.equal(page.feedback(),'Current fixture feedback');
  assert.equal(page.node('toast').hidden,true);
});

test('model provider removal requires a positive acknowledgement before refreshing',async()=>{
  const page=await providerRemovalPage(),pending=page.remove();
  page.confirm(true);
  await new Promise(setImmediate);
  let refreshed=false;
  page.context.refresh=async()=>{refreshed=true;};
  page.requests[0].resolve({});
  await pending;
  assert.equal(refreshed,false);
  assert.equal(page.feedback(),'无法确认连接是否已移除。请先刷新页面核对连接。');
  assert.equal(page.node('mc-provider-list').children.length,2);
});

test('model provider removal preserves cancel, confirmation failure and backend rejection',async()=>{
  const page=await providerRemovalPage(),cancelled=page.remove();
  page.confirm(false);
  await cancelled;
  assert.equal(page.requests.length,0);
  const confirm=page.context.uiConfirm;
  page.context.uiConfirm=()=>Promise.reject(new Error('Fixture confirmation failed'));
  await page.remove();
  assert.equal(page.requests.length,0);
  assert.equal(page.node('toast').textContent,'Fixture confirmation failed');
  page.context.uiConfirm=confirm;
  const pending=page.remove();
  page.confirm(true);
  await new Promise(setImmediate);
  assert.equal(page.requests.length,1);
  page.requests[0].reject(Object.assign(new Error('Fixture rejection'),{code:'provider_in_use'}));
  await pending;
  assert.equal(page.feedback(),'此连接仍被角色或备用模型使用，请先更换相关配置。');
  assert.equal(page.node('toast').textContent,page.feedback());
  assert.equal(page.node('mc-provider-list').children.length,2);
  assert.equal(page.node('mc-remove-provider').disabled,false);
});

async function diagnosisPage(){
  const page=modelScopePage(new Map(),{connections:true}),requests=[];
  const api=page.context.api;
  page.context.api=(path,body,options)=>path==='model-center/diagnose'
    ?new Promise((resolve,reject)=>requests.push({body:structuredClone(body),resolve,reject}))
    :api(path,body,options);
  const click=id=>page.node(id).handlers.click();
  const provider=name=>page.node('mc-provider-list').children.find(button=>button.attributes['aria-label']===name).handlers.click();
  const project=id=>{page.node('project-select').value=id;page.node('project-select').handlers.change();};
  click('model-test-view-models');await page.context.lastAction;
  assert.equal(page.node('toast').textContent,'');
  await provider('Ollama');
  return {...page,requests,click,provider,project,
    diagnose:()=>page.node('mc-diagnostics').onclick(),
    dialogs:()=>page.document.body.children.filter(node=>node.tagName==='DIALOG'&&node.open)
  };
}

const diagnosisTransitions={
  'scope switch while loading':page=>{
    const api=page.context.api;
    let release;
    page.context.api=async(path,...args)=>{
      if(path==='model-center')await new Promise(resolve=>{release=resolve;});
      return api(path,...args);
    };
    page.click('model-test-settingsScope-global');
    assert.equal(page.node('mc-provider-name').textContent,'正在读取配置…');
    const loading=page.context.lastAction;
    return async()=>{release();await loading;};
  },
  'project round trip':async page=>{page.project('b');page.project('a');await new Promise(setImmediate);},
  'provider switch':page=>page.provider('OpenAI'),
  'provider round trip':async page=>{await page.provider('OpenAI');await page.provider('Ollama');},
  'connection tab switch':page=>page.click('model-tab-roles'),
  'connection tab round trip':page=>{page.click('model-tab-roles');page.click('model-tab-providers');},
  'leaving the page':page=>page.click('model-test-view-overview'),
  'returning to the page':async page=>{page.click('model-test-view-overview');page.click('model-test-view-models');await page.context.lastAction;}
};
for(const [name,transition] of Object.entries(diagnosisTransitions))for(const failure of [false,true]){
  test(`read-only diagnosis discards stale ${failure?'failure':'success'} after ${name}`,async()=>{
    const page=await diagnosisPage(),pending=page.diagnose();
    assert.deepEqual(page.requests.map(request=>request.body),[{provider:'ollama',model:'scope-coder',project:'a'}]);
    const finishTransition=await transition(page);
    if(failure)page.requests[0].reject(new Error('Old diagnosis error'));
    else page.requests[0].resolve({result:'old'});
    await pending;
    await finishTransition?.();
    assert.equal(page.dialogs().length,0);
    assert.equal(page.node('toast').hidden,true);
    assert.equal(page.requests.length,1);
  });
}

for(const failure of [false,true])test(`read-only diagnosis keeps current ${failure?'failure':'success'} after a repeated click and refresh`,async()=>{
  const page=await diagnosisPage(),old=page.diagnose(),current=page.diagnose();
  await page.show('a');
  assert.deepEqual(page.requests.map(request=>request.body),Array(2).fill({provider:'ollama',model:'scope-coder',project:'a'}));
  if(failure)page.requests[1].reject(Object.assign(new Error('Current diagnosis error'),{requestId:'diag-current'}));
  else page.requests[1].resolve({result:'current'});
  await current;
  const dialog=page.dialogs()[0];
  if(failure){
    assert.equal(page.dialogs().length,0);
    assert.equal(page.node('toast').textContent,'Current diagnosis error');
    assert.equal(page.node('toast').className,'error');
    assert.equal(page.node('toast').children.at(-1).textContent,'复制诊断标识');
    page.requests[0].resolve({result:'old'});
  }else{
    assert.equal(page.dialogs().length,1);
    assert.deepEqual(JSON.parse(dialog.children.at(-1).textContent),{result:'current'});
    page.requests[0].reject(new Error('Old diagnosis error'));
  }
  await old;
  assert.equal(page.dialogs().length,failure?0:1);
  assert.equal(page.node('toast').hidden,!failure);
  assert.equal(page.node('toast').textContent,failure?'Current diagnosis error':'');
});

test('Magpie preset fills the local OpenAI-compatible gateway without a credential', async()=>{
  const page=modelScopePage();await page.show('a');
  page.node('mc-provider-preset').value='magpie';
  page.node('mc-provider-preset').handlers.change();
  assert.equal(page.node('mc-input-name').value,'Magpie');
  assert.equal(page.node('mc-input-url').value,'http://127.0.0.1:3425/v1');
  assert.equal(page.node('mc-input-protocol').value,'chat_completions');
  assert.equal(page.node('mc-input-auth').value,'none');
});

async function customModelPage(){
  const page=modelScopePage(new Map(),{connections:true});
  const form=page.node('mc-custom-form'),dialog=page.node('mc-custom-dialog'),button=page.node('custom-submit');
  const id=page.node('mc-custom-id'),name=page.node('mc-custom-name'),error=page.node('mc-custom-error');
  form.querySelector=selector=>selector==='button[type="submit"]'?button:null;
  form.reset=()=>{id.value='';name.value='';page.listeners.get('reset')({target:form});};
  dialog.tagName='DIALOG';dialog.querySelector=()=>form;
  page.click('model-test-view-models');await page.context.lastAction;
  const provider=label=>page.node('mc-provider-list').children.find(item=>item.attributes['aria-label']===label).handlers.click();
  provider('Ollama');
  const api=page.context.api,requests=[],reads=[];
  let nextRead;
  page.context.api=async(path,body,options)=>{
    if(path==='model-center/model')return new Promise((resolve,reject)=>requests.push({body:structuredClone(body),resolve,reject}));
    if(path==='model-center'||path.startsWith('model-center?')){
      reads.push(path);
      const beforeRead=nextRead;nextRead=null;
      if(beforeRead)await beforeRead();
    }
    return api(path,body,options);
  };
  return {...page,dialog,button,id,name,error,requests,reads,provider,
    open(modelId,displayName=''){page.click('mc-add-model');id.value=modelId;name.value=displayName;page.input(id.id,form.id);},
    close(){dialog.close();page.listeners.get('close')({target:dialog});},
    submit(){return page.submit(form.id);},
    beforeRead(fn){nextRead=fn;}
  };
}

for(const length of [160,161,256])for(const name of ['', '短显示名'])test(`custom model form preserves ${length}-character ID with ${name?'explicit':'blank'} name`,async()=>{
  const page=await customModelPage(),id='x'.repeat(length);
  page.open(id,name);const pending=page.submit();
  assert.deepEqual(page.requests[0].body,{project:'a',provider:'ollama',model:{id,name,manual:true}});
  page.requests[0].resolve({});await pending;
  assert.equal(page.dialog.open,false);
});

for(const failure of [false,true])test(`custom model form ignores stale ${failure?'failure':'success'} after reopening with the same inputs`,async()=>{
  const page=await customModelPage();page.open('fixture-model','Fixture');const pending=page.submit();
  page.close();page.open('fixture-model','Fixture');
  if(failure)page.requests[0].reject(new Error('Old POST failed'));
  else page.requests[0].resolve({});
  await pending;
  assert.equal(page.dialog.open,true);
  assert.equal(page.id.value,'fixture-model');
  assert.equal(page.name.value,'Fixture');
  assert.equal(page.error.textContent,'');
  assert.equal(page.node('toast').hidden,true);
  assert.equal(page.button.disabled,false);
  assert.deepEqual(page.reads,failure?[]:['model-center?project=a']);
});

for(const target of ['same','provider','scope'])test(`custom model form keeps a reopened ${target} submission pending when the previous POST finishes`,async()=>{
  const page=await customModelPage();page.open('fixture-model');const old=page.submit();page.close();
  if(target==='provider')page.provider('OpenAI');
  if(target==='scope'){page.click('model-test-settingsScope-global');await page.context.lastAction;}
  page.open('fixture-model');
  assert.equal(page.button.disabled,false,'a reopened form can submit independently');
  const current=page.submit();page.submit();
  assert.deepEqual(page.requests.map(request=>request.body),[
    {project:'a',provider:'ollama',model:{id:'fixture-model',name:'',manual:true}},
    {project:target==='scope'?null:'a',provider:target==='provider'?'openai':'ollama',model:{id:'fixture-model',name:'',manual:true}}
  ]);
  const reads=page.reads.length;
  page.requests[0].resolve({});await old;
  assert.deepEqual(page.reads.slice(reads),target==='scope'?[]:['model-center?project=a']);
  assert.equal(page.dialog.open,true);
  assert.equal(page.button.disabled,true);
  page.requests[1].reject(new Error('Current POST failed'));await current;
  assert.equal(page.dialog.open,true);
  assert.equal(page.error.textContent,'Current POST failed');
  assert.equal(page.button.disabled,false);
});

for(const failure of [false,true])test(`custom model form preserves real drafts after ${failure?'a POST failure':'a successful POST'}`,async()=>{
  const page=await customModelPage();page.edit('high');page.open('fixture-model');const pending=page.submit();
  page.name.value='New draft';page.input(page.name.id,'mc-custom-form');
  if(failure)page.requests[0].reject(new Error('Outdated draft error'));
  else page.requests[0].resolve({});
  await pending;
  assert.equal(page.dialog.open,true);
  assert.equal(page.name.value,'New draft');
  assert.equal(page.draft().planning.effort,'high');
  assert.equal(page.error.textContent,'');
  assert.equal(page.node('toast').hidden,true);
  assert.equal(page.button.disabled,false);
  assert.deepEqual(page.reads,failure?[]:['model-center?project=a']);
});

test('custom model form stays closed and still refreshes the catalog after a late save',async()=>{
  const page=await customModelPage();page.open('fixture-model');const pending=page.submit();page.close();
  page.requests[0].resolve({});await pending;
  assert.equal(page.dialog.open,false);
  assert.equal(page.error.textContent,'');
  assert.equal(page.node('mc-feedback').textContent,'');
  assert.deepEqual(page.reads,['model-center?project=a']);
});

test('custom model form reports a saved model separately from a failed catalog read',async()=>{
  const page=await customModelPage();page.open('fixture-model');const pending=page.submit();
  page.beforeRead(()=>{throw new Error('Fixture snapshot read failed');});
  page.requests[0].resolve({});await pending;
  assert.equal(page.dialog.open,false);
  assert.equal(page.error.textContent,'');
  assert.equal(page.node('toast').hidden,true);
  assert.equal(page.node('mc-feedback').textContent,'模型已保存，但模型列表刷新失败。');
  assert.deepEqual(page.reads,['model-center?project=a']);
});

test('custom model form ignores a late catalog read failure after reopening',async()=>{
  const page=await customModelPage();page.open('fixture-model');const saved=page.submit();
  let rejectRead;
  page.beforeRead(()=>new Promise((_,reject)=>{rejectRead=reject;}));
  page.requests[0].resolve({});await waitFor(()=>rejectRead);
  assert.equal(page.dialog.open,false);
  page.open('new-fixture-model');const current=page.submit();
  page.requests[1].reject(new Error('Current POST failed'));await current;
  rejectRead(new Error('Old snapshot read failed'));await saved;
  assert.equal(page.dialog.open,true);
  assert.equal(page.id.value,'new-fixture-model');
  assert.equal(page.error.textContent,'Current POST failed');
  assert.equal(page.button.disabled,false);
  assert.equal(page.node('mc-feedback').textContent,'');
  assert.equal(page.node('toast').hidden,true);
});

async function modelPricePage(){
  const page=modelScopePage(new Map(),{connections:true});
  const form=page.node('mc-price-form'),dialog=page.node('mc-price-dialog'),button=page.node('price-submit');
  const error=page.node('mc-price-error'),requests=[],reads=[],api=page.context.api;
  const catalogPrice={unit_price:5,prices:{input:1,output:2,cache_read:0.5,cache_write:3}};
  let nextRead;
  form.querySelector=selector=>selector==='button[type="submit"]'?button:null;
  dialog.tagName='DIALOG';dialog.querySelector=()=>form;
  page.context.safe=(fn,form)=>{page.context.lastAction=page.context.originalSafe(fn,form);return page.context.lastAction;};
  page.context.api=async(path,body,options)=>{
    if(path==='model-center/model')return new Promise((resolve,reject)=>requests.push({body:structuredClone(body),resolve,reject}));
    if(path==='model-center'||path.startsWith('model-center?')){
      reads.push(path);
      const beforeRead=nextRead;nextRead=null;
      if(beforeRead)await beforeRead();
      const snapshot=await api(path,body,options);
      for(const provider of snapshot.providers)Object.assign(provider.catalog.models[0],structuredClone(catalogPrice));
      return snapshot;
    }
    return api(path,body,options);
  };
  page.node('mc-model-filter').value='all';
  page.click('model-test-view-models');await page.context.lastAction;
  const provider=label=>page.node('mc-provider-list').children.find(item=>item.attributes['aria-label']===label).handlers.click();
  provider('Ollama');reads.length=0;
  return {...page,dialog,button,error,requests,reads,provider,
    open(){
      const actions=page.node('mc-model-list').children[0].children[1].children[1].children[1];
      actions.children.find(action=>action.textContent==='估算价格').handlers.click();
    },
    close(){dialog.close();page.listeners.get('close')({target:dialog});},
    change(field,value){const id='mc-price-'+field;page.node(id).value=value;page.input(id,form.id);},
    submit(){return page.submit(form.id);},
    beforeRead(fn){nextRead=fn;}
  };
}

for(const target of ['same','provider','scope'])test(`model price form keeps a reopened ${target} submission independent`,async()=>{
  const page=await modelPricePage();page.open();page.change('output','4');const old=page.submit();page.close();
  if(target==='provider')page.provider('OpenAI');
  if(target==='scope'){page.click('model-test-settingsScope-global');await page.context.lastAction;}
  page.open();
  assert.equal(page.button.disabled,false,'a reopened price form can submit independently');
  page.change('cache-write','0');const current=page.submit();await page.submit();
  assert.deepEqual(page.requests.map(request=>request.body),[
    {project:'a',provider:'ollama',model:{id:'scope-coder',prices:{output:4}}},
    {project:target==='scope'?null:'a',provider:target==='provider'?'openai':'ollama',
      model:{id:target==='provider'?'other-coder':'scope-coder',prices:{cache_write:0}}}
  ]);
  page.reads.length=0;
  page.requests[0].resolve({});await old;
  assert.deepEqual(page.reads,target==='scope'?[]:['model-center?project=a']);
  assert.equal(page.dialog.open,true);
  assert.equal(page.button.disabled,true);
  assert.equal(page.error.textContent,'');
  page.requests[1].reject(new Error('Current price POST failed'));await current;
  assert.equal(page.dialog.open,true);
  assert.equal(page.node('mc-price-cache-write').value,'0');
  assert.equal(page.error.textContent,'Current price POST failed');
  assert.equal(page.button.disabled,false);
});

for(const transition of ['reopening','editing','provider round trip','scope round trip'])test(`model price form ignores a rejected POST after ${transition}`,async()=>{
  const page=await modelPricePage();page.open();page.change('output','4');const pending=page.submit();
  if(transition==='reopening'){page.close();page.open();page.change('output','4');}
  if(transition==='editing')page.change('output','6');
  if(transition==='provider round trip'){page.provider('OpenAI');page.provider('Ollama');}
  if(transition==='scope round trip'){
    page.click('model-test-settingsScope-global');await page.context.lastAction;
    page.click('model-test-settingsScope-project');await page.context.lastAction;
  }
  page.reads.length=0;
  page.requests[0].reject(new Error('Old price POST failed'));await pending;
  assert.equal(page.dialog.open,true);
  assert.equal(page.node('mc-price-output').value,transition==='editing'?'6':'4');
  assert.equal(page.button.disabled,false);
  assert.equal(page.error.textContent,'');
  assert.equal(page.node('toast').hidden,true);
  assert.deepEqual(page.reads,[]);
});

test('model price form skips unchanged prices and sends only changed fields and explicit clears',async()=>{
  const page=await modelPricePage();page.open();await page.submit();
  assert.equal(page.dialog.open,false);
  assert.deepEqual(page.requests,[]);
  assert.deepEqual(page.reads,[]);
  page.open();page.change('input','');page.change('input-tokens','0');page.change('cache-read','');
  const pending=page.submit();await page.submit();
  assert.deepEqual(page.requests.map(request=>request.body),[
    {project:'a',provider:'ollama',model:{id:'scope-coder',unit_price:null,prices:{input:0,cache_read:null}}}
  ]);
  page.requests[0].resolve({});await pending;
  assert.equal(page.dialog.open,false);
  assert.deepEqual(page.reads,['model-center?project=a']);
});

test('model price form preserves edits after saving and can restore a previously submitted field',async()=>{
  const page=await modelPricePage();page.open();page.change('output','4');const pending=page.submit();
  page.change('output','2');page.change('input','7');
  page.requests[0].resolve({});await pending;
  assert.equal(page.dialog.open,true);
  assert.equal(page.node('mc-price-output').value,'2');
  assert.equal(page.node('mc-price-input').value,'7');
  assert.equal(page.button.disabled,false);
  assert.deepEqual(page.reads,['model-center?project=a']);
  const current=page.submit();
  assert.deepEqual(page.requests[1].body,{project:'a',provider:'ollama',model:{id:'scope-coder',unit_price:7,prices:{output:2}}});
  page.requests[1].resolve({});await current;
  assert.equal(page.dialog.open,false);
});

test('model price form reports saved pricing separately from a failed catalog read',async()=>{
  const page=await modelPricePage();page.open();page.change('output','4');const pending=page.submit();
  page.beforeRead(()=>{throw new Error('Fixture price catalog read failed');});
  page.requests[0].resolve({});await pending;
  assert.equal(page.dialog.open,false);
  assert.equal(page.error.textContent,'');
  assert.equal(page.node('toast').hidden,true);
  assert.equal(page.node('mc-feedback').textContent,'估算价格已保存，但模型列表刷新失败。');
  assert.deepEqual(page.reads,['model-center?project=a']);
});

test('model price form ignores a late catalog read failure after reopening',async()=>{
  const page=await modelPricePage();page.open();page.change('output','4');const saved=page.submit();
  let rejectRead;
  page.beforeRead(()=>new Promise((_,reject)=>{rejectRead=reject;}));
  page.requests[0].resolve({});await waitFor(()=>rejectRead);
  assert.equal(page.dialog.open,false);
  page.open();assert.equal(page.button.disabled,false);
  page.change('cache-read','1');const current=page.submit();
  page.requests[1].reject(new Error('New price POST failed'));await current;
  rejectRead(new Error('Old price catalog read failed'));await saved;
  assert.equal(page.dialog.open,true);
  assert.equal(page.node('mc-price-cache-read').value,'1');
  assert.equal(page.error.textContent,'New price POST failed');
  assert.equal(page.node('mc-feedback').textContent,'');
  assert.equal(page.node('toast').hidden,true);
});

async function modelCapabilityPage(){
  const page=modelScopePage(new Map(),{connections:true}),requests=[],reads=[];
  const baseApi=page.context.api,getElementById=page.document.getElementById;
  const find=(element,id)=>element.id===id?element:element.children?.map(child=>find(child,id)).find(Boolean);
  page.document.getElementById=id=>id.startsWith('mc-capability-')
    ?find(page.document.body,id)||null:getElementById(id);
  const node=id=>page.document.getElementById('mc-capability-'+id);
  const manual={source:'manual',context_tokens:64000,max_output_tokens:4096,source_url:'https://fixture.invalid/model',note:'original'};
  let capabilities=manual,nextRead;
  page.context.api=async(path,body,options)=>{
    if(path==='model-center/model')return new Promise((resolve,reject)=>requests.push({body:structuredClone(body),resolve,reject}));
    if(path==='model-center'||path.startsWith('model-center?')){
      reads.push(path);
      const beforeRead=nextRead;nextRead=null;
      if(beforeRead)await beforeRead();
      const snapshot=await baseApi(path,body,options);
      snapshot.providers[0].catalog.models[0].capabilities=structuredClone(capabilities);
      return snapshot;
    }
    return baseApi(path,body,options);
  };
  page.node('mc-model-filter').value='all';
  page.click('model-test-view-models');await page.context.lastAction;
  page.node('mc-provider-list').children.find(button=>button.attributes['aria-label']==='Ollama').handlers.click();
  reads.length=0;
  return {...page,requests,reads,field:node,
    open(){
      const menu=page.node('mc-model-list').children[0].children[1].children[1].children[1];
      menu.children.find(action=>action.textContent==='能力元数据').handlers.click();
    },
    close(){node('form').children[0].children[1].handlers.click();},
    change(field,value){const target=node(field);target.value=value;target.form=node('form');page.listeners.get('input')({target});},
    run(action){
      if(action==='clear')node('clear').handlers.click();
      else node('form').handlers.submit({target:node('form'),preventDefault(){}});
      return page.context.lastAction;
    },
    beforeRead(fn){nextRead=fn;},
    catalog(value){capabilities=value;}
  };
}

test('model capability form validates limits and links and submits only changed fields',async()=>{
  const page=await modelCapabilityPage();page.open();
  const link=page.field('summary').children.at(-1);
  assert.equal(link.href,'https://fixture.invalid/model');
  assert.equal(link.rel,'noreferrer noopener');
  await page.run('save');
  assert.equal(page.field('dialog').open,false);
  page.open();page.change('context','1.5');await page.run('save');
  assert.equal(page.field('error').textContent,'请输入正整数 token 数量。');
  page.change('context','1024');await page.run('save');
  assert.equal(page.field('error').textContent,'输出上限不能超过上下文上限。');
  page.change('context','64000');page.change('source-url','ftp://fixture.invalid');await page.run('save');
  assert.equal(page.field('error').textContent,'来源链接必须是 http(s) 地址。');
  assert.deepEqual(page.requests,[]);
  page.change('source-url','');page.change('note',' updated ');const pending=page.run('save');
  assert.deepEqual(page.requests[0].body,{project:'a',provider:'ollama',model:{id:'scope-coder',capability_override:{source_url:null,note:'updated'}}});
  page.requests[0].resolve({saved:true});await pending;
  assert.equal(page.field('dialog').open,false);
  assert.equal(page.node('mc-feedback').textContent,'模型能力元数据已保存。');
});

for(const action of ['save','clear']){
  test(`model capability form waits for the rendered catalog before closing after ${action}`,async()=>{
    const page=await modelCapabilityPage();
    if(action==='save'){
      page.catalog({source:'conservative_default',context_tokens:32000,max_output_tokens:2048});
      await page.context.window.RSIModelCenter.load();
    }
    const rowStatus=()=>descendants(page.node('mc-model-list').children[0]).find(node=>node.tagName==='SMALL').textContent;
    const before=action==='save'?'保守默认值':'人工覆盖',after=action==='save'?'人工覆盖':'保守默认值';
    page.open();page.change('note','saved');
    const dialog=page.field('dialog'),pending=page.run(action);
    let releaseRead,statusAtClose;
    page.beforeRead(()=>new Promise(resolve=>{releaseRead=resolve;}));
    const close=dialog.close.bind(dialog);
    dialog.close=()=>{statusAtClose=rowStatus();close();};
    page.catalog({source:action==='save'?'manual':'conservative_default',context_tokens:32000,max_output_tokens:2048});
    page.requests[0].resolve({saved:true});await waitFor(()=>releaseRead);
    assert.match(rowStatus(),new RegExp(before));
    assert.equal(dialog.open,true,'the dialog must stay open while the catalog GET is pending');
    assert.equal(page.field('save').disabled,true);
    assert.equal(page.node('mc-feedback').textContent,'');
    releaseRead();await pending;
    assert.equal(dialog.open,false);
    assert.match(statusAtClose,new RegExp(after));
    assert.equal(page.node('mc-feedback').textContent,action==='save'?'模型能力元数据已保存。':'已清除人工能力覆盖。');
  });

  test(`model capability form preserves edits during the catalog read after ${action}`,async()=>{
    const page=await modelCapabilityPage();page.open();
    if(action==='save')page.change('context','65000');
    const pending=page.run(action);
    let releaseRead;
    page.beforeRead(()=>new Promise(resolve=>{releaseRead=resolve;}));
    page.requests[0].resolve({saved:true});await waitFor(()=>releaseRead);
    page.change('note','draft');
    if(action==='save')page.change('context','64000');
    page.catalog(action==='save'
      ?{source:'manual',context_tokens:65000,max_output_tokens:4096,note:'original'}
      :{source:'conservative_default',context_tokens:32000,max_output_tokens:2048});
    releaseRead();await pending;
    assert.equal(page.field('dialog').open,true);
    assert.equal(page.field('note').value,'draft');
    assert.equal(page.field('context').value,action==='save'?'64000':'32000');
    assert.equal(page.field('clear').hidden,action==='clear');
    assert.equal(page.node('mc-feedback').textContent,'');
    const current=page.run('save');
    assert.deepEqual(page.requests[1].body.model.capability_override,action==='save'?{context_tokens:64000,note:'draft'}:{note:'draft'});
    page.requests[1].resolve({saved:true});await current;
  });

  test(`model capability form ignores an old ${action} rejection after reopening`,async()=>{
    const page=await modelCapabilityPage();page.open();page.change('note','old');const old=page.run(action);
    page.close();page.open();page.change('note','new');const current=page.run(action);
    page.requests[0].reject(new Error('Old capability POST failed'));await old;
    assert.equal(page.field(action).disabled,true);
    assert.equal(page.field('error').textContent,'');
    assert.equal(page.field('note').value,'new');
    page.requests[1].reject(new Error('Current capability POST failed'));await current;
    assert.equal(page.field('dialog').open,true);
    assert.equal(page.field('error').textContent,'Current capability POST failed');
    assert.equal(page.field('save').disabled,false);
    assert.equal(page.field('clear').disabled,false);
    assert.equal(page.node('toast').hidden,true);
    assert.deepEqual(page.reads,[]);
  });

  test(`model capability form ignores ${action} feedback after a scope round trip`,async()=>{
    const page=await modelCapabilityPage();page.open();page.change('note','old');const old=page.run(action);page.close();
    await page.click('model-test-settingsScope-global');
    await page.click('model-test-settingsScope-project');
    page.open();page.change('note','new');const current=page.run(action);page.reads.length=0;
    page.requests[0].resolve({saved:true});await old;
    assert.equal(page.field(action).disabled,true);
    assert.equal(page.field('dialog').open,true);
    assert.equal(page.field('note').value,'new');
    assert.equal(page.node('mc-feedback').textContent,'');
    assert.deepEqual(page.reads,['model-center?project=a']);
    page.requests[1].resolve({saved:true});await current;
    assert.equal(page.field('dialog').open,false);
    assert.equal(page.node('mc-feedback').textContent,action==='save'?'模型能力元数据已保存。':'已清除人工能力覆盖。');
  });

  test(`model capability form separates a confirmed ${action} from a failed catalog read`,async()=>{
    const page=await modelCapabilityPage();page.open();page.change('note','new');const pending=page.run(action);
    if(action==='clear')assert.equal(page.requests[0].body.model.capability_override,null);
    page.beforeRead(()=>{throw new Error('Fixture capability catalog read failed');});
    page.requests[0].resolve({saved:true});await pending;
    assert.equal(page.field('dialog').open,false);
    assert.equal(page.field('error').textContent,'');
    assert.equal(page.node('toast').hidden,true);
    assert.equal(page.node('mc-feedback').textContent,action==='save'
      ?'模型能力元数据已保存，但模型列表刷新失败。':'已清除人工能力覆盖，但模型列表刷新失败。');
    assert.deepEqual(page.reads,['model-center?project=a']);
  });

  test(`model capability form suppresses a ${action} rejection after editing`,async()=>{
    const page=await modelCapabilityPage();page.open();page.change('note','submitted');const pending=page.run(action);
    page.change('note','draft');page.requests[0].reject(new Error('Outdated capability POST failed'));await pending;
    assert.equal(page.field('dialog').open,true);
    assert.equal(page.field('note').value,'draft');
    assert.equal(page.field('error').textContent,'');
    assert.equal(page.field('save').disabled,false);
    assert.equal(page.field('clear').disabled,false);
  });
}

test('model capability form preserves edits after saving and can restore a submitted field',async()=>{
  const page=await modelCapabilityPage();page.open();page.change('context','65000');const pending=page.run('save');
  page.change('context','64000');page.change('note','draft');
  page.catalog({source:'manual',context_tokens:65000,max_output_tokens:4096,source_url:'https://fixture.invalid/model',note:'original'});
  page.requests[0].resolve({saved:true});await pending;
  assert.equal(page.field('dialog').open,true);
  assert.equal(page.field('context').value,'64000');
  assert.equal(page.field('note').value,'draft');
  assert.equal(page.node('mc-feedback').textContent,'');
  const current=page.run('save');
  assert.deepEqual(page.requests[1].body.model.capability_override,{context_tokens:64000,note:'draft'});
  page.requests[1].resolve({saved:true});await current;
});

test('model capability form preserves edits after clearing and uses the refreshed limits',async()=>{
  const page=await modelCapabilityPage();page.open();const pending=page.run('clear');
  page.change('note','draft');
  page.catalog({source:'conservative_default',context_tokens:32000,max_output_tokens:2048});
  page.requests[0].resolve({saved:true});await pending;
  assert.equal(page.field('dialog').open,true);
  assert.equal(page.field('note').value,'draft');
  assert.equal(page.field('context').value,'32000');
  assert.equal(page.field('clear').hidden,true);
  assert.equal(page.node('mc-feedback').textContent,'');
  const current=page.run('save');
  assert.deepEqual(page.requests[1].body.model.capability_override,{note:'draft'});
  page.requests[1].resolve({saved:true});await current;
});

test('model capability form keeps a new form open after a late catalog read succeeds',async()=>{
  const page=await modelCapabilityPage();page.open();page.change('note','saved');const old=page.run('save');
  let releaseRead;
  page.beforeRead(()=>new Promise(resolve=>{releaseRead=resolve;}));
  page.requests[0].resolve({saved:true});await waitFor(()=>releaseRead);
  page.close();page.open();page.change('note','new');const current=page.run('clear');
  releaseRead();await old;
  assert.equal(page.field('dialog').open,true);
  assert.equal(page.field('clear').disabled,true);
  assert.equal(page.field('note').value,'new');
  assert.equal(page.node('mc-feedback').textContent,'');
  page.requests[1].resolve({saved:true});await current;
  assert.equal(page.field('dialog').open,false);
});

test('model capability form ignores a late catalog read failure after reopening',async()=>{
  const page=await modelCapabilityPage();page.open();page.change('note','saved');const old=page.run('save');
  let rejectRead;
  page.beforeRead(()=>new Promise((_,reject)=>{rejectRead=reject;}));
  page.requests[0].resolve({saved:true});await waitFor(()=>rejectRead);
  if(page.field('dialog').open)page.close();
  page.open();const current=page.run('clear');
  page.requests[1].reject(new Error('Current capability POST failed'));await current;
  rejectRead(new Error('Old capability catalog read failed'));await old;
  assert.equal(page.field('dialog').open,true);
  assert.equal(page.field('error').textContent,'Current capability POST failed');
  assert.equal(page.node('mc-feedback').textContent,'');
  assert.equal(page.node('toast').hidden,true);
});

async function providerFormPage({edit=false}={}){
  const page=modelScopePage(new Map(),{connections:true});await page.show('a');
  page.node('mc-provider-form').reset=()=>{page.node('mc-provider-preset').value='custom';};
  page.node('mc-input-auth').querySelector=()=>page.node('keychain-option');
  page.node(edit?'mc-edit-provider':'mc-add-provider').handlers.click();
  page.node('mc-input-url').value='https://fixture.invalid/v1';
  page.node('mc-input-env').value='FIXTURE_KEY';
  return page;
}

for(const [stage,expected] of [
  ['state refresh','连接配置已保存，但设置刷新失败。请刷新页面核对连接。'],
  ['catalog snapshot','连接配置已保存，但设置刷新失败。请刷新页面核对连接。'],
  ['catalog fetch','连接配置已保存，但模型目录更新失败。请重试获取模型。'],
  ['catalog follow-up read','连接配置已保存，但模型目录更新失败。请重试获取模型。']
])test(`provider form reports a saved connection after ${stage} fails`,async()=>{
  const page=await providerFormPage(),api=page.context.api;
  const secret='fixture-secret',failure=new Error(secret+' https://fixture.invalid/private');
  let fetching=false;
  page.node('mc-input-key').value=secret;
  page.node('mc-input-models').value='fixture-model';
  if(stage==='state refresh')page.context.refresh=async()=>{throw failure;};
  page.context.api=async(path,body)=>{
    if(path==='model-center/provider'){await api(path,body);return {id:'ollama'};}
    if(path==='model-center?project=a'&&(stage==='catalog snapshot'||(fetching&&stage==='catalog follow-up read')))throw failure;
    const result=await api(path,body);
    if(path==='model-center/fetch'){fetching=true;if(stage==='catalog fetch')throw failure;}
    return result;
  };
  await page.submit('mc-provider-form');
  assert.deepEqual(page.posts.map(post=>post.path),['model-center/provider','model-center/model',
    ...(['catalog fetch','catalog follow-up read'].includes(stage)?['model-center/fetch']:[])]);
  assert.ok(page.posts.every(({body})=>body.project==='a'));
  assert.equal(page.node('mc-provider-error').textContent,'');
  assert.equal(page.node('mc-provider-dialog').open,false);
  assert.equal(page.node('mc-feedback').textContent,expected);
  assert.equal(page.node('toast').hidden,true);
});

test('provider form retains only unfinished custom models after a saved connection',async()=>{
  const page=await providerFormPage({edit:true}),api=page.context.api;
  const models=page.node('mc-input-models');models.value='done\nretry\nlater\nretry';
  page.node('mc-input-auth').value='session';page.node('mc-input-key').value='fixture-key';
  let failModel=true;
  page.context.api=async(path,body)=>{
    const result=await api(path,body);
    if(path==='model-center/provider')return {id:'openai'};
    if(failModel&&path==='model-center/model'&&body.model.id==='retry')throw new Error('fixture-key');
    return result;
  };
  await page.submit('mc-provider-form');
  assert.deepEqual(page.posts.map(({path,body})=>[path,body.project,body.model?.id]),[
    ['model-center/provider','a',undefined],['model-center/model','a','done'],['model-center/model','a','retry']
  ]);
  assert.equal(page.posts[0].body.provider.id,'openai');
  assert.deepEqual(page.posts[0].body.authentication,{mode:'session',value:'fixture-key'});
  assert.equal(page.node('mc-input-key').value,'');
  assert.equal(models.value,'retry\nlater');
  assert.equal(page.node('mc-provider-dialog').open,true);
  assert.equal(page.node('mc-provider-submit').disabled,false);
  assert.equal(page.node('mc-provider-error').textContent,'连接配置已保存。尚未确认添加的自定义模型 ID 已保留，可重试。');
  assert.equal(page.node('toast').hidden,true);
  failModel=false;await page.submit('mc-provider-form');
  assert.deepEqual(page.posts[3].body,{...page.posts[0].body,authentication:{mode:'session',value:''}});
  assert.deepEqual(page.posts.slice(4).map(({path,body})=>[path,body.project,body.provider,body.model?.id]),[
    ['model-center/model','a','openai','retry'],['model-center/model','a','openai','later'],['model-center/fetch','a','openai',undefined]
  ]);
  assert.equal(page.node('mc-provider-dialog').open,false);
});

test('provider form keeps its draft when the connection write is unconfirmed',async()=>{
  const page=await providerFormPage(),api=page.context.api;
  page.node('mc-input-models').value='unsaved-model';
  page.node('mc-input-key').value='fixture-key';
  page.context.api=async(path,body)=>{
    const result=await api(path,body);
    if(path==='model-center/provider')throw new Error('fixture-key https://fixture.invalid/private');
    return result;
  };
  await page.submit('mc-provider-form');
  assert.deepEqual(page.posts.map(post=>post.path),['model-center/provider']);
  assert.equal(page.node('mc-provider-dialog').open,true);
  assert.equal(page.node('mc-input-models').value,'unsaved-model');
  assert.equal(page.node('mc-input-key').value,'');
  assert.equal(page.node('mc-provider-error').textContent,'无法确认连接配置是否已保存。请先刷新页面核对连接。');
  assert.equal(page.node('mc-feedback').textContent,'');
  assert.equal(page.node('toast').hidden,true);
});

for(const switchScope of [false,true])test(`provider form keeps a newer draft after ${switchScope?'a scope change during refresh':'an earlier catalog fetch fails'}`,async()=>{
  const page=await providerFormPage(),api=page.context.api,dialog=page.node('mc-provider-dialog');
  let finish,globalReads=0;
  page.node('mc-input-models').value='old-model';
  if(switchScope)page.context.refresh=()=>new Promise(resolve=>{finish=resolve;});
  page.context.api=async(path,body)=>{
    if(path==='model-center'&&++globalReads>1)throw new Error('Old refresh read the new scope');
    const result=await api(path,body);
    if(path==='model-center/provider')return {id:'ollama'};
    if(path==='model-center/fetch'&&!switchScope)return new Promise((_,reject)=>{finish=()=>reject(new Error('Old catalog fetch failed'));});
    return result;
  };
  const pending=page.submit('mc-provider-form');await waitFor(()=>finish);
  if(switchScope){
    dialog.close();
    page.node('mc-scope').value='global';page.node('mc-scope').handlers.change();
    await page.context.lastAction;
  }
  page.node('mc-add-provider').handlers.click();
  page.node('mc-input-name').value='New connection';
  page.node('mc-input-key').value='new-fixture-key';
  page.node('mc-input-models').value='new-model';
  const currentFeedback=page.node('mc-feedback').textContent;
  finish();await pending;
  assert.equal(globalReads,switchScope?1:0);
  assert.deepEqual(page.posts.find(post=>post.path==='model-center/fetch')?.body,{provider:'ollama',project:'a'});
  assert.equal(dialog.open,true);
  assert.equal(page.node('mc-input-name').value,'New connection');
  assert.equal(page.node('mc-input-key').value,'new-fixture-key');
  assert.equal(page.node('mc-input-models').value,'new-model');
  assert.equal(page.node('mc-provider-error').textContent,'');
  assert.equal(page.node('mc-provider-submit').disabled,false);
  assert.equal(page.node('mc-feedback').textContent,currentFeedback);
  assert.equal(page.node('toast').hidden,true);
});

test('provider form sends full custom IDs without inventing truncated display names',async()=>{
  const page=modelScopePage();await page.show('a');
  page.node('mc-provider-form').reset=()=>{page.node('mc-provider-preset').value='custom';};
  page.node('mc-input-auth').querySelector=()=>page.node('keychain-option');
  page.node('mc-add-provider').handlers.click();
  page.node('mc-input-name').value='Fixture';page.node('mc-input-url').value='http://fixture.invalid';
  page.node('mc-input-protocol').value='chat_completions';page.node('mc-input-auth').value='none';
  const id='x'.repeat(256);page.node('mc-input-models').value=id;
  const api=page.context.api;
  page.context.api=async(path,body)=>path==='model-center/provider'?{id:'ollama'}:api(path,body);
  await page.submit('mc-provider-form');
  assert.deepEqual(page.posts.find(post=>post.path==='model-center/model').body.model,{id,manual:true});
});

async function advancedRoutePage(savedDrafts){
  const page=modelScopePage(savedDrafts,{connections:true,renderRoutes:true});
  const navigate=async({view='models',project='a',scope='project',tab='roles'}={})=>{
    page.context.location.hash=`#view=${view}&project=${project}&scope=${scope}&modelTab=${tab}`;
    page.context.location.href='http://localhost/'+page.context.location.hash;
    page.windowListeners.get('hashchange')();
    await page.context.lastAction;
    await new Promise(setImmediate);
  };
  await navigate();
  return {...page,navigate,dialog:page.node('mc-advanced-dialog'),
    openAdvanced(){
      const planning=page.node('mc-role-list').children.find(row=>descendants(row).some(node=>node.id==='mc-role-model-planning'));
      descendants(planning).find(node=>node.textContent==='高级参数').handlers.click();
      assert.equal(page.node('mc-advanced-dialog').open,true);
    },
    effort(value){page.node('mc-advanced-effort').querySelector('select').value=value;},
    fallback(provider,model){
      page.node('mc-fallback-provider').value=provider;
      page.node('mc-fallback-provider').handlers.change();
      page.node('mc-fallback-model').value=model;
      page.node('mc-fallback-model').handlers.change();
    }
  };
}

const advancedRouteTransitions={
  'project switch through show':page=>page.show('b'),
  'global scope through history':page=>page.navigate({scope:'global'}),
  'tab switch through history':page=>page.navigate({tab:'providers'}),
  'tab round trip through history':async page=>{await page.navigate({tab:'providers'});await page.navigate();},
  'page round trip through history':async page=>{await page.navigate({view:'overview'});await page.navigate();}
};
for(const [transition,navigate] of Object.entries(advancedRouteTransitions))test(`advanced route form cannot edit a draft after ${transition}`,async()=>{
  const page=await advancedRoutePage();page.openAdvanced();page.effort('high');page.fallback('openai','other-coder');
  await navigate(page);
  const closedOnNavigation=!page.dialog.open;
  const feedback=page.node('mc-feedback').textContent,dirty=page.node('mc-dirty').textContent;
  await page.submit('mc-advanced-form');
  assert.equal(page.draft().planning.effort,'medium');
  assert.equal(page.draft().planning.fallback,null);
  assert.equal(page.savedDrafts.size,0);
  assert.deepEqual(page.posts,[]);
  assert.equal(page.node('mc-feedback').textContent,feedback);
  assert.equal(page.node('mc-dirty').textContent,dirty);
  assert.equal(closedOnNavigation,true);
});

function routePickerButton(page,role){
  return descendants(page.node('mc-role-list')).find(node=>node.id==='mc-role-model-'+role);
}

function routePickerOptions(page){
  return descendants(page.node('mc-picker-list')).filter(node=>node.className==='mc-picker-option');
}

for(const [transition,navigate] of Object.entries(advancedRouteTransitions))test(`model picker discards stale options after ${transition}`,async()=>{
  const page=await advancedRoutePage(),dialog=page.node('mc-picker-dialog');
  const opener=routePickerButton(page,'planning');opener.handlers.click();
  assert.equal(dialog.open,true);
  const option=routePickerOptions(page).find(node=>descendants(node).some(child=>child.textContent==='Other coder'));
  assert.ok(option);
  await navigate(page);
  const closedOnNavigation=!dialog.open;
  const draft=page.draft(),dirty=page.node('mc-dirty').textContent;
  option.handlers.click();
  assert.deepEqual(page.draft(),draft);
  assert.equal(page.savedDrafts.size,0);
  assert.equal(page.node('mc-dirty').textContent,dirty);
  assert.deepEqual(page.posts,[]);
  assert.equal(closedOnNavigation,true);
  await page.navigate();
  routePickerButton(page,'planning').handlers.click();
  assert.equal(dialog.open,true);
  assert.equal(page.draft().planning.model,'scope-coder');
});

test('model picker cannot open from a stale role button after a project switch',async()=>{
  const page=await advancedRoutePage(),dialog=page.node('mc-picker-dialog');
  const opener=routePickerButton(page,'planning');
  await page.show('b');
  opener.handlers.click();
  const openedFromStaleButton=Boolean(dialog.open);
  if(openedFromStaleButton)routePickerOptions(page)[1].handlers.click();
  assert.equal(page.draft().planning.model,'scope-coder');
  assert.equal(page.savedDrafts.size,0);
  assert.equal(openedFromStaleButton,false);
  routePickerButton(page,'planning').handlers.click();
  assert.equal(dialog.open,true);
});

test('model picker options cannot select a model in a reopened session',async()=>{
  const page=await advancedRoutePage(),dialog=page.node('mc-picker-dialog');
  routePickerButton(page,'planning').handlers.click();
  const [sameModel,oldOption]=routePickerOptions(page);
  assert.equal(routePickerOptions(page).length,2);
  sameModel.handlers.click();
  assert.equal(dialog.open,false);
  assert.equal(page.draft().planning.effort,'medium');
  routePickerButton(page,'implementation').handlers.click();
  const currentOption=routePickerOptions(page)[1];
  oldOption.handlers.click();
  assert.equal(page.draft().implementation.model,'scope-coder');
  assert.equal(dialog.open,true);
  assert.equal(page.savedDrafts.size,0);
  currentOption.handlers.click();
  assert.equal(dialog.open,false);
  assert.deepEqual(page.savedDrafts.get('a').routes.implementation,{provider:'openai',model:'other-coder',effort:'default',fallback:null});
  assert.equal(page.draft().planning.model,'scope-coder');
  assert.deepEqual(page.posts,[]);
});

test('model picker retains filters and pagination across translation and isolates project drafts',async()=>{
  const page=await advancedRoutePage(),api=page.context.api;
  page.context.api=async(...args)=>{
    const result=await api(...args);
    if(result.providers){
      const models=result.providers.find(provider=>provider.id==='ollama').catalog.models;
      for(let index=1;index<=21;index++)models.push({id:'fixture-'+index,name:'Fixture '+index,enabled:true});
    }
    return result;
  };
  await page.show('a');routePickerButton(page,'planning').handlers.click();
  const provider=page.node('mc-picker-provider'),search=page.node('mc-picker-search'),pagination=page.node('mc-picker-page');
  provider.value='openai';provider.handlers.change();
  assert.equal(routePickerOptions(page).length,1);
  assert.ok(descendants(routePickerOptions(page)[0]).some(child=>child.textContent==='Other coder'));
  provider.value='ollama';provider.handlers.change();
  search.value='fixture';search.handlers.input();
  assert.equal(pagination.textContent,'1 / 2');
  assert.equal(routePickerOptions(page).length,20);
  page.click('mc-picker-next');
  assert.equal(pagination.textContent,'2 / 2');
  const i18n=fs.readFileSync(path.join(__dirname,'../adaptive_rsi/web/i18n.js'),'utf8');
  const english=vm.runInNewContext(i18n.slice(0,i18n.indexOf('let language'))+';english');
  page.context.t=text=>english[text]??text;
  page.context.window.RSIModelCenter.translate();
  assert.match(page.node('mc-picker-title').textContent,/ · Select model$/);
  assert.equal(provider.value,'ollama');
  assert.equal(search.value,'fixture');
  assert.equal(pagination.textContent,'2 / 2');
  assert.equal(routePickerOptions(page).length,1);
  routePickerOptions(page)[0].handlers.click();
  assert.equal(page.node('mc-picker-dialog').open,false);
  assert.equal(page.savedDrafts.get('a').routes.planning.model,'fixture-21');
  await page.show('b');
  assert.equal(page.draft().planning.model,'scope-coder');
  await page.navigate({scope:'global'});
  assert.equal(page.draft().planning.model,'scope-coder');
  await page.navigate();
  assert.equal(page.draft().planning.model,'fixture-21');
  assert.deepEqual([...page.savedDrafts.keys()],['a']);
  assert.deepEqual(page.posts,[]);
});

test('advanced route form validates and persists a fallback within its current scope',async()=>{
  const page=await advancedRoutePage();page.click('mc-reset-inheritance');
  const feedback=page.node('mc-feedback').textContent;
  assert.match(feedback,/已选择跟随通用设置/);
  page.openAdvanced();page.effort('high');page.fallback('ollama','scope-coder');
  await page.submit('mc-advanced-form');
  assert.equal(page.dialog.open,true);
  assert.equal(page.node('mc-advanced-error').textContent,'备用模型应与主模型不同。');
  assert.equal(page.draft().planning.effort,'medium');
  page.fallback('openai','other-coder');
  await page.submit('mc-advanced-form');
  assert.equal(page.dialog.open,false);
  const expected={provider:'ollama',model:'scope-coder',effort:'high',fallback:{provider:'openai',model:'other-coder',effort:'default'}};
  assert.deepEqual(page.savedDrafts.get('a').routes.planning,expected);
  assert.equal(page.node('mc-feedback').textContent,feedback);
  assert.equal(page.node('mc-dirty').textContent,'模型分工有未保存的修改');
  assert.deepEqual(page.posts,[]);
  const reopened=await advancedRoutePage(page.savedDrafts);
  assert.deepEqual(reopened.draft().planning,expected);
  await reopened.click('mc-save-routes');
  assert.deepEqual(reopened.posts.map(({path,body})=>[path,body.project,body.models.planning]),[['model-center/routes','a',expected]]);
  assert.equal(reopened.savedDrafts.has('a'),false);
});

for(const failedRead of ['routes','state'])test(`route save acknowledges the write when the ${failedRead} read fails`,async()=>{
  const page=modelScopePage(),api=page.context.api;
  vm.runInContext('state.config_revision=7',page.context);
  await page.show('a');page.edit('high');
  let refreshes=0,fail=true;
  page.context.refresh=async()=>{
    refreshes++;
    if(fail&&failedRead==='state')throw new Error('State read failed');
    vm.runInContext('state.config_revision=8',page.context);
  };
  page.context.api=async(path,body)=>{
    if(fail&&failedRead==='routes'&&path==='model-center?project=a')throw new Error('Route read failed');
    return api(path,body);
  };
  page.hold();const saving=page.click('mc-save-routes');
  page.edit('low');page.release();await saving;
  assert.equal(page.posts[0].body.revision,7);
  assert.equal(page.overrides.get('a').planning.effort,'high');
  assert.equal(page.savedDrafts.get('a').baseline.planning.effort,'high');
  assert.equal(page.savedDrafts.get('a').routes.planning.effort,'low');
  assert.equal(page.node('mc-dirty').textContent,'模型分工有未保存的修改');
  assert.match(page.node('mc-feedback').textContent,/模型分工已保存，但刷新失败/);
  assert.equal(refreshes,1);
  fail=false;
  if(failedRead==='state')await page.context.refresh();
  await page.click('mc-save-routes');
  assert.equal(page.posts[1].body.revision,8);
  assert.equal(page.savedDrafts.has('a'),false);
});

for(const transition of ['project round trip','returning to the page','connection tab round trip'])test(`route save leaves newer feedback intact after ${transition}`,async()=>{
  const page=await diagnosisPage();page.click('model-tab-roles');page.edit('high');
  page.hold();const saving=page.click('mc-save-routes');
  await diagnosisTransitions[transition](page);
  page.click('model-tab-roles');
  assert.equal(page.node('mc-dirty').textContent,'正在保存模型分工…');
  page.click('mc-reset-inheritance');page.edit('low');
  const feedback=page.node('mc-feedback').textContent;
  assert.match(feedback,/已选择跟随通用设置/);
  page.release();await saving;
  assert.equal(page.node('mc-feedback').textContent,feedback);
  assert.equal(page.node('mc-dirty').textContent,'模型分工有未保存的修改');
  assert.equal(page.overrides.get('a').planning.effort,'high');
  assert.equal(page.savedDrafts.get('a').routes.planning.effort,'low');
});

for(const roundTrip of [false,true])test(`route save ${roundTrip?'ignores a stale':'shows the current'} revision rejection`,async()=>{
  const page=modelScopePage(),api=page.context.api;let reject;
  await page.show('a');page.edit('high');
  page.context.api=(path,body)=>path==='model-center/routes'?new Promise((_resolve,fail)=>{reject=fail;}):api(path,body);
  const saving=page.click('mc-save-routes');
  if(roundTrip){
    await page.show('b');await page.show('a');
    page.click('mc-reset-inheritance');page.edit('low');
  }
  reject(Object.assign(new Error('Revision conflict'),{status:409,code:'config_revision_conflict'}));
  await saving;
  assert.match(page.node('mc-feedback').textContent,roundTrip?/已选择跟随通用设置/:/Revision conflict/);
  assert.equal(page.savedDrafts.get('a').routes.planning.effort,roundTrip?'low':'high');
  assert.equal(page.node('mc-save-routes').disabled,false);
});

test('route save keeps the conflict detected by the acknowledgement read',async()=>{
  const page=modelScopePage(),api=page.context.api;
  await page.show('a');page.edit('high');page.hold();
  page.context.api=async(path,body)=>{
    if(path==='model-center?project=a')page.overrides.get('a').planning.effort='xhigh';
    return api(path,body);
  };
  const saving=page.click('mc-save-routes');page.edit('low');page.release();await saving;
  assert.match(page.node('mc-feedback').textContent,/服务器模型设置已变化/);
  assert.equal(page.draft().planning.effort,'xhigh');
  assert.equal(page.node('mc-save-routes').disabled,true);
});

for(const outcome of ['confirmed write','unconfirmed write','rejected write'])test(`route save reports a ${outcome} accurately after a project switch`,async()=>{
  const page=await diagnosisPage();page.click('model-tab-roles');page.edit('high');
  const api=page.context.api;let finish,renderProject;
  page.context.api=async(path,body)=>{
    if(path==='model-center?project=b')await new Promise(resolve=>{renderProject=resolve;});
    if(path==='model-center/routes'&&outcome!=='confirmed write'){
      await new Promise(resolve=>{finish=resolve;});
      if(outcome==='rejected write')throw Object.assign(new Error('Revision conflict'),{status:409,code:'config_revision_conflict'});
      await api(path,body);
      throw new TypeError('Connection lost');
    }
    if(path==='model-center?project=a'&&finish===undefined){
      await new Promise(resolve=>{finish=resolve;});throw new Error('Route read failed');
    }
    return api(path,body);
  };
  const saving=page.click('mc-save-routes');await new Promise(setImmediate);
  page.project('b');await new Promise(setImmediate);
  assert.equal(page.node('mc-dirty').textContent,'');
  finish();await saving;
  assert.equal(page.node('mc-dirty').textContent,'');
  renderProject();await new Promise(setImmediate);
  if(outcome==='confirmed write')assert.equal(page.node('toast').hidden,true);
  else assert.match(page.node('toast').textContent,outcome==='rejected write'?/先前的提交未成功/:/无法确认先前提交的模型分工是否已保存/);
  assert.equal(page.savedDrafts.has('a'),outcome!=='confirmed write');
  assert.equal(page.overrides.get('a').planning.effort,outcome==='rejected write'?'medium':'high');
  assert.equal(page.node('mc-dirty').textContent,'模型分工已保存');
});

test('equal-valued project overrides can be reset, persisted across reload, and follow later defaults',async()=>{
  const page=modelScopePage();await page.show('a');
  assert.equal(page.node('mc-save-routes').disabled,true);
  page.click('mc-reset-inheritance');
  assert.equal(page.node('mc-save-routes').disabled,false);
  assert.equal(page.savedDrafts.get('a').resetInheritance,true);
  const restored=modelScopePage(page.savedDrafts);await restored.show('a');
  assert.equal(restored.node('mc-save-routes').disabled,false);
  await restored.click('mc-save-routes');
  assert.equal(restored.overrides.get('a').planning,undefined);
  assert.equal(restored.node('mc-save-routes').disabled,true);
  assert.equal(restored.savedDrafts.has('a'),false);
  restored.globals.planning.effort='low';await restored.show('a');
  assert.equal(restored.draft().planning.effort,'low');
});

for(const mode of ['reload','scope-round-trip','pending-save'])test(`reset follows defaults changed before acknowledgement after ${mode}`,async()=>{
  const original=modelScopePage();await original.show('a');original.click('mc-reset-inheritance');
  const page=mode==='reload'?modelScopePage(original.savedDrafts):original;
  if(mode==='pending-save'){
    page.hold();const saving=page.click('mc-save-routes');await new Promise(setImmediate);
    page.globals.planning.effort='low';page.release();await saving;
  }else{
    page.globals.planning.effort='low';if(mode==='scope-round-trip')await page.show('b');
    await page.show('a');assert.equal(page.draft().planning.effort,'low');
    assert.equal(page.node('mc-save-routes').disabled,false);await page.click('mc-save-routes');
  }
  assert.deepEqual(page.posts.find(post=>post.path==='model-center/routes').body.inherit,['planning']);
  assert.equal(page.overrides.get('a').planning,undefined);
  assert.equal(page.draft().planning.effort,'low');assert.equal(page.node('mc-save-routes').disabled,true);
  page.globals.planning.effort='high';await page.show('a');assert.equal(page.draft().planning.effort,'high');
});

for(const effort of ['high','low'])test(`reset preserves later ${effort} edit across changed defaults and persisted reload`,async()=>{
  const original=modelScopePage();await original.show('a');original.click('mc-reset-inheritance');original.edit(effort);
  const page=modelScopePage(original.savedDrafts);page.globals.planning.effort='low';await page.show('a');
  assert.equal(page.draft().planning.effort,effort);
  await page.show('b');await page.show('a');assert.equal(page.draft().planning.effort,effort);
  await page.click('mc-save-routes');
  assert.deepEqual(page.posts[0].body.inherit,[]);assert.equal(page.posts[0].body.models.planning.effort,effort);
  assert.equal(page.node('mc-save-routes').disabled,true);
  assert.equal(page.overrides.get('a').planning?.effort,effort==='low'?undefined:effort);
});

for(const later of ['edit','reset','reset-then-edit'])test(`route acknowledgement retains later ${later} through a scope round trip`,async()=>{
  const page=modelScopePage();await page.show('a');page.click('mc-reset-inheritance');
  page.hold();const saving=page.click('mc-save-routes');await new Promise(setImmediate);
  if(later.includes('reset'))page.click('mc-reset-inheritance');
  if(later.includes('edit'))page.edit('high');
  await page.show('b');await page.show('a');
  page.release();await saving;
  assert.equal(page.draft().planning.effort,later.includes('edit')?'high':'medium');
  assert.equal(page.node('mc-save-routes').disabled,false);
  assert.equal(page.savedDrafts.get('a').resetInheritance,later.includes('reset'));
  await page.click('mc-save-routes');
  assert.equal(page.node('mc-save-routes').disabled,true);
  assert.equal(page.savedDrafts.has('a'),false);
});

test('a reset during an ordinary pending route save survives its acknowledgement',async()=>{
  const page=modelScopePage();await page.show('a');page.edit('high');page.hold();
  const saving=page.click('mc-save-routes');await new Promise(setImmediate);
  page.click('mc-reset-inheritance');await page.show('b');page.release();await saving;await page.show('a');
  assert.equal(page.draft().planning.effort,'medium');
  assert.equal(page.node('mc-save-routes').disabled,false);
  assert.equal(page.savedDrafts.get('a').resetInheritance,true);
  await page.click('mc-save-routes');assert.equal(page.overrides.get('a').planning,undefined);
});

test('a failed route save preserves inheritance reset intent for retry',async()=>{
  const page=modelScopePage();await page.show('a');page.click('mc-reset-inheritance');
  const api=page.context.api;page.context.api=async(path,body)=>{if(path==='model-center/routes')throw new Error('Save failed');return api(path,body);};
  await page.click('mc-save-routes');
  assert.equal(page.node('mc-save-routes').disabled,false);assert.equal(page.savedDrafts.get('a').resetInheritance,true);
  page.globals.planning.effort='low';await page.show('b');await page.show('a');
  page.context.api=api;page.hold();const retry=page.click('mc-save-routes');await new Promise(setImmediate);
  page.globals.planning.effort='high';page.release();await retry;
  assert.equal(page.draft().planning.effort,'high');
  assert.equal(page.node('mc-save-routes').disabled,true);assert.equal(page.overrides.get('a').planning,undefined);
});

test('reset edits survive failed save, reload, and a changed default on retry',async()=>{
  const original=modelScopePage();await original.show('a');original.click('mc-reset-inheritance');original.edit('high');
  const api=original.context.api;original.context.api=async(path,body)=>{if(path==='model-center/routes')throw new Error('Save failed');return api(path,body);};
  await original.click('mc-save-routes');assert.equal(original.savedDrafts.get('a').resetInheritance,true);
  const page=modelScopePage(original.savedDrafts);page.globals.planning.effort='low';await page.show('a');
  assert.equal(page.draft().planning.effort,'high');await page.click('mc-save-routes');
  assert.deepEqual(page.posts[0].body.inherit,[]);assert.equal(page.overrides.get('a').planning.effort,'high');
  assert.equal(page.node('mc-save-routes').disabled,true);assert.equal(page.savedDrafts.has('a'),false);
});

for(const projectEffort of ['medium','high'])for(const draftEffort of ['medium','xhigh'])test(`parent reset draft with project ${projectEffort} and draft ${draftEffort} requires an explicit reset`,async()=>{
  // 642 stores the project baseline and reset routes, but no resetModels.
  const route=effort=>({planning:{provider:'ollama',model:'scope-coder',effort,fallback:null}});
  const savedDrafts=new Map([['a',{baseline:route(projectEffort),routes:route(draftEffort),resetInheritance:true}]]);
  const page=modelScopePage(savedDrafts);page.overrides.set('a',route(projectEffort));page.globals.planning.effort='low';await page.show('a');
  assert.equal(page.draft().planning.effort,draftEffort);
  assert.equal(page.node('mc-save-routes').disabled,true);assert.equal(page.node('mc-undo').disabled,false);
  assert.match(page.node('mc-dirty').textContent,/未保存/);
  assert.match(page.node('mc-feedback').textContent,/缺少继承基线.*重新点击/);
  await page.click('mc-save-routes');assert.equal(page.posts.length,0);
  await page.show('b');await page.show('a');assert.equal(page.draft().planning.effort,draftEffort);
  assert.equal(page.node('mc-save-routes').disabled,true);assert.match(page.node('mc-feedback').textContent,/缺少继承基线/);
  page.edit('xhigh');await page.click('mc-save-routes');assert.equal(page.posts.length,0);
  const reopened=modelScopePage(savedDrafts);reopened.globals.planning.effort='low';await reopened.show('a');
  assert.equal(reopened.draft().planning.effort,'xhigh');assert.equal(reopened.node('mc-save-routes').disabled,true);
  assert.equal(savedDrafts.get('a').resetInheritance,true);assert.equal(savedDrafts.get('a').resetModels,undefined);
  reopened.click('mc-reset-inheritance');assert.equal(reopened.node('mc-save-routes').disabled,false);
  assert.equal(reopened.draft().planning.effort,'low');await reopened.click('mc-save-routes');
  assert.deepEqual(reopened.posts[0].body.inherit,['planning']);assert.equal(reopened.overrides.get('a').planning,undefined);
  assert.equal(reopened.node('mc-save-routes').disabled,true);assert.equal(savedDrafts.has('a'),false);
});

test('undo discards an ambiguous parent reset draft and allows ordinary editing',async()=>{
  const page=modelScopePage();await page.show('a');page.click('mc-reset-inheritance');
  delete page.savedDrafts.get('a').resetModels;
  const restored=modelScopePage(page.savedDrafts);await restored.show('a');
  assert.equal(restored.node('mc-save-routes').disabled,true);restored.click('mc-undo');
  assert.equal(restored.savedDrafts.has('a'),false);assert.equal(restored.node('mc-undo').disabled,true);
  restored.edit('high');assert.equal(restored.node('mc-save-routes').disabled,false);
  await restored.click('mc-save-routes');assert.equal(restored.overrides.get('a').planning.effort,'high');
});

test('undo clears equal-valued inheritance reset intent',async()=>{
  const page=modelScopePage();await page.show('a');page.click('mc-reset-inheritance');page.click('mc-undo');
  assert.equal(page.node('mc-save-routes').disabled,true);assert.equal(page.savedDrafts.has('a'),false);
});

for(const switchWith of ['show','scope-control'])test(`probe dialog invalidates on ${switchWith} scope change before start`,async()=>{
  const page=modelScopePage();await page.show('a');page.openProbe();
  assert.equal(page.node('mc-probe-dialog').open,true);
  if(switchWith==='show')await page.show('b');
  else{page.node('mc-scope').value='global';page.node('mc-scope').handlers.change();await page.context.lastAction;}
  assert.equal(page.node('mc-probe-dialog').open,false);
  await page.click('mc-probe-start');
  assert.equal(page.posts.filter(p=>p.path==='model-center/probe').length,0);
});

test('a current probe renders its result and retains the opening project',async()=>{
  const page=modelScopePage();await page.show('a');page.openProbe();await page.click('mc-probe-start');
  assert.equal(page.posts[0].body.project,'a');assert.match(page.node('mc-probe-result').textContent,/基础能力测试通过/);
  assert.equal(page.node('mc-probe-start').disabled,false);
});

for(const failure of [false,true])test(`delayed probe ${failure?'failure':'success'} cannot paint another project or a replacement dialog`,async()=>{
  const page=modelScopePage();await page.show('a');page.openProbe();page.hold();if(failure)page.failProbe();
  const probing=page.click('mc-probe-start');await new Promise(setImmediate);
  assert.equal(page.posts[0].body.project,'a');
  await page.show('b');assert.equal(page.node('mc-probe-result').textContent,'');
  page.release();await probing;
  assert.equal(page.node('mc-probe-result').textContent,'');assert.equal(page.node('mc-probe-dialog').open,false);
  await page.show('a');page.openProbe();assert.equal(page.node('mc-probe-result').textContent,'');
  page.node('mc-probe-dialog').close();
  await page.click('mc-probe-start');assert.equal(page.posts.length,1);
});

test('closing the probe dialog aborts the abandoned request and unblocks other models',async()=>{
  const page=modelScopePage();await page.show('a');page.openProbe();page.hold();
  const probing=page.click('mc-probe-start');await new Promise(setImmediate);
  assert.equal(page.probeSignals.length,1);assert.equal(page.probeSignals[0].aborted,false);
  assert.equal(page.node('mc-probe-start').textContent,'停止等待');
  page.node('mc-probe-dialog').close();
  assert.equal(page.node('mc-probe-dialog').open,false);
  assert.equal(page.probeSignals[0].aborted,true,'closing the dialog must abort the abandoned probe');
  page.otherProbe();
  assert.equal(page.node('mc-probe-dialog').open,true,'a closed probe must not keep other models blocked');
  assert.equal(page.node('mc-probe-dialog').dataset.model,'other-coder');
  page.openProbe();
  assert.equal(page.node('mc-probe-result').textContent,'已停止等待；测试可能仍在服务端继续、产生费用并记录结果。');
  page.release();await probing;
  assert.equal(page.node('mc-probe-start').disabled,false);
  await page.click('mc-probe-start');
  assert.equal(page.posts.filter(post=>post.path==='model-center/probe').length,2,'the same model can be tested again after cancelling');
});

test('the probe button cancels a running test without closing the dialog',async()=>{
  const page=modelScopePage();await page.show('a');page.openProbe();page.hold();
  const probing=page.click('mc-probe-start');await new Promise(setImmediate);
  await page.click('mc-probe-start');
  assert.equal(page.probeSignals[0].aborted,true);
  assert.equal(page.node('mc-probe-result').textContent,'已停止等待；测试可能仍在服务端继续、产生费用并记录结果。');
  assert.equal(page.node('mc-probe-start').textContent,'运行基础能力测试');
  assert.equal(page.node('mc-probe-start').disabled,false);
  page.release();await probing;
  assert.equal(page.node('mc-probe-dialog').open,true,'cancelling keeps the dialog open for another attempt');
});

test('the probe wait deadline warns about possible charges and remembers the original target',async()=>{
  const page=modelScopePage();await page.show('a');page.openProbe();page.hold();
  const i18n=fs.readFileSync(path.join(__dirname,'../adaptive_rsi/web/i18n.js'),'utf8');
  vm.runInContext(i18n.slice(0,i18n.indexOf('const staticText =')),page.context);
  const api=page.context.api;
  page.context.api=async(path,body,options)=>{
    const result=await api(path,body,options);
    options?.signal?.throwIfAborted();
    return result;
  };
  const probing=page.click('mc-probe-start');
  assert.equal(page.node('mc-probe-result').textContent,'正在执行基础能力测试…');
  page.fireTimer(16*60*1000);
  assert.equal(page.probeSignals[0].aborted,true);
  const deadlineResult=page.node('mc-probe-result').textContent;
  page.release();await probing;
  const notice='等待测试结果已超时。测试可能仍在服务端继续并产生费用。';
  assert.equal(page.node('mc-probe-result').textContent,notice);
  assert.equal(deadlineResult,notice,'the timer reports the end of the wait before request settlement');
  assert.equal(page.node('mc-probe-start').textContent,'运行基础能力测试');
  assert.equal(page.node('mc-probe-start').disabled,false);
  for(const project of ['b',null]){
    await page.show(project);page.openProbe();
    assert.equal(page.node('mc-probe-result').textContent,'');
  }
  await page.show('a');page.otherProbe();
  assert.equal(page.node('mc-probe-result').textContent,'');
  assert.equal(page.posts.length,1,'switching targets must not resubmit the probe');
  await page.click('mc-probe-start');
  page.node('mc-probe-dialog').close();page.openProbe();
  assert.equal(page.node('mc-probe-result').textContent,notice);
  assert.equal(page.posts.length,2);
  vm.runInContext(`language='en';window.RSIModelCenter.translate()`,page.context);
  assert.equal(page.node('mc-probe-result').textContent,'Timed out waiting for the test result. The test may still be running on the server and may incur charges.');
  vm.runInContext(`language='zh-CN';window.RSIModelCenter.translate()`,page.context);
  await page.click('mc-probe-start');
  assert.match(page.node('mc-probe-result').textContent,/基础能力测试通过/);
  page.node('mc-probe-dialog').close();page.openProbe();
  assert.equal(page.node('mc-probe-result').textContent,'');
  assert.deepEqual(page.posts.map(({body})=>[body.project,body.model]),[['a','scope-coder'],['a','other-coder'],['a','scope-coder']]);
});

test('a probe service timeout reports the known failure without a retained wait notice',async()=>{
  const page=modelScopePage();await page.show('a');page.openProbe();page.failProbe('timeout');
  await page.click('mc-probe-start');
  assert.equal(page.node('mc-probe-result').textContent,'请求超时，请重试。');
  assert.equal(page.probeSignals[0].aborted,false);
  assert.equal(page.timers.some(timer=>timer.active&&timer.delay===16*60*1000),false);
  page.node('mc-probe-dialog').close();page.openProbe();
  assert.equal(page.node('mc-probe-result').textContent,'');
  assert.equal(page.posts.length,1);
});

async function modelPreferencePage(field){
  const page=await diagnosisPage(),api=page.context.api,posts=[],reads=[];
  let finish,stored=false,readFailure=false;
  page.context.api=async(path,body,options)=>{
    if(path==='model-center/model'){
      posts.push(structuredClone(body));
      await new Promise((resolve,reject)=>{finish=error=>error?reject(error):resolve();});
      stored=body.model[field];
      return {saved:true};
    }
    if(path==='model-center'||path.startsWith('model-center?')){
      reads.push(path);
      if(readFailure)throw new Error('Confirmation read failed');
      const snapshot=await api(path,body,options);
      if(snapshot.project==='a'){
        const catalog=snapshot.providers.find(provider=>provider.id==='ollama').catalog;
        catalog.models[0][field]=stored;
        if(stored)catalog.models.push({id:'new-coder',name:'New coder'});
      }
      return snapshot;
    }
    return api(path,body,options);
  };
  await page.show('a');
  reads.length=0;
  const filter=page.node('mc-model-filter');filter.value='all';filter.handlers.change();
  const control=()=>{
    const [,actions]=page.node('mc-model-list').children[0].children;
    const [label,more]=actions.children;
    return field==='enabled'?label.children[0]:more.children[1].children[0];
  };
  return {...page,posts,reads,control,
    save(){
      const node=control();
      if(field==='enabled'){node.checked=true;node.handlers.change();}
      else node.handlers.click();
      assert.deepEqual(posts,[{project:'a',provider:'ollama',model:{id:'scope-coder',[field]:true}}]);
      return page.context.lastAction;
    },
    finish(error){finish(error);},
    failRead(){readFailure=true;},
    value(){return field==='enabled'?control().checked:control().textContent==='取消收藏';}
  };
}

for(const fails of [false,true])test(`model enable keeps the pending value through local redraws and settles after ${fails?'failure':'success'}`,async()=>{
  const page=await modelPreferencePage('enabled'),pending=page.save();
  for(const [id,event] of [['mc-search','input'],['mc-model-filter','change']]){
    page.node(id).handlers[event]();
    assert.equal(page.control().checked,true);
    assert.equal(page.control().disabled,true);
  }
  assert.equal(page.posts.length,1);
  page.finish(fails?new Error('Enable request failed'):undefined);
  await pending;
  assert.equal(page.control().checked,!fails);
  assert.equal(page.control().disabled,false);
});

const preferenceTransitions={
  'project switch':async page=>{page.project('b');await new Promise(setImmediate);},
  'project round trip':diagnosisTransitions['project round trip'],
  'provider switch':diagnosisTransitions['provider switch'],
  'provider round trip':diagnosisTransitions['provider round trip'],
  'leaving the page':diagnosisTransitions['leaving the page'],
  'returning to the page':diagnosisTransitions['returning to the page']
};
for(const field of ['enabled','favorite']){
  for(const [name,transition] of Object.entries(preferenceTransitions))for(const failure of [false,true]){
    test(`model preference ${field} keeps ${failure?'failure':'success'} scoped after ${name}`,async()=>{
      const page=await modelPreferencePage(field),pending=page.save();
      await transition(page);
      page.reads.length=0;
      page.finish(failure?new Error('Old model preference error'):undefined);
      await pending;
      assert.deepEqual(page.reads,failure||name==='project switch'?[]:['model-center?project=a']);
      assert.equal(page.node('mc-feedback').textContent,'');
      assert.equal(page.node('toast').hidden,true);
      if(!failure&&name!=='project switch'){
        if(name==='leaving the page'){
          page.click('model-test-view-models');await page.context.lastAction;
        }
        if(name==='provider switch')await page.provider('Ollama');
        assert.equal(page.value(),true);
        assert.equal(page.node('mc-model-count').textContent,2,'same-scope refresh keeps directory changes');
      }
    });
  }
  test(`model preference ${field} keeps current POST failure feedback`,async()=>{
    const page=await modelPreferencePage(field),pending=page.save();
    page.finish(new Error('Current model preference error'));await pending;
    assert.deepEqual(page.reads,[]);
    assert.equal(page.value(),false);
    assert.equal(page.control().disabled,false);
    assert.equal(page.node('mc-feedback').textContent,'Current model preference error');
    assert.equal(page.node('toast').hidden,field==='enabled');
  });
  test(`model preference ${field} keeps confirmed save after a failed read`,async()=>{
    const page=await modelPreferencePage(field),pending=page.save();
    page.failRead();page.finish();await pending;
    assert.deepEqual(page.reads,['model-center?project=a']);
    assert.equal(page.value(),true);
    assert.equal(page.control().disabled,false);
    assert.equal(page.node('mc-feedback').textContent,field==='enabled'?'模型选择范围已保存。':'');
    assert.equal(page.node('toast').hidden,true);
    page.node('mc-model-filter').handlers.change();
    assert.equal(page.value(),true,'confirmed preference survives a local redraw');
  });
}

async function modelResumePage(){
  const page=await diagnosisPage(),api=page.context.api,posts=[],reads=[],resumed=new Set();
  let readError;
  page.context.api=async(path,body,options)=>{
    if(path==='model-center/resume'){
      await new Promise((resolve,reject)=>posts.push({body:structuredClone(body),resolve,reject}));
      resumed.add(body.project+':'+body.provider);
      return {saved:true,resumed_tasks:0};
    }
    if(path==='model-center'||path.startsWith('model-center?')){
      reads.push(path);
      if(readError)throw readError;
      const snapshot=await api(path,body,options);
      for(const provider of snapshot.providers){
        provider.health=resumed.has(snapshot.project+':'+provider.id)
          ?{paused:false,failures:0}:{paused:true,failures:3,code:'timeout'};
      }
      return snapshot;
    }
    return api(path,body,options);
  };
  await page.show('a');
  reads.length=0;
  return {...page,posts,reads,failRead(error){readError=error;},resume:()=>page.node('mc-resume'),feedback:()=>page.node('mc-feedback').textContent};
}

const resumeTransitions={
  'project switch':preferenceTransitions['project switch'],
  'project round trip':diagnosisTransitions['project round trip'],
  'provider switch':diagnosisTransitions['provider switch'],
  'provider round trip':diagnosisTransitions['provider round trip'],
  'connection tab round trip':diagnosisTransitions['connection tab round trip'],
  'returning to the page':diagnosisTransitions['returning to the page']
};
for(const [name,transition] of Object.entries(resumeTransitions))for(const failure of [false,true]){
  test(`model resume keeps late ${failure?'failure':'success'} scoped after ${name}`,async()=>{
    const page=await modelResumePage(),pending=page.click('mc-resume');
    assert.deepEqual(page.posts.map(post=>post.body),[{provider:'ollama',project:'a'}]);
    await transition(page);
    const provider=page.node('mc-provider-name').textContent;
    page.reads.length=0;
    if(failure)page.posts[0].reject(new Error('Old resume error'));
    else page.posts[0].resolve();
    await pending;
    assert.deepEqual(page.reads,failure||name==='project switch'?[]:['model-center?project=a']);
    assert.equal(page.feedback(),'');
    assert.equal(page.node('toast').hidden,true);
    assert.equal(page.node('mc-provider-name').textContent,provider);
    assert.equal(page.resume().hidden,!failure&&name!=='project switch'&&name!=='provider switch');
  });
}

for(const outcome of ['success','POST failure','read failure'])test(`model resume keeps current ${outcome} consistent`,async()=>{
  const page=await modelResumePage(),pending=page.click('mc-resume');
  if(outcome==='read failure')page.failRead(new Error('Confirmation read failed'));
  if(outcome==='POST failure')page.posts[0].reject(new Error('Current resume error'));
  else page.posts[0].resolve();
  await pending;
  const failed=outcome==='POST failure';
  assert.deepEqual(page.reads,failed?[]:['model-center?project=a']);
  assert.equal(page.feedback(),failed?'Current resume error':'已恢复请求，下次调用将重新检查。');
  assert.equal(page.node('toast').hidden,!failed);
  assert.equal(page.resume().disabled,false);
  assert.equal(page.resume().hidden,!failed);
  assert.equal(page.node('mc-health').hidden,!failed);
  await page.provider('OpenAI');await page.provider('Ollama');
  assert.equal(page.resume().hidden,!failed,'local redraw preserves the confirmed health mark');
});

test('model resume prevents a duplicate POST while pending across redraws',async()=>{
  const page=await modelResumePage(),pending=page.click('mc-resume');
  await page.provider('OpenAI');await page.provider('Ollama');
  assert.equal(page.resume().disabled,true);
  page.click('mc-resume');
  assert.equal(page.posts.length,1);
  page.posts[0].reject(new Error('Resume failed'));await pending;
  assert.equal(page.resume().disabled,false);
  const retry=page.click('mc-resume');
  assert.equal(page.posts.length,2);
  page.posts[1].resolve();await retry;
  assert.equal(page.resume().hidden,true);
});

test('model resume preserves a newer provider error after an earlier provider succeeds',async()=>{
  const page=await modelResumePage(),earlier=page.click('mc-resume');
  await page.provider('OpenAI');
  const current=page.click('mc-resume');
  assert.deepEqual(page.posts.map(post=>post.body),[{provider:'ollama',project:'a'},{provider:'openai',project:'a'}]);
  page.posts[1].reject(new Error('Current provider error'));await current;
  page.posts[0].resolve();await earlier;
  assert.equal(page.feedback(),'Current provider error');
  assert.equal(page.node('toast').textContent,'Current provider error');
  assert.equal(page.resume().hidden,false);
  await page.provider('Ollama');
  assert.equal(page.resume().hidden,true);
});

test('model resume ignores a late confirmation-read error after switching projects',async()=>{
  const page=await modelResumePage(),api=page.context.api;
  let rejectRead;
  page.context.api=(path,...args)=>path==='model-center?project=a'
    ?new Promise((_,reject)=>{rejectRead=reject;})
    :api(path,...args);
  const pending=page.click('mc-resume');
  page.posts[0].resolve();await new Promise(setImmediate);
  assert.equal(typeof rejectRead,'function');
  await preferenceTransitions['project switch'](page);
  rejectRead(new Error('Old confirmation read error'));await pending;
  assert.equal(page.feedback(),'');
  assert.equal(page.node('toast').hidden,true);
  assert.equal(page.resume().hidden,false);
});

for(const failure of [false,true])test(`model catalog ignores stale ${failure?'failure':'success'} after a provider round trip`,async()=>{
  const page=await diagnosisPage(),api=page.context.api;
  let finish,reads=0;
  page.context.api=(path,body,options)=>{
    if(path==='model-center/fetch')return new Promise((resolve,reject)=>{finish=()=>failure?reject(new Error('Old catalog error')):resolve({});});
    if(path.startsWith('model-center?'))reads++;
    return api(path,body,options);
  };
  const pending=page.click('mc-fetch');
  assert.equal(page.node('mc-fetch').disabled,true);
  await page.provider('OpenAI');await page.provider('Ollama');
  assert.equal(page.node('mc-fetch').disabled,true);
  finish();await pending;
  assert.equal(reads,1,'the persisted catalog is still refreshed');
  assert.equal(page.node('mc-feedback').textContent,'');
  assert.equal(page.node('toast').hidden,true);
  assert.equal(page.node('mc-fetch').disabled,false);
});

test('model catalog does not surface a stale snapshot error after leaving the page',async()=>{
  const page=await diagnosisPage(),api=page.context.api;
  let rejectSnapshot;
  page.context.api=(path,body,options)=>{
    if(path==='model-center/fetch')return Promise.resolve({});
    if(path==='model-center?project=a'&&!rejectSnapshot)return new Promise((_,reject)=>{rejectSnapshot=reject;});
    return api(path,body,options);
  };
  const pending=page.click('mc-fetch');await new Promise(setImmediate);
  page.click('model-test-view-overview');
  rejectSnapshot(new Error('Old catalog snapshot error'));await pending;
  assert.equal(page.node('toast').hidden,true);
  assert.equal(page.node('mc-feedback').textContent,'');
});

for(const failure of [false,true])test(`model catalog keeps current ${failure?'failure':'success'} feedback`,async()=>{
  const page=await diagnosisPage(),api=page.context.api;
  page.context.api=async(path,body,options)=>{
    if(path!=='model-center/fetch')return api(path,body,options);
    if(failure)throw new Error('Current catalog error');
    return {};
  };
  await page.click('mc-fetch');
  assert.equal(page.node('mc-feedback').textContent,failure?'Current catalog error':'模型列表已更新，原来选择的模型没有改变。');
  assert.equal(page.node('mc-fetch').disabled,false);
});

for(const fails of [false,true])test(`catalog callback ${fails?'failure':'success'} preserves feedback after provider switch`,async()=>{
  const page=browser();let release,callback;
  const modelSource=fs.readFileSync(path.join(__dirname,'../adaptive_rsi/web/model-center.js'),'utf8');
  // Expose the production closure with only rendering/load stubbed for this focused ownership test.
  const instrumented=modelSource.replace('  init();','').replace('  return {show:(requested=null,reload=false)=>{',
    '  return {testSetup(){renderProvider=()=>{};load=async()=>{};active="openai";scope="a";return ()=>fetchProvider("openai","a",true);},testSwitch(){active="opencode";setStatus("Provider B feedback");},show:(requested=null,reload=false)=>{');
  page.context.english={};vm.runInContext(instrumented,page.context);
  page.context.fetch=async()=>new Promise(resolve=>{release=()=>resolve(response({},fails?503:200));});
  callback=page.context.window.RSIModelCenter.testSetup();
  const result=callback();page.context.window.RSIModelCenter.testSwitch();release();
  if(fails)await assert.rejects(result);else await result;
  assert.equal(page.node('mc-feedback').textContent,'Provider B feedback');
});

async function authCompletionPage({failure='',direct=false,hold='',preloadProviders=false,catalogFailAfterHold=false,catalogFailImmediate=0,catalogFailFirst=0}={}) {
  const page=browser(),calls={status:0,session:0,catalog:0,start:0,complete:0,providers:0},walk=node=>[node,...(node.children||[]).flatMap(walk)];
  const tick=()=>new Promise(setImmediate),session={id:'completion-A',backend:'codex',provider:null,state:'awaiting_authorization',method:direct?'code':'auto'};
  let release,held=false;
  const waitHeld=async stage=>{if(hold===stage&&!held){held=true;await new Promise(resolve=>{release=resolve;});}};
  page.context.fetch=async(url,options={})=>{
    if(url.endsWith('/api/auth/status')){
      calls.status++;if(calls.status>1){await waitHeld('status');if(calls.status===2&&failure==='status')return response({},503);if(failure==='session_required')return response({},401);}
      return response({sessions:calls.status===1?[session]:[],codex:{available:true,state:calls.status===1?'signed_out':'authenticated'}});
    }
    if(url.includes('/api/auth/session?id=')){calls.session++;if(url.includes('completion-B'))return response({...session,id:'completion-B',state:'starting'});return response({...session,state:calls.session===1?'awaiting_authorization':'completed'});}
    if(url.endsWith('/api/auth/complete')){calls.complete++;return response({...session,state:'completed'});}
    if(url.endsWith('/api/auth/cancel'))return response({...session,state:'cancelled'});
    if(url.endsWith('/api/auth/start')){calls.start++;return response({...session,id:'completion-B',state:'starting'});}
    if(url.endsWith('/api/auth/logout'))return response({ok:true});
    if(url.includes('/api/auth/providers?')){const providerCall=++calls.providers;if(providerCall>1)await waitHeld('providers');if(failure==='provider401'&&providerCall===2)return response({},401);return response({providers:[]});}
    throw new Error('Unexpected request '+url);
  };
  vm.runInContext(authSource,page.context);
  page.context.window.RSIAuth.show('openai',async()=>{
    calls.catalog++;await waitHeld('catalog');
    if(catalogFailFirst&&calls.catalog===1)throw Object.assign(new Error('Catalog unavailable'),{status:catalogFailFirst});
    if(catalogFailImmediate)throw Object.assign(new Error('Catalog unavailable'),{status:catalogFailImmediate});
    if(catalogFailAfterHold)throw Object.assign(new Error('Catalog unavailable'),{status:503});
    if(failure==='catalog'&&calls.catalog===1)throw Object.assign(new Error('Catalog unavailable'),{status:503});
    if(failure==='catalog503')throw Object.assign(new Error('Catalog unavailable'),{status:503});
    if(failure==='catalog400')throw Object.assign(new Error('Catalog rejected'),{status:400});
  });
  await tick();await tick();
  if(preloadProviders){page.context.window.RSIAuth.show('opencode',async()=>{});await tick();await tick();page.context.window.RSIAuth.show('openai',async()=>{});await tick();}
  return {page,calls,tick,walk,release:()=>release(),text:()=>walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' '),
    activeTimers:()=>page.timers.filter(timer=>timer.active&&timer.delay===1500).length,
    async finish(){
      if(direct){const form=walk(page.node('mc-auth')).find(node=>node.tagName==='FORM');form.children[0].children[0].value='TEST-CODE';form.handlers.submit({preventDefault(){}});}
      else page.fireTimer(1500);
      await tick();await tick();
    }};
}

for(const direct of [false,true])for(const failure of ['status','catalog']){
  test(`completed auth retries ${failure} refresh after ${direct?'code submission':'poll'} without repeating OAuth`,async()=>{
    const run=await authCompletionPage({failure,direct});await run.finish();
    assert.match(run.text(),/更新失败，正在重试/);
    assert.equal(run.calls.catalog,failure==='status'?0:1);
    run.page.fireTimer(1500);await run.tick();await run.tick();
    assert.doesNotMatch(run.text(),/更新失败/);
    assert.equal(run.calls.status,failure==='status'?3:2);
    assert.equal(run.calls.catalog,failure==='status'?1:2);
    assert.equal(run.calls.session,direct?1:2);
    assert.equal(run.calls.complete,direct?1:0);
    assert.equal(run.calls.start,0);
    assert.equal(run.page.timers.filter(timer=>timer.active&&timer.delay===1500).length,0);
  });
}

test('historical Codex login is not presented as the current account after credentials change',async()=>{
  const page=browser(),walk=node=>[node,...(node.children||[]).flatMap(walk)],tick=()=>new Promise(setImmediate);
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status'))return response({codex:{available:true,state:'authenticated'},sessions:[{id:'old-alice',backend:'codex',state:'completed',accounts:[{label:'alice@example.test',plan:'old-plan'}]}]});
    throw new Error('Unexpected request '+url);
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('openai',async()=>{});
  await tick();await tick();
  const content=walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' ');
  assert.match(content,/账号已连接/);assert.doesNotMatch(content,/alice@example\.test|old-plan/);
});

test('failed provider refresh hides old connection count after key changes',async()=>{
  const page=browser(),walk=node=>[node,...(node.children||[]).flatMap(walk)],tick=()=>new Promise(setImmediate);let providerCalls=0;
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status'))return response({sessions:[],opencode:{available:true,authenticated_providers:['example']}});
    if(url.includes('/api/auth/providers?'))return ++providerCalls===1?response([{id:'example',name:'Example',connected:true,connection_count:2,methods:[{index:0,type:'api',label:'API key',supported:true}]}]):response({},503);
    if(url.endsWith('/api/auth/key'))return response({ok:true});
    throw new Error('Unexpected request '+url);
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('opencode',async()=>{});await tick();await tick();
  const select=walk(page.node('mc-auth')).find(node=>node.tagName==='SELECT');select.value='example';select.handlers.change();
  assert.match(walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' '),/2 个账号/);
  const form=walk(page.node('mc-auth')).find(node=>node.tagName==='FORM');form.children[0].children[0].value='fixture';form.handlers.submit({preventDefault(){}});await tick();await tick();
  const content=walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' ');
  assert.equal(providerCalls,2);assert.doesNotMatch(content,/2 个账号/);
});

test('completed Codex session labels account details as a login attempt',async()=>{
  const page=browser(),walk=node=>[node,...(node.children||[]).flatMap(walk)],tick=()=>new Promise(setImmediate);let calls=0,statusCalls=0;
  const session={id:'codex-1',backend:'codex',provider:null,state:'awaiting_authorization'};
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status'))return response({codex:{available:true,state:++statusCalls>1?'authenticated':'unauthenticated'},sessions:statusCalls===1?[session]:[]});
    if(url.includes('/api/auth/session?id='))return response(++calls===1?session:{...session,state:'completed',accounts:[{label:'new@example.test',plan:'plus'}]});
    throw new Error('Unexpected request '+url);
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('openai',async()=>{});await tick();await tick();page.fireTimer(1500);await tick();await tick();
  const content=walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' ');
  assert.match(content,/本次登录尝试报告的账号：new@example\.test/);assert.match(content,/本次登录尝试报告的套餐：plus/);assert.doesNotMatch(content,/已连接账号：new/);
});

test('malformed provider connection counts are not displayed',async()=>{
  for(const value of [true,'2',1.5,-1,0,Number.MAX_SAFE_INTEGER+1]){
    const page=browser(),walk=node=>[node,...(node.children||[]).flatMap(walk)],tick=()=>new Promise(setImmediate);
    page.context.fetch=async url=>{
      if(url.endsWith('/api/auth/status'))return response({sessions:[],opencode:{available:true,authenticated_providers:['example']}});
      if(url.includes('/api/auth/providers?'))return response([{id:'example',name:'Example',connected:true,connection_count:value,methods:[]}]);
      throw new Error('Unexpected request '+url);
    };
    vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('opencode',async()=>{});await tick();await tick();
    const content=walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' ');assert.doesNotMatch(content,/个账号/,String(value));
  }
});

test('OAuth completion invalidates prior counts before slow status refresh',async()=>{
  const page=browser(),walk=node=>[node,...(node.children||[]).flatMap(walk)],tick=()=>new Promise(setImmediate);let statusCalls=0,sessionCalls=0,releaseStatus;
  const heldStatus=new Promise(resolve=>{releaseStatus=resolve;});const session={id:'oauth-2',backend:'opencode',provider:'example',state:'awaiting_authorization',method:'auto'};
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status')){statusCalls++;if(statusCalls>1)await heldStatus;return response({sessions:statusCalls===1?[session]:[],opencode:{available:true,authenticated_providers:['example']}});}
    if(url.includes('/api/auth/providers?'))return response([{id:'example',name:'Example',connected:true,connection_count:2,methods:[]}]);
    if(url.includes('/api/auth/session?id='))return response({...session,state:++sessionCalls>1?'completed':'awaiting_authorization'});
    throw new Error('Unexpected request '+url);
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('opencode',async()=>{});await tick();await tick();
  assert.match(walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' '),/2 个账号/);
  try{page.fireTimer(1500);await tick();await tick();assert.equal(statusCalls,2);assert.doesNotMatch(walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' '),/2 个账号/);}
  finally{releaseStatus();await tick();await tick();}
});

test('completed OAuth recovered between status and session refreshes counts',async()=>{
  const page=browser(),walk=node=>[node,...(node.children||[]).flatMap(walk)],tick=()=>new Promise(setImmediate);let releaseSession,providerCalls=0,statusCalls=0;
  const heldSession=new Promise(resolve=>{releaseSession=resolve;});const session={id:'recover-1',backend:'opencode',provider:'example',state:'awaiting_authorization',method:'auto'};
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status')){statusCalls++;return response({sessions:statusCalls===1?[session]:[],opencode:{available:true,authenticated_providers:['example']}});}
    if(url.includes('/api/auth/session?id=')){await heldSession;return response({...session,state:'completed'});}
    if(url.includes('/api/auth/providers?'))return response([{id:'example',name:'Example',connected:true,connection_count:++providerCalls===1?1:2,methods:[]}]);
    throw new Error('Unexpected request '+url);
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('opencode',async()=>{});await tick();await tick();
  assert.match(walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' '),/1 个账号/);releaseSession();await tick();await tick();
  assert.doesNotMatch(walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' '),/1 个账号/);
  page.fireTimer(1500);await tick();await tick();assert.equal(providerCalls,2);assert.match(walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' '),/2 个账号/);
});

test('provider metadata read during a pending key mutation never revives old counts',async()=>{
  const page=browser(),walk=node=>[node,...(node.children||[]).flatMap(walk)],tick=()=>new Promise(setImmediate);let releaseStatus,releaseKey,statusCalls=0,providerCalls=0,sessionCalls=0;
  const heldStatus=new Promise(resolve=>{releaseStatus=resolve;}),heldKey=new Promise(resolve=>{releaseKey=resolve;});
  const session={id:'oauth-other',backend:'opencode',provider:'other',state:'awaiting_authorization',method:'auto'};
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status')){statusCalls++;if(statusCalls===2)await heldStatus;if(statusCalls>2)return response({},503);return response({sessions:statusCalls===1?[session]:[],opencode:{available:true,authenticated_providers:['example']}});}
    if(url.includes('/api/auth/session?id='))return response({...session,state:++sessionCalls>1?'completed':'awaiting_authorization'});
    if(url.includes('/api/auth/providers?')){providerCalls++;return response([{id:'example',name:'Example',connected:true,connection_count:2,methods:[{index:0,type:'api',label:'API key',supported:true}]},{id:'other',name:'Other',connected:false,methods:[]}]);}
    if(url.endsWith('/api/auth/key')){await heldKey;return response({ok:true});}
    throw new Error('Unexpected request '+url);
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('opencode',async()=>{});await tick();await tick();
  const select=walk(page.node('mc-auth')).find(node=>node.tagName==='SELECT');select.value='example';select.handlers.change();page.fireTimer(1500);await tick();await tick();assert.equal(statusCalls,2);
  const form=walk(page.node('mc-auth')).find(node=>node.tagName==='FORM');form.children[0].children[0].value='fixture';form.handlers.submit({preventDefault(){}});page.context.lastAction.catch(()=>{});await tick();
  try{releaseStatus();await tick();await tick();assert.equal(providerCalls,2);assert.doesNotMatch(walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' '),/2 个账号/);}
  finally{releaseKey();await tick();await tick();}
  assert.doesNotMatch(walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' '),/2 个账号/);
});

test('discarded initial provider load is retried after recovered OAuth completion',async()=>{
  const page=browser(),walk=node=>[node,...(node.children||[]).flatMap(walk)],tick=()=>new Promise(setImmediate);let releaseFirst,providerCalls=0;
  const held=new Promise(resolve=>{releaseFirst=resolve;}),session={id:'recover-pending',backend:'opencode',provider:'example',state:'awaiting_authorization',method:'auto'};
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status'))return response({sessions:[session],opencode:{available:true,authenticated_providers:['example']}});
    if(url.includes('/api/auth/session?id='))return response({...session,state:'completed'});
    if(url.includes('/api/auth/providers?')){const n=++providerCalls;if(n===1)await held;return response([{id:'example',name:'Example',connected:true,connection_count:n===1?1:2,methods:[]}]);}
    throw new Error('Unexpected request '+url);
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('opencode',async()=>{});await tick();await tick();releaseFirst();await tick();await tick();
  const content=walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' ');
  assert.equal(providerCalls,2);assert.match(content,/2 个账号/);assert.doesNotMatch(content,/1 个账号/);
});

test('provider response begun during key change is discarded after mutation settles',async()=>{
  const page=browser(),walk=node=>[node,...(node.children||[]).flatMap(walk)],tick=()=>new Promise(setImmediate);let releaseStatus,releaseKey,releaseProviders,statusCalls=0,providerCalls=0,sessionCalls=0;
  const heldStatus=new Promise(resolve=>{releaseStatus=resolve;}),heldKey=new Promise(resolve=>{releaseKey=resolve;}),heldProviders=new Promise(resolve=>{releaseProviders=resolve;});
  const session={id:'oauth-late',backend:'opencode',provider:'other',state:'awaiting_authorization',method:'auto'};
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status')){statusCalls++;if(statusCalls===2)await heldStatus;if(statusCalls>2)return response({},503);return response({sessions:statusCalls===1?[session]:[],opencode:{available:true,authenticated_providers:['example']}});}
    if(url.includes('/api/auth/session?id='))return response({...session,state:++sessionCalls>1?'completed':'awaiting_authorization'});
    if(url.includes('/api/auth/providers?')){if(++providerCalls===2)await heldProviders;return response([{id:'example',name:'Example',connected:true,connection_count:2,methods:[{index:0,type:'api',label:'API key',supported:true}]},{id:'other',name:'Other',connected:false,methods:[]}]);}
    if(url.endsWith('/api/auth/key')){await heldKey;return response({ok:true});}
    throw new Error('Unexpected request '+url);
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('opencode',async()=>{});await tick();await tick();
  const select=walk(page.node('mc-auth')).find(node=>node.tagName==='SELECT');select.value='example';select.handlers.change();page.fireTimer(1500);await tick();await tick();
  const form=walk(page.node('mc-auth')).find(node=>node.tagName==='FORM');form.children[0].children[0].value='fixture';form.handlers.submit({preventDefault(){}});page.context.lastAction.catch(()=>{});await tick();
  releaseStatus();await tick();await tick();assert.equal(providerCalls,2);releaseKey();await tick();await tick();releaseProviders();await tick();await tick();
  assert.doesNotMatch(walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' '),/2 个账号/);
});

test('OpenCode key changes reload provider connection counts',async()=>{
  const page=browser(),walk=node=>[node,...(node.children||[]).flatMap(walk)],tick=()=>new Promise(setImmediate);
  let connected=false,providerCalls=0;
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status'))return response({sessions:[],opencode:{available:true,authenticated_providers:connected?['example']:[]}});
    if(url.includes('/api/auth/providers?')){providerCalls++;return response([{id:'example',name:'Example',connected,connection_count:connected?2:0,methods:[{index:0,type:'api',label:'API key',supported:true}]}]);}
    if(url.endsWith('/api/auth/key')){connected=true;return response({ok:true});}
    throw new Error('Unexpected request '+url);
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('opencode',async()=>{});
  await tick();await tick();
  const select=walk(page.node('mc-auth')).find(node=>node.tagName==='SELECT');select.value='example';select.handlers.change();
  const form=walk(page.node('mc-auth')).find(node=>node.tagName==='FORM');form.children[0].children[0].value='fixture';form.handlers.submit({preventDefault(){}});
  await tick();await tick();
  const content=walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' ');
  assert.equal(providerCalls,2);assert.match(content,/账号已连接 · 2 个账号/);assert.match(content,/Example · 已连接 · 2 个账号/);
});

test('OpenCode OAuth completion refreshes provider metadata',async()=>{
  const page=browser(),walk=node=>[node,...(node.children||[]).flatMap(walk)],tick=()=>new Promise(setImmediate);
  let providerCalls=0,sessionCalls=0,statusCalls=0;
  const session={id:'oauth-1',backend:'opencode',provider:'example',state:'awaiting_authorization',method:'auto'};
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status')){statusCalls++;return response({sessions:statusCalls===1?[session]:[],opencode:{available:true,authenticated_providers:statusCalls>1?['example']:[]}});}
    if(url.includes('/api/auth/providers?')){providerCalls++;return response([{id:'example',name:'Example',connected:providerCalls>1,connection_count:providerCalls>1?1:0,methods:[]}]);}
    if(url.includes('/api/auth/session?id=')){sessionCalls++;return response({...session,state:sessionCalls>1?'completed':'awaiting_authorization'});}
    throw new Error('Unexpected request '+url);
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('opencode',async()=>{});
  await tick();await tick();page.fireTimer(1500);await tick();await tick();
  const content=walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' ');
  assert.equal(providerCalls,2);assert.match(content,/账号已连接 · 1 个账号/);assert.match(content,/Example · 已连接 · 1 个账号/);
});

test('completed login status expiry exposes restart controls',async()=>{
  const run=await authCompletionPage({failure:'session_required'});await run.finish();
  assert.match(run.text(),/控制台登录已失效/);
  assert.ok(run.walk(run.page.node('mc-auth')).some(node=>node.tagName==='FORM'),'restart form should remain visible');
  assert.ok(!run.walk(run.page.node('mc-auth')).some(node=>node.textContent==='取消登录'),'completed session must not remain presented as running');
});

test('provider expiry invalidated by another provider mutation remains visible for current login',async()=>{
  const page=browser(),walk=node=>[node,...(node.children||[]).flatMap(walk)],tick=()=>new Promise(setImmediate);let providerCalls=0,statusCalls=0,sessionCalls=0,releaseProviders;
  const heldProviders=new Promise(resolve=>{releaseProviders=resolve;}),session={id:'codex-expiry',backend:'codex',provider:null,state:'awaiting_authorization',method:'auto'};
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status')){statusCalls++;if(statusCalls>2)return response({},503);return response({sessions:statusCalls===1?[session]:[],codex:{available:true,state:statusCalls>1?'authenticated':'signed_out'},opencode:{available:true,authenticated_providers:['example']}});}
    if(url.includes('/api/auth/session?id='))return response({...session,state:++sessionCalls>1?'completed':'awaiting_authorization'});
    if(url.includes('/api/auth/providers?')){if(++providerCalls===2){await heldProviders;return response({},401);}return response([{id:'example',name:'Example',connected:true,connection_count:1,methods:[{index:0,type:'api',label:'API key',supported:true}]}]);}
    if(url.endsWith('/api/auth/key'))return response({ok:true});
    throw new Error('Unexpected request '+url);
  };
  vm.runInContext('safe=(fn,form)=>{lastAction=originalSafe(fn,form);return lastAction;}',page.context);vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('opencode',async()=>{});await tick();await tick();page.context.window.RSIAuth.show('openai',async()=>{});await tick();await tick();
  page.fireTimer(1500);await tick();await tick();assert.equal(providerCalls,2);
  page.context.window.RSIAuth.show('opencode',async()=>{});await tick();
  const select=walk(page.node('mc-auth')).find(node=>node.tagName==='SELECT');select.value='example';select.handlers.change();
  const form=walk(page.node('mc-auth')).find(node=>node.tagName==='FORM');form.children[0].children[0].value='fixture';form.handlers.submit({preventDefault(){}});page.context.lastAction.catch(()=>{});await tick();await tick();
  releaseProviders();await tick();await tick();page.context.window.RSIAuth.show('openai',async()=>{});await tick();
  assert.match(walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' '),/控制台登录已失效/);
});

test('later expiry from current completion remains visible after newer provider success',async()=>{
  const page=browser(),walk=node=>[node,...(node.children||[]).flatMap(walk)],tick=()=>new Promise(setImmediate);let providerCalls=0,statusCalls=0,sessionCalls=0,releaseProviders;
  const held=new Promise(resolve=>{releaseProviders=resolve;}),session={id:'codex-late-expiry',backend:'codex',provider:null,state:'awaiting_authorization',method:'auto'};
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status')){statusCalls++;return response({sessions:statusCalls===1?[session]:[],codex:{available:true,state:statusCalls>1?'authenticated':'signed_out'},opencode:{available:true,authenticated_providers:['example']}});}
    if(url.includes('/api/auth/session?id='))return response({...session,state:++sessionCalls>1?'completed':'awaiting_authorization'});
    if(url.includes('/api/auth/providers?')){if(++providerCalls===2){await held;return response({},401);}return response([{id:'example',name:'Example',connected:true,connection_count:1,methods:[{index:0,type:'api',label:'API key',supported:true}]}]);}
    if(url.endsWith('/api/auth/key'))return response({ok:true});
    throw new Error('Unexpected request '+url);
  };
  vm.runInContext('safe=(fn,form)=>{lastAction=originalSafe(fn,form);return lastAction;}',page.context);vm.runInContext(authSource,page.context);
  page.context.window.RSIAuth.show('opencode',async()=>{});await tick();await tick();page.context.window.RSIAuth.show('openai',async()=>{});await tick();await tick();
  page.fireTimer(1500);await tick();await tick();assert.equal(providerCalls,2);
  page.context.window.RSIAuth.show('opencode',async()=>{});await tick();const select=walk(page.node('mc-auth')).find(node=>node.tagName==='SELECT');select.value='example';select.handlers.change();
  const form=walk(page.node('mc-auth')).find(node=>node.tagName==='FORM');form.children[0].children[0].value='fixture';form.handlers.submit({preventDefault(){}});await tick();await tick();assert.equal(providerCalls,3);
  releaseProviders();await tick();await tick();page.context.window.RSIAuth.show('openai',async()=>{});await tick();
  assert.match(walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' '),/控制台登录已失效/);
});

test('Codex completion preserves an in-flight OpenCode count refresh',async()=>{
  const page=browser(),walk=node=>[node,...(node.children||[]).flatMap(walk)],tick=()=>new Promise(setImmediate);let providerCalls=0,statusCalls=0,sessionCalls=0,releaseProviders;
  const held=new Promise(resolve=>{releaseProviders=resolve;}),session={id:'codex-during-count',backend:'codex',provider:null,state:'awaiting_authorization',method:'auto'};
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status')){statusCalls++;return response({sessions:statusCalls===1?[session]:[],codex:{available:true,state:statusCalls>2?'authenticated':'signed_out'},opencode:{available:true,authenticated_providers:['example']}});}
    if(url.includes('/api/auth/session?id='))return response({...session,state:++sessionCalls>1?'completed':'awaiting_authorization'});
    if(url.includes('/api/auth/providers?')){const n=++providerCalls;if(n===2)await held;if(n>2)return response({},503);return response([{id:'example',name:'Example',connected:true,connection_count:n===1?1:2,methods:[{index:0,type:'api',label:'API key',supported:true}]}]);}
    if(url.endsWith('/api/auth/key'))return response({ok:true});
    throw new Error('Unexpected request '+url);
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('opencode',async()=>{});await tick();await tick();
  const select=walk(page.node('mc-auth')).find(node=>node.tagName==='SELECT');select.value='example';select.handlers.change();const form=walk(page.node('mc-auth')).find(node=>node.tagName==='FORM');form.children[0].children[0].value='fixture';form.handlers.submit({preventDefault(){}});await tick();await tick();assert.equal(providerCalls,2);
  page.fireTimer(1500);await tick();await tick();releaseProviders();await tick();await tick();
  assert.match(walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' '),/2 个账号/);
});

test('starting another OpenCode login replaces an invalidated key count refresh',async()=>{
  const page=browser(),walk=node=>[node,...(node.children||[]).flatMap(walk)],tick=()=>new Promise(setImmediate);let providerCalls=0,releaseProviders;
  const held=new Promise(resolve=>{releaseProviders=resolve;});
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status'))return response({sessions:[],opencode:{available:true,authenticated_providers:['example']}});
    if(url.includes('/api/auth/providers?')){const n=++providerCalls;if(n===2)await held;return response([{id:'example',name:'Example',connected:true,connection_count:n===1?1:2,methods:[{index:0,type:'api',label:'API key',supported:true}]},{id:'other',name:'Other',connected:false,methods:[{index:0,type:'oauth',label:'OAuth',supported:true}]}]);}
    if(url.endsWith('/api/auth/key'))return response({ok:true});
    if(url.endsWith('/api/auth/start'))return response({id:'other-login',backend:'opencode',provider:'other',state:'awaiting_authorization',method:'auto'});
    throw new Error('Unexpected request '+url);
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('opencode',async()=>{});await tick();await tick();
  let select=walk(page.node('mc-auth')).find(node=>node.tagName==='SELECT');select.value='example';select.handlers.change();let form=walk(page.node('mc-auth')).find(node=>node.tagName==='FORM');form.children[0].children[0].value='fixture';form.handlers.submit({preventDefault(){}});await tick();await tick();assert.equal(providerCalls,2);
  select=walk(page.node('mc-auth')).find(node=>node.tagName==='SELECT');select.value='other';select.handlers.change();form=walk(page.node('mc-auth')).find(node=>node.tagName==='FORM');form.handlers.submit({preventDefault(){}});await tick();await tick();releaseProviders();await tick();await tick();
  assert.ok(providerCalls>=3,'an invalidated provider refresh must be replaced');assert.match(walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' '),/2 个账号/);
});

for(const startFails of [false,true])test(`OpenCode OAuth ${startFails?'failed':'pending'} start refreshes visible counts`,async()=>{
  const page=browser(),walk=node=>[node,...(node.children||[]).flatMap(walk)],tick=()=>new Promise(setImmediate);let providerCalls=0;
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status'))return response({sessions:[],opencode:{available:true,authenticated_providers:['example']}});
    if(url.includes('/api/auth/providers?'))return response([{id:'example',name:'Example',connected:true,connection_count:++providerCalls===1?1:2,methods:[{index:0,type:'oauth',label:'OAuth',supported:true}]}]);
    if(url.endsWith('/api/auth/start'))return startFails?response({},503):response({id:'new-oauth',backend:'opencode',provider:'example',state:'awaiting_authorization',method:'auto'});
    throw new Error('Unexpected request '+url);
  };
  vm.runInContext('safe=(fn,form)=>{lastAction=originalSafe(fn,form);return lastAction;}',page.context);vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('opencode',async()=>{});await tick();await tick();
  assert.match(walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' '),/1 个账号/);
  const form=walk(page.node('mc-auth')).find(node=>node.tagName==='FORM');form.handlers.submit({preventDefault(){}});await tick();await tick();
  assert.equal(providerCalls,2);assert.match(walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' '),/2 个账号/);
});

for(const operation of ['key','logout'])test(`failed OpenCode ${operation} refreshes hidden counts`,async()=>{
  const page=browser(),walk=node=>[node,...(node.children||[]).flatMap(walk)],tick=()=>new Promise(setImmediate);let providerCalls=0;
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status'))return response({sessions:[],opencode:{available:true,authenticated_providers:['example']}});
    if(url.includes('/api/auth/providers?'))return response([{id:'example',name:'Example',connected:true,connection_count:++providerCalls===1?1:2,methods:[{index:0,type:'api',label:'API key',supported:true}]}]);
    if(url.endsWith('/api/auth/'+operation))return response({},503);
    throw new Error('Unexpected request '+url);
  };
  vm.runInContext('safe=(fn,form)=>{lastAction=originalSafe(fn,form);return lastAction;}',page.context);vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('opencode',async()=>{});await tick();await tick();
  assert.match(walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' '),/1 个账号/);
  if(operation==='key'){const form=walk(page.node('mc-auth')).find(node=>node.tagName==='FORM');form.children[0].children[0].value='fixture';form.handlers.submit({preventDefault(){}});}
  else{const logout=walk(page.node('mc-auth')).find(node=>node.textContent==='退出账号');logout.handlers.click();}
  await tick();await tick();assert.equal(providerCalls,2);assert.match(walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' '),/2 个账号/);
});

test('completed login keeps restart controls while status refresh is held',async()=>{
  const run=await authCompletionPage({hold:'status'});await run.finish();
  const nodes=run.walk(run.page.node('mc-auth'));
  assert.ok(nodes.some(node=>node.tagName==='FORM'),'completed login allows starting again');
  assert.ok(nodes.some(node=>node.textContent==='停止等待'),'completed login can stop the pending refresh');
  assert.ok(!nodes.some(node=>node.textContent==='取消登录'),'completed login is not shown as cancellable');
  nodes.find(node=>node.textContent==='停止等待').handlers.click();await run.page.context.lastAction;
  run.release();await run.tick();await run.tick();assert.equal(run.calls.catalog,0);
});

for(const mode of ['stop','restart'])test(`${mode} invalidates a completed login's delayed status`,async()=>{
  const page=browser(),walk=node=>[node,...(node.children||[]).flatMap(walk)],tick=()=>new Promise(setImmediate);let releaseStatus,statusCalls=0,sessionCalls=0;
  const held=new Promise(resolve=>{releaseStatus=resolve;}),initial={id:'old-login',backend:'codex',provider:null,state:'awaiting_authorization',method:'auto'};
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status')){const n=++statusCalls;if(n===2){await held;return response({sessions:[],codex:{available:true,state:'authenticated'}});}return response({sessions:n===1?[initial]:[],codex:{available:true,state:'signed_out'}});}
    if(url.includes('/api/auth/session?id=')){sessionCalls++;return response(url.includes('new-login')?{...initial,id:'new-login',state:'completed'}:sessionCalls===1?initial:{...initial,state:'completed'});}
    if(url.endsWith('/api/auth/start'))return response({...initial,id:'new-login',state:'starting'});
    throw new Error('Unexpected request '+url);
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('openai',async()=>{});await tick();await tick();page.fireTimer(1500);await tick();await tick();assert.equal(statusCalls,2);
  if(mode==='stop'){const stop=walk(page.node('mc-auth')).find(node=>node.textContent==='停止等待');assert.ok(stop);stop.handlers.click();await tick();}
  const form=walk(page.node('mc-auth')).find(node=>node.tagName==='FORM');assert.ok(form);form.handlers.submit({preventDefault(){}});await tick();await tick();
  page.fireTimer(1500);await tick();await tick();assert.equal(statusCalls,3,'new session must not join the old hung status request');
  assert.match(walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' '),/尚未登录/);
  releaseStatus();await tick();await tick();assert.match(walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' '),/尚未登录/);
});

test('logout invalidates delayed completion status before refreshing account state',async()=>{
  const page=browser(),walk=node=>[node,...(node.children||[]).flatMap(walk)],tick=()=>new Promise(setImmediate);let releaseStatus,statusCalls=0,sessionCalls=0;
  const held=new Promise(resolve=>{releaseStatus=resolve;}),initial={id:'old-login',backend:'codex',provider:null,state:'awaiting_authorization',method:'auto'};
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status')){const n=++statusCalls;if(n===2){await held;return response({sessions:[],codex:{available:true,state:'authenticated'}});}return response({sessions:n===1?[initial]:[],codex:{available:true,state:n===1?'authenticated':'signed_out'}});}
    if(url.includes('/api/auth/session?id='))return response(++sessionCalls===1?initial:{...initial,state:'completed'});
    if(url.endsWith('/api/auth/logout'))return response({});
    if(url.includes('/api/auth/providers?'))return response([]);
    throw new Error('Unexpected request '+url);
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('openai',async()=>{});await tick();await tick();page.fireTimer(1500);await tick();await tick();assert.equal(statusCalls,2);
  const logout=walk(page.node('mc-auth')).find(node=>node.textContent==='退出账号');assert.ok(logout);logout.handlers.click();await tick();await tick();assert.equal(statusCalls,3);
  assert.match(walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' '),/尚未登录/);
  releaseStatus();await tick();await tick();assert.match(walk(page.node('mc-auth')).map(node=>node.textContent||'').join(' '),/尚未登录/);
});

test('stopping one completed login continues polling other active logins',async()=>{
  const page=browser(),walk=node=>[node,...(node.children||[]).flatMap(walk)],tick=()=>new Promise(setImmediate);let releaseStatus,statusCalls=0,codexCalls=0,otherCalls=0;
  const held=new Promise(resolve=>{releaseStatus=resolve;}),codex={id:'codex-login',backend:'codex',provider:null,state:'awaiting_authorization',method:'auto'},other={id:'other-login',backend:'opencode',provider:'example',state:'awaiting_authorization',method:'auto'};
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status')){if(++statusCalls===2){await held;return response({sessions:[],codex:{available:true,state:'authenticated'}});}return response({sessions:[codex,other],codex:{available:true,state:'signed_out'}});}
    if(url.includes('auth/session?id=codex-login'))return response(++codexCalls===1?codex:{...codex,state:'completed'});
    if(url.includes('auth/session?id=other-login')){otherCalls++;return response(other);}
    throw new Error('Unexpected request '+url);
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('openai',async()=>{});await tick();await tick();assert.equal(otherCalls,1);
  page.fireTimer(1500);await tick();await tick();assert.equal(statusCalls,2);
  const stop=walk(page.node('mc-auth')).find(node=>node.textContent==='停止等待');assert.ok(stop);stop.handlers.click();await tick();
  page.fireTimer(1500);await tick();await tick();assert.equal(otherCalls,2,'other active login remains polled');releaseStatus();await tick();
});

test('saving API key waits for account status requested after the key mutation',async()=>{
  const page=browser(),walk=node=>[node,...(node.children||[]).flatMap(walk)],tick=()=>new Promise(setImmediate);let releaseStatus,statusCalls=0,sessionCalls=0,keyCalls=0;
  const held=new Promise(resolve=>{releaseStatus=resolve;}),session={id:'opencode-login',backend:'opencode',provider:'example',state:'awaiting_authorization',method:'auto'};
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status')){const n=++statusCalls;if(n===2){await held;return response({sessions:[],opencode:{available:true,authenticated_providers:[]}});}return response({sessions:n===1?[session]:[],opencode:{available:true,authenticated_providers:n===1?[]:['example']}});}
    if(url.includes('auth/session?id=opencode-login'))return response(++sessionCalls===1?session:{...session,state:'completed'});
    if(url.includes('/api/auth/providers?'))return response([{id:'example',name:'Example',connected:true,methods:[{index:0,type:'api',label:'API key',supported:true}]}]);
    if(url.endsWith('/api/auth/key')){keyCalls++;return response({});}
    throw new Error('Unexpected request '+url);
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('opencode',async()=>{});await tick();await tick();page.fireTimer(1500);await tick();await tick();assert.equal(statusCalls,2);
  const form=walk(page.node('mc-auth')).find(node=>node.tagName==='FORM');assert.ok(form);form.children[0].children[0].value='fixture';form.handlers.submit({preventDefault(){}});await tick();await tick();
  assert.equal(keyCalls,1);assert.equal(statusCalls,3,'key save must request status after the mutation even while an older status hangs');
  assert.ok(walk(page.node('mc-auth')).some(node=>node.textContent==='退出账号'));
  releaseStatus();await tick();await tick();assert.ok(walk(page.node('mc-auth')).some(node=>node.textContent==='退出账号'),'older signed-out snapshot must be ignored');
});

test('stopping one completed login does not strand another shared status refresh',async()=>{
  const page=browser(),walk=node=>[node,...(node.children||[]).flatMap(walk)],tick=()=>new Promise(setImmediate);let releaseStatus,statusCalls=0,codexCalls=0;
  const held=new Promise(resolve=>{releaseStatus=resolve;}),codex={id:'codex-shared',backend:'codex',provider:null,state:'awaiting_authorization',method:'auto'},other={id:'other-shared',backend:'opencode',provider:'example',state:'awaiting_authorization',method:'code',attempt_generation:1};
  page.context.fetch=async url=>{
    if(url.endsWith('/api/auth/status')){const n=++statusCalls;if(n===2){await held;return response({sessions:[],codex:{available:true,state:'authenticated'}});}return response({sessions:n===1?[codex,other]:[],codex:{available:true,state:n===1?'signed_out':'authenticated'},opencode:{available:true,authenticated_providers:[]}});}
    if(url.includes('auth/session?id=codex-shared'))return response(++codexCalls===1?codex:{...codex,state:'completed'});
    if(url.includes('auth/session?id=other-shared'))return response(other);
    if(url.endsWith('/api/auth/complete'))return response({...other,state:'completed'});
    if(url.includes('/api/auth/providers?'))return response([{id:'example',name:'Example',connected:true,methods:[{index:0,type:'api',label:'API key',supported:true}]}]);
    throw new Error('Unexpected request '+url);
  };
  vm.runInContext(authSource,page.context);page.context.window.RSIAuth.show('openai',async()=>{});await tick();await tick();page.fireTimer(1500);await tick();await tick();assert.equal(statusCalls,2);
  page.context.window.RSIAuth.show('opencode',async()=>{});await tick();await tick();
  const code=walk(page.node('mc-auth')).find(node=>node.tagName==='FORM');assert.ok(code);code.children[0].children[0].value='fixture';code.handlers.submit({preventDefault(){}});await tick();await tick();
  const stop=walk(page.node('mc-auth')).find(node=>node.textContent==='停止等待');assert.ok(stop);stop.handlers.click();await tick();await tick();
  page.fireTimer(1500);await tick();await tick();assert.equal(statusCalls,3,'other completed login should retry instead of joining the stopped request');
  assert.equal(page.context.window.RSIAuth.isConnected('openai'),true);releaseStatus();await tick();await tick();
});

test('completed auth console expiry stays actionable and stops refresh retries',async()=>{
  const run=await authCompletionPage({failure:'session_required'});await run.finish();
  assert.match(run.text(),/控制台登录已失效/);assert.equal(run.calls.catalog,0);
  assert.equal(run.page.timers.filter(timer=>timer.active&&timer.delay===1500).length,0);
});

test('completed auth stops catalog retries on a non-retryable rejection',async()=>{
  const run=await authCompletionPage({failure:'catalog400'});await run.finish();
  assert.equal(run.calls.catalog,1);
  assert.match(run.text(),/模型目录刷新失败/);
  assert.equal(run.activeTimers(),0,'a 4xx catalog rejection must not keep retrying');
  assert.equal(run.calls.catalog,1,'no further catalog attempts after a permanent rejection');
});

test('completed auth bounds catalog retries for a persistent transient failure',async()=>{
  const run=await authCompletionPage({failure:'catalog503'});await run.finish();
  for(let attempt=0;attempt<8;attempt++){if(!run.activeTimers())break;run.page.fireTimer(1500);await run.tick();await run.tick();}
  assert.equal(run.calls.catalog,5,'catalog retries stop after four automatic retries');
  assert.match(run.text(),/模型目录刷新失败/);
  assert.equal(run.activeTimers(),0);
});

for(const hold of ['status','catalog'])for(const restart of [false,true]){
  test(`completion ${hold} pending cannot revive auth after ${restart?'restart':'cancel or logout'}`,async()=>{
    const run=await authCompletionPage({hold,failure:hold==='status'?'session_required':'catalog'});await run.finish();
    const button=run.walk(run.page.node('mc-auth')).find(node=>node.textContent===(hold==='status'?'停止等待':'退出账号'));
    assert.ok(button);button.handlers.click();await run.page.context.lastAction;
    if(restart){
      run.walk(run.page.node('mc-auth')).find(node=>node.tagName==='FORM').handlers.submit({preventDefault(){}});await run.page.context.lastAction;
    }
    run.release();await run.tick();await run.tick();
    assert.equal(run.calls.catalog,hold==='status'?0:1);
    assert.doesNotMatch(run.text(),/更新失败/);
    if(restart)assert.match(run.text(),/正在准备官方登录/);
    else assert.equal(run.page.timers.filter(timer=>timer.active&&timer.delay===1500).length,0);
  });
}

test('completion catalog starts while provider refresh is pending and does not repeat after logout',async()=>{
  const run=await authCompletionPage({hold:'providers',preloadProviders:true});await run.finish();
  assert.equal(run.calls.providers,2);
  assert.equal(run.calls.catalog,1,'provider refresh must not hold the catalog update');
  const logout=run.walk(run.page.node('mc-auth')).find(node=>node.textContent==='退出账号');
  assert.ok(logout);logout.handlers.click();await run.page.context.lastAction;
  run.release();await run.tick();await run.tick();
  assert.equal(run.calls.catalog,1,'releasing a stale provider request cannot repeat the catalog callback');
});


test('current OAuth provider expiry remains visible even when catalog succeeds',async()=>{
  const run=await authCompletionPage({failure:'provider401',preloadProviders:true});run.page.context.safe=run.page.context.originalSafe;
  await run.finish();await run.tick();await run.tick();
  assert.equal(run.calls.providers,2);assert.equal(run.calls.catalog,1);
  assert.match(run.text(),/控制台登录已失效/,'current OAuth session records console expiry');
  assert.equal(run.activeTimers(),0);
});


test('OAuth provider expiry is not erased by a later catalog success',async()=>{
  const run=await authCompletionPage({failure:'provider401',preloadProviders:true,hold:'catalog'});run.page.context.safe=run.page.context.originalSafe;
  await run.finish();await run.tick();await run.tick();
  assert.match(run.text(),/控制台登录已失效/);assert.equal(run.calls.catalog,1);
  run.release();await run.tick();await run.tick();
  assert.match(run.text(),/控制台登录已失效/,'later catalog success cannot erase the console expiry');assert.equal(run.activeTimers(),0);
});

test('old OAuth provider expiry is ignored after logout and newer provider success',async()=>{
  const run=await authCompletionPage({failure:'provider401',preloadProviders:true,hold:'providers'});run.page.context.safe=run.page.context.originalSafe;
  await run.finish();assert.equal(run.calls.providers,2);
  const logout=run.walk(run.page.node('mc-auth')).find(node=>node.textContent==='退出账号');assert.ok(logout);logout.handlers.click();
  await run.tick();await run.tick();assert.equal(run.calls.providers,3);
  run.release();await run.tick();await run.tick();
  assert.doesNotMatch(run.text(),/控制台登录已失效/);assert.doesNotMatch(run.page.node('toast').textContent,/登录已失效/);
});


test('catalog rejection after provider expiry remains visible and ends refresh stage',async()=>{
  const run=await authCompletionPage({failure:'provider401',preloadProviders:true,hold:'catalog',catalogFailAfterHold:true});run.page.context.safe=run.page.context.originalSafe;
  await run.finish();await run.tick();await run.tick();assert.match(run.text(),/控制台登录已失效/);
  run.release();await run.tick();await run.tick();
  assert.match(run.text(),/控制台登录已失效/);assert.match(run.text(),/模型目录刷新失败/,'catalog failure remains visible');assert.equal(run.activeTimers(),0);
});


test('provider expiry remains visible after switching auth views',async()=>{
  const run=await authCompletionPage({failure:'provider401',preloadProviders:true,hold:'providers'});run.page.context.safe=run.page.context.originalSafe;
  await run.finish();assert.equal(run.calls.providers,2);run.page.context.window.RSIAuth.show('opencode',()=>Promise.resolve());
  run.release();await run.tick();await run.tick();
  assert.match(run.page.node('toast').textContent,/登录已失效/,'session expiry is visible even when another provider is selected');
  assert.equal(run.page.node('toast').hidden,false);
});


for(const status of [503,400])test(`catalog ${status} failure before provider expiry is not lost`,async()=>{
  const run=await authCompletionPage({failure:'provider401',preloadProviders:true,hold:'providers',catalogFailImmediate:status});run.page.context.safe=run.page.context.originalSafe;
  await run.finish();await run.tick();await run.tick();assert.equal(run.calls.providers,2);assert.equal(run.calls.catalog,1);
  run.release();await run.tick();await run.tick();
  assert.match(run.text(),/控制台登录已失效/);assert.match(run.text(),/模型目录刷新失败/,'expiry must not hide a catalog failure');assert.equal(run.activeTimers(),0);
});


test('catalog success before provider expiry clears the earlier retry failure',async()=>{
  const run=await authCompletionPage({failure:'provider401',preloadProviders:true,hold:'providers',catalogFailFirst:503});run.page.context.safe=run.page.context.originalSafe;
  await run.finish();await run.tick();await run.tick();assert.equal(run.calls.providers,2);assert.equal(run.calls.catalog,1);
  assert.match(run.text(),/更新失败，正在重试/);assert.doesNotMatch(run.text(),/模型目录刷新失败/);
  run.page.fireTimer(1500);await run.tick();await run.tick();assert.equal(run.calls.catalog,2);
  run.release();await run.tick();await run.tick();
  assert.match(run.text(),/控制台登录已失效/);assert.doesNotMatch(run.text(),/模型目录刷新失败/,'successful retry clears the previous catalog failure');
});

test('pending completion catalog refresh cannot invoke duplicate callbacks',async()=>{
  const run=await authCompletionPage({hold:'catalog'});await run.finish();
  run.page.fireTimer(1500);await run.tick();assert.equal(run.calls.catalog,1);
  run.release();await run.tick();await run.tick();
  assert.equal(run.calls.catalog,1);
  assert.equal(run.page.timers.filter(timer=>timer.active&&timer.delay===1500).length,0);
});

function usagePage() {
  const page = browser(), requests = [];
  let ready, hiddenChanged;
  page.context.language = 'zh-CN';
  page.document.visibilityState = 'visible';
  page.document.addEventListener = (type, callback) => { if (type === 'DOMContentLoaded') ready = callback; };
  page.context.MutationObserver = class {
    constructor(callback) { hiddenChanged = callback; }
    observe(node, options) {
      assert.equal(node, page.node('view-usage'));
      assert.deepEqual(Array.from(options.attributeFilter), ['hidden']);
    }
  };
  vm.runInContext(usageSource, page.context);
  ready();
  page.node('view-usage').hidden = false;
  page.node('usage-totals').before = notice => { page.node('usage-totals').staleNotice=notice; };
  page.node('usage-period').value = 'all';
  page.node('usage-scope').value = 'current';
  page.node('usage-sort').value = 'recent';
  vm.runInContext('view="usage"', page.context);
  page.context.fetch = url => new Promise(resolve => {
    const params = new URLSearchParams(url.split('?')[1]);
    requests.push({params, finish(title, status = 200, callTotal = 0, total = 60) {
      const tasks = Number(params.get('offset')) < total
        ? [{task: title, title, project: 'a', state: 'failed', tokens: 100, attempts: 1}] : [];
      const offset = Number(params.get('offset')), limit = Number(params.get('limit'));
      const calls = params.has('task') ? Array.from({length: Math.max(0, Math.min(limit, callTotal - offset))},
        (_, index) => ({role: 'triage', model: `${title} ${offset + index + 1}`, provider: 'fixture',
          effort: 'high', state: 'done', created: 1700000000 - offset - index, unit: 'http_request'})) : [];
      resolve(response({summary: {tokens: 100, tasks: 1}, roles: [], daily: [], calls, call_total: callTotal,
        tasks, total}, status));
    }});
  });
  return Object.assign(page, {
    requests,
    show() { page.context.window.RSIUsage.show(); return page.context.lastAction; },
    search(query) { page.node('usage-search').value = query; page.node('usage-search').handlers.input(); },
    hide() { vm.runInContext('view="overview"', page.context); page.node('view-usage').hidden = true; hiddenChanged(); },
    active(delay) { return page.timers.filter(timer => timer.active && timer.delay === delay).length; },
    title() { return page.node('usage-tasks').children[0]?.children[0]?.children[0]?.textContent; }
  });
}

for (const timing of ['before-input', 'during-debounce', 'after-search']) {
  for (const status of timing === 'before-input' ? [200] : [200, 404, 500]) {
    test(`usage search survives an old ${status} response ${timing}`, async () => {
      const page = usagePage(), old = page.show();
      if (timing === 'before-input') { page.requests[0].finish('Old result'); await old; }
      page.search('latest query');
      assert.equal(page.active(350), 1);
      assert.equal(page.active(30000), 0);
      assert.equal(page.node('usage-refresh').disabled, false);
      if (timing === 'during-debounce') {
        page.requests[0].finish('Old result', status); await old;
        assert.equal(page.active(350), 1, 'old finalization must preserve the search');
        assert.equal(page.title(), undefined, 'old data must not render after input');
        assert.equal(page.active(30000), 0);
      }
      page.fireTimer(350);
      const search = page.context.lastAction;
      assert.equal(page.requests.length, 2);
      assert.equal(page.requests[1].params.get('q'), 'latest query');
      assert.equal(page.requests[1].params.get('offset'), '0');
      page.requests[1].finish('Latest result'); await search;
      if (timing === 'after-search') { page.requests[0].finish('Old result', status); await old; }
      assert.equal(page.title(), 'Latest result');
      assert.equal(page.node('usage-search').value, 'latest query');
      assert.equal(page.active(350), 0);
      assert.equal(page.active(30000), 1);
    });
  }
}

test('usage details retain the visible report time window after a filter refresh fails', async () => {
  const page = usagePage(), initial = page.show();
  page.requests[0].finish('Initial'); await initial;
  const originalEnd = page.requests[0].params.get('end');
  page.node('usage-period').value = '7';
  const failed = page.show();
  page.requests[1].finish('Unavailable', 503); await failed;
  page.node('usage-tasks').children[0].children.at(-1).handlers.click();
  const detail = page.context.lastAction;
  assert.equal(page.requests[2].params.get('task'), 'Initial');
  assert.equal(page.requests[2].params.get('start'), '0');
  assert.equal(page.requests[2].params.get('end'), originalEnd);
  page.requests[2].finish('Details'); await detail;
  assert.equal(page.node('usage-detail').open, true);
});

test('usage details recover when the call total shrinks during pagination', async () => {
  const page = usagePage();
  let now = 1700000000000;
  page.context.Date = class extends Date { static now() { return now; } };
  page.node('usage-period').value = '7';
  page.search('fixture task');
  page.fireTimer(350);
  const report = page.context.lastAction;
  page.requests[0].finish('fixture task'); await report;
  const content = page.node('usage-detail-content');
  const dialog = page.node('usage-detail');
  const button = label => descendants(content).find(node => node.tagName === 'BUTTON' && node.textContent === label);
  const calls = () => descendants(content).filter(node => node.className === 'usage-call');
  const open = page.node('usage-tasks').children[0].children.at(-1);
  assert.equal(open.textContent, '查看用量明细');
  assert.equal(page.requests[0].params.get('q'), 'fixture task');
  const expectedScope = new URLSearchParams(page.requests[0].params);
  expectedScope.delete('q');
  expectedScope.set('task', 'fixture task');
  expectedScope.delete('offset');
  function checkRequest(request, offset) {
    const scope = new URLSearchParams(request.params);
    assert.equal(scope.get('offset'), String(offset));
    scope.delete('offset');
    assert.deepEqual(Object.fromEntries(scope), Object.fromEntries(expectedScope));
  }
  function startPage(node, offset) {
    const index = page.requests.length;
    assert.ok(node);
    node.handlers.click();
    const request = page.requests[index];
    checkRequest(request, offset);
    return {pending: page.context.lastAction, request};
  }
  async function lastRequest(offset) {
    const count = page.requests.length;
    await new Promise(setImmediate);
    assert.equal(page.requests.length, count + 1);
    const request = page.requests[count];
    checkRequest(request, offset);
    return request;
  }
  async function loadPage(node, offset, label, total) {
    const {pending, request} = startPage(node, offset);
    request.finish(label, 200, total); await pending;
  }

  await loadPage(open, 0, 'First', 60);
  assert.equal(calls().length, 25);
  await loadPage(button('下一页'), 25, 'Second', 60);
  assert.match(textOf(calls()[0]), /Second 26/);
  now += 120000;
  const next = startPage(button('下一页'), 50);
  next.request.finish('Out of range', 200, 36);
  await new Promise(setImmediate);
  assert.equal(calls().length, 25, 'an empty out-of-range response must not replace the visible calls');
  assert.equal(page.requests.length, 5);
  checkRequest(page.requests[4], 25);
  page.requests[4].finish('Last', 200, 36); await next.pending;
  assert.equal(calls().length, 11);
  assert.match(textOf(calls()[0]), /Last 26/);
  assert.match(textOf(content.children.at(-1)), /36 次调用/);
  assert.equal(button('下一页'), undefined);
  assert.ok(button('上一页'));

  dialog.close();
  await loadPage(open, 0, 'First', 60);
  await loadPage(button('下一页'), 25, 'Visible', 60);
  const visibleRows = calls(), visibleSelection = content.children[2];
  const shrinking = startPage(button('下一页'), 50);
  shrinking.request.finish('Out of range', 200, 36);
  const secondFallback = await lastRequest(25);
  secondFallback.finish('Shrank again', 200, 25);
  const firstFallback = await lastRequest(0);
  assert.deepEqual(calls(), visibleRows);
  firstFallback.finish('Unavailable', 503); await shrinking.pending;
  assert.deepEqual(calls(), visibleRows);
  const notice = content.querySelector('[data-form-error]');
  assert.equal(notice.attributes.role, 'status');
  assert.match(textOf(notice), /仍显示上次加载的记录/);
  await loadPage(button('重试'), 0, 'Retried', 26);
  assert.ok(!content.querySelector('[data-form-error]'));
  assert.equal(content.children[2].textContent, visibleSelection.textContent);
  assert.match(textOf(calls()[0]), /Retried 1/);
  assert.equal(button('上一页'), undefined);

  const exhausted = startPage(button('下一页'), 25);
  const zeroRequestCount = page.requests.length;
  exhausted.request.finish('No calls', 200, 0); await exhausted.pending;
  assert.equal(page.requests.length, zeroRequestCount);
  assert.equal(calls().length, 0);
  assert.match(textOf(content.children.at(-1)), /0 次调用/);
  assert.equal(button('上一页'), undefined);
  assert.equal(button('下一页'), undefined);

  const i18n = fs.readFileSync(path.join(__dirname, '../adaptive_rsi/web/i18n.js'), 'utf8');
  vm.runInContext(i18n.slice(0, i18n.indexOf('const staticText =')), page.context);
  page.context.translateStatic = () => {};
  for (const trigger of ['newer page', 'close', 'language', 'project']) {
    if (dialog.open) dialog.close();
    await loadPage(open, 0, 'First', 60);
    await loadPage(button('下一页'), 25, 'Visible', 60);
    const next = startPage(button('下一页'), 50);
    next.request.finish('Out of range', 200, 36);
    const fallback = await lastRequest(25);
    if (trigger === 'newer page') {
      await loadPage(button('上一页'), 0, 'Newer', 60);
    } else if (trigger === 'close') {
      dialog.close();
    } else if (trigger === 'language') {
      page.node('language-select').value = 'en';
      page.node('language-select').handlers.change(); await page.context.lastAction;
      assert.equal(page.context.t('无法加载此页用量明细，仍显示上次加载的记录。'),
        'This page of usage details could not load. The last loaded records are still shown.');
    } else {
      vm.runInContext('projectId="b"', page.context);
      page.node('project-select').handlers.change();
      const project = page.context.lastAction;
      assert.equal(page.requests.at(-1).params.get('project'), 'b');
      page.requests.at(-1).finish('New project'); await project;
    }
    const visibleContent = [...content.children], requestCount = page.requests.length;
    fallback.finish('Stale', trigger === 'language' ? 503 : 200, 12); await next.pending;
    assert.equal(page.requests.length, requestCount, trigger);
    assert.deepEqual(content.children, visibleContent, trigger);
    assert.equal(dialog.open, trigger === 'newer page', trigger);
    if (trigger === 'language') {
      page.node('language-select').value = 'zh-CN';
      page.node('language-select').handlers.change(); await page.context.lastAction;
    }
  }
});

test('usage coalesces repeated input, resets pagination and refreshes the latest query', async () => {
  const page = usagePage(), initial = page.show();
  page.requests[0].finish('Initial'); await initial;
  page.node('usage-next').onclick(); const next = page.context.lastAction;
  assert.equal(page.requests[1].params.get('offset'), '25');
  page.requests[1].finish('Page two'); await next;
  page.search('first'); page.search('latest');
  assert.equal(page.active(350), 1);
  assert.equal(page.active(30000), 0);
  page.fireTimer(350); const search = page.context.lastAction;
  assert.equal(page.requests.length, 3);
  assert.equal(page.requests[2].params.get('q'), 'latest');
  assert.equal(page.requests[2].params.get('offset'), '0');
  page.document.visibilityState = 'hidden';
  page.requests[2].finish('Latest'); await search;
  assert.equal(page.active(60000), 1);
  page.document.visibilityState = 'visible';
  page.fireTimer(60000); const refresh = page.context.lastAction;
  assert.equal(page.requests[3].params.get('q'), 'latest');
  page.requests[3].finish('Refreshed'); await refresh;
  assert.equal(page.active(30000), 1);
});

test('usage pagination stays disabled during a load and re-enables at the boundaries', async () => {
  const page = usagePage(), initial = page.show();
  assert.equal(page.node('usage-prev').disabled, true, 'prev must be disabled while a page loads');
  assert.equal(page.node('usage-next').disabled, true, 'next must be disabled while a page loads');
  page.requests[0].finish('Initial'); await initial;
  assert.equal(page.node('usage-page').textContent, '60 条记录 · 1–25');
  assert.equal(page.node('usage-prev').disabled, true, 'prev must stay disabled on the first page');
  assert.equal(page.node('usage-next').disabled, false);
  page.node('usage-next').onclick(); const second = page.context.lastAction;
  assert.equal(page.node('usage-prev').disabled, true, 'prev must be disabled while a page loads');
  assert.equal(page.node('usage-next').disabled, true, 'next must be disabled while a page loads');
  page.requests[1].finish('Page two'); await second;
  assert.equal(page.node('usage-page').textContent, '60 条记录 · 26–50');
  page.node('usage-next').onclick(); const third = page.context.lastAction;
  page.requests[2].finish('Page three'); await third;
  assert.equal(page.node('usage-page').textContent, '60 条记录 · 51–60');
  assert.equal(page.node('usage-next').disabled, true, 'next must be disabled on the last page');
  assert.equal(page.node('usage-prev').disabled, false);
  page.node('usage-prev').onclick(); const previous = page.context.lastAction;
  page.requests[3].finish('Page two again'); await previous;
  assert.equal(page.node('usage-page').textContent, '60 条记录 · 26–50');
});

test('usage pagination restores the rendered page when a request fails', async () => {
  const page = usagePage(), initial = page.show();
  page.requests[0].finish('Initial'); await initial;
  page.node('usage-next').onclick(); const second = page.context.lastAction;
  page.requests[1].finish('Page two', 500); await second.catch(() => {});
  assert.equal(page.title(), 'Initial', 'a failed page load must keep the previous rows');
  assert.equal(page.node('usage-page').textContent, '60 条记录 · 1–25', 'the page label must match the rendered rows after a failure');
  assert.equal(page.node('usage-refresh').disabled, false);
  page.node('usage-next').onclick(); const retry = page.context.lastAction;
  assert.equal(page.requests[2].params.get('offset'), '25', 'the retry must request the failed page again instead of skipping it');
  page.requests[2].finish('Page two retried'); await retry;
  assert.equal(page.title(), 'Page two retried');
  assert.equal(page.node('usage-page').textContent, '60 条记录 · 26–50');
});

test('usage clamps an offset beyond the total and reloads the clamped page', async () => {
  const page = usagePage(), initial = page.show();
  page.requests[0].finish('Initial'); await initial;
  page.node('usage-next').onclick(); const second = page.context.lastAction;
  page.requests[1].finish('Page two'); await second;
  page.node('usage-next').onclick(); const third = page.context.lastAction;
  page.requests[2].finish('Page three'); await third;
  page.node('usage-refresh').onclick(); const refresh = page.context.lastAction;
  assert.equal(page.requests[3].params.get('offset'), '50');
  page.requests[3].finish('Out of range', 200, 0, 36); await refresh;
  const clamped = page.context.lastAction;
  assert.equal(page.requests[4].params.get('offset'), '25');
  page.requests[4].finish('Clamped', 200, 0, 36); await clamped;
  assert.equal(page.node('usage-page').textContent, '36 条记录 · 26–36');
  assert.equal(page.title(), 'Clamped', 'the clamped page must render its own rows');
  assert.equal(page.node('usage-next').disabled, true, 'next must be disabled after clamping to the last page');
  assert.equal(page.node('usage-prev').disabled, false);
});

test('usage retains the visible report when offset recovery fails after a filter change', async () => {
  const page = usagePage();
  const lastSuccess = 1700000000000;
  let now = lastSuccess;
  page.context.Date = class extends Date { static now() { return now; } };
  const stamp = time => vm.runInContext(`stamp(${time / 1000})`, page.context);
  const initial = page.show();
  page.requests[0].finish('Page one'); await initial;
  page.node('usage-next').onclick(); const second = page.context.lastAction;
  page.requests[1].finish('Page two'); await second;
  page.node('usage-next').onclick(); const third = page.context.lastAction;
  page.requests[2].finish('Visible task'); await third;
  const visibleEnd = page.requests[2].params.get('end');

  now += 60000;
  page.node('usage-period').value = '7';
  page.node('usage-period').handlers.change(); const filtered = page.context.lastAction;
  assert.equal(page.requests[3].params.get('offset'), '0');
  page.requests[3].finish('Unavailable', 503); await filtered;
  const notice = page.node('usage-totals').staleNotice;
  const visibleWarning = notice.children[0].textContent;
  assert.match(visibleWarning, /全部时间/);
  assert.ok(visibleWarning.includes(stamp(lastSuccess)));

  now += 60000;
  page.node('usage-refresh').onclick(); const refresh = page.context.lastAction;
  assert.equal(page.requests[4].params.get('offset'), '50');
  page.requests[4].finish('Out of range', 200, 0, 36); await refresh;
  const clamped = page.context.lastAction;
  assert.equal(page.requests[5].params.get('offset'), '25');
  assert.equal(page.title(), 'Visible task');
  assert.equal(notice.hidden, false, 'an out-of-range response must keep the existing stale warning visible');

  page.node('usage-tasks').children[0].children.at(-1).handlers.click();
  const detail = page.context.lastAction;
  assert.equal(page.requests[6].params.get('task'), 'Visible task');
  assert.equal(page.requests[6].params.get('start'), '0');
  assert.equal(page.requests[6].params.get('end'), visibleEnd);
  page.requests[6].finish('Details'); await detail;
  assert.ok(textOf(page.node('usage-detail-content')).includes('全部时间'));
  assert.ok(textOf(page.node('usage-detail-content')).includes(stamp(lastSuccess)));

  page.requests[5].finish('Unavailable', 503); await clamped;
  assert.equal(page.title(), 'Visible task');
  assert.equal(page.node('usage-page').textContent, '60 条记录 · 51–60');
  assert.equal(notice.hidden, false);
  assert.equal(notice.children[0].textContent, visibleWarning);
});

for (const status of [200, 503]) {
  test(`usage language changes preserve visible pagination while loading (recovery ${status})`, async () => {
    const page = usagePage();
    const i18n = fs.readFileSync(path.join(__dirname, '../adaptive_rsi/web/i18n.js'), 'utf8');
    vm.runInContext(i18n.slice(0, i18n.indexOf('const staticText =')), page.context);
    page.context.translateStatic = () => {};
    async function changeLanguage(language) {
      page.node('language-select').value = language;
      page.node('language-select').handlers.change();
      await page.context.lastAction;
    }
    function pagination() {
      return {title: page.title(), label: page.node('usage-page').textContent,
        disabled: ['usage-prev', 'usage-next', 'usage-refresh'].map(id => page.node(id).disabled)};
    }
    async function checkDetail(requestIndex, reportRequest, title, at) {
      page.node('usage-tasks').children[0].children.at(-1).handlers.click();
      const detail = page.context.lastAction, request = page.requests[requestIndex];
      assert.equal(request.params.get('task'), title);
      assert.equal(request.params.get('start'), reportRequest.params.get('start'));
      assert.equal(request.params.get('end'), reportRequest.params.get('end'));
      assert.equal(request.params.get('offset'), '0');
      request.finish('Details'); await detail;
      const stamp = vm.runInContext(`stamp(${at / 1000})`, page.context);
      assert.equal(page.node('usage-detail-content').children[2].textContent, `All time · A · ${stamp}`);
    }

    let now = 1700000000000;
    page.context.Date = class extends Date { static now() { return now; } };
    const initial = page.show();
    page.requests[0].finish('First page'); await initial;
    page.node('usage-next').onclick(); const second = page.context.lastAction;
    await changeLanguage('en');
    const ordinary = pagination();
    page.requests[1].finish('Second page'); await second;
    const loaded = pagination();
    page.node('usage-next').onclick(); const third = page.context.lastAction;
    page.requests[2].finish('Visible last page'); await third;
    const visibleAt = now;
    await changeLanguage('zh-CN');

    now += 60000;
    page.node('usage-refresh').onclick(); const refresh = page.context.lastAction;
    assert.equal(page.requests[3].params.get('offset'), '50');
    page.requests[3].finish('Out of range', 200, 0, 36); await refresh;
    const recovery = page.context.lastAction;
    assert.equal(page.requests[4].params.get('offset'), '25');
    await changeLanguage('en');
    const recovering = pagination();
    await checkDetail(5, page.requests[2], 'Visible last page', visibleAt);

    page.requests[4].finish('Recovered page', status, 0, 36); await recovery;
    const settled = pagination();
    const notice = page.node('usage-totals').staleNotice;
    if (status === 200) {
      assert.equal(notice.hidden, true);
      await checkDetail(6, page.requests[4], 'Recovered page', now);
    } else {
      assert.equal(notice.hidden, false);
      await checkDetail(6, page.requests[2], 'Visible last page', visibleAt);
      notice.children[1].handlers.click(); const retry = page.context.lastAction;
      assert.equal(page.requests[7].params.get('offset'), '50');
      page.requests[7].finish('Retried last page'); await retry;
      assert.equal(page.title(), 'Retried last page');
    }
    assert.deepEqual({ordinary, loaded, recovering, settled}, {
      ordinary: {title: 'First page', label: '60 records · 1–25', disabled: [true, true, true]},
      loaded: {title: 'Second page', label: '60 records · 26–50', disabled: [false, false, false]},
      recovering: {title: 'Visible last page', label: '60 records · 51–60', disabled: [true, true, true]},
      settled: status === 200
        ? {title: 'Recovered page', label: '36 records · 26–36', disabled: [false, true, false]}
        : {title: 'Visible last page', label: '60 records · 51–60', disabled: [false, true, false]}
    });
  });
}

test('usage detail roles fall back to the usage role names for triage and acceptance', async () => {
  const page = usagePage(), initial = page.show();
  page.requests[0].finish('Initial'); await initial;
  const textOf = node => [node.textContent, ...(node.children || []).map(textOf)].filter(Boolean).join(' ');
  const details = [];
  page.context.fetch = url => new Promise(resolve => {
    details.push({finish: data => resolve(response(data))});
  });
  page.node('usage-tasks').children[0].children[2].handlers.click();
  const detail = page.context.lastAction;
  await waitFor(() => details.length >= 1);
  details[0].finish({summary: {tokens: 3, tasks: 1}, daily: [], roles: [
    {role: 'triage', provider: 'x', model: 'm', effort: 'high', tokens: 2},
    {role: 'acceptance', provider: 'x', model: 'm', effort: 'high', tokens: 1}],
    calls: [], call_total: 0, total: 0});
  await detail;
  const text = textOf(page.node('usage-detail-content'));
  assert.ok(text.includes('价值初筛'), 'triage must use the usage role name');
  assert.ok(text.includes('验收设计'), 'acceptance must use the usage role name');
});

for (const trigger of ['project', 'period', 'refresh', 'hide']) {
  test(`usage ${trigger} cancels pending search and discards late responses`, async () => {
    const page = usagePage();
    if (trigger === 'refresh') {
      const initial = page.show(); page.requests[0].finish('Initial'); await initial;
      page.requests.length = 0;
      page.node('usage-next').onclick();
    } else page.show();
    const old = page.context.lastAction;
    page.search('new query');
    if (trigger === 'project') {
      vm.runInContext('projectId="b"', page.context);
      page.node('project-select').handlers.change();
    } else if (trigger === 'period') {
      page.node('usage-period').value = '7'; page.node('usage-period').handlers.change();
    } else if (trigger === 'refresh') page.node('usage-refresh').onclick();
    else page.hide();
    const current = page.context.lastAction;
    assert.equal(page.active(350), 0);
    page.requests[0].finish('Stale'); await old;
    assert.equal(page.title(), trigger === 'refresh' ? 'Initial' : undefined);
    if (trigger === 'hide') {
      assert.equal(page.requests.length, 1);
      assert.equal(page.active(30000), 0);
      assert.equal(page.node('usage-refresh').disabled, false);
      vm.runInContext('view="usage"', page.context); page.node('view-usage').hidden = false;
      page.show();
    } else {
      assert.equal(page.node('usage-refresh').disabled, true, 'old finalization cannot enable the current request');
      assert.equal(page.active(30000), 0);
    }
    const latest = trigger === 'hide' ? page.context.lastAction : current;
    assert.equal(page.requests.length, 2);
    assert.equal(page.requests[1].params.get('q'), 'new query');
    assert.equal(page.requests[1].params.get('offset'), '0');
    assert.equal(page.requests[1].params.get('project'), trigger === 'project' ? 'b' : 'a');
    page.requests[1].finish('Current'); await latest;
    assert.equal(page.title(), 'Current');
    assert.equal(page.active(30000), 1);
  });
}

test('leaving usage clears auto refresh and pending detail without reopening the dialog', async () => {
  const page = usagePage(), initial = page.show();
  page.requests[0].finish('Initial'); await initial;
  page.node('usage-tasks').children[0].children[2].handlers.click();
  const detail = page.context.lastAction;
  assert.equal(page.requests[1].params.get('task'), 'Initial');
  page.hide();
  assert.equal(page.active(30000), 0);
  page.requests[1].finish('Old detail'); await detail;
  assert.notEqual(page.node('usage-detail').open, true);
});

test('a current unsupported usage response stops auto refresh', async () => {
  const page = usagePage(), pending = page.show();
  page.requests[0].finish('Unsupported', 404); await pending;
  assert.equal(page.node('usage-refresh').disabled, false);
  assert.equal(page.active(30000), 0);
  assert.match(page.node('usage-tasks').children[0].textContent, /尚不支持用量页面/);
});

test('the live run stage marks an in-progress review before its stage row exists', () => {
  const page = browser();
  assert.equal(vm.runInContext('runningStage({state:"evaluating",stage:"review"})', page.context), '正在评审改动');
  assert.equal(vm.runInContext('runningStage({state:"evaluating",last_stage:"review"})', page.context), '正在评审改动');
});

for (const restart of [false, true]) {
  for (const reply of ['awaiting_authorization', 'completed', 'unknown_session', 'temporary_failure', 'session_required']) {
    test(`stale auth poll ${reply} cannot replace ${restart ? 'a restarted' : 'a cancelled'} login`, async () => {
      const page = browser(), requests = [];
      const walk = node => [node, ...(node.children || []).flatMap(walk)];
      const visibleText = () => walk(page.node('mc-auth')).map(node => node.textContent || '').join(' ');
      const tick = () => new Promise(setImmediate);
      const old = {id: 'old-session', backend: 'codex', provider: null, state: 'awaiting_authorization', method: 'auto', user_code: 'OLD-TEST-CODE'};
      const replacement = {...old, id: 'replacement-session', state: 'starting', user_code: undefined};
      let oldReads = 0, releaseOld, refreshes = 0;
      page.context.fetch = async (url, options = {}) => {
        requests.push({url, body: options.body ? JSON.parse(options.body) : null});
        if (url.endsWith('/api/auth/status')) return response({sessions: [old], codex: {available: true, state: 'signed_out'}});
        if (url.includes('/api/auth/session?id=old-session')) {
          if (++oldReads === 1) return response(old);
          return new Promise(resolve => {
            releaseOld = () => resolve(
              reply === 'unknown_session' ? response({error_code: reply}, 404) :
              reply === 'temporary_failure' ? response({error: 'temporary'}, 503) :
              reply === 'session_required' ? response({}, 401) : response({...old, state: reply}));
          });
        }
        if (url.includes('/api/auth/session?id=replacement-session')) return response({...replacement, state: 'awaiting_authorization', user_code: 'NEW-TEST-CODE'});
        if (url.endsWith('/api/auth/cancel')) return response({...old, state: 'cancelled', user_code: undefined});
        if (url.endsWith('/api/auth/start')) return response(replacement);
        throw new Error('Unexpected request ' + url);
      };
      vm.runInContext(authSource, page.context);
      page.context.window.RSIAuth.show('openai', async () => { refreshes++; });
      await tick(); await tick();
      page.fireTimer(1500); await tick();
      assert.equal(typeof releaseOld, 'function', 'the old session poll must be pending');
      walk(page.node('mc-auth')).find(node => node.textContent === '取消登录').handlers.click();
      await page.context.lastAction;
      assert.match(visibleText(), /已取消登录/);
      if (restart) {
        walk(page.node('mc-auth')).find(node => node.tagName === 'FORM').handlers.submit({preventDefault() {}});
        await page.context.lastAction;
        assert.equal(requests.filter(request => request.url.endsWith('/api/auth/start')).length, 1);
      }
      releaseOld(); await tick(); await tick();
      assert.doesNotMatch(visibleText(), /OLD-TEST-CODE|控制台登录已失效|登录已中断|授权状态已保留/);
      assert.equal(refreshes, 0, 'discarded completion must not refresh the model catalog');
      if (restart) {
        assert.match(visibleText(), /正在准备官方登录/);
        page.fireTimer(1500); await tick(); await tick();
        assert.match(visibleText(), /NEW-TEST-CODE/);
        assert.equal(requests.filter(request => request.url.includes('session?id=replacement-session')).length, 1);
      } else {
        assert.match(visibleText(), /已取消登录/);
        assert.equal(page.timers.filter(timer => timer.active && timer.delay === 1500).length, 0);
      }
    });
  }
}

function desktopPage() {
  const page = browser();
  const desktop = {checks: 0, downloads: [], states: [], invoke: async (command, args) => {
    if (command === 'check_desktop_update') { desktop.checks++; return desktop.states[Math.min(desktop.checks - 1, desktop.states.length - 1)]; }
    if (command === 'download_desktop_update') { desktop.downloads.push(args || null); return; }
    throw new Error('unexpected desktop command ' + command);
  }};
  let poll = null, intervalId = 0;
  page.context.setInterval = (callback, delay) => { poll = callback; return ++intervalId; };
  page.context.clearInterval = id => { if (id === intervalId) poll = null; };
  page.context.uiConfirm = async () => true;
  page.context.window.RSIDesktop = desktop;
  for (const id of ['update-status', 'update-notes', 'apply-update', 'desktop-update', 'check-legacy-desktop-update'])
    Object.assign(page.node(id), {after(...children) { this.children.push(...children); }, remove() { this.removed = true; }});
  page.desktop = desktop;
  page.tick = async () => {
    assert.ok(poll, 'desktop update poller is active');
    const callback = poll;
    await callback();
    await new Promise(setImmediate);
  };
  return page;
}

test('global config repair can obtain CSRF before initial state loads', async () => {
  const page = browser();
  vm.runInContext('state=undefined', page.context);
  let csrfHeader = '', posted = false;
  page.context.fetch = async (url, options = {}) => {
    if (url === '/api/contract') return {ok:true, async json(){return {csrf:'bootstrap-csrf'};}};
    if (url === '/api/config/repair-global') {
      csrfHeader = options.headers['X-RSI-CSRF'];
      posted = true;
      return {ok:true, async json(){return {repaired:true};}};
    }
    throw Error('unexpected request ' + url);
  };
  await vm.runInContext("sendApi('config/repair-global',{confirmation:'reset-invalid-global-config'})", page.context);
  assert.equal(csrfHeader, 'bootstrap-csrf');
  assert.equal(posted, true);
});

test('reloading during a desktop download resumes polling until the completion toast', async () => {
  const page = desktopPage();
  page.desktop.states = [
    {version: '9.9.9', notes: 'n', downloading: true, percent: 30, opened: false, error: '', error_code: ''},
    {version: '9.9.9', notes: 'n', downloading: true, percent: 80, opened: false, error: '', error_code: ''},
    {version: '9.9.9', notes: 'n', downloading: false, percent: 100, opened: true, error: '', error_code: ''}
  ];
  await vm.runInContext('checkDesktopUpdate()', page.context);
  assert.ok(vm.runInContext('desktopUpdateTimer', page.context), 'a page reload must resume polling for the in-flight download');
  assert.equal(page.node('desktop-update').disabled, true);
  assert.match(String(page.node('desktop-update').children[0]), /正在下载新版本/);
  assert.match(String(page.node('desktop-update').children[0]), /30%/);
  await page.tick();
  assert.match(String(page.node('desktop-update').children[0]), /80%/);
  await page.tick();
  assert.equal(vm.runInContext('desktopUpdateTimer', page.context), null, 'polling stops once the download completed');
  assert.match(page.node('toast').textContent, /下载已完成/);
  assert.equal(page.node('desktop-update').disabled, true, 'the completed download cannot be started again');
  assert.match(String(page.node('desktop-update').children[0]), /安装镜像已打开/);
  await vm.runInContext('startDesktopUpdate()', page.context);
  assert.equal(page.desktop.downloads.length, 0, 'the completed state never re-downloads the image');
});

test('repeated update checks during a download keep one poller and the reported progress', async () => {
  const page = desktopPage();
  page.desktop.states = [{version: '9.9.9', notes: 'n', downloading: true, percent: 40, opened: false, error: '', error_code: ''}];
  await vm.runInContext('checkDesktopUpdate()', page.context);
  const first = vm.runInContext('desktopUpdateTimer', page.context);
  assert.ok(first, 'polling resumes for an in-flight download');
  await vm.runInContext('checkDesktopUpdate(true)', page.context);
  assert.equal(vm.runInContext('desktopUpdateTimer', page.context), first, 'a repeated check never starts a second poller');
  assert.equal(vm.runInContext('desktopUpdate.percent', page.context), 40, 'a repeated check keeps the reported progress');
  assert.equal(page.desktop.checks, 1, 'the disabled check neither calls the native command nor disturbs polling');
  assert.equal(page.node('check-legacy-desktop-update').disabled, true);
  assert.match(String(page.node('desktop-update').children[0]), /40%/);
});

test('an available desktop update starts polling only after its download begins', async () => {
  const page = desktopPage();
  page.desktop.states = [{version: '9.9.9', notes: 'n', downloading: false, percent: 0, opened: false, error: '', error_code: ''}];
  await vm.runInContext('checkDesktopUpdate()', page.context);
  assert.equal(vm.runInContext('desktopUpdateTimer', page.context), null, 'an available update does not poll');
  assert.equal(page.node('desktop-update').disabled, false);
  await vm.runInContext('startDesktopUpdate()', page.context);
  assert.equal(page.desktop.downloads.length, 1, 'the download is requested once');
  assert.ok(vm.runInContext('desktopUpdateTimer', page.context), 'polling starts once the download begins');
  assert.equal(page.node('desktop-update').disabled, true);
});

function desktopBootPage({lastChecked = Date.now() - 60000, failCheck = false} = {}) {
  const calls = [], ready = [];
  const page = browser(new Map(), context => {
    const listen = context.document.addEventListener.bind(context.document);
    context.document.addEventListener = (type, handler) => {
      if (type === 'DOMContentLoaded') ready.push(handler);
      else listen(type, handler);
    };
    context.window.RSIDesktop = {
      ready: new Promise(() => {}),
      invoke: async (command, args = {}) => {
        if (command !== 'native_update') { calls.push(command); throw Error('unexpected desktop command ' + command); }
        calls.push(args.action);
        if (args.action === 'check' && failCheck) throw Error('offline');
        return {state: 'latest', current_version: '1.2.3'};
      }
    };
  });
  page.context.fetch = async () => response(snapshot());
  page.context.localStorage.setItem('rsi-native-update-checked', String(lastChecked));
  Object.assign(page.node('legacy-desktop-update'), {after(...children) { this.children.push(...children); }});
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../adaptive_rsi/web/native-update.js'), 'utf8'), page.context);
  page.calls = calls;
  page.checkCalls = () => calls.filter(action => action === 'check').length;
  page.fireReady = async () => {
    for (const handler of ready) await handler();
    await new Promise(setImmediate);
  };
  return page;
}

test('opening the desktop console keeps the six-hour update-check window', async () => {
  const page = desktopBootPage();
  const recorded = page.context.localStorage.getItem('rsi-native-update-checked');
  await page.fireReady();
  assert.equal(page.checkCalls(), 0, 'a reload one minute after the last check must not reach the feed');
  assert.equal(page.calls.includes('check_desktop_update'), false, 'boot must not use the unthrottled legacy command');
  assert.ok(page.calls.includes('status'), 'the local native status is still refreshed');
  assert.equal(page.context.localStorage.getItem('rsi-native-update-checked'), recorded, 'a skipped check cannot restart the six-hour window');
});

test('opening the desktop console checks the feed once the window expired', async () => {
  const page = desktopBootPage({lastChecked: Date.now() - 7 * 3600000});
  await page.fireReady();
  assert.equal(page.checkCalls(), 1, 'the boot check runs once after seven hours');
  assert.ok(Number(page.context.localStorage.getItem('rsi-native-update-checked')) > Date.now() - 60000, 'the completed check records its time');
});

test('opening the desktop console respects an active check backoff', async () => {
  const page = desktopBootPage({lastChecked: 0, failCheck: true});
  await page.fireReady();
  assert.equal(page.checkCalls(), 1);
  await page.context.window.RSINativeUpdate.tick();
  assert.equal(page.checkCalls(), 1, 'the retry waits for the existing backoff');
});

test('desktop client and backend service keep separate check actions, results and busy states', async () => {
  const page = desktopBootPage();
  const requests=[];
  let reply;
  page.context.fetch=(url, options)=>{
    if(url==='/api/sys-metrics')return Promise.resolve(response({}));
    requests.push([url,options.method]);
    return new Promise(resolve=>{reply=resolve;});
  };
  await page.fireReady();
  assert.equal(page.checkCalls(),0);
  const panel=page.node('legacy-desktop-update').children[0];
  const clientCheck=panel.children.find(node=>node.textContent==='检查桌面客户端更新');
  const clientStatus=panel.children.find(node=>node.attributes.role==='status');
  const serviceCheck=page.node('check-update');
  vm.runInContext('state.update={state:"unchecked",channel:"managed"};renderUpdate()',page.context);
  const serviceAction=serviceCheck.handlers.click();
  await new Promise(setImmediate);
  assert.equal(serviceCheck.disabled,true);
  assert.equal(clientCheck.disabled,false);
  assert.match(page.node('update-status').textContent,/正在检查更新/);
  await clientCheck.onclick();
  assert.equal(page.checkCalls(),1,'the explicit client check bypasses the six-hour window');
  assert.match(clientStatus.textContent,/已是最新稳定版/);
  assert.equal(serviceCheck.disabled,true);
  reply(response({started:true,update:{state:'available',version:'9.0.0',channel:'managed'}}));
  await serviceAction;
  assert.match(page.node('update-status').textContent,/9\.0\.0/);
  assert.doesNotMatch(clientStatus.textContent,/9\.0\.0/);
  assert.deepEqual(requests,[['/api/updates/check','POST']]);
  assert.deepEqual(page.calls.filter(action=>['check','download','install'].includes(action)),['check']);
  vm.runInContext('state.update={state:"unchecked",channel:"desktop",desktop_managed:true};renderUpdate()',page.context);
  assert.match(page.node('update-status').textContent,/随桌面客户端更新/);
  assert.equal(serviceCheck.disabled,true);
  assert.equal(page.node('apply-update').disabled,true);
  assert.equal(clientCheck.disabled,false);
  await serviceCheck.handlers.click();
  assert.equal(requests.length,1);
  vm.runInContext('state.update={state:"available",version:"9.0.0",channel:"managed"};renderUpdate()',page.context);
  assert.equal(serviceCheck.disabled,false);
  page.context.window.RSIDesktop.isLocalDisconnected=()=>true;
  vm.runInContext('renderUpdate()',page.context);
  assert.equal(serviceCheck.disabled,true);
  assert.equal(page.node('apply-update').disabled,true);
  assert.equal(clientCheck.disabled,false);
});

test('operations confirmation names the action and restores focus after dismissal', async () => {
  const page=browser();
  const opener=page.node('apply-update');
  page.document.activeElement=opener;
  opener.focus=()=>{page.document.activeElement=opener;};
  page.document.body=page.node('body');
  const create=page.document.createElement;
  page.document.createElement=tag=>{
    const node=create(tag);node.focus=()=>{page.document.activeElement=node;};return node;
  };
  const result=page.context.uiConfirm('确认后台服务更新？');
  const dialog=page.document.body.children.at(-1),cancel=dialog.children.at(-1).children[0];
  assert.equal(dialog.attributes['aria-label'],'确认后台服务更新？');
  assert.equal(page.document.activeElement,cancel);
  dialog.close();
  assert.equal(await result,false);
  assert.equal(page.document.activeElement,opener);
  assert.equal(dialog.isConnected,false);
});

test('global configuration repair keeps failure inside its named dialog and restores focus on close',async()=>{
  const page=browser(),opener=page.node('settings-save');
  page.document.activeElement=opener;
  opener.focus=()=>{page.document.activeElement=opener;};
  page.document.body=page.node('body');
  const create=page.document.createElement;
  page.document.createElement=tag=>{
    const node=create(tag);node.focus=()=>{page.document.activeElement=node;};return node;
  };
  page.context.api=async route=>{
    assert.equal(route,'config/repair-global');
    throw Error('fixture repair failure');
  };
  page.context.offerGlobalConfigRepair({});
  const dialog=page.document.body.children.at(-1),[title,,alert,actions]=dialog.children;
  const [cancel,repair]=actions.children;
  assert.equal(dialog.attributes['aria-labelledby'],title.id);
  assert.equal(page.document.activeElement,cancel);
  await repair.onclick();
  assert.equal(dialog.open,true);
  assert.equal(alert.attributes.role,'alert');assert.equal(alert.textContent,'fixture repair failure');
  assert.equal(repair.disabled,false);
  cancel.onclick();assert.equal(page.document.activeElement,opener);
});

test('multiple predecessors survive language rebuild and save as one dependency set', async () => {
  const page = experiencePage(), task = fixtureTask('child', 'queued'), posts = [];
  page.context.fetch = async (url, options) => {
    if (options?.method === 'POST') {posts.push(JSON.parse(options.body));return response({saved:true});}
    if (url.includes('/task-runs?')) return response([]);
    if (url.includes('/state?')) return response({tasks:[fixtureTask('first'),fixtureTask('second')]});
    if (url.includes('id=first&')) return response(fixtureTask('first'));
    if (url.includes('id=second&')) return response(fixtureTask('second'));
    return response({...task,dependencies:[],urgency:0});
  };
  await openExperienceTask(page,task);
  let form=queueForm(page), select=form.children[0].children[0];
  for(const option of select.children)option.selected=['first','second'].includes(option.value);
  await changeDetailLanguage(page);
  await new Promise(setImmediate);
  form=queueForm(page);select=form.children[0].children[0];
  assert.deepEqual(select.selectedOptions.map(option=>option.value).sort(),['first','second']);
  form.onsubmit({preventDefault(){}});await page.context.lastAction;
  assert.deepEqual(posts,[{task:'child',dependencies:['first','second'],urgency:0}]);
});

test('returning to the page refreshes once via visibilitychange; focus no longer issues a state fetch', async () => {
  const page = browser(), states = [];
  assert.equal(page.windowListeners.has('focus'), false, 'window focus must not register a state refresh');
  page.document.visibilityState = 'visible';
  page.context.fetch = async url => {
    if (url.includes('/state?')) { states.push(url); return response({tasks: [], runs: []}); }
    throw Error('unexpected request ' + url);
  };
  page.listeners.get('visibilitychange')();
  await page.context.lastAction;
  assert.equal(states.length, 1, 'becoming visible issues exactly one state refresh');
  assert.equal(page.timers.filter(timer => timer.active && timer.delay === 15000).length, 1, 'the next idle poll is rescheduled');
  page.listeners.get('visibilitychange')();
  await page.context.lastAction;
  assert.equal(states.length, 2, 'a second return refreshes once more');
  page.document.visibilityState = 'hidden';
  page.listeners.get('visibilitychange')();
  assert.equal(states.length, 2, 'hiding the page does not refresh');
  assert.equal(page.timers.filter(timer => timer.active && timer.delay === 60000).length, 1, 'hidden polling keeps the slow cadence');
});

test('hidden pages prefix the title with the attention count and keep the project context', () => {
  const page = browser();
  Object.assign(page.context.initialState, {
    projects: [{id: 'a', name: 'Alpha', path: '/work/alpha', paused: true}],
    selected_project: 'a', tasks: [], runs: [], task_counts: [{state: 'awaiting_approval', count: 2}],
    schedules: [], events: [], usage: [],
  });
  page.node('config-scope').value = 'project';
  page.document.visibilityState = 'hidden';
  vm.runInContext('state=initialState;projectId="a";view="overview";language="zh-CN";renderNavigation()', page.context);
  assert.equal(page.document.title, '● 2 · 需要处理的任务 · Alpha · /work/alpha · Adaptive RSI · 控制台');
  assert.equal(page.context.window.RSIExperience, undefined, 'the title hint works without the optional notification module or permission');
  vm.runInContext('state.task_counts=[];renderNavigation()', page.context);
  assert.equal(page.document.title, 'Alpha · /work/alpha · Adaptive RSI · 控制台', 'zero attention restores the plain title');
});

test('visibility changes update the title without extra requests and translate its fragment', async () => {
  const page = browser(), requests = [];
  Object.assign(page.context.initialState, {
    projects: [{id: 'a', name: 'Alpha', paused: true}],
    selected_project: 'a', tasks: [], runs: [], task_counts: [{state: 'awaiting_approval', count: 3}],
    schedules: [], events: [], usage: [],
  });
  page.node('config-scope').value = 'project';
  page.context.fetch = async url => { requests.push(url); return response({tasks: [], runs: []}); };
  page.document.visibilityState = 'visible';
  vm.runInContext('state=initialState;projectId="a";view="overview";language="zh-CN";renderNavigation()', page.context);
  assert.equal(page.document.title, 'Alpha · Adaptive RSI · 控制台');
  page.document.visibilityState = 'hidden';
  page.listeners.get('visibilitychange')();
  assert.equal(requests.length, 0, 'hiding the page updates the title without a request');
  assert.match(page.document.title, /^● 3/);
  page.context.t = value => ({'需要处理的任务': 'Tasks needing attention', 'Adaptive RSI · 控制台': 'Adaptive RSI · Console'}[value] ?? value);
  page.context.language = 'en';
  vm.runInContext('renderNavigation()', page.context);
  assert.equal(page.document.title, '● 3 · Tasks needing attention · Alpha · Adaptive RSI · Console', 'the fragment translates while the project name and suffix stay intact');
  page.document.visibilityState = 'visible';
  page.listeners.get('visibilitychange')();
  assert.equal(requests.length, 1, 'becoming visible keeps the existing single refresh');
  await page.context.lastAction;
  assert.equal(page.document.title, 'Alpha · Adaptive RSI · Console');
});

test('an expired session stops polling and keeps a reload path with the last successful data time', async () => {
  const page = browser();
  let calls = 0;
  page.context.fetch = async url => {
    if (!url.split('?')[0].endsWith('/state')) return response({});
    calls++;
    return calls === 1 ? response({...snapshot(), selected_project: 'a', sections: ['core']}) : response({}, 401);
  };
  await page.context.refresh();
  assert.equal(calls, 1);
  assert.equal(page.timers.filter(timer => timer.active && timer.delay === 15000).length, 1, 'a successful refresh schedules the next poll');
  page.fireTimer(15000);
  await waitFor(() => vm.runInContext('sessionExpired', page.context));
  assert.equal(calls, 2, 'the poll refreshes once more and receives the 401');
  const last = vm.runInContext('lastRefreshAt', page.context);
  assert.ok(last > 0, 'the last successful refresh time is kept');
  const date = new Date(last);
  const time = String(date.getHours()).padStart(2, '0') + ':' + String(date.getMinutes()).padStart(2, '0');
  assert.equal(page.node('connection').textContent, '登录已失效 · 当前显示 ' + time + ' 的数据');
  assert.equal(page.node('reload-ui').hidden, false, 'the reload entry becomes visible again');
  assert.equal(page.node('reload-ui').textContent, '登录已失效，重新打开控制台');
  assert.deepEqual(page.timers.filter(timer => timer.active).map(timer => timer.delay), [], 'the expired session schedules no further poll');
  // 推进 60 秒：没有可触发的轮询；之后的手动刷新也不再发请求。
  for (const timer of page.timers.filter(timer => timer.active)) { timer.active = false; timer.callback(); }
  await new Promise(setImmediate);
  await page.context.refresh();
  assert.equal(calls, 2, 'no request starts while the session is expired');
  assert.equal(page.node('connection').textContent, '登录已失效 · 当前显示 ' + time + ' 的数据', 'the expired copy stays in place');
});

test('a non-session connection failure keeps retrying on the normal 15 second interval', async () => {
  const page = browser();
  let calls = 0;
  page.context.fetch = async () => { calls++; throw new TypeError('connection lost'); };
  await assert.rejects(page.context.refresh(), /无法连接本地服务/);
  assert.equal(vm.runInContext('sessionExpired', page.context), false);
  assert.equal(page.timers.filter(timer => timer.active && timer.delay === 15000).length, 1, 'a failed refresh still schedules the retry');
  page.fireTimer(15000);
  await waitFor(() => page.node('connection').textContent === '连接中断');
  assert.equal(calls, 2);
  assert.equal(page.timers.filter(timer => timer.active && timer.delay === 15000).length, 1, 'the retry loop continues');
  assert.equal(vm.runInContext('sessionExpired', page.context), false);
});

test('cancelling during an update wait stops polling and never resubmits', async () => {
  const page=browser(),calls=[],controller=new AbortController();
  page.context.fetch=async url=>{calls.push(url);return rejected();};
  const pending=page.context.api('retry',{task:'example'},{signal:controller.signal});
  await waitFor(()=>page.timers.some(timer=>timer.active&&timer.delay===1000));
  const result=assert.rejects(pending,{name:'AbortError'});
  controller.abort();await result;
  assert.deepEqual(calls,['/api/retry']);
  assert.equal(page.timers.some(timer=>timer.active&&timer.delay===1000),false);
});

test('a forced refresh discards an identical already running forced refresh', async () => {
  const page=browser(),requests=[];
  page.context.fetch=(url,{signal})=>new Promise(resolve=>{requests.push({url,signal,resolve});});
  const older=page.context.refresh({force:true});
  await waitFor(()=>requests.length===1);
  const newer=page.context.refresh({force:true});
  assert.equal(requests[0].signal.aborted,true);
  requests[0].resolve(response({...snapshot('old'),selected_project:'a',tasks:[],runs:[]}));
  await older;await waitFor(()=>requests.length===2);
  assert.equal(requests[0].url,requests[1].url);
  requests[1].resolve(response({...snapshot('fresh'),selected_project:'a',tasks:[],runs:[]}));
  await newer;
  assert.equal(vm.runInContext('state.version',page.context),'fresh');
});

test('advanced settings reject reserved object keys before saving', async () => {
  const page=settingsSavePage();page.context.safe=page.context.originalSafe;
  const settings=page.node('advanced-json');
  settings.value=JSON.stringify({schedule:{['__proto__']:{reserved:true}}});
  await page.submit('settings-form');
  assert.equal(page.posts.length,0);
  assert.match(page.node('toast').textContent,/设置格式或字段无效/);
});

test('invalid range marks the previous usage report stale and makes no new request', async () => {
  const page=usagePage(),initial=page.show();
  page.requests[0].finish('Last good report');await initial;
  page.node('usage-period').value='custom';
  page.node('usage-start').value='2026-11-24';
  page.node('usage-end').value='2026-11-20';
  await page.show();
  assert.equal(page.requests.length,1);
  assert.equal(page.title(),'Last good report');
  const notice=page.node('usage-totals').staleNotice;
  assert.equal(notice.hidden,false);
  assert.match(notice.children[0].textContent,/请选择有效的日期范围.*最后成功更新.*本次筛选尚未加载/);
});

test('runtime restoration preserves an explicit task route and its settings scope', () => {
  const page=browser();
  const hash='#view=overview&project=b&task=record&scope=global';
  Object.assign(page.context,{location:{href:'https://fixture.test/'+hash,pathname:'/',search:'',hash},history:{replaceState(){assert.fail('unexpected route rewrite');}}});
  page.context.window.__RSI_MACHINE_KEY__='https://remote.example.test';
  page.context.localStorage.setItem('rsi-project:https://remote.example.test','a');
  page.context.localStorage.setItem('rsi-navigation:https://remote.example.test',JSON.stringify({view:'models',filter:'history'}));
  page.context.restoreRuntimeNavigation();
  assert.equal(page.context.location.hash,hash);
  assert.equal(vm.runInContext('projectId',page.context),'b');
  assert.equal(vm.runInContext('view',page.context),'overview');
  assert.equal(page.node('config-scope').value,'global');
});

test('runtime restoration keeps the model settings scope selected on each connection', async () => {
  const localScope='http://127.0.0.1:18450',remoteScope='https://remote.example.test';
  const local=browser(),remote=browser();
  const storage=local.context.localStorage;
  function desktopPage(page,runtime,hash='') {
    Object.assign(page.context,{
      localStorage:storage,
      location:{href:'https://fixture.test/'+hash,pathname:'/',search:'',hash},
      history:{replaceState(){},pushState(){}},
    });
    page.context.window.__RSI_MACHINE_KEY__=runtime;
    return page;
  }
  for(const [page,runtime,scope] of [[local,localScope,'global'],[remote,remoteScope,'project']]) {
    desktopPage(page,runtime);
    page.context.localWrite('rsi-project','a');
    vm.runInContext('view="models";state.tasks=[]',page.context);
    page.context.changeSettingsScope(scope);
  }
  for(const [runtime,scope] of [[localScope,'global'],[remoteScope,'project']]) {
    const page=desktopPage(browser(),runtime);
    page.node('config-scope').value='project';
    vm.runInContext('state=undefined;scopeInitialized=false',page.context);
    page.context.fetch=async()=>response({...snapshot(),tasks:[],runs:[],selected_project:'a'});
    page.context.restoreRuntimeNavigation();
    await page.context.refresh();
    assert.equal(vm.runInContext('view',page.context),'models');
    assert.equal(vm.runInContext('projectId',page.context),'a');
    assert.equal(page.node('config-scope').value,scope,'the first state load must retain the restored scope');
  }
  const deepLink=desktopPage(browser(),localScope,'#view=models&project=b&scope=project');
  deepLink.context.restoreRuntimeNavigation();
  assert.equal(deepLink.node('config-scope').value,'project');
  assert.equal(vm.runInContext('projectId',deepLink.context),'b');
});

test('log navigation finds an offset zero anchor before moving to the next anchor', async () => {
  const page=browser();
  const lines='[planning]\n'+'x'.repeat(500)+'\n[review]';
  const log=page.context.lazyEvidence('日志',()=>lines);log.open=true;log.handlers.toggle();
  const controls=log.children[1],jump=controls.children.find(node=>node.textContent==='下一个时间或阶段');
  jump.handlers.click();await page.context.lastAction;
  assert.equal(log.children[2].textContent,lines);
  jump.handlers.click();await page.context.lastAction;
  assert.notEqual(log.children[2].textContent,lines);
  assert.ok(log.children[2].textContent.endsWith('[review]'));
});

test('clearing provider search restores the selection and does not restore a hidden key', async () => {
  const page=browser(),saved=[];
  page.context.fetch=async(url,options)=>{
    if(url.endsWith('/auth/status'))return response({sessions:[],opencode:{available:true,authenticated_providers:[]}});
    if(url.includes('/auth/providers?'))return response({providers:[{id:'chosen',name:'Chosen provider',methods:[{type:'api',index:0,label:'API Key'}]}]});
    if(url.endsWith('/auth/key'))saved.push(JSON.parse(options.body));
    return response({});
  };
  vm.runInContext(authSource,page.context);
  page.context.window.RSIAuth.show('opencode',async()=>{});
  const nodes=()=>descendants(page.node('mc-auth'));
  const picker=()=>nodes().find(node=>node.id==='mc-auth-provider');
  await waitFor(()=>picker()?.children.length===2);
  picker().value='chosen';picker().handlers.change();
  const form=nodes().find(node=>node.tagName==='FORM');
  nodes().find(node=>node.dataset.authField==='key:chosen').value='fixture-key';
  const search=()=>nodes().find(node=>node.id==='mc-auth-provider-search');
  search().value='unrelated';search().handlers.input({});
  assert.equal(picker().value,'');
  assert.equal(nodes().some(node=>node.tagName==='FORM'),false);
  form.handlers.submit({preventDefault(){}});
  assert.deepEqual(saved,[]);
  search().value='';search().handlers.input({});
  assert.equal(picker().value,'chosen');
  assert.equal(nodes().find(node=>node.dataset.authField==='key:chosen').value,'');
});

test('an earlier provider save cannot close an editor opened while it was pending', async () => {
  const page=modelScopePage();await page.show('a');
  page.node('mc-provider-form').reset=()=>{page.node('mc-provider-preset').value='custom';};
  page.node('mc-input-auth').querySelector=()=>page.node('keychain-option');
  const api=page.context.api;let release;
  page.context.api=async(path,body)=>path==='model-center/provider'?new Promise(resolve=>{release=resolve;}):api(path,body);
  const dialog=page.node('mc-provider-dialog');
  page.node('mc-add-provider').handlers.click();
  page.node('mc-input-name').value='First';
  const pending=page.submit('mc-provider-form');
  await waitFor(()=>release);
  dialog.close();page.node('mc-add-provider').handlers.click();
  page.node('mc-input-name').value='Second';
  release({id:'ollama'});await pending;
  assert.equal(dialog.open,true);
  assert.equal(page.node('mc-input-name').value,'Second');
  assert.equal(page.node('mc-provider-submit').disabled,false);
});

test('closing usage details discards an in-flight page', async () => {
  const page=usagePage(),initial=page.show();
  page.requests[0].finish('Report');await initial;
  page.node('usage-tasks').children[0].children[2].handlers.click();
  const detail=page.context.lastAction;
  page.requests[1].finish('First page',200,60);await detail;
  const dialog=page.node('usage-detail'),content=page.node('usage-detail-content');
  descendants(content).find(node=>node.textContent==='下一页').handlers.click();
  const pending=page.context.lastAction;
  assert.equal(page.requests[2].params.get('offset'),'25');
  dialog.close();page.requests[2].finish('Late page',200,60);await pending;
  assert.equal(dialog.open,false);
  assert.equal(descendants(content).some(node=>node.textContent==='上一页'),false);
});

test('authorization polling backs off, pauses, and can resume the same session', async () => {
  const page=browser();let now=5000,calls=0,available=false;
  page.context.Date=class extends Date {static now(){return now;}};
  page.document.visibilityState='visible';
  page.context.fetch=async url=>{
    if(url.endsWith('/auth/status'))return response({sessions:[{backend:'codex',id:'same-auth',state:'awaiting_authorization'}],codex:{available:true,state:'signed_out'}});
    if(url.endsWith('/auth/session?id=same-auth')){
      calls++;
      return available||calls===1?response({id:'same-auth',backend:'codex',state:'awaiting_authorization'}):response({},503);
    }
    return response({});
  };
  vm.runInContext(authSource,page.context);
  page.context.window.RSIAuth.show('openai',async()=>{});
  for(const delay of [1500,3000,6000,12000,24000,48000]){
    await waitFor(()=>page.timers.some(timer=>timer.active&&timer.delay===delay));
    now+=delay;page.fireTimer(delay);await new Promise(setImmediate);
  }
  assert.equal(calls,7);
  assert.equal(page.timers.some(timer=>timer.active&&[1500,3000,6000,12000,24000,48000,60000].includes(timer.delay)),false);
  const retry=descendants(page.node('mc-auth')).find(node=>node.textContent==='重试');
  assert.ok(retry);
  available=true;retry.handlers.click();await page.context.lastAction;
  assert.equal(calls,8);
  assert.ok(page.timers.some(timer=>timer.active&&timer.delay===1500));
});

test('acceptance compares checks by name and displays missing, unknown, and failed results distinctly', () => {
  const page=experiencePage(),outcome=page.document.createElement('div');
  page.context.window.RSIExperience.enhanceOutcome(outcome,{ended:1,result:{evaluation:{checks:{
    acceptance_baseline:[{name:'A',passed:true},{name:'B',passed:null},{name:'C',passed:true}],
    acceptance_candidate:[{name:'B',passed:false},{name:'A',passed:true},{name:'D',passed:true}],
  }}}});
  const table=outcome.children.find(node=>node.tagName==='TABLE');
  assert.deepEqual(table.children.slice(1).map(row=>row.children.map(cell=>cell.textContent)),[
    ['A','通过','通过'],['B','未知','未通过'],['C','通过','未知'],['D','未知','通过'],
  ]);
  assert.equal(page.context.evaluationDecision({checks:{},decision:'pass'}),'insufficient_evidence');
});

test('permission recovery delivers an unseen browser notification once', async () => {
  const page=experiencePage(),notified=[];
  let now=30000;
  page.context.Date=class extends Date {static now(){return now;}};
  page.context.location.hash='';
  const notification=class {static permission='denied';constructor(title){notified.push(title);}};
  page.context.Notification=page.context.window.Notification=notification;
  page.context.localStorage.setItem('rsi-notifications:http://fixture.test','true');
  const seenKey='rsi-notifications:http://fixture.test:seen:fixture';
  page.context.api=async()=>({instance:'fixture',pagination:{total:1},projects:[{id:'a',name:'A'}],
    notifications:[{id:'example',project:'a',state:'failed',run:'run'}]});
  async function poll(){page.context.window.RSIExperience.refreshed();await page.context.lastAction;now+=16000;}
  await poll();
  assert.deepEqual(notified,[]);
  assert.deepEqual(JSON.parse(page.context.localStorage.getItem(seenKey)),{});
  notification.permission='granted';
  await poll();await poll();
  assert.deepEqual(notified,['Adaptive RSI · A']);
});
