"""Per-operation cancellation and thread-local checkpoints, independent of other jobs."""
import threading
from contextlib import contextmanager
from scan_control import ScanCancelled

_local = threading.local()


class OperationCancelled(ScanCancelled):
    def __init__(self):
        RuntimeError.__init__(self, "当前操作已取消；已完成的结果会保留。")


class OperationControl:
    def __init__(self, is_scan=False, cancellable=True):
        self.event = threading.Event()
        self.is_scan = is_scan
        self.cancellable = cancellable
        self.writing = False

    def check(self):
        if self.event.is_set() and not self.writing:
            raise OperationCancelled()


def current():
    return getattr(_local, "control", None)


def checkpoint():
    control = current()
    # Engine owns scan checkpoints and completes write readback before stopping.
    if control and not control.is_scan:
        control.check()


def protect_write():
    control = current()
    if control and not control.is_scan:
        control.check()
        # Once a mutation has begun, finish verification and state persistence.
        control.writing = True


@contextmanager
def operation_scope(control):
    previous = current()
    _local.control = control
    try:
        yield
    finally:
        _local.control = previous


def lane(action):
    if action in ("agenda_save", "chat_execute"):
        return "agenda_write"
    if action in ("scan", "literature_scan"):
        return "scan"
    if action in ("chat", "chat_clear", "chat_select", "mail_context", "agenda_context", "hint_context", "context_clear"):
        return "chat"
    if action in ("agenda", "agenda_item", "starred", "mails", "chat_models", "calendar_colors", "storage_report"):
        return "read"
    return "exclusive"


def compatible(action, running):
    kind = lane(action)
    for other in running:
        other_kind = lane(other)
        if "exclusive" in (kind, other_kind):
            return False
        if kind == other_kind and (kind != "read" or action == other):
            return False
    return True


def cancellable(action):
    if action in ('storage_cleanup', 'storage_settings'): return False
    return action not in ("account", "preferences", "cloud_sync_settings", "chat_settings", "enable", "pause", "choose_config", "choose_codex", "resolve_stars", "chat_clear", "chat_select", "context_clear", "hint_context")
