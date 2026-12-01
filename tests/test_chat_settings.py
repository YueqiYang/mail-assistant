import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from chat_settings import cli_overrides, save, settings, validate
from classifier import Classifier
from storage import read_json, write_json


def fixture(tmp_path):
    value={'state_file':str(tmp_path/'state.json'), 'scheduler_enabled':True,
        'chat_model':'gpt-6.1-sol','chat_reasoning_effort':'medium'}
    write_json(tmp_path/'chat-models.json', {'at':'test','models':[{'id':'gpt-6.1-sol','name':'GPT-6.1 Sol',
        'efforts':['low','medium','high'],'default_effort':'low','is_default':True}]})
    return value


def test_selected_model_applies_to_scans_but_scans_keep_low_effort(tmp_path):
    value=fixture(tmp_path)
    args=cli_overrides(value,'chat')
    assert args==['--model','gpt-6.1-sol','--config','model_reasoning_effort="medium"']
    for purpose in ('classification','dedupe','literature','health'):
        assert cli_overrides(value,purpose)==['--model','gpt-6.1-sol','--config','model_reasoning_effort="low"']
    value['chat_model']='gpt-6-luna'
    assert cli_overrides(value,'classification')[1]=='gpt-6-luna'


def test_account_default_has_no_hardcoded_model_or_effort(tmp_path):
    value=fixture(tmp_path)
    value.update(chat_model='',chat_reasoning_effort='')
    for purpose in ('chat','classification','dedupe','literature'):
        assert cli_overrides(value,purpose)==[]


@pytest.mark.parametrize('model,effort', [('gpt-invented','high'),('gpt-6.1-sol','ultra'),('', 'high'),
    ('gpt-6.1-sol" --disable guard','high')])
def test_choices_require_account_catalog_support(tmp_path,model,effort):
    value=fixture(tmp_path)
    with pytest.raises(RuntimeError):
        validate(value,tmp_path,model,effort)


def test_save_reads_latest_config_preserves_scheduler_and_all_other_settings(tmp_path):
    value=fixture(tmp_path)
    path=tmp_path/'config.json'
    write_json(path,{**value,'scheduler_enabled':False,'extra':'keep'})
    save(value,tmp_path,path,'gpt-6.1-sol','high')
    result=read_json(path)
    assert result['extra']=='keep' and not result['scheduler_enabled']
    assert result['chat_reasoning_effort']=='high'
    save(result,tmp_path,path,'','')
    assert settings(read_json(path),tmp_path)['name']=='跟随账号默认模型'


def test_real_chat_invocation_passes_model_and_effort_keeps_tool_controls(tmp_path,monkeypatch):
    value=fixture(tmp_path)
    value.update(codex_executable='codex',account_email='test@example.com')
    obj=Classifier.__new__(Classifier)
    obj.config=value;obj.runtime=tmp_path/'runtime';obj.rules='rules'
    obj.logged_in=lambda:True
    calls=[]
    def run(args,**kwargs):
        calls.append(args)
        Path(args[args.index('--output-last-message')+1]).write_text('{"answer":"ok"}')
        assert b'question' in kwargs['input']
        return SimpleNamespace(returncode=0,stdout=b'')
    monkeypatch.setattr('classifier.subprocess.run',run)
    obj.ask('test',{'question':'test'},{},purpose='chat')
    assert calls[0][calls[0].index('--model')+1]=='gpt-6.1-sol'
    assert 'model_reasoning_effort="medium"' in calls[0]
    assert '--ignore-user-config' in calls[0] and '--ignore-rules' in calls[0]
    assert 'shell_tool' in calls[0] and 'web_search="disabled"' in calls[0]
