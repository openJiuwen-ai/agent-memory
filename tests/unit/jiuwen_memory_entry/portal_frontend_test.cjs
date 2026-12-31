// Portal 页面状态回归：不依赖浏览器，用最小 DOM/HTTP 替身执行 index.html 内联脚本。
// 覆盖配置草稿与预览、最新详情、概览错误、导出重新鉴权和批量遗忘部分失败。
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const htmlPath = process.argv[2] || path.resolve(__dirname, '../../../jiuwen_memory_entry/portal/index.html');
const html = fs.readFileSync(htmlPath, 'utf8');
const source = html.match(/<script>([\s\S]*?)<\/script>/)[1];
assert.match(html, /id="agent-profile-radar"/);
assert.match(html, /id="agent-profile-manual"/);
for (const dimension of ["development", "testing", "data", "research", "office", "multimodal"]) {
  assert.match(source, new RegExp("\\['" + dimension + "','axis"));
}
assert.match(source, /agent_profile_score_override/);
assert.match(source, /latestProfileSamples/);
assert.doesNotMatch(html, /id="tab-search"/);
assert.doesNotMatch(html, /id="agent-import-readers"/);
assert.doesNotMatch(html, /id="(?:open-add|add-fields|new-memory-agent|new-memory-project)"/);
assert.doesNotMatch(source, /openAdd|request\('add'/);
assert.doesNotMatch(html, /data-i18n="(?:addMemory|memoryGuideAdd)"/);
assert.doesNotMatch(html, /或添加一条记忆|or add a memory/);
assert.doesNotMatch(html, /id="semantic-search"/);
assert.match(html, /id="mode-semantic"/);
assert.match(html, /id="tab-overview" class="active"[^>]*aria-selected="true"/);
assert.match(html, /id="agent-import-tasks"[^>]*role="status"[^>]*aria-live="polite"/);
assert.match(html, /id="agent-launcher-dialog"/);
assert.match(source, /action === 'set_launcher'/);
assert.match(source, /client\.launcher_supported/);
assert.doesNotMatch(source, /\['codex', 'dsh', 'hermes'\]\.includes\(client\.host\)/);
assert.match(html, /Windows 本地导入目录、SQLite 数据库及其附属文件的权限/);
assert.match(html, /确认这些路径是普通目录或文件且不是链接/);
assert.match(html, /若仍提示存储异常，请重启 Local 服务后再试。/);
assert.match(html, /permissions of the Windows local import directories and the SQLite database and its sidecar files/);
assert.match(html, /regular directories or files without links/);
assert.match(html, /if the storage error persists, restart the Local service and try again\./);
assert.match(html, /id="memories"[^>]* hidden>/);
assert.doesNotMatch(html, /id="(?:breadcrumb-current|data-sources|connection-state|connection-dot)"/);
assert.doesNotMatch(html, /id="(?:settings-runtime|instance-info|settings-instance-hint)"/);
assert.match(html, /<img class="overview-emblem"[^>]*src="\/portal\/assets\/overview-emblem\.png"/);
assert.doesNotMatch(html, /data:image\/[^,]*;base64,/i);
assert.ok(html.includes('grid-template-columns:repeat(var(--activity-day-count),minmax(var(--bar-min),1fr))'), 'bars and date axis must share the daily column grid');
assert.ok(html.includes('min-width:max(100%, calc(var(--activity-day-count) * (var(--bar-min) + var(--bar-gap)) - var(--bar-gap) + 4px))'), 'plot width must scale with displayed days');
assert.ok(html.includes('.activity-panel[data-range="365"] .activity-plot-wrap { --bar-gap:0px; --bar-min:3px;'), 'year view must reserve readable bar width and scroll when needed');
assert.ok(html.includes('.activity-tick.month-tick:last-child { overflow:visible; }'), 'trailing month tick must not clip its label');
assert.ok(html.includes('.activity-tick.month-tick:not(:last-child) > span { visibility:hidden; }'), 'narrow month hiding must spare the trailing month label');
assert.ok(html.includes('.activity-tick.month-tick:last-child > span { position:absolute; right:0; top:0; }'), 'narrow trailing month label must align to the right edge');

class Element {
  constructor(tag = 'div') {
    this.tag = tag; this.children = []; this.value = ''; this.hidden = false;
    this.disabled = false; this.events = {}; this.dataset = {}; this.style = {
      setProperty(name, value) { this[name] = value; },
    };
    this.classList = {toggle() {}, add() {}, remove() {}}; this._text = ''; this.className = '';
  }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map(x => x.textContent ?? x).join(''); }
  append(...children) { this.children.push(...children); }
  add(child) { this.append(child); }
  replaceChildren(...children) { this._text = ''; this.children = children; }
  contains(child) { return this === child || this.children.some(el => el.contains?.(child)); }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  querySelectorAll(selector) {
    const selectors = {
      'details[open]': child => child.tag === 'details' && child.open,
      '[data-batch-control]': child => child.getAttribute('data-batch-control') !== null,
      '[data-record]': child => child.dataset?.record !== undefined,
      '[data-source-group]': child => child.dataset?.sourceGroup !== undefined,
      '.task-graph-group': child => child.className === 'task-graph-group',
      'button': child => child.tag === 'button',
      'code': child => child.tag === 'code',
      'input': child => child.tag === 'input',
      'input:checked': child => child.tag === 'input' && child.checked,
    };
    const matches = selectors[selector];
    assert.ok(matches, selector);
    return this.children.filter(child => child instanceof Element).flatMap(child => [
      ...(matches(child) ? [child] : []),
      ...child.querySelectorAll(selector),
    ]);
  }
  replaceWith(child) { this.replacement = child; }
  addEventListener(name, fn) {
    const existing = this.events[name];
    this.events[name] = existing ? (...args) => { existing(...args); fn(...args); } : fn;
  }
  dispatchEvent(event) { this.events[event.type]?.(event); }
  setAttribute(name, value) { this[name] = value; }
  getAttribute(name) { return this[name] ?? null; }
  getBoundingClientRect() { return {left:0,top:0,bottom:20,width:20}; }
  focus() {}
  showModal() { this.open = true; }
  close() { this.open = false; }
  get options() { return this.children; }
  get childElementCount() { return this.children.length; }
}
const response = (data, ok = true, status = ok ? 200 : 400) => ({
  ok, status, json: async () => data,
});
const field = (base, saved = null, hasOverride = false) => ({
  key: 'llm.default.params.llm_model', base:String(base), saved:saved===null?null:String(saved), has_override: hasOverride,
  effective_known: false, requires_reassembly: true, writable: true, consumers: [], options: [],
});
const modelField = (key, base, extra = {}) => ({
  key, base, saved: null, has_override: false, effective_known: true,
  requires_reassembly: false, writable: true, consumers: [], options: [], ...extra,
});
const modelFields = () => [
  modelField('llm.default.target', 'openai', {options: ['openai', 'dashscope', 'echo']}),
  modelField('llm.default.params.llm_model', 'base-model'),
  modelField('llm.default.params.llm_base_url', 'https://saved.invalid/v1'),
  modelField('llm.default.params.llm_api_key', null, {secret: true, configured: true}),
  modelField('llm.alt.params.llm_model', 'other-base'),
  modelField('llm.custom.target', 'custom', {writable: false, options: ['custom']}),
];
const unit = content => ({
  id:'r',scope:{agent:'agent'},segments:[{content}],temporal:{},tier:'episodic',
  system_metadata:{source_app:'app',agent_label:'agent'},
});
function memoryStorage() {
  const values = new Map();
  return {getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, value)};
}
// Drop outstanding page timers when the suite closes, including ten-second notices.
const pageTimeouts = new Set();
const pageTimers = {
  setTimeout(...args) {
    const handle = setTimeout(...args);
    pageTimeouts.add(handle);
    return handle;
  },
  clearTimeout,
};
function setup(handler, listHandler, {
  bootstrap, bootstrapStatus=200, hash=bootstrap?'#access=grant':'', onHeaders,
  history={state:null,replaceState(state){this.state=state;}},
  profileHandler=async () => response({available:false}),
  dreamingHandler=async () => response({jobs: [], changes: []}),
  storage=memoryStorage(), timers=pageTimers,
} = {}) {
  const copied=[];
  const windowEvents = {};
  let reloads = 0;
  const window = {addEventListener(name, handler) { windowEvents[name] = handler; },
    dispatchEvent(event) { windowEvents[event.type]?.(event); }};
  window.self = window.top = window;
  const nodes = new Map();
  const get = id => { if (!nodes.has(id)) nodes.set(id, new Element()); return nodes.get(id); };
  for (const id of ['source', 'search-source', 'agent', 'project', 'tier', 'memory-class']) get(id).value = '*';
  get('lifecycle').value = 'active';
  for (const [tag, id] of html.matchAll(/<[^>]+ id="([^"]+)"[^>]*>/g)) {
    for (const [, marker, key] of tag.matchAll(/ (data-i18n(?:-label|-placeholder)?)="(\w+)"/g)) {
      get(id).setAttribute(marker, key);
    }
  }
  const document = {
    documentElement: new Element('html'),
    getElementById: get, createElement: tag => new Element(tag), createElementNS: (_ns, tag) => new Element(tag),
    querySelector: () => null, addEventListener() {},
    querySelectorAll(selector) {
      if (!/^\[data-(i18n(-label|-placeholder)?|localized)\]$/.test(selector)) return [];
      const marker = selector.slice(1, -1);
      const matches = [];
      function collect(el) {
        if (el.getAttribute(marker) !== null) matches.push(el);
        el.children.filter(child => child instanceof Element).forEach(collect);
      }
      nodes.forEach(collect);
      return matches;
    },
  };
  const context = vm.createContext({
    window, Event, CustomEvent: class extends Event {constructor(type,options){super(type);this.detail=options?.detail;}},
    location: {hash,pathname:"/portal/",search:"",reload() { reloads++; }},
    Blob,URL,URLSearchParams,history,
    document, localStorage: storage,
    setInterval: () => 0, ...timers, ResizeObserver: class { observe() {} disconnect() {} },
    navigator: {clipboard: {writeText: async text => {copied.push(text);}}},
    Option: function (text, value) { const el = new Element('option'); el.textContent = text; el.value = value; return el; },
    fetch: async (url, args) => {
      if (url === '/portal/api/bootstrap' && bootstrap) {
        assert.deepEqual(JSON.parse(args.body), {token:'grant', embedded:false});
        return response(bootstrap, bootstrapStatus===200, bootstrapStatus);
      }
      assert.match(url, /^\/v1\//);
      onHeaders?.(args.headers);
      const action = url.split('/').pop();
      if (action === 'dreaming_activity') return dreamingHandler(action);
      if (action.startsWith('profile_summary')) {
        return profileHandler(action, JSON.parse(args.body));
      }
      if (action === 'list' && listHandler) {
        const {offset,limit,extensions}=JSON.parse(args.body);
        return listHandler({offset,limit,...extensions.personal});
      }
      if (action === 'list') return response({items: [], count: 0, snapshot: 's', sources: [],
        lifecycle_counts: {active:0,superseded:0,forgotten:0,archived:0},
        add_context: {agent:'rail-agent',agent_locked:true}});
      return handler(action, JSON.parse(args.body));
    },
  });
  vm.runInContext(source, context);
  return {nodes, get, copied, document, run: code => vm.runInContext(code, context),
    dispatchWindow: name => windowEvents[name]?.(), get reloads() { return reloads; }};
}

async function noticesExpireAndConfigurationRecoveryClearsErrors() {
  const scheduled = new Map();
  const timers = {
    setTimeout(callback, ms) { scheduled.set(callback, ms); return callback; },
    clearTimeout(timer) { scheduled.delete(timer); },
  };
  let rejectSave = true;
  const page = setup(async action => {
    if (action === 'save_config') return rejectSave
      ? response({message:'temporary failure'}, false, 500) : response({applied:true});
    return response({available:true, version:1, apply_state:'applied', fields:[field(0.2)]});
  }, undefined, {timers});
  page.run("notice('old error',true)");
  const old = [...scheduled.keys()].at(-1);
  page.run("notice('new result')");
  assert.equal(scheduled.has(old), false, 'replacement cancels the previous expiry');
  const latest = [...scheduled.keys()].at(-1);
  assert.equal(scheduled.get(latest), 10000, 'feedback expires after ten seconds');
  latest();
  assert.equal(page.get('notice').textContent, '', 'expiry clears the feedback');
  page.run("notice('save failed',true)");
  await page.run("loadSettings('saved',{refreshInstances:false})");
  assert.equal(page.get('notice').textContent, '', 'successful recovery clears stale errors');
  assert.equal(scheduled.size, 0, 'clearing feedback cancels its expiry');
  page.run("drafts.set('llm.default.params.llm_model','new-model'); $('preview').onclick()");
  await page.get('save').onclick();
  assert.match(page.get('notice').textContent, /保存失败/, 'failed saves show feedback');
  rejectSave = false;
  page.get('preview').onclick();
  await page.get('save').onclick();
  assert.equal(page.get('notice').textContent, '', 'successful save removes the previous error');
  assert.match(page.get('diff').textContent, /已保存并应用/, 'success remains visible in the preview');
  page.run("notice('another error',true)");
  [...scheduled.keys()].at(-1)();
  assert.equal(page.get('notice').textContent, '', 'error feedback also expires');
}

async function ordinaryPortalsDoNotOfferAgentProfiles() {
  assert.match(html, /id="topic-agent-profile"[^>]* hidden/);
  for (const bootstrap of [undefined, {session_token:'shared',shared:true,experience_bound:true}]) {
    const actions = [], types = [];
    const page = setup(async action => { actions.push(action); throw Error(action); }, async body => {
      types.push(body.memory_type);
      return response({items:[],count:0,snapshot:'s',sources:[],lifecycle_counts:{active:0}});
    }, {bootstrap});
    await page.run('browserReady');
    assert.equal(page.get('topic-agent-profile').hidden, true);
    await page.run("switchTab('agent_profile')");
    assert.equal(page.run('activeTab'), 'memories');
    assert.equal(page.get('agent-profile-dashboard').hidden, true);
    assert.ok(!types.includes('agent_capability'));
    assert.ok(!actions.some(action => action.startsWith('agent_profile_')));
    await page.run("switchTab('profile')");
    assert.equal(page.run('activeTab'), 'profile');
  }
}

async function agentProfileReadsPersistedCapabilityTarget() {
  const targetAgent = 'call_' + 'a'.repeat(32);
  const sample = {
    id: 'profile-sample', scope: {org:'local',space:'test',user:'',agent:'autoswarm-agent'},
    segments: [{content:'Task: Implement and verify a small Python helper.'}],
    temporal: {t_ingest:'2026-12-21T15:52:52Z'}, tier:'semantic', lifecycle:'active', tags:[],
    system_metadata: {
      memory_type:'agent_capability', capability_target:targetAgent,
      project:'test', source_app:'autoswarm',
    },
    user_metadata: {
      dimension:'development', score:5, accepted:true, task_id:targetAgent,
      review_version:1, provider:'claude-code', outcome:'completed',
    },
  };
  const page = setup(async action => {
    if (action === 'agent_profile_score_overrides') return response({overrides:{}});
    throw Error(action);
  }, async () => response({items:[sample],count:1,snapshot:'profile-snapshot',sources:[],
    lifecycle_counts:{active:1,superseded:0,forgotten:0,archived:0}}),
    {bootstrap:{session_token:'autoswarm',agent_profile_enabled:true}});
  await page.run('browserReady');
  assert.equal(page.get('topic-agent-profile').hidden, false);
  await page.run("switchTab('agent_profile')");
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(page.get('agent-profile-agent').value, targetAgent);
  assert.equal(page.get('agent-profile-agent').children[0].textContent, 'Claude Code');
  assert.match(page.get('agent-profile-agent').title, new RegExp(targetAgent));
  assert.equal(page.run("profileAgentName('test', {provider:'jiuwen'})"), 'JiuwenSwarm');
  assert.equal(page.run("profileAgentName('test', {provider:'kimi'})"), 'Kimi Code');
  assert.equal(page.run("profileAgentName('legacy', {})"), 'legacy');
  assert.match(html, /\.agent-profile-radar\s*\{[^}]*width:100%;[^}]*height:auto;[^}]*aspect-ratio:320 \/ 290/);
  assert.equal(page.get('agent-profile-status').textContent, '');
  assert.ok(page.get('agent-profile-radar').children.length > 0);
  assert.match(page.get('agent-profile-dimensions').textContent, /5\.0/);
}

async function memoryPagesFollowVisibleEdgesDuringImports() {
  const calls = [];
  const scope = {org:'o',space:'s',user:'u',agent:'agent',session:'chat'};
  const records = Array.from({length:43}, (_,i)=>({
    ...unit('Note '+i), id:String(i).padStart(3,'0'), scope, lifecycle:'active', tags:[],
  }));
  let fail = null;
  const page = setup(async () => response({}), async body => {
    if(body.include_lifecycle_counts)return response({items:[], count:0, sources:[], lifecycle_counts:{}});
    calls.push(body);
    if(fail)return response(fail,false,409);
    const {limit,page_anchor:anchor}=body;
    assert.equal(body.offset,0);
    assert.equal(body.lifecycle,'active');
    if(anchor)assert.equal(body.snapshot,undefined);
    else assert.equal(body.snapshot,null);
    const at=key=>records.findIndex(record=>record.id===key[5]);
    const end=anchor?.before?at(anchor.before):records.length;
    const start=anchor?.after?at(anchor.after)+1:anchor?.before?Math.max(0,end-limit):0;
    return response({items:records.slice(start,Math.min(end,start+limit)),count:records.length,
      offset:start,snapshot:String(records.length),sources:['app']});
  });
  await page.run("switchTab('memories')");
  const get=page.get;
  const click=id=>get(id).onclick();
  const key=id=>['o','s','u','agent','chat',id];
  const insert=id=>records.unshift({...records[0],id});
  insert('!1');
  await click('next');
  assert.deepEqual(calls.at(-1).page_anchor,{after:key('019')});
  assert.equal(get('page-info').textContent,'第 2 / 3 页');
  assert.equal(get('page-update').hidden,false);
  assert.equal(get('notice').textContent,'');
  insert('!0');
  await click('next');
  assert.deepEqual(calls.at(-1).page_anchor,{after:key('039')});
  assert.equal(get('page-info').textContent,'第 3 / 3 页');
  assert.equal(get('next').disabled,true);
  await click('previous');
  assert.deepEqual(calls.at(-1).page_anchor,{before:key('040')});
  assert.equal(get('page-update').hidden,true);
  await click('previous');
  await click('previous');
  assert.equal(get('page-info').textContent,'第 1 / 3 页');
  assert.equal(get('previous').disabled,true);
  assert.equal(get('next').disabled,false);
  insert('!!');
  await click('next');
  await click('page-start');
  assert.equal(calls.at(-1).page_anchor,undefined);
  assert.equal(get('page-info').textContent,'第 1 / 3 页');
  assert.equal(get('page-update').hidden,true);
  fail={error:'ConflictError',message:'resource conflict'};
  await click('next');
  assert.match(get('memory-list').textContent,/暂时无法获取完整/);
  assert.equal(get('notice').textContent,'');
  fail={error:'RelocationInProgressError',message:'memory relocation in progress'};
  await get('memory-list').children[0].children[2].onclick();
  assert.match(get('memory-list').textContent,/memory relocation in progress/);
  fail=null;
  await get('memory-list').children[0].children[2].onclick();
  assert.equal(get('memory-pager').hidden,false);
  assert.equal(get('notice').textContent,'');
}

async function memoryPagerShowsPageNumbers() {
  const records = Array.from({length:27}, (_,i)=>({
    ...unit('Note '+i), id:String(i).padStart(3,'0'),
    scope:{org:'o',space:'s',user:'u',agent:'agent',session:'chat'}, lifecycle:'active', tags:[],
  }));
  const page = setup(async () => response({}), async ({limit,page_anchor:anchor}) => {
    const at = id => records.findIndex(record => record.id === id);
    const start = anchor?.after ? at(anchor.after[5]) + 1
      : anchor?.before ? Math.max(0, at(anchor.before[5]) - limit) : 0;
    return response({items:records.slice(start,start+limit), count:records.length, offset:start,
      snapshot:'27', sources:['app']});
  });
  await page.run("switchTab('memories')");
  const get = page.get;
  assert.equal(get('page-info').textContent,'第 1 / 2 页',
    'pager must show the current page and total pages on the first page');
  await get('next').onclick();
  assert.equal(get('page-info').textContent,'第 2 / 2 页',
    'pager must show the page number instead of the item range and memory count');
  get('language-toggle').onclick();
  assert.equal(get('page-info').textContent,'Page 2 of 2',
    'page numbers must follow the selected language');
}

async function memoryPagerStaysAlignedWhenBrowsedRecordsAreRemoved() {
  const records = Array.from({length:40}, (_,i)=>({
    ...unit('Note '+i), id:String(i).padStart(3,'0'),
    scope:{org:'o',space:'s',user:'u',agent:'agent',session:'chat'}, lifecycle:'active', tags:[],
  }));
  const page = setup(async () => response({}), async ({limit,page_anchor:anchor}) => {
    const at = id => records.findIndex(record => record.id === id);
    const end = anchor?.before ? at(anchor.before[5]) : records.length;
    let start = 0;
    if (anchor?.after) {
      start = at(anchor.after[5]) + 1;
      if (start === records.length) start = Math.max(0, records.length - limit);
    } else if (anchor?.before) {
      start = Math.max(0, end - limit);
    }
    return response({items:records.slice(start,Math.min(end,start+limit)), count:records.length, offset:start,
      snapshot:String(records.length), sources:['app']});
  });
  await page.run("switchTab('memories')");
  const get = page.get;
  assert.equal(get('page-info').textContent,'第 1 / 2 页');
  records.shift();
  await get('next').onclick();
  assert.equal(get('page-info').textContent,'第 2 / 2 页',
    'removing a browsed record must not turn the last page into page 1');
  assert.equal(get('next').disabled,true);
  assert.equal(get('previous').disabled,false);
  await get('previous').onclick();
  assert.equal(get('page-info').textContent,'第 1 / 2 页');
  assert.equal(get('previous').disabled,true);
  records.splice(19);
  await get('next').onclick();
  assert.equal(get('page-info').textContent,'第 1 / 1 页',
    'page number must be clamped when the list shrinks below the browsed page');
}

async function memoryPagerStaysOnLastPageWhenEarlierRecordIsInserted() {
  const records = Array.from({length:40}, (_,i)=>({
    ...unit('Note '+i), id:String(i).padStart(3,'0'),
    scope:{org:'o',space:'s',user:'u',agent:'agent',session:'chat'}, lifecycle:'active', tags:[],
  }));
  const page = setup(async () => response({}), async ({limit,page_anchor:anchor}) => {
    const at = id => records.findIndex(record => record.id === id);
    const start = anchor?.after ? at(anchor.after[5]) + 1 : 0;
    return response({items:records.slice(start,start+limit), count:records.length, offset:start,
      snapshot:String(records.length), sources:['app']});
  });
  await page.run("switchTab('memories')");
  const get = page.get;
  assert.equal(get('page-info').textContent,'第 1 / 2 页');
  records.unshift({...records[0], id:'!0'});
  await get('next').onclick();
  assert.equal(get('next').disabled,true);
  assert.equal(get('page-info').textContent,'第 3 / 3 页',
    'reaching the end after an earlier insertion must show the last page');
}

async function memoryPagerReturnsToFirstPageAfterUnviewedRecordsAreRemoved() {
  const records = Array.from({length:100}, (_,i)=>({
    ...unit('Note '+i), id:String(i).padStart(3,'0'),
    scope:{org:'o',space:'s',user:'u',agent:'agent',session:'chat'}, lifecycle:'active', tags:[],
  }));
  const page = setup(async () => response({}), async ({limit,page_anchor:anchor}) => {
    const at = id => records.findIndex(record => record.id === id);
    const end = anchor?.before ? at(anchor.before[5]) : records.length;
    let start = 0;
    if (anchor?.after) {
      start = at(anchor.after[5]) + 1;
      if (start === records.length) start = Math.max(0, records.length - limit);
    } else if (anchor?.before) {
      start = Math.max(0, end - limit);
    }
    return response({items:records.slice(start,Math.min(end,start+limit)), count:records.length, offset:start,
      snapshot:String(records.length), sources:['app']});
  });
  await page.run("switchTab('memories')");
  const get = page.get;
  await get('next').onclick();
  await get('next').onclick();
  assert.equal(get('page-info').textContent,'第 3 / 5 页');
  records.splice(0,30);
  await get('previous').onclick();
  assert.equal(get('page-info').textContent,'第 1 / 4 页',
    'returning to the head after earlier records were removed must show page 1');
  assert.equal(get('previous').disabled,true);
  assert.equal(get('next').disabled,false);
}

async function memoryPagerKeepsLastPageDisabledWhileAdvancingAfterPrefixRemoval() {
  const records = Array.from({length:100}, (_,i)=>({
    ...unit('Note '+i), id:String(i).padStart(3,'0'),
    scope:{org:'o',space:'s',user:'u',agent:'agent',session:'chat'}, lifecycle:'active', tags:[],
  }));
  const page = setup(async () => response({}), async ({limit,page_anchor:anchor}) => {
    const at = id => records.findIndex(record => record.id === id);
    const start = anchor?.after ? at(anchor.after[5]) + 1 : 0;
    return response({items:records.slice(start,start+limit), count:records.length, offset:start,
      snapshot:String(records.length), sources:['app']});
  });
  await page.run("switchTab('memories')");
  const get = page.get;
  await get('next').onclick();
  await get('next').onclick();
  assert.equal(get('page-info').textContent,'第 3 / 5 页');
  records.splice(0,30);
  await get('next').onclick();
  assert.equal(get('page-info').textContent,'第 3 / 4 页',
    'an interior page must not be labeled as the last page while next is enabled');
  assert.equal(get('previous').disabled,false);
  assert.equal(get('next').disabled,false);
  await get('next').onclick();
  assert.equal(get('page-info').textContent,'第 4 / 4 页');
  assert.equal(get('next').disabled,true);
}

async function memoryPagerRealignsPreviousPageAfterEarlierInsertions() {
  const records = Array.from({length:40}, (_,i)=>({
    ...unit('Note '+i), id:String(i).padStart(3,'0'),
    scope:{org:'o',space:'s',user:'u',agent:'agent',session:'chat'}, lifecycle:'active', tags:[],
  }));
  const page = setup(async () => response({}), async ({limit,page_anchor:anchor}) => {
    const at = id => records.findIndex(record => record.id === id);
    const end = anchor?.before ? at(anchor.before[5]) : records.length;
    let start = 0;
    if (anchor?.after) {
      start = at(anchor.after[5]) + 1;
      if (start === records.length) start = Math.max(0, records.length - limit);
    } else if (anchor?.before) {
      start = Math.max(0, end - limit);
    }
    return response({items:records.slice(start,Math.min(end,start+limit)), count:records.length, offset:start,
      snapshot:String(records.length), sources:['app']});
  });
  await page.run("switchTab('memories')");
  const get = page.get;
  await get('next').onclick();
  assert.equal(get('page-info').textContent,'第 2 / 2 页');
  records.unshift(...Array.from({length:10}, (_,i)=>({...records[0], id:'!'+String(i).padStart(2,'0')})));
  await get('previous').onclick();
  assert.equal(get('page-info').textContent,'第 2 / 3 页',
    'an interior page must not be labeled as the first page while previous is enabled');
  assert.equal(get('previous').disabled,false);
  assert.equal(get('next').disabled,false);
  await get('previous').onclick();
  assert.equal(get('page-info').textContent,'第 1 / 3 页');
  assert.equal(get('previous').disabled,true);
  assert.equal(get('next').disabled,false);
}

async function memoryPagerShowsIntermediatePageWhenTwoPageListHasInteriorWindow() {
  const records = Array.from({length:50}, (_,i)=>({
    ...unit('Note '+i), id:String(i).padStart(3,'0'),
    scope:{org:'o',space:'s',user:'u',agent:'agent',session:'chat'}, lifecycle:'active', tags:[],
  }));
  const page = setup(async () => response({}), async ({limit,page_anchor:anchor}) => {
    const at = id => records.findIndex(record => record.id === id);
    const start = anchor?.after ? at(anchor.after[5]) + 1 : 0;
    return response({items:records.slice(start,start+limit), count:records.length, offset:start,
      snapshot:String(records.length), sources:['app']});
  });
  await page.run("switchTab('memories')");
  const get = page.get;
  assert.equal(get('page-info').textContent,'第 1 / 3 页');
  records.splice(45);
  records.splice(0,10);
  await get('next').onclick();
  assert.equal(get('page-info').textContent,'第 2 / 3 页',
    'an interior window in a two-page list needs a distinct middle page');
  assert.equal(get('previous').disabled,false);
  assert.equal(get('next').disabled,false);
  await get('next').onclick();
  assert.equal(get('page-info').textContent,'第 2 / 2 页');
  assert.equal(get('next').disabled,true);
}

async function memoryPagerShowsLastPageForPartialTailOfSinglePageList() {
  const records = Array.from({length:40}, (_,i)=>({
    ...unit('Note '+i), id:String(i).padStart(3,'0'),
    scope:{org:'o',space:'s',user:'u',agent:'agent',session:'chat'}, lifecycle:'active', tags:[],
  }));
  const page = setup(async () => response({}), async ({limit,page_anchor:anchor}) => {
    const at = id => records.findIndex(record => record.id === id);
    const start = anchor?.after ? at(anchor.after[5]) + 1 : 0;
    return response({items:records.slice(start,start+limit), count:records.length, offset:start,
      snapshot:String(records.length), sources:['app']});
  });
  await page.run("switchTab('memories')");
  const get = page.get;
  records.splice(1,18);
  records.splice(-2);
  await get('next').onclick();
  assert.equal(records.length,20);
  assert.equal(get('page-info').textContent,'第 2 / 2 页',
    'a partial tail with earlier records must not be labeled as the first page');
  assert.equal(get('previous').disabled,false);
  assert.equal(get('next').disabled,true);
}

async function taskMemoryKeepsSourceAndOpeningConsistent() {
  const calls = [];
  const history = {state:null,replaceState(state){this.state=state;}};
  const task = {task_id:'task', title:'Calculator', description:'', state:'open'};
  const source = {key:'DSH', label:'DSH', count:1};
  const content = `Implementation notes. ${'Details. '.repeat(20)}scientific notation`;
  const record = {
    record_key:'record', source, opening:content.slice(0,75), excerpt:'...scientific notation',
    task_id:task.task_id, task_title:task.title,
  };
  let vanished = false;
  let empty = false;
  const collection = (items, next_cursor = null) => ({
    items, count:items.length, start:0, next_cursor,
  });
  const handler = async (action, args) => {
    calls.push([action,args]);
    if (action === 'task_memory_catalog') return response({
      available:true, status_counts:{all:1, open:1, closed:0}, memory_count:1,
      tasks:collection(args.query ? [] : [{...task, memory_count:1, sources:[]}]),
      record_hits:collection(args.query ? [record] : []),
    });
    if (action === 'task_memory_record') return response({...record,content});
    if (vanished && args.cursor) return response({},false,409);
    const options = vanished ? [] : [source];
    return response({
      task, source_options:options, source_facets:[],
      source_count:0, memory_count:0, ...collection([], empty ? null : 'next'),
    });
  };
  const page = setup(handler, undefined, {history,bootstrap:{session_token:'task-tab'}});
  await page.run('browserReady');
  const reloaded = setup(handler, undefined, {history});
  await reloaded.run('browserReady');
  assert.equal(reloaded.run('portalSession'), 'task-tab');
  assert.equal(reloaded.run('experienceBound'), false);

  const script = fs.readFileSync(path.join(path.dirname(htmlPath),'task_memory.js'),'utf8');
  page.run(script.replace(/\}\)\(\);\s*$/, `
    window.taskTest = {state, openTask, loadRecords, recordCard, openRecord, recordOpening, statusBadge,
      source:()=>sourceSelect};
  })();`));
  const completedBadge = page.run("window.taskTest.statusBadge('closed')");
  assert.match(completedBadge.className, /\bgreen\b/);
  assert.match(completedBadge.textContent, /已完成|Completed/);
  assert.doesNotMatch(page.run("window.taskTest.statusBadge('open')").className, /\bgreen\b/);
  page.run("window.dispatchEvent(new CustomEvent('portal-memory-view',{detail:{view:'tasks'}}))");
  const flush = () => new Promise(resolve => setImmediate(resolve));
  await flush();
  await page.run("window.taskTest.openTask('task')");
  await flush();
  page.run("window.taskTest.state.source = 'DSH'");
  await page.run('window.taskTest.loadRecords()');
  assert.equal(calls.at(-1)[1].source_key,'DSH');
  vanished = empty = true;
  page.run("window.taskTest.state.detailCursor = 'next'");
  const start = calls.length;
  await page.run('window.taskTest.loadRecords()');
  assert.deepEqual(calls.slice(start).map(([,args]) => [args.source_key,args.cursor]), [
    ['DSH','next'], ['DSH',undefined], [undefined,undefined],
  ]);
  assert.equal(page.run('window.taskTest.source().selectedIndex'),0);
  assert.match(page.get('task-record-count').textContent,/0.*0/);

  const card = page.run(`window.taskTest.recordCard(${JSON.stringify(record)},'scientific notation',()=>{},{
    withSource:false,taskTitle:'Calculator'
  })`);
  assert.equal(card.children[0].textContent,'Implementation notes.');
  assert.equal(card.children[1].children.find(child=>child.tag==='mark').textContent,'scientific notation');
  assert.match(card.textContent,/Calculator/);
  assert.equal(page.run(`window.taskTest.recordOpening(${JSON.stringify(content)})`),card.children[0].textContent);
}

