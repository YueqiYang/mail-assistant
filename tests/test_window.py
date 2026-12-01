import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main
from storage import read_json, write_json, run_lock


@pytest.fixture(scope="module")
def tk_root():
    root = tk.Tk()
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture
def ui(tmp_path, monkeypatch, tk_root):
    state_path = tmp_path / "state.json"
    state = {
        "star_check": {"last_completed_at": None},
        "daily_scan": {"last_full_successful_scan_at": None},
        "calendar_sync": {"pending": []},
        "google_tasks": {"pending_undated_tasks": []},
        "pending_catchup": {
            "status": "awaiting_confirmation", "user_decision": None,
            "missed_scheduled_times": ["2026-10-07T09:00:00+08:00"],
            "ranges": {"daily_scan": {
                "from": "2026-09-30T02:24:15+00:00", "to": "2026-10-07T02:24:15+00:00"}},
        },
    }
    write_json(state_path, state)
    value = {"state_file": str(state_path), "account_email": "test@example.com",
             "scheduler_enabled": True, "handover_completed": True, "credential_file": "test.json"}
    monkeypatch.setattr(main, "config", lambda: value)
    monkeypatch.setattr(main, "RUNTIME", tmp_path / "runtime")
    write_json(main.RUNTIME / "health.json", {"google": True, "codex": True})
    infos, errors = [], []
    monkeypatch.setattr(main.messagebox, "showinfo", lambda title, text: infos.append((title, text)))
    monkeypatch.setattr(main.messagebox, "showerror", lambda title, text: errors.append((title, text)))
    root = tk.Toplevel(tk_root)
    root.withdraw()
    window = main.Window(root)
    try:
        yield SimpleNamespace(root=root, window=window, state=state, state_path=state_path,
                              infos=infos, errors=errors)
    finally:
        window.close()


def pump(ui):
    deadline = time.monotonic() + 3
    while ui.window.busy and time.monotonic() < deadline:
        ui.root.update()
        time.sleep(0.01)
    assert not ui.window.busy, "worker completion never reached the UI"


def test_pending_manual_check_explains_gate_without_starting_worker(ui, monkeypatch):
    def forbidden():
        raise AssertionError("must not create Google or model components before consent")
    monkeypatch.setattr(main, "components", forbidden)
    before = read_json(ui.state_path)
    ui.window.run_engine(manual=True)
    assert not ui.window.busy
    assert "同意补查" in ui.window.catchup_hint.get()
    assert "09月30日 10:24" in ui.window.catchup_hint.get()
    assert ui.window.full_button.cget("text") == "先处理待确认补查"
    assert len(ui.infos) == 1 and "同意补查" in ui.infos[0][1]
    assert read_json(ui.state_path) == before


def test_only_explicit_approve_button_passes_approval_to_engine(ui, monkeypatch):
    calls = []
    fake = SimpleNamespace(run=lambda **kwargs: calls.append(kwargs) or {"status": "complete", "notices": []})
    monkeypatch.setattr(main, "components", lambda: (None, None, None, fake))
    ui.window.run_engine(approve=True)
    pump(ui)
    assert calls == [{"approve": True}]
    assert "本次邮件检查已完成" in ui.window.status.get()


def test_refresh_keeps_busy_progress_and_completion_runs_on_ui_thread(ui, monkeypatch):
    release = threading.Event()
    ui_thread = threading.get_ident()
    finished_on = []
    original = ui.window.finish
    def finish(result, error):
        finished_on.append(threading.get_ident())
        return original(result, error)
    monkeypatch.setattr(ui.window, "finish", finish)
    def operation():
        release.wait(2)
        return {"status": "complete", "notices": []}
    ui.window.work(operation, "正在智能识别邮件")
    try:
        ui.window.refresh()
        assert "正在智能识别邮件" in ui.window.status.get()
        assert "已用时" in ui.window.status.get()
        assert ui.window.approve_button.instate(["disabled"])
    finally:
        release.set()
    pump(ui)
    assert finished_on == [ui_thread]
    assert ui.window.approve_button.instate(["!disabled"])


def test_worker_error_is_visible_and_releases_buttons(ui):
    def fail():
        raise RuntimeError("连接检测超时，请重试。")
    ui.window.work(fail)
    pump(ui)
    assert ui.errors == [("邮件助手", "连接检测超时，请重试。")]
    assert ui.window.full_button.instate(["!disabled"])


def test_empty_needs_confirmation_result_is_visible(ui):
    ui.window.finish({"status": "needs_confirmation", "notices": []}, None)
    assert "等待补查确认" in ui.window.status.get()
    assert len(ui.infos) == 1
    assert "同意补查" in ui.infos[0][1]


