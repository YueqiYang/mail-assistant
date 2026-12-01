import sys,sqlite3,hashlib
from pathlib import Path
from datetime import timedelta
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from zotero_feeds import read_feeds,as_subscription
from literature import process_digest
from engine import Engine
from preferences import preferences,validate
from test_literature import configured,NOW,TITLE,URL,ResearchModel
from test_behavior import FakeGoogle


class BatchModel(ResearchModel):
    def ask(self,instruction,data,schema,purpose):
        if "papers" not in data:return super().ask(instruction,data,schema,purpose)
        self.literature_calls+=1
        return {"results":[{"id":paper["id"],"selected":paper["title"]==TITLE,
            "summary":"根据摘要：讨论神经类固醇动态。" if paper["title"]==TITLE else "",
            "relevance":"神经类固醇与应激机制相关。" if paper["title"]==TITLE else "",
            "topics":["类固醇激素与神经系统"] if paper["title"]==TITLE else [],
            "priority":3 if paper["title"]==TITLE else 0} for paper in data["papers"]]}


def database(path):
    db=sqlite3.connect(path)
    db.executescript("""
    CREATE TABLE feeds(libraryID INTEGER,name TEXT);
    CREATE TABLE feedItems(itemID INTEGER,guid TEXT);
    CREATE TABLE items(itemID INTEGER,libraryID INTEGER,key TEXT,dateAdded TEXT);
    CREATE TABLE fieldsCombined(fieldID INTEGER,fieldName TEXT);
    CREATE TABLE itemData(itemID INTEGER,fieldID INTEGER,valueID INTEGER);
    CREATE TABLE itemDataValues(valueID INTEGER,value TEXT);
    CREATE TABLE creators(creatorID INTEGER,firstName TEXT,lastName TEXT,fieldMode INTEGER);
    CREATE TABLE creatorTypes(creatorTypeID INTEGER,creatorType TEXT);
    CREATE TABLE itemCreators(itemID INTEGER,creatorID INTEGER,creatorTypeID INTEGER,orderIndex INTEGER);
    INSERT INTO feeds VALUES(8,'Nature Neuroscience');
    INSERT INTO creatorTypes VALUES(1,'author');
    INSERT INTO creators VALUES(1,'Yueqi','Yang',0);
    """)
    for field_id,name in enumerate(['title','url','abstractNote','publicationTitle'],1):db.execute('INSERT INTO fieldsCombined VALUES(?,?)',(field_id,name))
    for ident,title,date,library in [(1,TITLE,'2026-10-08 00:00:00',8),(2,'Unrelated mechanical materials topic','2026-10-08 00:30:00',8),(3,'Old paper','2026-10-01 00:00:00',8),(4,'Private library paper','2026-10-08 00:30:00',1)]:
        db.execute('INSERT INTO items VALUES(?,?,?,?)',(ident,library,'KEY'+str(ident),date))
        if library==8:db.execute('INSERT INTO feedItems VALUES(?,?)',(ident,'GUID'+str(ident)))
        for field_id,value in enumerate([title,URL+str(ident),'Neurosteroid stress brain abstract' if ident==1 else '', 'Nature Neuroscience'],1):
            value_id=ident*10+field_id
            db.execute('INSERT INTO itemDataValues VALUES(?,?)',(value_id,value))
            db.execute('INSERT INTO itemData VALUES(?,?,?)',(ident,field_id,value_id))
        db.execute('INSERT INTO itemCreators VALUES(?,?,?,?)',(ident,1,1,0))
    db.commit();db.close();return path


def test_read_only_recent_feeds_excludes_private_and_old_and_cached(tmp_path):
    path=database(tmp_path/'zotero.sqlite');before=path.read_bytes()
    items,counts=read_feeds(path,NOW-timedelta(days=1),NOW)
    assert len(items)==2 and counts['feeds']==1
    assert items[0]['authors']==['Yueqi Yang']
    remaining,next_counts=read_feeds(path,NOW-timedelta(days=1),NOW,[items[0]['id']])
    assert len(remaining)==1 and next_counts['cached']==1
    assert path.read_bytes()==before


