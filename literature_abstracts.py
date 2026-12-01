"""On-demand English source abstracts. Never use model summaries or Scholar snippets."""
import json
import re
import time
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, unquote, urlparse, urljoin
from storage import read_json, write_json, run_lock
from preferences import preferences
from operation_control import checkpoint

HOSTS = ('nature.com', 'cell.com', 'sciencedirect.com', 'science.org', 'biorxiv.org', 'medrxiv.org', 'doi.org', 'api.crossref.org')

def allowed(url):
    from literature import public_https
    host=urlparse(url).hostname or ''
    return public_https(url) and any(host==h or host.endswith('.'+h) for h in HOSTS)

class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, newurl):
        if not allowed(newurl):raise ValueError('Unsupported abstract redirect')
        return super().redirect_request(request,fp,code,message,headers,newurl)

def fetch(url):
    if not allowed(url):raise ValueError('Unsupported abstract source')
    checkpoint()
    request=urllib.request.Request(url,headers={'User-Agent':'MailAssistant/3.0.0 (research abstract viewer)','Accept':'application/json,text/html'})
    with urllib.request.build_opener(SafeRedirect()).open(request,timeout=8) as response:
        data=response.read(2_000_001)
        if len(data)>2_000_000:raise ValueError('Abstract source too large')
        return data.decode('utf-8',errors='replace')

class Text(HTMLParser):
    def __init__(self):super().__init__(convert_charrefs=True);self.parts=[];self.hidden=0
    def handle_starttag(self,tag,attrs):
        if tag in ('script','style'):self.hidden+=1
        if tag in ('p','div','br','section','jats:p','jats:title'):self.parts.append('\n')
    def handle_endtag(self,tag):
        if tag in ('script','style'):self.hidden=max(0,self.hidden-1)
    def handle_data(self,text):
        if not self.hidden:self.parts.append(text)

def full_english(raw):
    if not isinstance(raw,str):return ''
    parser=Text();parser.feed(raw)
    text='\n'.join(' '.join(line.split()) for line in ''.join(parser.parts).splitlines() if line.strip())
    text=re.sub(r'^(?:Abstract|Summary)\s*[:：]?\s*','',text,flags=re.I).strip()
    # Truncated previews are not complete abstracts; do not trim a full abstract.
    if not text or len(text)>60000 or re.search(r'\.\.\.|…|\[\s*\.\.\.\s*\]',text):return ''
    if len(re.findall(r'[A-Za-z]+',text))<8 or len(re.findall(r'[\u4e00-\u9fff]',text))>len(text)*.05:return ''
    return text

class PublisherAbstract(HTMLParser):
    def __init__(self):super().__init__(convert_charrefs=True);self.stack=[];self.capture=None;self.parts=[];self.candidates=[]
    def handle_starttag(self,tag,attrs):
        attrs=dict(attrs)
        if tag=='meta' and attrs.get('name','').lower()=='citation_abstract':self.candidates.append(attrs.get('content',''))
        if tag in ('meta','link','img','br','input','hr','source'):return
        self.stack.append(tag)
        marker=attrs.get('id','')+' '+attrs.get('class','')+' '+attrs.get('data-title','')
        if self.capture is None and (attrs.get('id')=='Abs1' or re.search(r'(?:^|\s)(?:abstract|abstractSection|abstractInFull|section-abstract)(?:\s|$)',marker,re.I)):
            self.capture=len(self.stack);self.parts=[]
        if self.capture and tag in ('p','div','h2','h3'):self.parts.append('\n')
    def handle_endtag(self,tag):
        if self.capture and len(self.stack)==self.capture:
            self.candidates.append(''.join(self.parts));self.capture=None
        if self.stack:self.stack.pop()
    def handle_data(self,text):
        if self.capture and self.stack[-1] not in ('script','style'):self.parts.append(text)

