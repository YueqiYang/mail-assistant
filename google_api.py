"""Public Google REST APIs only; OAuth code flow with PKCE and loopback callback."""
import base64
import hashlib
import json
import secrets
import time
import threading
from copy import deepcopy, copy
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from storage import read_json
from operation_control import checkpoint, protect_write, current as current_operation
from fast_reads import parallel_map
from calendar_colors import METADATA_SCOPES
try:
    import urllib3
except ImportError:
    urllib3 = None

_transport_lock = threading.Lock()
_transports = {}


def network_remaining():
    """Bound a manual save's whole network phase, including retries and lock waits."""
    control = current_operation()
    deadline = getattr(control, 'network_deadline', None)
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        message = ('Google 保存结果尚未核实，请恢复网络后在原编辑窗口重试核对；未自动重复提交。'
                   if control.writing else '连接 Google 等待超时，请确认代理已开启后重试；本次尚未提交日程或任务。')
        raise ApiError(0, message, 'network_timeout')
    return remaining


def pooled_request(url, method, raw, headers, stream=False):
    parsed = urllib.parse.urlparse(url)
    proxies = urllib.request.getproxies()
    proxy = None if urllib.request.proxy_bypass(parsed.hostname) else proxies.get(parsed.scheme, proxies.get("all"))
    if proxy and not proxy.startswith(("http://", "https://")):
        return None
    with _transport_lock:
        pool = _transports.get(proxy or "direct")
        if pool is None:
            options = {"num_pools": 8, "maxsize": 8, "retries": False, "cert_reqs": "CERT_REQUIRED",
                       "timeout": urllib3.Timeout(connect=10, read=35)}
            if proxy:
                parts = urllib.parse.urlparse(proxy)
                proxy_headers = urllib3.make_headers(proxy_basic_auth=urllib.parse.unquote(parts.username or "") + ":" + urllib.parse.unquote(parts.password or "")) if parts.username else None
                pool = urllib3.ProxyManager(proxy, proxy_headers=proxy_headers, **options)
            else:
                pool = urllib3.PoolManager(**options)
            _transports[proxy or "direct"] = pool
    # No automatic replay or redirect of a mutation, including an uncertain POST.
    remaining = network_remaining()
    options = {} if remaining is None else {'timeout': urllib3.Timeout(total=remaining, connect=min(5, remaining), read=min(8, remaining))}
    return pool.request(method, url, body=raw, headers=headers, retries=False, redirect=False, preload_content=not stream, **options)

SCOPES = ["https://www.googleapis.com/auth/gmail.modify",
          "https://www.googleapis.com/auth/calendar.events.owned",
          "https://www.googleapis.com/auth/tasks", *METADATA_SCOPES]
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.appdata"
ENDPOINTS = {"gmail": "https://gmail.googleapis.com/gmail/v1/users/me",
             "calendar": "https://www.googleapis.com/calendar/v3",
             "tasks": "https://tasks.googleapis.com/tasks/v1",
             "drive": "https://www.googleapis.com/drive/v3",
             "drive_upload": "https://www.googleapis.com/upload/drive/v3"}


class ApiError(RuntimeError):
    def __init__(self, status, message, reason=None):
        self.status = status
        self.reason = reason
        super().__init__(message)


def response_error(status, raw):
    # Retain only known machine-readable reasons, never response text or credentials.
    reason = None
    try:
        value = json.loads(raw).get("error", {})
        if value == "invalid_grant":
            return ApiError(status, "Google 授权已失效或被撤销，请在设置中重新连接 Google；已有扫描记录会保留。", "invalid_grant")
        if value == "invalid_client":
            return ApiError(status, "Google OAuth 客户端配置无效，请检查桌面应用授权配置。", "invalid_client")
        reasons = [item.get("reason") for item in value.get("errors", [])]
        reason = next((r for r in reasons if r in ("rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded")), None)
    except (ValueError, TypeError, AttributeError):
        pass
    message = ("Google 读取请求暂时受到限流，已保留进度，请稍后继续。" if reason or status == 429
               else f"Google 接口请求失败（HTTP {status}），请检查连接和授权。")
    return ApiError(status, message, reason)


