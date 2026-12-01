"""Allowlisted source distribution: never copy user configuration or runtime data."""
import argparse
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

SCRIPTS = {"install-schedule.ps1", "create-shortcut.ps1", "启动邮件助手.cmd", "requirements.txt",
           "账户登录与接入教程.md", "使用教程.md"}
ASSETS = {"mail-assistant-transparent.png", "mail-assistant-transparent.ico", "mail-assistant-296.ico", "window-title-empty.ico"}


def files(root):
    root = Path(root)
    for path in sorted(root.iterdir()):
        if path.is_file() and (path.suffix in (".py", ".pyw") or path.name in SCRIPTS):
            yield path
    for folder in ("web", "rules", "vendor"):
        for path in sorted((root / folder).rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts and path.suffix not in (".pyc", ".pyo"):
                yield path
    for name in sorted(ASSETS):
        yield root / "assets" / name


def build(root, destination):
    root, destination = Path(root), Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(destination, "w", ZIP_DEFLATED) as package:
        for path in files(root):
            package.write(path, Path("邮件助手") / path.relative_to(root))
    return destination


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("destination")
    args = parser.parse_args()
    print(build(Path(__file__).resolve().parent, args.destination))
