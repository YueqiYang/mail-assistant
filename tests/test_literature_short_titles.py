import sys
from pathlib import Path
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from literature import analyze
from storage import read_json,write_json
from test_literature import mail,newsletter,ResearchModel,configured,NOW,URL,TITLE
from test_behavior import FakeGoogle
from engine import Engine

class ShortTitleModel(ResearchModel):
 def __init__(self,title,link_id=None):super().__init__();self.title=title;self.link_id=link_id
 def ask(self,*args,**kwargs):
  out=super().ask(*args,**kwargs);out['articles'][0].update(title=self.title)
  if self.link_id is not None:out['articles'][0]['link_id']=self.link_id
  return out

@pytest.mark.parametrize('title',['ATP','DNA','AI','受体'])
def test_short_title_is_accepted_only_when_literal_article_anchor_confirms_it(title):
 source=newsletter(mail(title=title,html=True))
 selected=analyze(ShortTitleModel(title),source)
 assert selected[0]['title']==title and selected[0]['article_url']==URL

@pytest.mark.parametrize('title',['PDF','HTML','Save','Cite','Full text','[CITATION]','--'])
def test_short_navigation_or_empty_normalized_text_is_not_a_paper(title):
 with pytest.raises(ValueError):analyze(ShortTitleModel(title),newsletter(mail(title=title,html=True)))

def test_short_title_cannot_be_guessed_from_substring_context_or_mail_only():
 source=newsletter(mail(title=TITLE,html=True))
 source['body']+='\nATP'
 for link in source['links']:link['context']=source['body']
 for ident in ('0','mail_only','unknown'):
  with pytest.raises(ValueError):analyze(ShortTitleModel('ATP',ident),source)

def test_retry_replaces_stale_star_error_with_current_literature_error_and_preserves_completed_branches(tmp_path):
 cfg,state=configured(tmp_path)
 state['pending_catchup']={'status':'awaiting_confirmation','branches':['literature'],
  'ranges':{'literature':{'from':state['literature']['enabled_at'],'to':NOW.isoformat()}},
  'completed_branches':['star_check','daily_scan'],'failure':{'stage':'邮件星标验证','error':'OLD ERROR'}}
 write_json(cfg['state_file'],state)
 judge=ResearchModel(fail=True);obj=Engine(cfg,lambda:FakeGoogle([mail()]),judge,tmp_path/'runtime')
 result=obj.run(approve=True,now=NOW)
 saved=read_json(cfg['state_file']);pending=saved['pending_catchup']
 assert result['status']=='partial' and result['failed_stage']=='研究文献筛选'
 assert result['error']=='Test model temporarily unavailable'
 assert pending['failure']['branches']==['literature'] and pending['failure']['stage']=='研究文献筛选'
 assert pending['completed_branches']==['star_check','daily_scan'] and not judge.calls
 assert saved['background_program']['last_scan_failure']==pending['failure']
 judge.fail=False
 assert obj.run(approve=True,now=NOW)['status']=='complete'
 saved=read_json(cfg['state_file'])
 assert saved['pending_catchup'] is None and 'last_scan_failure' not in saved['background_program']
