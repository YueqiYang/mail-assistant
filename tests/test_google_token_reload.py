import sys
import time
from copy import deepcopy
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import google_api


class Store:
    def __init__(self):
        self.value = {'client_id': 'test-client', 'refresh_token': 'old', 'access_token': 'expired', 'expires_at': 0}
        self.writes = []
    def load(self):
        return deepcopy(self.value)
    def save(self, value):
        self.value = deepcopy(value)
        self.writes.append(deepcopy(value))


def test_long_lived_client_and_fork_reuse_new_grant_without_refresh(monkeypatch):
    store = Store()
    api = google_api.Google(store)
    fork = api.fork()
    store.value.update(refresh_token='new-grant', access_token='new-access', expires_at=time.time() + 3600)
    monkeypatch.setattr(google_api, 'request_json', lambda *args, **kwargs: pytest.fail('Must reuse saved grant'))
    fork._refresh_token()
    assert api.token['refresh_token'] == fork.token['refresh_token'] == 'new-grant'
    assert not store.writes


def test_expired_saved_token_is_refreshed_with_newest_refresh_grant(monkeypatch):
    store = Store()
    api = google_api.Google(store)
    store.value['refresh_token'] = 'latest'
    def refresh(url, method, body, **kwargs):
        assert body['refresh_token'] == 'latest'
        return {'access_token': 'fresh', 'expires_in': 3600}
    monkeypatch.setattr(google_api, 'request_json', refresh)
    api._refresh_token()
    assert store.value['refresh_token'] == 'latest' and store.value['access_token'] == 'fresh'
    assert len(store.writes) == 1


def test_refresh_finishing_after_reauthorization_cannot_overwrite_new_grant(monkeypatch):
    store = Store()
    api = google_api.Google(store)
    def refresh(*args, **kwargs):
        store.value.update(refresh_token='reauthorized', access_token='new-access', expires_at=time.time() + 3600)
        return {'access_token': 'old-request-response', 'expires_in': 3600}
    monkeypatch.setattr(google_api, 'request_json', refresh)
    api._refresh_token()
    assert api.token['access_token'] == store.value['access_token'] == 'new-access'
    assert not store.writes


@pytest.mark.parametrize('reason', ['invalid_grant', 'invalid_client'])
def test_oauth_errors_are_actionable_and_never_expose_server_text(reason):
    error = google_api.response_error(400, ('{"error":"' + reason + '","error_description":"private-response"}').encode())
    assert error.reason == reason and error.status == 400
    assert 'private-response' not in str(error) and 'HTTP 400' not in str(error)
