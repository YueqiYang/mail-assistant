import base64
import copy
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import Engine, make_event, verify_event, key_for, event_snapshot, digest
from google_api import Google
from schedule import due_plan, parse
from storage import SecretStore, read_json, write_json, run_lock

NOW = parse("2026-10-07T09:00:05+08:00")
CONFIG = {"account_email": "user@example.com", "timezone": "Asia/Shanghai",
          "email_check_times": ["09:00", "14:00", "20:00"], "daily_todo_scan_time": "09:00",
          "schedule_effective_at": "2026-10-06T22:00:00+08:00", "handover_completed": True,
          "scheduler_enabled": True, "star_overlap_minutes": 30, "daily_overlap_hours": 48,
          "initial_daily_lookback_days": 7}


def initial():
    return {"stars_enabled_at": "2026-10-06T08:36:57Z", "first_daily_due_at": "2026-10-07T09:00:00+08:00",
            "star_check": {"successful_scan_through": "2026-10-06T14:29:13Z", "decisions": {}, "pending_write_attempts": {}, "connection_failure": None},
            "daily_scan": {"last_full_successful_scan_at": None, "unfinished_range": None},
            "calendar_sync": {"items": {}, "pending": []},
            "google_tasks": {"items": {}, "pending_undated_tasks": [], "availability": {"status": "unavailable"}},
            "pending_catchup": None, "catchup_decisions": [], "reported_items": {}, "pending_date_questions": []}


def message(ident="received1", labels=None):
    return {"id": ident, "threadId": "thread1", "internalDate": str(int(NOW.timestamp() * 1000)),
            "labelIds": labels or ["UNREAD", "INBOX"], "payload": {"mimeType": "text/plain", "headers": [
                {"name": "From", "value": "person@example.com"}, {"name": "Subject", "value": "Please confirm"},
                {"name": "To", "value": CONFIG["account_email"]}],
                "body": {"data": base64.urlsafe_b64encode(b"Please confirm. Deadline October 11.").decode()}}}


class FakeModel:
    def __init__(self, actions=None):
        self.actions = actions or []
        self.calls = []

    def logged_in(self):
        return True

    def classify_many(self, items, daily):
        self.calls.append(items)
        return {item["source"]["id"]: {"needs_reply": True, "reason": "需要本人确认", "actions": self.actions if daily else []} for item in items}

    def classify(self, source, thread, daily):
        return {"needs_reply": True, "reason": "需要本人确认", "actions": self.actions}

    def match(self, action, candidates):
        return ""


class FakeGoogle:
    def __init__(self, messages=None, tasks_fail=False, uncertain_star=False):
        self.messages = messages or []
        self.reads = 0
        self.stars = []
        self.labels = {m["id"]: list(m["labelIds"]) for m in self.messages}
        self.tasks_fail = tasks_fail
        self.uncertain_star = uncertain_star
        self.events_written = {}
        self.task_writes = []

    def profile(self):
        self.reads += 1
        return {"emailAddress": CONFIG["account_email"]}

    def received(self, start, end):
        self.reads += 1
        return self.messages

    def thread(self, ident):
        self.reads += 1
        return {"messages": self.messages}

    def add_star(self, ident):
        self.stars.append(ident)
        if self.uncertain_star:
            raise RuntimeError("unknown write outcome")
        self.labels[ident].append("STARRED")

    def message_labels(self, ident):
        return self.labels[ident]

    def default_tasks(self):
        if self.tasks_fail:
            raise RuntimeError("Tasks unavailable")
        return "default-list"

    def tasks(self, ident):
        return []

    def events(self, start, end):
        return []

    def create_event(self, body):
        self.events_written[body["id"]] = {**body, "etag": "etag1", "htmlLink": "https://calendar.google.com/event/test"}

    def event(self, ident):
        return self.events_written[ident]

    def call(self, service, path, method="GET", body=None, **kwargs):
        if service == "tasks" and method == "POST":
            self.task_writes.append(body)
            return {"id": "created-task", **body}
        if service == "tasks":
            return {"id": "created-task", **self.task_writes[-1]}
        raise AssertionError((service, path, method))


def engine(tmp_path, state=None, api=None, model=None):
    cfg = {**CONFIG, "state_file": str(tmp_path / "state.json")}
    write_json(cfg["state_file"], state or initial())
    api = api or FakeGoogle()
    obj = Engine(cfg, lambda: api, model or FakeModel(), tmp_path / "runtime")
    return obj, api


def action(deadline="2026-10-11"):
    return {"title": "提交墙报", "canonical_action": "提交会议墙报电子版", "organization": "基金会", "project": "秋季会议",
            "context": "在会议系统提交电子版。", "deadline": deadline, "deadline_original": "请于2026年10月11日前提交",
            "timezone": "Asia/Shanghai", "date_question": "", "status": "active"}


