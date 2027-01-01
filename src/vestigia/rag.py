"""Local SQLite FTS5 indexing, BM25 ranking, handoff, and README INDEX generation."""

import datetime
import tempfile
from contextlib import closing
import json
import os
import re
import sqlite3
import time
import unicodedata
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from .blocks import extract_last_turn_preview, is_automatic_summary, is_empty_transcript_block, iter_block_files, load_block
from .constants import INDEX_END, INDEX_START, MAX_QUERY_RESULTS, WORD_RE
from .io_utils import cwd_key, err, hook_state_dir, parse_ts14, read_json_file, read_lf, utc_now, write_lf

def sync_rag_db(repo: Path) -> Tuple[sqlite3.Connection, int]:
    path = repo / ".memory.db"
    # Serialize refreshes, including replacement of a corrupt cache.
    directory = hook_state_dir(repo) if (repo / ".git").is_dir() else None
    if directory:
        directory.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(directory / "refresh.sqlite") if directory else ":memory:", timeout=30)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        conn = sqlite3.connect(str(path), timeout=15)
        try:
            return _refresh(repo, conn)
        except sqlite3.DatabaseError as exc:
            conn.close()
            if not any(msg in str(exc).lower() for msg in ("not a database","database disk image is malformed","malformed database schema")):
                raise
        except BaseException:
            conn.close()
            raise
        with tempfile.TemporaryDirectory(dir=directory or repo) as tmp:
            replacement = Path(tmp) / "index"
            with closing(sqlite3.connect(str(replacement))) as fresh:
                _, changed = _refresh(repo, fresh)
                fresh.execute("PRAGMA journal_mode=DELETE")
            for suffix in ("-wal","-shm","-journal"):
                Path(str(path)+suffix).unlink(missing_ok=True)
            os.replace(replacement,path)
        return sqlite3.connect(str(path), timeout=15), changed


def _refresh(repo, conn):
    try:
        conn.execute("PRAGMA busy_timeout = 15000")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    except sqlite3.OperationalError:
        pass
    cols = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
    required = set("path mtime mtime_ns size id updated_id subject agent tags links summary handoff turns reviewed offered".split())
    fts = {r[1] for r in conn.execute("PRAGMA table_info(docs_fts)")}
    if cols or fts:
        if (not required.issubset(cols) or fts != set("path subject tags summary transcript handoff".split())
                or conn.execute("PRAGMA user_version").fetchone()[0] != 2):
            conn.executescript("DROP TABLE IF EXISTS docs_vocab; DROP TABLE IF EXISTS files; DROP TABLE IF EXISTS docs_fts;")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS files ("
        "path TEXT PRIMARY KEY, mtime REAL NOT NULL, mtime_ns INTEGER NOT NULL DEFAULT 0, size INTEGER NOT NULL, "
        "id TEXT NOT NULL, updated_id TEXT NOT NULL DEFAULT '', subject TEXT NOT NULL, agent TEXT NOT NULL, "
        "tags TEXT NOT NULL, links TEXT NOT NULL, summary TEXT NOT NULL, handoff TEXT NOT NULL, "
        "turns INTEGER NOT NULL, reviewed INTEGER NOT NULL, offered INTEGER NOT NULL DEFAULT 0)"
    )
    conn.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5("
        "path UNINDEXED, subject, tags, summary, transcript, handoff, tokenize='unicode61 remove_diacritics 2')"
    )
    try:
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS docs_vocab USING fts5vocab(docs_fts, row)")
    except sqlite3.OperationalError:
        pass
    if conn.execute("PRAGMA user_version").fetchone()[0] != 2:
        conn.execute("PRAGMA user_version=2")
    existing = {r[0]: (int(r[1]), int(r[2])) for r in conn.execute("SELECT path, mtime_ns, size FROM files")}
    seen: Set[str] = set()
    changed = 0
    queued_at = time.time_ns()
    for rel, path, ym, bid, st in _scan(repo):
        seen.add(rel)
        mtime_ns = int(st.st_mtime_ns)
        prev = existing.get(rel)
        if prev is not None and prev[0] == mtime_ns and prev[1] == st.st_size:
            continue
        b = load_block(rel, Path(path), ym, bid)
        tags = b["tags"]
        if prev is not None:
            conn.execute("DELETE FROM docs_fts WHERE rowid=(SELECT rowid FROM files WHERE path=?)", (rel,))
        conn.execute(
            "INSERT INTO files (path, mtime, mtime_ns, size, id, updated_id, subject, agent, tags, links, summary, handoff, turns, reviewed, offered) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(path) DO UPDATE SET "
            "mtime=excluded.mtime, mtime_ns=excluded.mtime_ns, size=excluded.size, id=excluded.id, updated_id=excluded.updated_id, "
            "subject=excluded.subject, agent=excluded.agent, tags=excluded.tags, links=excluded.links, summary=excluded.summary, handoff=excluded.handoff, "
            "offered=CASE WHEN files.turns<=files.reviewed THEN excluded.offered ELSE files.offered END, "
            "turns=excluded.turns, reviewed=excluded.reviewed",
            (rel, st.st_mtime, mtime_ns, st.st_size, str(b["id"]), str(b["updated_id"]), str(b["subject"]), str(b["agent"]),
             json.dumps(tags, ensure_ascii=False), json.dumps(b["links"], ensure_ascii=False), str(b["summary"]), str(b["handoff"]), b["turns"], b["reviewed_turns"], queued_at),
        )
        conn.execute(
            "INSERT INTO docs_fts (rowid,path, subject, tags, summary, transcript, handoff) VALUES ((SELECT rowid FROM files WHERE path=?), ?, ?, ?, ?, ?, ?)",
            (rel, rel, str(b["subject"]), " ".join(tags), str(b["summary"]), str(b["transcript"]), str(b["handoff"])),  # type: ignore[arg-type]
        )
        changed += 1
    for rel in set(existing) - seen:
        conn.execute("DELETE FROM docs_fts WHERE rowid=(SELECT rowid FROM files WHERE path=?)", (rel,))
        conn.execute("DELETE FROM files WHERE path = ?", (rel,))
        changed += 1
    if changed:
        conn.commit()
    return conn, changed


