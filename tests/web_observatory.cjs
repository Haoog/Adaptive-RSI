'use strict';

const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const web = file => readFileSync(join(__dirname, '../adaptive_rsi/web', file), 'utf8');
const tick = () => new Promise(setImmediate);
const sha = 'c'.repeat(40), digest = 'd'.repeat(64);
const response = (data, status=200) => ({ok:status === 200, status, json:async () => structuredClone(data)});

function evidence() {
  const maintenance = {
    attribution:{direct_merge:2, modified_merge:1, human_takeover:2, rejected:3, reverted:1, unknown:5},
    first_pass:2, rework:3, confirmed_adoptions:3, usd_per_confirmed_adoption:null,
    known_cost_usd:2, cost_reason:'incomplete_call_costs', prevented_regressions:1,
    funnel:{discovered:20,deduplicated:3,rediscovered:1,unique_tasks:16,deferred:2,filtered:4,
      executed:10,confirmed_adoptions:3,false_positive:1,unnecessary:2}
  };
  const track = {run:{id:'run-12345678',title:'<b>patch</b>',task:'t1',ended:null}, current_stage:'verification',
    phases:[{phase:'planning',started:10,ended:15}], baseline_failed:3, candidate_passed:4,
    checks:{baseline:{failed:3}, acceptance_baseline:{failed:1}},
    verification:[{branch:'frozen_regression',checks:{passed:4,failed:0,total:4}},
      {branch:'independent_acceptance',checks:{passed:1,failed:2,total:3}},{branch:'candidate_checks',checks:null}]};
  const inspector = {fresh_holdout:9,policies:[{id:'stable',kind:'strategy',compatible:false}],
    shadow:{task:'t1',cohort:'c1',verdict:{outcome:'win'},assessment:{decision:'insufficient_evidence',
      pending:3,ties:1,e_process:{e_value:1.125,threshold:20,wins:2,losses:1,samples:3}}}};
  const priorities = ['awaiting_approval','policy_ready','human_takeover','blocked','needs_reverify','pending_learning']
    .map((kind,i) => ({kind,title:kind,id:['t1','policy','pr','t2','k','d'][i],...(i === 2 ? {task:'t1'} : {})}));
  const nodes = [
    {id:'draft:d',kind:'learning_candidate',state:'recorded',commit_sha:sha,rule:'draft'},
    {id:'commit:'+sha,kind:'commit',state:'recorded',commit_sha:sha},
    {id:'knowledge:k',kind:'knowledge',state:'confirmed',task_id:'t1',commit_sha:sha,title:'rule',content:'actual content'},
    {id:'event:1',kind:'confirmed',state:'confirmed',evidence:{confirmed_by:'human:console'}},
    {id:'guard:g',kind:'guardrail',knowledge_id:'k',state:'used',name:'access'},
    {id:'event:2',kind:'prevented_regression',state:'proven',evidence:{asset:'g',reviewer:'reviewer'}}
  ];
  const edges = [[1,0],[0,2],[2,3],[2,4],[4,5]].map(([a,b]) =>
    ({source:nodes[a].id,target:nodes[b].id,kind:nodes[b].kind}));
  const layers = {git_activity:{available:true,count:7},confirmed_defects:{available:true,count:2},
    knowledge:{available:true,count:1},guardrails:{available:false,reason:'no_path_evidence',count:0}};
  const counts = {git_activity:7,confirmed_defects:2,knowledge:1,guardrails:51};
  const modules = ['src','tests'].map(module => ({module,layers:counts,files:[{path:module+'/index.js',layers:counts}]}));
  const draft = {id:'d',rule:'Read rule',reason:'Read reason',validation_gap:'Read gap',branch:'main',status:'pending',commit_sha:sha,paths:['src/index.js']};
  const guard = {id:'g',knowledge_id:'k',name:'access',tier:'advise',status:'active',false_positives:0,
    replay:{detected:7,mistakes:7,correct:3,exceptions:2,false_positives:0,digest}};
  return {
    summary:{track,priorities,inspector,status:{paused:false},maintenance,learning:{new:2,used:1,compiled:1},
      trend:[{start:111,end:222,maintenance:{confirmed_adoptions:1}},{start:222,end:333,maintenance}],
      cross_model_assets:{knowledge:7,guardrails:2}},
    learning:{learning_candidates:[draft],project_knowledge:[{id:'k',status:'confirmed',title:'rule',content:'actual content'}],
      guardrail_assets:[guard]},
    lineage:{nodes,edges,summary:{recorded:1,confirmed:1,used:1,proven:0}},
    'repo-map':{layers,modules,repository_sha:sha}
  };
}

