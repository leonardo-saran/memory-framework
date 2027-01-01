"""Automatic binary/media attachment ingestion and SHA-256 deduplication."""

import base64
import datetime
import hashlib
import json
import re
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .constants import (
    ALLOWED_ATTACHMENT_MIMES,
    ALLOWED_ATTACHMENT_MIME_PREFIXES,
    EXT_TO_MIME,
    MAX_ATTACHMENT_BYTES,
    MIME_TO_EXT,
)
from .git_sync import RepoSyncLock, current_branch, run_sync
from .io_utils import (
    default_attachments_repo,
    hook_log_error,
    read_json_file,
    utc_now,
    write_bytes_atomic,
    write_lf,
)
from .transcript import flatten_content, resolve_transcript_file

def _is_allowed_attachment_mime(mime: str) -> bool:
    m = mime.strip().lower().split(";", 1)[0]
    if not m:
        return False
    return m.startswith(ALLOWED_ATTACHMENT_MIME_PREFIXES) or m in ALLOWED_ATTACHMENT_MIMES


def _sanitize_attachment_filename(raw_name: str, ext: str) -> str:
    base = Path(raw_name.replace("\\", "/")).name.strip() if raw_name else ""
    base = re.sub(r"[\r\n\0]", "", base)
    if not base or base in (".", ".."):
        return f"attachment.{ext}"
    if "." not in base and ext:
        return f"{base}.{ext}"
    return base[:180]


def _decode_base64_payload(b64_text: str) -> Optional[bytes]:
    compact = re.sub(r"\s+", "", b64_text)
    if not compact:
        return None
    est = (len(compact) * 3) // 4
    if est > MAX_ATTACHMENT_BYTES + 1024:
        return None
    try:
        data = base64.b64decode(compact, validate=False)
    except Exception:
        return None
    return data if (0 < len(data) <= MAX_ATTACHMENT_BYTES) else None


def _decode_attachment_item(item: Any) -> Optional[Tuple[bytes, str, str]]:
    if not isinstance(item, dict):
        return None
    mime = str(item.get("mime") or item.get("media_type") or item.get("mimeType") or "").strip().lower().split(";", 1)[0]
    raw_name = str(item.get("name") or item.get("filename") or "").strip()
    uri = str(item.get("uri") or item.get("url") or item.get("fileUri") or item.get("file_uri") or "").strip()
    if not uri and isinstance(item.get("image_url"), dict):
        uri = str(item["image_url"].get("url") or "").strip()
    elif not uri and isinstance(item.get("image_url"), str):
        uri = str(item["image_url"]).strip()
    b64_data = ""
    if isinstance(item.get("data_base64"), str):
        b64_data = item["data_base64"]
    elif isinstance(item.get("data"), str):
        b64_data = item["data"]
    elif isinstance(item.get("inlineData"), str):
        b64_data = item["inlineData"]
    elif isinstance(item.get("inlineData"), dict):
        inl = item["inlineData"]
        mime = str(inl.get("mimeType") or inl.get("mime") or inl.get("media_type") or mime).strip().lower().split(";", 1)[0]
        if isinstance(inl.get("data"), str):
            b64_data = inl["data"]
    elif isinstance(item.get("source"), dict) and str(item["source"].get("type") or "").lower() == "base64":
        src = item["source"]
        mime = str(src.get("media_type") or src.get("mime") or mime).strip().lower().split(";", 1)[0]
        if isinstance(src.get("data"), str):
            b64_data = src["data"]

    if uri.startswith("data:"):
        comma = uri.find(",")
        if comma < 0:
            return None
        header = uri[5:comma]
        if ";base64" not in header.lower():
            return None
        data_mime = header.split(";", 1)[0].strip().lower()
        use_mime = data_mime or mime
        if not _is_allowed_attachment_mime(use_mime):
            return None
        raw = _decode_base64_payload(uri[comma + 1 :])
        if raw is None:
            return None
        ext = MIME_TO_EXT.get(use_mime, "bin")
        return raw, use_mime, _sanitize_attachment_filename(raw_name, ext)

    if b64_data:
        if not _is_allowed_attachment_mime(mime):
            return None
        raw = _decode_base64_payload(b64_data)
        if raw is None:
            return None
        ext = MIME_TO_EXT.get(mime, "bin")
        return raw, mime, _sanitize_attachment_filename(raw_name, ext)

    local_raw = ""
    if uri.startswith("file:"):
        parsed = urllib.parse.urlparse(uri)
        if parsed.query:
            return None
        local_raw = urllib.request.url2pathname(urllib.parse.unquote(parsed.path))
    elif isinstance(item.get("path"), str) and str(item["path"]).strip():
        local_raw = str(item["path"]).strip()
    elif isinstance(item.get("filePath"), str) and str(item["filePath"]).strip():
        local_raw = str(item["filePath"]).strip()
    elif isinstance(item.get("file_path"), str) and str(item["file_path"]).strip():
        local_raw = str(item["file_path"]).strip()
    elif uri and not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", uri):
        local_raw = uri
    if not local_raw:
        return None
    p = Path(local_raw).expanduser()
    try:
        if not p.is_file():
            return None
        st = p.stat()
        if st.st_size <= 0 or st.st_size > MAX_ATTACHMENT_BYTES:
            return None
    except OSError:
        return None
    use_mime = mime or EXT_TO_MIME.get(p.suffix.lstrip(".").lower(), "")
    if not _is_allowed_attachment_mime(use_mime):
        return None
    try:
        raw = p.read_bytes()
    except OSError:
        return None
    if not raw or len(raw) > MAX_ATTACHMENT_BYTES:
        return None
    ext = MIME_TO_EXT.get(use_mime) or p.suffix.lstrip(".").lower() or "bin"
    return raw, use_mime, _sanitize_attachment_filename(raw_name or p.name, ext)


