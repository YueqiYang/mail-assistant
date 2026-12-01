const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict'),path=require('node:path');
const node=()=>({innerHTML:'',classList:{add(){},remove(){}},addEventListener(){}});
const ctx=vm.createContext({document:{getElementById:node,querySelector:node,querySelectorAll:()=>[],addEventListener(){}},location:{search:'',hash:'#week'},history:{replaceState(){}},URLSearchParams,Intl,Date,structuredClone,fetch:()=>new Promise(()=>{}),setInterval(){},setTimeout(){},clearTimeout(){}});
vm.runInContext(fs.readFileSync(path.join(__dirname,'../web/app.js'),'utf8'),ctx);
vm.runInContext(`state={account:'test@example.org'};let calls=0;renderAgenda=()=>{};action=async(kind,data)=>{calls++;return {period:data.period,start:'2026-10-05',end:'2026-10-11',errors:[],dated:[{title:'Original'}],undated:[]}};`,ctx);
(async()=>{
 await vm.runInContext("loadAgenda('week')",ctx);
 await vm.runInContext("agenda.dated[0].title='Not cached';loadAgenda('week')",ctx);
 assert.equal(vm.runInContext('calls',ctx),1);assert.equal(vm.runInContext('agenda.dated[0].title',ctx),'Original');
 await vm.runInContext("loadAgenda('week',true)",ctx);assert.equal(vm.runInContext('calls',ctx),2);
 await vm.runInContext("agendaViews.get(agendaViewKey('week')).at-=31000;loadAgenda('week')",ctx);assert.equal(vm.runInContext('calls',ctx),3);
 vm.runInContext("clearAgendaViews();let resolveWeek;action=(kind,data)=>data.period==='week'?new Promise(resolve=>resolveWeek=resolve):Promise.resolve({period:'month',errors:[],dated:[],undated:[]});globalThis.weekLoading=loadAgenda('week')",ctx);
 await vm.runInContext("loadAgenda('month')",ctx);
 vm.runInContext("resolveWeek({period:'week',errors:[],dated:[],undated:[]})",ctx);await vm.runInContext('weekLoading',ctx);
 assert.equal(vm.runInContext('agenda.period',ctx),'month');
 console.log('Agenda cache copies, explicit refresh, expiry and late response isolation verified.');
})().catch(error=>{console.error(error);process.exitCode=1});