def _scan(repo):
    # DirEntry caches file type and metadata. Build Path objects only on change.
    for year in repo.iterdir():
        if not re.fullmatch(r"\d{4}",year.name) or year.is_symlink() or not year.is_dir():
            continue
        for month in year.iterdir():
            if not re.fullmatch(r"(0[1-9]|1[0-2])",month.name) or month.is_symlink() or not month.is_dir():
                continue
            ym = year.name+"/"+month.name
            with os.scandir(month) as entries:
                for entry in sorted(entries,key=lambda e:e.name):
                    if re.fullmatch(r"\d{14}\.md",entry.name) and entry.is_file(follow_symlinks=False):
                        yield ym+"/"+entry.name,entry.path,ym,entry.name[:-3],entry.stat()


def _has_cjk(s: str) -> bool:
    return any((0x3040 <= o <= 0x30FF) or (0x3400 <= o <= 0x9FFF) or (0xAC00 <= o <= 0xD7AF) or (0xF900 <= o <= 0xFAFF) for o in (ord(c) for c in s))


def _fold_term(s: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKD", s.lower()) if not unicodedata.combining(ch))


def build_fts_query(raw: str, conn: Optional[sqlite3.Connection] = None) -> str:
    seen: Set[str] = set()
    tokens: List[str] = []
    for tok in WORD_RE.findall(raw):
        safe = tok.replace('"', "")
        low = safe.lower()
        if safe and low not in seen:
            seen.add(low)
            tokens.append(safe)
    selected = [s for s in tokens if len(s) >= 2 or _has_cjk(s)] or tokens
    if conn is not None and len(selected) > 1:
        try:
            total_docs = int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
        except sqlite3.Error:
            total_docs = 0
        if total_docs >= 10:
            folded = {s: _fold_term(s) for s in selected}
            uniq_f = list(dict.fromkeys(folded.values()))
            placeholders = ",".join("?" for _ in uniq_f)
            try:
                rows = conn.execute(f"SELECT term, doc FROM docs_vocab WHERE term IN ({placeholders})", uniq_f).fetchall()
                df_map = {str(r[0]): int(r[1]) for r in rows}
            except sqlite3.Error:
                df_map = {}
            if df_map:
                kept = [s for s in selected if (df_map.get(folded[s], 0) / float(total_docs)) <= 0.65]
                selected = kept if kept else sorted(selected, key=lambda s: df_map.get(folded[s], 0))
    return " OR ".join(f'"{s}"*' if len(s) >= 3 else f'"{s}"' for s in selected[:24])


def build_index_markdown(repo: Path) -> str:
    conn, _ = sync_rag_db(repo)
    try:
        rows = conn.execute("SELECT path, id, subject, tags FROM files ORDER BY id DESC").fetchall()
    finally:
        conn.close()
    if not rows:
        return "_No entries yet._"
    grouped: Dict[str, List[Tuple[str, str, str, List[str]]]] = {}
    for rel, bid, subject, tags_json in rows:
        grouped.setdefault(f"{bid[:4]}/{bid[4:6]}", []).append((rel, bid, subject, json.loads(tags_json) if tags_json else []))
    out: List[str] = []
    for ym in sorted(grouped, reverse=True):
        out.extend([f"### {ym}", ""])
        for rel, bid, subject, tags in grouped[ym]:
            safe_subj = re.sub(r"[\r\n]+", " ", str(subject or bid)).replace("`", "'").replace("**", "").strip() or bid
            suffix = " · " + ", ".join(f"`{t}`" for t in tags) if tags else ""
            out.append(f"- [{bid}]({rel}) · **{safe_subj}**{suffix}")
        out.append("")
    return "\n".join(out).rstrip()


def update_index(repo: Path, check: bool = False, quiet: bool = False) -> int:
    readme = repo / "README.md"
    if not readme.is_file():
        if not quiet:
            err(f"README.md not found in {repo}")
        return 2
    text = read_lf(readme)
    si, ei = text.find(INDEX_START), text.find(INDEX_END)
    if si < 0 or ei < si:
        if not quiet:
            err(f"INDEX markers missing in {readme}")
        return 2
    new_text = text[: si + len(INDEX_START)] + "\n" + build_index_markdown(repo) + "\n" + text[ei:]
    if new_text == text:
        if not quiet:
            print("index up to date")
        return 0
    if check:
        if not quiet:
            print("index out of date")
        return 1
    write_lf(readme, new_text)
    if not quiet:
        print("index updated")
    return 0

def score_memory_row(raw_bm25: float, updated_id: str, bid: str, tags: List[str], summary: str, project_tag: Optional[str], now: datetime.datetime) -> float:
    rel = max(-float(raw_bm25), 1e-6)
    dt = parse_ts14(updated_id) or parse_ts14(bid)
    age_days = max(0.0, (now - dt).total_seconds() / 86400.0) if dt else 365.0
    recency = 0.55 + 0.70 / (1.0 + age_days / 30.0)
    proj = 1.35 if (project_tag and project_tag in [t.lower() for t in tags]) else 1.0
    sum_s = summary.strip()
    curated = 1.0 if is_automatic_summary(sum_s) else 1.15
    return -(rel * recency * proj * curated)


def search_memory_blocks(conn: sqlite3.Connection, query_text: str, top: int, tag_filter: Optional[str] = None, project_tag: Optional[str] = None, exclude_paths: Optional[Set[str]] = None, offset: int = 0) -> Tuple[List[Dict[str, object]], int]:
    top, offset = max(1, min(int(top), MAX_QUERY_RESULTS)), max(0, int(offset))
    fts_q = build_fts_query(query_text, conn=conn)
    fetch_limit = max(min(offset + top, MAX_QUERY_RESULTS) * 3, 250)
    needle, excl, now = tag_filter.lower().strip() if tag_filter else None, exclude_paths or set(), utc_now()
    if fts_q:
        raw_rows = conn.execute(
            "SELECT f.id, f.path, f.subject, f.agent, f.tags, f.links, f.summary, f.updated_id, "
            "snippet(docs_fts, 4, '[', ']', '...', 12), bm25(docs_fts, 0.0, 10.0, 8.0, 5.0, 1.0, 5.0) AS score, f.handoff, f.turns, f.reviewed "
            "FROM docs_fts JOIN files f ON f.path = docs_fts.path "
            "WHERE docs_fts MATCH ? ORDER BY score ASC, f.updated_id DESC, f.id DESC LIMIT ?",
            (fts_q, fetch_limit),
        ).fetchall()
    else:
        raw_rows = conn.execute("SELECT id, path, subject, agent, tags, links, summary, updated_id, '', 0.0, handoff, turns, reviewed FROM files ORDER BY updated_id DESC, id DESC LIMIT ?", (fetch_limit,)).fetchall()
    scored: List[Tuple[Tuple[float, int, int], Dict[str, object]]] = []
    for r in raw_rows:
        rel_path = str(r[1])
        if rel_path in excl:
            continue
        tags, links = json.loads(r[4]), json.loads(r[5])
        if needle and needle not in [str(t).lower() for t in tags]:
            continue
        bid, upd, summary_s = str(r[0]), str(r[7] or r[0]), str(r[6] or "")
        adj = score_memory_row(float(r[9]), upd, bid, [str(t) for t in tags], summary_s, None if needle else project_tag, now) if fts_q else 0.0
        scored.append(((adj, -(int(upd[:14]) if upd[:14].isdigit() else 0), -(int(bid[:14]) if bid[:14].isdigit() else 0)), {
            "id": bid, "path": rel_path, "subject": str(r[2]), "agent": str(r[3]), "tags": tags,
            "links": links, "summary": summary_s, "handoff": str(r[10]), "turns": r[11], "reviewed_turns": r[12], "snippet": str(r[8]).replace("\n", " ").strip(), "score": round(adj, 4),
        }))
    if fts_q:
        scored.sort(key=lambda pair: pair[0])
    capped = scored[:MAX_QUERY_RESULTS]
    return [item for _key, item in capped[offset : offset + top]], len(capped)

def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 3] + "..."


