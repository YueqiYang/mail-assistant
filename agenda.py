"""Bounded calendar and Tasks views, with editable identity and time metadata."""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from schedule import parse, utc_now
from fast_reads import parallel_map
from google_api import Google
from operation_control import checkpoint
from scan_control import ScanCancelled
from copy import deepcopy
from calendar_colors import item_color, legacy_palette


def period_bounds(period, now, timezone="Asia/Shanghai"):
    zone = ZoneInfo(timezone)
    today = now.astimezone(zone).date()
    if period in ("today", "undated"):
        start, end = today, today + timedelta(days=1)
    elif period == "overdue":
        start, end = today, today + timedelta(days=1)
    elif period == "week":
        start = today - timedelta(days=today.weekday())
        end = start + timedelta(days=7)
    elif period == "month":
        start = today.replace(day=1)
        end = date(start.year + 1, 1, 1) if start.month == 12 else date(start.year, start.month + 1, 1)
    else:
        raise ValueError("Unknown agenda period")
    return datetime.combine(start, time.min, zone), datetime.combine(end, time.min, zone)


def read_agenda(value, period, api, now=None, anchor=None, calendar_grid=False, palette_fresh=False):
    checkpoint()
    now = now or utc_now()
    zone = ZoneInfo(value.get("timezone", "Asia/Shanghai"))
    bounds_now = datetime.combine(date.fromisoformat(anchor), time.min, zone) if anchor else now
    start, end = period_bounds(period, bounds_now, value.get("timezone", "Asia/Shanghai"))
    view_start, view_end = start, end
    if calendar_grid and period == "month":
        start -= timedelta(days=start.weekday())
        end += timedelta(days=(-end.weekday()) % 7)
    if api.profile().get("emailAddress", "").lower() != value["account_email"].lower():
        raise RuntimeError("Google 账号不匹配，请重新连接正确账号。")
    result = {"period": period, "start": view_start.date().isoformat(),
              "end": (view_end.date() - timedelta(days=1)).isoformat(), "read_at": now.isoformat(),
              "grid_start": start.date().isoformat(), "grid_end": end.date().isoformat(), "timezone": str(zone),
              "dated": [], "undated": [], "errors": []}
    def fetch(kind):
        try:
            if kind == 'colors':
                return (api.calendar_palette(fresh=True) if palette_fresh else api.calendar_palette()) if callable(getattr(api, 'calendar_palette', None)) else legacy_palette()
            return (api.events(start, end) if kind == "calendar" and period not in ("overdue", "undated") else
                    [] if kind == "calendar" else list(api.pages("tasks", "/users/@me/lists", params={"maxResults": 100})))
        except ScanCancelled:
            raise
        except Exception as exc:
            return exc
    events, list_result, palette = parallel_map(fetch, ["calendar", "tasks", "colors"])
    if isinstance(palette, Exception):
        palette = legacy_palette('Google 色板暂未同步，保留已有颜色；请稍后刷新颜色。')
    result['calendar_colors'] = palette
    checkpoint()
    try:
        if isinstance(events, Exception):
            raise events
        for event in events:
            checkpoint()
            if (event.get('extendedProperties', {}).get('private', {}).get('gmailAssistantCompletedAt')
                    or event.get("status") == "cancelled") or any(
                    guest.get("self") and guest.get("responseStatus") == "declined"
                    for guest in event.get("attendees", [])):
                continue
            original = event.get("start", {})
            if original.get("date"):
                first = date.fromisoformat(original["date"])
                last = date.fromisoformat(event.get("end", {}).get("date", original["date"]))
                if last <= start.date() or first >= end.date():
                    continue
                when = first.strftime("%m月%d日") + " 全天"
                if last - first > timedelta(days=1):
                    when = f"{first:%m月%d日}–{last - timedelta(days=1):%m月%d日} 全天"
                sort = datetime.combine(first, time.min, start.tzinfo).isoformat()
            elif original.get("dateTime"):
                first = parse(original["dateTime"]).astimezone(start.tzinfo)
                last = parse(event.get("end", {}).get("dateTime", original["dateTime"])).astimezone(start.tzinfo)
                if last <= start or first >= end:
                    continue
                when = first.strftime("%m月%d日 %H:%M")
                sort = first.isoformat()
            else:
                continue
            result["dated"].append({"title": event.get("summary") or "（无标题）", "when": when,
                                    "sort": sort, "source": "主日历", "url": event.get("htmlLink", ""),
                                    "kind": "calendar", "id": event.get("id", ""),
                                    "etag": event.get("etag", ""), "all_day": bool(original.get("date")),
                                    "start": original.get("date") or first.isoformat(),
                                    "end": event.get("end", {}).get("date") or last.isoformat(),
                                    "editable": calendar_editable(event, value["account_email"]),
                                    "completable": calendar_completable(event, value['account_email']),
                                    "recurring": bool(event.get("recurringEventId")), **item_color(event, palette),
                                    "location": event.get("location", ""), "has_guests": bool(event.get("attendees")),
                                    "detail_complete": True,
                                    "notes": event.get("description", "")})
    except ScanCancelled:
        raise
    except Exception as exc:
        result["errors"].append("主日历未能完整读取：" + (
            str(exc) if isinstance(exc, RuntimeError) else "请检查网络和授权后重试。"))
    try:
        if isinstance(list_result, Exception):
            raise list_result
        lists = list_result
    except Exception as exc:
        lists = []
        result["errors"].append("Google Tasks 任务列表未能读取：" + (
            str(exc) if isinstance(exc, RuntimeError) else "请检查网络和授权后重试。"))
    def fetch_tasks(task_list):
        try:
            checkpoint()
            return api.tasks(task_list["id"], active_only=True) if isinstance(api, Google) else api.tasks(task_list["id"])
        except ScanCancelled:
            raise
        except Exception as exc:
            return exc
    task_results = parallel_map(fetch_tasks, lists)
    checkpoint()
    for task_list, tasks in zip(lists, task_results):
        try:
            if isinstance(tasks, Exception):
                raise tasks
            for task in tasks:
                checkpoint()
                if task.get("deleted") or task.get("hidden") or task.get("status") == "completed":
                    continue
                item = {"title": task.get("title") or "（无标题）",
                        "source": "Tasks · " + (task_list.get("title") or "任务列表"),
                        "url": task.get("webViewLink", ""), "kind": "task", "id": task.get("id", ""),
                        "list_id": task_list["id"], "etag": task.get("etag", ""), "notes": task.get("notes", ""),
                        "all_day": True, "due": (task.get("due") or "")[:10], "editable": not bool(task.get("assignmentInfo"))}
                item["detail_complete"] = True
                if not task.get("due"):
                    result["undated"].append({**item, "when": "未定日期"})
                    continue
                # Tasks' due field represents a calendar date; its time portion is not a deadline.
                due = date.fromisoformat(task["due"][:10])
                if period != "undated" and (due < start.date() if period == "overdue" else start.date() <= due < end.date()):
                    result["dated"].append({**item, "when": due.strftime("%m月%d日"),
                                            "sort": datetime.combine(due, time.min, start.tzinfo).isoformat()})
        except ScanCancelled:
            raise
        except Exception as exc:
            result["errors"].append(f"Tasks 列表“{task_list.get('title') or '任务列表'}”未能完整读取：" + (
                str(exc) if isinstance(exc, RuntimeError) else "请检查网络和授权后重试。"))
    result["dated"].sort(key=lambda item: (item["sort"], item["title"]))
    if period == "overdue":
        from storage import read_json
        from pathlib import Path
        state_path = value.get("state_file")
        if state_path and Path(state_path).exists():
            state = read_json(state_path)
            for key, record in state.get("calendar_sync", {}).get("items", {}).items():
                action = record.get("action", {})
                raw_deadline = record.get("deadline") or action.get("deadline", "")
                if (record.get("action_status", action.get("status")) in ("completed", "cancelled")
                        or record.get("protected_by_user") == "deleted" or not raw_deadline):
                    continue
                overdue = (date.fromisoformat(raw_deadline) < start.date() if len(raw_deadline) == 10
                           else parse(raw_deadline) < now)
                if not overdue:
                    continue
                try:
                    current = api.event(record["event_id"])
                    if (current.get("status") == "cancelled" or
                            current.get('extendedProperties', {}).get('private', {}).get('gmailAssistantCompletedAt')):
                        continue
                    deadline = current.get("start", {})
                    if deadline.get("date"):
                        passed = date.fromisoformat(deadline["date"]) < start.date()
                        when = deadline["date"]
                    elif deadline.get("dateTime"):
                        passed = parse(deadline["dateTime"]) < now
                        when = parse(deadline["dateTime"]).astimezone(start.tzinfo).strftime("%Y-%m-%d %H:%M")
                    else:
                        continue
                    if passed:
                        result["dated"].append({"kind": "calendar", "id": record["event_id"],
                            "title": current.get("summary") or action.get("title", "截止事项"),
                            "when": when + " · 需核实是否已完成", "source": "已同步的邮件截止事项",
                            "url": current.get("htmlLink", record.get("url", "")),
                            'etag': current.get('etag', ''), 'editable': calendar_editable(current, value['account_email']),
                            'completable': calendar_completable(current, value['account_email']),
                            "notes": current.get("description", "")[:1200]})
                except ScanCancelled:
                    raise
                except Exception:
                    result["errors"].append("一项已同步截止事项的当前状态未能核对，请刷新后重试。")
            for question in state.get("reported_items", {}).items():
                key, text = question
                if key.startswith("expired_"):
                    result["dated"].append({"kind": "expired_notice", "id": key,
                        "title": text.split("\n")[0], "when": "首次发现时已过期", "source": "待人工处理的邮件义务",
                        "url": next((line for line in text.splitlines() if line.startswith("https://mail.google.com/")), "")})
    return result