def request_json(url, method="GET", body=None, headers=None, form=False):
    for attempt in range(7):
        checkpoint()
        network_remaining()
        try:
            return request_json_once(url, method, body, headers, form)
        except ApiError as exc:
            retry = method == "GET" and (exc.status in (429, 500, 502, 503, 504)
                or exc.status == 403 and exc.reason in ("rateLimitExceeded", "userRateLimitExceeded"))
            if not retry or attempt == 6:
                raise
            until = time.monotonic() + min(2 ** (attempt + 1), 32)
            while time.monotonic() < until:
                checkpoint()
                network_remaining()
                time.sleep(min(.2, max(0, until - time.monotonic())))


def request_json_once(url, method="GET", body=None, headers=None, form=False):
    headers = dict(headers or {})
    raw = None
    if body is not None:
        raw = body if isinstance(body, bytes) else (urllib.parse.urlencode(body).encode() if form else json.dumps(body).encode())
        headers["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
    req = urllib.request.Request(url, data=raw, headers=headers, method=method)
    try:
        if urllib3 is not None:
            response = pooled_request(url, method, raw, headers)
            if response is not None:
                if not 200 <= response.status < 300:
                    raise response_error(response.status, response.data)
                return json.loads(response.data) if response.data else {}
        # urllib's global opener freezes proxy settings at first use. Build a fresh
        # opener so enabling/changing the Windows proxy works without an app restart.
        remaining = network_remaining()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler(urllib.request.getproxies()))
        with opener.open(req, timeout=45 if remaining is None else min(8, remaining)) as response:
            data = response.read()
            return json.loads(data) if data else {}
    except urllib.error.HTTPError as exc:
        # Never include request URLs, token bodies, headers, or response bodies in logs.
        raise response_error(exc.code, exc.read()) from None
    except (urllib.error.URLError, TimeoutError):
        raise ApiError(0, "无法连接 Google，请检查网络后重试。") from None
    except Exception as exc:
        if urllib3 is not None and isinstance(exc, urllib3.exceptions.HTTPError):
            raise ApiError(0, "无法连接 Google，请检查网络后重试。") from None
        raise


