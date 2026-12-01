"""Local desktop UI. Google credentials stay in Python; the page gets only selected data."""
import json
import secrets
import threading
import time
import uuid
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from agenda import read_agenda, project_agenda
from agenda_edit import read_item, save_item
from browser_links import chrome_executable, open_in_chrome, account_gmail_url, google_launch_url, browser_profile, save_browser_profile, chrome_profile_arguments
from classifier import Classifier
from chat_settings import discover, save as save_chat_settings, settings as chat_settings
from engine import Engine
from google_api import Google
from maintenance import complete_task, complete_calendar_item, resolve_date
from schedule import utc_now
from preferences import preferences, next_scheduled
from accounts import runtime_for, account_summary
from storage import SecretStore, read_json, run_lock, write_json
from tray import Tray
from usage import usage_summary
from storage_management import settings as storage_settings, report as storage_report, cleanup as storage_cleanup, save_settings as save_storage_settings, automatic_cleanup
from literature import feed, public_https
from work_chat import WorkChat, mail_catalog, selected_mail_context
from chat_agenda import ChatAgenda
from starred import catalog as starred_catalog, remove as remove_star
from cloud_sync import summary as sync_summary, sync_now
from work_hints import work_hints
from scan_control import scan_status, request_stop
from operation_control import OperationControl, OperationCancelled, operation_scope, checkpoint, compatible, cancellable, current as current_operation

ROOT = Path(__file__).resolve().parent
RUNTIME = ROOT / "runtime"
VERSION = "3.0.21"
UPDATED_ON = "2026-12-01"
NAMES = {"gmail": "https://mail.google.com/mail/u/", "calendar": "https://calendar.google.com/calendar/r",
         "tasks": "https://calendar.google.com/calendar/u/0/r/tasks", "chatgpt": "https://chatgpt.com/"}


def service_url(service, account):
    base = NAMES[service]
    if service == "chatgpt":
        return base
    url = base + "?" + urlencode({"authuser": account}) + ("#inbox" if service == "gmail" else "")
    return account_gmail_url(url, account)


def valid_link(url):
    parsed = urlparse(url)
    return parsed.scheme == "https" and (parsed.hostname == "www.google.com" and parsed.path.startswith("/calendar/") or parsed.hostname in (
        "mail.google.com", "calendar.google.com", "tasks.google.com", "chatgpt.com", "console.cloud.google.com"))


