import argparse
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import uuid
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from urllib.parse import urlencode
from agenda_view import AgendaWindow
from browser_links import open_in_chrome, google_launch_url
from classifier import Classifier, MATCH_SCHEMA
from engine import Engine
from google_api import Google, authorize
from schedule import parse, utc_now
from preferences import save_preferences
from accounts import load_config, runtime_for, save_account, detect_codex
from operation_control import current as current_operation, checkpoint
from scan_control import run_model
from storage import SecretStore, read_json, run_lock, write_json
from interface_language import text as interface_text
from preferences import preferences

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "vendor"))
RUNTIME = ROOT / "runtime"
CONFIG = ROOT / "config.json"
SERVICE_LINKS = {
    "gmail": ("Gmail", "g", "https://mail.google.com/mail/u/"),
    "calendar": ("Calendar", "c", "https://calendar.google.com/calendar/r"),
    "tasks": ("Tasks", "t", "https://calendar.google.com/calendar/u/0/r/tasks"),
}


def local_time(value):
    return parse(value).astimezone(__import__("zoneinfo").ZoneInfo("Asia/Shanghai")).strftime("%m月%d日 %H:%M") if value else "尚未执行"


def catchup_text(pending):
    text = "有未完成的计划检查，正在等待你此前的补查决定。\n请点击“同意补查”开始，或点击“跳过这次补查”。"
    windows = pending.get("ranges") or {"邮件检查": pending.get("range", {})}
    names = {"star_check": "待回复邮件", "daily_scan": "日历和 Tasks 待办", "literature": "期刊与 Scholar 文献推送"}
    for branch, window in windows.items():
        if window.get("from") and window.get("to"):
            text += f"\n{names.get(branch, branch)}：{local_time(window['from'])} 至 {local_time(window['to'])}（北京时间）"
    return text


def config():
    return load_config(CONFIG)


def components():
    value = config()
    runtime = runtime_for(value, RUNTIME)
    store = SecretStore(runtime / "google-token.bin")
    model = Classifier(value, runtime)
    return value, store, model, Engine(value, lambda: Google(store), model, runtime)


def health(test_model=False):
    value, store, model, _ = components()
    runtime = runtime_for(value, RUNTIME)
    result = {"google": False, "codex": model.logged_in(), "tasks": False, "calendar": False,
              "account": value["account_email"], "model_verified": False, "errors": [], "at": utc_now().isoformat()}
    try:
        api = Google(store)
        if api.profile().get("emailAddress", "").lower() != value["account_email"].lower():
            raise RuntimeError("Google 账号不匹配。")
        result["google"] = True
        try:
            api.events(utc_now(), utc_now().replace(microsecond=0) + __import__("datetime").timedelta(days=1))
            result["calendar"] = True
        except Exception:
            result["errors"].append("Calendar 接口尚不可用，请检查 API 是否启用及授权。")
        try:
            api.default_tasks()
            result["tasks"] = True
        except Exception:
            result["errors"].append("Tasks 接口尚不可用，请检查 API 是否启用及授权。")
    except Exception as exc:
        result["errors"].append(str(exc) if isinstance(exc, RuntimeError) else "Google 连接检测未完成。")
    if result["codex"] and test_model:
        try:
            # No personal emails are used for this readiness test.
            answer = model.ask("这是一项程序就绪检测。请仅返回空字符串 id，不调用工具。", {"test": True}, MATCH_SCHEMA)
            result["model_verified"] = answer == {"id": ""}
        except Exception:
            checkpoint()
            result["errors"].append("后台智能判断测试未通过。")
    else:
        prior = read_json(runtime / "health.json") if (runtime / "health.json").exists() else {}
        result["model_verified"] = bool(prior.get("model_verified")) and result["codex"]
    checkpoint()
    result["ready_for_handover"] = result["google"] and result["calendar"] and result["tasks"] and result["codex"] and result["model_verified"]
    write_json(runtime / "health.json", result)
    return result


def notify_ui(result):
    if result.get("notices"):
        write_json(runtime_for(config(), RUNTIME) / "notice.json", {"at": utc_now().isoformat(), "messages": result["notices"]})
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        subprocess.Popen([str(pythonw), str(ROOT / "main.py"), "--resident", "--notify"], cwd=ROOT, creationflags=0x08000000)


