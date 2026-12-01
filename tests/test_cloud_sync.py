import copy
import json
import sys
from pathlib import Path
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cloud_sync import CloudSync, local_entries, mail_context, sync_now, legacy_mail_context
from storage import write_json, read_json
from accounts import blank_state
from google_api import ApiError
from test_behavior import CONFIG, NOW, message, FakeGoogle, FakeModel, engine, action
from engine import digest
from thread_content import stable_payload, thread_version
from preferences import preferences
from datetime import timedelta
import hashlib
import cloud_sync


class Drive(FakeGoogle):
    def __init__(self, files):
        super().__init__()
        self.files = files
        self.uploads = 0
        self.downloads = 0
        self.fail = False

    def pages(self, service, path, collection, params):
        assert service == 'drive' and params['spaces'] == 'appDataFolder'
        if self.fail:
            raise ApiError(403, 'No permission')
        return [{'id': k, 'name': v['name'], 'version': str(v['version'])} for k, v in self.files.items()]

    def call(self, service, path, method='GET', body=None, params=None):
        if method == 'POST':
            assert body['parents'] == ['appDataFolder']
            ident = str(len(self.files)+1)
            self.files[ident] = {'name': body['name'], 'version': 1, 'document': {}}
            return {'id': ident}
        ident = path.split('/')[-1]
        if method == 'PATCH':
            assert service == 'drive_upload' and params['uploadType'] == 'media'
            self.uploads += 1
            self.files[ident]['document'] = json.loads(body)
            self.files[ident]['version'] += 1
            return {'id': ident, 'version': str(self.files[ident]['version'])}
        self.downloads += 1
        return copy.deepcopy(self.files[ident]['document'])


def device(folder, files, state=None, **settings):
    cfg = {**CONFIG, 'cloud_sync_enabled': True, 'state_file': str(folder/'state.json'), **settings}
    saved = state or blank_state(CONFIG['account_email'], NOW)
    write_json(cfg['state_file'], saved)
    return cfg, saved, CloudSync(cfg, folder/'runtime', Drive(files))


def record(config, msg, **decision):
    return {'source_hash': digest({k: msg.get(k) for k in ('id','threadId','internalDate')} |
                                  {'payload': stable_payload(msg['payload'])}),
            'thread_id': msg['threadId'], 'thread_version': thread_version({'messages':[msg]}),
            'context': mail_context(config),
            'decision': {'needs_reply': False, 'reason':'已处理', 'actions':[], **decision}}


def paper(ident='paper', **fields):
    return {'id':ident,'title':'A relevant research paper','article_url':'https://example.org/paper',
            'doi':'10.1234/same','first_seen_at':NOW.isoformat(), 'authors':['A','B'], 'journal':'bioRxiv',
            'source_type':'zotero','source_family':'Zotero Feeds','feed_name':'bioRxiv',
            'summary':'Summary','relevance':'Relevance','topics':['神经内分泌'],'priority':3,
            'basis':'Feed 摘要','received_at':NOW.isoformat(), **fields}


def test_pc_records_and_zotero_results_reach_phone_without_credentials(tmp_path):
    files = {}
    cfg, state, pc = device(tmp_path/'pc', files)
    state['daily_scan']['identification_records'] = {'m1':record(cfg,message('m1'))}
    state['daily_scan']['last_successful_mail_scan_at'] = NOW.isoformat()
    state['literature']['articles'] = {'paper':paper()}
    state['literature']['digests'] = [{'id':'d1','at':NOW.isoformat(),'article_keys':['paper'],'featured_keys':['paper'],'count':1}]
    state['access_token'] = 'DO_NOT_UPLOAD'
    state['chat_messages'] = [{'content':'PRIVATE_CHAT'}]
    state['pending_catchup'] = {'status':'LOCAL_ONLY'}
    pc.exchange(state)
    mobile_cfg, mobile_state, mobile = device(tmp_path/'phone', files)
    mobile.exchange(mobile_state)
    assert mobile_state['daily_scan']['identification_records']['m1']['decision']['reason'] == '已处理'
    assert mobile_state['daily_scan']['last_successful_mail_scan_at'] == NOW.isoformat()
    assert mobile_state['literature']['digests'][0]['article_keys'] == ['paper']
    assert mobile_state['literature']['articles']['paper']['source_type'] == 'zotero'
    assert 'DO_NOT_UPLOAD' not in json.dumps(files) and 'PRIVATE_CHAT' not in json.dumps(files)
    assert mobile_state['pending_catchup'] is None
    # The next mail window starts at the shared cursor, not another seven-day scan.
    obj, _ = engine(tmp_path/'engine', state=mobile_state)
    obj.config.update(mobile_cfg)
    obj.state = mobile_state
    assert obj.ranges(['daily_scan'], NOW)['daily_scan']['from'] == NOW.isoformat()


