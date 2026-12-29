for (const kind of ['image', 'audio']) {
  const isAudio = kind === 'audio';
  const text = (zh, en) => language === 'en' ? en : zh;
  const element = (tag, content, className) => {
    const item = document.createElement(tag);
    if (content !== undefined) item.textContent = content;
    if (className) item.className = className;
    return item;
  };
  const root = element('section', undefined, 'video-section video-embedded');
  root.id = kind + '-memories'; root.hidden = true;
  const heading = element('div', undefined, 'row video-heading');
  const title = element('h2', (isAudio ? text('音频记忆', 'Audio memories') : text('图片记忆', 'Image memories')));
  heading.append(title);
  const status = element('p', '', 'video-hint'); status.setAttribute('role', 'status');
  const grid = element('div', undefined, 'video-grid');
  grid.style.gridTemplateColumns = 'repeat(auto-fill,minmax(min(100%,320px),1fr))';
  const pager = element('div', undefined, 'row video-pager');
  const previous = element('button', text('上一页', 'Previous'));
  const next = element('button', text('下一页', 'Next'));
  const count = element('span'); pager.append(previous, count, next);
  const pending = element('div', undefined, 'media-pending');
  root.append(heading, pending, status, grid, pager);
  $('multimodal-memories').append(root);
  const detail = element('dialog', undefined, 'video-dialog');
  const detailHeader = element('div', undefined, 'dialog-header video-dialog-header');
  const detailTitle = element('h2', (isAudio ? text('音频记忆', 'Audio memory') : text('图片记忆', 'Image memory')));
  detailTitle.id = kind + '-detail-title'; detail.setAttribute('aria-labelledby', detailTitle.id);
  const close = element('button', text('关闭', 'Close')); close.onclick = () => detail.close();
  const detailBody = element('div', undefined, 'dialog-body');
  detailHeader.append(detailTitle, close); detail.append(detailHeader, detailBody);
  document.body.append(detail);
  let selectedId = "";
  detail.addEventListener("close", () => {
    selectedId = "";
    if (isAudio) detailBody.querySelectorAll("audio").forEach(a => a.pause());
    if (refreshAfterDetail) {
      refreshAfterDetail = false;
      void refreshWhenReady();
    }
  });
  function openDetail(unit, source, refreshTags) {
    if (isAudio) source.pause();
    selectedId = unit.id;
    detailBody.replaceChildren();
    const preview = element(isAudio ? 'audio' : 'img');
    if (isAudio) { preview.controls = true; preview.preload = 'metadata'; }
    else preview.alt = source.alt;
    if (source.src) preview.src = source.src;
    preview.style.cssText = 'width:100%;max-height:55vh;object-fit:contain';
    const tags = window.portalMediaTagEditor({
      id: unit.id, tags: unit.tags || [], tags_editable: true, modality: kind, onTagsSaved: refreshTags,
    }, async (desired, edit) => {
      const fresh = await request('get', {unit_id:unit.id, scope:unit.scope});
      const removed = new Set(edit.baseline.filter(tag => !desired.includes(tag)));
      const added = desired.filter(tag => !edit.baseline.includes(tag));
      const values = edit.clearAll ? desired : [...new Set([...fresh.tags.filter(tag => !removed.has(tag)), ...added])];
      if (values.length > 20) throw new Error(text('最多 20 个标签。', 'At most 20 tags.'));
      const result = await request('batch_update', {
        selector:{scope:unit.scope, unit_ids:[unit.id]},
        patches:[{tags:values, mode:'overwrite'}], continue_on_error:true,
      });
      const outcome = result.outcomes?.[0];
      if (outcome?.error || !outcome?.updated_unit) throw new Error(text('保存未确认，请刷新核对。', 'Save not confirmed. Refresh to reconcile.'));
      Object.assign(unit, outcome.updated_unit);
      return unit;
    });
    const body = element('p', unit.segments.map(segment => segment.content).join('\n'));
    body.style.cssText = 'white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.8';
    detailBody.append(preview, tags, body); detail.showModal();
  }
  let refreshAfterDetail = false;
  function refreshWhenReady() {
    if (!active || sessionExpired) return;
    if (detail.open) {
      refreshAfterDetail = true;
      return;
    }
    return load();
  }
  let available = null;
  let active = false, sequence = 0, offset = 0, filter = "";
  const urls = new Set();
  function clear() {
    if (isAudio) root.querySelectorAll('audio').forEach(player => player.pause());
    detail.close();
    detailBody.replaceChildren();
    for (const url of urls) URL.revokeObjectURL(url);
    urls.clear();
    grid.replaceChildren();
  }
  async function resourceRequest(path, options = {}) {
    await browserReady;
    const headers = {'X-Memory-Portal-Browser': '1', ...options.headers};
    if (portalSession) headers['X-Memory-Portal-Session'] = portalSession;
    const response = await fetch('/v1/portal-' + kind + 's/' + path, {...options, headers, credentials: 'same-origin'});
    if (!response.ok) {
      if (response.status === 401 && path !== 'capabilities') expireSession();
      const detail = await response.json();
      const error = new Error(detail.message || `HTTP ${response.status}`);
      error.retryable = [400, 422, 429].includes(response.status);
      throw error;
    }
    return response;
  }
  function mountImage({unit, card, tags, content, refreshTags, current}) {
    const image = element('img'); image.alt = text('原图预览', 'Image preview');
    image.style.cssText = 'width:100%;height:220px;object-fit:contain;background:var(--surface,#f4f4f4)';
    card.onclick = () => openDetail(unit, image, refreshTags);
    card.append(image, tags, content); grid.append(card);
    void resourceRequest(`preview/${encodeURIComponent(unit.id)}/${encodeURIComponent(unit.system_metadata.media_revision)}`)
      .then(response => response.blob()).then(blob => {
        if (!active || current !== sequence) return;
        const url = URL.createObjectURL(blob); urls.add(url); image.src = url;
        if (detail.open && selectedId === unit.id) detailBody.firstChild.src = url;
      }).catch(() => { if (current === sequence) image.alt = text('预览读取失败，请刷新。', 'Preview unavailable. Refresh to retry.'); });
  }
  function mountAudio({unit, card, tags, content, refreshTags, current}) {
    const audio = element('audio'); audio.controls = true; audio.preload = 'metadata';
    for (const event of ['click', 'keydown']) audio.addEventListener(event, e => e.stopPropagation());
    audio.alt = text('音频播放', 'Audio preview');
    audio.style.cssText = 'width:calc(100% - 24px);height:54px;margin:12px';
    card.onclick = () => { openDetail(unit, audio, refreshTags); void loadAudio(false); };
    const play = element('button', text('播放音频', 'Play audio'));
    play.style.margin = '0 12px 8px';
    play.onclick = event => { event.stopPropagation(); void loadAudio(true); };
    card.append(audio, play, tags, content); grid.append(card);
    let loadingAudio = null;
    function loadAudio(startPlayback) {
      if (audio.src) {
        if (startPlayback) void audio.play().catch(error => { status.textContent = error.message; });
        return Promise.resolve();
      }
      if (loadingAudio) return loadingAudio;
      play.disabled = true;
      loadingAudio = resourceRequest(`original/${encodeURIComponent(unit.id)}`)
      .then(response => response.blob()).then(blob => {
        if (!active || current !== sequence) return;
        const url = URL.createObjectURL(blob); urls.add(url); audio.src = url;
        if (detail.open && selectedId === unit.id) detailBody.firstChild.src = url;
        play.hidden = true;
        if (startPlayback) void audio.play().catch(error => { status.textContent = error.message; });
      }).catch(() => { if (current === sequence) status.textContent = text('原件未保留或播放读取失败。', 'Original not retained or playback unavailable.'); }).finally(() => { loadingAudio = null; play.disabled = false; });
      return loadingAudio;
    }
  }
  async function load() {
    if (available !== true) {
      previous.disabled = next.disabled = true; count.textContent = '';
      status.textContent = available === null ? text('正在检查流水线…', 'Checking pipeline…') : (isAudio ? text('当前尚未启用音频流水线，请先完成对应配置。', 'This audio pipeline is not enabled. Configure it first.') : text('当前尚未启用图片流水线，请先完成对应配置。', 'This image pipeline is not enabled. Configure it first.'));
      return;
    }
    const current = ++sequence;
    status.textContent = text('正在读取…', 'Loading…');
    try {
      const data = await (await resourceRequest(`memories?offset=${offset}&limit=12&text=${encodeURIComponent(filter)}`)).json();
      if (!active || current !== sequence) return;
      if (detail.open) {
        refreshAfterDetail = true;
        return;
      }
      clear();
      status.textContent = data.items.length || pending.children.length ? '' : (isAudio ? text('还没有音频记忆。', 'No audio memories yet.') : text('还没有图片记忆。', 'No image memories yet.'));
      previous.disabled = offset === 0; next.disabled = offset + data.items.length >= data.count;
      count.textContent = `${Math.min(offset + 1, data.count)}–${offset + data.items.length} / ${data.count}`;
      for (const unit of data.items) {
        const card = element('article', undefined, 'video-card');
        const tags = element('div', undefined, 'video-card-tags');
        const refreshTags = () => {
          tags.replaceChildren();
          for (const tag of (unit.tags || []).slice(0, 3)) tags.append(element('span', tag, 'video-tag-chip'));
          if ((unit.tags || []).length > 3) tags.append(element('span', `＋${unit.tags.length - 3}`, 'video-tag-more'));
          if (!unit.tags?.length) tags.append(element('span', text('暂无标签', 'No tags'), 'video-hint'));
        };
        refreshTags();
        tags.style.cssText = 'display:flex;padding:8px 12px;gap:6px;box-sizing:content-box';
        const full = unit.segments.map(segment => segment.content).join('\n');
        const summary = full.split(/[。！？\n]/).find(line => line.trim()) || (isAudio ? text('音频记忆', 'Audio memory') : text('图片记忆', 'Image memory'));
        const content = element('p', summary.length > 100 ? summary.slice(0, 100) + '…' : summary);
        content.style.cssText = 'overflow-wrap:anywhere;padding:12px;margin:0;line-height:1.7;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;height:3.4em';
        card.tabIndex = 0; card.setAttribute('role', 'button');
        card.setAttribute('aria-label', (isAudio ? text('查看音频记忆详情', 'View audio memory details') : text('查看图片记忆详情', 'View image memory details')));
        card.style.cursor = 'pointer';
        card.onkeydown = event => {
          if (event.target === card && (event.key === 'Enter' || event.key === ' ')) {
            event.preventDefault();
            card.onclick();
          }
        };
        const mount = isAudio ? mountAudio : mountImage;
        mount({unit, card, tags, content, refreshTags, current});
      }
    } catch (error) { if (active && current === sequence) status.textContent = error.message; }
  }
  previous.onclick = () => { offset = Math.max(0, offset - 12); void load(); };
  next.onclick = () => { offset += 12; void load(); };
  function validate(file) {
    if (!isAudio && file.size > 20000000) return text('图片不能超过 20 MB。', 'Image exceeds the upload size limit.');
    if (isAudio && file.size > 33554432) return text('音频不能超过 32 MiB。', 'Audio exceeds the upload size limit.');
  }
  async function upload(file, id) {
    offset = 0;
    const response = await resourceRequest('uploads/' + id, {
      method:'PUT', body:file, headers:{'Content-Type':'application/octet-stream'},
    });
    const result = await response.json();
    await refreshWhenReady();
    return result;
  }
  window.addEventListener('portal-memory-view', event => {
    active = event.detail.view === 'multimodal' && event.detail.mode === 'text';
    filter = event.detail.filters.text || '';
    root.hidden = !active;
    if (active) { offset = 0; void load(); } else { ++sequence; clear(); }
  });
  window.addEventListener('portal-session-expired', () => { ++sequence; clear(); });
  void resourceRequest('capabilities').then(response => response.json()).then(data => {
    available = Boolean(data.available);
    window.portalMediaUploads.register(kind, {available, pending, validate, upload});
    if (active) void load();
  }).catch(() => { available = false; window.portalMediaUploads.register(kind, {available:false, upload}); if (active) void load(); });
}