def build_rag_additional_context(conn: sqlite3.Connection, prompt: str, project_tag: Optional[str] = None, exclude_paths: Optional[Set[str]] = None) -> str:
    rows, _total = search_memory_blocks(conn, prompt, 5, project_tag=project_tag, exclude_paths=exclude_paths)
    if not rows:
        return ""
    best = float(rows[0]["score"])  # type: ignore[arg-type]
    if best < 0:
        rows = [item for item in rows if float(item["score"]) <= best * 0.35]  # type: ignore[arg-type]
    lines = ["Relevant memory blocks from ~/.memory (local FTS5):"]
    for item in rows:
        tags_s = ", ".join(str(t) for t in item["tags"]) if isinstance(item["tags"], list) and item["tags"] else "none"
        sum_s = re.sub(r"\s+", " ", str(item["summary"] or "")).strip()
        handoff = " ".join(str(item["handoff"]).split())
        if handoff:
            sum_s = f"{_clip(sum_s, 400)} Handoff: {handoff}"
        lines.append(f"- [{item['id']}]({item['path']}) **{item['subject']}** (tags: {tags_s}): {_clip(sum_s, 600)}")
    lines.append("Read matched files in ~/.memory if you need verbatim details.")
    out = "\n".join(lines)
    return _clip(out, 4200)

