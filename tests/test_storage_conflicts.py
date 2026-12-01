import errno
from pathlib import Path
import sys
import threading

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import storage


@pytest.mark.skipif(storage.os.name != 'nt', reason='Windows sharing semantics')
def test_real_windows_read_handle_conflict_recovers(tmp_path):
    path = tmp_path / 'read-in-progress.json'
    storage.write_json(path, {'old': True})
    reader = path.open('rb')
    release = threading.Timer(.15, reader.close)
    release.start()
    try:
        storage.write_json(path, {'new': True})
    finally:
        release.join()
        reader.close()
    assert storage.read_json(path) == {'new': True}


def denied(code):
    error = PermissionError(errno.EACCES, 'Synthetic file conflict')
    error.winerror = code
    return error


@pytest.mark.parametrize('code', [5, 32, 33])
def test_atomic_save_recovers_from_brief_windows_conflict(tmp_path, monkeypatch, code):
    path = tmp_path / 'state.json'
    storage.write_json(path, {'progress': 'old'})
    replace, calls, waits = storage.os.replace, [], []
    def conflict(temp, target):
        calls.append(temp)
        assert storage.read_json(path) == {'progress': 'old'}
        if len(calls) < 3:
            raise denied(code)
        replace(temp, target)
    monkeypatch.setattr(storage.os, 'replace', conflict)
    monkeypatch.setattr(storage.time, 'sleep', waits.append)
    storage.write_json(path, {'progress': 'new'})
    assert len(calls) == 3 and len(set(calls)) == 1 and waits == [.02, .05]
    assert storage.read_json(path) == {'progress': 'new'}


def test_permanent_denial_is_bounded_and_retains_previous_state(tmp_path, monkeypatch):
    path = tmp_path / 'state.json'
    storage.write_json(path, {'saved': True})
    calls = []
    def fail(*args):
        calls.append(1)
        raise denied(5)
    monkeypatch.setattr(storage.os, 'replace', fail)
    monkeypatch.setattr(storage.time, 'sleep', lambda delay: None)
    with pytest.raises(PermissionError):
        storage.write_json(path, {'saved': False})
    assert len(calls) == 7 and storage.read_json(path) == {'saved': True}


def test_other_errors_are_not_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(storage.os, 'replace', lambda *args: (_ for _ in ()).throw(OSError(errno.ENOSPC, 'Full')))
    monkeypatch.setattr(storage.time, 'sleep', lambda delay: pytest.fail('Must not retry full disk'))
    with pytest.raises(OSError):
        storage.write_json(tmp_path / 'state.json', {})


def test_encrypted_secret_save_uses_same_conflict_handling(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, 'crypt', lambda data, decrypt=False: data)
    store = storage.SecretStore(tmp_path / 'token.bin')
    replace, calls = storage.os.replace, []
    def conflict(temp, target):
        calls.append(1)
        if len(calls) == 1:
            raise denied(32)
        replace(temp, target)
    monkeypatch.setattr(storage.os, 'replace', conflict)
    monkeypatch.setattr(storage.time, 'sleep', lambda delay: None)
    store.save({'access_token': 'test-only'})
    assert store.load() == {'access_token': 'test-only'} and len(calls) == 2
