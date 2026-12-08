const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const flush = async () => { for (let i=0; i<20; i++) await Promise.resolve(); };
const revoked = [], fetched = [];
let created = 0;
const response = () => ({ok: true, headers: {get: () => '10'},
  blob: async () => new Blob(['0123456789'], {type: 'image/jpeg'})});
class Element {
  constructor() { this.events={}; this.style={}; this.children=[]; this.hidden=false; }
  setAttribute() {}
  append(...items) { items.forEach(item=>item.parentElement=this);this.children.push(...items); }
  remove(){if(this.parentElement)this.parentElement.children=this.parentElement.children.filter(item=>item!==this);}
  addEventListener(type, fn) { this.events[type]=fn; }
  removeEventListener(type) { delete this.events[type]; }
  getBoundingClientRect() { return {left:10,top:10,bottom:178,width:300,height:168}; }
}
const context = vm.createContext({
  fetch: async function(url, options) {
    assert.equal(options.headers?.['X-Memory-Portal-Session'], 'tab-token');
    assert.ok(!(this?.entries instanceof Map), 'native fetch must not be invoked with the cache as receiver');
    fetched.push(url); return response();
  },
  URL: {createObjectURL: () => `blob:${++created}`, revokeObjectURL: url => revoked.push(url)},
  Image: class {constructor(){this.naturalWidth=1600;this.naturalHeight=450;} async decode(){}},
  AbortController, DOMException, Map, Number, Math,
  portalSession:'tab-token', addEventListener(){}, innerHeight:1000,
  document:{createElement:()=>new Element()},
});
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'),context);
const {frameAt,valid,SpriteCache,Scrubber}=context.PortalVideoPreview;
const manifest = id => ({frame_count:50,columns:10,rows:5,width:160,height:90,
  times:Array.from({length:50},(_,i)=>i*2),
  url:`/v1/portal-videos/resources/${String(id).padStart(32,'0')}/media/sprite/${'a'.repeat(20)}`});

(async()=>{
  context.setTimeout=fn=>queueMicrotask(fn);
  let attempts=0;
  const retryCache=new SpriteCache(async()=>++attempts<3
    ? {ok:false,status:429,headers:{get:()=>null}}:response());
  await retryCache.get(manifest(91),new AbortController().signal);
  assert.equal(attempts,3,'limited retry must recover a throttled picture');
  let bodies=0,peak=0;const releases=[];
  const slowCache=new SpriteCache(async()=>({ok:true,headers:{get:()=>null},blob:()=>{
    bodies++;peak=Math.max(peak,bodies);return new Promise(resolve=>releases.push(()=>{bodies--;resolve(new Blob(['jpeg'],{type:'image/jpeg'}));}));
  }}));
  const pendingPictures=Array.from({length:7},(_,n)=>slowCache.get(manifest(n+92),new AbortController().signal));
  await flush();assert.equal(bodies,3);
  while(releases.length||bodies){const batch=releases.splice(0);batch.forEach(release=>release());await flush();}
  await Promise.all(pendingPictures);assert.ok(peak<=3,'image concurrency includes body transfer');
  const meta=manifest(1);
  assert.ok(valid(meta));
  assert.equal(frameAt(meta,-10,100).index,0);
  assert.equal(frameAt(meta,10,100).index,49,'right edge must not select a padding cell');
  assert.equal(frameAt({...meta,times:[0,10,80],columns:3,rows:1,frame_count:3},.6,100).time,80,
    'scrubbing must use actual sample timestamps when some frames are missing');
  assert.equal(frameAt({...meta,times:[0],columns:1,rows:1,frame_count:1},1,.1).time,0);
  assert.ok(!valid({...meta,frame_count:51}));
  assert.ok(!valid({...meta,times:[0,0]}));
  const cache=new SpriteCache((...args)=>context.fetch(...args),2,25);
  const first=await cache.get(meta,new AbortController().signal);
  assert.equal(await cache.get(meta,new AbortController().signal),first,'repeat hover should reuse cache');
  await cache.get(manifest(2),new AbortController().signal);
  await cache.get(manifest(3),new AbortController().signal);
  assert.equal(cache.entries.size,2);assert.equal(cache.bytes,20);
  assert.ok(revoked.includes(first),'old entries must release browser object URLs');
  cache.clear();assert.equal(cache.bytes,0);
  let release;
  const pendingCache=new SpriteCache(()=>new Promise(resolve=>{release=()=>resolve(response());}));
  const controller=new AbortController(), pending=pendingCache.get(meta,controller.signal);
  controller.abort();await flush();release();
  await assert.rejects(pending,error=>error.name==='AbortError');
  assert.equal(pendingCache.entries.size,0,'cancelled previews must not re-enter cache');
  const cover=new Element(),button=new Element(),scrubber=new Scrubber();
  const before=fetched.length;
  scrubber.attach(button,cover,{id:'card',name:'video',duration:100,sprite:meta});
  assert.equal(fetched.length,before,'mounting cards must not download sprite sheets');
  cover.events.pointerenter({clientX:310,pointerType:'mouse'});await flush();
  assert.equal(scrubber.position('card'),98);
  assert.equal(cover.children[0].style.backgroundPosition,'100% 100%');
  button.events.focus();await flush();
  assert.equal(scrubber.position('card'),98,'mouse click focus must preserve the hovered time');
  cover.events.pointerleave();assert.ok(cover.children[0].hidden,'leaving restores the original cover');
  assert.equal(scrubber.position('card'),0,'normal opening must start at the beginning');
  scrubber.clear();
  assert.equal(cover.children.length,0,'refresh cleanup must remove old preview layers');
})().catch(error=>{console.error(error);process.exitCode=1;});