class Window:
    def __init__(self, root):
        self.root = root
        root.iconbitmap(str(ROOT / "assets" / "mail-assistant-296.ico"))
        root.title("邮件助手 2.9.4")
        root.geometry("900x850")
        root.minsize(760, 600)
        self.busy = False
        self.close_requested = False
        self.closed = False
        self.events = queue.Queue()
        self.controls = []
        self.operation_label = ""
        self.operation_started = 0
        self.feedback = ""
        self.external_running = False
        self.last_local_refresh = time.monotonic()
        style = ttk.Style(root)
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 18, "bold"))
        style.configure("TLabel", font=("Microsoft YaHei UI", 10))
        style.configure("TButton", font=("Microsoft YaHei UI", 10), padding=7)
        frame = ttk.Frame(root, padding=24)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="邮件助手", style="Title.TLabel").pack(anchor="w")
        ttk.Label(frame, text="每天 9:00、14:00、20:00 检查待回复邮件 · 每天 9:00 整理 Calendar / Tasks 待办").pack(anchor="w", pady=(8, 16))
        shortcuts = ttk.Frame(frame)
        shortcuts.pack(fill="x", pady=(0, 8))
        self.service_buttons = {}
        for service, (name, key, _) in SERVICE_LINKS.items():
            command = lambda selected=service: self.open_service(selected)
            widget = ttk.Button(shortcuts, text=f"打开 {name}  Ctrl+Alt+{key.upper()}", command=command)
            widget.pack(side="left", padx=(0, 8))
            self.service_buttons[service] = widget
            for letter in (key, key.upper()):
                root.bind(f"<Control-Alt-{letter}>", lambda event, selected=service: self.open_service(selected))
        overview_row = ttk.Frame(frame)
        overview_row.pack(fill="x", pady=(0, 8))
        self.agenda_buttons = {}
        for period, label in (("week", "本周待办"), ("month", "本月待办")):
            widget = ttk.Button(overview_row, text=label, command=lambda selected=period: self.show_agenda(selected))
            widget.pack(side="left", padx=(0, 8))
            self.agenda_buttons[period] = widget
        self.agenda_windows = {}
        self.status = tk.StringVar()
        ttk.Label(frame, textvariable=self.status, wraplength=820).pack(anchor="w", pady=8)
        self.catchup_hint = tk.StringVar()
        self.hint_label = ttk.Label(frame, textvariable=self.catchup_hint, wraplength=820, foreground="#8a3705")
        self.hint_label.pack(anchor="w", pady=(0, 4))
        self.progress = ttk.Progressbar(frame, mode="indeterminate")

        def button(parent, text, command):
            widget = ttk.Button(parent, text=text, command=command)
            widget.pack(side="left", padx=4)
            self.controls.append(widget)
            return widget

        connection = ttk.Frame(frame)
        connection.pack(fill="x", pady=8)
        self.connection_toggle = ttk.Button(connection, command=self.toggle_connection)
        self.connection_toggle.pack(anchor="w")
        group = self.connection_group = ttk.Frame(connection, padding=12)
        ttk.Label(group, text="关闭窗口后无需重复连接；授权失效时再重新登录。").pack(anchor="w", pady=(0, 8))
        row = ttk.Frame(group)
        row.pack(fill="x")
        button(row, "1 选择 Google 配置", self.choose_client)
        button(row, "2 连接 Google", lambda: self.work(self.connect, "正在等待 Google 授权并检查连接"))
        button(row, "3 登录后台 Codex", lambda: self.work(self.login, "正在等待后台 Codex 登录"))
        button(row, "4 检查连接", lambda: self.work(lambda: health(True), "正在检查连接和智能判断服务，可能需要数分钟"))
        ttk.Button(group, text="没有 Google 配置？打开设置引导", command=self.guide).pack(anchor="w", pady=(10, 0))
        actions = ttk.LabelFrame(frame, text="检查与补查", padding=12)
        actions.pack(fill="x", pady=8)
        row = ttk.Frame(actions)
        row.pack(fill="x")
        self.full_button = button(row, "现在完整检查", lambda: self.run_engine(manual=True))
        self.approve_button = button(row, "同意补查", lambda: self.run_engine(approve=True))
        self.skip_button = button(row, "跳过这次补查", lambda: self.run_engine(skip=True))
        button(row, "保留当前星标状态", self.resolve_stars)
        row = ttk.Frame(frame)
        row.pack(fill="x", pady=8)
        button(row, "启用后台计划", lambda: self.work(enable_schedule, "正在核对并启用后台计划"))
        button(row, "暂停后台计划", lambda: self.work(disable_schedule, "正在暂停后台计划"))
        ttk.Button(row, text="刷新状态", command=self.refresh).pack(side="left", padx=4)
        details_frame = ttk.Frame(frame)
        details_frame.pack(fill="both", expand=True, pady=(10, 0))
        self.details = tk.Text(details_frame, height=10, wrap="word", font=("Microsoft YaHei UI", 10), relief="flat", padx=12, pady=12)
        scroll = ttk.Scrollbar(details_frame, orient="vertical", command=self.details.yview)
        self.details.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.details.pack(side="left", fill="both", expand=True)
        ready = read_json(runtime_for(config(), RUNTIME) / "health.json") if (runtime_for(config(), RUNTIME) / "health.json").exists() else {}
        self.connection_expanded = not (ready.get("google") and ready.get("codex"))
        self.update_connection_menu()
        self.refresh()
        self.poll_id = self.root.after(100, self.poll_events)
        root.protocol("WM_DELETE_WINDOW", self.close)

    def close(self):
        if self.closed:
            return
        if self.busy:
            # Keep the event loop alive so closing the window does not stop a scan.
            self.close_requested = True
            self.root.withdraw()
            return
        self.closed = True
        self.root.after_cancel(self.poll_id)
        for window in self.agenda_windows.values():
            window.close()
        self.root.destroy()

    def open_service(self, service):
        name, _, base = SERVICE_LINKS[service]
        query = urlencode({"authuser": config()["account_email"]})
        url = f"{base}?{query}" + ("#inbox" if service == "gmail" else "")
        try:
            open_in_chrome(google_launch_url(url, config()["account_email"]))
        except RuntimeError as exc:
            messagebox.showerror("邮件助手", str(exc))
        except Exception:
            messagebox.showerror("邮件助手", f"无法在 Google Chrome 打开 {name}，请检查 Chrome 是否能正常启动。")
        return "break"

    def toggle_connection(self):
        self.connection_expanded = not self.connection_expanded
        self.update_connection_menu()

    def update_connection_menu(self):
        self.connection_toggle.configure(text=("▼" if self.connection_expanded else "▶") + " 账号连接与设置（授权会保留）")
        if self.connection_expanded:
            self.connection_group.pack(fill="x", pady=(4, 0))
        else:
            self.connection_group.pack_forget()

    def show_agenda(self, period):
        previous = self.agenda_windows.get(period)
        if previous and not previous.closed and previous.root.winfo_exists():
            previous.root.deiconify()
            previous.root.lift()
            return
        self.agenda_windows[period] = AgendaWindow(
            self.root, period, config(), lambda: Google(SecretStore(runtime_for(config(), RUNTIME) / "google-token.bin")))

    def work(self, operation, label="正在处理"):
        if self.busy:
            messagebox.showinfo("邮件助手", "正在处理，请稍候。")
            return
        self.busy = True
        self.operation_label = label
        self.operation_started = time.monotonic()
        self.feedback = ""
        self.progress.pack(fill="x", pady=(0, 4), before=self.connection_toggle.master)
        self.progress.start(15)
        self.refresh()

        def job():
            try:
                result = operation()
                self.events.put(("finished", result, None))
            except Exception as exc:
                text = str(exc) if isinstance(exc, RuntimeError) else "操作未完成，请检查设置后重试。"
                self.events.put(("finished", None, text))
        threading.Thread(target=job, daemon=True).start()

    def report_progress(self, text):
        # Only the UI thread touches Tk; workers pass short, body-free messages.
        self.events.put(("progress", text, None))

    def poll_events(self):
        try:
            while True:
                kind, value, error = self.events.get_nowait()
                if kind == "progress" and self.busy:
                    self.operation_label = value
                elif kind == "finished":
                    self.finish(value, error)
                    if self.closed:
                        return
        except queue.Empty:
            pass
        if self.busy:
            elapsed = int(time.monotonic() - self.operation_started)
            self.status.set(f"{self.operation_label}…… 已用时 {elapsed} 秒")
        elif time.monotonic() - self.last_local_refresh >= 1:
            self.last_local_refresh = time.monotonic()
            self.refresh()
        self.poll_id = self.root.after(100, self.poll_events)

    def finish(self, result, error):
        self.busy = False
        self.progress.stop()
        self.progress.configure(value=0)
        self.progress.pack_forget()
        self.feedback = "操作未完成，请查看提示。" if error else "操作已完成。"
        if isinstance(result, dict):
            self.feedback = {
                "needs_confirmation": "等待补查确认：请先选择“同意补查”或“跳过这次补查”。",
                "complete": "本次邮件检查已完成。",
                "partial": "本次检查已完成一部分，剩余事项请查看下方提示。",
                "failed": "本次检查未完成，请查看下方提示。",
                "idle": "目前没有到期的计划检查。",
                "skipped": "已跳过这次补查，后续计划已恢复。",
            }.get(result.get("status"), self.feedback)
        if self.close_requested:
            needs_attention = bool(error) or isinstance(result, dict) and (
                result.get("notices") or result.get("status") in ("needs_confirmation", "partial", "failed"))
            if not needs_attention:
                self.close()
                return
            self.close_requested = False
            self.root.deiconify()
        self.refresh()
        if error:
            messagebox.showerror("邮件助手", error)
        elif isinstance(result, dict):
            if result.get("status") == "needs_confirmation":
                state = read_json(config()["state_file"])
                messagebox.showinfo("等待补查确认", catchup_text(state.get("pending_catchup") or {}))
            elif result.get("notices"):
                messagebox.showinfo("邮件助手", "\n\n".join(result["notices"]))

    def choose_client(self):
        selected = filedialog.askopenfilename(title=interface_text("选择 Google 桌面客户端 JSON", preferences(config())["language"]), filetypes=[(interface_text("JSON 配置", preferences(config())["language"]), "*.json")])
        if selected:
            try:
                client = read_json(selected).get("installed", {})
                if not client.get("client_id"):
                    raise RuntimeError("这不是桌面应用 OAuth 配置。")
                value = config()
                value["credential_file"] = selected
                write_json(CONFIG, value)
                self.refresh()
            except Exception:
                messagebox.showerror("邮件助手", "配置无效，请选择 Google Cloud 下载的桌面应用 JSON。")

    def connect(self):
        value, store, _, _ = components()
        if not value.get("credential_file"):
            raise RuntimeError("请先选择 Google OAuth 桌面应用配置。")
        authorize(value["credential_file"], store, value["account_email"], bool(value.get('cloud_sync_enabled')))
        return health(False)

    def login(self):
        executable = config()["codex_executable"]
        # The official local-browser sign-in flow, no token extraction or copying from the app.
        proc = subprocess.run([executable, "login"], capture_output=True, timeout=300, creationflags=0x08000000)
        if proc.returncode:
            raise RuntimeError("后台 Codex 登录尚未完成，请重新点击登录。")
        return health(True)

    def run_engine(self, **kwargs):
        if self.busy or self.external_running:
            messagebox.showinfo("邮件助手", "检查正在进行，窗口顶部会显示当前进度。")
            return
        pending = read_json(config()["state_file"]).get("pending_catchup")
        if kwargs.get("manual") and pending and pending.get("status") != "approved_in_progress":
            self.refresh()
            messagebox.showinfo("等待补查确认", catchup_text(pending))
            return

        def operation():
            engine = components()[3]
            engine.progress = self.report_progress
            return engine.run(**kwargs)

        self.work(operation, "正在记录跳过决定" if kwargs.get("skip") else "正在检查邮件并同步待办")

    def resolve_stars(self):
        if not messagebox.askyesno("保留当前星标状态", "对未能验证的自动加星消息，保留 Gmail 目前的状态，并永久停止再次自动加星吗？"):
            return
        state_path = Path(config()["state_file"])
        try:
            with run_lock(state_path.with_suffix(".program.lock")):
                state = read_json(state_path)
                for ident in state["star_check"].get("pending_write_attempts", {}):
                    state["star_check"]["decisions"][ident].update(suppressed_by_user=True, resolved_by_user_at=utc_now().isoformat())
                state["star_check"]["pending_write_attempts"] = {}
                write_json(state_path, state)
            self.refresh()
        except RuntimeError as exc:
            messagebox.showerror("邮件助手", str(exc))

    def refresh(self):
        value = config()
        state = read_json(value["state_file"])
        ready = read_json(runtime_for(config(), RUNTIME) / "health.json") if (runtime_for(config(), RUNTIME) / "health.json").exists() else {}
        was_external = self.external_running
        self.external_running = False
        if not self.busy:
            try:
                with run_lock(Path(value["state_file"]).with_suffix(".program.lock")):
                    pass
            except RuntimeError:
                self.external_running = True
        if self.external_running and not was_external:
            self.progress.pack(fill="x", pady=(0, 4), before=self.connection_toggle.master)
            self.progress.start(15)
        elif was_external and not self.external_running and not self.busy:
            self.progress.stop()
            self.progress.configure(value=0)
            self.progress.pack_forget()
            status = state["daily_scan"].get("status")
            self.feedback = "本次邮件检查已完成。" if status == "complete" else "另一轮检查已结束，请查看同步状态和提示。"
        text = f"账号：{value['account_email']}\n后台计划：{'已启用（登录 Windows 后自动运行）' if value['scheduler_enabled'] else '未启用'}"
        if not value.get("handover_completed"):
            text += " · 旧的 Codex 定时任务仍保留，连接验证后再切换"
        pending = state.get("pending_catchup")
        if self.busy:
            text = f"{self.operation_label}…… 已用时 {int(time.monotonic() - self.operation_started)} 秒"
        elif self.external_running:
            text += "\n正在执行已确认的邮件检查；此窗口会自动刷新结果。"
            decision = (pending or {}).get("user_decision")
            if isinstance(decision, dict) and decision.get("decided_at"):
                elapsed = max(0, int((utc_now() - parse(decision["decided_at"])).total_seconds()))
                text += f" 已用时 {elapsed // 60} 分 {elapsed % 60} 秒。"
        elif self.feedback:
            text += "\n" + self.feedback
        self.status.set(text)
        hint = catchup_text(pending) if pending and not self.busy else ""
        if pending and pending.get("status") == "approved_in_progress":
            hint = "补查已获得你的同意，正在执行。无需再次点击检查按钮。" if self.external_running or self.busy else "补查已获得你的同意，尚未完成。请查看下方状态。"
        self.catchup_hint.set(hint)
        for control in self.controls:
            control.configure(state="disabled" if self.busy or self.external_running else "normal")
        self.full_button.configure(text="检查正在进行" if self.external_running else "先处理待确认补查" if pending else "现在完整检查")
        for control in (self.approve_button, self.skip_button):
            control.configure(state="normal" if pending and not self.busy and not self.external_running else "disabled")
        lines = [f"Google：{'已连接' if ready.get('google') else '等待授权'}", f"后台 Codex：{'已登录' if ready.get('codex') else '等待登录'}",
                 f"Calendar：{'已连接' if ready.get('calendar') else '等待连接'} · Google Tasks：{'已连接' if ready.get('tasks') else '等待连接'}",
                 f"客户端配置：{'已选择' if value.get('credential_file') else '未选择'}",
                 "上次邮件检查：" + local_time(state["star_check"].get("last_completed_at")),
                 "上次完整待办扫描：" + local_time(state["daily_scan"].get("last_full_successful_scan_at")),
                 f"待同步无日期事项：{len(state['google_tasks'].get('pending_undated_tasks', []))}",
                 f"待同步日历事项：{len(state['calendar_sync'].get('pending', []))}"]
        if pending:
            label = "正在执行的补查：" if pending.get("status") == "approved_in_progress" else "有待确认的补查："
            lines.append(label + ("、".join(pending.get("missed_scheduled_times", [])) or "之前未完成的检查"))
            windows = pending.get("ranges") or {"邮件": pending.get("range", {})}
            for branch, window in windows.items():
                lines.append(f"补查范围：{local_time(window.get('from'))} 至 {local_time(window.get('to'))}（北京时间）")
        lines.extend(ready.get("errors", []))
        if (runtime_for(config(), RUNTIME) / "notice.json").exists():
            lines.extend(read_json(runtime_for(config(), RUNTIME) / "notice.json").get("messages", []))
        position = self.details.yview()[0]
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        self.details.insert("1.0", "\n\n".join(lines))
        self.details.configure(state="disabled")
        self.details.yview_moveto(position)

    def guide(self):
        window = tk.Toplevel(self.root)
        window.title("Google 授权设置")
        window.geometry("750x500")
        text = ("只需设置一次\n\n1. 在 Google Cloud 选择你自己的项目，启用 Gmail API、Google Calendar API、Google Tasks API。\n\n"
                "2. 打开 Google Auth platform：配置应用名称和联系邮箱。个人 Gmail 账号选择 External；测试用户添加自己的 Google 邮箱。\n\n"
                "3. 在 Clients 创建客户端，类型选择 Desktop app（桌面应用），下载 JSON。\n\n"
                "4. 回到邮件助手，点击“选择 Google 配置”，再点击“连接 Google”。在 Google 官方页面选择账号设置中填写的邮箱，授予邮件、日历与任务权限。\n\n"
                "5. 点击“登录后台 Codex”和“检查连接”。新安装连接通过后即可启用计划；原有定时任务的用户先完成交接。\n\n"
                "Google 如果提示 API 未启用，请检查第一步。测试模式的授权可能需要重新连接；程序会明确提示。")
        ttk.Label(window, text=text, wraplength=680, padding=20).pack(fill="both", expand=True)
        ttk.Button(window, text="打开 Google Cloud", command=lambda: webbrowser.open("https://console.cloud.google.com/apis/dashboard")).pack(pady=8)
        ttk.Button(window, text="打开 OAuth 客户端设置", command=lambda: webbrowser.open("https://console.cloud.google.com/auth/clients")).pack(pady=8)