async function taskMemoryCopiesOnlyTheSelectedTaskId() {
  const tasks = ['a','b'].map(key => ({
    task_id:key.repeat(64), title:'月末对账', state:'open', space:'finance',
  }));
  const empty = {items:[], count:0, start:0};
  const page = setup((action, args) => {
    if (action === 'task_memory_catalog') return response({
      available:true, status_counts:{all:2, open:2, closed:0},
      tasks:{...empty, items:tasks, count:2}, record_hits:empty,
    });
    assert.equal(action, 'task_memory_records');
    return response({
      task:tasks.find(task => task.task_id === args.task_id), source_options:[],
      source_count:0, memory_count:0, ...empty,
    });
  });
  await page.run('browserReady');
  page.run(fs.readFileSync(path.join(path.dirname(htmlPath),'task_memory.js'),'utf8'));
  const flush = () => new Promise(resolve => setImmediate(resolve));
  await page.run("switchTab('tasks')");
  await flush();
  const buttons = page.get('tasks').querySelectorAll('button');
  buttons.filter(item => item.textContent === '查看详情')[1].onclick();
  await flush();

  const summary = page.get('task-summary');
  const copy = summary.querySelector('button');
  assert.equal(summary.querySelector('code')?.textContent, tasks[1].task_id);
  await copy.onclick();
  assert.deepEqual(page.copied, [tasks[1].task_id]);
  assert.match(page.get('notice').textContent, /已复制/);

  const clipboard = page.run('navigator.clipboard');
  clipboard.writeText = async () => { throw new Error('denied'); };
  await copy.onclick();
  assert.match(page.get('notice').textContent, /手动复制/);
  assert.equal(summary.querySelector('code').textContent, tasks[1].task_id);
  page.get('language-toggle').onclick();
  assert.equal(copy.textContent, 'Copy task ID');
  assert.match(page.get('notice').textContent, /manually/);

  let finish;
  clipboard.writeText = () => new Promise(resolve => { finish = resolve; });
  const pending = copy.onclick();
  page.get('tasks').querySelectorAll('button').find(item => item.textContent === 'Back').onclick();
  assert.equal(page.get('notice').textContent, '', 'a copy notice belongs to just one task');
  finish();
  await pending;
  assert.equal(page.get('notice').textContent, '', 'ignore late clipboard feedback after leaving');
}

async function taskMemoryKeepsSearchAvailableAtBudgetLimit() {
  const calls = [];
  const taskId = 'a'.repeat(64);
  const task = {task_id:taskId, title:'Calculator', description:'', state:'open'};
  const empty = {items:[], count:0, start:0};
  const page = setup((action, args) => {
    assert.equal(action, 'task_memory_catalog');
    calls.push(args);
    const reason = !args.query ? 'catalog_budget_exceeded' :
      (args.search_records && args.query !== taskId ? 'record_search_budget_exceeded' : null);
    return response({
      available:true, reason, status_counts:reason === 'catalog_budget_exceeded' ? null : {all:1},
      tasks:args.query ? {...empty, items:[task], count:1} : empty, record_hits:empty,
    });
  });
  await page.run('browserReady');
  page.run(fs.readFileSync(path.join(path.dirname(htmlPath),'task_memory.js'),'utf8'));
  page.run("window.dispatchEvent(new CustomEvent('portal-memory-view',{detail:{view:'tasks'}}))");
  const flush = () => new Promise(resolve => setImmediate(resolve));
  await flush();
  const panel = page.get('tasks').children[0];
  const [form, results] = panel.children.slice(2);
  const [input, submit] = form.children;
  assert.match(results.textContent, /完整任务 ID/);
  assert.equal(results.children.length, 1, 'do not offer retry for a deterministic limit');
  assert.equal(input.disabled, false);
  assert.equal(submit.disabled, false);
  input.value = 'Calculator';
  input.oninput();
  await new Promise(resolve => setTimeout(resolve, 250));
  await flush();
  assert.equal(calls.at(-1).search_records, false);
  assert.match(results.textContent, /Calculator/);
  form.onsubmit({preventDefault() {}});
  await flush();
  assert.equal(calls.at(-1).search_records, true);
  assert.match(results.textContent, /正文搜索范围过大.*Calculator/);
  assert.doesNotMatch(results.textContent, /没有匹配结果|重试/);
  input.value = taskId;
  input.oninput();
  form.onsubmit({preventDefault() {}});
  await flush();
  assert.equal(calls.at(-1).query, taskId);
  assert.match(results.textContent, /Calculator/);
  assert.doesNotMatch(results.textContent, /范围过大|没有匹配结果/);
}

async function newLaunchReloadsExpiredDocument() {
  const page = setup(async () => response({}));
  await page.run('browserReady');
  page.run("expireSession(); location.hash = '#access=fresh-grant'");
  assert.equal(page.get('session-expired').hidden, false);
  page.dispatchWindow('hashchange');
  assert.equal(page.reloads, 1, 'a new launch grant must reload the expired document');
  page.run("location.hash = '#section'");
  page.dispatchWindow('hashchange');
  assert.equal(page.reloads, 1, 'ordinary hash changes must not reload the page');
}


async function languageSwitchKeepsFiltersAndResults() {
  const content = '用户原文';
  const source = '原始应用';
  const date = '2026-07-05T12:34:00Z';
  const record = {...unit(content), lifecycle:'active', temporal:{t_ingest:date},
    system_metadata:{source_app:source, memory_class:'constructor'}};
  let requests = 0;
  let searchFails = false;
  const page = setup(async action => {
    requests++;
    assert.equal(action, 'search');
    return searchFails ? response({message:'原始服务错误'}, false, 503) : response({
      items:[{scope:record.scope,item:{unit_id:record.id,content,score:0.75}}],
    });
  }, async () => {
    requests++;
    return response({items:[record],count:1,snapshot:'s',sources:[source],memory_classes:['constructor'],
      lifecycle_counts:{active:1,superseded:0,forgotten:0,archived:0}});
  });
  await page.run("switchTab('memories')");
  page.run("setFilterValue('source','原始应用'); $('memory-filter').value='关键词'");
  await page.run('loadMemories(true)');
  const row = page.get('memory-list').children[0];
  const select = row.children[0].children[0];
  select.checked = true;
  select.onchange();
  const toggle = page.get('language-toggle');
  assert.equal(page.document.documentElement.lang, 'zh-CN');
  assert.equal(toggle.textContent, 'English');
  const requestsBeforeSwitch = requests;
  toggle.onclick();
  assert.equal(page.document.documentElement.lang, 'en');
  assert.equal(page.document.title, 'Memory Management · agent_memory');
  assert.equal(toggle.textContent, '中文');
  assert.equal(page.get('memory-page-title').textContent, 'Memory Library');
  assert.equal(page.get('memory-filter')['aria-label'], 'Search memories');
  assert.equal(page.get('memory-filter').value, '关键词');
  assert.equal(page.get('source').value, source);
  assert.equal(page.get('source').options[0].textContent, 'All Apps');
  assert.equal(page.get('batch-count').textContent, '1 selected');
  assert.equal(select['aria-label'], 'Select 用户原文');
  assert.equal(page.get('memory-list').children[0], row);
  assert.equal(requests, requestsBeforeSwitch);
  const formatted = new Intl.DateTimeFormat('en', {
    year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false,
  }).format(new Date(date));
  assert.ok(row.textContent.includes(formatted));
  assert.ok(row.textContent.includes(source));
  assert.ok(row.textContent.includes('constructor'), 'custom class keys are displayed verbatim');

  page.run("setSearchMode('semantic'); $('top-k').value='10'");
  await page.run("$('search-form').onsubmit({preventDefault(){}})");
  assert.equal(page.get('search-count').textContent, 'Found 1 memory');
  const result = page.get('search-list').children[0];
  toggle.onclick();
  assert.equal(page.get('search-count').textContent, '找到 1 条记忆');
  assert.equal(page.get('search-list').children[0], result);
  assert.match(result.textContent, /用户原文.*范围内相关度 0\.750/);
  searchFails = true;
  await page.run("$('search-form').onsubmit({preventDefault(){}})");
  toggle.onclick();
  assert.equal(page.get('notice').textContent, 'Search failed: 原始服务错误');
}

async function collectiveClassLabelsUseRawFilterValues() {
  const classes = ['project_memory', 'team_memory', 'group_memory', 'agent_memory'];
  const requests = [];
  const page = setup(async action => { throw Error(action); }, async body => {
    requests.push(body);
    return response({items:[], count:0, snapshot:'s', memory_classes:classes});
  });
  await page.run("switchTab('memories')");
  const filter = page.get('memory-class');
  const labels = () => filter.options.slice(1).map(option => option.textContent);
  assert.deepEqual(labels(), ['项目记忆 · project_memory', '团队记忆 · team_memory',
    '群聊记忆 · group_memory', '智能体记忆 · agent_memory']);
  page.get('language-toggle').onclick();
  assert.deepEqual(labels(), ['Project Memory · project_memory', 'Team Memory · team_memory',
    'Group Memory · group_memory', 'Agent Memory · agent_memory']);
  filter.value = 'agent_memory';
  await page.run('loadMemories(true)');
  assert.equal(requests.at(-1).memory_class, 'agent_memory');
}

async function teamTopicShowsLandingAndLabelWithoutExtraFilters() {
  assert.match(html, /id="topic-team"[^>]*>团队记忆<\/button>/);
  assert.equal(/id="collective-(?:destination|label)"/.test(html), false);
  const team = {...unit('数据库变更由林舟负责评审'), lifecycle:'active', system_metadata:{
    collective_destination:'team', team:'db-review', memory_class:'team_memory',
    team_label:'member', shareable:true, md_title:'数据库评审分工',
  }};
  const agent = {...unit('先验证回滚快照'), id:'agent', lifecycle:'active', system_metadata:{
    collective_destination:'agent', agent_label:'发布专家', memory_class:'agent_memory',
  }};
  const recovered = {...unit('记录发布前检查结果'), id:'recovered', lifecycle:'active', system_metadata:{
    md_filename:'memory/team_memory/agents/agent/MEMORY.md', memory_class:'agent_memory',
  }};
  const soloProject = {...unit('单 Agent 项目正文'), id:'solo-project', system_metadata:{
    project:'default', memory_class:'long_term_memory', md_title:'单 Agent 项目标题',
  }};
  const collectiveProject = {...unit('群体项目正文'), id:'collective-project', system_metadata:{
    collective_destination:'project', project:'default', memory_class:'project_memory',
    md_title:'群体项目标题',
  }};
  const calls = [];
  const page = setup(async action => {
    assert.equal(action, 'get');
    return response(team);
  }, async body => {
    calls.push(body);
    const items = body.memory_class==='team_memory' ? [team] : [agent, recovered, soloProject, collectiveProject];
    return response({items, count:items.length, snapshot:'s'});
  });
  await page.run("switchTab('team')");
  assert.equal(page.get('topic-team').getAttribute('aria-pressed'), 'true');
  assert.equal(calls.at(-1).memory_class, 'team_memory');
  assert.equal(calls.at(-1).team_label, undefined);
  const row = page.get('memory-list').children[0];
  assert.match(row.textContent, /数据库评审分工/);
  assert.match(row.textContent, /团队 · db-review/);
  assert.match(row.textContent, /成员分工/);
  await page.run("selectMemory(rows.memories[0], 'memories')");
  assert.match(page.get('memory-detail').textContent, /已共享/);
  page.get('language-toggle').onclick();
  assert.match(row.textContent, /Team · db-review/);
  assert.match(row.textContent, /Member Role/);
  await page.run("switchTab('memories')");
  assert.equal(calls.at(-1).collective_destination, undefined);
  assert.equal(calls.at(-1).team_label, undefined);
  const agentRows = page.get('memory-list').children;
  assert.match(agentRows[0].textContent, /Agent · 发布专家/);
  assert.match(agentRows[1].textContent, /Agent · agent/);
  assert.match(agentRows[2].textContent, /单 Agent 项目标题/);
  assert.match(agentRows[3].textContent, /群体项目标题/);
  const collectiveMeta = agentRows[3].children.find(child => child.className === 'memory-meta');
  assert.ok(collectiveMeta);
  assert.ok(!collectiveMeta.children.some(child => child.className === 'badge' && child.textContent === 'Project'));
  for (const row of agentRows.slice(2)) {
    assert.equal((row.textContent.match(/default/g) || []).length, 1);
    assert.match(row.textContent, /Project: default/);
  }
}

async function languageSwitchKeepsDraftAndPreference() {
  let requests = 0;
  const saves = [];
  const storage = memoryStorage();
  const handler = async (action, body) => {
    requests++;
    if (action === 'read_config') return response({available:true,version:1,fields:[field(0.2)]});
    assert.equal(action, 'save_config');
    saves.push(body);
    return response({applied:true});
  };
  const page = setup(handler, undefined, {storage});
  await page.run("switchTab('settings')");
  const input = page.run('settingControls[0]');
  input.value = '0.7';
  input.events.input();
  page.get('preview').onclick();
  const preview = page.run('preview');
  const configRequests = requests;
  page.get('language-toggle').onclick();
  assert.equal(page.get('draft-summary').textContent, '1 unsaved change');
  assert.match(page.get('diff').textContent, /Model Name · default: 0\.2 → 0\.7/);
  assert.equal(page.get('save').hidden, false);
  assert.equal(page.run('preview'), preview);
  assert.equal(page.run('settingControls[0]'), input);
  assert.equal(input.value, '0.7');
  assert.equal(requests, configRequests);
  await page.get('save').onclick();
  assert.deepEqual(saves, [{version:1,changes:{'llm.default.params.llm_model':'0.7'},restore:[]}]);

  const reloaded = setup(handler, undefined, {storage});
  await reloaded.run('browserReady');
  assert.equal(reloaded.document.documentElement.lang, 'en');
  assert.equal(reloaded.get('language-toggle').textContent, '中文');
  const denied = () => { throw Error('storage blocked'); };
  const embedded = setup(handler, undefined, {storage:{getItem:denied,setItem:denied}});
  assert.equal(embedded.document.documentElement.lang, 'zh-CN');
  embedded.get('language-toggle').onclick();
  assert.equal(embedded.document.documentElement.lang, 'en');
}

async function settingsOnlyExposeModelConnections() {
  const parameters = ['llm_temperature', 'llm_max_tokens', 'llm_timeout', 'llm_max_retries', 'enable_thinking'];
  const saves = [];
  const fields = ['default', 'retrieval.fast'].flatMap(name => [
    {key:`llm.${name}.target`, base:'dashscope', writable:true, options:['openai', 'dashscope']},
    {...field('model-a'), key:`llm.${name}.params.llm_model`},
    {...field('https://example.invalid/v1'), key:`llm.${name}.params.llm_base_url`},
    {...field(''), key:`llm.${name}.params.llm_api_key`, secret:true, configured:true},
    ...parameters.map(parameter => ({...field(1, 2, true), key:`llm.${name}.params.${parameter}`})),
  ]);
  const page = setup(async (action, body) => {
    if (action === 'read_config') return response({available:true,version:1,apply_state:'applied',fields});
    assert.equal(action, 'save_config');
    saves.push(body);
    return response({applied:true});
  });
  await page.run("switchTab('settings')");
  function assertConnectionsOnly() {
    const root = page.get('settings-list');
    assert.equal(root.children.length, 2);
    assert.ok(root.children.every(group => group.children.length === 3
      && group.children[2].className === 'row settings-test'));
    assert.doesNotMatch(root.textContent, /高级参数|Advanced Parameters|温度|Temperature|Token|超时|Timeout|重试|Retries|思考|Thinking/);
    assert.deepEqual(Array.from(page.run('settingControls.map(control => control.dataset.key)')),
      fields.filter(entry => !parameters.includes(entry.key.split('.').pop())).map(entry => entry.key));
    assert.ok(!root.children.some(group => group.children.some(child => child.tag === 'details')));
  }
  assertConnectionsOnly();
  page.get('language-toggle').onclick();
  assertConnectionsOnly();
  const provider = page.run('settingControls[0]');
  provider.value = 'openai';
  provider.events.input();
  assertConnectionsOnly();
  page.get('preview').onclick();
  assert.doesNotMatch(page.get('diff').textContent, /output budget|任务自身|temperature|llm_max_tokens/);
  await page.get('save').onclick();
  assert.deepEqual(saves, [{version:1,changes:{'llm.default.target':'openai'},restore:[]}]);
  assertConnectionsOnly();
  await page.run('loadSettings()');
  assertConnectionsOnly();
}

async function portalLaunchUsesConfiguredLanguage() {
  const key = 'agent-memory.portal.language';
  const storage = memoryStorage();
  storage.setItem(key, 'zh-CN');
  const history = {
    state: null,
    replaceState(state, _, url) {
      this.state = state;
      if (url !== undefined) this.url = url;
    },
  };
  const handler = async action => { throw Error(action); };
  const page = setup(handler, undefined, {
    bootstrap:{shared:true,session_token:'tab-session'},
    hash:'#access=grant&language=zh-CN&language=en', history, storage,
  });
  await page.run('browserReady');
  assert.equal(page.document.documentElement.lang, 'en');
  assert.equal(history.url, '/portal/');
  assert.equal(history.state.portalPageSession.session_token, 'tab-session');
  assert.equal(history.state.portalLanguage, 'en');
  assert.equal(storage.getItem(key), 'zh-CN');

  const reloaded = setup(handler, undefined, {history, storage});
  assert.equal(reloaded.document.documentElement.lang, 'en');
  reloaded.get('language-toggle').onclick();
  assert.equal(history.state.portalPageSession.session_token, 'tab-session');
  assert.equal(history.state.portalLanguage, 'zh-CN');
  storage.setItem(key, 'en');
  const switched = setup(handler, undefined, {history, storage});
  assert.equal(switched.document.documentElement.lang, 'zh-CN');

  const defaultLaunch = setup(handler, undefined, {bootstrap:{ready:true}, storage});
  assert.equal(defaultLaunch.document.documentElement.lang, 'zh-CN');
}

async function inFlightDraft() {
  let release;
  let saved = 1;
  let version = 1;
  const page = setup(async (action) => {
    if (action === 'read_config') return response({available: true, version, fields: [field(saved)]});
    if (action === 'save_config') {
      return new Promise(resolve => {
        release = () => { saved = 2; version = 2; resolve(response({version: 2})); };
      });
    }
    throw Error(action);
  });
  await page.run('loadSettings()');
  page.run("drafts.set('llm.default.params.llm_model', '2'); $('preview').onclick()");
  const pending = page.run("$('save').onclick()");
  await new Promise(resolve => setImmediate(resolve));
  const input = page.run("settingControls.find(el => el.dataset.key === 'llm.default.params.llm_model')");
  assert.equal(input.disabled, true, 'settings inputs must be disabled while saving');
  input.value = '3';
  input.events.input();
  assert.equal(page.run("drafts.get('llm.default.params.llm_model')"), '3');
  release();
  await pending;
  assert.equal(page.run("drafts.get('llm.default.params.llm_model')"), '3', 'newer draft survives save response');
  assert.equal(page.run("settingControls.find(el => el.dataset.key === 'llm.default.params.llm_model').value"), '3');
}

async function settingsRestoreOverrideFromField() {
  const saves=[];
  const page=setup(async (action,body)=>{
    if(action==='read_config')return response({
      available:true,version:saves.length+1,applied_version:1,
      apply_state:saves.length===1?'pending':'applied',
      fields:[saves.length?field(0.2):field(0.7,0.9,true)],
    });
    assert.equal(action,'save_config');
    saves.push(body);
    return response({applied:!!body.retry});
  });
  await page.run("switchTab('settings')");
  await page.run('loadSettings()');
  assert.equal(page.get('configuration-state').textContent,'');
  assert.equal(page.get('diff').textContent,'');
  const group=page.get('settings-list').children[0];
  const heading=group.children[1].children[0].children[0];
  const reset=heading.children[1];
  assert.equal(reset.textContent,'恢复启动值');
  reset.onclick();
  page.get('preview').onclick();
  assert.match(page.get('diff').textContent,/0\.9 → 0\.7/);
  await page.get('save').onclick();
  assert.deepEqual(saves,[{version:1,changes:{},restore:['llm.default.params.llm_model']}]);
  assert.match(page.get('configuration-state').textContent,/尚未应用/);
  assert.equal(page.get('apply-settings').hidden,false);
  await page.get('apply-settings').onclick();
  assert.deepEqual(saves[1],{retry:true});
  assert.equal(page.get('configuration-state').textContent,'');
  assert.equal(page.get('apply-settings').hidden,true);
}

async function settingsTestConnectionUsesDraftAndKeepsSaveIndependent() {
  const calls=[];
  let resolveTest;
  const page=setup(async (action, body)=>{
    if(action==='read_config')return response({
      available:true, version:1, apply_state:'applied', fields:modelFields(),
    });
    calls.push({action, body});
    if(action==='test_config')return new Promise(resolve=>{
      resolveTest=()=>resolve(response({ok:false}));
    });
    if(action==='save_config')return response({version:2, applied:true});
    throw Error(action);
  });
  await page.run("switchTab('settings')");
  assert.ok(page.run("modelTestControls.get('default')?.button"), 'default model card must expose test button');
  assert.ok(page.run("modelTestControls.get('alt')?.button"), 'named model card must expose test button');
  assert.equal(page.run("modelTestControls.has('custom')"), false, 'custom read-only model must not expose test button');
  const changes={
    'llm.default.params.llm_model':'draft-model',
    'llm.default.params.llm_base_url':'https://draft.invalid/v1',
    'llm.default.params.llm_api_key':'draft-synthetic-key',
  };
  page.run("drafts.set('llm.default.params.llm_model','draft-model');"
    + "drafts.set('llm.default.params.llm_base_url','https://draft.invalid/v1');"
    + "drafts.set('llm.default.params.llm_api_key','draft-synthetic-key');"
    + "drafts.set('llm.alt.params.llm_model','other-draft');"
    + "restores.add('llm.default.target');");
  const testing=page.run("modelTestControls.get('default').button.onclick()");
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(calls.at(-1).action,'test_config');
  assert.deepEqual(calls.at(-1).body,{
    model:'default', changes, restore:['llm.default.target'],
  });
  assert.equal(page.run("modelTestControls.get('default').button.disabled"),true);
  assert.match(page.run("modelTestControls.get('default').status.textContent"),/正在测试连接/);
  resolveTest();
  await testing;
  assert.equal(
    page.run("modelTestControls.get('default').status.textContent"),
    '连接失败，请检查服务地址、API Key 和模型名称。',
  );
  assert.equal(page.run("modelTestControls.get('default').button.disabled"),false);
  page.get('preview').onclick();
  await page.run("$('save').onclick()");
  const saveCall=calls.find(call=>call.action==='save_config');
  assert.ok(saveCall, 'saving must remain available after a failed connection test');
  assert.deepEqual(saveCall.body.changes,{...changes,'llm.alt.params.llm_model':'other-draft'});
  assert.deepEqual(saveCall.body.restore,['llm.default.target']);
  assert.equal(page.run("modelTestControls.get('default').status.textContent"),'');
}

async function settingsTestConnectionClearsStaleResultsAndShowsErrors() {
  const pending=[];
  const page=setup(async (action, body)=>{
    if(action==='read_config')return response({
      available:true, version:1, apply_state:'applied', fields:modelFields(),
    });
    assert.equal(action,'test_config');
    return new Promise(resolve=>pending.push({body, resolve}));
  });
  await page.run("switchTab('settings')");
  const first=page.run("modelTestControls.get('default').button.onclick()");
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(pending.length,1);
  const input=page.run("settingControls.find(el=>el.dataset.key==='llm.default.params.llm_model')");
  input.value='newer-model';
  input.events.input();
  assert.equal(page.run("modelTestControls.get('default').status.textContent"),'');
  pending[0].resolve(response({ok:true}));
  await first;
  assert.equal(
    page.run("modelTestControls.get('default').status.textContent"),'',
    'stale result must not overwrite cleared state after edit',
  );
  const second=page.run("modelTestControls.get('default').button.onclick()");
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(pending.length,2);
  assert.deepEqual(pending[1].body.changes,{'llm.default.params.llm_model':'newer-model'});
  pending[1].resolve(response({ok:true}));
  await second;
  assert.equal(page.run("modelTestControls.get('default').status.textContent"),'连接成功');
  page.get('language-toggle').onclick();
  assert.equal(page.run("modelTestControls.get('default').status.textContent"),'Connection successful');
  const third=page.run("modelTestControls.get('default').button.onclick()");
  await new Promise(resolve=>setImmediate(resolve));
  pending[2].resolve(response({message:'配置无效'},false,400));
  await third;
  assert.match(page.run("modelTestControls.get('default').status.textContent"),/Connection test failed: 配置无效/);
}

async function sharedPageTestConnectionTargetsSelectedInstance() {
  const calls=[];
  const history={state:null,replaceState(state){this.state=state;}};
  const page=setup(async(action, body)=>{
    calls.push({action, body});
    if(action==='read_config'){
      if(!body.instance_id)return response({instances:['design'],default_instance_id:'design'});
      return response({available:true, version:1, apply_state:'applied', fields:modelFields()});
    }
    if(action==='test_config')return response({ok:true});
    throw Error(action);
  }, undefined, {bootstrap:{session_token:'tab-token',shared:true}, history});
  await page.run('loadSettings()');
  await page.run("modelTestControls.get('default').button.onclick()");
  assert.deepEqual(calls.find(call=>call.action==='test_config').body,{
    instance_id:'design', model:'default', changes:{}, restore:[],
  });
  assert.equal(page.run("modelTestControls.get('default').status.textContent"),'连接成功');
}

async function settingsTestConnectionOnlySendsRequestedModelDrafts() {
  const calls=[];
  const page=setup(async (action, body)=>{
    if(action==='read_config')return response({
      available:true, version:1, apply_state:'applied', fields:modelFields(),
    });
    if(action==='test_config'){calls.push({action, body}); return response({ok:true});}
    if(action==='save_config'){calls.push({action, body}); return response({version:2, applied:true});}
    throw Error(action);
  });
  await page.run("switchTab('settings')");
  page.run("drafts.set('llm.default.params.llm_model','draft-model');"
    +"drafts.set('llm.alt.params.llm_model','other-draft');"
    +"drafts.set('llm.alt.params.llm_timeout','');");
  await page.run("modelTestControls.get('default').button.onclick()");
  assert.deepEqual(calls, [{
    action:'test_config',
    body:{model:'default', changes:{'llm.default.params.llm_model':'draft-model'}, restore:[]},
  }]);
  assert.equal(page.run("modelTestControls.get('default').status.textContent"),'连接成功');
  page.get('preview').onclick();
  assert.equal(page.get('save').hidden,false,'removed parameter drafts must not block saving current connections');
  await page.run("$('save').onclick()");
  assert.deepEqual(calls.find(call=>call.action==='save_config').body.changes,{
    'llm.default.params.llm_model':'draft-model',
    'llm.alt.params.llm_model':'other-draft',
  });
}

async function stalePreview() {
  let version = 1;
  let base = 1;
  const saves = [];
  const page = setup(async (action, body) => {
    if (action === 'read_config') return response({available: true, version, fields: [field(base)]});
    if (action === 'save_config') {
      saves.push(body);
      if (saves.length === 1) return response({message: 'configuration overlay version changed'}, false, 409);
      return response({version: 3});
    }
    throw Error(action);
  });
  await page.run('loadSettings()');
  page.run("drafts.set('llm.default.params.llm_model', '2'); $('preview').onclick()");
  await page.run("$('save').onclick()");
  version = 2;
  base = 9;
  await page.run('loadSettings()');
  assert.equal(page.get('save').hidden, true, 'reload must hide save');
  assert.doesNotMatch(page.get('diff').textContent, /1 → 2/, 'reload must discard stale diff');
  await page.run("$('save').onclick()");
  assert.equal(saves.length, 1, 'stale preview must not submit');
  page.run("$('preview').onclick()");
  assert.match(page.get('diff').textContent, /9 → 2/);
  assert.equal(page.get('save').hidden, false);
  await page.run("$('save').onclick()");
  assert.equal(saves.length, 2);
  assert.equal(saves[1].version, 2);
  assert.deepEqual(saves[1].changes, {'llm.default.params.llm_model': '2'});
  assert.equal(page.run('drafts.size'), 0, 'saving clears the submitted draft');
}

async function memoryPreviewsKeepTitlePrefixes() {
  const plan = unit('用户计划于 2026-12-26 出发。');
  const note = unit('安排 周六上午出发。');
  note.id = 'note';
  note.system_metadata.md_title = '安排';
  const page = setup(undefined, async () => response({items: [plan, note], count: 2, snapshot: 's'}));
  await page.run("switchTab('memories')");
  const [planRow, noteRow] = page.get('memory-list').children;
  for (const [row, title, record] of [[planRow, '用户计划于', plan], [noteRow, '安排', note]]) {
    const card = row.children.find(el => el.className === 'card-open');
    const [heading, preview] = card.children;
    assert.equal(heading.children[0].textContent, title);
    assert.equal(preview.textContent, record.segments[0].content);
  }
}

async function detailContent() {
  let record = unit('fresh detail content');
  const page = setup(async action => {
    if (action === 'get') return response(record);
    throw Error(action);
  });
  await new Promise(resolve => setImmediate(resolve));
  page.run("cards('memory-list', [{content:'old list content', source:'app', ref:recordKey({},'r')}])");
  const card = page.get('memory-list').children[0];
  const open = () => card.children.find(el => el.className === 'card-open').onclick();
  const detail = page.get('memory-detail');
  record.system_metadata.agent_label = 'Research assistant';
  await open();
  assert.match(detail.textContent, /fresh detail content/);
  assert.doesNotMatch(detail.textContent, /old list content/);
  assert.match(detail.textContent, /AgentResearch assistantAgent IDagent/);

  record.system_metadata = {source_app:'codex'};
  await open();
  assert.match(detail.textContent, /应用codexAgentagent/);

  record.scope = {};
  await open();
  assert.match(detail.textContent, /应用codexAgent未指定 Agent/);
  assert.doesNotMatch(detail.textContent, /未关联 Agent/);
  page.get('language-toggle').onclick();
  assert.match(detail.textContent, /AppcodexAgentNo agent specified/);
}

async function rowActionsUseFreshLifecycleAndContent() {
  let lifecycle='active';
  const page=setup(async action=>{
    assert.equal(action,'get');
    return response({...unit('fresh action content'),lifecycle});
  });
  await new Promise(resolve=>setImmediate(resolve));
  page.run("cards('memory-list', [{content:'cached list content', lifecycle:'active', ref:recordKey({},'r')}])");
  const actions=page.get('memory-list').children[0].children.find(el=>el.className==='memory-row-actions');
  await actions.children[1].onclick();
  assert.equal(page.get('forget-content').textContent,'fresh action content');
  assert.equal(page.get('forget-dialog').open,true);
  page.get('forget-dialog').close();
  lifecycle='forgotten';
  await actions.children[0].onclick();
  assert.ok(!page.get('memory-dialog').open,'a stale active row must not open the correction editor');
  assert.match(page.get('notice').textContent,/已不再有效/);
}

async function correctionPreviewHighlightsOnlyChanges() {
  const before = '自 1 月起，每晚 650 元。\n<条款> A & B';
  const after = '自 2 月起，每晚 605 元。\n<条款> A & B';
  const writes = [];
  const page = setup(async (action, body) => {
    if (action === 'get') return response({...unit(before), lifecycle:'active'});
    assert.equal(action, 'update');
    writes.push(body.patch);
    return response({message:'retry'}, false, 500);
  });
  await page.run("openCorrection({ref:recordKey({},'r')})");
  const submit = () => page.run("$('correction-form').onsubmit({preventDefault(){}})");
  const input = page.get('new-memory');
  const preview = page.get('correction-preview');
  const blocks = () => preview.children.filter(el => el.className.startsWith('preview-block'));
  const marks = (block, tag) => block.children.filter(el => el.tag === tag).map(el => el.textContent);
  await submit();
  assert.match(page.get('memory-dialog-error').textContent, /尚未更改/);
  input.value = after;
  await submit();
  assert.deepEqual(blocks().map(el => el.textContent), [before, after]);
  assert.deepEqual(marks(blocks()[0], 'del'), ['1', '650']);
  assert.deepEqual(marks(blocks()[1], 'ins'), ['2', '605']);
  page.get('language-toggle').onclick();
  assert.match(preview.textContent, /Removed/);
  assert.match(preview.textContent, /Added/);
  assert.deepEqual(blocks().map(el => el.textContent), [before, after]);
  page.get('memory-back').onclick();
  assert.equal(input.value, after);
  input.value = after.replace('605', '650');
  await submit();
  assert.deepEqual(marks(blocks()[1], 'ins'), ['2']);
  assert.equal(writes.length, 0);
  await submit();
  assert.deepEqual(writes, [{content: input.value}]);
  assert.equal(page.get('memory-dialog').open, true);
  assert.deepEqual(blocks().map(el => el.textContent), [before, input.value]);
}

