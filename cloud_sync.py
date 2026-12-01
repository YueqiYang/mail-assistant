"""Account-scoped Drive appData sync. Per-device files avoid shared-file overwrite races.

Only scan results, action identities and literature cards are exported. Credentials,
mail bodies, attachments, chats, local paths and scheduler settings are never exported.
Per-entry revisions and deletion records merge offline edits without reviving old rows.
"""
import hashlib
import json
import time
import uuid
from copy import deepcopy
from pathlib import Path
from urllib.parse import quote

from preferences import preferences
from storage import read_json, write_json, run_lock
from schedule import utc_now, parse
from google_api import ApiError
from scan_control import ScanCancelled

SCOPE = 'https://www.googleapis.com/auth/drive.appdata'
PREFIX = 'mail-assistant-sync-v1-'
MAX_BYTES = 20 * 1024 * 1024
MAPS = ('daily_scan.identification_records', 'star_check.decisions',
        'calendar_sync.items', 'google_tasks.items', 'google_tasks.action_aliases',
        'date_resolutions', 'literature.decisions', 'literature.articles', 'literature.article_aliases')
LISTS = ('pending_date_questions', 'calendar_sync.pending', 'google_tasks.pending_undated_tasks', 'literature.digests')
CURSORS = ('daily_scan.last_successful_mail_scan_at', 'daily_scan.last_full_successful_scan_at',
           'star_check.successful_scan_through')
PATHS = frozenset(MAPS + LISTS + CURSORS)
SECRET_FIELDS = frozenset(('access_token', 'refresh_token', 'id_token', 'client_secret',
                          'password', 'credential_file', 'codex_executable', 'state_file',
                          'account_runtime', 'payload', 'body', 'attachments'))
# These two shipped workflows express the same recognition policy. The older
# personal document additionally embeds schedules, paths and account setup text.
BUILTIN_WORKFLOWS = frozenset((
    '07fabd39e7da9a4076b6866eb48ca31abf64d247977dc0b687d00dd97c79a9c5',
    'ad69a43f90c0ef348ad3c4fe30abb9777de4644d8ea6fae2c07c93d9f426cc90'))


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def workflow_text(config):
    root = Path(config.get('skill_dir', '')) / 'references/workflow.md'
    return root.read_text(encoding='utf-8') if root.is_file() else ''


def legacy_mail_context(config):
    rules = workflow_text(config)
    return fingerprint({'rules': rules, 'timezone': config.get('timezone', 'Asia/Shanghai'),
                        'calendar': config.get('calendar_id', 'primary'),
                        'filters': preferences(config)['scan_filtered_senders']})


def mail_context(config):
    rules_hash = hashlib.sha256(workflow_text(config).encode()).hexdigest()
    policy = 'mail-recognition-v1' if rules_hash in BUILTIN_WORKFLOWS else 'custom:' + rules_hash
    return fingerprint({'policy': policy, 'timezone': config.get('timezone', 'Asia/Shanghai'),
                        'calendar': config.get('calendar_id', 'primary')})


def sender_coverage(config):
    return sorted({fingerprint(value.strip().casefold()) for value in preferences(config)['scan_filtered_senders']})


def coverage_matches(coverage, config):
    # A stricter target filter can use a broader source scan. Expanding the set of
    # included senders must still inspect messages previously excluded elsewhere.
    return isinstance(coverage, list) and set(coverage) <= set(sender_coverage(config))


def context_matches(context, config):
    return context in (mail_context(config), legacy_mail_context(config))


def local_aliases(config):
    from literature import research
    return {legacy_mail_context(config): mail_context(config),
            fingerprint({'research': research(config), 'filters': preferences(config)['scan_filtered_senders']}):
                context_for('literature.decisions', config)}


def context_for(path, config):
    if path in ('literature.articles', 'literature.article_aliases', 'literature.digests'):
        return 'shared'
    if path == 'literature.decisions':
        from literature import research
        return fingerprint({'research': research(config)})
    return mail_context(config)


def get_path(state, path):
    value = state
    for part in path.split('.'):
        value = value.get(part, {}) if isinstance(value, dict) else {}
    return value


def set_path(state, path, value):
    parts = path.split('.')
    for part in parts[:-1]:
        state = state.setdefault(part, {})
    state[parts[-1]] = value


