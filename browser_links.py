"""Open the assistant's service shortcuts explicitly in Google Chrome."""
import os
import subprocess
import winreg
from pathlib import Path
import re
from storage import read_json, write_json
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit


def account_gmail_url(url, account):
    """Bind Gmail shortcuts and saved message links to the active assistant account."""
    parts = urlsplit(url)
    if parts.scheme != 'https' or parts.hostname != 'mail.google.com':
        return url
    account = str(account or '').strip()
    if not account:
        raise RuntimeError('请先连接 Google 账号，再打开 Gmail。')
    # Remove browser-session account selectors, whose index changes between profiles.
    path = re.sub(r'^/mail/(?:u|b)/[^/]*(?:/|$)', '/mail/', parts.path)
    if path in ('', '/', '/mail', '/mail/u'):
        path = '/mail/'
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
             if key.lower() not in ('authuser', 'account_id')]
    query.append(('authuser', account))
    return urlunsplit((parts.scheme, parts.netloc, path, urlencode(query), parts.fragment))


def gmail_launch_url(url, account):
    """Open the bound mailbox directly without an extra AccountChooser round trip."""
    parts = urlsplit(url)
    if parts.scheme != 'https' or parts.hostname != 'mail.google.com':
        return url
    canonical = urlsplit(account_gmail_url(url, account))
    account = str(account).strip()
    # /b/<email>/ selects the mailbox independently of Chrome's changing /u/N index.
    path = canonical.path
    if path.startswith('/mail/'):
        path = '/mail/b/' + quote(account, safe='@') + '/' + path[len('/mail/'):]
    return urlunsplit(('https', 'mail.google.com', path, canonical.query, canonical.fragment))


def google_launch_url(url, account):
    """Select the assistant account before entering a multi-login Google service.

    Browser profiles and API authorization are independent. A service's authuser
    hint alone can silently fall back to the browser's default signed-in account.
    Do not cache numeric session indexes across browser restarts.
    """
    parts = urlsplit(url)
    hosts = {'mail.google.com': 'mail', 'calendar.google.com': 'cl',
             'tasks.google.com': 'cl'}
    if parts.scheme != 'https' or parts.hostname not in hosts:
        return url
    account = str(account or '').strip()
    if not account:
        raise RuntimeError('请先连接 Google 账号，再打开 Google 页面。')
    if parts.hostname == 'mail.google.com':
        target = gmail_launch_url(url, account)
    else:
        path = re.sub(r'^/calendar/u/[^/]+(?=/|$)', '/calendar', parts.path)
        query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
                 if key.lower() not in ('authuser', 'account_id')]
        query.append(('authuser', account))
        target = urlunsplit(('https', parts.netloc, path, urlencode(query), parts.fragment))
    return 'https://accounts.google.com/AccountChooser?' + urlencode({
        'Email': account, 'continue': target, 'service': hosts[parts.hostname]})


def chrome_executable():
    candidates = []
    key_name = r"Software\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, key_name, 0, winreg.KEY_READ | view) as key:
                    registered, _ = winreg.QueryValueEx(key, "")
                    candidates.append(Path(os.path.expandvars(registered.strip('"'))))
            except OSError:
                pass
    for variable in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        if os.environ.get(variable):
            candidates.append(Path(os.environ[variable]) / "Google" / "Chrome" / "Application" / "chrome.exe")
    for candidate in candidates:
        if candidate.name.lower() == "chrome.exe" and candidate.is_file():
            return candidate
    raise RuntimeError("未找到 Google Chrome，请先安装 Chrome 后再使用快捷入口。")


BROWSER_PROFILES = Path(__file__).resolve().parent / 'runtime' / 'browser-profiles.json'


def chrome_user_data():
    # Packaged launchers may virtualize LOCALAPPDATA; use Windows' actual folder.
    import ctypes
    standard = Path.home() / 'AppData/Local/Google/Chrome/User Data'
    if standard.is_dir():
        return standard
    folder = ctypes.create_unicode_buffer(32768)
    if ctypes.windll.shell32.SHGetFolderPathW(None, 0x1c, None, 0, folder) != 0:
        raise RuntimeError('无法定位 Chrome 用户资料目录。')
    return Path(folder.value) / 'Google/Chrome/User Data'


def browser_profile(account):
    if not BROWSER_PROFILES.exists():
        return ''
    profile = read_json(BROWSER_PROFILES).get(str(account).strip().lower(), '')
    if profile and not re.fullmatch(r'Default|Profile [0-9]+', profile):
        raise RuntimeError('保存的 Chrome 个人资料目录无效，请在设置中重新指定。')
    return profile


def save_browser_profile(account, profile):
    account, profile = str(account or '').strip().lower(), str(profile or '').strip()
    if not account or profile and not re.fullmatch(r'Default|Profile [0-9]+', profile):
        raise RuntimeError('请输入 Chrome 个人资料目录名，例如 Default 或 Profile 1。')
    if profile:
        folder = chrome_user_data() / profile
        if not folder.is_dir():
            raise RuntimeError('这个 Chrome 个人资料目录不存在，请查看 chrome://version 中的个人资料路径。')
    records = read_json(BROWSER_PROFILES) if BROWSER_PROFILES.exists() else {}
    records[account] = profile
    write_json(BROWSER_PROFILES, records)
    return {'status': 'complete'}


def chrome_profile_arguments(account):
    profile = browser_profile(account)
    return ['--user-data-dir=' + str(chrome_user_data()), '--profile-directory=' + profile] if profile else []


def open_in_chrome(url):
    executable = chrome_executable()
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query))
    account = (query.get('Email', '') if parts.hostname == 'accounts.google.com'
               else query.get('authuser', '') if parts.hostname in ('mail.google.com', 'calendar.google.com', 'tasks.google.com') else '')
    subprocess.Popen([str(executable), *chrome_profile_arguments(account), "--new-tab", url], creationflags=0x08000000)
