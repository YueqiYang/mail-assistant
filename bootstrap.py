"""First-run dependencies and a shortcut using this computer's Python installation."""
import ctypes
import importlib.util
import os
import subprocess
import sys
from pathlib import Path


def main():
    root = Path(__file__).resolve().parent
    if os.name != "nt" or sys.version_info < (3, 11):
        raise RuntimeError("请在 Windows 上使用 Python 3.11 或更高版本打开。")
    if any(importlib.util.find_spec(name) is None for name in ("PIL", "six", "tzdata")):
        print("首次启动正在安装界面和时区依赖，请保持联网。")
        subprocess.run([sys.executable, "-m", "pip", "install", "-r", str(root / "requirements.txt")], check=True)
    from accounts import load_config
    load_config(root / "config.json")
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.is_file():
        raise RuntimeError("当前 Python 缺少 pythonw.exe，请使用 Python 官方 Windows 安装包。")
    subprocess.run(["powershell", "-NoProfile", "-File", str(root / "create-shortcut.ps1"),
                    "-Pythonw", str(pythonw)], check=True, creationflags=0x08000000)
    subprocess.Popen([str(pythonw), str(root / "main.py"), "--ui"], cwd=root, creationflags=0x08000000)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        ctypes.windll.user32.MessageBoxW(0, "启动未完成：" + str(exc), "邮件助手", 0x10)
        raise SystemExit(1)
