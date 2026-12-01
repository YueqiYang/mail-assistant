import sys
from pathlib import Path
from zipfile import ZipFile
import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import accounts
from accounts import load_config, save_account, blank_state, defaults, runtime_for
from build_share import build
from storage import read_json, write_json, run_lock
from schedule import parse, due_plan
from engine import Engine
from classifier import Classifier
from desktop import Desktop
from test_behavior import FakeModel, FakeGoogle, CONFIG, NOW


def test_first_run_is_portable_paused_and_does_not_inherit_mail_progress(tmp_path):
    path = tmp_path / "config.json"
    value = load_config(path)
    assert value["account_email"] == ""
    assert not value["scheduler_enabled"] and value["handover_completed"]
    assert Path(value["state_file"]).is_relative_to(tmp_path)
    state = read_json(value["state_file"])
    assert not state["star_check"]["decisions"] and state["literature"]["digests"] == []
    assert value["task_name"] != "GmailActionAssistant"
    assert load_config(path)["schedule_effective_at"] == value["schedule_effective_at"]
    assert defaults(tmp_path / "other")["task_name"] != value["task_name"]


def test_switch_isolates_tokens_state_and_restores_user_cancel_protection(tmp_path):
    path = tmp_path / "config.json"
    load_config(path)
    save_account(path, "First@Example.com")
    first = read_json(path)
    state = read_json(first["state_file"])
    state["star_check"]["decisions"]["m1"] = {"suppressed_by_user": True}
    state["pending_catchup"] = {"branches": ["daily_scan"], "status": "awaiting_decision"}
    write_json(first["state_file"], state)
    token = runtime_for(first, tmp_path) / "google-token.bin"
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_bytes(b"first-encrypted-token")
    first.update(scheduler_enabled=True, credential_file="first-client.json")
    write_json(path, first)
    save_account(path, "second@example.com")
    second = read_json(path)
    assert not second["scheduler_enabled"] and not second["credential_file"]
    assert not (runtime_for(second, tmp_path) / "google-token.bin").exists()
    assert read_json(second["state_file"])["pending_catchup"] is None
    save_account(path, "first@example.com")
    restored = read_json(path)
    assert restored["state_file"] == first["state_file"] and not restored["scheduler_enabled"]
    assert restored["credential_file"] == "first-client.json" and token.read_bytes() == b"first-encrypted-token"
    assert read_json(restored["state_file"]) == state


def test_legacy_account_is_preserved_without_moving_live_records(tmp_path):
    path = tmp_path / "config.json"
    old = {**defaults(tmp_path, "original@example.com"), "skill_dir": "original-rules"}
    old.pop("account_runtime")
    write_json(path, old)
    write_json(old["state_file"], blank_state(old["account_email"]))
    save_account(path, "new@example.com")
    save_account(path, old["account_email"])
    assert read_json(path)["skill_dir"] == "original-rules"
    assert runtime_for(read_json(path), tmp_path / "runtime") == tmp_path / "runtime"


def test_invalid_or_running_switch_does_not_change_config(tmp_path):
    path = tmp_path / "config.json"
    value = load_config(path)
    original = path.read_bytes()
    with pytest.raises(ValueError):
        save_account(path, "bad@")
    assert path.read_bytes() == original
    with run_lock(Path(value["state_file"]).with_suffix(".program.lock")):
        with pytest.raises(RuntimeError):
            save_account(path, "other@example.com")
    assert path.read_bytes() == original


def test_fresh_state_can_finish_empty_complete_scan(tmp_path):
    value = {**defaults(tmp_path, CONFIG["account_email"], NOW), "schedule_effective_at": NOW.isoformat()}
    write_json(value["state_file"], blank_state(value["account_email"], NOW))
    api = FakeGoogle()
    model = FakeModel()
    result = Engine(value, lambda: api, model, tmp_path / "runtime").run(manual=True, now=NOW)
    assert result["status"] == "complete"
    saved = read_json(value["state_file"])
    assert saved["daily_scan"]["last_full_successful_scan_at"] and saved["literature"]["successful_scan_through"]


