import sys
from pathlib import Path
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from preferences import preferences,validate,save_preferences
from interface_language import text
from storage import write_json,read_json
from test_behavior import CONFIG,initial

def test_language_defaults_to_chinese_and_only_supported_values_are_accepted():
    p=preferences(CONFIG);assert p['language']=='zh'
    p['language']='en';assert validate(p)['language']=='en'
    p['language']='fr'
    with pytest.raises(ValueError):validate(p)

def test_language_is_persisted_without_installing_new_schedules(tmp_path):
    path=tmp_path/'config.json';value={**CONFIG,'state_file':str(tmp_path/'state.json'),'scheduler_enabled':False}
    write_json(path,value);write_json(value['state_file'],initial())
    p=preferences(value);p['language']='en'
    save_preferences(path,p)
    assert preferences(read_json(path))['language']=='en'
    assert read_json(value['state_file'])==initial()

def test_tray_labels_and_dynamic_notifications_are_localized():
    assert text('重启邮件助手','en')=='Restart Mail Assistant'
    assert text('邮件助手 · 工作空间','en')=='Mail Assistant · Workspace'
    assert text('文献推送：3 篇相关新文献，精选 3 篇。','en')=='Literature:3 relevant new papers; featured: 3 papers.'
    assert text('重启邮件助手','zh')=='重启邮件助手'
