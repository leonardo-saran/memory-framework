"""Git repository helpers, cross-process locking, rebase sync, consolidation, and watch."""

import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .blocks import iter_block_files
from .constants import (
    CONSOLIDATE_INTERVAL_SEC,
    GENERIC_NON_PROJECT_DIRS,
    INDEX_END,
    INDEX_START,
    LOCK_STALE_SEC,
    PROTECTED_TARGET_BRANCHES,
    SCRIPT_PATH,
)
from .io_utils import (
    default_attachments_repo,
    default_memory_repo,
    detect_role,
    err,
    hook_state_dir,
    record_sync_status,
    read_lf,
    slugify,
    sync_log,
    utc_now,
    warn,
)
from .rag import sync_rag_db, update_index

def git_run(repo: Path, args: List[str], env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    return subprocess.run(["git", *args], cwd=str(repo), env=full_env, text=True, capture_output=True)


def git_out(repo: Path, args: List[str]) -> str:
    res = git_run(repo, args)
    return res.stdout.strip() if res.returncode == 0 else ""


def git_toplevel(path: Path) -> Optional[Path]:
    top = git_out(path, ["rev-parse", "--show-toplevel"]) if path.exists() else ""
    return Path(top).resolve() if top else None


def resolve_project_tag(cwd: str, memory_repo: Optional[Path] = None) -> str:
    if not cwd or not cwd.strip():
        return ""
    p = Path(cwd).expanduser().resolve()
    mem_resolved = memory_repo.resolve() if memory_repo is not None else None
    att_resolved = default_attachments_repo(memory_repo).resolve() if memory_repo is not None else None
    if (
        p == p.parent
        or p == Path.home().resolve()
        or (mem_resolved is not None and (p == mem_resolved or mem_resolved in p.parents))
        or (att_resolved is not None and (p == att_resolved or att_resolved in p.parents))
    ):
        return ""
    if p.is_dir():
        common = git_out(p, ["rev-parse", "--git-common-dir"])
        if common:
            gd = Path(common)
            gd = (p / gd).resolve() if not gd.is_absolute() else gd.resolve()
            if gd.name == ".git" and gd.parent != gd.parent.parent:
                return slugify(gd.parent.name, "")
        top = git_toplevel(p)
        if top and top != top.parent:
            return slugify(top.name, "")
    slug = slugify(p.name, "")
    return "" if slug in GENERIC_NON_PROJECT_DIRS else slug


def build_target_branch_guardrail(cwd: str, memory_repo: Path) -> str:
    if not cwd or not cwd.strip():
        return ""
    p = Path(cwd).expanduser()
    if not p.is_dir():
        return ""
    res = git_run(p, ["rev-parse", "--show-toplevel", "--abbrev-ref", "HEAD"])
    if res.returncode != 0:
        return ""
    lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
    if len(lines) < 2:
        return ""
    top = Path(lines[0]).resolve()
    branch = lines[1]
    if branch not in ("main", "master", "edge"):
        return ""
    mem_resolved = memory_repo.resolve()
    att_resolved = default_attachments_repo(memory_repo).resolve()
    if top == mem_resolved or mem_resolved in top.parents or top == att_resolved or att_resolved in top.parents:
        return ""
    return (
        f"Target repository delivery guardrail: '{top.name}' is currently on protected branch '{branch}'.\n"
        "Before editing files or delegating writing subagents, ensure branch `edge` exists and switch/create "
        "`<username>/<type>/<slug>` from `origin/edge` (use separate `git worktree` directories and branches for "
        "parallel or delegated writing subagents, and pass each subagent its assigned worktree path and branch). "
        "Never edit code directly on `main`, `master`, or `edge`."
    )


def git_dir_path(repo: Path) -> Optional[Path]:
    raw = git_out(repo, ["rev-parse", "--git-dir"])
    if not raw:
        return None
    p = Path(raw)
    return p.resolve() if p.is_absolute() else (repo / p).resolve()


def is_git_op_in_progress(repo: Path) -> bool:
    gd = git_dir_path(repo)
    if gd is None:
        return False
    return any((gd / marker).exists() for marker in ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"))


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return False
            code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            kernel32.CloseHandle(handle)
            return bool(ok) and code.value == 259
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


class RepoSyncLock:
    def __init__(self, repo: Path, wait_sec: float = 0.0, touch_pending: bool = False) -> None:
        self.repo = repo
        self.wait_sec = max(0.0, float(wait_sec))
        self.touch_pending = touch_pending
        self.lock_path: Optional[Path] = None
        self.pending_path: Optional[Path] = None
        self.acquired = False

    def _is_stale(self, lock_path: Path) -> bool:
        try:
            age = time.time() - lock_path.stat().st_mtime
            if age > 2.0:
                raw_pid = lock_path.read_text(encoding="ascii", errors="ignore").strip()
                if raw_pid.isdigit():
                    return not _pid_alive(int(raw_pid))
                return age > LOCK_STALE_SEC
        except OSError:
            return False
        return False

    def __enter__(self) -> bool:
        gd = git_dir_path(self.repo)
        if gd is None or not gd.is_dir():
            self.acquired = True
            return True
        self.lock_path = gd / "memory-sync.lock"
        self.pending_path = gd / "memory-sync.pending"
        deadline = time.monotonic() + self.wait_sec
        while True:
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    os.write(fd, str(os.getpid()).encode("ascii"))
                finally:
                    os.close(fd)
                self.acquired = True
                return True
            except FileExistsError:
                if self._is_stale(self.lock_path):
                    try:
                        self.lock_path.unlink(missing_ok=True)
                    except OSError:
                        return False
                    continue
                if time.monotonic() >= deadline:
                    if self.touch_pending and self.pending_path is not None:
                        try:
                            self.pending_path.touch()
                        except OSError:
                            pass
                    return False
                time.sleep(0.1)
            except OSError:
                return False

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        if self.acquired and self.lock_path is not None:
            try:
                self.lock_path.unlink(missing_ok=True)
            except OSError:
                pass
            self.acquired = False


def has_origin(repo: Path) -> bool:
    return git_run(repo, ["remote", "get-url", "origin"]).returncode == 0


def current_branch(repo: Path) -> str:
    return git_out(repo, ["rev-parse", "--abbrev-ref", "HEAD"])


def is_dirty(repo: Path) -> bool:
    return bool(git_out(repo, ["status", "--porcelain"]))


def is_ahead_of_origin(repo: Path, branch: str) -> bool:
    cnt = git_out(repo, ["rev-list", "--count", f"origin/{branch}..HEAD"])
    try:
        return int(cnt) > 0 if cnt else True
    except ValueError:
        return True


def resolve_git_repo(repo_arg: Optional[str], quiet: bool = False) -> Optional[Path]:
    raw = Path(repo_arg).expanduser().resolve() if repo_arg else default_memory_repo()
    top = git_toplevel(raw)
    if top is None and not quiet:
        err(f"not a git repository: {raw}")
    return top


def resolve_memory_repo_edge(repo_arg: Optional[str]) -> Optional[Path]:
    top = resolve_git_repo(repo_arg)
    if top is None:
        return None
    branch = current_branch(top)
    if branch != "edge":
        err(f"refusing operation on branch '{branch}'; switch to 'edge'")
        return None
    return top


def _resolve_sync_target(repo_arg: Optional[str], action: str, quiet: bool = False) -> Optional[Tuple[Path, str, str]]:
    repo = resolve_git_repo(repo_arg, quiet=quiet)
    if repo is None:
        return None
    role, branch = detect_role(repo), current_branch(repo)
    if not branch:
        if not quiet:
            err(f"cannot determine branch in {repo}")
        return None
    if role == "target" and branch in PROTECTED_TARGET_BRANCHES:
        if not quiet:
            err(f"refusing to {action} protected branch '{branch}' in target repo {repo}; switch to <username>/<type>/<slug>")
        return None
    if role in ("memory", "attachments") and branch != "edge":
        if not quiet:
            err(f"refusing to {action} {role} repo on branch '{branch}'; switch to 'edge'")
        return None
    return repo, role, branch


def _readme_conflict_only_in_index(readme_path: Path) -> bool:
    try:
        text = read_lf(readme_path)
    except OSError:
        return False
    si = text.find(INDEX_START)
    ei = text.find(INDEX_END)
    if si < 0 or ei < si:
        return False
    outside = text[:si] + "\n" + text[ei + len(INDEX_END) :]
    return not any(ln.startswith(("<<<<<<<", "=======", ">>>>>>>")) for ln in outside.splitlines())


def resolve_rebase_conflicts(repo: Path, role: str) -> bool:
    for _ in range(20):
        files = [f.strip() for f in git_out(repo, ["diff", "--name-only", "--diff-filter=U"]).splitlines() if f.strip()]
        if not files:
            return True
        if role == "memory" and files == ["README.md"] and _readme_conflict_only_in_index(repo / "README.md"):
            git_run(repo, ["checkout", "--ours", "README.md"])
            if update_index(repo, quiet=True) == 0:
                git_run(repo, ["add", "README.md"])
                if git_run(repo, ["rebase", "--continue"], env={"GIT_EDITOR": "true"}).returncode == 0:
                    return True
                continue
        git_run(repo, ["rebase", "--abort"])
        msg = f"rebase conflict in {files}; aborted cleanly"
        sync_log(repo, msg)
        err(msg)
        return False
    git_run(repo, ["rebase", "--abort"])
    sync_log(repo, "rebase conflict loop exceeded limit; aborted cleanly")
    return False


def pull_branch(repo: Path, branch: str, role: str, quiet: bool = False) -> Tuple[bool, bool]:
    if not has_origin(repo):
        return True, False
    before = git_out(repo, ["rev-parse", "HEAD"])
    fr = git_run(repo, ["fetch", "origin", branch])
    if fr.returncode != 0:
        sync_log(repo, f"fetch origin {branch} failed: {fr.stderr.strip()}")
        if not quiet:
            err(f"fetch origin {branch} failed")
        return False, False
    remote_sha = git_out(repo, ["rev-parse", f"origin/{branch}"])
    if not remote_sha:
        return False, False
    if before == remote_sha or git_run(repo, ["merge-base", "--is-ancestor", remote_sha, "HEAD"]).returncode == 0:
        return True, False
    if git_run(repo, ["rebase", f"origin/{branch}"]).returncode != 0 and not resolve_rebase_conflicts(repo, role):
        return False, False
    after = git_out(repo, ["rev-parse", "HEAD"])
    updated = after != before
    if updated and role == "memory":
        update_index(repo, quiet=quiet)
        conn, _ = sync_rag_db(repo)
        conn.close()
    if updated and not quiet:
        print(f"pulled {role} ({branch}: {before[:7]} -> {after[:7]})")
    return True, updated


def push_with_rebase(repo: Path, branch: str, role: str) -> bool:
    push = git_run(repo, ["push", "-u", "origin", branch])
    if push.returncode == 0:
        return True
    fr = git_run(repo, ["fetch", "origin", branch])
    if fr.returncode != 0:
        msg = f"push failed and fetch failed: {push.stderr.strip()}"
        sync_log(repo, msg)
        err(msg)
        return False
    if git_run(repo, ["rebase", f"origin/{branch}"]).returncode != 0 and not resolve_rebase_conflicts(repo, role):
        return False
    if role == "memory":
        update_index(repo, quiet=True)
        if is_dirty(repo):
            git_run(repo, ["add", "README.md"])
            git_run(repo, ["commit", "-m", "docs(memory): refresh index after rebase"])
    push2 = git_run(repo, ["push", "-u", "origin", branch])
    if push2.returncode != 0:
        msg = f"push failed after rebase: {push2.stderr.strip()}"
        sync_log(repo, msg)
        err(msg)
        return False
    return True


def _within_consolidate_window(repo: Path) -> bool:
    ts = git_out(repo, ["show", "-s", "--format=%ct", "origin/main"])
    try:
        return bool(ts) and (int(time.time()) - int(ts) < CONSOLIDATE_INTERVAL_SEC)
    except ValueError:
        return False


def _sync_local_main_ref(repo: Path, commit_sha: str) -> None:
    git_run(repo, ["update-ref", "refs/remotes/origin/main", commit_sha])
    if git_run(repo, ["show-ref", "--verify", "--quiet", "refs/heads/main"]).returncode == 0 and current_branch(repo) != "main":
        git_run(repo, ["update-ref", "refs/heads/main", commit_sha])


def consolidate_edge_to_main(repo: Path, scope: str, force: bool = False) -> bool:
    if not has_origin(repo):
        return True
    if not force:
        if _within_consolidate_window(repo):
            return True
        head_t, main_t = git_out(repo, ["rev-parse", "HEAD^{tree}"]), git_out(repo, ["rev-parse", "origin/main^{tree}"])
        if head_t and main_t and head_t == main_t:
            return True
    attempts = 2 if force else 1
    for attempt in range(attempts):
        fr = git_run(repo, ["fetch", "origin", "edge", "main"])
        if fr.returncode != 0:
            sync_log(repo, f"consolidation fetch failed: {fr.stderr.strip()}")
            return False
        edge_tree = git_out(repo, ["rev-parse", "origin/edge^{tree}"])
        main_tree = git_out(repo, ["rev-parse", "origin/main^{tree}"])
        main_head = git_out(repo, ["rev-parse", "origin/main"])
        if not (edge_tree and main_tree and main_head):
            return False
        if edge_tree == main_tree:
            _sync_local_main_ref(repo, main_head)
            if force:
                print(f"{scope} main already matches edge")
            return True
        if not force and (not git_out(repo, ["show", "-s", "--format=%ct", "origin/main"]) or _within_consolidate_window(repo)):
            return True
        cm = git_run(repo, ["commit-tree", edge_tree, "-p", main_head, "-m", f"chore({scope}): consolidate edge snapshot"])
        if cm.returncode != 0:
            msg = f"commit-tree failed: {cm.stderr.strip()}"
            sync_log(repo, msg)
            warn(msg)
            return False
        new_commit = cm.stdout.strip()
        push_r = git_run(repo, ["push", "origin", f"{new_commit}:refs/heads/main"])
        if push_r.returncode == 0:
            _sync_local_main_ref(repo, new_commit)
            print(f"consolidated edge -> main ({new_commit[:7]})")
            return True
        if force and attempt == 0:
            continue
        git_run(repo, ["fetch", "origin", "main"])
        if not force and _within_consolidate_window(repo):
            print("consolidation already performed by another writer")
            return True
        msg = f"consolidation push skipped: {push_r.stderr.strip()}"
        sync_log(repo, msg)
        warn(msg)
        return False
    return False


def _pull_one(repo: Path, role: str, branch: str, quiet: bool = False) -> bool:
    ok, updated = pull_branch(repo, branch, role, quiet=quiet)
    if ok and not updated and not quiet:
        print(f"{role} ({branch}) up to date")
    return ok


def run_pull(repo_arg: Optional[str]) -> int:
    if repo_arg:
        repo = resolve_git_repo(repo_arg)
        if repo is None:
            return 2
        role, branch = detect_role(repo), current_branch(repo)
        if not branch:
            err(f"cannot determine branch in {repo}")
            return 2
        if role in ("memory", "attachments") and branch != "edge":
            err(f"refusing to pull {role} repo on branch '{branch}'; switch to 'edge'")
            return 2
        with RepoSyncLock(repo, wait_sec=10.0) as acquired:
            if not acquired:
                err(f"sync lock busy in {repo}")
                return 1
            return 0 if _pull_one(repo, role, branch) else 1
    mem_repo = resolve_memory_repo_edge(None)
    if mem_repo is None:
        return 2
    with RepoSyncLock(mem_repo, wait_sec=10.0) as acquired:
        if not acquired:
            err("memory sync lock is busy")
            return 1
        if not _pull_one(mem_repo, "memory", "edge"):
            return 1
        conn, _ = sync_rag_db(mem_repo)
        conn.close()
    att_repo = git_toplevel(Path.home() / ".attachments")
    if att_repo is not None and current_branch(att_repo) == "edge":
        with RepoSyncLock(att_repo, wait_sec=10.0) as acquired:
            if not acquired:
                err("attachments sync lock is busy")
                return 1
            if not _pull_one(att_repo, "attachments", "edge"):
                return 1
    return 0

def spawn_bg_sync(repo: Path) -> None:
    kwargs: Dict[str, object] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "close_fds": True}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0x8) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen([sys.executable, str(SCRIPT_PATH), "sync", str(repo), "--bg-worker"], **kwargs)  # type: ignore[arg-type]


