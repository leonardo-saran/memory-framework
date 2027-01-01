"""Capture, privacy and crash recovery contracts."""

import contextlib
import datetime
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_memory import _init_memory_repo
from vestigia import blocks, hooks, outbox, review, security, session
from vestigia.io_utils import hook_state_dir, write_json_file, write_lf


class Sandbox(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        self.repo, _ = _init_memory_repo(self.root)

    def block(self, user="question", answer="answer"):
        chunks = [
            blocks.format_turn_block(role, text, "202501010000", [])
            for role, text in [("User", user), ("Assistant", answer)]
            if text
        ]
        return blocks.write_new_block(self.repo, "cache", "pi", ["redis", "sqlite"], [], "summary", chunks)

    def hook(self, name, agent="codex", **data):
        data.update(session_id="sid", cwd=str(self.root))
        output = io.StringIO()
        with patch("sys.stdin", io.StringIO(json.dumps(data))), contextlib.redirect_stdout(output):
            self.assertEqual(hooks.run_hook(agent, name, str(self.repo)), 0)
        return json.loads(output.getvalue())


class Privacy(unittest.TestCase):
    def test_command_boundaries(self):
        allowed = security.is_allowed_memory_command
        for cmd in [
            "",
            "memory",
            "memory query x\ny",
            "memory query x\0",
            "memory query 'x",
            'memory query "$HOME"',
            'memory query "unclosed',
            "memory query \\",
            "/tmp/not-ours/memory query x",
            "memory query x && echo bad",
        ]:
            self.assertFalse(allowed(cmd), cmd)
        for cmd in [
            "memory query 'two words'",
            'memory query "a\\"b"',
            "memory query two\\ words",
            '"~/.local/bin/memory" query hi',
        ]:
            self.assertTrue(allowed(cmd), cmd)

    def test_bare_and_quoted_environment_secrets(self):
        for name in ["TOKEN", "PASSWORD", "API_KEY", "CI_AUTH_TOKEN", "CLIENT_SECRET"]:
            for value in ["sensitive123", '"sensitive123 with spaces"', "'sensitive123#value'"]:
                masked = security.redact_secrets(f"export {name}={value}")
                self.assertNotIn("sensitive123", masked)
                self.assertIn(security.REDACT_MASK, masked)
                self.assertEqual(masked, security.redact_secrets(masked))
        for value in ["$TOKEN", "placeholder", "short", "<secret>"]:
            self.assertEqual(security.redact_secrets("API_KEY=" + value), "API_KEY=" + value)


class Capture(Sandbox):
    def test_rules_and_hook_failures(self):
        rules = self.repo / "AGENTS.md"
        self.assertFalse(hooks.read_custom_rules(self.root))
        write_lf(rules, "misc")
        self.assertFalse(hooks.read_custom_rules(self.repo))
        with patch.object(hooks, "read_lf", side_effect=OSError):
            self.assertFalse(hooks.read_custom_rules(self.repo))
        write_lf(rules, "## Custom rules\nPlease test\n## Hidden\nsecret")
        with patch.object(hooks, "offer", side_effect=sqlite3.Error):
            ctx = str(self.hook("user-prompt", prompt="first"))
            self.assertIn("Please test", ctx)
            self.assertNotIn("Hidden", ctx)
        with patch.object(hooks, "current_branch", return_value="main"):
            self.assertEqual(self.hook("stop", last_assistant_message="ignored"), {})
        self.assertFalse(blocks.iter_block_files(self.repo))
        with patch.object(hooks, "tool_evidence", side_effect=OSError):
            self.assertEqual(self.hook("stop", last_assistant_message="saved"), {})
        self.assertEqual(len(blocks.iter_block_files(self.repo)), 1)
        with patch.object(hooks, "git_toplevel", return_value=None):
            self.assertEqual(self.hook("session-start"), {})
        with patch.object(hooks, "git_toplevel", side_effect=OSError):
            self.assertEqual(self.hook("session-start"), {})

    def test_guarded_events(self):
        with (
            patch.object(hooks, "has_origin", return_value=True),
            patch.object(hooks, "spawn_bg_sync") as sync,
        ):
            self.assertEqual(self.hook("session-start"), {})
            sync.assert_called_once_with(self.repo)
        agent = "antigravity-cli"
        self.assertEqual(self.hook("user-prompt", agent, invocationNum=1), {})
        self.hook("user-prompt", agent)
        self.assertEqual(self.hook("stop", agent, fullyIdle=False), {"decision": ""})
        noise = "# Overview\n\nGenerate 0 to 3 hyperpersonalized suggestions for what this user can do with Codex in this local project: /x"
        for user in [noise, "real", "real"]:
            with patch.object(
                hooks, "extract_latest_turn_from_transcript", return_value=(user, "response")
            ):
                self.hook("stop")
        (row,) = blocks.iter_block_files(self.repo)
        self.assertEqual(blocks.load_block(*row)["turns"], 1)
        self.assertNotIn("hyperpersonalized", row[1].read_text(encoding="utf8"))

    def test_verified_links_and_lookup_failure(self):
        text = "use Redis SQLite"
        old = self.block(text, text)
        for prompt in [text, old]:
            rel = hooks.capture_completed_turn(self.repo, dict(agent="pi"), prompt, text, [])
            self.assertIn(old, (self.repo / rel).read_text(encoding="utf8"))
        with patch.object(hooks, "sync_rag_db", side_effect=sqlite3.Error):
            rel = hooks.capture_completed_turn(self.repo, dict(agent="pi"), text, text, [])
            self.assertNotIn(old, (self.repo / rel).read_text(encoding="utf8"))

    def test_queue_saturation_and_invalid_destination(self):
        state = dict(session_id="sid", input_id="first", cwd=str(self.root), agent="pi")
        with contextlib.closing(outbox.connect(self.repo)) as db, db:
            db.executemany("INSERT INTO events(key) VALUES(?)", [(str(i),) for i in range(10000)])
        with self.assertRaises(RuntimeError):
            outbox.enqueue(self.repo, state, {"hash": "h"})
        with contextlib.closing(outbox.connect(self.repo)) as db, db:
            db.execute("DELETE FROM events")
        event = dict(hash="h", user="u", answer="a", chunks=[], evidence="", attachments=[])
        session.save_session_state(self.repo, state)
        for key in ["first", "second"]:
            outbox.enqueue(self.repo, dict(state, input_id=key), event)
        with contextlib.closing(outbox.connect(self.repo)) as db, db:
            db.execute("UPDATE events SET target='../outside' WHERE key='first'")
        self.assertEqual(outbox.drain(self.repo), 0)
        self.assertEqual(outbox.stats(self.repo), (2, 1))
        with contextlib.closing(outbox.connect(self.repo)) as db, db:
            db.execute("UPDATE events SET target=NULL,retry=0")
        with patch.object(blocks, "allocate_block_path", return_value=("id", "x", self.root / "outside")):
            self.assertEqual(outbox.drain(self.repo), 0)
        self.assertFalse((self.root / "outside").exists())
        with contextlib.closing(outbox.connect(self.repo)) as db, db:
            db.execute("UPDATE events SET retry=0")
        self.hook("session-start")
        self.assertEqual(outbox.stats(self.repo), (0, 0))
        self.assertNotIn("input_id", session.load_session_state(self.repo, "sid"))

    def test_review_snapshot_boundaries(self):
        def submit(token, **kwargs):
            return review.review(
                self.repo,
                rel,
                token,
                dict(subject="cache", summary=kwargs.get("summary", "ok"), handoff="done"),
                ["redis"],
                kwargs.get("links", []),
                False,
            )

        rel = self.block(answer="")
        self.assertEqual(submit(None), 2)
        rel = self.block(answer="a" * 8200)
        blocks.update_existing_block(
            self.repo,
            rel,
            None,
            [],
            [],
            None,
            [blocks.format_turn_block(role, "test", "202501010001", []) for role in ("User", "Assistant")],
        )
        path = self.repo / rel
        with patch.object(review, "current_branch", return_value="main"):
            self.assertEqual(submit(None), 2)
        for broken in [False, True]:
            if broken:
                write_lf(path, path.read_text(encoding="utf8").replace(path.stem, "other", 1))
                blocks.load_block(rel, path, "2025/01", path.stem)
            before = path.read_bytes()
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(submit(None), 0)
            packet = json.loads(output.getvalue())
            self.assertEqual(packet["through"], 1)
            self.assertEqual(submit(packet["token"], links=["missing"]), 2)
            self.assertEqual(submit(packet["token"], summary="## Transcript"), 2)
            if broken:
                self.assertEqual(submit(packet["token"]), 2)
            self.assertEqual(path.read_bytes(), before)

    def test_synthetic_session(self):
        cwd = str(self.root)
        rel = self.block("", "")
        s = session.load_hook_session_state(self.repo, {}, cwd, "pi")
        s.update(active_file=rel, cwd=cwd, agent="pi")
        session.save_session_state(self.repo, s)
        self.assertEqual(session.load_hook_session_state(self.repo, {}, cwd, "pi")["active_file"], rel)
        new = {}
        session.adopt_synthetic_empty_block(self.repo, new, cwd)
        session.track_session_file(new, " ")
        self.assertEqual(session.collect_session_files(new), [rel])
        write_json_file(
            hook_state_dir(self.repo) / "latest.json", dict(session_id="old", updated_at="2020")
        )
        self.assertEqual(session.resolve_active_session_state(self.repo, None, "")["updated_at"], "2020")

    def test_legacy_and_malformed_blocks(self):
        self.assertFalse(blocks.is_internal_harness_prompt("pi", ""))
        for content in ["[bad]", "[]", "[1]"]:
            raw = f"<send_user_message_question_reply>{content}</send_user_message_question_reply>"
            self.assertIn(content, blocks.normalize_user_prompt_text(raw))
        now = datetime.datetime(2025, 1, 1)
        self.assertLessEqual(len(blocks.derive_subject_from_prompt("alpha " * 50, now)), 72)
        self.assertIn("UTC", blocks.derive_subject_from_prompt("---", now))
        summary, handoff = blocks.reply_excerpts("message", "word " * 400, evidence="exit 1")
        self.assertIn("exit 1", summary + handoff)
        self.assertEqual(blocks.reviewed_count({"turns": "NaN"}, 1), 0)
        for raw in ["old", "---\nold"]:
            self.assertEqual(blocks.parse_frontmatter(raw, "x"), ({}, raw))
        fm, _ = blocks.parse_frontmatter("---\n# old\ntags:\n  - one\nlinks: bad\n  - two\n---", "x")
        self.assertEqual(fm, {"tags": ["one"], "links": ["two"]})
        self.assertEqual(blocks.split_body("old"), ("", "", "old"))
        self.assertEqual(blocks.strip_turn_block_text("####\ntext"), "#### text")
        self.assertEqual(blocks.strip_turn_block_text("~~~~".replace("~", chr(96)) + "\ntext\n\n"), "text")
        self.assertFalse(blocks.iter_block_files(self.root / "missing"))
        (self.repo / "2025" / "bad").mkdir(parents=True)
        self.assertFalse(blocks.iter_block_files(self.repo))
        self.assertIsNone(blocks.resolve_block_target(self.repo, " "))
        self.assertIsNone(blocks.update_existing_block(self.repo, "missing", None, [], [], None, []))
        self.assertEqual(blocks.extract_last_turn_preview(self.repo, "missing"), ("", ""))
        self.assertFalse(blocks.is_empty_transcript_block(self.repo, "missing"))
        self.assertEqual(blocks.strip_last_turns(self.repo, "missing", 1), "missing")
        rel = self.block("", "")
        self.assertEqual(blocks.strip_last_turns(self.repo, rel, 1), "unchanged")
        write_lf(self.repo / rel, "old")
        self.assertEqual(blocks.strip_last_turns(self.repo, rel, 1), "unchanged")
        rel = self.block()
        self.assertEqual(blocks.strip_last_turns(self.repo, rel, 1), "deleted")
        with (
            patch.object(blocks, "range", return_value=range(1), create=True),
            patch.object(Path, "exists", return_value=True),
        ):
            with self.assertRaises(RuntimeError):
                blocks.allocate_block_path(self.repo, now)

    def test_fallback_paths_and_noop_events(self):
        with patch.object(hooks, "extract_hook_cwd", return_value=""):
            for event in ["session-start", "user-prompt", "stop", "pre-tool-use", "unknown"]:
                with self.subTest(event=event):
                    self.hook(event, "unknown")
        self.assertEqual(self.hook("stop", last_assistant_message="out", attachments=[{"data": "bad"}]), {})
        self.hook("user-prompt", prompt="ask", attachments=[{"data": "bad"}])
        state = session.load_session_state(self.repo, "sid")
        self.assertEqual(state["pending_user"], "ask")
        state.update(muted=True, session_hint_injected=False)
        session.save_session_state(self.repo, state)
        self.hook("user-prompt", prompt="ignored")
        self.assertEqual(session.load_session_state(self.repo, "sid")["pending_user"], "ask")
        self.assertFalse(blocks.iter_block_files(self.repo))
        self.assertEqual(session.load_hook_session_state(self.repo, {}, "", "pi")["session_id"], "default")
        session.save_session_state(self.repo, {})
        self.assertFalse(session.resolve_active_session_state(self.repo, None, "").get("active_file"))
        session.resolve_active_session_state(self.repo, None, str(self.repo / "src"))
        session.resolve_active_session_state(self.repo, None, str(self.repo))
        self.assertEqual(self.hook("user-prompt", prompt="ignored"), {})

    def test_queued_stop_does_not_clear_a_newer_prompt(self):
        self.hook("user-prompt", prompt="first")
        save = outbox.enqueue

        def enqueue(repo, state, event):
            save(repo, state, event)
            session.save_session_state(repo, dict(state, input_id="later", pending_user="second"))

        with (
            patch.object(outbox, "enqueue", side_effect=enqueue),
            patch.object(outbox, "drain", return_value=0),
        ):
            self.hook("stop", last_assistant_message="one")
        self.assertEqual(outbox.stats(self.repo), (1, 0))
        self.assertEqual(outbox.drain(self.repo), 1)
        self.assertEqual(session.load_session_state(self.repo, "sid")["pending_user"], "second")

    def test_capture_across_missing_active_block(self):
        state = dict(agent="pi", active_file="2024/01/20240101000000.md")
        text = "use Redis SQLite"
        with patch.object(
            hooks, "search_memory_blocks", return_value=([dict(tags=["sqlite"], turns=1)], 1)
        ):
            rel = hooks.capture_completed_turn(
                self.repo, state, text + " " + state["active_file"], text, []
            )
        self.assertTrue((self.repo / rel).is_file())
        self.assertNotIn(
            state["active_file"], blocks.load_block(*blocks.iter_block_files(self.repo)[0])["links"]
        )
        session.save_session_state(self.repo, dict(session_id="cwd-a", cwd=str(self.root)))
        other = {}
        session.adopt_synthetic_empty_block(self.repo, other, str(self.root))
        self.assertFalse(other)

    def test_replies_and_ignored_files(self):
        raw = '<send_user_message_question_reply>[{},{"question":"one"},{"answer":"two"}]</send_user_message_question_reply>'
        self.assertEqual(blocks.normalize_user_prompt_text(raw), "Q: one\n\nA: two")
        self.assertEqual(
            blocks.derive_subject_from_prompt("__\nreal", datetime.datetime(2025, 1, 1)), "real"
        )
        fm, _ = blocks.parse_frontmatter("---\nignored\ntags: []\n---", "x")
        self.assertEqual(fm, {"tags": []})
        directory = self.repo / "2024" / "01"
        directory.mkdir(parents=True)
        (directory / "notes").touch()
        self.assertEqual(blocks.iter_block_files(self.repo), [])

    def test_missing_context_does_not_adopt_unrelated_session(self):
        session.save_session_state(self.repo, dict(session_id="other", cwd=str(self.repo)))
        current = session.resolve_active_session_state(self.repo, None, str(self.root))
        self.assertNotEqual(current["session_id"], "other")
        # Empty repeats should not offer the same context twice.
        for _ in range(2):
            with (
                patch("sys.stdin", io.StringIO("{}")),
                patch.object(hooks, "extract_hook_cwd", return_value=""),
            ):
                self.assertEqual(hooks.run_hook("codex", "user-prompt", str(self.repo)), 0)
        self.assertTrue(session.load_session_state(self.repo, "default")["handoff_injected"])

    def test_portable_journal_without_posix_permissions(self):
        with patch.object(outbox, "os") as platform:
            platform.name = "nt"
            with contextlib.closing(outbox.connect(self.repo)) as db:
                self.assertEqual(db.execute("PRAGMA synchronous").fetchone(), (2,))
                self.assertEqual(db.execute("PRAGMA secure_delete").fetchone(), (1,))
