"""Argparse definition and lazy subcommand dispatch for `memory`."""

import argparse
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .io_utils import default_memory_repo

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="memory", description="Vestigia is an agent-agnostic, Git-native memory framework with local FTS5 RAG and a branch delivery system.")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser, repo: bool = True, wait: bool = False, session_flag: Optional[str] = None) -> None:
        if session_flag:
            p.add_argument(session_flag, help="Explicit session ID.")
        if wait:
            p.add_argument("--wait", action="store_true", help="Wait for remote push and consolidation.")
        if repo:
            p.add_argument("--repo", help="Path to memory repository (defaults to ~/.memory).")

    p_idx = sub.add_parser("index", help="Regenerate or check the INDEX block in README.md.")
    p_idx.add_argument("--check", action="store_true", help="Exit 1 if README.md index is out of date.")
    add_common(p_idx)

    p_q = sub.add_parser("query", help="Search memory using local SQLite FTS5.")
    p_q.add_argument("text", nargs="*", help="Search keywords.")
    p_q.add_argument("--top", type=int, default=10, help="Maximum results per page (1-100, default: 10).")
    p_q.add_argument("--offset", type=int, default=0, help="Pagination offset for deep recall loops (max 100 total results).")
    p_q.add_argument("--tag", help="Filter results by exact tag.")
    p_q.add_argument("--pull", action="store_true", help="Pull remote edge before searching.")
    p_q.add_argument("--json", action="store_true", help="Output JSON.")
    add_common(p_q)

    p_l = sub.add_parser("log", help="Create or append a verbatim turn to a topic block and sync.")
    for flag, hlp in (
        ("--file", "Existing block path relative to ~/.memory (YYYY/MM/ID.md)."),
        ("--subject", "Topic title in English (required for new block)."),
        ("--agent", "Agent identifier in lowercase kebab-case (required for new block)."),
        ("--tags", "Comma-separated tags in lowercase kebab-case."),
        ("--links", "Comma-separated relative paths to related blocks."),
        ("--summary", "Updated summary in English."),
        ("--handoff", "Current state, blockers and next action in English."),
        ("--user", "Verbatim user input."),
        ("--assistant", "Verbatim assistant output."),
        ("--user-attachments", "Comma-separated attachment paths for user turn."),
        ("--assistant-attachments", "Comma-separated attachment paths for assistant turn."),
    ):
        p_l.add_argument(flag, help=hlp)
    p_l.add_argument("--stdin-json", action="store_true", help="Read JSON payload from stdin.")
    add_common(p_l, wait=True)

    p_m = sub.add_parser("meta", help="Review completed turns or switch topics.")
    mode = p_m.add_mutually_exclusive_group()
    mode.add_argument("--inspect", action="store_true", help="Read the next unreviewed batch and its snapshot token.")
    mode.add_argument("--accept", metavar="TOKEN", help="Replace metadata for the exact inspected batch.")
    p_m.add_argument("--file", help="Existing block path relative to ~/.memory (YYYY/MM/ID.md).")
    p_m.add_argument("--new", action="store_true", help="Force creation of a new topic block for the active session.")
    for flag, hlp in (
        ("--subject", "Short topic title in English."),
        ("--tags", "Comma-separated tags in lowercase kebab-case."),
        ("--links", "Comma-separated paths to related existing blocks."),
        ("--summary", "Cumulative English summary of goal, decisions, changes and verification."),
        ("--handoff", "Current state, blockers and next action in English."),
        ("--agent", "Agent identifier in lowercase kebab-case."),
    ):
        p_m.add_argument(flag, help=hlp)
    add_common(p_m, wait=True, session_flag="--session")

    p_h = sub.add_parser("hook", help="Handle native harness lifecycle hook event from stdin JSON.")
    p_h.add_argument("--agent", required=True, help="Harness agent identifier.")
    p_h.add_argument("--event", required=True, choices=["session-start", "user-prompt", "stop", "pre-tool-use"], help="Lifecycle event.")
    add_common(p_h)

    p_f = sub.add_parser("forget", help="Delete topic blocks or trim recent turns from active memory.")
    p_f.add_argument("targets", nargs="*", help="Block IDs, filenames, or relative paths to delete.")
    p_f.add_argument("--session", action="store_true", help="Delete all blocks created or updated in this session.")
    p_f.add_argument("--turns", type=int, help="Remove the last N turns from the active or --file block.")
    p_f.add_argument("--file", help="Target block for --turns.")
    p_f.add_argument("--tag", help="Delete all blocks carrying this exact tag.")
    p_f.add_argument("--mute", action="store_true", help="Also mute recording for the rest of this session.")
    add_common(p_f, wait=True, session_flag="--session-id")

    p_rb = sub.add_parser("rollback", help="Restore memory HEAD to a snapshot commit and consolidate main automatically.")
    p_rb.add_argument("ref", help="Commit hash (e.g. 443a833) or git ref.")
    p_rb.add_argument("--include-cli", action="store_true", help="Also restore src/ CLI files from target commit.")
    p_rb.add_argument("--no-consolidate", action="store_true", help="Only update edge without consolidating into main.")
    add_common(p_rb, wait=True, session_flag="--session")

    p_mu = sub.add_parser("mute", help="Stop recording turns for the active session.")
    p_mu.add_argument("--purge", action="store_true", help="Also delete blocks created or updated in this session.")
    add_common(p_mu, wait=True, session_flag="--session")

    add_common(sub.add_parser("unmute", help="Resume recording turns for the active session."), session_flag="--session")

    p_hi = sub.add_parser("history", help="List snapshot commit metadata (hashes and messages only, no diffs).")
    p_hi.add_argument("--limit", type=int, default=15, help="Maximum commits to list (default: 15).")
    p_hi.add_argument("--branch", default="edge", help="Branch to inspect (default: edge).")
    add_common(p_hi)

    p_doc = sub.add_parser("doctor", help="Check Python/FTS5, git, gh, repos, sync logs, CLI shim, and harness allowlists.")
    p_doc.add_argument("--json", action="store_true", help="Output JSON.")
    add_common(p_doc)

    sub.add_parser("pull", help="Pull remote changes into ~/.memory and ~/.attachments (or a given repo).").add_argument("repo", nargs="?", help="Optional repository path.")

    p_s = sub.add_parser("sync", help="Bidirectional sync: commit locally, push in background (or --wait), and lazy 1h consolidation.")
    p_s.add_argument("repo", nargs="?", help="Repository path (defaults to ~/.memory).")
    p_s.add_argument("--message", "-m", help="Custom Conventional Commit message.")
    p_s.add_argument("--wait", action="store_true", help="Run push/pull/consolidation synchronously.")
    p_s.add_argument("--consolidate", action="store_true", help="Push synchronously and consolidate edge -> main immediately.")
    p_s.add_argument("--bg-worker", action="store_true", help=argparse.SUPPRESS)

    p_w = sub.add_parser("watch", help="Continuously sync local and remote changes in the background.")
    p_w.add_argument("repo", nargs="?", help="Repository path (defaults to ~/.memory).")
    p_w.add_argument("--sec", type=int, default=30, help="Polling interval in seconds (min: 5, default: 30).")

    p_i = sub.add_parser("install", help="Install the global `memory` CLI, native hooks, and harness instructions.")
    p_i.add_argument("--target", help="Install or remove the fallback hook in a specific file path.")
    p_i.add_argument("--uninstall", action="store_true", help="Remove installed hooks and CLI shim.")
    p_i.add_argument("--dry-run", action="store_true", help="Show planned changes without writing.")
    p_i.add_argument("--codex-scope", choices=["auto", "system", "user"], default="auto", help="Where to install Codex hooks (default: auto; prefers trusted system scope when writable).")
    p_i.add_argument("--codex-system-only", action="store_true", help="Install, uninstall, or check only Codex system-managed hooks without touching $HOME.")
    p_i.add_argument("--check", action="store_true", help="With --codex-system-only, exit 0 if system hooks are already in the desired state, else 1.")
    p_i.add_argument("--python", dest="python_exe", help="Explicit Python executable path to embed in generated hook commands.")

    p_sc = sub.add_parser("scaffold", help="Copy or safely upgrade framework templates in memory and attachments dirs.")
    p_sc.add_argument("memory_dir", help="Destination directory for /memory.")
    p_sc.add_argument("attachments_dir", nargs="?", help="Optional destination directory for /attachments.")
    p_sc.add_argument("--force", action="store_true", help="Overwrite existing files.")
    p_sc.add_argument("--upgrade", action="store_true", help="Safely upgrade framework templates while preserving README INDEX, AGENTS.md Custom rules, .gitignore entries, and attachments manifest.json.")
    return parser