class Desktop:
    def __init__(self, value, config_loader, handlers=None):
        self.value, self.config_loader = value, config_loader
        self.handlers = handlers or {}
        self.token = secrets.token_urlsafe(32)
        self.runtime = runtime_for(value, RUNTIME)
        self.model = Classifier(value, self.runtime)
        self.chat = WorkChat(self.model, self.runtime / "chat-history.bin", value["account_email"])
        self.jobs = {}
        self.controls = {}
        self.jobs_lock = threading.Lock()
        self.starred_items = {}
        self.stop_event = threading.Event()
        self.restart_requested = False
        request_path = RUNTIME / "desktop-request.json"
        try:
            self.request_id = read_json(request_path).get("id", "") if request_path.exists() else ""
        except (ValueError, OSError):
            self.request_id = ""
        self.tray = None
        self.server = None
        self._api = None
        self._api_lock = threading.Lock()
        self.agenda_cache = {}
        self.window_icons = None
        self.window_lock = threading.Lock()
        self.window_launch_at = None
        self.navigation = None

    def api(self):
        with self._api_lock:
            if self._api is None:
                self._api = Google(SecretStore(self.runtime / "google-token.bin"))
            return self._api

    def scan_api(self):
        api = self.api()
        return api.fork() if isinstance(api, Google) else api

    def load_profile(self):
        value = self.config_loader()
        runtime = runtime_for(value, RUNTIME)
        prior = getattr(self, "value", value)
        if value.get("account_email") != prior.get("account_email") or runtime != getattr(self, "runtime", runtime):
            self.runtime = runtime
            self.model = Classifier(value, runtime)
            self.chat = WorkChat(self.model, runtime / "chat-history.bin", value["account_email"])
            self.starred_items = {}
            self._api = None
            self.agenda_cache = {}
        self.value = value
        if getattr(self, 'tray', None):
            self.tray.refresh_language()
        self.runtime = runtime
        self.model.config = value

    def snapshot(self):
        self.load_profile()
        state = read_json(self.value["state_file"])
        health = read_json(self.runtime / "health.json") if (self.runtime / "health.json").exists() else {}
        notice = read_json(self.runtime / "notice.json") if (self.runtime / "notice.json").exists() else {}
        with self.jobs_lock:
            active_jobs = [{"id": ident, "label": job["label"], "progress": job.get("progress", job["label"]),
                            "started_at": job["started_at"], "stage_started_at": job.get("stage_started_at", job["started_at"]),
                            "action": job.get("action"), "cancellable": self.controls[ident].cancellable,
                            "cancel_requested": self.controls[ident].event.is_set(), "finishing_write": self.controls[ident].writing}
                           for ident, job in self.jobs.items() if job["status"] == "running"]
            active = next((job for job in active_jobs if job["action"] in ("scan", "literature_scan")), None) or next(iter(active_jobs), None)
        external = False
        if not any(job["action"] in ("scan", "literature_scan") for job in active_jobs):
            try:
                with run_lock(Path(self.value["state_file"]).with_suffix(".program.lock")):
                    pass
            except RuntimeError:
                external = True
        with self.chat.lock:
            context = {key: (len(item) if isinstance(item, list) else "已加载") for key, item in self.chat.context.items()}
            messages = list(self.chat.messages)
            history = self.chat.history_info()
        return {"version": VERSION, "updated_on": UPDATED_ON, "changelog": read_json(ROOT / "web" / "changelog.json"), "desktop_navigation": self.navigation, "scan_performance": state.get("background_program", {}).get("last_performance"), "account": self.value["account_email"], "browser_profile": browser_profile(self.value["account_email"]), "account_setup": account_summary(self.value, ROOT), "scheduler_enabled": self.value["scheduler_enabled"],
                "times": self.value["email_check_times"], "preferences": preferences(self.value),
                "next_scheduled_at": next_scheduled(self.value), "last_star": state["star_check"].get("last_completed_at"),
                "last_daily": state["daily_scan"].get("last_full_successful_scan_at"), "health": health,
                "pending_catchup": state.get("pending_catchup"), "date_questions": state.get("pending_date_questions", []),
                "calendar_pending": state["calendar_sync"].get("pending", []),
                "tasks_pending": state["google_tasks"].get("pending_undated_tasks", []),
                "uncertain_stars": len(state["star_check"].get("pending_write_attempts", {})),
                "notices": notice.get("messages", []), "notice_at": notice.get("at"), "usage": usage_summary(self.runtime),
                "active": active, "active_jobs": active_jobs, "external_running": external, "tray_available": bool(self.tray),
                "scan_control": scan_status(self.runtime) if external or active and active.get("action") in ("scan", "literature_scan") else None,
                "chat_context": context, "chat_messages": messages, "chat_history": history, "chat_plan": self.chat.plan(), "literature": feed(state, self.value),
                "work_hints": work_hints(state),
                "chat_settings": chat_settings(self.value, self.runtime), "storage_settings": storage_settings(self.runtime),
                "cloud_sync": sync_summary(self.value, self.runtime)}

    def submit(self, action, data):
        with self.jobs_lock:
            if getattr(self, "restart_requested", False):
                raise RuntimeError("邮件助手正在重启，请稍后在新窗口继续。")
            running = [job["action"] for job in self.jobs.values() if job["status"] == "running"]
            if action == 'agenda' and compatible(action, [other for other in running if other != 'agenda']):
                client, sequence = data.get('view_client'), data.get('view_request')
                if client is not None:
                    if not isinstance(client, str) or not 1 <= len(client) <= 40 or type(sequence) is not int or sequence < 1:
                        raise ValueError('待办查询标识无效。')
                    views = getattr(self, '_agenda_view_requests', {})
                    if sequence <= views.get(client, 0):
                        raise OperationCancelled()
                    if len(views) >= 64 and client not in views:
                        views.pop(next(iter(views)))
                    views[client] = sequence
                    self._agenda_view_requests = views
                for old_id, job in self.jobs.items():
                    if job['status'] == 'running' and job['action'] == 'agenda':
                        self.controls[old_id].event.set()
                running = [other for other in running if other != 'agenda']
            if not compatible(action, running):
                raise RuntimeError("这项操作会影响正在处理的内容，请先取消对应操作或等待完成；聊天与查询可继续使用。")
            for old_id in list(self.jobs)[:-24]:
                if self.jobs[old_id]["status"] != "running":
                    self.jobs.pop(old_id, None)
                    self.controls.pop(old_id, None)
            ident = uuid.uuid4().hex
            control = self.controls[ident] = OperationControl(action in ("scan", "literature_scan"), cancellable(action))
            self.jobs[ident] = {"status": "running", "action": action, "label": {
                "agenda_item": "读取事项详情", "agenda_save": "保存日历或任务", "scan": "检查邮件与待办", "agenda": "读取最新待办", "chat": "助手正在思考", "mails": "读取近 7 天邮件列表",
                "mail_context": "加载所选邮件会话", "agenda_context": "加载日历与任务上下文", "complete_task": "验证任务完成状态", "complete_calendar": "关闭已完成事项的提醒",
                "resolve_date": "核对待确认日期", "health": "检查账号连接", "login": "等待后台 Codex 登录", "connect": "等待 Google 授权",
                "literature_scan": "筛选订阅中的研究文献",
                "cloud_sync": "同步电脑与手机结果", "cloud_sync_settings": "更新跨设备同步设置",
                "chat_models": "读取账号可用模型", "chat_settings": "保存聊天设置",
                "chat_select": "打开历史对话", "chat_clear": "创建新对话", "chat_execute": "同步聊天中的日程与任务", "chat_dismiss": "取消聊天操作卡片",
                "starred": "读取当前星标邮件", "unstar": "取消所选邮件星标",
                "hint_context": "带入已同步事项依据",
            }.get(action, "正在处理"), "started_at": time.time()}
        def job():
            try:
                with operation_scope(control):
                    result = self.operation(action, data, ident)
                    checkpoint()
                if isinstance(result, dict) and result.get("notices"):
                    write_json(self.runtime / "notice.json", {"at": utc_now().isoformat(), "messages": result["notices"]})
                    if self.tray:
                        self.tray.notify(result["notices"])
                with self.jobs_lock:
                    self.jobs[ident].update(status="done", result=result)
            except OperationCancelled:
                with self.jobs_lock:
                    self.jobs[ident].update(status="cancelled", result={"status": "cancelled"})
            except Exception as exc:
                with self.jobs_lock:
                    self.jobs[ident].update(status="error", error=str(exc) if isinstance(exc, (RuntimeError, ValueError)) else "操作未完成，请检查连接后重试。")
        threading.Thread(target=job, daemon=True).start()
        return ident

    def cancel(self, ident):
        with self.jobs_lock:
            job = self.jobs.get(ident)
            if not job or job["status"] != "running":
                raise RuntimeError("这项操作已结束，请刷新状态。")
            control = self.controls[ident]
            if not control.cancellable:
                raise RuntimeError("这项设置操作正在完成，请稍候。")
            control.event.set()
            is_scan = control.is_scan
        if is_scan:
            status = scan_status(self.runtime)
            if status:
                try:
                    request_stop(self.runtime, status["id"])
                except RuntimeError:
                    pass
        return {"status": "cancelling", "finishing_write": control.writing}

    def operation(self, action, data, job_id):
        self.load_profile()
        if action == 'cloud_sync_settings':
            if type(data.get('enabled')) is not bool:
                raise ValueError('同步设置无效。')
            path = getattr(self, 'config_path', ROOT / 'config.json')
            with run_lock(Path(path).with_suffix('.settings.lock')):
                value = read_json(path)
                value['cloud_sync_enabled'] = data['enabled']
                write_json(path, value)
                profile = Path(value['state_file']).parent / 'profile.json'
                if profile.exists():
                    write_json(profile, value)
            self.load_profile()
            self._api = None
            return {'status': 'complete', 'notices': ['同步设置已保存。首次使用请在两端重新授权 Google，然后点击立即同步。']}
        if action == 'cloud_sync':
            return sync_now(self.value, self.runtime, self.scan_api())
        if action == "storage_report":
            return storage_report(ROOT, self.runtime, self.value['state_file'])
        if action == "storage_settings":
            return save_storage_settings(self.runtime, data)
        if action == "storage_cleanup":
            result = storage_cleanup(self.runtime, self.value['state_file'])
            return {**result, 'report':storage_report(ROOT,self.runtime,self.value['state_file'])}
        if action == "account":
            result = self.handlers[action](data)
            self.load_profile()
            with self.jobs_lock:
                self.jobs = {k: v for k, v in self.jobs.items() if k == job_id}
                self.controls = {k: v for k, v in self.controls.items() if k == job_id}
            return result
        if action == "starred":
            def star_progress(text):
                with self.jobs_lock:
                    self.jobs[job_id]["progress"] = text
            result = starred_catalog(self.value, self.api(), star_progress)
            self.starred_items = {item["id"]: item for item in result["items"]}
            return result
        if action == "unstar":
            selected = self.starred_items.get(data.get("id"))
            if not selected:
                raise RuntimeError("请刷新星标邮件后选择需要取消的一封。")
            result = remove_star(self.value, self.api(), selected)
            self.starred_items.pop(selected["id"], None)
            return result
        if action == "browser_profile":
            return save_browser_profile(self.value['account_email'], data.get('profile', ''))
        if action == "chat_models":
            discover(self.value, self.runtime)
            return chat_settings(self.value, self.runtime)
        if action == "chat_settings":
            result = save_chat_settings(self.value, self.runtime, ROOT / "config.json", data.get("model", ""), data.get("effort", ""))
            self.value = self.config_loader()
            self.model.config = self.value
            return result
        if action == "scan":
            engine = Engine(self.value, self.scan_api, Classifier(self.value, self.runtime), self.runtime)
            if current_operation():
                engine.cancel_event = current_operation().event
            def progress(text):
                with self.jobs_lock:
                    if self.jobs[job_id].get("progress") != text:
                        self.jobs[job_id]["stage_started_at"] = time.time()
                    self.jobs[job_id]["progress"] = text
            engine.progress = progress
            choice = data.get("choice", "manual")
            if choice not in ("manual", "approve", "skip"):
                raise RuntimeError("检查选项无效。")
            return engine.run(**{choice: True})
        if action == "literature_scan":
            engine = Engine(self.value, self.scan_api, Classifier(self.value, self.runtime), self.runtime)
            if current_operation():
                engine.cancel_event = current_operation().event
            def literature_progress(text):
                with self.jobs_lock:
                    if self.jobs[job_id].get("progress") != text:
                        self.jobs[job_id]["stage_started_at"] = time.time()
                    self.jobs[job_id]["progress"] = text
            engine.progress = literature_progress
            return engine.run(literature_manual=True, literature_lookback_days=data.get("lookback_days"))
        if action == "agenda":
            if data.get("period") not in ("today", "week", "month", "undated", "overdue"):
                raise RuntimeError("日期范围无效。")
            key = (self.value["account_email"], data["period"], data.get("anchor"), bool(data.get("calendar_grid")),
                   utc_now().date().isoformat(), Path(self.value["state_file"]).stat().st_mtime_ns)
            cached = self.agenda_cache.get(key)
            if cached and not data.get("fresh") and time.monotonic() - cached[0] < 30:
                return cached[1]
            control = current_operation()
            if control:
                control.network_deadline = time.monotonic() + 20
            range_key = ('range', self.value['account_email'], key[-1])
            shared = self.agenda_cache.get(range_key)
            snapshot = shared[1] if shared and not data.get('fresh') and time.monotonic()-shared[0] < 30 else None
            result = project_agenda(snapshot, data['period'], anchor=data.get('anchor'), calendar_grid=bool(data.get('calendar_grid'))) if snapshot else None
            if result is None:
                if data['period'] in ('today', 'week', 'month'):
                    snapshot = read_agenda(self.value, 'month', self.api(), anchor=data.get('anchor'), calendar_grid=True, palette_fresh=bool(data.get('fresh')))
                    result = project_agenda(snapshot, data['period'], anchor=data.get('anchor'), calendar_grid=bool(data.get('calendar_grid')))
                    if result is None:  # Preserve partial-read errors without projecting incomplete data.
                        result = read_agenda(self.value, data['period'], self.api(), anchor=data.get('anchor'), calendar_grid=bool(data.get('calendar_grid')), palette_fresh=bool(data.get('fresh')))
                else:
                    result = read_agenda(self.value, data['period'], self.api(), anchor=data.get('anchor'), palette_fresh=bool(data.get('fresh')))
            checkpoint()
            if not result["errors"]:
                if len(self.agenda_cache) >= 16:
                    self.agenda_cache.pop(next(iter(self.agenda_cache)))
                self.agenda_cache[key] = (time.monotonic(), result)
                if snapshot and not snapshot['errors']:
                    self.agenda_cache[range_key] = (shared[0] if shared and snapshot is shared[1] else time.monotonic(), snapshot)
                    result = {**result, 'range_snapshot': snapshot}
            return result
        if action == 'calendar_colors':
            if current_operation():
                current_operation().network_deadline = time.monotonic() + 15
            return self.api().calendar_palette(fresh=True)
        if action == "agenda_item":
            return read_item(self.value, self.api(), data)
        if action == "agenda_save":
            self.agenda_cache.clear()
            control = current_operation()
            if control:
                control.network_deadline = time.monotonic() + 25
            return save_item(self.value, self.api(), data)
        if action == "complete_task":
            self.agenda_cache.clear()
            return complete_task(self.value, self.api(), data["task"])
        if action == 'complete_calendar':
            self.agenda_cache.clear()
            return complete_calendar_item(self.value, self.api(), data['task'])
        if action == "resolve_date":
            def date_progress(text):
                with self.jobs_lock:
                    if self.jobs[job_id].get("progress") != text:
                        self.jobs[job_id]["stage_started_at"] = time.time()
                    self.jobs[job_id]["progress"] = text
            return resolve_date(self.value, self.api(), self.model, self.runtime, data["key"], data.get("deadline"),
                bool(data.get("dismiss")), refresh=bool(data.get("refresh")),
                expected_version=data.get("thread_version"), progress=date_progress)
        if action == "chat":
            import tempfile
            from chat_attachments import prepare
            with tempfile.TemporaryDirectory(prefix="chat-upload-", dir=self.runtime) as folder:
                documents, images = prepare(data.get("attachments", []), folder)
                return self.chat.answer(data.get("message") or "请分析这些附件。", data.get("mode", "工作讨论"),
                    ChatAgenda(self.value, self.api), attachments=documents, images=images)
        if action in ("chat_execute", "chat_dismiss"):
            self.agenda_cache.clear()
            return self.chat.execute_plan(data.get("id"), ChatAgenda(self.value, self.api), dismiss=action == "chat_dismiss")
        if action == "hint_context":
            hints = work_hints(read_json(self.value["state_file"]))
            selected = next((item for item in hints if item["id"] == data.get("id")), None)
            if selected is None:
                raise RuntimeError("这条提示已变化或不再待处理，请刷新后重新选择。")
            with self.chat.lock:
                self.chat.context["work_item"] = {
                    **selected, "basis": "最近同步的本地记录；此次未重新读取原邮件或日历，需核实时请加载最新上下文。"}
            return {"status": "complete", "prompt": selected["prompt"]}
        if action == "chat_clear":
            self.chat.clear()
            return {"status": "complete"}
        if action == "chat_select":
            return self.chat.select(data.get("id", ""))
        if action == "mails":
            return {"items": mail_catalog(self.value, self.api()), "read_at": utc_now().isoformat()}
        if action == "mail_context":
            context = selected_mail_context(self.value, self.api(), data.get("thread_ids", []))
            checkpoint()
            with self.chat.lock:
                self.chat.context["selected_mail_threads"] = context
                self.chat.context["mail_read_at"] = utc_now().isoformat()
            return {"count": len(context)}
        if action == "agenda_context":
            context = read_agenda(self.value, data.get("period", "week"), self.api())
            checkpoint()
            with self.chat.lock:
                self.chat.context["agenda"] = context
            return {"count": len(context["dated"]) + len(context["undated"]), "errors": context["errors"]}
        if action == "context_clear":
            with self.chat.lock:
                self.chat.context.clear()
            return {"status": "complete"}
        if action == "resolve_stars":
            with run_lock(Path(self.value["state_file"]).with_suffix(".program.lock")):
                state = read_json(self.value["state_file"])
                for ident in state["star_check"].get("pending_write_attempts", {}):
                    state["star_check"]["decisions"][ident].update(suppressed_by_user=True, resolved_by_user_at=utc_now().isoformat())
                state["star_check"]["pending_write_attempts"] = {}
                write_json(self.value["state_file"], state)
            return {"status": "complete", "notices": ["已保留 Gmail 当前星标，永久停止对这些消息再次自动加星。"]}
        if action == "preferences":
            if action not in self.handlers:
                raise RuntimeError("请重开后台以使用个性化设置。")
            result = self.handlers[action](data)
            self.value = self.config_loader()
            self.model.config = self.value
            return result
        if action in self.handlers:
            if action == "connect":
                self._api = None
                self.agenda_cache.clear()
            return self.handlers[action]()
        raise RuntimeError("不支持这个操作。")

    def open_window(self, page=None):
        import subprocess
        if page is not None and page not in ("home", "today", "chat", "literature", "starred", "confirm", "overdue", "settings"):
            raise ValueError("导航页面无效。")
        with self.window_lock:
            if page is not None:
                self.navigation = {"id": uuid.uuid4().hex, "page": page}
            if self.window_icons and self.window_icons.focus_window():
                return
            # Chrome needs a moment to register its window; rapid clicks reuse
            # that pending launch too, rather than creating several windows.
            now = time.monotonic()
            if self.window_launch_at is not None and now - self.window_launch_at < 3:
                return
            target = page or "home"
            url = f"http://127.0.0.1:{self.server.server_port}/?key={self.token}&page={target}"
            subprocess.Popen([str(chrome_executable()), *chrome_profile_arguments(getattr(self, 'value', {}).get('account_email', '')), "--app=" + url, "--window-size=1200,860"], creationflags=0x08000000)
            self.window_launch_at = now

    def notify_updates(self):
        notice = read_json(self.runtime / "notice.json") if (self.runtime / "notice.json").exists() else {}
        self.tray.notify(notice.get("messages") or ["有需要处理的更新。"])

    def tray_action(self, action):
        if action in ("show", "home", "today", "chat", "literature", "starred", "confirm", "overdue", "settings"):
            self.open_window(None if action == "show" else action)
        elif action in ("pause", "resume"):
            try:
                self.submit("pause" if action == "pause" else "enable", {})
            except RuntimeError:
                pass
        elif action == "restart":
            with self.jobs_lock:
                if getattr(self, "restart_requested", False):
                    return
                self.restart_requested = True
                running = any(job["status"] == "running" for job in self.jobs.values())
                if not running:
                    self.stop_event.set()
            if running and self.tray:
                self.tray.notify_status("当前操作完成并保存后，邮件助手会自动重启。")
        elif action == "quit":
            with self.jobs_lock:
                running = any(job["status"] == "running" for job in self.jobs.values())
            if running:
                if self.tray:
                    self.tray.notify(["当前操作结束后可退出助手。"])
            else:
                self.stop_event.set()