// Small event-driven DOM for the same dependency-free Node job as web_requests.cjs.
// Use the production request, navigation, translation, dialog and presentation code.
function page({fixtures=evidence(), route='overview', project='a', intercept}={}) {
  const ids = new Map(), calls = [], listeners = {}, stack = [];
  let focused;
  class Element {
    constructor(tag) {
      this.tagName = tag;
      this.children = [];
      this.dataset = {};
      this.className = '';
      this.attributes = {};
      this.handlers = {};
      this.copy = '';
      this.value = '';
      this.classList = {
        add:key => { this.className += ' ' + key; },
        remove:(...keys) => { this.className = this.className.split(' ').filter(k => !keys.includes(k)).join(' '); },
        toggle:() => {}
      };
    }
    set id(value) { this.key = value; ids.set(value,this); }
    get id() { return this.key; }
    get options() { return this.children; }
    get textContent() { return this.copy + this.children.map(item => item.textContent).join(' '); }
    set textContent(text) { this.copy = String(text); this.children = []; }
    get isConnected() { return this === body || !!this.parentElement?.isConnected; }
    setAttribute(name,value) { this.attributes[name] = String(value); if (name === 'class') this.className = value; }
    getAttribute(name) { return this.attributes[name]; }
    addEventListener(name,fn) { this.handlers[name] = fn; }
    append(...items) { for (const item of items) { item.parentElement = this; this.children.push(item); } }
    prepend(...items) { this.append(...items); this.children.unshift(...this.children.splice(-items.length)); }
    replaceChildren(...items) {
      for (const child of this.children) child.parentElement = null;
      this.textContent = '';
      this.append(...items);
    }
    remove() {
      this.parentElement.children = this.parentElement.children.filter(item => item !== this);
      this.parentElement = null;
    }
    querySelectorAll(selector) {
      return this.children.flatMap(item => [item,...item.querySelectorAll('*')]).filter(item =>
        selector.split(',').some(s => s === '*' || s === item.tagName || s.startsWith('.') && item.className.split(' ').includes(s.slice(1))));
    }
    querySelector(selector) { return this.querySelectorAll(selector)[0]; }
    focus() { focused = this; }
    scrollIntoView() {}
    showModal() { this.open = true; }
    close() { this.open = false; this.fire('close'); }
    fire(type) { return this.handlers[type]?.({target:this,preventDefault(){}}); }
    async click() {
      assert.ok(this.isConnected && !this.disabled,'actionable element');
      this.focus();
      await this.fire('click');
      await tick();
    }
  }
  const body = new Element('body');
  const node = id => {
    if (!ids.has(id)) {
      const element = new Element('div');
      element.id = id;
      body.append(element);
    }
    return ids.get(id);
  };
  const document = {
    body, documentElement:{dataset:{},style:{}}, visibilityState:'visible',
    createElement:tag => new Element(tag), createElementNS:(ns,tag) => Object.assign(new Element(tag),{ns}),
    getElementById:node, addEventListener:(type,fn) => { listeners[type]=fn; },
    createTreeWalker:() => ({nextNode:()=>false}), get activeElement(){return focused;},
    querySelector:selector => selector === '#language-select' ? node('language-select') : null,
    querySelectorAll:selector => body.querySelectorAll(selector)
  };
  const location = {href:'http://localhost/',pathname:'/',search:'',hash:'#view='+route+'&project='+project};
  const history = {pushState(_state,_title,url){stack.push(url);location.hash=url.slice(url.indexOf('#'));},replaceState(){}};
  const window = {scrollTo(){},addEventListener:(type,fn)=>{listeners[type]=fn;}};
  const context = vm.createContext({
    window,location,history,document,structuredClone,URLSearchParams,AbortController,DOMException,
    NodeFilter:{SHOW_TEXT:4},localStorage:{getItem(){},setItem(){}},sessionStorage:{getItem(){}},
    setTimeout(){},clearTimeout(){},setInterval(){throw Error('unexpected interval');},clearInterval(){},
    fetch:()=>new Promise(()=>{})
  });
  const run = source => vm.runInContext(source,context);
  for (const file of ['i18n.js','app.js','visualizations.js','observatory.js']) run(web(file));
  run(`state={projects:[{id:'a',name:'A'},{id:'b',name:'B'}],csrf:'token'};
    projectId=${JSON.stringify(project)}; render=()=>window.RSIObservatory.sync();
    refresh=async()=>{}; safe=fn=>fn(); showTask=async task=>window.opened=task;
    stashSettings=stashGoalDraft=restoreGoalDraft=()=>{};`);
  context.fetch = async (url,options) => {
    const path = new URL(url,'http://localhost');
    const resource = path.pathname.replace('/api/observatory/','');
    const request = {url,resource,project:path.searchParams.get('project'),options,body:options.body && JSON.parse(options.body)};
    calls.push(request);
    const custom = await intercept?.(request,fixtures);
    if (custom) return custom;
    if (resource === '/api/task') return response({id:path.searchParams.get('id'),project:request.project});
    if (request.body) {
      const {id,tier,decision} = request.body;
      return response({id,tier,status:decision === 'confirm'?'confirmed':decision?'ignored':'revoked'});
    }
    assert.ok(resource in fixtures,resource);
    return response({project:request.project,...fixtures[resource]});
  };
  const button = (title,root=body) => {
    const btn = root.querySelectorAll('button').find(item => item.textContent === title);
    assert.ok(btn,'missing button '+title);
    return btn;
  };
  window.RSIObservatory.sync();
  return {node,run,window,calls,fixtures,body,button,document,stack,listeners,location,
    obs:window.RSIObservatory,dialog:()=>body.querySelector('dialog'),
    switchTo:(project,view=route)=>run(`projectId=${JSON.stringify(project)};view=${JSON.stringify(view)};render()`)};
}
const post = (p,i=0) => {
  const request = p.calls.filter(call => call.body)[i];
  assert.equal(request.options.method,'POST');
  assert.equal(request.options.headers['X-RSI-CSRF'],'token');
  assert.equal(request.body.source,'human:console');
  assert.equal(request.body.project,'a');
  assert.equal(request.url,'/api/observatory/'+request.resource);
  return request;
};

