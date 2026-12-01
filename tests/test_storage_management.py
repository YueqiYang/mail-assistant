import sys,json,os
from pathlib import Path
from datetime import datetime,timezone,timedelta
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from storage_management import report,cleanup,save_settings,automatic_cleanup,settings
from storage import write_json,run_lock
NOW=datetime(2026,10,11,tzinfo=timezone.utc)

def setup(tmp_path):
    runtime=tmp_path/'runtime';runtime.mkdir();cache=runtime/'decision-cache';cache.mkdir()
    state=tmp_path/'state.json';write_json(state,{'literature':{'decisions':{'paper':False}},'pending_tasks':['keep']})
    (runtime/'chat-history.bin').write_bytes(b'chat history')
    (runtime/'google-token.bin').write_bytes(b'credentials')
    old=cache/('a'*64+'.json');old.write_text('{}');os.utime(old,(0,0))
    fresh=cache/('b'*64+'.json');fresh.write_text('{}');os.utime(fresh,(NOW.timestamp(),NOW.timestamp()))
    unknown=cache/'important.json';unknown.write_text('preserve');os.utime(unknown,(0,0))
    write_json(runtime/'usage.jsonl',{})
    logs=[{'at':(NOW-timedelta(days=100)).isoformat()},{'at':NOW.isoformat()}]
    (runtime/'usage.jsonl').write_text('\n'.join(json.dumps(line) for line in logs)+'\n',encoding='utf-8')
    return runtime,state,old,fresh,unknown

def test_cleanup_keeps_history_tokens_decisions_and_recent_records(tmp_path):
    runtime,state,old,fresh,unknown=setup(tmp_path)
    protected={p:p.read_bytes() for p in [state,runtime/'chat-history.bin',runtime/'google-token.bin',fresh,unknown]}
    result=cleanup(runtime,state,NOW)
    assert not old.exists() and result['removed_records']==2 and result['freed_bytes']>0
    assert all(p.read_bytes()==data for p,data in protected.items())
    assert len((runtime/'usage.jsonl').read_text().splitlines())==1

def test_scan_lock_blocks_cleanup_before_any_deletion(tmp_path):
    runtime,state,old,*_=setup(tmp_path)
    with run_lock(state.with_suffix('.program.lock')):
        with pytest.raises(RuntimeError):cleanup(runtime,state,NOW)
    assert old.exists()

def test_automatic_opt_in_and_once_per_day(tmp_path):
    runtime,state,old,*_=setup(tmp_path)
    assert automatic_cleanup(runtime,state,NOW) is None and old.exists()
    save_settings(runtime,{'automatic':True,'retention_days':90})
    assert automatic_cleanup(runtime,state,NOW)['removed_records']==2
    assert automatic_cleanup(runtime,state,NOW+timedelta(hours=23)) is None

def test_report_does_not_double_count_state_and_preserves_all_files(tmp_path):
    runtime,state,*_=setup(tmp_path)
    result=report(tmp_path,runtime,state)
    assert sum(row['bytes'] for row in result['rows'])==result['total_bytes']
    assert next(row for row in result['rows'] if row['id']=='state')['bytes']==state.stat().st_size
    assert settings(runtime)['automatic'] is False

@pytest.mark.parametrize('days',[0,-1,1,True,'90',999])
def test_invalid_retention_rejected(tmp_path,days):
    with pytest.raises(ValueError):save_settings(tmp_path,{'automatic':False,'retention_days':days})
