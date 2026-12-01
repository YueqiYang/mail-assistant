"""Gmail links must follow the assistant account, not Chrome's account index."""
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import desktop
from browser_links import account_gmail_url, gmail_launch_url, google_launch_url


@pytest.mark.parametrize('url', [
    'https://mail.google.com/mail/u/0/#all/abc123',
    'https://mail.google.com/mail/u/2/?authuser=other%40example.com#all/abc123',
    'https://mail.google.com/mail/u/?authuser=0&authuser=other#all/abc123',
    'https://mail.google.com/mail/u/old@example.com/#all/abc123',
    'https://mail.google.com/mail/?account_id=other#all/abc123',
    'https://mail.google.com/mail/b/old@example.com/#all/abc123',
])
def test_saved_mail_links_replace_old_account_but_keep_message(url):
    result = urlsplit(account_gmail_url(url, 'authorized+test@example.com'))
    assert result.path == '/mail/'
    assert result.fragment == 'all/abc123'
    assert parse_qs(result.query) == {'authuser': ['authorized+test@example.com']}


def test_gmail_query_and_fragment_are_preserved():
    url = 'https://mail.google.com/mail/u/1/?view=cm&su=a%26b&authuser=1#search/topic'
    result = urlsplit(account_gmail_url(url, 'a@example.com'))
    assert parse_qs(result.query) == {'view': ['cm'], 'su': ['a&b'], 'authuser': ['a@example.com']}
    assert result.fragment == 'search/topic'
    assert account_gmail_url(result.geturl(), 'a@example.com') == result.geturl()


def test_shortcut_targets_authorized_inbox_and_leaves_other_services_alone():
    result = urlsplit(desktop.service_url('gmail', 'a@example.com'))
    assert result.path == '/mail/' and result.fragment == 'inbox'
    assert parse_qs(result.query) == {'authuser': ['a@example.com']}
    for url in ['https://calendar.google.com/calendar/r?authuser=0',
                'https://example.com/', 'https://mail.google.com.evil.example/']:
        assert account_gmail_url(url, 'a@example.com') == url
    with pytest.raises(RuntimeError, match='Google'):
        account_gmail_url('https://mail.google.com/mail/', '')


@pytest.mark.parametrize('data', [
    {'service': 'gmail'},
    {'url': 'https://mail.google.com/mail/u/0/?authuser=wrong#all/message1'},
    {'service': 'calendar'},
    {'service': 'tasks'},
    {'url': 'https://calendar.google.com/calendar/u/2/r/eventedit/abc?authuser=wrong'},
])
def test_open_endpoint_rebinds_both_shortcuts_and_existing_confirmation_links(monkeypatch, data):
    app = SimpleNamespace(value={'account_email': 'authorized@example.com'},
                          server=SimpleNamespace(server_port=1234))
    handler = desktop.make_handler(app).__new__(desktop.make_handler(app))
    payload = json.dumps(data).encode()
    handler.path = '/api/open'
    handler.headers = {'Origin': 'http://127.0.0.1:1234',
                       'Content-Type': 'application/json', 'Content-Length': str(len(payload))}
    handler.rfile = io.BytesIO(payload)
    handler.authorized = lambda: True
    responses = []
    handler.send = lambda status, body: responses.append((status, body))
    opened = []
    monkeypatch.setattr(desktop, 'open_in_chrome', opened.append)
    handler.do_POST()
    assert responses == [(200, {'status': 'opened'})]
    chooser = urlsplit(opened[0])
    assert chooser.hostname == 'accounts.google.com' and chooser.path == '/AccountChooser'
    query = parse_qs(chooser.query)
    assert query['Email'] == ['authorized@example.com']
    result = urlsplit(query['continue'][0])
    assert parse_qs(result.query) == {'authuser': ['authorized@example.com']}
    if result.hostname == 'mail.google.com':
        assert result.path == '/mail/b/authorized@example.com/'
        assert result.fragment == ('inbox' if 'service' in data else 'all/message1')
    else:
        assert result.hostname == 'calendar.google.com'
        assert '/u/' not in result.path


