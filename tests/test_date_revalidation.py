import copy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from classifier import ACTION_PROPERTIES, Classifier, validate_revalidation
from maintenance import resolve_date, thread_version
from storage import read_json, write_json
from test_behavior import CONFIG, FakeGoogle, FakeModel, initial, message, action, make_event, event_snapshot, digest, NOW
from test_workspace import date_question


@pytest.fixture
def setup(tmp_path):
    value = {**CONFIG, "state_file": str(tmp_path / "state.json")}
    write_json(value["state_file"], initial())
    old = [message()]
    key = date_question(value, old)
    class SingleThreadGoogle(FakeGoogle):
        def received(self, *args):
            raise AssertionError("A single confirmation must not scan the mailbox")
        def default_tasks(self):
            raise AssertionError("A single confirmation must not scan Tasks")
        def add_star(self, *args):
            raise AssertionError("A single confirmation must not change stars")
    api = SingleThreadGoogle(old + [message("new")])
    model = FakeModel()
    calls = []
    def revalidate(previous, latest):
        calls.append(copy.deepcopy((previous, latest)))
        return {"outcome": "unchanged", "same_action": True, "reason": "新增回复仅为致谢，行动和日期条件未变化。",
                "evidence_ids": ["new"], "action": {k: previous[k] for k in ACTION_PROPERTIES}}
    model.revalidate_action = revalidate
    return value, api, model, calls, key, tmp_path / "runtime"


def test_unrelated_reply_allows_confirmation_in_same_operation_without_full_scan(setup):
    value, api, model, calls, key, runtime = setup
    result = resolve_date(value, api, model, runtime, key, "2099-10-11")
    assert result["status"] == "complete" and len(api.events_written) == 1
    assert len(calls) == 1 and [m["id"] for m in calls[0][1]] == ["received1", "new"]
    state = read_json(value["state_file"])
    assert not state["pending_date_questions"]
    assert state["date_resolutions"][key]["thread_version"] == thread_version({"messages": api.messages})
    assert state["daily_scan"]["last_full_successful_scan_at"] is None
    assert state["star_check"] == initial()["star_check"]


def test_single_refresh_reuses_verified_version_without_repeated_model_call(setup):
    value, api, model, calls, key, runtime = setup
    assert resolve_date(value, api, model, runtime, key, refresh=True)["status"] == "complete"
    assert not api.events_written
    version = read_json(value["state_file"])["pending_date_questions"][0]["thread_version"]
    resolve_date(value, api, model, runtime, key, "2099-10-11", expected_version=version)
    assert len(calls) == 1 and len(api.events_written) == 1


def test_unchanged_thread_needs_no_model_and_leaves_other_questions_alone(setup):
    value, api, model, calls, key, runtime = setup
    api.messages = api.messages[:1]
    state = read_json(value["state_file"])
    other = {**copy.deepcopy(state["pending_date_questions"][0]), "key": "b" * 64,
             "source": {"message_id": "other", "thread_id": "other-thread"}}
    state["pending_date_questions"].append(other)
    write_json(value["state_file"], state)
    resolve_date(value, api, model, runtime, key, "2099-10-11")
    assert not calls and read_json(value["state_file"])["pending_date_questions"] == [other]


def test_model_failure_preserves_question_and_successful_scan_progress(setup):
    value, api, model, calls, key, runtime = setup
    def fail(*args):
        raise RuntimeError("智能判断超时，稍后可重试")
    model.revalidate_action = fail
    before = read_json(value["state_file"])
    with pytest.raises(RuntimeError, match="超时"):
        resolve_date(value, api, model, runtime, key, "2099-10-11")
    assert read_json(value["state_file"]) == before and not api.events_written


@pytest.mark.parametrize("outcome", ["completed", "cancelled"])
def test_finished_action_is_removed_without_creating_old_deadline(setup, outcome):
    value, api, model, calls, key, runtime = setup
    model.revalidate_action = lambda previous, latest: {"outcome": outcome, "same_action": True,
        "reason": "最新邮件明确确认行动状态。", "evidence_ids": ["new"],
        "action": {**{k: previous[k] for k in ACTION_PROPERTIES}, "status": outcome}}
    result = resolve_date(value, api, model, runtime, key, "2099-10-11")
    assert result["status"] == "complete" and not api.events_written
    state = read_json(value["state_file"])
    assert not state["pending_date_questions"]
    assert state["date_resolutions"][key]["action_status"] == outcome


