import copy
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import desktop
from desktop import Desktop
from schedule import parse
from storage import write_json
from work_hints import work_hints

NOW = parse("2026-10-09T12:00:00+08:00")


def calendar(raw_deadline, **changes):
    return {"write_status": "verified", "verified_at": NOW.isoformat(), "deadline": raw_deadline,
            "action": {"title": "核对墙报提交内容", "status": "active", "context": "原通知要求提交墙报。"},
            "source": {"gmail_url": "https://mail.google.com/mail/u/0/#all/test", "subject": "会议通知"}, **changes}


def test_hints_use_shanghai_dates_keep_all_day_today_and_label_overdue_as_unverified():
    state = {"calendar_sync": {"items": {"today": calendar("2026-10-09"), "past": calendar("2026-10-08"),
        "utc": calendar("2026-10-09T07:00:00Z"), "distant": calendar("2026-10-30")}}}
    before = copy.deepcopy(state)
    hints = work_hints(state, NOW)
    assert {hint["id"] for hint in hints} == {"deadline:today", "deadline:utc", "overdue:past"}
    assert hints[0]["kind"] == "overdue" and "需核实是否已完成" in hints[0]["subtitle"]
    assert "15:00" in next(h for h in hints if h["id"] == "deadline:utc")["subtitle"]
    assert state == before


@pytest.mark.parametrize("changes", [{"protected_by_user": "modified"}, {"protected_by_user": "deleted"},
    {"write_status": "attempted"}, {"action": {"title": "已取消", "status": "cancelled"}}, {"deadline": "ambiguous"}])
def test_changed_deleted_cancelled_or_unverified_events_are_not_promoted(changes):
    assert not work_hints({"calendar_sync": {"items": {"x": calendar("2026-10-10", **changes)}}}, NOW)


def test_date_question_has_no_invented_due_and_manual_task_completion_is_respected():
    task = {"verified_at": NOW.isoformat(), "action": {"title": "整理应激实验转运影响", "deadline": ""}}
    state = {"pending_date_questions": [{"key": "q", "action": {"title": "异常情况反馈", "date_question": "实际收到小鼠的日期是什么？"},
              "question": "实际收到小鼠的日期是什么？"}],
             "google_tasks": {"items": {"todo": task, "complete": {**task, "manual_completed_at": NOW.isoformat()},
              "deleted": {**task, "protected_by_user": "deleted"}}}}
    hints = work_hints(state, NOW)
    assert [hint["id"] for hint in hints] == ["question:q", "task:todo"]
    assert hints[0]["deadline"] == "" and "实际收到" in hints[0]["question"]
    assert "不要虚构截止日期" in hints[1]["prompt"]


def test_context_load_rederives_server_record_ignores_client_text_and_uses_no_google_or_model(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    write_json(path, {"calendar_sync": {"items": {"one": calendar("2026-10-10")}}})
    monkeypatch.setattr(desktop, "work_hints", lambda state: work_hints(state, NOW))
    value = {"state_file": str(path)}
    app = Desktop.__new__(Desktop)
    app.config_loader = lambda: value
    app.model = SimpleNamespace(config=value)
    app.chat = SimpleNamespace(lock=threading.Lock(), context={})
    result = app.operation("hint_context", {"id": "deadline:one", "title": "FORGED"}, "job")
    assert result["status"] == "complete"
    assert app.chat.context["work_item"]["title"] == "核对墙报提交内容"
    assert "未重新读取" in app.chat.context["work_item"]["basis"]
    with pytest.raises(RuntimeError, match="已变化"):
        app.operation("hint_context", {"id": "forged-id"}, "job")


def test_hint_count_is_bounded_and_empty_state_is_supported():
    assert not work_hints({}, NOW)
    state = {"calendar_sync": {"items": {str(i): calendar("2026-10-10") for i in range(20)}}}
    assert len(work_hints(state, NOW)) == 6
