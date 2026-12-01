import copy
import json
import sys
from pathlib import Path
from urllib.request import Request, build_opener, ProxyHandler
from urllib.error import HTTPError

import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import x_extension as x
from storage import SecretStore

WINDOW = {'from': '2026-10-25T00:00:00+00:00', 'to': '2026-10-26T00:00:00+00:00', 'account': 'reader'}
POST = {'id': '123', 'author': 'scientist', 'url': 'https://x.com/scientist/status/123', 'created_at': WINDOW['from'], 'text': 'Research paper', 'links': [{'url': 'https://doi.org/10.1000/test', 'anchor': 'Paper'}, {'url': 'https://127.0.0.1/private', 'anchor': ''}]}
def capture():
    return {'account': 'Reader', 'posts': [copy.deepcopy(POST)], 'coverage': {'oldest': '2026-10-24T00:00:00+00:00', 'older_batches': 3}}


def test_filter_duplicate_own_and_time_boundary():
    value = capture()
    own = dict(POST, id='124', author='reader', url='https://x.com/reader/status/124')
    end = dict(POST, id='125', url='https://x.com/scientist/status/125', created_at=WINDOW['to'])
    value['posts'] += [copy.deepcopy(POST), own, end]
    posts, account = x.validate_capture(value, WINDOW)
    assert account == 'Reader' and len(posts) == 1
    assert len(posts[0]['links']) == 1


@pytest.mark.parametrize('field,value', [('account','other'), ('coverage',{}), ('coverage',[]), ('posts',None)])
def test_reject_bad_capture(field,value):
    data=capture();data[field]=value
    with pytest.raises(ValueError):x.validate_capture(data,WINDOW)


@pytest.mark.parametrize('field,value', [('url','https://x.com/other/status/123'), ('id','bad'), ('created_at','2026-10-25'), ('text',None), ('links',[{'url': 123}])])
def test_reject_bad_post(field,value):
    data=capture();data['posts'][0][field]=value
    with pytest.raises(ValueError):x.validate_capture(data,WINDOW)


@pytest.fixture
def bridge(tmp_path):
    b=x.Bridge(tmp_path)
    yield b
    b.close()


def call(b,path,data=None,extension=None,origin=None,token=None,host=None):
    headers={'Authorization':'Bearer '+(token or b.secret['token']), 'Content-Type':'application/json'}
    if extension:headers['X-Mail-Extension']=extension
    if origin:headers['Origin']=origin
    if host:headers['Host']=host
    req=Request(f'http://127.0.0.1:{b.server.server_port}{path}', data=json.dumps(data).encode() if data is not None else None,headers=headers)
    try:
        with build_opener(ProxyHandler({})).open(req,timeout=3) as response:return response.status,json.load(response)
    except HTTPError as exc:return exc.code,json.load(exc)


EXT='a'*32

def test_bridge_roundtrip_and_origin_boundaries(bridge):
    b=bridge
    assert call(b,'/hello',{},EXT, 'https://evil.example')[0]==403
    assert call(b,'/hello',{},EXT,token='wrong')[0]==403
    assert call(b,'/hello',{},EXT,host='evil.example')[0]==403
    assert call(b,'/hello',{},EXT)[0]==200
    assert call(b,'/hello',{},'b'*32)[0]==403
    assert call(b,'/capture',WINDOW,EXT)[0]==403
    status,result=call(b,'/capture',WINDOW);assert status==200
    ident=result['id']
    assert call(b,'/result/'+ident,extension=EXT)[0]==403
    assert call(b,'/poll',extension=EXT)[1]['job']['id']==ident
    assert call(b,'/progress',{'id':ident,'count':4},EXT)[0]==200
    assert call(b,'/complete',dict(capture(),id=ident),EXT)[0]==200
    result=call(b,'/result/'+ident)[1]
    assert result['status']=='complete' and result['posts'][0]['id']=='123'
    assert call(b,'/complete',{'id':ident,'error':True},EXT)[1]['cancelled']
    assert call(b,'/operation',{},EXT)[0]==404


def test_invalid_result_and_cancel_preserve_cursor(bridge):
    b=bridge;call(b,'/hello',{},EXT)
    ident=call(b,'/capture',WINDOW)[1]['id']
    value=dict(capture(),id=ident,account='wrong')
    assert call(b,'/complete',value,EXT)[0]==400
    assert call(b,'/result/'+ident)[1]['status']=='pending'
    assert call(b,'/cancel',{'id':ident})[0]==200
    assert call(b,'/complete',dict(capture(),id=ident),EXT)[1]['cancelled']
    assert call(b,'/result/'+ident)[1]['status']=='cancelled'


def test_pairing_rotates_and_persists_account_secret(tmp_path):
    try:
        first=x.pairing(tmp_path)['pairing_code'];b=x.ensure_bridge(tmp_path)
        call(b,'/hello',{},EXT)
        second=x.pairing(tmp_path)['pairing_code']
        assert first!=second and 'origin' not in b.secret
        assert SecretStore(tmp_path/x.TOKEN_FILE).load()['token']==second.split('|')[2]
        assert call(b,'/hello',{},EXT,token=first.split('|')[2])[0]==403
    finally:x.stop_bridge(tmp_path)


def test_request_cancellation_is_forwarded(tmp_path,monkeypatch):
    calls=[]
    def client(runtime,path,data=None):
        calls.append(path)
        return {'id':'job'}
    monkeypatch.setattr(x,'client',client)
    def check():raise RuntimeError('cancelled')
    from schedule import parse
    with pytest.raises(RuntimeError,match='cancelled'):
        x.request_capture(tmp_path,parse(WINDOW['from']),parse(WINDOW['to']),check,account='reader')
    assert calls==['/capture','/cancel']
