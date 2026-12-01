import importlib.util,json,sys
from pathlib import Path
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from accounts import defaults,load_config,save_account
ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('installer_build',ROOT/'packaging/build_installer.py');mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)

def test_bundled_client_is_found_for_first_setup_and_each_account(tmp_path):
 (tmp_path/'google-desktop-client.json').write_text('{"installed":{}}')
 value=load_config(tmp_path/'config.json')
 assert value['account_email']=='' and value['credential_file']==str(tmp_path/'google-desktop-client.json')
 assert value['chat_reasoning_effort']=='low' and not value['cloud_sync_enabled'] and not value['scheduler_enabled']
 save_account(tmp_path/'config.json','friend@example.com')
 assert load_config(tmp_path/'config.json')['credential_file']==value['credential_file']

@pytest.mark.parametrize('document',[{'web':{'client_id':'test'}},{'installed':{'client_id':'a.apps.googleusercontent.com','refresh_token':'PRIVATE'}},{'installed':{'client_id':'bad'}}])
def test_packager_rejects_web_credentials_tokens_and_unknown_client_fields(tmp_path,document):
 p=tmp_path/'client.json';p.write_text(json.dumps(document))
 with pytest.raises(ValueError):mod.desktop_client(p)

def test_packager_accepts_only_installed_public_application_metadata(tmp_path):
 value={'installed':{'client_id':'public.apps.googleusercontent.com','client_secret':'native-public-client-value','redirect_uris':['http://localhost']}}
 p=tmp_path/'client.json';p.write_text(json.dumps(value))
 assert mod.desktop_client(p)==value

def test_installer_payload_contains_no_personal_state_or_credentials():
 from build_share import files,ASSETS
 paths=[p.relative_to(ROOT) for p in files(ROOT)]
 assert 'mail-assistant-296.ico' in ASSETS
 assert not any(p.parts[0] in ('runtime','accounts','backups','tests','packaging') for p in paths)
 assert not any(p.name in ('config.json','google-token.bin','chat-history.bin','google-desktop-client.json') for p in paths)
 assert mod.version()==__import__('desktop').VERSION
