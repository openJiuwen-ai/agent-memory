/* Task views use the current Portal session and the same authorized record set. */
(() => {
  'use strict';
  const root = $('tasks'), drawer = $('task-memory-drawer'), body = $('task-drawer-body');
  const heading = $('task-drawer-heading');
  const svgNS = 'http://www.w3.org/2000/svg';
  const copy = {
    all: ['全部任务', 'All tasks'], open: ['未完成', 'Incomplete'], closed: ['已完成', 'Completed'],
    search: ['输入关键词搜索', 'Search by keyword'], taskSearch: ['搜索任务或记忆', 'Search tasks or memories'],
    submitSearch: ['搜索', 'Search'],
    copyTaskId: ['复制任务 ID', 'Copy task ID'],
    taskIdCopied: ['已复制任务 ID', 'Task ID copied.'],
    copyTaskIdFailed: ['无法自动复制，请选中任务 ID 后手动复制。', 'Select the task ID and copy it manually.'],
    recordSearch: ['搜索当前任务的记忆', 'Search memories in this task'],
    unnamed: ['未命名任务', 'Untitled task'], noText: ['无文本内容', 'No text'],
    view: ['查看详情', 'View details'], back: ['返回', 'Back'], refresh: ['刷新', 'Refresh'],
    tasks: ['命中任务', 'Matching tasks'], records: ['命中记忆', 'Matching memories'],
    noTasks: ['没有任务', 'No tasks'], noMatches: ['没有匹配结果', 'No matching results'],
    noRecords: ['这个任务还没有可见记忆', 'No visible memories in this task'],
    allSources: ['全部来源', 'All sources'], sources: ['来源平台', 'Sources'], memory: ['记忆', 'Memories'],
    unknown: ['未标注来源', 'Unknown source'], unknownTime: ['时间未记录', 'Time not recorded'],
    saved: ['加入时间', 'Saved'],
    graph: ['来源', 'Sources'], timeline: ['时间线', 'Timeline'], mode: ['查看方式', 'View mode'],
    sourceDetail: ['来源详情', 'Source details'], memoryDetail: ['记忆详情', 'Memory details'],
    backToSource: ['返回来源详情', 'Back to source details'],
    sourceMatches: ['匹配记忆', 'Matching memories'],
    loading: ['正在加载…', 'Loading…'], retry: ['重试', 'Retry'],
    failed: ['加载失败，请重试', 'Could not load. Please retry.'],
    changed: ['结果已变化，请刷新', 'Results changed. Refresh to continue.'],
    inaccessible: ['该记录已不可查看', 'This memory is no longer available.'],
    forbidden: ['你没有权限查看此任务空间', 'You do not have access to this task space.'],
    unbound: ['当前页面未绑定任务空间', 'This page is not bound to a task space.'],
    unsupported: ['该实例未启用任务记忆', 'Task memory is unavailable in this instance.'],
    catalogLimit: ['任务太多，请输入完整任务 ID 查找。', 'Too many tasks. Search by full task ID.'],
    recordSearchLimit: ['正文搜索范围过大。可打开匹配的任务，或输入完整任务 ID 后在任务内搜索。',
      'Too many memories to search. Open a matching task or use its full task ID to search within it.'],
    taskReadLimit: ['这个任务的记忆超出读取上限。', 'This task has too many memories to load.'],
    previous: ['上一页', 'Previous'], next: ['下一页', 'Next'],
  };
  const text = key => () => copy[key][language === 'en' ? 1 : 0];
  const count = (n, key) => () => language === 'en'
    ? `${n} ${key === 'memory' ? (n === 1 ? 'memory' : 'memories') : (n === 1 ? 'source' : 'sources')}`
    : `${n} ${key === 'memory' ? '条记忆' : '个来源'}`;
  const date = value => () => value
    ? new Intl.DateTimeFormat(language, {dateStyle:'short', timeStyle:'short'}).format(new Date(value))
    : text('unknownTime')();
  const headingText = (tag, key) => node(tag, text(key));
  const region = (cls, tag = 'div') => node(tag, undefined, cls);
  const state = {
    active:false, task:null, taskSpace:'', state:'all', homeQuery:'', detailQuery:'', mode:'graph',
    source:null, overlay:null, selected:null, revision:0, drawerRevision:0, searchRecords:false,
    listCursor:{}, detailCursor:null, filterTimer:null,
  };
  let homeResults, detailResults, status, homeInput, homeSubmit, detailInput, sourceSelect, modes;
  const graphObserver = new ResizeObserver(entries => {
    for (const {target} of entries) drawConnections(target);
  });

  function iconButton(key, action, glyph) {
    const control = button('', action, 'quiet');
    control.textContent = glyph;
    setText(control, text(key), 'aria-label');
    setText(control, text(key), 'title');
    return control;
  }

  function searchBox(key, value, action) {
    const input = node('input');
    input.type = 'search';
    input.maxLength = 256;
    input.value = value;
    setText(input, text('search'), 'placeholder');
    setText(input, text(key), 'aria-label');
    input.oninput = () => {
      ++state.revision;
      action(input.value.trim());
    };
    return input;
  }

  function highlight(el, value, query) {
    if (!query) {
      el.textContent = value;
      return;
    }
    const pattern = new RegExp(query.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'giu');
    let start = 0;
    for (const match of value.matchAll(pattern)) {
      el.append(value.slice(start, match.index), node('mark', match[0]));
      start = match.index + match[0].length;
    }
    el.append(value.slice(start));
  }

  function statusBadge(value) {
    return node('span', text(value === 'closed' ? 'closed' : 'open'),
      `badge task-status ${value}${value === 'closed' ? ' green' : ''}`);
  }

  function sourceLabel(source) {
    const label = region('task-source-label', 'span');
    label.append(sourceIcon(source.label), node('span', source.label || text('unknown')));
    return label;
  }

  function message(parent, key, retry) {
    parent.replaceChildren(node('p', text(key), 'muted'));
    if (retry) parent.append(button(text('retry'), retry));
  }

  function failure(error) {
    return {403:'forbidden', 404:'inaccessible', 409:'changed'}[error.status] || 'failed';
  }

  function pager(page, navigate) {
    const wrap = region('task-pager');
    const previous = button(text('previous'), () => navigate(page.previous_cursor));
    const next = button(text('next'), () => navigate(page.next_cursor));
    previous.disabled = !page.start;
    next.disabled = !page.next_cursor;
    wrap.append(previous, node('span', `${page.start + 1}–${page.start + page.items.length} / ${page.count}`, 'muted'), next);
    wrap.hidden = !page.start && !page.next_cursor;
    return wrap;
  }

  function taskCard(task) {
    const card = region('task-card', 'article'), info = region('');
    const title = node('h2'), label = node('span', task.title ? '' : text('unnamed'));
    if (task.title) highlight(label, task.title, state.homeQuery);
    title.append(label, statusBadge(task.state));
    info.append(title);
    if (task.description) {
      const description = node('p', '', 'muted task-card-description');
      highlight(description, task.description, state.homeQuery);
      info.append(description);
    }
    card.append(info, button(text('view'), () => openTask(task)));
    return card;
  }

  function recordOpening(content) {
    const characters = Array.from(content).slice(0, 75);
    const prefix = characters.join('');
    const sentence = prefix.match(/^.+?(?:[。！？]|[.!?](?=\s|$)|(?=\r?\n))/u)?.[0];
    return sentence && Array.from(sentence).length <= 74 ? sentence : characters.slice(0, 74).join('');
  }

  function recordCard(item, query, action, {withSource = true, taskTitle = ''} = {}) {
    const card = button('', event => action(event.currentTarget), 'task-node');
    const firstLine = recordOpening(item.opening);
    const remainder = item.excerpt.startsWith(firstLine)
      ? item.excerpt.slice(firstLine.length).trim() : item.excerpt;
    const rest = query && item.excerpt.toLowerCase().includes(query.toLowerCase())
      && !firstLine.toLowerCase().includes(query.toLowerCase())
      && !remainder.toLowerCase().includes(query.toLowerCase()) ? item.excerpt : remainder;
    const label = node('strong', firstLine ? '' : text('noText'));
    if (firstLine) highlight(label, firstLine, query);
    card.append(label);
    if (rest) {
      const excerpt = node('span', '', 'muted task-excerpt');
      highlight(excerpt, rest, query);
      card.append(excerpt);
    }
    const metadata = region('task-metadata', 'span');
    if (taskTitle) metadata.append(node('span', taskTitle));
    if (withSource) metadata.append(sourceLabel(item.source));
    metadata.append(node('span', date(item.ingested_at)));
    card.append(metadata);
    card.dataset.record = item.record_key;
    card.setAttribute('aria-current', String(state.selected === item.record_key));
    return card;
  }

  function resetCatalog() {
    state.listCursor = {};
    void loadCatalog();
  }

  function renderHome() {
    const panel = region('task-home'), bar = region('task-toolbar');
    bar.append(node('h1', msg('taskMemory')), iconButton('refresh', resetCatalog, '↻'));
    status = region('task-segment');
    homeInput = searchBox('taskSearch', state.homeQuery, value => {
      state.homeQuery = value;
      state.searchRecords = false;
      clearTimeout(state.filterTimer);
      state.filterTimer = setTimeout(resetCatalog, 220);
    });
    const form = region('task-filters', 'form');
    homeSubmit = node('button', text('submitSearch'));
    homeSubmit.type = 'submit';
    form.onsubmit = event => {
      event.preventDefault();
      clearTimeout(state.filterTimer);
      state.searchRecords = Boolean(state.homeQuery);
      resetCatalog();
    };
    form.append(homeInput, homeSubmit);
    homeResults = region('task-results');
    homeResults.setAttribute('aria-live', 'polite');
    panel.append(bar, status, form, homeResults);
    root.replaceChildren(panel);
    void loadCatalog();
  }

  function renderStatus(counts) {
    status.replaceChildren();
    for (const key of ['all', 'closed', 'open']) {
      const control = button(() => counts ? `${text(key)()} ${counts[key]}` : text(key)(), () => {
        state.state = key;
        resetCatalog();
      }, 'quiet');
      control.setAttribute('aria-pressed', String(state.state === key));
      status.append(control);
    }
  }

  function catalogPage(parent, page, cursorKey, render) {
    const items = region('task-card-list');
    for (const item of page.items) items.append(render(item));
    parent.append(items, pager(page, cursor => {
      state.listCursor[cursorKey] = cursor;
      void loadCatalog();
    }));
  }

  async function loadCatalog() {
    const requestId = ++state.revision;
    const current = () => state.active && !state.task && requestId === state.revision;
    message(homeResults, 'loading');
    try {
      const data = await request('task_memory_catalog', {
        state:state.state, query:state.homeQuery, search_records:state.searchRecords,
        ...state.listCursor,
      });
      if (!current()) return;
      if (!data.available) {
        status.replaceChildren();
        homeInput.disabled = true;
        homeSubmit.disabled = true;
        message(homeResults, data.reason === 'space_unbound' ? 'unbound' : 'unsupported');
        return;
      }
      homeInput.disabled = false;
      homeSubmit.disabled = false;
      renderStatus(data.status_counts);
      homeResults.replaceChildren();
      if (data.reason === 'catalog_budget_exceeded') {
        message(homeResults, 'catalogLimit');
        return;
      }
      const limited = data.reason === 'record_search_budget_exceeded';
      if (!limited && !data.tasks.count && !data.record_hits.count) {
        message(homeResults, state.homeQuery ? 'noMatches' : 'noTasks');
        return;
      }
      if (limited) homeResults.append(node('p', text('recordSearchLimit'), 'muted'));
      if (data.tasks.count) {
        if (state.homeQuery) homeResults.append(node('p', () => `${text('tasks')()} ${data.tasks.count}`));
        catalogPage(homeResults, data.tasks, 'task_cursor', taskCard);
      }
      if (!limited && state.searchRecords && data.status_counts !== null) {
        homeResults.append(node('p', () => `${text('records')()} ${data.record_hits.count}`));
        catalogPage(homeResults, data.record_hits, 'record_cursor', item => recordCard(
          item, state.homeQuery, () => openTask(item, item.record_key),
          {taskTitle:item.task_title || text('unnamed')()},
        ));
      }
    } catch (error) {
      if (current()) message(homeResults, failure(error), resetCatalog);
    }
  }

  function openTask(task, recordKey) {
    clearTimeout(state.filterTimer);
    state.task = task.task_id;
    state.taskSpace = task.space || '';
    state.source = null;
    state.detailQuery = '';
    state.detailCursor = null;
    state.mode = 'graph';
    renderDetail();
    void loadRecords(recordKey, Boolean(recordKey));
  }

  function returnHome() {
    notice('');
    clearTimeout(state.filterTimer);
    graphObserver.disconnect();
    closeDrawer(false);
    state.task = null;
    state.taskSpace = '';
    renderHome();
    homeInput.focus();
  }

  function renderDetail() {
    const panel = region('task-detail'), tools = region('task-toolbar');
    const back = button(text('back'), returnHome, 'quiet');
    tools.append(back, iconButton('refresh', () => {
      state.detailCursor = null;
      void loadRecords(state.selected);
    }, '↻'));
    const summary = region('task-summary');
    summary.id = 'task-summary';
    summary.hidden = true;
    const filters = region('task-filters');
    sourceSelect = node('select');
    setText(sourceSelect, text('sources'), 'aria-label');
    sourceSelect.onchange = () => {
      closeDrawer(false);
      state.source = sourceSelect.selectedIndex === 0 ? null : sourceSelect.value;
      resetDetail();
    };
    detailInput = searchBox('recordSearch', state.detailQuery, value => {
      state.detailQuery = value;
      clearTimeout(state.filterTimer);
      state.filterTimer = setTimeout(resetDetail, 220);
    });
    filters.append(sourceSelect, detailInput);
    const toolbar = region('task-toolbar'), counts = region('');
    counts.id = 'task-record-count';
    modes = region('task-segment');
    modes.setAttribute('role', 'group');
    setText(modes, text('mode'), 'aria-label');
    for (const mode of ['graph', 'timeline']) {
      const toggle = button(text(mode), () => {
        if (state.mode === mode) return;
        state.mode = mode;
        state.detailCursor = null;
        void loadRecords(state.selected);
      }, 'quiet');
      toggle.dataset.mode = mode;
      modes.append(toggle);
    }
    toolbar.append(counts, modes);
    detailResults = region('task-results');
    detailResults.setAttribute('aria-live', 'polite');
    panel.append(tools, summary, filters, toolbar, detailResults);
    root.replaceChildren(panel);
    back.focus();
  }

  function resetDetail() {
    state.detailCursor = null;
    void loadRecords(state.selected);
  }

  async function copyTaskId(id) {
    const revision = state.revision;
    try {
      await navigator.clipboard.writeText(id);
      if (revision === state.revision) notice(text('taskIdCopied'));
    } catch {
      if (revision === state.revision) notice(text('copyTaskIdFailed'), true);
    }
  }

  function renderTaskSummary(task) {
    const summary = $('task-summary'), title = node('h2');
    title.append(node('span', task.title || text('unnamed')), statusBadge(task.state));
    const identifier = region('task-metadata task-id');
    identifier.append(node('code', task.task_id),
      button(text('copyTaskId'), () => copyTaskId(task.task_id), 'link'));
    summary.replaceChildren(title, identifier);
    if (task.description) summary.append(node('p', task.description));
    summary.hidden = false;
  }

  function renderSourceOptions(options) {
    sourceSelect.replaceChildren(node('option', text('allSources')));
    for (const item of options) {
      const option = node('option', item.label || text('unknown'));
      option.value = item.key;
      sourceSelect.append(option);
    }
    const selected = state.source === null ? -1 : options.findIndex(item => item.key === state.source);
    sourceSelect.selectedIndex = selected + 1;
    if (state.source === null || selected !== -1) return true;
    state.source = null;
    state.detailCursor = null;
    return false;
  }

  function recordParams() {
    const args = {task_id:state.task, order:state.mode, query:state.detailQuery};
    if (state.taskSpace) args.space = state.taskSpace;
    if (state.source !== null) args.source_key = state.source;
    return args;
  }

  async function loadRecords(focus, showRecord = false) {
    const requestId = ++state.revision, taskId = state.task;
    const current = () => state.active && state.task === taskId && requestId === state.revision;
    for (const toggle of modes.children) {
      toggle.setAttribute('aria-pressed', String(toggle.dataset.mode === state.mode));
    }
    graphObserver.disconnect();
    message(detailResults, 'loading');
    const args = recordParams();
    if (focus) args.focus_record_key = focus;
    else if (state.detailCursor) args.cursor = state.detailCursor;
    try {
      const data = await request('task_memory_records', args);
      if (!current()) return;
      renderTaskSummary(data.task);
      if (!renderSourceOptions(data.source_options)) return loadRecords(focus, showRecord);
      setText($('task-record-count'), () => `${count(data.source_count, 'sources')()} · ${count(data.memory_count, 'memory')()}`);
      if (!data.items.length) {
        message(detailResults, state.detailQuery || state.source !== null ? 'noMatches' : 'noRecords');
      } else {
        detailResults.replaceChildren(state.mode === 'graph' ? graph(data) : timeline(data.items));
        for (const group of detailResults.querySelectorAll('.task-graph-group')) graphObserver.observe(group);
        markSelection();
        detailResults.append(pager(data, cursor => {
          state.detailCursor = cursor;
          void loadRecords();
        }));
      }
      const target = focus && [...detailResults.querySelectorAll('[data-record]')]
        .find(control => control.dataset.record === focus);
      if (target) {
        target.scrollIntoView({block:'nearest'});
        if (showRecord) void openRecord(focus, target);
        else if (state.overlay && !state.overlay.source) state.overlay.trigger = target;
      } else if (showRecord) {
        state.selected = null;
        state.overlay = {trigger: root.querySelector('.task-toolbar button')};
        showDrawer('memoryDetail');
        message(body, 'inaccessible');
      } else if (focus) {
        closeDrawer(false);
      }
    } catch (error) {
      if (!current()) return;
      if (error.status === 409 && args.cursor && state.source !== null) {
        state.detailCursor = null;
        return loadRecords();
      }
      if (error.code === 'TaskMemoryBudgetError') message(detailResults, 'taskReadLimit');
      else message(detailResults, failure(error), resetDetail);
    }
  }

  function graph(data) {
    const view = region('task-graph'), headers = region('task-graph-heading');
    const canvas = region('task-canvas');
    view.tabIndex = 0;
    view.setAttribute('role', 'region');
    setText(view, text('graph'), 'aria-label');
    view.append(canvas);
    headers.append(headingText('span', 'sources'), headingText('span', 'memory'));
    canvas.append(headers);
    const groups = new Map();
    for (const item of data.items) {
      const key = item.source.key;
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(item);
    }
    for (const [key, items] of groups) {
      const source = data.source_facets.find(item => item.key === key);
      const group = region('task-graph-group'), branch = region('task-branch');
      group.dataset.sourceGroup = key;
      const platform = button('', event => openSource(source, event.currentTarget), 'task-source');
      const info = region('task-source-info', 'span');
      info.append(node('span', source.label || text('unknown')),
        node('span', count(source.count, 'memory'), 'muted'));
      platform.append(sourceIcon(source.label), info);
      for (const item of items) {
        branch.append(recordCard(item, state.detailQuery, control => openRecord(item.record_key, control), {withSource:false}));
      }
      const links = document.createElementNS(svgNS, 'svg');
      links.setAttribute('class', 'task-connections');
      links.setAttribute('aria-hidden', 'true');
      for (const _ of items) links.append(document.createElementNS(svgNS, 'path'));
      group.append(platform, branch, links);
      canvas.append(group);
    }
    enablePan(view);
    return view;
  }

  function drawConnections(group) {
    const bounds = group.getBoundingClientRect();
    const source = group.querySelector('.task-source').getBoundingClientRect();
    const x = source.right - bounds.left, y = source.top + source.height / 2 - bounds.top;
    const paths = group.querySelectorAll('path');
    for (const [index, card] of [...group.querySelectorAll('.task-node')].entries()) {
      const box = card.getBoundingClientRect();
      const endX = box.left - bounds.left, endY = box.top + box.height / 2 - bounds.top;
      const mid = (x + endX) / 2, bend = Math.min(10, Math.abs(endY - y) / 2);
      const direction = Math.sign(endY - y);
      paths[index].setAttribute('d', bend
        ? `M ${x} ${y} H ${mid - bend} Q ${mid} ${y} ${mid} ${y + direction * bend}
           V ${endY - direction * bend} Q ${mid} ${endY} ${mid + bend} ${endY} H ${endX}
           m -4 -3 l 4 3 -4 3`
        : `M ${x} ${y} L ${endX} ${endY} m -4 -3 l 4 3 -4 3`);
    }
  }

  function enablePan(view) {
    let drag, suppressClick = false;
    view.addEventListener('pointerdown', event => {
      suppressClick = false;
      if (event.button !== 0 || !event.isPrimary || event.pointerType === 'touch') return;
      if (view.scrollWidth <= view.clientWidth && view.scrollHeight <= view.clientHeight) return;
      drag = {id:event.pointerId, x:event.clientX, y:event.clientY,
        left:view.scrollLeft, top:view.scrollTop};
    });
    view.addEventListener('pointermove', event => {
      if (drag?.id !== event.pointerId) return;
      if (!(event.buttons & 1)) {
        endPan();
        return;
      }
      const dx = event.clientX - drag.x, dy = event.clientY - drag.y;
      if (!suppressClick && Math.hypot(dx, dy) < 6) return;
      if (!suppressClick) {
        suppressClick = true;
        view.setPointerCapture(event.pointerId);
        view.classList.add('is-panning');
      }
      view.scrollTo(drag.left - dx, drag.top - dy);
    });
    function endPan() {
      drag = null;
      view.classList.remove('is-panning');
    }
    for (const event of ['pointerup', 'pointercancel', 'lostpointercapture']) {
      view.addEventListener(event, endPan);
    }
    view.addEventListener('pointerleave', () => {
      if (!suppressClick) endPan();
    });
    view.addEventListener('click', event => {
      if (suppressClick && event.detail) {
        suppressClick = false;
        event.stopPropagation();
        event.preventDefault();
      }
    }, true);
  }

  function timeline(items) {
    const list = region('task-timeline', 'ol');
    for (const item of items) {
      const row = node('li');
      row.append(recordCard(item, state.detailQuery, control => openRecord(item.record_key, control)));
      list.append(row);
    }
    return list;
  }

  function markSelection() {
    for (const control of root.querySelectorAll('[data-record]')) {
      control.setAttribute('aria-current', String(control.dataset.record === state.selected));
    }
    for (const group of root.querySelectorAll('[data-source-group]')) {
      const selected = state.overlay?.source?.key === group.dataset.sourceGroup;
      group.querySelector('.task-source').setAttribute('aria-current', String(selected));
      group.style.order = selected ? '-1' : '';
    }
  }

  function showDrawer(title, back) {
    const focusPanel = drawer.hidden || drawer.contains(document.activeElement);
    heading.replaceChildren();
    if (back) heading.append(iconButton('backToSource', back, '‹'));
    const label = headingText('h2', title);
    label.id = 'task-drawer-title';
    heading.append(label);
    message(body, 'loading');
    drawer.hidden = false;
    root.classList.add('has-task-drawer');
    if (focusPanel) (back ? heading.firstElementChild : $('close-task-drawer')).focus({preventScroll:true});
    body.scrollTop = 0;
  }

  function closeDrawer(restore = true) {
    ++state.drawerRevision;
    const trigger = state.overlay?.trigger;
    state.overlay = null;
    state.selected = null;
    drawer.hidden = true;
    root.classList.remove('has-task-drawer');
    markSelection();
    body.replaceChildren();
    if (restore && trigger?.isConnected) trigger.focus({preventScroll:true});
  }

  async function openSource(source, trigger, cursor = null, restoreKey = null) {
    const task = state.task, revision = ++state.drawerRevision;
    state.overlay = {source, trigger, cursor};
    state.selected = null;
    markSelection();
    showDrawer('sourceDetail');
    try {
      const data = await request('task_memory_records', {
        ...recordParams(), order:'graph', source_key:source.key, cursor,
      });
      if (revision !== state.drawerRevision || state.task !== task) return;
      const meta = region('task-metadata');
      meta.append(sourceLabel(source), node('span', state.detailQuery
        ? () => `${text('sourceMatches')()} ${data.memory_count}` : count(data.memory_count, 'memory')));
      body.replaceChildren(meta);
      for (const item of data.items) body.append(recordCard(item, state.detailQuery,
        control => openRecord(item.record_key, control), {withSource:false}));
      body.append(pager(data, next => openSource(source, trigger, next)));
      if (restoreKey) {
        [...body.querySelectorAll('[data-record]')].find(el => el.dataset.record === restoreKey)?.focus();
      }
    } catch (error) {
      if (revision === state.drawerRevision) message(body, failure(error), () => openSource(source, trigger));
    }
  }

  async function openRecord(key, trigger) {
    const task = state.task, revision = ++state.drawerRevision;
    const from = state.overlay?.source && drawer.contains(trigger) ? state.overlay : null;
    state.overlay = from || {trigger};
    state.selected = key;
    markSelection();
    showDrawer('memoryDetail', from && (() => openSource(from.source, from.trigger, from.cursor, key)));
    try {
      const item = await request('task_memory_record', {
        task_id:task, record_key:key,
        ...(state.taskSpace ? {space:state.taskSpace} : {}),
      });
      if (revision !== state.drawerRevision || state.task !== task) return;
      const meta = region('task-metadata');
      meta.append(sourceLabel(item.source), node('span', () => `${text('saved')()}: ${date(item.ingested_at)()}`));
      const frame = region('task-record-detail', 'article');
      const content = node('p', undefined, 'task-body');
      const opening = recordOpening(item.content);
      content.append(node('strong', opening || text('noText')), item.content.slice(opening.length));
      frame.append(meta, content);
      body.replaceChildren(frame);
    } catch (error) {
      if (revision === state.drawerRevision) message(body, failure(error));
    }
  }

  $('close-task-drawer').onclick = () => closeDrawer();
  document.addEventListener('click', event => {
    const path = event.composedPath();
    if (drawer.hidden || path.includes(drawer)) return;
    // Keep the native dropdown anchored until the user applies a source.
    if (path.includes(sourceSelect)) return;
    if (path.includes(root) && event.target.closest('.task-node, .task-source')) return;
    closeDrawer(false);
  });
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || drawer.hidden || document.querySelector('dialog[open]')) return;
    if (event.target === sourceSelect) return;
    event.preventDefault();
    closeDrawer();
  });
  function deactivate() {
    state.active = false;
    ++state.revision;
    clearTimeout(state.filterTimer);
    graphObserver.disconnect();
    closeDrawer(false);
    root.replaceChildren();
  }
  window.addEventListener('portal-session-expired', deactivate);
  window.addEventListener('portal-memory-view', ({detail}) => {
    if (detail.view !== 'tasks') {
      if (state.active) deactivate();
      return;
    }
    if (state.active) return;
    state.active = true;
    state.task = null;
    state.listCursor = {};
    renderHome();
  });
  if (new URLSearchParams(location.search).get('tab') === 'tasks') void switchTab('tasks');
})();
