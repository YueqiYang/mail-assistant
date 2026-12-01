import copy,json,sys
from pathlib import Path
from types import SimpleNamespace
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from maintenance import complete_calendar_item
from agenda import calendar_completable,read_agenda
from agenda_edit import detail
from storage import read_json,write_json
from test_agenda_edit import EditableGoogle,calendar,configured
from test_behavior import engine,NOW,action
from window_icons import WindowIcons

def setup(tmp_path):
 api=EditableGoogle();item=calendar(api);item.pop('recurringEventId');item['extendedProperties']={'private':{'gmailAssistantKey':'mail-key','keep':'value'},'shared':{'preserve':'yes'}}
 value=configured(tmp_path);state=read_json(value['state_file']);state['calendar_sync']['items']['mail-key'].update(owner='program',write_status='verified');state['calendar_sync']['pending']=[{'key':'mail-key'}];write_json(value['state_file'],state)
 return api,item,value

def test_completion_turns_off_reminders_preserves_event_and_blocks_future_recreation(tmp_path):
 api,item,value=setup(tmp_path);before=copy.deepcopy(item);selected={'id':'owned','title':item['summary'],'etag':'v1'}
 assert complete_calendar_item(value,api,selected)['status']=='complete'
 actual=api.records[('calendar','/calendars/primary/events/owned')]
 assert actual['reminders']=={'useDefault':False,'overrides':[]}
 for field in ('summary','description','start','end','location'):assert actual[field]==before[field]
 assert actual['extendedProperties']['private']['keep']=='value' and actual['extendedProperties']['shared']=={'preserve':'yes'}
 state=read_json(value['state_file']);record=state['calendar_sync']['items']['mail-key']
 assert record['action_status']=='completed' and record['manual_completed_at'] and record['protected_by_user']=='completed'
 assert not state['calendar_sync']['pending']
 count=len([c for c in api.calls if c[2]=='PATCH'])
 complete_calendar_item(value,api,selected)
 assert len([c for c in api.calls if c[2]=='PATCH'])==count
 obj,_=engine(tmp_path/'engine');obj.state=state
 obj.sync_calendar(SimpleNamespace(event=lambda *a:pytest.fail('Completed event must not be recreated')),action('2026-10-20'),'mail-key',NOW)
 assert detail(value,{'kind':'calendar'},actual)['completable']

@pytest.mark.parametrize('change',['wrong-account','wrong-owner','stale','other-key','guests','recurring'])
def test_completion_rejects_unsafe_or_stale_selection(tmp_path,change):
 api,item,value=setup(tmp_path)
 if change=='wrong-account':api.profile=lambda:{'emailAddress':'other@example.com'}
 if change=='wrong-owner':item['organizer']={'email':'other@example.com'}
 if change=='stale':item['etag']='new'
 if change=='other-key':item['extendedProperties']['private']['gmailAssistantKey']='other'
 if change=='guests':item['attendees']=[{'email':'guest@example.com'}]
 if change=='recurring':item['recurrence']=['RRULE:FREQ=WEEKLY']
 with pytest.raises(RuntimeError):complete_calendar_item(value,api,{'id':'owned','title':item['summary'],'etag':'v1'})
 assert all(c[2]=='GET' for c in api.calls)
 assert not read_json(value['state_file'])['calendar_sync']['items']['mail-key'].get('manual_completed_at')

def test_failed_alarm_readback_never_marks_locally_complete(tmp_path):
 api,item,value=setup(tmp_path);base=api.call
 def call(service,path,method='GET',body=None,**kw):
  result=base(service,path,method,body,**kw)
  if method=='GET' and result.get('etag')=='v2':result['reminders']={'useDefault':True}
  return result
 api.call=call
 with pytest.raises(RuntimeError,match='尚未验证'):complete_calendar_item(value,api,{'id':'owned','title':item['summary'],'etag':'v1'})
 assert not read_json(value['state_file'])['calendar_sync']['items']['mail-key'].get('manual_completed_at')

def test_both_native_icon_sizes_use_colored_asset_and_do_not_touch_unrelated_windows():
 icons=WindowIcons.__new__(WindowIcons);icons.windows={};icons.callback_type=lambda f:f;icons.owns_window=lambda hwnd:hwnd==2
 current={};calls=[]
 def message(hwnd,msg,kind,handle=0):
  if msg==0x7f:return current.get((hwnd,kind),10)
  calls.append((hwnd,kind,handle));old=current.get((hwnd,kind),10);current[(hwnd,kind)]=handle;return old
 icons.message=message;assets=[]
 def icon(name,size):assets.append((name,size));return size+100
 icons.icon=icon
 def enum(cb,_):
  for hwnd in (1,2):cb(hwnd,0)
 icons.user=SimpleNamespace(EnumWindows=enum,GetDpiForWindow=lambda _:144,IsWindow=lambda _:True)
 icons.refresh();icons.refresh()
 assert {name for name,size in assets}=={'mail-assistant-296.ico'}
 assert {size for name,size in assets}=={24,48}
 assert calls==[(2,1,148),(2,0,124)]