def test_normal_overnight_interval_is_not_a_missed_run():
    plan = due_plan(CONFIG, initial(), NOW)
    assert not plan["catchup"]
    assert plan["branches"] == ["star_check", "daily_scan"]


def test_missing_slots_are_merged():
    plan = due_plan(CONFIG, initial(), parse("2026-10-07T20:30:00+08:00"))
    assert plan["catchup"] and len(plan["slots"]) == 3


@pytest.mark.parametrize("manual", [False, True])
def test_pending_confirmation_does_not_read_any_email(tmp_path, manual):
    state = initial()
    state["pending_catchup"] = {"status": "awaiting_confirmation", "branches": ["star_check"]}
    obj, api = engine(tmp_path, state)
    assert obj.run(now=NOW, manual=manual)["status"] == "needs_confirmation"
    assert api.reads == 0


def test_delayed_normal_run_does_not_read_before_confirmation(tmp_path):
    obj, api = engine(tmp_path)
    assert obj.run(now=NOW + timedelta(minutes=5))["status"] == "needs_confirmation"
    assert api.reads == 0


def test_second_run_reports_busy_instead_of_a_file_read_error(tmp_path):
    path = tmp_path / "held.program.lock"
    with run_lock(path):
        with pytest.raises(RuntimeError, match="另一轮邮件检查正在运行"):
            with run_lock(path):
                raise AssertionError("a second check acquired the same lock")
    with run_lock(path):
        pass


def test_skip_does_not_move_successful_mail_cursor(tmp_path):
    state = initial()
    state["pending_catchup"] = {"status": "awaiting_confirmation", "branches": ["star_check"],
        "missed_scheduled_times": [NOW.isoformat()], "range": {"from": NOW.isoformat(), "to": NOW.isoformat()}}
    obj, api = engine(tmp_path, state)
    obj.run(skip=True, now=NOW)
    saved = read_json(obj.state_path)
    assert saved["star_check"]["successful_scan_through"] == state["star_check"]["successful_scan_through"]
    assert saved["pending_catchup"] is None and api.reads == 0


def test_star_once_then_manual_unstar_remains_removed(tmp_path):
    msg = message()
    obj, api = engine(tmp_path, api=FakeGoogle([msg]))
    obj.run(now=NOW)
    assert api.stars == [msg["id"]]
    assert "UNREAD" in api.labels[msg["id"]]
    api.labels[msg["id"]].remove("STARRED")
    obj.state = read_json(obj.state_path)
    obj.process_stars(api, [msg], {})
    assert api.stars == [msg["id"]]
    assert obj.state["star_check"]["decisions"][msg["id"]]["suppressed_by_user"]


def test_original_user_star_is_never_taken_over(tmp_path):
    msg = message(labels=["STARRED", "UNREAD", "INBOX"])
    obj, api = engine(tmp_path, api=FakeGoogle([msg]))
    obj.run(now=NOW)
    assert api.stars == []
    api.labels[msg["id"]].remove("STARRED")
    obj.state = read_json(obj.state_path)
    obj.process_stars(api, [message()], {})
    assert api.stars == []


def test_ambiguous_star_write_is_not_retried_or_marked_successful(tmp_path):
    msg = message()
    obj, api = engine(tmp_path, api=FakeGoogle([msg], uncertain_star=True))
    previous = initial()["star_check"]["successful_scan_through"]
    obj.run(now=NOW)
    assert read_json(obj.state_path)["star_check"]["successful_scan_through"] == previous
    obj.state = read_json(obj.state_path)
    obj.process_stars(api, [msg], {})
    assert api.stars == [msg["id"]]


def test_tasks_failure_preserves_calendar_and_star_success(tmp_path):
    msg = message()
    obj, api = engine(tmp_path, api=FakeGoogle([msg], tasks_fail=True), model=FakeModel([action()]))
    result = obj.run(now=NOW)
    saved = read_json(obj.state_path)
    assert result["status"] == "partial"
    assert api.stars == [msg["id"]] and len(api.events_written) == 1
    assert saved["daily_scan"]["last_calendar_sync_completed_at"]
    assert saved["daily_scan"]["last_full_successful_scan_at"] is None
    assert saved["star_check"]["connection_failure"] is None
    assert not due_plan(CONFIG, saved, parse("2026-10-07T14:00:05+08:00"))["catchup"]


def test_all_day_dates_and_future_reminders():
    source = {"gmail_url": "https://mail.google.com/test", "from": "sender", "subject": "registration", "message_id": "id", "thread_id": "thread"}
    event = make_event(action(), source, "key", NOW, "Asia/Shanghai")
    assert event["start"] == {"date": "2026-10-11"}
    assert event["end"] == {"date": "2026-10-12"}
    assert event["reminders"]["overrides"] == [{"method": "popup", "minutes": 1440}]
    assert event["attendees"] == [] and "conferenceData" not in event
    verify_event(event, event)


