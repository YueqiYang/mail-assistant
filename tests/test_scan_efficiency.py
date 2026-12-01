import copy
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from classifier import classification_payload
from engine import digest, key_for
from literature import newsletter_parts, TOPICS
from storage import read_json, write_json
from test_behavior import CONFIG, NOW, FakeGoogle, FakeModel, action, engine, initial, message
from test_workspace import model as cached_model
from test_literature import configured, mail, ResearchModel, NOW as LITERATURE_NOW, TITLE


def test_shared_conversation_payload_preserves_every_body_attachment_and_message_version():
    first = {"id": "one", "body": "COMPLETE_BODY_ONE", "labels": ["UNREAD"],
             "attachments": [{"filename": "test.txt", "text": "COMPLETE_ATTACHMENT"}]}
    second = {"id": "two", "body": "COMPLETE_BODY_TWO", "labels": []}
    changed = {**first, "body": "UPDATED_BODY_ONE", "labels": []}
    items = [{"source": first, "latest_thread": [first, second]},
             {"source": second, "latest_thread": [first, second]},
             {"source": changed, "latest_thread": [changed, second]}]
    before = copy.deepcopy(items)
    packed = classification_payload(CONFIG["account_email"], True, items)
    assert len(packed["messages"]) == 3
    for original, item in zip(items, packed["items"]):
        assert item["source_id"] == original["source"]["id"]
        assert packed["messages"][item["source_ref"]] == original["source"]
        assert [packed["messages"][ref] for ref in item["latest_thread_refs"]] == original["latest_thread"]
    assert json.dumps(packed).count('COMPLETE_BODY_ONE') == 1
    assert items == before


def test_batch_limit_counts_unique_full_contents_instead_of_repeated_thread_copies(tmp_path):
    obj = cached_model(tmp_path)
    thread = [{"id": str(i), "body": str(i) + "x" * 12000} for i in range(7)]
    items = [{"source": source, "latest_thread": thread} for source in thread]
    result = obj.classify_many(items, True)
    assert set(result) == {source["id"] for source in thread}
    assert len(obj.calls) == 1
    assert all("x" * 100 not in p.read_text(encoding='utf-8') for p in obj.runtime.rglob('*.json'))


def test_compact_classification_still_rejects_omitted_mail_decisions(tmp_path):
    obj = cached_model(tmp_path)
    obj.ask = lambda *args, **kwargs: {"decisions": []}
    with pytest.raises(ValueError, match="没有完整覆盖"):
        obj.classify_many([{"source": {"id": "one", "body": "Full"}, "latest_thread": []}], True)
    assert not list(obj.runtime.glob('decision-cache/*.json'))


def test_bulk_identity_matching_keeps_each_request_distinct_and_shares_single_call(tmp_path):
    obj = cached_model(tmp_path)
    requests = [{"action_id": "one", "action": {"canonical_action": "Submit poster", "source": {"thread_id": "same"}}},
                {"action_id": "two", "action": {"canonical_action": "Provide new samples", "source": {"thread_id": "same"}}}]
    candidates = [{"id": "existing", "action": {"canonical_action": "Submit poster"}}]
    calls = []
    def ask(instruction, data, schema, purpose):
        calls.append(data)
        assert purpose == 'dedupe'
        return {'matches': [{'action_id': 'one', 'id': 'existing'}, {'action_id': 'two', 'id': ''}]}
    obj.ask = ask
    assert obj.match_many(requests, candidates) == {'one': 'existing', 'two': ''}
    assert obj.match_many(requests, candidates) == {'one': 'existing', 'two': ''}
    assert len(calls) == 1 and calls[0]['candidates'] == candidates
    assert obj.match(requests[0]['action'], candidates) == 'existing'


@pytest.mark.parametrize('matches', [[{'action_id': 'one', 'id': ''}],
    [{'action_id': 'one', 'id': 'invented'}, {'action_id': 'two', 'id': ''}]])
