'use strict';

// SVG carries geometry only. Native controls carry labels, focus and the same evidence.
window.RSIVisualizations = (() => {
  function svg(tag, attributes) {
    const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
    return node;
  }
  const drawing = (viewBox, cls) => svg('svg', {viewBox, class: cls, 'aria-hidden': true, preserveAspectRatio: 'none'});
  const count = value => Number.isFinite(value) ? value.toLocaleString(language) : t('未知');
  const metric = value => el('b', count(value), 'obs-number');
  const note = text => el('p', text, 'obs-note');
  function measure(label, value) {
    const item = el('div', undefined, 'obs-measure');
    item.append(el('span', label), metric(value));
    return item;
  }

  function pipeline(track, {live, previous, inspect, selection}) {
    const box = el('div'), run = track?.run, stage = run && !run.ended ? track.current_stage : null;
    const caption = el('div', undefined, 'obs-caption');
    const title = el('span', run?.title || t('还没有运行记录'), 'obs-clip');
    title.title = title.textContent;
    caption.append(el('h2', t('实时维护轨道')), title);
    if (run) {
      const reference = el('code', run.id.slice(0, 8));
      reference.title = run.id;
      caption.append(reference);
    }
    const inspector = action(t('证据检查器'), () => inspect(inspector), 'text-button');
    inspector.id = 'obs-inspect';
    inspector.setAttribute('aria-haspopup','dialog');
    caption.append(inspector);
    const rails = el('div', undefined, 'obs-rails');
    const lines = drawing('0 0 1000 144', 'obs-wires');
    const paths = [];
    function wire(d, status, advanced) {
      const path = svg('path', {d, pathLength: 1, class: 'obs-wire ' + status + (advanced ? ' obs-draw' : '')});
      paths.push(path);
    }
    const changed = live && previous && (run.id !== previous.run?.id || stage !== previous.current_stage);
    const phases = track?.phases || [];
    const stages = [
      ['planning', t('规划')], ['implementation', t('实施')], ['review', t('评审')], ['delivery', t('交付')]
    ];
    const statuses = {};
    for (const [key, label] of stages) {
      const phase = phases.filter(p => p.phase === key && p.ended != null).at(-1);
      const result = key === 'review' ? track?.review : key === 'delivery' ? track?.delivery : null;
      const failed = ['fail', 'failed', 'rejected', 'ci_failed', 'regressed'].includes(result);
      const status = statuses[key] = stage === key && live ? 'active' : failed ? 'failed' : phase || result ? 'seen' : 'idle';
      const step = el('div', undefined, 'obs-step ' + key + ' ' + status);
      const detail = status === 'active' ? t('运行中') : result ? t(deliveryNames[result] || statusNames[result] || result) :
        phase ? Math.max(0, Math.round(phase.ended - phase.started)) + 's' : '—';
      step.title = label + ' · ' + detail;
      step.append(el('i'), el('span', label), el('small', detail));
      rails.append(step);
    }
    wire('M70 72H230', statuses.implementation, changed && stage === 'implementation');
    wire('M770 72H930', statuses.delivery, changed && stage === 'delivery');
    const comparison = el('div', undefined, 'obs-comparison');
    comparison.id = 'obs-comparison';
    comparison.hidden = true;
    const controls = el('div', undefined, 'obs-branches');
    const branches = [
      ['frozen_regression', t('冻结回归'), 'candidate', 'baseline'],
      ['independent_acceptance', t('独立验收'), 'acceptance_candidate', 'acceptance_baseline'],
      ['candidate_checks', t('候选检查'), 'candidate_full', null],
    ];
    for (const [index, [key, label, candidate, baseline]] of branches.entries()) {
      const checks = track?.verification?.find(row => row.branch === key)?.checks || track?.checks?.[candidate];
      const status = checks?.failed ? 'failed' : checks?.total && checks.total === checks.passed ? 'seen' :
        stage === 'verification' && live ? 'active' : 'idle';
      const y = 24 + 48 * index;
      wire(`M230 72H270C325 72 300 ${y} 360 ${y}H500`, status, changed && stage === 'verification');
      wire(`M500 ${y}H640C700 ${y} 675 72 730 72H770`, checks ? status : 'idle', changed && stage === 'review' && checks);
      function compare(show) {
        selection.branch = show ? key : null;
        selection.run = run?.id;
        for (const item of controls.children) item.setAttribute('aria-expanded', String(show && item === button));
        comparison.hidden = !show;
        if (!show) return;
        const before = track?.checks?.[baseline];
        const failures = before?.failed ?? (baseline === 'baseline' ? track?.baseline_failed : null);
        const passes = checks?.passed ?? (candidate === 'candidate' ? track?.candidate_passed : null);
        comparison.replaceChildren(el('h3', label), measure(t('基线失败'), failures), measure(t('候选通过'), passes),
          measure(t('候选失败'), checks?.failed), measure(t('候选检查总数'), checks?.total));
        if (failures == null || passes == null) comparison.append(note(t('缺少可对照的检查记录。')));
      }
      const button = action('', () => compare(button.getAttribute('aria-expanded') !== 'true'), 'obs-branch ' + status);
      button.dataset.branch = key;
      button.setAttribute('aria-controls', comparison.id);
      button.setAttribute('aria-expanded', 'false');
      button.append(el('i'), el('span', label), el('code', checks ? count(checks.passed) + '/' + count(checks.total) : '—'));
      controls.append(button);
      if (selection.branch === key && selection.run === run?.id) compare(true);
    }
    lines.append(...paths);
    rails.append(lines, controls);
    box.append(caption, rails, comparison);
    return box;
  }

  function stateName(key) {
    return t(({recorded:'已记录', confirmed:'已确认', used:'已实际使用', proven:'已证明产生收益'})[key] || key);
  }
  function kindName(kind) {
    return t(({commit:'来源提交', task:'任务', learning_candidate:'学习草稿', knowledge:'项目知识',
      guardrail:'确定性护栏', confirmed:'人工确认', reverified:'复核通过', hit:'经验命中',
      compiled_guardrail:'编译护栏', guardrail_hit:'护栏命中', prevented_regression:'已阻止回归',
      tier_changed:'护栏等级变更', invalidated:'待复核', revoked:'已撤销', superseded:'已被替代',
      guardrail_reviewed:'护栏复核', compressed:'已压缩'})[kind] || kind);
  }
  function nodeTitle(node) {
    return node.title || node.name || node.rule || node.task_id || node.commit_sha || node.evidence?.reason ||
      (node.created ? stamp(node.created) : node.id);
  }
  function lineage(data, open, compact = false, newEdges = new Set()) {
    const box = el('div'), nodes = data.nodes || [], edges = data.edges || [];
    if (!nodes.length) return note(t('暂无进化记录。确认学习草稿后可在这里追踪后续引用。'));
    const legend = el('div', undefined, 'obs-legend');
    for (const state of ['recorded', 'confirmed', 'used', 'proven']) {
      const key = el('span', undefined, state);
      key.append(el('i'), el('span', stateName(state)));
      if (data.summary) key.append(metric(data.summary[state]));
      legend.append(key);
    }
    if (!compact) box.append(legend, note(t('数量按学习草稿、知识和护栏统计。选择节点查看证据。')));
    // The API groups by table. Walk incoming edges to put each origin before its descendants.
    const parents = new Map(nodes.map(n => [n.id, []]));
    for (const edge of edges) {
      if (edge.kind !== 'policy_rollback' && parents.has(edge.source)) parents.get(edge.target)?.push(edge.source);
    }
    const byId = new Map(nodes.map(n => [n.id, n])), visited = new Set(), rows = [];
    // Start from events so sibling paths stay together instead of crossing every unrelated commit.
    const events = nodes.filter(node => node.id.startsWith('event:'));
    const seeds = compact ? [...events.reverse(), ...nodes.slice().reverse()] : [...events, ...nodes];
    for (const node of seeds) {
      const stack = [[node.id, false]];
      while (stack.length) {
        const [id, ready] = stack.pop();
        if (ready) rows.push(byId.get(id));
        else if (!visited.has(id)) {
          visited.add(id);
          stack.push([id, true]);
          for (const source of parents.get(id)) stack.push([source, false]);
        }
      }
      if (compact && rows.length >= 4) break;
    }
    const visible = compact ? rows.slice(-4) : rows;
    const graph = el('div', undefined, 'obs-graph');
    const height = 56, width = compact ? 68 : 88;
    const canvas = svg('svg', {width, height: height * visible.length, 'aria-hidden': true});
    const coords = new Map();
    for (const [index, node] of visible.entries()) {
      const lane = ({commit:0, task:0, learning_candidate:1, knowledge:1, guardrail:2,
        guardrail_hit:3, prevented_regression:3})[node.kind] ?? (node.evidence?.asset ? 3 : 2);
      const x = 12 + lane * (compact ? 15 : 20), y = index * height + height / 2;
      coords.set(node.id, {x, y});
      const button = action('', () => open(node, button), 'obs-node ' + node.state);
      button.id = 'obs-point-' + node.id;
      button.dataset.node = node.id;
      button.setAttribute('aria-haspopup', 'dialog');
      const title = el('span', nodeTitle(node), 'obs-clip');
      if (!node.title && !node.name && !node.rule) title.classList.add('obs-ref');
      title.title = title.textContent;
      const copy = el('span', undefined, 'obs-node-copy');
      copy.append(el('strong', kindName(node.kind)), title);
      const state = el('span', node.state === 'proven' ? t('实证') : stateName(node.state), 'obs-state');
      state.title = stateName(node.state);
      button.append(copy, state);
      graph.append(button);
    }
    for (const edge of edges) {
      const a = coords.get(edge.source), b = coords.get(edge.target);
      if (!a || !b) continue;
      const offset = Math.sign(b.y - a.y) * 24;
      const d = Math.abs(b.y-a.y) === height
        ? `M${a.x} ${a.y}V${b.y-offset}Q${a.x} ${b.y} ${b.x} ${b.y}`
        : `M${a.x} ${a.y}q-7 0 -7 ${offset/2}V${b.y-offset/2}Q${a.x-7} ${b.y} ${b.x} ${b.y}`;
      const fresh = newEdges.has(edge.target);
      canvas.append(svg('path', {d, pathLength:1, class:'obs-edge' + (fresh ? ' obs-draw' : ''), 'data-edge':edge.kind}));
    }
    for (const node of visible) {
      const {x:cx, y:cy} = coords.get(node.id);
      const dot = svg('g', {class:node.state});
      if (['confirmed','proven'].includes(node.state)) dot.append(svg('circle', {cx, cy, r:8}));
      dot.append(svg('circle', {cx, cy, r:4.5, class:'obs-core'}));
      canvas.append(dot);
    }
    graph.append(canvas);
    box.append(graph);
    return box;
  }

  function repoMap(data, selection) {
    const box = el('div'), tabs = el('div', undefined, 'obs-layers'), summary = el('div', undefined, 'obs-layer-summary');
    const matrix = el('div', undefined, 'obs-matrix'), tree = el('div', undefined, 'obs-tree');
    const modules = data.modules || [];
    const keys = [['git_activity', t('Git 活动')], ['confirmed_defects', t('确认缺陷')],
      ['knowledge', t('已确认知识')], ['guardrails', t('确定性护栏')]];
    const cells = modules.map(group => {
      const folder = el('details'), heading = el('summary'), name = group.module === '.' ? t('根目录') : group.module;
      const tile = action('', () => {
        folder.open = true;
        heading.focus();
        heading.scrollIntoView({block:'center'});
      }, 'obs-tile');
      const value = el('b', '', 'obs-number'), total = el('code');
      tile.title = name;
      tile.append(el('span', name), value);
      heading.append(el('span', name), el('code', count(group.files.length) + ' ' + t('个文件')), total);
      folder.append(heading);
      matrix.append(tile);
      tree.append(folder);
      let selected;
      function files() {
        if (folder.open) selection.folders.add(group.module);
        else selection.folders.delete(group.module);
        if (!folder.open || folder.dataset.layer === selected) return;
        const entries = el('div');
        for (const file of group.files) {
          const row = el('div');
          row.append(el('code', file.path), el('code', selected ? count(file.layers[selected]) : '—'));
          entries.append(row);
        }
        folder.replaceChildren(heading, entries);
        folder.dataset.layer = selected;
      }
      folder.addEventListener('toggle', files);
      folder.open = selection.folders.has(group.module);
      return (layer, max) => {
        selected = layer;
        const score = layer && group.layers[layer];
        total.textContent = value.textContent = layer ? count(score) : '—';
        tile.dataset.heat = layer && max && score ? Math.ceil(score / max * 4) : 0;
        files();
      };
    });
    function select(key) {
      selection.layer = key;
      const layer = data.layers?.[key];
      for (const item of tabs.children) item.setAttribute('aria-pressed', String(item.dataset.layer === key));
      const available = layer?.available === true;
      const max = available ? modules.reduce((m, group) => Math.max(m, group.layers[key]), 0) : 0;
      summary.replaceChildren();
      if (available) {
        const scale = el('div', undefined, 'obs-scale');
        scale.append(el('span', t('路径计数')), metric(layer.count), el('span', t('低')));
        for (let i = 0; i <= 4; i++) {
          const swatch = el('i');
          swatch.dataset.heat = i;
          scale.append(swatch);
        }
        scale.append(el('span', t('高')), metric(max));
        summary.append(scale);
      } else {
        const reason = ({git_unavailable:t('无法读取本地 Git 历史。'), no_path_evidence:t('没有关联到文件路径的记录。')})[layer?.reason];
        const empty = note([t('暂无对应证据'), reason || layer?.reason].filter(Boolean).join(' · '));
        if (reason) empty.title = layer.reason;
        summary.append(empty);
      }
      for (const update of cells) update(available ? key : '', max);
    }
    for (const [key, label] of keys) {
      const button = action(label, () => select(key), 'obs-layer');
      button.dataset.layer = key;
      tabs.append(button);
    }
    box.append(tabs);
    if (data.repository_sha) {
      const version = el('code', data.repository_sha, 'obs-sha');
      if (Number.isInteger(data.git_commit_limit)) {
        version.append(el('span', ' · ' + t('最近 {n} 次本地提交').replace('{n}', count(data.git_commit_limit))));
      }
      box.append(version);
    }
    box.append(summary, matrix);
    if (modules.length) box.append(el('h2', t('模块与文件')), tree);
    select(selection.layer || 'git_activity');
    return box;
  }

  function trend(data, key = 'confirmed_adoptions', label = t('每周确认采纳')) {
    const panel = el('div', undefined, 'obs-trend');
    const windows = data.trend || [];
    const chart = drawing('0 0 220 64', 'obs-spark');
    const values = windows.map(w => w.maintenance?.[key]);
    const peak = Math.max(1, ...values.filter(Number.isFinite));
    const points = values.map((n, i) => [values.length === 1 ? 110 : 8 + i * 204 / (values.length - 1), 56 - 48 * n / peak]);
    const labels = el('div', undefined, 'obs-periods');
    for (const [i, window] of windows.entries()) {
      const date = scheduleStamp(window.start, displayTz).split(' ')[0].replace(/,$/, '');
      const label = measure(date, values[i]);
      label.title = stamp(window.start) + ' – ' + stamp(window.end);
      labels.append(label);
      if (!Number.isFinite(values[i])) continue;
      const [cx, cy] = points[i];
      if (i && Number.isFinite(values[i-1])) {
        chart.append(svg('path', {d:`M${points[i-1].join(' ')}L${cx} ${cy}`, class:'obs-trace'}));
      }
      chart.append(svg('circle', {cx, cy, r:4}));
    }
    const description = el('div');
    description.append(el('h3', label), labels);
    panel.append(description, values.some(Number.isFinite) ? chart : note(t('暂无趋势数据。')));
    return panel;
  }

  function distribution(attribution) {
    const box = el('section', undefined, 'obs-panel');
    const groups = [['direct_merge', t('直接采纳')], ['modified_merge', t('修改后采纳')],
      ['human_takeover', t('接手中')], ['rejected', t('拒绝')], ['reverted', t('回滚')], ['unknown', t('未知')]];
    const total = groups.reduce((n, [key]) => n + (attribution[key] || 0), 0);
    const bar = drawing('0 0 1000 12', 'obs-stack'), list = el('div', undefined, 'obs-distribution');
    let left = 0;
    for (const [key, label] of groups) {
      const value = attribution[key];
      if (total && value) {
        const width = 1000 * value / total;
        bar.append(svg('rect', {x:left, y:0, width, height:12, class:key}));
        left += width;
      }
      const item = measure(label, value);
      item.prepend(el('i', undefined, key));
      list.append(item);
    }
    box.append(el('h2', t('采纳归因')), total ? bar : note(t('本期没有可归因任务。')), list);
    return box;
  }

  function funnel(data) {
    const box = el('section', undefined, 'obs-panel');
    box.append(el('h2', t('自主发现与降噪')));
    if (!data) { box.append(note(t('暂无对应证据'))); return box; }
    const keys = [
      ['discovered', t('发现')], ['deduplicated', t('去重')], ['rediscovered', t('再次发现')],
      ['unique_tasks', t('独立任务')], ['deferred', t('暂缓')], ['filtered', t('过滤')],
      ['executed', t('执行')], ['confirmed_adoptions', t('确认采纳')],
      ['false_positive', t('误报')], ['unnecessary', t('没必要')]
    ];
    const max = Math.max(1, ...keys.map(([key]) => data[key]).filter(Number.isFinite));
    const widths = keys.map(([key]) => 300 * (data[key] || 0) / max);
    const rows = el('div', undefined, 'obs-funnel');
    const chart = drawing('0 0 300 ' + keys.length * 36, 'obs-funnel-chart');
    let previous;
    keys.forEach(([key, label], i) => {
      const width = widths[i], y = i * 36 + 10, x = (300 - width) / 2;
      if (['discovered','unique_tasks','executed','confirmed_adoptions'].includes(key)) {
        if (previous && data[key] != null) {
          const [a,b] = previous;
          chart.append(svg('path', {d:`M${a} ${b}H${300-a}L${300-x} ${y}H${x}Z`, class:'obs-neck'}));
        }
        previous = data[key] == null ? null : [x, y + 16];
      }
      if (width) chart.append(svg('rect', {x, y, width, height:16, rx:3, class:key}));
      rows.append(measure(label, data[key]));
    });
    rows.append(chart);
    box.append(rows, note(t('误报与没必要来自任务反馈，可能与上方阶段重叠。')));
    return box;
  }

  function value(data, selection) {
    const panel = el('div', undefined, 'obs-value'), current = data.maintenance;
    if (!current) return note(t('暂无对应证据'));
    const overview = el('section', undefined, 'obs-panel obs-wide');
    const stats = el('div', undefined, 'obs-stats'), cost = el('div', undefined, 'obs-measure');
    const price = current.usd_per_confirmed_adoption;
    const known = Number.isFinite(price) && !current.cost_reason && current.confirmed_adoptions > 0;
    cost.append(el('span', t('每次确认采纳成本')), el('b', known ? 'USD ' +
      price.toLocaleString(language, {maximumSignificantDigits:6}) : t('未知'), 'obs-number'));
    if (!known) cost.append(el('small', current.cost_reason === 'no_confirmed_adoption' ?
      t('本期尚无确认采纳') : t('调用价格记录不完整')));
    stats.append(measure(t('首次通过'), current.first_pass), measure(t('返工'), current.rework),
      measure(t('确认采纳'), current.confirmed_adoptions), cost);
    overview.append(el('h2', t('最近 7 天')), stats);
    const column = el('div', undefined, 'obs-column'), assets = el('section', undefined, 'obs-panel');
    const retained = data.cross_model_assets, weekly = data.learning;
    assets.append(el('h2', t('跨模型保留资产')), measure(t('已确认知识'), retained?.knowledge),
      measure(t('确定性护栏'), retained?.guardrails), el('h3', t('最近 7 天')),
      measure(t('新增经验'), weekly?.new), measure(t('实际使用'), weekly?.used),
      measure(t('编译护栏'), weekly?.compiled), measure(t('已阻止回归'), current.prevented_regressions));
    const spark = el('section', undefined, 'obs-panel');
    const picker = el('select'), plot = el('div');
    picker.setAttribute('aria-label',t('趋势指标'));
    const series = {confirmed_adoptions:t('每周确认采纳'), first_pass:t('每周首次通过'),
      rework:t('每周返工'), prevented_regressions:t('每周阻止回归')};
    for (const [key, label] of Object.entries(series)) {
      const option = el('option', label);
      option.value = key;
      picker.append(option);
    }
    picker.value = selection.metric || 'confirmed_adoptions';
    function plotSeries() {
      selection.metric = picker.value;
      plot.replaceChildren(trend(data, picker.value, t('按周比较')));
    }
    picker.addEventListener('change', plotSeries);
    plotSeries();
    spark.append(picker, plot);
    column.append(distribution(current.attribution || {}), spark, assets);
    panel.append(overview, column, funnel(current.funnel));
    return panel;
  }
  return {pipeline, lineage, repoMap, trend, value, measure, count, note, kindName, stateName, nodeTitle};
})();
