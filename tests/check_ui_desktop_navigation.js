const fs=require('fs'),vm=require('vm'),assert=require('assert'),path=require('path');
const code=fs.readFileSync(path.join(__dirname,'../web/app.js'),'utf8');
const refresh=code.split('\n').find(line=>line.startsWith('async function refresh('));
let snapshot={account:'test',desktop_navigation:{id:'old',page:'literature'}};
const destinations=[];
const ctx={state:null,nav:[['home'],['literature'],['chat']],todoPeriods:['today'],page:'chat',
 api:async()=>snapshot,go:async target=>{destinations.push(target);ctx.page=target;},
 drawChrome(){},render(){},resetAccountUi(){},content:{},empty(){}};
vm.createContext(ctx);vm.runInContext('let desktopNavigationId=null;\n'+refresh,ctx);
(async()=>{
 await ctx.refresh();assert.deepEqual(destinations,[]); // Ignore a stale command on reopening.
 snapshot={account:'test',desktop_navigation:{id:'new',page:'literature'}};
 await ctx.refresh();assert.deepEqual(destinations,['literature']);
 await ctx.refresh();assert.deepEqual(destinations,['literature']);
 snapshot={account:'test',desktop_navigation:{id:'bad',page:'https://invalid.example'}};
 await ctx.refresh();assert.deepEqual(destinations,['literature']);
 snapshot={account:'test',desktop_navigation:{id:'today',page:'today'}};
 await ctx.refresh();assert.deepEqual(destinations,['literature','today']);
 console.log('Desktop notification navigation is validated, consumed once, and preserves reopening state.');
})().catch(e=>{console.error(e);process.exitCode=1;});
