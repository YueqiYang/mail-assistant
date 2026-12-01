"""Cooperative scan cancellation; verified writes are finished before the next checkpoint."""
import os
import subprocess
import threading
import time
import uuid
import urllib.request
from pathlib import Path

from storage import read_json, write_json


class ScanCancelled(RuntimeError):
    def __init__(self):
        super().__init__("检查已停止；已验证的结果已保留，未完成范围可稍后继续。")


def hidden_startup():
    if os.name != "nt":
        return None
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = 0
    return info

def hidden_flags():
    return 0x08000000 if os.name == 'nt' else 0


def model_environment():
    """Use existing static Windows proxy settings in this child only; explicit env wins."""
    environment = dict(os.environ)
    if os.name == "nt":
        for scheme, proxy in urllib.request.getproxies().items():
            if scheme not in ("http", "https", "no"):
                continue
            names = (scheme.upper() + "_PROXY", scheme + "_proxy")
            if any(name in environment for name in (*names, "ALL_PROXY", "all_proxy")):
                continue
            if scheme == "no" or proxy.startswith(("http://", "https://")):
                environment[names[0]] = proxy
    return environment


def scan_status(runtime):
    try:
        value = read_json(Path(runtime) / "active-scan.json")
        request = read_json(Path(runtime) / "stop-scan.json") if (Path(runtime) / "stop-scan.json").exists() else {}
        return {"id": value["id"], "branches": value["branches"], "requested": request.get("id") == value["id"]}
    except (OSError, ValueError, KeyError):
        return None


def request_stop(runtime, ident):
    status = scan_status(runtime)
    if not status or status["id"] != ident:
        raise RuntimeError("这次检查已结束或发生变化，请刷新状态。")
    write_json(Path(runtime) / "stop-scan.json", {"id": ident, "requested_at": time.time()})
    return {"status": "stopping"}


class ScanControl:
    def __init__(self, runtime, branches):
        self.runtime = Path(runtime)
        self.ident = uuid.uuid4().hex
        self.event = threading.Event()
        self.runtime.mkdir(parents=True, exist_ok=True)
        write_json(self.runtime / "active-scan.json", {"id": self.ident, "branches": branches,
                    "pid": os.getpid(), "started_at": time.time()})

    def check(self):
        if not self.event.is_set():
            try:
                if read_json(self.runtime / "stop-scan.json").get("id") == self.ident:
                    self.event.set()
            except (OSError, ValueError):
                pass
        if self.event.is_set():
            raise ScanCancelled()

    def finish(self):
        for name in ("active-scan.json", "stop-scan.json"):
            path = self.runtime / name
            try:
                if read_json(path).get("id") == self.ident:
                    path.unlink()
            except (OSError, ValueError):
                pass


def run_model(args, prompt, check, timeout=240):
    """Poll only this scan's model process. Never terminate the assistant or Google write calls."""
    check()
    started = time.monotonic()
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          creationflags=hidden_flags(), startupinfo=hidden_startup(), env=model_environment()) as process:
        incoming = prompt
        try:
            while True:
                try:
                    stdout, stderr = process.communicate(input=incoming, timeout=.4)
                    return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)
                except subprocess.TimeoutExpired:
                    incoming = None
                    check()
                    if time.monotonic() - started >= timeout:
                        raise subprocess.TimeoutExpired(args, timeout)
        except (ScanCancelled, subprocess.TimeoutExpired) as exc:
            process.terminate()
            try:
                stdout, stderr = process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                stdout, stderr = process.communicate()
            exc.stdout, exc.stderr = stdout, stderr
            raise
