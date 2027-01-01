#!/usr/bin/env bash
# Vestigia - macOS, Linux, and WSL2 Global Installer
# Run: bash <(curl -fsSL https://raw.githubusercontent.com/leonardo-saran/vestigia/main/scripts/install.sh)

set -uo pipefail

REPO_URL="https://github.com/leonardo-saran/vestigia.git"
MEMORY_DIR="$HOME/.memory"
ATTACHMENTS_DIR="$HOME/.attachments"
BIN_DIR="$HOME/.local/bin"
CODEX_DIR="${CODEX_HOME:-$HOME/.codex}"
CODEX_SYS_HOOKS="${MEMORY_CODEX_SYSTEM_HOOKS:-/etc/codex/hooks.json}"
PATH_MARKER="# Added by Vestigia installer"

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

rule()    { printf "  ${DIM}%s${RESET}\n" "---------------------------------------------"; }
phase()   { printf "\n  ${DIM}[%s]${RESET} ${BOLD}%s${RESET}\n" "$1" "$2"; }
step()    { printf "  ${DIM}›${RESET}  %s\n" "$1"; }
ok()      { printf "  ${WHITE}◉${RESET}  %s\n" "$1"; }
warn()    { printf "  ${DIM}○${RESET}  %s\n" "$1"; }
fail()    { printf "  ${BOLD}✕${RESET}  %s\n" "$1"; }

show_log_tail() {
    if [ -s "$STEP_LOG" ]; then
        printf "\n"
        tail -n 10 "$STEP_LOG" | while IFS= read -r line; do
            printf "     ${DIM}%s${RESET}\n" "$line"
        done
        printf "\n"
    fi
}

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
        show_log_tail
        exit "$rc"
    fi
}

# -- Header ------------------------------------------------------------------
printf "\n"
printf "  ${BOLD}Vestigia${RESET}\n"
printf "  ${DIM}Git-native, agent-agnostic memory framework with local FTS5 RAG${RESET}\n"
rule
printf "\n"
printf "  ${BOLD}This installer will${RESET}\n"
printf "  ${DIM}›${RESET}  Verify git, gh, Python 3.9+, and SQLite FTS5\n"
printf "  ${DIM}›${RESET}  Authenticate gh CLI if not already signed in\n"
printf "  ${DIM}›${RESET}  Create, clone, or safely upgrade private ${WHITE}<username>/memory${RESET} at ${WHITE}~/.memory${RESET} (preserving Custom rules and INDEX)\n"
printf "  ${DIM}›${RESET}  Create, clone, or safely upgrade private ${WHITE}<username>/attachments${RESET} at ${WHITE}~/.attachments${RESET} (preserving manifest.json)\n"
printf "  ${DIM}›${RESET}  Install ${WHITE}~/.local/bin/memory${RESET} and update your shell PATH\n"
printf "  ${DIM}›${RESET}  Configure native lifecycle hooks, global instruction blocks, and surgical ${WHITE}memory${RESET} CLI allowlists for detected harnesses\n"
if [ -d "$CODEX_DIR" ]; then
    printf "  ${DIM}›${RESET}  Install trusted Codex system hooks at ${WHITE}%s${RESET} (may prompt for sudo)\n" "$CODEX_SYS_HOOKS"
fi
printf "\n"
printf "  Existing rules in your harness configs and repos will not be overwritten.\n"
printf "\n"
printf "  Proceed with install? (y/N): "
read -r CONFIRM < /dev/tty
printf "\n"

if [[ ! "$CONFIRM" =~ ^[Yy]$ ]]; then
    warn "Aborted. Nothing was changed."
    printf "\n"
    exit 0
fi

rule

# -- [1/5] Prerequisites -----------------------------------------------------
phase "1/5" "Checking prerequisites"

for cmd in git gh python3; do
    if ! command -v "$cmd" >/dev/null 2>&1; then
        fail "$cmd not found. Install it and re-run this installer."
        exit 1
    fi
done