def _normalize_attachment_entries(key: str, items: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if not isinstance(items, list):
        return out
    for it in items:
        if isinstance(it, dict):
            out.append(it)
        elif isinstance(it, str) and it.strip():
            if key == "local_images":
                out.append({"path": it.strip()})
            elif key == "images":
                out.append({"uri": it.strip()})
    return out


def _extract_attachments_from_mapping(mapping: Dict[str, Any], keys: Tuple[str, ...]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for key in keys:
        if key == "items":
            out.extend(extract_images_from_content(mapping.get(key)))
        else:
            out.extend(_normalize_attachment_entries(key, mapping.get(key)))
    return out


def extract_attachments_from_payload(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    top_keys = ("attachments", "images", "files", "media", "local_images")
    out = _extract_attachments_from_mapping(payload, top_keys)
    for nested_key in ("userPromptSubmit", "userInput", "user_input"):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            out.extend(_extract_attachments_from_mapping(nested, top_keys))
    return out


def extract_images_from_content(val: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if not isinstance(val, list):
        return out
    for item in val:
        if not isinstance(item, dict):
            continue
        itype = str(item.get("type") or "").strip().lower().replace("_", "")
        if itype in ("image", "inputimage", "imageurl", "file", "document"):
            out.append(item)
        elif any(k in item for k in ("inlineData", "fileUri", "file_uri", "filePath", "file_path")):
            out.append(item)
    return out


def _classify_transcript_obj_for_media(obj: Dict[str, Any]) -> Tuple[str, List[Dict[str, Any]], str]:
    otype = str(obj.get("type") or "").strip().upper()
    if isinstance(obj.get("PLANNER_RESPONSE"), dict) or otype == "PLANNER_RESPONSE" or otype.endswith("_PLANNER_RESPONSE"):
        return "assistant", [], ""

    raw_type, pl = str(obj.get("type") or "").strip().lower(), obj.get("payload")
    if raw_type == "event_msg" and isinstance(pl, dict):
        ptype = str(pl.get("type") or "").strip().lower()
        if ptype in ("agent_message", "task_complete"):
            return "assistant", [], ""
        if ptype == "item_completed" and isinstance(pl.get("item"), dict):
            itype = str(pl["item"].get("type") or "").strip().lower().replace("_", "")
            if itype in ("agentmessage", "assistantmessage"):
                return "assistant", [], ""
            if itype == "usermessage":
                item = pl["item"]
                media = _extract_attachments_from_mapping(item, ("local_images", "images", "attachments", "files", "media"))
                media.extend(extract_images_from_content(item.get("content")))
                txt = flatten_content(item.get("content") or item.get("text") or item.get("message"))
                return "user", media, txt
        if ptype == "user_message":
            media = _extract_attachments_from_mapping(pl, ("local_images", "images", "attachments", "files", "media"))
            media.extend(extract_images_from_content(pl.get("content")))
            txt = flatten_content(pl.get("message") or pl.get("text") or pl.get("content"))
            return "user", media, txt
        return "other", [], ""

    if raw_type == "response_item" and isinstance(pl, dict):
        if str(pl.get("type") or "").strip().lower() == "message":
            prole = str(pl.get("role") or "").strip().lower()
            if prole == "assistant":
                return "assistant", [], ""
            if prole == "user":
                content = pl.get("content")
                return "user", extract_images_from_content(content), flatten_content(content or pl.get("text"))
        return "other", [], ""

    # Antigravity USER_INPUT step envelopes
    if otype in ("USER_INPUT", "USER_MESSAGE") or otype.endswith("_USER_INPUT") or isinstance(obj.get("userInput"), dict) or isinstance(obj.get("user_input"), dict):
        media = _extract_attachments_from_mapping(obj, ("media", "attachments", "files", "images", "local_images"))
        nested_ui = obj.get("userInput") if isinstance(obj.get("userInput"), dict) else (obj.get("user_input") if isinstance(obj.get("user_input"), dict) else None)
        if nested_ui is not None:
            media.extend(_extract_attachments_from_mapping(nested_ui, ("media", "attachments", "files", "images", "local_images", "items")))
        content_src = obj.get("content") or obj.get("text") or obj.get("message") or (nested_ui.get("items") if nested_ui is not None else None)
        media.extend(extract_images_from_content(content_src))
        return "user", media, flatten_content(content_src)

    role = str(obj.get("role") or "").lower()
    if role == "assistant":
        return "assistant", [], ""
    if role == "user":
        content = obj.get("content")
        return "user", extract_images_from_content(content), flatten_content(content)

    msg = obj.get("message")
    if isinstance(msg, dict):
        mrole = str(msg.get("role") or "").lower()
        if mrole == "assistant":
            return "assistant", [], ""
        if mrole == "user":
            content = msg.get("content")
            return "user", extract_images_from_content(content), flatten_content(content)
    return "other", [], ""


def extract_latest_user_images_from_transcript(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    tpath = resolve_transcript_file(payload)
    if tpath is None:
        return []
    max_bytes = 28 * 1024 * 1024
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
    objs: List[Dict[str, Any]] = []
    parsed_whole = False
    if size <= max_bytes and ((stripped.startswith("{") and stripped.endswith("}")) or (stripped.startswith("[") and stripped.endswith("]"))):
        try:
            doc = json.loads(stripped)
            seq = doc.get("messages") if isinstance(doc, dict) else doc
            if isinstance(seq, list):
                objs = [item for item in seq if isinstance(item, dict)]
                parsed_whole = True
        except json.JSONDecodeError:
            pass
    if not parsed_whole:
        for line in stripped.splitlines():
            if line.strip():
                try:
                    loaded = json.loads(line)
                    if isinstance(loaded, dict):
                        objs.append(loaded)
                except json.JSONDecodeError:
                    pass
    seen_real_user = False
    latest_user_text = ""
    collected: List[Dict[str, Any]] = []
    for obj in reversed(objs):
        kind, media, text = _classify_transcript_obj_for_media(obj)
        if kind == "assistant":
            if seen_real_user:
                break
            continue
        if kind != "user":
            continue
        t_clean = text.strip()
        if not media and not t_clean:
            continue
        if seen_real_user and latest_user_text and t_clean and t_clean != latest_user_text:
            break
        seen_real_user = True
        if not latest_user_text and t_clean:
            latest_user_text = t_clean
        if media:
            collected.extend(media)
    if not collected:
        return []
    deduped: List[Dict[str, Any]] = []
    seen_keys = set()
    for item in reversed(collected):
        sig = json.dumps(item, sort_keys=True, ensure_ascii=False)
        if sig not in seen_keys:
            seen_keys.add(sig)
            deduped.append(item)
    return deduped

def _load_attachments_manifest(att_repo: Path) -> Dict[str, Any]:
    mpath = att_repo / "manifest.json"
    data = read_json_file(mpath)
    if isinstance(data, dict) and isinstance(data.get("assets"), list):
        return data
    return {"version": 1, "assets": []}


def _asset_path(repo: Path, rel: str, sha: str) -> Path:
    path = repo / rel
    if (not re.fullmatch(r"[0-9]{4}/[0-9]{2}/" + sha + r"\.[A-Za-z0-9]+", rel)
            or path.resolve() != path or repo not in path.parents):
        raise ValueError("invalid attachment destination")
    return path


def ingest_attachments(
    memory_repo: Path,
    raw_items: List[Dict[str, Any]],
    source_block_rel: Optional[str] = None,
    now: Optional[datetime.datetime] = None,
) -> List[str]:
    if not raw_items:
        return []
    att_repo = default_attachments_repo(memory_repo)
    if not (att_repo / ".git").exists() or current_branch(att_repo) != "edge":
        hook_log_error(memory_repo, f"attachments repo unavailable or not on edge: {att_repo}")
        return []
    decoded: List[Tuple[bytes, str, str]] = []
    for it in raw_items:
        res = _decode_attachment_item(it)
        if res is not None:
            decoded.append(res)
    if not decoded:
        return []
    stored_paths: List[str] = []
    ym = (now or utc_now()).strftime("%Y/%m")
    with RepoSyncLock(att_repo, wait_sec=5.0) as acquired:
        if not acquired:
            hook_log_error(memory_repo, f"attachments sync lock busy: {att_repo}")
            return []
        manifest = _load_attachments_manifest(att_repo)
        assets: List[Any] = manifest["assets"]
        by_sha: Dict[str, Dict[str, Any]] = {
            str(a["sha256"]): a for a in assets if isinstance(a, dict) and isinstance(a.get("sha256"), str)
        }
        changed = False
        for data, mime, orig_name in decoded:
            sha = hashlib.sha256(data).hexdigest()
            if sha in by_sha:
                entry = by_sha[sha]
                rel_path = str(entry.get("path") or "").replace("\\", "/").strip()
                if not rel_path:
                    ext = MIME_TO_EXT.get(mime, "bin")
                    rel_path = f"{ym}/{sha}.{ext}"
                    entry["path"] = rel_path
                    changed = True
                dst = _asset_path(att_repo, rel_path, sha)
                if not dst.exists():
                    write_bytes_atomic(dst, data)
                if source_block_rel:
                    srcs = entry.get("sources") if isinstance(entry.get("sources"), list) else []
                    if source_block_rel not in srcs:
                        srcs.append(source_block_rel)
                        entry["sources"] = srcs
                        changed = True
            else:
                ext = MIME_TO_EXT.get(mime) or Path(orig_name).suffix.lstrip(".").lower() or "bin"
                rel_path = f"{ym}/{sha}.{ext}"
                dst = _asset_path(att_repo, rel_path, sha)
                if not dst.exists():
                    write_bytes_atomic(dst, data)
                entry = {
                    "sha256": sha,
                    "filename": orig_name,
                    "media_type": mime,
                    "bytes": len(data),
                    "path": rel_path,
                    "sources": [source_block_rel] if source_block_rel else [],
                }
                assets.append(entry)
                by_sha[sha] = entry
                changed = True
            if rel_path not in stored_paths:
                stored_paths.append(rel_path)
        if changed:
            write_lf(att_repo / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    return stored_paths


def link_attachments_to_block(memory_repo: Path, att_paths: List[str], block_rel: str, wait: bool = False) -> bool:
    if not att_paths:
        return False
    att_repo = default_attachments_repo(memory_repo)
    if not (att_repo / ".git").exists() or current_branch(att_repo) != "edge":
        return False
    norm_block = block_rel.replace("\\", "/")
    want = {p.replace("\\", "/") for p in att_paths if p}
    with RepoSyncLock(att_repo, wait_sec=5.0) as acquired:
        if not acquired:
            return False
        manifest = _load_attachments_manifest(att_repo)
        changed = False
        known = {str(a.get("path") or "").replace("\\", "/") for a in manifest["assets"] if isinstance(a, dict)}
        if not want.issubset(known):
            return False
        for a in manifest["assets"]:
            if isinstance(a, dict) and str(a.get("path") or "").replace("\\", "/") in want:
                srcs = a.get("sources") if isinstance(a.get("sources"), list) else []
                if norm_block not in srcs:
                    srcs.append(norm_block)
                    a["sources"] = srcs
                    changed = True
        if changed:
            write_lf(att_repo / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    return run_sync(str(att_repo), f"chore(attachments): sync {len(want)} asset(s)", wait=wait, quiet=True) == 0
