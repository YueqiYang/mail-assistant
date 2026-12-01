import sys
from pathlib import Path
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import google_api as api

def test_rate_limit_read_retries_without_replaying_writes(monkeypatch):
    clock=[0.]
    monkeypatch.setattr(api.time,'monotonic',lambda:clock[0])
    monkeypatch.setattr(api.time,'sleep',lambda seconds:clock.__setitem__(0,clock[0]+seconds))
    calls=[]
    def request(*args):
        calls.append(args[1])
        if len(calls)==1:raise api.ApiError(403,'limited','rateLimitExceeded')
        return {'ok':True}
    monkeypatch.setattr(api,'request_json_once',request)
    assert api.request_json('https://example.com')['ok']
    assert calls==['GET','GET'] and clock[0]>=2
    calls.clear()
    with pytest.raises(api.ApiError):api.request_json('https://example.com','POST',{})
    assert calls==['POST']

def test_authorization_failure_not_retried(monkeypatch):
    calls=[]
    def request(*args):
        calls.append(1);raise api.ApiError(403,'forbidden')
    monkeypatch.setattr(api,'request_json_once',request)
    with pytest.raises(api.ApiError):api.request_json('https://example.com')
    assert calls==[1]

def test_error_reason_safe_and_subscription_query_complete():
    error=api.response_error(403,b'{"error":{"message":"secret","errors":[{"reason":"rateLimitExceeded"}]}}')
    assert error.reason=='rateLimitExceeded' and 'secret' not in str(error)
    google=object.__new__(api.Google)
    calls=[]
    google.received=lambda *args:calls.append(args) or []
    google.received_literature(1,2)
    assert calls[0][:2]==(1,2)
    assert 'from:scholaralerts-noreply@google.com' in calls[0][2]
    assert 'from:elsevier.com' in calls[0][2]


def test_shared_screened_ids_skip_mail_body_downloads():
    from test_behavior import message, NOW
    from datetime import timedelta
    google=object.__new__(api.Google)
    google.pages=lambda *args:[{'id':'already-screened'},{'id':'new-mail'}]
    calls=[]
    def read(service,path,**kwargs):
        calls.append(path)
        return message(path.split('/')[-1])
    google.call=read
    mails=list(google.received(NOW-timedelta(days=7),NOW+timedelta(seconds=1),skip_ids={'already-screened'}))
    assert [m['id'] for m in mails]==['new-mail']
    assert calls==['/messages/new-mail'] and google.last_skipped_count==1
