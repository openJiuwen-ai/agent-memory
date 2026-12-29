const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const source = fs.readFileSync(process.argv[2], 'utf8');
const flush = async () => { for (let n = 0; n < 40; n++) await Promise.resolve(); };

async function cancelWhilePreparing(stage) {
  const elements = [], calls = [], pictureLoads = [], revoked = [];
  let cards = ['one','two'].map(id=>({id,name:id+'.mp4',poster_url:'/poster/'+id,
    upload_state:'uploaded',parse_state:'running',preview_state:'ready',sprite_state:'ready',tags:[]}));
  let release, armed = false, uploads = 0;
  class Element {
    constructor(tag) {
      this.tag = tag; this.children = []; this.events = {}; this.value = '';
      if (tag === 'select') this.options = [];
      this.classList = {add(){}, remove(){}}; elements.push(this);
    }
    append(...items) {for(const item of items){item.remove?.();item.parentElement=this;this.children.push(item);if(this.tag==='select'&&item.tag==='option')this.options.push(item);}}
    prepend(item){this.insertBefore(item,this.children[0]||null);}
    remove(){if(this.parentElement){const parent=this.parentElement;parent.children=parent.children.filter(item=>item!==this);this.parentElement=null;}}
    replaceWith(item){const parent=this.parentElement;if(parent){parent.insertBefore(item,this);this.remove();}}
    insertBefore(item,before){item.remove?.();const index=before?this.children.indexOf(before):this.children.length;assert.ok(index>=0);item.parentElement=this;this.children.splice(index,0,item);}
    replaceChildren(...items) { for(const item of items)item.parentElement=this;this.children = items; }
    setAttribute(name,value) {this[name]=value;}
    addEventListener(name, fn) { this.events[name] = fn; }
    insertAdjacentElement() {}
    showModal() { this.open = true; }
    close() { this.open = false; }
  }
  const byId = {};
  for (const id of ['refresh', 'reload-settings', 'settings-list', 'tab-settings', 'tab-videos', 'browse-results', 'topic-multimodal']) byId[id] = new Element('div');
  const main = new Element('main'), nav = new Element('nav'), body = new Element('body');
  const caps = {available: true, upload_enabled: true, parse_enabled: false, max_bytes: 1000};
  let failModelSave=false;
  const settings={version:0,video_hot_update:true,video_requires_restart:false,embedding_requires_restart:false,models:{
    vision:{provider:'openai',base_url:'https://vision.test/v1',model:'vision',no_auth:true,enabled:true},
    image:{provider:'openai',base_url:'https://image.test/v1',model:'image',no_auth:true},
    asr:{provider:'openai_transcription',base_url:'https://asr.test/v1',model:'asr',no_auth:true,enabled:true},
    embedding:{provider:'bge_m3',local_path:'/models-local/bge-m3',dimension:1024,base_url:'',model:'bge-m3',no_auth:true},
  }};
  if(stage==='models-cold')settings.video_hot_update=false;
  if(stage==='models-empty')settings.models.vision={provider:'openai',base_url:'',model:'',no_auth:true,enabled:false};
  const windowListeners = {};
  const context = vm.createContext({
    crypto:require('node:crypto'),
    URL:{createObjectURL:f=>'blob:'+f.name,revokeObjectURL:url=>revoked.push(url)},
    document: {
      createElement: tag => new Element(tag), body,
      querySelector: selector => {
        if (selector === '#portal-shell .app-main main') return main;
        if (selector === 'nav') return nav;
        throw new Error('Unexpected mount: ' + selector);
      },
      querySelectorAll: () => [],
    },
    window:{addEventListener(name,fn){windowListeners[name]=fn;}}, memoryViewContext:()=>({view:['cards-poll','category-reset'].includes(stage)?'multimodal':'memories',mode:'text',filters:{lifecycle:'active'}}), URLSearchParams,
    $: id => byId[id], language: 'zh', browserReady: Promise.resolve(), sessionExpired: false,
    portalSession:'test-tab-session',setSearchMode(){},async switchTab(name){assert.equal(name,'multimodal');},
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
      let data = url.endsWith('/capabilities') ? caps : {id: 'resource'};
      if(url.includes('/resources?'))data={count:cards.length,items:structuredClone(cards)};
      if(url.endsWith('/settings')){
        if(request.method==='POST'){
          if(failModelSave)return {ok:false,status:failModelSave==='conflict'?409:503,json:async()=>({message:'save unavailable'})};
          const payload=JSON.parse(request.body);assert.equal(payload.version,settings.version);
          assert.equal(Object.keys(payload.models).length,1);
          for(const [name,value]of Object.entries(payload.models))settings.models[name]={...settings.models[name],...value};
          settings.version++;
        }
        data=JSON.parse(JSON.stringify(settings));
      }
      if (url.endsWith('/ingest')) data={parse_state:'succeeded'};
      if (armed && url.endsWith(stage)) {
        armed = false;
        data = await new Promise(resolve => { release = () => resolve(data); });
      }
      return {ok: true, status: 200, json: async () => data};
    },
    XMLHttpRequest: class {
      constructor() {
        uploads++;
        if(stage!=='upload-session'&&stage!=='/ingest')throw new Error('Cancelled upload started');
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
  vm.runInContext(source, context);
  await flush();
  if(stage==='capabilities-401'){
    assert.equal(context.sessionExpired,false,'optional probe must not expire the memory session');
    assert.equal(elements.find(x=>x.textContent==='＋ 添加文件').disabled,true,'disable uploads when no pipeline is available');
    context.window.portalMediaUploads.register('image',{available:true});
    assert.equal(elements.find(x=>x.textContent==='＋ 添加文件').disabled,false,'unavailable video must not hide image uploads');
    return;
  }
  if(stage==='settings-401'){
    await byId['tab-settings'].events.click();await flush();
    assert.equal(context.sessionExpired,true,'other video 401 responses still expire the session');
    return;
  }
  assert.equal(elements.find(x => x.id === 'multimodal-memories').children[0].id, 'videos', 'video view must mount inside the unified memory warehouse');
  if (!['cards-poll','category-reset'].includes(stage)) {
    assert.equal(elements.find(x => x.id === 'multimodal-memories').hidden, true, 'all-memories view must not display video cards');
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
    cards[0].parse_state='succeeded';await reload();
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
    assert.equal(elements.find(x=>x.id==='multimodal-memories').hidden,false,'empty video tab must stay visible with empty-state hint');
    windowListeners['portal-memory-view']?.({detail:{view:'memories',mode:'text',filters:{lifecycle:'active'}}});await flush();
    assert.equal(elements.find(x=>x.id==='multimodal-memories').hidden,true,'switching back to all memories must hide video cards');return;
  }
  if(stage==='background'){
    const add = elements.find(x=>x.textContent==='＋ 添加文件');
    const submit = elements.find(x=>x.textContent==='上传并处理');
    const dialog = submit.parentElement.parentElement;
    const file = elements.find(x=>x.type==='file');
    const pending = new Element('div');
    const requests = [];
    const upload = (file,id) => new Promise((resolve,reject)=>requests.push({file,id,resolve,reject}));
    for (const kind of ['image','audio']) {
      context.window.portalMediaUploads.register(kind,{available:true,upload,pending});
    }
    const send = name => {
      add.onclick();
      file.files = [{name,size:4}];
      file.onchange();
      const result = submit.onclick();
      assert.equal(dialog.open,false,'close before receiving an add result');
      assert.equal(add.disabled,false);
      return result;
    };
    const first = send('one.png'), second = send('two.jpg'), third = send('voice.wav');
    await flush();
    assert.equal(pending.children.length,3);
    assert.deepEqual(requests.map(r=>r.file.name),['one.png','voice.wav']);
    assert.equal(pending.children[0].children[0].src,'blob:one.png');
    const failure = Object.assign(new Error('rate limited'),{retryable:true});
    requests[1].reject(failure);
    await third;
    const failed = pending.children[2];
    assert.equal(failed['aria-busy'],'false');
    const retry = failed.children[1].children[2].children[0];
    assert.equal(retry.textContent,'重试');
    const retried = retry.onclick();
    await flush();
    assert.equal(requests[2].id,requests[1].id,'retry must preserve the upload identity');
    requests[2].resolve({items:[{id:'audio'}]});
    await retried;
    assert.equal(pending.children.length,2);
    add.onclick();
    file.files = [{name:'draft.png',size:4}];
    file.onchange();
    requests[0].resolve({items:[{id:'image'}]});
    await first;
    await flush();
    assert.equal(dialog.open,true,'late results must not close the next dialog');
    assert.equal(submit.disabled,false);
    assert.deepEqual(revoked,['blob:one.png']);
    assert.equal(requests[3].file.name,'two.jpg');
    assert.notEqual(requests[3].id,requests[0].id);
    requests[3].resolve({items:[]});
    await second;
    assert.equal(pending.children.length,1,'empty results must be explained');
    const warning = pending.children[0].children[1];
    assert.match(warning.children[1].textContent,/未提取/);
    warning.children[2].children[0].onclick();
    assert.equal(pending.children.length,0);
    const running = send('expire.png'), waiting = send('queued.jpg');
    await flush();
    context.sessionExpired = true;
    windowListeners['portal-session-expired']();
    requests[4].resolve({items:[{id:'late'}]});
    await Promise.all([running,waiting]);
    assert.equal(requests.length,5,'expired sessions must not start queued requests');
    assert.equal(pending.children.length,0);
    assert.deepEqual(revoked,['blob:one.png','blob:two.jpg','blob:expire.png','blob:queued.jpg']);
    return;
  }
  if(stage==='media-routing'){
    const pending = new Element('div');
    const uploadButton=elements.find(x=>x.textContent==='＋ 添加文件');
    const submit=elements.find(x=>x.textContent==='上传并处理');
    const file=elements.find(x=>x.type==='file');
    assert.ok(file.accept.includes('.mp4')&&file.accept.includes('.png')&&file.accept.includes('.m4a'));
    assert.ok(elements.some(x=>String(x.textContent||'').includes('支持格式：视频')));
    for(const [name,kind] of [['photo.PNG','image'],['voice.m4a','audio']]){
      let received;
      context.window.portalMediaUploads.register(kind,{available:true,pending,upload:async f=>{received=f;return {items:[{id:kind}]};}});
      uploadButton.onclick();file.files=[{name,size:4}];file.onchange();assert.equal(submit.disabled,false);
      await submit.onclick();assert.equal(received.name,name);assert.equal(uploads,0,'image/audio must not enter the video upload endpoint');
    }
    let attempts=0;
    context.window.portalMediaUploads.register('audio',{available:true,pending,upload:async()=>{attempts++;throw new Error('connection lost');}});
    uploadButton.onclick();file.files=[{name:'voice.wav',size:4}];file.onchange();await submit.onclick();
    assert.equal(attempts,1);assert.equal(submit.disabled,true,'unknown outcomes must require reconciliation before retry');
    assert.ok(elements.some(x=>String(x.textContent||'').includes('避免重复添加')));
    const actions = pending.children[0].children[1].children[2];
    assert.deepEqual(actions.children.map(x=>x.textContent),['移除提示']);
    uploadButton.onclick();file.files=[{name:'sheet.xlsx',size:4}];file.onchange();assert.equal(submit.disabled,true,'documents are not routed as image uploads');
    context.window.portalMediaUploads.register('audio',{available:false});
    file.files=[{name:'voice.wav',size:4}];file.onchange();assert.equal(submit.disabled,true,'disabled pipeline cannot accept uploads');
    return;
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
    windowListeners['portal-memory-view']?.({detail:{view:'multimodal',mode:'text',filters:{}}});
    await flush();
    last=calls.filter(([url])=>url.includes('/resources?')).at(-1)[0];
    assert.match(last,/offset=0/);assert.doesNotMatch(last,/category=/);
    assert.equal(all['aria-pressed'],'true');assert.equal(knowledge['aria-pressed'],'false');
    return;
  }
  if(stage.startsWith('models')){
    byId['tab-settings'].events.click();await flush();
    const toggle=elements.find(x=>x['aria-label']==='启用视频理解');
    const save = elements.find(x => x['aria-label'] === '保存视频理解');
    const model = elements.find(x => x.id === 'media-vision-model');
    const key = elements.find(x => x.id === 'media-vision-api_key');
    const cards = elements.filter(x => x.className === 'settings-group');
    assert.equal(cards.length, 4);
    assert.ok(cards.every(x => x.children[1].className === 'settings-fields'));
    const before=calls.filter(([,method])=>method==='POST').length;
    assert.equal(save.disabled,true);
    if(stage==='models-cold'){
      assert.equal(toggle.disabled,true);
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
    byId['tab-settings'].events.click();await flush();
    assert.equal(model.value,'new-vision','refreshing the settings page preserves unsaved edits');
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
    assert.equal(model.value,'new-vision');
    const image=elements.find(x=>x.id==='media-image-model');
    image.value='new-image';image.oninput();
    await elements.find(x=>x['aria-label']==='保存图片理解').onclick();
    assert.equal(settings.models.image.model,'new-image');
    assert.equal(settings.models.vision.model,'new-vision');
    assert.equal(settings.models.embedding.dimension,1024);
    assert.equal(settings.models.asr.model,'asr');return;
  }

  const file = elements.find(x => x.type === 'file');
  file.files = [{name: 'cat.mp4', size: 4}]; file.onchange();
  const submit = elements.find(x => x.textContent === '上传并处理');
  if(stage==='upload-session'){
    await submit.onclick();assert.equal(uploads,1);return;
  }
  if (stage==='/ingest') {
    caps.parse_enabled = true;
    elements.find(x=>x.textContent==='＋ 添加文件').onclick();
    file.files=[{name:'slow.mp4',size:4}]; file.onchange();
  }
  armed = true;
  const operation = submit.onclick();
  await flush();
  assert.ok(release, 'test must stop inside the intended preparation request');
  if (stage==='/ingest') {
    assert.equal(submit.parentElement.parentElement.open,false);
    const lane = elements.find(x=>x.className==='media-pending');
    const info = lane.children[0].children[1];
    assert.match(info.children[1].textContent,/解析视频/);
    assert.equal(info.children[2].children.length,0,'parsing must not present a fake cancel');
    release(); await operation;
    assert.equal(lane.children.length,0);
    assert.equal(uploads,1);
    return;
  }
  const cancel = elements.find(x => x.textContent === '取消上传');
  assert.ok(cancel, 'preparing transfers must remain cancellable on their card');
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
  await cancelWhilePreparing('media-routing');
  await cancelWhilePreparing('background');
  await cancelWhilePreparing('/ingest');
  await cancelWhilePreparing('models-cold');
  await cancelWhilePreparing('models-configured');
  await cancelWhilePreparing('models-empty');
  await cancelWhilePreparing('/capabilities');
  await cancelWhilePreparing('/resources');
})().catch(error => { console.error(error); process.exitCode = 1; });
