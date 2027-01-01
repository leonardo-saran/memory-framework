"""Harness payload and JSON/JSONL transcript parsing helpers."""

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

def flatten_content(val: Any) -> str:
    if isinstance(val, str):
        return val
    if isinstance(val, list):
        parts: List[str] = []
        for item in val:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                raw_itype = item.get("type")
                itype = str(raw_itype).strip().lower().replace("_", "") if raw_itype is not None else None
                if itype == "text" and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif isinstance(item.get("content"), str) and itype in (None, "text", "outputtext", "inputtext"):
                    parts.append(item["content"])
                elif isinstance(item.get("text"), str) and itype in (None, "outputtext", "inputtext"):
                    parts.append(item["text"])
        return "\n".join(p for p in parts if p)
    if isinstance(val, dict):
        if isinstance(val.get("text"), str):
            return val["text"]
        if "content" in val:
            return flatten_content(val["content"])
    return ""


def first_non_empty_str(payload: Dict[str, Any], keys: Tuple[str, ...]) -> str:
    return next((payload[k].strip() for k in keys if isinstance(payload.get(k), str) and payload[k].strip()), "")


def extract_hook_cwd(payload: Dict[str, Any]) -> str:
    found = first_non_empty_str(payload, ("cwd", "project_path"))
    if found:
        return found
    for arr_key in ("workspace_roots", "workspacePaths", "workspaceRoots"):
        arr = payload.get(arr_key)
        if isinstance(arr, list):
            hit = next((el.strip() for el in arr if isinstance(el, str) and el.strip()), "")
            if hit:
                return hit
    try:
        return os.getcwd()
    except OSError:
        return ""


def extract_user_prompt_from_payload(payload: Dict[str, Any]) -> str:
    for key in ("lastUserInput", "prompt", "submitted_prompt", "user_prompt", "message", "text"):
        text = flatten_content(payload.get(key))
        if text:
            return text
    nested = payload.get("userPromptSubmit")
    return flatten_content(nested.get("prompt")) if isinstance(nested, dict) else ""


def extract_messages_from_transcript_obj(obj: Any) -> List[Tuple[str, str]]:
    if not isinstance(obj, dict):
        return []
    out: List[Tuple[str, str]] = []

    def emit(role: str, val: Any) -> List[Tuple[str, str]]:
        txt = flatten_content(val)
        if txt:
            out.append((role, txt))
        return out

    # Antigravity transcript shapes
    if isinstance(obj.get("PLANNER_RESPONSE"), dict):
        return emit("assistant", obj["PLANNER_RESPONSE"].get("content"))
    otype = str(obj.get("type") or "").strip().upper()
    if otype == "PLANNER_RESPONSE" or otype.endswith("_PLANNER_RESPONSE"):
        status = str(obj.get("status") or "").strip().upper()
        source = str(obj.get("source") or "").strip().upper()
        if (status and status != "DONE") or (source and source != "MODEL" and not source.endswith("_MODEL")):
            return out
        return emit("assistant", obj.get("content"))
    if otype in ("USER_INPUT", "USER_MESSAGE") or otype.endswith("_USER_INPUT"):
        return emit("user", obj.get("content") or obj.get("text") or obj.get("message"))

    # Codex rollout JSONL envelopes (event_msg and response_item)
    raw_type, payload = str(obj.get("type") or "").strip().lower(), obj.get("payload")
    if raw_type == "event_msg" and isinstance(payload, dict):
        ptype = str(payload.get("type") or "").strip().lower()
        if payload.get("phase") == "commentary":
            return out
        if ptype in ("user_message", "agent_message"):
            return emit("user" if ptype == "user_message" else "assistant", payload.get("message") or payload.get("text") or payload.get("content"))
        if ptype == "task_complete":
            return emit("assistant", payload.get("last_agent_message"))
        if ptype == "item_completed" and isinstance(payload.get("item"), dict):
            item = payload["item"]
            itype = str(item.get("type") or "").strip().lower().replace("_", "")
            if item.get("phase") == "commentary":
                return out
            if itype in ("usermessage", "agentmessage", "assistantmessage"):
                return emit("user" if itype == "usermessage" else "assistant", item.get("content") or item.get("text") or item.get("message"))
        return out
    if raw_type == "response_item" and isinstance(payload, dict):
        if payload.get("phase") == "commentary":
            return out
        prole = str(payload.get("role") or "").strip().lower()
        if str(payload.get("type") or "").strip().lower() == "message" and prole in ("user", "assistant"):
            return emit(prole, payload.get("content") or payload.get("text"))
        return out

    # Generic and nested message wrappers (Claude Code, Codex, etc.)
    role = str(obj.get("role") or "").lower()
    if role in ("user", "assistant"):
        return emit(role, obj.get("content") or obj.get("text"))
    msg = obj.get("message")
    if isinstance(msg, dict):
        mrole = str(msg.get("role") or obj.get("type") or "").lower()
        if mrole in ("user", "assistant"):
            return emit(mrole, msg.get("content") or msg.get("text"))
    if obj.get("type") in ("user", "assistant"):
        return emit(str(obj["type"]).lower(), obj.get("content") or obj.get("text"))
    return out


