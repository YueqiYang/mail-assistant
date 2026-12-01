import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import Engine
from google_api import Google
from scan_control import ScanControl, ScanCancelled, request_stop, scan_status, run_model
from storage import read_json
from test_behavior import FakeGoogle, FakeModel, NOW, engine, message
from test_literature import ResearchModel, configured, mail, NOW as LITERATURE_NOW


def test_stop_requests_are_run_specific_and_old_stop_cannot_cancel_next_run(tmp_path):
    first = ScanControl(tmp_path, ["star_check"])
    with pytest.raises(RuntimeError):
        request_stop(tmp_path, "not-this-run")
    request_stop(tmp_path, first.ident)
    assert scan_status(tmp_path)["requested"]
    with pytest.raises(ScanCancelled):
        first.check()
    first.finish()
    second = ScanControl(tmp_path, ["literature"])
    second.check()
    assert not scan_status(tmp_path)["requested"]
    second.finish()
    assert scan_status(tmp_path) is None


def test_stop_before_retrieval_saves_remaining_range_without_reading_mail(tmp_path):
    obj, api = engine(tmp_path, api=FakeGoogle([message()]))
    def progress(text):
        if "核对授权账号" in text:
            request_stop(obj.runtime, scan_status(obj.runtime)["id"])
    obj.progress = progress
    assert obj.run(now=NOW, manual=True)["status"] == "stopped"
    saved = read_json(obj.state_path)
    assert not api.reads and not api.stars
    assert saved["pending_catchup"]["reason"] == "user_stopped"
    assert saved["star_check"]["connection_failure"] is None
    assert saved["pending_catchup"]["branches"] == ["star_check", "daily_scan"]
    assert scan_status(obj.runtime) is None


def test_stop_after_star_mutation_finishes_readback_and_never_readds_verified_message(tmp_path):
    api = FakeGoogle([message("first"), message("second")])
    obj, _ = engine(tmp_path, api=api)
    original = api.add_star
    def add_star(ident):
        original(ident)
        request_stop(obj.runtime, scan_status(obj.runtime)["id"])
    api.add_star = add_star
    assert obj.run(now=NOW, manual=True)["status"] == "stopped"
    saved = read_json(obj.state_path)
    assert saved["star_check"]["decisions"]["first"]["auto_starred"]
    assert saved["star_check"]["decisions"]["first"]["verified_at"]
    assert "first" not in saved["star_check"]["pending_write_attempts"]
    assert "second" not in saved["star_check"]["decisions"]
    api.add_star = original
    assert obj.run(now=NOW, approve=True)["status"] == "complete"
    assert api.stars.count("first") == 1 and api.stars.count("second") == 1


def test_stop_parallel_literature_keeps_completed_decision_and_resume_skips_it(tmp_path):
    value, _ = configured(tmp_path)
    barrier = threading.Barrier(2)
    calls = []
    class Judge(ResearchModel):
        stop_test = True
        def ask(self, instruction, data, schema, purpose):
            calls.append(data["message_id"])
            if self.stop_test:
                barrier.wait(timeout=3)
                if data["message_id"] == "blocked":
                    deadline = time.monotonic() + 3
                    while time.monotonic() < deadline:
                        self.scan_check()
                        time.sleep(.01)
                    raise AssertionError("Cancellation did not reach model")
            return {"articles": []}
    judge = Judge()
    obj = Engine(value, lambda: FakeGoogle([mail("good"), mail("blocked")]), judge, tmp_path / "runtime")
    save = obj.save
    def checkpoint_save():
        save()
        if judge.stop_test and "good" in obj.state.get("literature", {}).get("decisions", {}):
            request_stop(obj.runtime, scan_status(obj.runtime)["id"])
    obj.save = checkpoint_save
    assert obj.run(now=LITERATURE_NOW, literature_manual=True)["status"] == "stopped"
    state = read_json(obj.state_path)
    assert set(state["literature"]["decisions"]) == {"good"}
    assert state["literature"]["status"] == "stopped" and not state["literature"].get("failure")
    judge.stop_test = False
    assert obj.run(now=LITERATURE_NOW, approve=True)["status"] == "complete"
    assert calls.count("good") == 1


def test_google_pagination_checks_stop_before_issuing_another_page():
    api = Google.__new__(Google)
    calls = []
    api.call = lambda *args, **kwargs: calls.append(args) or {}
    api.check_cancel = lambda: (_ for _ in ()).throw(ScanCancelled())
    with pytest.raises(ScanCancelled):
        list(api.pages("gmail", "/messages"))
    assert not calls


def test_model_stop_terminates_only_its_own_process_and_waits_for_cleanup(monkeypatch):
    import scan_control
    checks, operations = [], []
    class Process:
        returncode = 0
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def communicate(self, **kwargs):
            if "terminate" in operations:
                return b'partial usage', b''
            raise scan_control.subprocess.TimeoutExpired("own-model", .4)
        def terminate(self): operations.append("terminate")
        def kill(self): operations.append("kill")
    monkeypatch.setattr(scan_control.subprocess, "Popen", lambda *args, **kwargs: Process())
    def check():
        checks.append(True)
        if len(checks) == 2:
            raise ScanCancelled()
    with pytest.raises(ScanCancelled) as error:
        run_model(["own-model"], b'private memory-only prompt', check)
    assert operations == ["terminate"]
    assert error.value.stdout == b'partial usage'
