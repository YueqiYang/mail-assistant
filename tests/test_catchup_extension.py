from datetime import timedelta

from test_behavior import NOW, FakeGoogle, engine, initial
from preferences import preferences
from storage import read_json


def pending_state():
    state = initial()
    yesterday = NOW - timedelta(days=1)
    state['pending_catchup'] = {
        'status': 'awaiting_confirmation', 'branches': ['star_check'],
        'ranges': {'star_check': {'from': state['stars_enabled_at'], 'to': yesterday.isoformat()}},
        'missed_scheduled_times': [yesterday.replace(hour=20, minute=0, second=0).isoformat()],
        'completed_branches': ['daily_scan'],
    }
    return state


def capture_daily(obj):
    calls = []
    obj.process_daily = lambda api, messages, decisions, now: calls.append(now) or True
    return calls


def test_next_morning_runs_old_gap_and_new_daily_once(tmp_path):
    state = pending_state()
    old_start = state['pending_catchup']['ranges']['star_check']['from']
    obj, api = engine(tmp_path, state)
    daily = capture_daily(obj)
    result = obj.run(now=NOW)
    saved = read_json(obj.state_path)
    assert result['status'] == 'complete'
    assert result['branches_completed'] == ['star_check', 'daily_scan']
    assert daily == [NOW]
    assert saved['star_check']['successful_scan_through'] == NOW.isoformat()
    assert saved['star_check']['last_range']['from'] == old_start.replace('Z', '+00:00')
    assert saved['daily_scan']['last_full_successful_scan_at'] == NOW.isoformat()
    assert saved['pending_catchup'] is None
    reads = api.reads
    assert obj.run(now=NOW + timedelta(seconds=10))['status'] == 'idle'
    assert api.reads == reads


def test_delayed_check_merges_without_reading_until_approved(tmp_path):
    obj, api = engine(tmp_path, pending_state())
    daily = capture_daily(obj)
    late = NOW + timedelta(hours=2)
    assert obj.run(now=late)['status'] == 'needs_confirmation'
    saved = read_json(obj.state_path)
    assert api.reads == 0
    assert saved['pending_catchup']['ranges']['star_check']['to'] == late.isoformat()
    assert 'daily_scan' in saved['pending_catchup']['branches']
    assert obj.run(now=late, approve=True)['status'] == 'complete'
    assert daily == [late]


def test_completed_daily_not_repeated_when_only_star_slot_due(tmp_path):
    state = pending_state()
    state['daily_scan']['last_full_successful_scan_at'] = NOW.isoformat()
    state['daily_scan']['last_successful_mail_scan_at'] = NOW.isoformat()
    obj, _ = engine(tmp_path, state)
    obj.config['preferences'] = preferences(obj.config)
    obj.config['preferences']['schedules']['literature']['enabled'] = False
    obj.config['preferences']['schedules']['daily_scan']['times'] = ['09:00']
    obj.config['preferences']['schedules']['star_check']['times'] = ['14:00']
    daily = capture_daily(obj)
    result = obj.run(now=NOW.replace(hour=14))
    assert result['status'] == 'complete'
    assert result['branches_completed'] == ['star_check']
    assert daily == []


def test_failed_merged_check_does_not_retry_same_slot(tmp_path):
    class Offline(FakeGoogle):
        def profile(self):
            self.reads += 1
            raise RuntimeError('offline')
    obj, api = engine(tmp_path, pending_state(), api=Offline())
    assert obj.run(now=NOW)['status'] == 'failed'
    saved = read_json(obj.state_path)
    assert saved['pending_catchup']['ranges']['daily_scan']['to'] == NOW.isoformat()
    assert obj.run(now=NOW + timedelta(seconds=10))['status'] == 'needs_confirmation'
    assert api.reads == 1


def test_pause_does_not_automatically_extend_or_read(tmp_path):
    state = pending_state()
    obj, api = engine(tmp_path, state)
    obj.config['scheduler_enabled'] = False
    assert obj.run(now=NOW)['status'] == 'needs_confirmation'
    assert api.reads == 0
    assert read_json(obj.state_path)['pending_catchup'] == state['pending_catchup']
