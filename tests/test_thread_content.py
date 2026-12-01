import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from thread_content import thread_version
from maintenance import resolve_date
from engine import Engine, digest, key_for
from storage import read_json, write_json
from test_behavior import CONFIG, FakeGoogle, FakeModel, initial, message, NOW
from test_workspace import date_question


def attachment_message():
    msg = message()
    msg["payload"]["parts"] = [{"partId": "1", "filename": "requirements.bin",
        "mimeType": "application/octet-stream", "body": {"attachmentId": "fetch-handle-A", "size": 123}}]
    return msg


def test_fetch_handle_order_and_labels_are_not_content_updates():
    original = attachment_message()
    later = copy.deepcopy(original)
    later["payload"]["parts"][0]["body"]["attachmentId"] = "fetch-handle-B"
    later["payload"]["headers"].reverse()
    later["payload"]["headers"][0]["name"] = later["payload"]["headers"][0]["name"].lower()
    later["labelIds"] = ["STARRED"]
    later["historyId"] = "changed-label-history"
    assert thread_version({"messages": [original]}) == thread_version({"messages": [later]})
    assert thread_version({"messages": [original, message("second")]}) == thread_version({"messages": [message("second"), later]})


@pytest.mark.parametrize("field", ["body", "filename", "size", "new_message", "removed_message", "subject"])
def test_meaningful_content_changes_still_invalidate(field):
    original = {"messages": [attachment_message(), message("second")]}
    later = copy.deepcopy(original)
    payload = later["messages"][0]["payload"]
    if field == "body":
        payload["body"]["data"] = "bmV3IGRlYWRsaW5l"
    elif field == "filename":
        payload["parts"][0]["filename"] = "different.bin"
    elif field == "size":
        payload["parts"][0]["body"]["size"] += 1
    elif field == "new_message":
        later["messages"].append(message("new"))
    elif field == "removed_message":
        later["messages"].pop()
    else:
        next(h for h in payload["headers"] if h["name"] == "Subject")["value"] = "Changed subject"
    assert thread_version(original) != thread_version(later)


class ChangingHandlesGoogle(FakeGoogle):
    def thread(self, ident):
        value = copy.deepcopy(super().thread(ident))
        value["messages"][0]["payload"]["parts"][0]["body"]["attachmentId"] = "temporary-handle-" + str(self.reads)
        return value


def setup(tmp_path, legacy=False):
    cfg = {**CONFIG, "state_file": str(tmp_path / "state.json")}
    write_json(cfg["state_file"], initial())
    api = ChangingHandlesGoogle([attachment_message()])
    key = date_question(cfg, api.messages)
    if legacy:
        state = read_json(cfg["state_file"])
        state["pending_date_questions"][0]["thread_version"] = digest([
            {k: m.get(k) for k in ("id", "internalDate", "payload")} for m in api.messages])
        write_json(cfg["state_file"], state)
    return cfg, api, key


def test_repeated_refresh_with_changing_attachment_handle_never_calls_model(tmp_path):
    cfg, api, key = setup(tmp_path)
    model = FakeModel()
    model.revalidate_action = lambda *args: pytest.fail("Transient attachment handle must not trigger semantic analysis")
    progress = []
    for _ in range(3):
        assert resolve_date(cfg, api, model, tmp_path, key, refresh=True, progress=progress.append)["status"] == "complete"
    assert not api.events_written
    assert not any("差异" in text or "新内容" in text for text in progress)


def test_ignore_legacy_question_does_not_analyze_or_read_attachments(tmp_path):
    cfg, api, key = setup(tmp_path, legacy=True)
    model = FakeModel()
    model.revalidate_action = lambda *args: pytest.fail("Ignore must not ask a model to approve the local choice")
    api.call = lambda *args, **kwargs: pytest.fail("Ignore must not fetch attachments")
    original_version = read_json(cfg["state_file"])["pending_date_questions"][0]["thread_version"]
    api.thread = lambda *args: pytest.fail("Ignore must not read Gmail")
    assert resolve_date(cfg, api, model, tmp_path, key, dismiss=True)["status"] == "complete"
    state = read_json(cfg["state_file"])
    assert not state["pending_date_questions"]
    assert state["date_resolutions"][key]["thread_version"] == original_version
    assert not api.events_written and not api.task_writes and not api.stars


def test_legacy_revalidation_migrates_once_and_does_not_report_new_mail(tmp_path):
    cfg, api, key = setup(tmp_path, legacy=True)
    model = FakeModel()
    calls, progress = [], []
    def classify(previous, latest):
        from classifier import ACTION_PROPERTIES
        calls.append(True)
        return {"outcome": "unchanged", "same_action": True, "reason": "行动未变化。",
                "evidence_ids": ["received1"], "action": {k: previous[k] for k in ACTION_PROPERTIES}}
    model.revalidate_action = classify
    first = resolve_date(cfg, api, model, tmp_path, key, refresh=True, progress=progress.append)
    # The unsupported attachment is explicitly left for manual review, but the stable version is still saved.
    assert first["status"] == "needs_confirmation"
    assert "校准会话版本" in progress[-1] and not any("新内容" in x for x in progress)
    assert resolve_date(cfg, api, model, tmp_path, key, refresh=True)["status"] == "complete"
    assert len(calls) == 1


def test_dismissed_item_stays_dismissed_on_daily_scan_despite_changing_handles(tmp_path):
    cfg, api, key = setup(tmp_path)
    state = read_json(cfg["state_file"])
    pending = state["pending_date_questions"][0]
    key = pending["key"] = key_for(pending["action"])
    write_json(cfg["state_file"], state)
    resolve_date(cfg, api, FakeModel(), tmp_path, key, dismiss=True)
    engine = Engine(cfg, lambda: api, FakeModel(), tmp_path)
    engine.state = read_json(cfg["state_file"])
    engine.thread_versions = {"thread1": thread_version(api.thread("thread1"))}
    raw = {k: v for k, v in pending["action"].items() if k != "source"}
    engine.process_daily(api, api.messages, {"received1": {"actions": [raw]}}, NOW)
    assert not engine.state["pending_date_questions"] and not api.events_written
