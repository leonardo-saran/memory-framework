"""Core CLI subcommands: query, log, meta, mute, forget, rollback, and history."""

import argparse
import datetime
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import outbox
from .blocks import (
    derive_subject_from_prompt,
    format_turn_block,
    is_empty_transcript_block,
    iter_block_files,
    load_block,
    resolve_block_target,
    strip_last_turns,
    update_existing_block,
    write_new_block,
)
from .constants import MAX_QUERY_RESULTS
from .git_sync import (
    RepoSyncLock,
    current_branch,
    git_out,
    git_run,
    git_toplevel,
    has_origin,
    is_dirty,
    is_git_op_in_progress,
    pull_branch,
    resolve_git_repo,
    resolve_memory_repo_edge,
    resolve_project_tag,
    resolve_rebase_conflicts,
    run_sync,
)
from .io_utils import (
    detect_role,
    err,
    merge_unique,
    normalize_list_arg,
    safe_repo_file,
    slugify,
    unlink_block,
    utc_now,
    warn,
)
from .rag import search_memory_blocks, sync_rag_db, update_index
from .security import redact_secrets
from .session import (
    clear_pending_turn,
    collect_session_files,
    resolve_active_session_state,
    save_session_state,
    track_session_file,
)

def run_query(repo: Path, query_text: str, top: int, tag_filter: Optional[str], as_json: bool, do_pull: bool, offset: int = 0) -> int:
    top, offset = max(1, min(int(top), MAX_QUERY_RESULTS)), max(0, int(offset))
    if do_pull:
        top_repo = git_toplevel(repo)
        if top_repo is not None and current_branch(top_repo) == "edge":
            with RepoSyncLock(top_repo, wait_sec=5.0) as acquired:
                if acquired and not pull_branch(top_repo, "edge", detect_role(top_repo), quiet=True)[0]:
                    warn("remote pull failed; searching local cache")
    conn, _ = sync_rag_db(repo)
    try:
        proj_tag = None if tag_filter else (resolve_project_tag(os.getcwd(), repo) or None)
        rows, total = search_memory_blocks(conn, query_text, top, tag_filter=tag_filter, project_tag=proj_tag, offset=offset)
        if as_json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return 0
        if not rows:
            if offset >= MAX_QUERY_RESULTS:
                print(f"No more matching memory blocks (max {MAX_QUERY_RESULTS} reached).")
            elif offset > 0:
                print(f"No matching memory blocks at offset {offset} (total: {total}).")
            else:
                print("No matching memory blocks.")
            return 0
        for item in rows:
            tags_s = ", ".join(item["tags"]) if item["tags"] else "(none)"  # type: ignore[arg-type]
            links_s = ", ".join(item["links"]) if item["links"] else "(none)"  # type: ignore[arg-type]
            print(f"- [{item['id']}]({item['path']}) ** {item['subject']} **\n  tags: {tags_s} | links: {links_s}")
            print(f"  turns: {item['turns']} | reviewed_turns: {item['reviewed_turns']}")
            if item["summary"]:
                print(f"  summary: {str(item['summary']).replace(chr(10), ' ')}")
            if item["handoff"]:
                print(f"  handoff: {str(item['handoff']).replace(chr(10), ' ')}")
            if item["snippet"]:
                print(f"  snippet: {item['snippet']}")
        if total > len(rows) or offset > 0:
            start_n, end_n = offset + 1, offset + len(rows)
            if end_n < total:
                print(f"Showing {start_n}-{end_n} of {total} matches (max {MAX_QUERY_RESULTS}). More results available: re-run with --offset {end_n}")
            else:
                print(f"Showing {start_n}-{end_n} of {total} matches (max {MAX_QUERY_RESULTS}).")
        return 0
    finally:
        conn.close()