def enable_schedule():
    value = config()
    if not value.get("handover_completed"):
        raise RuntimeError("请先完成连接测试，并回到 Codex 切换旧定时任务。")
    health_result = health(False)
    if not health_result["ready_for_handover"]:
        raise RuntimeError("Google、Calendar 或后台 Codex 尚未就绪，后台计划未启用。")
    if value.get("installation_kind") == "standalone" and not value.get("has_enabled_schedule"):
        stamp = utc_now().isoformat()
        value["schedule_effective_at"] = stamp
        for item in value.get("preferences", {}).get("schedules", {}).values():
            item["effective_at"] = stamp
    install_personal_schedule(value, value)
    value["scheduler_enabled"] = True
    value["has_enabled_schedule"] = True
    value["schedule_effective_at"] = value.get("schedule_effective_at") or utc_now().isoformat()
    write_json(CONFIG, value)
    return {"notices": ["后台计划已启用，使用设置中的各项执行时间。"]}


def install_personal_schedule(candidate, previous):
    temporary = RUNTIME / ("schedule-config-" + uuid.uuid4().hex + ".json")
    command = ["powershell", "-NoProfile", "-File", str(ROOT / "install-schedule.ps1"),
               "-Pythonw", str(Path(sys.executable).with_name("pythonw.exe")), "-ConfigurationFile", str(temporary)]
    try:
        write_json(temporary, candidate)
        result = subprocess.run(command, capture_output=True, creationflags=0x08000000, timeout=45)
        if result.returncode:
            raise RuntimeError("Windows 计划更新或读回验证失败。")
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        write_json(temporary, previous)
        try:
            rollback = subprocess.run(command, capture_output=True, creationflags=0x08000000, timeout=45)
            restored = not rollback.returncode
        except subprocess.TimeoutExpired:
            restored = False
        if not restored:
            raise RuntimeError("设置未保存，Windows 计划恢复失败，请检查后台计划。") from exc
        raise RuntimeError("Windows 计划未能更新，已恢复原计划；设置未保存。") from exc
    finally:
        temporary.unlink(missing_ok=True)


