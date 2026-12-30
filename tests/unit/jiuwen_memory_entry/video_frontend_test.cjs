const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const path = require('node:path');
const widget = fs.readFileSync(path.join(path.dirname(process.argv[2]), 'video-select.js'), 'utf8');
const source = fs.readFileSync(process.argv[2], 'utf8');
const flush = async () => { for (let n = 0; n < 40; n++) await Promise.resolve(); };

async function cancelWhilePreparing(stage) {
  const elements = [], calls = [], pictureLoads = [], instances = [];
  let cards = ['one','two'].map(id=>({id,name:id+'.mp4',poster_url:'/poster/'+id,
    upload_state:'uploaded',parse_state:'running',preview_state:'ready',sprite_state:'ready',tags:[]}));
  let release, armed = false, uploads = 0;
  class Element {
    constructor(tag) {
      this.tag = tag; this.children = []; this.events = {}; this.value = '';
      this.classList = {add(){}, remove(){}}; elements.push(this);
    }
    append(...items) {
      for (const item of items) {
        item.remove?.();
        item.parentElement = this;
        this.children.push(item);
      }
    }
    prepend(item){this.insertBefore(item,this.children[0]||null);}
    remove(){if(this.parentElement){const parent=this.parentElement;parent.children=parent.children.filter(item=>item!==this);this.parentElement=null;}}
    replaceWith(item){const parent=this.parentElement;if(parent){parent.insertBefore(item,this);this.remove();}}
    insertBefore(item,before){item.remove?.();const index=before?this.children.indexOf(before):this.children.length;assert.ok(index>=0);item.parentElement=this;this.children.splice(index,0,item);}
    replaceChildren(...items) { for(const item of items)item.parentElement=this;this.children = items; }
    setAttribute(name,value) {this[name]=value;}
    getAttribute(name) {return this[name];}
    removeAttribute(name) {delete this[name];}
    get childElementCount() {return this.children.length;}
    getBoundingClientRect() {return {left:100,top:100,bottom:142,width:400};}
    removeEventListener(name) {delete this.events[name];}
    scrollIntoView() {}
    focus() {}
    click() {this.onclick();}
    style = {};
    addEventListener(name, fn) { this.events[name] = fn; }
    get options() {
      if (this.tag === 'select') return this.children.filter(child => child.tag === 'option');
    }
    insertAdjacentElement() {}
    showModal() { this.open = true; }
    close() { this.open = false; }
  }
  const byId = {};
  for (const id of ['refresh', 'reload-settings', 'settings-list', 'tab-settings', 'tab-videos', 'browse-results', 'topic-video']) byId[id] = new Element('div');
  const main = new Element('main'), nav = new Element('nav'), body = new Element('body');
  const caps = {available: true, upload_enabled: true, parse_enabled: true, max_bytes: 1000};
  if (stage === 'missing-asr') Object.assign(caps, {
    upload_enabled:false, parse_enabled:false, missing:['asr_disabled', 'native_video_pipeline']
  });
  let failModelSave=false;
  const settings={version:0,video_hot_update:true,video_requires_restart:false,embedding_requires_restart:false,models:{
    vision:{provider:'openai',base_url:'https://vision.test/v1',model:'vision',no_auth:true,enabled:true},
    asr:{provider:'openai_transcription',base_url:'https://asr.test/v1',model:'asr',no_auth:true,enabled:true},
    embedding:{provider:'bge_m3',local_path:'/models-local/bge-m3',dimension:1024,base_url:'',model:'bge-m3',no_auth:true},
  }};
  if (stage === 'provider-presets') {
    settings.hashing_available = true;
    Object.assign(settings.models.asr, {provider:'token_plan', base_url:'https://dashscope.aliyuncs.com/api/v1'});
  }
  if(stage==='models-cold')settings.video_hot_update=false;
  if(stage==='models-empty')settings.models.vision={provider:'openai',base_url:'',model:'',no_auth:true,enabled:false};
  const windowListeners = {};
  const context = vm.createContext({
    document: {
      createElement: tag => new Element(tag), body,
      querySelector: selector => {
        if (selector === '#portal-shell .app-main main') return main;
        if (selector === 'nav') return nav;
        throw new Error('Unexpected mount: ' + selector);
      },
      querySelectorAll: () => [],
    },
    window:{innerHeight:900,addEventListener(name,fn){windowListeners[name]=fn;}, removeEventListener(){}}, memoryViewContext:()=>({view:['cards-poll','category-reset'].includes(stage)?'video':'memories',mode:'text',filters:{lifecycle:'active'}}), URL, URLSearchParams,
    $: id => byId[id], language: 'zh', browserReady: Promise.resolve(), sessionExpired: false,
    portalSession:'test-tab-session', sharedPortal:stage.startsWith('shared-settings'),
    videoModelSettingsAvailable:false, renderSettings(){},
    expireSession(){context.sessionExpired=true;},
    setTimeout:stage==='cards-poll'?()=>0:setTimeout, clearTimeout,
    fetch: async (url, request) => {
      calls.push([url, request.method]);
      assert.equal(request.headers['X-Memory-Portal-Session'],'test-tab-session',
        'video JSON requests must carry the tab session token');
      if(stage==='capabilities-401'&&url.endsWith('/capabilities'))
        return {ok:false,status:401,json:async()=>({message:'video unavailable'})};
      if(stage==='settings-401'&&url.endsWith('/settings'))
        return {ok:false,status:401,json:async()=>({message:'expired'})};
      let data = url.endsWith('/capabilities') ? structuredClone(caps) : {id: 'resource'};
      if(url.includes('/resources?'))data={count:cards.length,items:structuredClone(cards)};
      if(url.endsWith('/resources/one'))data={...cards[0],memories:[],slides:[],poster_url:null};
      if(url.endsWith('/settings')){
        instances.push([request.method, request.headers['X-Memory-Portal-Instance']]);
        if (request.headers['X-Memory-Portal-Instance'] === 'team%20B')
          return {ok:false,status:404,json:async()=>({message:'settings unavailable'})};
        if(request.method==='POST'){
          if(failModelSave)return {ok:false,status:failModelSave==='conflict'?409:503,json:async()=>({message:'save unavailable'})};
          const payload=JSON.parse(request.body);assert.equal(payload.version,settings.version);
          assert.equal(Object.keys(payload.models).length,1);
          for(const [name,value]of Object.entries(payload.models))settings.models[name]={...settings.models[name],...value};
          settings.version++;
        }
        data=JSON.parse(JSON.stringify(settings));
      }
      if (armed && url.endsWith(stage)) {
        armed = false;
        data = await new Promise(resolve => { release = () => resolve(data); });
      }
      return {ok: true, status: 200, json: async () => data};
    },
    XMLHttpRequest: class {
      constructor() {
        uploads++;
        if(stage!=='upload-session')throw new Error('Cancelled upload started');
        this.upload={};this.headers={};this.status=200;
      }
      open(){}
      setRequestHeader(name,value){this.headers[name]=value;}
      send(){
        assert.equal(this.headers['X-Memory-Portal-Session'],'test-tab-session',
          'binary video upload must carry the tab session token');
        this.onload();
      }
    },
  });
  context.PortalVideoPreview = {loadImage:(image,path)=>{pictureLoads.push({image,path});},Scrubber: class {clear(){} detach(){} leave(){} isActive(){return false;} position(){return 0;} attach(){}}};
  if (stage === 'provider-presets') vm.runInContext(widget, context);
  if (stage === 'shared-settings-late') {
    context.settingsInstance = 'team A';
    context.activeTab = 'settings';
  }
  vm.runInContext(source, context);
  await flush();
  if (stage === 'shared-settings-late') {
    assert.deepEqual(instances, [['GET','team%20A']]);
    assert.equal(context.videoModelSettingsAvailable, true);
    return;
  }
  if (stage === 'shared-settings') {
    await byId['tab-settings'].events.click();
    assert.deepEqual(instances, []);
    const change = windowListeners['portal-settings-instance'];
    change({detail:'team A'});
    await flush();
    const key = elements.find(x => x.id === 'media-vision-api_key');
    key.value = 'draft-key';
    key.oninput();
    const pending = elements.find(x => x['aria-label'] === '保存视频理解').onclick();
    assert.equal(context.videoModelSettingsAvailable, true);
    change({detail:'team B'});
    assert.equal(context.videoModelSettingsAvailable, false);
    assert.equal(key.value, '');
    await pending; await flush();
    assert.equal(context.videoModelSettingsAvailable, false);
    assert.deepEqual(instances, [['GET','team%20A'], ['POST','team%20A'], ['GET','team%20B']]);
    return;
  }
  if (stage === 'missing-asr') {
    const buttons = elements.filter(x => x.textContent === '＋ 添加视频');
    assert.equal(buttons.length, 2);
    assert.ok(buttons.every(x => x.disabled && x.title.includes('音频处理') && !x.title.includes('视频理解')));
    assert.equal(elements.filter(x => x.tag === 'small' && x.textContent.includes('开启多模态')).length, 2);
    for (const [name, hint] of [['vision', /视觉理解.*qwen3\.8-flash/], ['asr', /语音识别.*qwen-audio-3\.1-asr-flash/]]) {
      const input = elements.find(x => x.id === 'media-' + name + '-model');
      const description = input.parentElement.children.find(x => x.id === input['aria-describedby']);
      assert.match(description.textContent, hint);
      assert.doesNotMatch(description.textContent, /百炼|DashScope/);
    }
    assert.equal(elements.find(x => x.id === 'media-embedding-model')['aria-describedby'], undefined);
    Object.assign(caps, {upload_enabled:true, parse_enabled:false, missing:['native_video_pipeline']});
    await byId['tab-settings'].events.click(); await flush();
    assert.ok(buttons.every(x => !x.disabled && !x.title), 'settings reload must reflect another tab enabling ASR');
    Object.assign(caps, {upload_enabled:false, parse_enabled:false, missing:['asr_disabled']});
    await byId['reload-settings'].events.click(); await flush();
    assert.ok(buttons.every(x => x.disabled && x.title.includes('音频处理')));
    Object.assign(caps, {upload_enabled:true, parse_enabled:true, missing:[]});
    const model = elements.find(x => x.id === 'media-asr-model');
    model.value = 'speech'; model.oninput();
    await elements.find(x => x['aria-label'] === '保存音频处理').onclick();
    assert.ok(buttons.every(x => !x.disabled && !x.title));
    return;
  }
  if(stage==='capabilities-401'){
    assert.equal(context.sessionExpired,false,'optional probe must not expire the memory session');
    assert.equal(byId['topic-video'].hidden,true,'unavailable video entry must be hidden');
    assert.equal(elements.filter(x=>x.textContent==='＋ 添加视频').at(-1).hidden,true);
    return;
  }
  if(stage==='settings-401'){
    await byId['tab-settings'].events.click();await flush();
    assert.equal(context.sessionExpired,true,'other video 401 responses still expire the session');
    return;
  }
  assert.equal(elements.find(x => x.id === 'all-video-resources').children[0].id, 'videos', 'video view must mount inside the unified memory warehouse');
  if (!['cards-poll','category-reset'].includes(stage)) {
    assert.equal(elements.find(x => x.id === 'all-video-resources').hidden, true, 'all-memories view must not display video cards');
    assert.equal(calls.some(([url]) => url.includes('/resources?')), false, 'all-memories view must not fetch video resources');
  }
  if(stage==='cards-poll'){
    const grid=elements.find(x=>x.className==='video-grid');
    const refresh=elements.find(x=>x.textContent==='刷新');
    const reload=async()=>{refresh.onclick();await flush();};
    assert.equal(grid.children.length,2,JSON.stringify({calls,error:elements.find(x=>x.className==='video-error').textContent}));assert.equal(pictureLoads.length,2);
    pictureLoads.forEach(({image})=>image.events.load?.());
    const first=grid.children[0],cover=first.children[0].children[0],photo=cover.children[0];
    await reload();assert.equal(grid.children[0],first);assert.equal(cover.children[0],photo);
    assert.equal(pictureLoads.length,2,'unchanged poll must not re-fetch covers');
    assert.ok(first.children[0].children[1].children.some(x=>x.textContent==='正在解析'));
    const reason = () => first.children[0].children[1].children.find(x => x.className === 'video-error')?.textContent;
    Object.assign(cards[0], {parse_state:'failed', error:'video_vision_auth', storyboard_mode:true,
      storyboard_state:'not_requested'});
    await reload();
    assert.match(reason(), /视频理解模型.*API Key/);
    first.children[0].onclick(); await flush();
    const caption = elements.find(x => x.className === 'video-slide-memory');
    assert.equal(caption.parentElement.children.find(x => x.className === 'video-error')?.textContent, reason());
    assert.ok(!caption.children.some(x => x.textContent?.includes('解析完成后')));
    cards[0].error='video_asr_timeout'; await reload();
    assert.match(reason(), /音频处理模型.*超时/);
    Object.assign(cards[0], {error:'secret-path', partial_write:true, retry_requires_reconciliation:true});
    await reload();
    assert.match(reason(), /日志.*核对/);
    assert.doesNotMatch(reason(), /secret-path/);
    assert.equal(first.children[1].children.find(x=>x.textContent==='重试解析').disabled, true);
    Object.assign(cards[0], {parse_state:'running', partial_write:false, retry_requires_reconciliation:false});
    await reload(); assert.equal(reason(), undefined, 'retry must clear stale errors');
    cards[0].parse_state='succeeded';await reload();
    assert.equal(reason(), undefined);
    assert.ok(!first.children[0].children[1].children.some(x=>x.textContent==='正在解析'),'status text must still update');
    assert.equal(grid.children[0],first);assert.equal(cover.children[0],photo);
    assert.equal(pictureLoads.length,2,'status changes must preserve loaded covers');
    cards.reverse();await reload();assert.equal(grid.children[1],first);
    assert.equal(pictureLoads.length,2,'reordering must retain loaded covers');
    cards[1].slides=[{url:'/frames/new-version'}];await reload();
    assert.equal(pictureLoads.length,3);assert.equal(cover.children[0],photo,'keep old picture until replacement loads');
    pictureLoads[2].image.events.load();assert.equal(cover.children[0],pictureLoads[2].image);
    cards[1].slides=[{url:'/frames/pending-version'}];await reload();
    cards=cards.filter(item=>item.id!=='one');await reload();
    const oldPhoto=cover.children[0];pictureLoads[3].image.events.load();
    assert.equal(cover.children[0],oldPhoto,'retired card must ignore late image completion');
    assert.equal(grid.children.length,1);assert.notEqual(grid.children[0],first);
    cards=[];await reload();assert.equal(grid.children[0].tag,'p');
    assert.equal(elements.find(x=>x.id==='all-video-resources').hidden,false,'empty video tab must stay visible with empty-state hint');
    windowListeners['portal-memory-view']?.({detail:{view:'memories',mode:'text',filters:{lifecycle:'active'}}});await flush();
    assert.equal(elements.find(x=>x.id==='all-video-resources').hidden,true,'switching back to all memories must hide video cards');return;
  }
  if(stage==='category-reset'){
    cards=[];
    const tabs=elements.find(x=>x['aria-label']==='视频分类');
    const [all,knowledge]=tabs.children;
    knowledge.onclick();await flush();
    let last=calls.filter(([url])=>url.includes('/resources?')).at(-1)[0];
    assert.match(last,/category=knowledge/);assert.equal(knowledge['aria-pressed'],'true');assert.equal(all['aria-pressed'],'false');
    elements.find(x=>x.textContent==='下一页').onclick();await flush();
    last=calls.filter(([url])=>url.includes('/resources?')).at(-1)[0];
    assert.match(last,/offset=6/);assert.match(last,/category=knowledge/);
    windowListeners['portal-memory-reset']?.();
    windowListeners['portal-memory-view']?.({detail:{view:'video',mode:'text',filters:{}}});
    await flush();
    last=calls.filter(([url])=>url.includes('/resources?')).at(-1)[0];
    assert.match(last,/offset=0/);assert.doesNotMatch(last,/category=/);
    assert.equal(all['aria-pressed'],'true');assert.equal(knowledge['aria-pressed'],'false');
    return;
  }
  if (stage === 'provider-presets') {
    await byId['tab-settings'].events.click(); await flush();
    const field = id => elements.find(x => x.id === 'media-' + id);
    const select = (id, value) => { const input=field(id); input.value=value; input.onchange(); };
    const save = title => elements.find(x => x['aria-label'] === '保存' + title).onclick();
    assert.equal(field('asr-provider').value, 'dashscope');
    assert.equal(field('asr-protocol').value, 'dashscope');
    assert.equal(field('asr-protocol').parentElement.hidden, false);
    assert.deepEqual(field('asr-protocol').options.map(option => option.value), ['openai', 'dashscope']);
    assert.ok(!field('asr-provider').options.some(x=>x.value.startsWith('coding_plan:')));
    assert.equal(field('vision-provider').value, 'custom');
    field('asr-api_key').value = 'old-secret';
    select('asr-provider', 'token_plan:dashscope');
    assert.equal(field('asr-api_key').value, '');
    assert.equal(field('asr-base_url').value, 'https://token-plan.cn-beijing.maas.aliyuncs.com/api/v1');
    await save('音频处理');
    assert.equal(settings.models.asr.provider, 'token_plan');
    assert.ok(!('plan' in settings.models.asr) && !('protocol' in settings.models.asr));
    select('asr-provider', 'custom');
    assert.equal(field('asr-base_url').value, '');
    assert.equal(field('asr-protocol').parentElement.hidden, false);
    select('asr-protocol', 'dashscope');
    field('asr-base_url').value = 'https://asr.test/api/v1';
    await save('音频处理');
    assert.equal(settings.models.asr.provider, 'token_plan');
    assert.equal(field('asr-provider').value, 'custom');
    assert.equal(field('asr-protocol').value, 'dashscope');
    select('vision-provider','dashscope');
    assert.equal(field('vision-base_url').value, 'https://dashscope.aliyuncs.com/compatible-mode/v1');
    select('vision-provider','token_plan:dashscope');
    await save('视频理解');
    assert.equal(settings.models.vision.provider, 'token_plan');
    assert.equal(field('vision-provider').value, 'token_plan:dashscope');
    const trigger = field('vision-provider-trigger');
    trigger.onclick();
    const list = field('vision-provider-choices');
    const groups = () => list.children.map(x => x['aria-label']);
    assert.deepEqual(groups(), ['Token Plan','Coding Plan','API','其他']);
    const menu = list.parentElement;
    const search = menu.children[0].children[0];
    search.value = 'ZhiPu'; search.oninput();
    assert.deepEqual(groups(), ['Coding Plan','API']);
    field('vision-api_key').value = 'discard-on-change';
    menu.onkeydown({key:'Enter', preventDefault(){}, stopPropagation(){}});
    assert.equal(field('vision-base_url').value, 'https://open.bigmodel.cn/api/coding/paas/v4');
    assert.equal(field('vision-api_key').value, '');
    assert.equal(field('vision-protocol').parentElement.hidden, false);
    await save('视频理解');
    assert.equal(settings.models.vision.provider, 'openai');
    assert.equal(field('vision-provider').value, 'coding_plan:zhipu');
    trigger.onclick();
    search.value='not-a-provider'; search.oninput();
    assert.equal(list.children[0].className, 'media-choice-empty');
    menu.onkeydown({key:'Escape', preventDefault(){}, stopPropagation(){}});
    assert.equal(menu.hidden,true);
    field('vision-base_url').value = 'https://open.bigmodel.cn.example.invalid/api/coding/paas/v4';
    field('vision-base_url').oninput();
    assert.equal(field('vision-provider').value, 'custom');
    select('embedding-provider','hashing');
    assert.ok(field('embedding-api_key').parentElement.hidden && field('embedding-base_url').parentElement.hidden);
    select('embedding-provider','dashscope');
    assert.ok(!field('embedding-provider').options.some(x=>x.value.includes('_plan:')));
    assert.equal(field('embedding-protocol').parentElement.hidden, false);
    assert.equal(field('embedding-no_auth').checked, false);
    await save('Embedding 向量模型');
    assert.equal(settings.models.embedding.provider, 'openai');
    assert.equal(field('embedding-provider').value, 'dashscope');
    return;
  }
  if(stage.startsWith('models')){
    byId['tab-settings'].events.click();await flush();
    const toggle=elements.find(x=>x['aria-label']==='启用视频理解');
    const save = elements.find(x => x['aria-label'] === '保存视频理解');
    const model = elements.find(x => x.id === 'media-vision-model');
    const key = elements.find(x => x.id === 'media-vision-api_key');
    const cards = elements.filter(x => x.className === 'settings-group');
    assert.equal(cards.length, 3);
    const dialog = elements.find(x => x['aria-labelledby'] === 'media-vision-title');
    assert.ok(cards.every(x => x.children[1].className === 'media-model-summary'));
    assert.ok(!dialog.open);
    elements.find(x => x['aria-label'] === '配置视频理解').onclick();
    assert.ok(dialog.open && dialog.children.some(x => x.className === 'settings-fields'));
    const before=calls.filter(([,method])=>method==='POST').length;
    assert.equal(save.disabled,true);
    if(stage==='models-cold'){
      assert.equal(toggle.hidden,false);assert.equal(toggle.disabled,true);
      await toggle.onclick();assert.equal(calls.filter(([,method])=>method==='POST').length,before);
      model.value='vision-cold';model.oninput();
      settings.video_requires_restart=true;await save.onclick();
      assert.equal(toggle.disabled,true);
      assert.ok(elements.some(x=>String(x.textContent||'').includes('重启记忆服务生效')));return;
    }
    if(stage==='models-empty'){
      await toggle.onclick();
      assert.equal(calls.filter(([,method])=>method==='POST').length,before,'unconfigured toggle must not enable');
      elements.find(x=>x.id==='media-vision-base_url').value='https://vision.test/v1';
    }else{
      await toggle.onclick();assert.equal(toggle['aria-checked'],'false');
      assert.equal(settings.models.vision.model,'vision','turning off must keep the model');
      await toggle.onclick();assert.equal(toggle['aria-checked'],'true');
    }
    const audio = elements.find(x=>x.id==='media-asr-model');
    audio.value='pending-asr';audio.oninput();
    model.value='new-vision';model.oninput();
    elements.find(x=>x.id==='media-vision-no_auth').checked=false;
    key.value='private-model-key';key.oninput();
    failModelSave=true;await save.onclick();
    assert.equal(key.value,'private-model-key','failed saves retain the form');
    failModelSave=false;await save.onclick();
    assert.equal(key.value,'');assert.equal(settings.models.vision.model,'new-vision');
    assert.equal(settings.models.vision.enabled,true);assert.equal(settings.models.asr.model,'asr');
    assert.equal(audio.value,'pending-asr','saving a different card preserves the draft');
    const discard = elements.filter(x=>x.textContent==='放弃更改');
    await discard[1].onclick();
    assert.equal(toggle['aria-checked'],'true');
    model.value='my-conflicting-draft';model.oninput();failModelSave='conflict';await save.onclick();
    assert.equal(save.disabled,true,'conflicts require a fresh baseline');
    const writes=calls.filter(([,method])=>method==='POST').length;await save.onclick();
    assert.equal(calls.filter(([,method])=>method==='POST').length,writes,'stale form must not silently overwrite external fields');
    failModelSave=false;await discard[0].onclick();
    assert.equal(model.value,'new-vision');return;
  }

  const file = elements.find(x => x.type === 'file');
  file.files = [{name: 'cat.mp4', size: 4}]; file.onchange();
  const submit = elements.find(x => x.textContent === '上传视频');
  const cancel = elements.find(x => x.textContent === '取消');
  if(stage==='upload-session'){
    await submit.onclick();assert.equal(uploads,1);return;
  }
  armed = true;
  const operation = submit.onclick();
  await flush();
  assert.ok(release, 'test must stop inside the intended preparation request');
  cancel.onclick(); release(); await operation;
  assert.equal(uploads, 0, 'cancelling before transfer must prevent XHR and inference');
  if (stage === '/resources') {
    assert.ok(calls.some(([url]) => url.endsWith('/resource/forget')), 'created reservation must be hidden');
  } else {
    assert.ok(!calls.some(([url, method]) => url.endsWith('/resources') && method === 'POST'),
      'cancelled capability check must not create an upload reservation');
  }
}

(async () => {
  await cancelWhilePreparing('capabilities-401');
  await cancelWhilePreparing('settings-401');
  await cancelWhilePreparing('upload-session');
  await cancelWhilePreparing('cards-poll');
  await cancelWhilePreparing('category-reset');
  await cancelWhilePreparing('models-cold');
  await cancelWhilePreparing('models-configured');
  await cancelWhilePreparing('models-empty');
  await cancelWhilePreparing('missing-asr');
  await cancelWhilePreparing('provider-presets');
  await cancelWhilePreparing('shared-settings');
  await cancelWhilePreparing('shared-settings-late');
  await cancelWhilePreparing('/capabilities');
  await cancelWhilePreparing('/resources');
})().catch(error => { console.error(error); process.exitCode = 1; });
