"""Verified new stars notify once; uncertain writes never claim success."""
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import Engine
from storage import read_json
from tray import Tray, notification_page
from test_behavior import CONFIG, FakeGoogle, FakeModel, initial, message


def make_engine(tmp_path, state=None):
    obj = Engine({**CONFIG, 'state_file': str(tmp_path / 'state.json')}, None, FakeModel(), tmp_path)
    obj.state = state or initial()
    return obj


def test_verified_new_star_notifies_once_even_after_restart(tmp_path):
    msg = message()
    api = FakeGoogle([msg])
    obj = make_engine(tmp_path)
    assert obj.process_stars(api, [msg], {msg['id']: {'needs_reply': True, 'reason': 'Question'}})
    assert len(obj.notices) == 1 and 'Please confirm' in obj.notices[0]
    assert notification_page(obj.notices) == 'starred'
    restarted = make_engine(tmp_path, read_json(obj.state_path))
    msg['labelIds'] = api.message_labels(msg['id'])
    assert restarted.process_stars(api, [msg], {})
    assert not restarted.notices and api.stars == [msg['id']]
    # Removing a star must not cause another write or reminder.
    msg['labelIds'].remove('STARRED')
    assert restarted.process_stars(api, [msg], {})
    assert not restarted.notices and api.stars == [msg['id']]


def test_uncertain_write_notifies_success_only_after_recovery_verifies_it(tmp_path):
    msg = message()
    api = FakeGoogle([msg], uncertain_star=True)
    obj = make_engine(tmp_path)
    assert not obj.process_stars(api, [msg], {msg['id']: {'needs_reply': True, 'reason': 'Question'}})
    assert all(not n.startswith('已加星标，待回复：') for n in obj.notices)
    # Google eventually reports the single earlier write as successful.
    api.labels[msg['id']].append('STARRED')
    recovered = make_engine(tmp_path, read_json(obj.state_path))
    assert recovered.process_stars(api, [msg], {})
    assert len(recovered.notices) == 1 and notification_page(recovered.notices) == 'starred'
    restarted = make_engine(tmp_path, read_json(recovered.state_path))
    assert restarted.process_stars(api, [msg], {})
    assert not restarted.notices and len(api.stars) == 1


def test_existing_user_star_and_non_reply_mail_are_silent(tmp_path):
    messages = [message('user', ['STARRED']), message('irrelevant')]
    obj = make_engine(tmp_path)
    assert obj.process_stars(FakeGoogle(messages), messages, {'irrelevant': {'needs_reply': False, 'reason': 'Newsletter'}})
    assert not obj.notices


def test_tray_star_notification_body_and_click_target():
    captured = []
    tray = Tray.__new__(Tray)
    tray.ready = SimpleNamespace(wait=lambda timeout: True)
    tray.icon = SimpleNamespace(HAS_NOTIFICATION=True, notify=lambda body, title: captured.append(body))
    tray.language = lambda: 'zh'
    tray.notify(['已加星标，待回复：A', '已加星标，待回复：B'])
    assert '2 封待回复邮件' in captured[-1] and tray.notification_page == 'starred'
    tray.language = lambda: 'en'
    tray.notify(['已加星标，待回复：A'])
    assert captured[-1] == '1 emails needing a reply were starred. Click to view.'
