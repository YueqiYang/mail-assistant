"""Visible Following timeline only, in an isolated Chrome profile. No cookies/private X APIs."""
import json
import re
import subprocess
import time
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import ProxyHandler, build_opener

from schedule import parse, utc_now
from storage import run_lock

HOME = 'https://x.com/home'
SNAPSHOT = (Path(__file__).parent / 'web' / 'x-following.js').read_text(encoding='utf-8')


def profile_path(runtime):
    return Path(runtime) / 'x-browser-profile'


def local_json(port, path):
    if not 1 <= int(port) <= 65535 or path not in ('/json/list', '/json/version'):
        raise RuntimeError('X 浏览器连接无效。')
    with build_opener(ProxyHandler({})).open(f'http://127.0.0.1:{int(port)}{path}', timeout=3) as response:
        return json.loads(response.read(2_000_000))


def port_for(runtime):
    lines = (profile_path(runtime) / 'DevToolsActivePort').read_text(encoding='utf-8').splitlines()
    port = int(lines[0])
    local_json(port, '/json/version')
    return port


def open_login(runtime):
    from browser_links import chrome_executable
    try:
        port_for(runtime)
        return {'status': 'complete', 'notices': ['X 专用窗口已运行，请在该窗口登录并切到“正在关注”。']}
    except (OSError, ValueError, RuntimeError):
        pass
    profile = profile_path(runtime)
    profile.mkdir(parents=True, exist_ok=True)
    subprocess.Popen([str(chrome_executable()), '--user-data-dir=' + str(profile.resolve()),
        '--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0', '--no-first-run',
        '--no-default-browser-check', HOME], creationflags=0x08000000)
    return {'status': 'complete', 'notices': ['已打开 X 专用窗口。请登录你的账号，随后在设置保存 X 来源；窗口须保持运行。']}


class Page:
    def __init__(self, url):
        parts = urlparse(url)
        if parts.scheme != 'ws' or parts.hostname != '127.0.0.1':
            raise RuntimeError('X 浏览器只能通过本机连接读取。')
        try:
            from websocket import create_connection
            self.ws = create_connection(url, timeout=8, suppress_origin=True,
                                        http_no_proxy=['127.0.0.1', 'localhost'])
        except ImportError:
            raise RuntimeError('X 浏览器读取组件未安装，请更新邮件助手。') from None
        self.ident = 0

    def command(self, method, params=None):
        self.ident += 1
        ident = self.ident
        self.ws.send(json.dumps({'id': ident, 'method': method, 'params': params or {}}))
        until = time.monotonic() + 12
        while time.monotonic() < until:
            message = json.loads(self.ws.recv())
            if message.get('id') == ident:
                if message.get('error'):
                    raise RuntimeError('X 页面未能完成读取，请刷新专用窗口后重试。')
                return message.get('result', {})
        raise RuntimeError('X 页面读取超时，请重试。')

    def evaluate(self, expression):
        result = self.command('Runtime.evaluate', {'expression': expression, 'returnByValue': True,
                                                  'awaitPromise': True})
        if result.get('exceptionDetails'):
            raise RuntimeError('X 页面结构暂不兼容，未更新检查进度。')
        return result.get('result', {}).get('value')

    def close(self):
        self.ws.close()


def timeline_page(runtime):
    try:
        pages = local_json(port_for(runtime), '/json/list')
    except (OSError, ValueError, RuntimeError):
        raise RuntimeError('X 专用窗口未运行，请在设置点击“打开 X 登录窗口”。') from None
    page = next((p for p in pages if p.get('type') == 'page' and
                 urlparse(p.get('url', '')).hostname == 'x.com' and
                 urlparse(p['url']).path == '/home'), None)
    if not page:
        raise RuntimeError('请在 X 专用窗口打开 x.com/home，并登录后切到“正在关注”。')
    return Page(page['webSocketDebuggerUrl'])