def run_log(args: argparse.Namespace) -> int:
    repo = resolve_memory_repo_edge(args.repo)
    if repo is None:
        return 2
    payload: Dict[str, object] = {}
    if args.stdin_json:
        try:
            loaded = json.loads(sys.stdin.read())
            if isinstance(loaded, dict):
                payload = loaded
        except json.JSONDecodeError as exc:
            err(f"invalid JSON on stdin: {exc}")
            return 2
    opt = lambda k: str(payload[k]) if payload.get(k) is not None else getattr(args, k, None)
    lst = lambda k: [redact_secrets(item) for item in normalize_list_arg(payload[k] if k in payload else getattr(args, k, None))]
    now = utc_now()
    ts12 = now.strftime("%Y%m%d%H%M")
    raw_user, raw_asst = opt("user"), opt("assistant")
    user_text = redact_secrets(raw_user) if raw_user is not None else None
    asst_text = redact_secrets(raw_asst) if raw_asst is not None else None
    raw_sum, raw_hand = opt("summary"), opt("handoff")
    handoff = redact_secrets(raw_hand) if raw_hand is not None else None
    summary_val = redact_secrets(raw_sum) if raw_sum is not None else None
    chunks = [format_turn_block(lbl, txt, ts12, lst(att_k)) for lbl, txt, att_k in (("User", user_text, "user_attachments"), ("Assistant", asst_text, "assistant_attachments")) if txt is not None]
    with RepoSyncLock(repo, wait_sec=5) as locked:
        if not locked or is_git_op_in_progress(repo) or current_branch(repo) != "edge":
            err("memory is busy or unavailable")
            return 2
        file_rel = opt("file")
        if file_rel:
            rel_norm = file_rel.strip().replace("\\", "/")
            out_rel = update_existing_block(repo, rel_norm, None, lst("tags"), lst("links"), summary_val, chunks, handoff)
            if out_rel is None:
                err(f"topic block not found inside repo: {rel_norm}")
                return 2
        else:
            raw_subj, agent = opt("subject"), opt("agent")
            if not raw_subj or not agent:
                err("creating a new topic block requires --subject and --agent")
                return 2
            out_rel = write_new_block(repo, redact_secrets(raw_subj), redact_secrets(agent), lst("tags"), lst("links"), summary_val or "", chunks, now=now, handoff=handoff or "")
    rc = run_sync(str(repo), f"docs(memory): update {Path(out_rel).stem}", wait=args.wait)
    if rc != 0:
        return rc
    print(out_rel)
    return 0


def run_meta(args: argparse.Namespace) -> int:
    repo = resolve_memory_repo_edge(args.repo)
    if repo is None:
        return 2
    cwd = os.getcwd()
    state = resolve_active_session_state(repo, args.session, cwd)
    if state.get("muted") or state.get("skip_current_turn"):
        print("session recording is disabled; skipping metadata update")
        return 0
    if args.file and args.new:
        err("--file and --new cannot be combined")
        return 2
    active = str(state.get("active_file") or "")
    target = resolve_block_target(repo, args.file) if args.file else active
    if args.file and not target:
        err("topic block not found inside repo")
        return 2
    pending = bool(state.get("pending_user") or state.get("pending_attachments"))
    if args.inspect or args.accept is not None:
        if not args.file or not target or (args.accept is not None and args.links is None):
            err("review requires --file and acceptance requires explicit --links")
            return 2
    elif pending:
        if args.new:
            state["new_topic"] = True
            save_session_state(repo, state)
            return 0
        err("use --inspect or --accept for completed turns during a live request")
        return 2

    fields = {}
    for key in ("subject", "summary", "handoff", "agent"):
        value = getattr(args, key)
        if value is not None and value.strip():
            fields[key] = redact_secrets(value).strip()
    tags = merge_unique([], [slugify(redact_secrets(t), "").rstrip("-") for t in normalize_list_arg(args.tags)])
    links = []
    for raw in normalize_list_arg(args.links):
        link = resolve_block_target(repo, raw)
        if not link or is_empty_transcript_block(repo, link) or (link == target and not args.new):
            err("links must reference existing related blocks other than the current block")
            return 2
        links.append(link)
    links = merge_unique([], links)

    if args.inspect or args.accept is not None:
        from .review import review
        return review(repo, target, args.accept, fields, tags, links, args.wait)

    with RepoSyncLock(repo, wait_sec=5) as locked:
        if not locked or is_git_op_in_progress(repo) or current_branch(repo) != "edge":
            err("memory is busy or unavailable")
            return 2
        # Standalone CLI edits outside a live turn remain synchronous with the block write.
        if target and not safe_repo_file(repo, target):
            err("block no longer exists")
            return 2
        if not target or (args.new and not is_empty_transcript_block(repo, target)):
            now = utc_now()
            subject = fields.get("subject") or derive_subject_from_prompt("", now)
            agent = fields.get("agent") or state.get("agent") or "unknown"
            use_tags = tags or [resolve_project_tag(str(state.get("cwd") or cwd), repo) or "general"]
            out_rel = write_new_block(repo, subject, agent, use_tags, links, fields.get("summary", ""), [],
                                      now=now, handoff=fields.get("handoff", ""))
            if args.agent:
                state["agent"] = agent
        else:
            out_rel = update_existing_block(repo, target, fields.get("subject"), tags, links,
                                            fields.get("summary"), [], fields.get("handoff"))
            if not out_rel:
                err("active topic block not found inside repo")
                return 2
        if not args.file:
            state["cwd"] = state.get("cwd") or cwd
            state["active_file"] = out_rel
            state["auto_created"] = False
            track_session_file(state, out_rel)
            save_session_state(repo, state)
    rc = run_sync(str(repo), f"docs(memory): update metadata {Path(out_rel).stem}", wait=args.wait)
    if rc != 0:
        return rc
    print(out_rel)
    return 0

