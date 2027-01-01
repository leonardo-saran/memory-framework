"""Exercise remote divergence with disposable local clones and injected Git failures."""

import contextlib
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

from test_capture import Sandbox
from test_memory import _run_git
from vestigia import git_sync as g

OK = subprocess.CompletedProcess([], 0, "ok", "")
FAIL = subprocess.CompletedProcess([], 1, "", "offline")


class Sync(Sandbox):
    def remote(self):
        bare = self.root / "remote.git"
        _run_git(self.root, ["init", "--bare", str(bare)])
        _run_git(self.repo, ["remote", "add", "origin", str(bare)])
        _run_git(self.repo, ["push", "origin", "edge", "main"])
        return bare

    def test_real_pull_refreshes_index(self):
        repo = self.repo
        self.assertEqual(g.run_pull(str(repo)), 0)
        self.assertEqual(g.run_bg_worker(self.root, "target", "dev"), 0)
        bare = self.remote()
        clone = self.root / "second"
        _run_git(self.root, ["clone", "-b", "edge", str(bare), str(clone)])
        rel = self.block()
        self.assertEqual(g.run_sync(str(repo), "publish", wait=True), 0)
        self.assertEqual(g.run_pull(str(clone)), 0)
        self.assertEqual((clone / rel).read_bytes(), (repo / rel).read_bytes())
        self.assertTrue((clone / ".memory.db").exists())
        self.assertEqual(g.run_sync(str(repo), None, wait=True), 0)
        self.assertTrue(g.consolidate_edge_to_main(repo, "memory", force=True))
        self.assertTrue(g.consolidate_edge_to_main(repo, "memory", force=True))
        with patch.object(g, "_within_consolidate_window", return_value=False):
            self.assertTrue(g.consolidate_edge_to_main(repo, "memory"))
        _run_git(repo, ["remote", "set-url", "origin", str(self.root / "absent")])
        self.assertEqual(g.run_pull(str(repo)), 1)
        self.assertFalse(g.push_with_rebase(repo, "edge", "memory"))
        self.assertFalse(g.consolidate_edge_to_main(repo, "memory", force=True))

    def test_branch_guards(self):
        repo = self.repo
        self.assertFalse(g.resolve_project_tag(""))
        self.assertFalse(g.build_target_branch_guardrail("", repo))
        self.assertFalse(g.build_target_branch_guardrail(str(repo), repo))
        with patch.object(g, "git_run", return_value=OK):
            self.assertFalse(g.build_target_branch_guardrail(str(repo), repo))
        with (
            patch.object(g, "git_out", return_value=""),
            patch.object(g, "git_toplevel", return_value=repo),
        ):
            self.assertEqual(g.resolve_project_tag(str(repo)), "memory")
        self.assertIsNone(g.resolve_memory_repo_edge(str(self.root)))
        self.assertFalse(g.is_git_op_in_progress(self.root))
        self.assertEqual(g.run_pull(str(self.root)), 2)
        self.assertEqual(g.run_sync(str(self.root), None), 2)
        with patch.object(g, "current_branch", return_value=""):
            self.assertEqual(g.run_pull(str(repo)), 2)
            self.assertEqual(g.run_watch(str(repo), 3), 2)
        with patch.object(g, "current_branch", return_value="main"):
            self.assertIsNone(g.resolve_memory_repo_edge(str(repo)))
            self.assertEqual(g.run_pull(str(repo)), 2)
            self.assertEqual(g.run_sync(str(repo), None), 2)
            with patch.object(g, "detect_role", return_value="target"):
                self.assertEqual(g.run_sync(str(repo), None), 2)
        with patch.object(g, "git_out", return_value="not a number"):
            self.assertTrue(g.is_ahead_of_origin(repo, "edge"))
            self.assertFalse(g._within_consolidate_window(repo))

    def test_lock_recovery(self):
        self.assertFalse(g._pid_alive(0))
        if os.name == "posix":
            for error, expected in [(ProcessLookupError, False), (PermissionError, True), (OSError, False)]:
                with patch.object(os, "kill", side_effect=error):
                    self.assertEqual(g._pid_alive(42), expected)
        with g.RepoSyncLock(self.root) as ok:
            self.assertTrue(ok)
        lock = g.RepoSyncLock(self.repo)
        self.assertFalse(lock._is_stale(self.root / "missing"))
        with lock as ok:
            self.assertTrue(ok)
            with patch.object(Path, "touch", side_effect=OSError):
                self.assertEqual(g.run_bg_worker(self.repo, "memory", "edge"), 0)
        lock.lock_path.write_bytes(b"")
        os.utime(lock.lock_path, (1, 1))
        with patch.object(Path, "unlink", side_effect=PermissionError):
            with g.RepoSyncLock(self.repo) as ok:
                self.assertFalse(ok)
        with g.RepoSyncLock(self.repo) as ok:
            self.assertTrue(ok)
        with (
            patch.object(g, "git_dir_path", return_value=self.repo),
            patch.object(os, "open", side_effect=OSError),
        ):
            with g.RepoSyncLock(self.repo) as ok:
                self.assertFalse(ok)

    def test_pull_pair(self):
        repo = self.repo
        busy = contextlib.nullcontext(False)
        with patch.object(g, "resolve_memory_repo_edge", return_value=None):
            self.assertEqual(g.run_pull(None), 2)
        with patch.object(g, "RepoSyncLock", return_value=busy):
            self.assertEqual(g.run_pull(str(repo)), 1)
            self.assertEqual(g.run_sync(str(repo), None), 1)
        with (
            patch.object(g, "resolve_memory_repo_edge", return_value=repo),
            patch.object(g, "git_toplevel", return_value=repo),
        ):
            self.assertEqual(g.run_pull(None), 0)
            with patch.object(g, "RepoSyncLock", side_effect=[busy, contextlib.nullcontext(True), busy]):
                self.assertEqual(g.run_pull(None), 1)
                self.assertEqual(g.run_pull(None), 1)
            with patch.object(g, "_pull_one", side_effect=[False, True, False]):
                self.assertEqual(g.run_pull(None), 1)
                self.assertEqual(g.run_pull(None), 1)

    def test_worker_reports_errors(self):
        repo = self.repo
        self.remote()
        with patch.object(g.subprocess, "Popen") as popen:
            g.spawn_bg_sync(repo)
            self.assertIn("--bg-worker", popen.call_args.args[0])
        with patch.object(g, "spawn_bg_sync") as spawn:
            self.assertEqual(g.run_sync(str(repo), None), 0)
            spawn.assert_called_once()
        with patch.object(g, "is_git_op_in_progress", return_value=True):
            self.assertEqual(g.run_sync(str(repo), None, bg_worker=True), 1)
        with patch.object(g, "update_index", return_value=2):
            self.assertEqual(g.run_sync(str(repo), None), 2)
        for method, value, ahead in [
            ("push_with_rebase", False, True),
            ("pull_branch", (False, False), False),
            ("consolidate_edge_to_main", False, False),
        ]:
            with (
                patch.object(g, "is_ahead_of_origin", return_value=ahead),
                patch.object(g, method, return_value=value),
            ):
                self.assertEqual(g.run_bg_worker(repo, "memory", "edge"), 1, method)
                self.assertEqual(g.run_sync(str(repo), None, wait=True), 1, method)
        with (
            patch.object(g, "is_dirty", return_value=True),
            patch.object(g, "git_run", return_value=FAIL),
            patch.object(g, "is_git_op_in_progress", return_value=False),
        ):
            self.assertEqual(
                g._run_sync_locked(repo, "target", "dev", None, False, False, False), (1, False)
            )

    def test_consolidation_retries(self):
        def consolidate(force=True):
            return g.consolidate_edge_to_main(self.repo, "memory", force)

        with patch.object(g, "has_origin", return_value=True):
            with patch.object(g, "git_run", return_value=OK), patch.object(g, "git_out", return_value=""):
                self.assertFalse(consolidate())
            for forced, windows, expected in [
                (True, [], False),
                (False, [False, False, True], True),
                (False, [False, False, False], False),
                (False, [False, True], True),
            ]:
                with (
                    patch.object(g, "git_out", side_effect=lambda r, a: str(a)),
                    patch.object(g, "git_run", side_effect=lambda r, a: FAIL if a[0] == "push" else OK),
                    patch.object(g, "_within_consolidate_window", side_effect=windows),
                ):
                    self.assertEqual(consolidate(forced), expected)
            with (
                patch.object(g, "git_out", side_effect=["edge", "main", "sha"]),
                patch.object(g, "git_run", side_effect=[OK, FAIL]),
            ):
                self.assertFalse(consolidate())

    def test_rebase_failures(self):
        repo = self.repo
        self.assertFalse(g._readme_conflict_only_in_index(self.root / "missing"))
        self.assertFalse(g._readme_conflict_only_in_index(Path(__file__)))
        with patch.object(g, "git_out", return_value=""):
            self.assertTrue(g.resolve_rebase_conflicts(repo, "memory"))
        with (
            patch.object(g, "git_out", return_value="README.md"),
            patch.object(g, "git_run", return_value=FAIL) as git,
            patch.object(g, "update_index", return_value=0),
            patch.object(g, "_readme_conflict_only_in_index", return_value=True),
        ):
            self.assertFalse(g.resolve_rebase_conflicts(repo, "memory"))
            self.assertEqual(git.call_args.args[1], ["rebase", "--abort"])
        with (
            patch.object(g, "git_run", side_effect=[FAIL, OK, OK, OK, OK, FAIL]),
            patch.object(g, "update_index"),
            patch.object(g, "is_dirty", return_value=True),
        ):
            self.assertFalse(g.push_with_rebase(repo, "edge", "memory"))
        with (
            patch.object(g, "has_origin", return_value=True),
            patch.object(g, "git_out", side_effect=["a", "b"]),
            patch.object(g, "git_run", side_effect=[OK, FAIL, FAIL]),
            patch.object(g, "resolve_rebase_conflicts", return_value=False),
        ):
            self.assertEqual(g.pull_branch(repo, "edge", "memory"), (False, False))

    def test_watch(self):
        for role in ["memory", "attachments"]:
            with (
                patch.object(g, "_resolve_sync_target", return_value=(self.repo, role, "edge")),
                patch.object(g, "is_dirty", return_value=False),
                patch.object(g, "run_sync") as sync,
                patch.object(g, "pull_branch") as pull,
                patch.object(g.time, "sleep", side_effect=KeyboardInterrupt) as sleep,
            ):
                self.assertEqual(g.run_watch(str(self.repo), 0), 0)
                self.assertEqual(sync.called, role == "memory")
                self.assertEqual(pull.called, role == "attachments")
                sleep.assert_called_once_with(5)

    def test_worker_coalesces_and_bounds_retries(self):
        marker = self.repo / ".git" / "memory-sync.pending"
        with (
            patch.object(g, "has_origin", return_value=True),
            patch.object(g, "is_ahead_of_origin", return_value=True),
            patch.object(g, "push_with_rebase", return_value=True),
            patch.object(
                g, "consolidate_edge_to_main", side_effect=lambda *args: marker.touch() or True
            ) as sync,
        ):
            self.assertEqual(g.run_bg_worker(self.repo, "memory", "edge"), 0)
            self.assertEqual(sync.call_count, 5)
        self.assertEqual(g.run_bg_worker(self.repo, "memory", "edge"), 0)
        self.assertFalse(marker.exists())

    def test_quiet_errors(self):
        repo = self.repo
        for role, branch in [("target", "main"), ("memory", "main"), ("memory", "")]:
            with (
                patch.object(g, "current_branch", return_value=branch),
                patch.object(g, "detect_role", return_value=role),
                patch.object(g, "err") as err,
            ):
                self.assertEqual(g.run_sync(str(repo), None, quiet=True), 2)
                err.assert_not_called()
        with patch.object(g, "RepoSyncLock", return_value=contextlib.nullcontext(False)):
            self.assertEqual(g.run_sync(str(repo), None, quiet=True), 1)
        with patch.object(g, "is_git_op_in_progress", return_value=True):
            self.assertEqual(g.run_sync(str(repo), None, quiet=True), 1)
        with (
            patch.object(g, "is_dirty", return_value=True),
            patch.object(g, "git_run", return_value=FAIL),
            patch.object(g, "is_git_op_in_progress", return_value=False),
        ):
            self.assertEqual(
                g._run_sync_locked(repo, "target", "dev", None, False, True, False), (1, False)
            )
        with patch.object(g, "has_origin", return_value=True):
            for outputs, result, expected in [([], FAIL, (False, False)), (["a", ""], OK, (False, False))]:
                with (
                    patch.object(g, "git_out", side_effect=outputs or ["a"]),
                    patch.object(g, "git_run", return_value=result),
                ):
                    self.assertEqual(g.pull_branch(repo, "edge", "memory", quiet=True), expected)
            with (
                patch.object(g, "git_out", side_effect=["a", "b", "b"]),
                patch.object(g, "git_run", side_effect=[OK, FAIL, OK]),
            ):
                self.assertEqual(g.pull_branch(repo, "dev", "target", quiet=True), (True, True))
        with (
            patch.object(g, "git_out", return_value="README.md"),
            patch.object(g, "git_run", return_value=OK),
            patch.object(g, "_readme_conflict_only_in_index", return_value=True),
            patch.object(g, "update_index", return_value=2),
        ):
            self.assertFalse(g.resolve_rebase_conflicts(repo, "memory"))
        with patch.object(g, "git_run", side_effect=[FAIL, OK, OK, OK]):
            self.assertTrue(g.push_with_rebase(repo, "dev", "target"))

    def test_target_repo_sync_and_watch(self):
        target = self.root / "project"
        _run_git(self.root, ["init", "-b", "dev", str(target)])
        _run_git(target, ["commit", "--allow-empty", "-m", "initial"])
        self.assertEqual(g.run_sync(str(target), None, wait=True, quiet=True), 0)
        with patch.object(g.time, "sleep", side_effect=KeyboardInterrupt):
            self.assertEqual(g.run_watch(str(target), 10), 0)
        with (
            patch.object(g, "has_origin", return_value=True),
            patch.object(g, "is_ahead_of_origin", return_value=False),
            patch.object(g, "pull_branch", return_value=(True, True)),
        ):
            self.assertEqual(g.run_sync(str(target), None, wait=True), 0)
        with (
            patch.object(g, "resolve_memory_repo_edge", return_value=self.repo),
            patch.object(g, "git_toplevel", return_value=None),
        ):
            self.assertEqual(g.run_pull(None), 0)
        with patch.object(g, "git_run", return_value=FAIL) as run:
            g._sync_local_main_ref(target, "stub")
            self.assertEqual(run.call_count, 2)

    def test_windows_process_api_failures(self):
        import ctypes

        with patch.object(g, "os") as platform, patch.object(ctypes, "windll", create=True) as dll:
            platform.name = "nt"
            kernel = dll.kernel32
            kernel.OpenProcess.side_effect = [0, 42, OSError()]
            kernel.GetExitCodeProcess.return_value = False
            self.assertFalse(g._pid_alive(42))
            self.assertFalse(g._pid_alive(42))
            kernel.CloseHandle.assert_called_once_with(42)
            self.assertTrue(g._pid_alive(42))
            with patch.object(g.subprocess, "Popen") as start:
                g.spawn_bg_sync(self.repo)
                self.assertIn("creationflags", start.call_args.kwargs)
        lock = g.RepoSyncLock(self.repo)
        with patch.object(Path, "unlink", side_effect=PermissionError):
            with lock as acquired:
                self.assertTrue(acquired)
        self.assertTrue(lock.lock_path.exists())
