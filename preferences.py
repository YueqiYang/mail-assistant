"""Validated user preferences shared by the UI, scanner and Windows scheduler."""
import copy
import re
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from schedule import parse, utc_now
from storage import read_json, write_json, run_lock

BRANCHES = ("star_check", "daily_scan", "literature")
DEFAULT_FILTERS = ["@linkedin.com", "@researchgate.net", "postmaster"]
DEFAULT_KEYWORDS = ["类固醇激素与神经系统", "激素动态与检测", "应激神经生物学", "性激素与神经调控",
                    "神经内分泌", "基因编码荧光探针", "荧光蛋白"]


def preferences(config):
    stored = config.get("preferences", {})
    schedules = {}
    for branch in BRANCHES:
        default_times = config["email_check_times"] if branch == "star_check" else [config["daily_todo_scan_time"]]
        schedules[branch] = {"enabled": True, "frequency": "daily", "times": default_times,
                             "weekdays": [0, 1, 2, 3, 4], "interval_days": 1,
                             "effective_at": config.get("schedule_effective_at")}
        schedules[branch].update(stored.get("schedules", {}).get(branch, {}))
    return {"schedules": copy.deepcopy(schedules), "research_keywords": list(stored.get("research_keywords", DEFAULT_KEYWORDS)),
            "theme": stored.get("theme", "light"), "language": stored.get("language", "zh"),
            "literature_sources": {k: stored.get("literature_sources", {}).get(k, default) for k, default in (("email", True), ("zotero", False))},
            "zotero_database": stored.get("zotero_database", ""),
            "scan_filtered_senders": list(stored.get("scan_filtered_senders", DEFAULT_FILTERS))}