def test_independent_devices_merge_and_unchanged_documents_are_cached(tmp_path):
    files = {}
    cfg, a, first = device(tmp_path/'a', files)
    _, b, second = device(tmp_path/'b', files)
    a['google_tasks']['items']['a']={'task_id':'ta','owner':'user'}
    b['google_tasks']['items']['b']={'task_id':'tb','owner':'user'}
    first.exchange(a);second.exchange(b);first.exchange(a);second.exchange(b)
    assert set(a['google_tasks']['items']) == set(b['google_tasks']['items']) == {'a','b'}
    uploads, downloads = first.api.uploads, first.api.downloads
    first.exchange(a)
    assert first.api.uploads == uploads and first.api.downloads == downloads


def test_offline_deletion_and_dismissal_do_not_resurrect(tmp_path):
    files = {}
    _, a, first = device(tmp_path/'a', files)
    a['pending_date_questions']=[{'key':'q','thread_version':'v2:test','action':{'title':'Question'}}]
    first.exchange(a)
    _, b, second = device(tmp_path/'b', files)
    second.exchange(b)
    b['pending_date_questions']=[]
    b['date_resolutions']={'q':{'decision':'dismissed','thread_version':'v2:test','at':NOW.isoformat()}}
    second.exchange(b);first.exchange(a)
    assert not a['pending_date_questions']
    # A stale file still exists, but its pending row cannot beat the deletion revision.
    first.exchange(a);second.exchange(b)
    assert not b['pending_date_questions'] and b['date_resolutions']['q']['decision']=='dismissed'


def test_different_rules_do_not_reuse_mail_cursor_but_literature_is_shared(tmp_path):
    files = {}
    cfg, a, first = device(tmp_path/'a', files)
    a['daily_scan']['identification_records']={'m':record(cfg,message('m'))}
    a['daily_scan']['last_successful_mail_scan_at']=NOW.isoformat()
    a['literature']['articles']={'paper':paper()}
    first.exchange(a)
    _, b, second = device(tmp_path/'b', files, calendar_id='other-calendar')
    second.exchange(b)
    assert not b['daily_scan'].get('last_successful_mail_scan_at')
    assert not b['daily_scan']['identification_records']
    assert b['literature']['articles']['paper']['journal']=='bioRxiv'


def test_duplicate_email_and_zotero_papers_merge_by_doi(tmp_path):
    files={}
    _, a, first=device(tmp_path/'a',files)
    _, b, second=device(tmp_path/'b',files)
    a['literature']['articles']={'a':paper('a')}
    b['literature']['articles']={'b':paper('b',source_type='email')}
    a['literature']['digests']=[{'id':'da','at':NOW.isoformat(),'article_keys':['a']}]
    b['literature']['digests']=[{'id':'db','at':NOW.isoformat(),'article_keys':['b']}]
    first.exchange(a);second.exchange(b);first.exchange(a);second.exchange(b)
    assert len(a['literature']['articles'])==len(b['literature']['articles'])==1
    assert sum(d['count'] for d in b['literature']['digests'])==1


def test_missing_permission_or_wrong_account_stops_before_scan(tmp_path):
    cfg,state,sync=device(tmp_path/'a',{})
    sync.api.fail=True
    with pytest.raises(RuntimeError,match='重新授权 Google'):sync.exchange(state)
    assert read_json(cfg['state_file'])==state
    sync.api.profile=lambda:{'emailAddress':'other@example.org'}
    with pytest.raises(RuntimeError,match='账号不匹配'):sync.exchange(state)


def test_metadata_only_upload_is_recovered_and_corrupt_remote_is_rejected(tmp_path):
    files={}
    cfg,state,sync=device(tmp_path/'a',files)
    files['1']={'name':'mail-assistant-sync-v1-'+sync.meta['device']+'.json','version':1,'document':{}}
    sync.exchange(state)
    assert files['1']['document']['schema']==1
    files['1']['version']+=1
    files['1']['document']['account']='other@example.org'
    original=copy.deepcopy(state)
    with pytest.raises(RuntimeError,match='账号不匹配'):sync.exchange(state)
    assert state==original