def run_bg_worker(repo: Path, role: str, branch: str) -> int:
    gd = git_dir_path(repo)
    if gd is None or not gd.is_dir():
        return 0
    pending_path = gd / "memory-sync.pending"
    with RepoSyncLock(repo, wait_sec=0.0, touch_pending=True) as acquired:
        if not acquired:
            return 0
        had_error = False
        last_detail = ""
        for _ in range(5):
            pending_path.unlink(missing_ok=True)
            if is_git_op_in_progress(repo):
                had_error = True
                last_detail = "git merge/rebase in progress"
                sync_log(repo, f"bg_worker skipped: {last_detail}")
                break
            if has_origin(repo):
                if is_ahead_of_origin(repo, branch):
                    if not push_with_rebase(repo, branch, role):
                        had_error = True
                        last_detail = "push_with_rebase failed (see sync.log)"
                else:
                    ok, _upd = pull_branch(repo, branch, role, quiet=True)
                    if not ok:
                        had_error = True
                        last_detail = "pull_branch failed (see sync.log)"
                if role in ("memory", "attachments") and not had_error:
                    if not consolidate_edge_to_main(repo, role):
                        had_error = True
                        last_detail = "consolidation failed (see sync.log)"
            if not pending_path.exists():
                break
        record_sync_status(repo, not had_error, last_detail)
        return 0 if not had_error else 1


