"""Portable first-run setup and isolated local Google account profiles."""
import hashlib
import os
import re
import shutil
from pathlib import Path
from preferences import preferences
from schedule import utc_now
from storage import read_json, write_json, run_lock


def normalize_email(value):
    email = str(value or "").strip().lower()
    if not re.fullmatch(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+", email) or len(email) > 254:
        raise ValueError("请输入完整的 Google 邮箱地址。")
    return email


def runtime_for(value, fallback):
    return Path(value.get("account_runtime") or fallback)


def detect_codex(current=""):
    if current and Path(current).is_file():
        return current
    candidates = [shutil.which("codex.exe"), shutil.which("codex"),
                  str(Path.home() / ".local/bin/codex.exe")]
    base = Path(os.environ.get("LOCALAPPDATA", "")) / "OpenAI/Codex/bin"
    if base.is_dir():
        candidates += [str(p) for p in sorted(base.glob("*/codex.exe"), key=lambda p: p.stat().st_mtime, reverse=True)]
    # npm's .cmd wrapper cannot be launched with shell=False. Locate its native binary.
    npm = Path(os.environ.get("APPDATA", "")) / "npm/node_modules/@openai/codex"
    if npm.is_dir():
        candidates += [str(p) for p in npm.glob("**/codex.exe")]
    return next((c for c in candidates if c and Path(c).is_file() and Path(c).suffix.lower() == ".exe"), "")


def blank_state(email, now=None):
    stamp = (now or utc_now()).isoformat()
    return {"schema_version": 1, "account_email": email, "timezone": "Asia/Shanghai",
            "stars_enabled_at": stamp, "first_daily_due_at": stamp,
            "daily_scan": {"status": "not_started", "unfinished_range": None},
            "star_check": {"status": "not_started", "decisions": {}, "pending_write_attempts": {}},
            "calendar_sync": {"items": {}, "pending": []},
            "google_tasks": {"items": {}, "pending_undated_tasks": [], "action_aliases": {}},
            "literature": {"enabled_at": stamp, "first_due_at": stamp, "decisions": {}, "articles": {},
                           "digests": [], "segment_decisions": {}, "article_aliases": {}, "status": "not_started"},
            "pending_catchup": None, "catchup_decisions": [], "pending_date_questions": [],
            "reported_items": {}, "background_program": {}}


def defaults(root, email="", now=None):
    root = Path(root).resolve()
    ident = hashlib.sha256(email.encode()).hexdigest()[:20] if email else "setup"
    profile = root / "accounts" / ident
    stamp = (now or utc_now()).isoformat()
    value = {"account_email": email, "timezone": "Asia/Shanghai", "calendar_id": "primary",
             "email_check_times": ["09:00", "14:00", "20:00"], "daily_todo_scan_time": "09:00",
             "state_file": str(profile / "state.json"), "account_runtime": str(profile / "runtime"),
             "skill_dir": str(root / "rules"), "codex_executable": detect_codex(),
             "credential_file": str(root / 'google-desktop-client.json') if (root / 'google-desktop-client.json').is_file() else "",
             "scheduler_enabled": False, "handover_completed": True, "schedule_effective_at": stamp,
             "cloud_sync_enabled": False,
             "installation_kind": "standalone", "has_enabled_schedule": False,
             "task_name": "GmailActionAssistant-" + hashlib.sha256(str(root).lower().encode()).hexdigest()[:10],
             "star_overlap_minutes": 30, "daily_overlap_hours": 48, "initial_daily_lookback_days": 7,
             "chat_model": "gpt-6.1-sol", "chat_reasoning_effort": "low"}
    value["preferences"] = preferences(value)
    return value


def load_config(path):
    path = Path(path)
    if not path.exists():
        with run_lock(path.with_suffix(".setup.lock")):
            if not path.exists():
                value = defaults(path.parent)
                write_json(value["state_file"], blank_state(""))
                write_json(path, value)
    value = read_json(path)
    value["codex_executable"] = detect_codex(value.get("codex_executable", ""))
    return value


def save_account(path, email):
    path = Path(path)
    email = normalize_email(email)
    with run_lock(path.with_suffix(".settings.lock")):
        old = load_config(path)
        with run_lock(Path(old["state_file"]).with_suffix(".program.lock")):
            if email == old.get("account_email", "").lower():
                return {"status": "unchanged", "account": email}
            archive = path.parent / "accounts" / "profiles.json"
            records = read_json(archive) if archive.exists() else {}
            if old.get("account_email"):
                records[old["account_email"].lower()] = {**old, "scheduler_enabled": False}
            value = records.get(email) or defaults(path.parent, email)
            value = {**value, "codex_executable": old.get("codex_executable", ""),
                     "task_name": old["task_name"], "scheduler_enabled": False}
            if not Path(value["state_file"]).exists():
                write_json(value["state_file"], blank_state(email))
            records[email] = value
            write_json(archive, records)
            write_json(path, value)
    return {"status": "complete", "account": email,
            "notices": ["已切换 Google 账号，后台计划已暂停。请连接并检查后重新启用；原账号记录已保留。"]}


def account_summary(value, root):
    archive = Path(root) / "accounts/profiles.json"
    known = list(read_json(archive)) if archive.exists() else []
    if value.get("account_email") and value["account_email"] not in known:
        known.append(value["account_email"])
    return {"known_accounts": sorted(known), "google_config_selected": bool(value.get("credential_file")),
            "google_config_name": Path(value.get("credential_file", "")).name if value.get("credential_file") else "",
            "codex_found": bool(value.get("codex_executable")),
            "codex_name": Path(value.get("codex_executable", "")).name if value.get("codex_executable") else "",
            "needs_setup": not value.get("account_email")}