check_python() {
    python3 -c "import sys, sqlite3; assert sys.version_info >= (3, 9), 'Python 3.9+ required'; c = sqlite3.connect(':memory:'); c.execute('CREATE VIRTUAL TABLE t USING fts5(x)')"
}
spin_command "Verifying git, gh, Python 3.9+, and SQLite FTS5" check_python

GIT_NAME="$(git config --get user.name 2>/dev/null || true)"
GIT_EMAIL="$(git config --get user.email 2>/dev/null || true)"
if [ -z "$GIT_NAME" ] || [ -z "$GIT_EMAIL" ]; then
    fail "Git identity is not configured."
    step "Run: git config --global user.name \"Your Name\""
    step "Run: git config --global user.email \"you@example.com\""
    exit 1
fi
ok "Git identity configured (${GIT_NAME} <${GIT_EMAIL}>)"

# -- [2/5] GitHub Authentication ---------------------------------------------
phase "2/5" "Checking GitHub authentication"

if ! gh auth status >/dev/null 2>&1; then
    warn "GitHub CLI is not authenticated."
    step "Starting interactive login with gh auth login..."
    printf "\n"
    if ! gh auth login < /dev/tty; then
        fail "GitHub authentication cancelled or failed."
        exit 1
    fi
    printf "\n"
    if ! gh auth status >/dev/null 2>&1; then
        fail "GitHub CLI still reports unauthenticated."
        exit 1
    fi
fi

GH_USER="$(gh api user --jq .login 2>/dev/null || true)"
if [ -z "$GH_USER" ]; then
    fail "Could not resolve authenticated GitHub username."
    exit 1
fi
ok "Authenticated as ${WHITE}${GH_USER}${RESET}"
spin_command "Configuring Git credentials via gh CLI" bash -c "gh auth setup-git || true"

# -- [3/5] Fetch Framework ---------------------------------------------------
phase "3/5" "Fetching Vestigia"

FW_DIR="$TMP_DIR/vestigia"
spin_command "Cloning vestigia (shallow)" git clone --quiet --depth=1 "$REPO_URL" "$FW_DIR"

# -- [4/5] Provision ~/.memory and ~/.attachments ----------------------------
phase "4/5" "Provisioning ~/.memory and ~/.attachments"

ensure_origin_url() {
    local local_dir="$1"
    local remote_url="$2"
    if git -C "$local_dir" remote get-url origin >/dev/null 2>&1; then
        git -C "$local_dir" remote set-url origin "$remote_url" || return 1
    else
        git -C "$local_dir" remote add origin "$remote_url" || return 1
    fi
}

sync_framework_files() {
    local local_dir="$1"
    local role="$2"
    if [ "$role" = "memory" ]; then
        python3 "$FW_DIR/src/memory.py" scaffold "$local_dir" --upgrade || return 1
        local f
        for f in src README.md AGENTS.md .gitignore; do
            [ -e "$local_dir/$f" ] && git -C "$local_dir" add -A -- "$f"
        done
        if [ -n "$(git -C "$local_dir" ls-files -- scripts/memory.py)" ]; then
            git -C "$local_dir" add -A -- scripts
        fi
        if ! git -C "$local_dir" diff --cached --quiet; then
            git -C "$local_dir" commit --quiet -m "chore(memory): update memory CLI and templates" || return 1
        fi
    else
        if [ ! -f "$local_dir/README.md" ] || ! cmp -s "$FW_DIR/templates/attachments/README.md" "$local_dir/README.md"; then
            cp "$FW_DIR/templates/attachments/README.md" "$local_dir/README.md" || return 1
        fi
        if [ ! -f "$local_dir/manifest.json" ]; then
            cp "$FW_DIR/templates/attachments/manifest.json" "$local_dir/manifest.json" || return 1
        fi
        local f
        for f in README.md manifest.json; do
            [ -f "$local_dir/$f" ] && git -C "$local_dir" add -- "$f"
        done
        if ! git -C "$local_dir" diff --cached --quiet; then
            git -C "$local_dir" commit --quiet -m "chore(attachments): update attachments template" || return 1
        fi
    fi
}

