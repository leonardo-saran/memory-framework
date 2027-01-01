"""Harness installers, allowlist patchers, scaffold/upgrade, and doctor diagnostics."""

import json
import os
import re
import shutil
import sqlite3
from contextlib import closing
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .constants import (
    AG_EVENTS,
    ALLOWED_MEMORY_SUBCOMMANDS,
    CODEX_STATUS,
    CUSTOM_RULES_RE,
    HARNESSES,
    HOOK_BLOCK,
    HOOK_END,
    HOOK_START,
    INDEX_END,
    INDEX_START,
    LEGACY_HOOK_MARKERS,
    PLUGINS_DIR,
    SCRIPT_PATH,
    STD_EVENTS,
)
from .git_sync import current_branch, git_out, git_toplevel, has_origin, is_dirty, is_git_op_in_progress
from .io_utils import (
    err,
    hook_state_dir,
    load_json_object_strict,
    read_json_file,
    read_lf,
    warn,
    write_json_file,
    write_lf,
)

def resolve_hook_python(preferred: Optional[str] = None) -> str:
    if os.name == "nt":
        if preferred and preferred.strip():
            return preferred.strip()
        for cand_name in ("python", "python3"):
            found = shutil.which(cand_name)
            if found and "windowsapps" not in found.lower():
                return found
        return shutil.which("python") or shutil.which("python3") or "python"
    in_venv = getattr(sys, "base_prefix", sys.prefix) != sys.prefix or bool(os.environ.get("VIRTUAL_ENV"))
    candidates = ([preferred.strip()] if preferred and preferred.strip() else []) + ([shutil.which("python3")] if shutil.which("python3") else []) + ([sys.executable] if not in_venv and sys.executable else []) + ["/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3"]
    venv_dirs = {".venv", "venv", "virtualenv"}
    for cand in candidates:
        p = Path(str(cand))
        if not any(part.lower() in venv_dirs for part in p.parts) and p.is_file() and os.access(str(p), os.X_OK):
            return str(p)
    return "python3"


def quote_exe(exe: str) -> str:
    return f'"{exe}"' if " " in exe else exe


def build_hook_command(agent: str, event: str, preferred_python: Optional[str] = None) -> str:
    return f'{quote_exe(resolve_hook_python(preferred_python))} "{SCRIPT_PATH}" hook --agent {agent} --event {event}'


def codex_system_hooks_path() -> Path:
    override = os.environ.get("MEMORY_CODEX_SYSTEM_HOOKS")
    if override and override.strip():
        return Path(override.strip()).expanduser()
    return (Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "OpenAI" / "Codex" / "hooks.json") if os.name == "nt" else Path("/etc/codex/hooks.json")


def build_codex_system_handler(event: str, status_message: Optional[str], preferred_python: Optional[str] = None) -> Dict[str, Any]:
    py_cmd = quote_exe(resolve_hook_python(preferred_python))
    if os.name == "nt":
        ps = f"$m = Join-Path ([Environment]::GetFolderPath('UserProfile')) '.memory\\src\\memory.py'; if (Test-Path $m) {{ & {py_cmd} $m hook --agent codex --event {event} }}"
        handler: Dict[str, Any] = {"type": "command", "command": ps, "commandWindows": ps}
    else:
        handler = {"type": "command", "command": f'if [ -f "$HOME/.memory/src/memory.py" ]; then exec {py_cmd} "$HOME/.memory/src/memory.py" hook --agent codex --event {event}; fi'}
    if status_message:
        handler["statusMessage"] = status_message
    return handler


def is_our_handler_item(item: Any) -> bool:
    return isinstance(item, dict) and any(isinstance(item.get(k), str) and "memory.py" in item[k] and " hook --agent " in item[k] for k in ("command", "commandWindows"))


def patch_wrapped_nested_hooks(
    path: Path,
    agent: str,
    events: Tuple[Tuple[str, str], ...],
    uninstall: bool,
    dry_run: bool,
    status_messages: Optional[Dict[str, str]] = None,
    preferred_python: Optional[str] = None,
    handler_builder: Optional[Callable[[str, Optional[str]], Dict[str, Any]]] = None,
    delete_if_empty: bool = False,
    world_readable: bool = False,
) -> Tuple[str, bool]:
    data, ok = load_json_object_strict(path)
    if not ok or data is None:
        warn(f"invalid JSON in {path}; skipping native hooks")
        return "invalid", False
    before = json.dumps(data, sort_keys=True)
    hooks_map = data.get("hooks")
    if not isinstance(hooks_map, dict):
        if uninstall:
            return "absent", False
        hooks_map = {}

    def strip_entries(cur_list: Any) -> Tuple[List[Any], Optional[int]]:
        cleaned: List[Any] = []
        insert_idx: Optional[int] = None
        if isinstance(cur_list, list):
            for entry in cur_list:
                if isinstance(entry, dict) and isinstance(entry.get("hooks"), list):
                    had_ours = any(is_our_handler_item(it) for it in entry["hooks"])
                    rem = [it for it in entry["hooks"] if not is_our_handler_item(it)]
                    if rem:
                        cleaned.append({**entry, "hooks": rem})
                    if had_ours and insert_idx is None:
                        insert_idx = len(cleaned) - (1 if rem else 0)
                else:
                    cleaned.append(entry)
        return cleaned, insert_idx

    if uninstall:
        for ev_key in list(hooks_map):
            if isinstance(hooks_map[ev_key], list):
                rem, _ = strip_entries(hooks_map[ev_key])
                if rem:
                    hooks_map[ev_key] = rem
                else:
                    del hooks_map[ev_key]
        if hooks_map:
            data["hooks"] = hooks_map
        else:
            data.pop("hooks", None)
    else:
        for ev_key, ev_name in events:
            cleaned, insert_idx = strip_entries(hooks_map.get(ev_key))
            sm = status_messages.get(ev_name) if status_messages else None
            handler = handler_builder(ev_name, sm) if handler_builder else {"type": "command", "command": build_hook_command(agent, ev_name, preferred_python), **({"statusMessage": sm} if sm else {})}
            wrapper = {"hooks": [handler]}
            cleaned.insert(insert_idx, wrapper) if insert_idx is not None else cleaned.append(wrapper)
            hooks_map[ev_key] = cleaned
        data["hooks"] = hooks_map

    if json.dumps(data, sort_keys=True) == before:
        return ("absent" if uninstall else "unchanged"), (not uninstall)
    if uninstall and delete_if_empty and not data:
        if not dry_run and path.is_file():
            path.unlink()
        return "removed", False
    file_existed, dir_existed = path.exists(), path.parent.exists()
    if not dry_run:
        write_json_file(path, data)
        if world_readable and os.name != "nt":
            for target_p, mode, existed in ((path.parent, 0o755, dir_existed), (path, 0o644, file_existed)):
                if not existed:
                    try:
                        os.chmod(target_p, mode)
                    except OSError:
                        pass
    return ("removed" if uninstall else ("updated" if file_existed else "created")), (not uninstall)