def test_complete_without_new_items_still_has_completion_feedback(ui):
    ui.state["pending_catchup"] = None
    write_json(ui.state_path, ui.state)
    ui.window.finish({"status": "complete", "notices": []}, None)
    assert "本次邮件检查已完成" in ui.window.status.get()
    assert not ui.window.catchup_hint.get()
    assert ui.window.full_button.cget("text") == "现在完整检查"
    assert ui.window.approve_button.instate(["disabled"])


def test_another_running_window_is_visible_and_prevents_duplicate_checks(ui):
    ui.state["pending_catchup"]["status"] = "approved_in_progress"
    write_json(ui.state_path, ui.state)
    with run_lock(ui.state_path.with_suffix(".program.lock")):
        ui.window.refresh()
        assert ui.window.external_running
        assert "正在执行" in ui.window.status.get()
        assert "已获得你的同意" in ui.window.catchup_hint.get()
        assert ui.window.full_button.instate(["disabled"])
        assert ui.window.approve_button.instate(["disabled"])
    ui.state["pending_catchup"] = None
    ui.state["daily_scan"]["status"] = "complete"
    write_json(ui.state_path, ui.state)
    ui.window.refresh()
    assert not ui.window.external_running
    assert "本次邮件检查已完成" in ui.window.status.get()
    assert ui.window.full_button.instate(["!disabled"])


def test_connected_account_menu_starts_collapsed_and_can_be_expanded(ui):
    assert not ui.window.connection_expanded
    assert not ui.window.connection_group.winfo_manager()
    ui.window.connection_toggle.invoke()
    assert ui.window.connection_expanded and ui.window.connection_group.winfo_manager() == "pack"
    ui.window.connection_toggle.invoke()
    assert not ui.window.connection_group.winfo_manager()


def test_service_buttons_open_correct_account_and_stay_available_during_checks(ui, monkeypatch):
    opened = []
    monkeypatch.setattr(main, "open_in_chrome", lambda url: opened.append(url))
    release = threading.Event()
    ui.window.work(lambda: release.wait(2))
    try:
        for service, widget in ui.window.service_buttons.items():
            assert widget.instate(["!disabled"])
            widget.invoke()
            key = main.SERVICE_LINKS[service][1]
            assert ui.root.bind(f"<Control-Alt-{key}>")
    finally:
        release.set()
    pump(ui)
    assert all(urlparse(url).netloc == 'accounts.google.com' for url in opened)
    assert all(parse_qs(urlparse(url).query)['Email'] == ['test@example.com'] for url in opened)
    targets = [parse_qs(urlparse(url).query)['continue'][0] for url in opened]
    assert urlparse(targets[0]).path == '/mail/b/test@example.com/'
    assert urlparse(targets[0]).fragment == "inbox"
    assert urlparse(targets[2]).path == '/calendar/r/tasks'
    assert all(parse_qs(urlparse(url).query)["authuser"] == ["test@example.com"] for url in targets)


def test_closing_busy_window_hides_it_and_allows_worker_to_finish(ui):
    release = threading.Event()
    finished = threading.Event()
    def operation():
        release.wait(2)
        finished.set()
        return {"status": "complete", "notices": []}
    ui.window.work(operation)
    ui.window.close()
    assert not ui.window.closed and ui.window.close_requested
    assert ui.root.state() == "withdrawn"
    release.set()
    pump(ui)
    assert finished.is_set() and ui.window.closed


def test_error_after_window_was_closed_reopens_the_result(ui):
    release = threading.Event()
    def operation():
        release.wait(2)
        raise RuntimeError("授权已失效")
    ui.window.work(operation)
    ui.window.close()
    release.set()
    pump(ui)
    assert not ui.window.closed and not ui.window.close_requested
    assert ui.root.state() == "normal"
    assert ui.errors == [("邮件助手", "授权已失效")]


def test_agenda_buttons_show_live_results_in_a_separate_window(ui, monkeypatch):
    api = SimpleNamespace(profile=lambda: {"emailAddress": "test@example.com"},
                          events=lambda start, end: [],
                          pages=lambda *args, **kwargs: [{"id": "default", "title": "我的任务"}],
                          tasks=lambda ident: [{"title": "未定日期的行动"}, {"title": "已完成", "status": "completed"}])
    monkeypatch.setattr(main, "Google", lambda store: api)
    ui.window.agenda_buttons["week"].invoke()
    agenda = ui.window.agenda_windows["week"]
    deadline = time.monotonic() + 3
    while agenda.busy and time.monotonic() < deadline:
        ui.root.update()
        time.sleep(0.01)
    assert not agenda.busy
    content = agenda.text.get("1.0", "end")
    assert "未定日期的行动" in content and "已完成" not in content
    assert "未定日期 1 项" in agenda.status.get()
    ui.window.agenda_buttons["week"].invoke()
    assert ui.window.agenda_windows["week"] is agenda
    assert not ui.window.busy
