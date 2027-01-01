"""Topic block parsing, frontmatter formatting, and turn manipulation."""

import datetime
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .constants import (
    BLOCK_RE,
    HANDOFF_RE,
    MONTH_RE,
    SUMMARY_RE,
    TRANSCRIPT_RE,
    TURN_TS_RE,
    YEAR_RE,
)
from .io_utils import (
    merge_unique,
    parse_inline_list,
    pick_fence,
    read_lf,
    safe_repo_file,
    slugify,
    unlink_block,
    unquote,
    utc_now,
    warn,
    write_lf,
)
from .security import redact_secrets

_INTERNAL_PROMPT_RES: Tuple[re.Pattern, ...] = (
    re.compile(r"^\s*#\s*Overview\s+Generate\s+0\s+to\s+\d+\s+hyperpersonalized\s+suggestions\s+for\s+what\s+this\s+user\s+can\s+do\s+with\s+Codex\b", re.IGNORECASE | re.DOTALL),
    re.compile(r"^\s*Generate\s+a\s+concise\s+title\s+for\s+this\s+conversation\b", re.IGNORECASE),
)
_QUESTION_REPLY_RE = re.compile(r"<send_user_message_question_reply>\s*(\[.*?\])\s*</send_user_message_question_reply>", re.DOTALL)


def is_internal_harness_prompt(agent: str, text: str) -> bool:
    if not text or not text.strip():
        return False
    _ = agent
    return any(rx.search(text) for rx in _INTERNAL_PROMPT_RES)


def normalize_user_prompt_text(text: str) -> str:
    if "<send_user_message_question_reply>" not in text:
        return text

    def _repl(match: re.Match) -> str:
        try:
            items = json.loads(match.group(1))
        except json.JSONDecodeError:
            return match.group(0)
        if not isinstance(items, list) or not items:
            return match.group(0)
        blocks: List[str] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            q = str(it.get("question") or "").strip()
            a = str(it.get("answer") or "").strip()
            if q or a:
                part: List[str] = []
                if q:
                    part.append(f"Q: {q}")
                if a:
                    part.append(f"A: {a}")
                blocks.append("\n".join(part))
        return "\n\n".join(blocks) if blocks else match.group(0)

    return _QUESTION_REPLY_RE.sub(_repl, text)


