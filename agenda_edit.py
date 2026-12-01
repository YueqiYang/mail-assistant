"""Explicit calendar/task edits: latest version check, conditional write, readback, user protection."""
import hashlib
import json
import re
import time
from datetime import date
from pathlib import Path
from urllib.parse import quote

from agenda import calendar_editable, calendar_completable
from google_api import ApiError
from maintenance import confirm_account
from operation_control import checkpoint, protect_write
from schedule import parse, utc_now
from storage import read_json, run_lock, write_json
from calendar_colors import item_color, legacy_palette


def text(value, field, maximum, required=False):
    item = value.get(field, "")
    if not isinstance(item, str) or len(item) > maximum or required and not item.strip():
        raise RuntimeError("事项内容不完整或过长，请检查标题和详情。")
    return item.strip() if field == "title" else item


def day(raw):
    if not isinstance(raw, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        raise RuntimeError("日期格式无效。")
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise RuntimeError("日期无效。") from None


def times(data, timezone):
    if data.get("all_day") is True:
        start, end = day(data.get("start")), day(data.get("end"))
        if end <= start:
            raise RuntimeError("结束日期必须晚于开始日期。")
        return {"start": {"date": start.isoformat(), "dateTime": None, "timeZone": None},
                "end": {"date": end.isoformat(), "dateTime": None, "timeZone": None}}
    try:
        start, end = parse(data["start"]), parse(data["end"])
        if not start or not end or start.utcoffset() is None or end.utcoffset() is None or end <= start:
            raise ValueError()
    except (KeyError, ValueError, TypeError):
        raise RuntimeError("请填写有效的开始与结束时间，结束时间须晚于开始时间。") from None
    return {"start": {"dateTime": start.isoformat(), "timeZone": timezone, "date": None},
            "end": {"dateTime": end.isoformat(), "timeZone": timezone, "date": None}}


def reference(data):
    kind, ident = data.get("kind"), data.get("id")
    if kind not in ("calendar", "task") or not isinstance(ident, str) or not 1 <= len(ident) <= 1024:
        raise RuntimeError("请选择有效的日历事项或任务。")
    if kind == "calendar":
        return kind, "/calendars/primary/events/" + quote(ident, safe="")
    list_id = data.get("list_id")
    if not isinstance(list_id, str) or not 1 <= len(list_id) <= 1024:
        raise RuntimeError("任务列表无效。")
    return "tasks", f"/lists/{quote(list_id, safe='')}/tasks/{quote(ident, safe='')}"


def detail(value, data, current, api=None):
    if current.get("status") == "cancelled" or current.get("deleted"):
        raise RuntimeError("事项已删除，请刷新日历。")
    common = {"kind": data["kind"], "id": current["id"], "etag": current.get("etag", ""),
              "title": current.get("summary" if data["kind"] == "calendar" else "title", ""),
              "notes": current.get("description" if data["kind"] == "calendar" else "notes", ""),
              "url": current.get("htmlLink", current.get("webViewLink", ""))}
    if data["kind"] == "task":
        return {**common, "list_id": data["list_id"], "due": (current.get("due") or "")[:10],
                "editable": bool(current.get("etag")) and not bool(current.get("assignmentInfo")), "all_day": True}
    palette = api.calendar_palette() if callable(getattr(api, 'calendar_palette', None)) else legacy_palette()
    return {**common, "editable": calendar_editable(current, value["account_email"]),
            'completable': calendar_completable(current, value['account_email']),
            "all_day": bool(current.get("start", {}).get("date")),
            "start": current.get("start", {}).get("date") or current.get("start", {}).get("dateTime", ""),
            "end": current.get("end", {}).get("date") or current.get("end", {}).get("dateTime", ""),
            "location": current.get("location", ""), **item_color(current, palette), 'calendar_colors': palette,
            "recurring": bool(current.get("recurringEventId")), "has_guests": bool(current.get("attendees"))}


def read_item(value, api, data):
    service, path = reference(data)
    confirm_account(api, value)
    current = api.cached_item(service, path) if callable(getattr(api, "cached_item", None)) else None
    return detail(value, data, current or api.call(service, path), api)


def matches(current, wanted, kind, default_reminders=None):
    for field, expected in wanted.items():
        actual = current.get(field, "opaque" if field == "transparency" else "" if isinstance(expected, str) else None)
        if field == "extendedProperties":
            if (actual or {}).get("private", {}).get("gmailAssistantManual") != expected["private"]["gmailAssistantManual"]:
                return False
            continue
        if kind == "calendar" and field in ("start", "end"):
            if expected.get("date"):
                if not isinstance(actual, dict) or actual.get("date") != expected["date"] or actual.get("dateTime"):
                    return False
            elif not isinstance(actual, dict) or not actual.get("dateTime") or parse(actual["dateTime"]) != parse(expected["dateTime"]):
                return False
        elif kind == 'calendar' and field == 'reminders':
            actual = actual or {}
            if actual.get('useDefault') and expected.get('useDefault'):
                continue
            def alarms(value):
                return sorted((item.get('method'), item.get('minutes')) for item in value)
            if expected.get('useDefault'):
                if default_reminders is None or alarms(actual.get('overrides', [])) != alarms(default_reminders):
                    return False
            elif actual.get('useDefault') or alarms(actual.get('overrides', [])) != alarms(expected.get('overrides', [])):
                return False
        elif field == "due":
            if (actual or "")[:10] != (expected or "")[:10]:
                return False
        elif actual != expected:
            return False
    return True


def saved_matches(api, service, current, wanted, kind):
    if matches(current, wanted, kind):
        return True
    # Google/other calendar clients can expand the calendar's default alarms.
    # Compare effective values only after independently reading the actual defaults.
    if (kind == 'calendar' and wanted.get('reminders', {}).get('useDefault')
            and not current.get('reminders', {}).get('useDefault')
            and matches(current, {k: v for k, v in wanted.items() if k != 'reminders'}, kind)):
        defaults = api.call(service, '/calendars/primary/events', params={'maxResults': 1, 'fields': 'defaultReminders'})
        if 'defaultReminders' in defaults:
            return matches(current, wanted, kind, defaults['defaultReminders'])
    return False


def protect_record(state, data, deleted):
    at = utc_now().isoformat()
    if data["kind"] == "calendar":
        for record in state.get("calendar_sync", {}).get("items", {}).values():
            if record.get("event_id") == data["id"]:
                record.update(protected_by_user="deleted" if deleted else "modified", manual_edited_at=at)
    else:
        for record in state.get("google_tasks", {}).get("items", {}).values():
            if record.get("task_id") == data["id"] and record.get("list_id") == data["list_id"]:
                record["manual_deleted_at" if deleted else "manual_modified_at"] = at


def save_item(value, api, data):
    operation, kind = data.get("operation"), data.get("kind")
    if operation not in ("create", "update", "move", "delete") or kind not in ("calendar", "task"):
        raise RuntimeError("日历操作无效。")
    request_id = data.get("request_id")
    if not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id):
        raise RuntimeError("操作标识无效，请重新打开事项。")
    wanted = {}
    if operation != "delete":
        if operation != "move":
            wanted = {"summary" if kind == "calendar" else "title": text(data, "title", 1024, True),
                      "description" if kind == "calendar" else "notes": text(data, "notes", 30000 if kind == "calendar" else 8192)}
        if kind == "calendar":
            wanted.update(times(data, value.get("timezone", "Asia/Shanghai")))
            if operation != "move":
                wanted["location"] = text(data, "location", 2048)
                if 'event_label_id' in data:
                    label = data['event_label_id']
                    if not isinstance(label, str) or label and not re.fullmatch(r'[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}', label):
                        raise RuntimeError('Google 日历颜色标签无效，请刷新色板后重试。')
                    wanted['eventLabelId'] = label
                else:
                    color = data.get("color_id", "9")
                    if str(color) not in {str(i) for i in range(1, 12)}:
                        raise RuntimeError("日历颜色无效。")
                    wanted["colorId"] = str(color)
        else:
            due = data.get("due", "")
            wanted["due"] = day(due).isoformat() + "T00:00:00.000Z" if due else None
    fingerprint = hashlib.sha256(json.dumps({"data": data, "wanted": wanted}, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    state_path = Path(value["state_file"])
    color_params = {'eventLabelVersion': 1} if 'eventLabelId' in wanted else {}
    write_params = {'sendUpdates': 'none', **color_params} if kind == 'calendar' else None
    from contextlib import nullcontext
    with (run_lock(state_path.with_suffix(".program.lock")) if operation != "create" else nullcontext()), run_lock(state_path.with_suffix(".manual-agenda.lock")):
        confirm_account(api, value)
        journal_path = state_path.with_suffix(".manual-agenda.json")
        state = read_json(journal_path) if journal_path.exists() else {"manual_agenda_requests": read_json(state_path).get("manual_agenda_requests", {})}
        journal = state.setdefault("manual_agenda_requests", {})
        prior = journal.get(request_id)
        if prior and prior.get("fingerprint") != fingerprint:
            raise RuntimeError("这个操作已提交，请关闭后重新打开事项再修改。")
        if prior and prior.get("status") == "verified":
            return {"status": "complete", "already_applied": True}
        creating = operation == "create"
        if creating:
            if kind == "calendar":
                data = {**data, "id": request_id}
                wanted.update(id=request_id, visibility="private", transparency="opaque", reminders={"useDefault": True},
                              extendedProperties={"private": {"gmailAssistantManual": request_id}})
                service, path = reference(data)
            else:
                if prior and prior.get("id") == "pending":
                    raise RuntimeError("上次任务创建结果尚未核实，未重复添加；请先刷新 Google Tasks 核对。")
                data = {**data, "list_id": prior["list_id"] if prior else api.default_tasks(), "id": prior["id"] if prior else "pending"}
                service, path = reference(data)
            current = None
            if prior:
                try:
                    current = api.call(service, path)
                except ApiError as exc:
                    if exc.status not in (404, 410):
                        raise
                if (kind == 'task' and not current) or current and not saved_matches(api, service, current, wanted, kind):
                    raise RuntimeError("上次创建的事项已变化，请刷新后核对；未重复创建。")
        else:
            service, path = reference(data)
            try:
                # A recent full read is sufficient for preflight; If-Match still rejects external edits.
                current = api.cached_item(service, path, etag=data.get("etag")) if not prior and data.get("etag") and callable(getattr(api, "cached_item", None)) else None
                current = current or api.call(service, path)
            except ApiError as exc:
                if operation == "delete" and prior and exc.status in (404, 410):
                    current = {"id": data["id"], "status": "cancelled", "deleted": True}
                else:
                    raise
            already_deleted = current.get("status") == "cancelled" or current.get("deleted")
            if not (operation == "delete" and prior and already_deleted):
                item = detail(value, data, current)
                if not item["editable"]:
                    raise RuntimeError("这项内容由他人或其他服务管理，请在 Google 中处理。")
                if not isinstance(data.get("etag"), str) or not data["etag"] or data["etag"] != current.get("etag"):
                    if not (prior and operation != "delete" and matches(current, wanted, kind)):
                        raise RuntimeError("事项已在其他地方更新，请关闭编辑框并刷新后重试。")
        checkpoint()
        protect_write()
        journal[request_id] = {"kind": kind, "operation": operation, "id": data["id"], "list_id": data.get("list_id", ""),
                               "fingerprint": fingerprint, "status": "attempted", "at": utc_now().isoformat()}
        write_json(journal_path, state)
        if operation == "delete":
            if not (prior and (current.get("deleted") or current.get("status") == "cancelled")):
                api.call(service, path, "DELETE", params={"sendUpdates": "none"} if kind == "calendar" else None, etag=current["etag"])
            try:
                verified = api.call(service, path)
            except ApiError as exc:
                if exc.status not in (404, 410):
                    raise
                verified = {"deleted": True}
            if not (verified.get("deleted") or verified.get("status") == "cancelled"):
                raise RuntimeError("删除尚未验证，请刷新后核对。")
        else:
            if not current or not (prior and saved_matches(api, service, current, wanted, kind)):
                if creating:
                    created = api.call(service, path.rsplit("/", 1)[0], "POST", wanted,
                                       params=write_params)
                    data["id"] = created["id"]
                    _, path = reference(data)
                    journal[request_id]["id"] = data["id"]
                    write_json(journal_path, state)
                else:
                    api.call(service, path, "PATCH", wanted, params=write_params,
                             etag=current["etag"])
            for delay in (0, .2, .5):
                if delay:
                    time.sleep(delay)
                verified = api.call(service, path)
                if saved_matches(api, service, verified, wanted, kind):
                    break
            else:
                journal[request_id]['mismatch_fields'] = [field for field in wanted if not matches(verified, {field: wanted[field]}, kind)]
                write_json(journal_path, state)
                raise RuntimeError("保存结果未能完整验证，请刷新后核对，未重复写入。")
        # Manual creates have their own durable journal; edits still use the scan lock.
        if operation != "create":
            shared = read_json(state_path)
            protect_record(shared, data, operation == "delete")
            write_json(state_path, shared)
        journal[request_id].update(status="verified", verified_at=utc_now().isoformat())
        write_json(journal_path, state)
        return {"status": "complete", "read_at": utc_now().isoformat(), "item": None if operation == "delete" else detail(value, data, verified, api)}