def _run_sync_locked(repo: Path, role: str, branch: str, message: Optional[str], wait: bool, quiet: bool, consolidate: bool) -> Tuple[int, bool]:
    if is_git_op_in_progress(repo):
        if not quiet:
            err(f"git merge/rebase in progress in {repo}; resolve it before syncing")
        sync_log(repo, "sync refused: git merge/rebase in progress")
        return 1, False
    if role == "memory":
        from . import outbox
        outbox.drain(repo, force=wait, limit=-1 if wait else 32)
        if wait and outbox.stats(repo)[0] > outbox.link_count(repo):
            err("pending capture requires recovery")
            return 1, False
    if role == "memory" and update_index(repo, quiet=quiet) == 2:
        return 2, False
    committed = False
    if is_dirty(repo):
        git_run(repo, ["add", "-A"])
        default_msg = {
            "target": f"chore(wip): auto-checkpoint {utc_now().strftime('%Y%m%d%H%M%S')}",
            "memory": "docs(memory): sync session blocks",
        }.get(role, "chore(attachments): sync binary assets")
        cm = git_run(repo, ["commit", "-m", message or default_msg])
        if cm.returncode != 0:
            if not quiet:
                err(f"commit failed: {cm.stderr.strip()}")
            sync_log(repo, f"commit failed: {cm.stderr.strip()}")
            return 1, False
        committed = True
    if not wait:
        return 0, committed
    if has_origin(repo):
        if committed or is_ahead_of_origin(repo, branch):
            if not push_with_rebase(repo, branch, role):
                record_sync_status(repo, False, "push_with_rebase failed (see sync.log)")
                return 1, committed
            if not quiet:
                print(f"synced {role} on {branch}" if committed else f"pushed pending commits for {role} on {branch}")
        else:
            ok, updated = pull_branch(repo, branch, role, quiet=quiet)
            if not ok:
                record_sync_status(repo, False, "pull_branch failed (see sync.log)")
                return 1, committed
            if not updated and not quiet:
                print(f"{role} ({branch}) clean")
    elif not quiet:
        print(f"synced {role} on {branch}" if committed else f"{role} ({branch}) clean")
    cons_ok = True
    if role in ("memory", "attachments"):
        cons_ok = consolidate_edge_to_main(repo, role, force=consolidate)
    record_sync_status(repo, cons_ok, "" if cons_ok else "consolidation failed (see sync.log)")
    return (0 if cons_ok else 1), committed