def resolve_transcript_file(payload: Dict[str, Any]) -> Optional[Path]:
    raw_path = first_non_empty_str(payload, ("transcriptPath", "transcript_path", "conversationPath", "conversation_path", "sessionPath", "session_path"))
    tpath = Path(raw_path).expanduser() if raw_path else None
    if tpath is None or not tpath.is_file():
        art_dir = first_non_empty_str(payload, ("artifactDirectoryPath", "artifact_directory_path"))
        if art_dir:
            logs_dir = Path(art_dir).expanduser() / ".system_generated" / "logs"
            tpath = next((logs_dir / n for n in ("transcript_full.jsonl", "transcript.jsonl") if (logs_dir / n).is_file() and not (logs_dir / n).is_symlink()), None)
    if tpath is None or not tpath.is_file():
        return None
    if tpath.name == "transcript.jsonl":
        sibling = tpath.with_name("transcript_full.jsonl")
        if sibling.is_file() and not sibling.is_symlink():
            return sibling
    return tpath


def _recent_records(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    tpath = resolve_transcript_file(payload)
    if tpath is None:
        return []
    max_bytes = 1024 * 1024
    try:
        size = tpath.stat().st_size
        with open(tpath, "rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                raw = f.read()
                nl = raw.find(b"\n")
                raw = raw[nl + 1 :] if nl >= 0 else raw
            else:
                raw = f.read()
        stripped = raw.decode("utf-8", errors="replace").strip()
    except OSError:
        return []
    if not stripped:
        return []
    try:
        doc = json.loads(stripped)
        seq = doc.get("messages", [doc]) if isinstance(doc, dict) else doc
        if isinstance(seq, list):
            return [item for item in seq if isinstance(item, dict)]
    except json.JSONDecodeError:
        pass
    records = []
    for line in stripped.splitlines():
        try:
            entry = json.loads(line)
            if isinstance(entry, dict):
                records.append(entry)
        except json.JSONDecodeError:
            continue
    return records


def tool_evidence(payload: Dict[str, Any], prompt: str) -> str:
    """Keep only structured outcomes after the matching prompt. Never retain commands or stdout."""
    from .security import redact_secrets
    outcomes = {}
    calls = {}
    for record in reversed(_recent_records(payload)):
        if any(role == "user" for role, _ in extract_messages_from_transcript_obj(record)):
            if any(role == "user" and redact_secrets(text).strip() == prompt.strip()
                   for role, text in extract_messages_from_transcript_obj(record)):
                break
            return ""
        data = record.get("payload") or record.get("message")
        if not isinstance(data, dict):
            continue
        if data.get("type") == "exec_command_end" and "memory meta" in str(data.get("command", "")):
            continue
        if data.get("type") == "exec_command_end" and isinstance(data.get("exit_code"), int):
            outcomes.setdefault("command", f"exit {data['exit_code']}")
        if data.get("type") == "patch_apply_end" and data.get("success") is True:
            changes = data.get("changes")
            if isinstance(changes, dict):
                outcomes.setdefault("patch", f"{len(changes)} paths")
        content = data.get("content")
        if not isinstance(content, list):
            continue
        for part in reversed(content):
            if not isinstance(part, dict):
                continue
            if part.get("type") == "tool_result" and isinstance(part.get("tool_use_id"), str):
                calls[part["tool_use_id"]] = "error" if part.get("is_error") else "returned"
            if part.get("type") == "tool_use" and part.get("name") in ("Edit", "Write", "Bash", "Read"):
                if "memory meta" in str(part.get("input", "")):
                    continue
                if part.get("id") in calls:
                    outcomes.setdefault(part["name"], calls[part["id"]])
    else:
        return ""
    return ", ".join(f"{key} {value}" for key, value in outcomes.items())


def extract_latest_turn_from_transcript(payload: Dict[str, Any]) -> Tuple[str, str]:
    messages = [message for record in _recent_records(payload)
                for message in extract_messages_from_transcript_obj(record)]
    # A transcript may still be waiting for the current response at Stop.
    if messages and messages[-1][0] == "user":
        return messages[-1][1], ""
    last_asst = next((i for i in range(len(messages) - 1, -1, -1) if messages[i][0] == "assistant" and messages[i][1].strip()), -1)
    if last_asst < 0:
        return next(((m[1], "") for m in reversed(messages) if m[0] == "user" and m[1].strip()), ("", ""))
    user_text = next((messages[i][1] for i in range(last_asst - 1, -1, -1) if messages[i][0] == "user" and messages[i][1].strip()), "")
    return user_text, messages[last_asst][1]
