import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from storage import SecretStore
from work_chat import WorkChat

ACCOUNT = 'history-test@example.com'


class Model:
    def __init__(self):
        self.payloads = []

    def ask(self, instruction, data, schema, purpose):
        assert purpose == 'chat'
        self.payloads.append(copy.deepcopy(data))
        return {'answer':'示例回复：先确认研究计划。'}


def test_encrypted_history_restores_current_chat_and_references_previous_turn(tmp_path):
    path = tmp_path / 'history.bin'
    chat = WorkChat(Model(), path, ACCOUNT)
    chat.answer('请记住 HISTORY_PRIVATE_MARKER_773 和计划 A。')
    assert b'HISTORY_PRIVATE_MARKER_773' not in path.read_bytes()
    model = Model()
    restored = WorkChat(model, path, ACCOUNT)
    assert restored.messages == chat.messages
    assert restored.history_info()['current_id'] == chat.history_info()['current_id']
    restored.answer('之前的计划是什么？')
    assert model.payloads[-1]['history'] == chat.messages
    assert model.payloads[-1]['history_reference'] == {'included':2, 'total':2}
    assert len(WorkChat(Model(), path, ACCOUNT).messages) == 4


def test_new_chat_archives_and_selection_restores_after_restart(tmp_path):
    path = tmp_path / 'history.bin'
    chat = WorkChat(Model(), path, ACCOUNT)
    chat.answer('讨论激素研究。')
    first = chat.history_info()['current_id']
    chat.context = {'agenda':{'raw':'OLD_SOURCE_DATA'}}
    chat.clear()
    assert not chat.messages and not chat.context
    assert len(chat.history_info()['conversations']) == 1
    assert WorkChat(Model(), path, ACCOUNT).messages == []
    chat.answer('草拟会议回复。')
    assert len(chat.history_info()['conversations']) == 2
    chat.context = {'selected_mail_threads':[{'body':'OLD_SOURCE_DATA'}]}
    chat.select(first)
    assert chat.messages[0]['content'] == '讨论激素研究。' and not chat.context
    restored = WorkChat(Model(), path, ACCOUNT)
    assert restored.messages == chat.messages and restored.history_info()['current_id'] == first


def test_loaded_source_body_is_not_written_to_history(tmp_path):
    path = tmp_path / 'history.bin'
    chat = WorkChat(Model(), path, ACCOUNT)
    chat.context = {'selected_mail_threads':[{'body':'RAW_MAIL_SENTINEL_91'}],
                    'agenda':{'notes':'RAW_CALENDAR_SENTINEL_92'}}
    chat.answer('概括下一步。')
    stored = SecretStore(path).load()
    assert 'RAW_MAIL_SENTINEL_91' not in str(stored) and 'RAW_CALENDAR_SENTINEL_92' not in str(stored)
    assert WorkChat(Model(), path, ACCOUNT).context == {}


@pytest.mark.parametrize('invalid', ['corrupt', 'wrong_account'])
def test_unreadable_or_different_account_archive_is_preserved(tmp_path, invalid):
    path = tmp_path / 'history.bin'
    if invalid == 'corrupt':
        path.write_bytes(b'not-a-valid-encrypted-history')
    else:
        WorkChat(Model(), path, 'other@example.com').answer('另一个账号的历史。')
    before = path.read_bytes()
    chat = WorkChat(Model(), path, ACCOUNT)
    assert chat.error and not chat.messages
    chat.answer('本次不会覆盖旧文件。')
    chat.clear()
    assert path.read_bytes() == before and chat.error


def test_model_failure_does_not_overwrite_previous_history(tmp_path):
    path = tmp_path / 'history.bin'
    model = Model()
    chat = WorkChat(model, path, ACCOUNT)
    chat.answer('第一条。')
    before = path.read_bytes()
    def fail(*args, **kwargs):
        raise RuntimeError('model unavailable')
    model.ask = fail
    with pytest.raises(RuntimeError):
        chat.answer('没有完成的请求。')
    assert path.read_bytes() == before and len(chat.messages) == 2


def test_history_selection_and_invalid_request_do_not_call_model(tmp_path):
    model = Model()
    chat = WorkChat(model, tmp_path / 'history.bin', ACCOUNT)
    chat.answer('第一段。')
    ident = chat.history_info()['current_id']
    chat.clear()
    chat.select(ident)
    with pytest.raises(RuntimeError):
        chat.select('unknown')
    with pytest.raises(RuntimeError):
        chat.answer('')
    assert len(model.payloads) == 1


def test_long_history_keeps_old_relevant_turn_and_recent_turns():
    chat = WorkChat(Model())
    for index in range(40):
        subject = 'corticosterone experiment protocol' if index == 2 else f'other topic {index}'
        chat.messages.extend([{'role':'user', 'content':subject+' x'*100},
                              {'role':'assistant', 'content':f'answer {index} '+'y'*200}])
    selected = chat.history_for_question('What was the corticosterone protocol?', budget=4800)
    assert any('corticosterone' in message['content'] for message in selected)
    assert any('answer 39' in message['content'] for message in selected)
    assert sum(len(message['content']) for message in selected) <= 4800
    assert len(selected) < len(chat.messages)


def test_failed_save_reports_warning_and_can_retry(tmp_path, monkeypatch):
    chat = WorkChat(Model(), tmp_path / 'history.bin', ACCOUNT)
    save = chat.store.save
    def fail(value):
        raise OSError('disk unavailable')
    monkeypatch.setattr(chat.store, 'save', fail)
    chat.answer('记录暂留内存。')
    assert len(chat.messages) == 2 and chat.history_info()['error']
    monkeypatch.setattr(chat.store, 'save', save)
    chat.persist()
    assert not chat.error and WorkChat(Model(), tmp_path / 'history.bin', ACCOUNT).messages == chat.messages


def test_migrating_current_old_chat_is_idempotent(tmp_path):
    path = tmp_path / 'history.bin'
    chat = WorkChat(Model(), path, ACCOUNT)
    messages = [{'role':'user', 'content':'已有对话。'}, {'role':'assistant','content':'已有回复。'}]
    chat.import_messages(messages)
    chat.import_messages(messages)
    assert len(chat.history_info()['conversations']) == 1
    assert WorkChat(Model(), path, ACCOUNT).messages == messages