async function correctionPreviewPreservesLinesAndFallsBackToFullText() {
  const page = setup(async () => response({...unit('A\r\nA\r\nB'), lifecycle:'active'}));
  await page.run("openCorrection({ref:recordKey({},'r')})");
  const preview = page.get('correction-preview');
  assert.equal(page.get('new-memory').value, 'A\nA\nB');
  for (const [draft, removed, added] of [
    ['A\nB', 'A\n', ''],
    ['A\nA\n\nB', '', '\n'],
    ['A\nA\n<em>👩‍💻</em>\nB', '', '<em>👩‍💻</em>\n'],
    ['长'.repeat(50000), '', ''],
  ]) {
    page.get('new-memory').value = draft;
    await page.run("$('correction-form').onsubmit({preventDefault(){}})");
    const blocks = preview.children.filter(el => el.className.startsWith('preview-block'));
    assert.deepEqual(blocks.map(el => el.textContent), ['A\nA\nB', draft]);
    const tags = blocks.flatMap(block => block.children).filter(el => el.tag);
    assert.deepEqual(tags.map(el => el.textContent), [removed, added].filter(Boolean));
    if (!removed && !added) assert.match(preview.textContent, /仅显示全文/);
    page.get('memory-back').onclick();
  }
  assert.equal(page.run("correctionChanges('A '.repeat(1500), 'B!'.repeat(1500))"), null);
  page.run('Intl.Segmenter = undefined');
  page.get('new-memory').value = 'short draft';
  await page.run("$('correction-form').onsubmit({preventDefault(){}})");
  assert.match(preview.textContent, /仅显示全文/);
  assert.ok(preview.textContent.includes('short draft'));
}

async function modalDuplicateSubmission() {
  let release, writes = 0;
  const page = setup(async (action,body) => {
    if (action === 'get') return response({...unit('original memory'),lifecycle:'active'});
    assert.equal(action,'update');
    assert.deepEqual(body.patch,{content:'corrected memory'});
    writes++;
    return new Promise(resolve => {
      release = () => resolve(response(unit('corrected memory')));
    });
  });
  await page.run("openCorrection({ref:recordKey({},'r')})");
  page.run("$('new-memory').value = 'corrected memory'");
  await page.run("$('correction-form').onsubmit({preventDefault(){}})");
  assert.equal(writes,0,'previewing a correction must not write');
  const first = page.run("$('correction-form').onsubmit({preventDefault(){}})");
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(page.get('submit-memory').disabled, true);
  assert.equal(page.get('close-memory-dialog').disabled, true);
  await page.run("$('correction-form').onsubmit({preventDefault(){}})");
  assert.equal(writes, 1, 'repeated submission while saving must not write twice');
  release();
  await first;
  assert.equal(page.get('memory-dialog').open, false);
  assert.match(page.get('notice').textContent, /已创建纠正版本/);
}

function rowControls(row) {
  const checkbox = row.children.find(el => el.className === 'row-select').children[0];
  const actions = row.children.find(el => el.className === 'memory-row-actions');
  return [checkbox, ...(actions?.children ?? [])];
}

async function singleForgetUnlocksRemainingMemory() {
  const records = ['A', 'B'].map(id => ({...unit(id), id, lifecycle:'active'}));
  const page = setup(async (action, body) => {
    if (action === 'get') return response(records.find(record => record.id === body.unit_id));
    assert.equal(action, 'delete');
    assert.deepEqual(body.selector.unit_ids, ['A']);
    records[0].lifecycle = 'forgotten';
    return response(['A']);
  }, async () => response({items:records, count:2, snapshot:'s', sources:[]}));
  await page.run("openMemoryFilter('*')");
  const list = page.get('memory-list');
  const [, , forgetA] = rowControls(list.children[0]);
  await forgetA.onclick();
  const pending = page.get('confirm-forget').onclick();
  const disabledDuringForget = rowControls(list.children[1]).map(el => el.disabled);
  await pending;

  const [forgotten, remaining] = list.children;
  assert.match(forgotten.textContent, /已遗忘/);
  assert.equal(rowControls(forgotten).length, 1, 'forgotten rows have no mutation buttons');
  const controls = rowControls(remaining);
  assert.deepEqual(controls.map(el => el.disabled), [false, false, false]);
  assert.deepEqual(disabledDuringForget, [true, true, true]);
  const [checkbox, correctB, forgetB] = controls;
  checkbox.checked = true;
  checkbox.onchange();
  assert.equal(page.get('batch-bar').hidden, false);
  await correctB.onclick();
  assert.equal(page.get('memory-dialog').open, true);
  assert.equal(page.get('new-memory').value, 'B');
  page.get('cancel-memory-dialog').onclick();
  await forgetB.onclick();
  assert.equal(page.get('forget-dialog').open, true);
  assert.equal(page.get('forget-content').textContent, 'B');
}

async function partialBatchForget() {
  const writes=[];
  const page=setup(async(action,body)=>{
    if(action==='delete'){
      assert.equal(body.selector.mode,'forget');
      const [id]=body.selector.unit_ids;
      writes.push(id);
      return id==='bad'?response({message:'permission denied'},false,403):response(['ok']);
    }
    throw Error(action);
  }, async () => response({items:[{...unit('failure'), id:'bad', lifecycle:'active'}],
    count:1, snapshot:'s', sources:[]}));
  await new Promise(resolve=>setImmediate(resolve));
  page.run("cards('memory-list',[{ref:recordKey({},'ok'),content:'success',lifecycle:'active'},{ref:recordKey({},'bad'),content:'failure',lifecycle:'active'}]);checked.add(recordKey({},'ok'));checked.add(recordKey({},'bad'));$('forget-selected').onclick()");
  assert.equal(writes.length,0,'batch action needs confirmation');
  await page.run("$('confirm-forget').onclick()");
  assert.deepEqual(writes,['ok','bad']);
  assert.match(page.get('notice').textContent,/已遗忘 1 条/);
  assert.match(page.get('notice').textContent,/1 条未完成/);
  assert.match(page.get('notice').textContent,/permission denied/);
  const [remaining] = page.get('memory-list').children;
  assert.match(remaining.textContent, /failure/);
  assert.deepEqual(rowControls(remaining).map(el => el.disabled), [false, false, false]);
}
async function exportAuthorizationFailure(){
  const page=setup(async action=>{if(action==='get')return response({message:'access revoked'},false,403);throw Error(action);});
  await new Promise(resolve=>setImmediate(resolve));
  page.run("cards('memory-list',[{ref:recordKey({},'r'),content:'cached private content'}]);checked.add(recordKey({},'r'))");
  await page.run("exportSelected('copy')");
  assert.match(page.get('notice').textContent,/未输出数据：access revoked/);
  assert.doesNotMatch(page.get('notice').textContent,/cached private content/);
  assert.equal(page.run('batchBusy'),false);
  assert.equal(page.copied.length,0,'revoked details must never fall back to cached content');
}
async function selectionClearsOnRefresh(){
  const page=setup(async action=>{throw Error(action);});
  await new Promise(resolve=>setImmediate(resolve));
  page.run("checked.add('old')");await page.run('loadMemories(true)');
  assert.equal(page.run('checked.size'),0);
  assert.equal(page.get('batch-bar').hidden,true);
}
async function freshCopy(){
  const page=setup(async action=>{if(action==='get')return response(unit('fresh authorized text'));throw Error(action);});
  await new Promise(resolve=>setImmediate(resolve));
  page.run("cards('memory-list',[{ref:recordKey({},'r'),content:'old cache'}]);checked.add(recordKey({},'r'))");
  await page.run("exportSelected('copy')");assert.deepEqual(page.copied,['fresh authorized text']);
}
async function markdownExportWithSource() {
  let oldContent = '700';
  let revoked = false;
  const page = setup(async (action, {unit_id}) => {
    assert.equal(action, 'get');
    if (unit_id === 'old' && revoked) return response({message:'access revoked'}, false, 403);
    const current = unit_id === 'new';
    return response({
      ...unit(current ? '650\nreceipt required' : oldContent), id:unit_id,
      scope:{session:'private-session'}, source_ref:'private-ref',
      lifecycle:current ? 'active' : 'superseded',
      system_metadata:current ? {source_app:'Finance\n[team](url)'} : {},
      temporal:{t_ingest:'2026-12-21T03:00:00Z'},
    });
  });
  await new Promise(resolve => setImmediate(resolve));
  // Capture the actual download without changing the host's URL or document.
  page.run(`
    const downloads = [];
    URL = class extends URL {
      static createObjectURL(blob) { return blob; }
      static revokeObjectURL() {}
    };
    document.body = {append(link) {
      link.click = () => downloads.push({file:link.download, blob:link.href});
      link.remove = () => {};
    }};
    const selected = ['new','old'].map(id => ({ref:recordKey({}, id), content:'stale', lifecycle:'active'}));
    cards('memory-list', selected);
    for (const item of selected) checked.add(item.ref);
    updateSelection();
  `);
  const button = page.get('export-with-source');
  assert.equal(button.textContent, '导出带来源的 Markdown');
  const pending = button.onclick();
  assert.equal(button.disabled, true);
  await pending;
  const downloads = page.run('downloads');
  assert.equal(downloads.length, 1);
  assert.match(downloads[0].file, /-with-source\.md$/);
  const markdown = await downloads[0].blob.text();
  assert.match(markdown, /^> \*\*有效\*\* · 来源应用：Finance \\\[team\\\]\\\(url\\\) · 记录时间：[^\n]*2026/);
  assert.match(markdown, /\n>\n> 650\n> receipt required\n\n---\n\n> \*\*已纠正旧版本\*\* · 来源应用：未标注来源/);
  assert.ok(markdown.endsWith('\n>\n> 700'));
  assert.doesNotMatch(markdown, /stale|private-|unit_id/);
  await page.get('export-selected').onclick();
  assert.equal(await downloads[1].blob.text(), '650\nreceipt required\n\n---\n\n700');
  revoked = true;
  await button.onclick();
  assert.equal(downloads.length, 2, 'a failed second read must not download the first record');
  assert.match(page.get('notice').textContent, /access revoked/);
  assert.equal(button.disabled, false);
  // Exercise the actual download with an unterminated code block before the active version.
  revoked = false;
  oldContent = '```js\nconst limit = 700;';
  page.run('rows.memories.reverse()');
  await button.onclick();
  const fenced = await downloads[2].blob.text();
  assert.match(fenced, /const limit = 700;[\s\S]+\*\*有效\*\*/);
  if (process.argv[3]) fs.writeFileSync(process.argv[3], fenced);
  page.get('language-toggle').onclick();
  const experience = page.run("markdownWithSource(experienceRow({content:'note', updated_at:null}))");
  assert.equal(experience, '> **Active** · Source App: Source Unknown · Updated: Time not recorded\n>\n> note');
}
async function overviewCountsAndFailure(){
  let fail=false, empty=false, overviewCalls=0, listCalls=0;
  const selections=[];
  const days=Array(365).fill(0);days[0]=3;days[364]=10;
  const page=setup(async action=>{throw Error(action);},async body=>{
    listCalls++;
    if(body.limit===20){
      selections.push(body);
      return response({items:[],count:0,snapshot:'s',sources:['','Claude_Code','*']});
    }
    overviewCalls++;
    assert.equal(body.include_lifecycle_counts,true);
    assert.equal(body.overview_timezone,Intl.DateTimeFormat().resolvedOptions().timeZone);
    if(fail)return response({message:'unavailable'},false,503);
    return response({items:[],lifecycle_counts:{active:empty?0:180,superseded:12,forgotten:5,archived:3},
      sources:empty?['archive-only']:['','Claude_Code','*','archive-only'],
      overview:{start_date:'2023-03-04',daily_counts:empty?Array(365).fill(0):days,
        source_counts:empty?{}:{'':35,'*':1,'Claude_Code':144}}});
  });
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(listCalls,1,'opening the overview should only fetch the visible view');
  await page.get('refresh-overview').onclick();
  assert.equal(overviewCalls,2,'startup and explicit refresh each use one list request');
  assert.equal(page.get('stat-all').textContent,'200','overview uses server count rather than sample length');
  assert.equal(page.get('stat-active').textContent,'180');assert.equal(page.get('stat-sources').textContent,'3');
  assert.equal(page.get('stat-forgotten').textContent,'5');assert.equal(page.get('stat-superseded').textContent,'12');assert.equal(page.get('stat-archived').textContent,'3');
  assert.equal(page.get('activity-total').textContent,'近一年新增 13 条');
  assert.equal(page.get('activity-active-days').textContent,'活跃 2 天');
  assert.match(page.get('activity-peak').textContent,/峰值 10 条/);
  const cells=page.get('activity-days').children.filter(el=>el.tag==='button');
  assert.equal(cells.length,365);
  assert.equal(page.get('calendar-panel').style['--activity-day-count'],'365');
  const monthTicks=page.get('activity-xaxis').children;
  const november=monthTicks.find(tick=>tick.textContent==='11月');
  assert.equal(november.style.gridColumn,'243 / 273','November must span its own daily columns');
  assert.ok(cells[0].className.includes('heat-2'));assert.ok(cells.at(-1).className.includes('heat-4'));
  assert.equal(cells.at(-1).children[0].style.height,'100%');
  assert.equal(cells.at(-1).tabIndex,0);
  assert.match(page.get('day-detail').textContent,/2024年3月2日 · 10 条/);
  // Tooltip anchors to the visible bar stem and never overlaps the header band
  const tip=page.get('activity-tooltip');
  const tipClasses=new Set();
  tip.classList={toggle(name,force){if(force)tipClasses.add(name);else tipClasses.delete(name);},add(n){tipClasses.add(n);},remove(n){tipClasses.delete(n);}};
  tip.offsetWidth=96;tip.offsetHeight=48;
  page.get('calendar-panel').getBoundingClientRect=()=>({left:0,top:100,bottom:420,width:900});
  page.get('activity-chart').getBoundingClientRect=()=>({left:0,top:152,bottom:340,width:900});
  // Full-height column button vs. short visible stem near baseline
  cells[0].getBoundingClientRect=()=>({left:120,top:168,bottom:310,width:16});
  cells[0].children[0].getBoundingClientRect=()=>({left:122,top:268,bottom:310,width:12});
  cells[0].onmouseenter();
  assert.equal(tip.hidden,false);
  assert.match(page.get('activity-tooltip-date').textContent,/2023\/3\/4/);
  assert.equal(page.get('activity-tooltip-count').textContent,'新增 3 条');
  assert.equal(tipClasses.has('above'),true,'short bar has room inside chart stage above stem');
  assert.equal(tip.style.top,'112px','tooltip should anchor above the stem (268-100-48-8) rather than column top');
  // Tall bar near chart top should shift to the side of the stem instead of covering the header
  cells.at(-1).getBoundingClientRect=()=>({left:820,top:168,bottom:310,width:16});
  cells.at(-1).children[0].getBoundingClientRect=()=>({left:822,right:834,top:172,bottom:310,width:12});
  cells.at(-1).onmouseenter();
  assert.equal(tipClasses.has('above'),false,'tall bar near stage top should not sit above and overlap header');
  assert.equal(tipClasses.has('side-left'),true,'tall bar near right edge places tooltip to its left');
  assert.ok(parseFloat(tip.style.top)>=54,'tooltip must stay below the activity header');
  assert.equal(tip.style.top,'80px','side tooltip aligns near stem top (172-100+8)');
  assert.equal(tip.style.left,'716px','side-left tooltip sits 10px left of stem (822-96-10)');
  cells[0].onmouseleave();
  assert.equal(tip.hidden,true);
  cells[0].onfocus();
  assert.equal(cells[0].tabIndex,0);assert.equal(cells.at(-1).tabIndex,-1);
  assert.match(page.get('day-detail').textContent,/2023年3月4日 · 3 条/);
  cells[0].onblur();
  cells.at(-1).onclick();
  // Time-range switching, month focusing, and table-view toggle
  page.get('activity-range-30').onclick();
  assert.equal(page.get('activity-days').children.length,30);
  assert.equal(page.get('calendar-panel').style['--activity-day-count'],'30');
  assert.equal(page.get('activity-xaxis').children[0].style.gridColumn,'1 / span 1');
  assert.equal(page.get('activity-xaxis').children.at(-1).style.gridColumn,'30 / span 1');
  assert.equal(page.get('activity-range-30')['aria-pressed'],'true');
  page.get('activity-months').children[0].onclick();
  assert.equal(page.get('activity-months').children[0]['aria-pressed'],'true');
  assert.ok(page.get('activity-days').children.length<=31&&page.get('activity-days').children.length>=28);
  assert.equal(page.get('calendar-panel').style['--activity-day-count'],String(page.get('activity-days').children.length));
  page.get('activity-range-365').onclick();
  assert.equal(page.get('activity-days').children.length,365);
  assert.equal(page.get('activity-table-wrap').hidden,true);
  page.get('activity-table-toggle').onclick();
  assert.equal(page.get('activity-table-wrap').hidden,false);
  assert.equal(page.get('activity-table-body').children.length,2);
  page.get('activity-table-toggle').onclick();
  assert.equal(page.get('activity-table-wrap').hidden,true);
  const sources=page.get('overview-sources').children;
  assert.match(sources[0].textContent,/Claude_Code144 条 · 80%/);
  assert.match(sources[1].textContent,/未标注来源35 条/);
  for (const [row, expected] of [
    [sources[0], 'claudecode'], [sources[1], 'default'], [sources[2], 'default'],
  ]) {
    const icon = row.children[0].children[0];
    assert.equal(icon.tag, 'img');
    assert.equal(icon.alt, '');
    assert.equal(icon.src, '/portal/assets/agent-' + expected + '.png');
  }
  for (const name of page.run("new Set([...sourceIconNames.values(), 'default'])")) {
    const image = fs.readFileSync(path.join(path.dirname(htmlPath), 'assets', 'agent-' + name + '.png'));
    assert.equal(image.subarray(0, 8).toString('hex'), '89504e470d0a1a0a', 'invalid PNG for ' + name);
  }
  page.get('language-toggle').onclick();
  assert.match(page.get('activity-total').textContent,/13 added/);
  assert.match(page.get('day-detail').textContent,/March 2, 2024 · 10 records/);
  assert.match(sources[1].textContent,/Source Unknown/);
  for(const [source,row] of [['Claude_Code',sources[0]],['',sources[1]],['*',sources[2]]]){
    await row.onclick();assert.equal(selections.at(-1).source,source);assert.equal(selections.at(-1).lifecycle,'active');
    assert.equal(page.get('memory-list').children[0].children[0].src, '/portal/assets/memory-empty.svg');
  }
  for(const [id,state] of [['all',null],['active','active'],['superseded','superseded'],['forgotten','forgotten'],['archived','archived']]){
    page.run("setFilterValue('project','prior');$('memory-filter').value='old query'");
    await page.get('metric-'+id).onclick();const body=selections.at(-1);
    assert.equal(page.run('activeTab'),'memories');assert.equal(body.lifecycle,state);
    assert.equal(body.source,null);assert.equal(body.project,null);assert.equal(body.query,'');
  }
  await page.get('view-all-activity').onclick();
  assert.equal(page.run('activeTab'),'memories');
  assert.equal(selections.at(-1).lifecycle,null);
  empty=true;await page.run('loadOverview()');assert.equal(page.get('stat-active').textContent,'0');
  assert.match(page.get('overview-sources').textContent,/No active memories/);
  assert.equal(page.get('stat-sources').textContent,'1','retired sources still count on the source apps card');
  fail=true;await page.run('loadOverview()');assert.equal(page.get('stat-all').textContent,'—');assert.match(page.get('overview-error').textContent,/unavailable/);
  assert.equal(page.get('calendar-panel').hidden,true);assert.equal(page.get('overview-sources').children.length,0);
}
async function topicShortcutsResetFilters(){
  const requests=[];
  const page=setup(async action=>{throw Error(action);},async body=>{if(body.limit===20)requests.push(body);return response({items:[],count:0,snapshot:'s',sources:[],agents:[],projects:[],tiers:[],memory_classes:[]});},
    {bootstrap:{session_token:'autoswarm',agent_profile_enabled:true}});
  await new Promise(resolve=>setImmediate(resolve));
  await page.run("switchTab('memories')");
  assert.match(html, /id="topic-experience"[^>]*>经验记忆<\/button>\s*<button id="topic-agent-profile"[^>]*>Agent画像<\/button>\s*<button id="topic-video"[^>]*>视频记忆<\/button>/);
  const fixedTopics=[['team','team_memory',null,undefined],['profile','user_profile',null,undefined],
    ['knowledge',['long_term_memory','project_memory'],'semantic',undefined],['experience',null,null,'experience'],
    ['agent_profile',null,null,'agent_capability']];
  const seedFilters="setFilterValue('source','my-app');setFilterValue('agent','my-agent');setFilterValue('project','my-project');$('experience-category').value='lesson';$('lifecycle').value='forgotten';$('memory-filter').value='keyword';setFilterValue('memory-class','custom-class');setFilterValue('tier','working');setFilterValue('search-source','my-app');$('top-k').value='37';offset=40;snapshot='old'";
  for(const [name,memoryClass,tier,memoryType]of [...fixedTopics,['all',null,null,undefined]]){
    const topicId=name==='agent_profile'?'agent-profile':name;
    page.run(seedFilters);
    await page.get('topic-'+topicId).onclick();const body=requests.at(-1);
    assert.deepEqual(body.memory_class,memoryClass);assert.equal(body.tier,tier);assert.equal(body.memory_type,memoryType);assert.equal(body.offset,0);assert.equal(body.snapshot,null);
    assert.equal(body.source,null);assert.equal(body.agent,null);assert.equal(body.project,null);assert.equal(body.lifecycle,'active');assert.equal(body.query,'');
    assert.equal(page.get('source').value,'*');assert.equal(page.get('agent').value,'*');assert.equal(page.get('project').value,'*');assert.equal(page.get('experience-category').value,'*');
    assert.equal(page.get('lifecycle').value,'active');assert.equal(page.get('memory-filter').value,'');assert.equal(page.get('search-source').value,'*');assert.equal(page.get('top-k').value,'10');
    assert.equal(page.get('memory-class').value,typeof memoryClass==='string'?memoryClass:'*');assert.equal(page.get('tier').value,tier??'*');
    assert.equal(page.get('filter-count').textContent,'· 1 项筛选');
    assert.equal(page.get('topic-'+topicId)['aria-pressed'],'true','empty facets must retain the requested shortcut');
    assert.equal(page.get('tab-memories')['aria-selected'],'true','category selection keeps the memory library selected');
    assert.equal(page.get('memory-page-title').textContent,'记忆仓库');
  }
  page.run("setFilterValue('memory-class','custom-class');syncTopicShortcut()");
  assert.equal(page.get('tab-memories')['aria-selected'],'true');assert.match(page.get('memory-page-description').textContent,/按当前分类/);
  for(const [name,memoryClass,tier,memoryType]of fixedTopics){
    const topicId=name==='agent_profile'?'agent-profile':name;
    await page.run(`switchTab('${name}')`);
    assert.equal(page.get('tier-filter').hidden,true);assert.equal(page.get('class-filter').hidden,true);
    assert.equal(page.get('tier').disabled,true);assert.equal(page.get('memory-class').disabled,true);
    page.run("setFilterValue('memory-class','wrong');setFilterValue('tier','working')");await page.run('loadMemories(true)');
    assert.deepEqual(requests.at(-1).memory_class,memoryClass);assert.equal(requests.at(-1).tier,tier);assert.equal(requests.at(-1).memory_type,memoryType);
    await page.run("$('reset-filters').onclick()");
    const body=requests.at(-1);assert.deepEqual(body.memory_class,memoryClass);assert.equal(body.tier,tier);assert.equal(body.memory_type,memoryType);assert.equal(body.source,null);assert.equal(body.query,'');assert.equal(body.lifecycle,'active');
    assert.equal(page.run('activeTab'),name,'reset must keep the current category');assert.equal(page.get('topic-'+topicId)['aria-pressed'],'true');
  }
  await page.run("switchTab('memories')");assert.equal(page.get('tier-filter').hidden,false);assert.equal(page.get('class-filter').hidden,false);
  page.run("setFilterValue('source','my-app');$('memory-filter').value='stale';$('lifecycle').value='forgotten'");
  const requestsBeforeVideo = requests.length;
  await page.get('topic-video').onclick();
  assert.equal(page.run('activeTab'),'video');assert.equal(page.get('topic-video')['aria-pressed'],'true');
  assert.equal(page.get('tab-memories')['aria-selected'],'true','video topic keeps the memory library selected');
  assert.equal(page.get('browse-results').hidden,true,'video topic hides document memory list');
  assert.equal(page.get('search-modes').hidden,true,'video topic hides semantic search toggle');
  assert.equal(requests.length,requestsBeforeVideo,'switching to video topic must not list document memories');
  assert.equal(page.get('source').value,'*');assert.equal(page.get('lifecycle').value,'active');assert.equal(page.get('memory-filter').value,'');
  await page.get('topic-all').onclick();
  assert.equal(requests.at(-1).source,null);assert.equal(requests.at(-1).lifecycle,'active');assert.equal(requests.at(-1).query,'');
  assert.equal(page.get('browse-results').hidden,false,'all memories shows document memory list');
  page.get('filter-toggle').onclick();
  assert.equal(page.get('more-filters').hidden,false);
  assert.equal(page.get('filter-toggle')['aria-expanded'],'true');
  await page.run("switchTab('search')");assert.equal(page.run('activeTab'),'memories');assert.equal(page.run('searchMode'),'semantic');assert.equal(page.get('semantic-results').hidden,false);assert.equal(page.get('browse-results').hidden,true);
  assert.equal(page.get('filter-toggle')['aria-expanded'],'false');
}
async function leftPageSwitchResetsMemoryFilters(){
  const requests=[],searches=[];
  const page=setup(async(action,body)=>{
    if(action==='search'){searches.push(body);return response({items:[],scores_comparable:false});}
    throw Error(action);
  },async body=>{
    if(body.limit===20)requests.push(body);
    return response({items:[],count:0,snapshot:'s',sources:['my-app'],agents:[['my-agent','my-agent']],projects:['my-project'],tiers:[],memory_classes:['custom-class'],lifecycle_counts:{active:0,superseded:0,forgotten:0,archived:0}});
  });
  await new Promise(resolve=>setImmediate(resolve));
  await page.run("switchTab('memories')");
  page.run("setFilterValue('source','my-app');setFilterValue('agent','my-agent');setFilterValue('project','my-project');setFilterValue('experience-category','lesson');$('lifecycle').value='forgotten';$('memory-filter').value='keyword';setFilterValue('memory-class','custom-class');setFilterValue('tier','working');setFilterValue('search-source','my-app');$('top-k').value='37'");
  page.run("setSearchMode('semantic')");
  await page.run("$('search-form').onsubmit({preventDefault(){}})");
  assert.equal(page.run('hasSearched'),true);assert.equal(page.get('search-count').textContent,'找到 0 条记忆');
  assert.match(page.get('search-explanation').textContent,/同一范围内排序/);
  await page.run("switchTab('tasks')");
  assert.equal(page.get('source').value,'*');assert.equal(page.get('agent').value,'*');assert.equal(page.get('project').value,'*');assert.equal(page.get('experience-category').value,'*');
  assert.equal(page.get('lifecycle').value,'active');assert.equal(page.get('memory-filter').value,'');assert.equal(page.get('memory-class').value,'*');assert.equal(page.get('tier').value,'*');
  assert.equal(page.get('search-source').value,'*');assert.equal(page.get('top-k').value,'10');assert.equal(page.run('searchMode'),'text');assert.equal(page.run('hasSearched'),false);
  assert.equal(page.get('search-count').textContent,'尚未开始检索');assert.equal(page.get('search-list').children.length,0);
  assert.match(page.get('search-explanation').textContent,/输入问题后检索/);
  page.run("setFilterValue('source','my-app');$('lifecycle').value='forgotten';$('memory-filter').value='stale'");
  await page.run("switchTab('memories')");
  let body=requests.at(-1);
  assert.equal(body.source,null);assert.equal(body.agent,null);assert.equal(body.project,null);assert.equal(body.lifecycle,'active');assert.equal(body.query,'');assert.equal(body.tier,null);assert.equal(body.memory_class,null);
  assert.equal(page.get('source').value,'*');assert.equal(page.get('filter-count').textContent,'· 1 项筛选');
  page.run("setFilterValue('source','my-app');$('lifecycle').value='forgotten';$('memory-filter').value='stale'");await page.run('loadMemories(true)');
  await page.run("switchTab('overview')");
  assert.equal(page.run('activeTab'),'overview');assert.equal(page.get('source').value,'*');assert.equal(page.get('lifecycle').value,'active');assert.equal(page.get('memory-filter').value,'');
  page.run("setFilterValue('source','my-app');$('lifecycle').value='forgotten';$('memory-filter').value='stale'");
  await page.run("switchTab('memories')");
  body=requests.at(-1);
  assert.equal(body.source,null);assert.equal(body.lifecycle,'active');assert.equal(body.query,'');
  page.run("setFilterValue('source','my-app');$('lifecycle').value='forgotten';$('memory-filter').value='keyword';setFilterValue('memory-class','custom-class');setFilterValue('tier','working')");await page.run('loadMemories(true)');
  await page.get('topic-all').onclick();
  assert.equal(page.get('source').value,'my-app');assert.equal(page.get('lifecycle').value,'forgotten');assert.equal(page.get('memory-filter').value,'keyword');assert.equal(page.get('memory-class').value,'custom-class');assert.equal(page.get('tier').value,'working');
  assert.equal(requests.at(-1).source,'my-app');assert.equal(requests.at(-1).lifecycle,'forgotten');assert.equal(requests.at(-1).query,'keyword');assert.equal(requests.at(-1).memory_class,'custom-class');assert.equal(requests.at(-1).tier,'working');
  await page.run("switchTab('memories')");
  assert.equal(page.get('source').value,'my-app');assert.equal(page.get('lifecycle').value,'forgotten');assert.equal(page.get('memory-filter').value,'keyword');assert.equal(page.get('memory-class').value,'custom-class');assert.equal(page.get('tier').value,'working');
  assert.equal(requests.at(-1).source,'my-app');assert.equal(requests.at(-1).query,'keyword');assert.equal(requests.at(-1).memory_class,'custom-class');assert.equal(requests.at(-1).tier,'working');
  await page.get('topic-team').onclick();assert.equal(page.get('source').value,'*');assert.equal(page.get('lifecycle').value,'active');
  page.run("setFilterValue('project','my-project');$('memory-filter').value='team-key'");await page.run('loadMemories(true)');
  await page.get('topic-team').onclick();
  assert.equal(page.get('project').value,'my-project');assert.equal(page.get('memory-filter').value,'team-key');
  assert.equal(requests.at(-1).project,'my-project');assert.equal(requests.at(-1).query,'team-key');assert.equal(requests.at(-1).memory_class,'team_memory');
  await page.get('topic-all').onclick();
  page.run("setFilterValue('project','my-project');$('memory-filter').value='all-key';offset=40;snapshot='old';memoryPage=1");
  await page.get('topic-all').onclick();
  assert.equal(page.get('project').value,'my-project');assert.equal(page.get('memory-filter').value,'all-key');
  assert.equal(requests.at(-1).project,'my-project');assert.equal(requests.at(-1).query,'all-key');assert.equal(requests.at(-1).memory_class,null);
  assert.equal(requests.at(-1).offset,0,'re-selecting the active topic keeps filters but returns to the first page');
  assert.equal(requests.at(-1).snapshot,null);assert.equal(page.run('offset'),0);assert.equal(page.run('memoryPage'),0);
}
async function resetButtonClearsMemoryFiltersAndSearch(){
  const requests=[];
  const page=setup(async action=>{if(action==='search')return response({items:[],scores_comparable:false});throw Error(action);},async body=>{
    if(body.limit===20)requests.push(body);
    return response({items:[],count:0,snapshot:'s',sources:['my-app'],agents:[['my-agent','my-agent']],projects:['my-project'],tiers:[],memory_classes:['custom-class'],lifecycle_counts:{active:0,superseded:0,forgotten:0,archived:0}});
  });
  await new Promise(resolve=>setImmediate(resolve));
  await page.run("switchTab('memories')");
  page.run("setFilterValue('source','my-app');setFilterValue('agent','my-agent');setFilterValue('project','my-project');$('experience-category').value='lesson';$('lifecycle').value='forgotten';$('memory-filter').value='keyword';setFilterValue('memory-class','custom-class');setFilterValue('tier','working');setFilterValue('search-source','my-app');$('top-k').value='37'");
  page.run("setSearchMode('semantic')");
  await page.run("$('search-form').onsubmit({preventDefault(){}})");
  assert.equal(page.run('hasSearched'),true);
  assert.equal(page.get('search-count').textContent,'找到 0 条记忆');assert.match(page.get('search-explanation').textContent,/同一范围内排序/);
  const before=requests.length;
  await page.run("$('reset-filters').onclick()");
  assert.equal(requests.length,before+1);
  const body=requests.at(-1);
  assert.equal(body.source,null);assert.equal(body.agent,null);assert.equal(body.project,null);assert.equal(body.lifecycle,'active');assert.equal(body.query,'');assert.equal(body.memory_class,null);assert.equal(body.tier,null);assert.equal(body.offset,0);assert.equal(body.snapshot,null);
  assert.equal(page.get('source').value,'*');assert.equal(page.get('agent').value,'*');assert.equal(page.get('project').value,'*');assert.equal(page.get('experience-category').value,'*');
  assert.equal(page.get('lifecycle').value,'active');assert.equal(page.get('memory-filter').value,'');assert.equal(page.get('memory-class').value,'*');assert.equal(page.get('tier').value,'*');
  assert.equal(page.get('search-source').value,'*');assert.equal(page.get('top-k').value,'10');assert.equal(page.run('searchMode'),'text');assert.equal(page.run('hasSearched'),false);
  assert.equal(page.get('search-count').textContent,'尚未开始检索');assert.equal(page.get('search-list').children.length,0);assert.match(page.get('search-explanation').textContent,/输入问题后检索/);
  assert.equal(page.get('filter-count').textContent,'· 1 项筛选');
}
async function overviewJumpResetsMemoryFiltersAndSearch(){
  const requests=[];
  const page=setup(async action=>{throw Error(action);},async body=>{
    if(body.limit===20)requests.push(body);
    return response({items:[],count:0,snapshot:'s',sources:['my-app'],agents:[['my-agent','my-agent']],projects:['my-project'],tiers:[],memory_classes:['custom-class'],lifecycle_counts:{active:0,superseded:0,forgotten:0,archived:0}});
  });
  await new Promise(resolve=>setImmediate(resolve));
  page.run("setFilterValue('source','my-app');setFilterValue('agent','my-agent');setFilterValue('project','my-project');$('experience-category').value='lesson';$('lifecycle').value='forgotten';$('memory-filter').value='keyword';setFilterValue('memory-class','custom-class');setFilterValue('tier','working');setFilterValue('search-source','my-app');$('top-k').value='37';setSearchMode('semantic');$('search-list').append('stale')");
  assert.equal(page.run('activeTab'),'overview');assert.equal(page.run('searchMode'),'semantic');
  await page.get('metric-forgotten').onclick();
  const body=requests.at(-1);
  assert.equal(body.lifecycle,'forgotten');assert.equal(body.source,null);assert.equal(body.agent,null);assert.equal(body.project,null);assert.equal(body.query,'');assert.equal(body.memory_class,null);assert.equal(body.tier,null);assert.equal(body.offset,0);assert.equal(body.snapshot,null);
  assert.equal(page.run('activeTab'),'memories');assert.equal(page.get('lifecycle').value,'forgotten');assert.equal(page.get('source').value,'*');assert.equal(page.get('agent').value,'*');assert.equal(page.get('project').value,'*');assert.equal(page.get('experience-category').value,'*');
  assert.equal(page.get('memory-filter').value,'');assert.equal(page.get('memory-class').value,'*');assert.equal(page.get('tier').value,'*');assert.equal(page.get('search-source').value,'*');assert.equal(page.get('top-k').value,'10');
  assert.equal(page.run('searchMode'),'text');assert.equal(page.run('hasSearched'),false);assert.equal(page.get('search-count').textContent,'尚未开始检索');assert.equal(page.get('search-list').children.length,0);assert.match(page.get('search-explanation').textContent,/输入问题后检索/);
  assert.equal(page.get('filter-count').textContent,'· 1 项筛选');
}
async function unifiedSearchKeepsScopesSeparate(){
  const calls=[];const page=setup(async(action,body)=>{if(action==='search'){calls.push(body);return response({items:[],scores_comparable:false});}throw Error(action);});
  await new Promise(resolve=>setImmediate(resolve));await page.run("switchTab('memories')");
  page.run("setFilterValue('project','my-project');setFilterValue('memory-class','custom-class');$('memory-filter').value='我喜欢什么';$('top-k').value='10';setFilterValue('search-source','source-app');setSearchMode('semantic')");
  assert.equal(page.get('more-filters').hidden,true);assert.equal(page.get('browse-results').hidden,true);assert.equal(page.get('semantic-results').hidden,false);
  await page.run("$('search-form').onsubmit({preventDefault(){}})");assert.deepEqual(calls,[{query:'我喜欢什么',top_k:10,context:{extensions:{personal:{source:'source-app'}}}}]);
  assert.match(page.get('search-explanation').textContent,/同一范围内排序/);
  page.run("setSearchMode('text',false)");assert.equal(page.get('project').value,'my-project');assert.equal(page.get('memory-class').value,'custom-class');assert.equal(page.get('memory-filter').value,'我喜欢什么');assert.equal(page.get('semantic-results').hidden,true);assert.equal(page.get('browse-results').hidden,false);assert.equal(page.get('top-k').disabled,true);
  await page.run("switchTab('profile')");page.run("setSearchMode('semantic')");assert.equal(page.run('searchMode'),'text');assert.equal(page.get('mode-semantic').hidden,true);
}
async function filterBadgeCountsAdditionalPanelConditions(){
  const page=setup(async action=>{throw Error(action);});
  await new Promise(resolve=>setImmediate(resolve));
  for(const state of ['active','superseded','forgotten','archived','*']){page.get('lifecycle').value=state;await page.run('loadMemories(true)');assert.equal(page.get('filter-count').textContent,state==='*'?'':'· 1 项筛选','every concrete lifecycle must count as one filter');}
  page.get('memory-filter').value='coffee';await page.run('loadMemories(true)');assert.equal(page.get('filter-count').textContent,'','search input is outside the filter panel');
  page.run("setFilterValue('source','my-app')");await page.run('loadMemories(true)');assert.equal(page.get('filter-count').textContent,'· 1 项筛选');
  page.get('lifecycle').value='forgotten';await page.run('loadMemories(true)');assert.equal(page.get('filter-count').textContent,'· 2 项筛选');
  await page.run("switchTab('profile');$('reset-filters').onclick()");assert.equal(page.get('filter-count').textContent,'· 1 项筛选','reset keeps the active lifecycle filter but excludes the fixed category');
}
async function expiredReferenceOffersListRefresh(){
  let detailRequests=0;
  const page=setup(async action=>{
    if(action==='get'){detailRequests++;return response({error:'NotFound'},false,404);}
    throw Error(action);
  });
  await new Promise(resolve=>setImmediate(resolve));
  await page.run("selectMemory({ref:recordKey({},'expired')},'memories')");
  const detail=page.get('memory-detail');
  const state=detail.children[0];
  assert.match(JSON.stringify(state),/请刷新列表后重试/);
  const refresh=state.children.find(child=>child.textContent==='刷新列表');
  assert.ok(refresh);
  await refresh.onclick();
  assert.equal(detailRequests,1,'refresh must not reuse an expired reference');
}
async function expiredSessionStopsPortalActions(){
  let requests=0;
  const history={state:{portalPageSession:{shared:true,session_token:'stale'}},replaceState(state){this.state=state;}};
  const page=setup(async()=>{requests++;return response({},false,401);},undefined,{history});
  await new Promise(resolve=>setImmediate(resolve));
  await assert.rejects(page.run("request('get',{ref:'old'})"),/从应用重新打开/);
  assert.equal(page.get('portal-shell').hidden,true);
  assert.equal(page.get('session-expired').hidden,false);
  assert.equal(history.state,null);
  await assert.rejects(page.run("request('add',{content:'wrong scope'})"),/从应用重新打开/);
  assert.equal(requests,1);
}
async function sharedPageManagesBothInstances(){
  const tokens=[],saves=[];
  const base={design:0.2,engineering:0.7};
  const history={state:null,replaceState(state){this.state=state;}};
  let releaseRead,releaseSave;
  let instances=['design','engineering'];
  const handler=async(action,body)=>{
    if(action==='read_config'){
      if(!body.instance_id)return response({
        instances,default_instance_id:instances[0],
      });
      const version=body.instance_id==='design'?3:1;
      const data=response({available:true,version,apply_state:'applied',fields:[field(base[body.instance_id])]});
      if(body.instance_id==='design'&&releaseRead===null){
        return new Promise(resolve=>{releaseRead=()=>resolve(data);});
      }
      return data;
    }
    assert.equal(action,'save_config');
    saves.push(body);
    return new Promise(resolve=>{releaseSave=()=>resolve(response({version:2,applied:true}));});
  };
  const onHeaders=headers=>tokens.push(headers['X-Memory-Portal-Session']);
  const page=setup(handler,undefined,{
    bootstrap:{session_token:'tab-token',shared:true},
    onHeaders,history,
  });
  await page.run('loadSettings()');
  const picker=page.get('settings-instance');
  assert.deepEqual(picker.options.map(option=>option.value),['design','engineering']);
  assert.equal(picker.value,'design');
  assert.equal(page.get('configuration-instance-source').hidden,false);
  const key='llm.default.params.llm_model';
  const preview=value=>page.run(`drafts.set('${key}','${value}'); $('preview').onclick()`);
  const switchTo=id=>{picker.value=id;return picker.onchange();};
  preview('0.3');
  assert.match(page.get('diff').textContent,/配置实例 · design/);
  await switchTo('engineering');
  assert.equal(page.get('save').hidden,true,'switching clears the old preview');
  assert.equal(page.run('drafts.size'),0,'other instances have separate drafts');
  assert.match(page.get('draft-summary').textContent,/其他实例还有 1 项未保存/);
  assert.equal(page.get('discard-drafts').disabled,true);
  preview('0.8');
  const pending=page.run("$('save').onclick()");
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(picker.disabled,true);
  await switchTo('design');
  assert.equal(picker.value,'engineering');
  releaseSave();
  await pending;
  assert.deepEqual(saves,[{instance_id:'engineering',version:1,changes:{[key]:'0.8'},restore:[]}]);
  assert.match(page.get('draft-summary').textContent,/其他实例还有 1 项未保存/);
  await switchTo('design');
  assert.equal(page.run(`drafts.get('${key}')`),'0.3');
  releaseRead=null;
  const older=switchTo('design');
  await new Promise(resolve=>setImmediate(resolve));
  await switchTo('engineering');
  releaseRead();
  await older;
  assert.equal(page.run('fields[0].base'),'0.7','late read must not replace selected instance');
  assert.equal(page.run('version'),1,'late read must not replace selected instance version');

  instances=['engineering'];
  const reloaded=setup(handler,undefined,{onHeaders,history});
  await reloaded.run('loadSettings()');
  assert.equal(reloaded.get('configuration-instance').hidden,false);
  assert.deepEqual(reloaded.get('settings-instance').options.map(o=>o.value),['engineering']);
  assert.equal(reloaded.run('fields[0].base'),'0.7');
  assert.ok(tokens.length&&tokens.every(token=>token==='tab-token'));
}
async function experienceTabHandlesBootstrapFailure() {
  const page = setup(() => assert.fail('no experience request after bootstrap fails'), undefined, {
    bootstrap:{}, bootstrapStatus:503,
    onHeaders:() => assert.fail('no API request after bootstrap fails'),
  });
  page.get('experience-dialog').showModal();
  await page.get('topic-experience').onclick();
  assert.equal(page.get('experience-dialog').open,false);
  assert.match(page.get('notice').textContent,/无法打开记忆管理/);
}