def validate(payload):
    if not isinstance(payload, dict) or payload.get("theme") not in ("light", "dark", "system"):
        raise ValueError("请选择浅色、深色或跟随系统。")
    language = payload.get("language", "zh")
    if language not in ("zh", "en"):
        raise ValueError("请选择中文或英文界面。")
    keywords = payload.get("research_keywords")
    if not isinstance(keywords, list) or not 1 <= len(keywords) <= 40 or any(not isinstance(k, str) or not k.strip() or len(k) > 160 for k in keywords):
        raise ValueError("请输入 1–40 个研究关键词，每项不超过 160 字。")
    result = {"language": language, "theme": payload["theme"], "research_keywords": list(dict.fromkeys(k.strip() for k in keywords)), "schedules": {}}
    sources = payload.get("literature_sources", {"email": True, "zotero": False})
    if not isinstance(sources, dict) or any(type(sources.get(k, False)) is not bool for k in ("email", "zotero")) or not any(sources.get(k, False) for k in ("email", "zotero")):
        raise ValueError("请至少选择一个文献来源：订阅邮件或 Zotero Feeds。")
    database = payload.get("zotero_database", "")
    if not isinstance(database, str) or len(database) > 2000 or any(ord(c) < 32 for c in database):
        raise ValueError("Zotero 数据库路径无效。")
    result.update(literature_sources={k:sources.get(k, False) for k in ("email","zotero")}, zotero_database=database.strip())
    filters = payload.get("scan_filtered_senders", DEFAULT_FILTERS)
    if not isinstance(filters, list) or len(filters) > 100 or any(not isinstance(entry, str) or len(entry) > 254 or not re.fullmatch(r"(?:[A-Za-z0-9_.+\-]+)?(?:@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+)?", entry.strip()) or not entry.strip() for entry in filters):
        raise ValueError("过滤规则最多 100 项，每行填写邮箱地址、@域名，或 postmaster 这样的邮箱用户名。")
    result["scan_filtered_senders"] = list(dict.fromkeys(entry.strip().casefold() for entry in filters))
    for branch in BRANCHES:
        s = payload.get("schedules", {}).get(branch)
        if not isinstance(s, dict) or type(s.get("enabled")) is not bool or s.get("frequency") not in ("daily", "weekdays", "weekly", "interval"):
            raise ValueError("任务开关或执行频率无效。")
        times = s.get("times")
        if not isinstance(times, list) or not 1 <= len(times) <= 12 or any(not isinstance(t, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", t) for t in times):
            raise ValueError("每项任务须设置 1–12 个时间，格式为 HH:MM，例如 09:00、14:00。")
        weekdays = s.get("weekdays", [0, 1, 2, 3, 4])
        interval = s.get("interval_days", 1)
        if not isinstance(weekdays, list) or any(type(d) is not int or not 0 <= d <= 6 for d in weekdays) or (s["frequency"] == "weekly" and not weekdays):
            raise ValueError("每周运行至少选择一个星期。")
        if type(interval) is not int or not 1 <= interval <= 30:
            raise ValueError("间隔天数须为 1–30 天。")
        result["schedules"][branch] = {"enabled": s["enabled"], "frequency": s["frequency"],
            "times": sorted(set(times)), "weekdays": sorted(set(weekdays)), "interval_days": interval}
    return result


def enabled_branches(config):
    return [b for b, s in preferences(config)["schedules"].items() if s["enabled"]]


def branch_stamps(config, branch, start, end):
    s = preferences(config)["schedules"][branch]
    if not s["enabled"]:
        return
    zone = ZoneInfo(config["timezone"])
    effective = parse(s.get("effective_at") or config.get("schedule_effective_at"))
    day = max(start, effective or start).astimezone(zone).date()
    end_day = end.astimezone(zone).date()
    anchor = (effective or start).astimezone(zone).date()
    while day <= end_day:
        frequency = s["frequency"]
        eligible = (frequency == "daily" or frequency == "weekdays" and day.weekday() < 5 or
                    frequency == "weekly" and day.weekday() in s["weekdays"] or
                    frequency == "interval" and (day - anchor).days % s["interval_days"] == 0)
        if eligible:
            for clock in s["times"]:
                hour, minute = map(int, clock.split(":"))
                when = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)
                if start < when <= end and (not effective or when > effective):
                    yield when
        day += timedelta(days=1)


def next_scheduled(config, now=None):
    now = now or utc_now()
    candidates = [stamp for branch in enabled_branches(config) for stamp in branch_stamps(config, branch, now, now + timedelta(days=32))]
    return min(candidates).isoformat() if candidates else None


def save_preferences(path, payload, installer=None, now=None):
    now = now or utc_now()
    new = validate(payload)
    with run_lock(path.with_suffix(".settings.lock")):
        config = read_json(path)
        with run_lock(Path(config["state_file"]).with_suffix(".program.lock")):
            old = preferences(config)
            for branch in BRANCHES:
                before = {k: v for k, v in old["schedules"][branch].items() if k != "effective_at"}
                changed = before != new["schedules"][branch]
                new["schedules"][branch]["effective_at"] = now.isoformat() if changed else old["schedules"][branch].get("effective_at")
            candidate = {**config, "preferences": new}
            schedules_changed = new["schedules"] != old["schedules"]
            # Install from a temporary candidate and verify before replacing live config.
            if config.get("scheduler_enabled") and schedules_changed:
                if not installer:
                    raise RuntimeError("Windows 计划更新不可用，设置尚未保存。")
                installer(candidate, config)
            state = read_json(config["state_file"])
            pending = state.get("pending_catchup")
            if pending:
                removed = [b for b in pending["branches"] if not new["schedules"][b]["enabled"]]
                if removed:
                    state.setdefault("catchup_decisions", []).append({"status": "feature_disabled", "branches": removed,
                        "ranges": {b: pending.get("ranges", {}).get(b) for b in removed}, "decided_at": now.isoformat()})
                    pending["branches"] = [b for b in pending["branches"] if b not in removed]
                    pending["ranges"] = {b: v for b, v in pending.get("ranges", {}).items() if b not in removed}
                    if not pending["branches"]:
                        state["pending_catchup"] = None
                    write_json(config["state_file"], state)
            write_json(path, candidate)
    return {"status": "saved", "preferences": new}
