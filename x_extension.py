"""Account-local, token-paired bridge for the read-only X Chrome extension."""
import json
import re
import secrets
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, ProxyHandler, build_opener

from schedule import parse
from storage import SecretStore

_bridges = {}
_lock = threading.Lock()
TOKEN_FILE = 'x-extension-pair.bin'
MAX_BODY = 6 * 1024 * 1024


def validate_capture(data, job):
    account = data.get('account', '')
    if not isinstance(account, str) or account.casefold() != job['account'].casefold():
        raise ValueError('扩展读取的 X 账号与设置不一致。')
    coverage = data.get('coverage', {})
    if not isinstance(coverage, dict) or type(coverage.get('older_batches')) is not int:
        raise ValueError('X 时间范围验证信息无效。')
    oldest = parse(coverage.get('oldest'))
    if not oldest or oldest.utcoffset() is None or oldest > parse(job['from']) or coverage.get('older_batches', 0) < 3:
        raise ValueError('扩展未覆盖目标时间范围，未推进 X 检查进度。')
    posts = data.get('posts')
    if not isinstance(posts, list) or len(posts) > 3000:
        raise ValueError('X 动态数量无效或过多，请缩小范围。')
    selected, seen = [], set()
    for post in posts:
        if not isinstance(post, dict):
            raise ValueError('X 动态格式无效。')
        ident, author = post.get('id'), post.get('author')
        if (not isinstance(ident, str) or not re.fullmatch(r'\d{1,30}', ident)
                or not isinstance(author, str) or not re.fullmatch(r'\w{1,15}', author, re.ASCII)
                or post.get('url') != f'https://x.com/{author}/status/{ident}'):
            raise ValueError('X 动态来源链接无法核实。')
        text, links = post.get('text'), post.get('links')
        stamp = parse(post.get('created_at'))
        if (not isinstance(text, str) or len(text) > 30000 or not isinstance(links, list) or len(links) > 100
                or not stamp or stamp.utcoffset() is None):
            raise ValueError('X 动态内容格式无效。')
        safe_links = []
        from literature import public_https
        for link in links:
            if not isinstance(link, dict) or not isinstance(link.get('url'), str) or len(link['url']) > 4096:
                raise ValueError('X 动态链接格式无效。')
            if public_https(link['url']):
                anchor = link.get('anchor', '')
                if not isinstance(anchor, str) or len(anchor) > 30000:
                    raise ValueError('X 动态链接文本无效。')
                safe_links.append({'url': link['url'], 'anchor': anchor})
        if ident not in seen and author.casefold() != account.casefold() and parse(job['from']) <= stamp < parse(job['to']):
            seen.add(ident)
            selected.append({k: post[k] for k in ('id', 'author', 'url', 'created_at', 'text')} | {'links': safe_links})
    return selected, account