def authorize(client_path, secret_store, expected_email, sync_enabled=False):
    checkpoint()
    client = read_json(client_path).get("installed")
    if not client or not client.get("client_id"):
        raise RuntimeError("请选择 Google Cloud 下载的“桌面应用”OAuth JSON 文件。")
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    nonce = secrets.token_urlsafe(32)
    result = {}
    requested_scopes = SCOPES + ([DRIVE_SCOPE] if sync_enabled else [])

    class Callback(BaseHTTPRequestHandler):
        def do_GET(self):
            values = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if values.get("state", [""])[0] != nonce:
                self.send_error(400)
                return
            result.update({key: value[0] for key, value in values.items()})
            body = "<!doctype html><meta charset='utf-8'><p>授权已返回。请关闭此页面，回到邮件助手。</p>".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Callback) as server:
        server.timeout = 1
        redirect = f"http://127.0.0.1:{server.server_port}"
        params = {"client_id": client["client_id"], "redirect_uri": redirect,
                  "response_type": "code", "scope": " ".join(requested_scopes), "state": nonce,
                  "code_challenge": challenge, "code_challenge_method": "S256",
                  "access_type": "offline", "prompt": "select_account consent", "login_hint": expected_email}
        from browser_links import open_in_chrome
        open_in_chrome("https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(params))
        expires = time.monotonic() + 300
        while not result and time.monotonic() < expires:
            checkpoint()
            server.handle_request()
    if result.get("error") or not result.get("code"):
        raise RuntimeError("Google 授权未完成或被取消，请重新连接。")
    checkpoint()
    token = request_json("https://oauth2.googleapis.com/token", "POST",
                         {"client_id": client["client_id"], "client_secret": client.get("client_secret", ""),
                          "code": result["code"], "code_verifier": verifier, "redirect_uri": redirect,
                          "grant_type": "authorization_code"}, form=True)
    granted = set(token.get("scope", "").split())
    if not set(requested_scopes).issubset(granted) or not token.get("refresh_token"):
        raise RuntimeError("Google 未授予完整的 Gmail、Calendar、Tasks 和应用数据同步权限，请重新连接并勾选所需权限。")
    token.update(client_id=client["client_id"], client_secret=client.get("client_secret", ""),
                 expires_at=time.time() + token.get("expires_in", 3600))
    checkpoint()
    profile = request_json(ENDPOINTS["gmail"] + "/profile",
                           headers={"Authorization": "Bearer " + token["access_token"]})
    if profile.get("emailAddress", "").lower() != expected_email.lower():
        raise RuntimeError("授权账号不匹配，请选择 " + expected_email)
    checkpoint()
    secret_store.save(token)
    return profile


class Google:
    def __init__(self, secret_store):
        self.store = secret_store
        self.token = secret_store.load()
        self._token_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._resources = {}
        self._profile_cache = None

    def fork(self):
        # Connection/token/resource caches are shared; each operation owns its cancellation hook.
        client = copy(self)
        client.check_cancel = None
        return client

    def remember(self, service, path, record):
        if hasattr(self, "_cache_lock"):
            with self._cache_lock:
                if len(self._resources) >= 1000:
                    self._resources.pop(next(iter(self._resources)))
                self._resources[(service, path)] = (time.monotonic(), deepcopy(record))

    def cached_item(self, service, path, etag=None, max_age=60):
        if not hasattr(self, "_cache_lock"):
            return None
        with self._cache_lock:
            saved = self._resources.get((service, path))
            if saved and time.monotonic() - saved[0] <= max_age and (etag is None or saved[1].get("etag") == etag):
                return deepcopy(saved[1])
        return None

    def call(self, service, path, method="GET", body=None, params=None, etag=None):
        checkpoint()
        network_remaining()
        # Another read may be refreshing a token over a disconnected network.
        # Waiting for it must not make an unrelated cancelled save unresponsive.
        while not self._token_lock.acquire(timeout=.2):
            checkpoint()
            network_remaining()
        try:
            checkpoint()
            network_remaining()
            self._refresh_token()
        finally:
            self._token_lock.release()
        checkpoint()
        url = ENDPOINTS[service] + path
        if service == 'calendar' and '/events' in path and method == 'GET':
            params = {'eventLabelVersion': 1, **(params or {})}
        if params:
            url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None}, doseq=True)
        headers = {"Authorization": "Bearer " + self.token["access_token"]}
        if etag:
            headers["If-Match"] = etag
        if method != "GET":
            protect_write()
            with self._cache_lock:
                self._resources.pop((service, path), None)
        result = request_json(url, method, body, headers)
        if service in ("calendar", "tasks") and result.get("id"):
            resource_path = path + "/" + urllib.parse.quote(result["id"], safe="") if method == "POST" else path
            self.remember(service, resource_path, result)
        return result

    def calendar_palette(self, fresh=False):
        from calendar_colors import read_palette
        return read_palette(self, fresh)

    def _refresh_token(self):
        if time.time() >= self.token.get("expires_at", 0) - 90:
            # A scheduler or a completed reauthorization may have saved newer
            # credentials while this long-lived client still held the old token.
            saved = self.store.load()
            if saved.get("client_id") == self.token.get("client_id") and (
                    saved.get("refresh_token") != self.token.get("refresh_token")
                    or saved.get("expires_at", 0) > self.token.get("expires_at", 0)):
                self.token.clear()
                self.token.update(saved)
            if time.time() < self.token.get("expires_at", 0) - 90:
                return
            refreshed = request_json("https://oauth2.googleapis.com/token", "POST",
                                     {"client_id": self.token["client_id"],
                                      "client_secret": self.token.get("client_secret", ""),
                                      "refresh_token": self.token["refresh_token"],
                                      "grant_type": "refresh_token"}, form=True)
            saved = self.store.load()
            if (saved.get("client_id") == self.token.get("client_id")
                    and saved.get("refresh_token") != self.token.get("refresh_token")):
                # Never overwrite a new grant with an in-flight old refresh.
                self.token.clear()
                self.token.update(saved)
                return
            self.token.update(refreshed)
            self.token["expires_at"] = time.time() + refreshed.get("expires_in", 3600)
            self.store.save(self.token)

    def pages(self, service, path, collection="items", params=None):
        params = dict(params or {})
        while True:
            if callable(getattr(self, "check_cancel", None)):
                self.check_cancel()
            data = self.call(service, path, params=params)
            yield from data.get(collection, [])
            token = data.get("nextPageToken")
            if not token:
                break
            params["pageToken"] = token

    def profile(self):
        cached = getattr(self, "_profile_cache", None)
        if cached and time.monotonic() - cached[0] < 300:
            return dict(cached[1])
        profile = self.call("gmail", "/profile")
        self._profile_cache = (time.monotonic(), dict(profile))
        return profile

    def received_literature(self, start, end, skip_ids=()):
        from literature import FAMILIES
        senders = ["from:" + domain for domains in FAMILIES.values() for domain in domains]
        senders.append("from:scholaralerts-noreply@google.com")
        # Include forwarded alerts and publishers using a delivery service. Local source
        # validation still decides which candidates really are subscription messages.
        senders.extend(['Nature', 'Science', 'Cell', '"Google Scholar"', '谷歌学术', 'from:scholar.google.com'])
        return self.received(start, end, "{" + " ".join(senders) + "}", skip_ids=skip_ids) if skip_ids else self.received(start, end, "{" + " ".join(senders) + "}")

    def received(self, start, end, source_query="", skip_ids=()):
        query = f"after:{int(start.timestamp()) - 1} before:{int(end.timestamp()) + 1} -in:spam -in:trash -in:drafts"
        if source_query:
            query += " " + source_query
        refs = list(self.pages("gmail", "/messages", "messages", {"q": query, "maxResults": 500}))
        skip_ids = set(skip_ids)
        self.last_skipped_count = sum(ref['id'] in skip_ids for ref in refs)
        refs = [ref for ref in refs if ref['id'] not in skip_ids]
        def fetch(ref):
            if callable(getattr(self, "check_cancel", None)):
                self.check_cancel()
            return self.call("gmail", "/messages/" + ref["id"], params={"format": "full"})
        # Consume bounded chunks so cancellation and failures do not enqueue the whole mailbox.
        for offset in range(0, len(refs), 24):
            for msg in parallel_map(fetch, refs[offset:offset + 24]):
                received = int(msg["internalDate"]) / 1000
                labels = msg.get("labelIds", [])
                if not start.timestamp() <= received <= end.timestamp() or any(x in labels for x in ["SPAM", "TRASH", "DRAFT"]):
                    continue
                if "SENT" in labels:
                    # A SENT-only message is not incoming; self-delivered inbox copies may qualify.
                    if "INBOX" not in labels:
                        continue
                yield msg

    def thread(self, ident):
        return self.call("gmail", "/threads/" + ident, params={"format": "full"})

    def add_star(self, ident):
        return self.call("gmail", "/messages/" + ident + "/modify", "POST", {"addLabelIds": ["STARRED"]})

    def message_labels(self, ident):
        return self.call("gmail", "/messages/" + ident, params={"format": "minimal"}).get("labelIds", [])

    def default_tasks(self):
        # @default selects the authenticated user's existing default list; no list is created.
        default = self.call("tasks", "/users/@me/lists/@default")
        lists = list(self.pages("tasks", "/users/@me/lists", params={"maxResults": 100}))
        if not any(item["id"] == default["id"] for item in lists):
            raise RuntimeError("无法核实 Google Tasks 默认任务列表。")
        return default["id"]

    def tasks(self, ident, active_only=False):
        path = "/lists/" + urllib.parse.quote(ident, safe="") + "/tasks"
        records = list(self.pages("tasks", path,
                               params={"showCompleted": "false" if active_only else "true", "showHidden": "false" if active_only else "true", "showDeleted": "false" if active_only else "true", "maxResults": 100}))
        for record in records:
            self.remember("tasks", path + "/" + urllib.parse.quote(record["id"], safe=""), record) if record.get("id") else None
        return records

    def events(self, start, end):
        records = list(self.pages("calendar", "/calendars/primary/events", params={
            "timeMin": start.isoformat(), "timeMax": end.isoformat(), "singleEvents": "true",
            "showDeleted": "true", "maxResults": 250}))
        for record in records:
            self.remember("calendar", "/calendars/primary/events/" + urllib.parse.quote(record["id"], safe=""), record) if record.get("id") else None
        return records

    def event(self, ident):
        return self.call("calendar", "/calendars/primary/events/" + ident)

    def create_event(self, body):
        return self.call("calendar", "/calendars/primary/events", "POST", body, {"sendUpdates": "none"})

    def patch_event(self, ident, body, etag):
        return self.call("calendar", "/calendars/primary/events/" + ident, "PATCH", body, {"sendUpdates": "none"}, etag)
