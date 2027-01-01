"""Local SQLite journal. Producers never acquire the Git lock to enqueue."""
import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from .io_utils import hook_log_error, hook_state_dir, read_lf, write_lf
from .session import clear_pending_turn, load_session_state, save_session_state, track_session_file


def location(repo):
    return hook_state_dir(repo) / "outbox.sqlite"


def connect(repo):
    path = location(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), timeout=3)
    if os.name == "posix":
        path.chmod(0o600)
    db.execute("PRAGMA synchronous=FULL")
    db.execute("PRAGMA secure_delete=ON")
    db.execute("""CREATE TABLE IF NOT EXISTS events (
        seq INTEGER PRIMARY KEY, key TEXT UNIQUE, sid TEXT, data TEXT,
        target TEXT, original TEXT, expected TEXT, attempts INTEGER DEFAULT 0,
        retry REAL DEFAULT 0)""")
    db.execute("CREATE TABLE IF NOT EXISTS receipts (sid TEXT PRIMARY KEY, key TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS links (key TEXT PRIMARY KEY, target TEXT, chunks TEXT, assets TEXT, retry REAL DEFAULT 0)")
    return db


def link_count(repo):
    with closing(connect(repo)) as db:
        return db.execute("SELECT count(*) FROM links").fetchone()[0]


def stats(repo):
    if not location(repo).exists():
        return 0, 0
    with closing(connect(repo)) as db:
        return db.execute("SELECT count(*)+(SELECT count(*) FROM links),count(CASE WHEN attempts>0 THEN 1 END)+(SELECT count(*) FROM links) FROM events").fetchone()


def enqueue(repo, state, event):
    sid = state["session_id"]
    key = state.get("input_id") or hashlib.sha256((sid + event["hash"]).encode()).hexdigest()
    event.update({k: state.get(k) for k in ("agent", "cwd", "new_topic")})
    data = json.dumps(event, ensure_ascii=False)
    with closing(connect(repo)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM receipts WHERE sid=? AND key=?", (sid, key)).fetchone():
            return
        if db.execute("SELECT count(*) FROM events").fetchone()[0] >= 10000:
            raise RuntimeError("outbox capacity reached")
        db.execute("INSERT OR IGNORE INTO events(key,sid,data) VALUES(?,?,?)", (key, sid, data))
        db.execute("INSERT OR REPLACE INTO receipts VALUES(?,?)", (sid, key))


def acknowledge(repo, state):
    """Reconcile a crash between committing the receipt and clearing the prompt."""
    key = state.get("input_id")
    if not key or not location(repo).exists():
        return
    with closing(connect(repo)) as db:
        if db.execute("SELECT 1 FROM receipts WHERE sid=? AND key=?", (state["session_id"], key)).fetchone():
            clear_pending_turn(state)


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def drain(repo, force=False, limit=32):
    """Caller holds RepoSyncLock. A durable intent precedes each atomic rename."""
    if not location(repo).exists():
        return 0
    from .hooks import capture_completed_turn
    from .blocks import split_body
    count = 0
    with closing(connect(repo)) as db:
        rows = db.execute("""SELECT seq,key,sid,data,target,original,expected,attempts,retry FROM events
            WHERE ? OR sid NOT IN (SELECT sid FROM events WHERE retry > ?)
            ORDER BY seq LIMIT ?""", (force, time.time(), limit)).fetchall()
        blocked = set()
        for seq, key, sid, data, target, original, expected, attempts, retry in rows:
            if sid in blocked or (not force and retry > time.time()):
                blocked.add(sid)
                continue
            try:
                event = json.loads(data)
                state = load_session_state(repo, sid)
                applied = False
                if target:
                    path = repo / target
                    if path.resolve() != path or repo not in path.parents:
                        raise ValueError("invalid journal path")
                    actual = digest(read_lf(path)) if path.exists() else None
                    applied = actual == expected
                    if not applied and event["attachments"] and actual:
                        applied = "\n\n".join(event["chunks"]) in split_body(read_lf(path))[2]
                    if not applied and actual != original:
                        raise RuntimeError("conflicting pending write")

                def persist(path, text):
                    if path.resolve() != path or repo not in path.parents:
                        raise ValueError("unsafe destination")
                    before = digest(read_lf(path)) if path.exists() else None
                    with db:
                        db.execute("UPDATE events SET target=?,original=?,expected=? WHERE seq=?",
                                   (path.relative_to(repo).as_posix(), before, digest(text), seq))
                    write_lf(path, text, durable=True)

                if not applied:
                    event["active_file"] = state.get("active_file")
                    target = capture_completed_turn(repo, event, event["user"], event["answer"],
                                                    event["chunks"], event["evidence"], persist)
                db.execute("BEGIN IMMEDIATE")
                state = load_session_state(repo, sid)
                if state.get("input_id") == key:
                    clear_pending_turn(state)
                state["active_file"] = target
                state["last_turn_hash"] = event["hash"]
                track_session_file(state, target)
                save_session_state(repo, state)
                with db:
                    db.execute("DELETE FROM events WHERE seq=?", (seq,))
                    if event["attachments"]:
                        db.execute("INSERT INTO links(key,target,chunks,assets) VALUES(?,?,?,?)",
                                   (key,target,digest("\n\n".join(event["chunks"])),json.dumps(event["attachments"])))
                    else:
                        count += 1
            except Exception as exc:
                db.rollback()
                blocked.add(sid)
                with db:
                    db.execute("UPDATE events SET attempts=attempts+1,retry=? WHERE seq=?",
                               (time.time() + min(300, 2**min(attempts,9)), seq))
                hook_log_error(repo, f"pending capture {seq}: {type(exc).__name__}")
        count += retry_links(repo, db, force, limit)
    return count


def retry_links(repo, db, force, limit):
    from .attachments import link_attachments_to_block
    from .blocks import complete_turns, split_body
    from .io_utils import safe_repo_file
    count = 0
    for key, target, fingerprint, assets in db.execute(
            "SELECT key,target,chunks,assets FROM links WHERE ? OR retry<=? ORDER BY retry LIMIT ?",
            (force,time.time(),limit)).fetchall():
        path = safe_repo_file(repo, target)
        try:
            if path and fingerprint in {digest(t) for t in complete_turns(split_body(read_lf(path))[2])}:
                if not link_attachments_to_block(repo,json.loads(assets),target):
                    raise RuntimeError("attachment link pending")
                count += 1
            with db:
                db.execute("DELETE FROM links WHERE key=?", (key,))
        except Exception as exc:
            with db:
                db.execute("UPDATE links SET retry=? WHERE key=?", (time.time()+30,key))
            hook_log_error(repo, f"attachment pending: {type(exc).__name__}")
    return count


class PendingCaptureError(RuntimeError):
    pass


def barrier(repo):
    """Do not let an older queued write cross a destructive operation."""
    drain(repo, force=True, limit=-1)
    if stats(repo)[0] > link_count(repo):
        raise PendingCaptureError("pending captures unresolved, check memory doctor")
