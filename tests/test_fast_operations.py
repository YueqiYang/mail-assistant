import copy
import threading
import time
from pathlib import Path
import sys
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mail_filter import skip_reason, sender_skip_reason
from preferences import preferences, validate
from test_behavior import CONFIG, NOW, initial, message, FakeGoogle, FakeModel, engine, action
from test_agenda_edit import EditableGoogle, configured, calendar, move
from agenda_edit import save_item, read_item
from agenda import read_agenda
from test_agenda import ReadOnlyGoogle, CONFIG as VIEW_CONFIG
from operation_control import OperationControl, operation_scope, checkpoint, OperationCancelled
from fast_reads import parallel_map
from storage import read_json, write_json
from maintenance import resolve_date
from test_workspace import date_question, model as cached_model


def sender(address, subject='Please confirm', unsubscribe=False):
    msg=message()
    msg['payload']['headers'][0]['value']=address
    msg['payload']['headers'][1]['value']=subject
    if unsubscribe:msg['payload']['headers'].append({'name':'List-Unsubscribe','value':'<mailto:unsubscribe@example.com>'})
    return msg


@pytest.mark.parametrize('address', ['messages-noreply@linkedin.com','digest@email.researchgate.net','Postmaster@university.edu'])
def test_default_sender_filter_matches_exact_address_parts(address):
    assert sender_skip_reason(sender(address),CONFIG)


@pytest.mark.parametrize('address', ['linkedin.com@lab.org','person@linkedin.com.evil.org','researchgate.net@lab.org','not-postmaster@lab.org'])
def test_filter_does_not_match_lookalike_or_display_text(address):
    assert not sender_skip_reason(sender(address),CONFIG)


def test_custom_filter_and_empty_rule_list_are_respected():
    cfg={**CONFIG,'preferences':{'scan_filtered_senders':['ignore@lab.org','@newsletter.org']}}
    assert sender_skip_reason(sender('Ignore@lab.org'),cfg)
    assert sender_skip_reason(sender('a@sub.newsletter.org'),cfg)
    assert not sender_skip_reason(sender('a@lab.org'),cfg)
    cfg['preferences']['scan_filtered_senders']=[]
    assert not sender_skip_reason(sender('postmaster@lab.org'),cfg)


def test_journal_notifications_are_separated_from_real_editor_requests():
    assert skip_reason(sender('alerts@nature.com','Nature table of contents'),CONFIG)
    assert not skip_reason(sender('editor@nature.com','Please confirm revisions for your paper'),CONFIG)
    assert skip_reason(sender('sales@shop.org','Discount offer',True),CONFIG)
    assert not skip_reason(sender('person@lab.org','Action required'),CONFIG)


def test_filters_validated_and_saved_with_other_preferences():
    payload=preferences(CONFIG)
    payload['scan_filtered_senders']=['Ignore@lab.org','@linkedin.com','postmaster']
    assert validate(payload)['scan_filtered_senders'][0]=='ignore@lab.org'
    payload['scan_filtered_senders']=['not a valid email']
    with pytest.raises(ValueError):validate(payload)


def test_dismissal_closes_specific_item_without_google_even_if_catchup_pending(tmp_path):
    cfg={**CONFIG,'state_file':str(tmp_path/'state.json')};write_json(cfg['state_file'],initial())
    key=date_question(cfg,[message()]);state=read_json(cfg['state_file']);state['pending_catchup']={'status':'awaiting_confirmation'};write_json(cfg['state_file'],state)
    api=FakeGoogle();api.profile=lambda:pytest.fail('No Google call');api.thread=api.profile
    assert resolve_date(cfg,api,FakeModel(),tmp_path,key,dismiss=True)['status']=='complete'
    state=read_json(cfg['state_file']);assert not state['pending_date_questions'] and state['pending_catchup']


def test_incremental_range_uses_last_mail_success_and_keeps_unfinished_ranges(tmp_path):
    state=initial();state['daily_scan']['last_successful_mail_scan_at']=NOW.isoformat()
    obj,_=engine(tmp_path,state);obj.state=state
    assert obj.ranges(['daily_scan'],NOW)['daily_scan']['from']==NOW.isoformat()


def test_repeat_scan_reuses_unchanged_message_without_thread_or_model_call(tmp_path):
    model=FakeModel();api=FakeGoogle([message()]);obj,_=engine(tmp_path,api=api,model=model)
    assert obj.run(now=NOW)['status']=='complete'
    api.thread=lambda _:pytest.fail('Unchanged message must not fetch its thread')
    assert obj.run(now=NOW,manual=True)['status']=='complete'
    assert len(model.calls)==1


def test_new_received_reply_rechecks_latest_thread_and_distinct_actions(tmp_path):
    model=FakeModel();api=FakeGoogle([message()]);obj,_=engine(tmp_path,api=api,model=model)
    assert obj.run(now=NOW)['status']=='complete'
    api.messages.append(message('new-reply'))
    api.labels['new-reply']=['INBOX']
    assert obj.run(now=NOW,manual=True)['status']=='complete'
    assert len(model.calls)==2
    assert any(m['id']=='new-reply' for m in model.calls[-1][0]['latest_thread'])


def test_filtered_mail_never_reads_threads_or_runs_personal_action_model(tmp_path):
    api=FakeGoogle([sender('postmaster@lab.org')]);model=FakeModel()
    api.thread=lambda _:pytest.fail('Filtered sender must not fetch thread')
    obj,_=engine(tmp_path,api=api,model=model)
    assert obj.run(now=NOW)['status']=='complete'
    assert not model.calls and not api.stars


