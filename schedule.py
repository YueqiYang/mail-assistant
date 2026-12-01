from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo


def parse(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def utc_now():
    return datetime.now(timezone.utc)


def catchup_extension_plan(config, state, now):
    """Find scheduled work newer than the pending catch-up, without moving cursors."""
    pending = state.get("pending_catchup") or {}
    slots = pending.get("missed_scheduled_times") or []
    if not slots:
        slots = [w["to"] for w in pending.get("ranges", {}).values() if w.get("to")]
    if not slots:
        return None
    plan = due_plan(config, {**state, "pending_catchup": None}, now)
    if not plan or parse(plan["slot"]) <= max(map(parse, slots)):
        return None
    return plan


def stamps(config, start, end):
    zone = ZoneInfo(config["timezone"])
    day = start.astimezone(zone).date()
    last_day = end.astimezone(zone).date()
    while day <= last_day:
        for clock in config["email_check_times"]:
            hour, minute = map(int, clock.split(":"))
            when = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)
            if start < when <= end:
                yield when
        day += timedelta(days=1)


def due_plan(config, state, now):
    """Uneven intervals are normal; use actual schedule slots, never elapsed-gap heuristics."""
    if "preferences" in config:
        return personalized_plan(config, state, now)
    if state.get("pending_catchup"):
        return {"pending": True, "branches": state["pending_catchup"]["branches"]}
    effective = parse(config.get("schedule_effective_at"))
    if not effective or now <= effective:
        return None
    backend = state.get("background_program", {})
    last = parse(backend.get("last_handled_slot")) or effective
    slots = list(stamps(config, last, now))
    if not slots:
        return None
    latest = slots[-1]
    daily = state["daily_scan"]
    first_daily = parse(state["first_daily_due_at"])
    last_daily = parse(daily.get("last_full_successful_scan_at"))
    identified = parse(daily.get("last_identification_completed_at"))
    calendar_synced = parse(daily.get("last_calendar_sync_completed_at"))
    def daily_handled(when):
        return bool(last_daily and last_daily >= when or identified and calendar_synced and identified >= when and calendar_synced >= when)
    skipped_day = backend.get("daily_skipped_date")
    due_daily_slots = [s for s in slots if s.strftime("%H:%M") == config["daily_todo_scan_time"] and s >= first_daily]
    needs_daily = any(not daily_handled(s) and skipped_day != s.date().isoformat() for s in due_daily_slots)
    # A prior 9am remains unresolved at 2pm/8pm even if a separate star run succeeded.
    local = now.astimezone(ZoneInfo(config["timezone"]))
    h, m = map(int, config["daily_todo_scan_time"].split(":"))
    today_daily = local.replace(hour=h, minute=m, second=0, microsecond=0)
    needs_daily |= today_daily >= first_daily and now >= today_daily and not daily_handled(today_daily) and skipped_day != local.date().isoformat()
    literature = state.get("literature", {})
    first_literature = parse(literature.get("first_due_at"))
    last_literature = parse(literature.get("successful_scan_through"))
    literature_day = backend.get("literature_skipped_date")
    needs_literature = bool(first_literature and today_daily >= first_literature and now >= today_daily
                            and not (last_literature and last_literature >= today_daily)
                            and literature_day != local.date().isoformat())
    failed = bool(state["star_check"].get("connection_failure") or daily.get("unfinished_range")
                  or needs_literature and literature.get("unfinished_range"))
    late = now - latest > timedelta(minutes=1)
    return {"pending": False, "branches": ["star_check"] + (["daily_scan"] if needs_daily else []) + (["literature"] if needs_literature else []),
            "catchup": len(slots) > 1 or late or failed or (needs_daily or needs_literature) and latest.strftime("%H:%M") != config["daily_todo_scan_time"],
            "slots": [s.isoformat() for s in slots], "slot": latest.isoformat()}


def personalized_plan(config, state, now):
    from preferences import preferences, branch_stamps
    if state.get("pending_catchup"):
        return {"pending": True, "branches": state["pending_catchup"]["branches"]}
    backend = state.get("background_program", {})
    found = {}
    for branch, settings in preferences(config)["schedules"].items():
        if not settings["enabled"]:
            continue
        effective = parse(settings.get("effective_at") or config.get("schedule_effective_at"))
        if not effective or now <= effective:
            continue
        info = state.get(branch, {})
        progress = info.get("successful_scan_through") if branch != "daily_scan" else info.get("last_full_successful_scan_at")
        if branch == "daily_scan" and info.get("last_identification_completed_at") and info.get("last_calendar_sync_completed_at"):
            progress = max(t for t in (parse(progress), min(parse(info["last_identification_completed_at"]), parse(info["last_calendar_sync_completed_at"]))) if t).isoformat()
        last = max(t for t in (effective, parse(backend.get("branch_last_handled_slots", {}).get(branch)),
                              parse(backend.get("last_handled_slot")) if "branch_last_handled_slots" not in backend else None, parse(progress)) if t)
        first = parse(state.get("first_daily_due_at") if branch == "daily_scan" else info.get("first_due_at"))
        slots = [s for s in branch_stamps(config, branch, last, now) if not first or s >= first]
        if slots:
            found[branch] = slots
    if not found:
        return None
    all_slots = sorted(set(s for slots in found.values() for s in slots))
    failed = any(state.get(b, {}).get("unfinished_range") or state.get(b, {}).get("connection_failure") for b in found)
    return {"pending": False, "branches": list(found), "branch_slots": {b: stamps[-1].isoformat() for b, stamps in found.items()},
            "catchup": failed or any(len(slots) > 1 or now - slots[-1] > timedelta(minutes=1) for slots in found.values()),
            "slots": [s.isoformat() for s in all_slots], "slot": all_slots[-1].isoformat()}
