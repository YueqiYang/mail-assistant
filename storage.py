"""Atomic minimal state, Windows user-bound secret storage, and an exclusive run lock."""
import ctypes
import json
import os
import uuid
import time
from contextlib import contextmanager
from pathlib import Path


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def replace_file(temp, path):
    # Windows readers and virus scanners can briefly deny atomic replacement.
    # Retry only sharing/access conflicts, never replace a failed write in place.
    for delay in (.02, .05, .1, .2, .4, .8, None):
        try:
            os.replace(temp, path)
            return
        except PermissionError as exc:
            if getattr(exc, 'winerror', None) not in (5, 32, 33) or delay is None:
                raise
            time.sleep(delay)


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + "." + uuid.uuid4().hex + ".new")
    with temp.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    replace_file(temp, path)


@contextmanager
def run_lock(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = path.open("a+b")
    # Reading a byte already locked by another run fails before the friendly lock error.
    if not os.fstat(stream.fileno()).st_size:
        stream.write(b"0")
        stream.flush()
    stream.seek(0)
    try:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        stream.close()
        raise RuntimeError("另一轮邮件检查正在运行，请稍后再试。")
    try:
        yield
    finally:
        stream.seek(0)
        if os.name == 'nt':
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        stream.close()


class Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_ulong), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def crypt(data, decrypt=False):
    prefix = b'MACLOUD1'
    portable_key = os.environ.get('MAIL_ASSISTANT_SECRET_KEY')
    if data.startswith(prefix) and decrypt or portable_key and not decrypt:
        if not portable_key:raise RuntimeError('云端加密密钥未配置，无法读取授权或历史。')
        import base64
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        try:
            key=base64.urlsafe_b64decode(portable_key)
            if len(key)!=32:raise ValueError()
            cipher=AESGCM(key)
            if decrypt:return cipher.decrypt(data[8:20],data[20:],prefix)
            nonce=os.urandom(12)
            return prefix+nonce+cipher.encrypt(nonce,data,prefix)
        except Exception:
            raise RuntimeError('云端加密密钥无效或记录无法验证；原文件未修改。') from None
    if os.name != "nt":
        raise RuntimeError("云端需配置 MAIL_ASSISTANT_SECRET_KEY；旧 Windows 授权须先安全迁移。")
    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    target = Blob()
    lib = ctypes.WinDLL("crypt32", use_last_error=True)
    fn = lib.CryptUnprotectData if decrypt else lib.CryptProtectData
    fn.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                   ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(Blob)]
    fn.restype = ctypes.c_int
    if not fn(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree.restype = ctypes.c_void_p
        kernel.LocalFree(target.data)


class SecretStore:
    def __init__(self, path):
        self.path = Path(path)

    def load(self):
        if not self.path.exists():
            raise RuntimeError("Google 尚未授权，请在设置窗口连接 Google。")
        return json.loads(crypt(self.path.read_bytes(), decrypt=True))

    def save(self, value):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(self.path.name + "." + uuid.uuid4().hex + ".new")
        temp.write_bytes(crypt(json.dumps(value).encode("utf-8")))
        replace_file(temp, self.path)
