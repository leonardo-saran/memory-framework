"""Exercise actual hook subprocesses and interruption boundaries."""
import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_memory import _init_memory_repo, _run_cli
from vestigia import blocks, git_sync, outbox


def turn(repo, sid, label, answer=None):
    for name, payload in [
        ("user-prompt", {"prompt": "question-" + label}),
        ("stop", {"last_assistant_message": answer or "response-" + label}),
    ]:
        result = _run_cli(["hook", "--repo", str(repo), "--agent", "codex", "--event", name],
                          json.dumps(dict(session_id=sid, cwd=str(repo.parent), **payload)))
        if result.returncode:
            raise AssertionError(result.stderr)


class Reliability(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with contextlib.redirect_stdout(io.StringIO()):
            self.repo, _ = _init_memory_repo(Path(tmp.name).resolve())

    def sync(self):
        result = _run_cli(["sync", str(self.repo), "--wait"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(outbox.stats(self.repo), (0, 0))

    def test_long_lock(self):
        lock = git_sync.RepoSyncLock(self.repo)
        with lock as acquired:
            self.assertTrue(acquired)
            os.utime(lock.lock_path, (1, 1))
            self.assertFalse(lock._is_stale(lock.lock_path))
            start = time.monotonic()
            turn(self.repo, "one", "first")
            turn(self.repo, "one", "second")
            time.sleep(max(0, 4.1 - (time.monotonic() - start)))
            self.assertEqual(outbox.stats(self.repo), (2, 0))
            self.assertFalse(blocks.iter_block_files(self.repo))
        self.sync()
        self.sync()
        row, = blocks.iter_block_files(self.repo)
        self.assertEqual(blocks.load_block(*row)["turns"], 2)
        content = row[1].read_text(encoding="utf8")
        self.assertLess(content.index("response-first"), content.index("response-second"))

    def test_interrupted_rename(self):
        write = outbox.write_lf

        def interrupted(*args, **kwargs):
            write(*args, **kwargs)
            raise SystemExit()

        with git_sync.RepoSyncLock(self.repo):
            turn(self.repo, "one", "first")
            with patch.object(outbox, "write_lf", side_effect=interrupted), self.assertRaises(SystemExit):
                outbox.drain(self.repo)
            self.assertEqual(outbox.stats(self.repo), (1, 0))
        self.sync()
        row, = blocks.iter_block_files(self.repo)
        self.assertEqual(blocks.load_block(*row)["turns"], 1)

    def test_failed_write(self):
        with git_sync.RepoSyncLock(self.repo):
            turn(self.repo, "one", "first")
            with patch.object(outbox, "write_lf", side_effect=OSError("disk full")):
                self.assertEqual(outbox.drain(self.repo), 0)
                self.assertEqual(outbox.stats(self.repo), (1, 1))
                with self.assertRaises(RuntimeError):
                    outbox.barrier(self.repo)
        self.sync()
        self.assertEqual(len(blocks.iter_block_files(self.repo)), 1)

    def test_independent_session_survives_conflict(self):
        def conflict(path, text, **kwargs):
            path.write_bytes(b"external edit")
            raise SystemExit()

        with git_sync.RepoSyncLock(self.repo):
            turn(self.repo, "one", "first")
            turn(self.repo, "two", "second")
            with patch.object(outbox, "write_lf", side_effect=conflict), self.assertRaises(SystemExit):
                outbox.drain(self.repo)
            self.assertEqual(outbox.drain(self.repo), 1)
            self.assertEqual(outbox.stats(self.repo), (1, 1))
            self.assertEqual(outbox.drain(self.repo), 0)
        result = _run_cli(["sync", str(self.repo), "--wait"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"external edit", [r[1].read_bytes() for r in blocks.iter_block_files(self.repo)])

    def test_receipt_and_repeated_input(self):
        state = {"session_id": "one", "input_id": "key", "pending_user": "stale"}
        for _ in range(2):
            outbox.enqueue(self.repo, state, {"hash": "digest"})
        self.assertEqual(outbox.stats(self.repo), (1, 0))
        outbox.acknowledge(self.repo, state)
        self.assertIsNone(state["pending_user"])
        state.update(input_id="other", pending_user="new")
        outbox.acknowledge(self.repo, state)
        self.assertEqual(state["pending_user"], "new")
