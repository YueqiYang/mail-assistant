import sys,threading,time
from pathlib import Path
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from zotero_feeds import as_subscription
from literature import zotero_batches,analyze_zotero_batch,screen_subscriptions,NewsletterScreenFailure


def jobs(count):
    return [as_subscription({'id':'zotero:'+str(i),'title':'Neurosteroid dynamics in neural circuits '+str(i),'abstract':'Full abstract '+str(i),'journal':'Nature Neuroscience','authors':['Yueqi Yang'],'url':'https://doi.org/10.1000/test'+str(i),'doi':'','feed_name':'Nature Neuroscience','added_at':'2026-10-11T09:00:00Z','item_key':'KEY'+str(i),'library_id':1}) for i in range(count)]


def rejected(data):
    return {'results':[{'id':paper['id'],'selected':False,'summary':'','relevance':'','topics':[],'priority':0} for paper in data['papers']]}


def test_32_papers_use_four_parallel_calls_and_main_thread_commits():
    barrier=threading.Barrier(4);calls=[];main=threading.get_ident()
    class Model:
        def ask(self,instruction,data,schema,purpose):
            assert threading.get_ident()!=main and len(data['papers'])==8
            assert all(set(p)=={'id','title','abstract','journal'} for p in data['papers'])
            calls.append(data);barrier.wait(timeout=3);return rejected(data)
    result=list(screen_subscriptions(Model(),jobs(32),{},lambda:None,lambda text:None,32,0))
    assert len(calls)==4 and len(result)==32
    assert all(papers==[] for _,_,papers,_ in result)


def test_batch_size_limit_never_truncates_an_abstract():
    source=jobs(3);source[0][1]['zotero_item']['abstract']='x'*23000
    groups=zotero_batches(source)
    assert len(groups)==1 or len(groups)==2
    assert sum(len(group) for group in groups)==3
    assert source[0][1]['zotero_item']['abstract']=='x'*23000
    assert all(len(group)<=8 for group in zotero_batches(jobs(25)))


@pytest.mark.parametrize('kind',['missing','duplicate','unknown','bad_selection'])
def test_incomplete_or_conflicting_batch_results_are_not_committed(kind):
    class Model:
        def ask(self,instruction,data,schema,purpose):
            result=rejected(data)
            if kind=='missing':result['results'].pop()
            elif kind=='duplicate':result['results'][1]['id']='0'
            elif kind=='unknown':result['results'][1]['id']='9'
            else:result['results'][0]['selected']=True
            return result
    with pytest.raises(ValueError):analyze_zotero_batch(Model(),jobs(2))


def test_batch_failure_drains_verified_groups_and_never_starts_a_later_batch():
    barrier=threading.Barrier(4);failure_seen=threading.Event();calls=[]
    class Model:
        def ask(self,instruction,data,schema,purpose):
            title=data['papers'][0]['title'];calls.append(title);barrier.wait(timeout=3)
            if title.endswith(' 0'):raise RuntimeError('Test failure')
            assert failure_seen.wait(timeout=3)
            return rejected(data)
    progress=lambda text:failure_seen.set() if '遇到问题' in text else None
    results=[]
    with pytest.raises(NewsletterScreenFailure):
        for result in screen_subscriptions(Model(),jobs(40),{},lambda:None,progress,40,0):results.append(result)
    assert len(calls)==4 and len(results)==24
    assert not any(title.endswith(' 32') for title in calls)


def test_selected_results_use_local_metadata_not_model_guesses():
    class Model:
        def ask(self,instruction,data,schema,purpose):
            return {'results':[{'id':'0','selected':True,'summary':'根据摘要整理。','relevance':'神经类固醇研究。','topics':['类固醇激素与神经系统'],'priority':3}]}
    msg,mail,selected=analyze_zotero_batch(Model(),jobs(1))[0]
    assert selected[0]['authors']==['Yueqi Yang']
    assert selected[0]['title']==mail['zotero_item']['title']
    assert selected[0]['article_url']==mail['links'][0]['url']
