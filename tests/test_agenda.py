import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agenda import period_bounds, read_agenda
from google_api import Google
from schedule import parse

CONFIG = {"account_email": "test@example.com", "timezone": "Asia/Shanghai"}
NOW = parse("2026-10-07T12:00:00+08:00")


class ReadOnlyGoogle:
    def __init__(self, events=None, lists=None, tasks=None):
        self.calendar = events or []
        self.lists = lists or [{"id": "default", "title": "我的任务"}]
        self.task_items = tasks or {}
        self.calls = []

    def profile(self):
        self.calls.append("profile")
        return {"emailAddress": "test@example.com"}

    def events(self, start, end):
        self.calls.append(("calendar", start, end))
        if isinstance(self.calendar, Exception):
            raise self.calendar
        return self.calendar

    def pages(self, service, path, **kwargs):
        self.calls.append((service, path))
        assert service == "tasks" and path == "/users/@me/lists"
        return iter(self.lists)

    def tasks(self, ident):
        self.calls.append(("tasks", ident))
        items = self.task_items.get(ident, [])
        if isinstance(items, Exception):
            raise items
        return items


def test_week_is_monday_to_sunday_and_uses_shanghai_date():
    start, end = period_bounds("week", parse("2026-10-04T17:30:00Z"))
    assert start.isoformat() == "2026-10-05T00:00:00+08:00"
    assert end.isoformat() == "2026-10-12T00:00:00+08:00"


@pytest.mark.parametrize("now, end", [("2026-12-20T12:00:00+08:00", "2027-01-01"),
                                     ("2028-02-29T12:00:00+08:00", "2028-03-01")])
def test_month_handles_year_rollover_and_leap_year(now, end):
    start, finish = period_bounds("month", parse(now))
    assert start.day == 1
    assert finish.date().isoformat() == end


def test_all_lists_include_undated_tasks_and_exclude_completed_deleted_or_other_dates():
    api = ReadOnlyGoogle(lists=[{"id": "default", "title": "我的任务"}, {"id": "work", "title": "研究"}], tasks={
        "default": [{"title": "无日期行动"}, {"title": "已完成", "status": "completed"},
                    {"title": "已删除", "deleted": True}, {"title": "已隐藏", "hidden": True},
                    {"title": "周一边界", "due": "2026-10-05T00:00:00Z"},
                    {"title": "周日晚的日期", "due": "2026-10-11T23:00:00Z"},
                    {"title": "下周", "due": "2026-10-12T00:00:00Z"}],
        "work": [{"title": "另一列表的行动"}],
    })
    result = read_agenda(CONFIG, "week", api, NOW)
    assert [item["title"] for item in result["dated"]] == ["周一边界", "周日晚的日期"]
    assert [item["title"] for item in result["undated"]] == ["无日期行动", "另一列表的行动"]
    assert result["undated"][1]["source"] == "Tasks · 研究"
    assert not result["errors"]
    assert result["start"] == "2026-10-05" and result["end"] == "2026-10-11"


def test_calendar_boundaries_cross_day_timezone_and_cancelled_events():
    def all_day(title, start, end, **extra):
        return {"summary": title, "start": {"date": start}, "end": {"date": end}, **extra}
    api = ReadOnlyGoogle(events=[
        all_day("跨周活动", "2026-10-04", "2026-10-07"),
        all_day("周一前结束", "2026-10-04", "2026-10-05"),
        all_day("下周开始", "2026-10-12", "2026-10-13"),
        all_day("已取消", "2026-10-07", "2026-10-08", status="cancelled"),
        all_day("已拒绝", "2026-10-07", "2026-10-08", attendees=[{"self": True, "responseStatus": "declined"}]),
        {"summary": "换算到北京时间", "start": {"dateTime": "2026-10-04T17:00:00Z"},
         "end": {"dateTime": "2026-10-04T17:15:00Z"}},
    ])
    result = read_agenda(CONFIG, "week", api, NOW)
    assert [item["title"] for item in result["dated"]] == ["跨周活动", "换算到北京时间"]
    assert result["dated"][1]["when"] == "10月05日 01:00"
    assert api.calls[1][1].isoformat() == "2026-10-05T00:00:00+08:00"


def test_one_failed_branch_or_list_retains_independent_results():
    api = ReadOnlyGoogle(events=RuntimeError("Calendar offline"),
                         lists=[{"id": "bad", "title": "失败列表"}, {"id": "good", "title": "可用列表"}],
                         tasks={"bad": RuntimeError("Tasks offline"), "good": [{"title": "仍然显示"}]})
    result = read_agenda(CONFIG, "month", api, NOW)
    assert result["undated"][0]["title"] == "仍然显示"
    assert len(result["errors"]) == 2
    assert "主日历" in result["errors"][0] and "失败列表" in result["errors"][1]


def test_wrong_account_stops_before_calendar_or_tasks_reads():
    api = ReadOnlyGoogle()
    with pytest.raises(RuntimeError, match="账号不匹配"):
        read_agenda({**CONFIG, "account_email": "another@example.com"}, "week", api, NOW)
    assert api.calls == ["profile"]


def test_google_list_pagination_reads_later_task_lists_and_task_pages():
    api = object.__new__(Google)
    calls = []
    def call(service, path, **kwargs):
        assert "method" not in kwargs and "body" not in kwargs
        calls.append((service, path, kwargs.get("params", {}).get("pageToken")))
        if service == "gmail":
            return {"emailAddress": CONFIG["account_email"]}
        if service == "calendar":
            return {"items": []}
        if path == "/users/@me/lists":
            return {"items": [{"id": "second", "title": "第二列表"}]} if kwargs["params"].get("pageToken") else {
                "items": [{"id": "first", "title": "第一列表"}], "nextPageToken": "next-list"}
        if path == "/lists/first/tasks":
            return {"items": [{"title": "后页未定日期任务"}]} if kwargs["params"].get("pageToken") else {
                "items": [], "nextPageToken": "next-task"}
        if path == "/lists/second/tasks":
            return {"items": [{"title": "第二列表任务"}]}
        raise AssertionError(path)
    api.call = call
    result = read_agenda(CONFIG, "week", api, NOW)
    assert [item["title"] for item in result["undated"]] == ["后页未定日期任务", "第二列表任务"]
    assert ("tasks", "/users/@me/lists", "next-list") in calls
    assert ("tasks", "/lists/first/tasks", "next-task") in calls
