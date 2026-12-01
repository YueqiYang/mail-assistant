import copy
import sys
from datetime import timedelta
from pathlib import Path

import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import x_browser
from engine import Engine
from literature import process_digest, article_keys
from preferences import preferences, validate
from scan_control import ScanCancelled
from storage import read_json
from test_behavior import FakeGoogle, NOW
from test_literature import configured, ResearchModel, TITLE, URL, mail


def post(ident='123', text=TITLE, url=URL):
    return {'id': ident, 'text': text, 'author': 'scientist', 'url': 'https://x.com/scientist/status/' + ident,
            'created_at': NOW.isoformat(), 'links': [{'url': url, 'anchor': TITLE}]}


def setup(tmp_path, monkeypatch, posts=None):
    cfg, state = configured(tmp_path)
    cfg['preferences'] = preferences(cfg)
    cfg['preferences'].update(literature_sources={'email': False, 'zotero': False, 'x': True}, x_username='reader')
    calls = []
    def read(runtime, start, end, check, progress, username):
        calls.append((start, end, username))
        return posts if posts is not None else [post()], 'reader'
    monkeypatch.setattr(x_browser, 'read_following', read)
    model = ResearchModel()
    model.config = cfg
    engine = Engine(cfg, lambda: FakeGoogle(), model, tmp_path / 'runtime')
    engine.state = state
    window = {'from': (NOW-timedelta(days=1)).isoformat(), 'to': (NOW+timedelta(minutes=1)).isoformat()}
    return engine, model, window, calls


def test_legacy_x_preference_is_ignored():
    value = {'email_check_times': ['09:00'], 'daily_todo_scan_time': '09:00',
             'preferences': {'literature_sources': {'email': True, 'zotero': True, 'x': True}, 'x_username': 'reader'}}
    current = preferences(value)
    assert current['literature_sources'] == {'email': True, 'zotero': True}
    assert 'x_username' not in current
    assert validate(current)['literature_sources'] == {'email': True, 'zotero': True}
    current['literature_sources'] = {'email': False, 'zotero': False, 'x': True}
    with pytest.raises(ValueError):
        validate(current)


@pytest.mark.parametrize('history', [False, True])
def test_scans_never_read_x_even_with_old_enabled_config(tmp_path, monkeypatch, history):
    engine, model, window, calls = setup(tmp_path, monkeypatch)
    engine.config['preferences']['literature_sources']['email'] = True
    if history:
        window.update(mode='manual_history', **{'from': (NOW-timedelta(days=7)).isoformat()})
    old = {'id': 'old-x', 'title': 'Previously saved X paper', 'source_type': 'x',
           'x_post_url': 'https://x.com/scientist/status/1', 'notified_at': NOW.isoformat()}
    engine.state['literature']['articles'] = {'old-x': copy.deepcopy(old)}
    assert process_digest(engine, [mail()], window, NOW)
    assert calls == [] and model.literature_calls == 1
    assert engine.state['literature']['articles']['old-x'] == old
    assert not engine.state['literature'].get('x_cursor')


def test_source_rejects_short_social_and_private_links_and_accepts_doi():
    short = x_browser.as_subscription(post(url='https://t.co/abc'))
    assert short[1]['links'][0]['id'] == 'mail_only' and short[1]['links'][0]['url'] == ''
    assert x_browser.as_subscription(post(text='just a post', url='http://127.0.0.1/private')) is None
    result = x_browser.as_subscription(post(text=TITLE+' 10.1234/test.paper', url='https://t.co/abc'))
    assert result[1]['links'][0]['url'] == 'https://doi.org/10.1234/test.paper'


def test_snapshot_reader_rejects_for_you_wrong_identity_and_incomplete_range(monkeypatch):
    monkeypatch.setattr(x_browser.time, 'sleep', lambda _: None)
    class Page:
        def command(self, *args):
            pass
        def evaluate(self, script):
            if script != x_browser.SNAPSHOT:
                return None
            return {'account': 'reader', 'following': True, 'selected': False, 'posts': [post()]}
    with pytest.raises(RuntimeError, match='未覆盖'):
        x_browser.collect(Page(), NOW-timedelta(days=1), NOW, lambda: None, lambda _: None, 'reader')
    with pytest.raises(RuntimeError, match='账号已变化'):
        x_browser.collect(Page(), NOW-timedelta(days=1), NOW, lambda: None, lambda _: None, 'other')


def test_snapshot_scrolls_from_top_and_covers_older_boundary_before_success(monkeypatch):
    monkeypatch.setattr(x_browser.time, 'sleep', lambda _: None)
    class Page:
        def __init__(self):
            self.turn = 0
            self.scripts = []
        def command(self, *args):
            pass
        def evaluate(self, script):
            self.scripts.append(script)
            if script != x_browser.SNAPSHOT:
                return None
            self.turn += 1
            posts = [post()] if self.turn <= 2 else [
                {**post(str(self.turn*10+i)), 'created_at': (NOW-timedelta(days=2)).isoformat()}
                for i in range(3)]
            return {'account': 'reader', 'following': True, 'selected': True, 'posts': posts}
    page = Page()
    posts, account = x_browser.collect(page, NOW-timedelta(days=1), NOW+timedelta(minutes=1),
                                      lambda: None, lambda _: None, 'reader')
    assert [p['id'] for p in posts] == ['123'] and account == 'reader'
    assert 'window.scrollTo(0,0)' in page.scripts and page.turn >= 5