class Bridge:
    def __init__(self, runtime):
        self.store = SecretStore(Path(runtime) / TOKEN_FILE)
        self.secret = self.store.load() if self.store.path.exists() else {'token': secrets.token_urlsafe(32), 'port': 0}
        self.lock = threading.Lock()
        self.jobs = {}
        self.last_seen = 0
        self.server = ThreadingHTTPServer(('127.0.0.1', self.secret['port']), make_handler(self))
        self.secret['port'] = self.server.server_port
        self.store.save(self.secret)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def pairing_code(self):
        return f"MAX1|{self.secret['port']}|{self.secret['token']}"

    def create(self, value):
        start, end = parse(value.get('from')), parse(value.get('to'))
        account = value.get('account', '')
        if (not start or not end or start.utcoffset() is None or end.utcoffset() is None or end <= start
                or not isinstance(account, str) or not re.fullmatch(r'[A-Za-z0-9_]{1,15}', account)):
            raise ValueError('X 检索范围或用户名无效。')
        with self.lock:
            now = time.monotonic()
            if any(j['status'] in ('pending', 'running') and now-j['started'] < 220 for j in self.jobs.values()):
                raise ValueError('已有 X 页面读取正在进行。')
            self.jobs.clear()
            ident = uuid.uuid4().hex
            self.jobs[ident] = {'id': ident, 'from': start.isoformat(), 'to': end.isoformat(), 'account': account,
                                'status': 'pending', 'started': now, 'progress': '等待 Chrome 扩展接收读取任务'}
            return {'id': ident}

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def make_handler(bridge):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, status, value):
            body = json.dumps(value, ensure_ascii=False).encode()
            self.send_response(status)
            origin = self.headers.get('Origin', '')
            if re.fullmatch(r'chrome-extension://[a-p]{32}', origin):
                self.send_header('Access-Control-Allow-Origin', origin)
                self.send_header('Vary', 'Origin')
            self.send_header('Access-Control-Allow-Headers', 'Authorization, Content-Type, X-Mail-Extension')
            self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
            self.send_header('Access-Control-Allow-Private-Network', 'true')
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def authorized(self):
            if self.headers.get('Host') != f'127.0.0.1:{bridge.server.server_port}':
                return False
            if not secrets.compare_digest(self.headers.get('Authorization', ''), 'Bearer ' + bridge.secret['token']):
                return False
            origin = self.headers.get('Origin')
            extension = self.headers.get('X-Mail-Extension', '')
            internal = self.path == '/capture' or self.path == '/cancel' or self.path.startswith('/result/')
            if internal:
                return origin is None and not extension
            if not re.fullmatch(r'[a-p]{32}', extension):
                return False
            expected_origin = 'chrome-extension://' + extension
            if origin is not None and origin != expected_origin:
                return False
            with bridge.lock:
                bound = bridge.secret.get('origin')
                if bound and bound != expected_origin:
                    return False
                if not bound:
                    if self.path != '/hello':
                        return False
                    bridge.secret['origin'] = expected_origin
                    bridge.store.save(bridge.secret)
            bridge.last_seen = time.monotonic()
            return True

        def do_OPTIONS(self):
            origin = self.headers.get('Origin', '')
            self.send(200 if re.fullmatch(r'chrome-extension://[a-p]{32}', origin) else 403, {})

        def do_GET(self):
            if not self.authorized():
                self.send(403, {'error': '扩展未配对或请求来源不匹配。'})
                return
            with bridge.lock:
                if self.path == '/poll':
                    job = next((j for j in bridge.jobs.values() if j['status'] == 'pending'), None)
                    if job:
                        job['status'] = 'running'
                    self.send(200, {'job': {k: job[k] for k in ('id', 'from', 'to', 'account')} if job else None})
                elif self.path.startswith('/result/'):
                    job = bridge.jobs.get(self.path.rsplit('/', 1)[-1])
                    self.send(200 if job else 404, {k: v for k, v in (job or {}).items() if k != 'started'})
                else:
                    self.send(404, {'error': '接口不存在。'})

        def do_POST(self):
            if not self.authorized():
                self.send(403, {'error': '扩展未配对或请求来源不匹配。'})
                return
            try:
                size = int(self.headers.get('Content-Length', 0))
                if not 0 < size <= MAX_BODY or not self.headers.get('Content-Type', '').startswith('application/json'):
                    raise ValueError('扩展请求内容无效或过大。')
                data = json.loads(self.rfile.read(size))
                if not isinstance(data, dict):
                    raise ValueError('扩展请求格式无效。')
                if self.path == '/hello':
                    self.send(200, {'paired': True, 'version': 1})
                elif self.path == '/capture':
                    self.send(200, bridge.create(data))
                elif self.path in ('/complete', '/progress', '/cancel'):
                    with bridge.lock:
                        job = bridge.jobs.get(data.get('id'))
                        if not job or job['status'] not in ('pending', 'running') or time.monotonic()-job['started'] > 220:
                            self.send(200, {'cancelled': True})
                            return
                        if self.path == '/cancel':
                            job['status'] = 'cancelled'
                        elif self.path == '/progress':
                            count = data.get('count', 0)
                            if type(count) is not int or not 0 <= count <= 20000:
                                raise ValueError('扩展进度无效。')
                            job['progress'] = f'X 扩展已看到 {count} 条动态'
                        elif data.get('error'):
                            job.update(status='failed', error='X 页面读取未完成，请在扩展中查看原因；未推进 X 游标。')
                        else:
                            posts, account = validate_capture(data, job)
                            job.update(status='complete', posts=posts, account=account)
                    self.send(200, {'ok': True})
                else:
                    self.send(404, {'error': '接口不存在。'})
            except (ValueError, TypeError, KeyError):
                self.send(400, {'error': '扩展结果格式、账号或时间范围未通过验证，未推进 X 游标。'})
    return Handler


def ensure_bridge(runtime):
    key = str(Path(runtime).resolve())
    with _lock:
        if key not in _bridges:
            try:
                _bridges[key] = Bridge(runtime)
            except OSError:
                raise RuntimeError('扩展本机连接端口被占用，请关闭另一份邮件助手后重试。') from None
        return _bridges[key]


def pairing(runtime):
    bridge = ensure_bridge(runtime)
    with bridge.lock:
        bridge.secret['token'] = secrets.token_urlsafe(32)
        bridge.secret.pop('origin', None)
        bridge.store.save(bridge.secret)
    return {'pairing_code': bridge.pairing_code(), 'notices': ['本机配对码已生成；只粘贴到邮件助手 X 扩展中。']}


def stop_bridge(runtime):
    with _lock:
        bridge = _bridges.pop(str(Path(runtime).resolve()), None)
    if bridge:
        bridge.close()


def client(runtime, path, data=None):
    store = SecretStore(Path(runtime) / TOKEN_FILE)
    if not store.path.exists():
        raise RuntimeError('请先在设置中生成扩展配对码，并在 Chrome 扩展中连接。')
    value = store.load()
    request = Request(f"http://127.0.0.1:{int(value['port'])}{path}",
        data=json.dumps(data).encode() if data is not None else None,
        headers={'Authorization': 'Bearer ' + value['token'], 'Content-Type': 'application/json'})
    try:
        with build_opener(ProxyHandler({})).open(request, timeout=8) as response:
            return json.loads(response.read(MAX_BODY))
    except OSError:
        raise RuntimeError('邮件助手的扩展连接未启动，请重启后台并检查 Chrome 扩展。') from None


def request_capture(runtime, start, end, check=lambda: None, progress=lambda _: None, account=''):
    if start >= end:
        return [], account
    ident = client(runtime, '/capture', {'from': start.isoformat(), 'to': end.isoformat(), 'account': account})['id']
    finished = False
    try:
        until = time.monotonic() + 215
        while time.monotonic() < until:
            check()
            result = client(runtime, '/result/' + ident)
            progress(result.get('progress', '等待 Chrome 扩展'))
            if result.get('status') == 'complete':
                finished = True
                return result['posts'], result['account']
            if result.get('status') in ('failed', 'cancelled'):
                raise RuntimeError(result.get('error') or 'X 扩展读取已取消，未推进检查进度。')
            time.sleep(.4)
        raise RuntimeError('X 扩展未及时返回完整范围，请保持普通 Chrome 运行并检查扩展状态。')
    finally:
        if not finished:
            try:
                client(runtime, '/cancel', {'id': ident})
            except RuntimeError:
                pass