def safe_value(value, depth=0):
    if depth > 18:
        raise ValueError('同步记录结构过深。')
    if isinstance(value, dict):
        return {str(k): safe_value(v, depth+1) for k, v in value.items() if k not in SECRET_FIELDS}
    if isinstance(value, list):
        return [safe_value(v, depth+1) for v in value]
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise ValueError('同步记录格式无效。')


def local_entries(state, config):
    result = {}
    aliases = local_aliases(config)
    for path in PATHS:
        value = get_path(state, path)
        if path in CURSORS:
            scan_context = get_path(state, path.split('.')[0]+'.scan_context')
            rows = {'cursor': value} if isinstance(value, str) and value and (
                not scan_context or aliases.get(scan_context, scan_context) == mail_context(config)) else {}
        elif path in LISTS:
            rows = {v.get('id' if path == 'literature.digests' else 'key'): v for v in value} if isinstance(value, list) else {}
        else:
            rows = value if isinstance(value, dict) else {}
        context = context_for(path, config)
        for key, record in rows.items():
            if not isinstance(key, str) or not key:
                continue
            if path == 'daily_scan.identification_records' and aliases.get(record.get('context'), record.get('context', context)) != context:
                continue
            if path == 'literature.decisions' and aliases.get(record.get('research_context'), record.get('research_context', context)) != context:
                continue
            ident = json.dumps([context, path, key], separators=(',', ':'))
            record = safe_value(record)
            if path == 'daily_scan.identification_records':
                record['context'] = context
            elif path == 'literature.decisions' and record.get('research_context'):
                record['research_context'] = context
            result[ident] = record
    return result


def validate_entry(ident, entry):
    context, path, key = json.loads(ident)
    if path not in PATHS or not isinstance(context, str) or not isinstance(key, str) or len(key) > 512:
        raise ValueError('同步记录类型无效。')
    if not {'revision','device','value'} <= set(entry) or set(entry) - {'revision','device','value','coverage'} or not isinstance(entry['revision'], int) or entry['revision'] < 0:
        raise ValueError('同步记录版本无效。')
    if 'coverage' in entry and (path not in CURSORS or not isinstance(entry['coverage'], list)
            or any(not isinstance(h, str) or len(h) != 64 for h in entry['coverage'])):
        raise ValueError('同步扫描覆盖范围无效。')
    if not isinstance(entry['device'], str) or len(entry['device']) != 32:
        raise ValueError('同步设备标识无效。')
    value = entry['value']
    if value is None:
        return
    if safe_value(value) != value:
        raise ValueError('同步记录包含不应上传的字段。')
    if path in CURSORS:
        if not isinstance(value, str) or not parse(value).tzinfo:
            raise ValueError('同步游标无效。')
    elif path.endswith('aliases'):
        if not isinstance(value, str):
            raise ValueError('同步去重记录无效。')
    elif not isinstance(value, dict):
        raise ValueError('同步结果无效。')
    if path == 'literature.articles':
        if (any(not isinstance(value.get(field), str) for field in ('id','title','journal','summary','relevance','article_url','basis'))
                or value['id'] != key or not value['title'].strip()
                or not isinstance(value.get('topics'), list) or any(not isinstance(t, str) for t in value['topics'])
                or value.get('priority') not in (2, 3)):
            raise ValueError('同步文献卡片无效。')
    if path == 'literature.digests' and (not isinstance(value.get('article_keys'), list)
            or any(not isinstance(k, str) for k in value['article_keys'])):
        raise ValueError('同步文献推送无效。')
    if path == 'daily_scan.identification_records':
        decision = value.get('decision', {})
        from classifier import ACTION_PROPERTIES
        if (not isinstance(value.get('source_hash'), str) or not isinstance(value.get('thread_id'), str)
                or not isinstance(decision.get('needs_reply'), bool) or not isinstance(decision.get('reason'), str)
                or not isinstance(decision.get('actions'), list)):
            raise ValueError('同步邮件判断无效。')
        for action in decision['actions']:
            if (not isinstance(action, dict) or set(action) != set(ACTION_PROPERTIES)
                    or any(not isinstance(v, str) for v in action.values())
                    or action['status'] not in ('active', 'uncertain', 'completed', 'cancelled')):
                raise ValueError('同步邮件行动无效。')


