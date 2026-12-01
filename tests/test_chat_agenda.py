import copy
import sys
from pathlib import Path

import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from chat_agenda import ChatAgenda
from work_chat import WorkChat
from test_agenda_edit import EditableGoogle, configured, calendar


class Api(EditableGoogle):
    def events(self, start, end):
        return [copy.deepcopy(v) for (kind, _), v in self.records.items() if kind == 'calendar']
    def tasks(self, ident, active_only=False):
        return [copy.deepcopy(v) for (kind, _), v in self.records.items() if kind == 'tasks']


class Model:
    def __init__(self, responses): self.responses, self.inputs = list(responses), []
    def ask(self, instruction, data, schema, purpose):
        self.inputs.append(copy.deepcopy(data))
        return self.responses.pop(0)


def action(kind='calendar', operation='create', **fields):
    return dict(kind=kind, operation=operation, id='', list_id='', fields=fields)


def setup(tmp_path, responses):
    value, api = configured(tmp_path), Api()
    chat = WorkChat(Model(responses), tmp_path/'chat.bin', value['account_email'])
    return value, api, chat


def test_four_week_schedule_preview_then_exact_eight_events_and_no_duplicate(tmp_path):
    actions = [action(title=title, start=day+'T'+start+':00+08:00', end=day+'T'+end+':00+08:00',
                      location=place, all_day=False)
               for title, days, start, end, place in [('大组会',['2026-10-17','2026-10-24','2026-10-31','2026-11-07'],'14:00','18:00','吕志和楼B106'),
                   ('小组会',['2026-10-14','2026-10-21','2026-10-28','2026-11-04'],'09:00','12:00','吕志和楼415')]
               for day in days]
    value, api, chat = setup(tmp_path,[{'answer':'请确认操作卡片。','actions':actions,'lookups':[]}])
    chat.answer('从明天开始的四周，每周六大组会，每周三小组会。', controller=ChatAgenda(value, api))
    assert not api.calls  # Preview does not write or connect to Google.
    plan = chat.plan(); assert len(plan['items']) == 8
    restored = WorkChat(Model([]), tmp_path/'chat.bin', value['account_email'])
    result = restored.execute_plan(plan['id'], ChatAgenda(value, api))
    assert result['count'] == 8
    assert len([c for c in api.calls if c[2]=='POST']) == 8
    assert all(c[4]=={'sendUpdates':'none'} and not c[3].get('attendees') for c in api.calls if c[2]=='POST')
    restored.execute_plan(plan['id'], ChatAgenda(value, api))
    assert len([c for c in api.calls if c[2]=='POST']) == 8
    assert restored.plan()['status']=='complete'


def test_lookup_update_preserves_unmentioned_details_and_delete(tmp_path):
    update = action(operation='update', start='2026-10-07T14:00:00+08:00',end='2026-10-07T15:00:00+08:00')
    update['id']='owned'
    value, api, chat = setup(tmp_path,[{'answer':'正在查询。','actions':[], 'lookups':[{'kind':'calendar','start':'2026-10-07T00:00:00+08:00','end':'2026-10-08T00:00:00+08:00'}]},
                                     {'answer':'请确认改期。','lookups':[],'actions':[update]}])
    original = copy.deepcopy(calendar(api))
    chat.answer('把Meeting改到下午两点。',controller=ChatAgenda(value,api))
    assert chat.model.inputs[-1]['live_items']['items'][0]['id']=='owned'
    chat.execute_plan(chat.plan()['id'],ChatAgenda(value,api))
    record=api.records[('calendar','/calendars/primary/events/owned')]
    assert record['description']==original['description'] and record['reminders']==original['reminders']
    controller=ChatAgenda(value,api);controller.lookup([{'kind':'calendar','start':'2026-10-07T00:00:00+08:00','end':'2026-10-08T00:00:00+08:00'}])
    deletion=action(operation='delete');deletion['id']='owned'
    plan=controller.prepare([deletion]);controller.execute_one(plan['items'][0]['data'])
    assert ('calendar','/calendars/primary/events/owned') not in api.records


def test_tasks_undated_create_complete_and_dismiss_does_not_connect(tmp_path):
    value,api,chat=setup(tmp_path,[{'answer':'请确认。','lookups':[], 'actions':[action(kind='task',title='整理实验方案',due='')]}])
    chat.answer('添加任务整理实验方案，没有截止日期。',controller=ChatAgenda(value,api))
    chat.execute_plan(chat.plan()['id'],ChatAgenda(value,api))
    task=api.records[('tasks','/lists/default/tasks/created-task')];assert task['due'] is None
    controller=ChatAgenda(value,api);controller.lookup([{'kind':'task','start':'','end':''}])
    done=action(kind='task',operation='complete');done.update(id='created-task',list_id='default')
    controller.execute_one(controller.prepare([done])['items'][0]['data'])
    assert task['status']=='completed'
    chat.model.responses=[{'answer':'请确认。','lookups':[], 'actions':[action(kind='task',title='另一个任务')]}]
    chat.answer('新增另一个任务。',controller=ChatAgenda(value,api));calls=len(api.calls)
    chat.execute_plan(chat.plan()['id'],ChatAgenda(value,lambda: (_ for _ in ()).throw(Exception('must not connect'))),dismiss=True)
    assert len(api.calls)==calls and chat.plan()['status']=='dismissed'


def test_unknown_id_stale_version_and_account_cannot_write(tmp_path):
    value,api,_=setup(tmp_path,[]);calendar(api)
    controller=ChatAgenda(value,api);update=action(operation='delete');update['id']='owned'
    with pytest.raises(RuntimeError):controller.prepare([update])
    controller.lookup([{'kind':'calendar','start':'2026-10-07T00:00:00+08:00','end':'2026-10-08T00:00:00+08:00'}])
    plan=controller.prepare([update]);api.records[('calendar','/calendars/primary/events/owned')]['etag']='external-change'
    with pytest.raises(RuntimeError):controller.execute_one(plan['items'][0]['data'])
    assert not any(c[2]!='GET' for c in api.calls)


def test_partial_batch_retains_verified_items_and_retry_does_not_recreate(tmp_path):
    value,api,chat=setup(tmp_path,[{'answer':'请确认。','lookups':[], 'actions':[action(kind='task',title='第一项'),action(title='第二项',all_day=True,start='2026-10-20',end='2026-10-21')]}])
    chat.answer('添加两个事项。',controller=ChatAgenda(value,api))
    controller=ChatAgenda(value,api);actual=controller.execute_one
    def fail_second(data):
        if data['title']=='第二项':raise RuntimeError('simulated connection failure')
        return actual(data)
    controller.execute_one=fail_second
    with pytest.raises(RuntimeError):chat.execute_plan(chat.plan()['id'],controller)
    assert chat.plan()['items'][0]['status']=='verified' and chat.plan()['status']=='partial'
    chat.execute_plan(chat.plan()['id'],ChatAgenda(value,api))
    assert len([c for c in api.calls if c[2]=='POST'])==2


def test_read_only_conversation_has_no_google_calls(tmp_path):
    value,api,chat=setup(tmp_path,[{'answer':'建议先处理实验方案。','actions':[],'lookups':[]}])
    chat.answer('讨论优先级，不要执行。',controller=ChatAgenda(value,lambda: (_ for _ in ()).throw(Exception('must not connect'))))
    assert not chat.plan() and not api.calls