def collect(page, start, end, check, progress, account=''):
    page.command('Page.reload', {'ignoreCache': False})
    seen, older_rounds, identity, stalled, started = {}, 0, '', 0, False
    time.sleep(1)
    until = time.monotonic() + 150
    for turn in range(90):
        check()
        if time.monotonic() > until:
            break
        snapshot = page.evaluate(SNAPSHOT) or {}
        actual = snapshot.get('account', '')
        if actual:
            if account and actual.casefold() != account.casefold():
                raise RuntimeError('X 登录账号已变化，请在设置确认 X 用户名后再检索。')
            if identity and actual.casefold() != identity.casefold():
                raise RuntimeError('读取期间 X 账号发生变化，本轮未更新检查进度。')
            identity = actual
        if not actual or not snapshot.get('following'):
            if turn >= 12:
                raise RuntimeError('X 尚未登录或未能显示“正在关注”，请查看专用窗口。')
            time.sleep(.6)
            continue
        if not snapshot.get('selected'):
            page.evaluate("(()=>{const t=[...document.querySelectorAll('[role=tab]')].find(t=>/^(Following|正在关注|关注中|正在關注)$/i.test(t.innerText.trim()));if(t)t.click();})()")
            time.sleep(.8)
            continue
        if not started:
            # Chrome may restore the previous scan's old scroll position after reload.
            page.evaluate('window.scrollTo(0,0)')
            time.sleep(1)
            started = True
            continue
        previous = len(seen)
        old = 0
        for post in snapshot.get('posts', []):
            stamp = parse(post.get('created_at'))
            if not stamp or stamp.utcoffset() is None or not re.fullmatch(r'\d+', str(post.get('id', ''))):
                continue
            if post['id'] not in seen and stamp < start:
                old += 1
            seen[post['id']] = post
        older_rounds = older_rounds + 1 if old >= 2 else 0
        progress(f'正在读取 X 正在关注：已看到 {len(seen)} 条动态')
        if older_rounds >= 3:
            return [post for post in seen.values() if start <= parse(post['created_at']) < end
                    and post['author'].casefold() != identity.casefold()], identity
        stalled = stalled + 1 if len(seen) == previous else 0
        if stalled >= 8:
            break
        page.evaluate('window.scrollBy(0,Math.max(600,innerHeight*0.85))')
        time.sleep(.65)
    raise RuntimeError('X 页面未覆盖目标时间范围，可能受加载、历史可见范围或网络限制；本轮未推进 X 游标，请重试或缩小范围。')


def read_debug_following(runtime, start, end, check=lambda: None, progress=lambda _: None, account=''):
    if start >= end:
        return [], account
    with run_lock(Path(runtime) / 'x-browser.lock'):
        page = timeline_page(runtime)
        try:
            return collect(page, start, end, check, progress, account)
        except RuntimeError:
            raise
        except Exception as exc:
            from scan_control import ScanCancelled
            if isinstance(exc, ScanCancelled):
                raise
            raise RuntimeError('X 页面连接中断，未推进检查进度；请检查专用窗口后补查。') from None
        finally:
            page.close()


def read_following(runtime, start, end, check=lambda: None, progress=lambda _: None, account=''):
    # Normal signed-in Chrome session; no debug profile or new X login required.
    from x_extension import request_capture
    return request_capture(runtime, start, end, check, progress, account)


def as_subscription(post):
    from literature import public_https
    text = post.get('text', '')
    links, seen = [], set()
    sources = list(post.get('links', []))
    sources += [{'url': 'https://doi.org/' + doi.rstrip('.,;)'), 'anchor': text}
                for doi in re.findall(r'10\.\d{4,9}/[^\s<>"\]]+', text, re.I)]
    for item in sources:
        url = item.get('url', '')
        host = urlparse(url).hostname or ''
        if not public_https(url) or host in ('t.co', 'x.com', 'twitter.com', 'pic.x.com') or url in seen:
            continue
        seen.add(url)
        links.append({'id': str(len(links)), 'url': url, 'anchor': item.get('anchor', ''), 'context': text})
    if not links:
        # X often exposes only t.co in the rendered page. Keep explicit paper
        # titles eligible, but never invent a destination URL from that short link.
        short_links = any((urlparse(item.get('url', '')).hostname or '') == 't.co' for item in sources)
        if not text.strip() or not short_links:
            return None
        links = [{'id': 'mail_only', 'url': '', 'anchor': '', 'context': text}]
    ident = 'x:' + post['id']
    return ({'id': ident, 'threadId': ident, 'source_type': 'x'},
            {'family': 'X 正在关注', 'subject': text.splitlines()[0][:400], 'from': '@' + post['author'],
             'received_at': post['created_at'], 'body': text, 'links': links,
             'x_post_url': post['url'], 'x_author': post['author']})
