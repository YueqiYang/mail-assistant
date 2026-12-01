import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from classifier import message_data
from google_api import ApiError, Google
from schedule import due_plan, catchup_extension_plan, parse, utc_now
from preferences import enabled_branches, preferences
from storage import read_json, run_lock, write_json
from literature import process_digest
from scan_control import ScanControl, ScanCancelled
from thread_content import thread_version
from fast_reads import parallel_map
from mail_filter import skip_reason
from thread_content import stable_payload
from cloud_sync import CloudSync, mail_context, context_for, context_matches, coverage_matches, sender_coverage
import time


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def event_snapshot(event):
    result = {k: event.get(k) for k in ("summary", "description", "start", "end", "visibility", "transparency", "status", "conferenceData")}
    reminders = event.get("reminders", {})
    result["reminders"] = {"useDefault": bool(reminders.get("useDefault")), "overrides": sorted(reminders.get("overrides", []), key=lambda r: r["minutes"])}
    result["attendees"] = event.get("attendees", [])
    for name in ("start", "end"):
        stamp = result.get(name)
        if stamp and stamp.get("dateTime"):
            result[name] = {**stamp, "dateTime": parse(stamp["dateTime"]).isoformat()}
    return result


def key_for(action):
    if not action.get("canonical_action", "").strip():
        raise ValueError("具体行动标识为空，无法安全查重。")
    return digest({k: action.get(k, "").strip().casefold() for k in ("organization", "project", "canonical_action")})


def deadline_of(action, timezone="Asia/Shanghai"):
    value = action["deadline"]
    if not value:
        return None
    if len(value) == 10:
        return datetime.fromisoformat(value).replace(tzinfo=ZoneInfo(timezone))
    date = parse(value)
    if not date.tzinfo:
        raise ValueError("有时刻的截止事项必须含明确时区偏移。")
    return date


def make_event(action, source, key, now, timezone):
    deadline = deadline_of(action, timezone)
    if not deadline or not action["title"] or not action["deadline_original"]:
        raise ValueError("截止事项缺少明确行动或日期原文。")
    link = source["gmail_url"]
    description = (f"{action['context']}\n截止原文：{action['deadline_original']}\n"
                   f"适用时区：{action['timezone'] or timezone}（无时区时假设 Asia/Shanghai）\n"
                   f"发件人：{source['from']}\n邮件主题：{source['subject']}\n{link}\n"
                   f"消息 ID：{source['message_id']}\n会话 ID：{source['thread_id']}\n"
                   f"由 Gmail 邮件整理任务同步。事项键：{key}")
    if len(action["deadline"]) == 10:
        start = {"date": deadline.date().isoformat()}
        end = {"date": (deadline.date() + timedelta(days=1)).isoformat()}
        times = [1440]
    else:
        start = {"dateTime": deadline.isoformat()}
        end = {"dateTime": (deadline + timedelta(minutes=15)).isoformat()}
        zone_name = action["timezone"] or timezone
        try:
            ZoneInfo(zone_name)
        except Exception:
            # An explicit numeric offset remains valid without an IANA timezone field.
            pass
        else:
            start["timeZone"] = zone_name
            end["timeZone"] = zone_name
        times = [1440, 60]
        description += "\n活动开始时间即截止时间；活动长 15 分钟。"
    reminders = [{"method": "popup", "minutes": minutes} for minutes in times if deadline - timedelta(minutes=minutes) > now]
    return {"summary": "截止：" + action["title"], "description": description, "start": start, "end": end,
            "visibility": "private", "transparency": "transparent", "status": "confirmed",
            "reminders": {"useDefault": False, "overrides": reminders},
            "extendedProperties": {"private": {"gmailAssistantKey": key}}, "attendees": []}


def verify_event(actual, wanted):
    for field in ("summary", "description", "visibility", "transparency"):
        if actual.get(field) != wanted[field]:
            raise RuntimeError("Calendar 写入后验证未通过：" + field)
    for field in ("start", "end"):
        if "date" in wanted[field]:
            if actual.get(field, {}).get("date") != wanted[field]["date"]:
                raise RuntimeError("全天活动日期验证未通过。")
        elif parse(actual.get(field, {}).get("dateTime", "")) != parse(wanted[field]["dateTime"]) or wanted[field].get("timeZone") and actual[field].get("timeZone") != wanted[field]["timeZone"]:
            raise RuntimeError("活动时刻或时区验证未通过。")
    reminders = actual.get("reminders", {})
    if reminders.get("useDefault") or sorted(reminders.get("overrides", []), key=lambda r: r["minutes"]) != sorted(wanted["reminders"]["overrides"], key=lambda r: r["minutes"]):
        raise RuntimeError("活动提醒验证未通过。")
    if actual.get("attendees") or actual.get("conferenceData"):
        raise RuntimeError("活动包含不应创建的邀请或视频会议。")