def build_project_handoff_context(repo: Path, conn: sqlite3.Connection, cwd: str, project_tag: str, exclude_paths: Set[str]) -> Tuple[str, Optional[str]]:
    if not project_tag:
        return "", None
    tag_row = next((
        row for row in conn.execute(
            "SELECT id, path, subject, agent, tags, summary, updated_id, handoff, links FROM files WHERE lower(tags) LIKE ? ORDER BY updated_id DESC, id DESC LIMIT 20",
            (f'%"{project_tag}"%',),
        )
        if str(row[1]) not in exclude_paths
        and project_tag in [str(t).lower() for t in (json.loads(row[4]) if row[4] else [])]
        and not is_empty_transcript_block(repo, str(row[1]))
    ), None)
    by_cwd = read_json_file(hook_state_dir(repo) / "by-cwd" / f"{cwd_key(cwd)}.json") if cwd else None
    last_rel = (by_cwd.get("last_active_file") or by_cwd.get("active_file")) if by_cwd else None
    norm_rel = last_rel.strip().replace("\\", "/") if isinstance(last_rel, str) and last_rel.strip() else ""
    cwd_row = (
        conn.execute("SELECT id, path, subject, agent, tags, summary, updated_id, handoff, links FROM files WHERE path = ?", (norm_rel,)).fetchone()
        if norm_rel and norm_rel not in exclude_paths and not is_empty_transcript_block(repo, norm_rel)
        else None
    )
    chosen = (cwd_row if (str(cwd_row[6] or cwd_row[0]), str(cwd_row[0])) >= (str(tag_row[6] or tag_row[0]), str(tag_row[0])) else tag_row) if (cwd_row and tag_row) else (cwd_row or tag_row)
    if not chosen:
        return "", None
    bid, rel, subject, agent_name, tags_json, summary, updated_id, handoff, links_json = chosen
    tags_list = json.loads(tags_json) if tags_json else []
    dt = parse_ts14(str(updated_id or bid)) or parse_ts14(str(bid))
    lines = [
        f"Recent project handoff for '{project_tag}' from ~/.memory (last session by {agent_name or 'unknown'}, {dt.strftime('%Y-%m-%d %H:%M') if dt else bid}):",
        f"- [{bid}]({rel}) **{subject}** (tags: {', '.join(str(t) for t in tags_list) if tags_list else 'none'})",
    ]
    handoff_s = re.sub(r"\s+", " ", handoff).strip()
    if handoff_s:
        lines.append(f"  Handoff: {_clip(handoff_s, 1200)}")
    links = json.loads(links_json)
    if links:
        lines.append(f"  Links: {_clip(', '.join(links), 240)}")
    sum_s = re.sub(r"\s+", " ", str(summary or "")).strip()
    if sum_s and not sum_s.startswith("Captured conversation in "):
        lines.append(f"  Summary: {_clip(sum_s, 3000)}")
    if not handoff_s:
        last_u, last_a = extract_last_turn_preview(repo, str(rel))
        if last_u:
            lines.append(f"  Last user: {last_u}")
        if last_a:
            lines.append(f"  Last assistant: {last_a}")
    lines.append(f"Read ~/.memory/{rel} if you need full verbatim details.")
    out = "\n".join(lines)
    return _clip(out, 4800), str(rel)