async function experienceOrganizationIsSeparateFromPersonalSummary() {
  const directory='D:/本地 记忆/skills/distilled';
  let dreaming={status:'idle'};
  const calls=[];
  const page=setup(async(action,payload)=>{
    calls.push(action);
    assert.notEqual(action,'evolve','经验整理不能触发个人摘要');
    if(action==='experience_activity')return response(dreaming);
    if(action==='experience_consolidate'){
      assert.deepEqual(payload,{});
      dreaming={status:'succeeded',at:new Date().toISOString(),participating:4,
        merged:1,retired:0,skills_created:2,skill_directory:directory};
      return response(dreaming);
    }
    return response({items:[],count:0,dreaming});
  },undefined,{
    bootstrap:{session_token:'experience-token',experience_bound:true},
    dreamingHandler:async()=>response({available:true}),
  });
  const personal=page.get('run-dreaming');
  const toggle=page.get('organize-toggle'), menu=page.get('organize-options');
  const button=page.get('run-experience-dreaming'), status=page.get('experience-dreaming-status');
  await page.run('loadDreamingActivity()');
  await page.run("switchTab('memories',false)");
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(page.get('organize').hidden,false);
  assert.equal(toggle.textContent,'整理记忆');
  assert.equal(page.get('organize-facts').textContent,'事实与偏好');
  assert.equal(page.get('organize-experience').textContent,'任务经验');
  assert.equal(menu.hidden,true);
  toggle.onclick();
  assert.equal(toggle.getAttribute('aria-expanded'),'true');
  assert.equal(personal.hidden,false);
  assert.equal(button.hidden,false,'无需先进入经验页就能整理任务经验');
  page.get('organize').events.keydown({key:'Escape',preventDefault(){}});
  assert.equal(menu.hidden,true);
  toggle.onclick();
  assert.deepEqual(calls.filter(action=>action.startsWith('experience_')),['experience_activity']);
  await button.onclick();
  assert.equal(menu.hidden,true);
  assert.equal(toggle.getAttribute('aria-expanded'),'false');
  assert.equal(status.hidden,false);
  assert.deepEqual(calls.filter(action=>action.startsWith('experience_')),['experience_activity','experience_consolidate']);
  assert.match(status.textContent,/已整理 4 条经验，合并 1 组，淘汰 0 条.*生成了 2 个技能/);
  await page.run("switchTab('experience')");
  assert.equal(personal.hidden,false);
  assert.equal(button.hidden,false);
  assert.equal(status.hidden,false);
  assert.match(status.textContent,/已整理 4 条经验，合并 1 组，淘汰 0 条.*生成了 2 个技能/);
  const copy=status.children.at(-1).children.find(item=>item.tag==='button');
  await copy.onclick();
  assert.deepEqual(page.copied,[directory]);
  page.run('navigator.clipboard=undefined');
  await copy.onclick();
  assert.ok(status.textContent.includes(directory),'可手动复制目录');
  toggle.onclick();
  await page.run("switchTab('memories')");
  assert.equal(menu.hidden,true);
  assert.equal(personal.hidden,false);
  assert.equal(button.hidden,false);
  assert.equal(status.hidden,true);
  await page.run("switchTab('overview',false)");
  assert.ok(page.get('organize').hidden && button.hidden && status.hidden && !status.textContent);
}

async function organizeOptionsRespectPermissionsAndRunningJobs() {
  let activity={status:'idle'}, poll, release;
  const actions=[];
  const page=setup(async(action,payload)=>{
    actions.push(action);
    if(action==='experience_activity')return response(activity);
    if(action==='experience_consolidate'){
      assert.deepEqual(payload,{});
      return new Promise(resolve=>{release=resolve;});
    }
    if(action==='evolve')return response({job_id:'facts'});
    if(action==='job_status')return response({status:'succeeded'});
    return response({items:[],count:0,dreaming:activity});
  },undefined,{
    bootstrap:{session_token:'session',experience_bound:true},
    dreamingHandler:async()=>response({available:true}),
    timers:{clearTimeout,setTimeout(callback,ms){if(ms===2000)poll=callback;}},
  });
  const facts=page.get('run-dreaming'), experience=page.get('run-experience-dreaming');
  await page.run("switchTab('experience')");
  await facts.onclick();
  assert.equal(page.get('dreaming-controls').hidden,false);
  assert.deepEqual(actions.filter(x=>x==='evolve'||x==='experience_consolidate'),['evolve']);
  const pending=experience.onclick();
  await new Promise(resolve=>setImmediate(resolve));
  assert.ok(experience.disabled&&!facts.disabled);
  await page.run("switchTab('profile')");
  assert.equal(page.get('experience-dreaming-status').hidden,false);
  await experience.onclick();
  release(response({status:'running'}));
  await pending;
  assert.ok(experience.disabled);
  activity={status:'succeeded',participating:3,merged:1,retired:0};
  await poll();
  assert.match(page.get('experience-dreaming-status').textContent,/已整理 3 条经验/);
  assert.equal(experience.disabled,false);
  assert.equal(actions.filter(x=>x==='experience_consolidate').length,1);
  assert.equal(actions.filter(x=>x==='experience_list').length,1,'不重复加载其他分类的列表');

  const readOnly=setup(async action=>action==='experience_activity'
    ?response({error:'PermissionDeniedError'},false,403):response({items:[],count:0}),
    undefined,{bootstrap:{session_token:'read-only',experience_bound:true}});
  await readOnly.run("switchTab('memories')");
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(readOnly.get('organize').hidden,true);
  assert.equal(readOnly.get('notice').textContent,'');
}

async function experiencesUseReadOnlyDetailAndBoundSession() {
  const item = {
    id:'tip',counts:{helpful:0,neutral:0,harmful:0},title:'Review CI',content:'Read the failure output',category:'software-engineering-devops',tier:'procedural',
    condition:'On a failed job',capability:'CI access',action:'Inspect the log',
    updated_at:'2026-11-25T10:00:00Z',
  };
  const calls = [];
  const tokens = [];
  const skillStates = {c:'available',d:'available',h:'available'};
  const history = {state:null,replaceState(state){this.state=state;}};
  const handler = async (action, payload) => {
    calls.push([action,payload]);
    const feedback={mine:'helpful',can_rate:true,counts:{helpful:2,harmful:1,neutral:0}};
    if (action==='experience_get') return response({...item,feedback,sources:[{task:'build',session:'s1',agent:'runner'}],skills:[{name:'ci-check',content:'Read the build log'}],action:'Inspect the latest log'});
    const skill={name:'ci-check',description:'Inspect failures',created_at:item.updated_at};
    if(action==='experience_skills'){
      const count=payload.query==='missing'?0:payload.days===7?21:1;
      const items=Array.from({length:count},(_,i)=>i?{...skill,name:'check-'+i}:skill);
      return response({items:items.slice(payload.offset,payload.offset+payload.limit),count});
    }
    if(action==='experience_skill')return response({...skill,content:'---\nname: "ci-check"\n---\n# ci-check\n## Steps\n1. Read logs',
      revision:'reviewed',install_targets:[{host:'codex',target:'c'},{host:'dsh',target:'d'},{host:'hermes',target:'h'}]
        .map(t=>({...t,install_status:skillStates[t.target]}))});
    if(action==='experience_skill_install'){
      const results={};
      for(const id of payload.targets){
        results[id]=id==='d'?'conflict':'installed';
        skillStates[id]=id==='d'?'conflict':'already_installed';
      }
      return response({results});
    }
    return response({available:true,can_view_skills:true,items:[item],count:21,categories:['software-engineering-devops','other']});
  };
  const page = setup(handler,undefined,{
    bootstrap:{session_token:'experience-token',experience_bound:true},history,
    onHeaders:headers=>tokens.push(headers['X-Memory-Portal-Session']),
  });
  await page.run("switchTab('experience')");
  assert.equal(page.get('browse-results').hidden,false);
  assert.equal(page.get('memories').hidden,false);
  const [heading, preview] = page.get('memory-list').children[0].children[1].children;
  assert.equal(heading.children[0].textContent, 'Review CI');
  assert.equal(heading.children[2].textContent, '软件工程与运维');
  assert.equal(preview.textContent, item.content);
  assert.equal(page.get('run-dreaming').hidden,true);
  assert.equal(page.get('experience-category').options[1].textContent,'软件工程与运维');
  assert.equal(page.get('experience-category').options[1].value,'software-engineering-devops');
  assert.equal(page.get('run-experience-dreaming').hidden,true);
  assert.equal(heading.children[1].textContent,'有效');
  assert.equal(heading.children[1].className,'badge green');
  const meta=page.get('memory-list').children[0].children.at(-1);
  assert.equal(meta.children.at(-2).textContent,'☺ 0⊖ 0☹ 0');
  assert.equal(meta.children.at(-1).className,'memory-time');
  page.get('memory-filter').value='failure';
  page.get('experience-category').value='software-engineering-devops';
  await page.get('search-form').onsubmit({preventDefault(){}});
  assert.deepEqual(calls.at(-1),['experience_list',{query:'failure',category:'software-engineering-devops',source:null,agent:null,project:null,lifecycle:'active',offset:0,limit:20}]);
  await page.get('memory-list').children[0].children[1].onclick();
  assert.deepEqual(calls.at(-1),['experience_get',{unit_id:'tip'}]);
  assert.match(page.get('experience-detail').textContent,/On a failed job.*CI access.*Inspect the latest log/);
  assert.doesNotMatch(page.get('experience-detail').textContent,/纠正|遗忘/);
  const detail=page.get('experience-detail');
  assert.doesNotMatch(detail.textContent,/任务反馈|我的评价|有帮助|中性|有害|撤回评价/);
  assert.equal(detail.children.some(el=>el.className==='experience-review'),false);
  assert.equal(detail.children[0].className,'experience-intro');
  assert.equal(detail.textContent.split('Review CI').length,2,'show the title only once');
  assert.equal(detail.children[2].className,'experience-step');
  for(const [target,content] of [['build','runner'],['s1','build'],['ci-check','Read the build log']]){
    const link=detail.children.find(el=>el.onclick&&el.textContent.includes(target));
    await link.onclick();
    assert.ok(detail.textContent.includes(content));
    await detail.children[0].onclick();
  }
  assert.doesNotMatch(detail.textContent,/我的评价|撤回评价/);
  page.get('language-toggle').onclick();
  assert.match(page.get('experience-detail').textContent,/When to use/);
  assert.doesNotMatch(detail.textContent,/My assessment|Helpful|Neutral|Harmful|Withdraw assessment/);
  assert.equal(calls.some(([action])=>action==='experience_rate'),false);
  assert.match(detail.textContent,/Software engineering and DevOps/);
  assert.equal(page.get('experience-category').options[1].textContent,'Software engineering and DevOps');
  await page.get('next').onclick();
  assert.deepEqual(calls.at(-1),['experience_list',{query:'failure',category:'software-engineering-devops',source:null,agent:null,project:null,lifecycle:'active',offset:20,limit:20}]);
  assert.equal(page.get('page-info').textContent,'Page 2 of 2');
  page.run("cards('memory-list',[])");
  assert.doesNotMatch(page.get('memory-list').textContent,/Add Memory/i);
  assert.equal(page.get('generated-skills').hidden,false);
  await page.get('generated-skills').onclick();
  assert.equal(page.get('memory-count').hidden,false);
  assert.equal(page.get('memory-count').textContent,'1 skill');
  assert.equal(page.get('memory-controls').hidden,false);
  assert.equal(page.get('memory-pager').hidden,false);
  assert.equal(page.get('page-info').textContent,'Page 1 of 1');
  assert.equal(page.get('previous').disabled,true);
  assert.equal(page.get('next').disabled,true);
  assert.equal(page.get('filter-count').textContent,'');
  page.get('view-grid').onclick();
  assert.equal(page.get('view-grid')['aria-pressed'],'true');
  page.get('view-list').onclick();
  assert.equal(page.get('view-list')['aria-pressed'],'true');
  page.get('select-page').checked=true;
  page.get('select-page').onchange();
  assert.equal(page.get('batch-bar').hidden,false);
  assert.equal(page.get('forget-selected').hidden,true);
  assert.equal(page.get('export-with-source').hidden,true);
  await page.get('copy-selected').onclick();
  assert.match(page.copied.at(-1),/Read logs/);
  page.get('clear-selection').onclick();
  assert.equal(page.get('batch-bar').hidden,true);
  assert.match(page.get('memory-list').textContent,/ci-check.*Inspect failures/);
  await page.get('memory-list').children[0].children[1].onclick();
  assert.deepEqual(calls.at(-1),['experience_skill',{name:'ci-check'}]);
  assert.match(detail.textContent,/Download ZIP.*Steps.*1\. Read logs/);
  await detail.children[0].children.at(-1).children[0].onclick();
  assert.match(page.copied.at(-1),/^---\nname: "ci-check"/);
  const openInstall=()=>detail.querySelectorAll('button').find(b=>b.textContent==='Install to agents').onclick();
  await openInstall();
  const targets=page.get('skill-install-targets'), confirm=page.get('skill-install-confirm');
  const all=page.get('skill-install-all');
  assert.equal(all.hidden,false);
  assert.equal(all.textContent,'Install all (3)');
  assert.match(targets.textContent,/Codex.*DSH.*Desktop and Web.*Hermes/);
  assert.equal(confirm.disabled,true);
  assert.equal(targets.querySelectorAll('input:checked').length,0);
  for(const input of targets.querySelectorAll('input').slice(0,2)){
    input.checked=true;
    input.onchange();
  }
  assert.equal(confirm.disabled,false);
  assert.equal(all.hidden,true);
  assert.equal(confirm.textContent,'Install selected (2)');
  assert.equal(calls.at(-1)[0],'experience_skill');
  await confirm.onclick();
  assert.deepEqual(calls.at(-1),['experience_skill_install',{
    name:'ci-check', revision:'reviewed', targets:['c','d'],
  }]);
  assert.match(targets.textContent,/Installed.*Name taken/);
  assert.equal(confirm.hidden,true);
  page.get('skill-install-cancel').onclick();
  assert.equal(page.get('skill-install-dialog').open,false);
  assert.match(detail.textContent,/Installed on 1 of 3/);
  await openInstall();
  assert.match(targets.textContent,/Already installed.*Name taken/);
  assert.equal(all.textContent,'Install all (1)');
  assert.deepEqual(targets.querySelectorAll('input').map(input=>input.disabled),[true,true,false]);
  const countBefore=calls.length;
  await Promise.all([all.onclick(),all.onclick()]);
  assert.equal(calls.length,countBefore+1);
  assert.deepEqual(calls.at(-1),['experience_skill_install',{
    name:'ci-check',revision:'reviewed',targets:['h'],
  }]);
  assert.match(detail.textContent,/Installed on 2 of 3/);
  page.get('skill-install-cancel').onclick();
  skillStates.d='already_installed';
  await openInstall();
  assert.match(detail.textContent,/Installed on 3 of 3/);
  assert.equal(all.hidden,true);
  assert.equal(confirm.hidden,true);
  assert.match(page.get('skill-install-status').textContent,/installed on all connected clients/);
  page.get('skill-install-cancel').onclick();
  page.get('skill-days').value='7';
  await page.get('skill-days').onchange();
  assert.equal(page.get('memory-count').textContent,'21 skills');
  assert.equal(page.get('page-info').textContent,'Page 1 of 2');
  await page.get('next').onclick();
  assert.deepEqual(calls.at(-1),['experience_skills',{offset:20,limit:20,query:'',days:7}]);
  assert.equal(page.get('page-info').textContent,'Page 2 of 2');
  assert.match(page.get('memory-list').textContent,/check-20/);
  page.get('memory-filter').value='missing';
  await page.run('loadMemories(true)');
  assert.equal(page.get('memory-count').textContent,'0 skills');
  assert.equal(page.get('memory-pager').hidden,true);
  await page.get('reset-filters').onclick();
  assert.equal(page.get('page-info').textContent,'Page 1 of 1');
  await page.get('topic-all').onclick();
  assert.equal(page.get('forget-selected').hidden,false);
  assert.equal(page.get('skill-age-field').hidden,true);
  assert.equal(page.get('generated-skills').hidden,true);
  assert.equal(page.get('memory-count').hidden,false);
  assert.equal(page.get('browse-results').hidden,false);
  assert.equal(page.get('experience-category-field').hidden,true);
  const reloaded = setup(handler,undefined,{history,onHeaders:headers=>tokens.push(headers['X-Memory-Portal-Session'])});
  await reloaded.run("switchTab('experience')");
  assert.ok(tokens.length&&tokens.every(token=>token==='experience-token'));
  assert.equal(reloaded.run('sharedPortal'),false);
}

async function dedicatedVideoSettingsHideOnlyTheDuplicateReadonlyCard() {
  const page=setup(async action=>response({available:true,version:1,apply_state:'applied',fields:[
    field(0.7),{key:'llm.video_vision.target',base:'openai',writable:false,options:['openai']},
  ]}));
  await page.run('loadSettings()');assert.equal(page.get('settings-list').children.length,2);
  page.run('videoModelSettingsAvailable=true;renderSettings()');
  assert.equal(page.get('settings-list').children.length,1,'dedicated video editor replaces duplicate readonly card');
  page.run("fields.find(item=>item.key==='llm.video_vision.target').writable=true;renderSettings()");
  assert.equal(page.get('settings-list').children.length,2,'an independently writable model must stay visible');
}

async function profileSummaryDisplaysAndEditsWithoutLosingConflictingDraft() {
  let body = [
    '## 人物档案', '长期维护记忆服务。', '', '- ', '',
    '## 个人偏好与协作方式', '- **先给结论**', '<img src=x onerror=alert(1)>', '',
    '## 当前阶段与长期目标', '- ', '',
    '## 工作背景与常用环境', '常用项目：agent-memory。',
  ].join('\n');
  let revision = 'original';
  let saves = 0;
  const page = setup(() => assert.fail('unexpected API'), undefined, {
    profileHandler: async (action, payload) => {
      if (action === 'profile_summary_edit') {
        saves++;
        if (payload.revision !== revision) return response({error:'ConflictError'}, false, 409);
        body = payload.body;
        revision = 'saved';
      }
      return response({available:true, body, revision});
    },
  });
  await page.run('loadOverview()');
  const document = () => page.get('profile-summary-body');
  const edit = () => document().children[0].children[0];
  const copy = () => document().children[1];
  assert.deepEqual(copy().children.filter(child => child.tag === 'h3').map(child => child.textContent),
    ['人物档案', '个人偏好与协作方式', '工作背景与常用环境']);
  assert.match(copy().textContent, /先给结论.*<img/);
  assert.match(copy().children[0].children[0].innerHTML, /<svg/);
  assert.deepEqual(copy().children[1].children.map(item => item.textContent), ['长期维护记忆服务。']);
  assert.match(edit().getAttribute('aria-label'), /编辑.*画像/);

  edit().onclick();
  let form = document().children.at(-1);
  let input = form.children[0];
  assert.equal(input.value, body);
  assert.equal(copy().hidden, true);
  const expected = '## 个人偏好与协作方式\n- 回答用中文';
  input.value = expected;
  await form.onsubmit({preventDefault() {}});
  assert.equal(body, expected);
  assert.equal(saves, 1);
  assert.match(copy().textContent, /回答用中文/);
  assert.equal(copy().children.filter(child => child.tag === 'h3').length, 1);
  assert.equal(edit().disabled, false);

  edit().onclick();
  form = document().children.at(-1);
  input = form.children[0];
  input.value = '我的未保存修改';
  body = '# 用户画像\n\n### 用户偏好\nDreaming 的更新';
  revision = 'dreaming';
  await form.onsubmit({preventDefault() {}});
  assert.match(form.children[2].textContent, /草稿仍在编辑框中/);
  assert.equal(input.value, '我的未保存修改');
  await form.children[1].children[0].onclick();
  assert.match(copy().textContent, /用户偏好.*Dreaming 的更新/);
  assert.match(edit().innerHTML, /<svg/);
}

async function profileHeroUsesProfileKeywordsAndAlwaysShowsHistory() {
  let body = '## 人物档案\n维护记忆服务。\n\n## 个人偏好与协作方式\n- **先给结论**：随后补充细节。\n\n'
    + '## 当前阶段与长期目标\n\n## 工作背景与常用环境\n常用项目：agent-memory。';
  let keywords = '技术调研 | 证据优先';
  let completed = null;
  const page = setup(() => assert.fail('unexpected API'), undefined, {
    profileHandler: async () => response({available: true, body, keywords, revision: 'r1'}),
    dreamingHandler: async () => response({available: true, completed}),
  });
  await page.run('loadProfileSummary()');
  const hero = page.get('profile-summary-hero');
  const footer = page.get('profile-summary-footer');
  const avatar = () => hero.children[0].children[0].children[0].textContent;
  assert.equal(avatar(), 'M');
  assert.match(hero.textContent, /技术调研/);
  assert.match(hero.textContent, /证据优先/);
  assert.doesNotMatch(hero.textContent, /agent-memory/);
  keywords = undefined;
  await page.run('loadProfileSummary()');
  assert.doesNotMatch(hero.textContent, /技术调研|先给结论|agent-memory/);
  assert.equal(footer.hidden, false);
  assert.match(footer.textContent, /暂无整理记录/);

  const kept = {scope: {session: 'a'}, unit_id: 'same'};
  const retired = {scope: {session: 'b'}, unit_id: 'same'};
  completed = {participating_count: 5, changes: [{kept, retired: {...retired, lifecycle: 'archived'}}],
    at: new Date().toISOString()};
  await page.run('loadDreamingActivity()');
  assert.match(footer.textContent, /5 条记忆参与整理.*合并 1 条.*归档 1 条/);

  body = body.replace('维护记忆服务。', '- **昵称**：小明');
  await page.run('loadProfileSummary()');
  assert.equal(avatar(), '小');
}

