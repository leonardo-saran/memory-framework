#!/usr/bin/env bash
# Vestigia - macOS, Linux, and WSL2 Global Uninstaller
# Run: bash <(curl -fsSL https://raw.githubusercontent.com/leonardo-saran/vestigia/main/scripts/uninstall.sh)

set -uo pipefail

MEMORY_DIR="$HOME/.memory"
BIN_DIR="$HOME/.local/bin"
CODEX_SYS_HOOKS="${MEMORY_CODEX_SYSTEM_HOOKS:-/etc/codex/hooks.json}"
PATH_MARKER="# Added by Vestigia installer"
LEGACY_PATH_MARKER="# Added by Memory Framework installer"

# -- Output ------------------------------------------------------------------
if [ -t 1 ]; then
    BOLD=$'\033[1m'
    DIM=$'\033[2m'
    RESET=$'\033[0m'
    WHITE=$'\033[1;37m'
    IS_TTY=1
else
    BOLD=''; DIM=''; RESET=''; WHITE=''
    IS_TTY=0
fi

TMP_DIR="$(mktemp -d)"
STEP_LOG="$TMP_DIR/step.log"
CURSOR_HIDDEN=0

cleanup() {
    if [ "$CURSOR_HIDDEN" -eq 1 ] && [ "$IS_TTY" -eq 1 ]; then
        printf "\033[?25h"
        CURSOR_HIDDEN=0
    fi
    rm -rf "$TMP_DIR"
}
trap cleanup EXIT INT TERM

rule() { printf "  ${DIM}%s${RESET}\n" "---------------------------------------------"; }
ok()   { printf "  ${WHITE}◉${RESET}  %s\n" "$1"; }
warn() { printf "  ${DIM}○${RESET}  %s\n" "$1"; }
fail() { printf "  ${BOLD}✕${RESET}  %s\n" "$1"; }

spin_command() {
    local message="$1"
    shift
    : > "$STEP_LOG"

    if [ "$IS_TTY" -eq 1 ]; then
        "$@" >"$STEP_LOG" 2>&1 &
        local pid=$!
        local frames=("⠋" "⠙" "⠹" "⠸" "⠼" "⠴" "⠦" "⠧" "⠇" "⠏")
        local i=0
        printf "\033[?25l"
        CURSOR_HIDDEN=1
        while kill -0 "$pid" 2>/dev/null; do
            printf "\r  ${WHITE}%s${RESET}  %s..." "${frames[$i]}" "$message"
            i=$(( (i + 1) % 10 ))
            sleep 0.08
        done
        wait "$pid"
        local rc=$?
        printf "\033[?25h"
        CURSOR_HIDDEN=0
        printf "\r\033[K"
    else
        "$@" >"$STEP_LOG" 2>&1
        local rc=$?
    fi

    if [ "$rc" -eq 0 ]; then
        ok "$message"
        return 0
    else
        fail "$message failed (exit code $rc)"
        if [ -s "$STEP_LOG" ]; then
            printf "\n"
            tail -n 10 "$STEP_LOG" | while IFS= read -r line; do
                printf "     ${DIM}%s${RESET}\n" "$line"
            done
            printf "\n"
        fi
        exit "$rc"
    fi
}

# -- Header ------------------------------------------------------------------
printf "\n"
printf "  ${BOLD}Vestigia Uninstaller${RESET}\n"
printf "  ${DIM}Removes global memory framework hooks and CLI while keeping your memory safe${RESET}\n"
rule
printf "\n"

printf "  ${BOLD}Will be removed${RESET}\n"
printf "  ${DIM}›${RESET}  %s/memory (CLI symlink)\n" "$BIN_DIR"
printf "  ${DIM}›${RESET}  Native lifecycle hooks, surgical ${WHITE}memory${RESET} CLI allowlist rules, and marked instruction blocks from detected harnesses\n"
if [ -f "$CODEX_SYS_HOOKS" ]; then
    printf "  ${DIM}›${RESET}  Managed Codex hooks in %s (may prompt for sudo)\n" "$CODEX_SYS_HOOKS"
fi
printf "  ${DIM}›${RESET}  Installer PATH lines from ~/.zshrc, ~/.bashrc, and ~/.profile\n"
printf "\n"
printf "  ${BOLD}Will be preserved${RESET}\n"
printf "  ${DIM}›${RESET}  ~/.memory (local repository and history)\n"
printf "  ${DIM}›${RESET}  ~/.attachments (local binary store)\n"
printf "  ${DIM}›${RESET}  Private GitHub repositories (<username>/memory and /attachments)\n"
printf "\n"