def save_personal_settings(data):
    return save_preferences(CONFIG, data, install_personal_schedule)


def disable_schedule():
    value = config()
    value["scheduler_enabled"] = False
    write_json(CONFIG, value)
    return {"notices": ["后台计划已暂停。"]}


def choose_desktop_client():
    root = tk.Tk()
    root.withdraw()
    try:
        selected = filedialog.askopenfilename(parent=root, title=interface_text("选择 Google 桌面客户端 JSON", preferences(config())["language"]), filetypes=[(interface_text("JSON 配置", preferences(config())["language"]), "*.json")])
    finally:
        root.destroy()
    if selected:
        client = read_json(selected).get("installed", {})
        if not client.get("client_id"):
            raise RuntimeError("请选择 Google Cloud 下载的桌面应用 OAuth JSON。")
        value = config()
        value["credential_file"] = selected
        write_json(CONFIG, value)
    return {"selected": bool(selected)}


def connect_desktop():
    value = config()
    if not value.get("account_email"):
        raise RuntimeError("请先在账号设置中填写并保存 Google 邮箱。")
    if not value.get("credential_file"):
        raise RuntimeError("请先选择 Google 配置。")
    authorize(value["credential_file"], SecretStore(runtime_for(value, RUNTIME) / "google-token.bin"), value["account_email"], bool(value.get('cloud_sync_enabled')))
    return health(False)


