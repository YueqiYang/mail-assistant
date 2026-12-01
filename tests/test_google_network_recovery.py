import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import google_api as api
from operation_control import OperationControl, OperationCancelled, operation_scope


def test_cancelled_save_can_leave_shared_token_lock_without_waiting_for_refresh():
    google=api.Google(SimpleNamespace(load=lambda:{'access_token':'synthetic','expires_at':time.time()+3600}))
    control=OperationControl();entered=threading.Event();errors=[]
    google._token_lock.acquire()
    def wait():
        with operation_scope(control):
            entered.set()
            try:google.call('calendar','/test')
            except Exception as error:errors.append(error)
    thread=threading.Thread(target=wait)
    try:
        thread.start();assert entered.wait(1)
        control.event.set();thread.join(1)
        assert not thread.is_alive()
        assert len(errors)==1 and isinstance(errors[0],OperationCancelled)
    finally:
        google._token_lock.release();thread.join(2)


def test_save_retry_budget_expires_instead_of_holding_ui_for_minutes(monkeypatch):
    clock=[0.];calls=[]
    monkeypatch.setattr(api.time,'monotonic',lambda:clock[0])
    monkeypatch.setattr(api.time,'sleep',lambda seconds:clock.__setitem__(0,clock[0]+seconds))
    def fail(*args):
        calls.append(1);clock[0]+=min(8, api.network_remaining())
        raise api.ApiError(502,'temporary proxy error')
    monkeypatch.setattr(api,'request_json_once',fail)
    control=OperationControl();control.network_deadline=25
    with operation_scope(control),pytest.raises(api.ApiError) as error:
        api.request_json('https://example.org/read')
    assert error.value.reason=='network_timeout'
    assert clock[0]<=26 and len(calls)==3
    assert not control.writing


def test_manual_request_timeouts_override_an_existing_connection_pool(monkeypatch):
    calls=[]
    class Pool:
        def request(self,*args,**kwargs):
            calls.append(kwargs);return SimpleNamespace(status=200,data=b'{}')
    monkeypatch.setattr(api,'_transports',{'direct':Pool()})
    monkeypatch.setattr(api.urllib.request,'getproxies',lambda:{})
    monkeypatch.setattr(api.urllib.request,'proxy_bypass',lambda host:False)
    control=OperationControl();control.network_deadline=time.monotonic()+25
    with operation_scope(control):api.request_json('https://example.org/read')
    assert calls[0]['timeout'].connect_timeout<=5
    assert calls[0]['timeout'].read_timeout<=8
    assert calls[0]['retries'] is False


def test_fallback_reads_current_proxy_each_time_instead_of_cached_global_opener(monkeypatch):
    route=[{'https':'http://127.0.0.1:7994'}];used=[]
    monkeypatch.setattr(api,'urllib3',None)
    monkeypatch.setattr(api.urllib.request,'getproxies',lambda:route[0])
    class Response:
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def read(self):return b'{}'
    class Opener:
        def open(self,*args,**kwargs):return Response()
    def build(handler):
        used.append(dict(handler.proxies));return Opener()
    monkeypatch.setattr(api.urllib.request,'build_opener',build)
    api.request_json('https://example.org/test')
    route[0]={'https':'http://127.0.0.1:2712'}
    api.request_json('https://example.org/test')
    assert [item['https'] for item in used]==['http://127.0.0.1:7994','http://127.0.0.1:2712']


def test_expired_write_budget_reports_unverified_without_replaying_post(monkeypatch):
    calls=[]
    monkeypatch.setattr(api,'request_json_once',lambda *args:calls.append(args))
    control=OperationControl();control.writing=True;control.event.set()
    control.network_deadline=time.monotonic()-1
    with operation_scope(control),pytest.raises(api.ApiError,match='尚未核实'):
        api.request_json('https://example.org/test','POST',{})
    assert calls==[]


def test_calendar_retry_after_connection_loss_checks_same_event_id(tmp_path):
    from test_agenda_edit import EditableGoogle,configured,create
    from agenda_edit import save_item
    from storage import read_json
    google=EditableGoogle();value=configured(tmp_path);original=google.call;failed=[False]
    def lose_response(service,path,method='GET',*args,**kwargs):
        result=original(service,path,method,*args,**kwargs)
        if method=='POST' and not failed[0]:
            failed[0]=True;raise api.ApiError(0,'connection ended after submission')
        return result
    google.call=lose_response
    with pytest.raises(api.ApiError):save_item(value,google,create())
    assert read_json(value['state_file'])['manual_agenda_requests']['b'*32]['status']=='attempted'
    assert save_item(value,google,create())['status']=='complete'
    assert sum(call[2]=='POST' for call in google.calls)==1


def test_manual_save_operation_installs_network_budget(monkeypatch):
    import desktop
    app=desktop.Desktop.__new__(desktop.Desktop)
    app.load_profile=lambda:None;app.value={};app.agenda_cache={'old':1};app.api=lambda:None
    control=OperationControl()
    def save(*args):
        assert 24 <= api.network_remaining() <= 25
        assert not app.agenda_cache
        return {'status':'complete'}
    monkeypatch.setattr(desktop,'save_item',save)
    with operation_scope(control):
        assert app.operation('agenda_save',{},'job')['status']=='complete'


def test_token_lock_wait_also_obeys_manual_save_budget(monkeypatch):
    clock=[0.]
    monkeypatch.setattr(api.time,'monotonic',lambda:clock[0])
    class BusyLock:
        def acquire(self,timeout):clock[0]+=timeout;return False
        def release(self):pytest.fail('Did not acquire the lock')
    google=api.Google(SimpleNamespace(load=lambda:{}));google._token_lock=BusyLock()
    control=OperationControl();control.network_deadline=1
    with operation_scope(control),pytest.raises(api.ApiError) as error:
        google.call('calendar','/test')
    assert error.value.reason=='network_timeout' and clock[0]<=1.2
