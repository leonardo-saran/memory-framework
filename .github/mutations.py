"""Targeted mutation tests. Never change the working checkout."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Each mutant must produce an assertion failure in its named contract test.
CASES = [
    (
        "security",
        "len(val) < min_len",
        "len(val) > min_len",
        "test_capture.Privacy.test_bare_and_quoted_environment_secrets",
    ),
    (
        "security",
        "if norm_cmp(cand) not in",
        "if norm_cmp(cand) in",
        "test_capture.Privacy.test_command_boundaries",
    ),
    (
        "outbox",
        "applied = actual == expected",
        "applied = False",
        "test_reliability.Reliability.test_interrupted_rename",
    ),
    (
        "outbox",
        "if not applied and actual != original:",
        "if False:",
        "test_reliability.Reliability.test_independent_session_survives_conflict",
    ),
    (
        "outbox",
        "if not link_attachments_to_block",
        "if False and not link_attachments_to_block",
        "test_payloads.Payloads.test_link_retry_does_not_duplicate_turn",
    ),
    (
        "blocks",
        "return count if 0 <= count",
        "return 0 if 0 <= count",
        "test_memory.VestigiaTest.test_queue_rotation_partial_and_stale_review",
    ),
    (
        "review",
        "token != fingerprint",
        "False",
        "test_memory.VestigiaTest.test_queue_rotation_partial_and_stale_review",
    ),
    (
        "review",
        "start + 4",
        "start + 5",
        "test_memory.VestigiaTest.test_queue_rotation_partial_and_stale_review",
    ),
    (
        "review",
        "ORDER BY offered, id",
        "ORDER BY id",
        "test_memory.VestigiaTest.test_queue_rotation_partial_and_stale_review",
    ),
    (
        "commands",
        "if args.turns < 1:",
        "if args.turns < 0:",
        "test_operations.Operations.test_forget_validation_before_deletion",
    ),
    (
        "git_sync",
        "return (0 if cons_ok else 1), committed",
        "return 0, committed",
        "test_sync.Sync.test_worker_reports_errors",
    ),
    (
        "rag",
        "for rel in set(existing) - seen:",
        "for rel in ():",
        "test_operations.Operations.test_search_pages_and_removal",
    ),
]


CASES += [
    (
        "outbox",
        "if path and fingerprint in",
        "if False and fingerprint in",
        "test_payloads.Payloads.test_link_retry_does_not_duplicate_turn",
    ),
    (
        "outbox",
        "if stats(repo)[0] > link_count(repo):",
        "if stats(repo)[0]:",
        "test_payloads.Payloads.test_review_while_attachment_offline",
    ),
    (
        "outbox",
        "if not applied and event",
        "if False and event",
        "test_payloads.Payloads.test_legacy_pending_after_metadata_edit",
    ),
    (
        "outbox",
        "if sid in blocked or",
        "if False or",
        "test_capture.Capture.test_queue_saturation_and_invalid_destination",
    ),
    ("outbox", ">= 10000", "> 10000", "test_capture.Capture.test_queue_saturation_and_invalid_destination"),
    (
        "outbox",
        "synchronous=FULL",
        "synchronous=NORMAL",
        "test_capture.Capture.test_portable_journal_without_posix_permissions",
    ),
    (
        "outbox",
        "secure_delete=ON",
        "secure_delete=OFF",
        "test_capture.Capture.test_portable_journal_without_posix_permissions",
    ),
    (
        "review",
        "size + len(turn) > 8000",
        "size + len(turn) > 9000",
        "test_capture.Capture.test_review_snapshot_boundaries",
    ),
    (
        "review",
        'fm.get("id") != path.stem',
        "False",
        "test_capture.Capture.test_review_snapshot_boundaries",
    ),
    (
        "security",
        "if quote is not None:",
        "if quote is None:",
        "test_capture.Privacy.test_command_boundaries",
    ),
    (
        "security",
        "return _ENV_SECRET_RE.sub(_sub_env, out)",
        "return out",
        "test_capture.Privacy.test_bare_and_quoted_environment_secrets",
    ),
    (
        "hooks",
        "if previous and previous != clean:",
        "if False:",
        "test_memory.VestigiaTest.test_shared_hook_grouping_and_no_continuations",
    ),
    ("git_sync", "interval = max(5, sec)", "interval = max(1, sec)", "test_sync.Sync.test_watch"),
    (
        "git_sync",
        "for _ in range(5):",
        "for _ in range(4):",
        "test_sync.Sync.test_worker_coalesces_and_bounds_retries",
    ),
    ("git_sync", "if not remote_sha:", "if False:", "test_sync.Sync.test_quiet_errors"),
    (
        "commands",
        "if args.mute:",
        "if False:",
        "test_operations.Operations.test_forget_validation_before_deletion",
    ),
    ("commands", "if args.tag:", "if False:", "test_operations.Operations.test_forget_scopes_and_purge"),
    (
        "blocks",
        "if keep_n == 0:",
        "if keep_n <= 1:",
        "test_operations.Operations.test_forget_validation_before_deletion",
    ),
]


def run(case):
    module, before, after, test = case
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for folder in ["src", "templates", "tests"]:
            shutil.copytree(ROOT / folder, root / folder, ignore=shutil.ignore_patterns("__pycache__"))
        path = root / "src" / "vestigia" / (module + ".py")
        code = path.read_text(encoding="utf8")
        if code.count(before) != 1:
            raise RuntimeError(f"Update mutation target in {module}: {before}")
        path.write_bytes(code.replace(before, after).encode())
        proc = subprocess.run(
            [sys.executable, "-m", "unittest", test],
            cwd=root / "tests",
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True,
            text=True,
            timeout=90,
        )
        if proc.returncode != 1 or "FAILED (failures=1)" not in proc.stderr:
            print(proc.stderr[-1500:], file=sys.stderr)
            raise RuntimeError(f"Surviving or invalid mutation in {module}: {before}")
        print(f"Detected {module} mutation in {test}")


if __name__ == "__main__":
    for case in CASES:
        run(case)
    print(f"Detected {len(CASES)} of {len(CASES)} targeted mutations")
