'use strict';
window.RSIUsage=(()=>{
 let offset=0,sequence=0,detailSequence=0,report=null,renderedOffset=0,searchTimer=null,refreshTimer=null,reportMeta=null,lastError=null,staleNotice=null;
 function clearTimers(){clearTimeout(searchTimer);clearTimeout(refreshTimer);searchTimer=refreshTimer=null;}
 function cancel(){clearTimers();sequence++;$('usage-refresh').disabled=false;pageBar();clearDetail();}
 function pageBar(){if(!report)return;const loading=$('usage-refresh').disabled;
  $('usage-page').textContent=number(report.total)+' '+t('条记录')+' · '+number(report.total?renderedOffset+1:0)+'–'+number(Math.min(renderedOffset+25,report.total));
  $('usage-prev').disabled=loading||renderedOffset===0;$('usage-next').disabled=loading||renderedOffset+25>=report.total;}
 const usageRoleNames={triage:'价值初筛',acceptance:'验收设计'};
 const number=value=>Number(value||0).toLocaleString(language);
 const token=value=>value.unknown_calls?(Number(value.tokens)>0?number(value.tokens)+' + '+t('部分未知'):t('用量未知')):number(value.tokens);
 const taskTitle=row=>row.background?t('后台检查与连接测试'):(row.title||row.task);
 const seconds=value=>Math.round(value||0)+' '+t('秒');
 function localDate(value,nextDay=false){const parts=String(value).split('-').map(Number);if(parts.length!==3||parts.some(n=>!Number.isInteger(n)))return NaN;return new Date(parts[0],parts[1]-1,parts[2]+(nextDay?1:0)).getTime();}
 function range(){const days=$('usage-period').value;if(days!=='custom')return {start:days==='all'?0:Date.now()/1000-Number(days)*86400,end:Date.now()/1000};const start=localDate($('usage-start').value)/1000,end=localDate($('usage-end').value,true)/1000;if(!Number.isFinite(start)||!Number.isFinite(end)||end<=start)throw Error(t('请选择有效的日期范围。'));return {start,end};}
 function parameters(){return new URLSearchParams({...range(),project:$('usage-scope').value==='all'?'':projectId||'',q:$('usage-search').value,sort:$('usage-sort').value,timezone:Intl.DateTimeFormat().resolvedOptions().timeZone||'UTC',offset,limit:25});}
 function selection(){return {period:$('usage-period').value,start:($('usage-start')?.value)||'',end:($('usage-end')?.value)||'',scope:$('usage-scope').value,q:$('usage-search').value,projectName:state?.projects?.find(p=>p.id===projectId)?.name};}
 function describeSelection(choice){const labels={'7':'最近 7 天','30':'最近 30 天',all:'全部时间'};const range=choice.period==='custom'?((choice.start||'?')+' – '+(choice.end||'?')):t(labels[choice.period]||choice.period);const scope=choice.scope==='all'?t('全部项目'):(choice.projectName||t('当前项目'));return [range,scope,choice.q?t('搜索')+' “'+choice.q+'”':''].filter(Boolean).join(' · ');}
 function renderNotice(){
  if(!staleNotice){staleNotice=el('p',undefined,'form-error');staleNotice.id='usage-stale';staleNotice.setAttribute('role','status');const totals=$('usage-totals');if(typeof totals?.before==='function')totals.before(staleNotice);else totals?.parentElement?.insertBefore(staleNotice,totals);}
  if(!lastError){staleNotice.hidden=true;staleNotice.replaceChildren();return;}
  const copy=reportMeta?(lastError.invalidRange?t('请选择有效的日期范围。')+' ':'')+t('用量刷新失败：当前显示「{range}」的数据（最后成功更新 {time}）。本次筛选尚未加载。').replace('{range}',describeSelection(reportMeta.choice)).replace('{time}',stamp(reportMeta.at/1000)):lastError.message?t('用量加载失败：{message}。当前没有可显示的数据，请重试。').replace('{message}',lastError.message):t('用量加载失败。当前没有可显示的数据，请重试。');
  staleNotice.replaceChildren(document.createTextNode(copy),action(t('重试'),load,'text-button'));staleNotice.hidden=false;
 }
 async function load(){
  if(view!=='usage')return;
  clearTimers();const ticket=++sequence,requested=offset;let unsupported=false;$('usage-refresh').disabled=$('usage-prev').disabled=$('usage-next').disabled=true;
  const choice=selection();let params;
  try{params=parameters();}catch(error){offset=renderedOffset;lastError={message:error.message,invalidRange:true};renderNotice();$('usage-refresh').disabled=false;pageBar();return;}
  try{const result=await api('usage?'+params);if(ticket!==sequence||view!=='usage')return;
   const last=Math.max(0,Math.ceil((result.total||0)/25)-1)*25;
   if(requested>last){offset=last;safe(load);return;}
   report=result;reportMeta={choice,params:params.toString(),at:Date.now()};lastError=null;
   renderedOffset=requested;render();renderNotice();}
  catch(error){
   if(ticket!==sequence||view!=='usage')return;
   if(error.status!==404){offset=renderedOffset;lastError={message:error.message||''};renderNotice();return;}
   unsupported=true;report=null;reportMeta=null;lastError=null;renderNotice();
   for(const id of ['usage-totals','usage-role-summary','usage-chart','usage-cost','usage-page'])$(id).replaceChildren();
   $('usage-tasks').replaceChildren(el('p',t('当前服务版本尚不支持用量页面，请先升级服务后再刷新。'),'muted'));
   $('usage-prev').disabled=$('usage-next').disabled=true;
  }finally{if(ticket===sequence){$('usage-refresh').disabled=false;pageBar();clearTimeout(refreshTimer);if(view==='usage'&&!unsupported)refreshTimer=setTimeout(()=>safe(load),document.visibilityState==='hidden'?60000:30000);}}
 }
 function metric(label,value,note){const node=el('div',undefined,'usage-metric');node.append(el('span',t(label)),el('strong',value));if(note)node.append(el('small',t(note)));return node;}
 function render(){if(!report)return;const totals=report.summary,summary=$('usage-totals');summary.replaceChildren(metric('已记录 tokens',token(totals)),metric('任务数',number(totals.tasks)),metric('模型运行耗时',seconds(totals.model_seconds)),metric('缓存读取 tokens',number(totals.cache_read_tokens)));
  const roleBox=$('usage-role-summary'),roleTotals={};for(const row of report.roles||[]){const total=roleTotals[row.role]||(roleTotals[row.role]={tokens:0,unknown_calls:0});total.tokens+=Number(row.tokens||0);total.unknown_calls+=Number(row.unknown_calls||0);}const roleVisible=role=>roleTotals[role].tokens>0||roleTotals[role].unknown_calls>0;const roleOrder=['analysis','planning','acceptance','implementation','review','evolution'],ordered=[...roleOrder.filter(role=>roleTotals[role]&&roleVisible(role)),...Object.keys(roleTotals).filter(role=>!roleOrder.includes(role)&&roleVisible(role))];roleBox.replaceChildren(...ordered.map(role=>{const item=el('span'),total=roleTotals[role];item.append(el('small',t(usageRoleNames[role]||roleNames[role]||role)),el('strong',token(total)+(total.unknown_calls?'':' tokens')));return item;}));roleBox.hidden=!roleBox.childElementCount;
  const chart=$('usage-chart');chart.replaceChildren();chart.hidden=!report.daily.length;chart.setAttribute('aria-label',t('每日用量')+' · '+report.timezone);const max=Math.max(1,...report.daily.map(day=>day.tokens));for(const day of report.daily){const column=el('div',undefined,'usage-column'),bar=el('progress');bar.max=max;bar.value=day.tokens;bar.setAttribute('aria-label',(day.date||new Date(day.day*1000).toISOString().slice(0,10))+' '+token(day));column.title=bar.getAttribute('aria-label');column.append(bar,el('small',(day.date||new Date(day.day*1000).toISOString().slice(0,10)).slice(5)));chart.append(column);}
  $('usage-cost').textContent=t('显示时区')+' · '+report.timezone+' · '+t('费用仅为有价格记录的调用估算，不代表账单。')+' '+(totals.estimated_usd==null?t('价格未知'):'USD '+totals.estimated_usd.toFixed(4))+(totals.unpriced_calls?' · '+number(totals.unpriced_calls)+' '+t('次调用未计入估算'):'');
  const list=$('usage-tasks');list.replaceChildren();for(const row of report.tasks){const article=el('article',undefined,'usage-task'),title=el('div');title.append(el('strong',taskTitle(row)),el('small',(state.projects.find(p=>p.id===row.project)?.name||t('通用'))+' · '+t(statusNames[row.state]||row.state||'后台检查')));const metrics=el('div',undefined,'usage-task-numbers');metrics.append(el('strong',token(row)),el('small',seconds(row.model_seconds)+' · '+row.attempts+' '+t('轮尝试')));article.append(title,metrics);if(row.task)article.append(action(t('查看用量明细'),()=>detail(row.task,taskTitle(row)),'text-button'));else article.append(el('small',row.models||'','muted'));list.append(article);}if(!report.tasks.length)list.append(el('p',t('所选时间没有用量记录。'),'muted'));
  pageBar();
 }
 async function detail(task,title,page=0,meta=reportMeta,pagination=false){
  if(!meta)return;
  const ticket=++detailSequence,params=new URLSearchParams(meta.params),chunk=Number(params.get('limit'));
  params.set('task',task);params.delete('q');
  const dialog=$('usage-detail'),content=$('usage-detail-content');
  const current=()=>ticket===detailSequence&&view==='usage'&&(!pagination||dialog.open);
  let data;
  try{
   while(true){
    params.set('offset',page);
    data=await api('usage?'+params);
    if(!current())return;
    if(!data.call_total){page=0;break;}
    if(data.calls.length||page<data.call_total)break;
    // The last valid offset is strictly smaller, even if calls keep disappearing.
    page=Math.floor((data.call_total-1)/chunk)*chunk;
   }
  }catch(error){
   if(!current())return;
   if(!pagination)throw error;
   let notice=content.querySelector('[data-form-error]');
   if(!notice){
    notice=el('p',undefined,'form-error');notice.dataset.formError='';notice.setAttribute('role','status');content.append(notice);
   }
   notice.replaceChildren(document.createTextNode(t('无法加载此页用量明细，仍显示上次加载的记录。')),action(t('重试'),()=>detail(task,title,page,meta,true),'text-button'));
   return;
  }
  content.replaceChildren(el('h2',title||task),el('p',t('所选时间内累计，包含失败调用与所有重试。'),'muted'),el('p',describeSelection(meta.choice)+' · '+stamp(meta.at/1000),'muted'));
  const roles=el('div',undefined,'usage-role-list');for(const row of data.roles){const line=el('div',undefined,'usage-task');line.append(el('span',t(usageRoleNames[row.role]||roleNames[row.role]||row.role)),el('small',row.provider+' / '+row.model+' · '+row.effort),el('strong',token(row)));roles.append(line);}content.append(roles);
  for(const row of data.runs||[]){const line=el('p',undefined,'usage-run');line.textContent=row.id+' · '+token(row)+' tokens · '+seconds(row.model_seconds)+' · '+t('阶段内额外调用')+' '+number(row.retry_calls)+' · '+t('复用已验证阶段')+' '+number(row.recovered_stages);content.append(line);}
  if(data.runs_truncated||data.stages_truncated||data.retries_truncated)content.append(el('p',t('分组明细已达到显示上限，汇总仍包含全部调用。'),'muted'));
  for(const row of data.references?.groups||[]){const history=row.history,line=el('p',undefined,'usage-reference');line.append(el('strong',t('历史参考区间')+' · '+t(usageRoleNames[row.role]||roleNames[row.role]||row.role)+' / '+row.model));
   line.append(el('small',history.tokens?number(history.tokens.p25)+'–'+number(history.tokens.p75)+' tokens · '+t('参考样本数')+' '+history.samples+'/'+history.denominator:t('样本不足，暂不提供参考区间')));content.append(line);}
  if(data.references?.groups?.length)content.append(el('p',t('参考为窗口前同项目、任务类型、阶段与模型的每次调用中间一半范围，不是任务费用预测。'),'muted'));
  if(data.summary?.priced_calls!=null)content.append(el('p',t('已计价调用')+' '+number(data.summary.priced_calls)+' · '+t('未计价调用')+' '+number(data.summary.unpriced_calls),'muted'));
  for(const row of data.calls){const line=el('div',undefined,'usage-call');line.append(el('strong',t(usageRoleNames[row.role]||roleNames[row.role]||row.role)+' · '+row.model),el('small',stamp(row.created)+' · '+row.provider+' · '+row.effort+' · '+t(row.state==='done'?'已完成':row.state==='reserved'?'等待返回用量':statusNames[row.state]||row.state)),el('p',t('输入')+' '+(row.usage_known?number(row.input_tokens):t('未知'))+' / '+t('输出')+' '+(row.usage_known?number(row.output_tokens):t('未知'))+' / '+t('缓存读取')+' '+(row.usage_known?number(row.cache_read_tokens):t('未知'))+' / '+t('缓存写入')+' '+(row.usage_known?number(row.cache_write_tokens):t('未知'))),el('small',(row.usage_known?number(row.tokens):t('用量未知'))+' tokens · '+seconds(row.seconds)+' · '+t(({http_request:'API 请求',codex_session:'Codex 会话',opencode_session:'OpenCode 会话',claude_code_session:'Claude Code 会话',pi_session:'pi 会话',unknown:'计量单位未知'})[row.unit]||row.unit)));content.append(line);}
  const pages=el('div',undefined,'task-pagination');if(page)pages.append(action(t('上一页'),()=>detail(task,title,Math.max(0,page-chunk),meta,true)));pages.append(el('span',number(data.call_total)+' '+t('次调用')));if(page+chunk<data.call_total)pages.append(action(t('下一页'),()=>detail(task,title,page+chunk,meta,true)));content.append(pages);if(!dialog.open){const previousFocus=document.activeElement;dialog.addEventListener('close',()=>previousFocus?.focus?.(),{once:true});dialog.showModal();}
 }
 function clearDetail(){detailSequence++;const dialog=$('usage-detail');if(dialog.open)dialog.close();}
 function show(){cancel();offset=0;safe(load);}
 document.addEventListener('DOMContentLoaded',()=>{
  new MutationObserver(()=>{if($('view-usage').hidden)cancel();}).observe($('view-usage'),{attributes:true,attributeFilter:['hidden']});
  for(const id of ['usage-period','usage-scope','usage-sort','usage-start','usage-end'])$(id).addEventListener('change',()=>{$('usage-custom').hidden=$('usage-period').value!=='custom';show();});
  $('usage-search').addEventListener('input',()=>{cancel();offset=0;if(view==='usage')searchTimer=setTimeout(show,350);});
  $('usage-detail').addEventListener('close',()=>{if(!$('usage-detail').open)detailSequence++;});
  $('usage-refresh').onclick=()=>safe(load);$('usage-prev').onclick=()=>{offset=Math.max(0,offset-25);safe(load);};$('usage-next').onclick=()=>{offset+=25;safe(load);};
  $('project-select').addEventListener('change',()=>{if(view==='usage')show();else cancel();});
 });
 return {show,translate:()=>{render();renderNotice();clearDetail();}};
})();