async function dreamingChangesShowOnlyActualMemoryChanges() {
  const completed = {
    changes: [], profile_available: true, summary_paths: ['memory/memory_summary.md'],
    at: new Date().toISOString(),
  };
  const page = setup((action, payload) => {
    assert.equal(action, 'get');
    assert.equal(payload.unit_id, 'old');
    return response({...unit('爱吃苹果'), id: 'old', lifecycle: 'archived'});
  }, undefined, {
    dreamingHandler: async () => response({available: true, completed}),
  });
  const trigger = page.get('dreaming-changes');
  const panel = page.get('dreaming-results');
  const list = page.get('memory-list');
  list.textContent = '现有记忆';

  await page.run('loadDreamingActivity()');
  assert.equal(trigger.hidden, true);
  assert.equal(panel.hidden, true);

  completed.changes = [{
    action: 'duplicate',
    retired: {scope: {}, unit_id: 'old', title: '爱吃苹果', excerpt: '一段很长的旧记忆正文', lifecycle: 'archived'},
    kept: {scope: {}, unit_id: 'kept', title: '喜欢苹果', excerpt: '一段很长的保留记忆正文'},
  }];
  await page.run('loadDreamingActivity()');
  assert.equal(trigger.hidden, false);
  trigger.onclick();
  assert.equal(panel.hidden, false);
  assert.equal(panel.textContent, '合并了 1 条归档了 1 条');
  assert.equal(list.textContent, '现有记忆');
  const [merged, archived] = panel.children[0].children;
  const drawer = page.get('dreaming-change-dialog');
  const changes = page.get('dreaming-change-list');
  merged.onclick();
  assert.equal(drawer.open, true);
  assert.equal(changes.textContent, '爱吃苹果喜欢苹果');
  page.get('close-dreaming-change').onclick();
  archived.onclick();
  assert.equal(changes.textContent, '爱吃苹果');
  await changes.children[0].children[0].onclick();
  assert.equal(drawer.open, false);
  assert.equal(page.get('detail-dialog').open, true);
  trigger.onclick();
  assert.equal(panel.hidden, true);
}

async function dreamingExplainsSubmissionAndJobFailures() {
  let poll;
  let denied = true;
  let job = null;
  const page = setup(async action => {
    if (action === 'evolve') {
      return denied ? response({error:'PermissionDeniedError'}, false, 403)
        : response({job_id:'dreaming-job'});
    }
    assert.equal(action, 'job_status');
    return response(job);
  }, undefined, {
    timers: {clearTimeout, setTimeout(callback, ms) { poll = {callback, ms}; }},
    dreamingHandler: async () => response({available:true, latest:job}),
  });
  const button = page.get('run-dreaming');
  const notice = page.get('notice');
  const activity = page.get('dreaming-status');
  await page.run("switchTab('memories',false)");
  await page.run('loadDreamingActivity()');
  assert.equal(page.get('run-experience-dreaming').hidden,true);
  assert.equal(page.get('organize').hidden,false);
  await button.onclick();
  assert.match(notice.textContent, /没有整理这些记忆的权限/);
  denied = false;

  for (const [type, hint] of [
    ['PermissionDeniedError', /没有整理这些记忆的权限/],
    ['ValidationError', /未通过校验/],
    ['LLMServiceError', /模型服务请求失败/],
    ['LLMTimeoutError', /模型请求超时/],
    ['ConflictError', /变更冲突/],
    ['BackendError', /记忆服务暂时不可用/],
    ['UnknownError', /本次整理未完成/],
  ]) {
    job = {status:'failed', error_type:type, error:'internal gateway response'};
    await button.onclick();
    assert.match(notice.textContent, hint);
    assert.match(activity.textContent, hint);
    assert.doesNotMatch(notice.textContent, /internal gateway response/);
  }

  job = {status:'cancelled'};
  await button.onclick();
  assert.match(notice.textContent, /本次整理已取消/);
  assert.match(activity.textContent, /本次整理已取消/);

  job = {status:'running'};
  page.run('let dreamingTestNow = 0; Date.now = () => (dreamingTestNow += 120000);');
  const slowRun = button.onclick();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(button.disabled, true);
  assert.equal(poll.ms, 15000);
  assert.match(activity.textContent, /整理仍在进行.*自动刷新/);
  job = {status:'succeeded'};
  poll.callback();
  await slowRun;
  assert.equal(page.run('snapshot'), 's');
  assert.equal(button.disabled, false);
  assert.doesNotMatch(activity.textContent, /未完成|已取消/);
}

async function profileSummaryUpdateUsesExistingJobs() {
  let body = '';
  let poll;
  let keywords = '';
  let nextStatus = 'succeeded';
  let profileUpdated = false;
  const actions = [];
  const page = setup(async (action, payload) => {
    actions.push(action);
    if (action === 'evolve') {
      assert.deepEqual(payload, {});
      return response({job_id:'summary-job'});
    }
    assert.equal(action, 'job_status');
    assert.deepEqual(payload, {job_id:'summary-job'});
    if (nextStatus === 'succeeded') body ||= '先给结论。';
    return response({status:nextStatus, profile_updated:profileUpdated});
  }, undefined, {
    timers: {clearTimeout, setTimeout(callback, ms) { poll = {callback, ms}; }},
    profileHandler: async () => response({available:true, body, keywords, revision:'summary'}),
    dreamingHandler: async action => {
      actions.push(action);
      return response({jobs: [], changes: []});
    },
  });
  await page.run('loadProfileSummary()');
  const button = page.get('update-profile-summary');
  assert.equal(button.hidden, false);
  assert.equal(page.get('profile-summary-body').children[2].hidden, true, 'short profile needs no toggle');
  const update = button.onclick();
  assert.equal(button.disabled, true);
  assert.match(page.get('profile-summary-footer').textContent, /正在根据新增记忆整理摘要/);
  assert.doesNotMatch(page.get('profile-summary-status').textContent, /正在根据新增记忆整理摘要/);
  await button.onclick();
  await update;
  assert.deepEqual(actions, ['dreaming_activity', 'evolve', 'job_status', 'dreaming_activity']);
  assert.equal(page.get('profile-summary-body').children[1].textContent, '先给结论。');
  assert.match(page.get('profile-summary-status').textContent, /已更新/);
  await button.onclick();
  assert.equal(page.get('profile-summary-status').textContent, '');
  nextStatus = 'failed';
  await button.onclick();
  assert.equal(page.get('profile-summary-body').children[1].textContent, '先给结论。');
  assert.match(page.get('profile-summary-status').textContent, /请重试/);
  assert.equal(button.disabled, false);

  profileUpdated = true;
  body = '出行优先坐高铁。';
  keywords = '高铁';
  await button.onclick();
  assert.equal(page.get('profile-summary-body').children[1].textContent, body);
  assert.match(page.get('profile-summary-hero').textContent, /高铁/);
  assert.match(page.get('profile-summary-status').textContent, /画像已更新.*整理.*未.*完成/);
  assert.equal(button.disabled, false);

  actions.length = 0;
  page.run('let summaryNow = 0; Date.now = () => (summaryNow += 120000);');
  nextStatus = 'running';
  const slowUpdate = button.onclick();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(poll.ms, 15000);
  assert.equal(button.disabled, true);
  assert.match(page.get('profile-summary-status').textContent, /整理仍在进行.*自动刷新/);
  await button.onclick();
  nextStatus = 'succeeded';
  body = '你平时骑自行车上班。';
  keywords = '自行车通勤';
  poll.callback();
  await slowUpdate;
  assert.deepEqual(actions, ['evolve', 'job_status', 'job_status', 'dreaming_activity']);
  assert.equal(page.get('profile-summary-body').children[1].textContent, body);
  assert.match(page.get('profile-summary-hero').textContent, /自行车通勤/);
  assert.match(page.get('profile-summary-status').textContent, /已更新/);
  assert.equal(button.disabled, false);
}

async function swarmConnectionsRequireExplicitRestoreConsent() {
  const client = {host:'codex', variant:'', status:'available', found:true, target:'probe'};
  const state = {availability:'ready', clients:[client], auto_connect:false,
    scanned:true, busy:false, issues:[], swarm_managed:true, swarm_restore:[], swarm_pending:[]};
  const actions = [];
  const page = setup((verb, body) => {
    assert.equal(verb, 'agent_connections');
    actions.push(body);
    return response(state);
  });
  await page.run("switchTab('agents')");
  const connect = () => page.get('agent-cards').children[0].children[1].onclick();
  await connect();
  assert.equal(page.get('agent-consent-dialog').open, true);
  assert.equal(page.get('agent-swarm-consent').hidden, false);
  assert.equal(page.get('agent-swarm-restore').checked, false);
  page.get('agent-swarm-restore').checked = true;
  await page.get('agent-confirm-enable').onclick();
  assert.equal(actions.at(-1).swarm_restore, true);
  await connect();
  assert.equal(page.get('agent-swarm-restore').checked, false);
  await page.get('agent-confirm-enable').onclick();
  assert.equal(actions.at(-1).swarm_restore, undefined);
  await connect();
  page.get('agent-swarm-restore').checked = true;
  state.busy = true;
  await page.get('agent-confirm-enable').onclick();
  state.busy = false;
  state.confirmation = {
    host:'codex', target:'probe', replacement_token:'a'.repeat(64), items:[],
  };
  await page.run('loadAgents()');
  assert.equal(page.get('agent-replace-dialog').open, true);
  delete state.confirmation;
  await page.get('agent-confirm-replace').onclick();
  assert.equal(actions.at(-1).swarm_restore, true);
  assert.equal(actions.at(-1).replacement_token, 'a'.repeat(64));
  Object.assign(client, {status:'connected', target:'codex-example', verify_target:'codex-example'});
  state.worker_connections = [];
  await page.run('loadAgents()');
  const buttons = () => page.get('agent-cards').children[0].children[1].children;
  assert.equal(buttons().length, 2, 'Existing connections only offer verify and disconnect');
  state.worker_connections = ['codex-example'];
  state.issues = ['restore_not_saved'];
  await page.run('loadAgents()');
  assert.equal(buttons().length, 3);
  assert.equal(page.get('agent-message').textContent, page.run("textOf(msg('agentRestoreNotSaved'))"));
  state.issues = [];
  await buttons()[1].onclick();
  assert.equal(actions.at(-1).action, 'set_restore');
  assert.equal(actions.at(-1).swarm_restore, true);
  state.swarm_pending = [{target:'codex-example', state:'cleanup'}];
  state.swarm_restore = ['codex-example'];
  state.clients = [{host:'dsh', variant:'desktop', status:'cleanup', found:true, target:null}];
  await page.run('loadAgents()');
  const pending = page.get('agent-cards').children[0];
  assert.equal(pending.children[0].children[2].textContent, '待清理');
  assert.equal(pending.children[1].className, 'agent-note');
  assert.equal(pending.children.length, 2, 'A pending cleanup excludes live connection actions');
  assert.equal(page.get('agent-swarm-pending').hidden, false);
  assert.match(page.get('agent-swarm-message').textContent, /codex-example/);
  await page.get('agent-swarm-options').children[0].onclick();
  assert.equal(actions.at(-1).action, 'set_restore');
  assert.equal(actions.at(-1).swarm_restore, false);
  await page.get('agent-swarm-retry').onclick();
  assert.equal(actions.at(-1).action, 'retry_swarm');
}

async function swarmRestoreReplacementUsesTargetedRestoreAction() {
  const key = 'dsh-old';
  const client = {
    host:'dsh', variant:'web', status:'cleanup', found:true, target:null,
  };
  const state = {
    availability:'ready', clients:[client], auto_connect:false, scanned:true, busy:false,
    issues:['replacement_required'], swarm_managed:true, worker_connections:[],
    swarm_restore:[key], swarm_pending:[{host:'dsh', target:key, state:'cleanup'}],
    confirmation:{
      host:'dsh', target:'dsh:web:/tmp/dsh', variant:'web', operation:'restore',
      install_id:key, replacement_token:'d'.repeat(64),
      items:[{
        layer:'mcp', action:'replace', name:'jiuwen-memory',
        path:'/tmp/dsh/profiles/web/cordis.patch.yml',
      }],
    },
  };
  const actions = [];
  const page = setup((verb, body) => {
    assert.equal(verb, 'agent_connections');
    actions.push(body);
    if (body.action === 'retry_swarm' && body.replacement_token) {
      state.busy = false;
      state.issues = [];
      delete state.confirmation;
      state.swarm_pending = [];
      Object.assign(client, {status:'connected', target:key, verify_target:key});
    }
    return response(state);
  });

  await page.run("switchTab('agents')");

  assert.equal(page.get('agent-replace-dialog').open, true);
  assert.equal(
    page.get('agent-replace-title').textContent,
    '替换 DSH Web UI 的现有接入？'
  );
  assert.match(page.get('agent-swarm-message').textContent, /等待确认替换配置后恢复/);
  const beforeCancel = actions.length;
  page.get('agent-cancel-replace').onclick();
  assert.equal(page.get('agent-replace-dialog').open, false);
  assert.equal(actions.length, beforeCancel);

  await page.get('agent-swarm-retry').onclick();
  assert.equal(actions.at(-1).action, 'retry_swarm');
  assert.equal(actions.at(-1).replace, undefined);
  assert.equal(page.get('agent-replace-dialog').open, true);

  await page.get('agent-confirm-replace').onclick();
  const request = actions.at(-1);
  assert.equal(request.action, 'retry_swarm');
  assert.equal(request.target, key);
  assert.equal(request.replace, true);
  assert.equal(request.replacement_token, 'd'.repeat(64));
  assert.equal(request.swarm_restore, undefined);
  assert.equal(page.get('agent-replace-dialog').open, false);
}

async function workBuddyConnectsDirectlyAndShowsClientAuthorization() {
  for (const variant of ['community', 'enterprise']) {
    const client = {host:'workbuddy', variant, status:'available', found:true, target:'probe'};
    const state = {availability:'ready', clients:[client], auto_connect:true,
      scanned:true, busy:false, issues:[]};
    const actions = [];
    const page = setup((verb, body) => {
      assert.equal(verb, 'agent_connections');
      actions.push(body.action);
      if (body.action === 'connect') {
        assert.equal(body.target, 'probe');
        Object.assign(client, {status:'connected', target:'install',
          verify_target:'install', connect_target:'probe'});
      }
      return response(state);
    });
    await page.run("switchTab('agents')");
    if (variant === 'enterprise') {
      assert.equal(page.get('agent-cards').children.length, 0);
      assert.equal(page.get('agent-count').textContent, '已发现 0 个 · 已接入 0 个');
      continue;
    }
    await page.get('agent-cards').children[0].children[1].onclick();
    assert.equal(actions.filter(action => action === 'connect').length, 1);
    assert.ok(!page.get('agent-consent-dialog').open);
    assert.match(page.get('agent-cards').textContent, /连接器管理页.*自定义连接器.*授权/);
    const buttons = page.get('agent-cards').children[0].children
      .find(child => child.className === 'agent-actions').children;
    assert.equal(
      buttons.some(button => ['接入', '重新接入'].includes(button.textContent)),
      false,
      'a connected card must not also offer another connect action'
    );
    assert.ok(buttons.some(button => button.textContent === '验证连接'));
    assert.ok(buttons.some(button => button.textContent === '断开接入'));
  }
}

async function agentReplacementWaitsForExplicitConfirmation() {
  const target = 'hermes-probe';
  const client = {
    host:'hermes', variant:'default', status:'available', found:true, target,
  };
  const state = {
    availability:'ready', clients:[client], scanned:true, busy:false, issues:[],
  };
  const requests = [];
  let releaseReplacement;
  const page = setup((verb, body) => {
    assert.equal(verb, 'agent_connections');
    requests.push(body);
    if (body.action !== 'connect') return response(state);
    if (body.action === 'connect' && !body.replace) {
      state.issues = ['replacement_required'];
      state.confirmation = {
        host:'hermes', target,
        items:[{
          layer:'mcp', action:'replace', name:'jiuwen-memory',
          path:'/tmp/hermes/config.yaml',
        }],
        replacement_token:'a'.repeat(64),
      };
      return response(state);
    }
    assert.equal(body.action, 'connect');
    assert.equal(body.target, target);
    assert.equal(body.replace, true);
    assert.equal(body.replacement_token, 'a'.repeat(64));
    state.busy = true;
    return new Promise(resolve => {
      releaseReplacement = () => {
        state.busy = false;
        state.issues = [];
        delete state.confirmation;
        Object.assign(client, {
          status:'connected', target:'hermes-install', verify_target:'hermes-install',
          connect_target:target,
        });
        resolve(response(state));
      };
    });
  });
  const connectButton = () => page.get('agent-cards').children[0].children
    .find(child => child.tag === 'button');
  const connectRequests = () => requests.filter(body => body.action === 'connect');

  await page.run("switchTab('agents')");
  await connectButton().onclick();
  assert.equal(page.get('agent-replace-dialog').open, true);
  assert.match(
    page.get('agent-replace-entries').textContent,
    /\[mcp\] replace jiuwen-memory.*\/tmp\/hermes\/config\.yaml/
  );
  assert.equal(connectRequests().length, 1);

  page.get('agent-cancel-replace').onclick();
  assert.equal(page.get('agent-replace-dialog').open, false);
  assert.equal(connectRequests().length, 1, 'cancel must not submit another connect request');

  await connectButton().onclick();
  assert.equal(page.get('agent-replace-dialog').open, true);
  assert.equal(page.run('agentSending'), false);
  assert.notEqual(page.run('agentReplacement'), null);
  const pending = page.get('agent-confirm-replace').onclick();
  await new Promise(resolve => setImmediate(resolve));

  assert.equal(connectRequests().length, 3);
  assert.equal(connectRequests()[2].replace, true);
  assert.equal(connectRequests()[2].replacement_token, 'a'.repeat(64));
  assert.equal(page.run('agentState.issues.length'), 0);
  assert.doesNotMatch(
    page.get('agent-message').textContent,
    /检测到旧接入配置|同名配置已存在/
  );
  releaseReplacement();
  await pending;
  assert.match(page.get('agent-cards').textContent, /已接入/);
}

async function autoConnectReplacementUsesExplicitConfirmation() {
  const target = 'codex-probe';
  const client = {
    host:'codex', variant:'', status:'available', found:true, target,
  };
  const state = {
    availability:'ready', clients:[client], auto_connect:false,
    service_home:'/tmp/memory', scanned:true, busy:false, issues:[], confirmation:null,
  };
  const requests = [];
  const page = setup((verb, body) => {
    assert.equal(verb, 'agent_connections');
    requests.push(body);
    if (body.action === 'status') return response(state);
    if (body.action === 'enable') {
      state.auto_connect = true;
      state.issues = ['replacement_required'];
      state.confirmation = {
        host:'codex', target, replacement_token:'b'.repeat(64),
        items:[{
          layer:'mcp', action:'replace', name:'jiuwen-memory',
          path:'/tmp/codex/config.toml',
        }],
      };
      return response(state);
    }
    assert.equal(body.action, 'connect');
    assert.equal(body.target, target);
    assert.equal(body.replace, true);
    assert.equal(body.replacement_token, 'b'.repeat(64));
    state.issues = [];
    state.confirmation = null;
    Object.assign(client, {
      status:'connected', target:'codex-install',
      verify_target:'codex-install', connect_target:target,
    });
    return response(state);
  });

  await page.run("switchTab('agents')");
  await page.get('agent-enable').onclick();
  await page.get('agent-confirm-enable').onclick();

  assert.equal(requests.filter(body => body.action === 'enable').length, 1);
  assert.equal(requests.filter(body => body.action === 'connect').length, 0);
  assert.equal(page.get('agent-replace-dialog').open, true);
  assert.match(page.get('agent-replace-entries').textContent, /jiuwen-memory/);

  await page.get('agent-confirm-replace').onclick();

  assert.equal(requests.filter(body => body.action === 'connect').length, 1);
  assert.equal(page.get('agent-replace-dialog').open, false);
  assert.equal(page.run('agentState.auto_connect'), true);
  assert.match(page.get('agent-cards').textContent, /已接入/);
}

async function agentConnectionsUseConsentAndInstanceTargets() {
  const catalog = [
    ['codex',''], ['dsh','desktop'], ['dsh','web'],
    ['hermes','default'], ['workbuddy',''],
  ].map(([host,variant]) => ({host, variant, hooks:host === 'codex', status:'unscanned', found:false, target:null}));
  const state = {availability:'uninitialized', service_home:'/local/service', document_root:'/local/docs',
    clients:catalog, auto_connect:false, scanned:false, busy:false, issues:[]};
  const actions = [];
  let reloading = false;
  let dshHasSdk = false;
  const page = setup((verb, body) => {
    assert.equal(verb, 'agent_connections');
    actions.push(body);
    if (body.action === 'status' && reloading) {
      reloading = false;
      return response({}, false, 503);
    }
    if (body.action === 'scan') {
      state.scanned = true;
      for (const client of catalog) client.status = 'missing';
      Object.assign(catalog[0], {status:'available',found:true,target:'probe-a'});
    } else if (body.action === 'connect') {
      assert.equal(body.target, 'probe-a');
      assert.equal(body.initialize, true);
      state.availability = 'ready';
      delete state.document_root;
      Object.assign(catalog[0], {status:'connected',target:'install-a',verify_target:'install-a'});
      reloading = true;
      return response({...state, busy:true});
    } else if (body.action === 'disconnect') {
      assert.equal(body.target, 'install-a');
      Object.assign(catalog[0], {status:'disconnected',target:'probe-a'});
      delete catalog[0].verify_target;
    } else if (body.action === 'verify') {
      assert.equal(body.target, 'dsh-old');
      catalog[1].status = dshHasSdk ? 'connected' : 'failed';
      if (dshHasSdk) delete catalog[1].issue;
      else catalog[1].issue = 'mcp_missing';
    } else if (body.action === 'enable' || body.action === 'disable') {
      state.auto_connect = body.action === 'enable';
    }
    return response(state);
  });
  await page.run("switchTab('agents')");
  const grid = page.get('agent-cards');
  const codexAction = () => grid.children[0].children[1];
  assert.equal(grid.children.length, 5);
  assert.ok(grid.children.every(row => row.children.length === 1), 'unscanned rows contain just the heading');
  assert.doesNotMatch(grid.textContent, /MCP|Hook|自动召回|问答记录/i);
  const workbuddyImage = grid.children.at(-1).children[0].children[0];
  assert.equal(workbuddyImage.src, '/portal/assets/agent-workbuddy.png');
  assert.equal(page.get('agent-policy-actions').hidden, false);
  assert.equal(page.get('agent-count').textContent, '支持 5 个客户端');
  page.get('agent-enable').onclick();
  assert.equal(page.get('agent-consent-dialog').open, true);
  assert.match(page.get('agent-destination').textContent, /\/local\/docs/);
  assert.match(page.get('agent-consent-copy').textContent, /记录已绑定任务的问答/);
  assert.doesNotMatch(page.get('agent-consent-copy').textContent, /MCP|Hook/i);
  page.get('agent-cancel-enable').onclick();
  assert.equal(page.get('agent-consent-dialog').open, false);
  assert.deepEqual(actions.map(action => action.action), ['status']);
  assert.match(grid.textContent, /DSH Web UI待扫描/);
  await page.get('agent-scan').onclick();
  assert.match(grid.textContent, /WorkBuddy未发现/);
  assert.equal(grid.children[4].children.length, 1, 'missing clients show only the heading and status');
  assert.equal(page.get('agent-enable').textContent, '开启自动接入');
  await codexAction().onclick();
  assert.equal(page.get('agent-consent-dialog').open, true);
  assert.match(page.get('agent-consent-title').textContent, /Codex/);
  page.get('agent-cancel-enable').onclick();
  assert.equal(page.get('agent-consent-dialog').open, false);
  assert.equal(actions.some(a => a.action === 'connect'), false);
  await codexAction().onclick();
  await page.get('agent-confirm-enable').onclick();
  assert.equal(page.get('agent-consent-dialog').open, false);
  assert.ok(page.get('agent-scan').disabled);
  assert.equal(page.get('agent-message').textContent, '', 'tracked connect keeps progress inline');
  await page.run('loadAgents()'); // transient 503 during the host write
  await page.run('loadAgents()');
  assert.equal(actions.filter(action => action.action === 'connect').length, 1);
  assert.doesNotMatch(grid.children[0].textContent, /MCP|Hook|自动召回|问答记录/i);
  Object.assign(catalog[0], {found:false, label:'old-codex'});
  await page.run('loadAgents()');
  const codexActions = codexAction();
  assert.equal(codexActions.className, 'agent-actions');
  assert.equal(codexActions.children.length, 2);
  codexActions.children[1].onclick();
  assert.equal(page.get('agent-disconnect-dialog').open, true);
  assert.match(page.get('agent-disconnect-title').textContent, /Codex · old-codex/);
  assert.match(page.get('agent-disconnect-copy').textContent, /保留你修改过的条目/);
  page.get('agent-cancel-disconnect').onclick();
  assert.equal(page.get('agent-disconnect-dialog').open, false);
  assert.equal(catalog[0].status, 'connected');
  codexActions.children[1].onclick();
  await page.get('agent-confirm-disconnect').onclick();
  assert.equal(codexAction().textContent, '重新接入');
  assert.equal(grid.children[0].children[0].children[2].className, 'badge');
  page.get('agent-enable').onclick();
  assert.equal(page.get('agent-consent-dialog').open, true);
  page.get('agent-cancel-enable').onclick();
  assert.equal(page.get('agent-consent-dialog').open, false);
  assert.equal(actions.some(action => action.action === 'enable'), false);
  page.get('agent-enable').onclick();
  await page.get('agent-confirm-enable').onclick();
  assert.equal(page.get('agent-enable').textContent, '关闭自动接入');
  await page.get('agent-enable').onclick();
  assert.equal(state.auto_connect, false);
  Object.assign(catalog[1], {status:'unverified', found:true, target:'dsh-old', verify_target:'dsh-old'});
  await page.run('loadAgents()');
  const dshRow = () => grid.children[1];
  assert.match(dshRow().textContent, /DSH 桌面版待验证/);
  assert.equal(dshRow().children[0].children[2].className, 'badge amber');
  assert.match(page.get('agent-count').textContent, /已接入 0 个/);
  const verifyDsh = () => dshRow().children[1].children[0].onclick();
  await verifyDsh();
  assert.match(dshRow().textContent, /接入异常/);
  assert.match(dshRow().textContent, /缺少 Python 包 mcp/);
  assert.doesNotMatch(dshRow().textContent, /连接验证通过/);
  assert.match(page.get('agent-count').textContent, /已接入 0 个/);
  dshHasSdk = true;
  await verifyDsh();
  assert.match(dshRow().textContent, /DSH 桌面版已接入/);
  assert.match(dshRow().textContent, /连接验证通过/);
  assert.doesNotMatch(dshRow().textContent, /mcp/i);
  assert.match(page.get('agent-count').textContent, /已接入 1 个/);
  state.issues = ['connect_failed:codex:project_space_denied', 'connect_failed:hermes'];
  await page.run('loadAgents()');
  assert.equal(page.get('agent-message').textContent,
    'Codex 接入未完成。本机记忆服务拒绝了项目空间的接入请求（HTTP 403）。\nHermes 接入未完成。');
  page.get('language-toggle').onclick();
  assert.match(page.get('agent-message').textContent, /denied access to the project space \(HTTP 403\)/);
  state.issues = ['scan_state_failed:hermes:scan_ignore_restore_failed'];
  await page.run('loadAgents()');
  assert.match(page.get('agent-message').textContent,
    /previous ignored state could not be cleared/i);
  assert.match(page.get('agent-message').textContent, /scan include/);
  state.issues = ['scan_state_failed:hermes:scan_runtime_save_failed'];
  await page.run('loadAgents()');
  assert.match(page.get('agent-message').textContent,
    /scan runtime state could not be saved/i);
  assert.match(page.get('agent-message').textContent, /sync grant/);
  assert.doesNotMatch(page.get('agent-message').textContent, /scan include/);
  state.issues = ['worker_timeout', 'connect_failed:codex:host_config_conflict'];
  await page.run('loadAgents()');
  assert.match(page.get('agent-message').textContent, /timed out/);
  assert.match(page.get('agent-message').textContent, /same name/);
  state.issues = [];
  assert.match(grid.textContent, /WorkBuddyNot found/);
  assert.doesNotMatch(grid.textContent, /MCP|Hook|automatic recall/i);
  assert.equal(codexAction().textContent, 'Reconnect');
  Object.assign(state, {clients:catalog.map(c => ({...c,status:'unscanned',found:false,target:null})), availability:'unbound', scanned:false});
  await page.run('loadAgents()');
  assert.match(page.get('agent-policy-copy').textContent, /local owner access/);
  state.availability = 'unsupported';
  await page.run('loadAgents()');
  assert.match(page.get('agent-policy-copy').textContent, /this memory instance does not support/i);
  assert.ok(page.get('agent-policy-actions').hidden);
  Object.assign(state, {availability:'ready', service_url:'http://127.0.0.1:8137'});
  await page.run('loadAgents()');
  assert.match(page.get('agent-policy-copy').textContent, /127\.0\.0\.1:8137/);
  assert.equal(page.get('agent-enable').textContent, 'Enable automatic connections');
  assert.ok(!page.get('agent-enable').hidden);
  page.get('agent-enable').onclick();
  assert.match(page.get('agent-destination').textContent, /127\.0\.0\.1:8137/);
  assert.match(page.get('agent-consent-copy').textContent, /24 hours/);
  page.get('agent-cancel-enable').onclick();
  assert.equal(page.get('agent-policy-actions').hidden, false);
  assert.equal(page.get('agent-count').textContent, '5 supported clients');
  assert.equal(grid.children.length, 5);
  assert.match(grid.textContent, /DSH Web UIAwaiting scan/);
}

async function dshConnectOnlyShowsFailureAfterWorkerFinishes(fails) {
  const target = 'dsh-web-probe';
  const client = {host:'dsh', variant:'web', status:'available', found:true, target};
  const state = {availability:'ready', clients:[client], scanned:true, busy:false, issues:[]};
  const requests = [];
  const page = setup((verb, body) => {
    assert.equal(verb, 'agent_connections');
    requests.push(body.action);
    if (body.action === 'connect') {
      assert.equal(body.target, target);
      state.busy = true;
      Object.assign(client, {status:'failed', issue:'connect_failed'});
    }
    return response(state);
  });
  const card = () => page.get('agent-cards').children[0];

  await page.run("switchTab('agents')");
  await card().children.find(child => child.tag === 'button').onclick();
  assert.match(card().textContent, /正在接入/);
  assert.doesNotMatch(card().textContent, /接入异常|接入未完成/);
  if (!fails) {
    Object.assign(client, {status:'connected', target:'install', verify_target:'install',
      connect_target:target});
    delete client.issue;
    await page.run('loadAgents()');
    assert.match(card().textContent, /正在接入/);
    assert.doesNotMatch(card().textContent, /已接入/);
  }
  state.busy = false;
  await page.run('loadAgents()');
  assert.doesNotMatch(card().textContent, /正在接入/);
  assert.match(card().textContent, fails ? /接入未完成/ : /已接入/);
  assert.equal(requests.filter(action => action === 'connect').length, 1);
}

async function conflictingDshCardShowsNoActions() {
  const client = {
    host:'dsh', variant:'desktop', status:'failed', found:true, conflict:true,
    install_ids:['dsh-one', 'dsh-two'], issue:'host_config_conflict', target:null,
  };
  const state = {
    availability:'ready', clients:[client], auto_connect:false, scanned:true,
    busy:false, issues:[],
  };
  const page = setup(() => response(state));

  await page.run("switchTab('agents')");

  const card = page.get('agent-cards').children[0];
  assert.match(card.textContent, /dsh-one, dsh-two/);
  assert.equal(card.children.some(child => child.tag === 'button'), false);
  assert.equal(card.children.some(child => child.className === 'agent-actions'), false);
  assert.equal(card.children[1].className, 'agent-issue');
  client.install_ids = ['dsh-one'];
  client.cleanup_command = "jiuwen-memory disconnect dsh-one --home '/local/service home'";
  await page.run("loadAgents()");
  const retryCard = page.get('agent-cards').children[0];
  assert.equal(retryCard.children[2].className, 'agent-note');
  assert.equal(retryCard.children[3].className, 'agent-cleanup-command');
  assert.equal(retryCard.children[3].textContent, client.cleanup_command);
  assert.equal(retryCard.children.some(child => child.className === 'agent-actions'), false);
  Object.assign(client, {history_importable:true, import_target:'dsh-history'});
  Object.assign(state, {history_import:true, busy:true});
  await page.run("loadAgents()");
  const actions = page.get('agent-cards').children[0].querySelectorAll('button');
  assert.equal(actions.length, 1);
  assert.match(actions[0].textContent, /导入/);
  assert.equal(actions[0].disabled, false);
  state.busy = false;
  await page.run("loadAgents()");
}

