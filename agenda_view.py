"""Load an agenda without blocking Tk or changing any synced items."""
import queue
import threading
import tkinter as tk
from tkinter import ttk

from agenda import read_agenda


class AgendaWindow:
    def __init__(self, parent, period, value, api_factory):
        self.period, self.value, self.api_factory = period, value, api_factory
        self.closed = False
        self.busy = False
        self.events = queue.Queue()
        self.root = tk.Toplevel(parent)
        self.root.title("本周待办" if period == "week" else "本月待办")
        self.root.geometry("800x620")
        self.root.minsize(600, 420)
        frame = ttk.Frame(self.root, padding=20)
        frame.pack(fill="both", expand=True)
        self.heading = tk.StringVar(value="正在读取事项……")
        ttk.Label(frame, textvariable=self.heading, font=("Microsoft YaHei UI", 14, "bold")).pack(anchor="w")
        ttk.Label(frame, text="北京时间 · 主日历事项 + 各 Tasks 列表的未完成任务\n未定日期的任务在两个视图中均显示。", wraplength=740).pack(anchor="w", pady=(8, 12))
        self.status = tk.StringVar(value="正在连接 Google……")
        ttk.Label(frame, textvariable=self.status, wraplength=740).pack(anchor="w", pady=(0, 8))
        content = ttk.Frame(frame)
        content.pack(fill="both", expand=True)
        self.text = tk.Text(content, wrap="word", font=("Microsoft YaHei UI", 11), relief="flat", padx=12, pady=12)
        scrollbar = ttk.Scrollbar(content, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=scrollbar.set, state="disabled")
        scrollbar.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        self.text.tag_configure("section", font=("Microsoft YaHei UI", 12, "bold"))
        self.text.tag_configure("error", foreground="#8a3705")
        row = ttk.Frame(frame)
        row.pack(fill="x", pady=(12, 0))
        self.refresh_button = ttk.Button(row, text="刷新事项", command=self.load)
        self.refresh_button.pack(side="left")
        ttk.Button(row, text="关闭", command=self.close).pack(side="right")
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.poll_id = self.root.after(100, self.poll)
        self.load()

    def load(self):
        if self.busy or self.closed:
            return
        self.busy = True
        self.refresh_button.configure(state="disabled")
        self.status.set("正在读取 Google 最新事项，请稍候……")

        def job():
            try:
                self.events.put((read_agenda(self.value, self.period, self.api_factory()), None))
            except Exception as exc:
                self.events.put((None, str(exc) if isinstance(exc, RuntimeError) else "读取未完成，请检查连接后重试。"))
        threading.Thread(target=job, daemon=True).start()

    def poll(self):
        if self.closed:
            return
        try:
            result, error = self.events.get_nowait()
            self.busy = False
            self.refresh_button.configure(state="normal")
            self.text.configure(state="normal")
            self.text.delete("1.0", "end")
            if error:
                self.status.set("事项未能读取；请展开主窗口的账号连接菜单检查设置。")
                self.text.insert("end", error, "error")
            else:
                self.render(result)
            self.text.configure(state="disabled")
        except queue.Empty:
            pass
        self.poll_id = self.root.after(100, self.poll)

    def render(self, result):
        name = "本周待办" if self.period == "week" else "本月待办"
        self.heading.set(f"{name}  {result['start']} 至 {result['end']}")
        self.status.set("部分内容未能读取，下面保留已读到的事项和失败原因。" if result["errors"] else
                        f"已读取最新事项：有日期 {len(result['dated'])} 项，未定日期 {len(result['undated'])} 项。")
        for label, key in (("本周有日期的事项" if self.period == "week" else "本月有日期的事项", "dated"),
                           ("未定日期的未完成任务", "undated")):
            self.text.insert("end", label + "\n\n", "section")
            for item in result[key]:
                self.text.insert("end", f"{item['when']}  {item['title']}\n{item['source']}\n\n")
            if not result[key]:
                self.text.insert("end", "暂时没有读到事项。\n\n" if result["errors"] else "暂无事项。\n\n")
        if result["errors"]:
            self.text.insert("end", "\n".join(result["errors"]), "error")

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.root.after_cancel(self.poll_id)
        self.root.destroy()
