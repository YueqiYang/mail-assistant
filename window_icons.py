"""Separate the assistant Chrome window's taskbar icon from its title icon."""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path


class WindowIcons:
    TITLE = "邮件助手 · 工作空间"

    def __init__(self, chrome, assets):
        self.chrome = os.path.normcase(os.path.abspath(chrome))
        self.assets = Path(assets)
        self.handles, self.windows = {}, {}
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        self.user.EnumWindows.argtypes = [self.callback_type, wintypes.LPARAM]
        self.user.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self.user.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self.user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self.user.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
        self.user.LoadImageW.restype = wintypes.HANDLE
        self.user.DestroyIcon.argtypes = [wintypes.HANDLE]
        self.user.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM, wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
        self.user.SendMessageTimeoutW.restype = ctypes.c_size_t
        self.user.IsWindow.argtypes = [wintypes.HWND]
        self.user.IsIconic.argtypes = [wintypes.HWND]
        self.user.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
        self.user.BringWindowToTop.argtypes = [wintypes.HWND]
        self.user.SetForegroundWindow.argtypes = [wintypes.HWND]
        self.user.GetDpiForWindow.argtypes = [wintypes.HWND]
        self.user.GetDpiForWindow.restype = wintypes.UINT
        self.kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel.OpenProcess.restype = wintypes.HANDLE
        self.kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        # An old window can survive a previous backend exit. Its URL/session
        # belongs to that old backend, so never reuse it for the new session.
        self.preexisting = set()
        def remember(hwnd, unused):
            if self.owns_window(hwnd):
                self.preexisting.add(hwnd)
            return True
        self.user.EnumWindows(self.callback_type(remember), 0)

    def owns_window(self, hwnd):
        title, window_class = ctypes.create_unicode_buffer(256), ctypes.create_unicode_buffer(128)
        self.user.GetWindowTextW(hwnd, title, len(title))
        self.user.GetClassNameW(hwnd, window_class, len(window_class))
        if title.value not in (self.TITLE, "Mail Assistant · Workspace") or window_class.value != "Chrome_WidgetWin_1":
            return False
        pid = wintypes.DWORD()
        self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        process = self.kernel.OpenProcess(0x1000, False, pid.value)
        if not process:
            return False
        try:
            path, size = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
            return bool(self.kernel.QueryFullProcessImageNameW(process, 0, path, ctypes.byref(size))) and os.path.normcase(os.path.abspath(path.value)) == self.chrome
        finally:
            self.kernel.CloseHandle(process)

    def message(self, hwnd, code, kind, value=0):
        result = ctypes.c_size_t()
        if not self.user.SendMessageTimeoutW(hwnd, code, kind, value, 0x0002, 100, ctypes.byref(result)):
            return None
        return result.value

    def icon(self, name, size):
        key = (name, size)
        if key not in self.handles:
            handle = self.user.LoadImageW(None, str(self.assets / name), 1, size, size, 0x0010)
            if not handle:
                raise ctypes.WinError(ctypes.get_last_error())
            self.handles[key] = handle
        return self.handles[key]

    def refresh(self):
        def visit(hwnd, unused):
            # Leave all ordinary Chrome windows and every other application alone.
            if not self.owns_window(hwnd):
                return True
            dpi = self.user.GetDpiForWindow(hwnd) or 96
            sizes = {1: max(32, round(32 * dpi / 96)), 0: max(16, round(16 * dpi / 96))}
            saved = self.windows.setdefault(hwnd, {})
            for kind, size in sizes.items():
                current = self.message(hwnd, 0x007F, kind)  # WM_GETICON
                if current is None:
                    continue
                # Windows may use either size for taskbar fallback. Keep both
                # native icons colored; the separate page favicon hides the caption icon.
                handle = self.icon("mail-assistant-296.ico", size)
                if current != handle:
                    previous = self.message(hwnd, 0x0080, kind, handle)  # WM_SETICON
                    if previous is not None:
                        saved.setdefault(kind, previous)
            return True
        self.user.EnumWindows(self.callback_type(visit), 0)
        self.windows = {hwnd: old for hwnd, old in self.windows.items() if self.user.IsWindow(hwnd)}

    def close_windows(self):
        # Close only this assistant's Chrome app windows, never ordinary browser tabs.
        callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def visit(hwnd, unused):
            if self.owns_window(hwnd):
                self.user.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
            return True
        self.user.EnumWindows(callback(visit), 0)

    def focus_window(self):
        """Restore and raise an existing assistant window without opening Chrome."""
        found = []
        def visit(hwnd, unused):
            if hwnd not in getattr(self, "preexisting", set()) and self.owns_window(hwnd):
                found.append(hwnd)
                return False
            return True
        self.user.EnumWindows(self.callback_type(visit), 0)
        if not found:
            return False
        hwnd = found[0]
        self.user.ShowWindowAsync(hwnd, 9 if self.user.IsIconic(hwnd) else 5)
        self.user.BringWindowToTop(hwnd)
        self.user.SetForegroundWindow(hwnd)
        return True

    def close(self):
        owned = set(self.handles.values())
        for hwnd, old in self.windows.items():
            if not self.owns_window(hwnd):
                continue
            for kind, handle in old.items():
                if self.message(hwnd, 0x007F, kind) in owned:
                    self.message(hwnd, 0x0080, kind, handle)
        # A surviving browser window may retain a handle after a timeout; keep
        # handles valid until process exit rather than destroying one in use.