scaffold_into() {
    local local_dir="$1"
    local role="$2"
    if [ "$role" = "memory" ]; then
        python3 "$FW_DIR/src/memory.py" scaffold "$local_dir" || return 1
    else
        mkdir -p "$local_dir" || return 1
        cp "$FW_DIR/templates/attachments/README.md" "$local_dir/README.md" || return 1
        cp "$FW_DIR/templates/attachments/manifest.json" "$local_dir/manifest.json" || return 1
    fi
}

setup_repo() {
    local repo_name="$1"
    local local_dir="$2"
    local role="$3"
    local remote_url="https://github.com/${GH_USER}/${repo_name}.git"

    if [ -e "$local_dir" ] && [ ! -d "$local_dir/.git" ]; then
        echo "Directory $local_dir exists and is not a git repository." >&2
        return 1
    fi

    local remote_exists=0
    if gh repo view "$GH_USER/$repo_name" >/dev/null 2>&1; then
        remote_exists=1
    fi

    # Branch A: local git repo exists
    if [ -d "$local_dir/.git" ]; then
        if [ "$remote_exists" -eq 0 ]; then
            gh repo create "$GH_USER/$repo_name" --private || return 1
            ensure_origin_url "$local_dir" "$remote_url" || return 1
            if ! git -C "$local_dir" rev-parse --verify --quiet HEAD >/dev/null; then
                scaffold_into "$local_dir" "$role" || return 1
                git -C "$local_dir" checkout --quiet -B main || return 1
                git -C "$local_dir" add -A || return 1
                git -C "$local_dir" commit --quiet -m "chore: scaffold ${repo_name}" || return 1
            fi
            if ! git -C "$local_dir" show-ref --verify --quiet refs/heads/main; then
                git -C "$local_dir" branch main HEAD || return 1
            fi
            git -C "$local_dir" push --quiet -u origin main || return 1
            if git -C "$local_dir" show-ref --verify --quiet refs/heads/edge; then
                git -C "$local_dir" checkout --quiet edge || return 1
            else
                git -C "$local_dir" checkout --quiet -b edge || return 1
            fi
            sync_framework_files "$local_dir" "$role" || return 1
            git -C "$local_dir" push --quiet -u origin edge || return 1
            return 0
        fi

        ensure_origin_url "$local_dir" "$remote_url" || return 1
        git -C "$local_dir" fetch origin --quiet --prune || return 1

        if ! git -C "$local_dir" rev-parse --verify --quiet HEAD >/dev/null; then
            if git -C "$local_dir" show-ref --verify --quiet refs/remotes/origin/edge; then
                git -C "$local_dir" checkout --quiet -B edge origin/edge || return 1
            elif git -C "$local_dir" show-ref --verify --quiet refs/remotes/origin/main; then
                git -C "$local_dir" checkout --quiet -B main origin/main || return 1
                git -C "$local_dir" checkout --quiet -b edge || return 1
                git -C "$local_dir" push --quiet -u origin edge || return 1
            else
                scaffold_into "$local_dir" "$role" || return 1
                git -C "$local_dir" checkout --quiet -B main || return 1
                git -C "$local_dir" add -A || return 1
                git -C "$local_dir" commit --quiet -m "chore: scaffold ${repo_name}" || return 1
                git -C "$local_dir" push --quiet -u origin main || return 1
                git -C "$local_dir" checkout --quiet -b edge || return 1
                git -C "$local_dir" push --quiet -u origin edge || return 1
                return 0
            fi
        fi

        if git -C "$local_dir" show-ref --verify --quiet refs/remotes/origin/edge; then
            if git -C "$local_dir" show-ref --verify --quiet refs/heads/edge; then
                git -C "$local_dir" checkout --quiet edge || return 1
            else
                git -C "$local_dir" checkout --quiet -b edge origin/edge || return 1
            fi
            git -C "$local_dir" pull --rebase --quiet origin edge || return 1
        else
            if ! git -C "$local_dir" show-ref --verify --quiet refs/remotes/origin/main; then
                if ! git -C "$local_dir" show-ref --verify --quiet refs/heads/main; then
                    git -C "$local_dir" branch main HEAD || return 1
                fi
                git -C "$local_dir" push --quiet -u origin main || return 1
            fi
            if git -C "$local_dir" show-ref --verify --quiet refs/heads/edge; then
                git -C "$local_dir" checkout --quiet edge || return 1
            else
                git -C "$local_dir" checkout --quiet -b edge || return 1
            fi
            git -C "$local_dir" push --quiet -u origin edge || return 1
        fi

        sync_framework_files "$local_dir" "$role" || return 1
        if ! git -C "$local_dir" show-ref --verify --quiet refs/remotes/origin/main; then
            if git -C "$local_dir" show-ref --verify --quiet refs/heads/main; then
                git -C "$local_dir" push --quiet -u origin main || return 1
            else
                git -C "$local_dir" push --quiet origin HEAD:refs/heads/main || return 1
            fi
        fi
        git -C "$local_dir" push --quiet -u origin edge || return 1
        return 0
    fi

    # Branch B: no local dir, remote exists
    if [ "$remote_exists" -eq 1 ]; then
        gh repo clone "$GH_USER/$repo_name" "$local_dir" -- --quiet || return 1
        ensure_origin_url "$local_dir" "$remote_url" || return 1
        if ! git -C "$local_dir" rev-parse --verify --quiet HEAD >/dev/null; then
            scaffold_into "$local_dir" "$role" || return 1
            git -C "$local_dir" checkout --quiet -B main || return 1
            git -C "$local_dir" add -A || return 1
            git -C "$local_dir" commit --quiet -m "chore: scaffold ${repo_name}" || return 1
            git -C "$local_dir" push --quiet -u origin main || return 1
            git -C "$local_dir" checkout --quiet -b edge || return 1
            git -C "$local_dir" push --quiet -u origin edge || return 1
            return 0
        fi
        if git -C "$local_dir" show-ref --verify --quiet refs/remotes/origin/edge; then
            git -C "$local_dir" checkout --quiet -B edge origin/edge || return 1
        else
            git -C "$local_dir" checkout --quiet -b edge || return 1
            git -C "$local_dir" push --quiet -u origin edge || return 1
        fi
        sync_framework_files "$local_dir" "$role" || return 1
        git -C "$local_dir" push --quiet origin edge || return 1
        return 0
    fi

    # Branch C: neither local dir nor remote exists
    scaffold_into "$local_dir" "$role" || return 1
    git -C "$local_dir" init --quiet -b main || return 1
    git -C "$local_dir" add -A || return 1
    git -C "$local_dir" commit --quiet -m "chore: scaffold ${repo_name}" || return 1
    gh repo create "$GH_USER/$repo_name" --private || return 1
    ensure_origin_url "$local_dir" "$remote_url" || return 1
    git -C "$local_dir" push --quiet -u origin main || return 1
    git -C "$local_dir" checkout --quiet -b edge || return 1
    git -C "$local_dir" push --quiet -u origin edge || return 1
    return 0
}

