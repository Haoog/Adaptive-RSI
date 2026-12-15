'use strict';

window.RSIObservatory = (() => {
  const viz = window.RSIVisualizations;
  const {measure, count, note} = viz;
  const resources = {overview:['summary','learning','lineage'], lineage:['lineage'], 'repo-map':['repo-map'], value:['summary']};
  const pages = {'repo-map':'项目地图', lineage:'进化记录', value:'维护收益'};
  const targets = ['obs-live','obs-priorities','obs-trend','obs-learning','obs-lineage'];
  const writes = new Set();
  let session, drawer, offline = false;

  function current(owner) {
    return owner === session && owner.project === projectId && owner.view === view && owner.machine === window.__RSI_MACHINE_KEY__;
  }
  function active() {
    const summary = session.data.summary;
    return !offline && !session.errors.summary && !currentProject()?.paused && !summary?.status?.paused &&
      !summary?.status?.archived && !!summary?.track?.run && !summary.track.run.ended && !!summary.track.current_stage;
  }
  function heading(title, button) {
    const row = el('div', undefined, 'obs-caption');
    row.append(el('h2', title));
    if (button) row.append(button);
    return row;
  }
  function field(label, value) {
    const line = el('div', undefined, 'obs-field');
    line.append(el('span', label), el('code', value ?? t('未知')));
    return line;
  }
  function policyKind(kind) {
    return ({strategy:t('执行策略'),meta_strategy:t('规划方法'),adapter:t('项目执行说明')})[kind] || kind;
  }
  function raw(data) {
    const details = el('details', undefined, 'obs-raw');
    details.append(el('summary', t('原始证据')), el('pre', JSON.stringify(data, null, 2)));
    return details;
  }

  function openDrawer(title, opener) {
    const box = el('dialog', undefined, 'obs obs-drawer'), body = el('div');
    const close = action('×', () => box.close(), 'icon-button');
    close.setAttribute('aria-label', t('关闭'));
    box.setAttribute('aria-label', title);
    box.append(heading(title, close), body);
    box.addEventListener('cancel', event => { event.preventDefault(); box.close(); });
    drawer = box;
    openOperationsDialog(box, close, () => { if (drawer === box) drawer = null; }, opener);
    return {box, body};
  }
  function inspector(opener) {
    const {body} = openDrawer(t('证据检查器'), opener);
    const data = session.data.summary?.inspector;
    if (!data) { body.append(note(t('暂无对应证据'))); return; }
    body.append(measure(t('可用新鲜留出样本'), data.fresh_holdout), el('h3', t('策略兼容性')));
    if (!data.policies?.length) body.append(note(t('暂无可检查的策略。')));
    for (const row of data.policies || []) {
      const compatibility = row.compatible == null ? t('未知') : row.compatible ? t('兼容') : t('不兼容');
      body.append(field(policyKind(row.kind) + ' / ' + row.id, compatibility));
    }
    body.append(el('h3', t('最近的影子对照')));
    const shadow = data.shadow;
    if (!shadow) { body.append(note(t('暂无影子对照。'))); return; }
    const assessment = shadow.assessment || {}, test = assessment.e_process || {};
    const verdict = ({win:t('胜'), loss:t('负'), tie:t('平')})[shadow.verdict?.outcome] || t('待裁定');
    const decision = ({veto:t('硬约束否决'), positive_evidence:t('达到证据阈值'),
      insufficient_evidence:t('证据不足')})[assessment.decision] || t('未知');
    body.append(field(t('来源任务'), shadow.task), field(t('对照组别'), shadow.cohort),
      field(t('本次裁定'), verdict), field(t('组内结论'), decision),
      measure(t('胜'), test.wins), measure(t('负'), test.losses), measure(t('平'), assessment.ties),
      measure(t('待裁定'), assessment.pending), measure(t('有效样本'), test.samples),
      field(t('E 值'), test.overflow ? t('超出数值范围') : test.e_value),
      field(t('对数 E 值'), test.log_e), field(t('证据阈值'), test.threshold),
      note(t('每个独立任务族计一票，平局与未完成配对不计票。')), raw(shadow));
  }

  function replay(guard) {
    const panel = el('div', undefined, 'obs-replay'), report = guard.replay;
    panel.append(measure(t('运行误报'), guard.false_positives));
    if (!report) { panel.append(note(t('暂无回放证据。'))); return panel; }
    panel.append(field(t('错例检出'), count(report.detected) + ' / ' + count(report.mistakes)),
      measure(t('回放误报'), report.false_positives));
    // The response combines false positives for correct code and exceptions.
    if (report.false_positives === 0) {
      panel.append(measure(t('正例通过'), report.correct), measure(t('例外通过'), report.exceptions));
    } else {
      const total = report.correct + report.exceptions;
      const passed = [report.correct,report.exceptions,report.false_positives].every(Number.isFinite) ?
        total - report.false_positives : null;
      panel.append(measure(t('正例'), report.correct), measure(t('合法例外'), report.exceptions),
        measure(t('正例与例外合计通过'), passed));
    }
    if (report.digest) panel.append(field(t('回放摘要'), report.digest));
    return panel;
  }

  async function evidence(node, opener) {
    const owner = session, graph = owner.data.lineage;
    const {body, box} = openDrawer(t('节点证据'), opener);
    const links = (graph.edges || []).filter(e => e.source === node.id || e.target === node.id);
    const adjacent = new Set(links.flatMap(e => [e.source,e.target]));
    const neighbors = graph.nodes.filter(n => adjacent.has(n.id) && n !== node);
    const guardKey = node.evidence?.asset || (node.kind === 'guardrail' ? node.id.slice(6) : null);
    const guard = guardKey && graph.nodes.find(n => n.id === 'guard:' + guardKey);
    const records = [node,...neighbors].filter(n => n.kind === 'knowledge');
    const fact = records.length === 1 ? records[0] :
      graph.nodes.find(n => n.id === 'knowledge:' + guard?.knowledge_id);
    const confirmation = fact && graph.edges?.find(e => e.source === fact.id && e.kind === 'confirmed');
    const reviewer = node.evidence?.confirmed_by || node.evidence?.reviewer || node.decided_by ||
      graph.nodes.find(n => n.id === confirmation?.target)?.evidence?.confirmed_by;
    body.append(field(t('类型'), viz.kindName(node.kind)), field(t('证据状态'), viz.stateName(node.state)),
      el('h3', viz.nodeTitle(node)));
    if (node.kind === 'pareto_policy' && node.evaluation_status) {
      const labels = {frontier:'前沿', pending_evidence:'待证', dominated:'被支配', rejected:'已否决',
        stable:'稳定版', retired:'退役', rolled_back:'已回滚', inactive:'未启用'};
      body.append(field('ε-Pareto', t(labels[node.evaluation_status])),
        field(t('生产状态'), t(labels[node.production_status])));
      if (node.parent_id) body.append(field(t('继承自'), node.parent_id));
      if (node.restored_parent) body.append(field(t('已恢复版本'), node.restored_parent));
      else if (node.rollback_parent && node.production_status === 'stable')
        body.append(field(t('回滚目标'), node.rollback_parent));
    }
    if (node.status) {
      const statuses = {pending:'待确认学习草稿',ignored:'已忽略学习草稿',confirmed:'已确认',needs_reverify:'待复核',
        superseded:'已被替代',revoked:'已撤销',compressed:'已压缩',active:'已启用',retired:'已停用'};
      body.append(field(t('当前状态'), t(statuses[node.status] || node.status)));
    }
    for (const [label,value] of [[t('来源任务'), node.task_id || fact?.task_id], [t('运行编号'), node.run_id || fact?.run_id],
      [t('提交 SHA'), node.commit_sha || fact?.commit_sha], [t('规则正文'), node.rule || fact?.title],
      [t('依据'), fact?.content], [t('确认人'), reviewer], [t('记录时间'), node.created && stamp(node.created)]]) {
      if (value) body.append(field(label, value));
    }
    const extras = el('div');
    body.append(extras);
    if (neighbors.length) body.append(el('h3', t('关联节点')));
    for (const item of neighbors) body.append(field(viz.kindName(item.kind), viz.nodeTitle(item)));
    body.append(raw({node, links, neighbors}));
    if (!fact && !guard && node.kind !== 'learning_candidate') return;
    extras.append(note(t('正在读取证据…')));
    if (!owner.data.learning) await read('learning');
    if (!current(owner) || !box.open) return;
    const data = owner.data.learning;
    if (!data) { extras.replaceChildren(note(t('学习明细读取失败，请重新打开。'))); return; }
    extras.replaceChildren();
    const record = data.project_knowledge?.find(item => 'knowledge:' + item.id === fact?.id);
    const draft = data.learning_candidates?.find(item => 'draft:' + item.id === node.id || (record && item.knowledge_id === record.id));
    if (draft) extras.append(raw(draft));
    if (record) extras.append(raw(record));
    for (const asset of data.guardrail_assets || []) {
      if (guard ? asset.id === guardKey : record && asset.knowledge_id === record.id) {
        extras.append(el('h3', asset.name), replay(asset), raw(asset));
      }
    }
  }

  function errorLine() {
    const line = el('p', '', 'obs-error');
    line.setAttribute('role', 'alert');
    return line;
  }
  function editor(row, revoke, opener) {
    const {box, body} = openDrawer(revoke ? t('撤销知识') : t('编辑并确认'), opener);
    const form = el('form'), inputs = {}, error = errorLine();
    if (revoke) form.append(el('h3', row.title), note(t('撤销后，关联的护栏也会停用。')));
    const fields = revoke ? [['reason',t('撤销原因')]] :
      [['rule',t('规则正文')], ['reason',t('依据')], ['validation_gap',t('验收缺口')]];
    for (const [key, label] of fields) {
      const wrap = el('label', label), input = el('textarea');
      input.name = key;
      input.rows = 4;
      input.required = true;
      input.maxLength = revoke ? 2000 : key === 'rule' ? 800 : 1800;
      input.value = revoke ? '' : row[key];
      inputs[key] = input;
      wrap.append(input);
      form.append(wrap);
    }
    const submit = el('button', revoke ? t('确认撤销') : t('确认修改'), 'button primary');
    submit.type = 'submit';
    form.append(error, submit);
    body.append(form);
    const owner = session;
    form.addEventListener('submit', event => {
      event.preventDefault();
      if (!current(owner)) return;
      const edits = {};
      for (const [name, input] of Object.entries(inputs)) {
        if (!input.value.trim() || input.value.length > input.maxLength) {
          error.textContent = t('请填写完整内容并检查长度。');
          input.focus();
          return;
        }
        edits[name] = input.value.trim();
      }
      void write(row, revoke ? 'knowledge/revoke' : 'learning/decide',
        revoke ? edits : {decision:'confirm', edits}, form, error, box);
    });
    Object.values(inputs)[0].focus();
  }

  async function write(row, path, payload, container, feedback, box) {
    const owner = session, project = owner.project;
    const key = JSON.stringify([owner.machine, project, row.id]);
    if (writes.has(key) || !current(owner) || !container.isConnected) return;
    if (offline || sessionExpired) { feedback.textContent = t('连接中断'); return; }
    const controls = [...container.querySelectorAll('button,textarea')].filter(node => !node.disabled);
    for (const item of controls) item.disabled = true;
    writes.add(key);
    feedback.textContent = '';
    try {
      const result = await api('observatory/' + path,
        {project, id:row.id, source:'human:console', ...payload}, {current:() => current(owner)});
      if (!current(owner)) return;
      const expected = payload.decision === 'dismiss' ? 'ignored' : payload.decision ? 'confirmed' : 'revoked';
      if (result?.id !== row.id || (payload.tier ? result.tier !== payload.tier : result.status !== expected)) {
        throw Error(t('回执不匹配，请刷新后核对结果。'));
      }
      if (box?.open) box.close();
      toast(payload.tier ? t('护栏等级已更新') : path === 'knowledge/revoke' ? t('知识已撤销') :
        payload.decision === 'dismiss' ? t('已忽略学习草稿') : t('已确认学习草稿'));
      // Supersede pre-write reads. Never re-enable an acknowledged decision on a failed refresh.
      owner.settled.add(row);
      await reloadWorkspace();
    } catch (error) {
      if (current(owner)) {
        feedback.textContent = error.message;
        if (!feedback.isConnected) toast(error.message, true);
      }
    } finally {
      writes.delete(key);
      if (!owner.settled.has(row)) for (const item of controls) item.disabled = false;
    }
  }

  function learning(data) {
    const panel = el('div', undefined, 'obs-lessons'), owner = session;
    const groups = [
      ['draft', t('学习草稿'), (data.learning_candidates || []).filter(row => row.status === 'pending')],
      ['knowledge', t('项目知识'), (data.project_knowledge || []).filter(row => ['confirmed','needs_reverify','compressed'].includes(row.status))],
      ['guard', t('确定性护栏'), (data.guardrail_assets || []).filter(row => row.status === 'active')]
    ];
    for (const [kind, label, rows] of groups) {
      if (!rows.length) continue;
      const group = el('details'), summary = el('summary', label);
      summary.append(el('code', count(rows.length)));
      group.append(summary);
      group.open = !panel.children.length;
      for (const row of rows) {
        const entry = el('article'), controls = el('div', undefined, 'obs-actions'), feedback = errorLine();
        entry.id = 'obs-' + kind + '-' + row.id;
        entry.tabIndex = -1;
        entry.append(el('h3', row.rule || row.title || row.name));
        function button(text, callback, primary = false) {
          const btn = action(text, () => {
            if (current(owner) && !owner.settled.has(row)) return callback(btn);
          }, primary ? 'button primary' : 'text-button');
          btn.disabled = owner.settled.has(row);
          controls.append(btn);
          return btn;
        }
        if (kind === 'draft') {
          entry.append(el('code', [row.branch, row.commit_sha, ...(row.paths || [])].join(' · ')),
            field(t('依据'), row.reason), field(t('验收缺口'), row.validation_gap));
          button(t('确认'), () => write(row, 'learning/decide', {decision:'confirm'}, entry, feedback), true);
          button(t('编辑并确认'), btn => editor(row, false, btn));
          button(t('忽略'), () => write(row, 'learning/decide', {decision:'dismiss'}, entry, feedback));
        } else if (kind === 'knowledge') {
          entry.append(note(row.content), field(t('分支'), row.branch));
          if (row.status === 'needs_reverify') entry.append(el('strong', t('待复核'), 'obs-amber'));
          if (row.status === 'compressed') entry.append(note(t('已压缩')));
          button(t('撤销知识'), btn => editor(row, true, btn));
        } else {
          const tier = row.tier === 'observe' ? 'advise' : row.tier === 'advise' ? 'enforce' : null;
          const badge = el('span', t(({observe:'观察', advise:'建议', enforce:'强制执行'})[row.tier] || row.tier), 'obs-tier');
          badge.dataset.tier = row.tier;
          if (active() && owner.previousGuardTiers?.get(row.id) === 'advise' && row.tier === 'enforce') badge.classList.add('obs-activated');
          entry.append(badge, replay(row));
          if (tier) {
            const enforce = tier === 'enforce';
            const promote = button(enforce ? t('审核并升为强制执行') : t('审核并升为建议'), () =>
              write(row, 'guardrails/promote', {tier, ...(enforce ? {replay_digest:row.replay?.digest} : {})}, entry, feedback), true);
            if (enforce && !/^[a-f0-9]{64}$/.test(row.replay?.digest || '')) {
              promote.disabled = true;
              feedback.textContent = t('强制执行需要有效的回放摘要。');
            }
          }
        }
        entry.append(controls, feedback, raw(row));
        group.append(entry);
      }
      panel.append(group);
    }
    if (!panel.children.length) panel.append(note(t('暂无学习草稿、项目知识或护栏。')));
    return panel;
  }

  async function handlePriority(item) {
    const owner = session;
    if (item.kind === 'policy_ready') {
      showView('evolution');
      const ticket = navigationSequence;
      await refresh({force:true});
      if (navigationSequence !== ticket || projectId !== owner.project) return;
      const card = $('policy-' + item.id);
      if (card) { card.focus(); card.scrollIntoView({block:'center'}); }
      else toast(t('记录已变更，请刷新后核对。'), true);
      return;
    }
    if (['needs_reverify','pending_learning'].includes(item.kind)) {
      if (!owner.data.learning) await read('learning');
      if (!current(owner)) return;
      const entry = $('obs-' + (item.kind === 'needs_reverify' ? 'knowledge-' : 'draft-') + item.id);
      if (!entry) { toast(t('记录已变更，请刷新后核对。'), true); return; }
      entry.parentElement.open = true;
      entry.focus();
      entry.scrollIntoView({block:'center'});
      return;
    }
    const id = item.task || item.id, ticket = ++detailSequence;
    const task = await api('task?id=' + encodeURIComponent(id) + '&project=' + encodeURIComponent(owner.project));
    if (current(owner) && ticket === detailSequence && task.id === id && task.project === owner.project) await showTask(task);
  }
  function priorities(items) {
    const list = el('div', undefined, 'obs-queue');
    const kinds = {awaiting_approval:'待批准候选', policy_ready:'待启用策略', human_takeover:'人工接手 PR',
      blocked:'阻塞任务', needs_reverify:'待复核知识', pending_learning:'待确认学习草稿'};
    for (const item of items) {
      const button = action('', () => handlePriority(item), 'obs-priority');
      button.dataset.kind = item.kind;
      button.title = item.kind === 'policy_ready' ? policyKind(item.title) : item.title;
      button.append(el('span', t(kinds[item.kind] || item.kind)), el('span', button.title, 'obs-clip'), el('b', '›'));
      list.append(button);
    }
    if (!items.length) list.append(note(t('当前没有待处理事项。')));
    return list;
  }

  // Preserve expanded comparisons and keyboard focus across unchanged state polls.
  function paint(id, input, build) {
    const host = $(id), signature = JSON.stringify([language,input]);
    if (session.painted.get(id) === signature) return;
    const content = build();
    host.replaceChildren(...content);
    session.painted.set(id, signature);
  }
  function retry(resource) {
    const message = el('div', undefined, 'obs-retry');
    message.setAttribute('role','status');
    message.append(note(session.errors[resource]), action(t('重试'), () => read(resource,true), 'text-button'));
    return message;
  }
  function render(resource, previous) {
    const {data, errors, project, selection} = session;
    if (!resources[view]?.includes(resource)) return;
    const result = data[resource], error = errors[resource];
    const fallback = () => error ? retry(resource) : note(t('正在读取证据…'));
    if (view !== 'overview') {
      const host = $('view-' + view);
      const main = el('div', undefined, 'page-heading'), title = el('div');
      title.append(el('h1', t(pages[view])), note(project ? projectName(currentProject()) : t('请先接入项目')));
      main.append(title);
      if (project) main.append(action(t('刷新'), () => read(resource, true)));
      host.replaceChildren(main);
      if (!project) return;
      if (error || !result) { host.append(fallback()); return; }
      if (view === 'value') host.append(viz.value(result,selection));
      else {
        const panel = el('section', undefined, 'obs-panel');
        panel.append(view === 'lineage' ? viz.lineage(result,evidence) : viz.repoMap(result,selection));
        host.append(panel);
      }
      return;
    }
    if (resource === 'summary') {
      const track = result?.track, live = active();
      if (!live) stopMotion();
      const message = offline ? t('连接中断，显示上次读取的记录。') : error;
      paint('obs-live', [track,live,message], () => {
        const children = [];
        if (offline) children.push(note(message));
        else if (error) children.push(retry(resource));
        if (result) children.push(viz.pipeline(track, {live, previous:previous?.track, inspect:inspector, selection}));
        else if (!message) children.push(fallback());
        return children;
      });
      for (const id of ['obs-priorities','obs-trend']) $(id).hidden = !result;
      if (!result) return;
      const items = result.priorities || [];
      $('obs-priorities').dataset.empty = String(!items.length);
      paint('obs-priorities', items, () => [
        heading(t('需要你处理'), el('code',count(items.length))), priorities(items)]);
      paint('obs-trend', result.trend?.map(w => [Math.floor(w.start/60),w.maintenance?.confirmed_adoptions]), () => [
        heading(t('维护收益'), action(t('查看收益'), () => showView('value'), 'text-button')), viz.trend(result)]);
    } else if (resource === 'lineage') {
      const added = new Set();
      if (active() && previous) {
        const ids = new Set(previous.nodes.map(node => node.id));
        for (const node of result.nodes) if (node.kind === 'hit' && !ids.has(node.id)) added.add(node.id);
      }
      paint('obs-lineage', [result,error], () => [
        heading(t('进化记录'), action(t('查看完整谱系'), () => showView('lineage'), 'text-button')),
        result && !error ? viz.lineage(result,evidence,true,added) : fallback()]);
    } else {
      const refresh = action(t('刷新'), () => read('learning',true), 'text-button');
      session.previousGuardTiers = new Map((previous?.guardrail_assets || []).map(row => [row.id,row.tier]));
      paint('obs-learning', [result,error], () => [heading(t('最近学到的经验'), refresh),
        result && !error ? learning(result) : fallback()]);
    }
  }

  function fingerprint(summary) {
    const {since, ...weekly} = summary.learning || {};
    return JSON.stringify([weekly, summary.cross_model_assets, summary.priorities, summary.track?.run?.id, summary.track?.run?.ended]);
  }
  function reloadWorkspace() {
    return Promise.all(resources.overview.map(resource => read(resource, true, true)));
  }
  function valueSignature(summary) {
    return JSON.stringify([summary.maintenance, summary.cross_model_assets, summary.trend?.map(w => w.maintenance),
      summary.learning?.new, summary.learning?.used, summary.learning?.compiled]);
  }
  function read(resource, replace = false, loadingWorkspace = false) {
    const owner = session;
    if (!current(owner) || !owner.project || sessionExpired) return;
    if (owner.pending[resource] && !replace) return owner.pending[resource];
    const ticket = Symbol(resource);
    owner.tickets[resource] = ticket;
    const valid = () => current(owner) && owner.tickets[resource] === ticket;
    const request = api('observatory/' + resource + '?project=' + encodeURIComponent(owner.project))
      .then(result => {
        if (!valid()) return;
        if (result?.project !== owner.project) throw Error(t('项目响应不匹配，请重试。'));
        const previous = owner.data[resource], recovered = !!owner.errors[resource];
        owner.data[resource] = result;
        delete owner.errors[resource];
        if (resource === 'summary' && previous && view === 'overview' && !loadingWorkspace && fingerprint(previous) !== fingerprint(result)) {
          read('lineage',true);
          read('learning',true);
        }
        if (view === 'value' && previous && !recovered && valueSignature(previous) === valueSignature(result)) return;
        render(resource,previous);
      })
      .catch(error => {
        if (!valid()) return;
        owner.errors[resource] = error.message || t('读取失败，请重试。');
        render(resource);
      })
      .finally(() => { if (valid()) delete owner.pending[resource]; });
    owner.pending[resource] = request;
    return request;
  }
  function sync() {
    if (!state) return;
    if (!session || !current(session)) {
      if (drawer?.open) drawer.close();
      if (session?.view === 'overview') for (const id of targets) $(id).replaceChildren();
      if (pages[session?.view]) $('view-' + session.view).replaceChildren();
      session = {project:projectId, view, machine:window.__RSI_MACHINE_KEY__, locale:language, data:{}, errors:{},
        tickets:{}, pending:{}, painted:new Map(), settled:new WeakSet(), selection:{folders:new Set()}};
      if (!resources[view] || (!projectId && view === 'overview')) return;
      for (const resource of resources[view]) {
        render(resource);
        if (projectId) read(resource);
      }
    } else if (resources[view] && session.locale !== language) {
      session.locale = language;
      for (const resource of resources[view]) render(resource);
    } else if (view === 'overview' && session.data.summary) render('summary');
  }
  function refreshed() {
    if (window.RSIDesktop?.isLocalDisconnected?.()) { disconnected(); return; }
    const reconnect = offline;
    offline = false;
    if (!session || !current(session) || !projectId || !resources[view]) return;
    if (reconnect && view === 'overview') reloadWorkspace();
    else if (reconnect) for (const resource of resources[view]) read(resource,true);
    else if (view === 'overview' || view === 'value') read('summary');
  }
  function stopMotion() {
    for (const node of document.querySelectorAll('.obs-draw,.obs-activated')) node.classList.remove('obs-draw','obs-activated');
  }
  function disconnected() {
    offline = true;
    if (session && current(session) && view === 'overview') render('summary');
  }
  // A fast loopback response can arrive before the deferred scripts finish.
  document.addEventListener('DOMContentLoaded',sync);
  return {sync, refreshed, disconnected};
})();
