"""Installer idempotence, failure handling and diagnostics in an isolated home."""

import contextlib
import io
import json
import os
import sqlite3
import sys
from pathlib import Path
from unittest.mock import patch

from test_capture import Sandbox
from test_memory import _run_git
from vestigia import installers as inst, io_utils as fs, rag


ORIGINAL_SHIM = inst.install_cli_shim


class Installation(Sandbox):
    def setUp(self):
        super().setUp()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(Path, "home", return_value=self.root))
        self.system = self.root / "system" / "hooks.json"
        self.codex = self.root / ".codex"
        env = dict(MEMORY_CODEX_SYSTEM_HOOKS=str(self.system), XDG_DATA_HOME=str(self.root / "data"))
        for _, _, key, sub, *_ in inst.HARNESSES:
            if key:
                env[key] = str(self.root / sub)
        env["XDG_CONFIG_HOME"] = str(self.root / ".config")
        stack.enter_context(patch.dict(os.environ, env))
        stack.enter_context(patch.object(inst, "install_cli_shim"))

    def test_codex_settings_and_legacy_parser(self):
        cfg = self.codex / "config.toml"
        data = """# test
[features]
hooks = false
codex_hooks = true
[hooks.state."hooks.json:stop:0"]
trusted_hash="trusted"
"""
        fs.write_lf(cfg, data)
        for text in [data, data + "bad = ["]:
            fs.write_lf(cfg, text)
            self.assertEqual(inst._parse_codex_toml(cfg), (False, True, {"stop"}))
            self.assertEqual(len(inst.check_codex_hook_readiness(self.codex, "created")), 2)
        self.assertEqual(inst._parse_codex_toml(self.root / "unknown"), (None, None, set()))
        with patch.dict(sys.modules, tomllib=None):
            self.assertEqual(inst._parse_codex_toml(cfg)[2], {"stop"})

    def test_invalid_configs_preserved(self):
        fs.write_lf(self.system, "bad")
        self.assertEqual(inst.codex_system_hooks_state(), "invalid")
        self.assertEqual(inst.run_install(None, False, False, codex_system_only=True), 1)
        self.assertEqual(inst.patch_claude_permissions(self.system, False, False), "invalid")
        self.assertEqual(
            inst.patch_antigravity_group_hooks(self.system, "ag", (), False, False)[0], "invalid"
        )
        self.assertEqual(self.system.read_bytes(), b"bad")
        fs.write_json_file(self.system, {})
        self.assertEqual(inst.codex_system_hooks_state(), "absent")
        self.assertEqual(inst.patch_claude_permissions(self.system, True, False), "absent")
        fs.write_json_file(self.system, {"permissions": {"allow": ["other"], "custom": True}})
        inst.patch_claude_permissions(self.system, False, False)
        self.assertEqual(inst.patch_claude_permissions(self.system, False, False), "unchanged")
        inst.patch_claude_permissions(self.system, True, False)
        self.assertEqual(
            json.loads(self.system.read_bytes())["permissions"], {"allow": ["other"], "custom": True}
        )
        self.assertEqual(
            inst.patch_antigravity_group_hooks(self.system, "ag", (), True, False)[0], "absent"
        )
        self.assertEqual(
            inst.apply_native_hook(
                self.root, ("test", "agent", None, "", "unknown", "x", "y", ()), False, False
            ),
            ("skipped", False),
        )

    def test_managed_hooks_no_duplicate(self):
        def system(**opts):
            return inst.run_install(None, False, False, codex_system_only=True, **opts)

        self.assertEqual(system(check_only=True), 1)
        self.assertEqual(system(), 0)
        self.assertEqual(system(check_only=True), 0)
        original = json.loads(self.system.read_bytes())
        hooks = original["hooks"]
        hooks["Stop"] *= 2
        fs.write_json_file(self.system, original)
        self.assertEqual(inst.codex_system_hooks_state(), "outdated")
        hooks["Stop"][0]["hooks"].append({"command": "unrelated"})
        hooks["custom"] = [None, {"hooks": [{"command": "keep"}]}]
        hooks["ignored"] = 1
        fs.write_json_file(self.system, original)
        self.assertEqual(inst.codex_system_hooks_state(), "outdated")
        self.assertEqual(inst.run_install(None, True, False, codex_system_only=True), 0)
        self.assertEqual(inst.codex_system_hooks_state(), "absent")
        self.assertIn("unrelated", self.system.read_text(encoding="utf8"))

    def test_scope_and_permissions(self):
        self.assertEqual(inst.run_install(None, False, True), 0)
        self.codex.mkdir()
        with patch.object(inst, "patch_codex_system_hooks", side_effect=PermissionError):
            self.assertEqual(inst.run_install(None, False, False, codex_system_only=True), 1)
            self.assertEqual(inst.run_install(None, False, False, codex_scope="system"), 1)
            self.assertEqual(inst.run_install(None, False, False), 0)
            self.assertTrue((self.codex / "hooks.json").exists())
            with patch.object(inst, "codex_system_hooks_state", return_value="outdated"):
                self.assertEqual(inst.run_install(None, False, False), 0)
                self.assertEqual(inst.run_install(None, True, True), 0)
        self.assertEqual(inst.run_install(None, False, False), 0)
        self.assertEqual(inst.run_install(None, False, False), 0)
        self.assertEqual(inst.codex_system_hooks_state(), "current")
        self.assertEqual(inst.run_install(None, False, False, codex_scope="user"), 0)
        self.assertEqual(inst.run_install(None, True, False), 0)
        fs.write_lf(self.system, "invalid")
        self.assertEqual(inst.run_install(None, False, False, codex_scope="system"), 1)
        fs.write_lf(self.codex / "hooks.json", "invalid")
        self.assertEqual(inst.run_install(None, False, False, codex_scope="user"), 0)

    def test_owned_text_and_managed_sections(self):
        path = self.root / "app.md"
        self.assertEqual(inst.patch_owned_text_file(path, "new", True, False)[0], "absent")
        self.assertEqual(inst.remove_hook(path, False), "absent")
        fs.write_lf(path, "existing")
        self.assertEqual(inst.remove_hook(path, False), "absent")
        self.assertEqual(inst.run_install(str(path), False, False), 0)
        self.assertEqual(inst.apply_hook(path, False), "unchanged")
        start, end = inst.LEGACY_HOOK_MARKERS[0]
        self.assertTrue(inst._strip_legacy_blocks("a" + start + "b" + end + "c")[1])
        self.assertEqual(inst.run_install(str(path), True, False), 0)
        self.assertEqual(path.read_text().strip(), "existing")
        self.assertEqual(inst.patch_owned_text_file(path, "new", False, False)[0], "updated")
        self.assertEqual(inst.patch_owned_text_file(path, "new", False, False)[0], "unchanged")

    def test_scaffold_upgrade_and_missing_sources(self):
        dest, att = self.root / "dest", self.root / "attachments"
        self.assertEqual(inst.run_scaffold(str(dest), None, False), 0)
        self.assertEqual(inst.run_scaffold(str(dest), None, False), 0)
        fs.write_lf(dest / "src" / "memory.py", "old")
        (dest / "src" / "vestigia" / "empty").mkdir()
        fs.write_lf(dest / "src" / "vestigia" / "__pycache__" / "old.pyc", "bytecode")
        self.assertEqual(inst.run_scaffold(str(dest), str(att), False, upgrade=True), 0)
        self.assertTrue((att / "manifest.json").exists())
        self.assertNotEqual((dest / "src" / "memory.py").read_bytes(), b"old")
        with patch.object(inst, "SCRIPT_PATH", self.root / "src" / "memory.py"):
            for upgrade in [True, False]:
                self.assertEqual(inst.run_scaffold(str(dest), None, False, upgrade), 2)
            (self.root / "templates" / "memory").mkdir(parents=True)
            self.assertEqual(inst.run_scaffold(str(dest), None, False, True), 2)

    def test_doctor_without_tools(self):
        with (
            patch.object(inst.shutil, "which", return_value=None),
            patch.object(inst.sqlite3, "connect", side_effect=sqlite3.Error),
        ):
            self.assertEqual(inst.run_doctor(self.root), 1)
        path = self.root / "log"
        fs.write_lf(path, "message")
        with patch.object(inst, "read_lf", side_effect=OSError):
            self.assertEqual(inst._recent_log_errors(path), 0)

    def test_doctor_reports_health_and_indexed_backlog(self):
        def report():
            with contextlib.redirect_stdout(io.StringIO()) as stream:
                inst.run_doctor(self.repo, as_json=True)
            return {c["name"]: c for c in json.loads(stream.getvalue())}

        for _, _, _, sub, *_ in inst.HARNESSES:
            (self.root / sub).mkdir(parents=True, exist_ok=True)
        att = self.root / ".attachments"
        att.mkdir()
        self.block()
        rag.sync_rag_db(self.repo)[0].close()
        fs.hook_log_error(self.repo, "hook")
        fs.sync_log(self.repo, "sync")
        fs.record_sync_status(self.repo, False, "offline")
        with patch.object(inst.shutil, "which", side_effect=lambda name: None if name == "gh" else name):
            info = report()
            self.assertIn("pending=1", info["review-index"]["detail"])
            self.assertIn("offline", info["memory-repo"]["detail"])
            self.assertEqual(info["attachments-repo"]["status"], "warn")
            _run_git(att, ["init", "-b", "edge"])
            _run_git(att, ["commit", "--allow-empty", "-m", "init"])
            with (
                patch.object(inst, "has_origin", return_value=True),
                patch.object(inst, "git_out", return_value="2"),
            ):
                info = report()
                self.assertIn("ahead", info["memory-repo"]["detail"])
                self.assertEqual(info["attachments-repo"]["status"], "ok")
            with (
                patch.object(inst, "current_branch", return_value="main"),
                patch.object(inst, "is_git_op_in_progress", return_value=True),
                patch.object(inst, "codex_system_hooks_state", return_value="outdated"),
                patch("vestigia.outbox.stats", side_effect=sqlite3.Error),
            ):
                info = report()
                self.assertEqual(info["memory-repo"]["status"], "fail")
                self.assertEqual(info["outbox"]["status"], "fail")
            (self.repo / ".memory.db").write_bytes(b"corrupt")
            self.assertIn("db error", report()["memory-repo"]["detail"])

    def test_config_dry_runs_do_not_write(self):
        target = self.root / "dry.json"
        self.assertEqual(inst.patch_claude_permissions(target, False, True), "created")
        self.assertTrue(inst.patch_antigravity_group_hooks(target, "ag", (), False, True)[1])
        self.assertTrue(inst.patch_owned_text_file(target, "test", False, True)[1])
        inst.apply_hook(target, True)
        self.assertFalse(target.exists())
        self.assertEqual(inst.resolve_harness_dir(None, "local"), self.root / "local")
        with patch.dict(os.environ, MEMORY_CODEX_SYSTEM_HOOKS=""):
            self.assertEqual(inst.codex_system_hooks_path().name, "hooks.json")
        self.assertNotIn("statusMessage", inst.build_codex_system_handler("stop", None))
        self.assertEqual(inst.patch_codex_system_hooks(False, True)[0], "created")
        self.assertFalse(self.system.exists())
        inst.patch_codex_system_hooks(False, False)
        self.assertEqual(inst.patch_codex_system_hooks(False, False)[0], "unchanged")
        self.assertEqual(inst.patch_codex_system_hooks(True, True)[0], "removed")
        self.assertTrue(self.system.exists())
        for text in ["[features]\nunused=true", "[other]\na=1", '[hooks.state."other"]\nkey="test"']:
            cfg = self.root / "cfg.toml"
            fs.write_lf(cfg, text)
            self.assertEqual(inst._parse_codex_toml(cfg), (None, None, set()))

    def test_platform_launcher_selection(self):
        with (
            patch.object(inst, "os") as platform,
            patch.object(inst.shutil, "which", side_effect=["WindowsApps/python", "real-python"]),
        ):
            platform.name = "nt"
            self.assertEqual(inst.resolve_hook_python(" custom "), "custom")
            self.assertEqual(inst.resolve_hook_python(), "real-python")
            command = inst.build_codex_system_handler("stop", None, preferred_python="python")
            self.assertIn("Test-Path", command["commandWindows"])
        with patch.object(inst, "os") as platform, patch.object(inst.shutil, "which", return_value=None):
            platform.name = "nt"
            self.assertEqual(inst.resolve_hook_python(), "python")
        if os.name == "posix":
            with patch.object(Path, "is_file", return_value=False):
                self.assertEqual(inst.resolve_hook_python(), "python3")

    def test_upgrade_missing_attachment_templates(self):
        framework = self.root / "bad-framework"
        source = framework / "src" / "memory.py"
        fs.write_lf(source, "# mock")
        (framework / "src" / "vestigia").mkdir()
        (framework / "templates" / "memory").mkdir(parents=True)
        with patch.object(inst, "SCRIPT_PATH", source):
            for upgrade in [False, True]:
                self.assertEqual(
                    inst.run_scaffold(str(self.root / "new"), str(self.root / "att"), False, upgrade), 2
                )

    def test_unknown_review_dates_and_capture_status(self):
        from vestigia import outbox

        rel = self.block()
        db, _ = rag.sync_rag_db(self.repo)
        with contextlib.closing(db):
            with patch.object(inst, "read_lf", side_effect=PermissionError):
                self.assertIn("unknown=1", inst.review_ages(self.repo, db))
            path = self.repo / rel
            fs.write_lf(path, fs.read_lf(path).replace("202501010000", "299901010000"))
            self.assertIn("unknown=1", inst.review_ages(self.repo, db))
            path.unlink()
            self.assertIn("unknown=1", inst.review_ages(self.repo, db))
        outbox.enqueue(self.repo, dict(session_id="s"), dict(hash="test"))
        fs.record_sync_status(self.repo, True)
        fs.record_sync_status(self.repo, False)
        with (
            patch.object(inst, "has_origin", return_value=True),
            patch.object(inst, "git_out", return_value="0"),
            patch.object(inst, "is_dirty", return_value=False),
            patch.object(inst.shutil, "which", side_effect=lambda name: None if name == "gh" else name),
        ):
            with contextlib.redirect_stdout(io.StringIO()) as stream:
                inst.run_doctor(self.repo, True)
            self.assertIn("capture-retries", stream.getvalue())
            self.assertNotIn("last success=unknown", stream.getvalue())

    def test_missing_optional_vocab(self):
        class NoVocabulary(sqlite3.Connection):
            def execute(self, sql, *args):
                if "fts5vocab" in sql or "busy_timeout" in sql:
                    raise sqlite3.OperationalError("unsupported")
                return super().execute(sql, *args)

        connect = sqlite3.connect
        with patch.object(
            sqlite3, "connect", side_effect=lambda *a, **kw: connect(*a, factory=NoVocabulary, **kw)
        ):
            self.block()
            with contextlib.closing(rag.sync_rag_db(self.repo)[0]) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM files").fetchone(), (1,))
            with (
                patch.object(inst.shutil, "which", return_value=None),
                contextlib.redirect_stdout(io.StringIO()) as stream,
            ):
                inst.run_doctor(self.root, True)
                self.assertIn("fts5vocab unavailable", stream.getvalue())

    def test_portable_shim(self):
        script = self.root / "memory.py"
        script.touch()
        with patch.object(inst, "SCRIPT_PATH", script), patch.object(inst, "os", wraps=os) as platform:
            platform.name = "nt"
            platform.environ = {"PATH": ""}
            platform.sep = os.sep
            platform.pathsep = os.pathsep
            shim = self.root / ".local" / "bin" / "memory.cmd"
            for remove, dry in [(True, False), (False, True), (False, False), (True, True)]:
                ORIGINAL_SHIM(remove, dry, "python")
            self.assertIn(b"python", shim.read_bytes())
            ORIGINAL_SHIM(True, False)
            self.assertFalse(shim.exists())
        if os.name == "posix":
            with (
                patch.object(inst, "SCRIPT_PATH", script),
                patch.object(Path, "chmod", side_effect=PermissionError),
            ):
                ORIGINAL_SHIM(False, False)
                ORIGINAL_SHIM(False, False)
                self.assertTrue((shim.parent / "memory").is_symlink())
                inst.patch_codex_system_hooks(False, False)

    def test_user_config_and_disabled_hooks(self):
        self.codex.mkdir()
        fs.write_lf(
            self.codex / "config.toml",
            '[features]\nhooks=false\nother=true\n[hooks.state."other"]\ntrusted_hash="a"',
        )
        with patch.dict(sys.modules, tomllib=None):
            self.assertEqual(inst._parse_codex_toml(self.codex / "config.toml"), (False, None, set()))
        for sub in (".claude", ".pi/agent", "data/opencode"):
            (self.root / sub).mkdir(parents=True)
        self.assertEqual(inst.run_install(None, True, False), 0)
        self.assertEqual(inst.run_install(None, False, True, codex_scope="user"), 0)
        self.assertEqual(inst.run_install(None, False, False), 0)
        self.assertEqual(inst.codex_system_hooks_state(), "current")
        self.assertEqual(inst.run_install(None, True, False), 0)

    def test_diagnostics_without_identity(self):
        from subprocess import CompletedProcess

        with (
            patch.object(inst, "git_toplevel", return_value=None),
            patch.object(inst.shutil, "which", return_value="binary"),
            patch.object(inst.subprocess, "run", return_value=CompletedProcess([], 1, "", "")),
            contextlib.redirect_stdout(io.StringIO()) as stream,
        ):
            inst.run_doctor(self.root, True)
        self.assertIn("missing git config", stream.getvalue())
        self.assertIn("not authenticated", stream.getvalue())