def run_sync(repo_arg: Optional[str], message: Optional[str], wait: bool = False, bg_worker: bool = False, quiet: bool = False, consolidate: bool = False, _locked: bool = False) -> int:
    wait = wait or consolidate
    target = _resolve_sync_target(repo_arg, "auto-sync" if not bg_worker else "sync", quiet=quiet)
    if target is None:
        return 2
    repo, role, branch = target
    if bg_worker:
        return run_bg_worker(repo, role, branch)
    if _locked:
        rc, _committed = _run_sync_locked(repo, role, branch, message, wait, quiet, consolidate)
        return rc
    with RepoSyncLock(repo, wait_sec=10.0) as acquired:
        if not acquired:
            if not quiet:
                err(f"sync lock busy in {repo}; retry shortly")
            return 1
        rc, committed = _run_sync_locked(repo, role, branch, message, wait, quiet, consolidate)
    if rc == 0 and not wait:
        if has_origin(repo):
            spawn_bg_sync(repo)
        if not quiet:
            print(f"committed {role} ({branch}); syncing in background" if committed else f"{role} ({branch}) clean; checking remote in background")
    return rc


def run_watch(repo_arg: Optional[str], sec: int) -> int:
    interval = max(5, sec)
    target = _resolve_sync_target(repo_arg, "watch")
    if target is None:
        return 2
    repo, role, branch = target
    print(f"watching {repo} ({role}, branch={branch}) every {interval}s; Ctrl+C to stop")
    try:
        while True:
            if role == "memory" or is_dirty(repo):
                run_sync(str(repo), None, wait=True)
            else:
                pull_branch(repo, "edge" if role in ("memory", "attachments") else branch, role)
                if role in ("memory", "attachments"):
                    consolidate_edge_to_main(repo, role)
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\nwatch stopped")
        return 0
