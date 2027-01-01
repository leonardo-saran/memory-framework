"""CLI behavior against disposable memory repositories."""

import contextlib
import io
import os
import sqlite3
from pathlib import Path
from unittest.mock import patch

from test_capture import Sandbox
from test_sync import OK, FAIL
from vestigia import cli, commands, git_sync, outbox, rag, session, io_utils as fs


class Operations(Sandbox):
    def run_cli(self, *args, rc=0, repo=None):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            actual = cli.main([*args, "--repo", str(repo or self.repo)])
        self.assertEqual(actual, rc, args)
        return stream.getvalue()

    def test_forget_validation_before_deletion(self):
        rel = self.block()
        for count in ["0", "-1"]:
            self.run_cli("forget", "--file", rel, "--turns", count, rc=2)
        self.run_cli("forget", "missing", "--file", rel, "--turns", "1", rc=2)
        self.assertTrue((self.repo / rel).exists())
        self.run_cli("forget", "--turns", "1", rc=2)
        self.run_cli("log", "--file", rel, "--user", "more", "--assistant", "private")
        self.assertIn("trimmed", self.run_cli("forget", "--turns", "1", "--file", rel))
        self.assertNotIn("private", (self.repo / rel).read_text(encoding="utf8"))
        self.assertIn("deleted", self.run_cli("forget", "--turns", "1", "--file", rel))
        self.assertFalse((self.repo / rel).exists())
        self.assertIn("nothing", self.run_cli("forget", "--mute", "--session-id", "s"))
        self.assertTrue(session.load_session_state(self.repo, "s")["muted"])

    def test_forget_scopes_and_purge(self):
        first = self.block()
        second = self.block()
        state = dict(session_id="s", session_files=[first], active_file=first)
        session.save_session_state(self.repo, state)
        self.run_cli("forget", "--session-id", "s", "--session")
        self.assertIsNone(session.load_session_state(self.repo, "s")["active_file"])
        self.assertTrue((self.repo / second).exists())
        self.run_cli("forget", "--tag", "Redis")
        self.assertFalse((self.repo / second).exists())
        with patch.object(commands, "run_sync", return_value=1):
            self.run_cli("forget", self.block(), rc=1)
        for code in (0, 1):
            rel = self.block()
            session.save_session_state(self.repo, dict(session_id="s", active_file=rel))
            with patch.object(commands, "run_sync", return_value=code):
                self.run_cli("mute", "--session", "s", "--purge", rc=code)
            self.assertFalse((self.repo / rel).exists())
            self.assertIn("disabled", self.run_cli("meta", "--session", "s"))
        with patch.object(outbox, "barrier", side_effect=outbox.PendingCaptureError("pending")):
            self.run_cli("forget", rc=2)

    def test_reject_invalid_requests(self):
        for op in ["meta", "log", "forget", "mute", "rollback", "history"]:
            args = [op, "HEAD"] if op == "rollback" else [op]
            self.run_cli(*args, repo=self.root, rc=2)
            if op != "history":
                with patch.object(commands, "RepoSyncLock", return_value=contextlib.nullcontext(False)):
                    self.run_cli(*args, rc=1 if op == "rollback" else 2)
        with patch("sys.stdin", io.StringIO("{")):
            self.run_cli("log", "--stdin-json", rc=2)
        self.run_cli("log", rc=2)
        self.run_cli("log", "--file", "absent", rc=2)
        rel = self.block()
        for args in [
            ["--file", rel, "--new"],
            ["--file", "missing"],
            ["--inspect"],
            ["--links", "missing"],
        ]:
            self.run_cli("meta", *args, rc=2)
        for method in ["safe_repo_file", "update_existing_block"]:
            with patch.object(commands, method, return_value=None):
                self.run_cli("meta", "--file", rel, rc=2)
        with patch.object(commands, "run_sync", return_value=1):
            self.run_cli("meta", "--agent", "pi", rc=1)
            self.run_cli("log", "--file", rel, rc=1)
        self.run_cli("history", "--branch", "no-such-branch", rc=1)
        with patch.object(commands, "git_run", return_value=OK):
            self.assertEqual(self.run_cli("history").strip(), "ok")

    def test_rollback_guards(self):
        self.run_cli("rollback", "bad-ref", rc=2)
        with patch.object(commands, "is_git_op_in_progress", return_value=True):
            self.run_cli("rollback", "HEAD", rc=1)
        for replies in [[FAIL, FAIL], [OK, OK, FAIL]]:
            with patch.object(commands, "git_run", side_effect=replies):
                self.run_cli("rollback", "HEAD", rc=1)
        with patch.object(commands, "run_sync", return_value=1):
            self.run_cli("rollback", "HEAD", rc=1)
        with (
            patch.object(commands, "has_origin", return_value=True),
            patch.object(commands, "git_out", return_value="abc"),
        ):
            for dirty, rebase in [(True, False), (False, False), (False, True)]:
                with (
                    patch.object(commands, "git_run", return_value=FAIL),
                    patch.object(commands, "is_dirty", return_value=dirty),
                    patch.object(commands, "resolve_rebase_conflicts", return_value=rebase),
                ):
                    self.run_cli("rollback", "HEAD", rc=1)

    def test_search_pages_and_removal(self):
        self.assertIn("No entries", rag.build_index_markdown(self.repo))
        self.assertEqual(rag.update_index(self.root), 2)
        fs.write_lf(self.root / "README.md", "no markers")
        self.assertEqual(rag.update_index(self.root), 2)
        first = self.block()
        self.block()
        self.run_cli("index", "--check", rc=1)
        self.run_cli("index")
        self.run_cli("log", "--file", first, "--handoff", "next")
        with patch.object(commands, "pull_branch", return_value=(False, False)):
            self.assertIn("More results", self.run_cli("query", "answer", "--pull", "--top", "1"))
        self.assertIn("handoff: next", self.run_cli("query", "answer"))
        self.assertIn("No matching", self.run_cli("query", "--tag", "missing"))
        self.assertIn("offset", self.run_cli("query", "--offset", "5"))
        self.assertIn("max", self.run_cli("query", "--offset", "10000"))
        (self.repo / first).unlink()
        db, n = rag.sync_rag_db(self.repo)
        with contextlib.closing(db):
            self.assertEqual(n, 1)
            self.assertEqual(db.execute("SELECT count(*) FROM docs_fts").fetchone()[0], 1)
            self.assertEqual(rag.build_project_handoff_context(self.repo, db, "", "", set()), ("", None))
        self.assertEqual(cli.main(["pull", str(self.repo)]), 0)
        with patch.object(git_sync.time, "sleep", side_effect=KeyboardInterrupt):
            self.assertEqual(cli.main(["watch", str(self.repo)]), 0)

    def test_missing_vocab(self):
        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            before = rag.build_fts_query("alpha beta", db)
            db.execute("CREATE TABLE files(id)")
            db.executemany("INSERT INTO files VALUES(?)", [(i,) for i in range(10)])
            self.assertEqual(rag.build_fts_query("alpha beta", db), before)

    def test_atomic_failure_preserves_file(self):
        path = self.root / "settings"
        path.write_bytes(b"old")
        for writer, value in [(fs.write_lf, "new"), (fs.write_bytes_atomic, b"new")]:
            with patch.object(os, "replace", side_effect=OSError), self.assertRaises(OSError):
                writer(path, value)
            self.assertEqual(path.read_bytes(), b"old")
            self.assertFalse(list(self.root.glob("*.tmp")))
        self.assertIsNone(fs.read_json_file(path))
        self.assertFalse(fs.unlink_block(self.repo, "../settings"))
        self.assertEqual(fs.detect_role(self.root), "target")
        (self.root / "attachments" / ".git").mkdir(parents=True)
        with patch.dict(os.environ, MEMORY_ATTACHMENTS_REPO=""):
            self.assertEqual(fs.default_attachments_repo(self.repo), self.root / "attachments")
        self.assertEqual(fs.unquote("'it''s'"), "it's")
        self.assertEqual(fs.unquote('"bad\\q"'), "bad\\q")
        self.assertEqual(fs.parse_inline_list('["a\\"b"]'), ['a"b'])
        self.assertIsNone(fs.parse_ts14("99999999999999"))
        fs.sync_log(self.root, "no repo")
        fs.record_sync_status(self.root, False)
        fs.sync_log(self.repo, "start")
        log = fs.hook_state_dir(self.repo) / "sync.log"
        log.write_bytes(b"z" * 300000)
        fs.sync_log(self.repo, "end")
        self.assertLess(log.stat().st_size, 100)
        with patch.object(Path, "mkdir", side_effect=PermissionError):
            fs.sync_log(self.repo, "unavailable")
            fs.record_sync_status(self.repo, True)

    def test_non_block_files_preserved(self):
        path = self.repo / "README.md"
        before = path.read_bytes()
        self.run_cli("log", "--file", "README.md", "--assistant", "unexpected", rc=2)
        self.assertEqual(path.read_bytes(), before)
        self.run_cli("unmute", "--session", "s")
        with patch("sys.stdin", io.StringIO("[]")):
            self.run_cli("log", "--stdin-json", rc=2)
        with patch.object(commands, "git_run", return_value=type(OK)([], 0, "", "")):
            self.assertIn("No commits", self.run_cli("history"))
        self.assertIn("No matching", self.run_cli("query", "--pull"))
        with patch.object(commands, "git_toplevel", return_value=None):
            self.assertIn("No matching", self.run_cli("query", "--pull"))
        self.assertEqual(rag.update_index(self.root, quiet=True), 2)
        fs.write_lf(self.root / "README.md", "invalid")
        self.assertEqual(rag.update_index(self.root, quiet=True), 2)
        self.block()
        self.assertEqual(rag.update_index(self.repo, check=True, quiet=True), 1)

    def test_damaged_filesystem(self):
        for writer, value in [(fs.write_lf, "text"), (fs.write_bytes_atomic, b"data")]:
            with (
                patch.object(os, "replace", side_effect=OSError("move")),
                patch.object(os, "unlink", side_effect=PermissionError),
            ):
                with self.assertRaisesRegex(OSError, "move"):
                    writer(self.root / "tmp", value)
        with patch.object(os, "chmod", side_effect=PermissionError):
            fs.write_lf(self.root / "new", "ok")
        self.assertEqual((self.root / "new").read_bytes(), b"ok")
        with patch.object(Path, "is_dir", side_effect=PermissionError):
            fs.prune_empty_month_dirs(self.repo, "2020/01/old")
        self.assertTrue(self.repo.is_dir())

    def test_corrupt_and_partial_index(self):
        from concurrent.futures import ThreadPoolExecutor
        import random

        path = self.repo / ".memory.db"
        rng = random.Random(42)
        expected = set()

        def check():
            with contextlib.closing(rag.sync_rag_db(self.repo)[0]) as db:
                self.assertEqual(set(db.execute("SELECT path FROM docs_fts")), expected)
                self.assertEqual(db.execute("PRAGMA quick_check").fetchone(), ("ok",))

        for i in range(40):
            if not expected or rng.randrange(2):
                expected.add((self.block(),))
            else:
                row = rng.choice(sorted(expected))
                expected.remove(row)
                (self.repo / row[0]).unlink()
            if i % 7 == 0:
                path.write_bytes(b"bad cache")
            elif i % 5 == 0:
                with contextlib.closing(sqlite3.connect(str(path))) as db:
                    db.execute("DROP TABLE docs_fts")
            check()
        path.write_bytes(b"broken")
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda _: check(), range(4)))
        before = path.read_bytes()
        for exc in [sqlite3.OperationalError("database locked"), PermissionError()]:
            with patch.object(rag, "_refresh", side_effect=exc), self.assertRaises(type(exc)):
                rag.sync_rag_db(self.repo)
            self.assertEqual(path.read_bytes(), before)

    def test_untracked_files_and_empty_lists(self):
        (self.root / "2020" / "13").mkdir(parents=True)
        folder = self.root / "2020" / "01"
        folder.mkdir()
        (folder / "notes.txt").touch()
        with contextlib.closing(rag.sync_rag_db(self.root)[0]) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM files").fetchone(), (0,))
        self.assertEqual(fs.parse_inline_list("[,alpha,,]"), ["alpha"])
        fs.prune_empty_month_dirs(self.repo, "readme")
        self.assertTrue(self.repo.exists())
        with patch.dict(os.environ, MEMORY_ATTACHMENTS_REPO=""):
            self.assertEqual(fs.default_attachments_repo(), Path.home() / ".attachments")
        rel = self.block("", "")
        self.run_cli("forget", "--tag", "unrelated")
        self.run_cli("forget", "--file", rel, "--turns", "1")
        self.assertTrue((self.repo / rel).is_file())
        self.run_cli("forget", rel, rel)
        self.assertFalse((self.repo / rel).exists())
        self.run_cli("rollback", "HEAD", "--include-cli")

    def test_tag_and_turn_overlap(self):
        rel = self.block()
        self.run_cli("forget", rel, "--turns", "1", "--file", rel)
        self.assertFalse((self.repo / rel).exists())
        self.run_cli("log", "--agent", "pi", "--subject", "draft", "--user", "hi", "--assistant", "ok")
        self.assertIn("draft", self.run_cli("query", "draft"))