class Engine:
    def __init__(self, config, api_factory, classifier, runtime):
        self.config = config
        self.api_factory = api_factory
        self.classifier = classifier
        self.runtime = Path(runtime)
        self.state_path = Path(config["state_file"])
        self.notices = []
        self.thread_versions = {}
        self.progress = lambda text: None

    def save(self):
        self.state["updated_at"] = utc_now().isoformat()
        write_json(self.state_path, self.state)

    def checkpoint(self):
        control = getattr(self, "control", None)
        if control:
            control.check()

    def notify(self, key, text):
        if self.state.setdefault("reported_items", {}).get(key) == text:
            return
        self.state["reported_items"][key] = text
        self.notices.append(text)

    def source(self, msg):
        data = message_data(msg)
        return {"message_id": msg["id"], "thread_id": msg["threadId"],
                "from": data["headers"]["from"], "subject": data["headers"]["subject"],
                "gmail_url": f"https://mail.google.com/mail/u/?authuser={self.config['account_email']}#all/{msg['id']}"}

    def ranges(self, branches, now):
        result = {}
        if "star_check" in branches:
            cursor = parse(self.state["star_check"].get("successful_scan_through"))
            if not context_matches(self.state['star_check'].get('scan_context', mail_context(self.config)), self.config) or (
                    'scan_cursor_coverage' in self.state['star_check'] and not coverage_matches(self.state['star_check']['scan_cursor_coverage'], self.config)):
                cursor = None
            enabled = parse(self.state["stars_enabled_at"])
            result["star_check"] = {"from": max(enabled, cursor - timedelta(minutes=self.config["star_overlap_minutes"]) if cursor else enabled).isoformat(), "to": now.isoformat()}
        if "daily_scan" in branches:
            cursor = parse(self.state["daily_scan"].get("last_successful_mail_scan_at") or self.state["daily_scan"].get("last_full_successful_scan_at"))
            if not context_matches(self.state['daily_scan'].get('scan_context', mail_context(self.config)), self.config) or (
                    'scan_cursor_coverage' in self.state['daily_scan'] and not coverage_matches(self.state['daily_scan']['scan_cursor_coverage'], self.config)):
                cursor = None
            start = cursor if cursor else now - timedelta(days=self.config["initial_daily_lookback_days"])
            result["daily_scan"] = {"from": start.isoformat(), "to": now.isoformat()}
        if "literature" in branches:
            literature = self.state["literature"]
            cursor = parse(literature.get("successful_scan_through"))
            start = now - timedelta(hours=24)
            # Normal checks cover 24 hours; an older successful cursor preserves offline gaps.
            if cursor and cursor < start:
                start = cursor
            unfinished = literature.get("unfinished_range") or {}
            if unfinished.get("from"):
                start = min(start, parse(unfinished["from"]))
            result["literature"] = {"from": start.isoformat(), "to": now.isoformat()}
        return result

    def run(self, manual=False, approve=False, skip=False, now=None, literature_manual=False, literature_lookback_days=None):
        if literature_lookback_days is not None and (not literature_manual or type(literature_lookback_days) is not int or literature_lookback_days != 7):
            raise RuntimeError("文献历史检索仅支持手动选择最近 7 天。")
        now = now or utc_now()
        with run_lock(self.state_path.with_suffix(".program.lock")):
            self.notices = []
            self.thread_versions = {}
            self.classifier.progress = self.progress
            self.state = read_json(self.state_path)
            pending_before_sync = self.state.get('pending_catchup')
            shared = None
            sync_started = time.monotonic()
            if self.config.get('cloud_sync_enabled') and not skip:
                self.progress('正在同步电脑与手机的扫描记录和文献结果')
                shared = CloudSync(self.config, self.runtime, self.api_factory())
                if getattr(self, 'cancel_event', None) is not None:
                    def check_sync():
                        if self.cancel_event.is_set():
                            raise ScanCancelled()
                    shared.api.check_cancel = check_sync
                shared.exchange(self.state)
                if (approve and pending_before_sync and not self.state.get('pending_catchup')
                        and not catchup_extension_plan(self.config,
                            {**self.state, 'pending_catchup': pending_before_sync}, now)):
                    return {'status':'complete', 'notices':['电脑已完成这次补查范围，已同步结果，无需重新扫描。'],
                            'branches_completed':pending_before_sync.get('branches', []), 'branches_remaining':[]}
            sync_seconds = round(time.monotonic() - sync_started, 3)
            context = mail_context(self.config)
            backend = self.state.setdefault("background_program", {})
            if not self.config.get("handover_completed") and not (manual or literature_manual):
                return {"status": "awaiting_handover", "notices": []}
            plan = due_plan(self.config, self.state, now)
            pending = self.state.get("pending_catchup")
            scheduled_resume = False
            if pending and not skip and self.config.get("scheduler_enabled"):
                extension = catchup_extension_plan(self.config, self.state, now)
                if extension:
                    branches = list(dict.fromkeys(pending["branches"] + extension["branches"]))
                    old_ranges = pending.get("ranges") or {pending["branches"][0]: pending.get("range", {})}
                    ranges = self.ranges(branches, now)
                    for branch in branches:
                        old = old_ranges.get(branch, {})
                        if old.get("mode"):
                            ranges[branch]["mode"] = old["mode"]
                        if old.get("from"):
                            ranges[branch]["from"] = min(parse(old["from"]), parse(ranges[branch]["from"])).isoformat()
                        if old.get("to"):
                            ranges[branch]["to"] = max(parse(old["to"]), now).isoformat()
                    pending.update(branches=branches, ranges=ranges,
                        missed_scheduled_times=sorted(set(pending.get("missed_scheduled_times", []) + extension["slots"]), key=parse),
                        completed_branches=[b for b in pending.get("completed_branches", []) if b not in branches])
                    pending["branch_slots"] = {**pending.get("branch_slots", {}), **extension.get("branch_slots", {})}
                    # A fresh scheduled slot authorizes one merged run; delayed/offline
                    # work still waits for confirmation, and failures aren't retried every tick.
                    scheduled_resume = (not manual and not literature_manual and
                        now - parse(extension["slot"]) <= timedelta(minutes=1))
                    self.save()
            if pending:
                if skip:
                    decision = {**pending, "user_decision": "skipped", "decided_at": now.isoformat(), "status": "skipped"}
                    self.state.setdefault("catchup_decisions", []).append(decision)
                    slots = pending.get("missed_scheduled_times", [])
                    if slots:
                        backend["last_handled_slot"] = slots[-1]
                        for branch in pending["branches"]:
                            backend.setdefault("branch_last_handled_slots", {})[branch] = slots[-1]
                    if "daily_scan" in pending["branches"]:
                        backend["daily_skipped_date"] = now.astimezone(ZoneInfo(self.config["timezone"])).date().isoformat()
                    if "literature" in pending["branches"]:
                        backend["literature_skipped_date"] = now.astimezone(ZoneInfo(self.config["timezone"])).date().isoformat()
                    self.state["pending_catchup"] = None
                    self.save()
                    return {"status": "skipped", "notices": ["已跳过这次补查，后续正常计划已恢复；邮件成功游标未改变。"]}
                if not approve and not scheduled_resume and pending.get("status") != "approved_in_progress":
                    return {"status": "needs_confirmation", "notices": []}
                pending["status"] = "approved_in_progress"
                pending.pop('failure', None)
                pending["user_decision"] = {"decision": "scheduled_merge" if scheduled_resume else "approved",
                                            "decided_at": now.isoformat()}
                branches = list(pending["branches"])
                ranges = {b: w for b, w in (pending.get("ranges") or {branches[0]: pending["range"]}).items()
                          if b in branches}
                slot = (pending.get("missed_scheduled_times") or [None])[-1]
                plan = {**(plan or {}), "branch_slots": pending.get("branch_slots", {})}
                self.save()
            elif manual or literature_manual:
                allowed = enabled_branches(self.config)
                if literature_manual and ("literature" not in allowed or not self.state.get("literature", {}).get("enabled_at")):
                    raise RuntimeError("文献推送尚未启用。")
                branches = ["literature"] if literature_manual else ["star_check", "daily_scan"] + (
                    ["literature"] if self.state.get("literature", {}).get("enabled_at") else [])
                branches = [b for b in branches if b in allowed]
                if not branches:
                    return {"status": "disabled", "notices": ["自动星标、待办扫描和文献推送均已关闭，可在设置中开启。"]}
                ranges = self.ranges(branches, now)
                if literature_manual and literature_lookback_days:
                    ranges["literature"] = {"from": (now - timedelta(days=literature_lookback_days)).isoformat(),
                                             "to": now.isoformat(), "mode": "manual_history"}
                slot = None
            elif not self.config.get("scheduler_enabled") or not plan:
                return {"status": "idle", "notices": []}
            else:
                branches, slot = plan["branches"], plan["slot"]
                ranges = self.ranges(branches, now)
                if plan["catchup"]:
                    self.state["pending_catchup"] = {"status": "awaiting_confirmation", "branches": branches,
                        "ranges": ranges, "missed_scheduled_times": plan["slots"], "asked_at": now.isoformat(), "user_decision": None}
                    self.save()
                    return {"status": "needs_confirmation", "notices": ["计划的邮件检查未完成，请选择现在补查或跳过。"]}
            successes = []
            timings = {'cloud_sync_seconds': sync_seconds}
            stage_started = time.monotonic()
            self.control = ScanControl(self.runtime, branches)
            if getattr(self, "cancel_event", None) is not None:
                self.control.event = self.cancel_event
            old_scan_check = getattr(self.classifier, "scan_check", None)
            self.classifier.scan_check = self.control.check
            api, old_api_check = None, None
            stage, failure = '账号检查', None
            try:
                self.checkpoint()
                self.progress("正在核对授权账号")
                self.checkpoint()
                email_literature = preferences(self.config)["literature_sources"]["email"]
                if any(branch != "literature" for branch in branches) or email_literature:
                    api = self.api_factory()
                    old_api_check = getattr(api, "check_cancel", None)
                    api.check_cancel = self.control.check
                    if api.profile().get("emailAddress", "").lower() != self.config["account_email"].lower():
                        raise RuntimeError("Google 授权账号与设定账号不匹配。")
                if not self.classifier.logged_in():
                    raise RuntimeError("后台 Codex 尚未登录，请在设置窗口登录。")
                messages = {}
                stage = '邮件检索'
                branch_ids = {}
                fetched_windows = []
                self.literature_skipped_count = 0
                # Read the widest window first so contained branches reuse the same paginated results.
                for branch in sorted(branches, key=lambda b: parse(ranges[b]["to"]) - parse(ranges[b]["from"]), reverse=True):
                    window = ranges[branch]
                    if branch == "literature" and not email_literature:
                        branch_ids[branch] = []
                        continue
                    label = {"star_check": "待回复邮件", "daily_scan": "每日待办邮件", "literature": "期刊与 Scholar 订阅"}[branch]
                    self.progress("正在检索" + label)
                    self.checkpoint()
                    fetched = []
                    reusable = any(parse(w["from"]) <= parse(window["from"]) and parse(w["to"]) >= parse(window["to"])
                                   for w in fetched_windows)
                    reader = getattr(api, "received_literature", api.received) if branch == "literature" else api.received
                    if not reusable and branch == 'literature' and isinstance(api, Google):
                        literature = self.state.get('literature', {})
                        research_context = context_for('literature.decisions', self.config)
                        screened = {ident for ident, row in literature.get('decisions', {}).items()
                                    if row.get('research_context') == research_context and
                                    all(key in literature.get('articles', {}) for key in row.get('article_keys', []))}
                        incoming = reader(parse(window['from']), parse(window['to']), skip_ids=screened)
                    else:
                        incoming = (list(messages.values()) if reusable else reader(parse(window["from"]), parse(window["to"])))
                    for message in incoming:
                        self.checkpoint()
                        received = int(message["internalDate"]) / 1000
                        if reusable and not parse(window["from"]).timestamp() <= received <= parse(window["to"]).timestamp():
                            continue
                        fetched.append(message)
                        if len(fetched) % 10 == 0:
                            self.progress(f"正在检索{label}，已读取 {len(fetched)} 封")
                    branch_ids[branch] = [m["id"] for m in fetched]
                    if branch == 'literature' and not reusable:
                        self.literature_skipped_count = getattr(api, 'last_skipped_count', 0)
                    messages.update({m["id"]: m for m in fetched})
                    if branch != "literature" or not hasattr(api, "received_literature"):
                        fetched_windows.append(window)
                daily = "daily_scan" in branches
                stage = '会话与附件读取'
                timings["mail_fetch_seconds"] = round(time.monotonic() - stage_started, 3)
                stage_started = time.monotonic()
                forced = set()
                if daily:
                    known_pending = list(self.state["calendar_sync"].get("pending", [])) + list(self.state["google_tasks"].get("pending_undated_tasks", []))
                    for task in known_pending:
                        source_id = task.get("action", {}).get("source", {}).get("message_id")
                        if source_id:
                            forced.add(source_id)
                        if source_id and source_id not in messages:
                            messages[source_id] = api.call("gmail", "/messages/" + source_id, params={"format": "full"})
                        if source_id and source_id not in branch_ids["daily_scan"]:
                            branch_ids["daily_scan"].append(source_id)
                classify_ids = (list(dict.fromkeys(branch_ids["daily_scan"] + branch_ids.get("star_check", []))) if daily else [i for i in branch_ids.get("star_check", [])
                    if i not in self.state["star_check"]["decisions"] and "STARRED" not in messages[i].get("labelIds", [])])
                items = []
                threads = {}
                raw_threads = {}
                decisions = {}
                records = self.state["daily_scan"].setdefault("identification_records", {}) if daily else {}
                signatures = {ident: digest({k: messages[ident].get(k) for k in ("id", "threadId", "internalDate") } | {
                    "payload": stable_payload(messages[ident].get("payload"))}) for ident in classify_ids}
                filtered = {ident: skip_reason(messages[ident], self.config) for ident in classify_ids}
                fresh_threads = {messages[ident]["threadId"] for ident in classify_ids if not filtered[ident] and
                    (ident in forced or not records.get(ident, {}).get("decision") or
                     records.get(ident, {}).get("source_hash") != signatures[ident] or
                     not context_matches(records.get(ident, {}).get('context', context), self.config))}
                pending_ids = []
                for ident in classify_ids:
                    record = records.get(ident, {})
                    thread_id = messages[ident]["threadId"]
                    if filtered[ident]:
                        decisions[ident] = {"needs_reply": False, "reason": filtered[ident], "actions": []}
                    elif thread_id not in fresh_threads and record.get("decision"):
                        decisions[ident] = record["decision"]
                        self.thread_versions[thread_id] = record.get("thread_version")
                    else:
                        pending_ids.append(ident)
                self.progress(f"候选 {len(classify_ids)} 封：过滤 {sum(bool(reason) for reason in filtered.values())} 封，复用 {len(decisions) - sum(bool(reason) for reason in filtered.values())} 封；并行核对 {len(fresh_threads)} 个会话")
                def load_thread(thread_id):
                    self.checkpoint()
                    raw = api.thread(thread_id)
                    version = thread_version(raw)
                    # A retry/pending write needs a freshness read, not another attachment extraction
                    # or model call when the complete conversation is unchanged.
                    needed = any(records.get(i, {}).get('thread_version') != version or
                                 not records.get(i, {}).get('decision') or
                                 not context_matches(records.get(i, {}).get('context', context), self.config)
                                 for i in pending_ids if messages[i]['threadId'] == thread_id)
                    data = [message_data(m, api, daily) for m in raw.get("messages", [])] if needed else []
                    self.checkpoint()
                    return thread_id, raw, data
                for thread_id, raw, data in parallel_map(load_thread, sorted(fresh_threads)):
                    raw_threads[thread_id] = raw
                    self.thread_versions[thread_id] = thread_version(raw)
                    threads[thread_id] = data
                for ident in pending_ids:
                    msg = messages[ident]
                    thread_id = msg["threadId"]
                    record = records.get(ident, {})
                    if (record.get('decision') and record.get('thread_version') == self.thread_versions.get(thread_id)
                            and record.get('source_hash') == signatures[ident]
                            and context_matches(record.get('context', context), self.config)):
                        decisions[ident] = record['decision']
                        continue
                    source = next((m for m in threads[thread_id] if m["id"] == ident), None)
                    items.append({"source": source if source is not None else message_data(msg, api, daily),
                                  "latest_thread": threads[thread_id]})
                timings["thread_attachment_seconds"] = round(time.monotonic() - stage_started, 3)
                stage_started = time.monotonic()
                self.progress(f"正在智能识别回复和待办，共 {len(items)} 封邮件，可能需要数分钟")
                stage = '邮件智能识别'
                decisions.update(self.classifier.classify_many(items, daily) if items else {})
                timings["model_seconds"] = round(time.monotonic() - stage_started, 3)
                stage_started = time.monotonic()
                self.current_decisions = decisions
                self.current_threads = threads
                if daily:
                    for ident in pending_ids:
                        records[ident] = {"source_hash": signatures[ident], "thread_id": messages[ident]["threadId"],
                            "thread_version": self.thread_versions.get(messages[ident]["threadId"]), "decision": decisions[ident], 'context': context}
                    self.save()
                # Gmail pagination and all necessary latest-thread reads must finish before success.
                if "star_check" in branches:
                    stage = '邮件星标验证'
                    self.progress("正在处理并验证待回复邮件星标")
                    if self.process_stars(api, [messages[i] for i in branch_ids["star_check"]], decisions):
                        star = self.state["star_check"]
                        star.update(last_started_at=now.isoformat(), last_completed_at=utc_now().isoformat(),
                                    successful_scan_through=ranges["star_check"]["to"], last_range=ranges["star_check"],
                                    status="complete", connection_failure=None, unfinished_range=None, scan_context=context,
                                    scan_cursor_coverage=sender_coverage(self.config))
                        if slot:
                            star["last_completed_scheduled_at"] = slot
                        successes.append("star_check")
                if daily:
                    stage = '待办查重与同步'
                    self.progress("正在查重并同步 Calendar 和 Google Tasks 待办")
                    if self.process_daily(api, [messages[i] for i in branch_ids["daily_scan"]], decisions, now):
                        self.state["daily_scan"]["last_full_successful_scan_at"] = ranges["daily_scan"]["to"]
                        self.state["daily_scan"]["unfinished_range"] = None
                        self.state["daily_scan"]["status"] = "complete"
                        successes.append("daily_scan")
                    self.state["daily_scan"]["last_identification_completed_at"] = ranges["daily_scan"]["to"]
                    self.state["daily_scan"]["last_successful_mail_scan_at"] = ranges["daily_scan"]["to"]
                    self.state['daily_scan']['scan_context'] = context
                    self.state['daily_scan']['scan_cursor_coverage'] = sender_coverage(self.config)
                    self.save()
                if "literature" in branches:
                    stage = '研究文献筛选'
                    timings["todo_sync_seconds"] = round(time.monotonic() - stage_started, 3)
                    stage_started = time.monotonic()
                    self.progress("正在整理研究相关文献推送")
                    if process_digest(self, [messages[i] for i in branch_ids["literature"]], ranges["literature"], now):
                        successes.append("literature")
                    else:
                        report = self.state.get('literature', {}).get('failure') or {}
                        failure = {'at': report.get('at') or utc_now().isoformat(), 'stage': stage,
                                   'error': report.get('reason') or '文献筛选尚未完成，请查看具体提示。',
                                   'branches': ['literature']}
                        if not self.state.get("pending_catchup"):
                            self.state["pending_catchup"] = {"status": "awaiting_confirmation", "branches": ["literature"],
                                "ranges": {"literature": ranges["literature"]}, "missed_scheduled_times": [slot] if slot else [],
                                "asked_at": utc_now().isoformat(), "user_decision": None, "reason": "literature_failed"}
                if self.state.get("pending_catchup") and set(successes) == set(branches):
                    self.state.setdefault("catchup_decisions", []).append({**self.state["pending_catchup"], "status": "completed", "completed_at": utc_now().isoformat()})
                    self.state["pending_catchup"] = None
                elif self.state.get("pending_catchup"):
                    # A failed recovered retry must ask again, while successful branches keep their progress.
                    remaining = [b for b in branches if b not in successes]
                    self.state["pending_catchup"].update(status="awaiting_confirmation", branches=remaining,
                        ranges={b: ranges[b] for b in remaining},
                        completed_branches=list(dict.fromkeys(self.state["pending_catchup"].get("completed_branches", []) + successes)),
                        asked_at=utc_now().isoformat(), user_decision=None)
                    if failure:
                        self.state['pending_catchup'].update(failure=failure, reason='literature_failed')
                    else:
                        self.state['pending_catchup'].pop('failure', None)
                if slot and "star_check" in successes:
                    backend["last_handled_slot"] = slot
                if slot:
                    for branch in successes:
                        backend.setdefault("branch_last_handled_slots", {})[branch] = (plan or {}).get("branch_slots", {}).get(branch, slot)
                backend["last_result"] = {"at": utc_now().isoformat(), "branches_completed": successes}
                if failure:
                    backend['last_scan_failure'] = failure
                else:
                    backend.pop('last_scan_failure', None)
                timings["last_stage_seconds"] = round(time.monotonic() - stage_started, 3)
                backend["last_performance"] = {**timings, "received": len(messages), "filtered": sum(bool(reason) for reason in filtered.values()),
                    "model_candidates": len(items), "reused": len(decisions) - len(items) - sum(bool(reason) for reason in filtered.values())}
                self.save()
                return {"status": "complete" if set(successes) == set(branches) else "partial", "notices": self.notices,
                        "branches_completed": successes, "branches_remaining": [b for b in branches if b not in successes],
                        'error': failure['error'] if failure else '', 'failed_stage': failure['stage'] if failure else ''}
            except Exception as exc:
                cancelled = isinstance(exc, ScanCancelled)
                text = str(exc) if isinstance(exc, (RuntimeError, ValueError)) else "检查未完成，请在窗口查看连接并重试。"
                if isinstance(exc, PermissionError):
                    text = "本地进度文件暂时无法访问，请稍后补查；已保存的判断会继续复用，无需重新授权 Google。"
                failure = {'at': utc_now().isoformat(), 'stage': stage, 'error': text,
                           'error_type': type(exc).__name__, 'branches': [b for b in branches if b not in successes]}
                if isinstance(exc, OSError):
                    failure.update(os_errno=exc.errno, winerror=getattr(exc, 'winerror', None))
                if isinstance(exc, ApiError):
                    failure.update(http_status=exc.status, api_reason=exc.reason)
                backend['last_scan_failure'] = failure
                self.notify("scan_stopped" if cancelled else "connection_failure", text)
                for branch in branches:
                    if branch not in successes:
                        self.state[branch]["unfinished_range"] = ranges[branch]
                        if cancelled:
                            self.state[branch]["status"] = "stopped"
                        if branch == "star_check" and not cancelled:
                            self.state[branch]["connection_failure"] = {"at": now.isoformat(), "reason": text}
                completed_before = (self.state.get("pending_catchup") or {}).get("completed_branches", [])
                self.state["pending_catchup"] = {"status": "awaiting_confirmation", "branches": [b for b in branches if b not in successes],
                    "ranges": {b: ranges[b] for b in branches if b not in successes},
                    "completed_branches": list(dict.fromkeys(completed_before + successes)),
                    "missed_scheduled_times": [slot] if slot else [],
                    "asked_at": now.isoformat(), "user_decision": None, "reason": "user_stopped" if cancelled else "failed_scan",
                    'failure': failure}
                self.save()
                return {"status": "stopped" if cancelled else "failed", "notices": self.notices, "branches_completed": successes,
                        "branches_remaining": [b for b in branches if b not in successes], 'error': text, 'failed_stage': stage}
            finally:
                self.classifier.scan_check = old_scan_check
                if api is not None:
                    api.check_cancel = old_api_check
                self.control.finish()
                self.control = None
                if shared is not None and not (getattr(self, 'cancel_event', None) and self.cancel_event.is_set()):
                    try:
                        self.progress('正在保存本轮结果到跨设备同步空间')
                        shared.exchange(self.state)
                    except RuntimeError as exc:
                        self.notices.append('本机进度已保存，但跨设备同步尚未完成：' + str(exc))
                    finally:
                        if failure:
                            self.progress(f"{failure['stage']}未完成：{failure['error']}")

    def process_stars(self, api, messages, decisions):
        star = self.state["star_check"]
        complete = True
        for msg in messages:
            self.checkpoint()
            ident = msg["id"]
            labels = msg.get("labelIds", [])
            previous = star["decisions"].get(ident)
            if previous:
                if previous.get("auto_starred") and "STARRED" not in labels:
                    previous["suppressed_by_user"] = True
                if ident in star.get("pending_write_attempts", {}):
                    current = api.message_labels(ident)
                    if "STARRED" in current:
                        previous.update(auto_starred=True, verified_at=utc_now().isoformat())
                        star["pending_write_attempts"].pop(ident)
                        self.notify_star_added(msg)
                        self.save()
                    else:
                        complete = False
                        self.notify("star_uncertain_" + ident, "一封邮件的自动星标未能验证；程序不会反复加星。请在窗口选择“保留当前星标状态”。")
                continue
            entry = {"thread_id": msg["threadId"], "received_at": datetime.fromtimestamp(int(msg["internalDate"]) / 1000, ZoneInfo("UTC")).isoformat(),
                     "decided_at": utc_now().isoformat(), "auto_starred": False, "suppressed_by_user": False, "attempted_at": None, "verified_at": None}
            if "STARRED" in labels:
                entry.update(decision="user_managed_star", observed_starred=True, reason="用户原先已加星，交由用户管理。")
                star["decisions"][ident] = entry
                self.save()
                continue
            result = decisions[ident]
            entry.update(decision="reply_required" if result["needs_reply"] else "no_reply_required", reason=result["reason"][:600], observed_starred=False)
            star["decisions"][ident] = entry
            if result["needs_reply"]:
                # Reserve exactly one attempted mutation before issuing it.
                entry["attempted_at"] = utc_now().isoformat()
                star.setdefault("pending_write_attempts", {})[ident] = {"attempted_at": entry["attempted_at"], "reason": entry["reason"]}
                self.save()
                try:
                    api.add_star(ident)
                    if "STARRED" not in api.message_labels(ident):
                        raise RuntimeError("星标验证未通过。")
                    entry.update(auto_starred=True, verified_at=utc_now().isoformat())
                    star["pending_write_attempts"].pop(ident)
                    self.notify_star_added(msg)
                except Exception:
                    complete = False
                    self.notify("star_uncertain_" + ident, "一封邮件的自动星标未能验证；程序不会反复加星。请在窗口选择“保留当前星标状态”。")
            self.save()
        return complete

    def notify_star_added(self, msg):
        source = self.source(msg)
        subject = ' '.join(source['subject'].split())[:160] or '（无标题）'
        self.notify('star_added_' + msg['id'], '已加星标，待回复：' + subject + '\n' + source['gmail_url'])

    def process_daily(self, api, messages, decisions, now):
        daily = self.state["daily_scan"]
        daily["last_started_at"] = now.isoformat()
        calendar_ok = True
        queue = self.state["google_tasks"].setdefault("pending_undated_tasks", [])
        for msg in messages:
            self.checkpoint()
            source = self.source(msg)
            for raw in decisions[msg["id"]]["actions"]:
                self.checkpoint()
                action = {**raw, "source": source}
                key = key_for(action)
                resolution = self.state.get("date_resolutions", {}).get(key)
                current_version = self.thread_versions.get(source["thread_id"])
                if resolution and resolution.get("thread_version") == current_version and current_version:
                    if resolution.get("decision") == "dismissed":
                        continue
                    if action["status"] == "uncertain" or action["date_question"]:
                        action.update(deadline=resolution["deadline"], date_question="", status="active",
                                      deadline_original="用户确认：" + resolution["deadline"], timezone=self.config["timezone"])
                if action["status"] == "uncertain" or action["date_question"]:
                    question = {"key": key, "source": source, "action": action,
                                "thread_version": current_version, "question": action["date_question"] or "日期或行动需要核实。"}
                    questions = self.state.setdefault("pending_date_questions", [])
                    questions[:] = [q for q in questions if q.get("key") != key]
                    questions.append(question)
                    self.notify("date_" + key, action["title"] + "：" + question["question"] + "\n" + source["gmail_url"])
                elif action["deadline"] or key in self.state["calendar_sync"]["items"]:
                    try:
                        self.sync_calendar(api, action, key, now)
                    except ScanCancelled:
                        raise
                    except Exception:
                        calendar_ok = False
                        existing = self.state["calendar_sync"].setdefault("pending", [])
                        existing[:] = [p for p in existing if p.get("key") != key]
                        existing.append({"key": key, "action": action})
                        self.notify("calendar_failed_" + key, "日历同步未完成：" + action["title"])
                elif action["status"] == "active":
                    previous_pending = next((p for p in queue if p.get("key") == key), {})
                    queue[:] = [p for p in queue if p.get("key") != key]
                    queue.append({**previous_pending, "key": key, "action": action})
                else:
                    queue[:] = [p for p in queue if p.get("key") != key]
                self.save()
        # Retry Calendar writes using the same fixed ID; re-read sources to honor new completion/cancellation.
        current_ids = {m["id"] for m in messages}
        for pending in list(self.state["calendar_sync"].get("pending", [])):
            if pending["action"]["source"]["message_id"] not in current_ids:
                calendar_ok = False
                self.notify("calendar_pending_" + pending["key"], "仍有日历事项待核实后重试：" + pending["action"]["title"])
        if self.state["calendar_sync"].get("pending"):
            calendar_ok = False
        if calendar_ok:
            daily["last_calendar_sync_completed_at"] = now.isoformat()
        self.progress("正在查重并验证 Google Tasks 无日期任务")
        tasks_ok = self.sync_tasks(api, now)
        if tasks_ok:
            daily["last_tasks_sync_completed_at"] = now.isoformat()
        if not calendar_ok:
            daily["unfinished_range"] = {"from": (now - timedelta(days=7)).isoformat(), "to": now.isoformat()}
        # Only Tasks being blocked is not a Gmail connection failure.
        daily["status"] = "complete" if calendar_ok and tasks_ok else "partial"
        return calendar_ok and tasks_ok

    def sync_calendar(self, api, action, key, now, combined_dedupe=False):
        items = self.state["calendar_sync"]["items"]
        record = items.get(key)
        prepared_events, prepared_match = None, ""
        if not record and combined_dedupe and action["status"] == "active":
            deadline = deadline_of(action, self.config["timezone"])
            if deadline:
                prepared_events = api.events(deadline - timedelta(days=31), deadline + timedelta(days=32))
                known_events = {r.get("event_id") for r in items.values()}
                candidates = [{"id": "local:" + k, "action": r.get("action"), "source": r.get("source")}
                              for k, r in items.items()]
                candidates.extend({"id": "event:" + e["id"], "title": e.get("summary"),
                    "description": e.get("description"), "start": e.get("start"), "end": e.get("end")}
                    for e in prepared_events if e.get("status") != "cancelled" and e["id"] not in known_events)
                match = self.classifier.match(action, candidates) if candidates else ""
                if match.startswith("local:"):
                    key = match[len("local:"):]
                    record = items[key]
                elif match.startswith("event:"):
                    prepared_match = match[len("event:"):]
        if not record and items and prepared_events is None:
            match = self.classifier.match(action, [{"id": k, "action": r.get("action"), "source": r.get("source")} for k, r in items.items()])
            if match:
                key, record = match, items[match]
        if record and record.get("protected_by_user"):
            if record.get("write_status") == "verified" or record.get("owner") == "user":
                self.state["calendar_sync"]["pending"] = [p for p in self.state["calendar_sync"].get("pending", []) if p.get("key") != key]
            return
        actual = None
        if record:
            try:
                actual = api.event(record["event_id"])
            except ApiError as exc:
                if exc.status in (404, 410):
                    if record.get("write_status") == "attempted":
                        record["protected_by_user"] = "unverified_missing"
                        self.notify("uncertain_event_" + key, "日历上次写入结果无法确认，未重新创建：" + action["title"])
                    else:
                        record["protected_by_user"] = "deleted"
                        self.state["calendar_sync"]["pending"] = [p for p in self.state["calendar_sync"].get("pending", []) if p.get("key") != key]
                    return
                raise
            if actual.get("status") == "cancelled":
                record["protected_by_user"] = "deleted"
                return
            expected_hash = record.get("snapshot_hash") or record.get("expected_hash")
            if expected_hash and digest(event_snapshot(actual)) != expected_hash:
                record["protected_by_user"] = "modified"
                self.notify("user_event_" + key, "日历事项已由你修改，自动更新已停止：" + action["title"])
                return
            if record.get("owner") != "program":
                return
            if action["status"] in ("completed", "cancelled"):
                if (action['status'] == 'cancelled' or actual.get('reminders', {}).get('useDefault')
                        or actual.get('reminders', {}).get('overrides')):
                    body = {'reminders': {'useDefault': False, 'overrides': []}}
                    if action['status'] == 'cancelled':
                        body['summary'] = '已取消：' + action['title']
                    api.patch_event(record["event_id"], body, actual["etag"])
                    verified = api.event(record["event_id"])
                    if (body.get('summary', verified.get('summary')) != verified.get('summary')
                            or verified.get('reminders', {}).get('useDefault') or verified.get('reminders', {}).get('overrides')):
                        raise RuntimeError("关闭事项提醒验证失败。")
                    record["snapshot_hash"] = digest(event_snapshot(verified))
                    self.notify(action['status'] + '_' + key, "已关闭日历提醒：" + action["title"])
                record["action_status"] = action["status"]
                return
        if action["status"] != "active":
            return
        deadline = deadline_of(action, self.config["timezone"])
        if not deadline:
            return
        if deadline < now and not (len(action["deadline"]) == 10 and deadline.date() == now.astimezone(ZoneInfo(self.config["timezone"])).date()):
            self.notify("expired_" + key, "发现已过期事项：" + action["title"] + "，截止 " + action["deadline"] + "\n" + action["source"]["gmail_url"])
            return
        wanted = make_event(action, action["source"], key, now, self.config["timezone"])
        if actual:
            if record.get("deadline") == action["deadline"]:
                return
            api.patch_event(record["event_id"], wanted, actual["etag"])
            ident = record["event_id"]
        else:
            events = prepared_events if prepared_events is not None else api.events(deadline - timedelta(days=31), deadline + timedelta(days=32))
            match = next((e["id"] for e in events if e.get("extendedProperties", {}).get("private", {}).get("gmailAssistantKey") == key), "")
            if not match:
                match = (prepared_match if prepared_events is not None else
                    self.classifier.match(action, [{"id": e["id"], "title": e.get("summary"), "description": e.get("description"), "start": e.get("start"), "end": e.get("end")} for e in events if e.get("status") != "cancelled"]))
            if match:
                items[key] = {"event_id": match, "owner": "user", "action": action, "source": action["source"]}
                return
            ident = "gm" + key[:48]
            # An attempted write with a deterministic ID is durable before the network call.
            items[key] = {"event_id": ident, "owner": "program", "action": action, "source": action["source"],
                          "write_status": "attempted", "expected_hash": digest(event_snapshot(wanted))}
            self.save()
            try:
                api.create_event({"id": ident, **wanted})
            except ApiError as exc:
                if exc.status != 409:
                    if exc.status in (400, 401, 403, 429):
                        # The server explicitly rejected creation; this was not a lost success response.
                        items.pop(key, None)
                    raise
        verified = api.event(ident)
        verify_event(verified, wanted)
        items[key] = {"event_id": ident, "owner": "program", "source": action["source"], "action": action,
                      "deadline": action["deadline"], "snapshot_hash": digest(event_snapshot(verified)),
                      "verified_at": utc_now().isoformat(), "write_status": "verified", "url": verified.get("htmlLink", "")}
        self.state["calendar_sync"]["pending"] = [p for p in self.state["calendar_sync"].get("pending", []) if p.get("key") != key]
        self.notify("calendar_sync_" + key, "已同步：" + action["title"] + "，截止 " + action["deadline"] + "\n" + verified.get("htmlLink", "") + "\n" + action["source"]["gmail_url"])

    def sync_tasks(self, api, now):
        task_state = self.state["google_tasks"]
        queue = task_state["pending_undated_tasks"]
        aliases = task_state.setdefault("action_aliases", {})
        try:
            list_id = api.default_tasks()
            task_state["task_list_id"] = list_id
            tasks = api.tasks(list_id)
            was_unavailable = task_state.get("availability", {}).get("status") == "unavailable"
            task_state["availability"] = {"status": "available", "last_checked_at": now.isoformat()}
            if was_unavailable:
                self.notify("tasks_restored", "Google Tasks 已连接，待同步的无日期事项将继续核对后添加。")
            total = len(queue)
            def alias_for(action):
                return digest({"action": action, "thread_version": self.thread_versions.get(action["source"].get("thread_id"))})
            candidates = [{"id": k, "action": r.get("action"), "source": r.get("source")} for k, r in task_state["items"].items()]
            unknown = [{"action_id": p["key"], "action": p["action"]} for p in queue
                       if p["key"] not in task_state["items"] and not task_state["items"].get(aliases.get(alias_for(p["action"])), {}).get("task_id")]
            batch_matches = self.classifier.match_many(unknown, candidates) if unknown and candidates and callable(getattr(self.classifier, "match_many", None)) else None
            for index, pending in enumerate(list(queue)):
                self.checkpoint()
                self.progress(f"正在查重并验证 Google Tasks，已核对 {index}/{total} 项")
                action, key = pending["action"], pending["key"]
                alias_key = alias_for(action)
                record = task_state["items"].get(key)
                if not record and aliases.get(alias_key):
                    record = task_state["items"].get(aliases[alias_key])
                if not record and task_state["items"]:
                    prior = (batch_matches.get(key, "") if batch_matches is not None and key in batch_matches else
                             self.classifier.match(action, candidates))
                    if prior:
                        record = task_state["items"][prior]
                        if record.get("task_id"):
                            # Reuse only a verified identity judgment for this exact source/action/thread version.
                            aliases[alias_key] = prior
                if record and record.get("task_id"):
                    # Completed, deleted and edited items all remain user managed, never recreated.
                    queue.remove(pending)
                    self.save()
                    continue
                source_id = action["source"]["message_id"]
                current = getattr(self, "current_decisions", {}).get(source_id)
                if current is None:
                    latest = api.thread(action["source"]["thread_id"])
                    original = next((m for m in latest.get("messages", []) if m["id"] == source_id), None)
                    if not original:
                        pending["status"] = "source_unavailable"
                        self.save()
                        continue
                    current = self.classifier.classify(message_data(original, api, True), [message_data(m, api, True) for m in latest["messages"]], True)
                active = [a for a in current["actions"] if a["status"] == "active" and not a["deadline"] and not a["date_question"]]
                if not any(key_for(a) == key for a in active):
                    active_match = self.classifier.match(action, [{"id": str(i), "action": a} for i, a in enumerate(active)])
                    if not active_match:
                        queue.remove(pending)
                        self.save()
                        continue
                match = next((t["id"] for t in tasks if "gmail-assistant:" + key in t.get("notes", "")), "")
                if not match:
                    match = self.classifier.match(action, [{"id": t["id"], "title": t.get("title"), "notes": t.get("notes"), "status": t.get("status"), "deleted": t.get("deleted")} for t in tasks])
                if match:
                    task_state["items"][key] = {"task_id": match, "list_id": list_id, "owner": "user",
                                               "source": action["source"], "action": action}
                    queue.remove(pending)
                    self.save()
                    continue
                if pending.get("attempted_at"):
                    pending["status"] = "write_uncertain"
                    self.notify("task_uncertain_" + key, "无日期任务的上次写入结果不确定，未重复创建：" + action["title"])
                    continue
                source = action["source"]
                notes = f"{action['context']}\n发件人：{source['from']}\n主题：{source['subject']}\n{source['gmail_url']}\n消息 ID：{source_id}\n会话 ID：{source['thread_id']}\ngmail-assistant:{key}"
                wanted = {"title": action["title"], "notes": notes}
                pending["attempted_at"] = utc_now().isoformat()
                self.save()
                created = api.call("tasks", f"/lists/{list_id}/tasks", "POST", wanted)
                verified = api.call("tasks", f"/lists/{list_id}/tasks/{created['id']}")
                if verified.get("title") != wanted["title"] or verified.get("notes") != notes or verified.get("due"):
                    raise RuntimeError("Google Tasks 无日期任务验证失败。")
                task_state["items"][key] = {"task_id": created["id"], "list_id": list_id, "source": source, "action": action,
                                           "owner": "program", "verified_at": utc_now().isoformat()}
                tasks.append(verified)
                queue.remove(pending)
                self.notify("task_synced_" + key, "已添加无日期待办：" + action["title"] + "\n" + verified.get("webViewLink", "https://tasks.google.com/") + "\n" + source["gmail_url"])
                self.save()
            self.progress(f"Google Tasks 已核对 {total}/{total} 项" + (f"，{len(queue)} 项待处理" if queue else ""))
            return not queue
        except ScanCancelled:
            self.save()
            raise
        except Exception as exc:
            reason = str(exc) if isinstance(exc, RuntimeError) else "Google Tasks 同步未完成，请检查授权。"
            task_state["availability"] = {"status": "unavailable", "reason": reason, "last_checked_at": now.isoformat(), "failure_already_reported": True}
            self.notify("tasks_failed", reason)
            self.save()
            return False