def test_forced_pending_unchanged_thread_reuses_decision_without_model(tmp_path):
    msg=message('source')
    judge=FakeModel()
    obj,api=engine(tmp_path,api=FakeGoogle([msg]),model=judge)
    state=read_json(obj.state_path)
    state['daily_scan']['identification_records']={'source':record(obj.config,msg)}
    state['calendar_sync']['pending']=[{'key':'pending','action':{**action(), 'source':{'message_id':'source','thread_id':msg['threadId']}}}]
    write_json(obj.state_path,state)
    obj.process_daily=lambda *args:True
    result=obj.run(manual=True,now=NOW)
    assert result['status']=='complete' and not judge.calls


def test_synced_mail_scan_calls_no_model_for_pc_processed_mail(tmp_path):
    files={}
    cfg,state,pc=device(tmp_path/'pc',files)
    msg=message('done-on-pc')
    state['daily_scan']['identification_records']={msg['id']:record(cfg,msg)}
    state['daily_scan']['last_successful_mail_scan_at']=NOW.isoformat()
    pc.exchange(state)
    cfg,state,phone=device(tmp_path/'phone',files)
    phone.api.messages=[msg]
    phone.api.labels={msg['id']:msg['labelIds'][:]}
    judge=FakeModel()
    obj,_=engine(tmp_path/'engine',state=state,api=phone.api,model=judge)
    obj.config.update(cfg)
    result=obj.run(manual=True,now=NOW)
    assert result['status']=='complete'
    assert not judge.calls


def test_record_deletion_never_regresses_the_successful_cursor(tmp_path):
    files={}
    _,state,sync=device(tmp_path/'a',files)
    state['daily_scan']['last_successful_mail_scan_at']=NOW.isoformat()
    sync.exchange(state)
    del state['daily_scan']['last_successful_mail_scan_at']
    sync.exchange(state)
    assert state['daily_scan']['last_successful_mail_scan_at']==NOW.isoformat()


def compatible_workflows(tmp_path, monkeypatch):
    roots=[tmp_path/'pc-rules',tmp_path/'phone-rules']
    texts=['Old personal workflow plus schedules and paths','Portable workflow with the same recognition policy']
    for folder,text in zip(roots,texts):
        (folder/'references').mkdir(parents=True)
        (folder/'references/workflow.md').write_text(text,encoding='utf-8')
    monkeypatch.setattr(cloud_sync,'BUILTIN_WORKFLOWS',frozenset(hashlib.sha256(t.encode()).hexdigest() for t in texts))
    filters=[['@linkedin.com','@researchgate.net'],['postmaster','@researchgate.net','@linkedin.com']]
    return [{'skill_dir':str(folder),'preferences':{**preferences(CONFIG),'scan_filtered_senders':f}} for folder,f in zip(roots,filters)]


def test_legacy_workflows_and_stricter_phone_filters_reuse_pc_progress_and_clear_old_catchup(tmp_path,monkeypatch):
    pc_settings,phone_settings=compatible_workflows(tmp_path,monkeypatch)
    files={}
    cfg,state,pc=device(tmp_path/'pc',files,**pc_settings)
    old=legacy_mail_context(cfg)
    msg=message('processed')
    state['daily_scan'].update(identification_records={msg['id']:{**record(cfg,msg),'context':old}},
        last_successful_mail_scan_at=NOW.isoformat(),last_full_successful_scan_at=NOW.isoformat(),scan_context=old)
    state['star_check'].update(successful_scan_through=NOW.isoformat(),scan_context=old)
    # Reproduce an actual 0.2.6 cloud document, which has no alias or coverage metadata.
    legacy={}
    for path,key,value in [('daily_scan.identification_records',msg['id'],state['daily_scan']['identification_records'][msg['id']]),
                           ('daily_scan.last_successful_mail_scan_at','cursor',NOW.isoformat()),
                           ('daily_scan.last_full_successful_scan_at','cursor',NOW.isoformat())]:
        legacy[json.dumps([old,path,key],separators=(',',':'))]={'revision':1,'device':pc.meta['device'],'value':value}
    pc.meta['entries']=copy.deepcopy(legacy)
    files['1']={'name':cloud_sync.PREFIX+pc.meta['device']+'.json','version':1,'document':{
        'schema':1,'account':cfg['account_email'],'device':pc.meta['device'],'entries':legacy}}
    pc.exchange(state)
    phone_cfg,phone_state,phone=device(tmp_path/'phone',files,**phone_settings)
    phone_state['pending_catchup']={'status':'awaiting_confirmation','branches':['star_check','daily_scan'],
        'ranges':{b:{'from':(NOW-timedelta(days=7)).isoformat(),'to':NOW.isoformat()} for b in ('star_check','daily_scan')}}
    phone.exchange(phone_state)
    assert mail_context(cfg)==mail_context(phone_cfg)
    assert phone_state['daily_scan']['identification_records']['processed']['context']==mail_context(phone_cfg)
    assert phone_state['daily_scan']['last_successful_mail_scan_at']==NOW.isoformat()
    assert phone_state['pending_catchup'] is None
    assert phone_state['catchup_decisions'][-1]['status']=='completed_by_sync'


