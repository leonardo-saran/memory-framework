#!/usr/bin/env python3
"""Zero-dependency unittest suite for Vestigia."""

import ast
import base64
import datetime
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
SCRIPT_PATH = SRC_ROOT / "memory.py"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from vestigia import (  # noqa: E402
    attachments,
    blocks,
    commands,
    constants,
    git_sync,
    hooks,
    installers,
    io_utils,
    rag,
    security,
    session,
)


def _run_git(cwd: Path, args: List[str], check: bool = True) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Test User")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Test User")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    res = subprocess.run(["git", *args], cwd=str(cwd), env=env, text=True, capture_output=True)
    if check and res.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {res.stderr.strip()}")
    return res


def _run_cli(
    args: List[str],
    stdin_text: str = "",
    env_override: Optional[Dict[str, str]] = None,
    cwd: Optional[Path] = None,
) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Test User")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Test User")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    if env_override:
        env.update(env_override)
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        input=stdin_text,
        text=True,
        capture_output=True,
        env=env,
        cwd=str(cwd) if cwd else None,
    )


def _init_memory_repo(base: Path, with_remote: bool = False) -> Tuple[Path, Optional[Path]]:
    repo = base / "memory"
    repo.mkdir(parents=True, exist_ok=True)
    installers.run_scaffold(str(repo), None, force=True)
    _run_git(repo, ["init", "-b", "main"])
    _run_git(repo, ["config", "user.name", "Test User"])
    _run_git(repo, ["config", "user.email", "test@example.com"])
    _run_git(repo, ["add", "-A"])
    _run_git(repo, ["commit", "-m", "chore: scaffold memory"])
    _run_git(repo, ["checkout", "-b", "edge"])
    bare: Optional[Path] = None
    if with_remote:
        bare = base / "memory.git"
        _run_git(base, ["init", "--bare", str(bare)])
        _run_git(repo, ["remote", "add", "origin", str(bare)])
        _run_git(repo, ["push", "-u", "origin", "main"])
        _run_git(repo, ["push", "-u", "origin", "edge"])
    return repo, bare


class VestigiaTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_utc_timestamps_and_history(self) -> None:
        repo, _bare = _init_memory_repo(self.tmp, with_remote=False)
        before_utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None, second=0, microsecond=0)
        r = _run_cli(
            ["log", "--repo", str(repo), "--wait", "--subject", "UTC check", "--agent", "codex", "--tags", "utc", "--user", "hi", "--assistant", "hello"]
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        rel = r.stdout.strip().splitlines()[-1].strip()
        bid = Path(rel).stem
        parsed = io_utils.parse_ts14(bid)
        self.assertIsNotNone(parsed)
        after_utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None, microsecond=0) + datetime.timedelta(seconds=5)
        self.assertGreaterEqual(parsed, before_utc)
        self.assertLessEqual(parsed, after_utc)

        hist = _run_cli(["history", "--repo", str(repo), "--limit", "5", "--branch", "edge"])
        self.assertEqual(hist.returncode, 0, hist.stderr)
        self.assertIn(" UTC ", hist.stdout)

    def test_secret_redaction_option_1_and_fts_hygiene(self) -> None:
        # Build all synthetic secrets dynamically so static scanners do not flag this test file.
        gh_tok = "gh" + "p_" + ("Ab12Cd34" * 4) + "Xy90"
        aws_key = "AK" + "IA" + "0123456789ABCDEF"
        oai_key = "sk-" + "proj-" + ("aB3dE5fG" * 3)
        ant_key = "sk-" + "ant-" + "api03-" + ("zX9cV8bN" * 3)
        bare_sk = "sk-" + "a1b2c3d4e5f6g7h8i9j0k1l2m3"
        g_key = "AI" + "za" + ("AbCdEfGhIjKlMnOpQrStUvWxYz012345678")
        slk_tok = "xo" + "xb-" + "1234567890-abcdef"
        npm_tok = "np" + "m_" + ("1a2b3c4d5e" * 4)
        pypi_tok = "py" + "pi-" + ("AgEIcHlwaS5vcmc" * 3)
        hf_tok = "h" + "f_" + ("AbCdEf123456" * 3)
        gl_tok = "gl" + "pat-" + ("abc123DEF456" * 2)
        sg_tok = "S" + "G." + ("a" * 22) + "." + ("b" * 22)
        dapi_tok = "da" + "pi" + ("0123456789abcdef" * 2)
        jwt_tok = "eyJ" + "hbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0" + "." + "signatureValue12345"
        pem_hdr = "-----BEGIN " + "PRIVATE KEY-----"
        pem_ftr = "-----END " + "PRIVATE KEY-----"
        pem_block = pem_hdr + "\n" + ("MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcw\n" * 2) + pem_ftr
        url_pw = "postgres://admin:" + "SuperSecret99" + "@db.internal:5432/app"
        env_pw = "export DB_PASSWORD='" + "myPass123" + "'"
        env_key = "CUSTOM_API_KEY=" + "abc123XYZ789"
        auth_hdr = "Authorization: Bearer " + "myBearerToken123456"

        sha256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        uuid = "893526bc-b91c-47fa-a3ba-6cd1d5f8fb6b"
        placeholder_url = "postgres://user:<password>@host/db"
        placeholder_env = "OPENAI_API_KEY=$OPENAI_API_KEY\nDB_PASSWORD=changeme"

        sample = "\n".join([
            gh_tok, aws_key, oai_key, ant_key, bare_sk, g_key, slk_tok,
            npm_tok, pypi_tok, hf_tok, gl_tok, sg_tok, dapi_tok, jwt_tok,
            pem_block, url_pw, env_pw, env_key, auth_hdr,
            sha256, uuid, placeholder_url, placeholder_env,
        ])
        redacted = security.redact_secrets(sample)
        mask = constants.REDACT_MASK

        for leak in (
            "Ab12Cd34", "0123456789ABCDEF", "aB3dE5fG", "zX9cV8bN", "a1b2c3d4e5f6g7h8",
            "AbCdEfGhIjKl", "1234567890-abcdef", "1a2b3c4d5e", "AgEIcHlwaS5vcmc",
            "AbCdEf123456", "abc123DEF456", "MIIEvQIBADAN", "SuperSecret99",
            "myPass123", "abc123XYZ789", "myBearerToken123456", "signatureValue12345",
        ):
            self.assertNotIn(leak, redacted)

        self.assertIn(f"ghp_{mask}", redacted)
        self.assertIn(f"AKIA{mask}", redacted)
        self.assertIn(f"sk-proj-{mask}", redacted)
        self.assertIn(f"sk-ant-api03-{mask}", redacted)
        self.assertIn(f"sk-{mask}", redacted)
        self.assertIn(f"AIza{mask}", redacted)
        self.assertIn(f"xoxb-{mask}", redacted)
        self.assertIn(f"eyJ{mask}", redacted)
        self.assertIn(f"[private-key {mask}]", redacted)
        self.assertIn(f"postgres://admin:{mask}@db.internal:5432/app", redacted)
        self.assertIn(f"export DB_PASSWORD='{mask}'", redacted)
        self.assertIn(f"CUSTOM_API_KEY={mask}", redacted)
        self.assertIn(f"Authorization: Bearer {mask}", redacted)

        # Idempotent and preserves non-secrets + placeholders
        self.assertEqual(security.redact_secrets(redacted), redacted)
        self.assertIn(sha256, redacted)
        self.assertIn(uuid, redacted)
        self.assertIn(placeholder_url, redacted)
        self.assertIn("OPENAI_API_KEY=$OPENAI_API_KEY", redacted)
        self.assertIn("DB_PASSWORD=changeme", redacted)
        self.assertNotIn("REDACTED", redacted)

        # Verify end-to-end hook capture masks secrets and does not pollute FTS5
        repo, _bare = _init_memory_repo(self.tmp, with_remote=False)
        prompt_payload = json.dumps({"session_id": "sec-s1", "cwd": str(self.tmp / "proj"), "prompt": f"Error with {gh_tok}"})
        stop_payload = json.dumps({"session_id": "sec-s1", "cwd": str(self.tmp / "proj"), "last_assistant_message": f"Use {auth_hdr}"})
        _run_cli(["hook", "--agent", "claude-code", "--event", "user-prompt", "--repo", str(repo)], stdin_text=prompt_payload)
        _run_cli(["hook", "--agent", "claude-code", "--event", "stop", "--repo", str(repo)], stdin_text=stop_payload)
        found_blocks = blocks.iter_block_files(repo)
        self.assertEqual(len(found_blocks), 1)
        body = io_utils.read_lf(found_blocks[0][1])
        self.assertNotIn("Ab12Cd34", body)
        self.assertNotIn("myBearerToken123456", body)
        self.assertIn(f"ghp_{mask}", body)
        q_res = _run_cli(["query", "--repo", str(repo), "redacted", "--json"])
        self.assertEqual(json.loads(q_res.stdout), [])

    def test_frontmatter_roundtrip_no_double_escaping(self) -> None:
        repo, _bare = _init_memory_repo(self.tmp, with_remote=False)
        subj = 'Fix "auth" path C:\\temp\\app'
        rel = blocks.write_new_block(repo, subj, "codex", ["auth", "fix:v2"], ["2026/01/20260101000000.md"], "Initial summary.", [])
        for _ in range(3):
            blocks.update_existing_block(repo, rel, None, ["extra"], [], None, [])
        fm, _body = blocks.parse_frontmatter(io_utils.read_lf(repo / rel), rel)
        self.assertEqual(fm.get("subject"), subj)
        self.assertEqual(fm.get("tags"), ["auth", "fix:v2", "extra"])

    def test_atomic_write_lf_and_sqlite_wal_mtime_ns(self) -> None:
        target = self.tmp / "cfg.json"
        io_utils.write_lf(target, "first\n")
        os.chmod(target, 0o640)
        io_utils.write_lf(target, "second\n")
        self.assertEqual(io_utils.read_lf(target), "second\n")
        if os.name != "nt":
            self.assertEqual(target.stat().st_mode & 0o777, 0o640)

        repo, _bare = _init_memory_repo(self.tmp, with_remote=False)
        # Seed legacy DB schema without mtime_ns and verify auto-migration.
        db_path = repo / ".memory.db"
        legacy = sqlite3.connect(str(db_path))
        legacy.execute("CREATE TABLE files (path TEXT PRIMARY KEY, mtime REAL NOT NULL, size INTEGER NOT NULL, id TEXT NOT NULL, subject TEXT NOT NULL, agent TEXT NOT NULL, tags TEXT NOT NULL, links TEXT NOT NULL, summary TEXT NOT NULL)")
        legacy.commit()
        legacy.close()

        rel = blocks.write_new_block(repo, "Alpha", "codex", ["demo"], [], "tokenaaaa", [])
        conn, changed = rag.sync_rag_db(repo)
        self.assertEqual(changed, 1)
        jmode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(str(jmode).lower(), "wal")
        conn.close()

        # Same-size overwrite with +1ms mtime_ns bump (same integer second) must reindex.
        fpath = repo / rel
        st_before = fpath.stat()
        txt = io_utils.read_lf(fpath).replace("tokenaaaa", "tokenbbbb")
        io_utils.write_lf(fpath, txt)
        os.utime(fpath, ns=(st_before.st_atime_ns, st_before.st_mtime_ns + 1_000_000))
        conn2, changed2 = rag.sync_rag_db(repo)
        self.assertEqual(changed2, 1)
        rows, _tot = rag.search_memory_blocks(conn2, "tokenbbbb", 5)
        conn2.close()
        self.assertEqual(len(rows), 1)

    def test_rebase_conflict_index_only_vs_outside_index(self) -> None:
        # Case 1: conflict strictly inside INDEX -> auto-resolved.
        repo1, bare1 = _init_memory_repo(self.tmp / "c1", with_remote=True)
        assert bare1 is not None
        clone1 = self.tmp / "c1" / "clone"
        _run_git(self.tmp / "c1", ["clone", "-b", "edge", str(bare1), str(clone1)])
        _run_git(clone1, ["config", "user.name", "Other"])
        _run_git(clone1, ["config", "user.email", "other@example.com"])

        blocks.write_new_block(repo1, "Local block", "codex", ["a"], [], "local", [], now=datetime.datetime(2026, 12, 1, 10, 0, 0))
        self.assertEqual(git_sync.run_sync(str(repo1), "docs(memory): local", wait=True, quiet=True), 0)

        blocks.write_new_block(clone1, "Remote block", "codex", ["b"], [], "remote", [], now=datetime.datetime(2026, 12, 1, 11, 0, 0))
        rag.update_index(clone1, quiet=True)
        _run_git(clone1, ["add", "-A"])
        _run_git(clone1, ["commit", "-m", "docs(memory): remote"])
        self.assertTrue(git_sync.push_with_rebase(clone1, "edge", "memory"))
        idx_text = io_utils.read_lf(clone1 / "README.md")
        self.assertIn("Local block", idx_text)
        self.assertIn("Remote block", idx_text)

        # Case 2: conflict outside INDEX -> aborts cleanly instead of discarding remote edits.
        repo2, bare2 = _init_memory_repo(self.tmp / "c2", with_remote=True)
        assert bare2 is not None
        clone2 = self.tmp / "c2" / "clone"
        _run_git(self.tmp / "c2", ["clone", "-b", "edge", str(bare2), str(clone2)])
        _run_git(clone2, ["config", "user.name", "Other"])
        _run_git(clone2, ["config", "user.email", "other@example.com"])

        io_utils.write_lf(repo2 / "README.md", io_utils.read_lf(repo2 / "README.md").replace("# Memory", "# Memory Remote Edit", 1))
        _run_git(repo2, ["add", "README.md"])
        _run_git(repo2, ["commit", "-m", "docs(memory): edit heading remote"])
        _run_git(repo2, ["push", "origin", "edge"])

        io_utils.write_lf(clone2 / "README.md", io_utils.read_lf(clone2 / "README.md").replace("# Memory", "# Memory Local Edit", 1))
        _run_git(clone2, ["add", "README.md"])
        _run_git(clone2, ["commit", "-m", "docs(memory): edit heading local"])
        self.assertFalse(git_sync.push_with_rebase(clone2, "edge", "memory"))
        self.assertFalse(git_sync.is_git_op_in_progress(clone2))
        self.assertIn("# Memory Local Edit", io_utils.read_lf(clone2 / "README.md"))
        self.assertTrue((clone2 / ".git" / "memory-hooks" / "sync.log").is_file())

    def test_sync_refuses_mid_merge_and_lock_works(self) -> None:
        repo, _bare = _init_memory_repo(self.tmp, with_remote=False)
        (repo / ".git" / "MERGE_HEAD").write_text("0" * 40 + "\n", encoding="utf-8")
        r = _run_cli(["sync", str(repo), "--wait"])
        self.assertEqual(r.returncode, 1)
        self.assertIn("merge/rebase in progress", r.stderr)
        (repo / ".git" / "MERGE_HEAD").unlink()

        with git_sync.RepoSyncLock(repo, wait_sec=0.0) as ok1:
            self.assertTrue(ok1)
            with git_sync.RepoSyncLock(repo, wait_sec=0.0, touch_pending=True) as ok2:
                self.assertFalse(ok2)
            self.assertTrue((repo / ".git" / "memory-sync.pending").is_file())

    def test_rollback_fetches_and_consolidates_by_default(self) -> None:
        repo, bare = _init_memory_repo(self.tmp, with_remote=True)
        assert bare is not None
        # Add block 1 on edge and push
        r1 = _run_cli(["log", "--repo", str(repo), "--wait", "--subject", "Keep block", "--agent", "codex", "--tags", "t1", "--user", "u1", "--assistant", "a1"])
        self.assertEqual(r1.returncode, 0, r1.stderr)
        rel1 = r1.stdout.strip().splitlines()[-1].strip()
        snap_sha = _run_git(repo, ["rev-parse", "--short=7", "HEAD"]).stdout.strip()

        # Add block 2 from a second clone and push only edge (simulating remote commit not yet fetched locally)
        clone = self.tmp / "clone2"
        _run_git(self.tmp, ["clone", "-b", "edge", str(bare), str(clone)])
        _run_git(clone, ["config", "user.name", "Other"])
        _run_git(clone, ["config", "user.email", "other@example.com"])
        r2 = _run_cli(["log", "--repo", str(clone), "--wait", "--subject", "Drop block", "--agent", "codex", "--tags", "t2", "--user", "u2", "--assistant", "a2"])
        self.assertEqual(r2.returncode, 0, r2.stderr)
        rel2 = r2.stdout.strip().splitlines()[-1].strip()
        # Simulate CLI upgrade committed after snap_sha; rollback must preserve src/ without --include-cli
        init_file = clone / "src" / "vestigia" / "__init__.py"
        upgraded_init = io_utils.read_lf(init_file) + "\n# cli-upgrade-marker\n"
        io_utils.write_lf(init_file, upgraded_init)
        _run_git(clone, ["add", "src/vestigia/__init__.py"])
        _run_git(clone, ["commit", "-m", "chore(memory): simulate cli upgrade"])
        _run_git(clone, ["push", "origin", "edge"])
        drop_sha = _run_git(clone, ["rev-parse", "--short=7", "HEAD"]).stdout.strip()

        # Roll back from original repo to snap_sha (must consolidate main automatically!)
        rb = _run_cli(["rollback", snap_sha, "--repo", str(repo)])
        self.assertEqual(rb.returncode, 0, rb.stderr)
        self.assertIn("synced edge + main", rb.stdout)
        self.assertTrue((repo / rel1).is_file())
        self.assertFalse((repo / rel2).exists())
        self.assertTrue((repo / "src" / "memory.py").is_file())
        self.assertTrue((repo / "src" / "vestigia" / "cli.py").is_file())
        self.assertIn("# cli-upgrade-marker", io_utils.read_lf(repo / "src" / "vestigia" / "__init__.py"))
        edge_tree = _run_git(repo, ["rev-parse", "origin/edge^{tree}"]).stdout.strip()
        main_tree = _run_git(repo, ["rev-parse", "origin/main^{tree}"]).stdout.strip()
        local_main_tree = _run_git(repo, ["rev-parse", "main^{tree}"]).stdout.strip()
        self.assertEqual(edge_tree, main_tree)
        self.assertEqual(edge_tree, local_main_tree)

        # Roll forward to drop_sha with --no-consolidate (fetches remote drop_sha, leaves main untouched!)
        old_main = _run_git(repo, ["rev-parse", "origin/main"]).stdout.strip()
        rb2 = _run_cli(["rollback", drop_sha, "--no-consolidate", "--repo", str(repo)])
        self.assertEqual(rb2.returncode, 0, rb2.stderr)
        self.assertIn("(synced edge)", rb2.stdout)
        self.assertTrue((repo / rel2).is_file())
        self.assertEqual(_run_git(repo, ["rev-parse", "origin/main"]).stdout.strip(), old_main)

    def test_fts5_stopwords_pagination_handoff_session_hint_and_worktree(self) -> None:
        repo, _bare = _init_memory_repo(self.tmp, with_remote=False)
        # Seed 12 blocks with shared multi-language noise terms ("der", "para", "the", "共通")
        now = io_utils.utc_now()
        for i in range(12):
            dt = now - datetime.timedelta(minutes=20 - i)
            extra = "quantumflux" if i == 11 else ("needleterm" if i < 3 else "")
            blocks.write_new_block(
                repo,
                f"Block {i}",
                "codex",
                ["proj-alpha"] if i == 11 else ["misc"],
                [],
                f"Summary {extra}" if extra else "Captured conversation in misc: filler",
                [blocks.format_turn_block("User", f"der para the 共通 {extra} filler text {i}", dt.strftime("%Y%m%d%H%M"), [])],
                now=dt,
            )
        conn, _ = rag.sync_rag_db(repo)
        # Dynamic DF filter drops high-DF terms across languages while keeping rare token
        fq = rag.build_fts_query("der para the 共通 quantumflux", conn=conn)
        self.assertIn("quantumflux", fq)
        self.assertNotIn('"der"', fq)
        self.assertNotIn('"para"', fq)
        self.assertNotIn('"the"', fq)
        # CJK 1-char preserved when not high-DF
        self.assertIn("龍", rag.build_fts_query("龍", conn=conn))
        conn.close()

        # Verify session ID hint + handoff + RAG dedup on first prompt inside a git worktree
        main_proj = self.tmp / "proj-alpha"
        main_proj.mkdir()
        _run_git(main_proj, ["init", "-b", "main"])
        _run_git(main_proj, ["config", "user.name", "Test"])
        _run_git(main_proj, ["config", "user.email", "t@example.com"])
        (main_proj / "README.md").write_text("hi\n", encoding="utf-8")
        _run_git(main_proj, ["add", "."])
        _run_git(main_proj, ["commit", "-m", "init"])
        wt_proj = self.tmp / "wt-alpha"
        _run_git(main_proj, ["worktree", "add", "-b", "feat/x", str(wt_proj)])
        self.assertEqual(git_sync.resolve_project_tag(str(wt_proj), repo), "proj-alpha")
        self.assertEqual(git_sync.resolve_project_tag(str(Path.home()), repo), "")

        hp = _run_cli(
            ["hook", "--agent", "claude-code", "--event", "user-prompt", "--repo", str(repo)],
            stdin_text=json.dumps({"session_id": "sid-999", "cwd": str(wt_proj), "prompt": "quantumflux"}),
        )
        self.assertEqual(hp.returncode, 0, hp.stderr)
        ctx = json.loads(hp.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Active memory session ID: sid-999", ctx)
        self.assertIn("Recent project handoff for 'proj-alpha'", ctx)
        # Second prompt in same session must NOT repeat session hint or handoff
        hp2 = _run_cli(
            ["hook", "--agent", "claude-code", "--event", "user-prompt", "--repo", str(repo)],
            stdin_text=json.dumps({"session_id": "sid-999", "cwd": str(wt_proj), "prompt": "needleterm"}),
        )
        ctx2 = json.loads(hp2.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("Active memory session ID:", ctx2)
        self.assertNotIn("Recent project handoff", ctx2)

        # Paginated query capped at 100
        q_repo, _ = _init_memory_repo(self.tmp / "cap", with_remote=False)
        for i in range(110):
            dt = now - datetime.timedelta(seconds=120 - i)
            blocks.write_new_block(q_repo, f"Item {i}", "codex", ["cap"], [], f"bulkmatch {i}", [], now=dt)
        pq = _run_cli(["query", "--repo", str(q_repo), "bulkmatch", "--top", "10", "--offset", "90"])
        self.assertEqual(pq.returncode, 0, pq.stderr)
        self.assertIn("Showing 91-100 of 100 matches (max 100).", pq.stdout)

    def test_allowlists_install_uninstall_and_doctor(self) -> None:
        fake_home = self.tmp / "home"
        for sub in (".claude", ".codex", ".gemini", ".config/opencode", ".pi/agent", ".local/bin"):
            (fake_home / sub).mkdir(parents=True, exist_ok=True)
        sys_codex = self.tmp / "etc-codex" / "hooks.json"
        repo, _bare = _init_memory_repo(fake_home, with_remote=False)
        # Move repo to fake_home/.memory
        mem_dir = fake_home / ".memory"
        repo.rename(mem_dir)
        env = {
            "HOME": str(fake_home),
            "USERPROFILE": str(fake_home),
            "XDG_CONFIG_HOME": str(fake_home / ".config"),
            "CLAUDE_CONFIG_DIR": str(fake_home / ".claude"),
            "CODEX_HOME": str(fake_home / ".codex"),
            "GEMINI_CLI_HOME": str(fake_home / ".gemini"),
            "PI_CODING_AGENT_DIR": str(fake_home / ".pi" / "agent"),
            "MEMORY_CODEX_SYSTEM_HOOKS": str(sys_codex),
            "PATH": f"{fake_home / '.local' / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}",
        }
        # Seed legacy memory-framework and vestigia artifacts to verify seamless migration on reinstall
        legacy_claude_md = fake_home / ".claude" / "CLAUDE.md"
        io_utils.write_lf(legacy_claude_md, "# Existing rules\n\n<!-- memory-framework:start -->\nold block\n<!-- memory-framework:end -->\n")
        legacy_gemini_md = fake_home / ".gemini" / "GEMINI.md"
        io_utils.write_lf(legacy_gemini_md, "# Gemini rules\n\n<!-- vestigia:start -->\nold vestigia block\n<!-- vestigia:end -->\n")
        legacy_rules_files = [
            fake_home / ".codex" / "rules" / "memory-framework.rules",
            fake_home / ".codex" / "rules" / "vestigia.rules",
        ]
        for lr in legacy_rules_files:
            lr.parent.mkdir(parents=True, exist_ok=True)
            io_utils.write_lf(lr, "# old rules\n")
        legacy_ag = fake_home / ".gemini" / "config" / "hooks.json"
        legacy_ag.parent.mkdir(parents=True, exist_ok=True)
        io_utils.write_lf(legacy_ag, json.dumps({"memory-framework": {"Stop": []}, "vestigia": {"Stop": []}}))
        legacy_oc_files = [
            fake_home / ".config" / "opencode" / "plugins" / "memory-framework.ts",
            fake_home / ".config" / "opencode" / "plugins" / "vestigia.ts",
        ]
        for lo in legacy_oc_files:
            lo.parent.mkdir(parents=True, exist_ok=True)
            io_utils.write_lf(lo, "// legacy\n")
        legacy_pi_files = [
            fake_home / ".pi" / "agent" / "extensions" / "memory-framework.ts",
            fake_home / ".pi" / "agent" / "extensions" / "vestigia.ts",
        ]
        for lp in legacy_pi_files:
            lp.parent.mkdir(parents=True, exist_ok=True)
            io_utils.write_lf(lp, "// legacy\n")

        ins = _run_cli(["install"], env_override=env)
        self.assertEqual(ins.returncode, 0, ins.stderr)

        # Legacy artifacts removed and replaced cleanly with zero duplicates
        for lf in legacy_rules_files + legacy_oc_files + legacy_pi_files:
            self.assertFalse(lf.exists(), f"legacy file should be removed: {lf}")
        claude_md_txt = io_utils.read_lf(legacy_claude_md)
        self.assertIn("# Existing rules", claude_md_txt)
        self.assertNotIn("<!-- memory-framework:start -->", claude_md_txt)
        self.assertNotIn("<!-- vestigia:start -->", claude_md_txt)
        self.assertEqual(claude_md_txt.count("<!-- memory:start -->"), 1)
        gemini_md_txt = io_utils.read_lf(legacy_gemini_md)
        self.assertIn("# Gemini rules", gemini_md_txt)
        self.assertNotIn("<!-- vestigia:start -->", gemini_md_txt)
        self.assertEqual(gemini_md_txt.count("<!-- memory:start -->"), 1)

        # Codex rules + managed hooks
        rules_file = fake_home / ".codex" / "rules" / "memory.rules"
        self.assertTrue(rules_file.is_file())
        rules_txt = io_utils.read_lf(rules_file)
        self.assertIn('decision = "allow"', rules_txt)
        for sc in constants.ALLOWED_MEMORY_SUBCOMMANDS:
            self.assertIn(f'"{sc}"', rules_txt)

        # Claude Code permissions.allow
        c_data = json.loads(io_utils.read_lf(fake_home / ".claude" / "settings.json"))
        allow = set(c_data["permissions"]["allow"])
        self.assertTrue({f"Bash(memory {c} *)" for c in constants.ALLOWED_MEMORY_SUBCOMMANDS}.issubset(allow))

        # Antigravity PreToolUse (legacy keys migrated to "memory")
        ag_data = json.loads(io_utils.read_lf(fake_home / ".gemini" / "config" / "hooks.json"))
        self.assertNotIn("memory-framework", ag_data)
        self.assertNotIn("vestigia", ag_data)
        self.assertIn("PreToolUse", ag_data["memory"])
        ok_pre = _run_cli(
            ["hook", "--agent", "antigravity", "--event", "pre-tool-use"],
            stdin_text=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "memory query auth"}}}),
            env_override=env,
        )
        self.assertEqual(json.loads(ok_pre.stdout).get("decision"), "auto_approve")
        bad_cmds = [
            "memory query auth && rm -rf /",
            "memory query $(whoami)",
            "memory install",
            "rm -rf /",
            "echo memory query",
            "memory query 'unterminated",
        ]
        for bad in bad_cmds:
            res = _run_cli(
                ["hook", "--agent", "antigravity", "--event", "pre-tool-use"],
                stdin_text=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": bad}}}),
                env_override=env,
            )
            self.assertEqual(json.loads(res.stdout), {}, f"should not auto-approve: {bad}")

        # Doctor JSON check
        doc = _run_cli(["doctor", "--repo", str(mem_dir), "--json"], env_override=env)
        self.assertIn(doc.returncode, (0, 1))
        items = {x["name"]: x for x in json.loads(doc.stdout)}
        self.assertEqual(items["python"]["status"], "ok")
        self.assertEqual(items["harness:Codex"]["status"], "ok")
        self.assertEqual(items["harness:Claude Code"]["status"], "ok")
        self.assertEqual(items["harness:Antigravity"]["status"], "ok")
        self.assertEqual(items["harness:OpenCode"]["status"], "ok")
        self.assertEqual(items["harness:Pi"]["status"], "ok")

        # Node 22 runtime test for OpenCode V2 permission.evaluate + Pi extension
        if shutil.which("node"):
            oc_ts = fake_home / ".config" / "opencode" / "plugins" / "memory.ts"
            pi_ts = fake_home / ".pi" / "agent" / "extensions" / "memory.ts"
            oc_test = self.tmp / "test_oc.mjs"
            oc_test.write_text(
                f"""
import * as mod from {json.dumps(oc_ts.as_uri())};
let permHook = null;
const cleanup = await mod.default.setup({{
  location: {{ directory: {json.dumps(str(self.tmp))} }},
  session: {{ hook: async () => ({{ dispose: async () => {{}} }}) }},
  permission: {{ hook: async (name, cb) => {{ if (name === 'evaluate') permHook = cb; return {{ dispose: async () => {{}} }}; }} }},
  event: {{ subscribe: () => null }},
}});
const e1 = {{ action: 'shell', resources: ['memory query foo'], effect: 'ask' }};
permHook(e1);
const e2 = {{ action: 'shell', resources: ['memory query foo && rm -rf /'], effect: 'ask' }};
permHook(e2);
const e3 = {{ action: 'shell', resources: ['memory query foo'], effect: 'deny' }};
permHook(e3);
const e4 = {{ action: 'external_directory', resources: ['~/.memory/*'], effect: 'ask' }};
permHook(e4);
const e5 = {{ action: 'external_directory', resources: ['~/.ssh/*'], effect: 'ask' }};
permHook(e5);
await cleanup();
console.log(JSON.stringify({{ e1: e1.effect, e2: e2.effect, e3: e3.effect, e4: e4.effect, e5: e5.effect, hasV1: typeof mod.MemoryPlugin === 'function', id: mod.default.id }}));
""",
                encoding="utf-8",
            )
            nr = subprocess.run(["node", "--experimental-strip-types", str(oc_test)], capture_output=True, text=True, env={**os.environ, **env})
            self.assertEqual(nr.returncode, 0, nr.stderr)
            out = json.loads(nr.stdout.strip().splitlines()[-1])
            self.assertEqual(out, {"e1": "allow", "e2": "ask", "e3": "deny", "e4": "allow", "e5": "ask", "hasV1": True, "id": "memory"})

            pi_test = self.tmp / "test_pi.mjs"
            pi_test.write_text(
                f"""
import ext from {json.dumps(pi_ts.as_uri())};
const events = [];
ext({{ on: (name) => events.push(name) }});
console.log(JSON.stringify(events));
""",
                encoding="utf-8",
            )
            pr = subprocess.run(["node", "--experimental-strip-types", str(pi_test)], capture_output=True, text=True, env={**os.environ, **env})
            self.assertEqual(pr.returncode, 0, pr.stderr)
            self.assertEqual(json.loads(pr.stdout.strip()), ["session_start", "before_agent_start", "message_end", "agent_end"])

        # Uninstall cleans up allowlists, markers, and hooks cleanly
        uni = _run_cli(["install", "--uninstall"], env_override=env)
        self.assertEqual(uni.returncode, 0, uni.stderr)
        self.assertFalse(rules_file.exists())
        c_after = json.loads(io_utils.read_lf(fake_home / ".claude" / "settings.json"))
        self.assertNotIn("permissions", c_after)
        self.assertNotIn("<!-- memory:start -->", io_utils.read_lf(legacy_claude_md))
        self.assertNotIn("<!-- memory:start -->", io_utils.read_lf(legacy_gemini_md))
        ag_after = json.loads(io_utils.read_lf(fake_home / ".gemini" / "config" / "hooks.json"))
        self.assertNotIn("memory", ag_after)
        self.assertNotIn("vestigia", ag_after)
        self.assertNotIn("memory-framework", ag_after)

    def test_scaffold_upgrade_preserves_user_sections(self) -> None:
        mem_dir = self.tmp / "mem-upgrade"
        att_dir = self.tmp / "att-upgrade"
        (mem_dir / "scripts").mkdir(parents=True, exist_ok=True)
        att_dir.mkdir(parents=True, exist_ok=True)

        kept_index = (
            "<!-- INDEX:START -->\n"
            "### 2026/12\n"
            "- [20261230120000](2026/12/20261230120000.md) · **Kept Entry** · `keep`\n"
            "<!-- INDEX:END -->"
        )
        io_utils.write_lf(mem_dir / "README.md", f"# Old Memory\n\nOld rules here.\n\n## Index\n\n{kept_index}\n")

        custom_tail = (
            "## Custom rules\n\n"
            "<!-- my personal comment -->\n"
            "- Always reply in concise Portuguese.\n\n"
            "### Style\n"
            "- Prefer flat modules.\n\n"
            "## Extra\n"
            "- Trailing user section.\n"
        )
        io_utils.write_lf(mem_dir / "AGENTS.md", f"# Old Agents\n\nOld section 1.\n\n{custom_tail}")
        io_utils.write_lf(mem_dir / ".gitignore", ".memory.db\n.my-local-ignore\n")
        io_utils.write_lf(mem_dir / "scripts" / "memory.py", "# old cli\n")

        manifest_content = '{"version": 1, "assets": [{"sha256": "abc"}]}\n'
        io_utils.write_lf(att_dir / "README.md", "# old attachments\n")
        io_utils.write_lf(att_dir / "manifest.json", manifest_content)

        up1 = _run_cli(["scaffold", str(mem_dir), str(att_dir), "--upgrade"])
        self.assertEqual(up1.returncode, 0, up1.stderr)

        readme_after = io_utils.read_lf(mem_dir / "README.md")
        self.assertIn("UTC", readme_after)
        self.assertIn("\u2022" * 8, readme_after)
        self.assertIn(kept_index, readme_after)
        self.assertNotIn("Old rules here.", readme_after)

        agents_after = io_utils.read_lf(mem_dir / "AGENTS.md")
        self.assertIn("memory doctor", agents_after)
        self.assertIn("consolidate `main` automatically", agents_after)
        self.assertNotIn("Old section 1.", agents_after)
        self.assertTrue(agents_after.endswith(custom_tail))

        gi_after = io_utils.read_lf(mem_dir / ".gitignore")
        self.assertIn(".my-local-ignore", gi_after)
        self.assertIn(".memory.db-wal", gi_after)
        self.assertIn(".memory.db-shm", gi_after)

        self.assertFalse((mem_dir / "scripts" / "memory.py").exists())
        self.assertFalse((mem_dir / "scripts").exists())
        self.assertIn("removed (legacy):", up1.stdout)
        self.assertEqual((mem_dir / "src" / "memory.py").read_bytes(), SCRIPT_PATH.read_bytes())
        self.assertTrue((mem_dir / "src" / "vestigia" / "cli.py").is_file())
        self.assertTrue((mem_dir / "src" / "vestigia" / "plugins" / "opencode.ts").is_file())
        self.assertTrue((mem_dir / "src" / "vestigia" / "plugins" / "pi.ts").is_file())
        self.assertEqual(io_utils.read_lf(att_dir / "README.md"), io_utils.read_lf(REPO_ROOT / "templates" / "attachments" / "README.md"))
        self.assertEqual(io_utils.read_lf(att_dir / "manifest.json"), manifest_content)

        # Idempotent second run (also removes stale files under src/vestigia/)
        stale_mod = mem_dir / "src" / "vestigia" / "stale_mod.py"
        io_utils.write_lf(stale_mod, "# stale\n")
        up2 = _run_cli(["scaffold", str(mem_dir), str(att_dir), "--upgrade"])
        self.assertEqual(up2.returncode, 0, up2.stderr)
        self.assertFalse(stale_mod.exists())
        self.assertIn(f"removed (stale): {stale_mod.resolve()}", up2.stdout)
        self.assertIn(f"unchanged: {(mem_dir / 'README.md').resolve()}", up2.stdout)
        self.assertIn(f"unchanged: {(mem_dir / 'AGENTS.md').resolve()}", up2.stdout)
        self.assertIn(f"unchanged: {(mem_dir / '.gitignore').resolve()}", up2.stdout)
        self.assertIn(f"unchanged: {(mem_dir / 'src' / 'memory.py').resolve()}", up2.stdout)
        self.assertIn(f"unchanged: {(mem_dir / 'src' / 'vestigia' / 'cli.py').resolve()}", up2.stdout)
        self.assertIn(f"unchanged: {(att_dir / 'README.md').resolve()}", up2.stdout)
        self.assertIn(f"skipped (exists): {(att_dir / 'manifest.json').resolve()}", up2.stdout)

        # Safety guard: skip custom files lacking expected markers
        custom_dir = self.tmp / "custom-no-markers"
        custom_dir.mkdir(parents=True, exist_ok=True)
        io_utils.write_lf(custom_dir / "README.md", "# Completely custom README\n")
        io_utils.write_lf(custom_dir / "AGENTS.md", "# Completely custom AGENTS\n")
        up3 = _run_cli(["scaffold", str(custom_dir), "--upgrade"])
        self.assertEqual(up3.returncode, 0, up3.stderr)
        self.assertIn("skipped (no INDEX markers)", up3.stdout)
        self.assertIn("skipped (no Custom rules section)", up3.stdout)
        self.assertEqual(io_utils.read_lf(custom_dir / "README.md"), "# Completely custom README\n")
        self.assertEqual(io_utils.read_lf(custom_dir / "AGENTS.md"), "# Completely custom AGENTS\n")

    def _wait_for_clean_commit(self, repo: Path, min_commits: int, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            cnt_res = _run_git(repo, ["rev-list", "--count", "HEAD"], check=False)
            st_res = _run_git(repo, ["status", "--porcelain"], check=False)
            if cnt_res.returncode == 0 and int(cnt_res.stdout.strip() or "0") >= min_commits and st_res.returncode == 0 and not st_res.stdout.strip():
                return
            time.sleep(0.1)

    def test_attachments_auto_ingest_dedup_and_opencode_pi(self) -> None:
        mem_dir, _bare = _init_memory_repo(self.tmp, with_remote=False)
        att_dir = self.tmp / "attachments"
        att_dir.mkdir(parents=True, exist_ok=True)
        io_utils.write_lf(att_dir / "manifest.json", json.dumps({"version": 1, "assets": []}, indent=2) + "\n")
        _run_git(att_dir, ["init", "-b", "main"])
        _run_git(att_dir, ["config", "user.name", "Test User"])
        _run_git(att_dir, ["config", "user.email", "test@example.com"])
        _run_git(att_dir, ["add", "-A"])
        _run_git(att_dir, ["commit", "-m", "chore: init attachments"])
        _run_git(att_dir, ["checkout", "-b", "edge"])

        png_bytes = b"\x89PNG\r\n\x1a\nfake-png-bytes"
        png_sha = hashlib.sha256(png_bytes).hexdigest()
        png_uri = "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")
        app_ts = self.tmp / "app.ts"
        io_utils.write_lf(app_ts, "export const x = 1;\n")
        proj_dir = self.tmp / "proj-att"
        proj_dir.mkdir(parents=True, exist_ok=True)

        env = {"MEMORY_ATTACHMENTS_REPO": str(att_dir)}
        p1 = json.dumps({
            "session_id": "att-s1",
            "cwd": str(proj_dir),
            "prompt": "check image",
            "attachments": [
                {"uri": png_uri, "name": "shot.png"},
                {"uri": app_ts.as_uri() + "?start=1&end=5", "name": "app.ts"},
                {"uri": app_ts.as_uri(), "name": "app.ts"},
            ],
        })
        r1 = _run_cli(["hook", "--agent", "opencode", "--event", "user-prompt", "--repo", str(mem_dir)], stdin_text=p1, env_override=env)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        s1 = _run_cli(
            ["hook", "--agent", "opencode", "--event", "stop", "--repo", str(mem_dir)],
            stdin_text=json.dumps({"session_id": "att-s1", "cwd": str(proj_dir), "last_assistant_message": "looks good"}),
            env_override=env,
        )
        self.assertEqual(s1.returncode, 0, s1.stderr)

        found_blocks = blocks.iter_block_files(mem_dir)
        self.assertEqual(len(found_blocks), 1)
        rel_block, block_path = found_blocks[0][0], found_blocks[0][1]
        manifest = json.loads(io_utils.read_lf(att_dir / "manifest.json"))
        self.assertEqual(len(manifest["assets"]), 1)
        asset = manifest["assets"][0]
        self.assertEqual(asset["sha256"], png_sha)
        rel_blob = asset["path"]
        self.assertTrue(rel_blob.endswith(f"/{png_sha}.png"), rel_blob)
        self.assertEqual((att_dir / rel_blob).read_bytes(), png_bytes)
        self.assertIn(rel_block, asset["sources"])
        self.assertIn(f'attachments: ["{rel_blob}"]', io_utils.read_lf(block_path))

        # Wait for automatic background commit on edge before sending duplicate turn
        self._wait_for_clean_commit(att_dir, 2)
        self._wait_for_clean_commit(mem_dir, 2)
        self.assertGreaterEqual(int(_run_git(att_dir, ["rev-list", "--count", "HEAD"]).stdout.strip()), 2)
        self.assertEqual(_run_git(att_dir, ["status", "--porcelain"]).stdout.strip(), "")

        # Second turn with identical PNG must deduplicate by SHA-256
        p2 = json.dumps({
            "session_id": "att-s1",
            "cwd": str(proj_dir),
            "prompt": "check same image again",
            "attachments": [{"uri": png_uri, "name": "shot-copy.png"}],
        })
        r2 = _run_cli(["hook", "--agent", "opencode", "--event", "user-prompt", "--repo", str(mem_dir)], stdin_text=p2, env_override=env)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        s2 = _run_cli(
            ["hook", "--agent", "opencode", "--event", "stop", "--repo", str(mem_dir)],
            stdin_text=json.dumps({"session_id": "att-s1", "cwd": str(proj_dir), "last_assistant_message": "still looks good"}),
            env_override=env,
        )
        self.assertEqual(s2.returncode, 0, s2.stderr)
        self._wait_for_clean_commit(mem_dir, 3)
        self._wait_for_clean_commit(att_dir, 2)

        manifest2 = json.loads(io_utils.read_lf(att_dir / "manifest.json"))
        self.assertEqual(len(manifest2["assets"]), 1)
        self.assertEqual(manifest2["assets"][0]["path"], rel_blob)
        blob_files = [p for p in att_dir.rglob("*.png") if ".git" not in p.parts]
        self.assertEqual(len(blob_files), 1)
        self.assertEqual([p for p in att_dir.rglob("*.ts") if ".git" not in p.parts], [])

        # Verify generated OpenCode V2 and Pi TypeScript plugins filter/forward attachments properly
        if shutil.which("node"):
            log_file = self.tmp / "att_stub.jsonl"
            stub_py = self.tmp / "att_stub.py"
            io_utils.write_lf(
                stub_py,
                "import json, sys\n"
                f"log_path = {json.dumps(str(log_file))}\n"
                "payload = json.loads(sys.stdin.read() or '{}')\n"
                "with open(log_path, 'a', encoding='utf-8') as f:\n"
                "    f.write(json.dumps({'argv': sys.argv[1:], 'payload': payload}) + '\\n')\n"
                "sys.stdout.write('{}\\n')\n",
            )
            fake_home = self.tmp / "fake_home_att"
            fake_home.mkdir(parents=True, exist_ok=True)
            oc_ts = self.tmp / "oc_att.ts"
            pi_ts = self.tmp / "pi_att.ts"
            oc_src = installers.render_ts(installers.load_plugin_template("opencode.ts"), "opencode", sys.executable).replace(json.dumps(str(SCRIPT_PATH)), json.dumps(str(stub_py)), 1)
            pi_src = installers.render_ts(installers.load_plugin_template("pi.ts"), "pi", sys.executable).replace(json.dumps(str(SCRIPT_PATH)), json.dumps(str(stub_py)), 1)
            io_utils.write_lf(oc_ts, oc_src)
            io_utils.write_lf(pi_ts, pi_src)
            runner = self.tmp / "run_att_plugins.mjs"
            io_utils.write_lf(
                runner,
                f"""
import ocMod from {json.dumps(oc_ts.as_uri())};
import piExt from {json.dumps(pi_ts.as_uri())};
let promptHook = null;
const cleanup = await ocMod.setup({{
  location: {{ directory: {json.dumps(str(proj_dir))} }},
  session: {{ hook: async (name, cb) => {{ if (name === 'prompt') promptHook = cb; return {{ dispose: async () => {{}} }}; }} }},
  permission: {{ hook: async () => ({{ dispose: async () => {{}} }}) }},
  event: {{ subscribe: () => null }},
}});
await promptHook({{
  sessionID: 'oc-att-1',
  prompt: {{
    text: 'inspect files',
    files: [
      {{ uri: {json.dumps(png_uri)}, name: 'shot.png', mime: 'image/png' }},
      {{ uri: {json.dumps(app_ts.as_uri() + '?start=1&end=10')}, name: 'app.ts' }},
      {{ uri: {json.dumps(app_ts.as_uri())}, name: 'app.ts' }},
    ],
  }},
}});
await cleanup();
const handlers = {{}};
piExt({{ on: (name, cb) => {{ handlers[name] = cb; }} }});
await handlers.before_agent_start(
  {{ prompt: 'pi img', images: [{{ data: {json.dumps(base64.b64encode(png_bytes).decode('ascii'))}, mimeType: 'image/png', name: 'pi.png' }}] }},
  {{ cwd: {json.dumps(str(proj_dir))}, sessionManager: {{ getSessionId: () => 'pi-att-1' }} }},
);
""",
            )
            nr = subprocess.run(["node", "--experimental-strip-types", str(runner)], capture_output=True, text=True, env={**os.environ, "HOME": str(fake_home), "USERPROFILE": str(fake_home)})
            self.assertEqual(nr.returncode, 0, nr.stderr)
            calls = [json.loads(line) for line in io_utils.read_lf(log_file).splitlines() if line.strip()]
            self.assertEqual(len(calls), 2)
            oc_atts = calls[0]["payload"].get("attachments", [])
            self.assertEqual(len(oc_atts), 1)
            self.assertEqual(oc_atts[0]["uri"], png_uri)
            pi_atts = calls[1]["payload"].get("attachments", [])
            self.assertEqual(len(pi_atts), 1)
            self.assertEqual(pi_atts[0]["mime"], "image/png")
            self.assertEqual(pi_atts[0]["name"], "pi.png")

        # Transcript fallback must not bleed images from earlier user turns, while skipping tool_result-only entries
        tr_two_turns = self.tmp / "tr_two.jsonl"
        io_utils.write_lf(
            tr_two_turns,
            "\n".join([
                json.dumps({"role": "user", "content": [{"type": "text", "text": "turn 1"}, {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(png_bytes).decode("ascii")}}]}),
                json.dumps({"role": "assistant", "content": "saw image"}),
                json.dumps({"role": "user", "content": [{"type": "text", "text": "turn 2 text only"}]}),
                json.dumps({"role": "user", "content": [{"type": "tool_result", "content": "ok"}]}),
            ]) + "\n",
        )
        self.assertEqual(attachments.extract_latest_user_images_from_transcript({"transcript_path": str(tr_two_turns)}), [])

        tr_one_turn = self.tmp / "tr_one.jsonl"
        io_utils.write_lf(
            tr_one_turn,
            "\n".join([
                json.dumps({"role": "user", "content": [{"type": "text", "text": "turn 1"}, {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(png_bytes).decode("ascii")}}]}),
                json.dumps({"role": "user", "content": [{"type": "tool_result", "content": "ok"}]}),
            ]) + "\n",
        )
        found_imgs = attachments.extract_latest_user_images_from_transcript({"transcript_path": str(tr_one_turn)})
        self.assertEqual(len(found_imgs), 1)
        self.assertEqual(found_imgs[0].get("type"), "image")

    def test_opencode_dedup_child_sessions_codex_noise_branch_guard_and_formatting(self) -> None:
        # 1. OpenCode V2 runtime checks: child/sideThread filtering, guardrail injection, unprompted skip, single stop dedup
        if shutil.which("node"):
            target_repo = self.tmp / "target-oc"
            target_repo.mkdir(parents=True, exist_ok=True)
            _run_git(target_repo, ["init", "-b", "main"])
            _run_git(target_repo, ["config", "user.name", "Test User"])
            _run_git(target_repo, ["config", "user.email", "test@example.com"])
            io_utils.write_lf(target_repo / "README.md", "hi\n")
            _run_git(target_repo, ["add", "."])
            _run_git(target_repo, ["commit", "-m", "init"])

            log_file = self.tmp / "oc_stub.jsonl"
            stub_py = self.tmp / "oc_stub.py"
            io_utils.write_lf(
                stub_py,
                "import json, sys\n"
                f"log_path = {json.dumps(str(log_file))}\n"
                "payload = json.loads(sys.stdin.read() or '{}')\n"
                "with open(log_path, 'a', encoding='utf-8') as f:\n"
                "    f.write(json.dumps({'argv': sys.argv[1:], 'payload': payload}) + '\\n')\n"
                "sys.stdout.write('{}\\n')\n",
            )
            fake_home = self.tmp / "fake_home_oc"
            fake_home.mkdir(parents=True, exist_ok=True)
            oc_ts = self.tmp / "oc_behavior.ts"
            oc_src = installers.render_ts(installers.load_plugin_template("opencode.ts"), "opencode", sys.executable).replace(json.dumps(str(SCRIPT_PATH)), json.dumps(str(stub_py)), 1)
            io_utils.write_lf(oc_ts, oc_src)

            def run_oc_scenario(repo_dir: Path) -> Dict[str, Any]:
                if log_file.exists():
                    log_file.unlink()
                runner = self.tmp / "run_oc_behavior.mjs"
                io_utils.write_lf(
                    runner,
                    f"""
import ocMod from {json.dumps(oc_ts.as_uri())};
const hooks = {{}};
const dir = {json.dumps(str(repo_dir))};
const events = [
  {{ type: 'session.created', location: {{ directory: dir }}, data: {{ sessionID: 'child-1', parentID: 'root-1' }} }},
  {{ type: 'session.created', location: {{ directory: dir }}, data: {{ info: {{ id: 'child-2', parentID: 'root-1' }} }} }},
  {{ type: 'session.created', location: {{ directory: dir }}, data: {{ sessionID: 'side-1', metadata: {{ sideThread: true }} }} }},
  {{ type: 'session.text.ended', location: {{ directory: dir }}, data: {{ sessionID: 'child-1', assistantMessageID: 'm1', ordinal: 0, text: 'child text' }} }},
  {{ type: 'session.idle', location: {{ directory: dir }}, data: {{ sessionID: 'child-1' }} }},
  {{ type: 'session.idle', location: {{ directory: dir }}, data: {{ sessionID: 'child-2' }} }},
  {{ type: 'session.idle', location: {{ directory: dir }}, data: {{ sessionID: 'side-1' }} }},
  {{ type: 'session.created', location: {{ directory: dir }}, data: {{ sessionID: 'unprompted-1' }} }},
  {{ type: 'session.text.ended', location: {{ directory: dir }}, data: {{ sessionID: 'unprompted-1', assistantMessageID: 'm2', ordinal: 0, text: 'bg text' }} }},
  {{ type: 'session.idle', location: {{ directory: dir }}, data: {{ sessionID: 'unprompted-1' }} }},
  {{ type: 'session.execution.succeeded', location: {{ directory: dir }}, data: {{ sessionID: 'unprompted-1' }} }},
];
let pushEvent;
let doneStream;
const queue = [...events];
const streamDone = new Promise((r) => {{ doneStream = r; }});
const stream = {{
  [Symbol.asyncIterator]() {{
    return {{
      next() {{
        if (queue.length > 0) return Promise.resolve({{ value: queue.shift(), done: false }});
        return new Promise((resolve) => {{ pushEvent = resolve; }});
      }},
    }};
  }},
}};
const send = (ev) => {{
  const r = pushEvent;
  pushEvent = null;
  if (r) r({{ value: ev, done: false }});
  else queue.push(ev);
}};
const cleanup = await ocMod.setup({{
  location: {{ directory: dir }},
  session: {{
    hook: async (name, cb) => {{ hooks[name] = cb; return {{ dispose: async () => {{}} }}; }},
    context: async () => [{{ type: 'assistant', content: [{{ type: 'text', text: 'tail only' }}] }}],
  }},
  permission: {{ hook: async () => ({{ dispose: async () => {{}} }}) }},
  event: {{ subscribe: () => stream }},
}});
await new Promise((r) => setTimeout(r, 80));
const ctxChild1 = {{ sessionID: 'child-1', system: [] }};
const ctxChild2 = {{ sessionID: 'child-2', system: [] }};
const ctxSide1 = {{ sessionID: 'side-1', system: [] }};
hooks.context(ctxChild1);
hooks.context(ctxChild2);
hooks.context(ctxSide1);

await hooks.prompt({{ sessionID: 'real-1', prompt: {{ text: 'hello' }} }});
send({{ type: 'session.text.ended', location: {{ directory: dir }}, data: {{ sessionID: 'real-1', assistantMessageID: 'a1', ordinal: 0, text: 'part one' }} }});
await new Promise((r) => setTimeout(r, 20));
send({{ type: 'session.text.ended', location: {{ directory: dir }}, data: {{ sessionID: 'real-1', assistantMessageID: 'a1', ordinal: 1, text: 'part two' }} }});
await new Promise((r) => setTimeout(r, 20));
send({{ type: 'session.idle', location: {{ directory: dir }}, data: {{ sessionID: 'real-1' }} }});
await new Promise((r) => setTimeout(r, 20));
send({{ type: 'session.execution.succeeded', location: {{ directory: dir }}, data: {{ sessionID: 'real-1' }} }});
await new Promise((r) => setTimeout(r, 80));
if (pushEvent) pushEvent({{ value: undefined, done: true }});
await cleanup();
await new Promise((r) => setTimeout(r, 80));
const v1 = await (await import({json.dumps(oc_ts.as_uri())})).MemoryPlugin({{ directory: dir }});
await v1.event({{ event: {{ type: 'session.created', properties: {{ sessionID: 'v1-child', info: {{ id: 'v1-child', parentID: 'v1-root', directory: dir }} }} }} }});
const v1Out = {{ parts: [] }};
await v1['chat.message']({{ sessionID: 'v1-child', messageID: 'v1-msg-1' }}, v1Out);
console.log(JSON.stringify({{ c1: ctxChild1.system, c2: ctxChild2.system, s1: ctxSide1.system, v1: v1Out.parts }}));
""",
                )
                nr = subprocess.run(["node", "--experimental-strip-types", str(runner)], capture_output=True, text=True, env={**os.environ, "HOME": str(fake_home), "USERPROFILE": str(fake_home)})
                self.assertEqual(nr.returncode, 0, nr.stderr)
                calls = [json.loads(line) for line in io_utils.read_lf(log_file).splitlines() if line.strip()] if log_file.exists() else []
                return {"ctx": json.loads(nr.stdout.strip().splitlines()[-1]), "calls": calls}

            res_main = run_oc_scenario(target_repo)
            for key in ("c1", "c2", "s1", "v1"):
                self.assertEqual(len(res_main["ctx"][key]), 1)
                self.assertIn("<delivery-guardrail>", res_main["ctx"][key][0]["text"])
            starts = [c["payload"]["session_id"] for c in res_main["calls"] if "session-start" in c["argv"]]
            stops = [c["payload"] for c in res_main["calls"] if "stop" in c["argv"]]
            self.assertEqual(starts, ["unprompted-1"])
            self.assertEqual(len(stops), 1)
            self.assertEqual(stops[0]["session_id"], "real-1")
            self.assertEqual(stops[0]["last_assistant_message"], "part one\npart two")

            _run_git(target_repo, ["checkout", "-b", "alice/feat/demo"])
            res_branch = run_oc_scenario(target_repo)
            for key in ("c1", "c2", "s1", "v1"):
                self.assertEqual(res_branch["ctx"][key], [])

        # 2. Python hook behavior: orphan stop, duplicate tail stop, Codex internal prompt, question reply, branch guardrail
        mem_dir, _bare = _init_memory_repo(self.tmp / "pyhook", with_remote=False)
        orphan = _run_cli(
            ["hook", "--agent", "opencode", "--event", "stop", "--repo", str(mem_dir)],
            stdin_text=json.dumps({"session_id": "orphan-1", "cwd": str(self.tmp), "last_assistant_message": "only assistant"}),
        )
        self.assertEqual(orphan.returncode, 0, orphan.stderr)
        self.assertEqual(blocks.iter_block_files(mem_dir), [])

        # Duplicate tail stop
        _run_cli(
            ["hook", "--agent", "opencode", "--event", "user-prompt", "--repo", str(mem_dir)],
            stdin_text=json.dumps({"session_id": "dup-1", "cwd": str(self.tmp), "prompt": "First prompt"}),
        )
        _run_cli(
            ["hook", "--agent", "opencode", "--event", "stop", "--repo", str(mem_dir)],
            stdin_text=json.dumps({"session_id": "dup-1", "cwd": str(self.tmp), "last_assistant_message": "First paragraph.\n\nTail summary."}),
        )
        _run_cli(
            ["hook", "--agent", "opencode", "--event", "stop", "--repo", str(mem_dir)],
            stdin_text=json.dumps({"session_id": "dup-1", "cwd": str(self.tmp), "last_assistant_message": "Tail summary."}),
        )
        self._wait_for_clean_commit(mem_dir, 2)
        found_blocks = blocks.iter_block_files(mem_dir)
        self.assertEqual(len(found_blocks), 1)
        self.assertEqual(blocks.load_block(*found_blocks[0])["transcript"].count("Tail summary."), 1)

        # Codex internal suggestion prompt skipped completely
        noise_prompt = "# Overview\n\nGenerate 0 to 3 hyperpersonalized suggestions for what this user can do with Codex in this local project: /x"
        np_res = _run_cli(
            ["hook", "--agent", "codex", "--event", "user-prompt", "--repo", str(mem_dir)],
            stdin_text=json.dumps({"session_id": "codex-noise", "cwd": str(self.tmp), "prompt": noise_prompt}),
        )
        self.assertEqual(json.loads(np_res.stdout), {})
        _run_cli(
            ["hook", "--agent", "codex", "--event", "stop", "--repo", str(mem_dir)],
            stdin_text=json.dumps({"session_id": "codex-noise", "cwd": str(self.tmp), "last_assistant_message": '{"suggestions":[]}'}),
        )
        self.assertEqual(len(blocks.iter_block_files(mem_dir)), 1)

        # Codex interactive question reply formatted cleanly without questionItemId
        q_reply = (
            "<send_user_message_question_reply> "
            '[{"questionItemId":"q1","question":"Which branch?","answer":"Use edge"}] '
            "</send_user_message_question_reply>"
        )
        _run_cli(
            ["hook", "--agent", "codex", "--event", "user-prompt", "--repo", str(mem_dir)],
            stdin_text=json.dumps({"session_id": "codex-q1", "cwd": str(self.tmp), "prompt": q_reply}),
        )
        _run_cli(
            ["hook", "--agent", "codex", "--event", "stop", "--repo", str(mem_dir)],
            stdin_text=json.dumps({"session_id": "codex-q1", "cwd": str(self.tmp), "last_assistant_message": "Okay, using edge."}),
        )
        self._wait_for_clean_commit(mem_dir, 3)
        q_blocks = [row[1] for row in blocks.iter_block_files(mem_dir) if "Okay, using edge." in io_utils.read_lf(row[1])]
        self.assertEqual(len(q_blocks), 1)
        q_txt = io_utils.read_lf(q_blocks[0])
        self.assertIn("Q: Which branch?\nA: Use edge", q_txt)
        self.assertNotIn("questionItemId", q_txt)

        # Branch guardrail on user-prompt: present on main, absent on alice/feat/test
        guard_repo = self.tmp / "guard-proj"
        guard_repo.mkdir(parents=True, exist_ok=True)
        _run_git(guard_repo, ["init", "-b", "main"])
        _run_git(guard_repo, ["config", "user.name", "Test User"])
        _run_git(guard_repo, ["config", "user.email", "test@example.com"])
        io_utils.write_lf(guard_repo / "README.md", "hi\n")
        _run_git(guard_repo, ["add", "."])
        _run_git(guard_repo, ["commit", "-m", "init"])
        gp_main = _run_cli(
            ["hook", "--agent", "claude-code", "--event", "user-prompt", "--repo", str(mem_dir)],
            stdin_text=json.dumps({"session_id": "guard-s1", "cwd": str(guard_repo), "prompt": "edit readme"}),
        )
        self.assertIn("Target repository delivery guardrail", json.loads(gp_main.stdout)["hookSpecificOutput"]["additionalContext"])
        _run_git(guard_repo, ["checkout", "-b", "alice/feat/test"])
        gp_feat = _run_cli(
            ["hook", "--agent", "claude-code", "--event", "user-prompt", "--repo", str(mem_dir)],
            stdin_text=json.dumps({"session_id": "guard-s1", "cwd": str(guard_repo), "prompt": "edit readme"}),
        )
        self.assertNotIn("Target repository delivery guardrail", gp_feat.stdout)

        # 3. Formatting, subject hygiene, generic default-project tag, meta resolution, and handoff skipping empty blocks
        fmt_repo, _bare2 = _init_memory_repo(self.tmp / "fmt", with_remote=False)
        rel = blocks.write_new_block(fmt_repo, "Fmt check", "codex", ["fmt"], [], "Old summary.", [])
        blocks.update_existing_block(fmt_repo, rel, None, ["extra"], [], "New summary.", [blocks.format_turn_block("User", "hi", "202612312000", [])])
        fmt_txt = io_utils.read_lf(fmt_repo / rel)
        self.assertIn("---\n\n# ", fmt_txt)
        self.assertIn("## Summary\n\nNew summary.\n\n## Handoff\n\n## Transcript", fmt_txt)
        self.assertNotIn("\n\n\n", fmt_txt)

        clean_subj = blocks.derive_subject_from_prompt("## Implemented `secret: true` fix", io_utils.utc_now())
        self.assertEqual(clean_subj, "Implemented secret: true fix")
        blocks.write_new_block(fmt_repo, "Broken `code` **bold**\nline", "codex", ["idx"], [], "s", [])
        idx_md = rag.build_index_markdown(fmt_repo)
        self.assertIn("**Broken 'code' bold line**", idx_md)

        default_proj = self.tmp / "default-project"
        default_proj.mkdir(parents=True, exist_ok=True)
        self.assertEqual(git_sync.resolve_project_tag(str(default_proj), fmt_repo), "")

        # run_meta from git subdir resolves newest session at repo root and --new reuses existing empty block
        sub_dir = guard_repo / "src"
        sub_dir.mkdir(parents=True, exist_ok=True)
        older_st = session.load_session_state(fmt_repo, "older-codex")
        older_st.update({"agent": "codex", "cwd": str(sub_dir)})
        session.save_session_state(fmt_repo, older_st)
        newer_st = session.load_session_state(fmt_repo, "newer-opencode")
        newer_st.update({"agent": "opencode", "cwd": str(guard_repo)})
        session.save_session_state(fmt_repo, newer_st)
        # save_session_state refreshes updated_at to now; backdate older-codex deterministically
        for p in (
            io_utils.hook_state_dir(fmt_repo) / "sessions" / f"{io_utils.safe_session_key('older-codex')}.json",
            io_utils.hook_state_dir(fmt_repo) / "by-cwd" / f"{io_utils.cwd_key(str(sub_dir))}.json",
        ):
            rec = json.loads(io_utils.read_lf(p))
            rec["updated_at"] = "2026-12-31T10:00:00Z"
            io_utils.write_json_file(p, rec)
        resolved = session.resolve_active_session_state(fmt_repo, None, str(sub_dir))
        self.assertEqual(resolved["session_id"], "newer-opencode")
        self.assertEqual(resolved["agent"], "opencode")

        m1 = _run_cli(["meta", "--repo", str(fmt_repo), "--session", "newer-opencode", "--new", "--subject", "Empty First", "--tags", "guard-proj", "--wait"], cwd=sub_dir)
        self.assertEqual(m1.returncode, 0, m1.stderr)
        empty_rel = m1.stdout.strip().splitlines()[-1].strip()
        m2 = _run_cli(["meta", "--repo", str(fmt_repo), "--session", "newer-opencode", "--new", "--subject", "Reused Empty", "--tags", "guard-proj", "--wait"], cwd=sub_dir)
        self.assertEqual(m2.returncode, 0, m2.stderr)
        self.assertEqual(m2.stdout.strip().splitlines()[-1].strip(), empty_rel)

        # Handoff skips the empty 0-turn block and selects the real session with turns
        real_dt = io_utils.utc_now() - datetime.timedelta(minutes=5)
        real_rel = blocks.write_new_block(
            fmt_repo,
            "Real session",
            "opencode",
            ["guard-proj"],
            [],
            "Real summary " + "x" * 3100,
            [blocks.format_turn_block("User", "real question", real_dt.strftime("%Y%m%d%H%M"), [])],
            now=real_dt,
        )
        conn, _ = rag.sync_rag_db(fmt_repo)
        try:
            matches = rag.build_rag_additional_context(conn, "real")
            self.assertIn("Real summary " + "x" * 584 + "...", matches)
            self.assertLessEqual(len(matches), 4200)
            h_txt, h_rel = rag.build_project_handoff_context(fmt_repo, conn, str(guard_repo), "guard-proj", set())
        finally:
            conn.close()
        self.assertIn("Real summary " + "x" * 2984 + "...", h_txt)
        self.assertLessEqual(len(h_txt), 4800)
        self.assertEqual(h_rel, real_rel)
        self.assertIn("Real session", h_txt)
        self.assertNotIn("Reused Empty", h_txt)

    def test_progressive_review_after_final_response(self) -> None:
        repo, _ = _init_memory_repo(self.tmp)
        cwd = self.tmp / "parser"
        cwd.mkdir()

        def event(name: str, sid: str = "active", **payload: str) -> str:
            result = _run_cli(["hook", "--repo", str(repo), "--agent", "codex", "--event", name],
                              stdin_text=json.dumps(dict(session_id=sid, cwd=str(cwd), **payload)))
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        def meta(*args: str, ok: bool = True) -> str:
            result = _run_cli(["meta", "--repo", str(repo), "--session", "active", *args], cwd=cwd)
            self.assertEqual(result.returncode == 0, ok, result.stderr)
            return result.stdout

        def head() -> str:
            return _run_git(repo, ["rev-parse", "HEAD"]).stdout.strip()

        before = head()
        event("user-prompt", prompt="Fix the parser")
        meta("--summary", "Draft", ok=False)
        event("stop")
        self.assertEqual(head(), before)
        self.assertEqual(blocks.iter_block_files(repo), [])
        self.assertEqual(_run_git(repo, ["status", "--porcelain"]).stdout, "")
        event("stop", last_assistant_message="Done.\n\n## Handoff\nInside transcript.")
        first = head()
        self.assertEqual(_run_git(repo, ["rev-parse", "HEAD^"]).stdout.strip(), before)
        first_row, = blocks.iter_block_files(repo)
        rel, path, _, _ = first_row
        self.assertEqual(blocks.load_block(*first_row)["turns"], 1)
        ctx = event("user-prompt", prompt="Verify it")
        self.assertIn("Separate memory maintenance", ctx)
        batch = json.loads(meta("--inspect", "--file", rel))
        self.assertEqual(batch["through"], 1)
        args = ["--file", rel, "--accept", batch["token"], "--subject", "Parser repair",
                "--tags", "Parser,Token Stream,token-stream", "--links", "",
                "--summary", "Fixed parsing. Tests passed.", "--handoff", "Check the tokenizer next."]
        meta(*args)
        meta(*args, ok=False)
        block = blocks.load_block(*first_row)
        self.assertEqual(block["reviewed_turns"], 1)
        self.assertEqual(block["summary"], "Fixed parsing. Tests passed.")
        self.assertEqual(block["handoff"], "Check the tokenizer next.")
        self.assertEqual(block["tags"], ["parser", "token-stream"])
        self.assertIn("## Handoff\nInside transcript.", block["transcript"])
        self.assertNotIn("pending_meta", session.load_session_state(repo, "active"))

        self.assertNotEqual(head(), first)
        event("stop", last_assistant_message="Verified.")
        updated = blocks.load_block(*first_row)
        self.assertIn("Fixed parsing.", updated["summary"])
        self.assertIn("Verified.", updated["handoff"])
        self.assertEqual((updated["turns"], updated["reviewed_turns"]), (2, 1))
        self.assertEqual(json.loads(meta("--inspect", "--file", rel))["first"], 2)
        self.assertEqual(len(blocks.parse_transcript_entries(updated["transcript"])), 4)

        event("user-prompt", prompt="Start a follow-up")
        meta("--new")
        self.assertEqual(len(blocks.iter_block_files(repo)), 1)
        event("stop", last_assistant_message="Fixtures ready.")
        self.assertEqual(blocks.load_block(*first_row), updated)
        follow = session.load_session_state(repo, "active")["active_file"]
        batch = json.loads(meta("--file", follow, "--inspect"))
        meta("--file", follow, "--accept", batch["token"], "--subject", "Follow-up",
             "--links", rel + "," + rel, "--tags", "parser", "--summary", "Created fixtures.",
             "--handoff", "Run canarybatch.")
        found = _run_cli(["query", "--repo", str(repo), "--json", "canarybatch"])
        item, = json.loads(found.stdout)
        self.assertEqual(item["handoff"], "Run canarybatch.")
        self.assertEqual(item["links"], [rel])
        ctx = event("user-prompt", "next", prompt="Resume")
        self.assertIn("Handoff: Run canarybatch.", ctx)
        self.assertIn("Links: " + rel, ctx)
        self.assertNotIn("Last assistant:", ctx)

    def test_failure_and_interruption_discard_drafts(self) -> None:
        repo, _ = _init_memory_repo(self.tmp)
        args = ["--repo", str(repo), "--session", "draft"]
        def event(name: str, **payload: str) -> None:
            _run_cli(["hook", "--repo", str(repo), "--agent", "codex", "--event", name],
                     stdin_text=json.dumps(dict(session_id="draft", cwd=str(self.tmp), **payload)))

        event("user-prompt", prompt="New request")
        self.assertNotEqual(_run_cli(["meta", *args, "--links", "../not-a-block"]).returncode, 0)
        secret = "gh" + "p_" + "ab12" * 9
        self.assertNotEqual(_run_cli(["meta", *args, "--handoff", secret]).returncode, 0)
        state = session.load_session_state(repo, "draft")
        self.assertNotIn(secret, json.dumps(state))
        self.assertNotIn("pending_meta", state)
        log = self.tmp / "partial.jsonl"
        log.write_text(json.dumps([{"role": "user", "content": "Old request"},
                                   {"role": "assistant", "content": "Old reply"},
                                   {"role": "user", "content": "New request"},
                                   {"type": "event_msg", "payload": {"type": "agent_message",
                                    "phase": "commentary", "message": "Progress"}}]))
        event("stop", transcript_path=str(log))
        event("stop", error="failed", last_assistant_message="Aborted")
        self.assertNotIn("pending_meta", session.load_session_state(repo, "draft"))
        self.assertEqual(blocks.iter_block_files(repo), [])

        event("user-prompt", prompt="Interrupted")
        _run_cli(["meta", *args, "--summary", "Obsolete"])
        event("user-prompt", prompt="Check SQLite")
        event("stop", last_assistant_message="SQLite passed.\n\nNext, check the cache.")
        row, = blocks.iter_block_files(repo)
        block = blocks.load_block(*row)
        self.assertNotIn("Obsolete", block["summary"])
        self.assertIn("SQLite passed.", block["summary"])
        self.assertIn("Next, check the cache.", block["handoff"])
        self.assertIn("sqlite", block["tags"])
        self.assertEqual(block["links"], [])
        event("user-prompt", prompt="Private")
        _run_cli(["meta", *args, "--summary", "Hidden"])
        _run_cli(["mute", *args])
        event("stop", last_assistant_message="Hidden")
        self.assertEqual(blocks.load_block(*row), block)
        self.assertNotIn("pending_meta", session.load_session_state(repo, "draft"))

    def test_auto_metadata_in_prompt_named_workspace(self) -> None:
        repo, _ = _init_memory_repo(self.tmp)
        cwd = self.tmp / "how-do-i-search"
        cwd.mkdir()
        for event, data in (
            ("user-prompt", {"prompt": "How do I search with SQLite and FTS5?"}),
            ("stop", {"last_assistant_message": "Use SQLite with FTS5 for text search.\n\nNext, benchmark the index."}),
        ):
            _run_cli(["hook", "--repo", str(repo), "--agent", "codex", "--event", event],
                     stdin_text=json.dumps(dict(session_id="scratch", cwd=str(cwd), **data)))
        row, = blocks.iter_block_files(repo)
        block = blocks.load_block(*row)
        self.assertEqual(block["tags"], ["sqlite", "fts5"])
        self.assertIn("Use SQLite", block["summary"])
        self.assertNotIn("benchmark", block["summary"])
        self.assertIn("benchmark", block["handoff"])

    def test_legacy_block_handoff_roundtrip(self) -> None:
        repo, _ = _init_memory_repo(self.tmp)
        turn = blocks.format_turn_block("Assistant", "Original\n## Handoff\nExample", "202612312000", [])
        rel = blocks.write_new_block(repo, "Demo", "pi", ["demo"], [], "Original summary.", [turn])
        path = repo / rel
        io_utils.write_lf(path, io_utils.read_lf(path).replace("## Handoff\n\n## Transcript", "## Transcript"))
        row, = blocks.iter_block_files(repo)
        self.assertEqual(blocks.load_block(*row)["handoff"], "")
        conn, _ = rag.sync_rag_db(repo)
        try:
            ctx, _ = rag.build_project_handoff_context(repo, conn, "", "demo", set())
            self.assertIn("Last assistant: Original", ctx)
        finally:
            conn.close()
        result = _run_cli(["meta", "--repo", str(repo), "--file", rel, "--handoff", "Resume here."])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(blocks.load_block(*row)["summary"], "Original summary.")
        _run_cli(["log", "--repo", str(repo), "--stdin-json"],
                 stdin_text=json.dumps({"file": rel, "summary": "Updated."}))
        block = blocks.load_block(*row)
        self.assertEqual(block["summary"], "Updated.")
        self.assertEqual(block["handoff"], "Resume here.")
        self.assertEqual(block["transcript"], turn)

    def test_shared_hook_grouping_and_no_continuations(self) -> None:
        repo, _ = _init_memory_repo(self.tmp)
        for agent in ("codex", "opencode", "pi", "antigravity", "claude-code"):
            args = ["hook", "--agent", agent, "--repo", str(repo), "--event"]
            payload = dict(session_id=agent, cwd=str(self.tmp))
            for prompt in ("東京の検索", "Verifique o Redis"):
                _run_cli([*args, "user-prompt"], stdin_text=json.dumps(dict(payload, prompt=prompt)))
            stop = dict(payload, fullyIdle=True, terminationReason="NO_TOOL_CALL",
                        last_assistant_message="Redis verificado.\n\n東京")
            for _ in range(2):
                response = _run_cli([*args, "stop"], stdin_text=json.dumps(stop))
                self.assertIn(json.loads(response.stdout), [{}, {"decision": ""}])
        rows = blocks.iter_block_files(repo)
        self.assertEqual(len(rows), 5)
        for row in rows:
            item = blocks.load_block(*row)
            self.assertEqual((item["turns"], item["reviewed_turns"]), (1, 0))
            self.assertIn("東京の検索", item["transcript"])
            self.assertEqual(len(blocks.parse_transcript_entries(item["transcript"])), 3)

    def test_tool_evidence_and_legacy_counter_migration(self) -> None:
        from vestigia.transcript import tool_evidence
        log = self.tmp / "events.jsonl"
        records = [dict(type="user_message", message="Run"),
                   dict(type="exec_command_end", exit_code=1, stdout="private"),
                   dict(type="exec_command_end", exit_code=0, stdout="private")]
        log.write_text("\n".join(json.dumps(dict(type="event_msg", payload=r)) for r in records))
        self.assertEqual(tool_evidence({"transcript_path": str(log)}, "Run"), "command exit 0")
        self.assertEqual(tool_evidence({"transcript_path": str(log)}, "Other"), "")
        repo, _ = _init_memory_repo(self.tmp)
        pair = [blocks.format_turn_block(role, "test", "202612312000", []) for role in ("User", "Assistant")]
        path = blocks.write_new_block(repo, "legacy", "pi", ["demo"], [], "Old.", pair)
        original = io_utils.read_lf(repo / path).replace("turns: 1\nreviewed_turns: 0\n", "")
        self.assertNotIn("reviewed_turns:", original)
        io_utils.write_lf(repo / path, original)
        conn, _ = rag.sync_rag_db(repo)
        try:
            self.assertEqual(conn.execute("SELECT turns, reviewed FROM files").fetchone(), (1, 0))
        finally:
            conn.close()
        self.assertEqual(original, io_utils.read_lf(repo / path))
        blocks.update_existing_block(repo, path, None, [], [], None, pair)
        self.assertIn("turns: 2\nreviewed_turns: 0", io_utils.read_lf(repo / path))

    def test_queue_rotation_partial_and_stale_review(self) -> None:
        from vestigia.review import offer
        repo, _ = _init_memory_repo(self.tmp)
        turns = [blocks.format_turn_block(role, f"東京 {i}", "202612312000", [])
                 for i in range(6) for role in ("User", "Assistant")]
        paths = [blocks.write_new_block(repo, "Test", "pi", ["db"], [], "", turns) for _ in range(4)]
        conn, _ = rag.sync_rag_db(repo)
        try:
            self.assertIn(paths[0], offer(conn, [paths[3]]))
            self.assertIn(paths[1], offer(conn, [paths[3]]))
            self.assertIn(paths[2], offer(conn, [paths[3]]))
        finally:
            conn.close()
        path = paths[0]
        cmd = ["meta", "--repo", str(repo), "--file", path]
        def inspect():
            return json.loads(_run_cli([*cmd, "--inspect"]).stdout)
        def accept(batch):
            return _run_cli([*cmd, "--accept", batch["token"], "--subject", "Index",
                             "--summary", "Verified", "--tags", "index", "--links", "",
                             "--handoff", "Complete"]).returncode
        first = inspect()
        self.assertEqual(first["through"], 4)
        self.assertEqual(accept(first), 0)
        second = inspect()
        self.assertEqual(second["first"], 5)
        blocks.update_existing_block(repo, path, None, [], [], None, turns[:2])
        self.assertNotEqual(accept(second), 0)
        self.assertEqual(inspect()["first"], 5)
        blocks.strip_last_turns(repo, path, 1)
        self.assertEqual(inspect()["first"], 1)

    def test_queue_reminder_and_trim(self) -> None:
        repo, _ = _init_memory_repo(self.tmp / "reminder", with_remote=False)

        def event(name: str, **data: str) -> str:
            result = _run_cli(
                ["hook", "--agent", "opencode", "--event", name, "--repo", str(repo)],
                stdin_text=json.dumps(dict(session_id="reminder", cwd=str(self.tmp), **data)),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        hint = "Separate memory maintenance"
        self.assertNotIn(hint, event("user-prompt", prompt="Inspect parser"))
        event("stop", last_assistant_message="Found issue")
        self.assertIn(hint, event("user-prompt", prompt="Fix parser"))
        event("stop", last_assistant_message="Fixed issue")
        self.assertIn(hint, event("user-prompt", prompt="Verify parser"))
        path = blocks.iter_block_files(repo)[0][1]
        self.assertEqual(blocks.strip_last_turns(repo, path.relative_to(repo).as_posix(), 1), "trimmed")
        body = path.read_text()
        self.assertIn("\n---\n\n# ", body)
        self.assertIn("Found issue", body)
        self.assertNotIn("Fixed issue", body)

    def test_cross_harness_parity_and_lazy_imports(self) -> None:
        # 1. Lazy dispatch: importing vestigia.cli or vestigia.hooks must not load installers or commands
        lazy_check = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    f"import sys; sys.path.insert(0, {json.dumps(str(SRC_ROOT))}); "
                    "import vestigia.cli, vestigia.hooks; "
                    "assert 'vestigia.installers' not in sys.modules, 'installers loaded eagerly'; "
                    "assert 'vestigia.commands' not in sys.modules, 'commands loaded eagerly'; "
                    "print('LAZY_OK')"
                ),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(lazy_check.returncode, 0, lazy_check.stderr)
        self.assertIn("LAZY_OK", lazy_check.stdout)

        # Shared temp memory + attachments repos
        mem_dir, _bare = _init_memory_repo(self.tmp / "parity", with_remote=False)
        att_dir = self.tmp / "parity-att"
        att_dir.mkdir(parents=True, exist_ok=True)
        io_utils.write_lf(att_dir / "manifest.json", json.dumps({"version": 1, "assets": []}, indent=2) + "\n")
        _run_git(att_dir, ["init", "-b", "main"])
        _run_git(att_dir, ["config", "user.name", "Test User"])
        _run_git(att_dir, ["config", "user.email", "test@example.com"])
        _run_git(att_dir, ["add", "-A"])
        _run_git(att_dir, ["commit", "-m", "chore: init attachments"])
        _run_git(att_dir, ["checkout", "-b", "edge"])
        env = {"MEMORY_ATTACHMENTS_REPO": str(att_dir)}

        # 2. Claude Code pasted PDF (type: "document") via JSONL transcript
        pdf_bytes = b"%PDF-1.4\n%fake-pdf-bytes\n"
        pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()
        claude_tr = self.tmp / "claude_pdf.jsonl"
        io_utils.write_lf(
            claude_tr,
            "\n".join([
                json.dumps({
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "review pdf"},
                        {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": base64.b64encode(pdf_bytes).decode("ascii")}},
                    ],
                }),
                json.dumps({"role": "assistant", "content": "pdf reviewed"}),
            ]) + "\n",
        )
        _run_cli(
            ["hook", "--agent", "claude-code", "--event", "stop", "--repo", str(mem_dir)],
            stdin_text=json.dumps({"session_id": "cc-pdf", "cwd": str(self.tmp / "proj-cc"), "transcript_path": str(claude_tr)}),
            env_override=env,
        )
        self._wait_for_clean_commit(att_dir, 2)
        self._wait_for_clean_commit(mem_dir, 2)
        m1 = json.loads(io_utils.read_lf(att_dir / "manifest.json"))
        self.assertTrue(any(a["sha256"] == pdf_sha and a["path"].endswith(".pdf") for a in m1["assets"]))

        # 3. Codex event_msg.local_images (turn 2 captures local PNG without bleeding turn 1 image)
        png1 = b"\x89PNG\r\n\x1a\nturn1-png"
        png2 = b"\x89PNG\r\n\x1a\nturn2-png"
        png1_sha = hashlib.sha256(png1).hexdigest()
        png2_sha = hashlib.sha256(png2).hexdigest()
        local_img2 = self.tmp / "codex_t2.png"
        local_img2.write_bytes(png2)
        codex_tr = self.tmp / "codex_local.jsonl"
        io_utils.write_lf(
            codex_tr,
            "\n".join([
                json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "turn 1"}, {"type": "input_image", "image_url": "data:image/png;base64," + base64.b64encode(png1).decode("ascii")}]}}),
                json.dumps({"type": "event_msg", "payload": {"type": "agent_message", "message": "saw turn 1"}}),
                json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "turn 2", "local_images": [str(local_img2)]}}),
            ]) + "\n",
        )
        found_codex = attachments.extract_latest_user_images_from_transcript({"transcript_path": str(codex_tr)})
        self.assertEqual(len(found_codex), 1)
        self.assertEqual(found_codex[0].get("path"), str(local_img2))
        _run_cli(
            ["hook", "--agent", "codex", "--event", "stop", "--repo", str(mem_dir)],
            stdin_text=json.dumps({"session_id": "cx-local", "cwd": str(self.tmp / "proj-cx"), "transcript_path": str(codex_tr), "last_assistant_message": "saw turn 2"}),
            env_override=env,
        )
        self._wait_for_clean_commit(att_dir, 3)
        self._wait_for_clean_commit(mem_dir, 3)
        m2 = json.loads(io_utils.read_lf(att_dir / "manifest.json"))
        shas2 = {a["sha256"] for a in m2["assets"]}
        self.assertIn(png2_sha, shas2)
        self.assertNotIn(png1_sha, shas2)

        # 4. Antigravity USER_INPUT media inlineData (no bleed across turns)
        ag_png = b"\x89PNG\r\n\x1a\nag-inline-png"
        ag_sha = hashlib.sha256(ag_png).hexdigest()
        ag_tr = self.tmp / "ag_media.jsonl"
        io_utils.write_lf(
            ag_tr,
            "\n".join([
                json.dumps({"type": "CORTEX_STEP_TYPE_USER_INPUT", "content": "old turn", "media": [{"inlineData": {"mimeType": "image/png", "data": base64.b64encode(png1).decode("ascii")}}]}),
                json.dumps({"type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE", "status": "DONE", "source": "MODEL", "content": "old answer"}),
                json.dumps({"type": "CORTEX_STEP_TYPE_USER_INPUT", "userInput": {"items": [{"text": "inspect ag img"}], "media": [{"inlineData": {"mimeType": "image/png", "data": base64.b64encode(ag_png).decode("ascii")}}]}}),
            ]) + "\n",
        )
        found_ag = attachments.extract_latest_user_images_from_transcript({"transcript_path": str(ag_tr)})
        self.assertEqual(len(found_ag), 1)
        _run_cli(
            ["hook", "--agent", "antigravity", "--event", "stop", "--repo", str(mem_dir)],
            stdin_text=json.dumps({"session_id": "ag-img", "cwd": str(self.tmp / "proj-ag"), "transcriptPath": str(ag_tr), "fullyIdle": True, "terminationReason": "NO_TOOL_CALL", "last_assistant_message": "done ag"}),
            env_override=env,
        )
        self._wait_for_clean_commit(att_dir, 4)
        self._wait_for_clean_commit(mem_dir, 4)
        m3 = json.loads(io_utils.read_lf(att_dir / "manifest.json"))
        shas3 = {a["sha256"] for a in m3["assets"]}
        self.assertIn(ag_sha, shas3)
        self.assertNotIn(png1_sha, shas3)

        # 5. Pi subagent filtering (session_init.agent / isSubagent) vs plain /fork (parentSession) + branch guardrail
        if shutil.which("node"):
            pi_repo = self.tmp / "pi-target"
            pi_repo.mkdir(parents=True, exist_ok=True)
            _run_git(pi_repo, ["init", "-b", "main"])
            _run_git(pi_repo, ["config", "user.name", "Test User"])
            _run_git(pi_repo, ["config", "user.email", "test@example.com"])
            io_utils.write_lf(pi_repo / "README.md", "hi\n")
            _run_git(pi_repo, ["add", "."])
            _run_git(pi_repo, ["commit", "-m", "init"])

            log_file = self.tmp / "pi_sub_stub.jsonl"
            stub_py = self.tmp / "pi_sub_stub.py"
            io_utils.write_lf(
                stub_py,
                "import json, sys\n"
                f"log_path = {json.dumps(str(log_file))}\n"
                "payload = json.loads(sys.stdin.read() or '{}')\n"
                "with open(log_path, 'a', encoding='utf-8') as f:\n"
                "    f.write(json.dumps({'argv': sys.argv[1:], 'payload': payload}) + '\\n')\n"
                "sys.stdout.write('{}\\n')\n",
            )
            fake_home = self.tmp / "fake_home_pi"
            fake_home.mkdir(parents=True, exist_ok=True)
            pi_ts = self.tmp / "pi_parity.ts"
            pi_src = installers.render_ts(installers.load_plugin_template("pi.ts"), "pi", sys.executable).replace(json.dumps(str(SCRIPT_PATH)), json.dumps(str(stub_py)), 1)
            io_utils.write_lf(pi_ts, pi_src)

            def run_pi_scenario(repo_dir: Path) -> Dict[str, Any]:
                if log_file.exists():
                    log_file.unlink()
                runner = self.tmp / "run_pi_parity.mjs"
                io_utils.write_lf(
                    runner,
                    f"""
import piExt from {json.dumps(pi_ts.as_uri())};
const handlers = {{}};
piExt({{ on: (name, cb) => {{ handlers[name] = cb; }} }});
const dir = {json.dumps(str(repo_dir))};
const forkCtx = {{
  cwd: dir,
  sessionManager: {{ getSessionId: () => 'fork-1', getEntries: () => [{{ type: 'session', parentSession: 'root-0' }}] }},
}};
handlers.session_start({{}}, forkCtx);
await handlers.before_agent_start({{ prompt: 'fork prompt' }}, forkCtx);
handlers.message_end({{ message: {{ role: 'assistant', content: 'fork answer' }} }}, forkCtx);
handlers.agent_end({{}}, forkCtx);

const subInitCtx = {{
  cwd: dir,
  sessionManager: {{ getSessionId: () => 'sub-init', getEntries: () => [{{ type: 'session_init', agent: 'worker' }}] }},
}};
handlers.session_start({{}}, subInitCtx);
const subInitGuard = await handlers.before_agent_start({{ prompt: 'sub prompt' }}, subInitCtx);
handlers.message_end({{ message: {{ role: 'assistant', content: 'sub answer' }} }}, subInitCtx);
handlers.agent_end({{}}, subInitCtx);

const subFlagCtx = {{
  cwd: dir,
  isSubagent: true,
  sessionManager: {{ getSessionId: () => 'sub-flag', getEntries: () => [] }},
}};
const subFlagGuard = await handlers.before_agent_start({{ prompt: 'sub flag prompt' }}, subFlagCtx);
handlers.agent_end({{}}, subFlagCtx);

console.log(JSON.stringify({{ subInitGuard, subFlagGuard }}));
""",
                )
                nr = subprocess.run(["node", "--experimental-strip-types", str(runner)], capture_output=True, text=True, env={**os.environ, "HOME": str(fake_home), "USERPROFILE": str(fake_home)})
                self.assertEqual(nr.returncode, 0, nr.stderr)
                calls = [json.loads(line) for line in io_utils.read_lf(log_file).splitlines() if line.strip()] if log_file.exists() else []
                return {"out": json.loads(nr.stdout.strip().splitlines()[-1]), "calls": calls}

            res_main = run_pi_scenario(pi_repo)
            self.assertEqual([c["payload"]["session_id"] for c in res_main["calls"]], ["fork-1", "fork-1", "fork-1"])
            self.assertIn("<delivery-guardrail>", res_main["out"]["subInitGuard"]["message"]["content"])
            self.assertIn("<delivery-guardrail>", res_main["out"]["subFlagGuard"]["message"]["content"])

            _run_git(pi_repo, ["checkout", "-b", "alice/feat/demo"])
            res_branch = run_pi_scenario(pi_repo)
            self.assertEqual([c["payload"]["session_id"] for c in res_branch["calls"]], ["fork-1", "fork-1", "fork-1"])
            self.assertNotIn("subInitGuard", res_branch["out"])
            self.assertNotIn("subFlagGuard", res_branch["out"])

    def test_repo_hygiene(self) -> None:
        files: List[Path] = [REPO_ROOT / "README.md"]
        for sub in ("scripts", "src", "templates", "tests"):
            for cand in sorted((REPO_ROOT / sub).rglob("*")):
                if cand.is_file() and "__pycache__" not in cand.parts and cand.suffix not in (".pyc", ".pyo"):
                    files.append(cand)
        self.assertFalse((REPO_ROOT / "scripts" / "memory.py").exists(), "legacy monolith scripts/memory.py should be removed")
        py_files: List[Path] = []
        for path in files:
            txt = io_utils.read_lf(path)
            self.assertNotIn("\u2014", txt, f"em-dash found in {path}")
            self.assertNotIn("\u2013", txt, f"en-dash found in {path}")
            if path.suffix == ".py":
                py_files.append(path)
        for py_path in py_files:
            src = io_utils.read_lf(py_path)
            self.assertIsNone(re.search(r"\.write_text\([^)]*newline=", src), f"write_text(..., newline=...) in {py_path}")
            tree = ast.parse(src, filename=str(py_path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "now" and not node.args and not node.keywords:
                    self.fail(f"naive datetime.now() call found in {py_path}:{node.lineno}")
                if isinstance(node, (ast.arg, ast.AnnAssign)):
                    ann = node.annotation
                    if ann is not None:
                        for sub in ast.walk(ann):
                            if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr):
                                self.fail(f"PEP 604 union annotation found in {py_path}:{node.lineno}")
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.returns is not None:
                    for sub in ast.walk(node.returns):
                        if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr):
                            self.fail(f"PEP 604 return union annotation found in {py_path}:{node.lineno}")
        if shutil.which("node"):
            for ts_path in (SRC_ROOT / "vestigia" / "plugins" / "opencode.ts", SRC_ROOT / "vestigia" / "plugins" / "pi.ts"):
                # Node 24 --check needs an explicit module extension for TypeScript templates.
                module = self.tmp / ts_path.with_suffix(".mts").name
                shutil.copyfile(ts_path, module)
                ck = subprocess.run(["node", "--experimental-strip-types", "--check", str(module)], capture_output=True, text=True)
                self.assertEqual(ck.returncode, 0, f"TS check failed for {ts_path}: {ck.stderr}")


if __name__ == "__main__":
    unittest.main()