def test_uninstalled_codex_is_a_connection_status_not_a_crash(tmp_path):
    obj = Classifier({"skill_dir": str(Path(__file__).resolve().parents[1] / "rules"), "codex_executable": ""}, tmp_path)
    assert not obj.logged_in()


def test_desktop_switch_clears_context_and_restores_encrypted_history(tmp_path):
    rule = tmp_path / "rules/references/workflow.md"
    rule.parent.mkdir(parents=True)
    rule.write_text("test shared workflow", encoding="utf-8")
    path = tmp_path / "config.json"
    load_config(path)
    save_account(path, "one@example.com")
    app = Desktop(load_config(path), lambda: load_config(path))
    app.chat.messages = [{"role": "user", "content": "Only account one history"}]
    app.chat.sync_current()
    app.chat.persist()
    app.chat.context["mail"] = "Private current selection"
    app.starred_items["old-id"] = {"id": "old-id"}
    save_account(path, "two@example.com")
    app.load_profile()
    assert not app.chat.messages and not app.chat.context and not app.starred_items
    assert app.model.runtime == runtime_for(load_config(path), tmp_path)
    assert app.snapshot()["account"] == "two@example.com"
    save_account(path, "one@example.com")
    app.load_profile()
    assert app.chat.messages[0]["content"] == "Only account one history"
    assert not app.chat.context


def test_first_plan_activation_starts_now_only_after_successful_registration(tmp_path, monkeypatch):
    import main
    path = tmp_path / "config.json"
    value = defaults(tmp_path, "one@example.com", parse("2026-10-01T00:00:00Z"))
    write_json(path, value)
    monkeypatch.setattr(main, "CONFIG", path)
    monkeypatch.setattr(main, "utc_now", lambda: NOW)
    monkeypatch.setattr(main, "health", lambda _: {"ready_for_handover": True})
    captured = []
    monkeypatch.setattr(main, "install_personal_schedule", lambda candidate, previous: captured.append(candidate.copy()))
    main.enable_schedule()
    saved = read_json(path)
    assert saved["schedule_effective_at"] == NOW.isoformat() and saved["has_enabled_schedule"]
    assert not due_plan(saved, blank_state(saved["account_email"], NOW), NOW)
    assert captured[0]["task_name"] == value["task_name"]


def test_no_plan_activation_on_failed_connection(tmp_path, monkeypatch):
    import main
    path = tmp_path / "config.json"
    write_json(path, defaults(tmp_path, "one@example.com"))
    original = path.read_bytes()
    monkeypatch.setattr(main, "CONFIG", path)
    monkeypatch.setattr(main, "health", lambda _: {"ready_for_handover": False})
    monkeypatch.setattr(main, "install_personal_schedule", lambda *_: pytest.fail("must not register"))
    with pytest.raises(RuntimeError):
        main.enable_schedule()
    assert path.read_bytes() == original


def test_share_package_excludes_live_configuration_and_private_data(tmp_path):
    root = Path(__file__).resolve().parents[1]
    destination = tmp_path / "share.zip"
    build(root, destination)
    with ZipFile(destination) as package:
        names = package.namelist()
        assert all(not any(part in n.split("/") for part in ("runtime", "accounts", "backups", "tests", "__pycache__")) for n in names)
        assert not any(n.endswith("config.json") or n.endswith(".lnk") for n in names)
        assert any(n.endswith("账户登录与接入教程.md") for n in names)
        assert any(n.endswith("rules/references/workflow.md") for n in names)
        for name in names:
            if name.endswith((".py", ".pyw", ".html", ".js", ".md", ".ps1")) and "/vendor/" not in name:
                contents = package.read(name).decode("utf-8-sig")
                assert "user@example.com" not in contents
                assert "C:/Users/YOUR_USER" not in contents and "C:\\Users\\YOUR_USER" not in contents