async function launcherActionFollowsBackendCapability() {
  for (const status of ['not_ready', 'unverified', 'failed']) {
    for (const supported of [true, false]) {
      const client = {
        host:'dsh', variant:'desktop', status, found:false,
        instance_target:'dsh-instance', launcher_supported:supported,
        issue:'installation_unverified',
      };
      const state = {
        availability:'ready', clients:[client], auto_connect:false, scanned:true,
        busy:false, issues:[],
      };
      const page = setup(() => response(state));
      await page.run("switchTab('agents')");
      const card = page.get('agent-cards').children[0];
      const hasLauncher = card.querySelectorAll('button')
        .some(button => button.textContent === '指定程序路径');
      assert.equal(hasLauncher, supported);
    }
  }
  const completed = {
    host:'dsh', variant:'desktop', status:'connected', found:true,
    instance_target:'dsh-instance', launcher_supported:true,
  };
  const page = setup(() => response({
    availability:'ready', clients:[completed], auto_connect:false, scanned:true,
    busy:false, issues:[],
  }));
  await page.run("switchTab('agents')");
  const card = page.get('agent-cards').children[0];
  assert.equal(card.querySelectorAll('button')
    .some(button => button.textContent === '指定程序路径'), false);
}

async function disconnectedDshWebImportsSharedHistory() {
  const client = {host:'dsh', variant:'web', status:'disconnected', found:true, target:'web',
    import_target:'dsh-history', history_importable:true};
  const calls = [];
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') {
      return response({availability:'ready', clients:[client], scanned:true, busy:false,
        issues:[], history_import:true});
    }
    calls.push(body);
    if (body.action === 'preview') return response({plan_id:'plan', added:1, egress:[]});
    if (body.action === 'apply') return response({job:{
      job_id:'job', state:'complete', created_memories:0, created_experiences:1,
    }});
    return response({roots:['dsh'], types:['session_turn','trajectory'], source_id:'source'});
  });
  await page.run("switchTab('agents')");
  const actions = page.get('agent-cards').children[0].children[1];
  await actions.children.find(btn => btn.textContent === '导入历史记忆').onclick();
  assert.deepEqual(calls, [{action:'options', source_key:'dsh-history'}]);
  assert.match(page.get('agent-import-title').textContent, /DSH Web UI/);
  assert.match(page.get('agent-import-sources').textContent, /共用.*会话历史/);
  assert.equal(page.get('agent-import-summary').textContent, '');
  const history = page.get('agent-import-types').querySelector('input');
  assert.equal(history.value, 'session_turn');
  assert.equal(history.checked, false);
  assert.equal(page.get('agent-import-types').textContent, '从历史对话提取记忆');
  assert.equal(page.get('agent-import-tools').hidden, true);
  history.checked = true;
  history.onchange();
  assert.equal(page.get('agent-import-tools').hidden, false);
  assert.equal(page.get('submit-agent-import').disabled, false);
  await page.get('submit-agent-import').onclick();
  await page.get('submit-agent-import').onclick();
  assert.deepEqual(calls.slice(1), [
    {action:'preview', source_key:'dsh-history', source_id:'source', types:['session_turn','trajectory']},
    {action:'apply', source_key:'dsh-history', plan_id:'plan'},
  ]);
  assert.match(page.get('agent-import-summary').textContent, /新增普通记忆 0 条，经验记忆 1 条/);
}

async function unavailableHistoryDoesNotShowImportButton() {
  const client = {host:'workbuddy', variant:'community', status:'connected', found:true,
    target:'workbuddy-install', import_target:'workbuddy-history', history_importable:false};
  const page = setup((verb) => {
    assert.equal(verb, 'agent_connections');
    return response({availability:'ready', clients:[client], scanned:true, busy:false,
      issues:[], history_import:true});
  });
  await page.run("switchTab('agents')");
  const labels = page.get('agent-cards').children[0].children
    .flatMap(child => child.children)
    .map(button => button.textContent);
  assert.ok(!labels.includes('导入历史记忆'));
}

async function agentVerificationShowsTheResultInTheSelectedRow() {
  const clients = ['desktop','web'].map(variant => ({
    host:'dsh', variant, status:'connected', found:true, target:null, verify_target:'shared-install',
  }));
  clients[1].label = 'other-home';
  clients[0].import_target = 'shared-install';
  clients[0].history_importable = true;
  const state = {availability:'ready', clients, auto_connect:false, scanned:true, busy:false,
    issues:[], history_import:true};
  let loseVerifyReply = false;
  let loseStatusReply = false;
  let attempts = 0;
  let scheduledPoll;
  const timers = {
    setTimeout(callback) { scheduledPoll = callback; return callback; },
    clearTimeout(timer) { if (timer === scheduledPoll) scheduledPoll = null; },
  };
  const page = setup((verb, body) => {
    if (verb === 'agent_import') {
      assert.deepEqual(body, {action:'options', source_key:'shared-install'});
      return response({roots:['dsh'], types:['session_turn'], source_id:'shared-source'});
    }
    assert.equal(verb, 'agent_connections');
    if (body.action === 'status') {
      if (!loseStatusReply) return response(state);
      loseStatusReply = false;
      return response({}, false, 503);
    }
    if (body.action === 'disable') {
      state.auto_connect = false;
      return response({...state, busy:true});
    }
    assert.deepEqual(body, {action:'verify',target:'shared-install'});
    attempts++;
    return loseVerifyReply ? response({}, false, 503) : response({...state, busy:true});
  }, undefined, {timers});
  await page.run("switchTab('agents')");
  const rows = page.get('agent-cards');
  assert.equal(rows.children[1].children[0].children[1].textContent, 'DSH Web UI (other-home)');
  const actions = index => rows.children[index].children[1];
  assert.deepEqual(actions(0).children.map(btn => btn.textContent), ['验证连接', '导入历史记忆']);
  assert.deepEqual(actions(1).children.map(btn => btn.textContent), ['验证连接']);
  await actions(0).children[1].onclick();
  assert.match(page.get('agent-import-title').textContent, /DSH 桌面版/);
  page.get('agent-import-dialog').close();
  const verify = () => actions(0).children[0];
  const first = verify().onclick();
  assert.equal(verify().textContent, '正在验证…');
  assert.equal(verify().disabled, true);
  assert.equal(page.get('agent-message').textContent, '', 'do not show top working banner for row verify');
  await first;
  assert.equal(verify().textContent, '正在验证…', 'keep progress visible while the worker is busy');
  assert.equal(page.get('agent-message').textContent, '');
  assert.doesNotMatch(rows.children[1].textContent, /正在验证|连接验证通过/);
  await scheduledPoll();
  assert.match(rows.children[0].textContent, /连接验证通过/);
  assert.doesNotMatch(rows.children[1].textContent, /连接验证通过/);
  assert.equal(verify().disabled, false);
  page.get('language-toggle').onclick();
  assert.match(rows.children[0].textContent, /Connection verified/);
  page.get('language-toggle').onclick();

  loseVerifyReply = true;
  await verify().onclick();
  await scheduledPoll();
  assert.equal(attempts, 2, 'refresh status without replaying the verification');
  assert.match(rows.children[0].textContent, /未能确认本次验证结果/);
  assert.doesNotMatch(rows.children[0].textContent, /连接验证通过/);

  loseVerifyReply = false;
  await verify().onclick();
  loseStatusReply = true;
  await scheduledPoll();
  await scheduledPoll();
  assert.match(rows.children[0].textContent, /未能确认本次验证结果/);
  assert.doesNotMatch(rows.children[0].textContent, /连接验证通过/);

  await verify().onclick();
  state.issues = ['worker_failed'];
  await scheduledPoll();
  assert.match(rows.children[0].textContent, /未能确认本次验证结果/);
  assert.doesNotMatch(rows.children[0].textContent, /连接验证通过/);

  state.issues = [];
  state.auto_connect = true;
  await page.run('loadAgents()');
  await verify().onclick();
  await page.get('agent-enable').onclick();
  assert.equal(verify().textContent, '正在验证…');
  await scheduledPoll();
  assert.match(rows.children[0].textContent, /连接验证通过/);
  assert.equal(verify().disabled, false);
  await page.run("switchTab('agents')");
  assert.doesNotMatch(rows.textContent, /未能确认本次验证结果|连接验证通过/);
}

async function agentRequestFailuresCanRetryWithoutLosingFeedback() {
  const client = {host:'codex', variant:'', status:'available', found:true, target:'codex'};
  const state = {availability:'ready', clients:[client], auto_connect:false, scanned:true,
    busy:false, issues:[]};
  let connectError = 403;
  let statusError = 0;
  const page = setup((verb, body) => {
    assert.equal(verb, 'agent_connections');
    if (body.action === 'status') return statusError ? response({}, false, statusError) : response(state);
    assert.equal(body.action, 'connect');
    return response({}, false, connectError);
  });
  await page.run("switchTab('agents')");
  const connect = () => page.get('agent-cards').children[0].children[1];
  const retry = page.get('agent-retry');
  await connect().onclick();
  assert.equal(connect().disabled, false);
  assert.equal(connect().textContent, '接入');
  assert.equal(retry.hidden, false);
  await retry.onclick();
  assert.equal(page.get('agent-policy-actions').hidden, false);
  assert.equal(page.get('agent-scan').hidden, false);

  connectError = 409;
  statusError = 403;
  await connect().onclick();
  assert.equal(retry.hidden, false);
  assert.equal(page.get('agent-message').textContent, page.run("textOf(msg('agentUnavailable'))"));
  statusError = 0;
  await retry.onclick();
  assert.equal(page.get('agent-scan').hidden, false);
}

async function agentHistoryAndConnectShareOneActionBar(status) {
  const client = {host:'codex', variant:'', status, found:true,
    target:'codex-probe', import_target:'codex-history', history_importable:true};
  const state = {availability:'ready', clients:[client], scanned:true, busy:false,
    issues:[], history_import:true, import_jobs:{}};
  const calls = [];
  const page = setup((verb, body) => {
    calls.push({verb, ...body});
    if (verb === 'agent_connections') return response(state);
    assert.equal(verb, 'agent_import');
    assert.equal(body.action, 'options');
    assert.equal(body.source_key, client.import_target);
    return response({roots:['codex/memories'], types:['fact'], source_id:'source', egress:[]});
  });
  await page.run("switchTab('agents')");
  const card = page.get('agent-cards').children[0];
  assert.equal(card.children.length, 2, 'the heading and a single action bar occupy the grid');
  if (status === 'not_connected') assert.match(card.textContent, /未接入此服务/);
  const actions = card.children[1];
  assert.equal(actions.className, 'agent-actions');
  assert.deepEqual(actions.children.map(button => button.textContent),
    ['导入历史记忆', status === 'disconnected' ? '重新接入' : '接入']);
  await actions.children[0].onclick();
  assert.equal(page.get('agent-import-dialog').open, true);
  page.get('agent-import-dialog').close();
  await actions.children[1].onclick();
  assert.ok(calls.some(call => call.verb === 'agent_connections'
    && call.action === 'connect' && call.target === client.target));
}

async function agentImportRequiresPreviewBeforeWriting(changedEgress = false) {
  const client = {host:'codex', variant:'', status:'connected', found:true,
    target:'codex-install', import_target:'codex-import', history_importable:true};
  const state = {
    availability:'ready', clients:[client], scanned:true, busy:false, issues:[],
    history_import:true, import_jobs:{},
  };
  const counts = {added:2, updated:0, already_imported:0, skipped:0, failed:0, unconfirmed:0, egress:[]};
  const actions = [];
  let empty = true;
  let retried = false;
  let poll;
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') return response(state);
    assert.equal(verb, 'agent_import');
    assert.equal(body.source_key, client.import_target);
    actions.push(body.action);
    if (body.action === 'options') {
      return response({
        roots:['codex/memories'], types:['fact', 'session_turn'], source_id:'source', egress:[],
        job:state.import_jobs[client.import_target],
      });
    }
    if (body.action === 'preview') {
      if (body.retry_job_id) {
        assert.equal(body.retry_job_id, 'job');
        assert.equal(body.types, undefined);
        return response({...counts, added:1, plan_id:'retry-plan',
          egress:[{component:'llm.default', destination:'https://model.example'}],
          retry_requires_confirmation:changedEgress});
      }
      assert.deepEqual(body.types, ['fact']);
      assert.equal(body.source_id, 'source');
      if (empty) return response({...counts, added:0, already_imported:1, truncated:1,
        plan_id:'empty-plan'});
      return response({...counts, unconfirmed:2, plan_id:'plan'});
    }
    assert.deepEqual(body, {action:'apply', source_key:client.import_target, plan_id:retried ? 'retry-plan' : 'plan'});
    const job = retried ? {job_id:'retry-job', ...counts, added:1, created_memories:1,
      state:changedEgress ? 'partial' : 'complete', unconfirmed:changedEgress ? 1 : 0}
      : {...counts, job_id:'job', state:'running', added:0, unprocessed:2};
    state.import_jobs[client.import_target] = job;
    return response({job});
  }, undefined, {timers:{setTimeout(callback) { poll = callback; return callback; }, clearTimeout() {}}});
  await page.run("switchTab('agents')");
  const row = page.get('agent-cards').children[0];
  const invite = row.children.flatMap(child => child.children)
    .find(child => child.textContent === '导入历史记忆');
  await invite.onclick();
  assert.deepEqual(actions, ['options']);
  const choices = page.get('agent-import-types');
  assert.deepEqual(choices.children.map(group => group.textContent),
    ['导入已有记忆', '从历史对话提取记忆']);
  const submit = page.get('submit-agent-import');
  assert.equal(submit.textContent, '预览导入内容');
  await submit.onclick();
  assert.deepEqual(actions, ['options', 'preview']);
  assert.equal(submit.textContent, '预览导入内容');
  assert.equal(page.get('agent-import-summary').textContent,
    '有 1 处来源内容因读取限制未导入。');
  const emptyDetails = page.get('agent-import-job').children[0];
  assert.match(emptyDetails.textContent, /此前已导入 1 项.*1 处来源内容因读取限制未导入/);
  assert.doesNotMatch(emptyDetails.textContent, /已导入 4/);
  assert.ok(!page.get('agent-import-types').querySelector('input').disabled);
  empty = false;
  await submit.onclick();
  assert.equal(submit.textContent, '确认导入');
  assert.equal(page.get('agent-import-summary').textContent,
    '本次待处理 2 项。部分内容的写入结果无法确认。');
  assert.match(page.get('agent-import-job').textContent, /写入结果未知 2 项/);
  await submit.onclick();
  assert.deepEqual(actions, ['options', 'preview', 'preview', 'apply']);
  assert.equal(page.get('agent-import-dialog').open, true);
  assert.equal(submit.disabled, true);
  assert.equal(submit.textContent, '正在导入');
  assert.equal(page.get('agent-import-background').hidden, false);
  assert.match(page.get('agent-import-summary').textContent, /已处理 0 项，待处理 2 项/);
  state.import_jobs[client.import_target] = {
    ...state.import_jobs[client.import_target], added:1, unprocessed:1,
  };
  await poll();
  assert.match(page.get('agent-import-summary').textContent, /已处理 1 项，待处理 1 项/);
  state.import_jobs[client.import_target] = {
    job_id:'job', state:'partial', ...counts, failed:1, retryable:1, unconfirmed:2, created_memories:3,
  };
  await poll();
  assert.equal(page.get('agent-import-summary').textContent,
    '本批新建 3 条记忆，部分内容未完成。');
  assert.equal(page.get('agent-import-options').hidden, true);
  assert.equal(page.get('cancel-agent-import').textContent, '关闭');
  assert.equal(submit.textContent, '预览重试');
  const details = page.get('agent-import-job').children[0];
  assert.equal(details.tag, 'details');
  assert.ok(!details.open);
  assert.equal(details.children[0].textContent, '查看详情');
  assert.match(details.textContent, /新增 2 项.*失败 1 项.*写入结果未知 2 项/);
  assert.match(details.textContent, /其中 1 项可以安全重试/);
  assert.match(details.textContent, /查看该来源的记忆/);
  retried = true;
  await submit.onclick();
  assert.deepEqual(actions, ['options', 'preview', 'preview', 'apply', 'preview']);
  assert.equal(submit.textContent, '确认重试');
  assert.equal(page.get('agent-import-summary').textContent, changedEgress
    ? '请核对本次处理范围和数据去向。本次将重试 1 项失败内容。'
    : '本次将重试 1 项失败内容。');
  if (changedEgress) {
    assert.equal(page.get('agent-import-egress').hidden, false);
    assert.match(page.get('agent-import-egress').textContent, /https:\/\/model\.example/);
  }
  await submit.onclick();
  assert.deepEqual(actions, ['options', 'preview', 'preview', 'apply', 'preview', 'apply']);
  assert.equal(page.get('agent-import-summary').textContent, changedEgress
    ? '本批新建 1 条记忆，部分内容的写入结果无法确认。' : '本批新建 1 条记忆。');
  assert.equal(submit.textContent, '完成');
  await submit.onclick();
  assert.equal(page.get('agent-import-dialog').open, false);
  state.import_jobs[client.import_target].started_at = 1796697958;
  await invite.onclick();
  assert.equal(submit.textContent, '预览导入内容');
  assert.match(page.get('agent-import-job').children[0].children[0].textContent, /^上次导入/);
}

async function agentUnconfirmedNeedsExplicitApproval() {
  const client = {host:'dsh', import_target:'dsh-import'};
  const previous = {job_id:'old', started_at:123, state:'interrupted', unprocessed:4,
    failed:1, retryable:1, unconfirmed:1};
  const scope = {source_id:'source', roots:['history'], types:['session_turn'],
    target:{org:'local', space:'default'}, egress:[{destination:'https://model.example'}]};
  const state = {availability:'ready', clients:[], scanned:true, history_import:true, import_jobs:{}};
  const requests = [];
  let job = previous;
  let unavailable = false;
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') return response(state);
    requests.push(body);
    if (body.action === 'options') return response({...scope, job, unconfirmed_count:1});
    if (body.action === 'preview') {
      if (!body.reimport_unconfirmed) return response({...scope, plan_id:'ordinary',
        added:1, unconfirmed:0, replayed_unconfirmed:1, unconfirmed_kinds:['session_turn'],
        contains_profile:false});
      return response({...scope, plan_id:unavailable ? null : 'unknown', reimport_unconfirmed:true,
        added:unavailable ? 0 : 1, unconfirmed_changed:unavailable ? 0 : 1,
        unconfirmed_unavailable:unavailable ? 1 : 0,
        unconfirmed_kinds:body.plan_id ? ['session_turn'] : ['profile', 'session_turn'],
        contains_profile:!body.plan_id});
    }
    assert.deepEqual(body, {action:'apply', source_key:'dsh-import', plan_id:'unknown'});
    job = {state:'complete', job_id:'new', recovered:1, created_memories:0};
    state.import_jobs[client.import_target] = job;
    return response({job});
  });
  const open = () => page.run(`showAgentImport(${JSON.stringify(client)}, 'DSH')`);
  const details = page.get('agent-import-job');
  const action = name => details.children[0].children.find(el => el.textContent === name);
  const submit = page.get('submit-agent-import');
  const summary = page.get('agent-import-summary');
  await open();
  assert.ok(action('预览重试'));
  assert.ok(action('继续导入未处理项'));
  await action('重试未确定项').onclick();
  assert.deepEqual(requests.at(-1), {action:'preview', source_id:'source', source_key:'dsh-import',
    reimport_unconfirmed:true});
  assert.match(summary.textContent, /1 项内容.*可能产生重复记忆.*最新内容/);
  assert.equal(page.get('agent-import-profile-notice').hidden, false);
  assert.match(page.get('agent-import-egress').textContent, /model.example/);
  assert.equal(submit.textContent, '确认重新导入');
  page.get('cancel-agent-import').onclick();
  assert.equal(requests.some(req => req.action === 'apply'), false);

  job = {...previous, failed:0, retryable:0};
  await open();
  assert.ok(!action('预览重试'));
  await action('继续导入未处理项').onclick();
  assert.equal(submit.textContent, '预览导入内容');
  assert.match(summary.textContent, /未处理/);
  const history = page.get('agent-import-types').querySelector('input');
  history.checked = true;
  history.onchange();
  await submit.onclick();
  assert.deepEqual(requests.at(-1).types, ['session_turn']);
  assert.equal(requests.at(-1).reimport_unconfirmed, undefined);
  assert.equal(submit.textContent, '确认导入');
  assert.match(summary.textContent, /可能产生重复记忆/);
  assert.equal(action('重试未确定项'), undefined);
  assert.equal(requests.some(req => req.action === 'apply'), false);

  await open();
  assert.ok(action('重试未确定项'), 'a newer successful job must not hide older unknown writes');
  job = null;
  unavailable = true;
  await open();
  await action('重试未确定项').onclick();
  assert.match(summary.textContent, /1 项.*无法读取/);
  assert.equal(submit.textContent, '预览导入内容');
}

async function agentImportUsesTerminalUnknownCount(reimport) {
  const client = {host:'codex', import_target:'codex-import'};
  const job = reimport
    ? {state:'interrupted', job_id:'end', reimport_unconfirmed:true, unconfirmed:0,
      unconfirmed_count:1, unprocessed:1}
    : {state:'complete', job_id:'end', unconfirmed:0, created_memories:1};
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') return response({clients:[], issues:[], import_jobs:{}});
    if (body.action === 'options') return response({source_id:'source', roots:['root'],
      types:['fact'], unconfirmed_count:reimport ? 2 : 1});
    if (body.action === 'preview') {
      assert.equal(!!body.reimport_unconfirmed, reimport);
      return response({plan_id:'plan', added:reimport ? 2 : 1, egress:[],
        reimport_unconfirmed:reimport, replayed_unconfirmed:1,
        unconfirmed_kinds:['fact'], unconfirmed_unavailable:0});
    }
    assert.equal(body.action, 'apply');
    return response({job});
  });
  await page.run(`showAgentImport(${JSON.stringify(client)}, 'Codex')`);
  const details = page.get('agent-import-job');
  const submit = page.get('submit-agent-import');
  if (reimport) {
    await details.querySelector('button').onclick();
  } else {
    await submit.onclick();
  }
  assert.match(page.get('agent-import-summary').textContent, /可能产生重复记忆/);
  await submit.onclick();
  assert.equal(details.textContent.includes('重试未确定项'), reimport);
  assert.doesNotMatch(details.textContent, /普通导入会跳过/);
  assert.doesNotMatch(details.textContent, /继续导入未处理项/);
}

async function agentImportMixedPlanKeepsSelectionsAndProfileNotice() {
  const client = {host:'codex', import_target:'codex-import'};
  const calls = [];
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') {
      return response({clients:[], issues:[], import_jobs:{}});
    }
    calls.push(body);
    if (body.action === 'options') {
      return response({source_id:'source', roots:['root'], types:['profile', 'fact'],
        unconfirmed_count:1, egress:[]});
    }
    if (body.reimport_unconfirmed) {
      return response({plan_id:'unknown', added:1, replayed_unconfirmed:1,
        reimport_unconfirmed:true, unconfirmed_kinds:['fact'],
        unconfirmed_unavailable:0, contains_profile:false, egress:[]});
    }
    return response({plan_id:'mixed', added:2, unconfirmed:0, replayed_unconfirmed:1,
      unconfirmed_kinds:['fact'], unconfirmed_unavailable:0,
      contains_profile:false, egress:[]});
  });
  await page.run(`showAgentImport(${JSON.stringify(client)}, 'Codex')`);
  await page.get('submit-agent-import').onclick();

  assert.equal(calls.at(-1).reimport_unconfirmed, undefined);
  assert.equal(page.get('agent-import-types').hidden, false);
  assert.equal(page.get('agent-import-sources').hidden, false);
  assert.equal(page.get('agent-import-profile-notice').hidden, false);
  assert.equal(page.get('submit-agent-import').textContent, '确认导入');
  assert.match(page.get('agent-import-summary').textContent, /可能产生重复记忆/);

  await page.run("previewAgentImportSelection('reimport')");
  assert.equal(calls.at(-1).reimport_unconfirmed, true);
  assert.equal(calls.at(-1).plan_id, 'mixed');
  assert.equal(page.get('agent-import-types').hidden, true);
  assert.equal(page.get('agent-import-sources').hidden, true);
  assert.equal(page.get('agent-import-profile-notice').hidden, true);
}

async function agentImportRetryProfileUsesFrozenPlan(containsProfile) {
  const client = {host:'codex', import_target:'codex-import'};
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') {
      return response({clients:[], issues:[], import_jobs:{}});
    }
    if (body.action === 'options') {
      return response({source_id:'source', roots:['root'], types:['fact'], egress:[]});
    }
    assert.equal(body.action, 'preview');
    assert.equal(body.retry_job_id, 'partial-job');
    return response({plan_id:'retry', added:1, contains_profile:containsProfile, egress:[]});
  });
  await page.run(`showAgentImport(${JSON.stringify(client)}, 'Codex')`);
  page.run(`Object.assign(agentImportSelection, {
    inputs: [],
    rootInputs: [],
    job: {job_id:'partial-job', state:'partial', failed:1, retryable:1},
  })`);
  await page.run("previewAgentImportSelection('retry')");

  assert.equal(page.get('submit-agent-import').textContent, '确认重试');
  assert.equal(
    page.get('agent-import-profile-notice').hidden,
    !containsProfile,
    'retry confirmation must use the frozen plan rather than the missing form choices',
  );
}

async function agentImportRecoveredWriteShowsRecoveryResult() {
  const client = {host:'codex', import_target:'codex-import'};
  const state = {availability:'ready', clients:[client], scanned:true, busy:false,
    issues:[], history_import:true, import_jobs:{}};
  const calls = [];
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') return response(state);
    calls.push(body);
    if (body.action === 'options') {
      return response({source_id:'source', roots:['root'], types:['fact'],
        unconfirmed_count:1, egress:[]});
    }
    if (body.action === 'preview') {
      return response({plan_id:'mixed', added:1, unconfirmed:0,
        replayed_unconfirmed:1, unconfirmed_kinds:['fact'], egress:[]});
    }
    assert.equal(body.action, 'apply');
    const job = {state:'complete', job_id:'mixed', recovered:1,
      created_memories:0, unconfirmed_count:0};
    state.import_jobs[client.import_target] = job;
    return response({job});
  });
  await page.run(`showAgentImport(${JSON.stringify(client)}, 'Codex')`);
  const submit = page.get('submit-agent-import');
  await submit.onclick();
  await submit.onclick();

  assert.equal(calls.filter(call => call.action === 'apply').length, 1);
  assert.equal(page.get('agent-import-summary').textContent, '已核实 1 项历史写入。');
  assert.match(page.get('agent-import-job').textContent, /查看该来源的记忆/);
}

async function agentImportUnavailableCountDegradesAndRecovers() {
  const client = {host:'codex', import_target:'codex-import'};
  const historical = {job_id:'prev', state:'partial', started_at:123, unconfirmed:1};
  let unavailable = true;
  let shared = true;
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') return response({clients:[], issues:[], import_jobs:{}});
    assert.equal(body.action, 'options');
    return response({
      source_id:'source', roots:['root'], types:['fact'],
      job: unavailable && !shared ? null : historical,
      unconfirmed_count: unavailable ? null : 1,
    });
  });
  await page.run(`showAgentImport(${JSON.stringify(client)}, 'Codex')`);
  const details = page.get('agent-import-job');
  const buttons = () => details.querySelectorAll('button').map(el => el.textContent);
  assert.equal(details.hidden, false);
  assert.match(details.textContent, /无法读取同步账本/);
  assert.match(details.textContent, /普通导入会重新写入/);
  assert.ok(!buttons().includes('重试未确定项'), 'must not offer direct reimport when ledger unreadable');
  assert.ok(buttons().includes('重新加载选项'));

  unavailable = false;
  await details.querySelectorAll('button').find(el => el.textContent === '重新加载选项').onclick();
  assert.doesNotMatch(details.textContent, /无法读取同步账本/);
  assert.ok(buttons().includes('重试未确定项'));

  shared = false;
  unavailable = true;
  await page.run(`showAgentImport(${JSON.stringify(client)}, 'Codex')`);
  assert.equal(details.hidden, false);
  assert.match(details.textContent, /无法读取同步账本/);
  assert.ok(!buttons().includes('重试未确定项'));
}

async function agentReimportRestoresOptions(failure, running) {
  const job = {job_id:'active', install_id:'codex', started_at:123,
    state:running ? 'running' : 'partial', unconfirmed:1};
  const state = {clients:[], issues:[], history_import:true, import_tasks:[job]};
  let poll, previews = 0;
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') return response(state);
    if (body.action === 'options') return response({job:state.import_tasks[0], source_id:'source',
      roots:['root'], types:['fact'], unconfirmed_count:1});
    assert.equal(body.action, 'preview');
    assert.equal(body.reimport_unconfirmed, true);
    previews++;
    if (previews === 2) return response({plan_id:'retry', reimport_unconfirmed:true,
      added:1, unconfirmed_kinds:['fact'], egress:[]});
    if (failure) return response({error:failure}, false, 503);
    return response({plan_id:null, reimport_unconfirmed:true, unconfirmed_kinds:[],
      unconfirmed_unavailable:1, egress:[]});
  }, undefined, {timers:{
    setTimeout(callback, delay) { if (delay === 800) poll = callback; return callback; },
    clearTimeout() {},
  }});
  await page.run("switchTab('agents')");
  await page.run("showAgentImport({host:'codex', import_target:'codex'}, 'Codex')");
  if (running) {
    assert.equal(page.get('submit-agent-import').textContent, '正在导入');
    state.import_tasks = [{...job, state:'partial'}];
    await poll();
  }
  const details = page.get('agent-import-job');
  const retry = () => details.querySelectorAll('button').find(el => el.textContent === '重试未确定项');
  await retry().onclick();
  assert.ok(page.get('agent-import-types').querySelector('input'));
  assert.equal(page.get('submit-agent-import').disabled, false);
  assert.equal(page.get('submit-agent-import').textContent, '预览导入内容');
  if (failure) assert.ok(page.get('agent-import-error').textContent);
  else assert.match(page.get('agent-import-summary').textContent, /1 项.*无法读取/);
  assert.ok(!details.hidden && retry() && !retry().disabled, 'allow retry in the same dialog');
  await retry().onclick();
  assert.equal(page.get('agent-import-error').textContent, '');
  assert.equal(page.get('submit-agent-import').textContent, '确认重新导入');
  assert.equal(previews, 2);
}

async function agentReextractsPreviouslyEmptyConversations(host, change = '') {
  let expireNotice;
  const timers = {
    setTimeout(callback, delay) {
      assert.equal(delay, 10000);
      expireNotice = callback;
      return callback;
    },
    clearTimeout,
  };
  const client = {host, variant:'', status:'connected', found:true, target:`${host}-install`,
    import_target:`${host}-import`, history_importable:true};
  const actions = [];
  const confirmedCount = change === 'count' ? 4 : 3;
  const original = {
    target:{org:'local', space:'project'},
    egress:[],
  };
  const revised = {...original};
  if (change === 'target') revised.target = {org:'local', space:'other-project'};
  if (change === 'egress') revised.egress = [{destination:'https://new-model.example'}];
  const state = {availability:'ready', clients:[client], scanned:true, busy:false, issues:[],
    history_import:true, import_jobs:{}};
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') return response(state);
    actions.push(body);
    if (body.action === 'options') {
      return response({source_id:'source', roots:['root'], types:['session_turn'], ...original});
    }
    if (body.action === 'preview' && !body.reextract) {
      return response({plan_id:'initial', previously_without_output:3,
        processed_sessions_with_output:1, ...original});
    }
    if (body.action === 'preview') return response({plan_id:'reextract', added:confirmedCount, ...revised});
    const job = {job_id:'reextract', state:'complete', without_output:confirmedCount, created_memories:0};
    state.import_jobs[client.import_target] = job;
    return response({job});
  }, undefined, {timers});
  await page.run("switchTab('agents')");
  await page.get('agent-cards').children[0].children.flatMap(child => child.children)
    .find(child => child.textContent === '导入历史记忆').onclick();
  assert.equal(page.get('agent-import-target').textContent, '目标共享空间：local / project');
  const history = page.get('agent-import-types').querySelector('input');
  history.checked = true;
  history.onchange();
  const submit = page.get('submit-agent-import');
  await submit.onclick();
  assert.equal(page.get('agent-import-summary').textContent,
    '有 3 段对话此前未生成记忆，可在详情中预览重新提取。');
  assert.equal(submit.textContent, '预览导入内容');
  assert.match(page.get('agent-import-job').textContent, /此前有 3 段对话未生成记忆/);
  assert.match(page.get('agent-import-job').textContent, /重新提取对话/);
  const retryButtons = page.get('agent-import-job').children[0].querySelectorAll('button');
  assert.deepEqual(retryButtons.map(button => button.textContent), [
    '预览重新提取 3 段未生成记忆的对话', '预览重新提取 1 段已有记忆的对话',
  ]);
  assert.equal(actions.at(-1).action, 'preview');
  await retryButtons[0].onclick();
  assert.deepEqual(actions.at(-1), {
    action: 'preview', source_key: client.import_target, source_id: 'source',
    reextract: 'without_output',
  });
  assert.equal(submit.textContent, '确认重新提取');
  assert.equal(page.get('agent-import-summary').textContent,
    `本次将重新提取 ${confirmedCount} 段未生成记忆的对话。`);
  if (change === 'target') assert.match(page.get('agent-import-target').textContent, /other-project/);
  if (change === 'egress') assert.match(page.get('agent-import-egress').textContent, /new-model/);
  await submit.onclick();
  assert.deepEqual(actions.map(body => [body.action, body.reextract || body.plan_id]), [
    ['options', undefined], ['preview', undefined], ['preview', 'without_output'],
    ['apply', 'reextract'],
  ]);
  assert.equal(page.get('agent-import-status').hidden, false);
  expireNotice();
  assert.equal(page.get('agent-import-status').hidden, true);
  assert.equal(page.get('agent-import-summary').textContent, '处理完成，本次未生成新记忆。');
  assert.ok(page.get('agent-import-job').textContent.includes(
    `本次未生成新记忆 ${confirmedCount} 项`));
}

