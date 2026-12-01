import copy
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import agenda
import desktop
from operation_control import current, OperationCancelled
from storage import write_json
from test_agenda import ReadOnlyGoogle, CONFIG, NOW
from test_operation_cancel import wait_job


def test_undated_reads_only_tasks_and_excludes_dated_completed():
    api=ReadOnlyGoogle(tasks={'default':[{'id':'u','title':'Undated'}, {'id':'d','title':'Dated','due':'2026-10-07'}, {'id':'c','status':'completed'}]})
    result=agenda.read_agenda(CONFIG,'undated',api,NOW)
    assert [item['id'] for item in result['undated']]==['u'] and not result['dated']
    assert not any(isinstance(call,tuple) and call[0]=='calendar' for call in api.calls)


def test_month_snapshot_projects_date_boundaries_and_undated_without_mutation():
    api=ReadOnlyGoogle(events=[{'id':'cross','summary':'Cross midnight','start':{'dateTime':'2026-10-06T23:00:00+08:00'},'end':{'dateTime':'2026-10-07T01:00:00+08:00'}}],tasks={'default':[{'id':'u','title':'Undated'},{'id':'last','title':'Week end','due':'2026-10-11'}]})
    snapshot=agenda.read_agenda(CONFIG,'month',api,NOW,calendar_grid=True)
    before=copy.deepcopy(snapshot)
    today=agenda.project_agenda(snapshot,'today',NOW)
    assert [item['id'] for item in today['dated']]==['cross']
    week=agenda.project_agenda(snapshot,'week',NOW)
    assert [item['id'] for item in week['dated']]==['cross','last']
    assert agenda.project_agenda(snapshot,'month',NOW,anchor='2026-12-01',calendar_grid=True) is None
    assert not agenda.project_agenda(snapshot,'undated',NOW)['dated']
    today['undated'].clear()
    assert snapshot==before


def test_desktop_range_switch_reuses_one_month_read(tmp_path,monkeypatch):
    app=desktop.Desktop.__new__(desktop.Desktop);app.load_profile=lambda:None
    state=tmp_path/'state.json';write_json(state,{})
    app.value={**CONFIG,'state_file':str(state)};app.agenda_cache={}
    api=ReadOnlyGoogle(tasks={'default':[{'id':'u','title':'Undated'}]});app.api=lambda:api
    monkeypatch.setattr(desktop,'utc_now',lambda:NOW);monkeypatch.setattr(agenda,'utc_now',lambda:NOW)
    results=[]
    for period in ['today','week','month','undated']:
        results.append(app.operation('agenda',{'period':period,'anchor':'2026-10-07','calendar_grid':period in ('week','month')},'job'))
    assert [r['period'] for r in results]==['today','week','month','undated']
    assert api.calls.count('profile')==1
    assert len([c for c in api.calls if isinstance(c,tuple) and c[0]=='calendar'])==1
    assert not results[-1]['dated'] and results[-1]['undated']


def test_latest_agenda_cancels_old_job_and_rejects_out_of_order_submit(tmp_path):
    app=desktop.Desktop.__new__(desktop.Desktop)
    app.jobs={};app.controls={};app.jobs_lock=threading.Lock();app.runtime=tmp_path;app.tray=None
    entered=threading.Event()
    def operation(action,data,ident):
        if data['view_request']==1:
            entered.set()
            assert current().event.wait(2)
            current().check()
        return {'period':data['period']}
    app.operation=operation
    old=app.submit('agenda',{'period':'week','view_client':'tab','view_request':1});assert entered.wait(1)
    new=app.submit('agenda',{'period':'month','view_client':'tab','view_request':2})
    assert wait_job(app,new)['result']['period']=='month'
    assert wait_job(app,old)['status']=='cancelled'
    with pytest.raises(OperationCancelled):app.submit('agenda',{'period':'today','view_client':'tab','view_request':1})
    assert not app.controls[new].event.is_set()