spin_command "Syncing ${GH_USER}/memory -> ~/.memory (edge)" setup_repo "memory" "$MEMORY_DIR" "memory"
spin_command "Syncing ${GH_USER}/attachments -> ~/.attachments (edge)" setup_repo "attachments" "$ATTACHMENTS_DIR" "attachments"

# -- [5/5] Global CLI & Harness Hooks ----------------------------------------
phase "5/5" "Installing CLI and global harness hooks"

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

USER_PY="$(command -v python3)"
if [ -d "$CODEX_DIR" ]; then
    if "$USER_PY" "$MEMORY_DIR/src/memory.py" install --codex-system-only --check --python "$USER_PY" >/dev/null 2>&1; then
        ok "Codex managed hooks already active (${CODEX_SYS_HOOKS})"
    elif is_writable_target "$CODEX_SYS_HOOKS"; then
        spin_command "Installing trusted Codex system hooks (${CODEX_SYS_HOOKS})" "$USER_PY" "$MEMORY_DIR/src/memory.py" install --codex-system-only --python "$USER_PY"
    elif command -v sudo >/dev/null 2>&1; then
        warn "Installing trusted Codex system hooks (${CODEX_SYS_HOOKS}) requires sudo"
        if [ -r /dev/tty ]; then
            sudo "$USER_PY" "$MEMORY_DIR/src/memory.py" install --codex-system-only --python "$USER_PY" < /dev/tty
            SUDO_RC=$?
        else
            sudo "$USER_PY" "$MEMORY_DIR/src/memory.py" install --codex-system-only --python "$USER_PY"
            SUDO_RC=$?
        fi
        if [ "$SUDO_RC" -eq 0 ]; then
            ok "Installed trusted Codex system hooks (${CODEX_SYS_HOOKS})"
        else
            warn "Skipped ${CODEX_SYS_HOOKS}; falling back to ~/.codex/hooks.json"
        fi
    else
        warn "sudo not found; falling back to ~/.codex/hooks.json"
    fi