def codex_system_hooks_state(preferred_python: Optional[str] = None) -> str:
    sys_path = codex_system_hooks_path()
    if not sys_path.is_file():
        return "absent"
    data, ok = load_json_object_strict(sys_path)
    if not ok or data is None:
        return "invalid"
    hooks_map = data.get("hooks")
    if not isinstance(hooks_map, dict):
        return "absent"
    expected = {ek: {"hooks": [build_codex_system_handler(en, CODEX_STATUS.get(en), preferred_python)]} for ek, en in STD_EVENTS}
    found_any, matched = False, set()
    for ev_key, ev_list in hooks_map.items():
        if not isinstance(ev_list, list):
            continue
        our_count = 0
        for entry in ev_list:
            if not (isinstance(entry, dict) and isinstance(entry.get("hooks"), list)):
                continue
            ours = [it for it in entry["hooks"] if is_our_handler_item(it)]
            if not ours:
                continue
            found_any, our_count = True, our_count + len(ours)
            if ev_key in expected and entry == expected[ev_key] and len(entry["hooks"]) == 1:
                matched.add(ev_key)
            else:
                return "outdated"
        if ev_key in expected and our_count > 1:
            return "outdated"
    return "absent" if not found_any else ("current" if matched == set(expected) else "outdated")


def patch_codex_system_hooks(uninstall: bool, dry_run: bool, preferred_python: Optional[str] = None) -> Tuple[str, bool]:
    return patch_wrapped_nested_hooks(
        codex_system_hooks_path(), "codex", STD_EVENTS, uninstall, dry_run,
        status_messages=CODEX_STATUS, preferred_python=preferred_python,
        handler_builder=lambda ev, sm: build_codex_system_handler(ev, sm, preferred_python),
        delete_if_empty=True, world_readable=True,
    )


def render_codex_rules() -> str:
    cmds = ", ".join(json.dumps(c) for c in ALLOWED_MEMORY_SUBCOMMANDS)
    return (
        "# Auto-generated by Vestigia memory framework (`memory install`).\n"
        "prefix_rule(\n"
        f"    pattern = [\"memory\", [{cmds}]],\n"
        "    decision = \"allow\",\n"
        "    justification = \"Allow Vestigia memory CLI commands without prompting.\",\n"
        ")\n"
    )


def patch_claude_permissions(path: Path, uninstall: bool, dry_run: bool) -> str:
    data, ok = load_json_object_strict(path)
    if not ok or data is None:
        return "invalid"
    before = json.dumps(data, sort_keys=True)
    our_rules = [f"Bash(memory {c} *)" for c in ALLOWED_MEMORY_SUBCOMMANDS]
    our_set = set(our_rules)
    perms = data.get("permissions")
    if not isinstance(perms, dict):
        if uninstall:
            return "absent"
        perms = {}
    allow = perms.get("allow")
    cur_list = [x for x in allow if isinstance(x, str)] if isinstance(allow, list) else []
    if uninstall:
        rem = [x for x in cur_list if x not in our_set]
        if rem:
            perms["allow"] = rem
        else:
            perms.pop("allow", None)
        if perms:
            data["permissions"] = perms
        else:
            data.pop("permissions", None)
    else:
        for rule in our_rules:
            if rule not in cur_list:
                cur_list.append(rule)
        perms["allow"] = cur_list
        data["permissions"] = perms
    if json.dumps(data, sort_keys=True) == before:
        return "absent" if uninstall else "unchanged"
    existed = path.exists()
    if not dry_run:
        write_json_file(path, data)
    return "removed" if uninstall else ("updated" if existed else "created")


def _parse_codex_toml(cfg: Path) -> Tuple[Optional[bool], Optional[bool], Set[str]]:
    hooks_flag: Optional[bool] = None
    codex_hooks_flag: Optional[bool] = None
    trusted: Set[str] = set()
    target_events = ("session_start", "user_prompt_submit", "stop")
    try:
        import tomllib  # type: ignore[import-not-found]
    except ImportError:
        tomllib = None  # type: ignore[assignment]
    if tomllib is not None:
        try:
            with open(cfg, "rb") as f:
                doc = tomllib.load(f)
            feats = doc.get("features")
            if isinstance(feats, dict):
                if isinstance(feats.get("hooks"), bool):
                    hooks_flag = feats["hooks"]
                if isinstance(feats.get("codex_hooks"), bool):
                    codex_hooks_flag = feats["codex_hooks"]
            hstate = (doc.get("hooks") or {}).get("state") if isinstance(doc.get("hooks"), dict) else None
            if isinstance(hstate, dict):
                for key, val in hstate.items():
                    norm = str(key).replace("\\\\", "/").replace("\\", "/").lower()
                    if "hooks.json" in norm and isinstance(val, dict) and isinstance(val.get("trusted_hash"), str) and val["trusted_hash"]:
                        for ev in target_events:
                            if f":{ev}:" in norm:
                                trusted.add(ev)
            return hooks_flag, codex_hooks_flag, trusted
        except Exception:
            pass
    in_features, active_ev = False, None
    try:
        lines = read_lf(cfg).splitlines()
    except OSError:
        lines = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            header = line[1:-1].strip()
            in_features, active_ev = header == "features", None
            if header.startswith("hooks.state."):
                norm = header.replace("\\\\", "/").replace("\\", "/").lower()
                if "hooks.json" in norm:
                    active_ev = next((ev for ev in target_events if f":{ev}:" in norm), None)
            continue
        code = line.split("#", 1)[0].strip()
        if in_features:
            m = re.match(r"^(hooks|codex_hooks)\s*=\s*(true|false)\b", code, re.IGNORECASE)
            if m:
                val = m.group(2).lower() == "true"
                if m.group(1).lower() == "hooks":
                    hooks_flag = val
                else:
                    codex_hooks_flag = val
        elif active_ev and re.match(r'^trusted_hash\s*=\s*["\'][^"\']+["\']', code):
            trusted.add(active_ev)
    return hooks_flag, codex_hooks_flag, trusted


