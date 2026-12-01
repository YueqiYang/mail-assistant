const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict'),path=require('node:path'),{performance}=require('node:perf_hooks');
const nodes=new Map(),node=id=>{if(!nodes.has(id))nodes.set(id,{innerHTML:'',value:'',classList:{add(){},remove(){}},addEventListener(){},focus(){}});return nodes.get(id);};
const ctx=vm.createContext({document:{getElementById:node,querySelector:()=>node('query'),querySelectorAll:()=>[],addEventListener(){}},location:{search:'',hash:'#week'},history:{replaceState(){}},URLSearchParams,Intl,Date,structuredClone,fetch:()=>new Promise(()=>{}),setInterval(){},setTimeout(){},clearTimeout(){}});
vm.runInContext(fs.readFileSync(path.join(__dirname,'../web/calendar.js'),'utf8'),ctx);
vm.runInContext(fs.readFileSync(path.join(__dirname,'../web/app.js'),'utf8'),ctx);
const snapshot={period:'month',start:'2026-10-01',end:'2026-10-31',grid_start:'2026-09-28',grid_end:'2026-11-02',timezone:'Asia/Shanghai',read_at:'2026-10-07T12:00:00+08:00',errors:[],dated:[{kind:'calendar',id:'event',title:'Dated event',source:'Calendar',start:'2026-10-07T10:00:00+08:00',end:'2026-10-07T11:00:00+08:00',sort:'2026-10-07T10:00:00+08:00',all_day:false}],undated:[{kind:'task',id:'task',title:'Undated task',source:'Tasks',due:'',editable:true}]};
vm.runInContext(`state={account:'test',active_jobs:[]};agendaAnchor='2026-10-07';calMounted=()=>{};calendarMarkup=()=>'';agendaRangeSnapshot={account:'test',at:Date.now(),value:${JSON.stringify(snapshot)}};action=async()=>{throw Error('Must not use network for a covered range');};`,ctx);
(async()=>{
 const started=performance.now();
 for(const period of ['today','week','month','undated']){
  await vm.runInContext(`page='${period}';loadAgenda('${period}')`,ctx);
  assert.equal(vm.runInContext('agenda.period',ctx),period);
  const html=node('content').innerHTML;
  assert(html.includes('data-agenda-period="undated"'));
  assert(!/data-agenda-period="[^"]+" disabled/.test(html));
  if(period==='undated'){assert(html.includes('Undated task'));assert(!html.includes('Dated event'));}
  else assert(!html.includes('Undated task'));
 }
 const elapsed=performance.now()-started;assert(elapsed<500);
 vm.runInContext(`clearAgendaViews();let resolveOld;let resolveNew;let cancels=[];api=async(path,data)=>{if(path==='/api/cancel')cancels.push(data.id);return {};};action=(kind,data)=>data.period==='week'?new Promise(resolve=>resolveOld=resolve):new Promise(resolve=>resolveNew=resolve);page='week';globalThis.oldLoad=loadAgenda('week');agendaJobId='old-job';`,ctx);
 const switchStarted=performance.now();
 vm.runInContext(`page='month';globalThis.newLoad=loadAgenda('month')`,ctx);
 assert(performance.now()-switchStarted<500);
 assert.equal(vm.runInContext('agendaPeriod',ctx),'month');
 assert.equal(vm.runInContext('cancels[0]',ctx),'old-job');
 vm.runInContext(`resolveNew({period:'month',start:'2026-10-01',end:'2026-10-31',errors:[],dated:[],undated:[]})`,ctx);await vm.runInContext('newLoad',ctx);
 vm.runInContext(`resolveOld({period:'week',errors:[],dated:[],undated:[]})`,ctx);await vm.runInContext('oldLoad',ctx);
 assert.equal(vm.runInContext('agenda.period',ctx),'month');
 vm.runInContext(`state.active_jobs=[{action:'agenda'}];`,ctx);assert(vm.runInContext("canRunAction('agenda')",ctx));
 vm.runInContext(`state.active_jobs=[{action:'agenda_save'}];`,ctx);assert(!vm.runInContext("canRunAction('agenda')",ctx));
 console.log(`Four cached tabs rendered in ${elapsed.toFixed(1)} ms total; immediate range replacement, cancellation and stale-result isolation passed.`);
})().catch(error=>{console.error(error);process.exitCode=1;});
