import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agenda import read_agenda
from agenda_edit import read_item, save_item, times
from google_api import ApiError
from operation_control import OperationControl, OperationCancelled, operation_scope
from storage import read_json, write_json
from test_agenda import CONFIG, NOW, ReadOnlyGoogle


class EditableGoogle:
    def __init__(self):
        self.records, self.calls = {}, []
        self.bad_readback = False

    def profile(self): return {"emailAddress": CONFIG["account_email"]}
    def default_tasks(self): return "default"
    def call(self, service, path, method="GET", body=None, params=None, etag=None):
        self.calls.append((service,path,method,copy.deepcopy(body),params,etag))
        key=(service,path)
        if method=='GET':
            if key not in self.records: raise ApiError(404,'not found')
            item=copy.deepcopy(self.records[key])
            if self.bad_readback: item['summary']='Unexpected change'
            return item
        if method=='POST':
            item=copy.deepcopy(body)
            item.update(id=body.get('id','created-task'),etag='v1')
            if service=='calendar': item['organizer']={'self':True}
            self.records[(service,path+'/'+item['id'])]=item
            return copy.deepcopy(item)
        assert self.records[key]['etag']==etag
        if method=='PATCH':
            self.records[key].update(copy.deepcopy(body),etag='v2')
            return copy.deepcopy(self.records[key])
        if method=='DELETE':
            del self.records[key]
            return {}
        raise AssertionError(method)


def configured(tmp_path):
    path=tmp_path/'state.json'
    write_json(path,{'calendar_sync':{'items':{'mail-key':{'event_id':'owned'}}},
                     'google_tasks':{'items':{'task-key':{'task_id':'task','list_id':'default'}}}})
    return {**CONFIG,'state_file':str(path)}


def calendar(api):
    item={'id':'owned','etag':'v1','summary':'Meeting','description':'Original source '+('context '*300),
          'organizer':{'self':True},'start':{'dateTime':'2026-10-07T10:00:00+08:00'},
          'end':{'dateTime':'2026-10-07T11:00:00+08:00'},'location':'Lab','colorId':'9',
          'reminders':{'useDefault':False,'overrides':[{'method':'popup','minutes':60}]},'recurringEventId':'series'}
    api.records[('calendar','/calendars/primary/events/owned')]=item
    return item


def move(**updates):
    return {'kind':'calendar','operation':'move','id':'owned','etag':'v1','request_id':'a'*32,
            'start':'2026-10-08T09:00:00+08:00','end':'2026-10-08T10:00:00+08:00','all_day':False,**updates}


def create(kind='calendar',**updates):
    return {'kind':kind,'operation':'create','request_id':'b'*32,'title':'Write report','notes':'Context',
            'all_day':True,'start':'2026-10-08','end':'2026-10-10','location':'','color_id':'9','due':'',**updates}


def test_grid_reads_include_adjacent_month_days_and_date_navigation():
    api=ReadOnlyGoogle()
    value=read_agenda(CONFIG,'month',api,NOW,anchor='2027-02-18',calendar_grid=True)
    assert value['start']=='2027-02-01' and value['end']=='2027-02-28'
    assert value['grid_start']=='2027-02-01' and value['grid_end']=='2027-03-01'
    october=read_agenda(CONFIG,'month',ReadOnlyGoogle(),NOW,calendar_grid=True)
    assert october['grid_start']=='2026-09-28' and october['grid_end']=='2026-11-02'


def test_detail_reads_full_description_and_current_recurrence_version(tmp_path):
    api=EditableGoogle();original=calendar(api)
    value=read_item(configured(tmp_path),api,move())
    assert value['notes']==original['description'] and len(value['notes'])>1200
    assert value['editable'] and value['recurring'] and value['etag']=='v1'


def test_move_preserves_description_reminders_and_series_and_protects_auto_sync(tmp_path):
    api=EditableGoogle();original=copy.deepcopy(calendar(api));value=configured(tmp_path)
    result=save_item(value,api,move())
    actual=api.records[('calendar','/calendars/primary/events/owned')]
    for field in ('description','reminders','recurringEventId','summary','location'):
        assert actual[field]==original[field]
    assert result['item']['start']=='2026-10-08T09:00:00+08:00'
    patch=next(call for call in api.calls if call[2]=='PATCH')
    assert set(patch[3])=={'start','end'} and patch[4]=={'sendUpdates':'none'} and patch[5]=='v1'
    assert read_json(value['state_file'])['calendar_sync']['items']['mail-key']['protected_by_user']=='modified'


def test_stale_version_wrong_owner_and_wrong_account_never_write(tmp_path):
    api=EditableGoogle();item=calendar(api);value=configured(tmp_path)
    for changes in ({'etag':'old'},{}):
        if not changes: item['organizer']={'email':'someone@example.com'}
        with pytest.raises(RuntimeError): save_item(value,api,move(**changes))
    assert all(call[2]=='GET' for call in api.calls)
    api.profile=lambda:{'emailAddress':'wrong@example.com'}
    with pytest.raises(RuntimeError): save_item(value,api,create())
    assert all(call[2]=='GET' for call in api.calls)


def test_private_all_day_creation_reads_back_and_duplicate_request_is_not_recreated(tmp_path):
    api=EditableGoogle();value=configured(tmp_path)
    assert save_item(value,api,create())['status']=='complete'
    item=api.records[('calendar','/calendars/primary/events/'+'b'*32)]
    assert item['end']['date']=='2026-10-10' and item['visibility']=='private'
    assert not item.get('attendees') and not item.get('conferenceData')
    assert save_item(value,api,create())['already_applied']
    assert len([call for call in api.calls if call[2]=='POST'])==1