def login_desktop():
    if not config().get("codex_executable"):
        raise RuntimeError("未找到 Codex，请先安装，或在账号设置中选择 codex.exe。")
    args = [config()["codex_executable"], "login"]
    proc = (run_model(args, b"", checkpoint, timeout=300) if current_operation() else
            subprocess.run(args, capture_output=True, timeout=300, creationflags=0x08000000))
    if proc.returncode:
        raise RuntimeError("后台 Codex 登录尚未完成，请重试。")
    return health(True)


def choose_codex():
    root = tk.Tk()
    root.withdraw()
    try:
        selected = filedialog.askopenfilename(parent=root, title=interface_text("选择 Codex 程序 codex.exe", preferences(config())["language"]), filetypes=[("Codex", "codex.exe")])
    finally:
        root.destroy()
    if selected:
        if Path(selected).name.lower() != "codex.exe" or not Path(selected).is_file():
            raise ValueError("请选择已安装的 codex.exe。")
        value = config()
        value["codex_executable"] = selected
        write_json(CONFIG, value)
        cached = runtime_for(value, RUNTIME) / "health.json"
        if cached.exists():
            ready = read_json(cached)
            ready.update(codex=False, model_verified=False, ready_for_handover=False)
            write_json(cached, ready)
    return {"selected": bool(selected)}


