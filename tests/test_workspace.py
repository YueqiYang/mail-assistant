import copy
import http.client
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from classifier import Classifier
from desktop import make_handler, valid_link
from http.server import ThreadingHTTPServer
from maintenance import complete_task, resolve_date
from thread_content import thread_version
from storage import read_json, write_json
from usage import record_usage, usage_from_events, usage_summary
from work_chat import WorkChat, mail_catalog, selected_mail_context
from test_behavior import CONFIG, FakeGoogle, FakeModel, action, digest, initial, message, parse
from test_agenda import ReadOnlyGoogle, NOW as AGENDA_NOW
from agenda import read_agenda


@pytest.fixture
def value(tmp_path):
    value = {**CONFIG, "state_file": str(tmp_path / "state.json")}
    write_json(value["state_file"], initial())
    return value


def model(tmp_path):
    obj = Classifier.__new__(Classifier)
    obj.runtime = tmp_path / "runtime"
    obj.rules = "test rules"
    obj.config = CONFIG
    obj.calls = []
    def ask(instruction, data, schema, purpose="classification"):
        obj.calls.append((data, purpose))
        return {"decisions": [{"source_id": item["source_id"], "needs_reply": True,
                "reason": "Direct question", "actions": []} for item in data["items"]]}
    obj.ask = ask
    return obj


def test_cache_keeps_body_off_disk_reuses_read_changes_and_invalidates_new_thread(tmp_path):
    obj = model(tmp_path)
    source = {"id": "m1", "body": "PRIVATE_BODY_12345", "labels": ["UNREAD"]}
    item = {"source": source, "latest_thread": [source]}
    assert obj.classify_many([item], False)["m1"]["needs_reply"]
    source["labels"] = []
    assert obj.classify_many([item], False)["m1"]["needs_reply"]
    assert len(obj.calls) == 1
    item["latest_thread"].append({"id": "m2", "body": "User replied"})
    obj.classify_many([item], False)
    assert len(obj.calls) == 2
    obj.rules = "changed rules"
    obj.classify_many([item], False)
    assert len(obj.calls) == 3
    assert all("PRIVATE_BODY_12345" not in p.read_text(encoding="utf-8")
               for p in obj.runtime.rglob("*.json"))


def test_daily_and_star_judgments_do_not_share_cache(tmp_path):
    obj = model(tmp_path)
    item = {"source": {"id": "m1", "body": "Question"}, "latest_thread": []}
    obj.classify_many([item], False)
    obj.classify_many([item], True)
    assert len(obj.calls) == 2


def test_corrupt_dedupe_cache_is_rebuilt(tmp_path):
    obj = model(tmp_path)
    candidate = [{"id": "e1", "title": "Action"}]
    data = {"action": {"title": "Action"}, "candidates": candidate}
    cache = obj.cache_path({"purpose": "match", "data": data})
    cache.parent.mkdir(parents=True)
    cache.write_text("broken")
    obj.ask = lambda *args, **kwargs: {"id": "e1"}
    assert obj.match(data["action"], candidate) == "e1"
    assert read_json(cache) == {"id": "e1"}


def test_usage_accepts_only_actual_completed_turn_metrics():
    raw = b'not-json\n{"type":"item.completed","body":"private"}\n{"type":"turn.completed","usage":{"input_tokens":10,"cached_input_tokens":3,"output_tokens":4,"other":"private","reasoning_output_tokens":-1}}'
    assert usage_from_events(raw) == {"input_tokens": 10, "cached_input_tokens": 3, "output_tokens": 4}
    assert usage_from_events(b'{"type":"turn.failed"}') is None


def test_usage_uses_shanghai_day_and_separates_unknown(tmp_path, monkeypatch):
    import usage
    monkeypatch.setattr(usage, "utc_now", lambda: parse("2026-10-06T16:30:00Z"))
    record_usage(tmp_path, "chat", {"input_tokens": 10, "cached_input_tokens": 2, "output_tokens": 5})
    record_usage(tmp_path, "cache", cache_hits=3)
    record_usage(tmp_path, "classification", messages=4)
    summary = usage_summary(tmp_path, parse("2026-10-07T09:00:00+08:00"))
    assert summary == {"calls": 2, "messages": 4, "cache_hits": 3, "input_tokens": 10,
                       "cached_input_tokens": 2, "output_tokens": 5, "unknown_usage_calls": 1}
    assert usage_summary(tmp_path, parse("2026-10-06T12:00:00+08:00"))["calls"] == 0


class TaskGoogle:
    def __init__(self, failed_readback=False):
        self.item = {"id": "t1", "title": "Action", "etag": "old", "status": "needsAction"}
        self.writes = []
        self.failed_readback = failed_readback
    def profile(self):
        return {"emailAddress": CONFIG["account_email"]}
    def call(self, service, path, method="GET", body=None, **kwargs):
        assert service == "tasks" and path == "/lists/list1/tasks/t1"
        if method == "PATCH":
            self.writes.append((body, kwargs))
            if not self.failed_readback:
                self.item.update(status="completed", etag="new")
        return dict(self.item)


