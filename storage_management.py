"""Account-local storage accounting and bounded cleanup of disposable records."""
import json
import os
import re
import time
from datetime import timedelta
from pathlib import Path
from schedule import utc_now, parse
from storage import read_json, write_json, run_lock

def redirected(path):
    return path.is_symlink() or getattr(path,'is_junction',lambda:False)()

def settings(runtime):
    path = Path(runtime) / 'storage-settings.json'
    value = read_json(path) if path.exists() else {}
    return {'automatic': value.get('automatic') is True,
            'retention_days': value.get('retention_days', 90),
            'last_cleanup': value.get('last_cleanup')}

def save_settings(runtime, payload):
    days = payload.get('retention_days')
    if type(days) is not int or days not in (30, 90, 180, 365) or type(payload.get('automatic')) is not bool:
        raise ValueError('请选择有效的清理周期和自动清理开关。')
    with run_lock(Path(runtime) / 'storage-management.lock'):
        value = settings(runtime)
        value.update(automatic=payload['automatic'], retention_days=days)
        write_json(Path(runtime) / 'storage-settings.json', value)
    return value

def disk_bytes(path):
    path = Path(path)
    if redirected(path) or not path.exists(): return 0
    if path.is_file(): return path.stat().st_size
    total = 0
    for base, dirs, files in os.walk(path, followlinks=False):
        dirs[:] = [name for name in dirs if not redirected(Path(base) / name)]
        for name in files:
            file = Path(base) / name
            try:
                if not file.is_symlink(): total += file.stat().st_size
            except FileNotFoundError: pass
    return total

def report(root, runtime, state_file):
    runtime = Path(runtime)
    groups = [('chat', '工作聊天历史', runtime/'chat-history.bin'),
              ('state', '待办、文献与去重记录', Path(state_file)),
              ('cache', '可重新生成的判断缓存', runtime/'decision-cache'),
              ('usage', '模型用量日志', runtime/'usage.jsonl')]
    rows = [{'id': key, 'name': name, 'bytes': disk_bytes(path)} for key, name, path in groups]
    total = disk_bytes(root)
    root_path = Path(root).resolve()
    # State may live outside the application directory; include it only once.
    if not Path(state_file).resolve().is_relative_to(root_path): total += rows[1]['bytes']
    if not runtime.resolve().is_relative_to(root_path): total += disk_bytes(runtime)
    rows.append({'id':'other', 'name':'程序、图标及其他文件（所有账号）', 'bytes':max(0,total-sum(row['bytes'] for row in rows))})
    value = settings(runtime)
    cutoff = time.time() - value['retention_days']*86400
    cache = runtime/'decision-cache'
    eligible = sum(path.stat().st_size for path in cache.glob('*.json')
                   if safe_cache(path, cache) and path.stat().st_mtime < cutoff) if cache.exists() and not cache.is_symlink() else 0
    return {'total_bytes':total, 'rows':rows, 'settings':value, 'old_cache_bytes':eligible}

def safe_cache(path, directory):
    return (not redirected(directory) and not path.is_symlink() and path.is_file()
            and re.fullmatch(r'[0-9a-f]{64}\.json',path.name) is not None
            and path.resolve().parent == directory.resolve())

def cleanup(runtime, state_file, now=None):
    runtime=Path(runtime);now=now or utc_now()
    if redirected(runtime):raise RuntimeError('缓存目录路径无效，未执行清理。')
    # Nothing is deleted while another app or scheduled scan owns the state.
    with run_lock(Path(state_file).with_suffix('.program.lock')), run_lock(runtime/'storage-management.lock'):
        value=settings(runtime);cutoff=now-timedelta(days=value['retention_days'])
        freed=0;count=0;cache=runtime/'decision-cache'
        if cache.exists() and not cache.is_symlink():
            for path in cache.glob('*.json'):
                if safe_cache(path,cache) and path.stat().st_mtime < cutoff.timestamp():
                    size=path.stat().st_size;path.unlink();freed+=size;count+=1
        logs=runtime/'usage.jsonl'
        if logs.exists() and not logs.is_symlink():
            with run_lock(logs.with_suffix('.lock')):
                before=logs.stat().st_size;retained=[]
                for line in logs.read_text(encoding='utf-8').splitlines(keepends=True):
                    try:
                        stamp=parse(json.loads(line)['at'])
                        if stamp is not None and stamp < cutoff:count+=1;continue
                    except (ValueError,KeyError,TypeError):pass
                    retained.append(line)
                temporary=runtime/'usage-cleanup.tmp'
                # Refuse a redirected temporary path.
                if temporary.is_symlink():raise RuntimeError('清理临时文件路径无效。')
                temporary.write_text(''.join(retained),encoding='utf-8',newline='')
                os.replace(temporary,logs);freed+=max(0,before-logs.stat().st_size)
        result={'at':now.isoformat(),'freed_bytes':freed,'removed_records':count}
        value['last_cleanup']=result
        write_json(runtime/'storage-settings.json',value)
        return result

def automatic_cleanup(runtime,state_file,now=None):
    now=now or utc_now();value=settings(runtime)
    if not value['automatic']:return None
    previous=(value.get('last_cleanup') or {}).get('at')
    if previous and now-parse(previous)<timedelta(days=1):return None
    return cleanup(runtime,state_file,now)
