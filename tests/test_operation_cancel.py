import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from desktop import Desktop
from google_api import Google
from operation_control import OperationControl, OperationCancelled, operation_scope, checkpoint, current, compatible
from scan_control import ScanCancelled
from storage import read_json
from work_chat import WorkChat
from test_behavior import engine, NOW


def wait_job(app, ident):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        with app.jobs_lock:
            job = dict(app.jobs[ident])
        if job["status"] != "running":
            return job
        time.sleep(.01)
    raise AssertionError("Operation did not finish")


def test_scan_chat_and_reads_can_coexist_but_mutations_and_duplicate_jobs_cannot():
    assert compatible("chat", ["scan", "agenda"])
    assert compatible("agenda", ["scan", "chat", "starred"])
    assert compatible("mail_context", ["scan"])
    assert not compatible("chat_select", ["chat"])
    assert not compatible("scan", ["literature_scan"])
    assert not compatible("agenda", ["agenda"])
    for mutation in ("account", "preferences", "resolve_date", "unstar", "complete_task"):
        assert not compatible(mutation, ["scan"])


def test_cancellation_is_thread_local_and_does_not_poison_other_operations():
    cancelled, other = OperationControl(), OperationControl()
    cancelled.event.set()
    with operation_scope(cancelled):
        with pytest.raises(OperationCancelled):
            checkpoint()
        with operation_scope(other):
            checkpoint()
        assert current() is cancelled
        future = []
        thread = threading.Thread(target=lambda: future.append(current()))
        thread.start()
        thread.join(timeout=2)
        assert future == [None]
    assert current() is None


def test_desktop_cancel_one_operation_keeps_chat_and_read_jobs_alive(tmp_path):
    app = Desktop.__new__(Desktop)
    app.jobs, app.controls, app.jobs_lock = {}, {}, threading.Lock()
    app.runtime, app.tray = tmp_path, None
    started = {name: threading.Event() for name in ("scan", "chat")}
    release = threading.Event()

    def operation(action, data, ident):
        if action == "agenda":
            return {"items": []}
        control = current()
        started[action].set()
        while not release.wait(.01):
            # Engine normally checks its linked scan event at safe boundaries.
            control.check() if action == "scan" else checkpoint()
        return {"status": "complete"}

    app.operation = operation
    scan = app.submit("scan", {})
    assert started["scan"].wait(2)
    chat = app.submit("chat", {})
    assert started["chat"].wait(2)
    try:
        read = app.submit("agenda", {})
        assert wait_job(app, read)["status"] == "done"
        with pytest.raises(RuntimeError):
            app.submit("account", {})
        with pytest.raises(RuntimeError):
            app.submit("literature_scan", {})
        assert app.cancel(scan)["status"] == "cancelling"
        assert wait_job(app, scan)["status"] == "cancelled"
        assert app.jobs[chat]["status"] == "running"
        assert not app.controls[chat].event.is_set()
    finally:
        release.set()
    assert wait_job(app, chat)["status"] == "done"


def test_cancel_before_scan_start_preserves_ranges_and_never_reads_mail(tmp_path):
    obj, api = engine(tmp_path)
    obj.cancel_event = threading.Event()
    obj.cancel_event.set()
    assert obj.run(now=NOW, manual=True)["status"] == "stopped"
    assert not api.reads and not api.stars
    saved = read_json(obj.state_path)
    assert saved["pending_catchup"]["reason"] == "user_stopped"
    assert set(saved["pending_catchup"]["branches"]) == {"star_check", "daily_scan"}


def test_cancelled_chat_never_appends_a_late_model_response():
    control = OperationControl()

    def answer(*args, **kwargs):
        control.event.set()
        return {"answer": "Response received after cancellation"}

    chat = WorkChat(SimpleNamespace(ask=answer))
    before = dict(chat.history_info())
    with operation_scope(control), pytest.raises(OperationCancelled):
        chat.answer("Keep my draft")
    assert chat.messages == [] and chat.history_info() == before


def test_cancel_before_google_write_does_not_send_request(monkeypatch):
    control = OperationControl()
    control.event.set()
    calls = []
    monkeypatch.setattr("google_api.request_json", lambda *args, **kwargs: calls.append(args))
    api = Google(SimpleNamespace(load=lambda: {"expires_at": time.time() + 3600, "access_token": "test"}))
    with operation_scope(control), pytest.raises(OperationCancelled):
        api.call("tasks", "/test", "PATCH", {"status": "completed"})
    assert calls == []


def test_cancel_during_google_write_allows_readback_and_commit(monkeypatch):
    control = OperationControl()
    calls = []

    def request(url, method="GET", *args, **kwargs):
        calls.append(method)
        control.event.set()
        return {"status": "completed"}

    monkeypatch.setattr("google_api.request_json", request)
    api = Google(SimpleNamespace(load=lambda: {"expires_at": time.time() + 3600, "access_token": "test"}))
    with operation_scope(control):
        api.call("tasks", "/test", "PATCH", {"status": "completed"})
        assert api.call("tasks", "/test")["status"] == "completed"
        checkpoint()
    assert control.writing and calls == ["PATCH", "GET"]


def test_cancel_after_token_refresh_prevents_followup_request(monkeypatch):
    control = OperationControl()
    calls = []
    def request(url, *args, **kwargs):
        calls.append(url)
        control.event.set()
        return {"access_token": "refreshed", "expires_in": 3600}
    monkeypatch.setattr("google_api.request_json", request)
    api = Google(SimpleNamespace(load=lambda: {"client_id": "test", "refresh_token": "test"}, save=lambda _: None))
    with operation_scope(control), pytest.raises(OperationCancelled):
        api.profile()
    assert len(calls) == 1 and "oauth2" in calls[0]