test('workspace forks three real check branches and toggles branch-specific paired evidence', async () => {
  const p = page(); await tick();
  const host = p.node('obs-live'), rails = host.querySelector('svg');
  assert.equal(rails.ns,'http://www.w3.org/2000/svg');
  assert.equal(rails.querySelectorAll('path').length,8);
  assert.match(host.textContent,/<b>patch<\/b>/);
  const buttons = host.querySelectorAll('.obs-branch');
  assert.deepEqual(buttons.map(item=>item.dataset.branch),['frozen_regression','independent_acceptance','candidate_checks']);
  assert.match(buttons[1].className,/failed/);
  await buttons[0].click();
  const card = p.node('obs-comparison');
  assert.equal(card.hidden,false);
  assert.match(card.textContent,/基线失败 3.*候选通过 4/);
  p.obs.refreshed(); await tick();
  assert.equal(p.node('obs-comparison'),card);
  await buttons[1].click();
  assert.match(card.textContent,/基线失败 1.*候选通过 1.*候选失败 2/);
  assert.equal(buttons[0].getAttribute('aria-expanded'),'false');
  await buttons[2].click();
  assert.match(card.textContent,/基线失败 未知.*候选通过 未知/);
  await buttons[2].click();
  assert.equal(card.hidden,true);
});