def main(argv=None):
    parser = argparse.ArgumentParser()
    for option in ("ui", "tick", "doctor", "test-model", "enable", "smoke-ui", "legacy-ui", "resident", "notify"):
        parser.add_argument("--" + option, action="store_true")
    args = parser.parse_args(argv)
    if args.smoke_ui:
        root = tk.Tk()
        root.withdraw()
        Window(root)
        root.update_idletasks()
        root.destroy()
        print("UI_OK")
    elif args.doctor:
        print(json.dumps(health(args.test_model), ensure_ascii=False))
    elif args.enable:
        print(json.dumps(enable_schedule(), ensure_ascii=False))
    elif args.tick:
        try:
            # Serialize scheduled runs with account/settings changes, before loading identity.
            with run_lock(CONFIG.with_suffix(".settings.lock")):
                value, _, _, engine = components()
                if value.get("scheduler_enabled"):
                    result = engine.run()
                    notify_ui(result)
        except Exception:
            # Duplicate scheduled/logon invocation or unavailable setup: do not disclose private data.
            pass
        value = config()
        if value.get("handover_completed") and value.get("scheduler_enabled"):
            subprocess.Popen([str(Path(sys.executable).with_name("pythonw.exe")), str(ROOT / "main.py"), "--resident"],
                             cwd=ROOT, creationflags=0x08000000)
    elif args.legacy_ui:
        root = tk.Tk()
        Window(root)
        root.mainloop()
    else:
        from desktop import run_desktop
        run_desktop(config, {"health": lambda: health(True), "choose_config": choose_desktop_client,
                            "connect": connect_desktop, "login": login_desktop,
                            "enable": enable_schedule, "pause": disable_schedule, "preferences": save_personal_settings,
                            "account": lambda data: save_account(CONFIG, data.get("email")), "choose_codex": choose_codex},
                    show=not args.resident, notify=args.notify)


if __name__ == "__main__":
    main()