def capture(entries, current, device, config):
    revision = max(time.time_ns() // 1000, max((e['revision'] for e in entries.values()), default=0) + 1)
    eligible = {i for i in entries if (lambda c, p, k: c == context_for(p, config))(*json.loads(i))}
    for ident in eligible | set(current):
        value = current.get(ident)
        if ident not in entries or entries[ident]['value'] != value:
            # Cursors only advance; unlike result rows, retention never deletes a scan watermark.
            path = json.loads(ident)[1]
            if path in CURSORS and entries.get(ident, {}).get('value') and (
                    value is None or parse(value) < parse(entries[ident]['value'])):
                continue
            entries[ident] = {'revision': revision, 'device': device, 'value': deepcopy(value)}
            if path in CURSORS:
                entries[ident]['coverage'] = sender_coverage(config)


def merge(target, incoming):
    for ident, entry in incoming.items():
        validate_entry(ident, entry)
        old = target.get(ident)
        path = json.loads(ident)[1]
        if path in CURSORS and old and old['value'] and entry['value']:
            if parse(old['value']) > parse(entry['value']):
                continue
            if parse(old['value']) < parse(entry['value']):
                target[ident] = deepcopy(entry)
                continue
        if not old or (entry['revision'], entry['device']) > (old['revision'], old['device']):
            target[ident] = deepcopy(entry)


def translate_entries(incoming, aliases, config):
    translated = {}
    own_aliases = local_aliases(config)
    for ident, original in incoming.items():
        validate_entry(ident, original)
        context, path, key = json.loads(ident)
        new_context = aliases.get(context, context)
        entry = deepcopy(original)
        if path in CURSORS and 'coverage' not in entry and context in own_aliases:
            entry['coverage'] = sender_coverage(config)
        if isinstance(entry['value'], dict):
            if path == 'daily_scan.identification_records':
                entry['value']['context'] = new_context
            elif path == 'literature.decisions' and entry['value'].get('research_context'):
                entry['value']['research_context'] = new_context
        new_id = json.dumps([new_context, path, key], separators=(',', ':'))
        merge(translated, {new_id: entry})
    return translated


def apply_entries(state, entries, config):
    grouped = {p: {} for p in PATHS}
    for ident, entry in entries.items():
        context, path, key = json.loads(ident)
        if context == context_for(path, config) and entry['value'] is not None:
            if path in CURSORS and not coverage_matches(entry.get('coverage'), config):
                continue
            grouped[path][key] = deepcopy(entry['value'])
    for path, rows in grouped.items():
        if path in CURSORS:
            if rows.get('cursor'):
                set_path(state, path, rows['cursor'])
                set_path(state, path.split('.')[0]+'.scan_context', mail_context(config))
                ident = json.dumps([context_for(path,config),path,'cursor'],separators=(',', ':'))
                set_path(state, path.split('.')[0]+'.scan_cursor_coverage', entries[ident]['coverage'])
        elif path in LISTS:
            values = list(rows.values())
            if path == 'literature.digests':
                values.sort(key=lambda v: (v.get('at', ''), v.get('id', '')))
            set_path(state, path, values)
        else:
            set_path(state, path, rows)
    # A confirmed/dismissed version cannot be resurrected by an older pending card.
    resolutions = state.get('date_resolutions', {})
    state['pending_date_questions'] = [q for q in state.get('pending_date_questions', []) if not (
        q.get('key') in resolutions and resolutions[q['key']].get('thread_version') == q.get('thread_version'))]
    # Pending Tasks already linked to Google are identities, not new create requests.
    tasks = state.get('google_tasks', {})
    tasks['pending_undated_tasks'] = [p for p in tasks.get('pending_undated_tasks', [])
                                     if not tasks.get('items', {}).get(p.get('key'), {}).get('task_id')]
    # Different sources/devices can independently produce the same DOI before either syncs.
    # Coalesce by the existing DOI/URL/title rules, preserving papers with conflicting DOIs.
    from literature import article_keys
    literature = state.get('literature', {})
    articles = literature.get('articles', {})
    aliases, mapping, kept = {}, {}, {}
    for key, paper in sorted(articles.items(), key=lambda pair: (pair[1].get('first_seen_at', ''), pair[0])):
        ids = article_keys(paper.get('title', ''), paper.get('article_url', ''))
        doi = paper.get('doi', '')
        if doi:
            ids.insert(0, fingerprint({'doi': doi}))
        prior = next((aliases[i] for i in ids if i in aliases and not (
            doi and kept[aliases[i]].get('doi') and doi != kept[aliases[i]]['doi'])), None)
        target = prior or key
        mapping[key] = target
        if prior:
            for field in ('authors', 'journal', 'doi', 'notified_at'):
                if not kept[prior].get(field) and paper.get(field):
                    kept[prior][field] = paper[field]
        else:
            kept[key] = paper
        for ident in ids:
            aliases[ident] = target
    literature['articles'] = kept
    literature['article_aliases'] = {**{k: mapping.get(v, v) for k, v in literature.get('article_aliases', {}).items()
                                      if mapping.get(v, v) in kept}, **aliases}
    for decision in literature.get('decisions', {}).values():
        decision['article_keys'] = list(dict.fromkeys(mapping.get(k, k) for k in decision.get('article_keys', [])))
    seen = set()
    for digest in literature.get('digests', []):
        keys = list(dict.fromkeys(mapping.get(k, k) for k in digest.get('article_keys', [])))
        digest['article_keys'] = [k for k in keys if k in kept and k not in seen]
        digest['featured_keys'] = digest['article_keys'][:5]
        digest['count'] = len(digest['article_keys'])
        seen.update(digest['article_keys'])
    literature['digests'] = [d for d in literature.get('digests', []) if d['article_keys']]
    reconcile_catchup(state, config)


def reconcile_catchup(state, config):
    pending = state.get('pending_catchup')
    if not pending:
        return
    branches = list(pending.get('branches', []))
    ranges = deepcopy(pending.get('ranges') or {branches[0]: pending.get('range', {})}) if branches else {}
    completed = []
    for branch in ('star_check', 'daily_scan'):
        window = ranges.get(branch)
        if branch not in branches or not window or not window.get('from') or not window.get('to'):
            continue
        block = state.get(branch, {})
        if block.get('scan_context') != mail_context(config) or not coverage_matches(block.get('scan_cursor_coverage'), config):
            continue
        cursor = block.get('successful_scan_through' if branch == 'star_check' else 'last_successful_mail_scan_at')
        full = block.get('successful_scan_through' if branch == 'star_check' else 'last_full_successful_scan_at')
        outstanding = (bool(block.get('pending_write_attempts')) if branch == 'star_check' else
                       bool(state.get('calendar_sync', {}).get('pending') or state.get('google_tasks', {}).get('pending_undated_tasks')))
        if full and parse(full) >= parse(window['to']) and not outstanding:
            branches.remove(branch)
            completed.append(branch)
            ranges.pop(branch, None)
        elif cursor and parse(cursor) > parse(window['from']) and not (branch == 'star_check' and outstanding):
            window['from'] = min(parse(cursor), parse(window['to'])).isoformat()
    if completed:
        pending['completed_branches'] = list(dict.fromkeys(pending.get('completed_branches', []) + completed))
        slots = pending.get('missed_scheduled_times') or []
        if slots:
            for branch in completed:
                state.setdefault('background_program', {}).setdefault('branch_last_handled_slots', {})[branch] = slots[-1]
    if branches:
        pending.update(branches=branches, ranges=ranges)
    else:
        state.setdefault('catchup_decisions', []).append({**pending, 'status':'completed_by_sync', 'completed_at':utc_now().isoformat()})
        state['pending_catchup'] = None


class CloudSync:
    def __init__(self, config, runtime, api):
        self.config, self.runtime, self.api = config, Path(runtime), api
        self.meta_path = self.runtime / 'cloud-sync.json'
        self.meta = read_json(self.meta_path) if self.meta_path.exists() else {
            'device': uuid.uuid4().hex, 'entries': {}, 'downloads': {}}

    def status(self, **fields):
        value = {'enabled': bool(self.config.get('cloud_sync_enabled')), **fields}
        write_json(self.runtime / 'cloud-sync-status.json', value)

    def check(self):
        check = getattr(self.api, 'check_cancel', None)
        if callable(check):
            check()

    def exchange(self, state, upload=True):
        if not self.config.get('cloud_sync_enabled'):
            return {'status': 'disabled'}
        email = self.config['account_email'].strip().casefold()
        if state.get('account_email', email).casefold() != email or self.api.profile().get('emailAddress', '').casefold() != email:
            raise RuntimeError('同步账号不匹配，未读取或上传结果。')
        with run_lock(self.runtime / 'cloud-sync.lock'):
            try:
                self.check()
                meta = self.meta
                aliases = {**meta.get('context_aliases', {}), **local_aliases(self.config)}
                entries = translate_entries(meta['entries'], aliases, self.config)
                capture(entries, local_entries(state, self.config), meta['device'], self.config)
                files = list(self.api.pages('drive', '/files', 'files', {
                    'spaces': 'appDataFolder', 'q': "trashed=false and name contains '"+PREFIX+"'",
                    'fields': 'nextPageToken,files(id,name,version)', 'pageSize': 100}))
                own_name = PREFIX + meta['device'] + '.json'
                own = None
                downloads = meta.setdefault('downloads', {})
                for file in files:
                    self.check()
                    if file['name'] == own_name:
                        own = file
                    cache = downloads.get(file['id'])
                    if not cache or cache.get('version') != file.get('version'):
                        document = self.api.call('drive', '/files/'+quote(file['id'], safe=''), params={'alt': 'media'})
                        if not document:  # Recover a metadata-only file from an interrupted first upload.
                            if file['name'] == own_name:
                                meta.pop('uploaded_hash', None)
                            continue
                        if (document.get('schema') != 1 or document.get('account') != email
                                or not isinstance(document.get('entries'), dict)
                                or len(json.dumps(document).encode()) > MAX_BYTES):
                            raise ValueError('云端同步文件无效或账号不匹配。')
                        cache = {'version': file.get('version'), 'document': document}
                        downloads[file['id']] = cache
                    new_aliases = cache['document'].get('context_aliases', {})
                    if not isinstance(new_aliases, dict) or any(not isinstance(k,str) or not isinstance(v,str)
                            or len(k)!=64 or len(v)!=64 for k,v in new_aliases.items()):
                        raise ValueError('同步规则兼容信息无效。')
                    aliases.update(new_aliases)
                    entries = translate_entries(entries, aliases, self.config)
                    merge(entries, translate_entries(cache['document']['entries'], aliases, self.config))
                apply_entries(state, entries, self.config)
                # Persist imported results first. An interrupted upload must never erase local work.
                write_json(self.config['state_file'], state)
                meta['entries'] = entries
                meta['context_aliases'] = aliases
                write_json(self.meta_path, meta)
                if upload:
                    capture(entries, local_entries(state, self.config), meta['device'], self.config)
                    document = {'schema': 1, 'account': email, 'device': meta['device'], 'entries': entries, 'context_aliases': aliases}
                    raw = json.dumps(document, ensure_ascii=False, separators=(',', ':')).encode()
                    if len(raw) > MAX_BYTES:
                        raise RuntimeError('同步记录超过 20 MB，请先清理超期结果再同步。')
                    if meta.get('uploaded_hash') != hashlib.sha256(raw).hexdigest() or own is None:
                        self.check()
                        if own is None:
                            own = self.api.call('drive', '/files', 'POST', {
                                'name': own_name, 'parents': ['appDataFolder'], 'mimeType': 'application/json'}, params={'fields': 'id'})
                        uploaded = self.api.call('drive_upload', '/files/'+quote(own['id'], safe=''), 'PATCH', raw,
                                                 params={'uploadType': 'media', 'fields': 'id,version'})
                        if uploaded.get('version'):
                            downloads[own['id']] = {'version': uploaded['version'], 'document': document}
                        meta['uploaded_hash'] = hashlib.sha256(raw).hexdigest()
                        write_json(self.meta_path, meta)
                self.status(status='complete', at=utc_now().isoformat(), devices=len({e['device'] for e in entries.values()}),
                            records=len(entries), articles=len(state.get('literature', {}).get('articles', {})))
                return {'status': 'complete', 'notices': ['扫描记录和文献推送已同步。']}
            except Exception as exc:
                if isinstance(exc, ScanCancelled):
                    self.status(status='pending', error='同步已取消，本机记录会在下次同步时上传。')
                    raise
                text = ('请在两端重新授权 Google，勾选应用数据同步权限，并在同一 Google Cloud 项目启用 Drive API。'
                        if isinstance(exc, ApiError) and exc.status == 403 else
                        str(exc) if isinstance(exc, (RuntimeError, ValueError)) else '同步未完成，已保留本机结果，请检查连接。')
                self.status(status='failed', error=text)
                raise RuntimeError(text) from None


def summary(config, runtime):
    path = Path(runtime) / 'cloud-sync-status.json'
    saved = read_json(path) if path.exists() else {'status': 'not_started'}
    return {**saved, 'enabled': bool(config.get('cloud_sync_enabled'))}


def sync_now(config, runtime, api):
    with run_lock(Path(config['state_file']).with_suffix('.program.lock')):
        return CloudSync(config, runtime, api).exchange(read_json(config['state_file']))
