const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const source = fs.readFileSync(process.argv[2], 'utf8');
const flush = async () => { for (let n = 0; n < 40; n++) await Promise.resolve(); };

async function cancelWhilePreparing(stage) {
  const elements = [], calls = [], pictureLoads = [];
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
  for (const id of ['refresh', 'reload-settings', 'settings-list', 'tab-settings', 'tab-videos', 'browse-results', 'topic-video']) byId[id] = new Element('div');
  const main = new Element('main'), nav = new Element('nav'), body = new Element('body');
  const caps = {available: true, upload_enabled: true, parse_enabled: false, max_bytes: 1000};
  let failModelSave=false;
  const settings={version:0,video_hot_update:true,video_requires_restart:false,embedding_requires_restart:false,models:{
    vision:{provider:'openai',base_url:'https://vision.test/v1',model:'vision',no_auth:true,enabled:true},
    asr:{provider:'openai_transcription',base_url:'https://asr.test/v1',model:'asr',no_auth:true,enabled:true},
    embedding:{provider:'bge_m3',local_path:'/models-local/bge-m3',dimension:1024,base_url:'',model:'bge-m3',no_auth:true},
  }};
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
    window:{addEventListener(name,fn){windowListeners[name]=fn;}}, memoryViewContext:()=>({view:['cards-poll','category-reset'].includes(stage)?'video':'memories',mode:'text',filters:{lifecycle:'active'}}), URLSearchParams,
    $: id => byId[id], language: 'zh', browserReady: Promise.resolve(), sessionExpired: false,
    portalSession:'test-tab-session',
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
  vm.runInContext(source, context);
  await flush();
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
  if(stage.startsWith('models')){
    byId['tab-settings'].events.click();await flush();
    const toggle=elements.find(x=>x['aria-label']==='启用视频理解');
    const save = elements.find(x => x['aria-label'] === '保存视频理解');
    const model = elements.find(x => x.id === 'media-vision-model');
    const key = elements.find(x => x.id === 'media-vision-api_key');
    const cards = elements.filter(x => x.className === 'settings-group');
    assert.equal(cards.length, 3);
    assert.ok(cards.every(x => x.children[1].className === 'settings-fields'));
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
  await cancelWhilePreparing('/capabilities');
  await cancelWhilePreparing('/resources');
})().catch(error => { console.error(error); process.exitCode = 1; });