def _clean_subject_text(text: str, max_len: int = 72) -> str:
    s = re.sub(r"\s+", " ", text).strip()
    s = re.sub(r"^(?:#{1,6}\s+|>\s*|[-*+]\s+|\d+[.)]\s+)+", "", s)
    s = s.replace("`", "").replace("**", "").replace("__", "").strip()
    s = re.sub(r"\s+", " ", s).strip(" :-")
    if len(s) <= max_len:
        return s
    cut = s[:max_len].rstrip()
    sp = cut.rfind(" ")
    return (cut[:sp] if sp >= max_len // 2 else cut).rstrip(" ,.;:-")


def derive_subject_from_prompt(prompt: str, now: datetime.datetime) -> str:
    norm = normalize_user_prompt_text(prompt)
    for line in norm.splitlines():
        raw = line.strip()
        if not raw or raw.startswith("```") or re.match(r"^[-*_]{3,}$", raw):
            continue
        cleaned = _clean_subject_text(raw)
        if cleaned:
            return cleaned
    return f"Session {now.strftime('%Y-%m-%d %H:%M')} UTC"


def is_automatic_summary(summary: str) -> bool:
    return not summary or summary.startswith(("Captured conversation in ", "Request excerpt: "))


def reply_excerpts(user: str, assistant: str, previous: str = "", evidence: str = "") -> Tuple[str, str]:
    """Bounded offline fallback. Keep the original goal and the latest completed outcome."""
    request = " ".join(user.split())
    paragraphs = re.split(r"\n\s*\n", assistant.strip())
    if len(paragraphs) == 1:
        paragraphs = re.split(r"(?<=[.!?])\s+", assistant.strip())
    # Prefer supported identifiers and shared terms over a conversational preamble.
    words = set(re.findall(r"\w{3,}", request.casefold()))
    def score(part: str) -> int:
        return len(words.intersection(re.findall(r"\w{3,}", part.casefold()))) + min(3, part.count("`") // 2)
    lead = max(paragraphs[:-1] or paragraphs, key=score)
    answer = " ".join(lead.split())
    goal = previous.partition("\n\nLatest reply excerpt: ")[0]
    if not goal or goal.startswith("Captured conversation in "):
        goal = "Request excerpt: " + (request if len(request) <= 240 else request[:237] + "...")
    result = answer if len(answer) <= 480 else answer[:477] + "..."
    closing = " ".join(paragraphs[-1].split())
    if len(closing) > 480:
        closing = "..." + closing[-477:]
    if evidence:
        result += "\nTool outcomes: " + evidence
    prior = previous.split("\n\nLatest reply excerpt: ")[1:]
    recent = [part for part in prior if part != result][-2:]
    return "\n\nLatest reply excerpt: ".join([goal, *recent, result]), "Closing excerpt: " + closing


def parse_frontmatter(text: str, rel_path: str) -> Tuple[Dict[str, object], str]:
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        warn(f"{rel_path}: missing frontmatter")
        return {}, text
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        warn(f"{rel_path}: unterminated frontmatter")
        return {}, text
    data: Dict[str, object] = {}
    key: Optional[str] = None
    for line in lines[1:end]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m_key = re.match(r"^([A-Za-z_][\w-]*):(?:\s*(.*))?$", line)
        if m_key and not line.startswith((" ", "\t")):
            key, raw_val = m_key.group(1), (m_key.group(2) or "").strip()
            if not raw_val:
                data[key] = []
            elif raw_val.startswith("[") and raw_val.endswith("]"):
                data[key] = parse_inline_list(raw_val)
            else:
                if not raw_val.startswith(("'", '"')):
                    raw_val = re.sub(r"\s+#.*$", "", raw_val)
                val = unquote(raw_val)
                data[key] = None if val in ("null", "~") else val
            continue
        m_item = re.match(r"^\s+-\s*(.*)$", line)
        if m_item and key is not None:
            lst = data.setdefault(key, [])
            if not isinstance(lst, list):
                data[key] = lst = []
            lst.append(unquote(m_item.group(1)))
    return data, "\n".join(lines[end + 1 :])


def split_body(body: str) -> Tuple[str, str, str]:
    """Parse metadata only above Transcript, including legacy Summary-only blocks."""
    tr = TRANSCRIPT_RE.search(body)
    head, transcript = (body[:tr.start()], body[tr.end():]) if tr else (body, "")
    hand = HANDOFF_RE.search(head)
    handoff = head[hand.end():].strip() if hand else ""
    if hand:
        head = head[:hand.start()]
    summary = SUMMARY_RE.search(head)
    if not (tr or summary or hand):
        return "", "", body.strip()
    return head[summary.end():].strip() if summary else "", handoff, transcript.strip()


def format_body(bid: str, summary: str, handoff: str, transcript: str) -> str:
    sections = [f"# {bid}", "## Summary", summary.strip(), "## Handoff", handoff.strip(),
                "## Transcript", transcript.strip()]
    return "\n\n".join(part for part in sections if part) + "\n"


def iter_block_files(repo: Path) -> List[Tuple[str, Path, str, str]]:
    """Return list of (rel_posix_path, abs_path, yyyy_mm, block_id)."""
    if not repo.is_dir():
        return []
    out: List[Tuple[str, Path, str, str]] = []
    for y in sorted(repo.iterdir()):
        if not (y.is_dir() and YEAR_RE.match(y.name)) or y.is_symlink():
            continue
        for m in sorted(y.iterdir()):
            if not (m.is_dir() and MONTH_RE.match(m.name)) or m.is_symlink():
                continue
            for f in sorted(m.iterdir()):
                bm = BLOCK_RE.match(f.name) if f.is_file() and not f.is_symlink() else None
                if bm:
                    ym = f"{y.name}/{m.name}"
                    out.append((f"{ym}/{f.name}", f, ym, bm.group(1)))
    return out


def resolve_block_target(repo: Path, raw_target: str) -> Optional[str]:
    needle = raw_target.strip().replace("\\", "/")
    if not needle:
        return None
    return next((rel for rel, _p, _ym, bid in iter_block_files(repo) if needle in (rel, f"{bid}.md", bid)), None)


def complete_turns(transcript: str) -> List[str]:
    """Group consecutive real inputs with the next final answer."""
    pending, turns = [], []
    for role, entry in parse_transcript_entries(transcript):
        if role == "user":
            pending.append(entry)
        elif pending:
            turns.append("\n\n".join([*pending, entry]))
            pending.clear()
    return turns


def reviewed_count(fm: Dict[str, object], total: int) -> int:
    try:
        count = int(str(fm.get("reviewed_turns", 0)))
        saved = int(str(fm.get("turns", 0)))
    except ValueError:
        return 0
    return count if 0 <= count <= saved <= total else 0


def load_block(rel: str, path: Path, ym: str, bid: str) -> Dict[str, object]:
    fm, body = parse_frontmatter(read_lf(path), rel)
    summary, handoff, transcript = split_body(body)
    as_list = lambda v: [str(x).strip() for x in v if str(x).strip()] if isinstance(v, list) else []
    fm_id = str(fm.get("id") or bid).strip()
    if fm_id != bid:
        warn(f"{rel}: frontmatter id '{fm_id}' does not match filename '{bid}'")
    total = len(complete_turns(transcript))
    turn_ts = TURN_TS_RE.findall(transcript)
    updated_id = max(bid, max(turn_ts) + "00") if turn_ts else bid
    return {
        "rel": rel,
        "ym": ym,
        "id": bid,
        "updated_id": updated_id,
        "subject": str(fm.get("subject") or bid).replace("\r", " ").replace("\n", " ").strip(),
        "agent": str(fm.get("agent") or "").strip(),
        "tags": as_list(fm.get("tags")),
        "links": as_list(fm.get("links")),
        "turns": total, "reviewed_turns": reviewed_count(fm, total),
        "summary": summary,
        "handoff": handoff,
        "transcript": transcript,
    }

def format_frontmatter_list(items: List[str], quote_items: bool = False) -> str:
    if not items:
        return "[]"
    def _fmt(x: str) -> str:
        if quote_items or any(ch in x for ch in (",", "[", "]", '"', "'", ":")):
            return json.dumps(x, ensure_ascii=False)
        return x
    return "[" + ", ".join(_fmt(x) for x in items) + "]"


def format_frontmatter(bid: str, subject: str, agent: str, tags: List[str], links: List[str],
                       turns: int = 0, reviewed: int = 0) -> str:
    return "\n".join([
        "---",
        f"id: {json.dumps(bid, ensure_ascii=False)}",
        f"subject: {json.dumps(subject, ensure_ascii=False)}",
        f"agent: {json.dumps(agent, ensure_ascii=False)}",
        f"tags: {format_frontmatter_list(tags, False)}",
        f"links: {format_frontmatter_list(links, True)}",
        f"turns: {turns}",
        f"reviewed_turns: {reviewed}",
        "---",
    ])


def format_turn_block(role_label: str, content: str, ts12: str, attachments: List[str]) -> str:
    fence = pick_fence(content)
    return f"### {role_label}:\n{fence}\ntimestamp: {ts12}\nattachments: {json.dumps(attachments, ensure_ascii=False)}\n\n{content}\n{fence}"


def allocate_block_path(repo: Path, now: datetime.datetime) -> Tuple[str, str, Path]:
    candidate = now
    for _ in range(100000):
        bid, ym = candidate.strftime("%Y%m%d%H%M%S"), candidate.strftime("%Y/%m")
        rel = f"{ym}/{bid}.md"
        if not (repo / rel).exists():
            return bid, rel, repo / rel
        candidate += datetime.timedelta(seconds=1)
    raise RuntimeError("block namespace exhausted")


def write_new_block(
    repo: Path,
    subject: str,
    agent: str,
    tags: List[str],
    links: List[str],
    summary: str,
    turn_chunks: List[str],
    now: Optional[datetime.datetime] = None,
    default_tag: bool = True,
    handoff: str = "",
    writer=write_lf,
) -> str:
    bid, out_rel, target = allocate_block_path(repo, now or utc_now())
    target.parent.mkdir(parents=True, exist_ok=True)
    norm_tags = [t.lower() for t in tags if t] or (["general"] if default_tag else [])
    header = format_frontmatter(bid, subject.strip() or bid, slugify(agent, "unknown"), norm_tags, links,
                                len(complete_turns("\n\n".join(turn_chunks))))
    body = format_body(bid, summary, handoff, "\n\n".join(turn_chunks))
    writer(target, header + "\n\n" + body)
    return out_rel


def update_existing_block(
    repo: Path,
    rel_norm: str,
    subject_override: Optional[str],
    tags_in: List[str],
    links_in: List[str],
    summary_override: Optional[str],
    turn_chunks: List[str],
    handoff_override: Optional[str] = None,
    completed_turn: Optional[Tuple[str, str]] = None,
    evidence: str = "",
    writer=write_lf,
) -> Optional[str]:
    target = safe_repo_file(repo, rel_norm)
    if target is None or target != repo / rel_norm or not re.fullmatch(r"[0-9]{4}/[0-9]{2}/[0-9]{14}\.md", rel_norm):
        return None
    fm, body = parse_frontmatter(read_lf(target), rel_norm)
    bid = str(fm.get("id") or target.stem)
    subject = subject_override.strip() if (subject_override and subject_override.strip()) else str(fm.get("subject") or bid)
    agent = str(fm.get("agent") or "unknown")
    merged_tags = merge_unique([str(t) for t in (fm.get("tags") if isinstance(fm.get("tags"), list) else [])], [t.lower() for t in tags_in])
    merged_links = merge_unique([str(lk) for lk in (fm.get("links") if isinstance(fm.get("links"), list) else [])], links_in)
    summary, handoff, transcript = split_body(body)
    if completed_turn:
        summary, latest = reply_excerpts(*completed_turn, previous=summary, evidence=evidence)
        prior = handoff.partition("\n\nClosing excerpt: ")[0]
        handoff = prior + "\n\n" + latest if prior and not prior.startswith("Closing excerpt: ") else latest
    if summary_override is not None:
        summary = summary_override
    if handoff_override is not None:
        handoff = handoff_override
    transcript = "\n\n".join(filter(None, [transcript, *turn_chunks]))
    total = len(complete_turns(transcript))
    header = format_frontmatter(bid, subject, agent, merged_tags, merged_links, total, reviewed_count(fm, total))
    writer(target, header + "\n\n" + format_body(bid, summary, handoff, transcript))
    return rel_norm

def strip_turn_block_text(entry_block: str) -> str:
    lines, idx, fence_len = entry_block.split("\n"), 0, 0
    if idx < len(lines) and re.match(r"^###\s+(User|Assistant):\s*$", lines[idx]):
        idx += 1
    m_open = re.match(r"^(`{4,})\s*$", lines[idx]) if idx < len(lines) else None
    if m_open:
        fence_len, idx = len(m_open.group(1)), idx + 1
    while idx < len(lines) and (lines[idx].startswith(("timestamp:", "attachments:")) or not lines[idx].strip()):
        idx += 1
    body_lines = lines[idx:]
    while fence_len > 0 and body_lines and not body_lines[-1].strip():
        body_lines.pop()
    if fence_len > 0 and body_lines and re.match(r"^`{" + str(fence_len) + r",}\s*$", body_lines[-1]):
        body_lines.pop()
    return re.sub(r"\s+", " ", "\n".join(body_lines)).strip()


def extract_last_turn_preview(repo: Path, rel_norm: str) -> Tuple[str, str]:
    target = safe_repo_file(repo, rel_norm)
    if target is None:
        return "", ""
    entries = parse_transcript_entries(split_body(parse_frontmatter(read_lf(target), rel_norm)[1])[2])
    last_a_idx, last_a = next(((i, t) for i in range(len(entries) - 1, -1, -1) if entries[i][0] == "assistant" for t in (strip_turn_block_text(entries[i][1]),) if t), (-1, ""))
    last_u = next((t for i in range((last_a_idx if last_a_idx >= 0 else len(entries)) - 1, -1, -1) if entries[i][0] == "user" for t in (strip_turn_block_text(entries[i][1]),) if t), "")
    return ((last_u[:157] + "...") if len(last_u) > 160 else last_u), ((last_a[:277] + "...") if len(last_a) > 280 else last_a)

def is_empty_transcript_block(repo: Path, rel_norm: str) -> bool:
    target = safe_repo_file(repo, rel_norm)
    if target is None:
        return False
    _fm, body = parse_frontmatter(read_lf(target), rel_norm)
    return not split_body(body)[2].strip()

def parse_transcript_entries(transcript_part: str) -> List[Tuple[str, str]]:
    entries: List[Tuple[str, str]] = []
    cur_role: Optional[str] = None
    cur_lines: List[str] = []
    fence_len = 0
    for line in transcript_part.split("\n"):
        if fence_len > 0:
            cur_lines.append(line)
            m_close = re.match(r"^(`+)\s*$", line)
            if m_close and len(m_close.group(1)) >= fence_len:
                fence_len = 0
            continue
        m_role = re.match(r"^###\s+(User|Assistant):\s*$", line)
        if m_role:
            if cur_role is not None:
                entries.append((cur_role, "\n".join(cur_lines).strip()))
            cur_role, cur_lines = m_role.group(1).lower(), [line]
        elif cur_role is not None:
            cur_lines.append(line)
            m_open = re.match(r"^(`{4,})\s*$", line)
            if m_open:
                fence_len = len(m_open.group(1))
    if cur_role is not None:
        entries.append((cur_role, "\n".join(cur_lines).strip()))
    return entries


def strip_last_turns(repo: Path, rel_norm: str, count: int) -> str:
    target = safe_repo_file(repo, rel_norm)
    if target is None:
        return "missing"
    text = read_lf(target)
    fm_end = text.find("\n---\n", 4)
    body = text[fm_end + 5:] if fm_end >= 0 else text
    m_tr = TRANSCRIPT_RE.search(body)
    if not m_tr:
        return "unchanged"
    turns = complete_turns(body[m_tr.end():])
    if not turns:
        return "unchanged"
    keep_n = max(0, len(turns) - max(1, count))
    if keep_n == 0:
        unlink_block(repo, rel_norm)
        return "deleted"
    retained = "\n\n".join(turns[:keep_n])
    kept = [entry for _, entry in parse_transcript_entries(retained)]
    # Summary and handoff can quote the removed answer. Rebuild only from retained turns.
    first_user = next((strip_turn_block_text(t) for t in kept if t.startswith("### User:")), "")
    last_answer = next((strip_turn_block_text(t) for t in reversed(kept) if t.startswith("### Assistant:")), "")
    summary, handoff = reply_excerpts(first_user, last_answer) if last_answer else ("", "")
    fm, _ = parse_frontmatter(text, rel_norm)
    subject = derive_subject_from_prompt(first_user, utc_now())
    header = format_frontmatter(target.stem, subject, str(fm.get("agent") or "unknown"), ["general"], [], keep_n)
    write_lf(target, header + "\n\n" + format_body(target.stem, summary, handoff, retained))
    return "trimmed"