def test_positive_and_negative_screening_decisions_are_both_skipped_next_run(tmp_path):
    path=database(tmp_path/'zotero.sqlite');value,state=configured(tmp_path)
    value['preferences']=preferences(value)
    value['preferences'].update(literature_sources={'email':False,'zotero':True},zotero_database=str(path))
    model=BatchModel();engine=Engine(value,lambda:FakeGoogle(),model,tmp_path/'runtime')
    engine.state=state;window={'from':(NOW-timedelta(days=1)).isoformat(),'to':NOW.isoformat()}
    assert process_digest(engine,[],window,NOW)
    assert model.literature_calls==1
    assert len(engine.state['literature']['decisions'])==2
    paper=next(iter(engine.state['literature']['articles'].values()))
    assert paper['authors']==['Yueqi Yang'] and paper['source_type']=='zotero' and paper['gmail_url']==''
    assert process_digest(engine,[],window,NOW)
    assert model.literature_calls==1 and engine.state['literature']['last_zotero_counts']['cached']==2
    assert len(engine.state['literature']['digests'])==1


def test_zotero_only_manual_run_does_not_connect_google(tmp_path):
    path=database(tmp_path/'zotero.sqlite');value,state=configured(tmp_path)
    value['preferences']=preferences(value)
    value['preferences'].update(literature_sources={'email':False,'zotero':True},zotero_database=str(path))
    def google():raise AssertionError('Google must not be used for Zotero-only literature')
    model=BatchModel()
    engine=Engine(value,google,model,tmp_path/'runtime')
    result=engine.run(literature_manual=True,now=NOW)
    assert result['status']=='complete',result


def test_missing_database_is_explicit_and_does_not_write(tmp_path):
    with pytest.raises(RuntimeError,match='未找到 Zotero'):
        read_feeds(tmp_path/'missing.sqlite',NOW-timedelta(days=1),NOW)
    assert not (tmp_path/'missing.sqlite').exists()


def test_source_preference_validation_and_backward_defaults():
    from test_behavior import CONFIG
    original=preferences(CONFIG)
    assert original['literature_sources']=={'email':True,'zotero':False}
    assert validate(original)['zotero_database']==''
    original['literature_sources']={'email':False,'zotero':False}
    with pytest.raises(ValueError,match='至少选择'):validate(original)


def test_already_pushed_mail_paper_skips_zotero_model_and_merges_authors(tmp_path):
    from literature import article_keys
    path=database(tmp_path/'zotero.sqlite');value,state=configured(tmp_path)
    value['preferences']=preferences(value)
    value['preferences'].update(literature_sources={'email':False,'zotero':True},zotero_database=str(path))
    state['literature']['articles']={'existing':{'id':'existing','title':TITLE,'authors':[], 'notified_at':NOW.isoformat(),'priority':3,'topics':['类固醇激素与神经系统']}}
    state['literature']['article_aliases']={key:'existing' for key in article_keys(TITLE,URL+'1')}
    class Model(BatchModel):
        def ask(self,instruction,data,schema,purpose):
            assert all(paper["title"]!=TITLE for paper in data["papers"])
            return super().ask(instruction,data,schema,purpose)
    model=Model();engine=Engine(value,lambda:FakeGoogle(),model,tmp_path/'runtime');engine.state=state
    window={'from':(NOW-timedelta(days=1)).isoformat(),'to':NOW.isoformat()}
    assert process_digest(engine,[],window,NOW)
    assert model.literature_calls==1
    assert len(state['literature']['articles'])==1
    assert state['literature']['articles']['existing']['authors']==['Yueqi Yang']


def test_reader_stops_at_checkpoint_without_mutating_database(tmp_path):
    path=database(tmp_path/'zotero.sqlite');before=path.read_bytes()
    def stop():raise RuntimeError('cancelled')
    with pytest.raises(RuntimeError,match='cancelled'):
        read_feeds(path,NOW-timedelta(days=1),NOW,check=stop)
    assert path.read_bytes()==before


def test_feed_payload_does_not_duplicate_local_abstract_metadata(tmp_path):
    from literature import newsletter_parts
    path=database(tmp_path/'zotero.sqlite')
    items,_=read_feeds(path,NOW-timedelta(days=1),NOW)
    msg,source=as_subscription(items[0])
    payload,_=newsletter_parts(source)[0]
    assert 'zotero_item' not in payload
    assert payload['body'].count('Neurosteroid stress brain abstract')==1