def project_agenda(snapshot, period, now=None, anchor=None, calendar_grid=False):
    """Reuse a complete calendar interval and its undated Tasks without new I/O."""
    if period == 'overdue':
        return None
    now = now or utc_now()
    zone = ZoneInfo(snapshot.get('timezone', 'Asia/Shanghai'))
    bounds_now = datetime.combine(date.fromisoformat(anchor), time.min, zone) if anchor else now
    start, end = period_bounds(period, bounds_now, str(zone))
    view_start, view_end = start, end
    if calendar_grid and period == 'month':
        start -= timedelta(days=start.weekday())
        end += timedelta(days=(-end.weekday()) % 7)
    if period != 'undated' and (snapshot['grid_start'] > start.date().isoformat() or snapshot['grid_end'] < end.date().isoformat()):
        return None
    result = deepcopy(snapshot)
    result.update(period=period, start=view_start.date().isoformat(), end=(view_end.date()-timedelta(days=1)).isoformat(),
                  grid_start=start.date().isoformat(), grid_end=end.date().isoformat(), dated=[])
    if period != 'undated':
        for item in snapshot['dated']:
            if item['kind'] == 'task':
                inside = start.date().isoformat() <= item['due'] < end.date().isoformat()
            else:
                first = datetime.combine(date.fromisoformat(item['start']), time.min, zone) if item['all_day'] else parse(item['start'])
                last = datetime.combine(date.fromisoformat(item['end']), time.min, zone) if item['all_day'] else parse(item['end'])
                inside = first < end and last > start
            if inside:
                result['dated'].append(deepcopy(item))
    return result


def calendar_editable(event, account):
    organizer = event.get("organizer", {})
    return bool(event.get("etag") and (organizer.get("self") or organizer.get("email", "").lower() == account.lower())
                and not event.get("locked") and event.get("eventType", "default") == "default")


def calendar_completable(event, account):
    return bool(calendar_editable(event, account) and event.get('status') != 'cancelled'
                and event.get('extendedProperties', {}).get('private', {}).get('gmailAssistantKey')
                and not event.get('attendees') and not event.get('recurringEventId') and not event.get('recurrence'))
