"""Filesystem, UTC timestamp, JSON, logging, and path helpers."""

import datetime
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .constants import (
    BLOCK_RE,
    MONTH_RE,
    SCRIPT_PATH,
    YEAR_RE,
)

def warn(msg: str) -> None:
    print(f"warning: {msg}", file=sys.stderr)


def err(msg: str) -> None:
    print(f"error: {msg}", file=sys.stderr)


def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def read_lf(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")


def write_lf(path: Path, text: str, durable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode: Optional[int] = None
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = 0o644 if os.name != "nt" else None
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            if durable:
                os.fsync(f.fileno())
        if mode is not None and os.name != "nt":
            try:
                os.chmod(str(tmp_path), mode)
            except OSError:
                pass
        os.replace(str(tmp_path), str(path))
        if durable and os.name == "posix":
            directory = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

def write_bytes_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".att-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

def read_json_file(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace")) if path.is_file() else None
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def write_json_file(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_lf(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def load_json_object_strict(path: Path) -> Tuple[Optional[Dict[str, Any]], bool]:
    """Return (data, ok). Missing file returns ({}, True); invalid JSON returns (None, False)."""
    if not path.is_file():
        return {}, True
    data = read_json_file(path)
    return (data, True) if data is not None else (None, False)


def safe_repo_file(repo: Path, rel: str) -> Optional[Path]:
    target = (repo / rel.replace("\\", "/")).resolve()
    return target if target.is_file() and repo in target.parents else None


def prune_empty_month_dirs(repo: Path, rel_path: str) -> None:
    parent = (repo / rel_path).resolve().parent
    for _ in range(2):
        if parent == repo or repo not in parent.parents:
            break
        try:
            if parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent
                continue
        except OSError:
            pass
        break


def unlink_block(repo: Path, rel: str) -> bool:
    target = safe_repo_file(repo, rel)
    if target is None:
        return False
    target.unlink()
    prune_empty_month_dirs(repo, rel)
    return True

def detect_role(repo: Path) -> str:
    if (repo / "manifest.json").is_file():
        return "attachments"
    if (repo / "src" / "memory.py").is_file() or (repo / "scripts" / "memory.py").is_file() or (repo / "AGENTS.md").is_file():
        return "memory"
    return "target"

def default_memory_repo() -> Path:
    parent = SCRIPT_PATH.parent.parent
    return parent if detect_role(parent) == "memory" else Path.home() / ".memory"

def default_attachments_repo(memory_repo: Optional[Path] = None) -> Path:
    override = os.environ.get("MEMORY_ATTACHMENTS_REPO", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    if memory_repo is not None:
        base = memory_repo.resolve().parent
        for cand in (base / ".attachments", base / "attachments"):
            if (cand / ".git").exists():
                return cand
    return Path.home() / ".attachments"


def slugify(text: str, fallback: str = "general") -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:48] or fallback

def unquote(val: str) -> str:
    val = val.strip()
    if len(val) >= 2 and val[0] == val[-1]:
        if val[0] == '"':
            try:
                decoded = json.loads(val)
                if isinstance(decoded, str):
                    return decoded
            except json.JSONDecodeError:
                pass
            return val[1:-1]
        if val[0] == "'":
            return val[1:-1].replace("''", "'")
    return val


def parse_inline_list(raw: str) -> List[str]:
    inner = raw.strip()[1:-1].strip()
    if not inner:
        return []
    items: List[str] = []
    cur: List[str] = []
    quote: Optional[str] = None
    escaped = False
    for ch in inner:
        if escaped:
            cur.append(ch)
            escaped = False
        elif ch == "\\" and quote is not None:
            escaped = True
            cur.append(ch)
        elif ch in ("'", '"'):
            quote = ch if quote is None else (None if quote == ch else quote)
            cur.append(ch)
        elif ch == "," and quote is None:
            tok = unquote("".join(cur))
            if tok:
                items.append(tok)
            cur = []
        else:
            cur.append(ch)
    tok = unquote("".join(cur))
    if tok:
        items.append(tok)
    return items

def parse_ts14(ts: str) -> Optional[datetime.datetime]:
    raw = (ts or "")[:14]
    try:
        return datetime.datetime.strptime(raw, "%Y%m%d%H%M%S") if len(raw) == 14 and raw.isdigit() else None
    except ValueError:
        return None

def pick_fence(content: str) -> str:
    return "`" * max(4, max((len(m.group(0)) for m in re.finditer(r"`+", content)), default=0) + 1)


def normalize_list_arg(val: object) -> List[str]:
    if val is None:
        return []
    seq = val if isinstance(val, list) else str(val).split(",")
    return [str(x).strip() for x in seq if str(x).strip()]


def merge_unique(existing: List[str], additions: List[str]) -> List[str]:
    out, seen = list(existing), set(existing)
    for item in additions:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out

def hook_state_dir(repo: Path) -> Path:
    return repo / ".git" / "memory-hooks"


def _append_rotated_log(repo: Path, filename: str, message: str) -> None:
    try:
        if not (repo / ".git").exists():
            return
        log_dir = hook_state_dir(repo)
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / filename
        if log_path.is_file() and log_path.stat().st_size > 256 * 1024:
            log_path.unlink(missing_ok=True)
        ts = utc_now().strftime("%Y-%m-%d %H:%M:%SZ")
        with open(log_path, "a", encoding="utf-8", newline="\n") as f:
            f.write(f"[{ts}] {message}\n")
    except OSError:
        pass


def hook_log_error(repo: Path, message: str) -> None:
    _append_rotated_log(repo, "hook.log", message)


def sync_log(repo: Path, message: str) -> None:
    _append_rotated_log(repo, "sync.log", message)


def record_sync_status(repo: Path, ok: bool, detail: str = "") -> None:
    try:
        if not (repo / ".git").exists():
            return
        write_json_file(
            hook_state_dir(repo) / "sync-status.json",
            {
                "ok": bool(ok),
                "last_success": utc_now().isoformat(timespec="seconds")+"Z" if ok else
                    (read_json_file(hook_state_dir(repo)/"sync-status.json") or {}).get("last_success"),
                "detail": detail[:400],
                "updated_at": utc_now().isoformat(timespec="seconds") + "Z",
            },
        )
    except OSError:
        pass


def safe_session_key(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8", errors="replace")).hexdigest()[:24]


def cwd_key(cwd: str) -> str:
    return hashlib.sha256(os.path.normcase(os.path.normpath(cwd)).encode("utf-8", errors="replace") if cwd else b"").hexdigest()[:16]
