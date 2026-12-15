"use strict";
window.RSIExperience = (() => {
  const waiting = {
    dependency: "等待前置任务合并",
    backoff: "等待连接重试时间",
    paused: "项目已暂停",
    running: "等待当前任务结束",
    ready: "可开始",
    working_hours: "等待工作时段",
    capacity: "等待运行资源",
    resource_pressure: "等待磁盘或内存压力解除",
  };
  let liveTimer,
    liveBusy = false,
    lastDetail = "",
    liveFailures = 0,
    liveLastSuccess = 0,
    liveEnded = false,
    liveState = "",
    inboxBusy = false,
    inboxAt = 0;
  const queueSaves = new Map(), supplementSaves = new Map();
  let queueEditor, backoffRetry, liveRetryButton;
  let usageButton, maintenanceButton;
  const queueKey = task => JSON.stringify([task.project, task.id]);
  function queueEditorCurrent(editor) {
    return queueEditor === editor && $("detail-dialog").open &&
      projectId === editor.project && detailTask?.id === editor.task;
  }
  const notificationKey = "rsi-notifications:" + location.origin;
  function readSaved(key, fallback) {
    try {
      return JSON.parse(localStorage.getItem(key)) || fallback;
    } catch {
      return fallback;
    }
  }
  let seen = readSaved(notificationKey + ":seen", {});
  let seenInstance = '';
  // 唤醒条件是后端机器枚举；未知的枚举原样显示，不虚构解释。
  const wakeConditions = {
    inputs_policy_or_relevant_baseline_change: "输入、策略或相关代码变化后",
  };
  let notifyFailureToasted = false;
  const phaseNames = {preparation:'准备运行环境', implementation:'正在修改代码', review:'正在评审改动', acceptance:'验收设计', triage:'价值初筛'};
  function queueCopy(task) {
    return [
      t(waiting[task.wait_reason] || task.wait_reason),
      task.queue_position ? t("队列位置") + " " + task.queue_position : "",
      // 预约任务显示被授权的墙上时刻与它的时区；available 只是同一时刻的秒数。
      task.schedule ? t("已预约") + " " + scheduleStamp(task.schedule.at, task.schedule.timezone) + " · " + task.schedule.timezone : "",
      task.available > Date.now() / 1000 ? stamp(task.available) : "",
      task.dependency?.title || "",
      task.urgency ? t("紧急") : t("常规"),
    ]
      .filter(Boolean)
      .join(" · ");
  }
  function dialog(title) {
    const box = el("dialog", undefined, "experience-dialog"),
      heading = el("div", undefined, "dialog-heading"),
      previousFocus = document.activeElement;
    heading.append(
      el("h2", t(title)),
      action(t("关闭"), () => box.close(), "text-button"),
    );
    box.append(heading);
    box.addEventListener("close", () => {
      box.remove();
      previousFocus?.focus?.();
    });
    document.body.append(box);
    box.showModal();
    return box;
  }
  async function openTask(task, recordHistory = true) {
    stashSettings();
    stashGoalDraft();
    closeTaskDetail();
    projectId = task.project;
    localWrite("rsi-project", projectId);
    restoreGoalDraft();
    settingsBaseline = null;
    taskOffset = 0;
    showView("overview", recordHistory);
    const ticket = detailSequence, navigation = navigationSequence;
    const current = () => ticket === detailSequence && navigation === navigationSequence && projectId === task.project;
    await refresh();
    if (!current()) return;
    const metadata = await api('task?id='+encodeURIComponent(task.id)+'&project='+encodeURIComponent(task.project));
    if (current()) await showTask(metadata);
  }
  async function inbox() {
    const data = await api("attention"),
      box = dialog("所有项目待办");
    box.append(el("p", t("查看通知不会替你处理任务。"), "muted"));
    const notify = action(t("启用系统通知"), async () => {
      if (window.RSIDesktop) {
        localWrite(notificationKey, "true");
        toast(t("通知已启用"));
        return;
      }
      if (!("Notification" in window)) {
        toast(t("浏览器不支持系统通知"));
        return;
      }
      const result = await Notification.requestPermission();
      localWrite(
        notificationKey,
        JSON.stringify(result === "granted"),
      );
      toast(
        t(
          result === "granted"
            ? "通知已启用"
            : "通知未获授权，仍可在待办中处理。",
        ),
      );
    });
    box.append(
      notify,
      action(
        t("关闭系统通知"),
        () => {
          localWrite(notificationKey, "false");
          toast(t("系统通知已关闭"));
        },
        "text-button",
      ),
    );
    for (const task of data.tasks) {
      const row = el("article", undefined, "inbox-row"),
        project = data.projects.find((p) => p.id === task.project);
      row.append(
        el("small", project?.name || task.project),
        action(
          task.title,
          () => {
            box.close();
            return openTask(task);
          },
          "task-title",
        ),
        badge(task.display_state || task.state),
      );
      box.append(row);
    }
    if (!data.tasks.length) box.append(el("p", t("所有项目暂无待处理事项。")));
    if (data.pagination.has_more)
      box.append(el("p", t("仅显示最近一页，请进入各项目查看全部待办。")));
  }
  async function pollInbox() {
    if (inboxBusy || Date.now() - inboxAt < 15000) return;
    inboxBusy = true;
    try {
      const data = await api("attention");
      if (seenInstance !== data.instance) {
        if (seenInstance) localRemove(notificationKey + ':seen:' + seenInstance);
        localRemove(notificationKey + ':seen');
        seenInstance = data.instance;
        seen = readSaved(notificationKey + ':seen:' + seenInstance, {});
      } else {
        // 多标签页共用同一份记录：每批处理前都以 localStorage 最新值合并内存 seen，
        // 其他标签页已提醒过的状态变化不再重复弹窗。
        seen = { ...seen, ...readSaved(notificationKey + ':seen:' + seenInstance, {}) };
      }
      inboxAt = Date.now();
      $("attention-inbox").textContent =
        t("所有项目待办") + " · " + data.pagination.total;
      const attention = new Set([
        "awaiting_approval",
        "blocked",
        "failed",
        "insufficient_evidence",
        "interrupted",
        "expired",
        "merged",
        "completed",
        "regressed",
        "unverified_merge",
        "release_failed",
        "deploy_failed",
      ]);
      const next = {};
      let displayFailures = 0, displayed = 0;
      for (const task of data.notifications || []) {
        let result = {};
        try {
          result = JSON.parse(task.result || "{}");
        } catch {}
        const status = task.display_state || task.state,
          signature = JSON.stringify([
            task.run,
            status,
            result.failure?.code,
            result.failure?.detail,
            result.reason,
            result.feedback?.state,
            result.feedback?.head,
            result.automation?.release?.state,
            result.automation?.deploy?.state,
          ]);
        let displayFailed = false;
        if (
          seen[task.id] !== signature &&
          (attention.has(status) || status === "ci_failed") &&
          readSaved(notificationKey, false)
        ) {
          const body = t(statusNames[status] || status),
            title =
              "Adaptive RSI · " +
              (data.projects.find((p) => p.id === task.project)?.name || "");
          try {
            if (window.RSIDesktop)
              await window.RSIDesktop.invoke("notify", { title, body, task: task.id, project: task.project });
            else if (
              "Notification" in window &&
              Notification.permission === "granted"
            ) {
              const notification = new Notification(title, {
                body,
                tag: task.id,
              });
              notification.onclick = () => {
                window.focus();
                safe(() => openTask(task));
                notification.close();
              };
            } else {
              displayFailed = true;
              displayFailures++;
            }
          } catch {
            // 单条显示失败只跳过该条，同批其余提醒继续；不写入 seen，下一轮重试，
            // 构造器持续不可用（如 iOS PWA）时也不会永久静默。
            displayFailed = true;
            displayFailures++;
          }
        }
        if (displayFailed) continue;
        displayed++;
        next[task.id] = signature;
      }
      if (displayFailures) {
        if (!notifyFailureToasted) {
          notifyFailureToasted = true;
          toast(t("系统通知暂时无法显示，任务仍在待办列表中。"), true);
        }
      } else if (displayed) {
        notifyFailureToasted = false;
      }
      // 写盘前重读 localStorage 合并其他标签页的最新记录，缩小并写互相覆盖的窗口；
      // 本批观察到的条目触新（移到末尾），裁剪只逐出长期未再出现的任务，
      // 活跃待办不会因超过 5000 条被无变化逐出后重复弹窗。
      const persisted = readSaved(notificationKey + ':seen:' + seenInstance, {});
      const merged = { ...persisted };
      for (const [id, signature] of Object.entries(next)) {
        delete merged[id];
        merged[id] = signature;
      }
      seen = Object.fromEntries(Object.entries(merged).slice(-5000));
      localWrite(notificationKey + ':seen:' + seenInstance, JSON.stringify(seen));
    } catch {
    } finally {
      inboxBusy = false;
    }
  }
  function enhanceOutcome(outcome, data) {
    const result = data.result;
    if (result.evaluation?.criteria?.length) {
      const criteria = el("details");
      criteria.append(el("summary", t("验收标准与覆盖")));
      for (const [index, criterion] of result.evaluation.criteria.entries()) {
        const checks = (result.evaluation.coverage || []).filter(c => c.criteria?.includes(index)).map(c => c.name);
        criteria.append(el("p", (index + 1) + ". " + criterion + " · " + (checks.join(", ") || t("覆盖记录未知"))));
      }
      outcome.append(criteria);
    }
    if (data.state === "awaiting_approval" && data.ended) {
      const days = currentProject()?.config?.limits?.retention_days;
      if (days) outcome.append(el("p", t("候选清理时间") + " · " + stamp(data.ended + days * 86400), "muted"));
    }
    const checks = result.evaluation?.checks || {},
      before = checks.acceptance_baseline || [],
      after = checks.acceptance_candidate || [];
    if ((Array.isArray(before) && before.length) || (Array.isArray(after) && after.length)) {
      const checksByName = rows => {
        const byName = new Map();
        for (const check of Array.isArray(rows) ? rows : []) {
          if (typeof check?.name !== "string" || !check.name) continue;
          const group = byName.get(check.name) || [];
          group.push(check);
          byName.set(check.name, group);
        }
        return byName;
      };
      const baseline = checksByName(before), candidate = checksByName(after);
      const status = rows => {
        if (rows?.length !== 1) return t("未知");
        return t(rows[0].passed === true ? "通过" : rows[0].passed === false ? "未通过" : "未知");
      };
      const table = el("table", undefined, "evidence-table"),
        head = el("tr");
      for (const label of ["独立验收", "修改前", "修改后"])
        head.append(el("th", t(label)));
      table.append(head);
      for (const name of new Set([...baseline.keys(), ...candidate.keys()])) {
        const row = el("tr");
        row.append(el("td", name), el("td", status(baseline.get(name))), el("td", status(candidate.get(name))));
        table.append(row);
      }
      outcome.append(table);
    }
    for (const finding of result.review?.findings || []) {
      const card = el("div", undefined, "blocking-finding");
      card.append(
        el("strong", finding.title || t("评审问题")),
        el(
          "p",
          (finding.path || "") +
            ":" +
            finding.line +
            " · " +
            (finding.reason || ""),
        ),
        el("p", finding.suggestion || ""),
      );
      outcome.append(card);
    }
    if (data.risk_review_evidence_requests?.length) {
      const evidenceRequests = el("details");
      evidenceRequests.open = true;
      evidenceRequests.append(el("summary", t("高风险复审补证")));
      for (const request of data.risk_review_evidence_requests) {
        const card = el("div", undefined, "provider-card");
        if (request.area) card.append(el("strong", t(request.area)));
        if (request.title) card.append(el("p", request.title));
        if (request.path) card.append(el("p", request.path + (request.line ? ":" + request.line : "")));
        card.append(el("p", request.reason));
        if (request.suggestion) card.append(el("p", request.suggestion));
        evidenceRequests.append(card);
      }
      outcome.append(evidenceRequests);
    }
    if (data.phases?.length) {
      const timeline = el("details");
      timeline.append(el("summary", t("阶段耗时")));
      for (const phase of data.phases) {
        const seconds = Math.max(
          0,
          (phase.ended || Date.now() / 1000) - phase.started,
        );
        timeline.append(
          el(
            "p",
              t(phaseNames[phase.phase] || statusNames[phase.phase] || phase.phase) +
              " · " +
              Math.round(seconds) +
              " " +
              t("秒") +
              (phase.ended ? "" : " · " + t("进行中")),
          ),
        );
      }
      outcome.append(timeline);
    }
    if (!data.ended) {
      outcome.append(
        el(
          "p",
          t("显示的是已保存的检查点；模型输出和检查日志可能晚于实际执行。"),
          "muted",
        ),
      );
      const latest = data.stages?.at(-1)?.created || data.started;
      if (Date.now() / 1000 - latest > 180)
        outcome.append(
          el(
            "p",
            t(
              "暂时没有新检查点。可以检查模型连接和执行记录，或取消任务；系统不会因此跳过检查。",
            ),
            "muted",
          ),
        );
    }
    if (data.state === "expired")
      outcome.append(
        el(
          "p",
          t(
            data.result?.restore_invalidation?.reason ===
              "candidate_not_in_backup"
              ? "候选因从备份恢复而失效：数据库备份不包含候选文件，旧批准不能复用。请基于最新代码重新运行并重新批准。"
              : "候选文件已按保留策略清理。重试会基于最新代码重新检查，旧批准不能复用。",
          ),
          "muted",
        ),
      );
  }
  function renderTaskRecovery(node, recovery) {
    if (!node) return;
    const signature = JSON.stringify(recovery || null);
    if (node.dataset.recovery === signature) return;
    node.dataset.recovery = signature;
    node.hidden = !recovery?.latest_run;
    node.replaceChildren();
    if (node.hidden) return;
    const run = recovery.latest_run;
    const origins = {
      manual_retry: "手动重试", manual_scan: "手动发起巡检", scheduled_scan: "定时巡检",
      provider_retry: "供应商故障后重试", provider_cooldown: "供应商冷却后重试",
      budget_retry: "额度等待后重试", automatic_retry: "自动重试",
    };
    const stages = {
      planning: "判断价值", acceptance: "确定完成标准", implementation: "修改代码",
      evaluation: "运行检查", review: "代码评审", risk_review: "风险复审", validated_candidate: "已验证候选补丁",
    };
    const reasons = {
      input_signature_changed: "阶段输入签名已变化", reused_record_invalid: "历史记录无法通过验证",
      result_requires_rework: "历史结果需要重新处理", patch_hash_changed: "补丁校验值不一致",
      patch_replay_failed: "补丁无法应用到当前工作区",
    };
    const labels = {stage_reused: "已复用", stage_invalidated: "检查点已失效", stage_started: "本轮已开始执行"};
    const stageName = stage => t(stages[stage] || stage);
    node.append(el("h3", t("运行来源与阶段恢复")), el("p", t("最近一次运行来源") + " · " +
      t(origins[run.origin] || sourceNames[run.origin] || run.origin || "历史运行来源未记录") + " · " + run.id));
    if (recovery.pending) node.append(el("p", t("待重新验证，阶段恢复结果以新运行记录为准。"), "muted"));
    const events = recovery.events || [];
    const first = events.find(event => event.kind === "stage_started");
    if (first) node.append(el("p", t("本轮实际执行起点") + " · " + stageName(first.stage)));
    if (events.length) {
      const list = el("ul");
      for (const event of events) {
        const source = event.from_run || event.checkpoint || event.from_checkpoint;
        const parts = [stageName(event.stage), t(labels[event.kind] || event.kind)];
        if (event.reason) parts.push(t(reasons[event.reason] || event.reason));
        if (source) parts.push(t("来源") + " " + source);
        if (event.error) parts.push(event.error);
        list.append(el("li", parts.join(" · ")));
      }
      node.append(list);
    }
    if (recovery.checkpoints?.length) {
      const details = el("details"), list = el("ul");
      details.append(el("summary", t("最近两次运行的检查点")));
      for (const checkpoint of recovery.checkpoints)
        list.append(el("li", stageName(checkpoint.stage) + " · " + checkpoint.run + " · " + stamp(checkpoint.created)));
      details.append(list);
      node.append(details);
    }
  }
  async function taskControls(task, body, ticket, queueDraft, editor) {
    const project = projectId, baselineVersion = editor.version, retryKey = taskRetryKey(task);
    const sameRuntime = () => taskRetryKey(task) === retryKey;
    const current = () => projectId === project && ticket === detailSequence && body.isConnected && sameRuntime();
    async function refreshTaskDetail() {
      await refresh();
      if (!current()) return;
      const updated = await api("task?id=" + encodeURIComponent(task.id) + "&project=" + encodeURIComponent(task.project));
      if (current()) await showTask(updated);
    }
    const retryAtRead = taskRetries.get(retryKey);
    const metadata = await api(
      "task?id=" +
        encodeURIComponent(task.id) +
        "&project=" +
        encodeURIComponent(task.project),
    );
    if (!current()) return;
    const controls = el("section", undefined, "task-controls");
    const recovery = el("section");
    recovery.id = "task-recovery";
    renderTaskRecovery(recovery, metadata.recovery);
    controls.append(recovery);
    if (metadata.revision_pending)
      controls.append(el("p", t("补充已收到，将在当前阶段结束后带入下一轮。"), "muted"));
    const waitReason = metadata.wait_reason || task.wait_reason ||
      (["queued", "blocked", "deferred", "waiting_budget", "interrupted"].includes(metadata.state) && currentProject()?.paused ? "paused" : null);
    if (waitReason) controls.append(el("p", t(waiting[waitReason] || waitReason), "task-wait-context"));
    if (waitReason === "paused") controls.append(action(t("返回工作台"), () => {closeTaskDetail();showView("overview");}, "text-button"));
    if(['queued','blocked','deferred','waiting_budget','interrupted'].includes(metadata.state)){
      const causes=el('details'),content=el('div'),reload=el('button',t('刷新阻塞原因'),'text-button');reload.type='button';
      causes.append(el('summary',t('为什么还没开始')),content,reload);controls.append(causes);let loading=false;
      async function loadCauses(){
        if(loading||!current())return;loading=true;reload.disabled=true;
        try{
          const report=await api('task-blockers?project='+encodeURIComponent(task.project)+'&id='+encodeURIComponent(task.id));
          if(!current()||!causes.isConnected)return;content.replaceChildren();
          const labels={needs_review:'需要人工处理',backoff:'等待连接重试时间',dependency:'等待前置任务合并',awaiting_merge:'等待前置任务合并',invalid_dependency:'前置任务缺失或属于其他项目',omitted_dependency:'更多前置原因未展开',paused:'项目已暂停',running:'等待当前任务结束',capacity:'等待运行资源',working_hours:'等待工作时段',resource_pressure:'等待磁盘或内存压力解除',update_in_progress:'软件更新中',project_import:'项目导入中'};
          const describe=reason=>t(labels[reason.code]||reason.code)+(reason.until?' · '+stamp(reason.until):'');
          for(const reason of report.shared_reasons)content.append(el('p',describe(reason)));
          const nodes=new Map(report.nodes.map(node=>[node.id,node]));
          for(const node of report.nodes){
            const reasons=node.reasons.map(describe);
            if(reasons.length)content.append(el('p',(node.title||node.id)+' · '+reasons.join(' · ')));
            for(const edge of report.edges.filter(edge=>edge.task===node.id)){
              const parent=nodes.get(edge.dependency);content.append(el('p',(node.title||node.id)+' → '+(parent?.title||edge.dependency),'muted'));
            }
          }
          if(!report.shared_reasons.length&&!report.nodes.some(node=>node.reasons.length))content.append(el('p',t('当前未发现阻塞原因，等待调度器领取。')));
          if(report.truncated)content.append(el('p',t('原因链超过展示上限；尚有原因未展开，不能据此认定已全部解除。'),'form-error'));
          content.append(el('p',t('检查时间')+' · '+stamp(report.checked_at),'muted'));
        }finally{loading=false;reload.disabled=false;}
      }
      causes.addEventListener('toggle',()=>{if(causes.open)safe(loadCauses);});reload.onclick=()=>safe(loadCauses);
    }
    controls.append(el("h3", t("下一步")));
    const inBackoff = metadata.state === "queued" && Number(metadata.available) > Date.now() / 1000;
    const canRecheck = [
      "failed", "blocked", "waiting_budget", "interrupted", "expired",
      "insufficient_evidence", "deferred", "rejected", "cancelled", "obsolete",
    ].includes(metadata.state);
    // A metadata read started during a write may still describe the old retryable state.
    const showRetry = !metadata.settlement && !retryAtRead?.accepted && !body.querySelector?.(".sensitive-review");
    const version = metadata.task_revision ? {expected_run_id:metadata.expected_run_id, task_revision:metadata.task_revision} : {};
    if (metadata.settlement) controls.append(settlementControls(metadata, current, refreshTaskDetail));
    if (showRetry && metadata.project_paused && !task.source.startsWith("system_") && (canRecheck || metadata.state === "queued"))
      controls.append(taskRetryButton(task, singleTaskRetryButtons, t("仅重试此任务"), {task: task.id, run_once:true, ...version}, current, refreshTaskDetail));
    if (showRetry && (canRecheck || inBackoff)) {
      const retry = taskRetryButton(task, detailTaskRetryButtons,
        canRecheck ? t("基于当前输入重新检查") : t("立即重试"), {task: task.id, ...version}, current, async () => {
          try {
            await refreshTaskDetail();
          } catch {
            if (!current()) return;
            toast(t("已安排重试"));
            liveFailures += 1;
            liveNotice();
          }
        });
      if (inBackoff) backoffRetry = retry;
      controls.append(retry);
    }
    if (
      [
        "queued",
        "planning",
        "executing",
        "evaluating",
        "awaiting_approval",
        "deferred",
        "blocked",
        "failed",
        "insufficient_evidence",
        "rejected",
        "interrupted",
        "expired",
        "cancelled",
        "obsolete",
      ].includes(metadata.state) &&
      !task.source.startsWith("system_") && !metadata.settlement
    ) {
      const supplement = el("details", undefined, "task-supplement-editor"),
        form = el("form"),
        label = el("label", t("补充需求（保留在当前任务）")),
        input = el("textarea");
      supplement.append(el("summary", t("补充需求（保留在当前任务）")));
      input.rows = 3;
      input.maxLength = 10000;
      // 空白补充由下面的显式校验拦下；HTML required 会放过纯空白并产生未本地化的原生提示。
      input.setAttribute("aria-required", "true");
      label.append(input);
      const reasonLabel = el("label", t("干预原因（可选，保留原文）")), reason = el("textarea");
      reason.rows = 2;reason.maxLength = 2000;reasonLabel.append(reason);
      const fields = {'task-supplement': input, 'task-reason': reason};
      for (const [kind, field] of Object.entries(fields)) {
        field.value = draftStore.get(kind, task.id) || '';
        field.addEventListener('input', () => {
          if (!current()) return;
          supplementSaves.get(retryKey)?.edited.add(kind);
          draftStore.set(kind, task.id, field.value);
        });
      }
      supplement.open = !!(input.value || reason.value);
      const submit = el("button", t("保存补充并重新评估"), "button");
      submit.type = "submit";
      const formView = {
        clear(kind, value) {
          if (current() && fields[kind].value === value) fields[kind].value = '';
        },
        unlock() { submit.disabled = false; },
      };
      const pending = supplementSaves.get(retryKey);
      if (pending) {
        pending.view = formView;
        submit.disabled = true;
      }
      form.append(label, reasonLabel, submit);
      form.onsubmit = (event) => {
        event.preventDefault();
        if (!current() || supplementSaves.has(retryKey)) return;
        safe(async () => {
          const value = input.value, submittedReason = reason.value;
          if (!value.trim()) throw Error(t("补充需求不能为空，请输入需要保留或补充的要求。"));
          const save = {edited: new Set(), view: formView};
          supplementSaves.set(retryKey, save);
          submit.disabled = true;
          try {
            let receipt;
            try {
              receipt = await api("task/revise", {
                task: task.id,
                ...version,
                supplement: value,
                reason: submittedReason,
              });
            } catch (error) {
              if (current()) throw error;
              return;
            }
            // draftStore resolves its namespace against the active runtime at each call.
            if (!sameRuntime()) return;
            for (const [kind, submitted] of [['task-supplement', value], ['task-reason', submittedReason]]) {
              if (save.edited.has(kind)) continue;
              if (draftStore.get(kind, task.id) === submitted) draftStore.remove(kind, task.id);
              save.view.clear(kind, submitted);
            }
            if (!current()) return;
            toast(t(receipt.pending ? "补充已收到，将在当前阶段结束后带入下一轮。" : "补充已保存，将重新评估。"));
            try {
              await refreshTaskDetail();
            } catch {
              if (!current()) return;
              liveFailures += 1;
              liveNotice();
            }
          } finally {
            supplementSaves.delete(retryKey);
            save.view.unlock();
          }
        }, form);
      };
      supplement.append(form);
      controls.append(supplement);
    }
    if (["queued", "deferred", "blocked"].includes(metadata.state)) {
      const queue = el("details", undefined, "task-queue-editor"),
        form = el("form"),
        label = el("label", t("前置任务（合并后再开始）")),
        select = el("select"),
        none = el("option", t("无前置任务"));
      none.value = "";
      select.multiple = true;select.size = 6;
      select.append(none);
      const selection = () => [...select.selectedOptions].map(option => option.value).filter(Boolean).sort();
      const choose = values => {for (const option of select.options) option.selected = values.includes(option.value);};
      if (!editor.baseline || (!queueSaves.has(editor.key) && editor.version === baselineVersion))
        editor.baseline = {dependencies: (metadata.dependencies || (metadata.dependency ? [metadata.dependency] : [])).map(parent => parent.dependency).sort(), urgency: !!metadata.urgency};
      queueDraft = readQueueDraft();
      queue.open = !!queueDraft && Object.keys(queueDraft).length > 0;
      queue.append(el("summary", t("排队设置")));
      const dependencies = editor.baseline.dependencies;
      const pager = el("div", undefined, "task-pagination"),
        pageNote = el("span");
      pageNote.setAttribute("aria-live", "polite");
      let offset = 0, hasMore = false, loading = false;
      const previous = action(t("上一页"), () => loadCandidates(Math.max(0, offset - 200)), "text-button"),
        next = action(t("下一页"), () => loadCandidates(offset + 200), "text-button");
      previous.type = next.type = "button";
      pager.append(previous, pageNote, next);
      function pagingState() {
        previous.disabled = loading || offset === 0;
        next.disabled = loading || !hasMore;
      }
      async function loadCandidates(requestedOffset) {
        if (!current() || loading) return;
        loading = true;
        pagingState();
        try {
          const candidates = await api(
            "state?project=" + encodeURIComponent(task.project) +
            "&limit=200&offset=" + requestedOffset + "&filter=all&system=false&sections=core",
          );
          if (!current()) return;
          // Read at response time so edits made while a page loads remain selected.
          const selected = selection(), pinned = new Map();
          for (const option of select.children)
            if (option.value && [...dependencies, ...selected].includes(option.value))
              pinned.set(option.value, {id: option.value, title: option.textContent});
          const choices = new Map(pinned);
          for (const other of candidates.tasks || [])
            if (other.id !== task.id) choices.set(other.id, other);
          select.replaceChildren(none);
          for (const other of choices.values()) {
            const option = el("option", other.title);
            option.value = other.id;
            select.append(option);
          }
          choose(selected);
          offset = requestedOffset;
          hasMore = !!candidates.pagination?.has_more;
          pageNote.textContent = t("前置任务候选页") + " " + (offset / 200 + 1);
        } finally {
          loading = false;
          if (current()) pagingState();
        }
      }
      // Seed saved/draft selections before loading, including an off-page parent.
      for (const id of new Set([...dependencies, ...(queueDraft?.dependencies || (queueDraft?.dependency ? [queueDraft.dependency] : []))])) {
        if (!id) continue;
        const option = el("option", id);
        option.value = id;
        select.append(option);
      }
      choose(queueDraft?.dependencies || (queueDraft?.dependency ? [queueDraft.dependency] : dependencies));
      // Resolve seed titles once; subsequent pages pin only the saved and selected parent.
      for (const option of [...select.children]) {
        if (!option.value) continue;
        try {
          const parent = await api("task?id=" + encodeURIComponent(option.value) + "&project=" + encodeURIComponent(task.project));
          if (!current()) return;
          option.textContent = parent.title;
        } catch {
          // 已删除或跨项目的前置任务不可解析；保留原始 id 让用户看到并手动移除，
          // 不能静默丢弃保存过的依赖。
        }
      }
      await loadCandidates(0);
      if (!current()) return;
      label.append(select);
      const urgencyLabel = el("label", t("优先处理")),
        urgency = el("input");
      urgency.type = "checkbox";
      urgency.checked = queueDraft?.urgency ?? editor.baseline.urgency;
      editor.read = () => ({dependencies: selection(), urgency: urgency.checked});
      urgencyLabel.prepend(urgency);
      const submit = el("button", t("保存排队设置"), "button");
      submit.type = "submit";
      editor.submit = submit;
      submit.disabled = queueSaves.has(editor.key);
      form.append(label, urgencyLabel, submit, pager, el("p", t("可选择多个前置任务；全部合并后再开始。")));
      form.onsubmit = (event) => {
        event.preventDefault();
        safe(async () => {
          if (!current() || queueSaves.has(editor.key)) return;
          const parents = selection(), submitted = {task: task.id, ...(parents.length > 1 ? {dependencies: parents} : {dependency: parents[0] || null}), urgency: urgency.checked ? 1 : 0};
          const ownsFeedback = () => sameRuntime() && queueEditorCurrent(editor);
          queueSaves.set(editor.key, submitted);
          submit.disabled = true;
          try {
            try {
              await api("task/schedule", submitted);
            } catch (error) {
              if (ownsFeedback()) throw error;
              return;
            }
            if (!sameRuntime()) return;
            // Rebase even if this form was rebuilt. Its editor still owns newer edits.
            editor.baseline = {dependencies: parents, urgency: !!submitted.urgency};
            editor.version++;
            // A closed and reopened view owns a different editor for the same task.
            if (queueEditor && queueEditor !== editor && queueEditor.key === editor.key) {
              queueEditor.baseline = {dependencies: parents, urgency: !!submitted.urgency};
              queueEditor.version++;
            }
            if (!ownsFeedback()) return;
            toast(t("排队设置已保存"));
            try {
              await refresh();
            } catch {
              if (!ownsFeedback()) return;
              liveFailures += 1;
              liveNotice();
            }
          } finally {
            queueSaves.delete(editor.key);
            if (queueEditor?.key === editor.key && queueEditor.submit)
              queueEditor.submit.disabled = false;
          }
        }, form);
      };
      queue.append(form);
      controls.append(queue);
    }
    if (metadata.decision) {
      const rejected = metadata.state === "rejected";
      let record = {};
      try {
        record = JSON.parse(metadata.decision.data) || {};
      } catch {}
      const decision = el("details");
      decision.open = ["deferred", "rejected"].includes(metadata.state);
      decision.append(el("summary", t(rejected ? "不采纳理由" : "暂缓决定与唤醒条件")));
      if (record.reason) decision.append(el("p", record.reason));
      if (record.base) {
        const baseline = el("p", t("基线") + " · " + String(record.base).slice(0, 7), "muted");
        baseline.title = record.base;
        decision.append(baseline);
      }
      if (record.wake_condition)
        decision.append(
          el("p", t("唤醒条件") + " · " + t(wakeConditions[record.wake_condition] || record.wake_condition), "muted"),
        );
      const raw = el("details", undefined, "review-report");
      raw.append(el("summary", t("原始记录")), el("pre", JSON.stringify(record, null, 2)));
      decision.append(raw);
      decision.append(
        el(
          "p",
          t(
            rejected
              ? "不采纳的任务需手动重新考虑；可通过重试或补充需求重新评估。"
              : "输入、策略或相关代码变化后重新评估，也可手动补充需求。",
          ),
          "muted",
        ),
      );
      controls.append(decision);
    }
    if (metadata.revisions?.length) {
      const revisions = el("details");
      revisions.append(el("summary", t("需求修订记录")));
      function appendRevisions(items) {
        for (const revision of items) {
          const item = el("details");
          const summary = el("summary", stamp(revision.created) + " · " + revision.supplement);
          const status = el("div", undefined, "muted");
          status.setAttribute("role", "status");
          const content = el("div");
          const retry = action(t("重试加载修订详情"), loadRevision, "text-button");
          retry.hidden = true;
          item.append(summary, status, content, retry);
          let loaded = false, loading = false;
          const active = () => current() && item.isConnected;
          async function loadRevision() {
            if (!item.open || loaded || loading || !active()) return;
            loading = true;
            retry.setAttribute("aria-disabled", "true");
            status.textContent = "";
            status.className = "muted";
            const timer = setTimeout(() => {
              if (active()) status.textContent = t("正在加载修订详情…");
            }, 350);
            try {
              const detail = await api("task-revision?id=" + encodeURIComponent(revision.id) + "&project=" + encodeURIComponent(task.project), undefined, {current: active});
              if (!active()) return;
              if (!detail.snapshot_available) content.append(el("p", t("旧修订缺少修改后快照，保留原始补充记录。")));
              else {
                content.append(el("p", t("旧候选已失效，后续运行将重新验证。")));
                if (detail.diff !== null) content.append(el("pre", detail.diff));
                else content.append(el("p", t("差异行数较多，请对照完整的修改前后内容。")));
                for (const [label, value] of [["修改前需求", detail.previous_body], ["修改后需求", detail.after_body]]) {
                  const raw = el("details");raw.append(el("summary", t(label)), el("pre", value));content.append(raw);
                }
              }
              loaded = true;
              status.className = "sr-only";
              status.textContent = t("修订详情已加载。");
              if (document.activeElement === retry) summary.focus();
              retry.hidden = true;
            } catch {
              if (!active()) return;
              status.className = "form-error";
              status.textContent = t("修订详情加载失败。");
              retry.hidden = false;
            } finally {
              clearTimeout(timer);
              loading = false;
              if (active()) retry.removeAttribute("aria-disabled");
            }
          }
          item.addEventListener("toggle", () => {
            if (retry.hidden) void loadRevision();
          });
          revisions.append(item);
        }
      }
      appendRevisions(metadata.revisions);
      let revisionBefore = metadata.revisions_next_before, revisionsLoading = false;
      const moreRevisions = el("button", t("加载更多修订"), "text-button");moreRevisions.type = "button";
      moreRevisions.hidden = !metadata.revisions_has_more;
      moreRevisions.onclick = () => safe(async () => {
        if (revisionsLoading || !revisionBefore || !current()) return;
        revisionsLoading = true;moreRevisions.disabled = true;
        try {
          const data = await api("task-revisions?id=" + encodeURIComponent(task.id) + "&project=" + encodeURIComponent(task.project) + "&before=" + revisionBefore);
          if (!current()) return;
          appendRevisions(data.revisions);revisionBefore = data.next_before;
          moreRevisions.hidden = !data.has_more;revisions.append(moreRevisions);
        } finally {revisionsLoading = false;moreRevisions.disabled = false;}
      });
      revisions.append(moreRevisions);
      controls.append(revisions);
    }
    const lineage = metadata.group_lineage;
    if (lineage?.groups?.length || lineage?.members?.length) {
      const section = el("details");section.append(el("summary", t("任务组关联与成果")),
        el("p", t("分组整体状态不代表每条原始要求均有独立验收证据。")));
      const related = (item) => {
        const card = el("div");card.append(el("p", item.title + " · " + t(statusNames[item.state] || item.state)));
        if (item.latest_run?.summary) card.append(el("p", item.latest_run.summary));
        const button = el("button", t("查看关联任务"), "text-button");button.type = "button";
        button.onclick = () => safe(async () => {const target = await api("task?id=" + encodeURIComponent(item.id) + "&project=" + encodeURIComponent(task.project));if (current()) await showTask(target);});
        card.append(button);return card;
      };
      const groupRows = el("div");section.append(groupRows);
      for (const group of lineage.groups || []) groupRows.append(related(group));
      let groupBefore = lineage.next_before, groupsLoading = false;
      const moreGroups = el("button", t("加载更多"), "text-button");moreGroups.type = "button";
      moreGroups.hidden = !lineage.groups_truncated;
      moreGroups.onclick = () => safe(async () => {
        if (groupsLoading || !groupBefore || !current()) return;
        groupsLoading = true;moreGroups.disabled = true;
        try {
          const data = await api("task-groups?id=" + encodeURIComponent(task.id) + "&project=" + encodeURIComponent(task.project) + "&before=" + groupBefore);
          if (!current()) return;
          for (const group of data.groups) groupRows.append(related(group));
          groupBefore = data.next_before;moreGroups.hidden = !data.groups_truncated;
        } finally {groupsLoading = false;moreGroups.disabled = false;}
      });section.append(moreGroups);
      if (lineage.members?.length) section.append(el("h4", t("来源任务")));
      for (const member of lineage.members || []) section.append(related(member));
      controls.append(section);
    }
    const interventions = el("details"), entries = [], historyRows = el("div"),
      more = el("button", t("加载更多"), "text-button"), download = el("button", t("导出已加载的干预记录"), "text-button");
    interventions.append(el("summary", t("人工干预记录")), historyRows, more, download);
    more.type = download.type = "button";more.hidden = true;download.disabled = true;
    let historyLoading = false, historyLoaded = false, historyBefore = null, historyMore = false;
    async function loadInterventions() {
      if (historyLoading || !current()) return;
      historyLoading = true;more.disabled = true;
      try {
        const data = await api("task-interventions?id=" + encodeURIComponent(task.id) + "&project=" + encodeURIComponent(task.project) + (historyBefore ? "&before=" + historyBefore : ""));
        if (!current()) return;
        entries.push(...data.entries);historyBefore = data.next_before;historyMore = data.has_more;historyLoaded = true;
        for (const event of data.entries) {
          const names = {manual_retry: t("重试"), cancelled: t("取消任务"), requirements_revised: t("补充需求（保留在当前任务）"), queue_settings: t("保存排队设置"), delivery_approved: t("批准推送并创建 PR")};
          const row = el("details");row.append(el("summary", stamp(event.created) + " · " + (names[event.kind] || event.kind)));
          if (typeof event.data.reason === "string" && event.data.reason) row.append(el("p", event.data.reason));
          row.append(el("pre", JSON.stringify(event.data, null, 2)));historyRows.append(row);
        }
        more.hidden = !historyMore;download.disabled = false;
      } finally {historyLoading = false;more.disabled = false;}
    }
    interventions.addEventListener("toggle", () => {if (interventions.open && !historyLoaded) safe(loadInterventions);});
    more.onclick = () => safe(loadInterventions);
    download.onclick = () => {
      const data = {format: 1, task: task.id, project: task.project, entries, complete: !historyMore, next_before: historyBefore},
        url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], {type: "application/json"})), link = el("a");
      link.href = url;link.download = "adaptive-rsi-interventions.json";link.click();setTimeout(() => URL.revokeObjectURL(url), 1000);
    };
    controls.append(interventions);
    const anchor = body.querySelector('.task-requirements')?.nextSibling || body.querySelector('.detail-section');
    if (anchor) body.insertBefore(controls, anchor);else body.append(controls);
  }
  function readQueueDraft() {
    if (!queueEditor || !queueEditorCurrent(queueEditor)) return;
    const values = queueEditor.read?.();
    if (!values) return queueEditor.draft;
    if (queueSaves.has(queueEditor.key)) return values;
    return Object.fromEntries(Object.entries(values).filter(([key, value]) => JSON.stringify(value) !== JSON.stringify(queueEditor.baseline[key])));
  }
  function taskOpened(task, queueDraft) {
    const key = queueKey(task);
    detailTaskRetryButtons.clear();singleTaskRetryButtons.clear();
    if (queueEditor?.key !== key)
      queueEditor = {key, project: task.project, task: task.id, version: 0};
    queueEditor.draft = queueDraft;
    queueEditor.read = null;
    queueEditor.submit = null;
    clearTimeout(liveTimer);
    lastDetail = "";
    backoffRetry = null;
    liveFailures = 0;
    liveLastSuccess = Date.now();
    liveEnded = false;
    liveState = task.state || "";
    liveNotice();
    if (location.href && typeof URL === "function") {
      const route = new URLSearchParams(String(location.hash || '').replace(/^#/, ''));
      route.set('project', task.project);route.set('task', task.id);route.set('view', view);
      try {
        const url = new URL(location.href);
        url.hash = route.toString();
        history.replaceState(null, "", url);
      } catch {}
    }
    const ticket = detailSequence;
    safe(() => taskControls(task, $("detail-body"), ticket, queueDraft, queueEditor));
    liveTimer = setTimeout(liveDetail, 5000);
  }
  function detailsSnapshot(root) {
    const key = node => {
      const labels = [];
      for (let item=node; item && item!==root; item=item.parentElement) {
        if (item.tagName==='DETAILS') labels.unshift(item.querySelector(':scope > summary')?.textContent || '');
      }
      return labels.join('\n');
    };
    const values = new Map([...root.querySelectorAll('details')].map(node => [key(node), node.open]));
    return target => {
      for (const detail of target.querySelectorAll('details')) {
        const saved = values.get(key(detail));
        if (saved !== undefined) detail.open = saved;
      }
    };
  }
  function liveStatusNode() {
    let node = document.getElementById("detail-live-status");
    if (!node) {
      node = el("p", undefined, "form-error");
      node.id = "detail-live-status";
      node.setAttribute("role", "status");
      const dialog = document.getElementById("detail-dialog");
      const body = document.getElementById("detail-body");
      if (dialog && body) dialog.insertBefore(node, body);
      else dialog?.append(node);
    }
    return node;
  }
  function liveNotice() {
    const node = liveStatusNode();
    if (!liveFailures) {
      liveRetryButton = null;
      node.hidden = true;
      node.replaceChildren();
      return;
    }
    const copy = liveLastSuccess
      ? t("实时刷新中断 · 上次成功更新 {time}。详情可能不是最新，可立即重试。").replace("{time}", stamp(liveLastSuccess / 1000))
      : t("实时刷新中断 · 尚未成功更新。详情可能不是最新，可立即重试。");
    const retry = action(t("重试"), () => {
      if (retry === liveRetryButton) return liveDetail();
    }, "text-button");
    retry.disabled = liveBusy;
    liveRetryButton = retry;
    node.replaceChildren(document.createTextNode(copy), retry);
    node.hidden = false;
  }
  // 隐藏页面或连续失败时退避；已结束的稳定交付仍保留 10 秒轮询，交付状态与价值反馈可以继续变化。
  function liveDelay() {
    const hidden = document.visibilityState === "hidden";
    if (liveFailures) return Math.min(120000, (hidden ? 60000 : 5000) * 2 ** Math.min(4, liveFailures - 1));
    if (hidden) return 60000;
    return liveEnded && ["merged", "completed", "verified", "regressed", "unverified_merge", "cancelled", "obsolete"].includes(liveState) ? 10000 : 5000;
  }
  async function liveDetail() {
    if (liveBusy || !detailTask || !$("detail-dialog").open) return;
    liveBusy = true;
    clearTimeout(liveTimer);
    if (liveRetryButton) liveRetryButton.disabled = true;
    const task = detailTask,
      ticket = detailSequence;
    const current = () => ticket === detailSequence && projectId === task.project && $("detail-dialog").open;
    try {
      const metadata = await api(
        "task?id=" + task.id + "&project=" + task.project,
      );
      if (!current()) return;
      if (metadata?.id !== task.id || metadata.project !== task.project ||
          typeof metadata.title !== "string" || typeof metadata.state !== "string")
        throw Error("Invalid live task metadata");
      liveState = metadata.state || liveState;
      renderTaskRecovery($("task-recovery"), metadata.recovery);
      // Issue sync may revise title, body or evidence while the task stays queued.
      // Rebuild only when the visible input changed so unchanged polls keep drafts and DOM.
      if (backoffRetry && !(metadata.state === "queued" && Number(metadata.available) > Date.now() / 1000)) {
        backoffRetry.remove();
        backoffRetry = null;
      }
      const snapshot = task => JSON.stringify([task.state, task.title, task.body, task.evidence, task.updated, task.available, task.inspection_observations?.[0]?.observed]);
      if (snapshot(metadata) !== snapshot(task)) {
        const scroll = $("detail-dialog").scrollTop, restore = detailsSnapshot($("detail-body"));
        const queueDraft = readQueueDraft();
        await showTask(metadata, restore, queueDraft);
        if (detailSequence === ticket + 1 && projectId === task.project && $("detail-dialog").open) {
          restore($("detail-body"));
          $("detail-dialog").scrollTop = scroll;
        }
        return;
      }
      const page = await api(
        "task-runs?task=" + task.id + "&project=" + task.project + "&limit=50",
      );
      if (!current()) return;
      // `/api/task-runs` returns a page envelope; keep accepting the old bare array.
      const history = Array.isArray(page) ? page : page?.runs;
      if (!Array.isArray(history) || (history.length && !history[0]?.id))
        throw Error("Invalid live task history");
      const latest = history[0];
      if (latest) {
        const data = await api("run?id=" + latest.id);
        if (!current()) return;
        if (!data?.result || typeof data.result !== "object" || Array.isArray(data.result))
          throw Error("Invalid live run result");
        liveEnded = data.ended != null;
        const signature = JSON.stringify([
          latest.id,
          data.state,
          data.result,
          data.evidence_summary,
          data.stages,
          data.phases,
          data.phases?.some(phase => !phase.ended) ? Math.floor(Date.now() / 5000) : null,
        ]);
        const previous = $("live-task-outcome");
        if (previous?.dataset?.review && previous.dataset.review !== candidateIdentity(data)) {
          await showTask(metadata, detailsSnapshot($("detail-body")), readQueueDraft());
          return;
        }
        // A periodic refresh must not replace the form while the same patch is being reviewed.
        if (signature !== lastDetail && previous && !previous.querySelector(".sensitive-review")) {
          const scroll = $("detail-dialog").scrollTop;
          const restore = detailsSnapshot(previous);
          const outcome = taskOutcome(data);
          outcome.id = "live-task-outcome";
          enhanceOutcome(outcome, data);
          previous.replaceWith(outcome);
          await renderReleaseOutcome(outcome, data, task.project);
          if (!current()) return;
          restore(outcome);
          $("detail-dialog").scrollTop = scroll;
          lastDetail = signature;
        }
      }
      liveFailures = 0;
      liveLastSuccess = Date.now();
      liveNotice();
    } catch {
      if (current()) {
        liveFailures += 1;
        liveNotice();
      }
    } finally {
      liveBusy = false;
      if (liveRetryButton) liveRetryButton.disabled = false;
      if (detailTask && $("detail-dialog").open) {
        clearTimeout(liveTimer);
        liveTimer = setTimeout(liveDetail, liveDelay());
      }
    }
  }
  async function loadDiff(run, review) {
    if (!review) review = (await api("run?id=" + encodeURIComponent(run))).candidate_review;
    if (!review?.revision || review.run_id !== run) throw Error(t("候选版本已变化，请重新加载并审阅补丁。"));
    const query = "?id=" + encodeURIComponent(run) + "&revision=" + encodeURIComponent(review.revision);
    const [patch, files] = await Promise.all([
      sendApi("patch" + query, undefined, undefined, {text: true}),
      api("diff-files" + query),
    ]);
    if (!patch.trim() || !Array.isArray(files) || (review.patch_hash && (!files.length ||
        await goalContentDigest(patch.endsWith("\n") ? patch.slice(0,-1) : patch) !== review.patch_hash)))
      throw Error(t("补丁与封存证据不符，请重新加载并核对候选。"));
    return {patch, files};
  }

  async function showDiff(run, review) {
    const {patch, files} = await loadDiff(run, review), box = dialog("阅读代码差异");
    if (files.length) {
      const summary = el("p", t("差异文件") + " · " + files.map(file =>
        file.path + " (+" + file.additions + " / -" + file.deletions + ")").join(" · "), "muted");
      summary.className += " diff-files";
      box.append(summary);
    }
    const lines=patch.split("\n"),large=lines.length>2000;
    const controls=el("div",undefined,"task-actions"),search=el("input"),position=el("span",undefined,"muted");
    search.type="search";search.placeholder=t("在差异中搜索");search.setAttribute("aria-label",t("在差异中搜索"));
    const pre=el("div",undefined,"readable-diff");
    pre.style.maxHeight="65vh";
    const sections=[],lineNodes=new Map();
    const starts=lines.flatMap((line,index)=>line.startsWith("diff --git ")?[index]:[]);
    if(!starts.length||starts[0]!==0)starts.unshift(0);
    for(let index=0;index<starts.length;index++){
      const start=starts[index],end=starts[index+1]??lines.length,file=files.find(file=>file.line===start+1);
      const detail=el("details",undefined,"diff-file"),summary=el("summary",file?.path||lines[start]||t("阅读代码差异")),content=el("pre");
      const section={start,end,detail,content,loaded:false,offsets:[]};
      detail.open=index===0;detail.append(summary,content);pre.append(detail);sections.push(section);
      const load=()=>{
        if(section.loaded)return;section.loaded=true;
        if(large){let offset=0;section.offsets=lines.slice(start,end).map(line=>{const result=offset;offset+=line.length+1;return result;});content.textContent=lines.slice(start,end).join("\n");}
        else for(let number=start;number<end;number++){
          const line=lines[number],row=el("div",line);row.tabIndex=-1;
          if(line.startsWith("+"))row.className="diff-add";else if(line.startsWith("-"))row.className="diff-remove";else if(line.startsWith("@@"))row.className="diff-location";
          lineNodes.set(number,row);content.append(row);
        }
      };
      section.load=load;detail.addEventListener("toggle",()=>{if(detail.open)load();});if(detail.open)load();
    }
    let selected=-1,previous=null;
    const jump=line=>{
      if(line<0||line>=lines.length)return;
      previous?.classList.remove("diff-selected");selected=line;position.textContent=t("行")+" "+(line+1)+" / "+lines.length;
      const section=sections.find(section=>line>=section.start&&line<section.end);section.detail.open=true;section.load();
      if(large){
        const range=document.createRange(),text=section.content.firstChild,offset=section.offsets[line-section.start];
        if(text){range.setStart(text,offset);range.setEnd(text,Math.min(text.length,offset+Math.max(1,lines[line].length)));const bounds=range.getBoundingClientRect();pre.scrollTop+=bounds.top-pre.getBoundingClientRect().top-section.detail.querySelector('summary').getBoundingClientRect().height;}
        section.content.tabIndex=-1;section.content.focus({preventScroll:true});
      }else{previous=lineNodes.get(line);previous.classList.add("diff-selected");previous.scrollIntoView({block:"nearest"});previous.focus({preventScroll:true});}
    };
    const find=direction=>{const needle=search.value.toLocaleLowerCase();if(!needle)return;
      for(let offset=1;offset<=lines.length;offset++){const line=(Math.max(selected,0)+direction*offset+lines.length)%lines.length;if(lines[line].toLocaleLowerCase().includes(needle)){jump(line);return;}}
      position.textContent=t("没有匹配结果");
    };
    search.addEventListener("keydown",event=>{if(event.key==="Enter"){event.preventDefault();find(event.shiftKey?-1:1);}});
    const nextHunk=()=>{for(let offset=1;offset<=lines.length;offset++){const line=(Math.max(selected,0)+offset)%lines.length;if(lines[line].startsWith("@@")){jump(line);return;}}};
    const wrap=el("label"),checkbox=el("input");checkbox.type="checkbox";checkbox.checked=window.matchMedia?.("(max-width: 600px)")?.matches===true;pre.classList.toggle("diff-wrap",checkbox.checked);
    checkbox.onchange=()=>pre.classList.toggle("diff-wrap",checkbox.checked);wrap.append(checkbox,document.createTextNode(t("自动换行")));
    controls.append(search,action(t("上一个匹配"),()=>find(-1),"text-button"),action(t("下一个匹配"),()=>find(1),"text-button"),action(t("下一个变更块"),nextHunk,"text-button"),wrap,position);
    if(files.length){const label=el("label"),select=el("select");label.append(document.createTextNode(t("跳转到文件")),select);
      const first=el("option",t("选择文件"));first.value="";select.append(first);
      for(const file of files){const option=el("option",file.path);option.value=file.path;select.append(option);}
      select.onchange=()=>{const file=files.find(file=>file.path===select.value);const line=Number.isInteger(file?.line)?file.line-1:lines.findIndex(value=>value.startsWith("diff --git ")&&value.includes(select.value));jump(line);};controls.prepend(label);
    }
    controls.append(action(t("折叠全部文件"),()=>sections.forEach(section=>{section.detail.open=false;}),"text-button"),action(t("展开全部文件"),()=>sections.forEach(section=>{section.detail.open=true;section.load();}),"text-button"));
    if(large)box.append(el("p",t("差异超过 2000 行，按文件展开纯文本，搜索会自动定位。"),"muted"));
    box.append(controls,pre);
  }

  async function mobile() {
    const data = await api("mobile"),
      box = dialog("手机安装");
    box.append(el("p", t("手机需要能访问运行机器的 HTTPS 地址。"), "muted"));
    if (!/^https?:\/\//.test(data.install_url)) throw Error(t("安装地址不可用"));
    const link = el("a", data.install_url, "button");
    link.href = data.install_url;
    link.target = "_blank";
    link.rel = "noreferrer";
    box.append(link);
    if (!data.remote)
      box.append(
        el(
          "p",
          t(
            "当前是本机地址。请先配置 HTTPS，再把 HTTPS 安装地址发到自己的手机。",
          ),
        ),
      );
    box.append(
      el(
        "p",
        t("Android：浏览器菜单安装应用。iPhone：Safari 分享，再添加到主屏幕。"),
      ),
    );
  }
  const restoreChecks = new Map();
  let storageCache, storageDialog;
  async function storage() {
    if (storageDialog?.open) return;
    if (window.RSIDesktop) await window.RSIDesktop.ready;
    if (storageDialog?.open) return;
    const box = dialog("数据与诊断");
    box.classList.add("storage-dialog");
    storageDialog = box;
    const machine = window.__RSI_MACHINE_KEY__;
    const session = state?.csrf;
    const previous = storageCache?.machine === machine && storageCache?.session === session ? storageCache : null;
    storageCache = {machine, session, usage: previous?.usage};
    const controller = new AbortController();
    const visible = () => box.open && !controller.signal.aborted &&
      machine === window.__RSI_MACHINE_KEY__ && session === state?.csrf;
    box.addEventListener("close", () => controller.abort());
    const read = async path => {
      const request = new AbortController();
      const cancel = () => request.abort();
      controller.signal.addEventListener("abort", cancel, {once:true});
      if (!visible()) cancel();
      const deadline = setTimeout(cancel, 15000);
      try {
        return await api(path, undefined, {signal:request.signal});
      } finally {
        clearTimeout(deadline);
        controller.signal.removeEventListener("abort", cancel);
      }
    };
    const usage = el("p"), usageStatus = el("p", undefined, "muted"), summary = el("div");
    usageStatus.setAttribute("role", "status");
    const paintUsage = data => {
      usage.textContent = t("数据库、运行文件与备份占用") + " · " + Object.entries(data.bytes)
        .map(([key, value]) => t(({database:'数据库',runs:'运行文件',backups:'备份',suites:'评估集',archives:'归档',installations:'安装版本'})[key] || key) +
             ": " + (value / 1048576).toFixed(1) + " MB").join(" / ") +
        " · " + t("统计时间") + " " + stamp(data.scanned_at);
    };
    if (storageCache.usage) paintUsage(storageCache.usage);
    const refreshUsage = action(t("刷新占用统计"), () => loadUsage(true), "text-button");
    async function loadUsage(refresh = false) {
      refreshUsage.disabled = true;
      usageStatus.textContent = t("正在统计存储占用…");
      try {
        const data = await read("storage?usage=true" + (refresh ? "&refresh=true" : ""));
        if (!visible()) return;
        storageCache.usage = data;
        paintUsage(data);
        usageStatus.textContent = "";
      } catch (error) {
        if (visible()) usageStatus.textContent = t(error.code === "storage_scan_in_progress"
          ? "正在进行其他占用统计，请稍后刷新。" : "存储占用统计未完成，可重新刷新。");
      } finally {
        refreshUsage.disabled = false;
      }
    }
    box.append(usage, usageStatus, refreshUsage,
      el(
        "p",
        t(
          "备份包含私有项目配置和任务内容，请妥善保管。恢复仅支持新的状态目录，项目保持暂停；凭据需重新连接，候选文件不在数据库备份中。",
        ),
        "muted",
      ),
    );
    const backupButton = action(t("创建一致性备份"), async () => {
      if (!visible()) return;
      backupButton.disabled = true;
      let timer, cancelButton;
      try {
        const operation = await api("operations", {kind:"backup", parameters:{}, reuse_active:true}),
          status = el("p", t("正在创建备份"), "muted");
        status.setAttribute("role", "status");
        void loadOperations();
        const current = await new Promise(resolve => {
          let finished = false, showProgress = true;
          const finish = row => {
            finished = true;
            resolve(row);
          };
          cancelButton = action(t("取消备份"), async () => {
            if (finished || cancelButton.disabled || !visible()) return;
            cancelButton.disabled = true;
            showProgress = false;
            status.textContent = t("正在发送备份取消请求…");
            let row;
            try {
              row = await api("operations/cancel", {id:operation.id});
            } catch {
              if (finished) return;
              status.textContent = t("发送备份取消请求失败，可重试取消。");
              cancelButton.disabled = false;
              return;
            }
            if (finished) return;
            if (row.ended) finish(row);
            else status.textContent = t("已请求取消备份，等待服务确认…");
          }, "text-button");
          box.append(status, cancelButton);
          const poll = async () => {
            if (finished) return;
            if (!visible()) { finish(); return; }
            try {
              const row = await api("operation?id=" + encodeURIComponent(operation.id));
              if (finished) return;
              if (row.ended) {
                finish(row);
                return;
              }
              if (showProgress && row.result?.pages_total) status.textContent = t("正在创建备份") + " · " +
                Math.round(row.result.pages_done * 100 / row.result.pages_total) + "%";
              timer = setTimeout(poll, 500);
            } catch {
              if (!finished) finish();
            }
          };
          timer = setTimeout(poll, 500);
        });
        if (!visible()) return;
        if (!current) {
          status.textContent = t("无法继续获取备份状态。服务可能仍在创建备份，请稍后查看备份列表。");
          return;
        }
        if (current.state !== "completed") {
          status.textContent = t(current.state === "cancelled" ? "备份已取消" : "备份未完成，请重试。");
          return;
        }
        status.textContent = t("备份已完成");
        const saved = current.result,
          link = el("a", t("下载备份") + " · " + saved.id, "button");
        link.href = "/api/backup?id=" + saved.id;
        link.download = "adaptive-rsi-" + saved.id + ".sqlite3";
        desktopDownload(link, saved.id);
        box.append(link);
        if (visible()) void loadSummary();
      } catch (error) {
        if (!visible()) return;
        if (error instanceof TypeError || !error.status || error.status >= 500) {
          const note = el("p", t("若未收到回执，请先查看近期操作。"), "muted");
          note.setAttribute("role", "status");
          box.append(note);
        }
        throw error;
      } finally {
        void loadOperations();
        clearTimeout(timer);
        cancelButton?.remove();
        backupButton.disabled = false;
      }
    });
    box.append(backupButton);
    // 会话轮换：怀疑链接泄漏时立即作废旧链接，server.json 同步更新，重启后仍有效。
    const rotateButton = action(t("轮换访问链接"), async () => {
      if (
        !(await uiConfirm(
          t("轮换后旧的登录链接立即失效，所有已打开的会话需要用新链接重新登录。继续？"),
        ))
      )
        return;
      rotateButton.disabled = true;
      try {
        if (!visible()) return;
        const saved = await api("session/rotate", { confirm: true });
        if (machine !== window.__RSI_MACHINE_KEY__) return;
        if (state) state.csrf = saved.csrf;
        if (!box.open) return;
        // Close the old authorization scope before displaying the new link.
        box.close();
        const rotated = dialog("轮换访问链接");
        const field = el("input");
        field.readOnly = true;
        field.value = saved.url;
        field.className = "rotate-url";
        field.setAttribute("aria-label", t("新的认证链接"));
        const status = el("div");
        status.setAttribute("role", "status");
        let copying = false;
        const copy = action(t("复制链接"), async () => {
          if (copying) return;
          copying = true;
          status.textContent = "";
          let copied = false;
          try {
            await navigator.clipboard.writeText(saved.url);
            copied = true;
          } catch {
            if (!rotated.open) return;
            field.focus();
            field.select();
            try { copied = document.execCommand("copy") === true; } catch { /* Keep the link selected. */ }
          } finally {
            copying = false;
          }
          if (rotated.open) status.textContent = copied ? t("已复制") : t("无法自动复制。请手动复制已选中的链接。");
        }, "text-button");
        const note = el("p", t("已轮换。请立即保存新的认证链接，旧链接已失效："));
        rotated.append(note, field, copy, status);
        field.focus();
        field.select();
      } finally {
        rotateButton.disabled = false;
      }
    });
    box.append(rotateButton);
    // 界面每次最多查询 10 分钟；停止轮询后仍可继续查看同一操作。
    const restoreCheckTimeout = 10 * 60 * 1000;
    function renderSummary(data) {
      summary.replaceChildren();
      for (const saved of data.backups) {
        const link = el(
          "a",
          t("下载备份") + " · " + stamp(saved.created),
          "text-button",
        );
        link.href = "/api/backup?id=" + saved.id;
        link.download = "adaptive-rsi-" + saved.id + ".sqlite3";
        desktopDownload(link, saved.id);
        summary.append(link);
        let status;
        const checkButton = action(t("验证恢复点"), async () => {
          if (!visible()) return;
          const key = JSON.stringify([machine, session, saved.id]);
          const check = restoreChecks.get(key) ?? {id:null, owner:null};
          if (check.owner) return;
          const poll = new AbortController();
          check.owner = poll;
          restoreChecks.set(key, check);
          checkButton.disabled = true;
          if (!status) {
            status = el("p", undefined, "muted");
            status.setAttribute("role", "status");
            checkButton.after(status);
          }
          status.textContent = t("正在验证恢复点…");
          let timer, deadlineTimer, wakePoll;
          const release = () => {
            if (check.owner !== poll) return;
            check.owner = null;
            if (!check.id) restoreChecks.delete(key);
            checkButton.disabled = false;
          };
          const closePoll = () => {
            // 未收到创建回执时继续保留 guard，避免重开面板后重复提交。
            if (check.id) release();
            clearTimeout(timer);
            clearTimeout(deadlineTimer);
            wakePoll?.();
            poll.abort();
          };
          controller.signal.addEventListener("abort", closePoll, {once:true});
          try {
            if (!check.id) {
              const operation = await api("operations", {kind:"restore-check", parameters:{id:saved.id}, reuse_active:true});
              check.id = operation.id;
              if (!visible()) return;
              void loadOperations();
            }
            const deadline = Date.now() + restoreCheckTimeout;
            deadlineTimer = setTimeout(() => poll.abort(), restoreCheckTimeout);
            let current;
            do {
              await new Promise(resolve => {
                wakePoll = resolve;
                timer = setTimeout(resolve, 300);
              });
              wakePoll = null;
              if (!visible()) return;
              poll.signal.throwIfAborted();
              current = await api("operation?id=" + encodeURIComponent(check.id), undefined, {signal:poll.signal});
              if (!visible()) return;
              poll.signal.throwIfAborted();
            } while (!current.ended && Date.now() < deadline);
            if (current.ended) {
              check.id = null;
              status.textContent = t(current.state === "completed" ? "恢复点验证通过。" : "恢复点验证未通过。");
              toast(status.textContent, current.state !== "completed");
            } else {
              status.textContent = t("无法获取验证状态。再次点击可继续查看原验证。");
              toast(status.textContent, true);
            }
          } catch (error) {
            if (!visible()) return;
            if (check.id && error.status === 404 && error.code === "operation_not_found") {
              check.id = null;
              status.textContent = t("原验证已不存在。再次点击可开始新的验证。");
              toast(status.textContent, true);
              return;
            }
            status.textContent = t(check.id ? "无法获取验证状态。再次点击可继续查看原验证。" : "若未收到回执，请先查看近期操作。");
            if (poll.signal.aborted) {
              toast(status.textContent, true);
              return;
            }
            throw error;
          } finally {
            controller.signal.removeEventListener("abort", closePoll);
            clearTimeout(timer);
            clearTimeout(deadlineTimer);
            release();
            if (visible()) void loadOperations();
          }
        }, "text-button");
        summary.append(checkButton);
        summary.append(action(t("验证备份并生成清单"), async () => {
          if (!visible()) return;
          const response = await fetch("/api/backup?id=" + encodeURIComponent(saved.id) + "&format=manifest",
            {signal:controller.signal});
          if (!response.ok) throw Error(t("备份清单生成失败"));
          const bundle = await response.blob();
          if (!visible()) return;
          const link = el("a", t("下载备份清单"), "button");
          link.href = URL.createObjectURL(bundle);
          link.download = "adaptive-rsi-" + saved.id + "-backup-pack.json";
          link.addEventListener("click", () => setTimeout(() => URL.revokeObjectURL(link.href), 1000));
          summary.append(link);
        }, "text-button"));
      }
    }
    box.append(
      el("h3", t("恢复命令")),
      el(
        "pre",
        "adaptive-rsi --state-dir /NEW/STATE restore /PATH/BACKUP.sqlite3",
      ),
    );
    const history = el("div"), historyStatus = el("p", undefined, "muted"), historyRows = el("ul");
    historyStatus.setAttribute("role", "status");
    const refreshHistory = action(t("刷新近期操作"), loadOperations, "text-button");
    let historyTimer;
    const cancelling = new Set();
    box.addEventListener("close", () => clearTimeout(historyTimer));
    history.append(el("h3", t("当前机器的近期备份与恢复验证")), refreshHistory, historyStatus, historyRows);
    async function loadOperations() {
      if (!visible() || refreshHistory.disabled || refreshHistory.hidden) return;
      clearTimeout(historyTimer);
      refreshHistory.disabled = true;
      historyStatus.textContent = t("正在查询近期操作…");
      try {
        const {operations} = await read("operations");
        if (!visible()) return;
        historyRows.replaceChildren();
        historyStatus.textContent = operations.length ? "" : t("没有近期操作。");
        for (const row of operations) {
          const label = t(row.kind === "backup" ? "一致性备份" : "恢复点验证");
          const states = {queued:t("排队中"), running:t("运行中"), completed:t("已完成"), cancelled:t("已取消"),
                          failed:t("失败"), interrupted:t("已中断，结果未知")};
          const backup = row.backup_id || (row.kind === "restore-check" ? t("备份标识未知") : null);
          const item = el("li", [label, stamp(row.created), states[row.state] || t("未知"), backup, row.id]
            .filter(Boolean).join(" · "));
          if (row.progress?.pages_total) item.append(" · " + Math.round(100 * row.progress.pages_done / row.progress.pages_total) + "%");
          if (row.cancellable) {
            const cancel = action(t("取消备份"), async () => {
              if (!visible() || cancelling.has(row.id)) return;
              cancel.disabled = true;
              cancelling.add(row.id);
              try {
                const result = await api("operations/cancel", {id:row.id}, {signal:controller.signal});
                if (!visible()) return;
                if (!result.ended) toast(t("已请求取消备份，等待服务确认…"));
              } finally {
                cancelling.delete(row.id);
                cancel.disabled = false;
              }
              await loadOperations();
            }, "text-button");
            cancel.disabled = cancelling.has(row.id);
            item.append(cancel);
          }
          historyRows.append(item);
        }
        if (operations.some(row => !row.ended)) historyTimer = setTimeout(loadOperations, 2000);
      } catch (error) {
        if (!visible()) return;
        const unsupported = error.code === "unsupported_capability" && error.feature === "operation-history";
        refreshHistory.hidden = unsupported;
        historyStatus.textContent = t(unsupported ? "当前服务版本不支持近期操作列表。" : "近期操作查询未完成，可重新刷新。");
      } finally {
        refreshHistory.disabled = false;
      }
    }
    const summaryStatus = el("p", undefined, "muted");
    summaryStatus.setAttribute("role", "status");
    const refreshSummary = action(t("刷新备份与审批摘要"), loadSummary, "text-button");
    async function loadSummary() {
      if (!visible() || refreshSummary.disabled) return;
      refreshSummary.disabled = true;
      summaryStatus.textContent = t("正在读取备份与审批摘要…");
      try {
        const data = await read("storage?summary=true");
        if (!visible()) return;
        renderSummary(data);
        const counts = [
          [data.expiring_count ?? data.expiring?.length, "待批准候选会在项目保留期限到达后清理；请及时交付或重新运行。"],
          [data.delivering_count ?? data.delivering?.length, "已批准候选正在交付，不再计入待批准；交付完成前保留审批记录。"],
          [data.delivered_count ?? data.delivered?.length, "已交付候选保留在历史记录中，不再计入待批准。"],
        ];
        for (const [count, label] of counts) if (count) summary.append(el("p", t(label) + " " + count, "muted"));
        summaryStatus.textContent = "";
      } catch {
        if (visible()) summaryStatus.textContent = t("备份与审批摘要读取失败，可重新刷新。");
      } finally {
        refreshSummary.disabled = false;
      }
    }
    box.append(history, refreshSummary, summaryStatus, summary);
    const preview = el("details"), diagnosticStatus = el("p", undefined, "muted"), content = el("pre");
    const consent = el("input"), consentLabel = el("label");
    consent.type = "checkbox";
    consent.id = "diagnostic-consent";
    consentLabel.append(consent, document.createTextNode(t("我已核对预览内容，并同意导出这份诊断包。")));
    diagnosticStatus.setAttribute("role", "status");
    let reviewed;
    const exportButton = action(t("导出诊断包"), async () => {
      if (!visible() || !reviewed || !consent.checked) return;
      const snapshot = reviewed;
      exportButton.disabled = true;
      try {
        const result = snapshot.snapshot ? await api("diagnostics/export", {consent:true, snapshot:snapshot.snapshot},
          {signal:controller.signal}) : snapshot;
        if (!visible() || reviewed !== snapshot || !consent.checked) return;
        if (result.body !== snapshot.body) throw Error(t("导出内容与预览不一致，请重新预览。"));
        const url = URL.createObjectURL(new Blob([result.body], {type:"application/json"}));
        const link = el("a");
        link.href = url;
        link.download = "adaptive-rsi-diagnostics.json";
        link.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
        toast(t("诊断包已导出"));
      } catch (error) {
        if (!visible()) return;
        if (error.code !== "diagnostic_preview_expired") throw error;
        reviewed = null;
        consent.checked = false;
        consent.disabled = true;
        diagnosticStatus.textContent = t("诊断预览已过期，请重新预览并确认。");
      } finally {
        exportButton.disabled = !reviewed || !consent.checked;
      }
    });
    exportButton.disabled = consent.disabled = true;
    consent.onchange = () => { exportButton.disabled = !reviewed || !consent.checked; };
    const refreshPreview = action(t("重新生成诊断预览"), loadPreview, "text-button");
    async function loadPreview() {
      if (!visible() || refreshPreview.disabled) return;
      reviewed = null;
      consent.checked = false;
      exportButton.disabled = consent.disabled = refreshPreview.disabled = true;
      content.textContent = "";
      diagnosticStatus.textContent = t("正在生成诊断预览…");
      try {
        const data = await read("diagnostics/preview?snapshot=true");
        if (!visible()) return;
        // An older service returns the original allowlisted preview object.
        // Download the text it showed locally rather than asking it to recompute.
        if (typeof data.snapshot === "string" && typeof data.body === "string") reviewed = data;
        else if (data.format === 1 && Array.isArray(data.included) && data.row_counts) {
          reviewed = {body:JSON.stringify(data, null, 2)};
        } else throw Error("Unsupported diagnostic preview");
        content.textContent = reviewed.body;
        diagnosticStatus.textContent = "";
        consent.disabled = false;
      } catch {
        if (visible()) diagnosticStatus.textContent = t("诊断预览未完成，可重新生成。");
      } finally {
        refreshPreview.disabled = false;
      }
    }
    preview.append(el("summary", t("诊断导出预览")),
      el("p", t("诊断包仅包含版本、记录数量、无效证据计数和 SQLite 版本。"), "muted"),
      diagnosticStatus, content, refreshPreview, consentLabel, exportButton);
    preview.addEventListener("toggle", () => {
      if (preview.open && !reviewed) void loadPreview();
    });
    box.append(preview);
    void loadSummary();
    void loadOperations();
    void loadUsage();
  }
  function desktopDownload(link, id) {
    if (!window.RSIDesktop) return;
    link.onclick = (event) => {
      event.preventDefault();
      safe(async () => {
        const box = dialog("下载备份"), progress = el("progress"), status = el("p");
        const cancel = action(t("取消下载"), () => window.RSIDesktop.invoke("backup_download_status", {cancel: true}));
        box.append(progress, status, cancel);
        const timer = setInterval(async () => {
          try {
            const data = await window.RSIDesktop.invoke("backup_download_status", {cancel: false});
            progress.max = data.total || 1; progress.value = data.bytes;
            status.textContent = (data.bytes / 1048576).toFixed(1) + " / " + (data.total / 1048576).toFixed(1) + " MB";
          } catch {}
        }, 500);
        box.addEventListener("close", () => window.RSIDesktop.invoke("backup_download_status", {cancel: true}).catch(() => {}));
        try {
          await window.RSIDesktop.invoke("download_backup", {id});
        } finally {clearInterval(timer); box.close();}
      });
    };
  }
  async function maintenanceReview() {
    const project = projectId;
    if (!project) return;
    const endpoint = "maintenance-review?project=" + encodeURIComponent(project);
    const box = dialog("主线复盘与已确认规则");
    const content = el("section"), error = el("p", "", "form-error");
    error.setAttribute("role", "status");
    box.append(content, error);
    const current = () => box.open && project === projectId;
    const raw = (label, value) => lazyEvidence(label, () => JSON.stringify(value, null, 2));
    const field = (parent, label, multiline = false) => {
      const control = el(multiline ? "textarea" : "input"), wrapper = el("label", t(label));
      wrapper.append(control);
      parent.append(wrapper);
      return control;
    };
    let data;
    async function load() {
      data = await api(endpoint);
      if (!current()) return;
      content.replaceChildren(el("p", t("已复盘至") + " · " + (data.cursor || t("尚无记录"))),
        el("p", t("本地可见主线") + " · " + (data.main || t("未知"))),
        el("p", t(data.signal.status === "version_matched" ? "固定检查已匹配主线版本" : "固定检查待调查，缺少可靠版本或完成记录。")),
        raw("固定检查证据", data.signal), raw("已确认规则", data.rules), raw("近期复盘记录", data.reviews));
      const weekly = data.schedule || {};
      const start = data.cursor ? null : field(content, "起始主线完整 SHA（不含该提交）");
      const previewPanel = el("section");
      if (start) {
        start.value = weekly.start || "";
        if (data.main) content.append(action(t("以当前本地主线为起点"), () => {
          start.value = data.main;
          previewPanel.replaceChildren();
        }, "text-button"));
      }
      const settings = el("section");
      const date = (seconds) => new Date(seconds * 1000).toLocaleString(language);
      settings.append(el("h3", t("每周待复核摘要")));
      if (weekly.enabled) {
        if (data.paused) settings.append(el("p", t("项目暂停期间不生成摘要。")));
        if (weekly.next_at != null) settings.append(el("p", t(weekly.error ? "下次重试" : "下次生成") + " · " + date(weekly.next_at)));
        if (weekly.error) settings.append(el("p", t(apiErrors[weekly.error] || "无法读取本地复盘证据。")));
      }
      const summary = weekly.summary;
      if (summary) {
        settings.append(el("p", t("上次生成") + " · " + date(summary.generated_at)),
          el("p", summary.base + " → " + summary.end));
        if (summary.cursor !== data.cursor || summary.main !== data.main || (!data.cursor && summary.base !== weekly.start)) {
          settings.append(el("p", t("此摘要对应较早的复盘范围，请使用手动预览核对。")));
        }
        if (summary.commits.length) {
          const linked = summary.commits.filter(commit => commit.evidence).length;
          settings.append(el("p", t("本批提交") + " · " + summary.commits.length + " / " +
            t("关联运行证据") + " · " + linked), raw("主线提交与证据", summary.commits));
          if (summary.end !== summary.main) settings.append(el("p", t("主线还有后续提交，确认本批后可继续预览。")));
        } else settings.append(el("p", t("这批没有新增主线提交。")));
      }
      const scheduleButtons = [];
      const scheduleButton = (label, enabled) => {
        const button = action(t(label), async () => {
          error.textContent = "";
          scheduleButtons.forEach(control => { control.disabled = true; });
          try {
            const body = {project, schedule: enabled};
            if (enabled && start?.value.trim()) body.start = start.value.trim();
            await api("maintenance-review", body, {current});
            await load();
          } catch (failure) {
            if (current()) error.textContent = failure.message;
          } finally { scheduleButtons.forEach(control => { control.disabled = false; }); }
        }, "text-button");
        scheduleButtons.push(button);
        settings.append(button);
      };
      if (!weekly.enabled) scheduleButton("开启每周摘要", true);
      else {
        if (start) scheduleButton("保存每周摘要起点", true);
        scheduleButton("关闭每周摘要", false);
      }
      content.append(settings);
      const previewButton = action(t("预览下一批主线提交"), async () => {
        previewPanel.replaceChildren();
        error.textContent = "";
        const startSha = start?.value.trim();
        previewButton.disabled = true;
        let preview;
        try {
          preview = await api(endpoint + "&preview=1" + (startSha ? "&start=" + encodeURIComponent(startSha) : ""),
            undefined, {current});
        } catch (failure) {
          if (current()) error.textContent = failure.message;
          return;
        } finally { previewButton.disabled = false; }
        if (!current() || start?.value.trim() !== startSha) return;
        const {commits} = preview;
        if (!commits.length) {
          previewPanel.append(el("p", t("这批没有新增主线提交。")));
          return;
        }
        previewPanel.append(el("p", preview.base + " → " + preview.end), raw("主线提交与证据", commits));
        const fields = el("details");
        fields.append(el("summary", t("添加一条已核验规则（可选）")));
        const sha = field(fields, "证据提交完整 SHA");
        const paths = field(fields, "关联改动路径（每行一个）", true);
        const rule = field(fields, "规则", true);
        const reason = field(fields, "原因", true);
        const validation = field(fields, "测试证据或验收缺口", true);
        const confirm = action(t("确认已复盘并保存进度"), async () => {
          if (!current()) return;
          confirm.disabled = true;
          error.textContent = "";
          try {
            const entered = [sha, paths, rule, reason, validation].some(input => input.value.trim());
            const rules = entered ? [{sha: sha.value.trim(), paths: paths.value.split(/\r?\n/).map(path => path.trim()).filter(Boolean),
              rule: rule.value, reason: reason.value, validation: validation.value}] : [];
            await api("maintenance-review", {project, start: startSha || null, token: preview.token, rules}, {current});
            await load();
          } catch (failure) {
            if (current()) error.textContent = failure.message;
          } finally { confirm.disabled = false; }
        });
        previewPanel.append(fields, confirm);
      }, "text-button");
      start?.addEventListener("input", () => previewPanel.replaceChildren());
      content.append(previewButton, previewPanel);
    }
    try { await load(); }
    catch (failure) { if (current()) error.textContent = failure.message; }
  }
  async function metrics() {
    const data = await api("workflow-metrics?project=" + projectId),
      box = dialog("流程质量与耗时");
    const appendAverage = (label, seconds, samples) => {
      const duration = samples ? Math.round(seconds / samples) + " " + t("秒") : t("未知");
      box.append(el("p", t(label) + " · " + duration + " · n=" + samples));
    };
    box.append(el("h3", t("最近 30 天的验收与交付")));
    for (const [key, label] of [
      ["accepted", "首次验收与评审通过"],
      ["delivered", "首次确认合并"],
      ["first_pass", "首次代码尝试通过"],
    ]) box.append(el("p", t(label) + " · " + data[key]));
    appendAverage("从入队到首次验收通过的平均耗时", data.elapsed_seconds, data.elapsed_samples);
    appendAverage("到 PR 的平均耗时", data.to_pr_seconds, data.to_pr_samples);
    appendAverage("到合并的平均耗时", data.to_merge_seconds, data.to_merge_samples);
    box.append(el("p", t("每个验收通过任务的已记录 tokens") + " · " + (data.accepted ? Math.round(data.accepted_tokens / data.accepted) : t("未知")) + " · " + data.accepted_unknown_calls + " " + t("次调用用量未知")));
    box.append(el("p", t("每个已合并任务的已记录 tokens") + " · " + (data.delivered ? Math.round(data.delivered_tokens / data.delivered) : t("未知")) + " · " + data.delivered_unknown_calls + " " + t("次调用用量未知")));
    for (const [reason, seconds] of Object.entries(data.remote_wait_seconds)) {
      const samples = data.remote_wait_samples_by_reason?.[reason] || 0;
      appendAverage(deliveryNames[reason] || reason, seconds, samples);
    }
    box.append(el("h3", t("最近 30 天创建的任务")));
    appendAverage("首次启动前的平均等待", data.queue_seconds, data.queue_samples || 0);
    for (const [key, label] of [
      ["tasks", "任务数"],
      ["infrastructure_failures", "连接与环境故障"],
      ["repeated_failures", "反复失败任务"],
      ["requirements_revised", "补充需求任务"],
      ["stage_reused", "阶段复用"],
      ["interventions", "用户介入次数"],
      ["stale_rework", "旧基线返工次数"],
      ["postmerge_verified", "原合并版本验证通过"],
      ["postmerge_regressed", "原合并版本出现回归"],
      ["mainline_regressed", "后续主线出现回归"],
    ])
      box.append(el("p", t(label) + " · " + data[key]));
    if(data.value_feedback){
      for(const [key,label] of [['helpful','有帮助'],['unnecessary','没必要'],['false_positive','误报']])box.append(el('p',t(label)+' · '+data.value_feedback[key]));
      box.append(el('p',t('未评价的运行')+' · '+data.unrated_runs+' · '+t('未评价不代表没有价值。'),'muted'));
    }
    for (const [phase, seconds] of Object.entries(data.phase_seconds))
      box.append(
        el(
          "p",
          t(phaseNames[phase] || roleNames[phase] || statusNames[phase] || phase) +
            " · " +
            Math.round(seconds) +
            " " +
            t("秒"),
        ),
      );
    box.append(el("p", t("缓存与重评失效记录") + " · " + Object.entries(data.invalidations).map(([key, value]) => t(({stage_invalidated: "阶段输入变化", requirements_revised: "需求修订", triage_recheck: "暂缓唤醒", issue_revision: "Issue 更新"})[key]) + ": " + value).join(" / ")));
    box.append(
      el(
        "p",
        t(
          "验收、PR 和合并按首次确认时间统计。远端等待按结束时间入窗。阶段时间累计各次运行，含并行阶段。",
        ),
        "muted",
      ),
    );
  }
  let shutdownOverlay = null;
  async function showShutdownProgress() {
    const desktop = window.RSIDesktop;
    if (!desktop || shutdownOverlay) return;
    const overlay = el("div", undefined, "shutdown-overlay");
    overlay.setAttribute("role", "status");
    const title = el("h2", t("正在安全关闭本机服务"));
    const status = el("p", t("正在准备关闭…"));
    overlay.append(title, status);
    document.body.append(overlay);
    shutdownOverlay = overlay;
    for (;;) {
      try {
        const progress = await desktop.invoke("quit_progress");
        if (progress === "stopped") {
          status.textContent = t("本机服务已停止，正在退出应用。");
          return;
        }
        if (progress === "failed") {
          status.textContent = t("关闭过程中出现问题");
          return;
        }
        if (progress === "stopping") status.textContent = t("正在关闭本机服务");
      } catch {
        // Keep the last confirmed status until the native bridge responds again.
      }
      await new Promise(resolve => setTimeout(resolve, 350));
    }
  }
  let deepLinkOpened = false;
  function refreshed() {
    safe(pollInbox);
    if (!deepLinkOpened) {
      deepLinkOpened = true;
      const params = new URLSearchParams(location.hash.slice(1)),
        task = params.get("task"),
        project = params.get("project");
      if (task && project && state.projects.some((p) => p.id === project))
        safe(() => openTask({id: task, project}));
    }
  }
  document.addEventListener("DOMContentLoaded", () => {
    window.addEventListener('rsi-notification-open', event => {
      if (window.RSIDesktop && event.detail?.task && event.detail?.project)
        safe(() => openTask({id:event.detail.task,project:event.detail.project}));
    });
    window.addEventListener('rsi-history-task',event=>{
      if(event.detail?.task&&event.detail?.project)safe(()=>openTask({id:event.detail.task,project:event.detail.project},false));
    });
    window.addEventListener('rsi-native-command', event => {
      const command = event.detail?.command;
      if (command === 'export-diagnostics') safe(() => storage());
      if (command === 'check-update') safe(() => window.RSINativeUpdate?.run('check'));
    });
    window.addEventListener('rsi-app-shutdown', () => safe(showShutdownProgress));
    $("attention-inbox").onclick = () => safe(inbox);
    $("mobile-install").onclick = () => safe(mobile);
    $("storage-tools").onclick = () => safe(storage);
    usageButton = action(t("流程质量与耗时"), metrics, "text-button");
    maintenanceButton = action(t("主线复盘与已确认规则"), maintenanceReview, "text-button");
    $("view-usage").prepend(usageButton, maintenanceButton);
    $("detail-dialog").addEventListener("close", event => {
      if(event.rsiProgrammaticClose)return;
      if($("detail-dialog").open)return;
      clearTimeout(liveTimer);
      const route=new URLSearchParams(String(location.hash||'').replace(/^#/,''));route.delete('task');
      history.replaceState(null, "", location.pathname + location.search + (route.size?'#'+route:''));
    });
    // 页面重新可见时立即补一次详情刷新，避免隐藏期间的长间隔延迟交付或反馈变化。
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible" && detailTask && $("detail-dialog").open) {
        clearTimeout(liveTimer);
        liveTimer = setTimeout(liveDetail, 0);
      }
    });
    if (!window.RSIDesktop && "serviceWorker" in navigator && isSecureContext)
      navigator.serviceWorker.register("/sw.js").catch(() => {});
  });
  return { queueCopy, queueDraft: readQueueDraft, taskOpened, taskClosed() { detailTaskRetryButtons.clear();singleTaskRetryButtons.clear(); queueEditor = null; liveFailures = 0; liveNotice(); clearTimeout(liveTimer); }, enhanceOutcome, loadDiff, showDiff, refreshed, detailsSnapshot, translate() { if (usageButton) usageButton.textContent = t("流程质量与耗时");if(maintenanceButton)maintenanceButton.textContent=t("主线复盘与已确认规则");const inbox=$("attention-inbox");if(inbox)inbox.textContent=t("所有项目待办")+(inbox.textContent.match(/ · \d+$/)?.[0]||''); } };
})();