def test_invalid_bulk_identity_result_is_never_cached(tmp_path, matches):
    obj = cached_model(tmp_path)
    obj.ask = lambda *args, **kwargs: {'matches': matches}
    with pytest.raises(ValueError):
        obj.match_many([{'action_id': ident, 'action': {}} for ident in ('one', 'two')], [{'id': 'actual'}])
    assert not list(obj.runtime.glob('decision-cache/*.json'))


def test_task_identity_alias_reuses_only_unchanged_verified_source_action_and_thread(tmp_path):
    incoming = action("")
    incoming["source"] = {"message_id": "one", "thread_id": "thread1", "gmail_url": "https://mail.google.com/",
                          "from": "person@example.com", "subject": "Please submit"}
    state = initial()
    state["google_tasks"]["items"]["old-key"] = {"task_id": "deleted-or-completed", "action": action(""), "owner": "program"}
    state["google_tasks"]["pending_undated_tasks"] = [{"key": key_for(incoming), "action": incoming}]
    judge = FakeModel()
    calls = []
    judge.match = lambda a, candidates: calls.append(a) or 'old-key'
    obj, api = engine(tmp_path, state, model=judge)
    obj.state = state
    obj.thread_versions = {"thread1": "version-one"}
    updates = []
    obj.progress = updates.append
    assert obj.sync_tasks(api, NOW)
    saved = read_json(obj.state_path)
    assert not saved["google_tasks"]["pending_undated_tasks"]
    assert len(saved["google_tasks"]["action_aliases"]) == 1
    saved["google_tasks"]["items"]["new-unrelated-record"] = {"task_id": "another"}
    saved["google_tasks"]["pending_undated_tasks"] = [{"key": key_for(incoming), "action": incoming}]
    obj.state = saved
    assert obj.sync_tasks(api, NOW)
    assert len(calls) == 1 and not api.task_writes
    assert updates[-1] == "Google Tasks 已核对 1/1 项"
    # A changed conversation must be judged again, even for the same original source/action.
    obj.thread_versions["thread1"] = "version-two"
    obj.state["google_tasks"]["pending_undated_tasks"] = [{"key": key_for(incoming), "action": incoming}]
    assert obj.sync_tasks(api, NOW)
    assert len(calls) == 2
    # A distinct new request in the same thread is not covered by the previous alias.
    different = {**incoming, "canonical_action": "提供新的实验资料", "context": "这是新的不同请求"}
    obj.state["google_tasks"]["pending_undated_tasks"] = [{"key": key_for(different), "action": different}]
    assert obj.sync_tasks(api, NOW)
    assert len(calls) == 3 and calls[-1]["canonical_action"] == different["canonical_action"]


def test_missing_alias_target_requires_new_identity_judgment(tmp_path):
    source = {"message_id": "one", "thread_id": "t1"}
    incoming = {**action(""), "source": source}
    alias = digest({"action": incoming, "thread_version": None})
    state = initial()
    state["google_tasks"].update(action_aliases={alias: "missing"},
        pending_undated_tasks=[{"key": key_for(incoming), "action": incoming}],
        items={"actual": {"task_id": "task-id"}})
    judge = FakeModel()
    calls = []
    judge.match = lambda a, candidates: calls.append(candidates) or 'actual'
    obj, api = engine(tmp_path, state, model=judge)
    obj.state = state
    assert obj.sync_tasks(api, NOW)
    assert len(calls) == 1 and state["google_tasks"]["action_aliases"][alias] == 'actual'


def test_widest_mail_window_is_fetched_once_for_all_contained_branches(tmp_path):
    api = FakeGoogle([message()])
    windows = []
    received = api.received
    api.received = lambda start, end: windows.append((start, end)) or received(start, end)
    obj, api = engine(tmp_path, api=api)
    assert obj.run(now=NOW)["status"] == 'complete'
    assert len(windows) == 1


