const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const nodes=new Map(),listeners={},registered={};
function register(kind,fn,capture=false){(registered[kind]??=[]).push({fn,capture});listeners[kind]=async event=>{let stopped=false;event.stopImmediatePropagation=()=>stopped=true;for(const entry of [...registered[kind]].sort((a,b)=>Number(b.capture)-Number(a.capture))){await entry.fn(event);if(stopped)break;}};}
const node=id=>{if(!nodes.has(id))nodes.set(id,{innerHTML:'',value:'',disabled:false,querySelector(){return null},classList:{add(){},remove(){}},addEventListener(){},focus(){},showModal(){},close(){}});return nodes.get(id)};
const context=vm.createContext({document:{getElementById:node,addEventListener:register,querySelector:()=>node('query'),querySelectorAll:()=>[]},location:{search:'',hash:'#home'},history:{replaceState(){}},URLSearchParams,Intl,Date,fetch:()=>new Promise(()=>{}),setInterval(){},setTimeout(){},clearTimeout(){}});
vm.runInContext(fs.readFileSync(require('node:path').join(__dirname,'../web/app.js'),'utf8'),context);
const scanning={id:'scan-only',action:'scan',progress:'检查邮件 <unsafe>',started_at:Date.now()/1000,cancellable:true};
vm.runInContext(`state={active_jobs:[${JSON.stringify(scanning)}]};`,context);
assert(vm.runInContext("canRunAction('chat') && canRunAction('agenda') && canRunAction('starred') && canRunAction('mail_context')",context));
assert(!vm.runInContext("canRunAction('scan') || canRunAction('account') || canRunAction('resolve_date')",context));
vm.runInContext("pendingActions.set('local-scan','scan');updateBusy();",context);
assert(!vm.runInContext('busy',context));
vm.runInContext("state.active_jobs.push({action:'chat'});updateBusy();",context);
assert(vm.runInContext("busy && canRunAction('agenda') && !canRunAction('chat')",context));
vm.runInContext("state.active_jobs.pop();updateBusy();",context);
vm.runInContext("pendingActions.set('local-chat','chat');updateBusy();",context);
assert(vm.runInContext("busy && canRunAction('agenda') && !canRunAction('chat')",context));
vm.runInContext("pendingActions.delete('local-chat');updateBusy();",context);
assert(!vm.runInContext('busy',context));
let html=vm.runInContext(`operationRow(${JSON.stringify({...scanning,id:'<job>'})})`,context);
assert(html.includes('取消当前操作')&&html.includes('data-job="&lt;job&gt;"')&&html.includes('&lt;unsafe&gt;')&&!html.includes('<unsafe>'));
vm.runInContext("api=async(path,data)=>{globalThis.cancelRequest={path,data};return {finishing_write:false}};refresh=async()=>{};",context);
(async()=>{
 const button={dataset:{action:'cancel-operation',job:'scan-only'}};
 await listeners.click({target:{closest:()=>button}});
 assert.equal(vm.runInContext('cancelRequest.path',context),'/api/cancel');
 assert.equal(vm.runInContext('cancelRequest.data.id',context),'scan-only');
 assert(button.disabled&&button.textContent==='取消中…');
 // Cancelling a scan must not pull a user out of a chat they opened meanwhile.
 vm.runInContext("page='home';globalThis.navigations=[];go=async page=>navigations.push(page);action=async()=>{page='chat';return {status:'stopped'}};",context);
 await vm.runInContext("performScan('manual')",context);
 assert.equal(vm.runInContext('page',context),'chat');
 assert.equal(vm.runInContext('navigations.length',context),0);
 // A cancelled chat restores the unsent prompt, and scan progress stays independent.
 node('chat-input').value='保留问题草稿';node('chat-mode').value='工作讨论';
 vm.runInContext("pendingActions.clear();pendingActions.set('scan','scan');state.active_jobs=[{action:'scan'}];renderChat=()=>{document.getElementById('chat-input').value=chatDraft};action=async()=>{const error=new Error('取消');error.name='AbortError';throw error};",context);
 await vm.runInContext('sendChat()',context);
 assert.equal(vm.runInContext('chatDraft',context),'保留问题草稿');
 assert.equal(vm.runInContext('pendingChat',context),'');
 console.log('Operation isolation, scan/chat coexistence, scoped cancellation, preserved navigation and cancelled chat draft verified.');
})().catch(error=>{console.error(error);process.exitCode=1});