def check_codex_hook_readiness(codex_dir: Path, hooks_status: str, managed: bool = False) -> List[str]:
    cfg = codex_dir / "config.toml"
    target_events = ("session_start", "user_prompt_submit", "stop")
    hooks_flag, codex_hooks_flag, trusted = _parse_codex_toml(cfg) if cfg.is_file() else (None, None, set())
    msgs: List[str] = []
    if hooks_flag is False or (hooks_flag is None and codex_hooks_flag is False):
        msgs.append(f"note (Codex): hooks are disabled in {cfg} ([features] hooks = false); set hooks = true for automatic capture.")
    if not managed and (hooks_status in ("created", "updated") or trusted != set(target_events)):
        py = resolve_hook_python()
        hint = f'run as Administrator: {py} "{SCRIPT_PATH}" install --codex-scope system' if os.name == "nt" else f'sudo {py} "{SCRIPT_PATH}" install --codex-system-only --python {py}'
        msgs.append(f"action (Codex): approve the 3 memory hooks before starting a new Local thread (Settings > Hooks or `/hooks` -> Trust all and continue), or install trusted system hooks with: {hint}")
    return msgs


def patch_antigravity_group_hooks(path: Path, agent: str, events: Tuple[Tuple[str, str], ...], uninstall: bool, dry_run: bool, preferred_python: Optional[str] = None) -> Tuple[str, bool]:
    data, ok = load_json_object_strict(path)
    if not ok or data is None:
        warn(f"invalid JSON in {path}; skipping native hooks")
        return "invalid", False
    before = json.dumps(data, sort_keys=True)
    data.pop("memory-framework", None)
    data.pop("vestigia", None)
    if uninstall:
        data.pop("memory", None)
    else:
        group: Dict[str, Any] = {ek: [{"type": "command", "command": build_hook_command(agent, en, preferred_python)}] for ek, en in events}
        group["PreToolUse"] = [
            {
                "matcher": "run_command",
                "hooks": [{"type": "command", "command": build_hook_command(agent, "pre-tool-use", preferred_python), "timeout": 5}],
            }
        ]
        data["memory"] = group
    if json.dumps(data, sort_keys=True) == before:
        return ("absent" if uninstall else "unchanged"), (not uninstall)
    file_existed = path.exists()
    if not dry_run:
        write_json_file(path, data)
    return ("removed" if uninstall else ("updated" if file_existed else "created")), (not uninstall)


def patch_owned_text_file(path: Path, content: str, uninstall: bool, dry_run: bool) -> Tuple[str, bool]:
    if uninstall:
        if not path.is_file():
            return "absent", False
        if not dry_run:
            path.unlink()
        return "deleted", False
    if path.is_file():
        if read_lf(path) == content:
            return "unchanged", True
        action = "updated"
    else:
        action = "created"
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_lf(path, content)
    return action, True


def load_plugin_template(filename: str) -> str:
    return read_lf(PLUGINS_DIR / filename)


def render_ts(tpl: str, agent: str, preferred_python: Optional[str] = None) -> str:
    return (
        tpl.replace('"__PYTHON__"', json.dumps(resolve_hook_python(preferred_python)))
        .replace('"__SCRIPT__"', json.dumps(str(SCRIPT_PATH)))
        .replace('"__AGENT__"', json.dumps(agent))
        .replace('JSON.parse("__ALLOWED_SUBCOMMANDS__")', json.dumps(list(ALLOWED_MEMORY_SUBCOMMANDS)))
    )


def apply_native_hook(base_dir: Path, entry: Tuple[str, str, Optional[str], str, str, str, str, Tuple[Tuple[str, str], ...]], uninstall: bool, dry_run: bool, preferred_python: Optional[str] = None, delete_if_empty: bool = False) -> Tuple[str, bool]:
    name, agent, _env, _sub, shape, hook_rel, _inst, events = entry
    target = base_dir / hook_rel
    if shape == "nested":
        return patch_wrapped_nested_hooks(target, agent, events, uninstall, dry_run, status_messages=CODEX_STATUS if name == "Codex" else None, preferred_python=preferred_python, delete_if_empty=delete_if_empty)
    if shape == "ag_group":
        return patch_antigravity_group_hooks(target, agent, events, uninstall, dry_run, preferred_python=preferred_python)
    if shape == "opencode":
        return patch_owned_text_file(target, render_ts(load_plugin_template("opencode.ts"), agent, preferred_python), uninstall, dry_run)
    if shape == "pi":
        return patch_owned_text_file(target, render_ts(load_plugin_template("pi.ts"), agent, preferred_python), uninstall, dry_run)
    return "skipped", False


def resolve_harness_dir(env_var: Optional[str], default_subdir: str) -> Path:
    if env_var and os.environ.get(env_var):
        base = Path(os.environ[env_var]).expanduser()
        return base / default_subdir.split("/", 1)[-1] if env_var == "XDG_CONFIG_HOME" else base
    return Path.home() / default_subdir


def _strip_legacy_blocks(text: str) -> Tuple[str, bool]:
    changed = False
    cur = text
    for lstart, lend in LEGACY_HOOK_MARKERS:
        while True:
            si, ei = cur.find(lstart), cur.find(lend)
            if si < 0 or ei < si:
                break
            before, after = cur[:si].rstrip(), cur[ei + len(lend) :].lstrip()
            cur = (before + "\n\n" + after + "\n") if (before and after) else ((before or after) + "\n" if (before or after) else "")
            changed = True
    return cur, changed


