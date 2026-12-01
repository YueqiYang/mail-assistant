import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from contextlib import contextmanager
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import desktop


def app_with_jobs(jobs):
    app=desktop.Desktop.__new__(desktop.Desktop)
    app.jobs=jobs;app.jobs_lock=threading.Lock();app.stop_event=threading.Event()
    app.restart_requested=False;app.tray=SimpleNamespace(notify_status=lambda text:None)
    return app


def test_idle_restart_is_requested_once_and_blocks_new_operations():
    app=app_with_jobs({})
    app.tray_action("restart")
    assert app.restart_requested and app.stop_event.is_set()
    app.tray_action("restart")
    with pytest.raises(RuntimeError,match="重启"):
        app.submit("agenda",{})


def test_busy_restart_waits_for_current_work_without_cancelling():
    app=app_with_jobs({"save":{"status":"running"}})
    notices=[];app.tray.notify_status=notices.append
    app.tray_action("restart")
    assert app.restart_requested and not app.stop_event.is_set()
    assert app.jobs["save"]["status"]=="running" and len(notices)==1
    app.tray_action("restart")
    assert len(notices)==1


def test_restart_launch_happens_after_server_tray_and_lock_release(monkeypatch,tmp_path):
    log=[];held=[]
    @contextmanager
    def lock(path):
        held.append(True);yield;held.clear();log.append("unlock")
    app=app_with_jobs({});app.restart_requested=True;app.stop_event.set()
    app.request_id="";app.open_window=lambda:None;app.runtime=tmp_path
    class Server:
        server_port=1234
        def __init__(self,*args):pass
        def serve_forever(self):pass
        def shutdown(self):log.append("server shutdown")
        def server_close(self):log.append("server closed")
    class Tray:
        def __init__(self,*args):pass
        def stop(self):log.append("tray stopped")
    class Icons:
        def __init__(self,*args):pass
        def close_windows(self):log.append("windows closed")
        def close(self):log.append("icons closed")
    def launch():
        assert not held
        assert "server closed" in log and "tray stopped" in log
        log.append("launch")
    monkeypatch.setattr(desktop,"Desktop",lambda *args:app)
    monkeypatch.setattr(desktop,"run_lock",lock)
    monkeypatch.setattr(desktop,"RUNTIME",tmp_path)
    monkeypatch.setattr(desktop,"ThreadingHTTPServer",Server)
    monkeypatch.setattr(desktop,"Tray",Tray)
    monkeypatch.setattr(desktop,"chrome_executable",lambda:Path("chrome.exe"))
    monkeypatch.setattr(desktop,"launch_restart",launch)
    monkeypatch.setitem(sys.modules,"window_icons",SimpleNamespace(WindowIcons=Icons))
    desktop.run_desktop(lambda:{},{},show=False)
    assert log[-2:]==["unlock","launch"]


def test_restart_uses_hidden_fresh_process_and_opens_workspace(monkeypatch):
    import subprocess
    captured=[]
    monkeypatch.setattr(subprocess,"Popen",lambda argv,**kwargs:captured.append((argv,kwargs)))
    desktop.launch_restart()
    argv,options=captured[0]
    assert argv[1:]==[str(desktop.ROOT/"main.py"),"--ui"]
    assert options["cwd"]==desktop.ROOT and options["creationflags"]==0x08000000
