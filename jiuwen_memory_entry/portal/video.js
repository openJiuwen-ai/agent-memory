/* HTTP Portal video resources. Native video parsing remains on the memory service. */
(() => {
  const base = '/v1/portal-videos';
  const el = (tag, text, className) => {
    const value = document.createElement(tag);
    if (text !== undefined) value.textContent = text;
    if (className) value.className = className;
    return value;
  };
  const ui = (zh, en) => language === 'en' ? en : zh;
  const categories = {knowledge:'知识与教程',life:'生活与见闻',entertainment:'影视与娱乐',other:'其他'};
  let categoryFilter = '';
  let capabilities = null, offset = 0, count = 0, poll = null, selectedFile = null, xhr = null;
  let modelVersion = 0, uploadGeneration = 0, viewMode = 'hidden', resourceFilters = {}, filterKey = '', loadSequence = 0, contextSequence = 0;
  const previews = new PortalVideoPreview.Scrubber(() => !sessionExpired);
  const section = el('section'); section.id = 'videos'; section.hidden = true;
  const heading = el('div', undefined, 'video-heading');
  heading.append(el('h2', '视频记忆'));
  const resourceCount = el('span', '', 'video-resource-count'); heading.append(resourceCount);
  const actions = el('div', undefined, 'row');
  const add = el('button', '＋ 添加视频', 'primary');
  const refresh = el('button', '刷新'); actions.append(refresh, add); heading.append(actions);
  const hint = el('p', '', 'video-hint');
  const error = el('p', '', 'video-error'); error.setAttribute('role', 'status');
  const grid = el('div', undefined, 'video-grid');
  const pager = el('div', undefined, 'video-pager');
  const categoryTabs = el('div',undefined,'status-tabs video-category-tabs');
  categoryTabs.setAttribute('role','group'); categoryTabs.setAttribute('aria-label','视频分类');
  const categoryButtons = Object.entries({'':'全部',...categories}).map(([code,label])=>{
    const button=el('button',label); button.type='button'; button.setAttribute('aria-pressed',String(code===categoryFilter));
    button.onclick=()=>{categoryFilter=code;offset=0;previews.clear();
      categoryButtons.forEach(([key,tab])=>tab.setAttribute('aria-pressed',String(key===code)));void load();};
    categoryTabs.append(button);return [code,button];
  });
  const prev = el('button', '上一页'), next = el('button', '下一页'), pageLabel = el('span');
  pager.append(prev, pageLabel, next); section.append(heading, categoryTabs, hint, error, grid, pager);
  const allVideos = el('div'); allVideos.id = 'all-video-resources'; allVideos.hidden = true;
  allVideos.append(section);
  $('browse-results').insertAdjacentElement('afterend', allVideos);
  const fileInput = el('input'); fileInput.type = 'file'; fileInput.accept = '.mp4,.webm';
  fileInput.hidden = true; document.body.append(fileInput);
  const textAdd = el('button', '＋ 添加视频');
  textAdd.hidden = true;
  $('refresh').insertAdjacentElement('afterend', textAdd);

  async function call(path, method = 'GET', body) {
    await browserReady;
    if (sessionExpired) throw new Error(ui('访问会话已失效，请重新打开 Portal。', 'Portal session expired.'));
    const headers = {'X-Memory-Portal-Browser': '1'};
    if(typeof portalSession!=='undefined'&&portalSession)headers['X-Memory-Portal-Session']=portalSession;
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    const response = await fetch(base + path, {method, headers,
      credentials: 'same-origin', ...(body !== undefined ? {body: JSON.stringify(body)} : {})});
    // Capability discovery is optional; its authentication failure must not
    // invalidate an otherwise working memory-management session.
    if (response.status === 401 && !(method === 'GET' && path === '/capabilities')) {
      expireSession(); previews.clear();
    }
    const data = await response.json();
    if (!response.ok) {const error=new Error(data.message || `HTTP ${response.status}`);error.status=response.status;throw error;}
    return data;
  }
  let capabilitiesPromise=null;
  async function getCapabilities(){
    if(capabilities)return capabilities;
    if(!capabilitiesPromise)capabilitiesPromise=call('/capabilities').then(value=>capabilities=value).finally(()=>{capabilitiesPromise=null;});
    return capabilitiesPromise;
  }
  const statusName = value => ({uploading:'上传未完成', failed:'处理失败', pending:'等待解析',
    running:'正在解析', succeeded:'解析完成', cancelled:'已取消', not_submitted:'尚未解析'})[value] || value;
  const seconds = value => `${Math.floor((value || 0)/60)}:${String(Math.floor((value || 0)%60)).padStart(2,'0')}`;
  function syncMemoryContext(context) {
    const filters = context.filters || {};
    const eligible = context.view === 'video' && context.mode === 'text';
    if (!eligible || capabilities?.available === false) {
      viewMode = 'hidden'; ++loadSequence; ++contextSequence; section.hidden = true; allVideos.hidden = true;
      clearTimeout(poll); previews.clear();
      for (const record of renderedCards.values()) record.active = false;
      renderedCards.clear(); tagObservers.forEach(observer=>observer.disconnect());tagObservers=[];grid.replaceChildren();return;
    }
    const nextFilters = {};
    if (filters.text) nextFilters.text = filters.text;
    const nextKey = JSON.stringify(nextFilters);
    if (viewMode !== 'video' || nextKey !== filterKey) { offset = 0; previews.clear(); }
    viewMode = 'video'; resourceFilters = nextFilters; filterKey = nextKey;
    allVideos.append(section); section.classList.add('video-embedded'); section.hidden = false;
    allVideos.hidden = false;
    const sequence = ++contextSequence;
    Promise.resolve().then(() => { if (sequence === contextSequence && viewMode === 'video') void load(); });
  }
  function resetCategoryFilter(){
    categoryFilter='';offset=0;previews.clear();
    categoryButtons.forEach(([key,tab])=>tab.setAttribute('aria-pressed',String(key==='')));
  }
  window.addEventListener('portal-memory-reset',resetCategoryFilter);
  window.addEventListener('portal-memory-view', event => syncMemoryContext(event.detail));
  refresh.onclick = () => void load();
  const resourcePageSize = () => 6;
  prev.onclick = () => { offset = Math.max(0,offset-resourcePageSize()); void load(); };
  next.onclick = () => { offset += resourcePageSize(); void load(); };
  const detail = el('dialog', undefined, 'video-dialog');
  const detailHeader = el('div', undefined, 'dialog-header video-dialog-header');
  const detailTitle = el('h2'); detailTitle.id = 'video-detail-title';
  detail.setAttribute('aria-labelledby', detailTitle.id);
  const detailBody = el('div', undefined, 'dialog-body');
  const close = el('button', '关闭'); close.onclick = () => detail.close();
  detailHeader.append(detailTitle, close);
  detail.append(detailHeader, detailBody); document.body.append(detail);
  let detailSequence = 0, detailPoll = null;
  detail.addEventListener('close', () => { ++detailSequence; clearTimeout(detailPoll); });
  const tagDrafts = new Map();
  function tagEditor(item, onSave) {
    const box = el('div', undefined, 'video-tag-editor');
    const label = el('strong', '视频标签');
    const chips = el('div', undefined, 'video-tags');
    const input = el('input'); input.placeholder = '添加标签，逗号分隔多个';
    input.setAttribute('aria-label', '新增视频标签');
    const addTag = el('button', '添加'), clear = el('button', '全部删除');
    const save = el('button', '保存标签', 'primary');
    const discard = el('button', '放弃修改');
    const message = el('p', '', 'video-hint'); message.setAttribute('role', 'status');
    const controls = el('div', undefined, 'video-tag-controls');
    controls.append(input, addTag, clear, save, discard);
    box.append(label, chips, controls, message);
    let draft = tagDrafts.get(item.id);
    if (!draft) { draft = {tags:[...(item.tags || [])], original:JSON.stringify(item.tags || [])}; }
    let busy = false;
    const editable = item.tags_editable === true;
    if (!editable) message.textContent = '解析完成后可编辑标签；上传时可填写初始标签。';
    input.value = draft.pendingText || '';
    function remember() {
      if (JSON.stringify(draft.tags) === draft.original && !draft.pendingText?.trim()) tagDrafts.delete(item.id);
      else tagDrafts.set(item.id, draft);
    }
    function changed() { remember(); render(); }
    function render() {
      chips.replaceChildren();
      draft.tags.forEach((tag, index) => {
        const chip = el('span', undefined, 'video-tag-chip');
        const edit = el('button', tag); edit.type = 'button'; edit.title = '点击修改标签';
        edit.setAttribute('aria-label', '修改标签：' + tag);
        edit.onclick = () => {
          const field = el('input'); field.value = draft.tags[index]; field.maxLength = 80;
          field.setAttribute('aria-label', '修改标签：' + tag);
          let committed = false;
          const commit = (refresh = false) => {
            if (committed) return; committed = true;
            const value = field.value.trim();
            if (!value || /[,，]/.test(value)) { message.textContent = '标签不能为空，修改单个标签时不能包含逗号。'; render(); return; }
            draft.tags[index] = value; remember();
            if (refresh) render();
            else {
              edit.textContent = value; edit.setAttribute('aria-label', '修改标签：' + value);
              remove.setAttribute('aria-label', '删除标签：' + value);
              // Keep the field's geometry during blur: moving a neighboring ×
              // between pointerdown and click would swallow that click.
              field.value = value;
              save.disabled = busy || JSON.stringify(draft.tags) === draft.original;
              discard.disabled = busy || !tagDrafts.has(item.id);
            }
          };
          field.onfocus = () => { committed = false; };
          field.onblur = () => commit();
          field.onkeydown = event => {
            if (event.key === 'Enter') { event.preventDefault(); commit(true); }
            if (event.key === 'Escape') { committed = true; render(); }
          };
          edit.replaceWith(field); field.focus(); field.select();
        };
        const remove = el('button', '×'); remove.type = 'button';
        remove.setAttribute('aria-label', '删除标签：' + tag);
        remove.onclick = () => { draft.tags.splice(index,1); changed(); };
        edit.disabled = remove.disabled = busy || !editable; chip.append(edit, remove); chips.append(chip);
      });
      if (!draft.tags.length) chips.append(el('span','暂无标签','video-hint'));
      save.disabled = busy || !editable || (JSON.stringify(draft.tags) === draft.original && !input.value.trim());
      clear.disabled = busy || !editable || !draft.tags.length; addTag.disabled = input.disabled = busy || !editable;
      discard.disabled = busy || !tagDrafts.has(item.id);
    }
    function addValues() {
      const values = input.value.split(/[,，]/).map(value => value.trim()).filter(Boolean);
      const merged = [...new Set([...draft.tags, ...values])];
      if (merged.length > 20 || merged.some(value => value.length > 80)) {
        message.textContent = '最多 20 个标签，每个最多 80 字。'; return false;
      }
      draft.tags = merged; draft.pendingText = ''; input.value = ''; changed(); return true;
    }
    input.oninput = () => { draft.pendingText = input.value; remember(); discard.disabled = busy || !tagDrafts.has(item.id); save.disabled = busy || !editable || (!input.value.trim() && JSON.stringify(draft.tags) === draft.original); };
    input.onkeydown = event => { if(event.key === 'Enter') {event.preventDefault(); addValues();} };
    addTag.onclick = addValues;
    clear.onclick = () => { draft.clearAll = true; draft.tags = []; draft.pendingText = ''; input.value = ''; changed(); };
    discard.onclick = () => {
      draft.tags = JSON.parse(draft.original); draft.pendingText = ''; draft.clearAll = false;
      input.value = ''; tagDrafts.delete(item.id); render();
    };
    save.onclick = async () => {
      if (!addValues()) return;
      busy = true; render(); message.textContent = '正在保存…';
      try {
        const updated = await onSave([...draft.tags], {
          baseline: JSON.parse(draft.original), clearAll: draft.clearAll === true,
        });
        draft.tags = [...updated.tags]; draft.clearAll = false;
        draft.original = JSON.stringify(draft.tags); tagDrafts.delete(item.id);
        message.textContent = '标签已保存。';
        setTimeout(() => void refreshCurrent(), 0);
      } catch (e) { message.textContent = '保存失败，草稿已保留：' + e.message; }
      finally { busy = false; render(); }
    };
    render(); return box;
  }
  async function saveVideoTags(item, desired, edit) {
    const fresh = await call('/resources/' + item.id);
    if (!fresh.tags_editable) throw new Error('当前视频尚未解析完成或记忆状态已变化，请刷新核对。');
    const removed = new Set(edit.baseline.filter(tag => !desired.includes(tag)));
    const added = desired.filter(tag => !edit.baseline.includes(tag));
    const targets = fresh.memories.map(memory => ({id:memory.id, tags:edit.clearAll
      ? [...desired] : [...new Set([...memory.tags.filter(tag => !removed.has(tag)), ...added])]}));
    if (targets.some(target => target.tags.length > 20)) throw new Error('部分片段标签超过 20 个，请先删除一些标签。');
    const changed = targets.filter(target => JSON.stringify(target.tags) !== JSON.stringify(fresh.memories.find(memory => memory.id === target.id).tags));
    if (changed.length) {
      const result = await request('batch_update', {
        selector:{scope:fresh.scope, unit_ids:changed.map(target => target.id)},
        patches:changed.map(target => ({tags:target.tags, mode:'overwrite'})),
        continue_on_error:true,
      });
      const outcomes = result.outcomes || [];
      const success = outcomes.filter(value => !value.error && value.updated_unit).length;
      if (outcomes.length !== changed.length || success !== changed.length) {
        throw new Error(`部分记忆保存未完成（${success}/${changed.length}），可再次保存重试。`);
      }
    }
    return call('/resources/' + item.id);
  }
  async function showDetail(id, startTime = 0) {
    previews.leave();
    const sequence = ++detailSequence; clearTimeout(detailPoll);
    try {
      let item = await call('/resources/' + id);
      if (sequence !== detailSequence) return;
      detailTitle.textContent = item.name; detailBody.replaceChildren();
      const gallery = el('section', undefined, 'video-slideshow'); gallery.tabIndex = 0;
      gallery.setAttribute('aria-label','视频片段图片浏览');
      const imageArea = el('div', undefined, 'video-slide-image');
      const controls = el('div', undefined, 'video-slide-controls');
      const previous = el('button','← 上一片段'), nextSlide = el('button','下一片段 →'), position = el('span');
      position.setAttribute('aria-live','polite'); controls.append(previous, position, nextSlide);
      const caption = el('div', undefined, 'video-slide-memory');
      const clipTabs=el('div',undefined,'video-clip-tabs');
      gallery.append(clipTabs,imageArea,controls);
      const events = el('div', undefined, 'video-memory-records');
      let slides = [], index = 0, firstRender = true;
      let categoryBusy = false, detailUpdateVersion = 0;
      const categoryEditor=el('div',undefined,'video-category-editor');
      const categoryLabel=el('label','视频分类');
      const categorySelect=el('select');categorySelect.setAttribute('aria-label','视频分类');
      for(const [code,label] of Object.entries(categories)){const option=el('option',label);option.value=code;categorySelect.append(option);}
      const categoryStatus=el('span','','video-meta');categoryStatus.setAttribute('role','status');
      categoryLabel.append(categorySelect);categoryEditor.append(categoryLabel,categoryStatus);
      categorySelect.onchange=async()=>{
        const chosen=categorySelect.value; categoryBusy=true;++detailUpdateVersion;categorySelect.disabled=true;categoryStatus.textContent='保存中…';
        try{const updated=await call('/resources/'+id+'/category','POST',{category:chosen});
          if(sequence!==detailSequence)return;categoryBusy=false;renderResult(updated);categoryStatus.textContent='已保存';void load();
        }catch(e){if(sequence===detailSequence){categoryBusy=false;categorySelect.value=item.category||'other';categorySelect.disabled=!item.category_editable;categoryStatus.textContent=e.message;}}
      };
      let drag=null;
      const scrub=x=>{if(!drag)return;const n=Math.max(0,Math.min(drag.frames.length-1,Math.floor((x-drag.rect.left)/drag.rect.width*drag.frames.length)));const target=slides.findIndex(slide=>slide.url===drag.frames[n].url);if(target<0){drag=null;return;}index=target;renderSlide();};
      gallery.addEventListener('pointermove',event=>{if(drag)scrub(event.clientX);});
      gallery.addEventListener('pointerup',()=>{drag=null;});
      gallery.addEventListener('pointercancel',()=>{drag=null;});
      const renderSlide = () => {
        imageArea.replaceChildren(); caption.replaceChildren();
        previous.disabled = nextSlide.disabled = !slides.length;
        if (slides.length) {
          const slide = slides[index], memory = item.memories.find(value => value.id === slide.memory_id);
          const image = el('img'); void PortalVideoPreview.loadImage(image,slide.url); image.alt = `${item.name}，片段 ${index+1}`;
          image.onerror = () => { imageArea.replaceChildren(el('p','片段图片暂不可用，请重建图片或重新添加视频。','video-hint')); };
          imageArea.append(image);
          const group=slides.filter(value=>value.memory_id===slide.memory_id),within=group.indexOf(slide);
          const clipIds=[...new Set(slides.map(value=>value.memory_id))],clipIndex=clipIds.indexOf(slide.memory_id);
          previous.disabled = clipIndex === 0; nextSlide.disabled = clipIndex === clipIds.length - 1;
          position.textContent = `片段 ${clipIndex+1} / ${clipIds.length} · 图片 ${within+1} / ${group.length}`;
          const rail=el('div',undefined,'video-frame-rail');rail.setAttribute('aria-label','片段内图片进度');
          group.forEach((frame,n)=>{const step=el('button');step.type='button';step.setAttribute('aria-label',`片段 ${clipIndex+1} 图片 ${n+1}`);step.setAttribute('aria-current',n===within?'true':'false');step.onclick=()=>{index=slides.indexOf(frame);renderSlide();};rail.append(step);});
          rail.onpointerdown=event=>{event.preventDefault();drag={rect:rail.getBoundingClientRect(),frames:group};gallery.setPointerCapture(event.pointerId);scrub(event.clientX);};
          imageArea.append(rail);
          caption.append(el('h3',`片段记忆 · ${seconds(slide.start)}–${seconds(slide.end)}`),el('pre',memory.content));
          const tags = el('div',undefined,'video-tags');
          for (const tag of memory.tags || []) tags.append(el('span',tag,'badge'));
          caption.append(tags);
          if(item.storyboard_mode)caption.append(el('div',item.original_state==='released'?(item.storyboard_state==='source_expired'?'临时视频已到期 · 请重新添加':'原视频已释放 · 仅保留图片与记忆'):(item.parse_state==='succeeded'&&item.storyboard_state==='failed'?'图片未完整生成 · 原视频保留待重建':`临时视频保留至 ${new Date(item.temporary_until*1000).toLocaleString()}`),'video-meta'));
        } else {
          position.textContent = '暂无片段图片';
          if (item.poster_url) { const image=el('img'); void PortalVideoPreview.loadImage(image,item.poster_url); image.alt=item.name; imageArea.append(image); }
          const message = !item.storyboard_mode ? '当前宿主尚未启用片段图片归档，可查看已有解析文段。' : item.storyboard_state === 'source_expired' ? '临时视频已到期释放，请重新添加原视频生成图片。'
            : item.storyboard_state === 'failed' ? '图片生成未完成，可返回卡片重试；原视频会保留至图片成功生成。'
            : item.parse_state === 'succeeded' ? '正在根据片段记忆整理图片，请稍候。'
            : '解析完成后将生成片段图片；原视频仅作临时处理，不提供完整播放。';
          caption.append(el('p',message,'video-hint'));
          for (const memory of item.memories.filter(value=>value.level==='clm')) caption.append(el('pre',memory.content));
        }
      };
      const move = delta => { index=Math.max(0,Math.min(slides.length-1,index+delta)); renderSlide(); };
      const moveClip = delta => {
        const ids=[...new Set(slides.map(slide=>slide.memory_id))];
        const target=ids[ids.indexOf(slides[index]?.memory_id)+delta];
        if(target===undefined)return;
        drag=null;index=slides.findIndex(slide=>slide.memory_id===target);renderSlide();
      };
      previous.onclick=()=>moveClip(-1);nextSlide.onclick=()=>moveClip(1);
      gallery.addEventListener('keydown',event=>{
        if(event.key==='ArrowLeft'){event.preventDefault();move(-1);}
        if(event.key==='ArrowRight'){event.preventDefault();move(1);}
      });
      let touch = null;
      gallery.addEventListener('touchstart',event=>{if(event.target.closest?.('.video-frame-rail')){touch=null;return;}const point=event.touches[0];touch={x:point.clientX,y:point.clientY};},{passive:true});
      gallery.addEventListener('touchend',event=>{
        if(!touch)return;const point=event.changedTouches[0],dx=point.clientX-touch.x,dy=point.clientY-touch.y;touch=null;
        if(Math.abs(dx)>45 && Math.abs(dx)>Math.abs(dy))move(dx<0?1:-1);
      },{passive:true});
      function renderResult(result) {
        drag=null;
        const selectedUrl=slides[index]?.url; item=result;
        if(!categoryBusy){categorySelect.value=item.category||'other';categorySelect.disabled=!item.category_editable;}
        slides=(item.slides||[]).filter(slide=>item.memories.some(memory=>memory.id===slide.memory_id&&memory.level==='clm'));
        if(firstRender){
          const matched=slides.findIndex(slide=>startTime>=slide.start&&startTime<slide.end);
          if(matched<0)index=0;else{const id=slides[matched].memory_id;index=slides.reduce((best,slide,n)=>slide.memory_id===id&&Math.abs(slide.time-startTime)<Math.abs(slides[best].time-startTime)?n:best,matched);}firstRender=false;
        }else index=Math.max(0,slides.findIndex(slide=>slide.url===selectedUrl));
        clipTabs.replaceChildren();
        [...new Set(slides.map(slide=>slide.memory_id))].forEach((id,n)=>{const tab=el('button',`片段 ${n+1}`);tab.onclick=()=>{index=slides.findIndex(slide=>slide.memory_id===id);renderSlide();};clipTabs.append(tab);});
        renderSlide();events.replaceChildren();
        const summaries=item.memories.filter(memory=>memory.level==='elm');
        if(summaries.length)events.append(el('h3','事件总结'));
        for(const memory of summaries){
          const row=el('article',undefined,'video-record');
          const jump=el('button',`查看对应片段 · ${seconds(memory.start)}–${seconds(memory.end)}`);
          jump.disabled=!slides.some(slide=>slide.end>memory.start&&slide.start<memory.end);
          jump.onclick=()=>{index=Math.max(0,slides.findIndex(slide=>slide.end>memory.start&&slide.start<memory.end));renderSlide();gallery.focus();};
          row.append(jump,el('pre',memory.content));
          for(const tag of memory.tags||[])row.append(el('span',tag,'badge'));
          events.append(row);
        }
      }
      const saveDetailTags=async(tags,edit)=>{const updated=await saveVideoTags(item,tags,edit);renderResult(updated);return updated;};
      let editor=tagEditor(item,saveDetailTags);
      detailBody.append(gallery,categoryEditor,editor,caption,events);renderResult(item);
      if(!detail.open)detail.showModal();detail.scrollTop=0;
      async function refreshPictures(){
        if(sequence!==detailSequence||!detail.open)return;
        const version=detailUpdateVersion;
        try{const updated=await call('/resources/'+id);if(sequence!==detailSequence)return;
          if(version!==detailUpdateVersion||categoryBusy){detailPoll=setTimeout(refreshPictures,3000);return;}
          const wasEditable=item.tags_editable;renderResult(updated);
          if(wasEditable!==updated.tags_editable&&!tagDrafts.has(id)){const replacement=tagEditor(updated,saveDetailTags);editor.replaceWith(replacement);editor=replacement;}
          if((updated.storyboard_mode&&['not_requested','running'].includes(updated.storyboard_state))||['pending','running'].includes(updated.parse_state))detailPoll=setTimeout(refreshPictures,3000);
        }catch(e){if(sequence===detailSequence)caption.append(el('p',e.message,'video-error'));}
      }
      if((item.storyboard_mode&&['not_requested','running'].includes(item.storyboard_state))||['pending','running'].includes(item.parse_state))detailPoll=setTimeout(refreshPictures,3000);
    }catch(e){if(sequence===detailSequence)error.textContent=e.message;}
  }
  const renderedCards = new Map();
  function updateCover(record, item) {
    if (!item.poster_url) { record.posterKey = null; ++record.pictureRequest; return; }
    const key = JSON.stringify([item.poster_url, item.slides?.[0]?.url || '']);
    if (record.posterKey === key) return;
    record.posterKey = key;
    const request = ++record.pictureRequest, image = el('img'); image.alt = item.name;
    image.addEventListener('load', () => {
      if (!record.active || sessionExpired || request !== record.pictureRequest) return;
      if (record.image) record.image.replaceWith(image);
      else { record.placeholder.remove(); record.cover.prepend(image); }
      record.image = image;
    }, {once:true});
    image.onerror = () => { if (request === record.pictureRequest) record.posterKey = null; };
    void PortalVideoPreview.loadImage(image, item.poster_url);
  }
  let tagObservers=[];
  function compactTags(values){
    const root=el('div',undefined,'video-tags video-card-tags');root.title=values.join('、');
    const chips=values.map(tag=>el('span',tag,'video-tag-chip'));const more=el('span','','video-tag-more');
    root.append(...chips,more);
    function fit(){
      if(!root.clientWidth)return;
      chips.forEach(chip=>chip.hidden=false);more.hidden=true;
      if(root.scrollWidth<=root.clientWidth)return;
      more.hidden=false;let visible=chips.length;
      do{visible--;chips[visible].hidden=true;more.textContent=`＋${chips.length-visible}`;}
      while(visible>0&&root.scrollWidth>root.clientWidth);
    }
    if(typeof ResizeObserver!=='undefined'){const observer=new ResizeObserver(fit);observer.observe(root);tagObservers.push(observer);}
    if(typeof requestAnimationFrame==='function')requestAnimationFrame(fit);
    return root;
  }
  async function refreshCurrent() {
    await load();
  }
  async function load() {
    clearTimeout(poll);
    if (viewMode === 'hidden') return;
    if (!detail.open && previews.isActive() && !section.hidden) { poll=setTimeout(()=>void load(),1000); return; }
    const sequence = ++loadSequence; grid.inert = true; grid.setAttribute('aria-busy','true');
    error.textContent = '';
    try {
      capabilities = await getCapabilities();
      if (sequence !== loadSequence) return;
      const enabled = capabilities.available && capabilities.upload_enabled;
      add.disabled = textAdd.disabled = !enabled;
      if (!capabilities.available) { hint.textContent = '当前宿主尚未启用视频资源。'; return; }
      hint.textContent = capabilities.parse_enabled
        ? '解析后保留片段图片与记忆，完整原视频在归档验证后释放。'
        : '可以上传并生成封面。生成片段图片前，请在「模型设置」配置视频理解模型及 ASR。';
      if (!enabled) hint.textContent = capabilities.missing?.includes('embedding')?'请先配置 Embedding 模型并重启服务，再添加视频记忆。':'视频上传需要服务端安装 FFmpeg 和 ffprobe。';
      add.title=textAdd.title=capabilities.missing?.includes('embedding')?'请先配置 Embedding 模型':'';
      const query = new URLSearchParams({offset:String(offset),limit:String(resourcePageSize()),...resourceFilters,...(categoryFilter?{category:categoryFilter}:{})});
      const data = await call('/resources?' + query);
      if (sequence !== loadSequence) return;
      allVideos.hidden = viewMode !== 'video';
      resourceCount.textContent = `${data.count} 个视频`;
      if (viewMode === 'video' && enabled && capabilities.parse_enabled) hint.textContent = resourceFilters.text ? '按视频文件名和标签匹配，可悬停预览或打开图文。' : '悬停预览画面，点击浏览片段图片与记忆。';
      count = data.count; previews.detach(); tagObservers.forEach(observer=>observer.disconnect());tagObservers=[];
      const ids = new Set(data.items.map(item=>item.id));
      for (const [id,record] of renderedCards) if (!ids.has(id)) {
        record.active=false; record.card.remove(); renderedCards.delete(id);
      }
      if (!renderedCards.size) grid.replaceChildren();
      if (!data.items.length) grid.append(el('p',categoryFilter?'当前分类下没有匹配的视频记忆。':'还没有视频记忆。点击「＋ 添加视频」从电脑选择文件。','video-hint'));
      for (const [index,item] of data.items.entries()) {
        let record = renderedCards.get(item.id);
        if (!record) {
          const card=el('article',undefined,'video-card'),open=el('button');
          const cover=el('div',undefined,'video-cover'),caption=el('div',undefined,'video-caption');
          const buttons=el('div',undefined,'video-card-actions');
          const placeholder=el('span','▧');cover.append(placeholder);
          open.append(cover,caption);card.append(open,buttons);
          record={card,open,cover,caption,buttons,placeholder,active:true,pictureRequest:0,posterKey:null,image:null};
          renderedCards.set(item.id,record);
        }
        const {card,open,cover}=record;
        updateCover(record,item);
        const caption=record.caption;caption.replaceChildren();
        caption.append(el('strong',item.name));
        caption.append(el('span',categories[item.category]||categories.other,'video-category-badge'));
        if(Number.isFinite(item.duration)&&item.duration>0)caption.append(el('div',`总时长 ${seconds(item.duration)}`,'video-meta'));
        if(item.parse_state!=='succeeded' && item.original_state!=='released')caption.append(el('div',statusName(item.upload_state==='uploaded'?item.parse_state:item.upload_state),'video-meta'));
        const tags = compactTags(item.tags || []);
        caption.append(tags);
        open.onclick=()=>void showDetail(item.id, previews.position(item.id));
        previews.attach(open, cover, item);
        const buttons=record.buttons;buttons.replaceChildren(); const parse=el('button',item.parse_state==='failed'?'重试解析':'开始解析');
        parse.disabled=item.original_state==='released' || !capabilities.parse_enabled || item.upload_state!=='uploaded' || ['pending','running','succeeded'].includes(item.parse_state) || item.retry_requires_reconciliation;
        parse.onclick=async()=>{parse.disabled=true;try{await call(`/resources/${item.id}/ingest`,'POST',{});await load();}catch(e){error.textContent=e.message;parse.disabled=false;}};
        const forget=el('button','遗忘');forget.disabled=['pending','running'].includes(item.parse_state);
        forget.onclick=async()=>{if(!confirm('遗忘这个视频关联的记忆并隐藏卡片？原视频与图片将按保留策略清理。'))return;try{await call(`/resources/${item.id}/forget`,'POST',{});await refreshCurrent();}catch(e){error.textContent=e.message;}};
        buttons.append(parse,forget);
        if(item.storyboard_mode && item.parse_state==='succeeded' && ['failed','not_requested'].includes(item.storyboard_state)){
          const retry=el('button','重建片段图片');retry.disabled=item.can_rebuild_storyboard===false;
          retry.onclick=async()=>{retry.disabled=true;try{await call('/resources/'+item.id+'/storyboard','POST',{});await load();}catch(e){error.textContent=e.message;retry.disabled=false;}};
          buttons.append(retry);
        }
        if(item.storyboard_state==='running'||(item.parse_state==='succeeded'&&item.storyboard_state==='not_requested'))caption.append(el('div','片段图片整理中…','video-meta'));
        if(item.preview_state==='failed' && item.upload_state==='uploaded'){
          const rebuild=el('button','重建封面');
          rebuild.onclick=async()=>{rebuild.disabled=true;try{await call('/resources/'+item.id+'/preview','POST',{});await load();}catch(e){error.textContent=e.message;rebuild.disabled=false;}};
          buttons.append(rebuild);
        }
        if(item.sprite_state==='running') caption.append(el('div','动态预览生成中…','video-meta'));
        if(['failed','not_requested'].includes(item.sprite_state) && item.upload_state==='uploaded'){
          const retryPreview=el('button',item.sprite_state==='failed'?'重建预览':'生成动态预览');
          retryPreview.onclick=async()=>{retryPreview.disabled=true;try{await call('/resources/'+item.id+'/sprite-preview','POST',{});await load();}catch(e){error.textContent=e.message;retryPreview.disabled=false;}};
          buttons.append(retryPreview);
        }
        if(grid.children[index]!==card)grid.insertBefore(card,grid.children[index]||null);
      }
      pageLabel.textContent=`${Math.min(offset+1,count)}–${Math.min(offset+resourcePageSize(),count)} / ${count}`;
      prev.disabled=offset===0;next.disabled=offset+resourcePageSize()>=count;
      if(!section.hidden && data.items.some(x=>['pending','running'].includes(x.parse_state)||x.preview_state==='running'||x.sprite_state==='running'||(x.storyboard_mode&&x.parse_state==='succeeded'&&['running','not_requested'].includes(x.storyboard_state)))) poll=setTimeout(()=>void load(),3000);
    }catch(e){if(sequence===loadSequence)error.textContent=e.message;}
    finally{if(sequence===loadSequence){grid.inert=false;grid.setAttribute('aria-busy','false');}}
  }

  const uploadDialog=el('dialog');const uploadBody=el('div',undefined,'dialog-body video-upload-fields');
  const fileLabel=el('p');const project=el('input');project.placeholder='项目（选填）';project.maxLength=128;
  const tags=el('input');tags.placeholder='标签（选填，逗号分隔）';
  const progress=el('progress',undefined,'video-progress');progress.max=100;progress.value=0;
  const uploadStatus=el('p','', 'video-hint');uploadStatus.setAttribute('role','status');
  uploadBody.append(el('h2','添加视频'),fileLabel,project,tags,progress,uploadStatus);
  const uploadFooter=el('div',undefined,'dialog-footer');const cancel=el('button','取消'),submit=el('button','上传视频','primary');uploadFooter.append(cancel,submit);uploadDialog.append(uploadBody,uploadFooter);document.body.append(uploadDialog);
  add.onclick=textAdd.onclick=()=>fileInput.click();
  fileInput.onchange=()=>{
    uploadGeneration++;
    selectedFile=fileInput.files[0];fileInput.value='';if(!selectedFile)return;
    fileLabel.textContent=`${selectedFile.name} · ${(selectedFile.size/1024/1024).toFixed(1)} MB`;
    progress.value=0;uploadStatus.textContent='';submit.disabled=false;cancel.disabled=false;
    uploadDialog.showModal();
  };
  function cancelUpload(){uploadGeneration++;if(xhr)xhr.abort();}
  cancel.onclick=()=>{if(cancel.disabled)return;cancelUpload();uploadDialog.close();};
  uploadDialog.addEventListener('cancel',event=>{if(cancel.disabled){event.preventDefault();return;}cancelUpload();});
  submit.onclick=async()=>{
    if(!selectedFile)return;submit.disabled=true;
    const generation=uploadGeneration;let resource=null;
    const checkActive=()=>{if(generation!==uploadGeneration)throw new Error('上传已取消。');};
    try{
      capabilities=await call('/capabilities');checkActive();
      if(!capabilities.upload_enabled)throw new Error('服务端尚未启用视频上传。');
      if(selectedFile.size>capabilities.max_bytes)throw new Error(`视频超过大小限制（${Math.floor(capabilities.max_bytes/1024/1024)} MB）。`);
      resource=await call('/resources','POST',{name:selectedFile.name,size:selectedFile.size,project:project.value.trim(),tags:tags.value.split(/[,，]/).map(x=>x.trim()).filter(Boolean)});
      checkActive();uploadStatus.textContent='正在上传…';
      await new Promise((resolve,reject)=>{
        xhr=new XMLHttpRequest();xhr.open('PUT',base+`/resources/${resource.id}/content`);xhr.withCredentials=true;
        xhr.setRequestHeader('Content-Type','application/octet-stream');xhr.setRequestHeader('X-Memory-Portal-Browser','1');xhr.timeout=15*60*1000;
        if(typeof portalSession!=='undefined'&&portalSession)xhr.setRequestHeader('X-Memory-Portal-Session',portalSession);
        xhr.upload.onprogress=event=>{if(event.lengthComputable){progress.value=event.loaded/event.total*100;uploadStatus.textContent=progress.value>=100?'上传完成，正在校验视频…':`正在上传 ${Math.floor(progress.value)}%`;}};
        xhr.onload=()=>{if(xhr.status===401)expireSession();if(xhr.status>=200&&xhr.status<300)resolve();else{let message=`HTTP ${xhr.status}`;try{message=JSON.parse(xhr.responseText).message||message;}catch{}reject(new Error(message));}};
        xhr.onerror=()=>reject(new Error('上传连接中断，请刷新列表核对。'));xhr.onabort=()=>reject(new Error('上传已取消。'));xhr.ontimeout=()=>reject(new Error('上传超时，请刷新列表核对。'));xhr.send(selectedFile);
      });
      xhr=null;checkActive();cancel.disabled=true;
      if(capabilities.parse_enabled){uploadStatus.textContent='正在提交原生解析任务…';await call(`/resources/${resource.id}/ingest`,'POST',{});}
      uploadDialog.close();offset=0;categoryFilter='';categoryButtons.forEach(([key,tab])=>tab.setAttribute('aria-pressed',String(key==='')));if($('memory-filter'))$('memory-filter').value='';setSearchMode('text',false);await switchTab('video',false);
    }catch(e){
      if(generation!==uploadGeneration){if(resource){try{await call('/resources/'+resource.id+'/forget','POST',{});}catch{}}return;}
      uploadStatus.textContent=e.message;submit.disabled=false;
    }finally{if(generation===uploadGeneration){xhr=null;cancel.disabled=false;}}
  };

  const modelTitles = {
    vision: ui('视频理解', 'Video understanding'),
    asr: ui('音频处理', 'Audio transcription'),
    embedding: ui('Embedding 向量模型', 'Embedding model'),
  };
  const modelProviders = {
    vision: [['openai', ui('OpenAI 兼容服务', 'OpenAI compatible')], ['token_plan', 'DashScope Token Plan']],
    asr: [['openai_transcription', ui('OpenAI 兼容转写接口', 'OpenAI compatible transcription')], ['token_plan', 'DashScope Token Plan']],
    embedding: [['openai', ui('OpenAI 兼容接口', 'OpenAI compatible')], ['bge_m3', ui('本地 BGE-M3（Docker 模型目录）', 'Local BGE-M3 (Docker)')]],
  };
  const modelPanel = el('div', undefined, 'media-model-panel');
  modelPanel.hidden = true;
  $('settings-list').insertAdjacentElement('afterend', modelPanel);
  const cards = {};
  let modelData = null, modelBusy = false, modelReadSequence = 0, modelConflict = false;

  function createModelCard(name) {
    const title = modelTitles[name];
    const row = el('section', undefined, 'settings-group');
    const heading = el('div', undefined, 'row settings-group-heading');
    const badge = el('span', '', 'badge');
    heading.append(el('h2', title), badge);
    const fields = el('div', undefined, 'settings-fields');
    const inputs = {};
    let toggle;
    if (name !== 'embedding') {
      toggle = el('button', undefined, 'media-model-switch');
      toggle.setAttribute('role', 'switch');
      toggle.setAttribute('aria-label', ui('启用', 'Enable ') + title);
      toggle.append(el('span', undefined, 'media-model-switch-knob'));
      toggle.onclick = () => toggleModel(name);
      heading.append(toggle);
    }
    const actions = el('div', undefined, 'row settings-test');
    const save = el('button', ui('保存配置', 'Save settings'), 'pill-button');
    save.setAttribute('aria-label', ui('保存', 'Save ') + title);
    const discard = el('button', ui('放弃更改', 'Discard changes'), 'link');
    const status = el('span', '', 'test-status');
    status.setAttribute('role', 'status');
    actions.append(save, discard, status);
    row.append(heading, fields, actions);
    modelPanel.append(row);
    const card = {row, badge, inputs, toggle, save, discard, status, dirty: false};
    function field(key, label, type) {
      const box = el('div', undefined, 'setting-field');
      const header = el('div', undefined, 'setting-field-heading');
      const caption = el('label', label);
      const input = el(type === 'select' ? 'select' : 'input');
      input.id = 'media-' + name + '-' + key;
      input.setAttribute('aria-label', title + ' ' + label);
      caption.htmlFor = input.id;
      if (type !== 'select') {
        input.type = type;
        input.autocomplete = 'off';
      }
      header.append(caption);
      box.append(header, input);
      fields.append(box);
      inputs[key] = input;
      return header;
    }
    field('provider', ui('模型提供方', 'Provider'), 'select');
    for (const [value, label] of modelProviders[name]) {
      const option = el('option', label);
      option.value = value;
      inputs.provider.append(option);
    }
    field('model', ui('模型名称', 'Model name'), 'text');
    field('base_url', ui('服务地址', 'Base URL'), 'url');
    const keyHeader = field('api_key', 'API Key', 'password');
    const noAuth = el('input');
    noAuth.type = 'checkbox';
    noAuth.id = 'media-' + name + '-no_auth';
    inputs.no_auth = noAuth;
    const noAuthLabel = el('label', ui('无需密钥', 'No key required'), 'video-model-checkbox');
    noAuthLabel.append(noAuth);
    keyHeader.append(noAuthLabel);
    if (name === 'embedding') {
      field('local_path', ui('容器内模型目录（/models-local 下）', 'Local path under /models-local'), 'text');
      field('dimension', ui('向量维度（与当前索引一致）', 'Index dimension'), 'number');
      inputs.dimension.readOnly = true;
    }
    function edit() {
      card.dirty = true;
      if (!modelConflict) status.textContent = '';
      syncModelCards();
    }
    for (const input of Object.values(inputs)) input.oninput = input.onchange = edit;
    save.onclick = () => saveModel(name);
    discard.onclick = async () => {
      if (modelBusy) return;
      card.dirty = false;
      restoreModel(name);
      if (modelConflict && !hasDrafts()) await loadModels();
      syncModelCards();
    };
    return card;
  }

  for (const name of Object.keys(modelTitles)) cards[name] = createModelCard(name);
  function hasDrafts() { return Object.values(cards).some(card => card.dirty); }
  function restoreModel(name) {
    const card = cards[name], item = modelData.models[name];
    if (!item) return;
    if (name === 'embedding' && ![...card.inputs.provider.options].some(o => o.value === item.provider)) {
      const option = el('option', item.provider);
      option.value = item.provider;
      option.disabled = true;
      card.inputs.provider.append(option);
    }
    for (const [key, input] of Object.entries(card.inputs)) {
      if (key === 'api_key') {
        input.value = '';
        input.placeholder = item.key_configured ? ui('已保存，留空保留', 'Saved, leave blank to keep') : ui('请输入 API Key', 'Enter API key');
      } else if (key === 'no_auth') input.checked = !!item[key];
      else input.value = item[key] ?? '';
    }
    card.status.textContent = '';
  }
  function syncModelCards() {
    if (!modelData) return;
    modelPanel.hidden = false;
    for (const [name, card] of Object.entries(cards)) {
      const item = modelData.models[name];
      card.row.hidden = !item;
      if (!item) continue;
      const {inputs, toggle, badge, status} = card;
      const local = name === 'embedding' && inputs.provider.value === 'bge_m3';
      const hashing = name === 'embedding' && inputs.provider.value === 'hashing';
      if (name === 'embedding') {
        inputs.local_path.parentElement.hidden = !local;
        for (const key of ['model', 'base_url', 'api_key']) inputs[key].parentElement.hidden = local || hashing;
      }
      for (const input of Object.values(inputs)) input.disabled = modelBusy;
      inputs.api_key.disabled = modelBusy || inputs.no_auth.checked;
      const complete = item.provider === 'hashing' ||
        !!(item.model && (item.provider === 'bge_m3' ? item.local_path : item.base_url));
      const enabled = complete && item.enabled !== false;
      const restart = name === 'embedding' ? modelData.embedding_requires_restart : modelData.video_requires_restart;
      badge.textContent = !complete ? ui('未配置', 'Not configured') :
        !enabled ? ui('已停用', 'Disabled') : restart ? ui('重启后生效', 'Restart required') :
        toggle ? ui('已启用', 'Enabled') : ui('已配置', 'Configured');
      if (toggle) {
        toggle.hidden = false;
        toggle.disabled = modelBusy || modelConflict || !modelData.video_hot_update;
        toggle.title = modelData.video_hot_update ? ui('关闭后暂停新视频解析', 'Disable to pause new videos') :
          ui('配齐视频和音频模型并重启后可启停', 'Configure both models and restart first');
        toggle.setAttribute('aria-checked', String(enabled));
      }
      if (name === 'embedding' && modelData.embedding_rejected && !card.dirty) {
        status.textContent = ui('索引已有记忆，未切换向量模型。请重建索引后再切换。', 'Rebuild the index before switching models.');
      }
      if (modelData.recovery && toggle && !card.dirty && !status.textContent) {
        status.textContent = ui('视频暂不可用，请修正配置并重启服务。', 'Video unavailable. Correct settings and restart.');
      }
      card.save.disabled = modelBusy || modelConflict || !card.dirty;
      card.discard.hidden = !card.dirty;
      card.discard.disabled = modelBusy;
      if (modelConflict) status.textContent = ui('配置已变更，请放弃草稿并刷新后重试。', 'Settings changed. Discard drafts and refresh.');
    }
  }
  function acceptModels(data, saved) {
    modelData = data;
    modelVersion = data.version;
    modelConflict = false;
    if (saved) cards[saved].dirty = false;
    for (const [name, card] of Object.entries(cards)) if (!card.dirty) restoreModel(name);
    syncModelCards();
  }
  async function loadModels() {
    if (modelBusy || hasDrafts()) return;
    const sequence = ++modelReadSequence;
    try {
      const data = await call('/settings');
      if (sequence !== modelReadSequence || hasDrafts()) return;
      acceptModels(data);
      if (typeof videoModelSettingsAvailable !== 'undefined' && !videoModelSettingsAvailable) {
        videoModelSettingsAvailable = true;
        if (typeof renderSettings === 'function') renderSettings();
      }
    } catch (error) {
      if (sequence !== modelReadSequence || sessionExpired || !modelData) return;
      for (const card of Object.values(cards)) card.status.textContent = ui('读取失败，点击刷新重试。', 'Could not load settings. Refresh to retry.');
    }
  }
  async function updateModel(name, value, saving) {
    if (modelBusy || modelConflict) return;
    ++modelReadSequence;
    modelBusy = true;
    syncModelCards();
    const status = cards[name].status;
    status.textContent = ui('正在保存…', 'Saving…');
    try {
      const data = await call('/settings', 'POST', {version: modelVersion, models: {[name]: value}});
      acceptModels(data, saving ? name : null);
      capabilities = null;
      try { await getCapabilities(); } catch { capabilities = null; }
      const restart = name === 'embedding' ? data.embedding_requires_restart : data.video_requires_restart;
      status.textContent = restart ? ui('已保存，重启记忆服务生效。', 'Saved. Restart Memory to apply.') : ui('已保存', 'Saved');
    } catch (error) {
      modelConflict = error.status === 409;
      status.textContent = ui('保存失败，草稿已保留。', 'Save failed. Draft retained. ') + error.message;
    } finally {
      modelBusy = false;
      syncModelCards();
    }
  }
  async function toggleModel(name) {
    const card = cards[name];
    if (card.toggle.disabled) return;
    const item = modelData.models[name];
    if (!item.model || !item.base_url) {
      card.status.textContent = ui('请先填写并保存模型配置。', 'Configure and save this model first.');
      return;
    }
    await updateModel(name, {enabled: item.enabled === false}, false);
  }
  async function saveModel(name) {
    const card = cards[name];
    if (card.save.disabled) return;
    const value = Object.fromEntries(Object.entries(card.inputs).map(([key, input]) =>
      [key, key === 'no_auth' ? !!input.checked : key === 'dimension' ? Number(input.value) : input.value]));
    if (value.no_auth || value.provider === 'bge_m3') value.api_key = '';
    if (card.toggle && modelData.video_hot_update) {
      const old = modelData.models[name];
      value.enabled = !old.model || old.enabled !== false;
    }
    await updateModel(name, value, true);
  }
  $('tab-settings').addEventListener('click', loadModels);
  $('reload-settings').addEventListener('click', loadModels);

  const videoTopic=$('topic-video');
  void (async()=>{try{capabilities=await getCapabilities();if(videoTopic)videoTopic.hidden=!capabilities.available;textAdd.hidden=!capabilities.available;textAdd.disabled=!capabilities.upload_enabled;if(!capabilities.available&&typeof activeTab!=='undefined'&&activeTab==='video')await switchTab('memories');else syncMemoryContext(memoryViewContext());}catch{if(videoTopic)videoTopic.hidden=true;textAdd.hidden=true;}})();
})();
