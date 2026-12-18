const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm'),assert=require('node:assert/strict'),test=require('node:test');
const html=fs.readFileSync(path.join(__dirname,'../web/dashboard.html'),'utf8');
const source=html.slice(html.indexOf('async function loadFrame('),html.indexOf('// —— 框样式目录'));
function harness(fail){
 const more={disabled:true},errors=[],calls=[];
 const context={URLSearchParams,Promise,document:{getElementById:id=>id==='frmMore'?more:{prepend:e=>errors.push(e)},createElement:()=>({style:{},remove(){}})},AHAFrames:{loadStyles:async()=>[],loadCanonical:async()=>({})},AHARequest:{get:async(url,options)=>{calls.push({url,options});if(fail)throw Error('timeout');return url.startsWith('/cat/')?{items:[{work_id:2}],has_more:false,total:77095,canonical:{}}:{styles:[]}}}};
 vm.runInNewContext("let FWORKS=[{work_id:1}],FCANON={},FSTYLES=[],FQ='',FREVIEW=false,FHUMAN=false,FRAME_DATA=null,FRAME_CURSOR='cursor',FRAME_VERSION=0,FRAME_BUSY=false;function renderFRM(){};"+source+';globalThis.run=loadFrame;globalThis.state=()=>({busy:FRAME_BUSY,ids:FWORKS.map(w=>w.work_id)});',context);
 return {context,more,errors,calls};
}
test('pagination appends and restores the load button',async()=>{const h=harness(false);await h.context.run(true);assert.equal(JSON.stringify(h.context.state().ids),'[1,2]');assert.equal(h.more.disabled,false);assert.equal(h.context.state().busy,false);assert.equal(h.calls[0].options.timeout,20000);});
test('failed request leaves existing items and enables retry',async()=>{const h=harness(true);await h.context.run(true);assert.equal(JSON.stringify(h.context.state().ids),'[1]');assert.equal(h.context.state().busy,false);assert.equal(h.more.disabled,false);assert.equal(h.errors.length,1);assert.equal(typeof h.errors[0].onclick,'function');});
