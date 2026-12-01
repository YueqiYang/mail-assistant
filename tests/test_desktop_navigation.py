import sys
import threading
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import desktop
from tray import clickable_icon, notification_page
from window_icons import WindowIcons


def window_app(focus):
    app = desktop.Desktop.__new__(desktop.Desktop)
    app.window_lock = threading.Lock()
    app.window_icons = SimpleNamespace(focus_window=focus)
    app.window_launch_at = None
    app.navigation = None
    app.server = SimpleNamespace(server_port=4321)
    app.token = "test-session"
    return app


def test_repeated_tray_click_restores_window_and_keeps_current_page(monkeypatch):
    import subprocess
    focused = []
    app = window_app(lambda: focused.append(True) or True)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("duplicate window")))
    app.tray_action("show")
    app.tray_action("show")
    assert len(focused) == 2 and app.navigation is None
    app.tray_action("literature")
    assert app.navigation["page"] == "literature"


def test_pending_launch_is_reused_but_closed_window_can_reopen(monkeypatch):
    import subprocess
    launches = []
    clock = [10.0]
    app = window_app(lambda: False)
    monkeypatch.setattr(desktop.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(desktop, "chrome_executable", lambda: Path("chrome.exe"))
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **kw: launches.append(argv))
    app.open_window("literature")
    app.open_window()
    assert len(launches) == 1 and "page=literature" in launches[0][1]
    clock[0] += 4
    app.open_window()
    assert len(launches) == 2 and "page=home" in launches[1][1]


def test_focus_restores_only_minimized_assistant_windows():
    calls = []
    icons = WindowIcons.__new__(WindowIcons)
    icons.callback_type = lambda f: f
    icons.owns_window = lambda hwnd: hwnd == 22
    def enum(callback, unused):
        for hwnd in [11, 22, 33]:
            if not callback(hwnd, 0):
                break
    icons.user = SimpleNamespace(EnumWindows=enum, IsIconic=lambda hwnd: True,
        ShowWindowAsync=lambda hwnd, mode: calls.append(("show", hwnd, mode)),
        BringWindowToTop=lambda hwnd: calls.append(("raise", hwnd)),
        SetForegroundWindow=lambda hwnd: calls.append(("focus", hwnd)))
    assert icons.focus_window()
    assert calls == [("show", 22, 9), ("raise", 22), ("focus", 22)]
    calls.clear()
    icons.user.IsIconic = lambda hwnd: False
    assert icons.focus_window() and calls[0] == ("show", 22, 5)
    icons.preexisting = {22}
    calls.clear()
    assert not icons.focus_window() and not calls
    icons.preexisting.clear()
    icons.owns_window = lambda hwnd: False
    calls.clear()
    assert not icons.focus_window() and not calls


def test_notification_click_is_distinct_from_normal_tray_click():
    calls = []
    class Base:
        def _on_notify(self, wparam, lparam):
            calls.append(("original", lparam))
    icon = clickable_icon(Base, lambda: calls.append("notification"))()
    icon._on_notify(0, 0x0405)
    icon._on_notify(0, 0x0202)
    assert calls == ["notification", ("original", 0x0202)]


def test_notification_routes_and_scheduled_notice_contents(tmp_path):
    assert notification_page(["文献推送：3 篇相关新文献"]) == "literature"
    assert notification_page(["已同步：组会"]) == "today"
    assert notification_page(["发现已过期事项：报告"]) == "overdue"
    assert notification_page(["一封邮件的自动星标未能验证；程序不会反复加星。"]) == "confirm"
    assert notification_page(["文献推送：3 篇", "已同步：组会"]) == "home"
    assert notification_page(["本机进度已保存，但跨设备同步尚未完成"]) == "settings"
    app = desktop.Desktop.__new__(desktop.Desktop)
    app.runtime = tmp_path
    received = []
    app.tray = SimpleNamespace(notify=received.append)
    desktop.write_json(tmp_path / "notice.json", {"messages": ["文献推送：3 篇"]})
    app.notify_updates()
    assert received == [["文献推送：3 篇"]]
