"""Confirmation keeps dedupe/write verification while avoiding serial model rounds."""
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import Engine
from maintenance import resolve_date
from storage import write_json, read_json
from test_behavior import CONFIG, FakeGoogle, FakeModel, NOW, action, initial, message
from test_workspace import date_question


@pytest.mark.parametrize('matched', ['', 'local:old', 'event:remote'])
def test_confirmation_has_one_model_round_for_both_candidate_sets(tmp_path, matched):
    cfg = {**CONFIG, 'state_file': str(tmp_path / 'state.json')}
    state = initial()
    state['calendar_sync']['items']['old'] = {
        'owner': 'user', 'event_id': 'old-event', 'action': action(), 'source': {}}
    write_json(cfg['state_file'], state)
    api, model = FakeGoogle([message()]), FakeModel()
    key = date_question(cfg, api.messages)
    # The two independent initial reads must overlap, not wait for each other.
    barrier = threading.Barrier(2, timeout=3)
    profile, thread = api.profile, api.thread
    api.profile = lambda: (barrier.wait(), profile())[1]
    api.thread = lambda ident: (barrier.wait(), thread(ident))[1]
    reads, model_calls = [], []
    def events(start, end):
        reads.append('list')
        return [{'id': 'remote', 'summary': 'Existing event'}]
    api.events = events
    def match(item, candidates):
        model_calls.append(candidates)
        assert {c['id'] for c in candidates} == {'local:old', 'event:remote'}
        return matched
    model.match = match
    original_event = api.event
    def event(ident):
        reads.append('verify')
        if ident == 'old-event':
            return {'id': ident, 'status': 'confirmed'}
        return original_event(ident)
    api.event = event
    result = resolve_date(cfg, api, model, tmp_path, key, '2099-10-11')
    assert result['status'] == 'complete'
    assert len(model_calls) == 1 and reads.count('list') == 1
    saved = read_json(cfg['state_file'])
    assert not saved['pending_date_questions']
    if not matched:
        assert len(api.events_written) == 1 and reads.count('verify') == 1
        assert saved['calendar_sync']['items'][key]['write_status'] == 'verified'
    else:
        assert not api.events_written


def test_no_candidates_needs_no_model_and_failed_readback_keeps_question(tmp_path):
    cfg = {**CONFIG, 'state_file': str(tmp_path / 'state.json')}
    write_json(cfg['state_file'], initial())
    api, model = FakeGoogle([message()]), FakeModel()
    key = date_question(cfg, api.messages)
    model.match = lambda *args: pytest.fail('No candidates must not invoke the model')
    api.event = lambda ident: {'id': ident, 'summary': 'Unexpected changed content'}
    with pytest.raises((RuntimeError, ValueError)):
        resolve_date(cfg, api, model, tmp_path, key, '2099-10-11')
    saved = read_json(cfg['state_file'])
    assert saved['pending_date_questions'][0]['key'] == key
    assert saved['calendar_sync']['items'][key]['write_status'] == 'attempted'