async function agentImportClearsStalePreviewsAndConfirmsSavedReextraction() {
  const client = {host:'hermes', status:'connected', found:true, target:'hermes',
    import_target:'hermes', history_importable:true};
  const calls = [];
  let optionsCalls = 0;
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') return response({availability:'ready', clients:[client],
      scanned:true, busy:false, issues:[], history_import:true, import_jobs:{}});
    calls.push(body);
    if (body.action === 'options') {
      if (++optionsCalls === 1) return response({}, false, 503);
      return response({source_id:`source-${optionsCalls}`, roots:['root'], types:['fact', 'session_turn'], egress:[]});
    }
    if (body.action === 'apply') return response({}, false, 409);
    if (body.reextract === 'with_output') return response({plan_id:'confirmed', updated:2, egress:[]});
    assert.equal(body.reextract, undefined);
    const history = body.types.includes('session_turn');
    return response({plan_id:'normal', added:body.types.includes('fact') ? 1 : 0,
      previously_without_output:history ? 3 : 0, processed_sessions_with_output:history ? 2 : 0, egress:[]});
  });
  await page.run("switchTab('agents')");
  await page.get('agent-cards').children[0].children.flatMap(child => child.children)
    .find(child => child.textContent === '导入历史记忆').onclick();
  const submit = page.get('submit-agent-import');
  assert.equal(submit.textContent, '重新加载选项');
  assert.ok(!submit.disabled);
  await submit.onclick();
  const [fact, history] = page.get('agent-import-types').querySelectorAll('input');
  fact.checked = false;
  fact.onchange();
  history.checked = true;
  history.onchange();
  await submit.onclick();
  assert.equal(submit.textContent, '预览导入内容');

  fact.checked = true;
  fact.onchange();
  assert.equal(submit.textContent, '预览导入内容');
  assert.equal(page.get('agent-import-summary').textContent, '请重新预览后再确认。');
  assert.equal(page.get('agent-import-job').hidden, true);
  await submit.onclick();
  assert.deepEqual(calls.at(-1).types, ['fact', 'session_turn']);
  assert.equal(submit.textContent, '确认导入');
  assert.ok(!history.disabled);
  history.checked = false;
  history.onchange();
  assert.equal(submit.textContent, '预览导入内容');
  assert.equal(page.get('agent-import-job').hidden, true);
  history.checked = true;
  history.onchange();
  await submit.onclick();
  await page.get('agent-import-job').children[0].children
    .flatMap(child => child.children || [])
    .find(child => child.textContent === '预览重新提取 2 段已有记忆的对话').onclick();
  assert.equal(submit.textContent, '确认重新提取');
  assert.match(page.get('agent-import-summary').textContent, /本次将重新提取 2 段已有记忆的对话/);
  assert.equal(calls.at(-1).reextract, 'with_output');
  assert.ok(calls.every(call => call.action !== 'apply'));
  await submit.onclick();
  assert.equal(calls.at(-2).plan_id, 'confirmed');
  assert.equal(calls.at(-1).action, 'options');
  assert.equal(submit.textContent, '预览导入内容');
  assert.match(page.get('agent-import-error').textContent, /请重新预览/);
  await submit.onclick();
  assert.equal(calls.at(-1).source_id, 'source-3');
  assert.deepEqual(calls.at(-1).types, ['fact', 'session_turn']);
}

async function agentImportPreviewStorageFailurePreservesSelection() {
  const client = {host:'codex', status:'connected', found:true, target:'codex',
    import_target:'codex', history_importable:true};
  const state = {availability:'ready', clients:[client], scanned:true, busy:false, issues:[],
    history_import:true, import_jobs:{}};
  const previews = [];
  let previewsFailed = 0;
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') return response(state);
    if (body.action === 'options') {
      return response({source_id:'source', roots:['root'], types:['fact'], egress:[]});
    }
    previews.push(body);
    if (body.action === 'preview' && ++previewsFailed === 1) {
      return response({error:'AgentImportStorageError'}, false, 403);
    }
    return response({plan_id:'plan', added:1, egress:[]});
  });
  await page.run("switchTab('agents')");
  await page.get('agent-cards').children[0].children.flatMap(child => child.children)
    .find(child => child.textContent === '导入历史记忆').onclick();
  const submit = page.get('submit-agent-import');
  await submit.onclick();
  assert.equal(page.get('agent-import-error').textContent,
    await page.run("msg('agentImportStorage')()"));
  assert.equal(page.get('agent-import-dialog').open, true);
  assert.match(page.get('agent-import-sources').textContent, /root/);
  assert.ok(!submit.disabled);
  assert.equal(submit.textContent, await page.run("msg('agentImportPreview')()"));

  await submit.onclick();
  assert.equal(previews.length, 2);
  assert.deepEqual(previews[1], previews[0]);
  assert.equal(submit.textContent, await page.run("msg('agentImportApply')()"));
  assert.equal(page.get('agent-import-error').textContent, '');
}

async function agentImportReloadingRefreshesOptions() {
  const client = {host:'codex', status:'connected', found:true, target:'codex',
    import_target:'codex', history_importable:true};
  const calls = [];
  let optionsCalls = 0;
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') {
      return response({availability:'ready', clients:[client], scanned:true, busy:false,
        issues:[], history_import:true, import_jobs:{}});
    }
    calls.push(body);
    if (body.action === 'options') {
      optionsCalls++;
      return response({source_id:'source', roots:['root'], types:['fact'], egress:[]});
    }
    if (body.action === 'preview') return response({plan_id:'plan', added:1, egress:[]});
    assert.equal(body.action, 'apply');
    return response({error:'AgentImportReloadingError'}, false, 409);
  });
  await page.run("switchTab('agents')");
  await page.get('agent-cards').children[0].children.flatMap(child => child.children)
    .find(child => child.textContent === '导入历史记忆').onclick();
  const submit = page.get('submit-agent-import');
  await submit.onclick();
  await submit.onclick();
  assert.equal(page.get('agent-import-error').textContent, '服务正在重载，请稍后重新预览。');
  assert.equal(page.get('agent-import-options').hidden, false);
  assert.equal(submit.textContent, '预览导入内容');
  assert.equal(optionsCalls, 2);
  assert.deepEqual(calls.map(call => call.action), ['options', 'preview', 'apply', 'options']);
}

async function agentImportApplyFailureKeepsPlanForRetry(errorCode, status, messageKey) {
  const client = {host:'codex', status:'connected', found:true, target:'codex',
    import_target:'codex', history_importable:true};
  const state = {availability:'ready', clients:[client], scanned:true, busy:false, issues:[],
    history_import:true, import_jobs:{}};
  const requests = [];
  let optionsCalls = 0;
  let applyCalls = 0;
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') return response(state);
    requests.push(body);
    if (body.action === 'options') {
      optionsCalls++;
      return response({source_id:'source', roots:['root'], types:['fact'], egress:[]});
    }
    if (body.action === 'preview') return response({plan_id:'plan', added:1, egress:[]});
    assert.equal(body.action, 'apply');
    assert.equal(body.plan_id, 'plan');
    if (++applyCalls === 1) return response({error:errorCode}, false, status);
    const job = {job_id:'plan', state:'complete', added:1, created_memories:1};
    state.import_jobs[client.import_target] = job;
    return response({job});
  });
  await page.run("switchTab('agents')");
  await page.get('agent-cards').children[0].children.flatMap(child => child.children)
    .find(child => child.textContent === '导入历史记忆').onclick();
  const submit = page.get('submit-agent-import');
  await submit.onclick();
  assert.equal(submit.textContent, await page.run("msg('agentImportApply')()"));
  await submit.onclick();
  assert.equal(page.get('agent-import-error').textContent,
    await page.run(`msg('${messageKey}')()`));
  assert.equal(page.get('agent-import-dialog').open, true);
  assert.ok(!submit.disabled);
  assert.equal(submit.textContent, await page.run("msg('agentImportApply')()"));
  assert.equal(optionsCalls, 1);
  assert.equal(page.get('agent-cards').children.length, 1);

  await submit.onclick();
  assert.equal(applyCalls, 2);
  assert.equal(requests.filter(request => request.action === 'apply').length, 2);
  assert.equal(requests.filter(request => request.action === 'options').length, 1);
  assert.equal(requests.filter(request => request.action === 'preview').length, 1);
  assert.equal(state.import_jobs[client.import_target].state, 'complete');
  assert.match(page.get('agent-import-job').textContent, /1/);
}

async function agentImportUnknownSubmitKeepsSamePlan() {
  const client = {host:'codex', status:'connected', found:true, target:'codex',
    import_target:'codex', history_importable:true};
  const calls = [];
  let applyCalls = 0;
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') {
      return response({availability:'ready', clients:[client], scanned:true, busy:false,
        issues:[], history_import:true, import_jobs:{}});
    }
    calls.push(body);
    if (body.action === 'options') {
      return response({source_id:'source', roots:['root'], types:['fact'], egress:[]});
    }
    if (body.action === 'preview') return response({plan_id:'same-plan', added:1, egress:[]});
    assert.equal(body.plan_id, 'same-plan');
    if (++applyCalls === 1) return response({error:'temporary'}, false, 503);
    return response({job:{job_id:'same-plan', state:'complete', created_memories:1}});
  });
  await page.run("switchTab('agents')");
  await page.get('agent-cards').children[0].children.flatMap(child => child.children)
    .find(child => child.textContent === '导入历史记忆').onclick();
  const submit = page.get('submit-agent-import');
  await submit.onclick();
  assert.equal(submit.textContent, '确认导入');
  assert.equal(calls.at(-1).action, 'preview');
  await submit.onclick();
  assert.equal(calls.at(-1).action, 'apply');
  assert.equal(calls.at(-1).plan_id, 'same-plan');
  assert.equal(page.get('agent-import-error').textContent,
    await page.run("msg('agentImportSubmitUnknown')()"));
  assert.equal(submit.textContent, '确认导入');
  assert.ok(!submit.disabled);
  const requestCount = calls.length;
  await submit.onclick();
  assert.equal(calls.length, requestCount + 1);
  assert.equal(calls.at(-1).action, 'apply');
  assert.equal(calls.at(-1).plan_id, 'same-plan');
  assert.equal(calls.filter(call => call.action === 'preview').length, 1);
}

async function agentImportPreviewPermissionFailureKeepsSelection() {
  const client = {host:'codex', status:'connected', found:true, target:'codex',
    import_target:'codex', history_importable:true};
  const calls = [];
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') {
      return response({availability:'ready', clients:[client], scanned:true, busy:false,
        issues:[], history_import:true, import_jobs:{}});
    }
    calls.push(body);
    if (body.action === 'options') {
      return response({source_id:'source', roots:['root'], types:['fact'], egress:[]});
    }
    assert.equal(body.action, 'preview');
    return response({error:'http_403'}, false, 403);
  });
  await page.run("switchTab('agents')");
  await page.get('agent-cards').children[0].children.flatMap(child => child.children)
    .find(child => child.textContent === '导入历史记忆').onclick();
  const submit = page.get('submit-agent-import');
  await submit.onclick();
  assert.equal(page.get('agent-import-error').textContent,
    await page.run("msg('agentImportPermission')()"));
  assert.equal(submit.textContent, '预览导入内容');
  assert.ok(!submit.disabled);
  assert.equal(page.get('agent-import-options').hidden, false);
  assert.equal(page.get('agent-import-types').querySelector('input').checked, true);
  assert.deepEqual(calls.map(call => call.action), ['options', 'preview']);
}

async function agentImportZeroCandidateKeepsWarningsAndReextractChoices() {
  const client = {host:'dsh', status:'connected', found:true, target:'dsh',
    import_target:'dsh', history_importable:true};
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') {
      return response({availability:'ready', clients:[client], scanned:true, busy:false,
        issues:[], history_import:true, import_jobs:{}});
    }
    if (body.action === 'options') {
      return response({source_id:'source', roots:['root'], types:['session_turn'], egress:[]});
    }
    assert.equal(body.action, 'preview');
    return response({
      plan_id:'empty', added:0, updated:0, previously_without_output:5,
      processed_sessions_with_output:4, unconfirmed:2, truncated:3, egress:[],
    });
  });
  await page.run("switchTab('agents')");
  await page.get('agent-cards').children[0].children.flatMap(child => child.children)
    .find(child => child.textContent === '导入历史记忆').onclick();
  const history = page.get('agent-import-types').querySelector('input');
  history.checked = true;
  history.onchange();
  const submit = page.get('submit-agent-import');
  await submit.onclick();
  assert.equal(submit.textContent, '预览导入内容');
  assert.equal(page.get('agent-import-summary').textContent,
    '有 5 段对话此前未生成记忆，可在详情中预览重新提取。部分内容的写入结果无法确认。'
    + '另有 3 处来源内容因读取限制未纳入。');
  const job = page.get('agent-import-job');
  assert.match(job.textContent, /有 3 处来源内容因读取限制未导入/);
  assert.match(job.textContent, /此前有 5 段对话未生成记忆/);
  assert.match(job.textContent, /写入结果未知 2 项/);
  assert.deepEqual(job.querySelectorAll('button').map(button => button.textContent), [
    '预览重新提取 5 段未生成记忆的对话', '预览重新提取 4 段已有记忆的对话',
    '重试未确定项',
  ]);
}

async function agentImportExplainsIncompletePreviewAndSeparateReextract() {
  const client = {host:'codex', status:'connected', found:true, target:'codex',
    import_target:'codex', history_importable:true};
  const previews = [];
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') {
      return response({availability:'ready', clients:[client], scanned:true, busy:false,
        issues:[], history_import:true, import_jobs:{}});
    }
    assert.equal(verb, 'agent_import');
    if (body.action === 'options') {
      return response({source_id:'source', roots:['root'], types:['session_turn'], egress:[]});
    }
    assert.equal(body.action, 'preview');
    previews.push(body);
    if (body.reextract) {
      assert.equal(body.plan_id, undefined);
      return response({plan_id:'reextract-plan', added:8, egress:[]});
    }
    return response({
      plan_id:null, added:73, failed:1, truncated:42, previously_without_output:8, egress:[],
    });
  });
  await page.run("switchTab('agents')");
  await page.get('agent-cards').children[0].children.flatMap(child => child.children)
    .find(child => child.textContent === '导入历史记忆').onclick();
  const history = page.get('agent-import-types').querySelectorAll('input')
    .find(input => input.value === 'session_turn');
  history.checked = true;
  history.onchange();
  await page.get('submit-agent-import').onclick();
  assert.deepEqual(previews, [{
    action:'preview', source_key:'codex', source_id:'source', types:['session_turn'],
  }]);
  assert.equal(page.get('agent-import-error').textContent,
    '有 1 项无法完成核对，本次没有生成确认计划。另有 42 处来源内容因读取限制未纳入。'
    + '下方仍可单独预览重新提取此前未生成记忆的对话。');
  assert.equal(page.get('submit-agent-import').textContent, '预览导入内容');
  const details = page.get('agent-import-job');
  const reextract = details.querySelectorAll('button')
    .find(button => button.textContent.startsWith('预览重新提取 8 段'));
  assert.ok(reextract);
  assert.doesNotMatch(reextract.textContent, /messages\[key\]|=>|const \[chinese/);

  page.run("language='en'; applyLanguage()");
  assert.equal(reextract.textContent,
    'Preview re-extraction of 8 conversations without memories');
  page.run("language='zh-CN'; applyLanguage()");
  await reextract.onclick();
  assert.deepEqual(previews.at(-1), {
    action:'preview', source_key:'codex', source_id:'source', reextract:'without_output',
  });
  assert.equal(page.get('agent-import-error').textContent, '');
  assert.equal(page.get('submit-agent-import').textContent, '确认重新提取');
  assert.match(page.get('agent-import-summary').textContent,
    /本次将重新提取 8 段未生成记忆的对话/);
}

async function agentImportSubmitWaitsForReceiptBeforeReturningToSelection() {
  const client = {host:'codex', status:'connected', found:true, target:'codex',
    import_target:'codex', history_importable:true};
  const jobs = {};
  let releaseApply;
  let optionCalls = 0;
  const page = setup(async (verb, body) => {
    if (verb === 'agent_connections') {
      return response({availability:'ready', clients:[client], scanned:true, busy:false,
        issues:[], history_import:true, import_jobs:jobs});
    }
    if (body.action === 'options') {
      optionCalls += 1;
      return response({source_id:'source', roots:['root'], types:['fact'], egress:[]});
    }
    if (body.action === 'preview') return response({plan_id:'plan', added:1, egress:[]});
    assert.equal(body.action, 'apply');
    return new Promise(resolve => {
      releaseApply = () => {
        jobs.codex = {job_id:'plan', state:'complete', created_memories:1};
        resolve(response({job:jobs.codex}));
      };
    });
  });
  await page.run("switchTab('agents')");
  await page.get('agent-cards').children[0].children.flatMap(child => child.children)
    .find(child => child.textContent === '导入历史记忆').onclick();
  const submit = page.get('submit-agent-import');
  await submit.onclick();
  const applying = submit.onclick();
  while (!releaseApply) await Promise.resolve();
  const cancel = page.get('cancel-agent-import');
  assert.equal(submit.textContent, '正在提交…');
  assert.equal(cancel.disabled, true);
  cancel.onclick();
  assert.equal(page.get('agent-import-dialog').open, true);
  assert.equal(submit.textContent, '正在提交…');
  releaseApply();
  await applying;
  assert.equal(cancel.disabled, false);
  assert.match(page.get('agent-import-summary').textContent, /本批新建 1 条记忆/);
  const back = page.get('agent-import-job').querySelectorAll('button')
    .find(button => button.textContent === '返回选择');
  await back.onclick();
  assert.equal(page.get('agent-import-options').hidden, false);
  assert.equal(page.get('agent-import-summary').textContent, '请重新预览后再确认。');
  assert.equal(submit.textContent, '预览导入内容');
  assert.equal(optionCalls, 1);
}

async function agentImportRunningJobReopenRestoresChoices() {
  const client = {host:'codex', status:'connected', found:true, target:'codex',
    import_target:'codex', history_importable:true};
  const state = {availability:'ready', clients:[client], scanned:true, busy:false,
    issues:[], history_import:true, import_jobs:{
      codex:{job_id:'running', install_id:'codex', state:'running', processed:1, unprocessed:2},
    }};
  let optionCalls = 0;
  const page = setup(async (verb, body) => {
    if (verb === 'agent_connections') return response(state);
    if (body.action === 'options') {
      optionCalls += 1;
      return response({source_id:'source', roots:['root'], types:['fact'],
        egress:[], job:state.import_jobs.codex});
    }
    throw new Error(`unexpected ${verb} ${body.action}`);
  });
  await page.run("switchTab('agents')");
  await page.get('agent-cards').children[0].children.flatMap(child => child.children)
    .find(child => child.textContent === '查看导入进度').onclick();
  assert.equal(optionCalls, 1);
  assert.equal(page.get('agent-import-types').querySelectorAll('input').length, 0);

  state.import_jobs.codex = {
    job_id:'running', install_id:'codex', state:'complete', created_memories:1,
  };
  await page.run('loadAgents()');
  const back = page.get('agent-import-job').querySelectorAll('button')
    .find(button => button.textContent === '返回选择');
  assert.ok(back);
  await back.onclick();

  assert.equal(optionCalls, 2);
  assert.equal(page.get('agent-import-types').querySelectorAll('input').length, 1);
  assert.equal(page.get('submit-agent-import').textContent, '预览导入内容');
  assert.equal(page.get('submit-agent-import').disabled, false);
  for (const language of ['zh-CN', 'en']) {
    page.run(`language='${language}'`);
    const hint = page.run("textOf(msg('agentImportContinueHint'))");
    assert.match(hint, language === 'en' ? /preview import/i : /预览导入内容/);
    assert.doesNotMatch(hint, language === 'en'
      ? /allow reading and preview/i : /授权读取并预览/);
  }
}

async function agentImportRetryConflictReturnsToSelection(conflictAt) {
  const client = {host:'codex', status:'connected', found:true, target:'codex',
    import_target:'codex', history_importable:true};
  const job = {state:'partial', job_id:'last-job', started_at:1796697958, failed:1, retryable:1};
  const calls = [];
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') return response({availability:'ready', clients:[client],
      scanned:true, busy:false, issues:[], history_import:true, import_jobs:{codex:job}});
    calls.push(body);
    if (body.action === 'options') return response({source_id:'source', roots:['root'], types:['fact'], egress:[], job});
    if (body.action === conflictAt) return response({}, false, 409);
    return response({plan_id:'retry', retry_requires_confirmation:false, added:1, egress:[]});
  });
  await page.run("switchTab('agents')");
  await page.get('agent-cards').children[0].children.flatMap(child => child.children)
    .find(child => child.textContent === '导入历史记忆').onclick();
  const details = page.get('agent-import-job');
  const fact = page.get('agent-import-types').querySelector('input');
  fact.checked = false;
  fact.onchange();
  await details.children[0].children.find(child => child.textContent === '预览重试').onclick();
  if (conflictAt === 'apply') {
    assert.equal(calls.at(-1).action, 'preview');
    assert.equal(page.get('submit-agent-import').textContent, '确认重试');
    await page.get('submit-agent-import').onclick();
  }
  assert.equal(calls.at(-1).action, 'options');
  assert.equal(page.get('agent-import-options').hidden, false);
  assert.equal(page.get('submit-agent-import').textContent, '预览导入内容');
  assert.equal(page.get('agent-import-types').querySelector('input').checked, false,
    'preserve an explicit empty selection when the user had a form');
  assert.doesNotMatch(details.textContent, /预览重试/);
}

async function workBuddySelectsProjectRootsBeforePreview() {
  const client = {host:'workbuddy', variant:'community', status:'connected', found:true,
    target:'wb', import_target:'wb', history_importable:true};
  const requests = [];
  const roots = [
    {id:'personal', path:'user', project:false},
    {id:'project', path:'WorkBuddy/demo/.workbuddy/memory', project:true},
    {id:'other', path:'D:\\projects\\example\\.workbuddy\\memory', project:true},
  ];
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') {
      return response({
        availability:'ready', clients:[client], scanned:true, busy:false, issues:[], history_import:true,
      });
    }
    assert.equal(verb, 'agent_import');
    if (body.action === 'options') return response({
      roots:['user'], types:['fact', 'profile', 'daily_log'], source_id:'inventory',
      root_choices:roots,
    });
    assert.equal(body.action, 'preview');
    requests.push(body);
    return response({added:2, updated:0, plan_id:'pending', egress:[]});
  });
  await page.run("switchTab('agents')");
  await page.run("showAgentImport({host:'workbuddy',target:'wb'}, 'WorkBuddy')");
  const sources = page.get('agent-import-sources');
  assert.equal(sources.querySelectorAll('input').length, 0);
  assert.equal(sources.textContent, '来源路径user · 另有 2 个项目');
  const types = page.get('agent-import-types');
  const [master, content, projects] = types.children[0].children;
  assert.equal(master.textContent, '导入已有记忆');
  assert.equal(content.children[0].textContent, '选择导入内容');
  assert.equal(projects.tag, 'details');
  assert.ok(!projects.open);
  assert.equal(projects.querySelectorAll('input').length, 0);
  const [summary] = projects.children;
  assert.equal(summary.textContent, '包含用户记忆 · 已选项目 2/2');
  const submit = page.get('submit-agent-import');
  await submit.onclick();
  assert.deepEqual(requests[0].root_ids, ['personal', 'project', 'other']);
  assert.equal(submit.textContent, '确认导入');
  projects.open = true;
  projects.ontoggle();
  const [userLabel, search, allLabel, list, empty] = projects.children[1].children;
  assert.deepEqual(list.children.map(item => item.textContent), ['demo', 'example']);
  assert.equal(list.children[1].title, roots[2].path);
  const user = userLabel.querySelector('input');
  const all = allLabel.querySelector('input');
  const [project, other] = list.querySelectorAll('input');
  assert.ok(user.checked && all.checked && project.checked && other.checked);
  search.value = 'DEMO';
  search.oninput();
  assert.equal(submit.textContent, '确认导入');
  assert.equal(allLabel.textContent, '全选搜索结果');
  assert.deepEqual(list.children.map(item => item.hidden), [false, true]);
  all.checked = false;
  all.onchange();
  assert.equal(summary.textContent, '包含用户记忆 · 已选项目 1/2');
  assert.ok(!project.checked && other.checked);
  assert.equal(sources.children[1].title, 'user\n' + roots[2].path);
  assert.equal(submit.textContent, '预览导入内容');
  await submit.onclick();
  assert.deepEqual(requests[1].root_ids, ['personal', 'other']);
  assert.ok(!JSON.stringify(requests[1]).includes('example'));
  user.checked = false;
  user.onchange();
  assert.doesNotMatch(sources.textContent, /user/);
  projects.open = false;
  await submit.onclick();
  assert.deepEqual(requests[2].root_ids, ['other']);
  projects.open = true;
  search.value = 'not-found';
  search.oninput();
  assert.ok(!empty.hidden && allLabel.hidden);
  search.value = 'WorkBuddy/';
  search.oninput();
  all.checked = true;
  all.onchange();
  assert.ok(project.checked && other.checked);
  search.value = '';
  search.oninput();
  assert.ok(all.checked && empty.hidden);
  other.checked = false;
  other.onchange();
  assert.ok(all.indeterminate);
  all.checked = false;
  all.onchange();
  assert.equal(submit.disabled, true);
  assert.match(sources.textContent, /请选择用户记忆/);
  page.get('agent-import-dialog').close();
  roots.pop();
  await page.run("showAgentImport({host:'workbuddy',target:'wb'}, 'WorkBuddy')");
  const single = types.children[0].children[2];
  assert.ok(!single.open);
  assert.equal(single.textContent, '包含用户记忆 · 已选项目 1/1');
  single.open = true;
  single.ontoggle();
  const singleInputs = single.querySelectorAll('input');
  assert.equal(singleInputs.length, 3);
  assert.ok(singleInputs.every(input => input.type === 'checkbox' && input.checked));
  singleInputs[0].checked = false;
  singleInputs[0].onchange();
  await submit.onclick();
  assert.deepEqual(requests[3].root_ids, ['project']);
  page.get('agent-import-dialog').close();
  roots.splice(1);
  await page.run("showAgentImport({host:'workbuddy',target:'wb'}, 'WorkBuddy')");
  assert.equal(types.children[0].children.length, 2);
  assert.equal(sources.textContent, '来源详情user');
  await submit.onclick();
  assert.ok(!('root_ids' in requests[4]));
}

async function agentImportGroupsExistingMemoryTypesUnderDetails() {
  const clients = [
    {host:'workbuddy', variant:'community', status:'connected', found:true, target:'workbuddy',
      import_target:'workbuddy', history_importable:true},
    {host:'hermes', variant:'default', status:'connected', found:true, target:'hermes',
      import_target:'hermes', history_importable:true},
  ];
  const supported = {workbuddy:['profile', 'daily_log'], hermes:['fact', 'profile', 'session_turn']};
  const previews = [];
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') {
      return response({
        availability:'ready', clients, scanned:true, busy:false, issues:[], history_import:true,
      });
    }
    assert.equal(verb, 'agent_import');
    if (body.action === 'options') {
      return response({roots:['test'], types:supported[body.source_key], source_id:'source'});
    }
    assert.equal(body.action, 'preview');
    previews.push(body.types);
    return response({added:0, updated:0, plan_id:'empty', egress:[]});
  });
  await page.run("switchTab('agents')");
  const cards = page.get('agent-cards');
  const openImport = index => cards.children[index].children.flatMap(child => child.children)
    .find(child => child.textContent === '导入历史记忆').onclick();
  const container = page.get('agent-import-types');
  const submit = page.get('submit-agent-import');

  await openImport(0);
  assert.equal(container.children.length, 1);
  const [header, details] = container.children[0].children;
  assert.equal(header.textContent, '导入已有记忆');
  assert.equal(details.tag, 'details');
  assert.ok(!details.open, 'details start collapsed');
  assert.deepEqual(details.children.map(child => child.textContent),
    ['选择导入内容', '用户画像', '记忆日志']);
  const master = header.querySelector('input');
  const [profile, journal] = details.querySelectorAll('input');
  assert.deepEqual([master.checked, profile.checked, journal.checked], [true, true, true]);
  assert.equal(page.get('agent-import-profile-notice').hidden, false);
  await submit.onclick();
  assert.deepEqual(previews[0], ['profile', 'daily_log']);
  profile.checked = false;
  profile.onchange();
  assert.equal(page.get('agent-import-profile-notice').hidden, true);
  assert.equal(master.indeterminate, true);
  await submit.onclick();
  assert.deepEqual(previews[1], ['daily_log']);
  journal.checked = false;
  journal.onchange();
  assert.equal(master.indeterminate, false);
  assert.equal(submit.disabled, true);
  master.checked = true;
  master.onchange();
  assert.deepEqual([profile.checked, journal.checked, submit.disabled], [true, true, false]);
  page.get('agent-import-dialog').close();

  await openImport(1);
  const [existing, history] = container.children;
  assert.equal(existing.children[0].textContent, '导入已有记忆');
  assert.equal(history.textContent, '从历史对话提取记忆');
  const existingInput = existing.children[0].querySelector('input');
  const historyInput = history.querySelector('input');
  assert.equal(historyInput.checked, false);
  existingInput.checked = false;
  existingInput.onchange();
  assert.equal(submit.disabled, true);
  historyInput.checked = true;
  historyInput.onchange();
  await submit.onclick();
  assert.deepEqual(previews[2], ['session_turn']);
}

