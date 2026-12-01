"""Explicit user actions, verified against current Google records before changing them."""
from urllib.parse import quote
from pathlib import Path

from engine import Engine, deadline_of
from classifier import message_data, validate_revalidation
from schedule import parse, utc_now
from storage import read_json, run_lock, write_json
from thread_content import thread_version
from fast_reads import parallel_map


def confirm_account(api, value):
    if api.profile().get("emailAddress", "").lower() != value["account_email"].lower():
        raise RuntimeError("Google 账号不匹配。")


def mail_gate(value):
    state = read_json(value["state_file"])
    if state.get("pending_catchup"):
        raise RuntimeError("有尚未处理的漏跑补查。请先在待确认中心选择同意补查或跳过，再读取邮件。")


def complete_task(value, api, task):
    with run_lock(Path(value["state_file"]).with_suffix(".program.lock")):
        confirm_account(api, value)
        ident, list_id = task.get("id"), task.get("list_id")
        if not ident or not list_id:
            raise RuntimeError("请选择一项 Google Tasks 任务。")
        path = f"/lists/{quote(list_id, safe='')}/tasks/{quote(ident, safe='')}"
        current = api.call("tasks", path)
        if current.get("deleted"):
            raise RuntimeError("这项任务已删除，请刷新列表。")
        if current.get("status") != "completed":
            if task.get("etag") and current.get("etag") != task["etag"]:
                raise RuntimeError("这项任务已发生变化，请刷新列表后再操作。")
            if current.get("title") != task.get("title"):
                raise RuntimeError("任务标题已发生变化，请刷新列表后再操作。")
            api.call("tasks", path, "PATCH", {"status": "completed"}, etag=current.get("etag"))
            current = api.call("tasks", path)
        if current.get("status") != "completed":
            raise RuntimeError("任务完成状态未能验证，请刷新后核对。")
        state = read_json(value["state_file"])
        for record in state.get("google_tasks", {}).get("items", {}).values():
            if record.get("task_id") == ident and record.get("list_id") == list_id:
                record["manual_completed_at"] = utc_now().isoformat()
        write_json(value["state_file"], state)
        return {"status": "complete", "notices": ["已完成任务：" + current.get("title", "") ]}


def complete_calendar_item(value, api, item):
    """Complete only an email deadline we created; retain its Calendar history."""
    from agenda import calendar_completable
    with run_lock(Path(value['state_file']).with_suffix('.program.lock')):
        confirm_account(api, value)
        state = read_json(value['state_file'])
        key, record = next(((k, r) for k, r in state.get('calendar_sync', {}).get('items', {}).items()
                            if r.get('event_id') == item.get('id') and r.get('event_id')), ('', None))
        if not record or record.get('owner') != 'program' or record.get('write_status') != 'verified':
            raise RuntimeError('仅可完成邮件助手创建并验证的截止事项。')
        path = '/calendars/primary/events/' + quote(item['id'], safe='')
        current = api.call('calendar', path)
        private = current.get('extendedProperties', {}).get('private', {})
        if not calendar_completable(current, value['account_email']) or private.get('gmailAssistantKey') != key:
            raise RuntimeError('这项日历内容不能在邮件助手中标为完成，请刷新后核对。')
        completed = private.get('gmailAssistantCompletedAt')
        alarms = current.get('reminders', {})
        if not completed or alarms.get('useDefault') or alarms.get('overrides'):
            if not item.get('etag') or current.get('etag') != item['etag'] or current.get('summary') != item.get('title'):
                raise RuntimeError('事项已在其他地方更新，请刷新后再标为完成。')
            completed = completed or utc_now().isoformat()
            api.call('calendar', path, 'PATCH', {
                'reminders': {'useDefault': False, 'overrides': []},
                'extendedProperties': {**current.get('extendedProperties', {}),
                    'private': {**private, 'gmailAssistantCompletedAt': completed}}},
                params={'sendUpdates': 'none'}, etag=current['etag'])
            current = api.call('calendar', path)
        alarms = current.get('reminders', {})
        if (current.get('extendedProperties', {}).get('private', {}).get('gmailAssistantCompletedAt') != completed
                or alarms.get('useDefault') or alarms.get('overrides')):
            raise RuntimeError('完成状态和关闭提醒尚未验证，请刷新后核对。')
        record.update(manual_completed_at=completed, action_status='completed', protected_by_user='completed')
        state['calendar_sync']['pending'] = [p for p in state['calendar_sync'].get('pending', []) if p.get('key') != key]
        write_json(value['state_file'], state)
        return {'status': 'complete', 'notices': ['已完成截止事项，后续提醒已关闭。']}


