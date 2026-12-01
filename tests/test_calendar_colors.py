import copy
import sys
from pathlib import Path
from types import SimpleNamespace
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from calendar_colors import read_palette, METADATA_SCOPES, item_color, legacy_palette
from agenda_edit import save_item
from agenda import read_agenda
from google_api import Google, ApiError
from test_agenda_edit import EditableGoogle, configured, create, calendar, move
from test_agenda import ReadOnlyGoogle, CONFIG, NOW

LABEL='11111111-2222-3333-4444-555555555555'

class PaletteGoogle:
    def __init__(self):self.token={'scope':' '.join(METADATA_SCOPES)};self.calls=[]
    def cached_item(self,*args,**kwargs):return None
    def call(self,service,path,**kwargs):
        self.calls.append(path)
        if path=='/calendars/primary':
            return {'labelProperties':{'eventLabels':[{'id':LABEL,'backgroundColor':'#616161','name':'Gray'}, {'id':LABEL,'backgroundColor':'bad; background:url(evil)','name':'bad'}]}}
        return {'backgroundColor':'#039be5'}


def test_palette_uses_google_label_ids_and_rejects_invalid_css():
    api=PaletteGoogle();palette=read_palette(api)
    assert palette['mode']=='labels' and palette['colors']==[{'id':LABEL,'color':'#616161','name':'Gray'}]
    assert item_color({'eventLabelId':LABEL,'colorId':'9'},palette)['color_hex']=='#616161'
    assert item_color({},palette)['color_hex']=='#039be5'


def test_old_grant_retains_compatible_colors_and_requests_metadata_reauth():
    api=PaletteGoogle();api.token={'scope':'https://www.googleapis.com/auth/calendar.events.owned'}
    palette=read_palette(api)
    assert palette['mode']=='legacy' and len(palette['colors'])==11
    assert '重新连接 Google' in palette['notice'] and not api.calls


def test_calendar_label_scope_does_not_enable_calendar_metadata_writes():
    assert all(scope.endswith('.readonly') for scope in METADATA_SCOPES)
    assert 'https://www.googleapis.com/auth/calendar.calendars' not in METADATA_SCOPES


@pytest.mark.parametrize('label',[LABEL,''])
def test_create_and_clear_use_new_label_parameter_and_verify(tmp_path,label):
    api=EditableGoogle();value=configured(tmp_path)
    result=save_item(value,api,create(event_label_id=label))
    assert result['item']['event_label_id']==label
    post=next(c for c in api.calls if c[2]=='POST')
    assert post[3]['eventLabelId']==label and 'colorId' not in post[3]
    assert post[4]=={'sendUpdates':'none','eventLabelVersion':1}
    assert save_item(value,api,create(event_label_id=label))['already_applied']
    assert sum(c[2]=='POST' for c in api.calls)==1


def test_update_label_keeps_unrelated_fields_and_move_keeps_label(tmp_path):
    api=EditableGoogle();value=configured(tmp_path);original=calendar(api)
    result=save_item(value,api,{**move(),'operation':'update','title':original['summary'],'notes':original['description'],'location':original['location'],'event_label_id':LABEL})
    item=api.records[('calendar','/calendars/primary/events/owned')]
    assert item['eventLabelId']==LABEL and item['reminders']==original['reminders']
    assert item['recurringEventId']==original['recurringEventId'] and item['description']==original['description']
    patch=next(c for c in api.calls if c[2]=='PATCH');assert patch[4]['eventLabelVersion']==1


def test_google_read_includes_label_version_but_legacy_writes_remain_compatible(monkeypatch):
    import google_api
    calls=[]
    api=Google(SimpleNamespace(load=lambda:{'expires_at':99999999999,'access_token':'test'}))
    monkeypatch.setattr(google_api,'request_json',lambda url,*args:calls.append((url,args)) or {})
    api.call('calendar','/calendars/primary/events/test')
    api.call('calendar','/calendars/primary/events/test','PATCH',{'colorId':'8'},params={'sendUpdates':'none'})
    assert 'eventLabelVersion=1' in calls[0][0]
    assert 'eventLabelVersion' not in calls[1][0]


def test_agenda_reads_google_changed_label_color():
    api=ReadOnlyGoogle(events=[{'id':'event','eventLabelId':LABEL,'colorId':'9','start':{'date':'2026-10-07'},'end':{'date':'2026-10-08'}}])
    api.calendar_palette=lambda:{'mode':'labels','colors':[{'id':LABEL,'color':'#616161','name':'Gray'}],'default_color':'#039be5','notice':''}
    result=read_agenda(CONFIG,'today',api,NOW)
    assert result['dated'][0]['event_label_id']==LABEL and result['dated'][0]['color_hex']=='#616161'


def test_unknown_label_is_preserved_on_edit_without_changing_legacy_color(tmp_path):
    api=EditableGoogle();value=configured(tmp_path);original=calendar(api);original['eventLabelId']=LABEL
    from agenda_edit import read_item
    detail=read_item(value,api,move());assert detail['event_label_id']==LABEL
