"""Windows tray, with callbacks routed back to the application's operation queue."""
import threading
from pathlib import Path
from interface_language import text as interface_text


def notification_page(messages):
    """Use the matching workspace section; mixed updates belong in the overview."""
    pages = set()
    for text in messages:
        if text.startswith("文献推送："):
            pages.add("literature")
        elif "已过期事项" in text:
            pages.add("overdue")
        elif text.startswith(("已同步：", "已添加无日期待办：", "已取消日历提醒：")):
            pages.add("today")
        elif "跨设备同步" in text or "连接失败" in text:
            pages.add("settings")
        elif "星标" in text and "未能验证" not in text:
            pages.add("starred")
        elif text == "有需要处理的更新。":
            pages.add("home")
        else:
            pages.add("confirm")
    return next(iter(pages)) if len(pages) == 1 else "home"


def clickable_icon(base, callback):
    class ClickableIcon(base):
        def _on_notify(self, wparam, lparam):
            # NIN_BALLOONUSERCLICK: Windows forwards notification clicks here.
            if lparam & 0xffff == 0x0405:
                callback()
            else:
                super()._on_notify(wparam, lparam)
    return ClickableIcon


class Tray:
    def __init__(self, callback, language=lambda: 'zh'):
        self.language = language
        self.current_language = language()
        import pystray
        from PIL import Image
        def label(value):
            return lambda item: interface_text(value, self.language())
        with Image.open(Path(__file__).resolve().parent / "assets" / "mail-assistant-transparent.png") as source:
            image = source.convert("RGBA").resize((64, 64), Image.Resampling.LANCZOS)
        menu = pystray.Menu(
            pystray.MenuItem(label("打开邮件助手"), lambda icon, item: callback("show"), default=True),
            pystray.MenuItem(label("今日待办"), lambda icon, item: callback("today")),
            pystray.MenuItem(label("工作聊天"), lambda icon, item: callback("chat")),
            pystray.MenuItem(label("文献推送"), lambda icon, item: callback("literature")),
            pystray.MenuItem(label("星标邮件"), lambda icon, item: callback("starred")),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(label("暂停后台计划"), lambda icon, item: callback("pause")),
            pystray.MenuItem(label("恢复后台计划"), lambda icon, item: callback("resume")),
            pystray.MenuItem(label("重启邮件助手"), lambda icon, item: callback("restart")),
            pystray.MenuItem(label("退出助手（保留计划）"), lambda icon, item: callback("quit")),
        )
        self.notification_page = "home"
        icon_type = clickable_icon(pystray.Icon, lambda: callback(self.notification_page))
        self.icon = icon_type("GmailActionAssistant", image, interface_text("邮件助手 · 后台计划独立运行", self.language()), menu)
        self.ready = threading.Event()
        def setup(icon):
            icon.visible = True
            self.ready.set()
        self.thread = threading.Thread(target=lambda: self.icon.run(setup), daemon=True)
        self.thread.start()

    def notify(self, messages):
        if self.ready.wait(2) and self.icon.HAS_NOTIFICATION:
            count = len(messages)
            self.notification_page = notification_page(messages)
            research = next((message.splitlines()[0] for message in messages if message.startswith("文献推送：")), None)
            stars = sum(message.startswith('已加星标，待回复：') for message in messages)
            body = research + " 点击查看文献推送。" if research and self.notification_page == "literature" else f"有 {count} 条需要处理的更新。点击查看。"
            if stars and self.notification_page == 'starred':
                body = f'已为 {stars} 封待回复邮件添加星标。点击查看。'
            if self.language() == 'en':
                body = interface_text(research, 'en') + " Click to view literature." if research and self.notification_page == 'literature' else f"{count} updates need attention. Click to view."
                if stars and self.notification_page == 'starred':
                    body = f'{stars} emails needing a reply were starred. Click to view.'
            self.icon.notify(body, interface_text("邮件助手 · 文献推送" if research else "邮件助手", self.language()))

    def notify_status(self, text):
        if self.ready.wait(2) and self.icon.HAS_NOTIFICATION:
            self.notification_page = "home"
            self.icon.notify(interface_text(text, self.language()), interface_text("邮件助手", self.language()))

    def refresh_language(self):
        choice = self.language()
        if choice != self.current_language:
            self.current_language = choice
            self.icon.title = interface_text("邮件助手 · 后台计划独立运行", choice)
            self.icon.update_menu()

    def stop(self):
        self.icon.stop()