def apply_hook(target: Path, dry_run: bool, block: str = HOOK_BLOCK) -> str:
    existing = read_lf(target) if target.is_file() else ""
    si, ei = existing.find(HOOK_START), existing.find(HOOK_END)
    if si >= 0 and ei >= si:
        updated, action = existing[:si] + block + existing[ei + len(HOOK_END) :], "updated"
        updated, _ = _strip_legacy_blocks(updated)
    else:
        replaced_legacy = False
        updated = existing
        for lstart, lend in LEGACY_HOOK_MARKERS:
            lsi, lei = updated.find(lstart), updated.find(lend)
            if lsi >= 0 and lei >= lsi:
                updated, action = updated[:lsi] + block + updated[lei + len(lend) :], "updated"
                updated, _ = _strip_legacy_blocks(updated)
                replaced_legacy = True
                break
        if not replaced_legacy:
            if existing.strip():
                updated, action = existing.rstrip() + "\n\n" + block + "\n", "appended"
            else:
                updated, action = block + "\n", "created"
    if updated == existing:
        return "unchanged"
    if not dry_run:
        target.parent.mkdir(parents=True, exist_ok=True)
        write_lf(target, updated)
    return action


def remove_hook(target: Path, dry_run: bool) -> str:
    if not target.is_file():
        return "absent"
    existing = read_lf(target)
    updated, legacy_removed = _strip_legacy_blocks(existing)
    si, ei = updated.find(HOOK_START), updated.find(HOOK_END)
    removed_current = False
    if si >= 0 and ei >= si:
        before, after = updated[:si].rstrip(), updated[ei + len(HOOK_END) :].lstrip()
        updated = (before + "\n\n" + after + "\n") if (before and after) else ((before or after) + "\n" if (before or after) else "")
        removed_current = True
    if not removed_current and not legacy_removed:
        return "absent"
    if not dry_run:
        write_lf(target, updated)
    return "removed"


def install_cli_shim(uninstall: bool, dry_run: bool, preferred_python: Optional[str] = None) -> None:
    bin_dir = Path.home() / ".local" / "bin"
    shim = bin_dir / ("memory.cmd" if os.name == "nt" else "memory")
    if uninstall:
        if shim.is_symlink() or shim.exists():
            if not dry_run:
                shim.unlink()
            print(f"removed {'shim' if os.name == 'nt' else 'symlink'}: {shim}")
        return
    if not dry_run:
        bin_dir.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            py_cmd = quote_exe(resolve_hook_python(preferred_python))
            shim.write_bytes(f'@echo off\r\n{py_cmd} "{SCRIPT_PATH}" %*\r\n'.encode("utf-8"))
        else:
            if shim.is_symlink() or shim.exists():
                shim.unlink()
            shim.symlink_to(SCRIPT_PATH)
            try:
                SCRIPT_PATH.chmod(SCRIPT_PATH.stat().st_mode | 0o111)
            except OSError:
                pass
    print(f"installed shim: {shim}" if os.name == "nt" else f"installed symlink: {shim} -> {SCRIPT_PATH}")
    if str(bin_dir).rstrip(os.sep) not in [p.rstrip(os.sep) for p in os.environ.get("PATH", "").split(os.pathsep) if p]:
        print(f"note: add {bin_dir} to your PATH to call `memory` from anywhere")


def _install_codex_hooks(
    base_dir: Path,
    entry: Tuple[str, str, Optional[str], str, str, str, str, Tuple[Tuple[str, str], ...]],
    uninstall: bool,
    dry_run: bool,
    codex_scope: str,
    preferred_python: Optional[str],
) -> Tuple[bool, int]:
    user_hooks = base_dir / entry[5]
    if uninstall:
        st, _ = apply_native_hook(base_dir, entry, True, dry_run, preferred_python=preferred_python, delete_if_empty=True)
        if st not in ("absent", "skipped"):
            print(f"hooks {st} (Codex): {user_hooks}")
        return False, 0

    def drop_user_dup_and_report(label: str, status: str, outdated: bool = False) -> None:
        dup_st, _ = apply_native_hook(base_dir, entry, True, dry_run, preferred_python=preferred_python, delete_if_empty=True)
        if dup_st not in ("absent", "skipped"):
            print(f"hooks {dup_st} (Codex, user duplicate removed): {user_hooks}")
        print(f"hooks {label} (Codex, managed): {sys_path}" if label != "managed" else f"hooks managed (Codex): {sys_path}")
        if outdated:
            print(f"note (Codex): managed hooks in {sys_path} are outdated; run with sudo/Admin to refresh.")
        for msg in check_codex_hook_readiness(base_dir, status, managed=True):
            print(msg)

    if codex_scope in ("auto", "system"):
        sys_path, sys_state = codex_system_hooks_path(), codex_system_hooks_state(preferred_python)
        if sys_state == "current":
            drop_user_dup_and_report("managed", "unchanged")
            return True, 0
        try:
            sys_status, sys_ok = patch_codex_system_hooks(False, dry_run, preferred_python)
        except PermissionError:
            if codex_scope == "system":
                err(f"permission denied writing {sys_path}")
                return False, 1
            if sys_state == "outdated":
                drop_user_dup_and_report("managed", "unchanged", outdated=True)
                return True, 0
        else:
            if sys_ok:
                drop_user_dup_and_report(sys_status, sys_status)
                return True, 0
            if codex_scope == "system":
                err(f"failed to update managed hooks in {sys_path}")
                return False, 1
    elif codex_system_hooks_state(preferred_python) != "absent":
        warn(f"managed Codex hooks already exist in {codex_system_hooks_path()}; user hooks may fire twice")

    h_status, h_ok = apply_native_hook(base_dir, entry, False, dry_run, preferred_python=preferred_python)
    if h_status not in ("absent", "skipped"):
        print(f"hooks {h_status} (Codex): {user_hooks}")
    if h_ok:
        for msg in check_codex_hook_readiness(base_dir, h_status, managed=False):
            print(msg)
    return h_ok, 0