def test_task_creation_reuses_current_scan_decision_instead_of_second_model_call(tmp_path):
    model=FakeModel([action('')]);model.classify=lambda *args:pytest.fail('Duplicate model judgment')
    obj,api=engine(tmp_path,api=FakeGoogle([message()]),model=model)
    assert obj.run(now=NOW)['status']=='complete'
    assert len(model.calls)==1 and len(api.task_writes)==1


def test_parallel_fetch_is_bounded_and_propagates_cancellation():
    barrier=threading.Barrier(4)
    assert parallel_map(lambda n:barrier.wait(timeout=2) or n,range(4),workers=4)
    control=OperationControl();control.event.set()
    with operation_scope(control):
        with pytest.raises(OperationCancelled):parallel_map(lambda n:checkpoint(),range(4))


def test_calendar_preflight_cache_still_uses_if_match_and_fresh_readback(tmp_path):
    api=EditableGoogle();item=calendar(api);cached=copy.deepcopy(item)
    api.cached_item=lambda service,path,**kw:copy.deepcopy(cached)
    cfg=configured(tmp_path)
    assert len(read_item(cfg,api,move())['notes'])>1200 and not api.calls
    assert save_item(cfg,api,move())['status']=='complete'
    assert [call[2] for call in api.calls]==['PATCH','GET']
    assert api.calls[0][-1]=='v1'


def test_external_edit_rejected_by_conditional_write_despite_recent_cache(tmp_path):
    api=EditableGoogle();old=copy.deepcopy(calendar(api));api.cached_item=lambda *args,**kw:old
    api.records[('calendar','/calendars/primary/events/owned')]['etag']='external'
    original=api.call
    from google_api import ApiError
    def call(*args,**kw):
        if len(args)>2 and args[2]=='PATCH':raise ApiError(412,'Externally changed')
        return original(*args,**kw)
    api.call=call
    with pytest.raises(ApiError):save_item(configured(tmp_path),api,move())
    state=read_json(tmp_path/'state.json');assert state['manual_agenda_requests']['a'*32]['status']=='attempted'


def test_long_complete_description_is_available_in_list_for_immediate_edit():
    api=ReadOnlyGoogle(events=[{'id':'event','etag':'e','organizer':{'self':True},'summary':'Full notes',
        'description':'x'*2400,'start':{'date':'2026-10-07'},'end':{'date':'2026-10-08'}}])
    item=read_agenda(VIEW_CONFIG,'week',api,NOW)['dated'][0]
    assert item['detail_complete'] and len(item['notes'])==2400


def test_child_model_uses_system_proxy_without_changing_parent_or_explicit_env(monkeypatch):
    import scan_control
    monkeypatch.setattr(scan_control.os, 'name', 'nt')
    for name in ('HTTP_PROXY','http_proxy','HTTPS_PROXY','https_proxy','ALL_PROXY','all_proxy','NO_PROXY','no_proxy'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(scan_control.urllib.request, 'getproxies', lambda: {'https':'http://127.0.0.1:1234','ftp':'http://ignored'})
    environment=scan_control.model_environment()
    assert environment['HTTPS_PROXY']=='http://127.0.0.1:1234'
    assert 'HTTPS_PROXY' not in scan_control.os.environ and 'FTP_PROXY' not in environment
    monkeypatch.setenv('https_proxy','http://explicit-proxy')
    environment=scan_control.model_environment()
    assert environment.get('HTTPS_PROXY',environment.get('https_proxy'))=='http://explicit-proxy'
    monkeypatch.delenv('https_proxy')
    monkeypatch.setenv('ALL_PROXY','http://explicit-all')
    assert 'HTTPS_PROXY' not in scan_control.model_environment()


def test_model_process_environment_honors_proxy_bypass(monkeypatch):
    import scan_control
    monkeypatch.setattr(scan_control.os,'name','nt')
    for name in ('NO_PROXY','no_proxy','ALL_PROXY','all_proxy'):
        monkeypatch.delenv(name,raising=False)
    monkeypatch.setattr(scan_control.urllib.request,'getproxies',lambda:{'no':'localhost,127.0.0.1'})
    assert scan_control.model_environment()['NO_PROXY']=='localhost,127.0.0.1'


def test_google_mutation_transport_never_replays_or_redirects(monkeypatch):
    import google_api
    calls=[]
    class Pool:
        def request(self,*args,**kwargs):
            calls.append((args,kwargs));return type('Response',(),{'status':200,'data':b'{"id":"verified"}'})()
    monkeypatch.setattr(google_api.urllib.request,'getproxies',lambda:{})
    monkeypatch.setattr(google_api.urllib.request,'proxy_bypass',lambda host:False)
    monkeypatch.setattr(google_api,'_transports',{'direct':Pool()})
    assert google_api.request_json('https://example.org/test','POST',{'title':'Example'})['id']=='verified'
    assert len(calls)==1 and calls[0][1]['retries'] is False and calls[0][1]['redirect'] is False


def test_shared_google_connection_does_not_share_scan_cancellation():
    from google_api import Google
    class Store:
        def load(self):return {'access_token':'synthetic','expires_at':time.time()+3600}
    parent=Google(Store());child=parent.fork()
    child.check_cancel=lambda:(_ for _ in ()).throw(OperationCancelled())
    assert not callable(getattr(parent,'check_cancel',None))
    assert child._token_lock is parent._token_lock and child.token is parent.token
    assert child._cache_lock is parent._cache_lock


def test_incomplete_saved_identification_is_reclassified_instead_of_crashing(tmp_path):
    api=FakeGoogle([message()]);model=FakeModel();obj,_=engine(tmp_path,api=api,model=model)
    obj.run(now=NOW)
    state=read_json(obj.config['state_file']);state['daily_scan']['identification_records']['received1'].pop('decision')
    write_json(obj.config['state_file'],state)
    assert obj.run(now=NOW,manual=True)['status']=='complete'
    assert len(model.calls)==2
