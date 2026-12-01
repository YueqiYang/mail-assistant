(()=>{
 const profile=document.querySelector('a[data-testid="AppTabBar_Profile_Link"]');
 const account=profile?new URL(profile.href).pathname.split('/')[1]:'';
 const tabs=[...document.querySelectorAll('[role="tab"]')];
 const following=tabs.find(tab=>/^(Following|正在关注|关注中|正在關注)$/i.test(tab.innerText.trim()));
 const posts=[...document.querySelectorAll('article[data-testid="tweet"]')].map(article=>{
  const stamp=article.querySelector('time');
  const status=stamp?.closest('a')?.href||'';
  const match=status.match(/^https:\/\/(?:x|twitter)\.com\/([\w]+)\/status\/(\d+)/);
  if(!match||article.querySelector('[data-testid="placementTracking"]'))return null;
  const text=article.querySelector('[data-testid="tweetText"]')?.innerText||'';
  const card=article.querySelector('[data-testid="card.wrapper"]')?.innerText||'';
  const links=[...article.querySelectorAll('a[href]')].map(a=>({
   url:a.getAttribute('data-expanded-url')||(/^https:\/\//.test(a.title)?a.title:a.href),
   anchor:a.innerText||card||text}));
  return {id:match[2],author:match[1],url:status,created_at:stamp.dateTime,text:text+'\n'+card,links};
 }).filter(Boolean);
 return {account,following:!!following,selected:following?.getAttribute('aria-selected')==='true',
  url:location.href,posts};
})()
