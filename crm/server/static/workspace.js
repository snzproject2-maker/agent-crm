// Project register, revision viewer and the existing CRM chat share one workspace.
const workspace = (() => {
  const $ = id => document.getElementById(id);
  const sections = ['ГИП','ЭП','ГП','АР','КЖ','КМ','ТХ','ОВ','ДУ','ВК','ЭО','ЭМ','ПС','СС','АГПТ','ВН','ЭН','НВК','ТС','ОПЗ','ПОС','МОПБ','РООС','Расчёты','Смета'];
  const linked=new Map();
  let pid=null, files=[], reviews=[], tasks=[], stages=[], tabs=[], current=null, blob=null, generation=0, projectRequest=0, zoom=1;
  const personalKey = ()=>'project-space:'+ME.id;
  const list = id => $(id).replaceChildren();
  const findFile=id=>files.find(f=>f.id===id)||linked.get(id);
  const currentFile=()=>findFile(current);
  const setStatus=text=>{$('wsStatus').textContent=text;};
  const error=e=>setStatus(e.message || String(e));
  const button=(name,fn,cls='')=>{
    const el=document.createElement('button');el.type='button';el.textContent=name;el.className=cls;
    el.onclick=()=>Promise.resolve().then(fn).catch(error);return el;
  };
  function note(el,text){
    const n=document.createElement('div');n.className='ws-note';n.textContent=text;el.append(n);
  }
  function group(el,title){
    const d=document.createElement('details'),s=document.createElement('summary');
    d.open=true;s.textContent=title;d.append(s);el.append(d);return d;
  }
  function stored(){
    try{return JSON.parse(localStorage.getItem(personalKey())||'{}')||{};}catch{return {};}
  }
  function remember(data){localStorage.setItem(personalKey(),JSON.stringify({...stored(),...data}));}
  function layout(){
    const prefs=stored(), shell=$('scr-chat');
    for(const [key,value] of Object.entries({explorer:17,inspector:32,history:42})){
      shell.style.setProperty('--'+key,(prefs[key]||value)+'%');
    }
    $('app').classList.toggle('ws-hide-nav',prefs.navigation===false);
    $('wsGrid').classList.toggle('no-right',prefs.right===false);
    $('wsNavToggle').checked=prefs.navigation!==false;$('wsRightToggle').checked=prefs.right!==false;
    $('wsGrid').classList.toggle('no-files',prefs.files===false);
    $('wsRight').classList.toggle('no-history',prefs.historyOpen===false);
    $('wsFilesToggle').checked=prefs.files!==false;$('wsHistoryToggle').checked=prefs.historyOpen!==false;
  }
  function grip(id,key,parent,axis,reverse,min,max){
    const el=$(id);
    const adjust=value=>{
      value=Math.round(Math.max(min,Math.min(max,value)));remember({[key]:value});layout();
      el.setAttribute('aria-valuenow',value);
    };
    el.onpointerdown=e=>{el.setPointerCapture(e.pointerId);};
    el.onpointermove=e=>{
      if(!el.hasPointerCapture(e.pointerId))return;
      const r=$(parent).getBoundingClientRect();
      const pos=axis==='x'?(e.clientX-r.left)/r.width:(e.clientY-r.top)/r.height;
      adjust((reverse?1-pos:pos)*100);
    };
    el.onkeydown=e=>{
      if(!['ArrowLeft','ArrowRight','ArrowUp','ArrowDown'].includes(e.key))return;
      e.preventDefault();let dir=['ArrowRight','ArrowDown'].includes(e.key)?1:-1;
      adjust(parseFloat($('scr-chat').style.getPropertyValue('--'+key))+dir*(reverse?-2:2));
    };
  }
  function form(title,fields,submit){
    const dlg=document.createElement('dialog'),f=document.createElement('form'),h=document.createElement('h2');
    dlg.id='wsBox';h.textContent=title;f.append(h);
    for(const field of fields){
      const label=document.createElement('label');label.textContent=field.label;
      const el=document.createElement(field.options?'select':field.multiline?'textarea':'input');
      el.name=field.key;el.required=field.required!==false;
      if(field.options)for(const opt of field.options)el.add(new Option(...(Array.isArray(opt)?opt:[opt,opt])));
      if(field.type)el.type=field.type;
      if(field.accept)el.accept=field.accept;
      if(field.value!=null)el.value=field.value;
      label.append(el);f.append(label);
    }
    const msg=document.createElement('p');msg.className='err';f.append(msg);
    const menu=document.createElement('menu'),save=document.createElement('button');
    save.type='submit';save.className='btn primary';save.textContent='Сохранить';
    menu.append(button('Отмена',()=>dlg.close(),'btn'),save);f.append(menu);dlg.append(f);document.body.append(dlg);
    dlg.onclose=()=>dlg.remove();
    f.onsubmit=async e=>{e.preventDefault();save.disabled=true;
      try{await submit(new FormData(f));dlg.close();}catch(ex){msg.textContent=ex.message;}finally{save.disabled=false;}
    };dlg.showModal();
  }
  async function request(path,opts){
    const r=await fetch('/api/projects'+path,opts);
    if(!r.ok){const j=await r.json().catch(()=>({}));throw Error(j.error || 'Ошибка '+r.status);}
    return r;
  }
  const jsonPost=body=>({method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  function newProject(){
    form('Новый проект',[{key:'name',label:'Название проекта'}],async data=>{
      const r=await request('',jsonPost({name:data.get('name')}));await enter((await r.json()).id);
    });
  }
  function clearPreview(){
    generation++;$('wsViewer').replaceChildren();
    if(blob){URL.revokeObjectURL(blob);blob=null;}
    $('wsZoomIn').hidden=$('wsZoomOut').hidden=true;$('wsActions').hidden=true;
    $('wsMeta').textContent='';$('wsOriginal').hidden=true;
  }
  function clearChat(){
    ++chatRequest;if(chatES){chatES.close();chatES=null;}chatSessionId=null;chatLastId=0;chatFiles=[];
    for(const id of ['chatHistory','chatDrafts','chatSessions','wsConversations'])list(id);
    $('chatInput').value='';$('draftPanel').hidden=true;renderChatAttach();
  }
  function leave(){projectRequest++;clearChat();clearPreview();pid=null;files=[];reviews=[];tasks=[];stages=[];tabs=[];current=null;}
  function saveTabs(){
    if(!pid || !ME)return;
    sessionStorage.setItem(personalKey()+':tabs:'+pid,JSON.stringify({tabs:tabs.filter(Number.isInteger),current}));
  }
  async function enter(preferred){
    saveTabs();leave();linked.clear();layout();
    const ticket=projectRequest;
    const projects=(await (await request('')).json()).projects;
    if(ticket!==projectRequest)return;
    const select=$('wsProjects');
    select.replaceChildren(new Option('Личное пространство',''),...projects.map(p=>new Option(p.name,p.id)));
    let wanted=preferred===undefined?(Object.hasOwn(stored(),'pid')?stored().pid:projects[0]?.id):preferred;
    pid=projects.find(p=>p.id===Number(wanted))?.id || null;
    select.value=pid||'';remember({pid});
    render();setStatus(pid?'Проект · '+select.selectedOptions[0].text:'Личное пространство');
    await Promise.all([refresh(),selectConversation(null)]);
    if(ticket!==projectRequest||!pid)return;
    let previous={};try{previous=JSON.parse(sessionStorage.getItem(personalKey()+':tabs:'+pid)||'{}');}catch{}
    tabs=(previous.tabs||[]).filter(id=>files.some(f=>f.id===id));
    const id=tabs.includes(previous.current)?previous.current:tabs.at(-1);
    if(id||files.length)await openFile(id||files[0].id);

  }
  async function refresh(selectId){
    if(!pid)return;
    const ticket=projectRequest, project=pid;
    const data=await(await request('/'+project)).json();
    if(ticket!==projectRequest)return;
    files=data.files;reviews=data.reviews;tasks=data.tasks;stages=data.stages;render();
    if(selectId)await openFile(selectId);
  }
  function render(){
    const explorer=$('wsTree');explorer.replaceChildren();
    const latest=new Map();
    for(const file of files)if(!latest.has(file.series))latest.set(file.series,file);
    const groups=new Map();
    for(const file of latest.values()){
      if(!groups.has(file.section))groups.set(file.section,group(explorer,file.section));
      const b=button(file.name,()=>openFile(file.id));b.title=[file.block,file.floor,'версия '+file.revision].filter(Boolean).join(' · ');
      b.classList.toggle('active',file.series===currentFile()?.series);groups.get(file.section).append(b);
    }
    if(!files.length)note(explorer,pid?'Добавьте исходный документ.':'Создайте проект для работы с файлами.');
    const history=$('wsVersions');history.replaceChildren();
    for(const f of files)history.append(button(f.name+' · v'+f.revision+' · '+f.author+' · '+f.created,()=>openFile(f.id),'ws-history-item'));
    if(!files.length)note(history,'Версий пока нет.');
    const phaseList=$('wsStages');phaseList.replaceChildren();
    for(const stage of stages){
      const items=reviews.filter(r=>r.stage===stage);
      const phase=group(phaseList,stage);phase.open=false;
      if(!items.length)note(phase,'Передачи пока не зарегистрированы.');
      for(const r of items)phase.append(button(r.recipient+' · '+r.note+(r.resolution?' · проверено':' · ожидает проверки'),
        ()=>openFile(r.resolved_file||r.source),'ws-history-item'));
    }
    const records=$('wsReviews');records.replaceChildren();
    for(const r of reviews){
      const d=group(records,r.recipient+' · '+r.kind+(r.resolution?' · закрыто':' · открыто'));d.open=false;
      note(d,r.stage+' · '+r.note+' · '+r.initiator+' · '+r.created);
      for(const [label,id] of [['Исходная версия',r.source],['Сопоставить с',r.reference],['Проверенная версия',r.resolved_file]]){
        const f=files.find(f=>f.id===id);
        if(f)d.append(button(label+' · '+f.name+' v'+f.revision+(latest.get(f.series)?.id!==id?' (есть новая версия)':''),()=>openFile(f.id),'ws-history-item'));
      }
      if(r.resolution)note(d,r.resolution+' · '+r.checked_by+' · '+r.resolved_at);
      else if(['architect','admin'].includes(ME.role))d.append(button('Записать результат проверки',()=>resolve(r),'ws-history-item'));
    }
    if(!reviews.length)note(records,'Передач и замечаний пока нет.');
    const taskList=$('wsTaskList');taskList.replaceChildren();
    for(const t of tasks)taskList.append(button(t.title+' · '+STATUS[t.status],()=>openTask(t.id),'ws-history-item'));
    if(!tasks.length)note(taskList,'Нет задач по версиям проекта.');
    renderTabs();if(!current)empty();
  }
  function empty(){
    clearPreview();
    const pane=document.createElement('div');pane.className='ws-empty';
    const title=document.createElement('b');title.textContent=files.length?'Откройте документ':'Документы проекта';
    pane.append(title,button(pid?'Добавить файл':'Создать проект',()=>pid?upload():newProject(),'btn'));
    $('wsViewer').append(pane);
  }
  function renderTabs(){
    const el=$('wsTabs');el.replaceChildren();
    for(const id of tabs){
      const f=findFile(id);if(!f)continue;
      const tab=document.createElement('div');tab.className='ws-tab'+(id===current?' active':'');
      tab.append(button(f.name+(f.revision?' · v'+f.revision:''),()=>openFile(id)),button('×',async()=>{
        tabs=tabs.filter(t=>t!==id);
        if(current===id){current=null;if(tabs.length)await openFile(tabs.at(-1));}
        saveTabs();render();
      }));el.append(tab);
    }
  }
  function upload(revision=false){
    if(!pid){newProject();return;}
    const f=currentFile(), project=pid;
    const fields=[{key:'file',label:'Файл до 20 МиБ',type:'file',accept:'.pdf,.doc,.docx,.dxf,.dwg,.lir,.ifc,.xlsx'}];
    if(!revision)fields.push({key:'section',label:'Раздел',options:sections,value:'АР'},
      {key:'block',label:'Корпус / блок',required:false},{key:'floor',label:'Этаж / отметка',required:false});
    form(revision?'Новая версия · '+f.name:'Исходный документ',fields,async data=>{
      if(revision)data.set('series',f.series);
      const r=await request('/'+project+'/files',{method:'POST',body:data});await refresh((await r.json()).id);
    });
  }
  async function openFile(id){
    const f=findFile(id);if(!f)return;
    current=id;if(!tabs.includes(id))tabs.push(id);saveTabs();clearPreview();render();
    const ticket=generation, url='/'+pid+'/files/'+id;
    $('wsOriginal').hidden=false;$('wsOriginal').href=f.url||'/api/projects'+url+'/original';
    $('wsMeta').textContent=[f.section,f.block,f.floor,f.revision?'v'+f.revision:''].filter(Boolean).join(' / ');
    $('wsActions').hidden=!!f.url;$('wsTask').hidden=ME.role==='student'||!(/\.(lir|dwg|dxf)$/i.test(f.name));
    note($('wsViewer'),'Подготовка документа…');
    try{
      const r=f.url?await fetch(f.url+'?preview=1'):await request(url+'/preview');
      if(!r.ok)throw Error((await r.json()).error||'Ошибка просмотра');
      const content=await r.blob();
      if(ticket!==generation)return;
      blob=URL.createObjectURL(content);const image=content.type.split(';')[0]==='image/svg+xml';
      const el=document.createElement(image?'img':'iframe');el.title=f.name;
      el.src=blob+(image?'':'#navpanes=0&view=FitH');$('wsViewer').replaceChildren(el);
      $('wsZoomIn').hidden=$('wsZoomOut').hidden=!image;zoom=1;
    }catch(e){if(ticket===generation){list('wsViewer');note($('wsViewer'),e.message);}}
  }
  const fileOptions=()=>files.map(f=>[f.section+' · '+f.name+' · v'+f.revision,f.id]);
  function review(){
    const source=current,project=pid;
    form('Передача между разделами',[
      {key:'kind',label:'Вид записи',options:['Передача на согласование','Замечание','Запрос исходных данных']},
      {key:'stage',label:'Этап',options:stages,value:'Координация разделов'},
      {key:'recipient',label:'Раздел-получатель',options:sections,value:'КЖ'},
      {key:'reference',label:'Связанная версия',options:[['Без второго документа',''],...fileOptions().filter(o=>o[1]!==source)],required:false},
      {key:'note',label:'Что передаётся или требует проверки (оси, отметка, размеры)',multiline:true}
    ],async data=>{await request('/'+project+'/reviews',jsonPost({...Object.fromEntries(data),source,reference:data.get('reference')||null}));await refresh();});
  }
  function resolve(r){
    form('Результат проверки',[
      {key:'file',label:'Проверенная версия',options:fileOptions(),value:current||r.source},
      {key:'resolution',label:'Решение проверяющего',multiline:true}
    ],async data=>{await request('/'+pid+'/reviews/'+r.id+'/resolve',jsonPost(Object.fromEntries(data)));await refresh();});
  }
  async function currentSource(){
    const f=currentFile(),project=pid;if(!f)throw Error('Откройте документ');
    const r=await request('/'+pid+'/files/'+f.id+'/original');
    const bytes=await r.blob();if(project!==pid||f.id!==current)throw Error('Выбран другой документ');
    return new File([bytes],f.name,{type:bytes.type});
  }
  async function task(){
    const f=currentFile(),file=await currentSource(),op=/\.lir$/i.test(f.name)?'lira':'cad';
    show('board');
    $('ntOperation').value=op;taskOperationChanged();$('ntLayer').value='';
    $('ntTitle').value=(op==='lira'?'Расчёт · ':'Таблица объектов · ')+f.name;
    $('ntDesc').value=[$('wsProjects').selectedOptions[0].text,f.section,f.block,f.floor,'v'+f.revision].filter(Boolean).join(' / ');
    const transfer=new DataTransfer();transfer.items.add(file);$('ntSource').files=transfer.files;$('ntSource').dataset.version=f.id;openModal('newTaskModal');
  }
  function conversations(rows,sid){
    const el=$('wsConversations');el.replaceChildren();
    rows.forEach(r=>el.append(button((r.id===sid?'● ':'')+(r.title||'Диалог №'+r.id),()=>selectConversation(r.id),'ws-history-item')));
  }
  function scale(factor){
    const img=$('wsViewer').querySelector('img');if(!img)return;
    zoom=Math.min(12,Math.max(.5,zoom*factor));img.style.width=img.style.height=zoom*100+'%';
  }
  function bind(id,fn){$(id).onclick=()=>Promise.resolve().then(fn).catch(error);}
  bind('wsNewProject',newProject);bind('wsUpload',()=>upload());bind('wsRev',()=>upload(true));bind('wsReview',review);
  bind('wsRefresh',()=>refresh());bind('wsTask',task);bind('wsZoomIn',()=>scale(1.4));bind('wsZoomOut',()=>scale(1/1.4));
  bind('wsToChat',async()=>{chatFiles.push(await currentSource());renderChatAttach();$('chatInput').focus();});
  $('wsProjects').onchange=e=>enter(e.target.value).catch(error);
  $('wsNavToggle').onchange=e=>{remember({navigation:e.target.checked});layout();};
  $('wsRightToggle').onchange=e=>{remember({right:e.target.checked});layout();};
  $('wsFilesToggle').onchange=e=>{remember({files:e.target.checked});layout();};
  $('wsHistoryToggle').onchange=e=>{remember({historyOpen:e.target.checked});layout();};
  bind('wsReset',()=>{remember({explorer:17,inspector:32,history:42,files:true,historyOpen:true,navigation:true,right:true});layout();});
  grip('wsLeftGrip','explorer','wsGrid','x',false,10,28);grip('wsRightGrip','inspector','wsGrid','x',true,22,48);
  grip('wsBottomGrip','history','wsRight','y',false,18,75);
  function fileLink(name,url){
    const supported=/\.(pdf|docx?|dwg|dxf|xlsx)$/i.test(name);
    return `<a href="${escHtml(url)}" ${supported?'data-workspace-file="'+escHtml(name)+'"':''}>${escHtml(name)}</a>`;
  }
  document.addEventListener('click',async e=>{
    const link=e.target.closest('a[data-workspace-file]');
    if(!link||e.ctrlKey||e.metaKey)return;
    e.preventDefault();
    try{
      const url=link.getAttribute('href'),name=link.dataset.workspaceFile;
      closeModal('taskModal');
      if($('scr-chat').classList.contains('hidden'))await show('chat');
      linked.set(url,{id:url,url,name,section:'Вложение'});await openFile(url);
    }catch(ex){error(ex);}
  });
  function suspend(){projectRequest++;generation++;saveTabs();}
  return {enter,leave,suspend,conversations,fileLink,get projectId(){return pid;}};
})();