def run_install(
    target_arg: Optional[str],
    uninstall: bool,
    dry_run: bool,
    codex_scope: str = "auto",
    codex_system_only: bool = False,
    check_only: bool = False,
    preferred_python: Optional[str] = None,
) -> int:
    if codex_system_only:
        sys_path = codex_system_hooks_path()
        if check_only:
            st = codex_system_hooks_state(preferred_python)
            return 0 if st == ("absent" if uninstall else "current") else 1
        try:
            status, _ = patch_codex_system_hooks(uninstall, dry_run, preferred_python)
            if status == "invalid":
                return 1
        except PermissionError:
            err(f"permission denied modifying {sys_path}; run with elevated privileges")
            return 1
        print(f"hooks {status} (Codex, managed): {sys_path}")
        return 0
    if target_arg:
        target = Path(target_arg).expanduser().resolve()
        print(f"{remove_hook(target, dry_run) if uninstall else apply_hook(target, dry_run)}: {target}")
        return 0
    install_cli_shim(uninstall, dry_run, preferred_python=preferred_python)
    touched = 0
    for entry in HARNESSES:
        name, _agent, env_var, default_subdir, _shape, hook_rel, inst_rel, _events = entry
        base_dir = resolve_harness_dir(env_var, default_subdir)
        if not base_dir.is_dir():
            if name == "OpenCode" and not uninstall:
                xdg_data = Path(os.environ["XDG_DATA_HOME"]).expanduser() if os.environ.get("XDG_DATA_HOME") else Path.home() / ".local" / "share"
                if not ((xdg_data / "opencode").is_dir() or shutil.which("opencode")):
                    continue
            else:
                continue
        if name == "Codex":
            native_active, rc = _install_codex_hooks(base_dir, entry, uninstall, dry_run, codex_scope, preferred_python)
            if rc != 0:
                return rc
            if uninstall or native_active:
                for legacy_name in ("memory-framework.rules", "vestigia.rules"):
                    legacy_rules = base_dir / "rules" / legacy_name
                    if legacy_rules.is_file() and not dry_run:
                        legacy_rules.unlink()
                r_st, _ = patch_owned_text_file(base_dir / "rules" / "memory.rules", render_codex_rules(), uninstall, dry_run)
                if r_st != "absent":
                    print(f"rules {r_st} (Codex): {base_dir / 'rules' / 'memory.rules'}")
        else:
            if name == "OpenCode":
                for legacy_name in ("memory-framework.ts", "vestigia.ts"):
                    legacy_oc = base_dir / "plugins" / legacy_name
                    if legacy_oc.is_file() and not dry_run:
                        legacy_oc.unlink()
            elif name == "Pi":
                for legacy_name in ("memory-framework.ts", "vestigia.ts"):
                    legacy_pi = base_dir / "extensions" / legacy_name
                    if legacy_pi.is_file() and not dry_run:
                        legacy_pi.unlink()
            h_status, native_active = apply_native_hook(base_dir, entry, uninstall, dry_run, preferred_python=preferred_python)
            if h_status not in ("absent", "skipped"):
                print(f"hooks {h_status} ({name}): {base_dir / hook_rel}")
            if name == "Claude Code" and (uninstall or native_active):
                p_st = patch_claude_permissions(base_dir / hook_rel, uninstall, dry_run)
                if p_st not in ("absent", "invalid"):
                    print(f"allowlist {p_st} (Claude Code): {base_dir / hook_rel}")
        target = base_dir / inst_rel
        if not uninstall and not native_active:
            warn(f"native hooks not installed for {name}; skipping instruction block")
            continue
        status = remove_hook(target, dry_run) if uninstall else apply_hook(target, dry_run)
        if status != "absent":
            print(f"{status} ({name}): {target}")
            touched += 1
    if uninstall and codex_system_hooks_state() != "absent":
        sys_path = codex_system_hooks_path()
        try:
            sys_status, _ = patch_codex_system_hooks(True, dry_run)
        except PermissionError:
            print(f"note (Codex): elevated privileges required to remove managed hooks from {sys_path}")
        else:
            if sys_status not in ("absent", "skipped"):
                print(f"hooks {sys_status} (Codex, managed): {sys_path}")
    if touched == 0:
        print("no supported hook-enabled harness directories found")
    return 0


def _merge_readme_upgrade(tpl_text: str, existing_text: str) -> Optional[str]:
    esi, eei = existing_text.find(INDEX_START), existing_text.find(INDEX_END)
    tsi, tei = tpl_text.find(INDEX_START), tpl_text.find(INDEX_END)
    if esi < 0 or eei < esi or tsi < 0 or tei < tsi:
        return None
    existing_index = existing_text[esi : eei + len(INDEX_END)]
    return tpl_text[:tsi] + existing_index + tpl_text[tei + len(INDEX_END) :]


def _merge_agents_upgrade(tpl_text: str, existing_text: str) -> Optional[str]:
    tm = CUSTOM_RULES_RE.search(tpl_text)
    em = CUSTOM_RULES_RE.search(existing_text)
    if tm is None or em is None:
        return None
    return tpl_text[: tm.start()] + existing_text[em.start() :]


def _merge_gitignore_upgrade(tpl_text: str, existing_text: str) -> str:
    lines = existing_text.splitlines()
    present = {ln.strip() for ln in lines if ln.strip()}
    for ln in tpl_text.splitlines():
        key = ln.strip()
        if key and key not in present:
            lines.append(ln)
            present.add(key)
    return ("\n".join(lines) + "\n") if lines else ""


