// The retired bridge reader may remain on disk, but no app path may start it.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const read=name=>fs.readFileSync(path.join(__dirname,'..',name),'utf8');
const app=read('web/app.js'),html=read('web/index.html'),desktop=read('desktop.py'),scanner=read('literature.py');
for(const marker of ['literature-source-x','x-extension-pair','x-extension-dialog','x-username'])assert(!app.includes(marker)&&!html.includes(marker));
assert(!desktop.includes('x_extension'));
assert(!scanner.includes('from x_browser import'));
assert(!scanner.includes("source_settings.get('x')"));
assert(app.includes('X 原动态')); // Existing saved papers keep their source links.
assert(app.includes('literature-source-email')&&app.includes('literature-source-zotero'));
console.log('X settings, pairing route, bridge startup and scanner removed; saved links and other sources retained');