test('the state poll reads only summary and animates actual changes once, stopping on pause or disconnect', async () => {
  const p = page(); await tick();
  const host = p.node('obs-live'), track = p.fixtures.summary.track;
  assert.equal(host.querySelectorAll('.obs-draw').length,0);
  track.current_stage = 'review';
  p.obs.refreshed(); await tick();
  assert.deepEqual(p.calls.map(item=>item.resource),['summary','learning','lineage','summary']);
  assert.ok(host.querySelector('.obs-draw'));
  p.obs.disconnected();
  assert.match(host.textContent,/连接中断/);
  assert.equal(host.querySelector('.obs-draw'),undefined);
  assert.equal(host.querySelector('.active'),undefined);
  p.fixtures.summary.status.paused = true;
  track.current_stage = 'implementation';
  p.obs.refreshed(); await tick();
  assert.equal(host.querySelector('.active'),undefined);
  assert.equal(host.querySelector('.obs-draw'),undefined);
  p.fixtures.summary.status.paused = false;
  track.run.ended = 100;
  p.obs.refreshed(); await tick();
  assert.equal(host.querySelector('.active'),undefined);
  assert.doesNotMatch(web('observatory.js')+web('visualizations.js'),/setInterval|setTimeout|requestAnimationFrame|innerHTML/);
  assert.match(web('observatory.css'),/prefers-reduced-motion:reduce/);
});

test('real lineage edges, four visual states, evidence join and Esc focus return', async () => {
  const p = page({route:'lineage'}); await tick();
  assert.deepEqual(p.calls.map(c=>c.resource),['lineage']);
  const graph = p.node('view-lineage').querySelector('.obs-graph');
  assert.equal(graph.querySelectorAll('.obs-edge').length,5);
  assert.deepEqual(graph.querySelectorAll('g').map(g=>g.attributes.class).sort(),
    ['confirmed','confirmed','proven','recorded','recorded','used']);
  const buttons = graph.querySelectorAll('button');
  assert.equal(buttons[0].dataset.node,'commit:'+sha);
  const proof = buttons.find(item=>item.dataset.node==='event:2');
  await proof.click();
  assert.equal(p.calls.at(-1).resource,'learning');
  const drawer = p.dialog();
  assert.match(drawer.textContent,/已证明产生收益/);
  for (const value of [sha,'actual content','reviewer','错例检出 7 / 7',digest]) assert.ok(drawer.textContent.includes(value),value);
  drawer.fire('cancel');
  assert.equal(p.dialog(),undefined);
  assert.equal(p.document.activeElement,proof);
  const fact = buttons.find(item=>item.dataset.node==='knowledge:k');
  await fact.click();
  assert.match(p.dialog().textContent,/确认人 human:console/);
  await p.button('×',p.dialog()).click();
  assert.equal(p.document.activeElement,fact);
});

