"""Current starred Gmail messages and explicitly selected manual removals."""
import html
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

from maintenance import confirm_account, mail_gate
from schedule import utc_now
from storage import read_json, run_lock, write_json


def catalog(value, api, progress=lambda _: None):
    # Serialize the gate and read with a scheduled scan to avoid crossing a new catchup gate.
    with run_lock(Path(value["state_file"]).with_suffix(".program.lock")):
        mail_gate(value)
        confirm_account(api, value)
        state = read_json(value["state_file"])
        decisions = state["star_check"].get("decisions", {})
        items, seen = [], set()
        for ref in api.pages("gmail", "/messages", "messages", {
                "labelIds": ["STARRED"], "maxResults": 100, "includeSpamTrash": "false", "q": "-in:drafts"}):
            ident = ref["id"]
            if ident in seen:
                continue
            seen.add(ident)
            progress(f"读取星标邮件 · 已检查 {len(seen)} 封")
            msg = api.call("gmail", "/messages/" + ident, params={"format": "metadata",
                "metadataHeaders": ["From", "Subject", "Date"]})
            labels = msg.get("labelIds", [])
            if "STARRED" not in labels or any(x in labels for x in ("SPAM", "TRASH", "DRAFT")):
                continue
            headers = {h["name"].lower(): h["value"] for h in msg.get("payload", {}).get("headers", [])}
            previous = decisions.get(ident, {})
            items.append({"id": ident, "thread_id": msg["threadId"], "subject": headers.get("subject") or "（无主题）",
                "from": headers.get("from", ""), "received_at": datetime.fromtimestamp(
                    int(msg["internalDate"]) / 1000, timezone.utc).isoformat(),
                "preview": re.sub(r"\s+", " ", html.unescape(msg.get("snippet", ""))).strip()[:180],
                "auto_starred": bool(previous.get("auto_starred")),
                "reason": previous.get("reason", "")[:220] if previous.get("auto_starred") else "",
                "gmail_url": "https://mail.google.com/mail/u/?" + urlencode({"authuser": value["account_email"]}) + "#all/" + msg["threadId"]})
        return {"items": sorted(items, key=lambda m: m["received_at"], reverse=True), "read_at": utc_now().isoformat()}


def remove(value, api, selected):
    ident = selected.get("id")
    if not isinstance(ident, str) or not re.fullmatch(r"[a-zA-Z0-9]{1,128}", ident):
        raise RuntimeError("请选择列表中的一封星标邮件。")
    with run_lock(Path(value["state_file"]).with_suffix(".program.lock")):
        mail_gate(value)
        confirm_account(api, value)
        current = api.call("gmail", "/messages/" + ident, params={"format": "metadata", "metadataHeaders": ["Subject"]})
        headers = {h["name"].lower(): h["value"] for h in current.get("payload", {}).get("headers", [])}
        if current.get("threadId") != selected.get("thread_id") or (headers.get("subject") or "（无主题）") != selected.get("subject"):
            raise RuntimeError("所选邮件已发生变化，请刷新星标列表。")
        state = read_json(value["state_file"])
        stars = state["star_check"]
        now = utc_now().isoformat()
        previous = stars.setdefault("decisions", {}).setdefault(ident, {"thread_id": current["threadId"],
            "decided_at": now, "decision": "user_removed_star", "auto_starred": False})
        # Persist cancellation protection before the API call, including an uncertain outcome.
        previous.update(suppressed_by_user=True, manual_unstar_requested_at=now)
        stars.setdefault("pending_write_attempts", {}).pop(ident, None)
        removals = stars.setdefault("manual_removals", {})
        removals[ident] = {"requested_at": now, "status": "pending"}
        write_json(value["state_file"], state)
        try:
            if "STARRED" in current.get("labelIds", []):
                api.call("gmail", "/messages/" + ident + "/modify", "POST", {"removeLabelIds": ["STARRED"]})
            if "STARRED" in api.message_labels(ident):
                raise RuntimeError("取消星标未能验证，请刷新列表核对后再试。")
            verified = utc_now().isoformat()
            previous["manual_unstar_verified_at"] = verified
            removals[ident].update(status="verified", verified_at=verified)
            write_json(value["state_file"], state)
            return {"status": "complete", "id": ident}
        except Exception:
            removals[ident]["status"] = "unverified"
            write_json(value["state_file"], state)
            raise RuntimeError("取消星标尚未确认成功，请刷新列表核对；程序已保留不再自动加星的决定。") from None
