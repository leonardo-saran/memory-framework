"""Secret masking and shell command allowlist validation."""

import os
import re
import shlex
from pathlib import Path
from typing import List, Optional, Pattern, Tuple

from .constants import ALLOWED_MEMORY_SUBCOMMANDS, REDACT_MASK, REDACT_PEM_LABEL, SCRIPT_PATH

_PEM_BLOCK_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")
_PEM_TRUNC_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:\r?\n[A-Za-z0-9+/=\s]{20,})?")
_SECRET_PREFIX_RES: Tuple[re.Pattern, ...] = (
    re.compile(r"\b(gh[pousr]_|github_pat_)[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"(?<![A-Za-z0-9_.-])(sk-ant-[a-z0-9]+-|sk-proj-|sk-svcacct-|sk-live-|sk_live_|sk_test_|rk_live_|rk_test_|pk_live_)[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"(?<![A-Za-z0-9_.-])(sk-)(?=[A-Za-z0-9_-]{24,}\b)(?=[A-Za-z0-9_-]*[0-9])[A-Za-z0-9_-]{24,}\b"),
    re.compile(r"\b(AIza)[0-9A-Za-z_-]{35}\b"),
    re.compile(r"\b(xox[baprs]-)[A-Za-z0-9-]{12,}\b"),
    re.compile(r"\b(npm_)[A-Za-z0-9]{30,}\b"),
    re.compile(r"\b(pypi-)[A-Za-z0-9_-]{40,}\b"),
    re.compile(r"\b(hf_)[A-Za-z0-9]{24,}\b"),
    re.compile(r"\b(glpat-)[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\b(SG\.)[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\b(dapi)[a-f0-9]{32}\b"),
)
_AUTH_HEADER_RE = re.compile(r"(?i)(\bAuthorization\s*:\s*(?:Bearer|Basic|Token)\s+)(?!\u2022)([A-Za-z0-9._~+/=-]{12,})")
_BEARER_TOKEN_RE = re.compile(r"(?i)(\bBearer\s+)(?!\u2022)(eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}|[A-Za-z0-9._~+/=-]{20,})")
_JWT_RE = re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}(?![A-Za-z0-9_-])")
_URL_PASS_RE = re.compile(r"(\b[a-z][a-z0-9+.-]{1,15}://[^/\s:@]+:)(?!\u2022)([^/\s@]{3,})(@)")
_ENV_SECRET_RE = re.compile(
    r"(^|[\s;])((?:export\s+)?([A-Z0-9_]*(?:API_KEY|API_SECRET|SECRET_KEY|ACCESS_KEY|ACCESS_TOKEN|REFRESH_TOKEN|AUTH_TOKEN|PRIVATE_KEY|CLIENT_SECRET|SIGNING_SECRET|WEBHOOK_SECRET|DB_PASSWORD|DATABASE_PASSWORD|PASSWORD|SECRET|TOKEN))\s*=\s*)(?:([\"'])([^\r\n]*?)\4|([^\s\"'`#;]+))",
    re.MULTILINE,
)
_PLACEHOLDER_WORDS = {"true", "false", "none", "null", "example", "placeholder", "changeme", "pass", "password", "secret", "token"}


def _is_secret_placeholder(val: str) -> bool:
    if "\u2022" in val:
        return True
    if val.startswith(("$", "<", "{")):
        return True
    low = val.lower()
    if low in _PLACEHOLDER_WORDS or low.startswith(("your_", "your-", "example_", "example-", "xxx", "***", "...")):
        return True
    return False


def redact_secrets(text: str) -> str:
    if not text:
        return text
    out = _PEM_BLOCK_RE.sub(REDACT_PEM_LABEL, text)
    out = _PEM_TRUNC_RE.sub(REDACT_PEM_LABEL, out)
    for pat in _SECRET_PREFIX_RES:
        out = pat.sub(lambda m: m.group(0) if "\u2022" in m.group(0) else f"{m.group(1)}{REDACT_MASK}", out)
    out = _AUTH_HEADER_RE.sub(lambda m: m.group(0) if _is_secret_placeholder(m.group(2)) else f"{m.group(1)}{REDACT_MASK}", out)
    out = _BEARER_TOKEN_RE.sub(lambda m: m.group(0) if _is_secret_placeholder(m.group(2)) else f"{m.group(1)}{REDACT_MASK}", out)
    out = _JWT_RE.sub(f"eyJ{REDACT_MASK}", out)

    def _sub_url(m: re.Match) -> str:
        pw = m.group(2)
        return m.group(0) if _is_secret_placeholder(pw) else f"{m.group(1)}{REDACT_MASK}{m.group(3)}"

    out = _URL_PASS_RE.sub(_sub_url, out)

    def _sub_env(m: re.Match) -> str:
        name, quote, val = m.group(3), m.group(4) or "", m.group(5) or m.group(6) or ""
        min_len = 6 if name.endswith("PASSWORD") else 8
        if _is_secret_placeholder(val) or len(val) < min_len:
            return m.group(0)
        return f"{m.group(1)}{m.group(2)}{quote}{REDACT_MASK}{quote}"

    return _ENV_SECRET_RE.sub(_sub_env, out)


def _split_safe_memory_command(cmd_line: str) -> Optional[List[str]]:
    if not cmd_line or any(ch in cmd_line for ch in ("\n", "\r", "\0")):
        return None
    quote: Optional[str] = None
    i = 0
    n = len(cmd_line)
    while i < n:
        ch = cmd_line[i]
        if quote == "'":
            if ch == "'":
                quote = None
        elif quote == '"':
            if ch == '"':
                quote = None
            elif ch in ("`", "$"):
                return None
            elif ch == "\\" and i + 1 < n:
                i += 1
        else:
            if ch in ("'", '"'):
                quote = ch
            elif ch in ";|&><`$()":
                return None
            elif ch == "\\" and i + 1 < n:
                i += 1
        i += 1
    if quote is not None:
        return None
    try:
        tokens = shlex.split(cmd_line, posix=True)
    except ValueError:
        return None
    return tokens if len(tokens) >= 2 else None


def is_allowed_memory_command(cmd_line: str) -> bool:
    tokens = _split_safe_memory_command(cmd_line.strip())
    if not tokens:
        return False
    exe = tokens[0]
    norm_exe = exe.replace("\\", "/")
    base = norm_exe.rsplit("/", 1)[-1].lower()
    if base not in ("memory", "memory.cmd", "memory.exe"):
        return False
    if "/" in norm_exe:
        cand = Path(exe).expanduser().resolve()
        home_bin = Path.home() / ".local" / "bin"
        allowed = {
            (home_bin / "memory").resolve(),
            (home_bin / "memory.cmd").resolve(),
            (home_bin / "memory.exe").resolve(),
            SCRIPT_PATH.resolve(),
        }
        norm_cmp = (lambda p: str(p).lower()) if os.name == "nt" else str
        if norm_cmp(cand) not in {norm_cmp(p) for p in allowed}:
            return False
    return tokens[1] in ALLOWED_MEMORY_SUBCOMMANDS