test('map keeps positions and open files across layers, removing all heat when no path evidence exists', async () => {
  const p = page({route:'repo-map'}); await tick();
  const host = p.node('view-repo-map');
  const [src,tests] = host.querySelectorAll('.obs-tile');
  const folder = host.querySelector('details');
  await src.click(); folder.fire('toggle');
  assert.match(folder.textContent,/src\/index.js 7/);
  for (const [i,count] of ['7','2','1','—'].entries()) {
    await host.querySelectorAll('.obs-layer')[i].click();
    assert.equal(host.querySelectorAll('.obs-tile')[0],src);
    assert.equal(host.querySelectorAll('.obs-tile')[1],tests);
    assert.ok(folder.open && folder.textContent.endsWith(count));
    assert.ok(src.textContent.endsWith(count));
  }
  assert.match(host.textContent,/暂无对应证据.*没有关联到文件路径/);
  assert.equal(src.dataset.heat,0);
  assert.doesNotMatch(host.textContent,/51/);
  p.obs.refreshed(); await tick();
  assert.equal(p.calls.length,1);
  assert.match(web('observatory.css'),/\.obs-matrix\s*\{ display:grid/);
});

test('value renders adoption cohorts, individual funnel counts and retained assets without imputing missing prices', async () => {
  const p = page({route:'value'}); await tick();
  const host = p.node('view-value');
  assert.equal(host.querySelector('.obs-stack').querySelectorAll('rect').length,6);
  assert.equal(host.querySelector('.obs-funnel-chart').querySelectorAll('rect').length,10);
  assert.equal(host.querySelector('.obs-spark').querySelectorAll('circle').length,2);
  for (const value of ['直接采纳 2','修改后采纳 1','接手中 2','拒绝 3','回滚 1','未知 5','每次确认采纳成本 未知',
    '首次通过 2','返工 3','发现 20','去重 3','已确认知识 7','确定性护栏 2']) assert.ok(host.textContent.includes(value),value);
  assert.doesNotMatch(host.textContent,/USD|节省|百分比/);
  Object.assign(p.fixtures.summary.maintenance,{usd_per_confirmed_adoption:0,cost_reason:null});
  p.obs.refreshed(); await tick();
  assert.match(host.textContent,/USD 0/);
  p.fixtures.summary.maintenance.usd_per_confirmed_adoption = 0.000002;
  p.obs.refreshed(); await tick();
  assert.match(host.textContent,/USD 0\.000002/);
});

for (const [name,decision] of [['确认','confirm'],['忽略','dismiss']]) {
  test('draft '+decision+' posts the reviewed ID with CSRF and refreshes all affected views', async () => {
    const p = page({intercept(req,data) {
      if (req.body) {
        data.learning.learning_candidates[0].status = req.body.decision === 'confirm'?'confirmed':'ignored';
        data.summary.priorities.pop();
      }
    }});
    await tick();
    await p.button(name).click();
    assert.equal(post(p).resource,'learning/decide');
    assert.deepEqual(post(p).body,{project:'a',id:'d',source:'human:console',decision});
    assert.deepEqual(p.calls.slice(-3).map(r=>r.resource),['summary','learning','lineage']);
    assert.doesNotMatch(p.node('obs-learning').textContent,/Read rule/);
    assert.doesNotMatch(p.node('obs-priorities').textContent,/pending_learning/);
  });
}

test('edit pre-fills all three fields, retains them on rejection and confirms explicit edits', async () => {
  let rejected = true;
  const p = page({intercept(req){
    if (req.body && rejected) return response({error:'Cannot verify the reviewed commit',error_code:'validation_error'},400);
  }});
  await tick(); await p.button('编辑并确认').click();
  const form = p.dialog().querySelector('form'), inputs = form.querySelectorAll('textarea');
  assert.deepEqual(inputs.map(item=>item.value),['Read rule','Read reason','Read gap']);
  inputs[0].value = 'Revised';
  form.fire('submit'); await tick();
  assert.match(form.textContent,/无法核实草稿引用的提交/);
  assert.equal(inputs[0].value,'Revised');
  rejected=false;
  form.fire('submit'); await tick();
  assert.deepEqual(post(p,1).body,{id:'d',project:'a',source:'human:console',decision:'confirm',
    edits:{rule:'Revised',reason:'Read reason',validation_gap:'Read gap'}});
  assert.equal(p.dialog(),undefined);
});

test('revoke requires a nonblank reason and submits only the reviewed knowledge ID', async () => {
  const p = page(); await tick();
  await p.button('撤销知识').click();
  const form = p.dialog().querySelector('form');
  const input = form.querySelector('textarea');
  input.value = '   '; form.fire('submit'); await tick();
  assert.ok(!p.calls.some(c=>c.body));
  input.value = '  wrong scope  '; form.fire('submit'); await tick();
  assert.equal(post(p).resource,'knowledge/revoke');
  assert.deepEqual(post(p).body,{id:'k',project:'a',source:'human:console',reason:'wrong scope'});
  assert.equal(p.dialog(),undefined);
});

test('guardrails advance a single tier, bind the replay digest and surface an independent-review denial', async () => {
  const fixtures = evidence();
  const guard = fixtures.learning.guardrail_assets[0];
  guard.tier = 'observe';
  let reject = true;
  const p = page({fixtures,intercept(req){
    if (!req.body) return;
    if (req.body.tier==='enforce' && reject) return response({error:'Independent human confirmation required',error_code:'validation_error'},400);
    guard.tier = req.body.tier;
  }});
  await tick();
  const host=p.node('obs-learning');
  assert.match(host.textContent,/错例检出 7 \/ 7.*回放误报 0.*正例通过 3.*例外通过 2/);
  await p.button('审核并升为建议').click();
  assert.equal(post(p).resource,'guardrails/promote');
  assert.deepEqual(post(p).body,{id:'g',project:'a',source:'human:console',tier:'advise'});
  await p.button('审核并升为强制执行').click();
  assert.deepEqual(post(p,1).body,{id:'g',project:'a',source:'human:console',tier:'enforce',replay_digest:digest});
  assert.match(host.textContent,/提议者以外的人员独立确认/);
  assert.equal(host.querySelector('.obs-tier').dataset.tier,'advise');
  reject = false;
  await p.button('审核并升为强制执行').click();
  assert.equal(host.querySelector('.obs-tier').dataset.tier,'enforce');
  assert.ok(host.querySelector('.obs-activated'));
});

test('no fabricated per-group replay passes or promotion without a replay receipt', async () => {
  const fixtures=evidence(), replay=fixtures.learning.guardrail_assets[0].replay;
  replay.false_positives=1; replay.digest=null;
  const p=page({fixtures}); await tick();
  assert.match(p.node('obs-learning').textContent,/正例与例外合计通过 4/);
  assert.doesNotMatch(p.node('obs-learning').textContent,/正例通过 3|例外通过 2/);
  assert.equal(p.button('审核并升为强制执行').disabled,true);
});

test('Inspector uses the latest snapshot and restores its opener after close', async () => {
  const p = page(); await tick();
  const opener = p.button('证据检查器');
  p.fixtures.summary.inspector.fresh_holdout = 17;
  p.obs.refreshed(); await tick();
  assert.doesNotMatch(p.node('obs-live').textContent,/E 值/);
  await opener.click();
  const drawer = p.dialog();
  assert.match(drawer.textContent,/可用新鲜留出样本 17.*不兼容.*E 值 1.125.*证据阈值 20/);
  await p.button('×',drawer).click();
  assert.equal(p.document.activeElement,opener);
});

test('locale change redraws all views from the same project and preserves raw evidence', async () => {
  const p = page(); await tick();
  p.run("language='en';render()");
  assert.equal(p.calls.length,3);
  assert.match(p.node('obs-live').textContent,/Live pipeline.*<b>patch<\/b>/);
  await p.button('Inspector').click();
  assert.match(p.dialog().textContent,/Fresh holdout cases 9.*E-value 1.125/);
  await p.button('×',p.dialog()).click();
  assert.match(p.node('obs-learning').textContent,/Edit and confirm/);
  for (const route of ['repo-map','lineage','value']) {
    p.switchTo('a',route); await tick();
    assert.doesNotMatch(p.node('view-'+route).textContent,/[\u3400-\u9fff]/);
  }
  p.run("language='zh-CN';render()");
  assert.match(p.node('view-value').textContent,/维护收益/);
});

test('priorities target task metadata, policy approval, revalidation records and draft controls', async () => {
  const p = page(); await tick();
  const actions = p.node('obs-priorities').querySelectorAll('button');
  assert.equal(actions.length,6);
  for (const [index,id] of [[0,'t1'],[2,'t1'],[3,'t2']]) {
    await actions[index].click();
    assert.equal(p.window.opened.id,id);
  }
  for (const [index,id] of [[4,'obs-knowledge-k'],[5,'obs-draft-d']]) {
    await actions[index].click();
    assert.equal(p.document.activeElement.id,id);
    assert.ok(p.node(id).parentElement.open);
  }
  p.node('policy-policy');
  await actions[1].click();
  assert.equal(p.document.activeElement.id,'policy-policy');
  assert.equal(p.run('view'),'evolution');
});

test('a missing project makes no requests and empty responses stay still without fake evidence', async () => {
  const p = page({project:'',fixtures:{summary:{track:{run:null},priorities:[]},lineage:{nodes:[],edges:[]},learning:{}}});
  await tick();
  p.switchTo('','lineage'); await tick();
  assert.match(p.node('view-lineage').textContent,/请先接入项目/);
  assert.equal(p.calls.length,0);
  p.switchTo('a'); await tick();
  assert.match(p.node('obs-live').textContent,/还没有运行记录/);
  assert.equal(p.node('obs-live').querySelector('.obs-draw'),undefined);
  assert.match(p.node('obs-lineage').textContent,/暂无进化记录/);
  assert.match(p.node('obs-learning').textContent,/暂无学习草稿/);
  assert.match(p.node('obs-trend').textContent,/暂无趋势数据/);
});

test('late GETs from a prior project cannot replace the current workspace or its draft actions', async () => {
  const late=[];
  const p=page({intercept(req,data){
    if(req.project==='a') return new Promise(resolve=>late.push(()=>resolve(response({project:'a',...data[req.resource]}))));
    if(req.project==='b') return response({project:'b',...(req.resource==='summary'?{track:{run:null}}:{})});
  }});
  await tick();
  p.switchTo('b'); await tick();
  assert.equal(late.length,3);
  late.forEach(finish=>finish()); await tick();
  assert.match(p.node('obs-live').textContent,/还没有运行记录/);
  assert.match(p.node('obs-learning').textContent,/暂无学习草稿/);
  assert.match(p.node('obs-lineage').textContent,/暂无进化记录/);
});

test('write is single-flight and a receipt arriving after navigation cannot repaint the other project',async()=>{
  let settle;
  const p=page({intercept(req){
    if(req.body) return new Promise(resolve=>{settle=()=>resolve(response({id:'d',status:'confirmed'}));});
  }});
  await tick();
  const btn=p.button('确认');
  const pending=btn.click();
  btn.fire('click');
  assert.equal(p.calls.filter(c=>c.body).length,1);
  assert.ok(btn.disabled);
  p.switchTo('b','repo-map'); await tick();
  const calls=p.calls.length;
  settle(); await pending;
  assert.equal(p.calls.length,calls);
  assert.equal(p.node('toast').textContent,'');
});

test('navigation round trips all three views via hashes, preserving existing destinations',async()=>{
  const p=page(); await tick();
  for (const route of ['repo-map','lineage','value','usage','models','settings','evolution','overview']) {
    p.run(`showView('${route}')`);
    assert.equal(p.run('view'),route);
    assert.match(p.stack.at(-1),new RegExp('#view='+route+'&project=a'));
  }
  const before=p.stack.length;
  p.location.hash='#view=lineage&project=b';
  p.listeners.hashchange(); await tick();
  assert.equal(p.run('view'),'lineage');
  assert.equal(p.run('projectId'),'b');
  assert.equal(p.stack.length,before);
  assert.equal(p.calls.at(-1).url,'/api/observatory/lineage?project=b');
});

test('comparison stays open during one run and resets for a different run', async () => {
  const p=page(); await tick();
  await p.node('obs-live').querySelector('.obs-branch').click();
  p.fixtures.summary.track.current_stage='review';
  p.obs.refreshed(); await tick();
  assert.equal(p.node('obs-comparison').hidden,false);
  p.run("language='en';render()");
  assert.match(p.node('obs-comparison').textContent,/Baseline failures 3/);
  p.fixtures.summary.track.run.id='other';
  p.obs.refreshed(); await tick();
  assert.equal(p.node('obs-comparison').hidden,true);
});

test('layer and expanded module survive translation, and only present weekly values are drawn',async()=>{
  const p=page({route:'repo-map'}); await tick();
  const map=p.node('view-repo-map');
  await p.button('已确认知识').click();
  await map.querySelector('.obs-tile').click();
  map.querySelector('details').fire('toggle');
  p.run("language='en';render()");
  assert.equal(p.button('Confirmed knowledge').getAttribute('aria-pressed'),'true');
  assert.match(map.querySelector('details').textContent,/src\/index.js 1/);
  p.switchTo('a','value'); await tick();
  const host=p.node('view-value'), metric=host.querySelector('select');
  metric.value='first_pass'; metric.fire('change');
  assert.equal(host.querySelector('.obs-spark').querySelectorAll('circle').length,1);
  assert.equal(host.querySelector('.obs-trace'),undefined);
  p.fixtures.summary.trend[0].maintenance.first_pass=5;
  p.obs.refreshed(); await tick();
  assert.equal(host.querySelector('select').value,'first_pass');
  assert.ok(host.querySelector('.obs-trace'));
});

test('pre-decision summary cannot undo a confirmed write, even if it resolves last',async()=>{
  let release, requests=0;
  const p=page({intercept(req,data) {
    if (req.resource==='summary' && ++requests===2) {
      const snapshot=response({project:'a',...structuredClone(data.summary)});
      return new Promise(resolve=>{release=()=>resolve(snapshot);});
    }
    if (req.body) {
      data.summary.priorities=[];
      data.learning.learning_candidates=[];
    }
  }});
  await tick();
  p.obs.refreshed(); await tick();
  await p.button('确认').click();
  release(); await tick();
  assert.doesNotMatch(p.node('obs-priorities').textContent,/pending_learning/);
  assert.equal(p.calls.filter(c=>c.resource==='learning').length,2);
});

test('unknown or mismatched receipts do not claim success or discard the draft',async()=>{
  const p=page({intercept(req){
    if(req.body) return response({id:'other',status:'confirmed'});
  }});
  await tick();
  await p.button('确认').click();
  assert.match(p.node('obs-learning').textContent,/回执不匹配/);
  assert.equal(p.node('toast').textContent,'');
  assert.equal(p.button('确认').disabled,false);
});

test('stale project payload is rejected, and a subsequent manual retry can load the map',async()=>{
  let stale=true;
  const p=page({route:'repo-map',intercept(req,data){
    if(stale) return response({project:'wrong',...data['repo-map']});
  }});
  await tick();
  const host=p.node('view-repo-map');
  assert.match(host.textContent,/项目响应不匹配/);
  assert.equal(host.querySelector('.obs-tile'),undefined);
  stale=false;
  await p.button('重试').click();
  assert.equal(host.querySelectorAll('.obs-tile').length,2);
});

test('header and map render long project text as inert plain text, assets load without inline code',async()=>{
  const fixtures=evidence(), title='<img src=x onerror=alert(1)>'+ 'm'.repeat(3000);
  fixtures.summary.track.run.title=title;
  fixtures['repo-map'].modules[0].module=title;
  const p=page({fixtures}); await tick();
  assert.equal(p.node('obs-live').querySelector('.obs-clip').title,title);
  p.switchTo('a','repo-map'); await tick();
  assert.equal(p.node('view-repo-map').querySelector('.obs-tile').title,title);
  assert.equal(p.body.querySelector('img'),undefined);
  for (const source of ['visualizations.js','observatory.js']) assert.doesNotMatch(web(source),/innerHTML|insertAdjacentHTML|\.style\b/);
  const html=web('index.html');
  assert.ok(html.indexOf('/app.js')<html.indexOf('/visualizations.js') && html.indexOf('/visualizations.js')<html.indexOf('/observatory.js'));
  assert.match(html,/href="\/observatory.css"/);
});

test('historical evidence state and current revocation remain visible together', async()=>{
  const fixtures=evidence();
  fixtures.lineage.nodes[2].status='revoked';
  const p=page({fixtures,route:'lineage'}); await tick();
  await p.node('obs-point-knowledge:k').click();
  assert.match(p.dialog().textContent,/证据状态 已确认.*当前状态 已撤销/);
});

test('missing Git history explains why the map has no activity without hiding other layers', async()=>{
  const fixtures=evidence(), map=fixtures['repo-map'];
  map.repository_sha=null;
  map.layers.git_activity={available:false,reason:'git_unavailable',count:0};
  const p=page({fixtures,route:'repo-map'}); await tick();
  const host=p.node('view-repo-map');
  assert.match(host.textContent,/暂无对应证据.*无法读取本地 Git 历史/);
  assert.equal(host.querySelector('.obs-tile').dataset.heat,0);
  await p.button('确认缺陷').click();
  assert.equal(host.querySelector('.obs-tile').dataset.heat,4);
});

test('policy evidence separates production rollback from evaluation and shows the actual restoration', async () => {
  const fixtures = evidence();
  fixtures.lineage.nodes.push({id:'policy:b',kind:'pareto_policy',state:'recorded',title:'strategy · b',
    evaluation_status:'frontier',production_status:'rolled_back',parent_id:'base',restored_parent:'deployed'});
  const p = page({route:'lineage',fixtures}); await tick();
  await p.node('view-lineage').querySelectorAll('button').find(item => item.dataset.node === 'policy:b').click();
  assert.match(p.dialog().textContent,/ε-Pareto 前沿.*生产状态 已回滚.*继承自 base.*已恢复版本 deployed/);
});
