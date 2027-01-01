"""Per-session hook state tracking and active session resolution."""

from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from .blocks import is_empty_transcript_block
from .git_sync import git_toplevel
from .io_utils import (
    cwd_key,
    hook_state_dir,
    read_json_file,
    safe_session_key,
    utc_now,
    write_json_file,
)
from .transcript import first_non_empty_str

def clear_pending_turn(state: Dict[str, Any], clear_hashes: bool = False) -> None:
    state.pop("input_id", None)
    state.pop("pending_meta", None)
    state.pop("new_topic", None)
    state.pop("earlier_inputs", None)
    state["pending_user"] = None
    state["pending_user_ts"] = None
    state["pending_attachments"] = []
    if clear_hashes:
        state["last_turn_hash"] = None
        state["last_assistant_hash"] = None
        state["last_assistant_text"] = ""


def collect_session_files(state: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    for p in list(state.get("session_files") or []) + [state.get("active_file")]:
        if isinstance(p, str) and p.strip():
            norm = p.replace("\\", "/")
            if norm not in out:
                out.append(norm)
    return out


def load_session_state(repo: Path, session_id: str) -> Dict[str, Any]:
    data = read_json_file(hook_state_dir(repo) / "sessions" / f"{safe_session_key(session_id)}.json")
    return data if data is not None else {
        "session_id": session_id, "agent": "", "cwd": "", "active_file": None,
        "pending_user": None, "pending_user_ts": None, "pending_attachments": [],
        "last_turn_hash": None, "last_assistant_hash": None, "last_assistant_text": "",
        "rules_injected": False, "handoff_injected": False, "session_hint_injected": False,
        "session_files": [], "muted": False, "skip_current_turn": False, "auto_created": False, "updated_at": "",
    }


def track_session_file(state: Dict[str, Any], rel: str) -> None:
    norm = rel.replace("\\", "/").strip()
    if not norm:
        return
    files = state.get("session_files") if isinstance(state.get("session_files"), list) else []
    if norm not in files:
        files.append(norm)
    state["session_files"] = files


def save_session_state(repo: Path, state: Dict[str, Any]) -> None:
    now_iso = utc_now().isoformat(timespec="seconds") + "Z"
    state["updated_at"] = now_iso
    sid, base = str(state.get("session_id") or ""), hook_state_dir(repo)
    if sid:
        write_json_file(base / "sessions" / f"{safe_session_key(sid)}.json", state)
    summary = {"session_id": sid, "agent": str(state.get("agent") or ""), "cwd": str(state.get("cwd") or ""), "active_file": state.get("active_file"), "updated_at": now_iso}
    if summary["cwd"]:
        by_cwd_path = base / "by-cwd" / f"{cwd_key(summary['cwd'])}.json"
        active_f = state.get("active_file")
        if isinstance(active_f, str) and active_f.strip():
            last_active: Optional[str] = active_f.strip()
        else:
            prev_cwd = read_json_file(by_cwd_path)
            prev_val = (prev_cwd.get("last_active_file") or prev_cwd.get("active_file")) if prev_cwd else None
            last_active = prev_val.strip() if isinstance(prev_val, str) and prev_val.strip() else None
        write_json_file(by_cwd_path, {**summary, "last_active_file": last_active})
    write_json_file(base / "latest.json", summary)


def resolve_active_session_state(repo: Path, session_id: Optional[str], cwd: str) -> Dict[str, Any]:
    if session_id:
        return load_session_state(repo, session_id)
    base = hook_state_dir(repo)
    candidates: List[Dict[str, Any]] = []
    seen_sids: Set[str] = set()
    cwd_top = git_toplevel(Path(cwd)) if cwd else None

    def add_cand(rec: Optional[Dict[str, Any]]) -> None:
        if not isinstance(rec, dict):
            return
        sid = str(rec.get("session_id") or "").strip()
        if not sid or sid in seen_sids:
            return
        seen_sids.add(sid)
        st = load_session_state(repo, sid)
        if not st.get("updated_at") and rec.get("updated_at"):
            st["updated_at"] = str(rec["updated_at"])
        candidates.append(st)

    if cwd:
        add_cand(read_json_file(base / "by-cwd" / f"{cwd_key(cwd)}.json"))
        if cwd_top is not None:
            add_cand(read_json_file(base / "by-cwd" / f"{cwd_key(str(cwd_top))}.json"))
    latest = read_json_file(base / "latest.json")
    if latest and latest.get("session_id"):
        lat_cwd = str(latest.get("cwd") or "")
        lat_top = git_toplevel(Path(lat_cwd)) if lat_cwd else None
        if (
            not cwd
            or not lat_cwd
            or cwd_key(cwd) in (cwd_key(lat_cwd), cwd_key(str(repo)))
            or (cwd_top is not None and lat_top is not None and cwd_top == lat_top)
        ):
            add_cand(latest)
    if candidates:
        candidates.sort(key=lambda s: str(s.get("updated_at") or ""), reverse=True)
        return candidates[0]
    st = load_session_state(repo, f"cwd-{cwd_key(cwd)}" if cwd else "default")
    if cwd and not st.get("cwd"):
        st["cwd"] = cwd
    return st


def load_hook_session_state(repo: Path, payload: Dict[str, Any], cwd: str, agent: str) -> Dict[str, Any]:
    raw_sid = first_non_empty_str(payload, ("session_id", "sessionId", "conversation_id", "conversationId", "thread_id", "threadId"))
    if raw_sid:
        return load_session_state(repo, raw_sid)
    if cwd:
        by_cwd = read_json_file(hook_state_dir(repo) / "by-cwd" / f"{cwd_key(cwd)}.json")
        if by_cwd and by_cwd.get("session_id") and (not by_cwd.get("agent") or str(by_cwd["agent"]).lower() == agent):
            return load_session_state(repo, str(by_cwd["session_id"]))
    return load_session_state(repo, f"cwd-{cwd_key(cwd)}" if cwd else "default")

def adopt_synthetic_empty_block(repo: Path, state: Dict[str, Any], cwd: str) -> None:
    if state.get("active_file") or not cwd:
        return
    by_cwd = read_json_file(hook_state_dir(repo) / "by-cwd" / f"{cwd_key(cwd)}.json")
    if not by_cwd or not str(by_cwd.get("session_id") or "").startswith("cwd-"):
        return
    b_rel = by_cwd.get("active_file")
    if isinstance(b_rel, str) and b_rel.strip() and is_empty_transcript_block(repo, b_rel):
        norm = b_rel.replace("\\", "/")
        state["active_file"] = norm
        track_session_file(state, norm)
