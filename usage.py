"""Body-free usage counters from official Codex JSON events, never estimated quota."""
import json
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from schedule import utc_now
from storage import run_lock


def usage_from_events(raw):
    usage = None
    for line in raw.decode("utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
            usage = {key: event["usage"][key] for key in (
                "input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")
                if isinstance(event["usage"].get(key), int) and event["usage"][key] >= 0}
    return usage


def record_usage(runtime, purpose, usage=None, messages=0, cache_hits=0, status="complete",
                 duration_seconds=None, login_seconds=None, input_chars=None):
    path = Path(runtime) / "usage.jsonl"
    entry = {"at": utc_now().isoformat(), "purpose": purpose, "status": status,
             "messages": messages, "cache_hits": cache_hits, "usage": usage}
    if duration_seconds is not None:
        entry["model_seconds"] = round(duration_seconds, 3)
    if login_seconds is not None:
        entry["login_seconds"] = round(login_seconds, 3)
    if input_chars is not None:
        entry["input_chars"] = input_chars
    for attempt in range(20):
        try:
            with run_lock(path.with_suffix(".lock")):
                with path.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
            return
        except RuntimeError:
            time.sleep(0.05)
    # Telemetry must never invalidate an otherwise verified synchronization.


def usage_summary(runtime, now=None):
    now = now or utc_now()
    day = now.astimezone(ZoneInfo("Asia/Shanghai")).date()
    result = {"calls": 0, "messages": 0, "cache_hits": 0, "input_tokens": 0,
              "cached_input_tokens": 0, "output_tokens": 0, "unknown_usage_calls": 0}
    path = Path(runtime) / "usage.jsonl"
    if not path.exists():
        return result
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
            if __import__("datetime").datetime.fromisoformat(entry["at"]).astimezone(ZoneInfo("Asia/Shanghai")).date() != day:
                continue
        except (ValueError, KeyError):
            continue
        result["messages"] += entry.get("messages", 0)
        result["cache_hits"] += entry.get("cache_hits", 0)
        if entry["purpose"] == "cache":
            continue
        result["calls"] += 1
        usage = entry.get("usage")
        if not usage:
            result["unknown_usage_calls"] += 1
        else:
            for key in ("input_tokens", "cached_input_tokens", "output_tokens"):
                result[key] += usage.get(key, 0)
    return result
