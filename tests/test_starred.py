import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from starred import catalog, remove
from storage import read_json, write_json
from engine import Engine
from test_behavior import CONFIG, FakeGoogle, FakeModel, initial, message


class StarsAPI(FakeGoogle):
    def __init__(self, fail=False):
        values=[message('m1',['INBOX','UNREAD','STARRED']),message('m2',['STARRED']),message('m3',['INBOX'])]
        super().__init__(values)
        self.fail=fail;self.writes=[]
        self.messages[0]['snippet']='A short &amp; useful email preview.'
        self.params=[]
    def pages(self,service,path,collection,params):
        self.params.append(params)
        yield {'id':'m1'}
        yield {'id':'m2'}
        yield {'id':'m1'}
        yield {'id':'m3'}  # Concurrent external unstar while listing.
    def call(self,service,path,method='GET',body=None,params=None,**kwargs):
        if method=='POST':
            self.writes.append((path,body))
            if self.fail:
                raise RuntimeError('unknown outcome')
            ident=path.split('/')[2]
            self.labels[ident].remove('STARRED')
            return {}
        ident=path.split('/')[2]
        item=copy.deepcopy(next(m for m in self.messages if m['id']==ident))
        item['labelIds']=self.labels[ident]
        return item


def setup(tmp_path,api=None):
    value={**CONFIG,'state_file':str(tmp_path/'state.json')}
    state=initial()
    write_json(value['state_file'],state)
    return value,state,api or StarsAPI()


def test_catalog_all_stars_includes_archived_read_mail_and_retains_labels(tmp_path):
    value,state,api=setup(tmp_path)
    before=copy.deepcopy(api.labels)
    result=catalog(value,api)
    assert len(result['items'])==2
    assert result['items'][0]['preview']=='A short & useful email preview.'
    assert api.params[0]['labelIds']==['STARRED']
    assert api.labels==before and not api.writes
    assert 'preview' not in read_json(value['state_file'])


def test_unstar_removes_only_selected_system_label_and_prevents_automatic_readd(tmp_path):
    value,state,api=setup(tmp_path)
    selected=catalog(value,api)['items'][0]
    assert remove(value,api,selected)['status']=='complete'
    assert api.writes==[('/messages/m1/modify',{'removeLabelIds':['STARRED']})]
    assert api.labels['m1']==['INBOX','UNREAD']
    state=read_json(value['state_file'])
    assert state['star_check']['decisions']['m1']['suppressed_by_user']
    assert state['star_check']['manual_removals']['m1']['status']=='verified'
    obj=Engine(value,lambda:api,FakeModel(),tmp_path/'runtime');obj.state=state
    msg=api.call('gmail','/messages/m1')
    obj.process_stars(api,[msg],{'m1':{'needs_reply':True,'reason':'Question'}})
    assert api.stars==[]


def test_failed_removal_keeps_protection_without_claiming_success(tmp_path):
    value,state,api=setup(tmp_path,StarsAPI(fail=True))
    selected=catalog(value,api)['items'][0]
    with pytest.raises(RuntimeError,match='尚未确认成功'):
        remove(value,api,selected)
    state=read_json(value['state_file'])
    assert state['star_check']['manual_removals']['m1']['status']=='unverified'
    assert state['star_check']['decisions']['m1']['suppressed_by_user']
    assert 'STARRED' in api.labels['m1']


def test_removed_elsewhere_is_verified_without_redundant_write(tmp_path):
    value,state,api=setup(tmp_path)
    selected=catalog(value,api)['items'][0]
    api.labels['m1'].remove('STARRED')
    assert remove(value,api,selected)['status']=='complete'
    assert not api.writes


def test_catchup_gate_still_blocks_starred_reads_and_removal(tmp_path):
    value,state,api=setup(tmp_path)
    selected=catalog(value,api)['items'][0]
    state['pending_catchup']={'status':'awaiting_confirmation'}
    write_json(value['state_file'],state)
    before=api.reads
    with pytest.raises(RuntimeError,match='漏跑补查'):
        catalog(value,api)
    with pytest.raises(RuntimeError,match='漏跑补查'):
        remove(value,api,selected)
    assert api.reads==before and not api.writes


def test_account_or_selected_message_mismatch_never_mutates(tmp_path):
    value,state,api=setup(tmp_path)
    selected=catalog(value,api)['items'][0]
    with pytest.raises(RuntimeError,match='变化'):
        remove(value,api,{**selected,'subject':'another subject'})
    api.profile=lambda:{'emailAddress':'wrong@example.com'}
    with pytest.raises(RuntimeError,match='账号不匹配'):
        remove(value,api,selected)
    assert not api.writes
