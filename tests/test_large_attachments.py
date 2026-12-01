import base64,io,json,sys,zipfile
from pathlib import Path
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from classifier import attachment_text,AttachmentPreview,message_data,Classifier,MAX_MODEL_INPUT_CHARS
from test_workspace import model
from test_behavior import message,engine,FakeModel,NOW
from test_cloud_sync import Drive
from storage import read_json

NS='http://schemas.openxmlformats.org/spreadsheetml/2006/main'
def workbook(cells):
 b=io.BytesIO()
 with zipfile.ZipFile(b,'w') as z:
  z.writestr('xl/sharedStrings.xml',f'<sst xmlns="{NS}"><si><t>Submit by October 20</t></si><si><r><t>Research </t></r><r><t>data</t></r></si></sst>')
  z.writestr('xl/worksheets/sheet1.xml',f'<worksheet xmlns="{NS}"><sheetData><row>{cells}</row></sheetData></worksheet>')
 return b.getvalue()

def test_xlsx_resolves_strings_and_retains_cell_addresses_and_numbers():
 text=attachment_text(workbook('<c r="A1" t="s"><v>0</v></c><c r="B1"><v>42</v></c><c r="C1" t="inlineStr"><is><t>Owner</t></is></c>'),'test.xlsx')
 assert text=='sheet1!A1: Submit by October 20\nsheet1!B1: 42\nsheet1!C1: Owner'

def test_large_numeric_xlsx_keeps_all_text_and_marks_numeric_content_partial():
 data=workbook('<c r="A1" t="s"><v>0</v></c>'+''.join(f'<c r="B{i}"><v>1234567890123456</v></c>' for i in range(50000))+'<c r="C50001" t="s"><v>1</v></c>')
 with pytest.raises(AttachmentPreview) as info:attachment_text(data,'test.xlsx')
 assert 'Submit by October 20' in info.value.text and 'Research data' in info.value.text
 msg=message();msg['payload']={'mimeType':'multipart/mixed','parts':[{'filename':'test.xlsx','mimeType':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet','body':{'data':base64.urlsafe_b64encode(data).decode()}}]}
 record=message_data(msg,with_attachments=True)['attachments'][0]
 assert record['status']=='partial' and len(record['text'])<1000 and '完整数值' in record['reason']
 assert data not in str(record).encode()

def test_large_text_attachment_is_explicitly_unavailable_not_silently_cut():
 msg=message();msg['payload']={'mimeType':'multipart/mixed','parts':[{'filename':'large.txt','mimeType':'text/plain','body':{'data':base64.urlsafe_b64encode(b'x'*1200000).decode()}}]}
 a=message_data(msg,with_attachments=True)['attachments'][0]
 assert a['status']=='unavailable' and 'text' not in a

def test_oversized_prompt_never_launches_model_or_logs_mail(tmp_path,monkeypatch):
 import classifier
 obj=model(tmp_path);obj.logged_in=lambda:True;obj.config={**obj.config,'codex_executable':'test.exe'}
 monkeypatch.setattr(classifier.subprocess,'run',lambda *a,**k:pytest.fail('Oversized input must not reach CLI'))
 with pytest.raises(RuntimeError,match='内容过长'):Classifier.ask(obj,'Test',{'private':'z'*MAX_MODEL_INPUT_CHARS},{})
 assert not list(obj.runtime.glob('classification-*'))
 assert not (obj.runtime/'usage.jsonl').exists()

def test_model_failure_and_successful_final_drive_sync_are_reported_separately(tmp_path):
 class Judge(FakeModel):
  def classify_many(self,*a):raise RuntimeError('Test model failure')
 api=Drive({});api.messages=[message()]
 obj,_=engine(tmp_path,api=api,model=Judge());obj.config['cloud_sync_enabled']=True
 labels=[];obj.progress=labels.append
 result=obj.run(manual=True,now=NOW)
 assert result['status']=='failed' and result['error']=='Test model failure'
 assert result['failed_stage']=='邮件智能识别'
 assert read_json(obj.runtime/'cloud-sync-status.json')['status']=='complete'
 assert read_json(obj.state_path)['pending_catchup']['failure']['stage']=='邮件智能识别'
 assert labels[-1]=='邮件智能识别未完成：Test model failure'