def run_mute(args: argparse.Namespace, mute: bool) -> int:
    repo = resolve_memory_repo_edge(args.repo)
    if repo is None:
        return 2
    with RepoSyncLock(repo, wait_sec=5) as locked:
        if not locked or is_git_op_in_progress(repo) or current_branch(repo) != "edge":
            err("memory is busy or unavailable")
            return 2
        outbox.barrier(repo)
        state = resolve_active_session_state(repo, args.session, os.getcwd())
        state["muted"] = state["skip_current_turn"] = mute
        purged = 0
        if mute:
            clear_pending_turn(state)
            if getattr(args, "purge", False):
                purged = sum(1 for rel in collect_session_files(state) if unlink_block(repo, rel))
                state["active_file"], state["session_files"] = None, []
                clear_pending_turn(state, clear_hashes=True)
        save_session_state(repo, state)
    if purged > 0:
        rc = run_sync(str(repo), "docs(memory): purge muted session", wait=args.wait)
        if rc != 0:
            return rc
        print(f"session muted and purged {purged} block(s)")
    else:
        print("session muted" if mute else "session unmuted")
    return 0


def run_forget(args: argparse.Namespace) -> int:
    repo = resolve_memory_repo_edge(args.repo)
    if repo is None:
        return 2
    with RepoSyncLock(repo, wait_sec=5) as locked:
        if not locked or is_git_op_in_progress(repo) or current_branch(repo) != "edge":
            err("memory is busy or unavailable")
            return 2
        outbox.barrier(repo)
        state = resolve_active_session_state(repo, args.session_id, os.getcwd())
        state["skip_current_turn"] = True
        clear_pending_turn(state)
        if args.mute:
            state["muted"] = True
        deleted: List[str] = []
        trimmed: List[str] = []
        to_delete: List[str] = []
        if args.session:
            to_delete.extend(r for r in collect_session_files(state) if r not in to_delete)
        if args.tag:
            needle = args.tag.strip().lower()
            for rel, path, ym, bid in iter_block_files(repo):
                if needle in [str(t).lower() for t in load_block(rel, path, ym, bid)["tags"]] and rel not in to_delete:  # type: ignore[attr-defined]
                    to_delete.append(rel)
        for raw_t in args.targets or []:
            rel = resolve_block_target(repo, raw_t)
            if rel is None:
                err(f"topic block not found: {raw_t}")
                return 2
            if rel not in to_delete:
                to_delete.append(rel)
        if args.turns is not None:
            if args.turns < 1:
                err("--turns must be positive")
                return 2
            rel_t = resolve_block_target(repo, args.file) if args.file else (state["active_file"].replace("\\", "/") if isinstance(state.get("active_file"), str) and state["active_file"].strip() else None)
            if rel_t is None:
                err(f"topic block not found: {args.file}" if args.file else "no active topic block for --turns")
                return 2
            outcome = strip_last_turns(repo, rel_t, args.turns)
            if outcome == "deleted":
                deleted.append(rel_t)
            elif outcome == "trimmed":
                trimmed.append(rel_t)
        for rel in to_delete:
            if unlink_block(repo, rel) and rel not in deleted:
                deleted.append(rel)
        if deleted:
            del_set = set(deleted)
            if isinstance(state.get("session_files"), list):
                state["session_files"] = [p for p in state["session_files"] if p not in del_set]
            if state.get("active_file") in del_set:
                state["active_file"] = None
            clear_pending_turn(state, clear_hashes=True)
        save_session_state(repo, state)
    if deleted or trimmed:
        rc = run_sync(str(repo), "docs(memory): forget requested blocks", wait=args.wait)
        if rc != 0:
            return rc
        for rel in deleted:
            print(f"deleted: {rel}")
        for rel in trimmed:
            print(f"trimmed: {rel}")
    else:
        print("nothing to forget; current turn skipped")
    return 0