def test_google_selection_cannot_be_redirected_and_does_not_reuse_session_index():
    target = google_launch_url('https://calendar.google.com/calendar/u/9/r/tasks?authuser=9', 'a+tag@example.com')
    query = parse_qs(urlsplit(target).query)
    assert query['Email'] == ['a+tag@example.com']
    destination = urlsplit(query['continue'][0])
    assert destination.path == '/calendar/r/tasks'
    assert parse_qs(destination.query) == {'authuser': ['a+tag@example.com']}
    assert google_launch_url('https://evil.example/?authuser=0', 'a@example.com').startswith('https://evil.example/')
    assert google_launch_url('https://chatgpt.com/', '') == 'https://chatgpt.com/'
    with pytest.raises(RuntimeError):
        google_launch_url('https://calendar.google.com/calendar/r', '')


def test_saved_browser_profile_persists_per_account_and_is_used_for_each_launch(tmp_path, monkeypatch):
    import browser_links as links
    monkeypatch.setattr(links, 'BROWSER_PROFILES', tmp_path / 'bindings.json')
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    monkeypatch.setattr(links, 'chrome_user_data', lambda: tmp_path / 'Google/Chrome/User Data')
    for profile in ('Default', 'Profile 2'):
        (tmp_path / 'Google/Chrome/User Data' / profile).mkdir(parents=True)
    links.save_browser_profile('authorized@example.com', 'Default')
    links.save_browser_profile('other@example.com', 'Profile 2')
    launched = []
    monkeypatch.setattr(links, 'chrome_executable', lambda: Path('chrome.exe'))
    monkeypatch.setattr(links.subprocess, 'Popen', lambda args, **kwargs: launched.append(args))
    for service in ('gmail', 'calendar', 'tasks'):
        url = links.google_launch_url(desktop.service_url(service, 'authorized@example.com'), 'authorized@example.com')
        links.open_in_chrome(url)
        assert launched[-1][1] == '--user-data-dir=' + str(tmp_path / 'Google/Chrome/User Data')
        assert launched[-1][2] == '--profile-directory=Default'
    links.open_in_chrome(links.google_launch_url('https://mail.google.com/mail/', 'other@example.com'))
    assert launched[-1][2] == '--profile-directory=Profile 2'
    assert links.browser_profile('AUTHORIZED@example.com') == 'Default'
    for invalid in ('../Profile 2', '--incognito', 'Profile 2/../Default'):
        with pytest.raises(RuntimeError):
            links.save_browser_profile('authorized@example.com', invalid)
    with pytest.raises(RuntimeError):
        links.save_browser_profile('authorized@example.com', 'Profile 999')


def test_packaged_environment_does_not_replace_existing_chrome_user_data(tmp_path, monkeypatch):
    import browser_links as links
    actual = tmp_path / 'AppData/Local/Google/Chrome/User Data'
    actual.mkdir(parents=True)
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'virtualized-app-folder'))
    assert links.chrome_user_data() == actual


def test_launch_directly_targets_mailbox_and_preserves_message_query():
    url = 'https://mail.google.com/mail/b/wrong@example.com/?view=cm&su=a%26b#all/thread1'
    target = urlsplit(gmail_launch_url(url, 'authorized+tag@example.com'))
    assert target.hostname == 'mail.google.com'
    assert target.path == '/mail/b/authorized%2Btag@example.com/'
    assert target.fragment == 'all/thread1'
    assert parse_qs(target.query) == {'view':['cm'], 'su':['a&b'],
                                       'authuser':['authorized+tag@example.com']}
    assert gmail_launch_url(target.geturl(), 'authorized+tag@example.com') == target.geturl()


def test_launch_does_not_expand_supported_host_allowlist_or_wrap_non_gmail_urls():
    url = 'https://accounts.google.com/AccountChooser?continue=https://evil.example/'
    assert not desktop.valid_link(url)
    assert gmail_launch_url(url, 'authorized@example.com') == url
    url = 'https://calendar.google.com/calendar/r'
    assert gmail_launch_url(url, 'authorized@example.com') == url