def test_delete_occurrence_uses_etag_and_protects_manual_deletion(tmp_path):
    api=EditableGoogle();calendar(api);value=configured(tmp_path)
    data=move(operation='delete')
    assert save_item(value,api,data)['status']=='complete'
    deletion=next(call for call in api.calls if call[2]=='DELETE')
    assert deletion[1].endswith('/owned') and deletion[4]=={'sendUpdates':'none'} and deletion[5]=='v1'
    assert read_json(value['state_file'])['calendar_sync']['items']['mail-key']['protected_by_user']=='deleted'
    assert save_item(value,api,data)['already_applied']


def test_task_create_undated_then_set_date_clear_date_and_delete(tmp_path):
    api=EditableGoogle();value=configured(tmp_path)
    result=save_item(value,api,create('task'))
    assert not result['item']['due']
    item=result['item']
    dated={**item,'operation':'move','request_id':'c'*32,'due':'2026-10-10'}
    result=save_item(value,api,dated)
    assert result['item']['due']=='2026-10-10'
    result=save_item(value,api,{**result['item'],'operation':'move','request_id':'d'*32,'due':''})
    assert not result['item']['due']
    assert save_item(value,api,{**result['item'],'operation':'delete','request_id':'e'*32})['status']=='complete'


def test_failed_readback_does_not_report_verified_and_retry_does_not_recreate(tmp_path):
    api=EditableGoogle();value=configured(tmp_path);api.bad_readback=True
    with pytest.raises(RuntimeError,match='验证'): save_item(value,api,create())
    assert read_json(Path(value['state_file']).with_suffix('.manual-agenda.json'))['manual_agenda_requests']['b'*32]['status']=='attempted'
    api.bad_readback=False
    assert save_item(value,api,create())['status']=='complete'
    assert len([call for call in api.calls if call[2]=='POST'])==1


def test_unknown_task_post_result_is_not_blindly_retried(tmp_path):
    api=EditableGoogle();value=configured(tmp_path)
    original=api.call
    def fail(service,path,method='GET',*args,**kwargs):
        if method=='POST': raise ApiError(0,'connection ended')
        return original(service,path,method,*args,**kwargs)
    api.call=fail
    with pytest.raises(ApiError):save_item(value,api,create('task'))
    api.call=original
    with pytest.raises(RuntimeError,match='未重复添加'):save_item(value,api,create('task'))
    assert not api.records


@pytest.mark.parametrize('data',[move(start=''),move(end='2026-10-08T08:00:00+08:00'),move(start='2026-10-08T10:00:00'),
                               create(end='2026-10-07'),create(title=''),create('task',due='2026-02-30')])
def test_invalid_edits_never_contact_google(tmp_path,data):
    api=EditableGoogle()
    with pytest.raises(RuntimeError):save_item(configured(tmp_path),api,data)
    assert not api.calls


def test_cancel_before_writing_makes_no_change(tmp_path):
    control=OperationControl();control.event.set();api=EditableGoogle();calendar(api)
    with operation_scope(control),pytest.raises(OperationCancelled):save_item(configured(tmp_path),api,move())
    assert all(call[2]=='GET' for call in api.calls)


@pytest.mark.parametrize('minutes,accepted', [(30,True),(60,False)])
def test_default_reminders_compare_effective_values_only(tmp_path,minutes,accepted,monkeypatch):
    import agenda_edit
    monkeypatch.setattr(agenda_edit.time,'sleep',lambda _:None)
    api=EditableGoogle();value=configured(tmp_path);original=api.call
    def normalized(service,path,method='GET',body=None,params=None,etag=None):
        if path=='/calendars/primary/events' and method=='GET':
            return {'defaultReminders':[{'method':'popup','minutes':30}]}
        result=original(service,path,method,body,params,etag)
        if service=='calendar' and method=='GET':
            result['reminders']={'useDefault':False,'overrides':[{'method':'popup','minutes':minutes}]}
        return result
    api.call=normalized
    if accepted:
        assert save_item(value,api,create())['status']=='complete'
        assert save_item(value,api,create())['already_applied']
    else:
        with pytest.raises(RuntimeError,match='未能完整验证'):save_item(value,api,create())
        record=read_json(Path(value['state_file']).with_suffix('.manual-agenda.json'))['manual_agenda_requests']['b'*32]
        assert record['status']=='attempted' and record['mismatch_fields']==['reminders']
    assert len([call for call in api.calls if call[2]=='POST'])==1


def test_readback_temporarily_stale_rechecks_without_second_write(tmp_path,monkeypatch):
    import agenda_edit
    sleeps=[];monkeypatch.setattr(agenda_edit.time,'sleep',sleeps.append)
    api=EditableGoogle();value=configured(tmp_path);original=api.call;reads=[0]
    def delayed(service,path,method='GET',*args,**kwargs):
        result=original(service,path,method,*args,**kwargs)
        if method=='GET':
            reads[0]+=1
            if reads[0]==1:result['summary']='stale response'
        return result
    api.call=delayed
    assert save_item(value,api,create())['status']=='complete'
    assert sleeps==[.2] and reads[0]==2
    assert len([call for call in api.calls if call[2]=='POST'])==1


def test_create_while_scan_holds_state_lock(tmp_path):
    from storage import run_lock
    from operation_control import compatible
    value = configured(tmp_path)
    api = EditableGoogle()
    before = read_json(value['state_file'])
    assert compatible('agenda_save', ['scan'])
    assert compatible('chat_execute', ['scan'])
    assert not compatible('agenda_save', ['chat_execute'])
    with run_lock(Path(value['state_file']).with_suffix('.program.lock')):
        result = save_item(value, api, create())
        assert result['status'] == 'complete'
        assert read_json(value['state_file']) == before
        assert save_item(value, api, create())['already_applied']
    assert sum(call[2] == 'POST' for call in api.calls) == 1