def run_rollback(args: argparse.Namespace) -> int:
    repo = resolve_memory_repo_edge(args.repo)
    if repo is None:
        return 2
    with RepoSyncLock(repo, wait_sec=10.0) as acquired:
        if not acquired:
            err("memory sync lock is busy; retry rollback shortly")
            return 1
        if is_git_op_in_progress(repo):
            err("merge/rebase in progress; resolve or abort before rollback")
            return 1
        outbox.barrier(repo)
        if has_origin(repo):
            git_run(repo, ["fetch", "origin", "edge"])
            git_run(repo, ["fetch", "origin", "main"])
            remote_edge = git_out(repo, ["rev-parse", "origin/edge"])
            if remote_edge and git_run(repo, ["merge-base", "--is-ancestor", remote_edge, "HEAD"]).returncode != 0:
                if is_dirty(repo):
                    err("working tree has uncommitted changes while behind origin/edge; commit or run memory sync first")
                    return 1
                if git_run(repo, ["rebase", "origin/edge"]).returncode != 0 and not resolve_rebase_conflicts(repo, "memory"):
                    err("failed to sync remote edge before rollback")
                    return 1
                if git_run(repo, ["merge-base", "--is-ancestor", remote_edge, "HEAD"]).returncode != 0:
                    err("failed to advance HEAD onto origin/edge before rollback")
                    return 1
        full_sha = git_out(repo, ["rev-parse", "--verify", f"{args.ref}^{{commit}}"])
        if not full_sha:
            err(f"commit not found: {args.ref}")
            return 2
        short_sha = git_out(repo, ["rev-parse", "--short=7", full_sha]) or full_sha[:7]
        head_ls, tgt_ls = git_run(repo, ["ls-tree", "-r", "--name-only", "HEAD"]), git_run(repo, ["ls-tree", "-r", "--name-only", full_sha])
        if head_ls.returncode != 0 or tgt_ls.returncode != 0:
            err("failed to inspect repository trees for rollback")
            return 1
        head_paths = {p.strip() for p in head_ls.stdout.splitlines() if p.strip()}
        tgt_paths = {p.strip() for p in tgt_ls.stdout.splitlines() if p.strip()}
        if not args.include_cli:
            head_paths = {p for p in head_paths if not p.startswith("src/") and p != "scripts/memory.py"}
            tgt_paths = {p for p in tgt_paths if not p.startswith("src/") and p != "scripts/memory.py"}
        to_remove = (head_paths - tgt_paths) | {rel for rel, _p, _ym, _bid in iter_block_files(repo) if rel not in tgt_paths}
        for rel in sorted(to_remove):
            unlink_block(repo, rel)
        restore = sorted(tgt_paths)
        for i in range(0, len(restore), 100):
            co = git_run(repo, ["checkout", full_sha, "--", *restore[i : i + 100]])
            if co.returncode != 0:
                err(f"rollback checkout failed: {co.stderr.strip()}")
                return 1
        update_index(repo, quiet=True)
        conn, _ = sync_rag_db(repo)
        conn.close()
        state = resolve_active_session_state(repo, args.session, os.getcwd())
        state["active_file"], state["session_files"], state["skip_current_turn"] = None, [], True
        clear_pending_turn(state, clear_hashes=True)
        save_session_state(repo, state)
        want_consolidate = not bool(getattr(args, "no_consolidate", False))
        rc = run_sync(str(repo), f"chore(memory): rollback to {short_sha}", wait=True, consolidate=want_consolidate, _locked=True)
        if rc != 0:
            return rc
    if want_consolidate and has_origin(repo):
        edge_t = git_out(repo, ["rev-parse", "origin/edge^{tree}"])
        main_t = git_out(repo, ["rev-parse", "origin/main^{tree}"])
        if edge_t and main_t and edge_t == main_t:
            print(f"rolled back memory to {short_sha} (synced edge + main)")
        else:
            print(f"rolled back memory to {short_sha} (synced edge; main consolidation skipped)")
    else:
        print(f"rolled back memory to {short_sha} (synced edge)")
    return 0


def run_history(args: argparse.Namespace) -> int:
    top = resolve_git_repo(args.repo)
    if top is None:
        return 2
    branch, limit = args.branch or "edge", max(1, min(100, args.limit))
    res = git_run(top, ["log", "-n", str(limit), "--format=%h%x1f%at%x1f%s", branch])
    if res.returncode != 0:
        err(res.stderr.strip() or f"cannot read history for branch '{branch}'")
        return 1
    raw_lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
    if not raw_lines:
        print("No commits found.")
        return 0
    for ln in raw_lines:
        parts = ln.split("\x1f", 2)
        if len(parts) == 3 and parts[1].isdigit():
            dt_s = datetime.datetime.fromtimestamp(int(parts[1]), datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            print(f"{parts[0]} {dt_s} {parts[2]}")
        else:
            print(ln.replace("\x1f", " "))
    return 0