def resolve_date(value, api, model, runtime, key, deadline=None, dismiss=False, refresh=False,
                 expected_version=None, progress=None):
    progress = progress or (lambda text: None)
    with run_lock(Path(value["state_file"]).with_suffix(".program.lock")):
        state = read_json(value["state_file"])
        question = next((q for q in state.get("pending_date_questions", []) if q["key"] == key), None)
        if not question or not question.get("action"):
            raise RuntimeError("这项待确认已处理或不再可用，请刷新待确认列表。")
        if expected_version is not None and expected_version != question.get("thread_version"):
            return {"status": "needs_confirmation", "notices": ["这项提示已更新，请查看当前条目后再确认。"]}
        if dismiss:
            # Explicit dismissal is local and never reads Gmail or invokes a model.
            state.setdefault("date_resolutions", {})[key] = {"decision": "dismissed", "thread_version": question.get("thread_version"), "at": utc_now().isoformat()}
            state["pending_date_questions"] = [q for q in state["pending_date_questions"] if q["key"] != key]
            write_json(value["state_file"], state)
            return {"status": "complete", "notices": ["已忽略这个待确认事项；有新的相关邮件时才重新判断。"]}
        mail_gate(value)
        progress("正在核对这一事项的最新邮件会话")
        # Both reads must succeed before any Calendar write; neither depends on the other.
        _, latest = parallel_map(lambda read: read(), [
            lambda: confirm_account(api, value),
            lambda: api.thread(question["source"]["thread_id"])])
        messages = latest.get("messages", [])
        if (not messages or not any(m.get("id") == question["source"]["message_id"] for m in messages)
                or any(m.get("threadId") != question["source"]["thread_id"] for m in messages)):
            raise RuntimeError("这一事项的原会话未能完整读取，请稍后再核对这一事项。")
        version = thread_version(latest)
        # A Calendar confirmation checks only this conversation, never the whole mailbox.
        if version != question.get("thread_version"):
            progress("会话内容与上次核对有差异，正在核实这一事项" if str(question.get("thread_version", "")).startswith("v2:")
                     else "正在核对旧记录，校准会话版本")
            data = [message_data(m, api, with_attachments=True) for m in messages]
            result = validate_revalidation(model.revalidate_action(question["action"], data), question["action"], data)
            # Don't write against a conversation that changed during the model's response.
            if thread_version(api.thread(question["source"]["thread_id"])) != version:
                return {"status": "needs_confirmation", "notices": ["核对期间会话内容发生变化，请再点“核对这一事项”；无需完整检查。"]}
            if any(a.get("status") != "read" for m in data for a in m.get("attachments", [])):
                result = {**result, "outcome": "uncertain", "action": question["action"],
                          "reason": "会话中有附件无法读取，请查看原邮件核实后再确认日期。"}
            outcome = result["outcome"]
            question.update(thread_version=version, revalidated_at=utc_now().isoformat(),
                            revalidation={"outcome": outcome, "reason": result["reason"], "evidence_ids": result["evidence_ids"]})
            if outcome in ("completed", "cancelled"):
                # Honor cancellation of an existing program-owned event, using the same edit/deletion protections.
                # With no existing record this branch must never search for or create an event.
                if key in state.get("calendar_sync", {}).get("items", {}):
                    progress("正在核对原日历事项的完成或取消状态")
                    engine = Engine(value, lambda: api, model, runtime)
                    engine.state = state
                    engine.sync_calendar(api, {**result["action"], "source": question["source"]}, key, utc_now())
                state.setdefault("date_resolutions", {})[key] = {"decision": "dismissed", "action_status": outcome,
                    "thread_version": version, "at": utc_now().isoformat()}
                state["pending_date_questions"] = [q for q in state["pending_date_questions"] if q["key"] != key]
                write_json(value["state_file"], state)
                return {"status": "complete", "notices": ["最新会话确认这项行动已" + ("完成" if outcome == "completed" else "取消") + "，已移出待确认；未新增日历事项。"]}
            if outcome in ("changed", "uncertain"):
                updated = result["action"] if result["same_action"] else question["action"]
                updated = {**updated, "source": question["source"]}
                # Validate any proposed deadline before offering it as a new choice.
                if updated.get("deadline"):
                    try:
                        deadline_of(updated, value["timezone"])
                    except (ValueError, TypeError):
                        raise ValueError("最新期限格式未能核实，请再核对这一事项。") from None
                question.update(action=updated, question="最新会话核对：" + result["reason"] +
                    ("\n最新期限：" + updated["deadline"] if updated.get("deadline") else "") +
                    ("\n" + updated["date_question"] if updated.get("date_question") else "") + "\n请核实更新后的事项，再确认或忽略。")
                write_json(value["state_file"], state)
                return {"status": "needs_confirmation", "notices": ["这一事项的提示已更新，请在当前条目重新确认；无需完整检查。"]}
            write_json(value["state_file"], state)
        if refresh:
            question["revalidated_at"] = utc_now().isoformat()
            write_json(value["state_file"], state)
            return {"status": "complete", "notices": ["已核对这一事项，行动和日期要求未变化，可以继续确认。"]}
        action = {**question["action"], "deadline": deadline or "", "deadline_original": "用户确认：" + (deadline or ""),
                  "date_question": "", "status": "active", "timezone": value["timezone"]}
        try:
            if len(action["deadline"]) != 10:
                stamp = parse(action["deadline"])
                if not stamp or not stamp.tzinfo:
                    raise ValueError()
            if not deadline_of(action, value["timezone"]):
                raise ValueError()
        except (ValueError, TypeError):
            raise RuntimeError("请选择明确日期；具体时刻需要包含时区。") from None
        engine = Engine(value, lambda: api, model, runtime)
        engine.state = state
        progress("正在查重并同步已确认的这一项日历事项")
        engine.sync_calendar(api, action, key, utc_now(), combined_dedupe=True)
        state.setdefault("date_resolutions", {})[key] = {"decision": "confirmed", "deadline": action["deadline"],
                                                        "thread_version": version, "at": utc_now().isoformat()}
        state["pending_date_questions"] = [q for q in state["pending_date_questions"] if q["key"] != key]
        engine.save()
        return {"status": "complete", "notices": engine.notices or ["已记录你的日期确认。"]}
