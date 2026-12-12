'use strict';
window.RSIModelCenter = (() => {
  const presets = {
    custom: {name:'我的中转站',protocol:'chat_completions',base_url:'',env_key:'MODEL_API_KEY'},
    magpie: {name:'Magpie',protocol:'chat_completions',base_url:'http://127.0.0.1:3425/v1',env_key:''},
    opencode_go: {name:'OpenCode Go',protocol:'chat_completions',base_url:'',env_key:'OPENCODE_API_KEY'},
    openai: {name:'OpenAI API',protocol:'responses',base_url:'https://api.openai.com/v1',env_key:'OPENAI_API_KEY'},
    anthropic: {name:'Anthropic',protocol:'anthropic',base_url:'https://api.anthropic.com/v1',env_key:'ANTHROPIC_API_KEY'},
    gemini: {name:'Gemini',protocol:'gemini',base_url:'https://generativelanguage.googleapis.com/v1beta',env_key:'GEMINI_API_KEY'},
    deepseek: {name:'DeepSeek',protocol:'chat_completions',base_url:'https://api.deepseek.com',env_key:'DEEPSEEK_API_KEY'},
    ollama: {name:'Ollama API',protocol:'ollama',base_url:'http://127.0.0.1:11434',env_key:''},
    lmstudio: {name:'LM Studio API',protocol:'chat_completions',base_url:'http://127.0.0.1:1234/v1',env_key:''}
  };
  const errors = {
    write_not_enabled:'Claude Code 仅支持只读角色，请为代码实现选择其他引擎。',
    catalog_busy:'此连接正在刷新模型目录，请稍候。',probe_busy:'同时测试的模型已达上限，请稍候重试。',
    invalid_credential_registry:'凭据清理登记损坏，请保留状态并检查诊断。',credential_registry_full:'待清理凭据过多，请先完成凭据清理。',
    missing_key:'请填写密钥；环境变量不可用时，可改用钥匙串或会话密钥。', auth:'认证失败，请检查密钥及账号权限。',
    unsupported:'服务未提供标准模型目录，可添加自定义模型。',rate_limit:'请求被限流，请稍后重试。',
    connection:'无法连接服务，请检查地址及本地服务状态。',timeout:'请求超时，请重试。',
    http_error:'模型服务暂时不可用，请稍后重试。',invalid_response:'模型目录格式不兼容，可添加自定义模型。',
    too_large:'模型目录过大，可添加自定义模型。',invalid_provider:'请检查模型服务名称、地址及接口协议。',
    keychain_unavailable:'此系统不支持 macOS 钥匙串，请选择会话密钥或环境变量。',
    keychain_locked:'钥匙串已锁定或访问被取消，请解锁后重试。',keychain_failed:'无法访问系统钥匙串，请重试或改用会话密钥。',
    invalid_key:'密钥格式不正确，请重新填写。',provider_in_use:'此连接仍被角色或备用模型使用，请先更换相关配置。',
    builtin_provider:'内置连接不能移除。',unknown_provider:'此连接已不存在，请刷新列表。',
    connection_changed:'连接配置已经改变，请重新获取或测试。',update_in_progress:'服务正在更新，请稍后重试。',
    codex_missing:'未找到 Codex CLI，请安装并登录。',opencode_missing:'未找到 OpenCode，请安装后重新获取模型。',opencode_error:'无法读取 OpenCode 模型，请检查连接配置和 CLI 版本。',opencode_version_unknown:'无法确认 OpenCode 版本，请升级 Adaptive RSI，或临时使用 OpenCode 1.19.3。',codex_error:'无法读取 Codex 模型目录，请检查 CLI 版本和登录状态。',
    provider_paused:'模型服务连续失败已暂停，请检查配置后恢复请求。',model_missing:'模型不存在或当前账号不可用，请重新获取目录。',tool_format:'模型未返回符合要求的工具结果，请检查协议与模型能力。',probe_failed:'基础能力测试未通过，请检查账号权限、推理参数和模型工具能力。',
    budget_exhausted:'模型服务暂未提供调用，请检查服务账号用量或稍后重试。',default_effort_required:'此接口要求使用服务默认思考深度。',
    unsupported_model_kind:'此模型类型不能用于当前代码任务。',invalid_model:'请填写有效的模型 ID 和名称。',invalid_capability:'能力覆盖必须使用正整数，并保证输出上限不超过上下文上限。',invalid_routes:'角色配置不完整，请重新选择。'
  };
  const purpose = {analysis:'查找有依据的改进',planning:'判断是否值得执行',implementation:'实现并补充验证',review:'检查正确性与可维护性',evolution:'分析证据与提出待验证改动'};
  const drafts = new Map(), baselines = new Map(), jobs = new Set(), resuming = new Set(), removing = new Set(), savingRoutes = new Map(), inheritanceResets = new Map();
  const initialTab=location.href?new URLSearchParams(String(location.hash||'').replace(/^#/, '')).get('modelTab'):null;
  let data, active='openai', scope=null, tab=initialTab==='roles'?'roles':'providers', sequence=0, editing=null, editorSession=null, probeSession=null, probeRun=null, picking=null, loading=false;
  const probeWaitNotices=new Map();
  const probeTargetKey=({project,provider,model})=>JSON.stringify([project,provider,model]);
  const probeStopped='已停止等待；测试可能仍在服务端继续、产生费用并记录结果。';
  let feedbackKey='',feedbackError=false,modelPage=0,pickerPage=0,pickerSession=null,priceSession=null,capabilityTarget=null;
  const pageSize=20;
  const priceFields=[['input','mc-price-input-tokens'],['output','mc-price-output'],['cache_read','mc-price-cache-read'],['cache_write','mc-price-cache-write']];
  const scopeKey = () => scope || 'global';
  const safeRoute = route => ({provider:route.provider,model:route.model,effort:route.effort||'default',fallback:route.fallback?{provider:route.fallback.provider,model:route.fallback.model,effort:route.fallback.effort||'default'}:null});
  const safeRoutes = routes => Object.fromEntries(Object.entries(routes||{}).map(([role,route])=>[role,safeRoute(route)]));
  function routeDraft(baseline,routes,key){
    return {baseline:safeRoutes(baseline),routes:safeRoutes(routes),resetInheritance:inheritanceResets.has(key),resetModels:inheritanceResets.get(key)?.models};
  }
  function persistRouteDraft(){
    if(!data||!routes())return;const key=scopeKey(),draft=routeDraft(data.models,routes(),key);
    if(!draft.resetInheritance&&JSON.stringify(draft.baseline)===JSON.stringify(draft.routes))window.RSIDraftStore?.remove('routes',key);
    else window.RSIDraftStore?.set('routes',key,draft);
  }
  function inheritedRoles(models,reset){
    return reset?.models?Object.keys(models).filter(role=>JSON.stringify(safeRoute(models[role]))===JSON.stringify(reset.models[role])):[];
  }
  function rebaseReset(models,reset){
    for(const role of inheritedRoles(models,reset)){
      models[role]=structuredClone(data.global_models[role]);
      reset.models[role]=safeRoute(data.global_models[role]);
    }
  }
  const selected = () => data?.providers.find(p=>p.id===active);
  const routes = () => drafts.get(scopeKey());
  const modified = () => data?.project===scope && routes() && (inheritanceResets.has(scopeKey())||JSON.stringify(routes())!==JSON.stringify(data.models));
  const resetConflict = key => inheritanceResets.has(key)&&!inheritanceResets.get(key).models;
  const resetConflictCopy = '重置草稿缺少继承基线，已保留修改。请重新点击「跟随通用设置」后再保存，或撤销修改。';
  const jobKey = (provider,project=scope) => (project||'global')+':'+provider;
  function errorCopy(code,fallback='模型服务暂时不可用，请稍后重试。'){
    const match=String(code||'').match(/^opencode_incompatible_(\d+\.\d+\.\d+)$/);
    if(match)return t('已检测到 OpenCode ')+match[1]+t('，当前命令参数不兼容。请升级 Adaptive RSI，或临时使用 OpenCode 1.19.3。');
    return t(errors[code]||fallback);
  }
  const message = error => errorCopy(error.code,error.message);
  let feedbackVersion=0, routeFeedback=false;
  function renderStatus(){
    $('mc-feedback').textContent=t(feedbackKey);$('mc-feedback').classList.toggle('mc-error',feedbackError);
  }
  function setStatus(text,error=false,fromRoutes=false){
    feedbackVersion++;routeFeedback=fromRoutes;
    feedbackKey=Object.hasOwn(english,text)?text:Object.entries(english).find(([,value])=>value===text)?.[0]||text;
    feedbackError=error;renderStatus();
  }
  function info(text,cls='mc-secondary'){return el('span',text,cls);}
  function findModel(route){return data?.providers.find(p=>p.id===route.provider)?.catalog.models.find(m=>m.id===route.model);}
  async function load({reset=false,reportError=true,beforeRender}={}){
    if(!state)return;
    const ticket=++sequence,requested=scope;
    loading=true;
    if(!data||data.project!==scope){
      $('view-models').removeAttribute('data-scope');
      for(const id of ['mc-provider-list','mc-model-list','mc-role-list','mc-extra-role-list'])$(id).replaceChildren();
      $('mc-provider-name').textContent=t('正在读取配置…');$('mc-inheritance').textContent='';$('mc-dirty').textContent='';
      $('mc-provider-address').textContent='';$('mc-credential-status').textContent='';$('mc-catalog-status').textContent='';
      $('mc-scope-note').textContent=t('正在读取所选范围的配置…');
      for(const id of ['mc-save-routes','mc-add-provider','mc-fetch','mc-edit-provider','mc-remove-provider','mc-add-model','mc-reset-inheritance','mc-undo','mc-resume'])$(id).disabled=true;
    }
    let snapshot;
    try{snapshot=await api('model-center'+(scope?'?project='+encodeURIComponent(scope):''));}
    catch(error){if(ticket===sequence){loading=false;if(reportError)setStatus(message(error),true);}throw error;}
    if(ticket!==sequence||requested!==scope)return;
    data=snapshot;loading=false;
    const key=scopeKey(),previous=baselines.get(key),draft=drafts.get(key);let conflicts=false;
    if((typeof reset==='function'?reset():reset)||!draft){
      const saved=window.RSIDraftStore?.get('routes',key),restored=structuredClone(data.models);
      if(saved?.baseline&&saved?.routes){
        if(scope&&saved.resetInheritance){
          const reset={models:saved.resetModels};inheritanceResets.set(key,reset);
          for(const role of Object.keys(data.models))if(saved.routes[role])restored[role]={...data.models[role],...saved.routes[role]};
          rebaseReset(restored,reset);
        }else for(const role of Object.keys(data.models)){const old=saved.baseline[role],incoming=safeRoute(data.models[role]),candidate=saved.routes[role];if(candidate&&JSON.stringify(old)===JSON.stringify(incoming))restored[role]={...data.models[role],...candidate};else if(candidate&&JSON.stringify(candidate)!==JSON.stringify(incoming))conflicts=true;}
        drafts.set(key,restored);
      }else drafts.set(key,restored);
    }else if(inheritanceResets.has(key)){
      if(!savingRoutes.get(key)?.posting)rebaseReset(draft,inheritanceResets.get(key));
    }else if(previous&&!savingRoutes.get(key)?.posting)for(const role of Object.keys(data.models)){
      // 仅在服务端基线未变化时保留本地分工草稿。
      const unchanged=JSON.stringify(draft[role])===JSON.stringify(previous[role]);
      if(unchanged)draft[role]=structuredClone(data.models[role]);
      else if(JSON.stringify(safeRoute(previous[role]))!==JSON.stringify(safeRoute(data.models[role]))){draft[role]=structuredClone(data.models[role]);conflicts=true;}
    }
    baselines.set(key,structuredClone(data.models));
    beforeRender?.();
    if(!selected())selectProvider(data.providers[0].id);
    render();if(conflicts)setStatus(t('服务器模型设置已变化，冲突分工未从旧草稿恢复。'),true,true);
  }
  let diagnosisSequence=0, connectionViewVersion=0;
  function invalidateConnectionView(){diagnosisSequence++;connectionViewVersion++;}
  function selectProvider(next){if(active!==next)invalidateConnectionView();active=next;}
  let routeViewVersion=0, ownsAdvancedView=null;
  function invalidateRouteView(){
    routeViewVersion++;ownsAdvancedView=null;pickerSession=null;
    for(const id of ['mc-advanced-dialog','mc-picker-dialog']){
      const dialog=$(id);if(dialog.open)dialog.close();
    }
    if(routeFeedback)setStatus('');
  }
  function routeViewOwner(project){
    const version=routeViewVersion;
    return ()=>version===routeViewVersion&&scope===project&&tab==='roles'&&!$('view-models').hidden;
  }
  function selectTab(next){if(tab!==next){invalidateConnectionView();invalidateRouteView();}tab=next;}
  function connectionFeedbackOwner(provider,project){
    const viewVersion=connectionViewVersion;
    return ()=>viewVersion===connectionViewVersion&&scope===project&&active===provider&&tab==='providers'&&!$('view-models').hidden;
  }
  const pendingModelEnables=new Map();
  const modelPreferenceKey=(project,provider,model)=>JSON.stringify([project,provider,model]);
  async function saveModelPreference(provider,model,checkbox){
    const project=scope,ownsFeedback=connectionFeedbackOwner(provider,project);
    const key=modelPreferenceKey(project,provider,model.id);
    if(checkbox){
      if(pendingModelEnables.has(key))return;
      pendingModelEnables.set(key,model.enabled);
      checkbox.disabled=true;
    }
    try{
      try{await api('model-center/model',{project,provider,model});}
      catch(error){
        if(ownsFeedback()){
          error.message=message(error);setStatus(error.message,true);
          if(!checkbox)throw error;
        }
        return;
      }
      if(ownsFeedback()&&checkbox)setStatus(t('模型选择范围已保存。'));
      if(scope!==project)return;
      // The POST has committed. Keep the confirmed fields even if the catalog read fails.
      const snapshot=data;
      if(snapshot?.project===project){
        const saved=snapshot.providers.find(item=>item.id===provider)?.catalog.models.find(item=>item.id===model.id);
        if(saved)Object.assign(saved,model);
      }
      try{await load({reportError:false});}
      catch{
        if(!checkbox&&scope===project&&data===snapshot&&data?.project===project&&active===provider&&!loading)renderModels();
      }
    }finally{
      if(checkbox){
        pendingModelEnables.delete(key);
        if(scope===project&&data?.project===project&&active===provider&&!loading&&!$('view-models').hidden)renderModels();
      }
    }
  }
  async function resumeProvider(){
    const project=scope,provider=active,key=jobKey(provider,project);
    if(data?.project!==project||!selected()?.health.paused||tab!=='providers'||$('view-models').hidden||resuming.has(key))return;
    const ownsFeedback=connectionFeedbackOwner(provider,project);
    resuming.add(key);$('mc-resume').disabled=true;
    try{
      try{await api('model-center/resume',{provider,project});}
      catch(error){
        if(ownsFeedback()){
          error.message=message(error);setStatus(error.message,true);throw error;
        }
        return;
      }
      if(scope!==project)return;
      // The POST reset the health mark. Keep it cleared if the snapshot read fails.
      const saved=data?.project===project&&data.providers.find(item=>item.id===provider);
      if(saved)saved.health={paused:false,failures:0};
      try{await load({reportError:false});}catch{}
      if(ownsFeedback())setStatus(t('已恢复请求，下次调用将重新检查。'));
    }finally{
      resuming.delete(key);
      if(scope===project&&data?.project===project&&active===provider&&!loading)renderProviderHealth(selected());
    }
  }
  function render(){
    if(!data||loading||data.project!==scope)return;
    $('view-models').dataset.scope=scopeKey();
    for(const id of ['mc-add-provider','mc-edit-provider','mc-add-model','mc-reset-inheritance'])$(id).disabled=false;
    $('mc-scope').value=scope?'project':'global';
    $('mc-scope').querySelector('[value="project"]').disabled=!projectId;
    $('mc-scope-note').textContent=scope?t('当前项目的模型服务与角色覆盖独立保存。'):t('模型服务与角色默认供各项目继承使用。');
    $('mc-scope-note').hidden=tab!=='providers';
    document.querySelectorAll('[data-mc-tab]').forEach(button=>{const on=button.dataset.mcTab===tab;button.setAttribute('aria-selected',String(on));button.tabIndex=on?0:-1;});
    $('mc-providers-panel').hidden=tab!=='providers';$('mc-roles-panel').hidden=tab!=='roles';
    renderProviders();renderProvider();renderRoles();
  }
  function renderProviders(){
    const list=$('mc-provider-list');list.replaceChildren();
    for(const provider of data.providers){
      const button=action('',()=>{selectProvider(provider.id);modelPage=0;$('mc-search').value='';setStatus('');render();},'mc-provider');
      button.setAttribute('aria-pressed',String(provider.id===active));button.setAttribute('aria-label',provider.name);
      const symbol=el('span',provider.name.slice(0,1).toUpperCase(),'mc-provider-symbol'),copy=el('span',undefined,'mc-provider-copy');
      copy.append(el('strong',provider.id==='openai'?t('Codex 登录'):provider.name));
      copy.append(el('small',['claude_code','pi'].includes(provider.protocol)?t(provider.write_status==='requires_isolated_snapshot_and_tools'?'隔离快照内受控写入':'仅限只读角色'):['openai','opencode'].includes(provider.id)?t('本机账户'):provider.credential_status==='missing'?t('待配置凭据'):provider.builtin?t('本地服务'):protocolName(provider.protocol)));
      button.append(symbol,copy);list.append(button);
    }
  }
  function protocolName(protocol){return {codex:'Codex / Responses',responses:'Responses API',chat_completions:'Chat Completions',anthropic:'Anthropic Messages',gemini:'Gemini',ollama:'Ollama API',codex_login:t('本机账户')}[protocol]||protocol;}
  function diagnosticDialog(title){
    const box=el('dialog',undefined,'experience-dialog'),heading=el('div',undefined,'dialog-heading'),previousFocus=document.activeElement;
    const close=el('button',t('关闭'),'text-button');close.addEventListener('click',()=>box.close());
    box.addEventListener('close',()=>{box.remove();previousFocus?.focus?.();});
    heading.append(el('h2',t(title)),close);
    box.append(heading);document.body.append(box);box.showModal();return box;
  }
  function renderProviderHealth(provider){
    $('mc-health').hidden=!provider.health.paused&&!provider.health.failures;
    $('mc-health-status').textContent=provider.health.paused?t('连续失败已暂停')+' · '+t(errors[provider.health.code]||''):t('连续故障次数')+' '+provider.health.failures+' / 3';
    $('mc-resume').hidden=!provider.health.paused;
    $('mc-resume').disabled=resuming.has(jobKey(provider.id));
  }
  function renderProvider(){
    const provider=selected(),catalog=provider.catalog;
    $('mc-provider-name').textContent=provider.id==='openai'?t('Codex 登录'):provider.name;
    $('mc-provider-address').textContent=provider.protocol==='pi'?t('使用独立的 PI_ANTHROPIC_API_KEY，按 CLI 会话记录。'):provider.protocol==='claude_code'?t('使用独立的 CLAUDE_CODE_OAUTH_TOKEN，按 CLI 会话记录。'):provider.base_url||t(provider.id==='opencode'?'沿用此运行机器的 OpenCode 连接':'沿用本机 Codex 账户');
    const credential={login:'使用 Codex 登录',opencode:'使用 OpenCode 连接',configured:'凭据已配置',stored:'密钥已存入钥匙串',file:'密钥已保存到本机私有文件',missing:'待配置凭据',not_required:'无需密钥'};
    $('mc-credential-status').textContent=t(credential[provider.credential_status]);
    $('mc-catalog-status').textContent=catalog.fetched?t('已获取模型列表'):t('尚未获取模型列表');
    $('mc-catalog-status').className='badge '+(catalog.fetched?'good':'neutral');
    $('mc-refreshed').textContent=catalog.fetched?t('更新于 ')+stamp(catalog.fetched):'';
    $('mc-edit-provider').hidden=provider.builtin;$('mc-remove-provider').hidden=provider.builtin;
    $('mc-remove-provider').disabled=removing.has(jobKey(provider.id));
    $('mc-fetch').disabled=jobs.has(jobKey(provider.id));$('mc-fetch').textContent=t(jobs.has(jobKey(provider.id))?'获取中…':'获取模型');
    $('mc-directory-error').hidden=!catalog.error;
    $('mc-directory-error').textContent=catalog.error?errorCopy(catalog.error):'';
    const oauthAccount=['openai','opencode'].includes(provider.id);
    const connected=oauthAccount&&!!window.RSIAuth?.isConnected?.(provider.id);
    // OAuth 连接以本机登录状态为准；密钥/本地连接凭据由「连接设置」管理，无需密钥或已配置即完成，待配置时保持当前步骤。
    const accountReady=connected||(!oauthAccount&&provider.credential_status!=='missing');
    $('mc-step-provider').dataset.state='done';
    $('mc-step-account').dataset.state=accountReady?'done':'current';
    $('mc-step-models').dataset.state=catalog.fetched?'done':accountReady?'current':'pending';
    $('mc-truncated').hidden=!catalog.truncated;
    renderProviderHealth(provider);
    let diagnostics=$('mc-diagnostics');
    if(!diagnostics){diagnostics=el('button',t('只读诊断'),'mc-text-button');diagnostics.id='mc-diagnostics';diagnostics.type='button';$('mc-health').after(diagnostics);}
    diagnostics.onclick=async()=>{
      const model=provider.catalog.models.find(item=>item.enabled)?.id||provider.catalog.models[0]?.id;
      if(!model||data?.project!==scope||active!==provider.id||tab!=='providers'||$('view-models').hidden)return;
      const ticket=++diagnosisSequence;
      try{
        const result=await api('model-center/diagnose',{provider:provider.id,model,project:scope});
        if(ticket!==diagnosisSequence)return;
        const box=diagnosticDialog(t('模型路由诊断')),body=el('pre',JSON.stringify(result,null,2));
        box.append(el('p',t('本次只读取本地状态，不发送模型请求，也不产生费用。'),'muted'),body);
      }catch(error){
        if(ticket===diagnosisSequence)await safe(()=>{throw error;});
      }
    };
    const authProvider=provider.id,authScope=scope;window.RSIAuth?.show(authProvider,()=>fetchProvider(authProvider,authScope,true));
    renderModels();
  }
  function tokenSize(value){
    if(!Number.isFinite(Number(value))||Number(value)<=0)return '—';
    const size=Number(value);
    if(size>=1000000)return (size/1000000).toFixed(2).replace(/\.?0+$/,'')+'M';
    if(size>=1000)return Math.round(size/1000)+'K';
    return String(size);
  }
  function capabilitySource(capability){
    return t({manual:'人工覆盖',known_model:'官方文档',inferred_family:'推断值',conservative_default:'保守默认值'}[capability?.source]||'未知来源');
  }
  function capabilityStatus(capability){
    const parts=[t('能力'),capabilitySource(capability),t('上下文')+' '+tokenSize(capability?.context_tokens),t('输出')+' '+tokenSize(capability?.max_output_tokens)];
    if(capability?.updated_at)parts.push(t(capability.source==='manual'?'覆盖日期':'规则核对')+' '+capability.updated_at);
    return parts.join(' · ');
  }
  function renderModels(){
    const provider=selected(),query=$('mc-search').value.toLowerCase(),list=$('mc-model-list');list.replaceChildren();
    const models=provider.catalog.models;
    $('mc-model-count').textContent=models.length;
    $('mc-enabled-count').textContent=models.filter(m=>m.enabled).length+' '+t('个已启用');
    const filter=$('mc-model-filter').value;
    const matches=models.filter(m=>(m.name+' '+m.id).toLowerCase().includes(query)&&(filter==='all'||filter==='enabled'&&m.enabled||filter==='favorite'&&m.favorite));
    const pages=Math.max(1,Math.ceil(matches.length/pageSize));modelPage=Math.min(modelPage,pages-1);
    $('mc-page').textContent=(modelPage+1)+' / '+pages+' · '+matches.length+' '+t('个模型');$('mc-prev').disabled=modelPage===0;$('mc-next').disabled=modelPage===pages-1;
    for(const model of matches.slice(modelPage*pageSize,(modelPage+1)*pageSize)){
      const row=el('div',undefined,'mc-model-row'),copy=el('div',undefined,'mc-model-copy');
      copy.append(el('strong',model.name));if(model.name!==model.id)copy.append(el('code',model.id));
      const status=[];
      if(model.last_attempt)status.push(t('最近测试未执行')+' · '+model.last_attempt.effort+' · '+t(errors[model.last_attempt.code]||''));
      if(model.missing)status.push(t('目录中已失效'));
      else if(model.manual)status.push(t('自定义模型'));
      else if(model.configured&&!provider.catalog.fetched)status.push(t('当前配置 · 尚未获取模型列表'));
      if(model.kind)status.push(t('不适合代码任务的模型')+' · '+model.kind);
      const latest=Object.values(model.probes||{}).sort((a,b)=>b.at-a.at)[0];
      if(latest?.state==='fail')status.push(t('最近测试失败')+' · '+latest.effort+' · '+t(errors[latest.code]||''));
      if(model.verified)status.push(t('基础能力测试通过')+' · '+stamp(model.verified.at)+' · '+model.verified.effort+(model.verified.version?' · v'+model.verified.version:'')+' · '+t('仅适用于当时的连接与运行环境'));
      if(model.capabilities)status.push(capabilityStatus(model.capabilities));
      if(model.capabilities?.override_error)status.push(t('人工覆盖无效，已按基础规则显示'));

      if(!model.kind&&!model.verified&&!latest)status.push(t('尚未进行模型测试'));
      if(status.length)copy.append(el('small',status.join(' · ')));
      if(model.probes)for(const proof of Object.values(model.probes)){if(proof.state==='pass'&&proof.effort!==model.verified?.effort)copy.append(el('small',t('基础能力测试通过')+' · '+proof.effort+' · '+stamp(proof.at)));}
      if(model.unit_price!=null)copy.append(el('small',t('估算价格')+' · $'+model.unit_price+' / 1M tokens'));
      if(model.prices)for(const [key,label] of [['input','输入'],['output','输出'],['cache_read','缓存读取'],['cache_write','缓存写入']])if(model.prices[key]!=null)copy.append(el('small',t(label)+' · $'+model.prices[key]+' / 1M tokens'));
      const controls=el('div',undefined,'mc-model-actions'),label=el('label',undefined,'mc-enable'),checkbox=el('input');
      const pendingEnable=pendingModelEnables.get(modelPreferenceKey(scope,provider.id,model.id));
      checkbox.type='checkbox';checkbox.checked=pendingEnable??!!model.enabled;checkbox.disabled=!!model.kind||pendingEnable!==undefined;checkbox.setAttribute('aria-label',t('启用模型')+' '+model.name);
      label.title=t('此开关只控制模型选择列表；已有角色配置和正在运行的任务继续使用原来的模型。');
      checkbox.addEventListener('change',()=>safe(()=>saveModelPreference(provider.id,{id:model.id,enabled:checkbox.checked},checkbox)));
      label.append(checkbox,document.createTextNode(t('启用')));
      const test=action(t('测试模型'),()=>openProbe(provider,model),'mc-text-button');test.disabled=!!model.kind;test.setAttribute('aria-label',t('测试模型')+' '+model.name);
      const favorite=action(t(model.favorite?'取消收藏':'收藏'),()=>saveModelPreference(provider.id,{id:model.id,favorite:!model.favorite}),'mc-text-button');
      const price=action(t('估算价格'),()=>openPrice(provider,model),'mc-text-button');
      const more=el('details',undefined,'model-more'),menu=el('div',undefined,'model-more-actions');more.append(el('summary',t('更多')));menu.append(favorite,test,price,action(t('能力元数据'),()=>openCapabilities(provider,model),'mc-text-button'));more.append(menu);controls.append(label,more);row.append(copy,controls);list.append(row);
    }
    if(!matches.length)list.append(el('p',t(models.length?'没有匹配的模型。':'连接后点击「获取模型」，也可以添加自定义模型。'),'mc-empty'));
  }
  function openPrice(provider,model){
    const dialog=$('mc-price-dialog'),project=scope,ownsFeedback=connectionFeedbackOwner(provider.id,project);
    if(dialog.open||data?.project!==project||!ownsFeedback())return;
    const snapshot={unit_price:model.unit_price==null?'':String(model.unit_price)};
    for(const [key] of priceFields)snapshot[key]=model.prices?.[key]==null?'':String(model.prices[key]);
    priceSession={project,provider:provider.id,model:model.id,snapshot,ownsFeedback};
    $('mc-price-target').textContent=provider.name+' / '+model.id;
    $('mc-price-input').value=snapshot.unit_price;
    for(const [key,id] of priceFields)$(id).value=snapshot[key];
    $('mc-price-error').textContent='';
    $('mc-price-form').querySelector('button[type="submit"]').disabled=false;
    dialog.showModal();
  }
  function capabilityDialog(){
    let box=$('mc-capability-dialog');
    if(box)return box;
    box=el('dialog',undefined,'mc-dialog');box.id='mc-capability-dialog';
    const form=el('form');form.id='mc-capability-form';
    const heading=el('div',undefined,'dialog-heading');
    const title=el('h2',t('能力元数据'));title.id='mc-capability-title';
    const close=el('button','×','icon-button');close.type='button';close.setAttribute('aria-label',t('关闭'));close.addEventListener('click',()=>box.close());
    heading.append(title,close);
    const target=el('p');target.id='mc-capability-target';target.className='mc-secondary';
    const summary=el('p');summary.id='mc-capability-summary';summary.className='mc-dialog-hint';
    const field=(id,label,type='text',attrs={})=>{const wrapper=el('label'),input=el('input');input.id=id;input.type=type;Object.assign(input,attrs);wrapper.append(t(label),input);return wrapper;};
    const hint=el('p',t('日期只表示能力规则的核对或人工覆盖时间，不代表供应商的模型变更日期。'),'mc-dialog-hint');
    const error=el('p');error.id='mc-capability-error';error.className='mc-error';error.setAttribute('role','alert');
    const actions=el('div',undefined,'mc-dialog-actions');
    const clear=el('button',t('清除人工覆盖'),'text-button');clear.id='mc-capability-clear';clear.type='button';
    const save=el('button',t('保存能力元数据'),'button primary');save.id='mc-capability-save';save.type='submit';
    actions.append(clear,save);
    form.append(heading,target,summary,
      field('mc-capability-context','上下文上限（tokens）','number',{min:'1',step:'1'}),
      field('mc-capability-output','单次输出上限（tokens）','number',{min:'1',step:'1'}),
      field('mc-capability-source-url','来源链接（可选）','url',{placeholder:'https://'}),
      field('mc-capability-note','备注（可选）'),
      hint,error,actions);
    box.append(form);document.body.append(box);
    // 每次打开替换目标，迟到的 close 事件无需修改新表单的状态。
    clear.addEventListener('click',()=>safe(()=>updateCapabilities(true)));
    form.addEventListener('submit',event=>{event.preventDefault();safe(()=>updateCapabilities(false));});
    return box;
  }
  const capabilityFields={context_tokens:'mc-capability-context',max_output_tokens:'mc-capability-output',
    source_url:'mc-capability-source-url',note:'mc-capability-note'};
  function renderCapabilityFields(target,capability,submitted){
    target.capabilities=capability;
    const summary=$('mc-capability-summary');summary.replaceChildren(document.createTextNode(capabilityStatus(capability)));
    if(capability.source_url){summary.append(' · ');const link=el('a',capability.source_url);link.href=capability.source_url;link.target='_blank';link.rel='noreferrer noopener';summary.append(link);}
    for(const [key,id] of Object.entries(capabilityFields)){
      const input=$(id),value=String(capability[key]??'');
      target.snapshot[key]=value;
      if(!submitted||input.value===submitted[key])input.value=value;
    }
    $('mc-capability-clear').hidden=capability.source!=='manual';
  }
  function openCapabilities(provider,model){
    const box=capabilityDialog(),project=scope,ownsFeedback=connectionFeedbackOwner(provider.id,project);
    if(box.open||data?.project!==project||!ownsFeedback())return;
    capabilityTarget={project,provider:provider.id,model:model.id,snapshot:{},ownsFeedback};
    $('mc-capability-title').textContent=(model.name||model.id)+' · '+t('能力元数据');
    $('mc-capability-target').textContent=provider.name+' / '+model.id;
    renderCapabilityFields(capabilityTarget,model.capabilities||{});
    $('mc-capability-error').textContent='';
    $('mc-capability-clear').disabled=false;$('mc-capability-save').disabled=false;
    box.showModal();
  }
  function capabilityOverride(target,submitted){
    const override={};
    for(const [key,raw] of Object.entries(submitted)){
      const value=raw.trim();
      if(value===target.snapshot[key])continue;
      if(key==='context_tokens'||key==='max_output_tokens'){
        if(value&&(!/^\d+$/.test(value)||!Number.isSafeInteger(Number(value))||Number(value)<=0))
          throw Error(t('请输入正整数 token 数量。'));
        override[key]=value?Number(value):null;
      }else{
        if(key==='source_url'&&value&&!/^https?:\/\/\S+$/.test(value))throw Error(t('来源链接必须是 http(s) 地址。'));
        override[key]=value||null;
      }
    }
    const context=override.context_tokens??target.capabilities.context_tokens;
    const output=override.max_output_tokens??target.capabilities.max_output_tokens;
    if(Object.keys(override).length&&context!=null&&output!=null&&Number(output)>Number(context))throw Error(t('输出上限不能超过上下文上限。'));
    return override;
  }
  async function updateCapabilities(clearing){
    const target=capabilityTarget,box=$('mc-capability-dialog'),save=$('mc-capability-save'),clear=$('mc-capability-clear');
    if(!box.open||!target?.ownsFeedback()||save.disabled||(clearing&&clear.hidden))return;
    const {project,provider,model,ownsFeedback}=target,errorNode=$('mc-capability-error');
    const isOpen=()=>capabilityTarget===target&&box.open;
    const unchanged=unchangedForm($('mc-capability-form'),{projectSensitive:false});
    const ownsForm=()=>isOpen()&&ownsFeedback()&&unchanged();
    const submitted=Object.fromEntries(Object.entries(capabilityFields).map(([key,id])=>[key,$(id).value]));
    errorNode.textContent='';save.disabled=clear.disabled=true;
    try{
      let override;
      try{
        override=clearing?null:capabilityOverride(target,submitted);
        if(override&&!Object.keys(override).length){box.close();return;}
        await api('model-center/model',{project,provider,model:{id:model,capability_override:override}});
      }catch(error){if(ownsForm())errorNode.textContent=message(error);return;}
      if(scope!==project)return;
      // 同一弹窗有后续编辑时，目录读取失败也保留已确认的保存差量。
      if(isOpen()&&ownsFeedback()){
        if(clearing)clear.hidden=true;
        else for(const [key,value] of Object.entries(override)){
          target.snapshot[key]=submitted[key].trim();
          if(value!==null)target.capabilities={...target.capabilities,[key]:value};
        }
      }
      const read=load({reportError:false}),ticket=sequence;
      try{await read;}
      catch{
        if(ticket===sequence&&ownsForm()){
          box.close();
          setStatus(t(clearing?'已清除人工能力覆盖，但模型列表刷新失败。':'模型能力元数据已保存，但模型列表刷新失败。'),true);
        }
        return;
      }
      if(ticket!==sequence||!isOpen()||!ownsFeedback())return;
      if(unchanged()){
        box.close();
        setStatus(t(clearing?'已清除人工能力覆盖。':'模型能力元数据已保存。'));
      }else{
        const capability=data.providers.find(item=>item.id===provider)?.catalog.models.find(item=>item.id===model)?.capabilities;
        if(capability)renderCapabilityFields(target,capability,submitted);
      }
    }finally{if(isOpen())save.disabled=clear.disabled=false;}
  }
  function effortOptions(route,advanced=false){
    const provider=data.providers.find(p=>p.id===route.provider),model=findModel(route);
    let options=['default'];
    if(model?.efforts?.length)options.push(...model.efforts);
    if(advanced&&['responses','chat_completions','codex','codex_login'].includes(provider?.protocol))options=['default','low','medium','high','xhigh','max','ultra'];
    if(!options.includes(route.effort))options.push(route.effort);
    if(route.model.includes('luna'))options=options.filter(value=>value!=='ultra');
    return [...new Set(options)];
  }
  function effortControl(route,title,onChange,advanced=false){
    const select=el('select');select.className='mc-effort';select.setAttribute('aria-label',title+' · '+t('思考深度'));
    for(const value of effortOptions(route,advanced)){const option=el('option',t({default:'服务默认',low:'快速 (low)',medium:'均衡 (medium)',high:'深入 (high)',xhigh:'更深入 (xhigh)',max:'充分思考 (max)',ultra:'最高强度 (ultra)'}[value]||value));option.value=value;select.append(option);}
    select.value=route.effort;select.addEventListener('change',()=>onChange(select.value));return select;
  }
  function renderRoles(){
    const container=$('mc-role-list'),extra=$('mc-extra-role-list'),ownsView=routeViewOwner(scope);container.replaceChildren();extra.replaceChildren();
    for(const [role,title]of Object.entries(roleNames)){
      const route=routes()[role],row=el('div',undefined,'mc-role-row'),label=el('div',undefined,'mc-role-title');
      const simpleTitle={planning:'思考与规划',implementation:'代码实现',review:'代码评审'}[role]||title;
      label.append(el('strong',t(simpleTitle)),el('small',t(purpose[role])));
      if(scope)label.append(el('small',t(JSON.stringify(route)===JSON.stringify(data.global_models[role])?'跟随通用设置':'此项目单独设置')));
      const modelField=el('div',undefined,'mc-model-field'),select=action('',()=>openPicker(role,ownsView),'mc-role-select mc-route-picker');
      select.id='mc-role-model-'+role;select.value=JSON.stringify([route.provider,route.model]);
      select.setAttribute('aria-label',t(simpleTitle)+' · '+t('选择模型'));select.setAttribute('aria-haspopup','dialog');
      select.append(el('strong',findModel(route)?.name||route.model),el('small',data.providers.find(p=>p.id===route.provider)?.name||route.provider),el('span','⌄','mc-picker-arrow'));
      const provider=data.providers.find(p=>p.id===route.provider),copy=el('span');
      const name=findModel(route)?.name||route.model;copy.append(el('small',(provider?.name||route.provider)+(name!==route.model?' · '+route.model:'')));
      const proof=findModel(route)?.probes?.[route.effort];copy.append(info(t(proof?.state==='pass'?'当前强度工具测试通过':proof?.state==='fail'?'当前强度测试失败':'当前强度尚未测试'),proof?.state==='fail'?'mc-warning':'mc-secondary'));
      if(scope&&JSON.stringify(route)===JSON.stringify(data.models[role]))copy.append(info(t(data.task_proofs?.[role]?'已通过真实任务验证':'尚未通过真实任务验证'),'mc-secondary'));
      if(route.fallback)copy.append(info(t('备用')+' · '+(data.providers.find(p=>p.id===route.fallback.provider)?.name||route.fallback.provider)+' / '+route.fallback.model+' · '+route.fallback.effort));
      if(findModel(route)?.missing)copy.append(info(t('目录中已失效'),'mc-warning'));
      const proofDetails=el('details',undefined,'mc-route-proof');proofDetails.append(el('summary',t('验证与备用模型')),copy);
      modelField.append(select,proofDetails);
      if(findModel(route)?.missing||proof?.state==='fail'||provider?.health.paused)modelField.append(el('p',t(findModel(route)?.missing?'目录中已失效':provider?.health.paused?'连续失败已暂停':'当前强度测试失败'),'mc-warning'));
      const control=el('div',undefined,'mc-effort-wrap'),effort=effortControl(route,t(simpleTitle),value=>{route.effort=value;renderRoles();$('mc-role-effort-'+role).focus();});effort.id='mc-role-effort-'+role;control.append(el('span',t('思考深度'),'mc-secondary'),effort);
      const advanced=action(t('高级参数'),()=>openAdvanced(role),'mc-text-button');control.append(advanced);
      row.append(label,modelField,control);(['analysis','evolution'].includes(role)?extra:container).append(row);
    }
    $('mc-inheritance').textContent=scope?(Object.keys(data.overrides).length?t('这个项目已单独选择模型。'):t('这个项目跟随通用模型设置。')):t('没有单独选模型的项目，会使用通用设置。');
    $('mc-reset-inheritance').hidden=!scope;
    updateDirty();
    persistRouteDraft();
  }
  function updateDirty({reportConflict=true}={}){
    const key=scopeKey(),saving=savingRoutes.has(key),dirty=modified(),conflict=resetConflict(key);
    $('mc-dirty').textContent=t(saving?'正在保存模型分工…':dirty?'模型分工有未保存的修改':'模型分工已保存');
    $('mc-save-routes').disabled=saving||conflict||!dirty;$('mc-undo').disabled=!dirty;
    if(reportConflict&&conflict)setStatus(t(resetConflictCopy),true,true);
  }
  function openPicker(role,ownsView){
    const dialog=$('mc-picker-dialog');
    if(dialog.open||data?.project!==scope||!ownsView())return;
    pickerSession={role,ownsView};pickerPage=0;
    renderPickerProviders();$('mc-picker-title').textContent=t(roleNames[role])+' · '+t('选择模型');$('mc-picker-search').value='';
    renderPicker();dialog.showModal();$('mc-picker-search').focus();
  }
  function renderPickerProviders(){
    const select=$('mc-picker-provider'),before=select.value;select.replaceChildren();const all=el('option',t('所有模型服务'));all.value='';select.append(all);
    for(const provider of data.providers){const option=el('option',provider.name);option.value=provider.id;select.append(option);}select.value=before;
  }
  function renderPicker(){
    const session=pickerSession;
    if(!session)return;
    const {role,ownsView}=session,dialog=$('mc-picker-dialog');
    const list=$('mc-picker-list'),query=$('mc-picker-search').value.toLowerCase();list.replaceChildren();
    const providerFilter=$('mc-picker-provider').value;
    const matches=data.providers.filter(p=>!p.engine_capabilities?.allowed_roles||p.engine_capabilities.allowed_roles.includes(role)).flatMap(p=>p.catalog.models.filter(m=>m.enabled&&!m.missing&&!m.kind&&(!providerFilter||p.id===providerFilter)&&(m.id+' '+m.name+' '+p.name).toLowerCase().includes(query)).map(m=>({provider:p,model:m})));
    const pages=Math.max(1,Math.ceil(matches.length/pageSize));pickerPage=Math.min(pickerPage,pages-1);$('mc-picker-page').textContent=(pickerPage+1)+' / '+pages;$('mc-picker-prev').disabled=pickerPage===0;$('mc-picker-next').disabled=pickerPage===pages-1;
    const visible=matches.slice(pickerPage*pageSize,(pickerPage+1)*pageSize);
    for(const provider of data.providers){
      const models=visible.filter(item=>item.provider.id===provider.id).map(item=>item.model);
      if(!models.length)continue;
      list.append(el('h3',provider.name));
      for(const model of models){const button=action('',()=>{
        if(pickerSession!==session||!dialog.open||!ownsView())return;
        const draft=routes(),old=draft[role];
        draft[role]={...old,provider:provider.id,model:model.id,effort:old.provider===provider.id&&old.model===model.id?old.effort:'default'};
        dialog.close();renderRoles();$('mc-role-model-'+role)?.focus();
      },'mc-picker-option');
        const copy=el('span');copy.append(el('strong',model.name));if(model.name!==model.id)copy.append(el('small',model.id));button.append(copy,info(model.verified||Object.values(model.probes||{}).some(p=>p.state==='pass')?t('已测试'):t('待验证')));list.append(button);}
    }
    if(!list.children.length)list.append(el('p',t('没有已启用的匹配模型，请先到模型服务页面获取或添加。'),'mc-empty'));
  }
  function openAdvanced(role){
    const dialog=$('mc-advanced-dialog'),ownsView=routeViewOwner(scope);
    if(dialog.open||data?.project!==scope||!ownsView())return;
    const route=routes()[role];$('mc-advanced-title').textContent=t(roleNames[role])+' · '+t('高级参数');
    $('mc-advanced-effort').replaceChildren(effortControl(route,t(roleNames[role]),()=>{},true));
    renderFallback(route.fallback,role);
    ownsAdvancedView=ownsView;dialog.dataset.role=role;$('mc-advanced-error').textContent='';dialog.showModal();
  }
  function renderFallback(fallback=null,role=$('mc-advanced-dialog').dataset.role){
    const select=$('mc-fallback-provider');select.replaceChildren();
    const none=el('option',t('不启用备用'));none.value='';select.append(none);
    for(const provider of data.providers){
      if(provider.engine_capabilities?.allowed_roles&&!provider.engine_capabilities.allowed_roles.includes(role))continue;
      const option=el('option',provider.name);option.value=provider.id;select.append(option);
    }
    select.value=fallback?.provider||'';renderFallbackModels(fallback);
  }
  function renderFallbackModels(fallback=null){
    const provider=data.providers.find(p=>p.id===$('mc-fallback-provider').value),select=$('mc-fallback-model');select.replaceChildren();
    const models=(provider?.catalog.models||[]).filter(m=>m.enabled&&!m.missing&&!m.kind);
    if(fallback&&fallback.provider===provider?.id&&!models.some(m=>m.id===fallback.model))models.push({id:fallback.model,name:fallback.model});
    for(const model of models){const option=el('option',model.name);option.value=model.id;select.append(option);}
    if(fallback)select.value=fallback.model;select.disabled=!provider;
    renderFallbackEffort(fallback?.effort||'default');
  }
  function renderFallbackEffort(effort='default'){
    const route={provider:$('mc-fallback-provider').value,model:$('mc-fallback-model').value,effort};
    $('mc-fallback-effort').replaceChildren(effortControl(route,t('备用模型'),()=>{},true));
  }
  function applyPreset(){
    const preset=presets[$('mc-provider-preset').value];
    $('mc-go-hint').hidden=$('mc-provider-preset').value!=='opencode_go';
    $('mc-input-name').value=t(preset.name);$('mc-input-url').value=preset.base_url;$('mc-input-protocol').value=preset.protocol;$('mc-input-env').value=preset.env_key;
    $('mc-input-auth').value=preset.env_key?(data.keychain?'keychain':'file'):'none';syncAuth();
  }
  function syncAuth(){const mode=$('mc-input-auth').value;$('mc-key-field').hidden=!['keychain','session','file'].includes(mode);$('mc-input-key').disabled=!['keychain','session','file'].includes(mode);$('mc-env-field').hidden=mode!=='env';$('mc-input-env').disabled=mode!=='env';$('mc-input-env').required=mode==='env';$('mc-input-env').pattern='[A-Za-z_][A-Za-z0-9_]*';$('mc-session-hint').hidden=mode!=='session';}
  function openEditor(provider=null){
    editorSession={project:scope};editing=provider;$('mc-provider-submit').disabled=false;$('mc-provider-form').reset();$('mc-provider-error').textContent='';$('mc-provider-dialog-title').textContent=t(provider?'连接设置':'添加模型服务');
    $('mc-connection-advanced').open=false;$('mc-go-hint').hidden=true;
    $('mc-provider-preset-field').hidden=!!provider;
    $('mc-input-auth').querySelector('[value="keychain"]').disabled=!data.keychain;
    if(provider){$('mc-input-name').value=provider.name;$('mc-input-url').value=provider.base_url;$('mc-input-protocol').value=provider.protocol;$('mc-input-env').value=provider.env_key;$('mc-input-auth').value=provider.credential||'env';syncAuth();}
    else applyPreset();
    $('mc-input-key').placeholder=t(provider&&['stored','configured'].includes(provider.credential_status)?'留空保留当前密钥':'填写 API Key');
    $('mc-provider-dialog').showModal();
  }
  async function fetchProvider(providerId=active,requested=scope,propagateError=false,ownsSaveFeedback=null){
    const key=jobKey(providerId,requested);if(jobs.has(key)){if(propagateError)throw new Error('catalog_refresh_pending');return;}
    const ownsFeedback=connectionFeedbackOwner(providerId,requested);
    jobs.add(key);if(scope===requested)renderProvider();
    let failure;
    try{
      try{await api('model-center/fetch',{provider:providerId,project:requested});}
      catch(error){failure=error;}
      // Keep the stored catalog in sync even when an earlier selection no longer owns the feedback.
      if(scope===requested){
        try{await load({reportError:false});}
        catch(error){failure??=error;}
      }
      if(ownsFeedback()&&(!ownsSaveFeedback||ownsSaveFeedback())){
        if(failure)setStatus(ownsSaveFeedback?t('连接配置已保存，但模型目录更新失败。请重试获取模型。'):message(failure),true);
        else setStatus(t('模型列表已更新，原来选择的模型没有改变。'));
      }
      if(failure&&propagateError)throw failure;
    }finally{jobs.delete(key);if(scope===requested&&data)renderProvider();}
  }
  // 基础能力测试由对话框独占：关闭、切换范围或改测别的模型时中止浏览器请求，服务端调用仍可能继续。
  function probeWaitNotice(){
    const notice=probeSession&&probeWaitNotices.get(probeTargetKey(probeSession));
    return notice?t(notice):'';
  }
  function abortProbe(notice){
    const run=probeRun;probeRun=null;
    if(!run)return;
    clearTimeout(run.timeout);run.controller.abort();
    if(notice){probeWaitNotices.set(probeTargetKey(run.session),notice);$('mc-probe-result').textContent=t(notice);}
    $('mc-probe-start').textContent=t('运行基础能力测试');$('mc-probe-start').disabled=false;
  }
  function invalidateProbe(){
    abortProbe();
    probeSession=null;
    const dialog=$('mc-probe-dialog');if(dialog.open)dialog.close();
    $('mc-probe-result').textContent='';$('mc-probe-start').disabled=true;
  }
  function changeScope(next){if(scope!==next){invalidateConnectionView();invalidateRouteView();invalidateProbe();}scope=next;}
  function openProbe(provider,model){
    abortProbe();
    probeSession={project:scope,provider:provider.id,model:model.id};
    $('mc-probe-title').textContent=t('测试模型')+' · '+model.name;
    $('mc-probe-target').textContent=provider.name+' / '+model.id;
    $('mc-probe-dialog').dataset.provider=provider.id;$('mc-probe-dialog').dataset.model=model.id;
    const route=Object.values(routes()).find(r=>r.provider===provider.id&&r.model===model.id)||{provider:provider.id,model:model.id,effort:'default'};
    $('mc-probe-effort').replaceChildren(effortControl({...route},t('测试模型'),()=>{},true));
    $('mc-probe-result').textContent=probeWaitNotice();
    $('mc-probe-start').textContent=t('运行基础能力测试');$('mc-probe-start').disabled=false;$('mc-probe-dialog').showModal();
  }
  function init(){
    const tabs=[...document.querySelectorAll('[data-mc-tab]')];
    tabs.forEach(button=>{button.tabIndex=button.dataset.mcTab===tab?0:-1;button.addEventListener('click',()=>{selectTab(button.dataset.mcTab);rememberTab();render();});});
    tabs[0].parentElement.addEventListener('keydown',event=>{
      if(event.key!=='ArrowLeft'&&event.key!=='ArrowRight')return;
      const current=tabs.indexOf(document.activeElement);
      if(current<0)return;
      event.preventDefault();
      const next=tabs[(current+(event.key==='ArrowRight'?1:tabs.length-1))%tabs.length];
      next.focus();next.click();
    });
    $('mc-scope').addEventListener('change',()=>safe(async()=>{changeScope($('mc-scope').value==='project'?projectId:null);setStatus('');await load();}));
    $('mc-add-provider').addEventListener('click',()=>{if(data)openEditor();});$('mc-edit-provider').addEventListener('click',()=>openEditor(selected()));
    $('mc-provider-preset').addEventListener('change',applyPreset);$('mc-input-auth').addEventListener('change',syncAuth);
    $('mc-search').addEventListener('input',()=>{modelPage=0;renderModels();});
    $('mc-model-filter').addEventListener('change',()=>{modelPage=0;renderModels();});
    $('mc-prev').addEventListener('click',()=>{modelPage--;renderModels();});$('mc-next').addEventListener('click',()=>{modelPage++;renderModels();});
    $('mc-undo').addEventListener('click',()=>{if(resetConflict(scopeKey()))setStatus('');inheritanceResets.delete(scopeKey());drafts.set(scopeKey(),structuredClone(data.models));renderRoles();});
    $('mc-resume').addEventListener('click',()=>safe(resumeProvider));
    $('mc-fallback-provider').addEventListener('change',()=>renderFallbackModels());$('mc-fallback-model').addEventListener('change',()=>renderFallbackEffort());
    const priceForm=$('mc-price-form'),priceDialog=$('mc-price-dialog'),priceError=$('mc-price-error');
    priceForm.addEventListener('submit',event=>{event.preventDefault();safe(async()=>{
      const session=priceSession,button=priceForm.querySelector('button[type="submit"]');
      if(!priceDialog.open||!session?.ownsFeedback()||button.disabled)return;
      const {project,provider,model,snapshot,ownsFeedback}=session;
      const unchanged=unchangedForm(priceForm,{projectSensitive:false});
      const ownsForm=()=>priceSession===session&&priceDialog.open&&ownsFeedback()&&unchanged();
      const submission={id:model},prices={},changed={};
      // 只提交相对已知价格变动的字段，清空用显式 null。
      const unit=$('mc-price-input').value;
      if(unit!==snapshot.unit_price){submission.unit_price=unit===''?null:Number(unit);changed.unit_price=unit;}
      for(const [key,id] of priceFields){
        const value=$(id).value;
        if(value!==snapshot[key]){prices[key]=value===''?null:Number(value);changed[key]=value;}
      }
      if(!Object.keys(changed).length){priceDialog.close();return;}
      if(Object.keys(prices).length)submission.prices=prices;
      button.disabled=true;priceError.textContent='';
      try{await api('model-center/model',{project,provider,model:submission});}
      catch(error){if(ownsForm())priceError.textContent=message(error);return;}
      finally{if(priceSession===session&&priceDialog.open)button.disabled=false;}
      // 同一表单继续编辑时，以服务已确认的字段计算下一次差量，保留当前输入。
      if(priceSession===session&&priceDialog.open&&ownsFeedback())Object.assign(snapshot,changed);
      const closeAfterSave=ownsForm();
      if(closeAfterSave)priceDialog.close();
      if(scope!==project)return;
      const read=load({reportError:false}),ticket=sequence;
      try{await read;}
      catch{
        if(closeAfterSave&&priceSession===session&&ownsFeedback()&&ticket===sequence)
          setStatus(t('估算价格已保存，但模型列表刷新失败。'),true);
      }
    });});
    $('mc-picker-dialog').addEventListener('close',()=>{if(!$('mc-picker-dialog').open)pickerSession=null;});
    $('mc-picker-search').addEventListener('input',()=>{pickerPage=0;renderPicker();});
    $('mc-picker-provider').addEventListener('change',()=>{pickerPage=0;renderPicker();});
    $('mc-picker-prev').addEventListener('click',()=>{pickerPage--;renderPicker();});$('mc-picker-next').addEventListener('click',()=>{pickerPage++;renderPicker();});
    $('mc-fetch').addEventListener('click',()=>safe(()=>fetchProvider()));
    const providerDialog=$('mc-provider-dialog'),providerError=$('mc-provider-error');
    // 保留会话标识，直到重开表单，以区分关闭后的自动目录反馈。
    providerDialog.addEventListener('close',()=>{if(!providerDialog.open)$('mc-input-key').value='';});
    $('mc-provider-form').addEventListener('invalid',event=>{const detail=event.target.closest('details');if(detail)detail.open=true;},true);
    $('mc-provider-form').addEventListener('submit',event=>{event.preventDefault();safe(async()=>{
      const button=$('mc-provider-submit'),session=editorSession;
      if(button.disabled||!providerDialog.open||!session||session.project!==scope)return;
      const project=session.project,viewVersion=connectionViewVersion,submittedFeedback=feedbackVersion;
      const unchanged=unchangedForm(event.target);
      const ownsEditor=()=>editorSession===session&&providerDialog.open;
      const ownsForm=()=>ownsEditor()&&scope===project&&connectionViewVersion===viewVersion&&unchanged();
      const provider={name:$('mc-input-name').value.trim(),base_url:$('mc-input-url').value.trim(),protocol:$('mc-input-protocol').value,env_key:$('mc-input-env').value.trim()};
      if(editing)provider.id=editing.id;
      const remaining=[...new Set($('mc-input-models').value.split(/\r?\n/).map(id=>id.trim()).filter(Boolean))];
      if(remaining.some(id=>id.length>256)||remaining.length>50){providerError.textContent=t('最多添加 50 个模型，每个模型 ID 不超过 256 个字符。');return;}
      if(remaining.some(id=>!(/^[a-zA-Z0-9._/:-]+$/).test(id))){providerError.textContent=t('模型 ID 只能包含字母、数字、点、下划线、斜线、冒号和连字符。');return;}
      const authentication={mode:$('mc-input-auth').value,value:$('mc-input-key').value};
      $('mc-input-key').value='';button.disabled=true;providerError.textContent='';
      try{
        let result;
        try{
          result=await api('model-center/provider',{project,provider,authentication});
          if(typeof result?.id!=='string'||!result.id)throw new Error('Missing provider save acknowledgement');
        }catch(error){
          if(ownsForm())providerError.textContent=errorCopy(error.code,'无法确认连接配置是否已保存。请先刷新页面核对连接。');
          return;
        }
        if(ownsEditor())editing={...provider,id:result.id};
        try{
          while(remaining.length){
            await api('model-center/model',{project,provider:result.id,model:{id:remaining[0],manual:true}});
            remaining.shift();
          }
        }catch{
          if(ownsForm()){
            $('mc-input-models').value=remaining.join('\n');
            providerError.textContent=t('连接配置已保存。尚未确认添加的自定义模型 ID 已保留，可重试。');
          }
          return;
        }
        if(ownsForm())$('mc-input-models').value='';
        let refreshFailed=false;
        if(scope===project){
          try{await refresh();if(scope===project)await load({reportError:false});}
          catch{refreshFailed=true;}
        }
        const closeAfterSave=ownsForm();
        if(closeAfterSave){
          if(!refreshFailed){selectProvider(result.id);selectTab('providers');render();}
          providerDialog.close();
        }
        if(closeAfterSave&&feedbackVersion===submittedFeedback){
          setStatus(t(refreshFailed?'连接配置已保存，但设置刷新失败。请刷新页面核对连接。':'连接配置已保存。'),refreshFailed);
        }
        if(refreshFailed)return;
        const savedFeedback=feedbackVersion;
        await fetchProvider(result.id,project,false,()=>closeAfterSave&&editorSession===session&&feedbackVersion===savedFeedback);
      }finally{if(ownsEditor())button.disabled=false;}
    });});
    $('mc-remove-provider').addEventListener('click',()=>safe(async()=>{
      const button=$('mc-remove-provider'),project=scope,provider=active,key=jobKey(provider,project);
      const ownsView=connectionFeedbackOwner(provider,project);
      if(button.disabled||button.hidden||removing.has(key)||data?.project!==project||!ownsView())return;
      const submittedFeedback=feedbackVersion;
      const ownsFeedback=()=>ownsView()&&feedbackVersion===submittedFeedback;
      removing.add(key);button.disabled=true;
      try{
        const confirmed=await uiConfirm(t('此连接与本机保存的凭据（钥匙串或私有文件）会一并删除且不可恢复；重新添加将生成新连接，启用、收藏、验证与价格记录不会恢复。若仍被角色分工或备用模型引用，服务端会拒绝移除。'));
        if(!confirmed||!ownsView())return;
        try{
          const result=await api('model-center/remove',{provider,project});
          if(result?.removed!==true)throw new Error(t('无法确认连接是否已移除。请先刷新页面核对连接。'));
        }catch(error){
          if(ownsFeedback()){error.message=message(error);setStatus(error.message,true);throw error;}
          return;
        }
        if(scope!==project||$('view-models').hidden)return;
        let refreshFailed=false;
        try{await refresh();}catch{refreshFailed=true;}
        if(scope!==project||$('view-models').hidden)return;
        const refreshWarning='连接已移除，但设置刷新失败。请刷新页面核对连接。';
        try{
          await load({reportError:false,beforeRender:()=>{
            // 在应用新目录时、自动切换到另一个连接前，核对移除提示的归属。
            if(ownsFeedback())setStatus(t(refreshFailed?refreshWarning:'连接已移除。'),refreshFailed);
          }});
        }catch{if(ownsFeedback())setStatus(t(refreshWarning),true);}
      }finally{
        removing.delete(key);
        if(!loading&&data?.project===scope)button.disabled=removing.has(jobKey(active));
      }
    }));
    const customForm=$('mc-custom-form'),customDialog=$('mc-custom-dialog'),customError=$('mc-custom-error');
    let customSession=null;
    $('mc-add-model').addEventListener('click',()=>{
      if(data?.project!==scope||customDialog.open)return;
      const project=scope,provider=active;
      customSession={project,provider,ownsFeedback:connectionFeedbackOwner(provider,project)};
      customForm.reset();customError.textContent='';
      customForm.querySelector('button[type="submit"]').disabled=false;
      customDialog.showModal();
    });
    customForm.addEventListener('submit',event=>{event.preventDefault();safe(async()=>{
      const session=customSession,button=customForm.querySelector('button[type="submit"]');
      if(!customDialog.open||!session?.ownsFeedback()||button.disabled)return;
      const {project,provider,ownsFeedback}=session,unchanged=unchangedForm(customForm,{projectSensitive:false});
      const ownsForm=()=>customSession===session&&customDialog.open&&ownsFeedback()&&unchanged();
      const model={id:$('mc-custom-id').value.trim(),name:$('mc-custom-name').value.trim(),manual:true};
      button.disabled=true;customError.textContent='';
      try{await api('model-center/model',{project,provider,model});}
      catch(error){if(ownsForm())customError.textContent=message(error);return;}
      finally{if(customSession===session&&customDialog.open)button.disabled=false;}
      const closeAfterSave=ownsForm();
      if(closeAfterSave)customDialog.close();
      if(scope!==project)return;
      // 即使表单已经关闭或换了连接，同范围仍应读取已保存的目录。
      try{await load({reportError:false});}
      catch{if(closeAfterSave&&customSession===session&&ownsFeedback())setStatus(t('模型已保存，但模型列表刷新失败。'),true);}
    });});
    $('mc-save-routes').addEventListener('click',()=>safe(async()=>{
      const project=scope,key=scopeKey();
      if(savingRoutes.has(key)||data?.project!==project)return;
      const ownsView=routeViewOwner(project);
      if(resetConflict(key)){setStatus(t(resetConflictCopy),true,true);return;}
      const models=structuredClone(routes()),submittedReset=inheritanceResets.get(key);
      const inherit=inheritedRoles(models,submittedReset),save={posting:true};
      savingRoutes.set(key,save);updateDirty();setStatus(t('正在保存模型分工…'),false,true);
      const submittedFeedback=feedbackVersion;
      try{
        let result;
        try{
          result=await api('model-center/routes',{project,models,revision:project?state?.config_revision:state?.global_config_revision,...(submittedReset?{inherit}:{})});
          if(result?.saved!==true)throw new Error('Missing route save acknowledgement');
        }catch(error){
          const rejected=error.status>=400&&error.status<500&&error.evidence?.code!=='invalid_response';
          const unconfirmed=t('无法确认先前提交的模型分工是否已保存。草稿已保留，请先核对原来的设置范围。');
          if(ownsView())setStatus(rejected?message(error):unconfirmed,true,true);
          else if(scope!==project)toast(rejected?t('先前的提交未成功。当前输入已保留，请回到原来的项目或设置范围检查。'):unconfirmed,true);
          return;
        }
        const saved=result.models||models,current=drafts.get(key);
        const sameReset=inheritanceResets.get(key)===submittedReset;
        if(current&&sameReset)for(const role of Object.keys(saved))if(JSON.stringify(safeRoute(current[role]))===JSON.stringify(safeRoute(models[role])))current[role]=structuredClone(saved[role]);
        if(sameReset)inheritanceResets.delete(key);
        baselines.set(key,structuredClone(saved));
        if(data?.project===project)data.models=structuredClone(saved);
        if(current){const draft=routeDraft(saved,current,key);if(!draft.resetInheritance&&JSON.stringify(draft.baseline)===JSON.stringify(draft.routes))window.RSIDraftStore?.remove('routes',key);else window.RSIDraftStore?.set('routes',key,draft);}
        // 已收到写入回执，随后读取的配置可按新基线正常合并。
        save.posting=false;
        if(scope!==project)return;
        let refreshFailed=false;
        try{await load({reportError:false});}catch{refreshFailed=true;}
        if(scope===project)try{await refresh();}catch{refreshFailed=true;}
        // 刷新期间产生的当前冲突或新的操作提示优先显示。
        if(ownsView()&&feedbackVersion===submittedFeedback){
          if(refreshFailed)setStatus(t('模型分工已保存，但刷新失败。请刷新页面核对当前设置。'),true,true);
          else setStatus(t(modified()?'已保存提交的配置，后续修改仍未保存。':'模型分工已保存，从下一轮任务生效。'),false,true);
        }
      }finally{
        savingRoutes.delete(key);
        if(scope===project&&data?.project===project)updateDirty({reportConflict:false});
      }
    }));
    $('mc-reset-inheritance').addEventListener('click',()=>{if(!scope)return;inheritanceResets.set(scopeKey(),{models:safeRoutes(data.global_models)});drafts.set(scopeKey(),structuredClone(data.global_models));renderRoles();setStatus(t('已选择跟随通用设置，保存后生效。'),false,true);});
    $('mc-advanced-form').addEventListener('submit',event=>{
      event.preventDefault();
      const dialog=$('mc-advanced-dialog');
      if(!dialog.open||!ownsAdvancedView?.()||data?.project!==scope)return;
      try{
        const provider=$('mc-fallback-provider').value,model=$('mc-fallback-model').value;
        const fallback=provider?{provider,model,effort:$('mc-fallback-effort').querySelector('select').value}:null;
        const route=routes()[dialog.dataset.role];
        if(provider&&!model)throw Error(t('请先获取并启用备用模型。'));
        if(fallback&&provider===route.provider&&model===route.model)throw Error(t('备用模型应与主模型不同。'));
        route.fallback=fallback;route.effort=$('mc-advanced-effort').querySelector('select').value;
        dialog.close();renderRoles();
      }catch(error){$('mc-advanced-error').textContent=error.message;}
    });
    $('mc-probe-dialog').addEventListener('close',()=>{if($('mc-probe-dialog').open)return;abortProbe(probeStopped);probeSession=null;});
    $('mc-probe-start').addEventListener('click',event=>safe(async()=>{
      const button=$('mc-probe-start'),session=probeSession;
      if(!session||session.project!==scope||!$('mc-probe-dialog').open)return;
      // 运行中同一按钮变为取消；双击的第二次点击不算取消，避免刚发起就停掉。
      if(probeRun){if(!(event?.detail>1))abortProbe(probeStopped);return;}
      const current=()=>probeSession===session&&scope===session.project&&$('mc-probe-dialog').open;
      const controller=new AbortController(),run={controller,session};
      probeRun=run;probeWaitNotices.delete(probeTargetKey(session));
      button.disabled=false;button.textContent=t('停止等待');$('mc-probe-result').textContent=t('正在执行基础能力测试…');
      // 传了 signal 后 api() 不再设置 16 分钟截止时间，这里显式保留同一上限。
      run.timeout=setTimeout(()=>{
        if(probeRun===run&&current())abortProbe('等待测试结果已超时。测试可能仍在服务端继续并产生费用。');
      },960000);
      try{const result=await api('model-center/probe',{...session,effort:$('mc-probe-effort').querySelector('select').value},{signal:controller.signal});
        clearTimeout(run.timeout);
        if(probeRun===run&&current()){$('mc-probe-result').textContent=t('基础能力测试通过')+' · '+result.calls.length+' '+t('次调用')+' · '+result.calls.reduce((n,c)=>n+c.tokens,0)+' tokens';await load();}
      }catch(error){
        // 停止等待后，迟到的响应或中止错误不能覆盖对话框提示。
        clearTimeout(run.timeout);
        if(probeRun===run&&current()){$('mc-probe-result').textContent=message(error);await load();}
      }finally{if(probeRun===run){probeRun=null;button.disabled=false;button.textContent=t('运行基础能力测试');}}
    }));
    document.querySelectorAll('[data-open-model-center]').forEach(button=>button.addEventListener('click',()=>showView('models')));
    window.addEventListener('beforeunload',event=>{if(modified()){event.preventDefault();event.returnValue='';}});
  }
  init();
  function translate(){
    if(!data)return;render();window.RSIAuth?.translate();renderStatus();
    if($('mc-picker-dialog').open&&pickerSession){renderPickerProviders();$('mc-picker-title').textContent=t(roleNames[pickerSession.role])+' · '+t('选择模型');renderPicker();}
    if($('mc-provider-dialog').open){$('mc-provider-dialog-title').textContent=t(editing?'连接设置':'添加模型服务');$('mc-input-key').placeholder=t(editing&&['stored','configured'].includes(editing.credential_status)?'留空保留当前密钥':'填写 API Key');}
    if($('mc-advanced-dialog').open){const provider=$('mc-fallback-provider').value,model=$('mc-fallback-model').value,effort=$('mc-fallback-effort').querySelector('select').value;renderFallback(provider?{provider,model,effort}:null);const role=$('mc-advanced-dialog').dataset.role;$('mc-advanced-title').textContent=t(roleNames[role])+' · '+t('高级参数');}
    if($('mc-probe-dialog').open){
      const dialog=$('mc-probe-dialog'),model=data.providers.find(p=>p.id===dialog.dataset.provider)?.catalog.models.find(m=>m.id===dialog.dataset.model);
      $('mc-probe-title').textContent=t('测试模型')+' · '+(model?.name||dialog.dataset.model);
      $('mc-probe-start').textContent=t(probeRun?'停止等待':'运行基础能力测试');
      const notice=probeWaitNotice();if(notice)$('mc-probe-result').textContent=notice;
    }
  }
  function rememberTab(){
    if(!location.href||location.pathname===undefined)return;
    const route=new URLSearchParams(String(location.hash||'').replace(/^#/,''));route.set('modelTab',tab);
    history.replaceState(history.state,'',location.pathname+location.search+'#'+route);
  }
  return {show:(requested=null,reload=false)=>{
    const next=requested||null,changed=scope!==next;changeScope(next);
    if(loading&&!changed)return;
    if(!data||changed||data.project!==scope||reload)safe(()=>load());
  },connections:(reset=true)=>{const requested=location.href?new URLSearchParams(String(location.hash||'').replace(/^#/, '')).get('modelTab'):null;selectTab(!reset&&['providers','roles'].includes(requested)?requested:'providers');if(data)render();},leave:()=>{invalidateConnectionView();invalidateRouteView();},translate,load};
})();