def test_task_completion_only_patches_status_and_verifies(value):
    state = read_json(value["state_file"])
    state["google_tasks"]["items"]["key"] = {"task_id": "t1", "list_id": "list1"}
    write_json(value["state_file"], state)
    api = TaskGoogle()
    result = complete_task(value, api, {**api.item, "list_id": "list1"})
    assert result["status"] == "complete"
    assert api.writes == [({"status": "completed"}, {"etag": "old"})]
    assert read_json(value["state_file"])["google_tasks"]["items"]["key"]["manual_completed_at"]


@pytest.mark.parametrize("field, value_changed", [("etag", "stale"), ("title", "changed")])
def test_stale_task_does_not_write(value, field, value_changed):
    api = TaskGoogle()
    selected = {**api.item, "list_id": "list1", field: value_changed}
    with pytest.raises(RuntimeError, match="变化"):
        complete_task(value, api, selected)
    assert api.writes == []


def test_unverified_task_completion_is_not_reported_success(value):
    api = TaskGoogle(failed_readback=True)
    with pytest.raises(RuntimeError, match="未能验证"):
        complete_task(value, api, {**api.item, "list_id": "list1"})
    assert len(api.writes) == 1


def date_question(value, messages):
    source = {"message_id": "received1", "thread_id": "thread1", "subject": "Question", "from": "person@example.com",
              "gmail_url": "https://mail.google.com/mail/u/#all/thread1"}
    item = {**action(), "source": source, "status": "uncertain", "date_question": "Which date?"}
    version = thread_version({"messages": messages})
    state = read_json(value["state_file"])
    state["pending_date_questions"] = [{"key": "a" * 64, "source": source, "action": item,
                                        "question": "Which date?", "thread_version": version}]
    write_json(value["state_file"], state)
    return "a" * 64


def test_date_confirmation_changed_deadline_updates_one_question_without_calendar_write(value, tmp_path):
    messages = [message()]
    key = date_question(value, messages)
    api = FakeGoogle(messages + [message("new")])
    item = read_json(value["state_file"])["pending_date_questions"][0]["action"]
    item = {k: v for k, v in item.items() if k != "source"}
    item.update(deadline="2099-10-12", deadline_original="改为10月12日")
    model = FakeModel()
    model.revalidate_action = lambda previous, latest: {"outcome": "changed", "same_action": True,
        "reason": "提交期限改为10月12日", "evidence_ids": ["new"], "action": item}
    result = resolve_date(value, api, model, tmp_path / "runtime", key, "2099-10-11")
    assert result["status"] == "needs_confirmation"
    assert not api.events_written
    assert read_json(value["state_file"])["pending_date_questions"]


def test_explicit_date_confirm_creates_private_all_day_event_then_reads_back(value, tmp_path):
    api = FakeGoogle([message()])
    key = date_question(value, api.messages)
    result = resolve_date(value, api, FakeModel(), tmp_path / "runtime", key, "2099-10-11")
    assert result["status"] == "complete"
    event = next(iter(api.events_written.values()))
    assert event["start"] == {"date": "2099-10-11"}
    assert event["end"] == {"date": "2099-10-12"}
    assert event["visibility"] == "private" and event["transparency"] == "transparent"
    state = read_json(value["state_file"])
    assert state["calendar_sync"]["items"][key]["write_status"] == "verified"
    assert not state["pending_date_questions"]


def test_dismissing_date_stores_thread_version_without_google_write(value, tmp_path):
    api = FakeGoogle([message()])
    key = date_question(value, api.messages)
    resolve_date(value, api, FakeModel(), tmp_path / "runtime", key, dismiss=True)
    assert not api.events_written
    assert read_json(value["state_file"])["date_resolutions"][key]["decision"] == "dismissed"


@pytest.mark.parametrize("reader", [lambda cfg, api: mail_catalog(cfg, api),
                                  lambda cfg, api: selected_mail_context(cfg, api, ["thread1"])])
def test_chat_mail_context_obeys_pending_catchup_before_any_reads(value, reader):
    state = read_json(value["state_file"])
    state["pending_catchup"] = {"status": "awaiting_confirmation"}
    write_json(value["state_file"], state)
    api = FakeGoogle([message()])
    with pytest.raises(RuntimeError, match="漏跑补查"):
        reader(value, api)
    assert api.reads == 0


def test_chat_uses_selected_context_and_clears_in_memory():
    calls = []
    def ask(instruction, data, schema, purpose):
        calls.append(copy.deepcopy((instruction, data, purpose)))
        return {"answer": "Draft response"}
    chat = WorkChat(SimpleNamespace(ask=ask))
    chat.context = {"agenda": {"dated": [{"title": "Selected action"}]}}
    assert chat.answer("Draft it", "回复草拟") == {"answer": "Draft response"}
    assert calls[0][2] == "chat" and calls[0][1]["context"] == chat.context
    assert "不能声称已经发送" in calls[0][0]
    assert len(chat.messages) == 2
    chat.clear()
    assert not chat.messages and not chat.context