@pytest.mark.parametrize("protected", [False, True])
def test_cancellation_preserves_existing_calendar_protection_and_verifies_reminder_change(setup, protected):
    value, api, model, calls, key, runtime = setup
    state = read_json(value["state_file"])
    question = state["pending_date_questions"][0]
    current = {**make_event(action(), question["source"], key, NOW, CONFIG["timezone"]), "etag": "old"}
    api.events_written["existing"] = current
    patches = []
    def patch(ident, body, etag):
        patches.append((ident, body, etag))
        api.events_written[ident] = {**api.events_written[ident], **body, "etag": "new"}
    api.patch_event = patch
    record = {"event_id": "existing", "owner": "program", "snapshot_hash": digest(event_snapshot(current)), "write_status": "verified"}
    if protected:
        record["protected_by_user"] = "modified"
    state["calendar_sync"]["items"][key] = record
    write_json(value["state_file"], state)
    model.revalidate_action = lambda previous, latest: {"outcome": "cancelled", "same_action": True,
        "reason": "最新邮件明确取消原行动。", "evidence_ids": ["new"],
        "action": {**{k: previous[k] for k in ACTION_PROPERTIES}, "status": "cancelled"}}
    resolve_date(value, api, model, runtime, key, "2099-10-11")
    saved = read_json(value["state_file"])
    assert len(api.events_written) == 1 and not saved["pending_date_questions"]
    if protected:
        assert not patches and saved["calendar_sync"]["items"][key] == record
    else:
        assert len(patches) == 1 and api.events_written["existing"]["reminders"]["overrides"] == []
        assert saved["calendar_sync"]["items"][key]["action_status"] == "cancelled"
        assert saved["calendar_sync"]["items"][key]["snapshot_hash"] == digest(event_snapshot(api.events_written["existing"]))


def test_changed_action_requires_new_click_then_confirms_without_new_classification(setup):
    value, api, model, calls, key, runtime = setup
    def changed(previous, latest):
        calls.append(True)
        return {"outcome": "changed", "same_action": True, "reason": "期限推迟到10月12日。",
            "evidence_ids": ["new"], "action": {**{k: previous[k] for k in ACTION_PROPERTIES},
            "deadline": "2099-10-12", "deadline_original": "改为10月12日", "status": "active", "date_question": ""}}
    model.revalidate_action = changed
    result = resolve_date(value, api, model, runtime, key, "2099-10-11")
    assert result["status"] == "needs_confirmation" and not api.events_written
    question = read_json(value["state_file"])["pending_date_questions"][0]
    assert question["action"]["deadline"] == "2099-10-12" and "最新期限" in question["question"]
    resolve_date(value, api, model, runtime, key, "2099-10-12", expected_version=question["thread_version"])
    assert len(calls) == 1
    assert next(iter(api.events_written.values()))["start"] == {"date": "2099-10-12"}


def test_unmatched_request_retains_original_action_and_requires_review(setup):
    value, api, model, calls, key, runtime = setup
    previous = read_json(value["state_file"])["pending_date_questions"][0]["action"]
    model.revalidate_action = lambda old, latest: {"outcome": "uncertain", "same_action": False,
        "reason": "无法确认新请求是否属于这项行动。", "evidence_ids": ["new"],
        "action": {**{k: old[k] for k in ACTION_PROPERTIES}, "title": "另一个请求"}}
    assert resolve_date(value, api, model, runtime, key, "2099-10-11")["status"] == "needs_confirmation"
    assert read_json(value["state_file"])["pending_date_questions"][0]["action"] == previous
    assert not api.events_written