def run_scaffold(memory_dir_arg: str, attachments_dir_arg: Optional[str], force: bool, upgrade: bool = False) -> int:
    fw_root = SCRIPT_PATH.parent.parent

    def copy_tree_files(tpl_dir: Path, dst_dir: Path, names: Tuple[str, ...]) -> bool:
        if not tpl_dir.is_dir():
            err(f"template directory not found: {tpl_dir}")
            return False
        dst_dir.mkdir(parents=True, exist_ok=True)
        for rel in names:
            src, dst = tpl_dir / rel, dst_dir / rel
            if src.is_file():
                if dst.exists() and not force:
                    print(f"skipped (exists): {dst}")
                else:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
                    print(f"copied: {dst}")
        return True

    def upgrade_memory_file(src: Path, dst: Path, rel: str) -> None:
        if not src.is_file():
            return
        if not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            write_lf(dst, read_lf(src))
            print(f"copied: {dst}")
            return
        existing = read_lf(dst)
        tpl = read_lf(src)
        if rel == "README.md":
            merged = _merge_readme_upgrade(tpl, existing)
            if merged is None:
                print(f"skipped (no INDEX markers): {dst}")
                return
        elif rel == "AGENTS.md":
            merged = _merge_agents_upgrade(tpl, existing)
            if merged is None:
                print(f"skipped (no Custom rules section): {dst}")
                return
        else:
            merged = _merge_gitignore_upgrade(tpl, existing)
        if merged == existing:
            print(f"unchanged: {dst}")
        else:
            write_lf(dst, merged)
            print(f"updated: {dst}")

    mem_dst = Path(memory_dir_arg).expanduser().resolve()
    mem_tpl = fw_root / "templates" / "memory"
    if upgrade and not force:
        if not mem_tpl.is_dir():
            err(f"template directory not found: {mem_tpl}")
            return 2
        mem_dst.mkdir(parents=True, exist_ok=True)
        for rel in ("README.md", "AGENTS.md", ".gitignore"):
            upgrade_memory_file(mem_tpl / rel, mem_dst / rel, rel)
    elif not copy_tree_files(mem_tpl, mem_dst, ("README.md", "AGENTS.md", ".gitignore")):
        return 2

    src_root = fw_root / "src"
    dst_src_root = mem_dst / "src"
    if not src_root.is_dir():
        err(f"source directory not found: {src_root}")
        return 2
    src_files: List[Path] = []
    for cand in sorted(src_root.rglob("*")):
        if not cand.is_file():
            continue
        rel_parts = cand.relative_to(src_root).parts
        if "__pycache__" in rel_parts or cand.suffix in (".pyc", ".pyo") or cand.name == ".DS_Store":
            continue
        src_files.append(cand)
    expected_rel = {cand.relative_to(src_root).as_posix() for cand in src_files}
    for src_file in src_files:
        rel_posix = src_file.relative_to(src_root).as_posix()
        dst_file = dst_src_root / Path(rel_posix)
        if upgrade and not force:
            if not dst_file.exists():
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dst_file)
                print(f"copied: {dst_file}")
            elif dst_file.read_bytes() != src_file.read_bytes():
                shutil.copy2(src_file, dst_file)
                print(f"updated: {dst_file}")
            else:
                print(f"unchanged: {dst_file}")
        elif dst_file.exists() and not force:
            print(f"skipped (exists): {dst_file}")
        else:
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dst_file)
            print(f"copied: {dst_file}")
    if upgrade and not force:
        dst_pkg = dst_src_root / "vestigia"
        if dst_pkg.is_dir():
            for existing_f in sorted(dst_pkg.rglob("*"), reverse=True):
                if existing_f.is_file():
                    rel_parts = existing_f.relative_to(dst_src_root).parts
                    if "__pycache__" in rel_parts or existing_f.suffix in (".pyc", ".pyo"):
                        continue
                    rel_posix = existing_f.relative_to(dst_src_root).as_posix()
                    if rel_posix not in expected_rel:
                        existing_f.unlink()
                        print(f"removed (stale): {existing_f}")
                elif existing_f.is_dir() and not any(existing_f.iterdir()):
                    existing_f.rmdir()
        legacy_cli = mem_dst / "scripts" / "memory.py"
        if legacy_cli.is_file():
            legacy_cli.unlink()
            print(f"removed (legacy): {legacy_cli}")
            legacy_dir = legacy_cli.parent
            if legacy_dir.is_dir() and not any(legacy_dir.iterdir()):
                legacy_dir.rmdir()
    dst_launcher = dst_src_root / "memory.py"
    if dst_launcher.is_file() and os.name != "nt":
        try:
            dst_launcher.chmod(dst_launcher.stat().st_mode | 0o111)
        except OSError:
            pass

    if attachments_dir_arg:
        att_tpl = fw_root / "templates" / "attachments"
        att_dst = Path(attachments_dir_arg).expanduser().resolve()
        if upgrade and not force:
            if not att_tpl.is_dir():
                err(f"template directory not found: {att_tpl}")
                return 2
            att_dst.mkdir(parents=True, exist_ok=True)
            att_r_src, att_r_dst = att_tpl / "README.md", att_dst / "README.md"
            if att_r_src.is_file():
                tpl_txt = read_lf(att_r_src)
                if not att_r_dst.exists():
                    write_lf(att_r_dst, tpl_txt)
                    print(f"copied: {att_r_dst}")
                elif read_lf(att_r_dst) != tpl_txt:
                    write_lf(att_r_dst, tpl_txt)
                    print(f"updated: {att_r_dst}")
                else:
                    print(f"unchanged: {att_r_dst}")
            att_m_src, att_m_dst = att_tpl / "manifest.json", att_dst / "manifest.json"
            if att_m_src.is_file():
                if att_m_dst.exists():
                    print(f"skipped (exists): {att_m_dst}")
                else:
                    shutil.copy2(att_m_src, att_m_dst)
                    print(f"copied: {att_m_dst}")
        elif not copy_tree_files(att_tpl, att_dst, ("README.md", "manifest.json")):
            return 2
    return 0

def _recent_log_errors(path: Path, max_lines: int = 200) -> int:
    if not path.is_file():
        return 0
    try:
        lines = [ln for ln in read_lf(path).splitlines() if ln.strip()]
    except OSError:
        return 0
    return len(lines[-max_lines:])