'use strict';
// Presentation only: server evidence and delivery checks remain authoritative.
window.RSIProduct = (() => {
  const saveStates=new Map();
  const saveState=()=>saveStates.get(settingsKey())||{};
  function raw(value, title='原始证据') {
    const node=el('details',undefined,'raw-evidence');
    node.append(el('summary',t(title)),el('pre',typeof value==='string'?value:JSON.stringify(value,null,2)));
    return node;
  }
  function checkList(groups) {
    const container=el('div',undefined,'check-results');
    for(const [stage, rows] of Object.entries(groups||{})) {
      if(!Array.isArray(rows))continue;
      const section=el('section',undefined,'check-stage');
      section.append(el('h4',t(evaluationNames[stage]||stage)+' · '+rows.filter(row=>row.passed===true).length+'/'+rows.length));
      if(!rows.length)section.append(el('p',t('没有检查记录，不能据此认定通过。'),'muted'));
      for(const check of rows) {
        const card=el('article',undefined,'check-result');
        const header=el('div',undefined,'check-result-heading');
        header.append(el('strong',check.name||t('未命名检查')),badge(check.passed===true?'pass':check.passed===false?'fail':'insufficient_evidence'));
        card.append(header);
        const meta=[];
        if(check.exit_code!==undefined&&check.exit_code!==null)meta.push(t('退出码')+' '+check.exit_code);
        if(Number.isFinite(check.seconds))meta.push(elapsedCopy(check.seconds));
        if(check.cwd)meta.push(t('运行目录')+' '+check.cwd);
        if(meta.length)card.append(el('p',meta.join(' · '),'muted'));
        const command=check.argv||check.command;
        if(command)card.append(el('code',Array.isArray(command)?command.map(arg=>JSON.stringify(arg)).join(' '):String(command)));
        if(check.passed===false)card.append(el('p',t('此检查未通过。展开输出定位原因，修正后重新运行。'),'form-error'));
        card.append(raw(check,'命令与完整输出'));section.append(card);
      }
      container.append(section);
    }
    return container;
  }
  function deliveryMode(config) {
    return t(config?.delivery?.mode==='pr'?(config.delivery.auto_merge?'检查通过后自动合并':'自动提交修改，等待合并'):'先保存，暂不提交');
  }
  function approval(data) {
    const result=data.result||{}, live=currentProject(), frozen=data.config||{};
    const box=el('section',undefined,'approval-summary');box.append(el('h3',t('交付前核对')));
    const list=el('dl');
    for(const [label,value] of [
      ['当前项目',live?.name||data.project||t('未知')],
      ['GitHub 仓库',frozen.github?.repository||t('未配置')],
      ['主线分支',frozen.delivery?.base_branch||t('仓库默认分支（交付时复核）')],
      ['本次检查基线',data.candidate_review?.base||data.base||t('未知')],
      ['本次交付设置',deliveryMode(frozen)],
      ['当前交付授权',deliveryMode(live?.config)],
      ['项目运行状态',t(live?.paused?'已暂停':'运行中')],
      ['运行检查',t(statusNames[evaluationDecision(result.evaluation)]||'尚未通过')],
      [data.candidate_review?.kind==='replay'?'原始候选代码评审':'代码评审',t((result.review||result.original_review)?.decision==='pass'?'通过':'尚未通过')],
      ['问题解决证据',t((result.evaluation?.replay_test_first_improvement||result.evaluation?.improvement)?.decision==='pass'?'通过':'未提供通过证据')],
    ])list.append(el('dt',t(label)),el('dd',value));
    const current=live?.config||{},merge=!!(frozen.delivery?.auto_merge&&current.delivery?.auto_merge);
    list.append(el('dt',t('后续自动合并')),el('dd',t(merge?'本次与当前均已授权：门禁通过后可自动合并。':'本次与当前未同时授权：不会自动合并。')));
    for(const [kind,title] of [['release','发布'],['deploy','部署']]){
      const saved=frozen.delivery?.[kind],now=current.delivery?.[kind];
      const enabled=!!(saved?.enabled&&now?.enabled&&current.delivery?.mode==='pr'&&frozen.github?.repository===current.github?.repository&&sameValue(saved,now));
      list.append(el('dt',t(title)),el('dd',t(enabled?'本次与当前工作流授权一致：合并并验证后可自动执行。':'未授权或授权已变化：不会自动执行。')+(enabled?' · '+saved.workflow+' @ '+saved.ref+' · '+saved.sha:'')));
    }
    box.append(list,el('p',t('批准会推送本次候选并创建 PR；后续可能按下列有效授权自动合并、发布或部署。只有本次与当前授权同时允许时才执行。仓库、分支、基线和候选在执行前复核，GitHub 检查与必需评审仍须通过。'),'muted'));
    if(live?.paused)box.append(el('p',t('项目已暂停：批准后只会排队，启动项目后才执行。'),'muted'));
    if(frozen.github?.repository!==live?.config?.github?.repository||frozen.delivery?.base_branch!==live?.config?.delivery?.base_branch)
      box.append(el('p',t('当前交付目标与本次运行不同，请重新运行以获取最新基线。'),'form-error'));
    return box;
  }
  function dirtyStatus() {
    if(!settingsBaseline)return;
    const {savedAt='',saving=false}=saveState();
    const dirty=JSON.stringify(settingsValues())!==settingsClean.get(settingsContext);
    const node=$('save-note');if(!node)return;
    node.textContent=t(saving?'正在保存设置…':dirty?'有未保存的修改；点击保存后才会生效。':savedAt?'设置已保存；新任务使用新配置，运行中任务保留原配置。':'当前显示已保存设置；新任务使用这些配置。')+(savedAt&&!dirty&&!saving?' · '+savedAt:'');
    node.dataset.state=saving?'saving':dirty?'dirty':'saved';
    const scope=$('config-scope').value==='project'?(currentProject()?.name||t('当前项目')):t('通用默认设置');
    $('settings-effect').textContent=scope+' · '+t('扫描时间保存后重新安排；模型分工单独保存，从新任务生效。交付授权在执行前复核。无需重启。');
  }
  function savingStatus(value,success=false,key=settingsKey()) {const prior=saveStates.get(key)||{};saveStates.set(key,{saving:value,savedAt:success?new Date().toLocaleTimeString(language):prior.savedAt});if(key===settingsKey())dirtyStatus();}
  function renderEditor() {
    const host=$('checks-editor');if(!host)return;
    let checks;try{checks=JSON.parse($('checks-json').value||'[]');}catch{return;}
    host.replaceChildren();
    checks.forEach(check=>{
      const card=el('fieldset',undefined,'check-editor-row');card.append(el('legend'));
      for(const [key,label,value] of [['name','检查名称',check.name||''],['cwd','运行目录',check.cwd??'.']]){
        const wrap=el('label',t(label)),input=el('input');input.value=value;input.dataset.checkField=key;
        wrap.append(input);card.append(wrap);
        input.addEventListener('input',syncEditor);
      }
      const args=el('div',undefined,'check-arguments');
      const addArgument=value=>{
        const row=el('div',undefined,'check-argument'),label=el('label'),input=el('textarea');
        label.append(el('span'),input);input.value=value;input.rows=2;input.spellcheck=false;input.dataset.checkArg='';
        row.append(label);input.addEventListener('input',syncEditor);
        if(args.children.length)row.append(action(t('删除参数'),()=>{
          const next=row.nextElementSibling||row.previousElementSibling;
          row.remove();numberChecks(host);syncEditor();next.querySelector('textarea').focus();
        },'text-button'));
        args.append(row);
      };
      for(const argument of check.argv||[''])addArgument(argument);
      card.append(args,action(t('添加参数'),()=>{addArgument('');numberChecks(host);syncEditor();args.lastElementChild.querySelector('textarea').focus();},'button'));
      card.append(action(t('删除检查'),()=>{
        const next=card.nextElementSibling||card.previousElementSibling;
        card.remove();numberChecks(host);syncEditor();
        if(next)next.querySelector('input').focus();
        else {renderEditor();$('checks-add').focus();}
      },'text-button'));host.append(card);
    });
    numberChecks(host);
    if(!checks.length)host.append(el('p',t('未指定固定检查，将按项目自动识别；识别不到时会阻塞交付。'),'muted'));
  }
  function numberChecks(host) {
    [...host.querySelectorAll('fieldset')].forEach((card,index)=>{
      const checkNumber=index+1;
      card.querySelector('legend').textContent=t('固定检查')+' '+checkNumber;
      for(const [key,label] of [['name','检查名称'],['cwd','运行目录']]){
        card.querySelector('[data-check-field="'+key+'"]').setAttribute('aria-label',t(label)+' '+checkNumber);
      }
      [...card.querySelectorAll('.check-argument')].forEach((row,number)=>{
        const title=number===0?t('执行程序'):t('独立参数');
        row.querySelector('span').textContent=number ? title+' '+number : title;
        row.querySelector('textarea').setAttribute('aria-label',number ? title+' '+checkNumber+' / '+number : title+' '+checkNumber);
      });
    });
  }
  function syncEditor() {
    const checks=[...$('checks-editor').querySelectorAll('fieldset')].map(card=>{
      const read=key=>card.querySelector('[data-check-field="'+key+'"]').value;
      return {name:read('name'),cwd:read('cwd'),argv:[...card.querySelectorAll('[data-check-arg]')].map(input=>input.value)};
    });
    $('checks-json').value=JSON.stringify(checks);$('checks-json').dispatchEvent(new Event('input',{bubbles:true}));
  }
  function validateChecks(checks) {
    if(!Array.isArray(checks))throw Error(t('固定检查必须是检查列表。'));
    for(const check of checks){
      if(!check.name?.trim()||!Array.isArray(check.argv)||!check.argv.length||!check.argv[0]?.trim())throw Error(t('请填写检查名称和程序；每个输入框是一个参数，无需 shell 引号。'));
      if(check.argv.some(arg=>typeof arg!=='string'||arg.includes('\0')||arg.length>=2000))throw Error(t('检查参数不可含空字符，且每项必须少于 2000 字符。'));
      const cwd=check.cwd??'.';if(typeof cwd!=='string'||cwd.startsWith('/')||cwd.includes('\\')||cwd.includes('\0')||cwd.split('/').some(part=>part==='..'||part==='.git'))throw Error(t('运行目录必须在项目内，例如 . 或 tests。'));
    }
    return checks;
  }
  function health() {
    const node=$('service-status');if(!node)return;
    node.textContent=$('connection').textContent;
    const project=currentProject(), result=readinessCache.get(projectId);
    const counts=state?.task_counts||[],blocked=counts.filter(row=>['blocked','failed','insufficient_evidence','interrupted','ci_failed','release_failed','deploy_failed','regressed'].includes(row.state)).reduce((sum,row)=>sum+row.count,0);
    $('workspace-health').textContent=t(project?.configuration_error?'设置异常':result?.loading?'正在检查运行条件…':result&&!result.ready?'运行条件受阻':result?.ready?'基础条件已就绪，实际效果将在任务中验证。':'运行条件尚未检查')+' · '+t('阻塞或失败任务')+' '+blocked;
    const host=$('workspace-health-evidence');if(!host)return;
    const restore=window.RSIExperience?.detailsSnapshot?.(host);host.replaceChildren();
    const models=el('details');models.append(el('summary',t('模型连接与验证证据')));
    if(!result?.model_evidence?.length)models.append(el('p',t('未知：尚未取得当前模型的验证记录。'),'muted'));
    for(const proof of result?.model_evidence||[])models.append(el('p',t(roleNames[proof.role]||proof.role)+' · '+t(proof.task_verified?'真实任务已验证':proof.tool_tested?'基础工具测试通过':proof.configured?'连接已配置':'需要检查连接')));
    models.append(el('p',t('连接已配置不代表模型调用成功；获取目录与运行准备检查不会启动付费测试。'),'muted'));host.append(models);
    const recent=(state?.runs||[]).filter(run=>run.project===projectId&&(run.failure||['failed','blocked','insufficient_evidence','interrupted'].includes(run.state))).slice(0,3);
    if(recent.length){const failures=el('details');failures.append(el('summary',t('近期失败（当前已载入记录）')));for(const run of recent){failures.append(el('p',stamp(run.ended||run.started)+' · '+(run.failure?failureCopy(run.failure):t(statusNames[run.state]||run.state))));failures.append(raw({run:run.id,failure:run.failure,reason:run.reason},'查看原始诊断'));}host.append(failures);}
    restore?.(host);
  }
  document.addEventListener('DOMContentLoaded',()=>{
    $('checks-add').addEventListener('click',()=>{
      const checks=JSON.parse($('checks-json').value||'[]');checks.push({name:'',cwd:'.',argv:['']});$('checks-json').value=JSON.stringify(checks);renderEditor();$('checks-json').dispatchEvent(new Event('input',{bubbles:true}));$('checks-editor').lastElementChild.querySelector('input').focus();
    });
    $('settings-form').addEventListener('input',dirtyStatus);$('settings-form').addEventListener('change',dirtyStatus);
    new MutationObserver(health).observe($('connection'),{childList:true,characterData:true,subtree:true});
  });
  return {raw,checkList,approval,renderEditor,validateChecks,dirtyStatus,savingStatus,health};
})();
