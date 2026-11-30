/* LocalExecute Control Room — no third-party scripts, no remote telemetry. */
(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const qsa = (s) => [...document.querySelectorAll(s)];
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const cap = (v,n=100) => String(v ?? '').slice(0,n);
  const stageLabels = Object.freeze({
    preflight: 'Проверка перед запуском',
    planning: 'Составление плана',
    discovery: 'Изучение проекта',
    source_change: 'Изменение кода',
    testing: 'Тестирование',
    candidate_verification: 'Проверка изменений',
    review: 'Ревью результата',
    decision: 'Итоговое решение',
    completion: 'Завершение задачи',
    cleanup: 'Очистка ресурсов',
  });
  if (document.body.dataset.swarmDesktop === 'true') {
    window.controlRoom = Object.freeze({byId: $, all: qsa, stageLabels});
    return;
  }
  const demo = {
    mode: 'demo', timestamp: new Date().toISOString(), targets: [{name:'demo-project',path:'C:\\Projects\\demo-project'}],
    runtime_snapshot: null,
    missions: [
      {id:'demo-json-validation',goal:'Исправить валидацию JSON в проекте и добавить регрессионный тест',status:'RUNNING',generation:8,completed_count:2,todo_count:5,amendment_count:1,restart_count:0,model:{name:'Qwen3.6-35B',role:'Worker · SOURCE',state:'GENERATING'},running_process:true,todos:[{label:'Исследовать проект и найти модуль валидации',status:'SUCCEEDED'},{label:'Определить причину ошибки',status:'SUCCEEDED'},{label:'Исправить логику json_validator.py',status:'RUNNING'},{label:'Добавить регрессионные тесты',status:'PENDING'},{label:'Проверить результат и закрыть Mission',status:'PENDING'}],stages:[{id:'planning',status:'PASSED'},{id:'discovery',status:'PASSED'},{id:'source_change',status:'RUNNING'},{id:'testing',status:'PENDING'},{id:'candidate_verification',status:'PENDING'},{id:'decision',status:'PENDING'},{id:'completion',status:'PENDING'}],events:[{name:'MISSION_CREATED',time:new Date(Date.now()-150000).toISOString(),actor:'Mission',status:'done'},{name:'MISSION_PLANNED',time:new Date(Date.now()-137000).toISOString(),actor:'Lead',status:'done'},{name:'DISCOVERY_FINISHED',time:new Date(Date.now()-106000).toISOString(),actor:'Discovery',status:'done'},{name:'MODEL_CALL_STARTED',time:new Date(Date.now()-60000).toISOString(),actor:'Worker',status:'other'}],failure_reason:'',plan_id:'demo-plan-v2'},
      {id:'demo-tests',goal:'Добавить E2E-тесты для парсера',status:'COMPLETED',completed_count:3,todo_count:3,todos:[{label:'Изучить существующие тесты',status:'SUCCEEDED'},{label:'Добавить E2E',status:'SUCCEEDED'},{label:'Проверить',status:'SUCCEEDED'}],events:[{name:'MISSION_COMPLETED',actor:'Mission',status:'done'}],model:{name:'',role:'',state:'NOT_CONFIRMED'},stages:[{id:'planning',status:'PASSED'},{id:'source_change',status:'PASSED'},{id:'candidate_verification',status:'OBSERVED'},{id:'decision',status:'OBSERVED'},{id:'completion',status:'PASSED'}]},
      {id:'demo-refactor',goal:'Рефакторинг парсера',status:'COMPLETED',completed_count:2,todo_count:2,todos:[{label:'Рефакторинг',status:'SUCCEEDED'},{label:'Проверка',status:'SUCCEEDED'}],events:[],stages:[]},
      {id:'demo-blocked',goal:'Исправить утечку памяти',status:'BLOCKED',completed_count:1,todo_count:3,todos:[{label:'Диагностика',status:'SUCCEEDED'},{label:'Изменения',status:'BLOCKED'},{label:'Проверка',status:'PENDING'}],events:[{name:'JUDGE_PROTOCOL_BLOCKED',actor:'Judge',status:'failed'}],failure_reason:'Judge protocol не вернул валидное решение; приёмка заблокирована.',stages:[{id:'planning',status:'PASSED'},{id:'source_change',status:'OBSERVED'},{id:'candidate_verification',status:'PASSED'},{id:'decision',status:'FAILED'},{id:'completion',status:'PENDING'}]},
      {id:'demo-updates',goal:'Обновить зависимости проекта',status:'COMPLETED',completed_count:1,todo_count:1,todos:[{label:'Проверить зависимости',status:'SUCCEEDED'}],events:[],stages:[]}
    ]
  };
  let bootstrap = {demo:true, targets:[],token:null};
  let registry = null;
  let snapshot = {missions: []}, selectedId=null, activeView='workspace',diffTab='changes',traceTab='events',pending=null,refreshing=false;
  const timeLabel = (time) => {if(!time)return '—';const d=new Date(time);return isNaN(d)?'—':d.toLocaleTimeString('ru-RU',{hour:'2-digit',minute:'2-digit',second:'2-digit'});};
  const statusClass = s => ['COMPLETED','SUCCEEDED'].includes(s)?'completed':['RUNNING','RECOVERING','VERIFYING'].includes(s)?'running':['FAILED','BLOCKED','STATE_ERROR'].includes(s)?'blocked':'other';
  const todoState = s => s==='SUCCEEDED'?'done':['RUNNING','CLAIMED','READY'].includes(s)?'active':['FAILED','BLOCKED','CANCELLED'].includes(s)?'failed':'pending';
  const mark = s => s==='done'?'✓':s==='failed'?'×':s==='active'?'◉':' ';
  const shortid = id => cap(id,25);
  const chosen = () => snapshot.missions.find(m=>m.id===selectedId) || snapshot.missions[0] || null;
  function toast(txt){const node=$('toast');node.textContent=txt;node.classList.add('show');clearTimeout(node._tid);node._tid=setTimeout(()=>node.classList.remove('show'),4200);}
  async function get(url){const r=await fetch(url,{credentials:'same-origin',cache:'no-store'});if(!r.ok)throw new Error(`${r.status}: ${r.statusText}`);return r.json();}
  async function post(url,body){const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json','X-UI-Token':bootstrap.token},body:JSON.stringify(body)});const json=await r.json();if(!r.ok)throw new Error(json.error||`HTTP ${r.status}`);return json;}
  function missionItems(){const list=$('mission-list');$('mission-count').textContent=snapshot.missions.length;list.replaceChildren();
    if(!snapshot.missions.length){list.innerHTML='<div class="empty-info">Миссий пока нет. Создай первую задачу.</div>';return;}
    snapshot.missions.forEach(m=>{const b=document.createElement('button');b.className='mission-entry'+(m.id===selectedId?' selected':'');b.innerHTML=`<span class="mission-glyph">${m.status==='COMPLETED'?'✓':m.status==='BLOCKED'?'⊗':'▷'}</span><span style="min-width:0;flex:1"><span class="mission-line"><span class="mission-title" title="${esc(m.goal)}">${esc(cap(m.goal,48))}</span></span><span class="mission-labels"><span class="tiny-tag tag-${statusClass(m.status)}">${esc(m.status)}</span><span class="mission-age">${esc(m.todo_count||0)} todo</span></span></span>`;b.addEventListener('click',()=>{selectedId=m.id;render();});list.append(b);});
  }
  function stages(m){const source=m?.stages?.length?m.stages:Object.keys(stageLabels).map(id=>({id,status:'NOT_RECORDED'}));const node=$('stage-flow');node.replaceChildren();
    source.forEach(x=>{const status=x.status||'PENDING';const s=['PASSED'].includes(status)?'passed':['RUNNING'].includes(status)?'active':['FAILED'].includes(status)?'failed':'pending';const el=document.createElement('div');el.className='stage-unit '+s;el.innerHTML=`<div class="stage-dot">${s==='passed'?'✓':s==='failed'?'×':s==='active'?'◉':''}</div><div class="stage-label">${esc(stageLabels[x.id]||x.id)}</div>`;el.title=status==='OBSERVED'?'Событие наблюдалось, PASS не подтверждён':status;node.append(el);});
  }
  function messages(m){const node=$('conversation');node.replaceChildren();const goal=m?.goal||'Новая Mission';const rows=[{title:'Ты',body:goal,icon:'♙',cls:''},{title:'Lead / Planner',body:m?.stages?.some(s=>s.id==='planning'&&s.status==='PASSED')?'План построен. Выполнение контролируется Mission Controller.':'План ещё не подтверждён.',icon:'✣',cls:'agent'},{title:'LocalExecute Runtime',body:m?.failure_reason&&['BLOCKED','FAILED'].includes(m.status)?`Причина: ${m.failure_reason}`:m?.status==='COMPLETED'?'Mission завершена. Проверь подтверждённые артефакты и отчёт.':m?.status==='RUNNING'?'Исполнение продолжается. Текущие события показаны ниже.':'Ожидание запуска или обновления состояния.',icon:'⌘',cls:m?.status==='BLOCKED'?'alert':'worker'}];
    rows.forEach((x,i)=>{const e=document.createElement('div');e.className='message'+(i===2?' highlight':'');e.innerHTML=`<div class="msg-avatar ${x.cls}">${x.icon}</div><div class="msg-main"><div class="msg-title">${esc(x.title)}<span class="msg-time">${i===0?'Задача':'Статус'}</span></div><div class="msg-body">${esc(x.body)}</div>${i===1&&m?.stages?.some(s=>s.id==='planning'&&s.status==='PASSED')?`<span class="msg-mini">✓ ${stageLabels.planning}</span>`:''}</div>`;node.append(e);});
  }
  function diffRender(){const node=$('diff-content');node.replaceChildren();qsa('.diff-tab').forEach(b=>b.classList.toggle('active',b.dataset.tab===diffTab));
    if(!bootstrap.demo){const descriptions={changes:['Diff кандидата','NOT_RECORDED'],tests:[stageLabels.candidate_verification,'Достоверные статусы проверки смотри в E2E Checklist и журналах Mission. '],artifacts:['Артефакты','Ссылки на retained candidate, Judge receipts, Verification evidence и final report будут подключены после проверки идентичности Mission / Todo / lease.']};const [title,placeholder]=descriptions[diffTab];const mission=chosen();const body=diffTab==='artifacts'?(mission?.final_summary||'NOT_RECORDED'):placeholder;node.innerHTML=`<div class="empty-info"><strong>${esc(title)}</strong><div style="margin-top:9px">${esc(body)}</div></div>`;return;}
    if(diffTab==='changes'){
      const h=document.createElement('div');h.className='file-head';h.innerHTML='<span class="file-path">▤ &nbsp; src/validation/json_validator.py</span><span class="file-stat">+12 −4</span>';node.append(h);const c=document.createElement('div');c.className='code-view';const rows=[['context','78','  def validate_json(data):'],['remove','79','-     if not isinstance(data, dict):'],['remove','80','-         return False'],['add','81','+     if not isinstance(data, (dict, list)):'],['add','82','+         raise ValidationError('],['add','83','+             "JSON must be object or array"'],['add','84','+         )']];rows.forEach(([cls,num,code])=>{const l=document.createElement('div');l.className='code-line '+cls;l.innerHTML=`<span class="line-no">${esc(num)}</span><span>${esc(code)}</span>`;c.append(l);});node.append(c);
    }else{node.innerHTML='<div class="empty-info">'+(diffTab==='tests'?'Демо: ожидаются регрессионные тесты и проверка изменений.':'Демо: артефакты, снимки worktree, отчёт Judge и окончательный report.')+'</div>';}
  }
  async function traceRender(m){qsa('.trace-tab').forEach(b=>b.classList.toggle('active',b.dataset.trace===traceTab));const node=$('trace-content');node.replaceChildren();$('events-count').textContent=m?.events?.length||0;
    if(traceTab==='events'){const evs=(m?.events||[]).slice(-50);if(!evs.length){node.innerHTML='<div class="trace-note">События ещё не записаны.</div>';return;}
      evs.forEach(e=>{const d=document.createElement('div');d.className='trace-row';const status=e.status==='done'?'success':e.status==='failed'?'danger':e.name?.includes('STARTED')?'running':'';d.innerHTML=`<span class="trace-clock">${esc(timeLabel(e.time))}</span><span class="trace-marker ${status}">${status==='success'?'✓':status==='danger'?'×':''}</span><span class="trace-name" title="${esc(e.name)}">${esc(cap(e.actor?e.actor+' · '+e.name:e.name,190))}</span>`;node.append(d);});return;}
    if(traceTab==='plan'){node.innerHTML=`<div class="trace-note">Plan ID: <span class="mono">${esc(m?.plan_id||'N/A')}</span><br/>Изменений плана: ${esc(m?.amendment_count||0)} · Восстановлений: ${esc(m?.restart_count||0)}<br/><br/>${(m?.amendments||[]).map(a=>esc(a.id+' · '+(a.applied?'APPLIED':'PENDING')+' · '+a.reason)).join('<br>')}</div>`;return;}
    if(traceTab==='diagnostics'){node.innerHTML=`<div class="trace-note"><strong>Mission: ${esc(m?.status||'NONE')}</strong><br/>Generation: ${esc(m?.generation??'N/A')}<br/>Failure reason: ${esc(m?.failure_reason||'нет подтверждённой причины')}<br/>Final report: ${esc(m?.final_report_ref||'не опубликован')}<br/><br/>События не подменяют verdict. No evidence → NOT_RECORDED.</div>`;return;}
    if(bootstrap.demo){node.innerHTML='<div class="trace-note">DEMO: реальных логов нет. В подключённом режиме они доступны только по явному открытию.</div>';return;}
    node.innerHTML='<div class="trace-note">Загрузка локального diagnostic log…</div>';
    try{const data=await get('/api/log?mission='+encodeURIComponent(m?.id||''));node.replaceChildren();const pre=document.createElement('pre');pre.className='trace-note mono';pre.style.whiteSpace='pre-wrap';pre.style.overflowWrap='anywhere';pre.textContent=(data.lines||[]).join('\n')||'Лог пока пуст';node.append(pre);}catch(e){node.textContent='Ошибка чтения логов: '+e.message;}
  }
  function todoRender(m){const items=m?.todos||[];const done=items.filter(x=>x.status==='SUCCEEDED').length;const pct=items.length?Math.round(done/items.length*100):0;$('todo-count').textContent=`(${done} / ${items.length})`;$('todo-percent').textContent=pct+'%';$('todo-progress').style.width=pct+'%';const list=$('todo-list');list.replaceChildren();if(!items.length){list.innerHTML='<div class="trace-note">План пока не опубликован. Todo появятся после Planning.</div>';return;}
    items.forEach(t=>{const state=todoState(t.status);const d=document.createElement('div');d.className='todo-item '+state;d.innerHTML=`<span class="todo-glyph">${mark(state)}</span><span>${esc(t.label)}${t.id?'<br><small>'+esc([t.id,t.status,'Попытки: '+(t.attempts??'N/A'),t.worker||'N/A','Зависимости: '+(t.dependencies?.join(', ')||'—'),t.blocked_reason].filter(Boolean).join(' · '))+'</small>':''}</span>`;d.title=`${t.status}${t.dependencies?.length?' · deps: '+t.dependencies.join(', '):''}`;list.append(d);});
  }
  function e2eRender(m){const list=$('e2e-list');list.replaceChildren();
    const stages=m?.stages||[];if(!stages.length){list.innerHTML='<div class="trace-note">Нет подтверждённых этапов E2E.</div>';return;}
    stages.forEach(s=>{let state=['PASSED','ACCEPT'].includes(s.status)?'passed':s.status==='RUNNING'?'running':s.status==='FAILED'?'failed':s.status==='OBSERVED'?'not_recorded':'pending';const div=document.createElement('div');div.className='e2e-item';div.innerHTML=`<span class="check-glyph ${state}">${state==='passed'?'✓':state==='failed'?'×':''}</span><span class="e2e-label">${esc(stageLabels[s.id]||s.id)}</span><span class="e2e-meta">${state==='passed'?(s.status==='ACCEPT'?'ACCEPT':'PASS'):s.status==='OBSERVED'?'SEEN':state==='running'?'ACTIVE':state==='failed'?'FAIL':esc(s.status)}</span>`;div.title=s.status==='OBSERVED'?'Событие наблюдалось. Не считать PASS без evidence.':'';list.append(div);});
  }
  function setResource(id,pct,label){$(id+'-number').textContent=label;$(id+'-bar').style.width=pct===null?'0%':Math.max(0,Math.min(100,pct))+'%';}
  function resourcesRender(m){const snap=snapshot.runtime_snapshot;
    if(bootstrap.demo){setResource('gpu',61,'61% · DEMO');setResource('ram',48,'48% · DEMO');setResource('runtime',18,'18% · DEMO');$('resource-note').textContent='Все показатели на этом экране демонстрационные.';return;}
    const memory=snap?.telemetry||snap?.memory||snap?.memory_telemetry||snap||{};
    const number=(...keys)=>{for(const key of keys){const x=memory[key];if(Number.isFinite(Number(x))&&x!==null&&x!==undefined)return Number(x);}return null;};
    const vram_used=number('vram_used_mib'),vram_total=number('vram_total_mib');const ram_used=number('ram_used_mib'),ram_total=number('ram_total_mib');
    setResource('gpu',vram_total && vram_used!==null?100*vram_used/vram_total:null,vram_total && vram_used!==null?`${(vram_used/1024).toFixed(1)} / ${(vram_total/1024).toFixed(1)} GB`:'N/A');
    setResource('ram',ram_total && ram_used!==null?100*ram_used/ram_total:null,ram_total && ram_used!==null?`${(ram_used/1024).toFixed(1)} / ${(ram_total/1024).toFixed(1)} GB`:'N/A');
    setResource('runtime',null,m?.running_process?'ACTIVE':'N/A');
    $('resource-note').textContent=snap?'Runtime snapshot: последнее измерение, не пик VRAM процесса.':'Нет свежего snapshot. GPU/RAM не выдумываются.';
  }
  function modelRender(m){
    const info=m?.model||{};
    const active=['CALL_IN_FLIGHT','GENERATING'].includes(info.state);
    $('active-model').textContent=info.logical_model_id || info.name || 'N/A';
    $('active-role').textContent=info.role || 'Роль: N/A';
    $('model-badge').textContent=info.state || 'NOT_CONFIRMED';
    $('model-badge').classList.toggle('generate',active);
    $('model-context').textContent='Операция: '+(info.operation||'N/A')+' · Todo: '+(info.todo_id||'N/A');
    $('model-owner').textContent='Tag: '+(info.model_tag||'N/A');
    $('model-bar').style.width=active?'100%':'0%';
    $('model-led').style.color=active?'#5de0a6':'#66748f';
    $('model-footer').textContent=bootstrap.demo?'DEMO':[
      info.source||'NOT_RECORDED', info.timestamp
    ].filter(Boolean).join(' · ');
  }
  function headRender(m){$('mission-id').textContent=m?shortid(m.id):'Не выбрана';$('mission-goal').textContent=m?.goal||'Создай задачу для LocalExecute';$('mission-status').textContent=bootstrap.demo?'DEMO · '+(m?.status||'IDLE'):m?.status||'IDLE';$('mission-status').className='status-tag status-'+statusClass(m?.status||'CREATED');$('mission-project').textContent=bootstrap.demo?'demo-project':snapshot.targets?.[0]?.name||'Target not selected';$('mission-branch').textContent='Git worktree';$('mission-mode').textContent='AUTO';$('mission-updated').textContent=bootstrap.demo?'Демонстрационные данные':m?.running_process?'Исполняется отдельным процессом':'Состояние: durable snapshot';$('composer-target').textContent=bootstrap.demo?'demo-project':snapshot.targets?.[0]?.name||'Выберите target';}
  function render(){if(activeView!=='workspace'){renderOtherView();return;}const m=chosen();headRender(m);missionItems();stages(m);messages(m);diffRender();traceRender(m);todoRender(m);e2eRender(m);modelRender(m);resourcesRender(m);}
  function renderOtherView(){let node=$('secondary-page');if(!node){node=document.createElement('main');node.className='secondary-page';node.id='secondary-page';document.querySelector('.app-body').append(node);}node.replaceChildren();
    if(activeView==='history'){node.innerHTML='<div class="page-heading">История Missions</div><p class="page-explainer">Сохранённые задачи и их подтверждённые состояния. Выбери Mission, чтобы открыть Todo, traces и E2E.</p><div id="history-list" class="history-grid"></div>';const host=$('history-list');snapshot.missions.forEach(m=>{const b=document.createElement('button');b.className='panel info-card';b.style.textAlign='left';b.innerHTML=`<div class="info-role">${esc(m.status)}</div><div class="info-name">${esc(m.goal)}</div><div class="info-desc">${esc(m.id)} · ${m.completed_count||0}/${m.todo_count||0} Todo</div>`;b.addEventListener('click',()=>{selectedId=m.id;switchView('workspace');});host.append(b);});return;}
    if(activeView==='models'){node.innerHTML='<div class="page-heading">Модели и роли</div><p class="page-explainer">Показывает фактический реестр конфигурации (в подключённом режиме). Назначение своей модели требует проверки JSON-протокола и runtime admission. Редактирование моделей через UI пока отключено.</p><div id="model-role-grid" class="model-grid"></div>';const roles=[{title:'Lead / Orchestrator',role:'lead',desc:'Planning · Orchestration · Router'},{title:'Worker',role:'worker',desc:'Coding · Tools · Editing'},{title:'Critic',role:'critic',desc:'Review · Evidence'},{title:'Judge',role:'final_judge',desc:'Accept · Replan · Completion'}];const list=$('model-role-grid');roles.forEach((r)=>{const matches=(registry?.models||[]).filter(x=>x.roles.includes(r.role)||(r.role==='worker'&&x.roles.some(role=>['local_code','repo_coder','turbo_coder','heavy_fast','heavy_quality','implementation'].includes(role))));const div=document.createElement('div');div.className='panel info-card';let content=`<div class="info-name">${esc(r.title)}</div><div class="info-role">${esc(r.desc)}</div>`;if(bootstrap.demo)content+='<div class="info-desc">DEMO · список реальных моделей появится после подключения.</div>';else if(!registry)content+='<div class="info-desc">Загрузка реестра...</div>';else if(!matches.length)content+='<div class="info-desc">Нет однозначной записи для этой роли.</div>';else content+=matches.map(m=>`<div class="info-desc" style="margin-bottom:10px"><strong>${esc(m.display_name)}</strong><br/><span class="mono">${esc(m.tag)}</span><br/><small>${esc((m.profiles||[]).map(p=>p.id+(p.tag?' · '+p.tag:'')).join(', ')||'Профиль: N/A')}</small></div>`).join('');div.innerHTML=content;list.append(div);});return;}
    if(activeView==='monitor'){node.innerHTML='<div class="page-heading">Мониторинг</div><p class="page-explainer">Физическое состояние и журналы. В этой версии полноценный GPU/VRAM monitor берёт только подтверждённые сохранённые telemetry snapshots.</p><div id="monitor-info" class="panel info-card" style="margin-top:22px"></div>';const m=chosen();$('monitor-info').innerHTML=`<div class="info-name">Состояние исполнения</div><div class="kv-list"><label>Источник</label><span>${bootstrap.demo?'Демонстрационные данные':'Durable LocalExecute state'}</span><label>Mission</label><span>${esc(m?.id||'NONE')}</span><label>Статус</label><span>${esc(m?.status||'NONE')}</span><label>Текущая модель</label><span>${esc(m?.model?.name||'Не подтверждена')}</span><label>Runtime events</label><span>${esc(snapshot.runtime_events?.length||0)}</span><label>Ресурсы</label><span>${snapshot.runtime_snapshot?'Snapshot available':'Нет достоверного snapshot'}</span></div>
      <div class="info-role">RuntimeJournal · ${esc(snapshot.runtime_snapshot?.timestamp||'NOT_RECORDED')}</div>
      ${(snapshot.runtime_snapshot?.residents||[]).map(r=>`<div class="info-desc">${esc(r.name)} · ${esc(r.known?'RESIDENT':'FOREIGN')} · ${esc(r.logical_id||'N/A')}</div>`).join('')}
      ${(snapshot.runtime_events||[]).slice(-12).reverse().map(e=>`<div class="info-desc">${esc(timeLabel(e.time))} · ${esc(e.name)}</div>`).join('')}`;return;}
  }
  function switchView(view){activeView=view;qsa('.nav-btn').forEach(x=>x.classList.toggle('active',x.dataset.view===view));const workspace=$('workspace-view'),right=document.querySelector('.right-sidebar');let secondary=$('secondary-page');if(view==='workspace'){workspace.style.display='flex';right.style.display='flex';if(secondary)secondary.remove();render();}else{workspace.style.display='none';right.style.display='none';renderOtherView();}}
  function openModal(value){pending=null;$('preflight-result').hidden=true;$('confirm-live-btn').hidden=true;$('modal-backdrop').hidden=false;$('launch-goal').value=value||'';$('launch-target').replaceChildren();const list=bootstrap.targets||[];if(bootstrap.demo){const opt=new Option('Демо-проект (реальные модели НЕ вызываются)','C:\\Projects\\demo-project');$('launch-target').add(opt);}else if(list.length){list.forEach(x=>$('launch-target').add(new Option(x.name+' — '+x.path,x.path)));}else{$('launch-target').add(new Option('Нет разрешённых репозиториев',''));}setTimeout(()=>$('launch-goal').focus(),100);}
  function closeModal(){$('modal-backdrop').hidden=true;}
  async function preflight(){const goal=$('launch-goal').value.trim();if(goal.length<3){toast('Введи задачу не короче трёх символов.');return;}if(goal.length>4000){toast('Слишком длинная задача (лимит 4000 символов).');return;}const selected=$('launch-target').value;if(!selected){toast('Нет разрешённого target. Укажи --target при старте сервера.');return;}
    const b=$('preflight-btn');b.disabled=true;b.textContent='Проверяю…';pending=null;$('confirm-live-btn').hidden=true;
    try{if(bootstrap.demo){$('preflight-result').hidden=false;$('preflight-result').textContent='DEMO ONLY — никакие команды и вызовы моделей не выполняются. Можно посмотреть внешний вид и задачи, но настоящий запуск доступен после подключения локального checkout.';toast('Демонстрационный режим: реальный запуск отключён.');return;}
      const result=await post('/api/preflight',{goal,target:selected,mode:'auto'});$('preflight-result').hidden=false;const issues=result.preflight?.issues||[];$('preflight-result').textContent=`Preflight: ${result.status}\nMission: ${result.mission_id||'—'}\n${issues.length?issues.join('\n'):'Readiness: предварительная проверка пройдена'}\n\n${result.warning||''}`;
      if(result.status==='READY'&&result.approval_token&&goal===$('launch-goal').value.trim()&&selected===$('launch-target').value){pending=result;$('confirm-live-btn').hidden=false;toast('Preflight READY. Для live Mission требуется отдельное подтверждение.');}else toast('Preflight не разрешил запуск; смотри причины.');
    }catch(e){toast('Ошибка preflight: '+e.message);$('preflight-result').textContent=e.message;$('preflight-result').hidden=false;}finally{b.disabled=false;b.textContent='◉ Проверить Preflight';}}
  async function liveLaunch(){if(!pending?.approval_token||bootstrap.demo)return;const b=$('confirm-live-btn');b.disabled=true;b.textContent='Запускаю…';try{const data=await post('/api/launch',{approval_token:pending.approval_token,confirm:'EXECUTE'});selectedId=data.mission_id;closeModal();toast('Mission передана штатному production launcher.');await refresh();}catch(e){toast('Запуск отклонён: '+e.message);}finally{b.disabled=false;b.textContent='▶ Подтвердить live-запуск';}}
  async function refresh(){if(refreshing||bootstrap.demo)return;refreshing=true;try{const data=await get('/api/state'+(selectedId?'?mission='+encodeURIComponent(selectedId):''));snapshot=data;if(!data.missions.some(x=>x.id===selectedId))selectedId=data.selected?.id||null;if(activeView==='workspace')render();else renderOtherView();$('connection-label').textContent='Runtime: Connected';$('side-runtime').textContent='Данные из LocalExecute';}catch(e){$('connection-label').textContent='Отключено';$('side-runtime').textContent='Ошибка соединения';}finally{refreshing=false;}}
  async function init(){try{bootstrap=await get('/api/bootstrap');
    if(!bootstrap.demo){try{registry=await get('/api/models');}catch(e){registry={models:[],notice:'Registry unavailable'};}}if(!bootstrap.demo){snapshot={mode:'connected',missions:[],targets:bootstrap.targets||[]};selectedId=null;await refresh();$('mode-watermark').textContent='CONNECTED · PREVIEW';$('backend-label').textContent='LocalExecute';$('connection-label').textContent='Runtime: Connected';}else{snapshot=structuredClone(demo);selectedId='demo-json-validation';$('mode-watermark').textContent='DEMO · NO MODEL CALLS';$('backend-label').textContent='Demo';$('connection-label').textContent='Demo: Offline';$('side-runtime').textContent='Без выполнения моделей';}}catch(e){toast('Сервер не отвечает. Открывай интерфейс через python -m localexecute_ui.server.');snapshot={missions:[]};bootstrap.demo=false;}
    $('clock-label').textContent=new Date().toLocaleTimeString('ru-RU',{hour:'2-digit',minute:'2-digit'});render();
    qsa('.nav-btn').forEach(b=>b.addEventListener('click',()=>switchView(b.dataset.view)));
    qsa('.diff-tab').forEach(b=>b.addEventListener('click',()=>{diffTab=b.dataset.tab;diffRender();}));qsa('.trace-tab').forEach(b=>b.addEventListener('click',()=>{traceTab=b.dataset.trace;traceRender(chosen());}));
    for(const id of ['launch-goal','launch-target']){
      $(id).addEventListener('input',()=>{pending=null;$('confirm-live-btn').hidden=true;});
    }
    $('new-task-btn').addEventListener('click',()=>openModal(''));
    $('composer-send').addEventListener('click',()=>openModal($('task-composer').value));
    $('task-composer').addEventListener('keydown',e=>{if(e.key==='Enter'&&(e.ctrlKey||e.metaKey)){e.preventDefault();openModal($('task-composer').value);}});
    $('modal-close').addEventListener('click',closeModal);$('modal-cancel').addEventListener('click',closeModal);$('modal-backdrop').addEventListener('click',e=>{if(e.target===$('modal-backdrop'))closeModal();});document.addEventListener('keydown',e=>{if(e.key==='Escape')closeModal();});
    $('preflight-btn').addEventListener('click',preflight);$('confirm-live-btn').addEventListener('click',liveLaunch);
    $('copy-mission-btn').addEventListener('click',async()=>{const id=chosen()?.id||'';if(!id)return;try{await navigator.clipboard.writeText(id);toast('Mission ID скопирован.');}catch(e){toast('Mission ID: '+id);}});
    $('theme-button').addEventListener('click',()=>{document.body.classList.toggle('light-theme');toast('Тема переключена.');});
    setInterval(()=>{$('clock-label').textContent=new Date().toLocaleTimeString('ru-RU',{hour:'2-digit',minute:'2-digit'});},15000);
    setInterval(refresh,2400);
  }
  init();
})();