def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    mem_repo = lambda: Path(args.repo).expanduser().resolve() if args.repo else default_memory_repo()

    def _index() -> int:
        from .rag import update_index
        return update_index(mem_repo(), check=args.check)

    def _query() -> int:
        from .commands import run_query
        return run_query(mem_repo(), " ".join(args.text), args.top, args.tag, args.json, args.pull, args.offset)

    def _log() -> int:
        from .commands import run_log
        return run_log(args)

    def _meta() -> int:
        from .commands import run_meta
        return run_meta(args)

    def _hook() -> int:
        from .hooks import run_hook
        return run_hook(args.agent, args.event, args.repo)

    def _forget() -> int:
        from .commands import run_forget
        return run_forget(args)

    def _rollback() -> int:
        from .commands import run_rollback
        return run_rollback(args)

    def _mute(val: bool) -> int:
        from .commands import run_mute
        return run_mute(args, val)

    def _history() -> int:
        from .commands import run_history
        return run_history(args)

    def _doctor() -> int:
        from .installers import run_doctor
        return run_doctor(mem_repo(), args.json)

    def _pull() -> int:
        from .git_sync import run_pull
        return run_pull(args.repo)

    def _sync() -> int:
        from .git_sync import run_sync
        return run_sync(args.repo, args.message, wait=args.wait, bg_worker=args.bg_worker, consolidate=args.consolidate)

    def _watch() -> int:
        from .git_sync import run_watch
        return run_watch(args.repo, args.sec)

    def _install() -> int:
        from .installers import run_install
        return run_install(
            args.target,
            args.uninstall,
            args.dry_run,
            codex_scope=args.codex_scope,
            codex_system_only=args.codex_system_only,
            check_only=args.check,
            preferred_python=args.python_exe,
        )

    def _scaffold() -> int:
        from .installers import run_scaffold
        return run_scaffold(args.memory_dir, args.attachments_dir, args.force, upgrade=args.upgrade)

    dispatch: Dict[str, Callable[[], int]] = {
        "index": _index,
        "query": _query,
        "log": _log,
        "meta": _meta,
        "hook": _hook,
        "forget": _forget,
        "rollback": _rollback,
        "mute": lambda: _mute(True),
        "unmute": lambda: _mute(False),
        "history": _history,
        "doctor": _doctor,
        "pull": _pull,
        "sync": _sync,
        "watch": _watch,
        "install": _install,
        "scaffold": _scaffold,
    }
    from .outbox import PendingCaptureError
    try:
        return dispatch.get(args.command, lambda: 1)()
    except PendingCaptureError as exc:
        from .io_utils import err
        err(str(exc))
        return 2
