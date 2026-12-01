"""Discover model choices using the official local Codex app-server protocol."""
import json
import queue
import re
import subprocess
import threading
import time
from pathlib import Path

from storage import read_json, run_lock, write_json
from schedule import utc_now
from operation_control import checkpoint
from scan_control import hidden_startup, model_environment

EFFORT_NAMES = {"low": "轻量", "medium": "中等", "high": "高", "xhigh": "特高", "max": "最大", "ultra": "极高"}


def discover(value, runtime):
    checkpoint()
    proc = subprocess.Popen([value["codex_executable"], "app-server"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=__import__("scan_control").hidden_flags(), startupinfo=hidden_startup(), env=model_environment())
    messages = queue.Queue()
    def read():
        for line in proc.stdout:
            try:
                messages.put(json.loads(line))
            except ValueError:
                continue
        messages.put(None)
    threading.Thread(target=read, daemon=True).start()
    deadline = time.monotonic() + 30
    def send(method, params, ident=None):
        msg = {"method": method, "params": params}
        if ident is not None:
            msg["id"] = ident
        proc.stdin.write((json.dumps(msg) + "\n").encode())
        proc.stdin.flush()
    def response(ident):
        while True:
            checkpoint()
            try:
                msg = messages.get(timeout=max(.01, min(.3, deadline - time.monotonic())))
            except queue.Empty:
                if time.monotonic() >= deadline:
                    raise RuntimeError("读取模型列表超时，请稍后刷新。") from None
                continue
            if msg is None:
                raise RuntimeError("后台 Codex 没有返回模型列表。")
            if msg.get("id") == ident:
                if "error" in msg:
                    raise RuntimeError("后台 Codex 暂时无法读取模型列表，请检查登录。")
                return msg["result"]
    try:
        send("initialize", {"clientInfo": {"name": "gmail_assistant", "title": "邮件助手", "version": "2.1"}}, 1)
        response(1)
        send("initialized", {})
        choices, cursor, seen = [], None, set()
        for index in range(20):
            params = {"limit": 50, "includeHidden": False}
            if cursor:
                params["cursor"] = cursor
            send("model/list", params, index + 2)
            result = response(index + 2)
            for item in result.get("data", []):
                model = item.get("model", item.get("id", ""))
                efforts = [e["reasoningEffort"] for e in item.get("supportedReasoningEfforts", [])
                           if e.get("reasoningEffort") in EFFORT_NAMES]
                if not item.get("hidden") and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,100}", model) and model not in seen:
                    choices.append({"id": model, "name": item.get("displayName") or model,
                        "efforts": efforts, "default_effort": item.get("defaultReasoningEffort", ""),
                        "is_default": bool(item.get("isDefault"))})
                    seen.add(model)
            cursor = result.get("nextCursor")
            if not cursor:
                break
        else:
            raise RuntimeError("模型列表分页未完成，请重试。")
        if not choices:
            raise RuntimeError("已登录账号未返回可用模型。")
        catalog = {"models": choices, "at": utc_now().isoformat()}
        checkpoint()
        write_json(Path(runtime) / "chat-models.json", catalog)
        return catalog
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        for stream in (proc.stdin, proc.stdout):
            stream.close()


def settings(value, runtime):
    path = Path(runtime) / "chat-models.json"
    catalog = read_json(path) if path.exists() else {"models": [], "at": None}
    model = value.get("chat_model", "")
    effort = value.get("chat_reasoning_effort", "")
    choice = next((m for m in catalog["models"] if m["id"] == model), None)
    return {"model": model, "effort": effort, "name": choice["name"] if choice else (model or "跟随账号默认模型"),
        "default_model": "", "default_effort": "",
        "effort_names": EFFORT_NAMES, "models": catalog["models"], "catalog_at": catalog["at"]}


def validate(value, runtime, model, effort):
    if not isinstance(model, str) or not isinstance(effort, str):
        raise RuntimeError("请选择有效的模型和推理强度。")
    if not model and not effort:
        return
    choice = next((m for m in settings(value, runtime)["models"] if m["id"] == model), None)
    if not choice or effort not in choice["efforts"]:
        raise RuntimeError("这个模型或推理强度未在账号的可用列表中，请先刷新模型列表。")


def save(value, runtime, config_path, model, effort):
    validate(value, runtime, model, effort)
    with run_lock(Path(value["state_file"]).with_suffix(".program.lock")):
        current = read_json(config_path)
        current.update(chat_model=model, chat_reasoning_effort=effort)
        write_json(config_path, current)
    return settings(current, runtime)


def cli_overrides(value, purpose):
    model = value.get("chat_model", "")
    if not model:
        # Let the official CLI resolve its account default. Never guess a Free-tier model.
        return []
    effort = (value.get("chat_reasoning_effort") if purpose == "chat" else None) or "low"
    if not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,100}", model) or effort not in EFFORT_NAMES:
        raise RuntimeError("聊天模型设置无效，请重新选择。")
    return ["--model", model, "--config", "model_reasoning_effort=" + json.dumps(effort)]


def model_failure_message(raw):
    """Map known provider errors without echoing prompts, tokens or raw stderr."""
    text = raw.decode('utf-8', errors='replace').casefold() if isinstance(raw, bytes) else str(raw).casefold()
    if any(code in text for code in ('usage_limit_reached', 'insufficient_quota', 'exceeded your current quota', 'usage limit reached')):
        return '模型账号当前额度已用尽，请等待额度恢复或查看账号套餐；补查不会增加可用额度，已保存进度会保留。'
    if any(code in text for code in ('model_not_found', 'model_not_supported', 'unsupported_model', 'not supported when using codex', 'not available for your plan')):
        return '当前模型或调用通道不在账号权限内。请刷新模型列表并选择“跟随账号默认模型”；自动模式仍失败时需核对套餐是否支持 CLI 调用。'
    if any(code in text for code in ('invalid_grant', 'token_expired', 'authentication token has expired', 'unauthorized')):
        return '模型登录已失效，请在设置中重新登录 Codex；无需重新授权 Google。'
    return '智能判断未完成，请检查后台 Codex 登录、模型权限或用量后重试。'