def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, status, data, content_type="application/json; charset=utf-8", cookie=False):
            raw = json.dumps(data, ensure_ascii=False).encode() if content_type.startswith("application/json") else data
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; script-src 'self'; connect-src 'self'; frame-ancestors 'none'")
            if cookie:
                self.send_header("Set-Cookie", f"assistant_session={app.token}; HttpOnly; SameSite=Strict; Path=/")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def authorized(self):
            if self.headers.get("Host") != f"127.0.0.1:{app.server.server_port}":
                return False
            cookie = SimpleCookie()
            try:
                cookie.load(self.headers.get("Cookie", ""))
                value = cookie.get("assistant_session")
                return bool(value and secrets.compare_digest(value.value, app.token))
            except Exception:
                return False

        def do_GET(self):
            request = urlparse(self.path)
            boot = (self.headers.get("Host") == f"127.0.0.1:{app.server.server_port}" and request.path == "/"
                    and secrets.compare_digest(parse_qs(request.query).get("key", [""])[0], app.token))
            if not boot and not self.authorized():
                self.send(403, {"error": "请从邮件助手快捷方式打开此窗口。"})
                return
            if request.path == "/api/state":
                self.send(200, app.snapshot())
            elif request.path.startswith("/api/job/"):
                with app.jobs_lock:
                    job = dict(app.jobs.get(request.path.rsplit("/", 1)[-1], {"status": "error", "error": "操作记录已失效。"}))
                self.send(200, job)
            elif request.path in ("/", "/app.js", "/calendar.js", "/calendar.css", "/style.css", "/preferences.css", "/account-guide.html", "/user-guide.html", "/account-guide-en.html", "/user-guide-en.html", "/i18n.js", "/i18n-en.json"):
                name = {"/": "index.html", "/app.js": "app.js", "/calendar.js": "calendar.js", "/calendar.css": "calendar.css", "/style.css": "style.css", "/preferences.css": "preferences.css", "/account-guide.html": "account-guide.html", "/user-guide.html": "user-guide.html", "/account-guide-en.html": "account-guide-en.html", "/user-guide-en.html": "user-guide-en.html", "/i18n.js": "i18n.js", "/i18n-en.json": "i18n-en.json"}[request.path]
                content_type = "text/html; charset=utf-8" if request.path in ("/", "/account-guide.html", "/user-guide.html", "/account-guide-en.html", "/user-guide-en.html") else "text/javascript; charset=utf-8" if request.path in ("/app.js", "/calendar.js", "/i18n.js") else "application/json; charset=utf-8" if request.path == "/i18n-en.json" else "text/css; charset=utf-8"
                payload = json.loads((ROOT / "web" / name).read_text(encoding="utf-8")) if request.path == "/i18n-en.json" else (ROOT / "web" / name).read_bytes()
                self.send(200, payload, content_type, cookie=boot)
            elif request.path in ("/favicon.ico", "/app-icon.png"):
                # Chrome draws its caption icon from the page favicon itself;
                # WM_SETICON alone only changes Windows' native icon metadata.
                # WindowIcons supplies colored native taskbar icons at both sizes.
                name = "window-title-empty.ico" if request.path == "/favicon.ico" else "mail-assistant-transparent.png"
                content_type = "image/x-icon" if request.path == "/favicon.ico" else "image/png"
                self.send(200, (ROOT / "assets" / name).read_bytes(), content_type)
            else:
                self.send(404, {"error": "页面不存在。"})

        def do_POST(self):
            if not self.authorized() or self.headers.get("Origin") != f"http://127.0.0.1:{app.server.server_port}":
                self.send(403, {"error": "此请求未获授权。"})
                return
            try:
                size = int(self.headers.get("Content-Length", 0))
                if size < 1 or size > 22000000 or not self.headers.get("Content-Type", "").startswith("application/json"):
                    raise RuntimeError("请求内容无效。")
                data = json.loads(self.rfile.read(size))
                if self.path == "/api/action":
                    self.send(200, {"job": app.submit(data["action"], data.get("data", {}))})
                elif self.path == "/api/stop-scan":
                    self.send(200, request_stop(app.runtime, data.get("id")))
                elif self.path == "/api/cancel":
                    self.send(200, app.cancel(data.get("id")))
                elif self.path == "/api/open":
                    if data.get("literature_id"):
                        state = read_json(app.value["state_file"])
                        paper = state.get("literature", {}).get("articles", {}).get(data["literature_id"])
                        url = paper.get("article_url", "") if paper else ""
                        if not public_https(url):
                            raise RuntimeError("论文链接不可用，请查看原订阅邮件。")
                    else:
                        url = data.get("url") or service_url(data["service"], app.value["account_email"])
                        if not valid_link(url):
                            raise RuntimeError("链接不属于受支持的 Google 或 ChatGPT 页面。")
                        url = google_launch_url(url, app.value["account_email"])
                    open_in_chrome(url)
                    self.send(200, {"status": "opened"})
                else:
                    self.send(404, {"error": "操作不存在。"})
            except Exception as exc:
                self.send(400, {"error": str(exc) if isinstance(exc, RuntimeError) else "请求无效。"})
    return Handler


