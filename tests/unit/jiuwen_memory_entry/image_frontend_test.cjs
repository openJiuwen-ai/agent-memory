const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const all=[],events={};
class Element {
 constructor(tag){this.tag=tag;this.children=[];this.style={};this.events={};all.push(this);}
 append(...e){this.children.push(...e);} replaceChildren(...e){this.children=e;}
 querySelectorAll(tag){return this.children.filter(e=>e.tag===tag);} pause(){}
 get firstChild(){return this.children[0];} setAttribute(k,v){this[k]=v;}
 addEventListener(k,f){this.events[k]=f;} insertAdjacentElement(){}
 showModal(){this.open=true;} close(){this.open=false;this.events.close?.();}
}
const byId={'multimodal-memories':new Element('div')};
const unit={id:'one',segments:[{content:'摘要。'+'完整记忆'.repeat(200)}],tags:['a','b','c','d','e'],system_metadata:{media_revision:'rev'}};
vm.runInNewContext(fs.readFileSync(process.argv[2],'utf8'),{
 document:{createElement:t=>new Element(t),body:new Element('body')},
 window:{portalMediaUploads:{register(){}},addEventListener:(n,f)=>(events[n]??=[]).push(f),portalMediaTagEditor:(item,onSave)=>{ assert.equal(item.modality,'image'); assert.equal(item.tags_editable,true); const editor=new Element('div'); editor.append(...item.tags.map(t=>{const chip=new Element('span');chip.textContent=t;return chip;}));return editor; }},$:id=>byId[id],language:'zh',browserReady:Promise.resolve(),portalSession:'',
 URL:{createObjectURL:()=> 'blob:test',revokeObjectURL(){}},
 fetch:async path=>({ok:true,json:async()=>path.endsWith('capabilities')?{available:true}:{items:[unit],count:1},blob:async()=>({})}),
});
(async()=>{
 for(const onView of events['portal-memory-view']) onView({detail:{view:'multimodal',mode:'text',filters:{}}});
 for(let i=0;i<40;i++)await Promise.resolve();
 const cards=all.filter(e=>e.tag==='article');
 assert.equal(cards.length,2);
 const card=cards.find(e=>e.children[0].tag==='img');
 const dialog=all.find(e=>e['aria-labelledby']==='image-detail-title');
 assert.ok(card);assert.ok(!dialog.open);
 assert.equal(card.children[2].textContent,'摘要');
 assert.equal(card.children[1].children.length,4);
 assert.equal(card.children[1].children[3].textContent,'＋2');
 card.onclick();assert.ok(dialog.open);
 assert.equal(dialog.children[1].children[2].textContent,unit.segments[0].content);
 assert.equal(dialog.children[1].children[1].children.length,5);
 for(const expire of events['portal-session-expired']) expire();
 assert.equal(dialog.open,false);
})().catch(e=>{console.error(e);process.exitCode=1;});