def source_abstract(paper,mail):
    z=mail.get('zotero_item')
    if z:return full_english(z.get('abstract',''))
    body=mail.get('body','');title=paper.get('title','')
    start=body.find(title)
    if start<0:return ''
    tail=body[start+len(title):]
    match=re.search(r'(?:^|\n)\s*Abstract\s*[:：]?\s*\n(.+?)(?=\n\s*\n|\nhttps://|\n(?:Read more|View article|Unsubscribe)|$)',tail,re.S|re.I)
    return full_english(match.group(1)) if match else ''

def resolve(paper,config,api_factory,fetcher=fetch):
    text=full_english(paper.get('abstract',''))
    if text:return {'status':'found','abstract':text,'source':paper.get('abstract_source','来源摘要')}
    if paper.get('source_type')=='zotero':
        try:
            from zotero_feeds import detect_database,readonly_database
            with readonly_database(detect_database(preferences(config)['zotero_database'])) as db:
                rows=db.execute("SELECT v.value FROM items i JOIN feedItems fi ON fi.itemID=i.itemID JOIN feeds f0 ON f0.libraryID=i.libraryID JOIN itemData d ON d.itemID=i.itemID JOIN fieldsCombined f ON f.fieldID=d.fieldID JOIN itemDataValues v ON v.valueID=d.valueID WHERE i.key=? AND f.fieldName='abstractNote' AND f0.name=?",(paper.get('zotero_item_key',''),paper.get('feed_name',''))).fetchall()
                for row in rows:
                    text=full_english(row[0])
                    if text:return {'status':'found','abstract':text,'source':'Zotero Feeds'}
        except (OSError,RuntimeError):pass
    elif paper.get('message_id'):
        try:
            from literature import newsletter
            msg=api_factory().call('gmail','messages/'+quote(paper['message_id'],safe=''),params={'format':'full'})
            mail=newsletter(msg)
            text=source_abstract(paper,mail) if mail else ''
            if text:return {'status':'found','abstract':text,'source':'原订阅邮件'}
        except Exception as exc:
            from operation_control import OperationCancelled
            if isinstance(exc,OperationCancelled):raise
    url=paper.get('article_url','')
    doi=paper.get('doi','')
    if not doi:
        match=re.search(r'10\.\d{4,9}/[^\s?#]+',unquote(url))
        doi=match.group().rstrip('.,;') if match else ''
        if not doi and urlparse(url).hostname in ('nature.com','www.nature.com'):
            match=re.search(r'/articles/([^/?]+)',url)
            if match:doi='10.1038/'+match.group(1)
    errors=False
    if doi:
        try:
            record=json.loads(fetcher('https://api.crossref.org/works/'+quote(doi,safe='')))['message']
            if str(record.get('DOI','')).casefold()==doi.casefold():
                text=full_english(record.get('abstract',''))
                if text:return {'status':'found','abstract':text,'source':'Crossref'}
        except Exception:errors=True
    if url and allowed(url):
        try:
            parser=PublisherAbstract();parser.feed(fetcher(url))
            for raw in parser.candidates:
                text=full_english(raw)
                if text:return {'status':'found','abstract':text,'source':'期刊论文页面'}
        except Exception:errors=True
    return {'status':'unavailable' if errors else 'missing','abstract':'','source':''}

def get_abstract(config,runtime,api_factory,ident,fetcher=fetch):
    state=read_json(config['state_file']);paper=state.get('literature',{}).get('articles',{}).get(ident)
    if not paper:raise RuntimeError('未找到这篇文献，请刷新后重试。')
    path=Path(runtime)/'literature-abstracts.json'
    key=str(ident)+':'+paper.get('article_url','')
    cached=read_json(path).get(key) if path.exists() else None
    if cached and (cached['status']=='found' or time.time()-cached.get('checked_at',0)<3600):return cached
    result={**resolve(paper,config,api_factory,fetcher),'checked_at':time.time()}
    with run_lock(path.with_suffix('.lock')):
        cache=read_json(path) if path.exists() else {};cache[key]=result;write_json(path,cache)
    return result
