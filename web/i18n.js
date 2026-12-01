"use strict";
// Translate interface nodes only; source content and editable values stay intact.
let interfaceLanguage='zh',interfaceCatalog={},interfaceKeys=[],interfacePattern=null,interfaceQueued=false;
const interfaceOriginals=new WeakMap(),interfaceAttributes=new WeakMap();
const interfaceContent='[data-user-content],.chat-body,.paper-card h3,.paper-relevance span,.paper-tags,.cal-entry-title,.agenda-body h3,.agenda-details,.star-mail-preview,.chat-history-item strong,.work-hint-row strong,.work-hint-description,textarea,input,.paper-abstract p[lang="en"]';
try{interfaceLanguage=localStorage.getItem('assistant-language')==='en'?'en':'zh';}catch{}
function translateInterface(text){
 if(interfaceLanguage!=='en')return text;
 const trimmed=text.trim();if(interfaceCatalog[trimmed])return text.replace(trimmed,interfaceCatalog[trimmed]);
 let result=interfacePattern?text.replace(interfacePattern,key=>interfaceCatalog[key]):text;
 // One-character units occur next to numbers or as standalone calendar labels.
 result=result.replace(/(\d+)\s*([封条次篇分秒天年月])/g,(_,n,unit)=>n+(interfaceCatalog[unit]||unit));
 return result.replace(/([.!?])(?=[A-Z])/g,'$1 ');
}
function applyInterfaceTranslations(){
 interfaceQueued=false;if(!document.documentElement)return;
 document.documentElement.lang=interfaceLanguage==='en'?'en':'zh-CN';
 const walker=document.createTreeWalker(document.documentElement,NodeFilter.SHOW_TEXT);
 while(walker.nextNode()){
  const node=walker.currentNode,parent=node.parentElement;if(!parent||parent.closest('script,style,'+interfaceContent))continue;
  let saved=interfaceOriginals.get(node);if(!saved||node.nodeValue!==saved.rendered)saved={source:node.nodeValue};
  const rendered=translateInterface(saved.source);if(node.nodeValue!==rendered)node.nodeValue=rendered;
  interfaceOriginals.set(node,{source:saved.source,rendered});
 }
 for(const element of document.querySelectorAll('[title],[aria-label],[placeholder]')){
  if(element.closest('[data-user-content]')||element.matches('.cal-event'))continue;
  const saved=interfaceAttributes.get(element)||{};
  for(const name of ['title','aria-label','placeholder']){
   if(!element.hasAttribute(name))continue;const value=element.getAttribute(name);
   const original=saved[name]&&value===saved[name].rendered?saved[name].source:value;
   const rendered=translateInterface(original);if(rendered!==value)element.setAttribute(name,rendered);
   saved[name]={source:original,rendered};
  }
  interfaceAttributes.set(element,saved);
 }
}
function queueInterfaceTranslations(){if(!interfaceQueued){interfaceQueued=true;requestAnimationFrame(applyInterfaceTranslations);}}
function applyInterfaceLanguage(choice,remember=true){
 interfaceLanguage=choice==='en'?'en':'zh';
 if(remember)try{localStorage.setItem('assistant-language',interfaceLanguage);}catch{}
 queueInterfaceTranslations();
}
function uiLocale(){return interfaceLanguage==='en'?'en-GB':'zh-CN';}
fetch('/i18n-en.json').then(r=>r.json()).then(catalog=>{interfaceCatalog=catalog;interfaceKeys=Object.keys(catalog).filter(k=>k.length>1).sort((a,b)=>b.length-a.length);interfacePattern=new RegExp(interfaceKeys.map(key=>key.replace(/[.*+?^${}()|[\]\\]/g,'\\$&')).join('|'),'g');queueInterfaceTranslations();});
new MutationObserver(queueInterfaceTranslations).observe(document.documentElement,{subtree:true,childList:true,characterData:true,attributes:true,attributeFilter:['title','aria-label','placeholder']});
queueInterfaceTranslations();
