"""Stable content identity, excluding Gmail's changing attachment fetch handles."""
import hashlib
import json


def stable_payload(value):
    if isinstance(value, list):
        return [stable_payload(item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {key: stable_payload(item) for key, item in value.items() if key != "attachmentId"}
    if isinstance(result.get("headers"), list):
        # Header order/capitalization is transport representation, not a new message.
        result["headers"] = sorted([
            {"name": str(h.get("name", "")).casefold(), "value": h.get("value", "")}
            for h in result["headers"]], key=lambda h: (h["name"], h["value"]))
    return result


def thread_version(thread):
    # Keep message IDs, timestamps, text, filenames, MIME structure and attachment sizes.
    # The opaque attachmentId is used for retrieval only, never for content comparison.
    messages = [{"id": m.get("id"), "internalDate": str(m.get("internalDate", "")),
                 "payload": stable_payload(m.get("payload"))} for m in thread.get("messages", [])]
    messages.sort(key=lambda m: (m["internalDate"], m["id"] or ""))
    raw = json.dumps(messages, sort_keys=True, ensure_ascii=False).encode()
    return "v2:" + hashlib.sha256(raw).hexdigest()