async function agentImportShowsBusyBeforeStatusRefresh(sameSource) {
  const clients = [
    {host:'codex', variant:'', status:'connected', found:true, target:'codex-import',
      import_target:'codex-import', history_importable:true},
    {host:'dsh', variant:'desktop', status:'connected', found:true, target:'dsh-import',
      import_target:'dsh-import', history_importable:true},
  ];
  const state = {
    availability:'ready', clients, scanned:true, busy:false, issues:[],
    history_import:true, import_jobs:{},
  };
  let releaseRefresh;
  let holdRefresh = false;
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') {
      if (holdRefresh) {
        return new Promise(resolve => { releaseRefresh = () => resolve(response(state)); });
      }
      return response(state);
    }
    assert.equal(verb, 'agent_import');
    assert.equal(body.source_key, 'dsh-import');
    if (body.action === 'options') {
      return response({roots:['dsh'], types:['session_turn'], source_id:'source'});
    }
    if (body.action === 'preview') {
      return response({plan_id:'a'.repeat(32), added:1, updated:0, egress:[]});
    }
    assert.equal(body.action, 'apply');
    holdRefresh = true;
    return response({error:'AgentImportBusyError'}, false, 409);
  }, undefined, {timers:{setTimeout() {}, clearTimeout() {}}});
  await page.run("switchTab('agents')");

  const buttons = page.get('agent-cards').children.map(row =>
    row.children.flatMap(child => child.children)
      .find(child => ['导入历史记忆', '查看导入进度'].includes(child.textContent)));
  await buttons[1].onclick();
  const choices = page.get('agent-import-types');
  assert.deepEqual(choices.children.map(child => child.textContent), ['从历史对话提取记忆']);
  const check = choices.querySelector('input');
  check.checked = true;
  check.onchange();
  const submit = page.get('submit-agent-import');
  await submit.onclick();
  assert.equal(submit.textContent, '确认导入');

  await submit.onclick();
  assert.match(page.get('agent-import-error').textContent, /有记忆正在导入，请等待当前任务完成/);
  assert.equal(submit.textContent, '确认导入', 'a busy response keeps the preview plan');
  assert.equal(submit.disabled, false, 'the dialog stops waiting without the status refresh');
  assert.ok(releaseRefresh, 'the status refresh runs in the background');

  if (sameSource) {
    state.import_jobs['dsh-import'] = {
      job_id:'other-tab', install_id:'dsh-import', state:'queued', queue_position:2,
    };
  }
  releaseRefresh();
  await new Promise(setImmediate);
  if (sameSource) {
    assert.equal(page.get('agent-import-error').textContent, '');
    assert.match(page.get('agent-import-summary').textContent, /排队中 · 第 2 位/);
    assert.equal(page.get('agent-import-options').hidden, true);
    assert.equal(submit.textContent, '排队中');
    assert.equal(submit.disabled, true);
    holdRefresh = false;
    state.import_jobs['dsh-import'] = {...state.import_jobs['dsh-import'], state:'complete'};
    await page.run('loadAgents()');
    assert.equal(submit.textContent, '完成', 'the superseded preview must not become actionable');
    return;
  }
  assert.match(page.get('agent-import-error').textContent, /请等待当前任务完成/);
  assert.equal(submit.textContent, '确认导入');
  assert.equal(submit.disabled, false);
  assert.equal(page.get('agent-import-status').hidden, true,
    'an empty target-scoped list does not clear the global busy result');
  holdRefresh = false;
  state.import_jobs['dsh-import'] = {
    job_id:'other-tab', install_id:'dsh-import', state:'queued', queue_position:2,
  };
  await page.run('loadAgents()');
  assert.equal(submit.disabled, true, 'the same source was queued while the preview was open');
  assert.match(page.get('agent-import-error').textContent, /请等待当前任务完成/);
  assert.equal(submit.textContent, '确认导入');
  state.import_jobs = {};
  await page.run('loadAgents()');
  check.checked = false;
  check.onchange();
  assert.equal(page.get('agent-import-error').textContent, '');
  state.import_jobs = {'dsh-import':{job_id:'next', install_id:'dsh-import', state:'queued'}};
  await page.run('loadAgents()');
  assert.equal(page.get('agent-import-wait').hidden, false);
  assert.match(page.get('agent-import-wait').textContent, /请等待当前任务完成/);
}

async function agentStartupDoesNotReplayOldFailures() {
  const failure = 'connect_failed:hermes';
  const state = {availability:'ready', scanned:true, clients:[], busy:true, issues:[failure]};
  let poll, expire;
  const timers = {
    setTimeout(callback, delay) {
      if (delay === 10000) expire = callback;
      else poll = callback;
      return callback;
    },
    clearTimeout(callback) {
      if (poll === callback) poll = null;
      if (expire === callback) expire = null;
    },
  };
  let grantFailed = true;
  const page = setup((verb, body) => {
    if (body.action === 'scan') throw new TypeError('Request interrupted');
    if (body.action === 'enable' && grantFailed) return response({}, false, 500);
    return response({...state});
  }, undefined, {timers});
  const message = page.get('agent-message');
  await page.run("switchTab('agents')");
  state.busy = false;
  await poll();
  assert.equal(message.textContent, '', 'a rejected operation can leave the previous issues intact');

  await page.get('agent-scan').onclick();
  await poll();
  assert.equal(message.textContent, '', 'retrying status cannot confirm that a worker started');

  page.get('agent-enable').onclick();
  await page.get('agent-confirm-enable').onclick();
  await poll();
  assert.equal(message.textContent, '', 'a failed grant can leave the previous issues intact');

  grantFailed = false;
  page.get('agent-enable').onclick();
  await page.get('agent-confirm-enable').onclick();
  assert.match(message.textContent, /Hermes 接入未完成/, 'a fast auto-connect may fail identically');
  expire();
  assert.equal(message.textContent, '');

  state.busy = true;
  state.issues = [];
  await page.run('loadAgents()');
  state.busy = false;
  state.issues = [failure];
  await poll();
  assert.match(message.textContent, /Hermes 接入未完成/, 'a cleared failure can recur after a worker finishes');
}

async function agentRescanDoesNotReplayImportHistory() {
  const hermes = {host:'hermes', status:'available', found:true, import_target:'work'};
  const dsh = {host:'dsh', variant:'desktop', status:'available', found:true, import_target:'dsh'};
  const old = {job_id:'old', install_id:'work', state:'complete'};
  const partial = {job_id:'partial', install_id:'dsh', state:'partial'};
  const state = {availability:'ready', scanned:false, clients:[], busy:false, issues:[],
    history_import:true, import_tasks:[]};
  let poll;
  const notices = new Set();
  const timers = {
    setTimeout(callback, delay) {
      if (delay === 800) poll = callback;
      if (delay === 10000) notices.add(callback);
      return callback;
    },
    clearTimeout(callback) { notices.delete(callback); },
  };
  const page = setup(() => response(state), undefined, {timers});
  await page.run("switchTab('agents')");
  const tasks = page.get('agent-import-tasks');
  state.scanned = true;
  state.clients = [hermes];
  state.import_tasks = [old];
  await page.get('agent-scan').onclick();
  assert.equal(tasks.hidden, true, 'the first scan can reveal history after an empty initial status');
  assert.equal(notices.size, 0);

  state.busy = true;
  await page.get('agent-scan').onclick();
  state.busy = false;
  state.clients = [hermes, dsh];
  const dshHistory = Array.from({length:18}, (_, i) => ({...partial, job_id:'dsh-' + i}));
  state.import_tasks = [partial, ...dshHistory, old];
  await poll();
  assert.equal(tasks.hidden, true, 'a scan poll can discover another source with finished jobs');
  assert.equal(notices.size, 0);

  // The 20 most recent results are shared across sources. Removing DSH reveals older Hermes rows.
  state.clients = [hermes];
  state.import_tasks = [old, {...old, job_id:'older'}];
  await page.get('agent-scan').onclick();
  assert.equal(tasks.hidden, true, 'backfilled history from a source that stayed visible is silent');
  assert.equal(notices.size, 0);

  const active = {job_id:'live', install_id:'dsh', state:'queued', queue_position:1};
  state.clients = [dsh];
  state.import_tasks = [active, partial];
  await page.run('loadAgents()');
  assert.match(tasks.textContent, /排队中/);
  state.clients = [hermes, dsh];
  state.import_tasks = [];
  state.import_jobs = {work:old, dsh:{...active, state:'complete'}};
  await page.get('agent-scan').onclick();
  assert.equal(tasks.children.length, 1, 'only the observed job should be announced on rescan');
  assert.match(tasks.textContent, /DSH.*导入完成/);
  assert.equal(notices.size, 1);
  const [expire] = notices;
  await page.run('loadAgents()');
  assert.deepEqual([...notices], [expire], 'polling must not extend the notice');
  expire();
  assert.equal(page.get('agent-import-status').hidden, true);

  state.import_jobs = {work:{job_id:'running', state:'running'}};
  await page.run('loadAgents()');
  state.import_jobs = {};
  await page.run('loadAgents()');
  state.import_jobs = {work:{job_id:'running', state:'interrupted'}, dsh:partial};
  await page.run('loadAgents()');
  assert.equal(tasks.children.length, 1, 'an observed job can finish while the source is absent');
  assert.match(tasks.textContent, /Hermes.*中断/);
}

async function agentNoticesExpireWithoutLosingProgress() {
  const scheduled = new Map();
  const timers = {
    setTimeout(callback, delay) {
      scheduled.set(callback, delay);
      return callback;
    },
    clearTimeout(callback) { scheduled.delete(callback); },
  };
  const expire = () => {
    for (const [callback, delay] of [...scheduled]) {
      if (delay !== 10000) continue;
      scheduled.delete(callback);
      callback();
    }
  };
  const failed = 'connect_failed:hermes';
  const old = {job_id:'old', install_id:'dsh', state:'complete'};
  const running = {job_id:'new', install_id:'dsh', state:'running', processed:1, unprocessed:2};
  const queued = {job_id:'next', install_id:'codex', state:'queued', queue_position:1};
  const state = {
    availability:'ready', scanned:true, busy:false, issues:[failed], import_tasks:[running, queued, old],
    clients:[{host:'hermes', status:'available', found:true, target:'hermes'}],
  };
  let unavailable = false;
  const page = setup(() => unavailable ? response({}, false, 403) : response(state), undefined, {timers});
  await page.run("switchTab('agents')");
  const tasks = page.get('agent-import-tasks');
  const message = page.get('agent-message');
  assert.equal(tasks.children.length, 2, 'initial history is not a new completion');
  assert.equal(message.textContent, '', 'do not replay the last operation on page load');
  const connect = () => page.get('agent-cards').children[0].children.at(-1).onclick();
  await connect();
  assert.match(message.textContent, /Hermes 接入未完成/);
  state.import_tasks = [{...running, state:'complete'}, queued, old];
  state.issues = [failed, 'worker_timeout'];
  await page.run('loadAgents()');
  assert.match(tasks.textContent, /导入完成/);
  const beforePoll = [...scheduled.keys()].filter(key => scheduled.get(key) === 10000);
  await page.run('loadAgents()');
  assert.deepEqual([...scheduled.keys()].filter(key => scheduled.get(key) === 10000), beforePoll);
  expire();
  assert.equal(tasks.children.length, 1);
  assert.match(tasks.textContent, /排队中/);
  assert.doesNotMatch(message.textContent, /Hermes/);
  assert.match(message.textContent, /操作超时/);
  assert.ok([...scheduled.values()].includes(800), 'the queue is still polled');
  await page.run("switchTab('overview')");
  await page.run("switchTab('agents')");
  assert.doesNotMatch(message.textContent, /Hermes/);
  assert.equal(tasks.children.length, 1);
  state.issues = [failed];
  await connect();
  assert.match(message.textContent, /Hermes 接入未完成/, 'a new attempt can fail identically');
  state.import_tasks = [{...queued, state:'interrupted'}, old];
  await page.run('loadAgents()');
  assert.equal(tasks.children.length, 1);
  expire();
  assert.equal(message.textContent, '');
  assert.equal(page.get('agent-import-status').hidden, true);
  assert.equal(scheduled.size, 0);

  state.busy = true;
  state.issues = [];
  await connect();
  state.busy = false;
  state.issues = ['connect_failed:hermes:project_space_denied', 'connect_failed:codex:legacy_host_config'];
  state.import_tasks = [];
  state.import_jobs = {dsh:{...running, job_id:'retry', state:'partial'}, codex:{...queued, state:'running'}};
  await page.run('loadAgents()');
  assert.match(message.textContent, /HTTP 403/);
  assert.equal(tasks.children.length, 2);
  expire();
  assert.equal(tasks.children.length, 1);
  assert.match(tasks.textContent, /codex/);
  assert.doesNotMatch(message.textContent, /HTTP 403/);
  assert.match(message.textContent, /JIUWEN_MEMORY_HOME/);
  state.issues = [failed];
  await connect();
  unavailable = true;
  await page.run('loadAgents()');
  expire();
  assert.equal(message.textContent, page.run("textOf(msg('agentUnavailable'))"),
    'expiring a prior failure must not overwrite a newer request error');
}

async function agentImportConflictFindsQueuedJob(terminal) {
  const client = {host:'hermes', status:'connected', found:true, target:'hermes',
    import_target:'hermes', history_importable:true};
  const state = {availability:'ready', clients:[client], scanned:true, busy:false, issues:[],
    history_import:true, import_tasks:[]};
  const queued = {job_id:'new-job', install_id:'hermes', state:'queued', queue_position:2,
    started_at:1796697958};
  let poll;
  let errorDuringRefresh;
  const timers = {
    setTimeout(callback, delay) { if (delay === 800) poll = callback; return callback; },
    clearTimeout(callback) { if (poll === callback) poll = null; },
  };
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') return response(state);
    if (body.action === 'options') {
      if (state.import_tasks.length) errorDuringRefresh = page.get('agent-import-error').textContent;
      return response({source_id:'source', roots:['root'], types:['fact','session_turn'],
        job:state.import_tasks[0]});
    }
    if (body.retry_job_id === queued.job_id) return response({error:'ConflictError'}, false, 409);
    if (body.action === 'preview') return response({plan_id:'old-plan', added:1, egress:[]});
    assert.equal(body.action, 'apply');
    state.import_tasks = [queued];
    return response({error:'ConflictError'}, false, 409);
  }, undefined, {timers});
  await page.run("switchTab('agents')");
  await page.get('agent-cards').children[0].querySelectorAll('button')
    .find(child => child.textContent === '导入历史记忆').onclick();
  const submit = page.get('submit-agent-import');
  await submit.onclick();
  assert.equal(submit.textContent, '确认导入');
  await submit.onclick();
  assert.equal(errorDuringRefresh, '', 'wait for the active job lookup before reporting a change');
  assert.equal(page.get('agent-import-error').textContent, '');
  assert.equal(page.get('agent-import-options').hidden, true);
  assert.equal(submit.textContent, '排队中');
  assert.equal(submit.disabled, true);
  assert.ok(poll, 'a job first seen in the options response needs polling');
  state.import_tasks = [{...queued, state:terminal, retryable:terminal === 'changed' ? 0 : 1}];
  await poll();
  if (terminal === 'changed') {
    assert.match(page.get('agent-import-summary').textContent, /请重新预览/);
    assert.equal(submit.textContent, '重新加载选项');
  } else {
    assert.equal(submit.textContent, '预览重试');
  }
  assert.equal(submit.disabled, false);
  await submit.onclick();
  assert.equal(page.get('agent-import-options').hidden, false);
  const choices = page.get('agent-import-types').querySelectorAll('input');
  assert.deepEqual(choices.map(input => [input.value, input.checked]),
    [['fact', true], ['session_turn', false]]);
  assert.equal(submit.textContent, '预览导入内容');
  assert.equal(submit.disabled, false);
}

async function agentImportPollsMissingJob(closeBeforeResult) {
  const client = {host:'hermes', status:'connected', found:true, target:'hermes',
    import_target:'hermes', history_importable:true};
  const queued = {job_id:'original', install_id:'hermes', state:'queued', queue_position:2};
  const state = {availability:'ready', clients:[client], scanned:true, busy:false, issues:[],
    history_import:true, import_tasks:[queued]};
  let poll, finish;
  const timers = {
    setTimeout(callback, delay) { if (delay === 800) poll = callback; return callback; },
    clearTimeout(callback) { if (poll === callback) poll = null; },
  };
  const lookups = [];
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') return response(state);
    if (body.action === 'options') return response({job:queued, roots:[], types:[]});
    lookups.push(body);
    if (lookups.length === 1) return response({job:{...queued, state:'running'}});
    return new Promise(resolve => {
      finish = () => resolve(response({job:{...queued, state:'complete', created_memories:3}}));
    });
  }, undefined, {timers});
  await page.run("switchTab('agents')");
  await page.get('agent-cards').children[0].querySelectorAll('button')
    .find(child => child.textContent === '查看导入进度').onclick();
  await poll();
  assert.deepEqual(lookups, [], 'the list already contains this job');
  state.clients = [];
  state.import_tasks = [];
  await poll();
  assert.deepEqual(lookups, [{action:'status', source_key:'hermes', job_id:'original'}]);
  const submit = page.get('submit-agent-import');
  assert.equal(submit.textContent, '正在导入');
  assert.ok(poll, 'a missing active job keeps polling');
  const pending = poll();
  await new Promise(setImmediate);
  if (closeBeforeResult) page.get('agent-import-dialog').close();
  finish();
  await pending;
  assert.equal(poll, null);
  if (closeBeforeResult) {
    assert.equal(submit.textContent, '正在导入', 'the closed dialog ignores late status responses');
  } else {
    assert.equal(submit.textContent, '完成');
    assert.match(page.get('agent-import-summary').textContent, /本批新建 3 条记忆/);
    assert.equal(submit.disabled, false);
  }
}

async function agentImportQueuesAnotherSourceWhileOneRuns(completeBeforeApplyReturns = false) {
  const clients = [
    {host:'codex', variant:'', status:'connected', found:true, target:'codex-import',
      import_target:'codex-import', history_importable:true},
    {host:'dsh', variant:'desktop', status:'connected', found:true, target:'dsh-import',
      import_target:'dsh-import', history_importable:true},
  ];
  const running = {
    job_id:'c'.repeat(32), install_id:'codex-import', state:'running', processed:3, unprocessed:2,
  };
  const waiting = {
    job_id:'a'.repeat(32), install_id:'hermes-import', state:'queued', queue_position:2,
  };
  const queued = {
    job_id:'b'.repeat(32), install_id:'dsh-import', state:'queued', queue_position:3,
    processed:0, unprocessed:4,
  };
  const completed = {...queued, state:'complete', processed:4, unprocessed:0, created_memories:4};
  const state = {
    availability:'ready', clients, scanned:true, busy:false, issues:[],
    history_import:true, import_jobs:{'codex-import':running},
    import_tasks:[running, waiting],
  };
  let poll;
  const timers = {
    setTimeout(callback, delay) {
      if (delay === 800) poll = callback;
      return callback;
    },
    clearTimeout(callback) { if (poll === callback) poll = null; },
  };
  const page = setup(async (verb, body) => {
    if (verb === 'agent_connections') return response(state);
    assert.equal(verb, 'agent_import');
    assert.equal(body.source_key, 'dsh-import');
    if (body.action === 'options') {
      const job = state.import_tasks.find(task => task.install_id === body.source_key);
      return response({roots:['dsh'], types:['session_turn'], source_id:'source', job});
    }
    if (body.action === 'preview') {
      return response({plan_id:queued.job_id, added:4, updated:0, egress:[]});
    }
    assert.equal(body.action, 'apply');
    if (completeBeforeApplyReturns) {
      state.import_tasks = [completed, {...waiting, state:'complete'}, {...running, state:'complete'}];
      await poll();
      return response({job:completed});
    }
    state.import_tasks = [running, waiting, queued];
    return response({job:queued});
  }, undefined, {timers});
  await page.run("switchTab('agents')");

  const buttons = page.get('agent-cards').children.map(row =>
    row.children.flatMap(child => child.children)
      .find(child => ['导入历史记忆', '查看导入进度'].includes(child.textContent)));
  assert.deepEqual(buttons.map(button => button.disabled), [false, false]);
  await buttons[1].onclick();
  const check = page.get('agent-import-types').querySelector('input');
  check.checked = true;
  check.onchange();
  const submit = page.get('submit-agent-import');
  await submit.onclick();
  assert.equal(submit.textContent, '确认导入');
  assert.equal(submit.disabled, false, 'another source can join an existing queue');
  await submit.onclick();

  const tasks = page.get('agent-import-tasks');
  assert.equal(tasks.hidden, false);
  assert.equal(tasks.children.length, 3);
  if (completeBeforeApplyReturns) {
    assert.match(tasks.textContent, /DSH.*导入完成/, 'a poll before the apply response must not hide this result');
    return;
  }
  assert.match(tasks.children[0].textContent, /Codex.*已处理 3 项，待处理 2 项/);
  assert.match(tasks.children[2].textContent, /DSH.*排队中 · 第 3 位/);
  assert.equal(submit.textContent, '排队中');
  assert.equal(submit.disabled, true);
  assert.equal(page.get('agent-import-job').hidden, true, 'a queued batch has no result details');

  const reopen = async () => {
    page.get('agent-import-dialog').close();
    const button = page.get('agent-cards').children[1].querySelectorAll('button')
      .find(child => child.textContent === '查看导入进度');
    assert.equal(button.disabled, false);
    await button.onclick();
    assert.equal(page.get('agent-import-options').hidden, true);
    assert.equal(submit.disabled, true);
  };
  await reopen();
  assert.equal(submit.textContent, '排队中');
  assert.match(page.get('agent-import-summary').textContent, /排队中 · 第 3 位/);
  state.import_tasks = [{...queued, state:'running', processed:1, unprocessed:3}];
  await poll();
  assert.equal(submit.textContent, '正在导入');
  assert.match(page.get('agent-import-summary').textContent, /已处理 1 项，待处理 3 项/);
  await reopen();
  assert.equal(submit.textContent, '正在导入');

  state.import_jobs = {'dsh-import':{...queued, state:'running', queue_position:1}};
  state.import_tasks = [{...queued, job_id:'next-in-another-tab'}, completed];
  await poll();
  assert.match(page.get('agent-import-summary').textContent, /本批新建 4 条记忆/);
  assert.equal(submit.textContent, '完成');
  state.import_tasks = [completed];
  await poll();
  assert.match(page.get('agent-import-summary').textContent, /本批新建 4 条记忆/);
  assert.equal(poll, null, 'the last completed task stops polling');
  page.run("setText($('agent-import-summary'), '新的预览提示')");
  await page.run('loadAgents()');
  assert.equal(page.get('agent-import-summary').textContent, '新的预览提示',
    'polling must not replace a preview with an already finished selected batch');

  page.get('agent-import-dialog').close();
  state.import_jobs = {'dsh-import':{...queued, state:'running', queue_position:1}};
  state.import_tasks = [
    {...running, state:'complete', processed:5, unprocessed:0, created_memories:4},
    {...queued, state:'running', processed:1, unprocessed:3, queue_position:1},
  ];
  await page.run('loadAgents()');
  const progress = page.get('agent-import-tasks').children[1];
  assert.equal(progress.children[0].textContent, 'DSH 桌面版');
  assert.equal(progress.children[1].textContent, '正在导入，已处理 1 项，待处理 3 项。');
}

async function agentImportKeepsShowingDshProgressAfterClosingDialog(partial) {
  const client = {host:'dsh', variant:'desktop', status:'connected', found:true, target:'dsh',
    import_target:'dsh', history_importable:true};
  const web = {...client, variant:'web', target:'web'};
  const state = {availability:'ready', clients:partial ? [client] : [client, web], scanned:true,
    busy:false, issues:[], history_import:true, import_jobs:{}};
  let poll;
  const timers = {setTimeout(callback) { poll = callback; return callback; }, clearTimeout() {}};
  const page = setup((verb, body) => {
    if (verb === 'agent_connections') return response(state);
    assert.equal(verb, 'agent_import');
    assert.equal(body.source_key, client.import_target);
    if (body.action === 'options') {
      return response({roots:['dsh'], types:['session_turn'], source_id:'source', egress:[]});
    }
    if (body.action === 'preview') return response({plan_id:'plan', added:10, egress:[]});
    assert.equal(body.action, 'apply');
    const job = {job_id:'job', install_id:client.import_target, state:'running',
      started_at:1796697958, processed:0, unprocessed:10};
    state.import_jobs.dsh = job;
    return response({job});
  }, undefined, {timers});

  await page.run("switchTab('agents')");
  await page.get('agent-cards').children[0].children.flatMap(child => child.children)
    .find(child => child.textContent === '导入历史记忆').onclick();
  const history = page.get('agent-import-types').querySelector('input');
  history.checked = true;
  history.onchange();
  const submit = page.get('submit-agent-import');
  await submit.onclick();
  await submit.onclick();
  page.get('close-agent-import').onclick();
  assert.equal(page.get('agent-import-dialog').open, false);
  const task = () => page.get('agent-import-tasks').children[0];
  const name = partial ? 'DSH 桌面版' : 'DSH';
  assert.equal(page.get('agent-import-status-message').textContent, '导入任务');
  assert.match(task().textContent, new RegExp(name));
  assert.match(task().textContent, /正在导入.*已处理 0 项，待处理 10 项/);

  Object.assign(state.import_jobs.dsh, {processed:3, unprocessed:7, unconfirmed:1, added:2});
  await poll();
  assert.match(task().textContent, /已处理 3 项，待处理 7 项/);
  Object.assign(state.import_jobs.dsh, partial
    ? {state:'partial', processed:9, unprocessed:1, added:4, updated:2, failed:1,
      unconfirmed:1, without_output:1, already_imported:3, created_memories:8}
    : {state:'complete', processed:10, unprocessed:0, added:9, updated:1,
      unconfirmed:0, already_imported:3, created_memories:12});
  await poll();
  assert.equal(page.get('agent-import-status').hidden, false);
  assert.match(task().textContent, partial ? /部分完成/ : /导入完成/);
  await page.run("switchTab('agents')");
  assert.match(page.get('agent-import-tasks').children[0].textContent, partial
    ? /部分完成/ : /导入完成/);
}

(async () => {
  await ordinaryPortalsDoNotOfferAgentProfiles();
  await agentProfileReadsPersistedCapabilityTarget();
  await memoryPagesFollowVisibleEdgesDuringImports();
  await memoryPagerShowsPageNumbers();
  await memoryPagerStaysAlignedWhenBrowsedRecordsAreRemoved();
  await memoryPagerStaysOnLastPageWhenEarlierRecordIsInserted();
  await memoryPagerReturnsToFirstPageAfterUnviewedRecordsAreRemoved();
  await memoryPagerKeepsLastPageDisabledWhileAdvancingAfterPrefixRemoval();
  await memoryPagerRealignsPreviousPageAfterEarlierInsertions();
  await memoryPagerShowsIntermediatePageWhenTwoPageListHasInteriorWindow();
  await memoryPagerShowsLastPageForPartialTailOfSinglePageList();
  await dedicatedVideoSettingsHideOnlyTheDuplicateReadonlyCard();
  await experienceTabHandlesBootstrapFailure();
  await experienceOrganizationIsSeparateFromPersonalSummary();
  await organizeOptionsRespectPermissionsAndRunningJobs();
  await experiencesUseReadOnlyDetailAndBoundSession();

  await newLaunchReloadsExpiredDocument();
  await workBuddyConnectsDirectlyAndShowsClientAuthorization();
  await agentReplacementWaitsForExplicitConfirmation();
  await autoConnectReplacementUsesExplicitConfirmation();
  await swarmConnectionsRequireExplicitRestoreConsent();
  await swarmRestoreReplacementUsesTargetedRestoreAction();
  await agentConnectionsUseConsentAndInstanceTargets();
  await dshConnectOnlyShowsFailureAfterWorkerFinishes(false);
  await dshConnectOnlyShowsFailureAfterWorkerFinishes(true);
  await conflictingDshCardShowsNoActions();
  await launcherActionFollowsBackendCapability();
  await disconnectedDshWebImportsSharedHistory();
  await unavailableHistoryDoesNotShowImportButton();
  await agentVerificationShowsTheResultInTheSelectedRow();
  await agentRequestFailuresCanRetryWithoutLosingFeedback();
  for (const status of ['available', 'disconnected', 'not_connected']) {
    await agentHistoryAndConnectShareOneActionBar(status);
  }
  for (const language of ['zh-CN', 'en']) {
    for (const kind of ['without_output', 'with_output']) {
      for (const pending of [0, 2]) {
        const page = setup(() => response({}));
        page.run(`language='${language}'`);
        const summary = page.run(`agentImportPreviewSummary('${kind}', {unconfirmed:1,truncated:2}, ${pending})`);
        assert.equal(typeof summary, 'string');
        assert.doesNotMatch(summary, /\(\) =>|messages\[key\]/);
        assert.match(summary, language === 'en' ? /read limits/ : /读取限制/);
        assert.match(summary, language === 'en' ? /could not be confirmed/ : /无法确认/);
      }
    }
  }
  {
    const page = setup(() => response({}));
    const summary = page.run("agentImportPreviewSummary('import', {truncated:1}, 0)");
    assert.match(summary, /读取限制/);
    assert.doesNotMatch(summary, /没有待导入/);
  }
  await agentImportRequiresPreviewBeforeWriting();
  await agentImportRequiresPreviewBeforeWriting(true);
  for (const reimport of [false, true]) await agentImportUsesTerminalUnknownCount(reimport);
  await agentImportMixedPlanKeepsSelectionsAndProfileNotice();
  await agentImportRetryProfileUsesFrozenPlan(true);
  await agentImportRetryProfileUsesFrozenPlan(false);
  await agentImportRecoveredWriteShowsRecoveryResult();
  await agentImportUnavailableCountDegradesAndRecovers();
  for (const failure of [null, 'BackendError', 'AgentImportStorageError']) {
    await agentReimportRestoresOptions(failure, false);
    await agentReimportRestoresOptions(failure, true);
  }
  await agentUnconfirmedNeedsExplicitApproval();
  for (const host of ['codex', 'dsh', 'hermes']) await agentReextractsPreviouslyEmptyConversations(host);
  for (const change of ['count', 'target', 'egress']) {
    await agentReextractsPreviouslyEmptyConversations('hermes', change);
  }
  await agentImportClearsStalePreviewsAndConfirmsSavedReextraction();
  await agentImportPreviewStorageFailurePreservesSelection();
  await agentImportApplyFailureKeepsPlanForRetry('AgentImportStorageError', 403, 'agentImportStorage');
  await agentImportApplyFailureKeepsPlanForRetry('SpaceUnavailableError', 400, 'agentImportSpaceUnavailable');
  await agentImportReloadingRefreshesOptions();
  await agentImportUnknownSubmitKeepsSamePlan();
  await agentImportPreviewPermissionFailureKeepsSelection();
  await agentImportZeroCandidateKeepsWarningsAndReextractChoices();
  await agentImportExplainsIncompletePreviewAndSeparateReextract();
  await agentImportSubmitWaitsForReceiptBeforeReturningToSelection();
  await agentImportRunningJobReopenRestoresChoices();
  for (const action of ['preview', 'apply']) await agentImportRetryConflictReturnsToSelection(action);
  await agentImportGroupsExistingMemoryTypesUnderDetails();
  await workBuddySelectsProjectRootsBeforePreview();
  for (const close of [false, true]) await agentImportPollsMissingJob(close);
  for (const sameSource of [false, true]) await agentImportShowsBusyBeforeStatusRefresh(sameSource);
  await agentStartupDoesNotReplayOldFailures();
  await agentImportQueuesAnotherSourceWhileOneRuns(true);
  await agentRescanDoesNotReplayImportHistory();
  await agentNoticesExpireWithoutLosingProgress();
  for (const terminal of ['changed', 'interrupted']) await agentImportConflictFindsQueuedJob(terminal);
  await agentImportQueuesAnotherSourceWhileOneRuns();
  await agentImportKeepsShowingDshProgressAfterClosingDialog(false);
  await agentImportKeepsShowingDshProgressAfterClosingDialog(true);
  await languageSwitchKeepsFiltersAndResults();
  await collectiveClassLabelsUseRawFilterValues();
  await teamTopicShowsLandingAndLabelWithoutExtraFilters();
  await languageSwitchKeepsDraftAndPreference();
  await settingsOnlyExposeModelConnections();
  await portalLaunchUsesConfiguredLanguage();
  await taskMemoryKeepsSourceAndOpeningConsistent();
  await taskMemoryCopiesOnlyTheSelectedTaskId();
  await taskMemoryKeepsSearchAvailableAtBudgetLimit();
  await filterBadgeCountsAdditionalPanelConditions();
  await unifiedSearchKeepsScopesSeparate();
  await leftPageSwitchResetsMemoryFilters();
  await resetButtonClearsMemoryFiltersAndSearch();
  await overviewJumpResetsMemoryFiltersAndSearch();
  await topicShortcutsResetFilters();
  await profileSummaryDisplaysAndEditsWithoutLosingConflictingDraft();
  await profileHeroUsesProfileKeywordsAndAlwaysShowsHistory();
  await dreamingChangesShowOnlyActualMemoryChanges();
  await dreamingExplainsSubmissionAndJobFailures();
  await profileSummaryUpdateUsesExistingJobs();
  await overviewCountsAndFailure();
  await freshCopy();
  await markdownExportWithSource();
  await singleForgetUnlocksRemainingMemory();
  await partialBatchForget();
  await exportAuthorizationFailure();
  await selectionClearsOnRefresh();
  await inFlightDraft();
  await noticesExpireAndConfigurationRecoveryClearsErrors();
  await stalePreview();
  await settingsRestoreOverrideFromField();
  await settingsTestConnectionUsesDraftAndKeepsSaveIndependent();
  await settingsTestConnectionClearsStaleResultsAndShowsErrors();
  await sharedPageTestConnectionTargetsSelectedInstance();
  await settingsTestConnectionOnlySendsRequestedModelDrafts();
  await memoryPreviewsKeepTitlePrefixes();
  await detailContent();
  await rowActionsUseFreshLifecycleAndContent();
  await expiredReferenceOffersListRefresh();
  await expiredSessionStopsPortalActions();
  await sharedPageManagesBothInstances();
  await correctionPreviewHighlightsOnlyChanges();
  await correctionPreviewPreservesLinesAndFallsBackToFullText();
  await modalDuplicateSubmission();
  assert.match(html, /agentCleanupIncomplete:/);
  assert.match(html, /cleanup_incomplete:'agentCleanupIncomplete'/);
  console.log('portal frontend fixed-behavior checks passed');
})().catch(error => { console.error(error); process.exitCode = 1; })
  .finally(() => pageTimeouts.forEach(handle => clearTimeout(handle)));
