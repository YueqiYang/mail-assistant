"""Small, source-grounded work prompts from local verified synchronization records."""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from schedule import parse, utc_now


def work_hints(state, now=None, limit=6):
    now = (now or utc_now()).astimezone(ZoneInfo("Asia/Shanghai"))
    today, cards = now.date(), []

    def add(kind, key, title, subtitle, prompt, action, source, rank, at="", verified=""):
        if not isinstance(title, str) or not title.strip():
            return
        cards.append({"id": kind + ":" + str(key), "kind": kind, "title": title[:250],
                      "subtitle": subtitle[:350], "prompt": prompt[:1500], "deadline": at,
                      "details": str(action.get("context", ""))[:1000],
                      "question": str(action.get("date_question", ""))[:500],
                      "gmail_url": source.get("gmail_url", ""), "subject": str(source.get("subject", ""))[:250],
                      "verified_at": verified, "read_at": now.isoformat(),
                      "page": "confirm" if kind == "question" else "overdue" if kind == "overdue" else "todos",
                      "_rank": rank})

    for question in state.get("pending_date_questions", []):
        action = question.get("action", {})
        if action.get("status") in ("completed", "cancelled"):
            continue
        title = action.get("title", "")
        reason = question.get("question") or action.get("date_question") or "日期或行动需要核实。"
        add("question", question.get("key", ""), title, "待你确认：" + reason,
            "帮我核实“" + title + "”需要确认什么，并列出下一步。不要猜测日期。",
            {**action, "date_question": reason}, question.get("source", {}), (1, "", title))

    for key, record in state.get("calendar_sync", {}).get("items", {}).items():
        action = record.get("action", {})
        if (record.get("write_status") != "verified" or record.get("protected_by_user")
                or record.get("action_status", action.get("status")) in ("completed", "cancelled")):
            continue
        raw = record.get("deadline") or action.get("deadline", "")
        try:
            all_day = len(raw) == 10
            due = datetime.combine(datetime.fromisoformat(raw).date(), time.min, now.tzinfo) if all_day else parse(raw)
            if not due or due.tzinfo is None:
                continue
            due = due.astimezone(now.tzinfo)
        except (ValueError, TypeError):
            continue
        late = due.date() < today if all_day else due < now
        if due.date() > today + timedelta(days=7) or due.date() < today - timedelta(days=14):
            continue
        title = action.get("title", "")
        date_text = due.strftime("%m月%d日" if all_day else "%m月%d日 %H:%M")
        subtitle = ("已过期 · " + date_text + "，需核实是否已完成。" if late else date_text + "截止，提前核对要提交或处理的内容。")
        prompt = ("帮我核实“" + title + "”是否还需要处理，并列出下一步。" if late else
                  "帮我梳理“" + title + "”在截止前需要完成哪些步骤。")
        add("overdue" if late else "deadline", key, title, subtitle, prompt, action,
            record.get("source") or action.get("source", {}), (0 if late else 2, due.isoformat(), title),
            raw, record.get("verified_at", ""))

    for key, record in state.get("google_tasks", {}).get("items", {}).items():
        action = record.get("action", {})
        if (not record.get("verified_at") or record.get("protected_by_user") or record.get("manual_completed_at")
                or record.get("manual_deleted_at") or record.get("deleted")
                or record.get("status") == "completed" or action.get("status") in ("completed", "cancelled")
                or action.get("deadline")):
            continue
        title = action.get("title", "")
        add("task", key, title, "未定日期的行动 · 讨论优先级和下一步。",
            "帮我梳理“" + title + "”的下一步，并建议处理优先级。不要虚构截止日期。", action,
            record.get("source") or action.get("source", {}), (3, "", title), verified=record["verified_at"])

    cards.sort(key=lambda card: card["_rank"])
    result = []
    for card in cards[:limit]:
        card.pop("_rank")
        result.append(card)
    return result