def test_partial_catchup_retains_only_failed_range_and_retry_does_not_reclassify_successes(tmp_path):
    value, state = configured(tmp_path)
    judge = ResearchModel(fail=True)
    api = FakeGoogle([mail()])
    from engine import Engine
    obj = Engine(value, lambda: api, judge, tmp_path / 'runtime')
    result = obj.run(now=LITERATURE_NOW)
    assert result['status'] == 'partial'
    saved = read_json(obj.state_path)
    pending = saved['pending_catchup']
    assert pending['branches'] == ['literature'] and set(pending['ranges']) == {'literature'}
    assert set(pending['completed_branches']) == {'star_check', 'daily_scan'}
    before = copy.deepcopy((saved['star_check'], saved['daily_scan']))
    judge.fail = False
    assert obj.run(now=LITERATURE_NOW, approve=True)['status'] == 'complete'
    saved = read_json(obj.state_path)
    assert (saved['star_check'], saved['daily_scan']) == before
    assert len(judge.calls) == 1 and saved['pending_catchup'] is None


def test_repeated_link_contexts_are_replaced_by_exact_spans_without_losing_text():
    body = 'FULL_TEXT_START\n' + ('Research content\n' * 4500) + '\nFULL_TEXT_END'
    links = [{'id': str(i), 'url': f'https://nature.com/articles/{i}', 'anchor': 'Title',
              'context': body[2000:4000]} for i in range(100)]
    links.append({'id': 'mail_only', 'url': '', 'anchor': 'No article link', 'context': body})
    source = {'message_id': 'one', 'family': 'Nature 系列', 'subject': 'Journal', 'body': body, 'links': links}
    assert len(json.dumps(source)) > 220000
    parts = newsletter_parts(source)
    assert len(parts) == 1 and parts[0][0]['body'] == body
    for original, packed in zip(links, parts[0][0]['links']):
        start, end = packed['context_range']
        assert body[start:end] == original['context']


def test_long_mail_preserves_all_text_and_retries_only_unfinished_segments(tmp_path):
    title_two = 'Genetically encoded fluorescent sensors for steroid hormone dynamics'
    body = TITLE + '\n' + 'PRIVATE_BODY_SENTINEL\n' + 'x' * 550000 + '\n' + title_two
    source = mail(text=body)
    from literature import newsletter
    raw = newsletter(source)
    parts = newsletter_parts(raw)
    covered = bytearray(len(body))
    for payload, validation in parts:
        span = payload['segment']
        assert payload['body'] == body[span['from']:span['to']]
        assert len(json.dumps(payload, ensure_ascii=False)) <= 220000
        covered[span['from']:span['to']] = b'1' * (span['to'] - span['from'])
    assert 0 not in covered and len(parts) > 1
    value, state = configured(tmp_path)
    class SegmentedModel(ResearchModel):
        def __init__(self):
            super().__init__()
            self.segments = []
            self.fail_second = True
        def ask(self, instruction, data, schema, purpose):
            self.segments.append(data['segment']['from'])
            if self.fail_second and len(self.segments) == 2:
                raise RuntimeError('Test segment interruption')
            return {'articles': [{'link_id': 'mail_only', 'title': title, 'journal': '', 'summary': '仅据标题整理。',
                'relevance': '激素检测相关。', 'topics': [TOPICS[1]], 'priority': 2, 'basis': '邮件标题'}
                for title in (TITLE, title_two) if title in data['body']]}
    judge = SegmentedModel()
    from engine import Engine
    obj = Engine(value, lambda: FakeGoogle([source]), judge, tmp_path / 'runtime')
    assert obj.run(now=LITERATURE_NOW, literature_manual=True)['status'] == 'partial'
    failed = read_json(obj.state_path)
    assert len(failed['literature']['segment_decisions'][source['id']]) == 1
    assert 'PRIVATE_BODY_SENTINEL' not in Path(obj.state_path).read_text(encoding='utf-8')
    assert not failed['literature'].get('successful_scan_through')
    judge.fail_second = False
    assert obj.run(now=LITERATURE_NOW, approve=True)['status'] == 'complete'
    saved = read_json(obj.state_path)
    assert judge.segments.count(parts[0][0]['segment']['from']) == 1
    assert {a['title'] for a in saved['literature']['articles'].values()} == {TITLE, title_two}
    assert saved['pending_catchup'] is None and not saved['literature']['segment_decisions']
    assert len(saved['literature']['digests']) == 1