def test_exact_deadline_is_fifteen_minutes_and_omits_expired_reminder():
    source = {"gmail_url": "url", "from": "a", "subject": "s", "message_id": "id", "thread_id": "t"}
    event = make_event(action("2026-10-07T10:00:00+08:00"), source, "key", NOW, "Asia/Shanghai")
    assert parse(event["end"]["dateTime"]) - parse(event["start"]["dateTime"]) == timedelta(minutes=15)
    assert event["reminders"]["overrides"] == []


def test_undated_tasks_never_send_due_or_calendar_event(tmp_path):
    msg = message()
    a = action("")
    a["deadline_original"] = ""
    obj, api = engine(tmp_path, api=FakeGoogle([msg]), model=FakeModel([a]))
    obj.run(now=NOW)
    assert api.task_writes and "due" not in api.task_writes[0]
    assert not api.events_written
    saved = read_json(obj.state_path)
    assert not saved["google_tasks"]["pending_undated_tasks"]


def test_task_attempt_marker_survives_rescanning(tmp_path):
    msg = message()
    a = action("")
    state = initial()
    source = {"message_id": msg["id"], "thread_id": msg["threadId"], "from": "sender", "subject": "s", "gmail_url": "url"}
    state["google_tasks"]["pending_undated_tasks"] = [{"key": key_for(a), "action": {**a, "source": source}, "attempted_at": NOW.isoformat()}]
    obj, api = engine(tmp_path, state, FakeGoogle([msg]), FakeModel([a]))
    obj.run(now=NOW)
    assert not api.task_writes
    assert read_json(obj.state_path)["google_tasks"]["pending_undated_tasks"][0]["attempted_at"]


def test_windows_secret_storage_roundtrip(tmp_path):
    store = SecretStore(tmp_path / "secret.bin")
    store.save({"refresh_token": "a-test-value-not-a-real-token", "text": "测试"})
    assert b"a-test-value-not-a-real-token" not in store.path.read_bytes()
    assert store.load()["text"] == "测试"


def test_public_gmail_star_method_adds_only_starred():
    api = object.__new__(Google)
    writes = []
    api.call = lambda *args, **kwargs: writes.append((args, kwargs))
    api.add_star("message-id")
    assert writes == [(("gmail", "/messages/message-id/modify", "POST", {"addLabelIds": ["STARRED"]}), {})]


def test_completed_or_deleted_task_record_prevents_recreation(tmp_path):
    msg = message()
    a = action("")
    state = initial()
    state["google_tasks"]["items"][key_for(a)] = {"task_id": "user-deleted-task", "owner": "program", "source": {"message_id": msg["id"]}}
    obj, api = engine(tmp_path, state, FakeGoogle([msg]), FakeModel([a]))
    obj.run(now=NOW)
    assert not api.task_writes
    assert not read_json(obj.state_path)["google_tasks"]["pending_undated_tasks"]


def test_user_modified_calendar_event_is_preserved(tmp_path):
    msg = message()
    a = action()
    source = {"gmail_url": "url", "from": "person", "subject": "s", "message_id": msg["id"], "thread_id": msg["threadId"]}
    key = key_for(a)
    original = make_event(a, source, key, NOW, "Asia/Shanghai")
    state = initial()
    state["calendar_sync"]["items"][key] = {"event_id": "owned", "owner": "program", "deadline": a["deadline"],
        "snapshot_hash": digest(event_snapshot(original)), "source": source}
    api = FakeGoogle([msg])
    api.events_written["owned"] = {**original, "summary": "我的自定义标题", "etag": "user-etag"}
    changed = {**a, "deadline": "2026-10-15"}
    obj, api = engine(tmp_path, state, api, FakeModel([changed]))
    obj.run(now=NOW)
    assert api.events_written["owned"]["summary"] == "我的自定义标题"
    assert read_json(obj.state_path)["calendar_sync"]["items"][key]["protected_by_user"] == "modified"


def test_only_star_branch_runs_at_two_pm_and_eight_pm():
    state = initial()
    state["daily_scan"]["last_full_successful_scan_at"] = NOW.isoformat()
    state["background_program"] = {"last_handled_slot": NOW.replace(second=0).isoformat()}
    two = due_plan(CONFIG, state, parse("2026-10-07T14:00:05+08:00"))
    assert two["branches"] == ["star_check"] and not two["catchup"]
    state["background_program"]["last_handled_slot"] = "2026-10-07T14:00:00+08:00"
    eight = due_plan(CONFIG, state, parse("2026-10-07T20:00:05+08:00"))
    assert eight["branches"] == ["star_check"] and not eight["catchup"]


def test_calendar_api_omitted_empty_reminder_array_is_not_a_user_edit():
    before = {"reminders": {"useDefault": False, "overrides": []}, "attendees": []}
    after = {"reminders": {"useDefault": False}}
    assert event_snapshot(before) == event_snapshot(after)