def test_attachment_failure_leaves_targeted_review_instead_of_silent_confirmation(setup):
    value, api, model, calls, key, runtime = setup
    api.messages[-1]["payload"]["parts"] = [{"filename": "important.bin", "mimeType": "application/octet-stream", "body": {"data": "YQ"}}]
    result = resolve_date(value, api, model, runtime, key, "2099-10-11")
    assert result["status"] == "needs_confirmation" and not api.events_written
    state = read_json(value["state_file"])
    assert "附件无法读取" in state["pending_date_questions"][0]["question"]


def test_new_message_during_model_check_never_uses_stale_confirmation(setup):
    value, api, model, calls, key, runtime = setup
    original = model.revalidate_action
    def racing(previous, latest):
        output = original(previous, latest)
        api.messages.append(message("arrived-during-analysis"))
        return output
    model.revalidate_action = racing
    old = read_json(value["state_file"])["pending_date_questions"][0]["thread_version"]
    result = resolve_date(value, api, model, runtime, key, "2099-10-11")
    assert result["status"] == "needs_confirmation" and "无需完整检查" in result["notices"][0]
    assert not api.events_written
    assert read_json(value["state_file"])["pending_date_questions"][0]["thread_version"] == old


def test_stale_ui_does_not_apply_date_to_changed_question(setup):
    value, api, model, calls, key, runtime = setup
    result = resolve_date(value, api, model, runtime, key, "2099-10-11", expected_version="stale")
    assert result["status"] == "needs_confirmation" and api.reads == 0 and not calls


def test_catchup_gate_still_precedes_every_single_item_mail_read(setup):
    value, api, model, calls, key, runtime = setup
    state = read_json(value["state_file"])
    state["pending_catchup"] = {"status": "awaiting_confirmation"}
    write_json(value["state_file"], state)
    with pytest.raises(RuntimeError, match="漏跑补查"):
        resolve_date(value, api, model, runtime, key, refresh=True)
    assert api.reads == 0 and not calls


def test_existing_user_calendar_protection_remains_after_unrelated_reply(setup):
    value, api, model, calls, key, runtime = setup
    state = read_json(value["state_file"])
    protected = {"event_id": "user-event", "owner": "program", "protected_by_user": "modified", "write_status": "verified"}
    state["calendar_sync"]["items"][key] = protected
    write_json(value["state_file"], state)
    resolve_date(value, api, model, runtime, key, "2099-10-11")
    assert read_json(value["state_file"])["calendar_sync"]["items"][key] == protected
    assert not api.events_written


@pytest.mark.parametrize("mutation", ["fabricated_evidence", "unchanged_with_changed_date", "unrelated_completed"])
def test_invalid_revalidation_cannot_write_or_advance_question(setup, mutation):
    value, api, model, calls, key, runtime = setup
    original = model.revalidate_action
    def bad(previous, latest):
        result = original(previous, latest)
        if mutation == "fabricated_evidence":
            result["evidence_ids"] = ["unknown"]
        elif mutation == "unchanged_with_changed_date":
            result["action"]["deadline"] = "2099-10-12"
        else:
            result.update(outcome="completed", same_action=False)
            result["action"]["status"] = "completed"
        return result
    model.revalidate_action = bad
    old = read_json(value["state_file"])
    with pytest.raises(ValueError):
        resolve_date(value, api, model, runtime, key, "2099-10-11")
    assert read_json(value["state_file"]) == old and not api.events_written


def test_revalidation_cache_omits_full_body_and_validates_before_reuse(tmp_path):
    model = Classifier.__new__(Classifier)
    model.runtime, model.rules, model.config = tmp_path, "rules", CONFIG
    calls = []
    def ask(instruction, data, schema, purpose):
        calls.append(data)
        return {"outcome": "unchanged", "same_action": True, "reason": "仅致谢", "evidence_ids": ["m1"], "action": data["previous_action"]}
    model.ask = ask
    from test_behavior import action
    messages = [{"id": "m1", "body": "PRIVATE_FULL_BODY_123", "labels": ["UNREAD"]}]
    model.revalidate_action(action(), messages)
    messages[0]["labels"] = []
    model.revalidate_action(action(), messages)
    assert len(calls) == 1
    assert all("PRIVATE_FULL_BODY_123" not in p.read_text(encoding="utf-8") for p in tmp_path.rglob("*.json"))