def test_expanding_sender_coverage_keeps_records_but_does_not_skip_previously_filtered_mail(tmp_path,monkeypatch):
    less_strict,more_strict=compatible_workflows(tmp_path,monkeypatch)
    files={}
    cfg,state,pc=device(tmp_path/'pc',files,**more_strict)
    state['daily_scan'].update(identification_records={'old':record(cfg,message('old'))},
        last_successful_mail_scan_at=NOW.isoformat(),last_full_successful_scan_at=NOW.isoformat())
    pc.exchange(state)
    cfg2,state2,phone=device(tmp_path/'phone',files,**less_strict)
    state2['pending_catchup']={'branches':['daily_scan'],'ranges':{'daily_scan':{'from':(NOW-timedelta(days=7)).isoformat(),'to':NOW.isoformat()}}}
    phone.exchange(state2)
    assert 'old' in state2['daily_scan']['identification_records']
    assert not state2['daily_scan'].get('last_successful_mail_scan_at')
    assert state2['pending_catchup']['ranges']['daily_scan']['from']==(NOW-timedelta(days=7)).isoformat()


def test_partial_synced_cursor_trims_old_catchup_and_keeps_unfinished_writes(tmp_path):
    files={}
    cfg,state,pc=device(tmp_path/'pc',files)
    through=NOW-timedelta(days=1)
    state['daily_scan'].update(last_successful_mail_scan_at=through.isoformat(),last_full_successful_scan_at=through.isoformat())
    pc.exchange(state)
    _,phone_state,phone=device(tmp_path/'phone',files)
    phone_state['pending_catchup']={'branches':['daily_scan'],'ranges':{'daily_scan':{'from':(NOW-timedelta(days=7)).isoformat(),'to':NOW.isoformat()}}}
    phone.exchange(phone_state)
    assert phone_state['pending_catchup']['ranges']['daily_scan']['from']==through.isoformat()
    phone_state['calendar_sync']['pending']=[{'key':'unwritten','action':{'title':'Needs retry'}}]
    phone_state['daily_scan']['last_successful_mail_scan_at']=NOW.isoformat()
    phone_state['daily_scan']['last_full_successful_scan_at']=NOW.isoformat()
    phone.exchange(phone_state)
    assert phone_state['calendar_sync']['pending']
    assert phone_state['pending_catchup']['ranges']['daily_scan']['from']==NOW.isoformat()


def test_approving_synced_completed_catchup_does_not_read_mail_or_call_model(tmp_path):
    files={}
    cfg,state,pc=device(tmp_path/'pc',files)
    state['daily_scan'].update(last_successful_mail_scan_at=NOW.isoformat(),last_full_successful_scan_at=NOW.isoformat())
    pc.exchange(state)
    phone_cfg,phone_state,phone=device(tmp_path/'phone',files)
    phone_state['pending_catchup']={'status':'awaiting_confirmation','branches':['daily_scan'],
        'ranges':{'daily_scan':{'from':(NOW-timedelta(days=7)).isoformat(),'to':NOW.isoformat()}}}
    judge=FakeModel()
    obj,_=engine(tmp_path/'engine',state=phone_state,api=phone.api,model=judge)
    obj.config.update(phone_cfg)
    write_json(phone_cfg['state_file'],phone_state)
    phone.api.received=lambda *args:pytest.fail('Completed catchup must not list/read old Gmail messages')
    result=obj.run(approve=True,now=NOW)
    assert result['status']=='complete' and not judge.calls
    assert read_json(phone_cfg['state_file'])['pending_catchup'] is None


def test_filter_order_does_not_invalidate_recognition_and_custom_rules_remain_distinct(tmp_path,monkeypatch):
    first,second=compatible_workflows(tmp_path,monkeypatch)
    a={**CONFIG,**first};b={**CONFIG,**second}
    assert mail_context(a)==mail_context(b)
    (Path(second['skill_dir'])/'references/workflow.md').write_text('A different custom recognition instruction',encoding='utf-8')
    assert mail_context(a)!=mail_context(b)