def run_desktop(config_loader, handlers, show=True, notify=False):
    restart = False
    try:
        with run_lock(RUNTIME / "desktop.lock"):
            app = Desktop(config_loader(), config_loader, handlers)
            app.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
            threading.Thread(target=app.server.serve_forever, daemon=True).start()
            write_json(RUNTIME / "desktop-status.json", {"port": app.server.server_port, "version": VERSION, "pid": __import__("os").getpid()})
            try:
                app.tray = Tray(app.tray_action, lambda: preferences(app.value)["language"])
            except Exception:
                app.tray = None
            try:
                from window_icons import WindowIcons
                window_icons = WindowIcons(chrome_executable(), ROOT / "assets")
            except (OSError, AttributeError, RuntimeError):
                window_icons = None
            app.window_icons = window_icons
            if show or not app.tray:
                app.open_window()
            if notify and app.tray:
                app.notify_updates()
            icon_refresh_at = 0
            storage_check_at = 0
            try:
                while not app.stop_event.wait(0.5):
                    if time.monotonic() >= storage_check_at:
                        storage_check_at = time.monotonic() + 3600
                        with app.jobs_lock:
                            if not any(job['status']=='running' for job in app.jobs.values()):
                                try:
                                    automatic_cleanup(app.runtime, app.value['state_file'])
                                except (RuntimeError,OSError,ValueError):
                                    storage_check_at = time.monotonic() + 60
                    if app.restart_requested:
                        with app.jobs_lock:
                            running = any(job["status"] == "running" for job in app.jobs.values())
                            if not running:
                                app.stop_event.set()
                        continue
                    if window_icons and time.monotonic() >= icon_refresh_at:
                        try:
                            window_icons.refresh()
                        except OSError:
                            pass
                        icon_refresh_at = time.monotonic() + 3
                    path = RUNTIME / "desktop-request.json"
                    if path.exists():
                        try:
                            request = read_json(path)
                            if request.get("id") != app.request_id:
                                app.request_id = request.get("id")
                                if request.get("show"):
                                    app.open_window()
                                if request.get("notify") and app.tray:
                                    app.notify_updates()
                        except (ValueError, OSError):
                            pass
            finally:
                restart = app.restart_requested
                if window_icons:
                    if restart:
                        window_icons.close_windows()
                    window_icons.close()
                app.server.shutdown()
                app.server.server_close()
                if app.tray:
                    app.tray.stop()
    except RuntimeError as exc:
        if "另一轮" not in str(exc):
            raise
        write_json(RUNTIME / "desktop-request.json", {"id": uuid.uuid4().hex, "show": show, "notify": notify})

    # The old server, tray and exclusive desktop lock are released before relaunch.
    if restart:
        launch_restart()


def launch_restart():
    import subprocess
    import sys
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    executable = str(pythonw if pythonw.exists() else Path(sys.executable))
    return subprocess.Popen([executable, str(ROOT / "main.py"), "--ui"],
                            cwd=ROOT, creationflags=0x08000000)