fi

INSTALL_OUT="$TMP_DIR/install.out"
run_install_cli() {
    "$USER_PY" "$MEMORY_DIR/src/memory.py" install --python "$USER_PY"
}
spin_command "Installing ~/.local/bin/memory and detecting harnesses" run_install_cli
cp "$STEP_LOG" "$INSTALL_OUT" 2>/dev/null || true

ensure_path() {
    local shell_rc
    local path_line='export PATH="$HOME/.local/bin:$PATH"'
    local found_any=0
    for shell_rc in "$HOME/.zshrc" "$HOME/.bashrc" "$HOME/.profile"; do
        if [ -f "$shell_rc" ]; then
            found_any=1
            if ! grep -qF '.local/bin' "$shell_rc"; then
                printf '\n%s\n%s\n' "$PATH_MARKER" "$path_line" >> "$shell_rc"
            fi
        fi
    done
    if [ "$found_any" -eq 0 ]; then
        case "${SHELL:-}" in
            *zsh)  shell_rc="$HOME/.zshrc" ;;
            *bash) shell_rc="$HOME/.bashrc" ;;
            *)     shell_rc="$HOME/.profile" ;;
        esac
        printf '%s\n%s\n' "$PATH_MARKER" "$path_line" > "$shell_rc"
    fi
}
spin_command "Ensuring ~/.local/bin is configured in shell profiles" ensure_path

# -- Summary -----------------------------------------------------------------
printf "\n"
rule
printf "\n  ${BOLD}Vestigia is ready.${RESET}\n\n"
printf "  ${DIM}GitHub user${RESET}   %s\n" "$GH_USER"
printf "  ${DIM}Memory repo${RESET}   %s  ${DIM}(branch: edge)${RESET}\n" "$MEMORY_DIR"
printf "  ${DIM}Attachments${RESET}   %s  ${DIM}(branch: edge)${RESET}\n" "$ATTACHMENTS_DIR"
printf "  ${DIM}CLI command${RESET}   %s/memory\n" "$BIN_DIR"

HOOKED_LINES="$(grep -E '^(created|appended|updated|unchanged) \(' "$INSTALL_OUT" 2>/dev/null || true)"
if [ -n "$HOOKED_LINES" ]; then
    printf "\n  ${BOLD}Detected harnesses${RESET}\n"
    printf "%s\n" "$HOOKED_LINES" | while IFS= read -r line; do
        printf "  ${WHITE}◉${RESET}  %s\n" "$line"
    done
fi

ACTION_LINES="$(grep -E '^(action|note) \(' "$INSTALL_OUT" 2>/dev/null || true)"
if [ -n "$ACTION_LINES" ]; then
    printf "\n  ${BOLD}Action required${RESET}\n"
    printf "%s\n" "$ACTION_LINES" | while IFS= read -r line; do
        printf "  ${WHITE}!${RESET}  %s\n" "$line"
    done
fi

printf "\n  ${BOLD}Next steps${RESET}\n"
printf "  ${DIM}1.${RESET} Open a new terminal so ${WHITE}memory${RESET} is on your PATH.\n"
printf "  ${DIM}2.${RESET} Add your preferences in ${WHITE}~/.memory/AGENTS.md${RESET} (under Custom rules).\n"
printf "  ${DIM}3.${RESET} Test retrieval anytime with ${WHITE}memory query \"<keywords>\"${RESET}.\n"
printf "\n"
rule
printf "\n"