def test_overdue_does_not_treat_old_meetings_as_unfinished():
    api = ReadOnlyGoogle(events=[{"summary": "Old meeting"}], tasks={"default": [
        {"id": "t1", "title": "Past action", "due": "2026-10-06T00:00:00Z"},
        {"title": "Today", "due": "2026-10-07T00:00:00Z"}, {"title": "Undated"}]})
    result = read_agenda({"account_email": "test@example.com"}, "overdue", api, AGENDA_NOW)
    assert [x["title"] for x in result["dated"]] == ["Past action"]
    assert [x["title"] for x in result["undated"]] == ["Undated"]
    assert not any(isinstance(call, tuple) and call[0] == "calendar" for call in api.calls)


def test_overdue_rechecks_synced_calendar_and_skips_rescheduled_or_completed(value):
    state = read_json(value["state_file"])
    state["calendar_sync"]["items"] = {
        "past": {"event_id": "past", "deadline": "2026-10-06", "action": {"status": "active"}},
        "changed": {"event_id": "changed", "deadline": "2026-10-06", "action": {"status": "active"}},
        "done": {"event_id": "done", "deadline": "2026-10-06", "action_status": "completed"}}
    write_json(value["state_file"], state)
    api = ReadOnlyGoogle()
    api.profile = lambda: {"emailAddress": CONFIG["account_email"]}
    api.event = lambda ident: {"summary": ident, "start": {"date": "2026-10-06" if ident == "past" else "2026-10-10"}}
    result = read_agenda(value, "overdue", api, AGENDA_NOW)
    assert [x["title"] for x in result["dated"]] == ["past"]
    assert "需核实" in result["dated"][0]["when"]


def test_loopback_ui_requires_cookie_host_and_same_origin_for_mutations():
    calls = []
    app = SimpleNamespace(token="test-only-session", jobs_lock=threading.Lock(), jobs={},
                          snapshot=lambda: {"version": "2.0"}, submit=lambda action, data: calls.append(action) or "job1")
    app.cancel = lambda ident: calls.append(("cancel", ident)) or {"status": "cancelling"}
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    app.server = server
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    def request(method, path, headers=None, body=None):
        client = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=4)
        client.request(method, path, body=body, headers=headers or {})
        response = client.getresponse()
        status, head, data = response.status, dict(response.getheaders()), response.read()
        client.close()
        return status, head, data
    try:
        assert request("GET", "/api/state")[0] == 403
        assert request("GET", "/?key=test-only-session", {"Host": "external.example"})[0] == 403
        status, headers, data = request("GET", "/?key=test-only-session")
        assert status == 200 and "HttpOnly" in headers["Set-Cookie"]
        assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
        cookie = {"Cookie": "assistant_session=test-only-session"}
        assert request("GET", "/api/state", cookie)[0] == 200
        headers = {**cookie, "Content-Type": "application/json", "Origin": "https://external.example"}
        assert request("POST", "/api/action", headers, '{"action":"scan"}')[0] == 403
        assert request("POST", "/api/cancel", headers, '{"id":"job1"}')[0] == 403
        assert not calls
        headers["Origin"] = f"http://127.0.0.1:{server.server_port}"
        assert request("POST", "/api/action", headers, '{"action":"scan"}')[0] == 200
        assert calls == ["scan"]
        assert request("POST", "/api/cancel", headers, '{"id":"job1"}')[0] == 200
        assert calls == ["scan", ("cancel", "job1")]
        assert request("GET", "/../config.json", cookie)[0] == 404
    finally:
        server.shutdown()
        server.server_close()


def test_shortcuts_only_open_explicit_https_service_hosts():
    assert valid_link("https://mail.google.com/mail/u/#all/a1")
    assert not valid_link("https://mail.google.com.evil.example/")
    assert not valid_link("javascript:alert(1)")


@pytest.mark.parametrize("purpose", ["chat", "classification"])
def test_cli_sends_context_only_on_stdin_with_ephemeral_tool_free_flags(tmp_path, monkeypatch, purpose):
    import classifier
    obj = model(tmp_path)
    obj.config = {**CONFIG, "codex_executable": "test-cli.exe"}
    obj.rules = "FULL_AUTOMATION_RULES"
    obj.logged_in = lambda: True
    observed = {}
    def run(args, **kwargs):
        observed.update(args=args, prompt=kwargs["input"].decode())
        Path(args[args.index("--output-last-message") + 1]).write_text('{"answer":"ok"}')
        return SimpleNamespace(returncode=0, stdout=b'{"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":1}}')
    monkeypatch.setattr(classifier.subprocess, "run", run)
    answer = Classifier.ask(obj, "Test", {"context": "PRIVATE_INPUT"}, {"type": "object"}, purpose=purpose)
    assert answer == {"answer": "ok"}
    assert "PRIVATE_INPUT" in observed["prompt"] and "PRIVATE_INPUT" not in " ".join(observed["args"])
    assert "--ephemeral" in observed["args"] and "--json" in observed["args"]
    assert 'web_search="disabled"' in observed["args"] and "shell_tool" in observed["args"]
    assert ("FULL_AUTOMATION_RULES" in observed["prompt"]) == (purpose != "chat")
    assert not list(obj.runtime.glob("classification-*"))
