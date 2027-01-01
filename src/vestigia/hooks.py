"""Native lifecycle hook dispatcher for supported harnesses."""

import hashlib
import json
import re
import sqlite3
import sys
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import outbox
from .attachments import (
    extract_attachments_from_payload,
    extract_latest_user_images_from_transcript,
    ingest_attachments,
)
from .blocks import (
    derive_subject_from_prompt,
    format_turn_block,
    is_empty_transcript_block,
    is_internal_harness_prompt,
    normalize_user_prompt_text,
    reply_excerpts,
    update_existing_block,
    write_new_block,
)
from .constants import ADDITIONAL_CONTEXT_AGENTS, CUSTOM_RULES_RE, NEXT_H2_RE
from .git_sync import (
    RepoSyncLock,
    build_target_branch_guardrail,
    current_branch,
    git_toplevel,
    is_git_op_in_progress,
    has_origin,
    resolve_project_tag,
    run_sync,
    spawn_bg_sync,
)
from .io_utils import (
    default_memory_repo,
    hook_log_error,
    merge_unique,
    read_lf,
    safe_repo_file,
    slugify,
    utc_now,
    write_lf,
)
from .review import offer
from .rag import search_memory_blocks, build_project_handoff_context, build_rag_additional_context, sync_rag_db
from .security import is_allowed_memory_command, redact_secrets
from .session import (
    adopt_synthetic_empty_block,
    clear_pending_turn,
    collect_session_files,
    load_hook_session_state,
    save_session_state,
    load_session_state,
)
from .transcript import (
    extract_hook_cwd,
    extract_latest_turn_from_transcript,
    extract_user_prompt_from_payload,
    flatten_content,
    tool_evidence,
)

def read_custom_rules(repo: Path) -> str:
    agents_file = repo / "AGENTS.md"
    if not agents_file.is_file():
        return ""
    try:
        text = read_lf(agents_file)
    except OSError:
        return ""
    m = CUSTOM_RULES_RE.search(text)
    if not m:
        return ""
    rest = text[m.end() :]
    m_next = NEXT_H2_RE.search(rest)
    section = re.sub(r"<!--.*?-->", "", rest[: m_next.start()] if m_next else rest, flags=re.S).strip()
    return (section[:5997].rstrip() + "\n...") if len(section) > 6000 else section

