import copy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from workspace_search import search_saved_literature, search_mail
from literature import feed
from chat_agenda import ChatAgenda
from work_chat import WorkChat
from storage import write_json
from test_behavior import CONFIG, message, NOW


@pytest.fixture
def config(tmp_path):
    value = {**CONFIG, 'state_file': str(tmp_path / 'state.json')}
    papers = {'old': {'id': 'old', 'title': 'Glucocorticoid negative feedback', 'authors': ['Émilie Smith', 'Hidden Fifthauthor'],
        'journal': 'Nature Neuroscience', 'summary': '激素负反馈', 'article_url': 'https://example.com/paper',
        'first_seen_at': '2026-10-20T00:00:00+00:00'},
        'other': {'title': 'Unrelated work', 'first_seen_at': '2026-09-01T00:00:00+00:00'}}
    write_json(value['state_file'], {'account_email': CONFIG['account_email'], 'literature': {'articles': papers,
        'digests': [{'article_keys': ['other']} for _ in range(35)]}})
    return value


def test_history_feed_search_includes_papers_outside_last_30_digests(config):
    import json
    state = json.loads(Path(config['state_file']).read_text(encoding='utf-8'))
    result = feed(state)
    assert len(result['digests']) == 30
    assert {p['id'] for p in result['search_papers']} == {'old', 'other'}


@pytest.mark.parametrize('query', ['GLUCOCORTICOID smith', 'emilie', 'neurosceince', 'Hidden Fifthauthor', '负反馈'])
def test_saved_papers_search_matches_known_fields(config, query):
    found = search_saved_literature(config, {'query': query})
    assert [p['id'] for p in found['items']] == ['old']
    assert not found['truncated']


def test_date_scope_uses_first_push_time_and_end_is_exclusive(config):
    assert not search_saved_literature(config, {'query': 'glucocorticoid', 'end': '2026-10-20T00:00:00Z'})['items']
    assert search_saved_literature(config, {'query': 'glucocorticoid', 'start': '2026-10-20T00:00:00Z'})['items']


def test_literature_lookup_needs_no_google_connection_and_creates_no_plan(config):
    controller = ChatAgenda(config, lambda: pytest.fail('Local search must not call Google'))
    found = controller.lookup([{'kind': 'literature', 'query': 'feedback', 'start': '', 'end': ''}])
    assert found['search_results'][0]['items'][0]['id'] == 'old' and not controller.items
    with pytest.raises(RuntimeError):
        controller.prepare([{'kind': 'calendar', 'operation': 'delete', 'id': 'old', 'list_id': '', 'fields': {}}])


def test_chat_asks_for_saved_papers_and_receives_results_before_answer(config):
    calls = []
    def ask(instructions, data, schema, purpose):
        calls.append(copy.deepcopy(data))
        if len(calls) == 1:
            assert 'literature' in instructions
            return {'answer': '正在查找', 'actions': [], 'lookups': [{'kind': 'literature', 'query': 'glucocorticoid',
                'start': '2026-10-16T00:00:00+08:00', 'end': '2026-10-24T00:00:00+08:00'}]}
        assert data['live_items']['search_results'][0]['items'][0]['title'] == 'Glucocorticoid negative feedback'
        return {'answer': '[Glucocorticoid negative feedback](https://example.com/paper)', 'actions': [], 'lookups': []}
    chat = WorkChat(SimpleNamespace(ask=ask), account_email=CONFIG['account_email'])
    result = chat.answer('找一下最近7天glucocorticoid的负反馈文献', controller=ChatAgenda(config, lambda: pytest.fail('No Google')))
    assert 'https://example.com/paper' in result['answer'] and len(calls) == 2


def test_mail_search_is_read_only_bounded_and_respects_mail_gate(config):
    calls = []
    def call(service, path, method='GET', **kwargs):
        calls.append((service, path, method, kwargs))
        assert method == 'GET'
        if path == '/messages':
            return {'messages': [{'id': 'received1'}], 'nextPageToken': 'more'}
        return message()
    api = SimpleNamespace(call=call)
    found = search_mail(config, api, {'query': 'feedback'})
    assert found['truncated'] and found['items'][0]['body_excerpt']
    assert found['items'][0]['url'].startswith('https://mail.google.com/')
    assert calls[0][3]['params']['maxResults'] == 20
    write_json(config['state_file'], {'pending_catchup': {'status': 'awaiting_confirmation'}})
    with pytest.raises(RuntimeError):
        search_mail(config, api, {'query': 'feedback'})
    assert len(calls) == 2


def test_task_search_covers_other_lists_and_dates_without_writes(config):
    class Tasks:
        def profile(self):
            return {'emailAddress': CONFIG['account_email']}
        def pages(self, service, path, **kwargs):
            assert service == 'tasks' and path == '/users/@me/lists'
            return [{'id': 'a', 'title': 'Work'}, {'id': 'b', 'title': 'Laboratory'}]
        def tasks(self, ident, active_only=False):
            assert active_only
            return [{'id': ident, 'title': 'Sample preparation', 'notes': 'Check glucocorticoid feedback',
                     'etag': 'test', 'due': '2099-01-01T00:00:00Z', 'status': 'needsAction'}]
    result = ChatAgenda(config, Tasks()).lookup([{'kind': 'task', 'query': 'laboratory feedback', 'start': '', 'end': ''}])
    assert [(item['id'], item['list_id']) for item in result['items']] == [('b', 'b')]
    assert result['search_results'][0]['matched_count'] == 1


def test_local_account_mismatch_is_rejected(config):
    write_json(config['state_file'], {'account_email': 'other@example.com', 'literature': {'articles': {}}})
    with pytest.raises(RuntimeError):
        search_saved_literature(config, {'query': 'feedback'})


def test_search_context_is_bounded_without_silent_hit_loss():
    from workspace_search import bounded_search_result
    result = bounded_search_result({'items': [{'title': 'first'}, {'title': 'x' * 40000}], 'truncated': False})
    assert result['items'] == [{'title': 'first'}] and result['truncated'] and result['returned_count'] == 1
