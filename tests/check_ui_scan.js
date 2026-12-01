const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const source = fs.readFileSync(require('node:path').join(__dirname, '../web/app.js'), 'utf8');
const nodes = new Map();
const node = id => {
    if (!nodes.has(id)) nodes.set(id, {innerHTML: '', classList: {add() {}, remove() {}}, addEventListener() {}});
    return nodes.get(id);
};
const context = vm.createContext({
    document: {getElementById: node, addEventListener() {}, querySelector: () => node('query'), querySelectorAll: () => []},
    location: {search: '', hash: '#confirm'}, history: {replaceState() {}},
    URLSearchParams, Intl, Date, fetch: () => new Promise(() => {}), setInterval() {}, setTimeout() {}, clearTimeout() {},
});
vm.runInContext(source, context);
const window = {from: '2026-10-08T01:00:00Z', to: '2026-10-09T01:00:00Z'};
const fixture = {
    pending_catchup: {branches: ['literature'], ranges: {star_check: window, daily_scan: window, literature: window}},
    literature: {failure: {reason: '<test> oversized newsletter', gmail_url: 'https://mail.google.com/'}},
    date_questions: [], calendar_pending: [], tasks_pending: [], uncertain_stars: 0,
    active: null, external_running: false,
};
vm.runInContext(`state=${JSON.stringify(fixture)};renderConfirm();`, context);
let html = nodes.get('content').innerHTML;
assert(html.includes('研究文献推送：'));
assert(!html.includes('待回复邮件：') && !html.includes('日历与 Tasks 待办：'));
assert(html.includes('已完成：待回复邮件、日历与 Tasks 待办'));
assert(html.includes('&lt;test&gt; oversized newsletter') && !html.includes('<test>'));
vm.runInContext('state.active={progress:"Working"};renderConfirm();', context);
html = nodes.get('content').innerHTML;
assert(html.includes('补查进行中') && /data-action="approve" disabled/.test(html));
assert(/data-action="skip" disabled/.test(html));
assert.equal(vm.runInContext('elapsedLabel(2175)', context), '36 分 15 秒');
console.log('Pending scope, failure escaping, running controls and elapsed labels verified.');

vm.runInContext(`state.pending_catchup.failure={stage:'邮件智能识别',error:'<private> oversized attachment'};state.active=null;renderConfirm();`,context);
html=nodes.get('content').innerHTML;
assert(html.includes('邮件智能识别未完成：&lt;private&gt; oversized attachment')&&!html.includes('<private>'));
vm.runInContext(`state.pending_catchup.failure={stage:'邮件星标验证',error:'OLD STAR ERROR'};renderConfirm();`,context);
html=nodes.get('content').innerHTML;
assert(!html.includes('OLD STAR ERROR'));
vm.runInContext(`state.pending_catchup.failure={stage:'研究文献筛选',branches:['literature'],error:state.literature.failure.reason};renderConfirm();`,context);
html=nodes.get('content').innerHTML;
assert.equal((html.match(/oversized newsletter/g)||[]).length,1);