printf "  Proceed with uninstall? (y/N): "
read -r CONFIRM < /dev/tty
printf "\n"

if [[ ! "$CONFIRM" =~ ^[Yy]$ ]]; then
    warn "Aborted. Nothing was changed."
    printf "\n"
    exit 0
fi

rule
printf "\n"

CLI_SCRIPT="$MEMORY_DIR/src/memory.py"
if [ ! -f "$CLI_SCRIPT" ] && [ -f "$MEMORY_DIR/scripts/memory.py" ]; then
    CLI_SCRIPT="$MEMORY_DIR/scripts/memory.py"
fi

remove_hooks_and_cli() {
    if [ -f "$CLI_SCRIPT" ] && command -v python3 >/dev/null 2>&1; then
        python3 "$CLI_SCRIPT" install --uninstall
    elif [ -L "$BIN_DIR/memory" ] || [ -f "$BIN_DIR/memory" ]; then
        rm -f "$BIN_DIR/memory"
    fi
}

remove_path_lines() {
    local rc_file
    for rc_file in "$HOME/.zshrc" "$HOME/.bashrc" "$HOME/.profile"; do
        if [ -f "$rc_file" ] && (grep -qF "$PATH_MARKER" "$rc_file" || grep -qF "$LEGACY_PATH_MARKER" "$rc_file"); then
            local tmp_rc="$TMP_DIR/$(basename "$rc_file").tmp"
            awk -v marker="$PATH_MARKER" -v legacy="$LEGACY_PATH_MARKER" '
                $0 == marker || $0 == legacy { skip = 1; next }
                skip == 1 && index($0, ".local/bin") > 0 { skip = 0; next }
                { skip = 0; print }
            ' "$rc_file" > "$tmp_rc"
            mv "$tmp_rc" "$rc_file"
        fi
    done
}

is_writable_target() {
    local target="$1"
    local parent
    parent="$(dirname "$target")"
    if [ "$(id -u)" -eq 0 ]; then
        return 0
    fi
    if [ -e "$target" ]; then
        [ -w "$target" ] && return 0 || return 1
    fi
    while [ ! -e "$parent" ] && [ "$parent" != "/" ]; do
        parent="$(dirname "$parent")"
    done
    [ -w "$parent" ]
}

spin_command "Removing CLI symlink and global harness hooks" remove_hooks_and_cli

if [ -f "$CLI_SCRIPT" ] && command -v python3 >/dev/null 2>&1; then
    if ! python3 "$CLI_SCRIPT" install --codex-system-only --uninstall --check >/dev/null 2>&1; then
        if is_writable_target "$CODEX_SYS_HOOKS"; then
            spin_command "Removing managed Codex hooks (${CODEX_SYS_HOOKS})" python3 "$CLI_SCRIPT" install --codex-system-only --uninstall
        elif command -v sudo >/dev/null 2>&1; then
            warn "Removing managed Codex hooks (${CODEX_SYS_HOOKS}) requires sudo"
            if [ -r /dev/tty ]; then
                sudo python3 "$CLI_SCRIPT" install --codex-system-only --uninstall < /dev/tty
                SUDO_RC=$?
            else
                sudo python3 "$CLI_SCRIPT" install --codex-system-only --uninstall
                SUDO_RC=$?
            fi
            if [ "$SUDO_RC" -eq 0 ]; then
                ok "Removed managed Codex hooks (${CODEX_SYS_HOOKS})"
            else
                warn "Skipped ${CODEX_SYS_HOOKS}. Remove manually with: sudo python3 \"$CLI_SCRIPT\" install --codex-system-only --uninstall"
            fi
        else
            warn "sudo not found; remove managed Codex hooks from ${CODEX_SYS_HOOKS} manually"
        fi
    fi
fi

spin_command "Cleaning installer PATH entries from shell profiles" remove_path_lines

printf "\n"
rule
printf "\n  ${BOLD}Vestigia has been uninstalled.${RESET}\n"
printf "  ${DIM}Your data in ~/.memory, ~/.attachments, and GitHub was preserved.${RESET}\n\n"