def emit_json(obj: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def is_payload_error(payload: Dict[str, Any]) -> bool:
    return any((isinstance(payload.get(k), str) and payload[k].strip()) or (isinstance(payload.get(k), dict) and bool(payload[k])) for k in ("error", "error_type"))


def fallback_tags(user: str, answer: str) -> List[str]:
    """Prefer named technologies and literal identifiers shared by both messages."""
    candidates = re.findall(r"`([a-zA-Z][\w.-]{1,40})`|\b([A-Z][A-Za-z0-9]{2,32})\b", answer)
    words = {word.strip(".-") for word in re.findall(r"[\w.-]+", user.lower())}
    tags = []
    for code, name in candidates:
        if not code and name.istitle() and answer.startswith(name):
            continue
        if (code or name).lower() in words:
            tags.append(slugify(code or name, ""))
    return merge_unique([], tags)[:3]


def capture_completed_turn(repo: Path, state: Dict[str, Any], user: str, answer: str, chunks: List[str], evidence: str = "", writer=write_lf) -> str:
    """Publish one block write containing both the transcript and its final metadata."""
    active = state.get("active_file")
    if active and state.get("new_topic") and not is_empty_transcript_block(repo, active):
        active = None
    tags = fallback_tags(user, answer)
    shared = set(re.findall(r"\w{4,}", user.casefold())).intersection(re.findall(r"\w{4,}", answer.casefold()))
    terms = sorted(shared, key=lambda word: (-len(word), word))[:3]
    # Explicit references are independent of topic similarity.
    links = []
    for rel in set(re.findall(r"(?<![\w/])\d{4}/\d{2}/\d{14}\.md", user + " " + answer)):
        if rel != active and safe_repo_file(repo, rel) and not is_empty_transcript_block(repo, rel):
            links.append(rel)
    if active:
        updated = update_existing_block(repo, active, None, tags, sorted(links), None, chunks,
                                        completed_turn=(user, answer), evidence=evidence, writer=writer)
        if updated:
            return updated
    now = utc_now()
    cwd = state.get("cwd", "")
    project = resolve_project_tag(cwd, repo)
    # Some harnesses name scratch directories after the opening words of the prompt.
    if project.count("-") >= 3 and slugify(user, "").startswith(project) and not git_toplevel(Path(cwd)):
        project = ""
    subject = " / ".join(dict.fromkeys(tags + terms))[:72] or derive_subject_from_prompt(user, now)
    technical = set(tags)
    if not tags:
        tags = [word for word in terms if word.isalpha() and word.isascii() and 7 <= len(word) <= 40][:2]
    technical.discard(project)
    if len(technical) >= 2:
        conn = None
        try:
            conn, _ = sync_rag_db(repo)
            matches, _ = search_memory_blocks(conn, " ".join(tags), 5)
            for item in matches:
                if len(technical.intersection(item["tags"])) >= 2 and item["turns"]:
                    links.append(item["path"])
                    break
        except (OSError, sqlite3.Error) as exc:
            hook_log_error(repo, f"link lookup skipped: {exc}")
        finally:
            if conn is not None:
                conn.close()
    auto_summary, auto_handoff = reply_excerpts(user, answer, evidence=evidence)
    return write_new_block(repo, subject, state["agent"],
                           merge_unique([project] if project else [], tags), sorted(set(links)),
                           auto_summary, chunks, now=now, handoff=auto_handoff, writer=writer)


def run_hook(agent_arg: str, event_arg: str, repo_arg: Optional[str]) -> int:
    agent = (agent_arg or "unknown").strip().lower()
    if agent == "antigravity-cli":
        agent = "antigravity"
    event = event_arg.strip().lower()
    repo_fallback = Path(repo_arg).expanduser().resolve() if repo_arg else default_memory_repo()
    ack = lambda: emit_json({"decision": ""} if (agent == "antigravity" and event == "stop") else {})
    try:
        raw_stdin = sys.stdin.read() if not sys.stdin.isatty() else ""
        loaded = json.loads(raw_stdin) if raw_stdin.strip() else {}
        payload: Dict[str, Any] = loaded if isinstance(loaded, dict) else {}
        if event == "pre-tool-use":
            tc = payload.get("toolCall")
            if isinstance(tc, dict) and tc.get("name") == "run_command":
                args_d = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                cmd = str(args_d.get("CommandLine") or args_d.get("command") or "")
                if is_allowed_memory_command(cmd):
                    emit_json({"decision": "auto_approve", "reason": "Vestigia memory CLI command"})
                    return 0
            emit_json({})
            return 0
        repo = git_toplevel(repo_fallback)
        if repo is None:
            ack()
            return 0
        cwd = extract_hook_cwd(payload)
        if event in ("session-start", "user-prompt") and outbox.location(repo).exists():
            if outbox.stats(repo)[0]:
                with RepoSyncLock(repo) as locked:
                    recovered = locked and current_branch(repo) == "edge" and not is_git_op_in_progress(repo) and outbox.drain(repo)
                if recovered:
                    run_sync(str(repo), "docs(memory): recover captures", quiet=True)

        if event == "session-start":
            state = load_hook_session_state(repo, payload, cwd, agent)
            state["agent"] = agent
            if cwd:
                state["cwd"] = cwd
            adopt_synthetic_empty_block(repo, state, cwd)
            save_session_state(repo, state)
            if current_branch(repo) == "edge" and has_origin(repo):
                spawn_bg_sync(repo)
        elif event == "user-prompt":
            if agent == "antigravity" and payload.get("invocationNum") is not None and str(payload["invocationNum"]).strip() != "0":
                ack()
                return 0
            prompt_text = extract_user_prompt_from_payload(payload)
            if not prompt_text and agent == "antigravity":
                prompt_text = extract_latest_turn_from_transcript(payload)[0]
            state = load_hook_session_state(repo, payload, cwd, agent)
            state["agent"] = agent
            if cwd:
                state["cwd"] = cwd
            if prompt_text and is_internal_harness_prompt(agent, prompt_text):
                state["skip_current_turn"] = True
                clear_pending_turn(state)
                save_session_state(repo, state)
                ack()
                return 0
            outbox.acknowledge(repo, state)
            stored_atts: List[str] = []
            previous_atts = state.get("pending_attachments") or []
            if not state.get("muted"):
                raw_atts = extract_attachments_from_payload(payload)
                if raw_atts:
                    active_f = state.get("active_file") if isinstance(state.get("active_file"), str) else None
                    stored_atts = ingest_attachments(repo, raw_atts, source_block_rel=active_f)
                    if stored_atts:
                        state["pending_attachments"] = merge_unique(list(state.get("pending_attachments") or []), stored_atts)
                if prompt_text or stored_atts:
                    state.pop("pending_meta", None)
                    clean_prompt = normalize_user_prompt_text(prompt_text) if prompt_text else ", ".join(Path(p).name for p in stored_atts)
                    previous = state.get("pending_user")
                    clean = redact_secrets(clean_prompt)
                    if previous and previous != clean:
                        state["earlier_inputs"] = state.get("earlier_inputs", []) + [(previous, state["pending_user_ts"], previous_atts)]
                        state["pending_attachments"] = stored_atts
                    state["input_id"] = uuid.uuid4().hex
                    state["pending_user"] = clean
                    state["pending_user_ts"] = utc_now().strftime("%Y%m%d%H%M")
                    state["last_assistant_hash"] = None
                    state["last_assistant_text"] = ""
                    state["skip_current_turn"] = False
            adopt_synthetic_empty_block(repo, state, cwd)
            parts: List[str] = []
            save_session_state(repo, state)  # A recall error must not lose the incoming turn.
            if agent in ADDITIONAL_CONTEXT_AGENTS:
                if not state.get("rules_injected"):
                    rules = read_custom_rules(repo)
                    if rules:
                        parts.append("Global rules from ~/.memory/AGENTS.md (Custom rules):\n" + rules)
                    state["rules_injected"] = True
                if not state.get("session_hint_injected"):
                    sid_val = str(state.get("session_id") or "").strip()
                    if sid_val and sid_val != "default" and not sid_val.startswith("cwd-"):
                        parts.append(f"Active memory session ID: {sid_val} (pass --session {sid_val} with memory meta/mute/unmute/rollback or --session-id {sid_val} with memory forget).")
                        state["session_hint_injected"] = True
                guardrail = build_target_branch_guardrail(cwd, repo)
                if guardrail:
                    parts.append(guardrail)
                if not state.get("muted"):
                    need_handoff = not state.get("handoff_injected")
                    if need_handoff or prompt_text:
                        conn, _ = sync_rag_db(repo)
                        try:
                            project_tag = resolve_project_tag(cwd, repo)
                            handoff_rel: Optional[str] = None
                            if need_handoff:
                                h_text, handoff_rel = build_project_handoff_context(repo, conn, cwd, project_tag, set(collect_session_files(state)))
                                if h_text:
                                    parts.append(h_text)
                                state["handoff_injected"] = True
                            if prompt_text:
                                ctx = build_rag_additional_context(conn, prompt_text, project_tag=project_tag or None, exclude_paths={handoff_rel} if handoff_rel else set())
                                if ctx:
                                    parts.append(ctx)
                                relevant = [handoff_rel] if handoff_rel else []
                                relevant.extend(re.findall(r"\((\d{4}/\d{2}/\d{14}\.md)\)", ctx))
                                try:
                                    maintenance = offer(conn, relevant)
                                except sqlite3.Error as exc:
                                    hook_log_error(repo, f"maintenance skipped: {exc}")
                                    maintenance = ""
                                if maintenance:
                                    parts.append(maintenance)
                        finally:
                            conn.close()
            save_session_state(repo, state)
            if parts:
                combined = "\n\n".join(parts)
                if agent == "antigravity":
                    emit_json({"injectSteps": [{"systemMessage": {"systemMessage": combined}}]})
                else:
                    emit_json({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": combined}})
                return 0
        elif event == "stop":
            if str(payload.get("hook_event_name") or "") in ("StopFailure", "stop_failure") or is_payload_error(payload):
                state = load_hook_session_state(repo, payload, cwd, agent)
                clear_pending_turn(state)
                save_session_state(repo, state)
                ack()
                return 0
            if agent == "antigravity":
                reason = str(payload.get("terminationReason") or "").strip().upper().replace("TERMINATION_REASON_", "")
                if payload.get("fullyIdle") is not True or reason not in ("NO_TOOL_CALL", "MODEL_STOP"):
                    ack()
                    return 0
            state = load_hook_session_state(repo, payload, cwd, agent)
            state["agent"] = agent
            if cwd:
                state["cwd"] = cwd
            if state.get("muted") or state.get("skip_current_turn"):
                state["skip_current_turn"] = False
                clear_pending_turn(state)
                save_session_state(repo, state)
                ack()
                return 0
            adopt_synthetic_empty_block(repo, state, cwd)
            user_text = state["pending_user"] if isinstance(state.get("pending_user"), str) else ""
            user_ts = state["pending_user_ts"] if isinstance(state.get("pending_user_ts"), str) else ""
            pending_atts = [str(x) for x in (state.get("pending_attachments") or []) if isinstance(x, str) and x.strip()]
            asst_text = next((flatten_content(payload.get(k)) for k in ("last_assistant_message", "prompt_response", "assistant_message", "response", "output") if flatten_content(payload.get(k))), "")
            if not asst_text.strip() or not user_text:
                tr_u, tr_a = extract_latest_turn_from_transcript(payload)
                tr_u = redact_secrets(normalize_user_prompt_text(tr_u))
                user_text = user_text or tr_u
                if not asst_text.strip() and (not tr_u or tr_u.strip() == user_text.strip()):
                    asst_text = tr_a
            if not asst_text.strip():
                ack()
                return 0
            if user_text and is_internal_harness_prompt(agent, user_text):
                clear_pending_turn(state)
                save_session_state(repo, state)
                ack()
                return 0
            if not pending_atts:
                raw_stop_atts = extract_attachments_from_payload(payload)
                if not raw_stop_atts:
                    raw_stop_atts = extract_latest_user_images_from_transcript(payload)
                if raw_stop_atts:
                    active_f = state.get("active_file") if isinstance(state.get("active_file"), str) else None
                    pending_atts = ingest_attachments(repo, raw_stop_atts, source_block_rel=active_f)
            user_text = redact_secrets(user_text) if user_text else ""
            asst_text = redact_secrets(asst_text) if asst_text else ""
            turn_hash = hashlib.sha256((user_text + "\0" + asst_text + "\0" + ",".join(pending_atts)).encode("utf-8", errors="replace")).hexdigest()
            if not state.get("pending_user") and turn_hash == state.get("last_turn_hash"):
                ack()
                return 0
            if not user_text.strip() and not pending_atts:
                ack()
                return 0
            if current_branch(repo) != "edge":
                hook_log_error(repo, f"refusing hook capture on branch '{current_branch(repo)}'")
                ack()
                return 0
            now = utc_now()
            now_ts12 = now.strftime("%Y%m%d%H%M")
            chunks = [format_turn_block("User", msg, ts or now_ts12, atts) for msg, ts, atts in state.get("earlier_inputs", [])]
            chunks.append(format_turn_block("User", user_text, user_ts or now_ts12, pending_atts))
            chunks.append(format_turn_block("Assistant", asst_text, now_ts12, []))
            try:
                evidence = tool_evidence(payload, user_text)
            except (ValueError, TypeError, OSError):
                evidence = ""
            inputs = [msg for msg, _, _ in state.get("earlier_inputs", [])] + [user_text]
            outbox.enqueue(repo, state, dict(user="\n".join(inputs), answer=asst_text, chunks=chunks,
                                             attachments=pending_atts, evidence=evidence, hash=turn_hash))
            with closing(outbox.connect(repo)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                latest = load_session_state(repo, state["session_id"])
                if latest.get("input_id") == state.get("input_id"):
                    clear_pending_turn(latest)
                    latest["last_turn_hash"] = turn_hash
                    save_session_state(repo, latest)
            with RepoSyncLock(repo, wait_sec=0.25) as locked:
                if not locked or current_branch(repo) != "edge" or is_git_op_in_progress(repo):
                    ack()
                    return 0
                captured = outbox.drain(repo)
            if captured or outbox.link_count(repo):
                run_sync(str(repo), "docs(memory): capture completed turns", wait=False, quiet=True)
        ack()
        return 0
    except Exception as exc:
        hook_log_error(repo_fallback, f"{agent}/{event_arg}: {type(exc).__name__}")
        ack()
        return 0
