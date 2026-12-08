/* Local sprite scrubber. Images are fetched only for an active, visible card. */
(() => {
  const sessionHeaders = () => typeof portalSession !== 'undefined' && portalSession
    ? {'X-Memory-Portal-Session': portalSession} : {};
  let activeImages=0;
  const imageQueue=[];
  function pumpImages(){while(activeImages<3&&imageQueue.length){activeImages++;imageQueue.shift()();}}
  async function fetchImage(path, options={}, fetcher=(...args)=>globalThis.fetch(...args)) {
    await new Promise(resolve=>{imageQueue.push(resolve);pumpImages();});
    try{
      for(let attempt=0;;attempt++){
        const response=await fetcher(path,options);
        if(![429,503].includes(response.status)||attempt===3){
          if(!response.ok){await response.body?.cancel();return response;}
          if(Number(response.headers.get('Content-Length'))>2*1024*1024){await response.body?.cancel();throw new Error('Picture too large');}
          const blob=await response.blob();
          if(blob.size>2*1024*1024)throw new Error('Picture too large');
          return {ok:response.ok,status:response.status,headers:response.headers,blob:async()=>blob};
        }
        const retry=Number(response.headers.get('Retry-After'));
        await response.body?.cancel();
        await new Promise(resolve=>setTimeout(resolve,Math.min(5000,Math.max(300*(attempt+1),Number.isFinite(retry)?retry*1000:0))));
        if(typeof sessionExpired!=='undefined'&&sessionExpired)throw new Error('Session expired');
      }
    }finally{activeImages--;pumpImages();}
  }
  async function loadImage(image, path) {
    if (typeof browserReady !== 'undefined') await browserReady;
    try {
      const response=await fetchImage(path,{credentials:'same-origin',headers:sessionHeaders()});
      if(!response.ok)throw new Error(`Picture HTTP ${response.status}`);
      const blob=await response.blob();
      if(!blob.size||blob.type!=='image/jpeg')throw new Error('Invalid picture');
      if(typeof sessionExpired!=='undefined'&&sessionExpired)return;
      const url=URL.createObjectURL(blob);
      const release=()=>URL.revokeObjectURL(url);
      image.addEventListener('load',release,{once:true});
      image.addEventListener('error',release,{once:true});
      image.src=url;
    }catch{image.onerror?.();}
  }
  const clamp = value => Math.min(1, Math.max(0, Number.isFinite(value) ? value : 0));
  const clock = value => `${Math.floor(value / 60)}:${String(Math.floor(value % 60)).padStart(2, '0')}`;
  function valid(meta) {
    return meta && Number.isInteger(meta.frame_count) && meta.frame_count > 0 && meta.frame_count <= 50
      && Number.isInteger(meta.columns) && meta.columns > 0 && meta.columns <= 10
      && Number.isInteger(meta.rows) && meta.rows === Math.ceil(meta.frame_count / meta.columns)
      && meta.width === 160 && meta.height === 90 && Array.isArray(meta.times)
      && meta.times.length === meta.frame_count
      && meta.times.every((time, i) => Number.isFinite(time) && time >= 0 && (!i || time > meta.times[i-1]))
      && /^\/v1\/portal-videos\/resources\/[a-f0-9]{32}\/media\/sprite\/[a-f0-9]{20}$/.test(meta.url);
  }
  function frameAt(meta, ratio, duration) {
    const target = clamp(ratio) * (Number.isFinite(duration) ? Math.max(0, duration) : 0);
    let index = 0;
    for (let i = 1; i < meta.times.length; i++) {
      if (Math.abs(meta.times[i] - target) < Math.abs(meta.times[index] - target)) index = i;
    }
    return {index, time: meta.times[index], column: index % meta.columns,
      row: Math.floor(index / meta.columns)};
  }
  class SpriteCache {
    constructor(fetcher = (...args) => globalThis.fetch(...args), maxEntries = 6, maxBytes = 8 * 1024 * 1024) {
      this.fetcher = fetcher; this.entries = new Map(); this.maxEntries = maxEntries;
      this.maxBytes = maxBytes; this.bytes = 0;
    }
    async get(meta, signal) {
      if (!valid(meta)) throw new Error('Invalid video preview');
      if (this.entries.has(meta.url)) {
        const entry = this.entries.get(meta.url); this.entries.delete(meta.url);
        this.entries.set(meta.url, entry); return entry.url;
      }
      const response = await fetchImage(meta.url, {credentials: 'same-origin', headers: sessionHeaders(), cache: 'no-store', signal}, this.fetcher);
      if (!response.ok) throw new Error(`Preview HTTP ${response.status}`);
      const blob = await response.blob();
      if (!blob.size || blob.type !== 'image/jpeg') throw new Error('Invalid preview image');
      if (signal.aborted) throw new DOMException('Cancelled', 'AbortError');
      const url = URL.createObjectURL(blob);
      try {
        const image = new Image(); image.src = url; await image.decode();
        if (signal.aborted) throw new DOMException('Cancelled', 'AbortError');
        if (image.naturalWidth !== meta.width * meta.columns || image.naturalHeight !== meta.height * meta.rows) {
          throw new Error('Preview dimensions mismatch');
        }
      } catch (error) { URL.revokeObjectURL(url); throw error; }
      this.entries.set(meta.url, {url, bytes: blob.size}); this.bytes += blob.size;
      while (this.entries.size > this.maxEntries || this.bytes > this.maxBytes) {
        const key = this.entries.keys().next().value, entry = this.entries.get(key);
        URL.revokeObjectURL(entry.url); this.entries.delete(key); this.bytes -= entry.bytes;
      }
      return url;
    }
    clear() {
      for (const entry of this.entries.values()) URL.revokeObjectURL(entry.url);
      this.entries.clear(); this.bytes = 0;
    }
  }
  class Scrubber {
    constructor(allowed = () => true) {
      this.allowed = allowed; this.cache = new SpriteCache(); this.active = null;
      this.cleanups = [];
      this.observer = typeof IntersectionObserver === 'function' ? new IntersectionObserver(entries => {
        for (const entry of entries) if (!entry.isIntersecting && this.active?.cover === entry.target) this.leave();
      }) : null;
      addEventListener('pagehide', () => this.clear());
      addEventListener('portal-session-expired', () => this.clear());
    }
    isActive() { return Boolean(this.active); }
    position(id) { return this.active?.id === id && this.active.ready ? this.active.time : 0; }
    leave() {
      if (!this.active) return;
      this.active.controller.abort(); this.active.layer.hidden = true;
      this.active.layer.style.backgroundImage = ''; this.active = null;
    }
    detach() {
      this.leave(); for (const cleanup of this.cleanups) cleanup(); this.cleanups = [];
      this.observer?.disconnect();
    }
    clear() { this.detach(); this.cache.clear(); }
    attach(button, cover, item) {
      if (!valid(item.sprite)) return;
      const meta = item.sprite;
      let failed = false;
      const layer = document.createElement('div'); layer.className = 'video-scrub'; layer.hidden = true;
      layer.setAttribute('aria-hidden', 'true');
      const time = document.createElement('span'); time.className = 'video-scrub-time';
      const progress = document.createElement('span'); progress.className = 'video-scrub-progress';
      layer.append(time, progress); cover.append(layer);
      const hint = document.createElement('span'); hint.className = 'video-scrub-hint';
      hint.textContent = '移动鼠标预览'; cover.append(hint);
      button.setAttribute('aria-label', `${item.name}，可左右移动预览，点击打开；键盘左右键切换预览位置`);
      const draw = () => {
        const active = this.active;
        if (!active || active.cover !== cover || !active.ready) return;
        const frame = frameAt(meta, active.ratio, item.duration); active.time = frame.time;
        layer.style.backgroundSize = `${meta.columns * 100}% ${meta.rows * 100}%`;
        layer.style.backgroundPosition = `${meta.columns > 1 ? frame.column / (meta.columns - 1) * 100 : 0}% ${meta.rows > 1 ? frame.row / (meta.rows - 1) * 100 : 0}%`;
        time.textContent = `${clock(frame.time)} / ${clock(item.duration)}`;
        progress.style.width = `${clamp(frame.time / item.duration) * 100}%`; layer.hidden = false;
      };
      const visible = () => {
        const box = cover.getBoundingClientRect();
        return box.width > 0 && box.height > 0 && box.bottom > 0 && box.top < innerHeight;
      };
      const enter = async ratio => {
        if (!this.allowed()) { this.clear(); return; }
        if (failed || !visible()) return;
        if (this.active?.cover === cover) { this.active.ratio = clamp(ratio); draw(); return; }
        this.leave();
        const active = {id: item.id, cover, layer, ratio: clamp(ratio), time: 0, ready: false, controller: new AbortController()};
        this.active = active;
        try {
          const url = await this.cache.get(meta, active.controller.signal);
          if (this.active !== active || active.controller.signal.aborted) return;
          layer.style.backgroundImage = `url("${url}")`; active.ready = true; draw();
        } catch (error) {
          if (this.active === active) {
            if (error.name !== 'AbortError') { failed = true; hint.textContent = '预览暂不可用'; }
            this.leave();
          }
        }
      };
      const move = event => {
        if (event.pointerType === 'touch') return;
        const box = cover.getBoundingClientRect();
        void enter((event.clientX - box.left) / Math.max(1, box.width));
      };
      const leave = () => { if (this.active?.cover === cover) this.leave(); };
      const focus = () => {
        if (typeof matchMedia === 'function' && matchMedia('(hover: none)').matches) return;
        if (this.active?.cover !== cover) void enter(0);
      };
      const keydown = event => {
        if (!['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
        event.preventDefault();
        void enter((this.active?.cover === cover ? this.active.ratio : 0) + (event.key === 'ArrowRight' ? 1 : -1) / Math.max(1, meta.frame_count - 1));
      };
      cover.addEventListener('pointerenter', move); cover.addEventListener('pointermove', move);
      cover.addEventListener('pointerleave', leave); button.addEventListener('focus', focus);
      button.addEventListener('blur', leave); button.addEventListener('keydown', keydown);
      this.observer?.observe(cover);
      this.cleanups.push(() => {
        cover.removeEventListener('pointerenter', move); cover.removeEventListener('pointermove', move);
        cover.removeEventListener('pointerleave', leave); button.removeEventListener('focus', focus);
        button.removeEventListener('blur', leave); button.removeEventListener('keydown', keydown);
        layer.remove(); hint.remove();
      });
    }
  }
  globalThis.PortalVideoPreview = {frameAt, valid, SpriteCache, Scrubber, loadImage, sessionHeaders};
})();
