const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const source = fs.readFileSync(process.argv[2], 'utf8');
const start = source.indexOf('  async function saveVideoTags(');
const end = source.indexOf('  async function showDetail(', start);
assert.ok(start > 0 && end > start);
(async () => {
  let memories = [{id:'clip',tags:['猫','雪地']},{id:'event',tags:['猫','动物']}];
  let calls = [], fail = false;
  const context = vm.createContext({
    call: async () => ({tags_editable:true,scope:{org:'local',user:'u'},
      memories:structuredClone(memories),tags:[...new Set(memories.flatMap(m=>m.tags))]}),
    request: async (verb, payload) => {
      calls.push({verb,payload});
      return {outcomes:payload.selector.unit_ids.map((id,index) => {
        if (fail && index === 1) { fail = false; return {unit_id:id,error:'failure'}; }
        const memory = memories.find(m=>m.id===id);
        memory.tags = payload.patches[index].tags;
        return {unit_id:id,updated_unit:{id,tags:memory.tags},error:''};
      })};
    },
  });
  vm.runInContext(source.slice(start,end)+';this.saveTags=saveVideoTags;',context);
  const save = (tags, baseline, clearAll=false) => context.saveTags({id:'video'},tags,{baseline,clearAll});
  await save(['猫咪','雪地','动物','户外'],['猫','雪地','动物']);
  assert.equal(calls.length,1,'all changed memories use a single generic batch request');
  assert.equal(calls[0].verb,'batch_update');
  assert.ok(calls[0].payload.patches.every(p=>p.mode==='overwrite'));
  assert.equal(memories[0].tags.join(','),'雪地,猫咪,户外');
  assert.equal(memories[1].tags.join(','),'动物,猫咪,户外');
  await save([],['猫咪','雪地','动物','户外'],true);
  assert.ok(memories.every(m=>m.tags.length===0),'clear all targets latest records');
  fail=true;
  await assert.rejects(save(['猫'],[]),/部分记忆保存未完成/);
  const count=calls.length;
  await save(['猫'],[]);
  assert.equal(calls.length,count+1);
  assert.equal(calls.at(-1).payload.selector.unit_ids.join(','),'event','retry only changes failed records');
  assert.ok(memories.every(m=>m.tags.join(',')==='猫'));
  const complete=calls.length;
  await save(['猫'],[]);
  assert.equal(calls.length,complete,'repeating an applied delta must be a no-op');
})().catch(error=>{console.error(error);process.exitCode=1;});
