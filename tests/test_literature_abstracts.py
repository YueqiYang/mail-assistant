import sys,json
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from literature_abstracts import full_english,PublisherAbstract,allowed,resolve,get_abstract,source_abstract
from storage import write_json

ABSTRACT='We investigated the neural mechanisms of stress and steroid hormone signaling. The experiments reveal distinct changes across neuronal populations, and provide a framework for understanding endocrine regulation of behavior.'

def test_full_original_retained_and_truncated_or_chinese_summaries_rejected():
    assert full_english('<p>'+ABSTRACT+'</p>')==ABSTRACT
    assert not full_english(ABSTRACT+'...')
    assert not full_english('这是根据标题推测的中文简述，并非摘要全文。')
    assert full_english(ABSTRACT+'<script>malicious()</script>')==ABSTRACT

def test_local_zotero_source_does_not_use_model_summary():
    assert source_abstract({'title':'Paper','summary':'中文简述'},{'zotero_item':{'abstract':ABSTRACT}})==ABSTRACT
    assert not source_abstract({'title':'Paper'},{'zotero_item':{'abstract':'Only a truncated snippet...'}})

def test_scholar_preview_without_explicit_complete_abstract_is_rejected():
    assert not source_abstract({'title':'Paper'},{'body':'Paper\nA Author - Journal\n...Some short preview...'})
    assert source_abstract({'title':'Paper'},{'body':'Paper\nAbstract\n'+ABSTRACT+'\n\nUnsubscribe'})==ABSTRACT

def test_publisher_abstract_excludes_other_sections():
    parser=PublisherAbstract();parser.feed('<section id="Abs1"><h2>Abstract</h2><div><p>'+ABSTRACT+'</p></div></section><section><p>Other text.</p></section>')
    assert full_english(parser.candidates[0])==ABSTRACT

def test_metadata_abstract_requires_the_same_doi_and_never_fetches_private_urls():
    urls=[]
    def fetch(url):
        urls.append(url);return json.dumps({'message':{'DOI':'10.1000/paper','abstract':'<jats:p>'+ABSTRACT+'</jats:p>'}})
    result=resolve({'doi':'10.1000/paper','article_url':'https://127.0.0.1/secret'},{},lambda:None,fetch)
    assert result['abstract']==ABSTRACT and result['source']=='Crossref'
    assert all(url.startswith('https://api.crossref.org/') for url in urls)
    assert not allowed('https://nature.com.evil.example/article') and not allowed('https://localhost/')

def test_only_title_returns_missing_without_inventing_an_abstract():
    result=resolve({'title':'Paper','summary':'This is a model summary.'},{},lambda:None,lambda url:None)
    assert result['status']=='missing' and not result['abstract']

def test_abstract_result_is_cached_and_does_not_repeat_the_lookup(tmp_path):
    config={'state_file':str(tmp_path/'state.json')}
    write_json(config['state_file'],{'literature':{'articles':{'one':{'doi':'10.1000/paper'}}}})
    urls=[]
    def fetch(url):
        urls.append(url);return json.dumps({'message':{'DOI':'10.1000/paper','abstract':ABSTRACT}})
    assert get_abstract(config,tmp_path,lambda:None,'one',fetch)['abstract']==ABSTRACT
    assert get_abstract(config,tmp_path,lambda:None,'one',fetch)['abstract']==ABSTRACT
    assert len(urls)==1

def test_existing_zotero_card_reads_its_feed_abstract_without_model_or_network(tmp_path):
    from test_zotero_feeds import database
    path=database(tmp_path/'zotero.sqlite')
    import sqlite3
    with sqlite3.connect(path) as db:
        db.execute('UPDATE itemDataValues SET value=? WHERE valueID=13',(ABSTRACT,))
    before=path.read_bytes()
    config={'email_check_times':['09:00'],'daily_todo_scan_time':'09:00',
        'preferences':{'zotero_database':str(path)}}
    def forbidden(*args):raise AssertionError('No model or network lookup needed')
    result=resolve({'source_type':'zotero','zotero_item_key':'KEY1','feed_name':'Nature Neuroscience'},config,forbidden,forbidden)
    assert result['abstract']==ABSTRACT and result['source']=='Zotero Feeds'
    assert path.read_bytes()==before