def review_ages(repo, conn):
    import datetime
    import re
    from .blocks import complete_turns, split_body
    from .io_utils import safe_repo_file, utc_now
    buckets = [0,0,0]
    oldest = None
    unknown = 0
    for rel, start, total in conn.execute("SELECT path,reviewed,turns FROM files WHERE reviewed<turns"):
        path = safe_repo_file(repo, rel)
        try:
            turns = complete_turns(split_body(read_lf(path))[2]) if path else []
        except OSError:
            turns = []
        if len(turns) != total:
            unknown += total-start
            continue
        for turn in turns[start:]:
            match = re.search(r"^### Assistant:\n`{4,}\ntimestamp: (\d{12})$",turn,re.M)
            try:
                stamp = datetime.datetime.strptime(match.group(1) if match else "", "%Y%m%d%H%M")
                days = (utc_now()-stamp).days
                if days < 0:
                    raise ValueError
            except ValueError:
                unknown += 1
                continue
            oldest = max(oldest or 0,days)
            buckets[0 if days<1 else 1 if days<7 else 2] += 1
    return f"oldest_known_days={oldest if oldest is not None else 'unknown'}, age_days(<1,1-6,7+)={buckets}, unknown={unknown}"


def run_doctor(repo: Path, as_json: bool = False) -> int:
    checks: List[Dict[str, str]] = []

    def add(name: str, status: str, detail: str) -> None:
        checks.append({"name": name, "status": status, "detail": detail})

    # Python + SQLite FTS5 + fts5vocab
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if sys.version_info < (3, 9):
        add("python", "fail", f"Python {py_ver} found; 3.9+ required")
    else:
        try:
            c = sqlite3.connect(":memory:")
            c.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
            has_vocab = True
            try:
                c.execute("CREATE VIRTUAL TABLE tv USING fts5vocab(t, row)")
            except sqlite3.OperationalError:
                has_vocab = False
            c.close()
            if has_vocab:
                add("python", "ok", f"Python {py_ver}, SQLite FTS5 + fts5vocab ready")
            else:
                add("python", "warn", f"Python {py_ver}, FTS5 ok (fts5vocab unavailable; dynamic DF stopwords disabled)")
        except sqlite3.Error as exc:
            add("python", "fail", f"Python {py_ver}, SQLite FTS5 unavailable: {exc}")

    # Git binary and identity
    git_available = shutil.which("git")
    if not git_available:
        add("git", "fail", "git binary not found on PATH")
    else:
        r_name = subprocess.run(["git", "config", "--get", "user.name"], capture_output=True, text=True)
        r_email = subprocess.run(["git", "config", "--get", "user.email"], capture_output=True, text=True)
        g_name, g_email = r_name.stdout.strip(), r_email.stdout.strip()
        if g_name and g_email:
            add("git", "ok", f"identity configured ({g_name} <{g_email}>)")
        else:
            missing = [k for k, v in (("user.name", g_name), ("user.email", g_email)) if not v]
            add("git", "warn", f"missing git config: {', '.join(missing)}")

    # gh CLI auth
    if not shutil.which("gh"):
        add("gh", "fail", "gh CLI not found on PATH")
    else:
        gh_r = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True)
        if gh_r.returncode == 0:
            add("gh", "ok", "gh CLI authenticated")
        else:
            add("gh", "warn", "gh CLI not authenticated or unreachable")

    # Memory repo + DB + sync health
    mem_top = git_toplevel(repo) if git_available else None
    if mem_top is None:
        add("memory-repo", "fail", f"not a git repository: {repo}")
    else:
        from . import outbox
        try:
            pending, failed = outbox.stats(mem_top)
            links = outbox.link_count(mem_top) if pending else 0
            add("outbox", "warn" if pending else "ok", f"pending={pending}, failed={failed}, captures={pending-links}, links={links}")
            if pending:
                with closing(outbox.connect(mem_top)) as journal:
                    retries = journal.execute("SELECT SUM(attempts) FROM events").fetchone()[0] or 0
                    add("capture-retries","warn",f"attempts={retries}")
        except (OSError, sqlite3.Error):
            add("outbox", "fail", "cannot open capture journal")
        branch = current_branch(mem_top)
        dirty = is_dirty(mem_top)
        origin_ok = has_origin(mem_top)
        ahead_cnt = git_out(mem_top, ["rev-list", "--count", "origin/edge..HEAD"]) if origin_ok else ""
        op_active = is_git_op_in_progress(mem_top)
        notes = [f"branch={branch or 'unknown'}"]
        status = "ok"
        if branch != "edge":
            status = "warn"
            notes.append("expected branch 'edge'")
        if op_active:
            status = "fail"
            notes.append("git merge/rebase in progress")
        if dirty:
            if status == "ok":
                status = "warn"
            notes.append("dirty working tree")
        if origin_ok and ahead_cnt and ahead_cnt.isdigit() and int(ahead_cnt) > 0:
            if status == "ok":
                status = "warn"
            notes.append(f"{ahead_cnt} commit(s) ahead of origin/edge")
        elif not origin_ok:
            if status == "ok":
                status = "warn"
            notes.append("no origin remote")
        db_path = mem_top / ".memory.db"
        if db_path.is_file():
            try:
                with closing(sqlite3.connect(str(db_path), timeout=5.0)) as conn:
                    qc = conn.execute("PRAGMA quick_check").fetchone()
                    cnt, turns, reviewed = conn.execute(
                        "SELECT COUNT(*), COALESCE(SUM(turns),0), COALESCE(SUM(reviewed),0) FROM files"
                    ).fetchone()
                    partial = conn.execute("SELECT count(*) FROM files WHERE reviewed>0 AND reviewed<turns").fetchone()[0]
                    ages = review_ages(mem_top,conn)
                    ratio = f"{100*reviewed/turns:.1f}%" if turns else "unknown"
                    add("review-index", "ok",
                        f"last indexed snapshot: reviewed={reviewed}, total={turns}, pending={turns - reviewed}, blocks={cnt}, partial={partial}, coverage={ratio}, {ages}")
                if qc and str(qc[0]).lower() == "ok":
                    notes.append(f"db ok ({cnt} block(s))")
                else:
                    status = "fail"
                    notes.append(f"db quick_check={qc[0] if qc else 'err'}")
            except sqlite3.Error as exc:
                if status == "ok":
                    status = "warn"
                notes.append(f"db error: {exc}")
        else:
            notes.append("db not built yet")
        sync_st = read_json_file(hook_state_dir(mem_top) / "sync-status.json")
        if sync_st:
            notes.append("last success=" + str(sync_st.get("last_success") or "unknown"))
        if sync_st and sync_st.get("ok") is False:
            if status == "ok":
                status = "warn"
            notes.append(f"last bg sync failed: {sync_st.get('detail') or 'see sync.log'}")
        sync_errs = _recent_log_errors(hook_state_dir(mem_top) / "sync.log")
        hook_errs = _recent_log_errors(hook_state_dir(mem_top) / "hook.log")
        if sync_errs:
            notes.append(f"sync.log lines={sync_errs}")
        if hook_errs:
            notes.append(f"hook.log lines={hook_errs}")
        add("memory-repo", status, ", ".join(notes))

    # Attachments repo
    att_dir = Path.home() / ".attachments"
    if att_dir.exists():
        att_top = git_toplevel(att_dir) if git_available else None
        if att_top is None:
            add("attachments-repo", "warn", f"{att_dir} exists but is not a git repository")
        else:
            ab = current_branch(att_top)
            if ab == "edge":
                add("attachments-repo", "ok", f"branch=edge ({att_top})")
            else:
                add("attachments-repo", "warn", f"expected branch 'edge', found '{ab}' ({att_top})")
    else:
        add("attachments-repo", "ok", "not configured (~/.attachments absent)")

    # CLI shim
    bin_dir = Path.home() / ".local" / "bin"
    shim = bin_dir / ("memory.cmd" if os.name == "nt" else "memory")
    path_dirs = [p.rstrip(os.sep) for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    if shim.is_symlink() or shim.exists():
        on_path = str(bin_dir).rstrip(os.sep) in path_dirs
        add("cli-shim", "ok" if on_path else "warn", f"{shim} ({'on PATH' if on_path else 'not on PATH'})")
    else:
        add("cli-shim", "warn", f"missing {shim}")

    # Harnesses
    for entry in HARNESSES:
        name, _agent, env_var, default_subdir, _shape, hook_rel, inst_rel, _events = entry
        base_dir = resolve_harness_dir(env_var, default_subdir)
        if not base_dir.is_dir():
            continue
        notes = []
        st = "ok"
        inst_path = base_dir / inst_rel
        inst_ok = inst_path.is_file() and HOOK_START in read_lf(inst_path) and HOOK_END in read_lf(inst_path)
        notes.append(f"instructions={'ok' if inst_ok else 'missing'}")
        if not inst_ok:
            st = "warn"
        if name == "Codex":
            sys_st = codex_system_hooks_state()
            user_data = read_json_file(base_dir / hook_rel) or {}
            has_user = isinstance(user_data.get("hooks"), dict) and any(
                isinstance(e, dict) and isinstance(e.get("hooks"), list) and any(is_our_handler_item(it) for it in e["hooks"])
                for ev_l in user_data["hooks"].values() if isinstance(ev_l, list) for e in ev_l
            )
            if sys_st == "current":
                notes.append("hooks=managed")
            elif sys_st == "outdated":
                notes.append("hooks=managed(outdated)")
                st = "warn"
            elif has_user:
                notes.append("hooks=user")
            else:
                notes.append("hooks=missing")
                st = "warn"
            rules_ok = (base_dir / "rules" / "memory.rules").is_file()
            notes.append(f"allowlist={'ok' if rules_ok else 'missing'}")
            if not rules_ok:
                st = "warn"
        elif name == "Claude Code":
            cdata = read_json_file(base_dir / hook_rel) or {}
            has_hooks = isinstance(cdata.get("hooks"), dict) and any(
                isinstance(e, dict) and isinstance(e.get("hooks"), list) and any(is_our_handler_item(it) for it in e["hooks"])
                for ev_l in cdata["hooks"].values() if isinstance(ev_l, list) for e in ev_l
            )
            perms = cdata.get("permissions")
            allow_list = perms.get("allow") if isinstance(perms, dict) else []
            allow_set = set(allow_list) if isinstance(allow_list, list) else set()
            expected_rules = {f"Bash(memory {c} *)" for c in ALLOWED_MEMORY_SUBCOMMANDS}
            allow_ok = expected_rules.issubset(allow_set)
            notes.append(f"hooks={'ok' if has_hooks else 'missing'}")
            notes.append(f"allowlist={'ok' if allow_ok else 'missing'}")
            if not has_hooks or not allow_ok:
                st = "warn"
        elif name == "Antigravity":
            adata = read_json_file(base_dir / hook_rel) or {}
            mf = adata.get("memory")
            has_hooks = isinstance(mf, dict) and all(k in mf for k in ("SessionStart", "PreInvocation", "Stop"))
            has_pre = isinstance(mf, dict) and "PreToolUse" in mf
            notes.append(f"hooks={'ok' if has_hooks else 'missing'}")
            notes.append(f"allowlist={'ok' if has_pre else 'missing'}")
            if not has_hooks or not has_pre:
                st = "warn"
        elif name == "OpenCode":
            pfile = base_dir / hook_rel
            has_p = pfile.is_file()
            has_perm = has_p and 'permission?.hook?.("evaluate"' in read_lf(pfile)
            notes.append(f"plugin={'ok' if has_p else 'missing'}")
            notes.append(f"allowlist={'ok' if has_perm else 'missing'}")
            if not has_p or not has_perm:
                st = "warn"
        elif name == "Pi":
            has_p = (base_dir / hook_rel).is_file()
            notes.append(f"extension={'ok' if has_p else 'missing'}")
            notes.append("allowlist=n/a (no native gate)")
            if not has_p:
                st = "warn"
        add(f"harness:{name}", st, ", ".join(notes))

    if as_json:
        print(json.dumps(checks, ensure_ascii=False, indent=2))
    else:
        glyphs = {"ok": "◉", "warn": "○", "fail": "✕"}
        for item in checks:
            print(f"  {glyphs.get(item['status'], '?')}  {item['name']}: {item['detail']}")
    return 1 if any(c["status"] == "fail" for c in checks) else 0
