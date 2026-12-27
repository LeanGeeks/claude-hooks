#!/bin/bash
# install.sh — Interactive installer for claude-hooks.
# See docs/installer.md for the full reference (features, CLI, uninstall, seam).

set -uo pipefail
# NOTE: set -e is intentionally NOT set globally for failure isolation (29-05 §2).
# Each feature_<id>_install / _uninstall is run inside _run_feature_guarded,
# which uses a subshell with set -e so that the feature's own body stops at its
# first failure, while the outer loop treats a non-zero return as data (records
# "failed" in the manifest) and continues to the next feature.

# CLAUDE_INSTALL_SCRIPT_DIR lets the test harness point patched-script copies
# back at the real repo root so PROJECT_CONFIG and other repo-relative paths
# resolve correctly even when the script file lives in a temp directory.
SCRIPT_DIR="${CLAUDE_INSTALL_SCRIPT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
PROJECT_HOOKS_DIR="$SCRIPT_DIR/.claude/hooks"
PROJECT_BIN_DIR="$SCRIPT_DIR/.claude/bin"
PROJECT_STATUSLINE_DIR="$SCRIPT_DIR/.claude/statusline"
PROJECT_COMMANDS_DIR="$SCRIPT_DIR/.claude/commands"
PROJECT_CONFIG="$SCRIPT_DIR/.claude/settings.json"
PROJECT_RELAY_DIR="$SCRIPT_DIR/relay-server"
GLOBAL_HOOKS_DIR="$HOME/.claude/hooks"
GLOBAL_STATUSLINE_DIR="$HOME/.claude/statusline"
GLOBAL_COMMANDS_DIR="$HOME/.claude/commands"
GLOBAL_CONFIG="$HOME/.claude/settings.json"
BACKUP_DIR="$HOME/.claude/backups"
MANIFEST_FILE="$HOME/.claude/install-manifest.json"
MANIFEST_SCHEMA=1

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

log_info()  { echo -e "${GREEN}[INFO]${NC} $1"; }
log_warn()  { echo -e "${YELLOW}[WARN]${NC} $1"; }
log_error() { echo -e "${RED}[ERROR]${NC} $1"; }
log_step()  { echo -e "${BLUE}[STEP]${NC} $1"; }

# =============================================================================
# Housekeeping functions (always run, never a toggle)
# =============================================================================

# Rotate hook debug/error logs in ~/.claude/. Each install ships a new version,
# which is a natural rotation point. For every known log that exists and exceeds
# a small size threshold, gzip it into "<name>.<UTC-timestamp>.gz" (so the live
# log starts fresh next run), then prune all but the most recent N archives per
# base name. Tiny logs are left untouched so they aren't churned every run.
rotate_hook_logs() {
    local claude_dir="$HOME/.claude"
    local keep=5                 # archives to retain per base log name
    local min_bytes=$((1024 * 1024))  # only rotate logs larger than 1 MB
    local stamp
    stamp="$(date -u +%Y%m%dT%H%M%SZ)"

    # Base log names this project writes. reply_injector*.log is expanded via glob.
    local logs=(
        bash_hook_debug.log
        permission_request_debug.log
        permission_state_debug.log
        posttool_debug.log
        notification_hook_debug.log
        permission_telegram_errors.log
        telegram_daemon.log
    )
    # Include any reply_injector*.log files present.
    local rij
    for rij in "$claude_dir"/reply_injector*.log; do
        [[ -e "$rij" ]] && logs+=("$(basename "$rij")")
    done

    local name path size archives count old
    for name in "${logs[@]}"; do
        path="$claude_dir/$name"
        [[ -f "$path" ]] || continue
        size=$(wc -c < "$path" 2>/dev/null || echo 0)
        if [[ "$size" -le "$min_bytes" ]]; then
            continue
        fi

        if gzip -c "$path" > "$path.$stamp.gz" 2>/dev/null; then
            : > "$path"
            log_info "Rotated log: $name → $name.$stamp.gz ($(( size / 1024 )) KB)"
        else
            log_warn "Could not rotate log: $name"
            rm -f "$path.$stamp.gz"
            continue
        fi

        archives=()
        while IFS= read -r old; do
            [[ -n "$old" ]] && archives+=("$old")
        done < <(ls -1t "$path".*.gz 2>/dev/null)
        count=${#archives[@]}
        if [[ "$count" -gt "$keep" ]]; then
            for old in "${archives[@]:$keep}"; do
                rm -f "$old"
                log_info "  Pruned old archive: $(basename "$old")"
            done
        fi
    done
}

# =============================================================================
# §1. FEATURE REGISTRY
# =============================================================================
# Presentation order. Also the execution order (dependencies come first).
FEATURES=(
    statusline
    permission-hooks
    telegram
    profiles
    amux
    keep-awake
    permissions-allowlist
    context-mcp
    claude-history
    limits
    questions
    daily-review
    epic-driver
)

# Full list of hook .py modules this project installs (brd constraint 2.1).
# Must match MODULE_OWNERS keys exactly — asserted at startup (§2).
REQUIRED_HOOKS=(
    "pretool_hook.py"
    "bash_command_parser.py"
    "settings_loader.py"
    "notification_hook.py"
    "permission_request_hook.py"
    "permission_state_store.py"
    "session_yolo_store.py"
    "settings_writer.py"
    "project_key.py"
    "telegram_permission_router.py"
    "posttool_hook.py"
    "reply_injector.py"
    "amux_spawn_lib.py"
    "spawn_producer_hook.py"
    "keep_awake_hook.py"
    "timers_hook.py"
    "codex_event_reducer.py"
    "claude_event_reducer.py"
    "lifecycle_events.py"
    "roles_config.py"
    "questions_store.py"
    "questions_git.py"
    "questions_ops.py"
    "questions_listen_lib.py"
    "limits_lib.py"
    "limits_report.py"
    "epic_driver_lib.py"
)

# ---------------------------------------------------------------------------
# Feature: statusline
# ---------------------------------------------------------------------------
feature_statusline_title()      { echo "Statusline (+ per-subagent rows mod)"; }
feature_statusline_writes()     { echo ""; }
feature_statusline_default()    { echo "install"; }
feature_statusline_requires()   { echo ""; }
feature_statusline_modules()    { echo "timers_hook.py"; }
feature_statusline_suboptions() { echo ""; }

feature_statusline_probe() {
    # Artifact AND wiring: statusline.py on disk AND settings.json references it.
    # Every check must be able to fail the probe (|| return 1): a bash function
    # returns only the last command's status, and set -e is intentionally off.
    [[ -f "$GLOBAL_STATUSLINE_DIR/statusline.py" ]] || return 1
    [[ -f "$GLOBAL_CONFIG" ]] || return 1
    jq -e --arg dir "$GLOBAL_STATUSLINE_DIR" \
        '.statusLine.command? // "" | contains($dir)' \
        "$GLOBAL_CONFIG" >/dev/null 2>&1 || return 1
    # Task 59: the timers mirror hook must be on disk and wired too, so an
    # existing install shows as needing the update.
    [[ -f "$GLOBAL_HOOKS_DIR/timers_hook.py" ]] || return 1
    jq -e --arg script "$GLOBAL_HOOKS_DIR/timers_hook.py" \
        '.hooks.PostToolUse // [] | any(.[]; .hooks // [] | any(.[]; .command // "" | contains($script)))' \
        "$GLOBAL_CONFIG" >/dev/null 2>&1 || return 1
}

feature_statusline_install() {
    # Status line installation (from the pre-epic script's STEP 2)
    log_step "Installing: $(feature_statusline_title)"

    if [[ ! -d "$PROJECT_STATUSLINE_DIR" ]]; then
        log_warn "Project statusline directory not found: $PROJECT_STATUSLINE_DIR"
        log_warn "Skipping statusline installation..."
        return 0
    fi

    local statusline_script="$PROJECT_STATUSLINE_DIR/statusline.py"
    if [[ ! -f "$statusline_script" ]]; then
        log_warn "statusline.py not found in $PROJECT_STATUSLINE_DIR"
        log_warn "Skipping statusline installation..."
        return 0
    fi

    mkdir -p "$GLOBAL_STATUSLINE_DIR"
    cp "$statusline_script" "$GLOBAL_STATUSLINE_DIR/statusline.py"
    chmod +x "$GLOBAL_STATUSLINE_DIR/statusline.py"
    log_info "Installed: statusline.py → $GLOBAL_STATUSLINE_DIR/statusline.py"
    STATUSLINE_INSTALLED=true

    # The per-subagent rows are now the agent-rows mod (installed by
    # _claude_plugin_step after the settings write). The old script and the
    # subagentStatusLine key are retired: remove what earlier installs left.
    if [[ -e "$GLOBAL_STATUSLINE_DIR/subagent.py" ]]; then
        rm -f "$GLOBAL_STATUSLINE_DIR/subagent.py"
        log_info "Removed retired subagent.py from $GLOBAL_STATUSLINE_DIR"
    fi

    # Pricing config
    local pricing_default="$PROJECT_STATUSLINE_DIR/pricing.default.json"
    if [[ -f "$pricing_default" ]]; then
        cp "$pricing_default" "$GLOBAL_STATUSLINE_DIR/pricing.default.json"
        log_info "Installed: pricing.default.json → $GLOBAL_STATUSLINE_DIR/pricing.default.json"
    else
        log_warn "pricing.default.json not found — API cost will render as 'cost ?'"
    fi

    # Task 59: the timers mirror hook (pending CronCreate jobs + /loop wakeup
    # in the status line). Same guarded-command pattern as keep-awake, so a
    # session still running the hooks it started with doesn't fail its tool
    # calls after an uninstall removed the script.
    _install_modules "$(feature_statusline_modules)" || return 0
    mkdir -p "$HOME/.claude/timers"
    HOOKS_JSON=$(echo "$HOOKS_JSON" | jq \
        --arg th "$GLOBAL_HOOKS_DIR/timers_hook.py" \
        'def entry(m): {matcher: m, hooks: [{type: "command",
                            command: ("[ -f " + $th + " ] || exit 0; python3 " + $th)}]};
         . + {
            PostToolUse: ((.PostToolUse // []) + [entry("CronCreate|CronDelete|CronList|ScheduleWakeup")]),
            SessionStart: ((.SessionStart // []) + [entry("*")]),
            SessionEnd:   ((.SessionEnd // [])   + [entry("*")])
         }')
    log_info "timers hooks wired (PostToolUse[Cron*|ScheduleWakeup], SessionStart, SessionEnd)"

    # Slash commands (/yolo, /yolo-off) — logically belong with permission-hooks
    # but currently live in this step (behaviour-neutral for 29-02; will move in a
    # later task if needed).
    if [[ -d "$PROJECT_COMMANDS_DIR" ]]; then
        mkdir -p "$GLOBAL_COMMANDS_DIR"
        shopt -s nullglob
        for cmd in "$PROJECT_COMMANDS_DIR"/*.md; do
            cp "$cmd" "$GLOBAL_COMMANDS_DIR/"
            log_info "Installed: $(basename "$cmd") → $GLOBAL_COMMANDS_DIR/$(basename "$cmd")"
            COMMANDS_INSTALLED=true
        done
        shopt -u nullglob
    fi

    # Contribute to settings
    if [[ "$STATUSLINE_INSTALLED" == true ]]; then
        HOOKS_JSON_SETTINGS_STATUSLINE=true
    fi
}

feature_statusline_uninstall() {
    log_step "Uninstalling: $(feature_statusline_title)"

    # Remove artifacts
    rm -f "$GLOBAL_STATUSLINE_DIR/statusline.py"
    rm -f "$GLOBAL_STATUSLINE_DIR/subagent.py"   # retired; old installs may still have it
    rm -f "$GLOBAL_STATUSLINE_DIR/pricing.default.json"
    rmdir "$GLOBAL_STATUSLINE_DIR" 2>/dev/null || true
    log_info "Removed statusline files from $GLOBAL_STATUSLINE_DIR"

    # Task 59: drop the timers hook entries (by script path) and the mirror
    # store. The module itself goes through the refcounted removal below.
    UNINSTALL_HOOK_SCRIPTS+=" timers_hook.py"
    rm -f "$HOME"/.claude/timers/*.json "$HOME"/.claude/timers/.lock 2>/dev/null || true
    rmdir "$HOME/.claude/timers" 2>/dev/null || true
    log_info "Removed timers mirror store"

    # Remove slash commands
    if [[ -d "$GLOBAL_COMMANDS_DIR" ]]; then
        shopt -s nullglob
        for cmd in "$GLOBAL_COMMANDS_DIR"/*.md; do
            rm -f "$cmd"
            log_info "Removed: $(basename "$cmd") from $GLOBAL_COMMANDS_DIR"
        done
        shopt -u nullglob
        rmdir "$GLOBAL_COMMANDS_DIR" 2>/dev/null || true
    fi

    # Settings keys removed by _remove_hooks_for_feature (statusLine, subagentStatusLine)
    # (subagentStatusLine stays listed so installs from before the mod are cleaned too.)
    UNINSTALL_SETTINGS_KEYS+=" statusLine subagentStatusLine"
    log_info "Statusline uninstalled (the Claude Code mods are removed after the settings write)"
}

# ---------------------------------------------------------------------------
# Feature: permission-hooks
# ---------------------------------------------------------------------------
feature_permission_hooks_title()      { echo "Permission hooks (bash guard, approvals, /yolo)"; }
feature_permission_hooks_writes()     { echo ""; }
feature_permission_hooks_default()    { echo "install"; }
feature_permission_hooks_requires()   { echo ""; }
feature_permission_hooks_modules()    {
    echo "pretool_hook.py bash_command_parser.py settings_loader.py permission_request_hook.py session_yolo_store.py permission_state_store.py project_key.py"
}
feature_permission_hooks_suboptions() { echo ""; }

feature_permission_hooks_probe() {
    # Artifact AND wiring
    [[ -f "$GLOBAL_HOOKS_DIR/pretool_hook.py" ]] || return 1
    [[ -f "$GLOBAL_CONFIG" ]] || return 1
    jq -e --arg dir "$GLOBAL_HOOKS_DIR" \
        '.hooks.PreToolUse // [] | any(.[]; .hooks // [] | any(.[]; .command // "" | contains($dir)))' \
        "$GLOBAL_CONFIG" >/dev/null 2>&1
}

feature_permission_hooks_install() {
    log_step "Installing: $(feature_permission_hooks_title)"
    _install_modules "$(feature_permission_hooks_modules)" || return 0

    # Build PreToolUse and PermissionRequest hook config
    HOOKS_JSON=$(echo "$HOOKS_JSON" | jq \
        --arg pretool_path "$GLOBAL_HOOKS_DIR/pretool_hook.py" \
        --arg permission_path "$GLOBAL_HOOKS_DIR/permission_request_hook.py" \
        '. + {
            PreToolUse: [{
                matcher: "Bash|Monitor",
                hooks: [{
                    type: "command",
                    command: ("python3 " + $pretool_path)
                }]
            }],
            PermissionRequest: [{
                matcher: "*",
                hooks: [{
                    type: "command",
                    command: ("CLAUDE_HOOK_DEBUG=1 python3 " + $permission_path),
                    timeout: 43200
                }]
            }]
        }')

    HOOKS_INSTALLED=true
    log_info "Permission hooks wired (PreToolUse, PermissionRequest)"
}

feature_permission_hooks_uninstall() {
    log_step "Uninstalling: $(feature_permission_hooks_title)"

    # Hook entries running these scripts are removed by _apply_uninstall_to_settings
    UNINSTALL_HOOK_SCRIPTS+=" pretool_hook.py permission_request_hook.py"

    # Modules removed by refcounted removal in the executor
    log_info "Permission hooks uninstalled"
}

# ---------------------------------------------------------------------------
# Feature: telegram
# ---------------------------------------------------------------------------
feature_telegram_title()      { echo "Telegram integration"; }
feature_telegram_writes()     { echo "python user-site .pth, ~/.local/bin/claude-roles"; }
feature_telegram_default()    { echo "install"; }
feature_telegram_requires()   { echo "permission-hooks"; }
feature_telegram_modules()    {
    # amux_spawn_lib.py is shared with the amux/profiles features, but
    # notification_hook.py imports it unconditionally (lib.read_handle), so
    # telegram must ship it too or the Notification hook cannot import.
    echo "bash_command_parser.py settings_loader.py permission_state_store.py project_key.py telegram_permission_router.py posttool_hook.py notification_hook.py reply_injector.py settings_writer.py roles_config.py amux_spawn_lib.py"
}
feature_telegram_suboptions() { echo ""; }

feature_telegram_probe() {
    # Artifact AND wiring: telegram_permission_router.py AND hooks.PostToolUse
    [[ -f "$GLOBAL_HOOKS_DIR/telegram_permission_router.py" ]] || return 1
    [[ -f "$GLOBAL_CONFIG" ]] || return 1
    jq -e --arg dir "$GLOBAL_HOOKS_DIR" \
        '.hooks.PostToolUse // [] | any(.[]; .hooks // [] | any(.[]; .command // "" | contains($dir)))' \
        "$GLOBAL_CONFIG" >/dev/null 2>&1
}

feature_telegram_install() {
    log_step "Installing: $(feature_telegram_title)"
    _install_modules "$(feature_telegram_modules)" || return 0

    # .pth file so relay_server is importable by the hooks
    if [[ -f "$PROJECT_RELAY_DIR/relay_server/__init__.py" ]]; then
        local user_site
        user_site="$(python3 -m site --user-site 2>/dev/null)"
        if [[ -n "$user_site" ]]; then
            mkdir -p "$user_site"
            echo "$PROJECT_RELAY_DIR" > "$user_site/claude-relay-server.pth"
            log_info "  Linked relay_server via $user_site/claude-relay-server.pth"
        else
            log_warn "  Could not determine user site-packages; Telegram relay hooks may not import relay_server"
        fi
        # Warn early if httpx is absent
        if ! python3 -c "import httpx" 2>/dev/null; then
            log_warn "  Python 'httpx' not available for system python3 — Telegram relay will stay disabled."
            log_warn "  Install it with: sudo apt install python3-httpx"
        fi
    fi

    # claude-roles diagnostic tool
    local claude_shell_dir="$HOME/.claude/shell"
    local user_bin_dir="$HOME/.local/bin"
    local claude_roles_src="$SCRIPT_DIR/shell/claude-roles"
    if [[ -f "$claude_roles_src" ]]; then
        mkdir -p "$claude_shell_dir"
        cp "$claude_roles_src" "$claude_shell_dir/claude-roles"
        chmod +x "$claude_shell_dir/claude-roles"
        log_info "Installed: claude-roles → $claude_shell_dir/claude-roles"
        if [[ -d "$user_bin_dir" ]]; then
            case ":$PATH:" in
                *":$user_bin_dir:"*)
                    ext_symlink_add "$claude_shell_dir/claude-roles" "$user_bin_dir/claude-roles"
                    log_info "  Symlinked: $user_bin_dir/claude-roles -> $claude_shell_dir/claude-roles"
                    ;;
            esac
        fi
        CLAUDE_ROLES_INSTALLED=true
    else
        log_warn "claude-roles not found at $claude_roles_src — skipping"
    fi

    # permissions MCP server in ~/.claude.json — collapsed into the shared helper
    local permissions_mcp_script="$SCRIPT_DIR/permissions-mcp/server.py"
    if [[ -f "$permissions_mcp_script" ]]; then
        if _register_mcp_server "permissions" "$permissions_mcp_script" \
                "{\"CLAUDE_HOOKS_REPO\": \"$SCRIPT_DIR\"}"; then
            PERMISSIONS_MCP_INSTALLED=true
        fi
    fi

    # Build PostToolUse and Notification[idle_prompt] hook config.
    # telegram owns PostToolUse and Notification[idle_prompt] only.
    # Notification[permission_prompt] is owned by amux (architecture §7.1).
    # Append form (same as amux/keep-awake/statusline): telegram runs after
    # statusline in registry order, and a replace here would discard the
    # timers PostToolUse entries statusline wired (task 59 live defect).
    HOOKS_JSON=$(echo "$HOOKS_JSON" | jq \
        --arg posttool_path "$GLOBAL_HOOKS_DIR/posttool_hook.py" \
        --arg notification_path "$GLOBAL_HOOKS_DIR/notification_hook.py" \
        '. + {
            PostToolUse: ((.PostToolUse // []) + [{
                matcher: "*",
                hooks: [{
                    type: "command",
                    command: ("python3 " + $posttool_path)
                }]
            }]),
            Notification: ((.Notification // []) + [
                {
                    matcher: "idle_prompt",
                    hooks: [{
                        type: "command",
                        # CLAUDE_HOOK_DEBUG=1 mirrors PermissionRequest: it logs the
                        # idle-notification path AND propagates (via inherited env)
                        # to the detached reply_injector.py it spawns, so the
                        # reply-from-Telegram chain is observable end-to-end.
                        command: ("CLAUDE_HOOK_DEBUG=1 python3 " + $notification_path)
                    }]
                }
            ])
        }')

    log_info "Telegram hooks wired (PostToolUse, Notification[idle_prompt])"
}

feature_telegram_uninstall() {
    log_step "Uninstalling: $(feature_telegram_title)"

    # Remove .pth file
    local user_site
    user_site="$(python3 -m site --user-site 2>/dev/null || true)"
    if [[ -n "$user_site" && -f "$user_site/claude-relay-server.pth" ]]; then
        rm -f "$user_site/claude-relay-server.pth"
        log_info "Removed relay_server .pth from $user_site"
    fi

    # Remove claude-roles
    local claude_shell_dir="$HOME/.claude/shell"
    local user_bin_dir="$HOME/.local/bin"
    rm -f "$claude_shell_dir/claude-roles"
    ext_symlink_remove "$user_bin_dir/claude-roles"

    # De-register permissions MCP server
    _deregister_mcp_server "permissions"

    # Hook entries (PostToolUse, Notification[idle_prompt]) removed by script
    UNINSTALL_HOOK_SCRIPTS+=" posttool_hook.py notification_hook.py"

    # Modules removed by refcounted removal in the executor
    log_info "Telegram uninstalled"
}

# ---------------------------------------------------------------------------
# Feature: profiles
# ---------------------------------------------------------------------------
feature_profiles_title()      { echo "Model profiles"; }
feature_profiles_writes()     { echo ""; }
feature_profiles_default()    { echo "install"; }
feature_profiles_requires()   { echo ""; }
feature_profiles_modules()    { echo "amux_spawn_lib.py"; }
feature_profiles_suboptions() { echo "profiles-autosource"; }

feature_profiles_probe() {
    # Artifact: claude-profiles.bash installed (no settings wiring for profiles)
    [[ -f "$HOME/.claude/shell/claude-profiles.bash" ]]
}

feature_profiles_install() {
    # Lifted from STEP 3a and part of STEP 3b
    log_step "Installing: $(feature_profiles_title)"
    _install_modules "$(feature_profiles_modules)" || true  # modules are shared, non-fatal if missing

    # profiles.toml — never overwrite, mode 600
    local profiles_src="$SCRIPT_DIR/shell/profiles.example.toml"
    local profiles_dest="$HOME/.claude/profiles.toml"
    if [[ -f "$profiles_dest" ]]; then
        log_info "profiles.toml already present — skipping (never overwrite user config)"
        log_info "  $profiles_dest"
    elif [[ -f "$profiles_src" ]]; then
        mkdir -p "$(dirname "$profiles_dest")"
        cp "$profiles_src" "$profiles_dest"
        chmod 600 "$profiles_dest"
        log_info "Installed: profiles.example.toml → $profiles_dest"
        PROFILES_INSTALLED=true
    else
        log_warn "profiles.example.toml not found at $profiles_src — skipping"
    fi

    if [[ -f "$profiles_dest" ]]; then
        log_info "Edit ~/.claude/profiles.toml with your model tokens."
    fi

    # Shell snippet: claude-profiles.bash
    local profiles_snippet_src="$SCRIPT_DIR/shell/claude-profiles.bash"
    local claude_shell_dir="$HOME/.claude/shell"
    mkdir -p "$claude_shell_dir"
    if [[ -f "$profiles_snippet_src" ]]; then
        cp "$profiles_snippet_src" "$claude_shell_dir/claude-profiles.bash"
        chmod 644 "$claude_shell_dir/claude-profiles.bash"
        log_info "Installed shell snippet: claude-profiles.bash → $claude_shell_dir/claude-profiles.bash"
        SNIPPET_INSTALLED=true
    else
        log_warn "Shell snippet not found at $profiles_snippet_src — skipping"
    fi

    # Sub-toggle: profiles-autosource (29-06 §1 / brd D16)
    # Apply the ~/.bashrc line when the sub-toggle is enabled in the plan.
    if [[ "${FEATURE_SUBOPTION_STATES[profiles-autosource]:-false}" == "true" ]]; then
        ext_bashrc_add "profiles-autosource" \
            "source \"$HOME/.claude/shell/claude-profiles.bash\""
        log_info "profiles-autosource: added source line to ~/.bashrc"
    fi
}

feature_profiles_uninstall() {
    log_step "Uninstalling: $(feature_profiles_title)"

    # Remove shell snippet (never remove profiles.toml — invariant 10)
    local claude_shell_dir="$HOME/.claude/shell"
    rm -f "$claude_shell_dir/claude-profiles.bash"
    log_info "Removed: claude-profiles.bash (profiles.toml preserved — user data)"

    # Remove profiles-autosource bashrc line if present
    ext_bashrc_remove "profiles-autosource"

    # Modules removed by refcounted removal in the executor
    log_info "Profiles uninstalled"
}

# Sub-toggle probe: profiles-autosource
feature_profiles_autosource_probe() {
    local marker="# claude-hooks:profiles-autosource"
    [[ -f "$HOME/.bashrc" ]] && grep -Fxq "$marker" "$HOME/.bashrc" 2>/dev/null
}

# ---------------------------------------------------------------------------
# Feature: amux
# ---------------------------------------------------------------------------
feature_amux_title()      { echo "amux integration"; }
feature_amux_writes()     { echo "/usr/local/bin/amux (sudo), ~/.tmux.conf, ~/.local/bin/amux-spawn, bash-completion dir, 2 systemd unit files (claude-amux-gc)"; }
feature_amux_default()    { echo "install"; }
feature_amux_requires()   { echo "profiles"; }
feature_amux_modules()    {
    echo "permission_state_store.py amux_spawn_lib.py lifecycle_events.py claude_event_reducer.py codex_event_reducer.py spawn_producer_hook.py"
}
feature_amux_suboptions() { echo "amux-autowrap amux-gc"; }

feature_amux_probe() {
    # Artifact AND wiring: amux-spawn on PATH AND hooks.Stop runs our producer
    # (script-specific: keep-awake also owns a Stop entry in GLOBAL_HOOKS_DIR)
    [[ -f "$HOME/.local/bin/amux-spawn" ]] || return 1
    [[ -f "$GLOBAL_CONFIG" ]] || return 1
    jq -e --arg script "$GLOBAL_HOOKS_DIR/spawn_producer_hook.py" \
        '.hooks.Stop // [] | any(.[]; .hooks // [] | any(.[]; .command // "" | contains($script)))' \
        "$GLOBAL_CONFIG" >/dev/null 2>&1
}

feature_amux_install() {
    # Lifted from STEP 3, STEP 3b, STEP 3c
    log_step "Installing: $(feature_amux_title)"
    _install_modules "$(feature_amux_modules)" || true

    local user_bin_dir="$HOME/.local/bin"

    # amux-spawn launcher
    if [[ ! -f "$PROJECT_BIN_DIR/amux-spawn" ]]; then
        log_warn "amux-spawn not found at $PROJECT_BIN_DIR/amux-spawn — skipping launcher install"
    else
        mkdir -p "$user_bin_dir"
        cp "$PROJECT_BIN_DIR/amux-spawn" "$user_bin_dir/amux-spawn"
        chmod +x "$user_bin_dir/amux-spawn"
        log_info "Installed: amux-spawn → $user_bin_dir/amux-spawn"
        AMUX_SPAWN_INSTALLED=true

        # Sanity import check
        if [[ "$HOOKS_INSTALLED" == true ]]; then
            local _import_err
            if _import_err="$(python3 -c "import sys; sys.path.insert(0, '$GLOBAL_HOOKS_DIR'); import amux_spawn_lib, codex_event_reducer" 2>&1)"; then
                log_info "  amux_spawn_lib + codex_event_reducer importable from $GLOBAL_HOOKS_DIR"
            else
                log_warn "  amux_spawn_lib / codex_event_reducer not importable — amux-spawn will fail:"
                log_warn "    $(printf '%s' "$_import_err" | tail -n 1)"
            fi
        fi

        # Codex provider probe
        local amux_resolved
        amux_resolved="$(command -v amux 2>/dev/null || true)"
        AMUX_CODEX_STATUS="unknown (amux not on PATH)"
        if [[ -n "$amux_resolved" ]]; then
            if grep -q -- "__codex-run" "$amux_resolved" 2>/dev/null; then
                log_info "  amux at $amux_resolved carries the Codex provider surface (epic 20)"
                AMUX_CODEX_STATUS="capable ($amux_resolved)"
            else
                log_warn "  amux at $amux_resolved predates the Codex provider (epic 20)."
                log_warn "    Codex workers will fail until amux is updated: ./install-amux.sh"
                AMUX_CODEX_STATUS="STALE ($amux_resolved lacks the Codex provider)"
            fi
        fi

        case ":$PATH:" in
            *":$user_bin_dir:"*) ;;
            *) log_warn "  $user_bin_dir is not on your PATH. Add it, e.g.: export PATH=\"\$HOME/.local/bin:\$PATH\"" ;;
        esac
    fi

    # Bash completion
    local completion_src="$SCRIPT_DIR/shell/amux-spawn-completion.bash"
    local user_completions_dir="$HOME/.local/share/bash-completion/completions"
    if [[ -f "$completion_src" ]]; then
        mkdir -p "$user_completions_dir"
        cp "$completion_src" "$user_completions_dir/amux-spawn"
        chmod 644 "$user_completions_dir/amux-spawn"
        log_info "Installed completion: amux-spawn → $user_completions_dir/amux-spawn"
        COMPLETION_INSTALLED=true
    else
        log_warn "Completion script not found at $completion_src — skipping"
    fi

    # amux-spawn.bash shell snippet
    local amux_snippet_src="$SCRIPT_DIR/shell/amux-spawn.bash"
    local claude_shell_dir="$HOME/.claude/shell"
    mkdir -p "$claude_shell_dir"
    if [[ -f "$amux_snippet_src" ]]; then
        cp "$amux_snippet_src" "$claude_shell_dir/amux-spawn.bash"
        chmod 644 "$claude_shell_dir/amux-spawn.bash"
        log_info "Installed shell snippet: amux-spawn.bash → $claude_shell_dir/amux-spawn.bash"
        SNIPPET_INSTALLED=true
    else
        log_warn "Shell snippet not found at $amux_snippet_src — skipping"
    fi

    # Print opt-in instructions (not applied automatically)
    if [[ "$SNIPPET_INSTALLED" == true ]]; then
        echo ""
        echo "  ┌─────────────────────────────────────────────────────────────────────┐"
        echo "  │  Shell integration opt-in — choose ONE:                            │"
        echo "  │                                                                     │"
        echo "  │  Profiles only (model aliases, no amux/Telegram):                  │"
        echo "  │    source $claude_shell_dir/claude-profiles.bash"
        echo "  │                                                                     │"
        echo "  │  Profiles + amux-spawn (session tracking, Telegram notifications): │"
        echo "  │    source $claude_shell_dir/amux-spawn.bash"
        echo "  │                                                                     │"
        echo "  │  Do NOT source both — amux-spawn.bash sources profiles internally. │"
        echo "  └─────────────────────────────────────────────────────────────────────┘"
        echo ""
        echo "  ┌─────────────────────────────────────────────────────────────────────┐"
        echo "  │  Migrating from claude.bashrc env functions to profiles.toml:       │"
        echo "  │                                                                     │"
        echo "  │  1. Copy tokens from claude_*_env() into [vars] in profiles.toml.  │"
        echo "  │  2. Translate each claude_*_env() into a [profile.*] section.       │"
        echo "  │  3. Move shared env vars (timeouts, PATs) into [all-profiles].      │"
        echo "  │  4. Remove the old wrapper functions from claude.bashrc.             │"
        echo "  │  5. Keep non-Claude env vars (TaskMaster, Milvus, etc.) in          │"
        echo "  │     claude.bashrc.                                                   │"
        echo "  └─────────────────────────────────────────────────────────────────────┘"
        echo ""
    fi

    # Sub-toggle: amux-autowrap (29-06 §1 / brd D16)
    # Apply the ~/.bashrc line when the sub-toggle is enabled in the plan.
    if [[ "${FEATURE_SUBOPTION_STATES[amux-autowrap]:-false}" == "true" ]]; then
        ext_bashrc_add "amux-autowrap" \
            "source \"$HOME/.claude/shell/amux-spawn.bash\""
        log_info "amux-autowrap: added source line to ~/.bashrc"
    fi

    # tmux options (focus-events, tab title)
    _install_tmux_options
    AMUX_CODEX_STATUS="${AMUX_CODEX_STATUS:-not probed}"

    # Task 58 D: the gc timer units + the amux-gc sub-toggle (enabled by default).
    _install_amux_gc_units

    # Build amux hooks: Notification[permission_prompt], UserPromptSubmit, Stop,
    # SubagentStop, SessionEnd (architecture §7.1). Every array is appended to,
    # never replaced: keep-awake shares UserPromptSubmit/Stop/SessionEnd/
    # Notification, and telegram shares Notification. Ownership is per script.
    if [[ "$AMUX_SPAWN_INSTALLED" == true ]]; then
        HOOKS_JSON=$(echo "$HOOKS_JSON" | jq \
            --arg producer_path "$GLOBAL_HOOKS_DIR/spawn_producer_hook.py" \
            '. + {
                Notification: ((.Notification // []) + [{
                    matcher: "permission_prompt",
                    hooks: [{
                        type: "command",
                        # Epic-10 producer: sets permission_pending on tracked session handles.
                        # No-op for plain/human sessions and other repos.
                        command: ("python3 " + $producer_path + " --event Notification")
                    }]
                }]),
                UserPromptSubmit: ((.UserPromptSubmit // []) + [{
                    matcher: "*",
                    hooks: [{
                        type: "command",
                        command: ("python3 " + $producer_path + " --event UserPromptSubmit")
                    }]
                }]),
                Stop: ((.Stop // []) + [{
                    matcher: "*",
                    hooks: [{
                        type: "command",
                        command: ("python3 " + $producer_path + " --event Stop")
                    }]
                }]),
                SubagentStop: ((.SubagentStop // []) + [{
                    matcher: "*",
                    hooks: [{
                        type: "command",
                        command: ("python3 " + $producer_path + " --event SubagentStop")
                    }]
                }]),
                SessionEnd: ((.SessionEnd // []) + [{
                    matcher: "*",
                    hooks: [{
                        type: "command",
                        command: ("python3 " + $producer_path + " --event SessionEnd")
                    }]
                }])
            }')
        log_info "amux hooks wired (Notification[permission_prompt], UserPromptSubmit, Stop, SubagentStop, SessionEnd)"
    fi
}

feature_amux_uninstall() {
    log_step "Uninstalling: $(feature_amux_title)"

    local user_bin_dir="$HOME/.local/bin"

    # Remove amux-spawn launcher (never remove /usr/local/bin/amux — invariant 10)
    rm -f "$user_bin_dir/amux-spawn"
    log_info "Removed: amux-spawn (note: /usr/local/bin/amux is preserved)"

    # Remove bash completion
    local user_completions_dir="$HOME/.local/share/bash-completion/completions"
    rm -f "$user_completions_dir/amux-spawn"

    # Remove amux-spawn.bash shell snippet
    local claude_shell_dir="$HOME/.claude/shell"
    rm -f "$claude_shell_dir/amux-spawn.bash"

    # Remove amux-autowrap bashrc line if present
    ext_bashrc_remove "amux-autowrap"

    # Disable and remove the gc timer units (task 58 D)
    local systemd_user_dir="$HOME/.config/systemd/user"
    for unit in claude-amux-gc.timer claude-amux-gc.service; do
        ext_systemd_disable "$unit"
        rm -f "$systemd_user_dir/$unit"
    done
    ext_systemd_daemon_reload

    # Remove tmux options
    ext_tmux_remove

    # Hook entries (Notification[permission_prompt], UserPromptSubmit, Stop,
    # SubagentStop, SessionEnd) removed by script — keep-awake's entries on the
    # same events survive.
    UNINSTALL_HOOK_SCRIPTS+=" spawn_producer_hook.py"

    # Modules removed by refcounted removal in the executor
    log_info "amux uninstalled"
}

# Sub-toggle probe: amux-autowrap
feature_amux_autowrap_probe() {
    local marker="# claude-hooks:amux-autowrap"
    [[ -f "$HOME/.bashrc" ]] && grep -Fxq "$marker" "$HOME/.bashrc" 2>/dev/null
}

# Sub-toggle probe: amux-gc (task 58 D) — the timer's enabled state, like questions-listen.
feature_amux_gc_probe() {
    ext_systemd_is_enabled "claude-amux-gc.timer"
}

# _install_amux_gc_units — task 58 part D: write claude-amux-gc.{service,timer} as part of
# the amux feature (the same heredoc style as _epic_driver_write_units) and enable the
# timer when the amux-gc sub-toggle is on. The sub-toggle is ENABLED BY DEFAULT: a machine
# with no recorded decision (no manifest entry, no selector state) gets the timer, so D3's
# "a new machine gets it from the normal install" holds; `./install.sh disable amux-gc`
# turns it off. The timer's ExecStart passes --registrations, so C.3 (pruning plain amux
# registrations, pending operator confirmation) can be struck later by editing that one
# line with no code change.
_install_amux_gc_units() {
    local systemd_user_dir="$HOME/.config/systemd/user"

    if ! command -v systemctl >/dev/null 2>&1 || [[ -z "${XDG_RUNTIME_DIR:-}" && ! -d "/run/user/$(id -u)" ]]; then
        log_info "systemd not available — skipping amux-gc units install"
        return 0
    fi

    mkdir -p "$systemd_user_dir"

    cat > "$systemd_user_dir/claude-amux-gc.service" << 'EOF'
[Unit]
Description=Claude amux state garbage collector

[Service]
Type=oneshot
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=%h/.local/bin/amux-spawn gc --registrations
EOF

    cat > "$systemd_user_dir/claude-amux-gc.timer" << 'EOF'
[Unit]
Description=Claude amux state garbage collector timer

[Timer]
OnCalendar=daily
Persistent=true
RandomizedDelaySec=1h
Unit=claude-amux-gc.service

[Install]
WantedBy=timers.target
EOF
    log_info "Installed systemd units: claude-amux-gc.service, claude-amux-gc.timer"
    ext_systemd_daemon_reload

    # Whether to enable the timer. Priority (like questions-listen's):
    #   1. an explicit manifest decision (options["amux-gc"] true/false);
    #   2. FEATURE_SUBOPTION_STATES[amux-gc] (the selector, or `enable amux-gc`);
    #   3. neither — default TRUE (the sub-toggle is on by default).
    local enable_timer=true
    local manifest_had_amux_gc=false
    if [[ -f "$MANIFEST_FILE" ]]; then
        local _gc_manifest_val
        # NB: jq's `//` swallows a recorded false, so null is tested for explicitly.
        _gc_manifest_val="$(jq -r '.features["amux"].options["amux-gc"]
                                   | if . == null then "absent" else tostring end' \
            "$MANIFEST_FILE" 2>/dev/null || echo "absent")"
        if [[ "$_gc_manifest_val" != "absent" ]]; then
            manifest_had_amux_gc=true
            [[ "$_gc_manifest_val" == "true" ]] && enable_timer=true || enable_timer=false
        fi
    fi
    if [[ -n "${FEATURE_SUBOPTION_STATES[amux-gc]+x}" ]]; then
        # The selector or the manifest replay set it — that decision wins over the default.
        [[ "${FEATURE_SUBOPTION_STATES[amux-gc]}" == "true" ]] && enable_timer=true || enable_timer=false
    fi

    # Seed FEATURE_SUBOPTION_STATES so manifest_write records the decision.
    FEATURE_SUBOPTION_STATES["amux-gc"]="$enable_timer"

    if [[ "$enable_timer" == true ]]; then
        ext_systemd_enable "claude-amux-gc.timer"
    else
        log_info "amux-gc not enabled (run: ./install.sh enable amux-gc)"
    fi
}

# ---------------------------------------------------------------------------
# Feature: keep-awake (task 44)
# ---------------------------------------------------------------------------
# One logind inhibitor lock per working Claude session, held by a watcher
# process that exits when the session exits or goes idle (keep_awake_hook.py).
feature_keep_awake_title()      { echo "Keep the machine awake while agents work"; }
feature_keep_awake_writes()     { echo ""; }
feature_keep_awake_default()    { echo "install"; }
feature_keep_awake_requires()   { echo ""; }
feature_keep_awake_modules()    { echo "keep_awake_hook.py"; }
feature_keep_awake_suboptions() { echo ""; }

feature_keep_awake_probe() {
    [[ -f "$GLOBAL_HOOKS_DIR/keep_awake_hook.py" ]] || return 1
    [[ -f "$GLOBAL_CONFIG" ]] || return 1
    jq -e --arg script "$GLOBAL_HOOKS_DIR/keep_awake_hook.py" \
        '.hooks.UserPromptSubmit // [] | any(.[]; .hooks // [] | any(.[]; .command // "" | contains($script)))' \
        "$GLOBAL_CONFIG" >/dev/null 2>&1
}

feature_keep_awake_install() {
    log_step "Installing: $(feature_keep_awake_title)"
    if ! command -v systemd-inhibit >/dev/null 2>&1; then
        log_warn "systemd-inhibit not found — the keep-awake hook will be a no-op on this machine"
    fi
    _install_modules "$(feature_keep_awake_modules)" || return 0

    HOOKS_JSON=$(echo "$HOOKS_JSON" | jq \
        --arg ka "$GLOBAL_HOOKS_DIR/keep_awake_hook.py" \
        'def entry(m; ev): {matcher: m, hooks: [{type: "command",
                            # Guarded: a session still running the hooks it
                            # started with must not fail its prompt after an
                            # uninstall removed the script (python3 exits 2).
                            command: ("[ -f " + $ka + " ] || exit 0; python3 " + $ka + " --event " + ev)}]};
         . + {
            UserPromptSubmit: ((.UserPromptSubmit // []) + [entry("*"; "UserPromptSubmit")]),
            Stop:             ((.Stop // [])             + [entry("*"; "Stop")]),
            SessionEnd:       ((.SessionEnd // [])       + [entry("*"; "SessionEnd")]),
            Notification:     ((.Notification // [])     + [entry("permission_prompt"; "Notification")])
         }')
    log_info "keep-awake hooks wired (UserPromptSubmit, Stop, SessionEnd, Notification[permission_prompt])"
}

feature_keep_awake_uninstall() {
    log_step "Uninstalling: $(feature_keep_awake_title)"
    # Drop every live lock while the module is still on disk.
    if [[ -f "$GLOBAL_HOOKS_DIR/keep_awake_hook.py" ]]; then
        python3 "$GLOBAL_HOOKS_DIR/keep_awake_hook.py" --release-all >/dev/null 2>&1 || true
    fi
    UNINSTALL_HOOK_SCRIPTS+=" keep_awake_hook.py"
    log_info "keep-awake uninstalled"
}

# ---------------------------------------------------------------------------
# Feature: permissions-allowlist
# ---------------------------------------------------------------------------
feature_permissions_allowlist_title()      { echo "Global permissions allowlist"; }
feature_permissions_allowlist_writes()     { echo ""; }
feature_permissions_allowlist_default()    { echo "install"; }
feature_permissions_allowlist_requires()   { echo ""; }
feature_permissions_allowlist_modules()    { echo ""; }
feature_permissions_allowlist_suboptions() { echo ""; }

feature_permissions_allowlist_probe() {
    [[ -f "$GLOBAL_CONFIG" ]] || return 1
    jq -e '.permissions.allow // [] | length > 0' "$GLOBAL_CONFIG" >/dev/null 2>&1
}

feature_permissions_allowlist_install() {
    log_step "Installing: $(feature_permissions_allowlist_title)"
    # Settings contribution flag — actual merge happens in build_and_write_settings
    PERMISSIONS_ALLOWLIST_SELECTED=true
    log_info "Permissions allowlist will be merged from project config"
}

feature_permissions_allowlist_uninstall() {
    log_step "Uninstalling: $(feature_permissions_allowlist_title)"

    # Remove the entries we added (recorded in manifest's added_allow / added_deny).
    # Read the manifest to find what we added.
    if [[ -f "$MANIFEST_FILE" ]]; then
        local added_allow added_deny
        added_allow=$(jq -r '.features["permissions-allowlist"].added_allow // [] | .[]' "$MANIFEST_FILE" 2>/dev/null || true)
        added_deny=$(jq -r '.features["permissions-allowlist"].added_deny // [] | .[]' "$MANIFEST_FILE" 2>/dev/null || true)

        if [[ -n "$added_allow" || -n "$added_deny" ]]; then
            UNINSTALL_PERMISSIONS_REMOVE=true
            # Store as JSON arrays for the settings write phase
            UNINSTALL_PERMISSIONS_ALLOW=$(jq '.features["permissions-allowlist"].added_allow // []' "$MANIFEST_FILE" 2>/dev/null || echo '[]')
            UNINSTALL_PERMISSIONS_DENY=$(jq '.features["permissions-allowlist"].added_deny // []' "$MANIFEST_FILE" 2>/dev/null || echo '[]')
            log_info "Will remove $(echo "$UNINSTALL_PERMISSIONS_ALLOW" | jq 'length') allow and $(echo "$UNINSTALL_PERMISSIONS_DENY" | jq 'length') deny entries we added"
        fi
    fi

    log_info "Permissions allowlist uninstalled"
}

# ---------------------------------------------------------------------------
# Feature: context-mcp
# ---------------------------------------------------------------------------
feature_context_mcp_title()      { echo "MCP: context-usage"; }
feature_context_mcp_writes()     { echo "~/.claude.json mcpServers.context-usage"; }
feature_context_mcp_default()    { echo "install"; }
feature_context_mcp_requires()   { echo ""; }  # requires uv (checked at runtime)
feature_context_mcp_modules()    { echo ""; }
feature_context_mcp_suboptions() { echo ""; }

feature_context_mcp_probe() {
    local claude_json="$HOME/.claude.json"
    [[ -f "$claude_json" ]] || return 1
    jq -e '.mcpServers["context-usage"]' "$claude_json" >/dev/null 2>&1
}

feature_context_mcp_install() {
    log_step "Installing: $(feature_context_mcp_title)"
    local context_mcp_script="$SCRIPT_DIR/context-mcp/server.py"

    if [[ "$UV_AVAILABLE" != true ]]; then
        log_warn "uv not available — skipping context-usage MCP server"
        return 0
    fi
    if [[ ! -f "$context_mcp_script" ]]; then
        log_warn "context-mcp server.py not found at $context_mcp_script — skipping"
        return 0
    fi

    if _register_mcp_server "context-usage" "$context_mcp_script" "{}"; then
        CONTEXT_MCP_INSTALLED=true
    fi
}

feature_context_mcp_uninstall() {
    log_step "Uninstalling: $(feature_context_mcp_title)"

    # De-register context-usage MCP server
    _deregister_mcp_server "context-usage"

    log_info "context-mcp uninstalled"
}

# ---------------------------------------------------------------------------
# Feature: claude-history
# ---------------------------------------------------------------------------
feature_claude_history_title()      { echo "claude-history"; }
feature_claude_history_writes()     { echo "~/.local/bin/claude-history"; }
feature_claude_history_default()    { echo "install"; }
feature_claude_history_requires()   { echo ""; }
feature_claude_history_modules()    { echo ""; }
feature_claude_history_suboptions() { echo ""; }

feature_claude_history_probe() {
    # Probe: the installed copy exists in ~/.claude/shell/. The ~/.local/bin symlink
    # is optional (only created when the dir exists and is on PATH) and is not a
    # reliable probe target — its absence does not mean the feature is not installed.
    [[ -f "$HOME/.claude/shell/claude-history" ]]
}

feature_claude_history_install() {
    log_step "Installing: $(feature_claude_history_title)"

    local claude_history_src="$SCRIPT_DIR/shell/claude-history"
    local claude_shell_dir="$HOME/.claude/shell"
    local user_bin_dir="$HOME/.local/bin"

    # Source must exist in the checkout
    if [[ ! -f "$claude_history_src" ]]; then
        log_error "claude-history: source not found at $claude_history_src"
        return 1
    fi

    # Install copy to ~/.claude/shell/claude-history
    mkdir -p "$claude_shell_dir"
    cp "$claude_history_src" "$claude_shell_dir/claude-history"
    chmod +x "$claude_shell_dir/claude-history"
    log_info "Installed: claude-history → $claude_shell_dir/claude-history"

    # Symlink into ~/.local/bin only when the dir exists AND is on PATH.
    # An absent or not-on-PATH ~/.local/bin means the user won't find a dangling
    # symlink there; warn and proceed — the copy in ~/.claude/shell/ is still useful
    # (invoke directly, or source from a profile).
    if [[ -d "$user_bin_dir" ]]; then
        case ":$PATH:" in
            *":$user_bin_dir:"*)
                ext_symlink_add "$claude_shell_dir/claude-history" "$user_bin_dir/claude-history"
                log_info "  Symlinked: $user_bin_dir/claude-history -> $claude_shell_dir/claude-history"
                ;;
            *)
                log_warn "  $user_bin_dir exists but is not on PATH — not symlinking claude-history"
                log_warn "  Invoke directly: $claude_shell_dir/claude-history"
                ;;
        esac
    else
        log_warn "  $user_bin_dir does not exist — claude-history not on PATH"
        log_warn "  Invoke directly: $claude_shell_dir/claude-history"
    fi

    # Warn if fzf is missing — --list still works without it
    if ! command -v fzf >/dev/null 2>&1; then
        log_warn "fzf not found — claude-history --list works, but the fzf picker requires it"
        log_warn "  Install fzf (e.g.: sudo apt install fzf) for interactive prompt search"
    fi
}

feature_claude_history_uninstall() {
    log_step "Uninstalling: $(feature_claude_history_title)"

    local claude_shell_dir="$HOME/.claude/shell"
    local user_bin_dir="$HOME/.local/bin"

    # Remove the installed copy (never remove history.jsonl — invariant 10)
    rm -f "$claude_shell_dir/claude-history"
    log_info "Removed: $claude_shell_dir/claude-history"

    # Remove symlink if present
    ext_symlink_remove "$user_bin_dir/claude-history"

    log_info "claude-history uninstalled (history.jsonl preserved — user data)"
}

# ---------------------------------------------------------------------------
# Feature: limits (epic 55)
# ---------------------------------------------------------------------------
feature_limits_title()      { echo "Plan-limits tracking (meter + token usage → relay)"; }
feature_limits_writes()     { echo "~/.local/bin/claude-limits; runtime data in ~/.local/state/claude-limits/"; }
feature_limits_default()    { echo "install"; }
feature_limits_requires()   { echo "statusline"; }
feature_limits_modules()    { echo "limits_lib.py limits_report.py"; }
feature_limits_suboptions() { echo ""; }

feature_limits_probe() {
    # The CLI copy in ~/.claude/bin. The ~/.local/bin symlink is optional (see
    # claude-history) and is not a reliable probe target.
    [[ -f "$HOME/.claude/bin/claude-limits" ]]
}

feature_limits_install() {
    log_step "Installing: $(feature_limits_title)"

    local sampler_src="$PROJECT_STATUSLINE_DIR/limits_sampler.py"
    local cli_src="$PROJECT_BIN_DIR/claude-limits"
    local claude_bin_dir="$HOME/.claude/bin"
    local user_bin_dir="$HOME/.local/bin"

    local src
    for src in "$sampler_src" "$cli_src"; do
        if [[ ! -f "$src" ]]; then
            log_error "limits: source not found at $src"
            return 1
        fi
    done

    # limits_lib.py and limits_report.py: the CLI imports them from ~/.claude/hooks.
    _install_modules "$(feature_limits_modules)" || return 1

    # The sampler sits beside the installed statusline.py. It is active there by
    # realpath (architecture §2); the repo copy is inert.
    mkdir -p "$GLOBAL_STATUSLINE_DIR"
    cp "$sampler_src" "$GLOBAL_STATUSLINE_DIR/limits_sampler.py"
    log_info "Installed: limits_sampler.py → $GLOBAL_STATUSLINE_DIR/limits_sampler.py"

    mkdir -p "$claude_bin_dir"
    cp "$cli_src" "$claude_bin_dir/claude-limits"
    chmod +x "$claude_bin_dir/claude-limits"
    log_info "Installed: claude-limits → $claude_bin_dir/claude-limits"

    # Same PATH rules as claude-history: symlink only when ~/.local/bin exists
    # and is on PATH.
    if [[ -d "$user_bin_dir" ]]; then
        case ":$PATH:" in
            *":$user_bin_dir:"*)
                ext_symlink_add "$claude_bin_dir/claude-limits" "$user_bin_dir/claude-limits"
                log_info "  Symlinked: $user_bin_dir/claude-limits -> $claude_bin_dir/claude-limits"
                ;;
            *)
                log_warn "  $user_bin_dir exists but is not on PATH — not symlinking claude-limits"
                log_warn "  Invoke directly: $claude_bin_dir/claude-limits"
                ;;
        esac
    else
        log_warn "  $user_bin_dir does not exist — claude-limits not on PATH"
        log_warn "  Invoke directly: $claude_bin_dir/claude-limits"
    fi

    # No sync here: that would be network access during install. The first
    # status-line refresh afterwards starts one.
    log_info "limits installed. Check it with: claude-limits status"
}

feature_limits_uninstall() {
    log_step "Uninstalling: $(feature_limits_title)"

    rm -f "$GLOBAL_STATUSLINE_DIR/limits_sampler.py"
    log_info "Removed: $GLOBAL_STATUSLINE_DIR/limits_sampler.py"
    rm -f "$HOME/.claude/bin/claude-limits"
    log_info "Removed: $HOME/.claude/bin/claude-limits"
    rmdir "$HOME/.claude/bin" 2>/dev/null || true
    ext_symlink_remove "$HOME/.local/bin/claude-limits"

    log_info "limits uninstalled (~/.local/state/claude-limits/ left in place — collected data)"
}

# ---------------------------------------------------------------------------
# Feature: questions
# ---------------------------------------------------------------------------
feature_questions_title()      { echo "Async questions"; }
feature_questions_writes()     { echo "~/.local/bin/claude-questions, ~/.local/bin/questions-listen, systemd unit file"; }
feature_questions_default()    { echo "skip"; }  # D14: defaults OFF
feature_questions_requires()   { echo "telegram"; }
feature_questions_modules()    { echo "roles_config.py questions_store.py questions_git.py questions_ops.py questions_listen_lib.py"; }
feature_questions_suboptions() { echo "questions-listen"; }

feature_questions_probe() {
    # Artifact: questions-listen installed to ~/.claude/bin/
    [[ -f "$HOME/.claude/bin/questions-listen" ]]
}

feature_questions_install() {
    # Questions feature installation (from the pre-epic script's STEP 5)
    log_step "Installing: $(feature_questions_title)"
    _install_modules "$(feature_questions_modules)" || return 0

    local user_bin_dir="$HOME/.local/bin"
    local claude_shell_dir="$HOME/.claude/shell"
    local claude_bin_dir="$HOME/.claude/bin"
    mkdir -p "$claude_bin_dir"

    # questions MCP server in ~/.claude.json — collapsed into the shared helper.
    # IMPORTANT: questions_listen_lib.py and questions-mcp must stay in sync
    # (a state where one is new and the other is old silently drops index fields).
    # Both are installed in this same function.
    local questions_mcp_script="$SCRIPT_DIR/questions-mcp/server.py"
    if [[ -f "$questions_mcp_script" ]]; then
        if _register_mcp_server "questions" "$questions_mcp_script" \
                "{\"CLAUDE_HOOKS_REPO\": \"$SCRIPT_DIR\"}"; then
            QUESTIONS_MCP_INSTALLED=true
        fi
    fi

    # claude-questions diagnostic tool
    local claude_questions_src="$SCRIPT_DIR/shell/claude-questions"
    if [[ -f "$claude_questions_src" ]]; then
        mkdir -p "$claude_shell_dir"
        cp "$claude_questions_src" "$claude_shell_dir/claude-questions"
        chmod +x "$claude_shell_dir/claude-questions"
        log_info "Installed: claude-questions → $claude_shell_dir/claude-questions"
        if [[ -d "$user_bin_dir" ]]; then
            case ":$PATH:" in
                *":$user_bin_dir:"*)
                    ext_symlink_add "$claude_shell_dir/claude-questions" "$user_bin_dir/claude-questions"
                    log_info "  Symlinked: $user_bin_dir/claude-questions -> $claude_shell_dir/claude-questions"
                    ;;
            esac
        fi
        CLAUDE_QUESTIONS_INSTALLED=true
    else
        log_warn "claude-questions not found at $claude_questions_src — skipping"
    fi

    # questions-listen binary (copy into ~/.claude/bin/, symlink into ~/.local/bin/)
    local questions_listen_src="$SCRIPT_DIR/.claude/bin/questions-listen"
    if [[ -f "$questions_listen_src" ]]; then
        cp "$questions_listen_src" "$claude_bin_dir/questions-listen"
        chmod +x "$claude_bin_dir/questions-listen"
        log_info "Installed: questions-listen → $claude_bin_dir/questions-listen"
        if [[ -d "$user_bin_dir" ]]; then
            ext_symlink_add "$claude_bin_dir/questions-listen" "$user_bin_dir/questions-listen"
            log_info "  Symlinked: $user_bin_dir/questions-listen -> $claude_bin_dir/questions-listen"
            QUESTIONS_LISTEN_INSTALLED=true
        else
            log_warn "  $user_bin_dir does not exist — questions-listen not on PATH"
        fi
    else
        log_warn "questions-listen not found at $questions_listen_src — skipping"
    fi

    # systemd unit (install; enable only via questions-listen sub-toggle)
    _install_questions_listen_unit
}

feature_questions_uninstall() {
    log_step "Uninstalling: $(feature_questions_title)"

    local user_bin_dir="$HOME/.local/bin"
    local claude_shell_dir="$HOME/.claude/shell"
    local claude_bin_dir="$HOME/.claude/bin"

    # De-register questions MCP server
    _deregister_mcp_server "questions"

    # Remove claude-questions
    rm -f "$claude_shell_dir/claude-questions"
    ext_symlink_remove "$user_bin_dir/claude-questions"

    # Remove questions-listen
    rm -f "$claude_bin_dir/questions-listen"
    ext_symlink_remove "$user_bin_dir/questions-listen"

    # Disable and remove systemd unit
    local service_name="claude-questions-listen.service"
    ext_systemd_disable "$service_name"
    local systemd_user_dir="$HOME/.config/systemd/user"
    rm -f "$systemd_user_dir/$service_name"
    ext_systemd_daemon_reload

    # Remove questions-listen bashrc/sub-toggle
    # (questions-listen sub-toggle is systemd-based, no bashrc line)

    # Modules removed by refcounted removal in the executor
    log_info "Questions uninstalled"
}

# Sub-toggle probe: questions-listen (systemd unit enabled)
feature_questions_listen_probe() {
    ext_systemd_is_enabled "claude-questions-listen.service"
}

# ---------------------------------------------------------------------------
# Feature: daily-review
# ---------------------------------------------------------------------------
feature_daily_review_title()      { echo "Daily permission review"; }
feature_daily_review_writes()     { echo ""; }
feature_daily_review_default()    { echo "skip"; }  # D14: defaults OFF
feature_daily_review_requires()   { echo "amux"; }
feature_daily_review_modules()    { echo ""; }
feature_daily_review_suboptions() { echo "daily-review-cron"; }

feature_daily_review_probe() {
    # No files installed — the only artifact is the daily-review-cron sub-toggle
    # line. Use that marker; checking "daily-review" would false-positive against
    # "daily-review-cron" because ext_cron_has_marker uses substring grep -Fq.
    ext_cron_has_marker "daily-review-cron"
}

feature_daily_review_install() {
    log_step "Installing: $(feature_daily_review_title)"

    local launcher="$SCRIPT_DIR/shell/permission-review-daily.sh"
    local prompt_file="$SCRIPT_DIR/docs/prompts/permission-review-daily.md"

    # Verify the launcher exists in the checkout and is executable.
    # The launcher is NOT copied to ~/.claude/shell/ — it is repo-bound by
    # construction (reads docs/prompts/, logs into temp/), so copying it would
    # break its REPO_DIR resolution (brd constraint 2.5).
    if [[ ! -f "$launcher" ]]; then
        log_error "daily-review: launcher not found at $launcher"
        log_error "  Expected shell/permission-review-daily.sh in the checkout."
        return 1
    fi
    if [[ ! -x "$launcher" ]]; then
        log_warn "daily-review: fixing execute bit on $launcher"
        chmod +x "$launcher"
    fi

    # Verify the prompt file exists — the launcher reads it at 06:15.
    # A missing prompt file causes the scheduled run to fail silently with a
    # FATAL, which is the exact failure mode the launcher's own header was
    # written to avoid.
    if [[ ! -f "$prompt_file" ]]; then
        log_error "daily-review: prompt file not found at $prompt_file"
        log_error "  The launcher reads this file at 06:15; without it the run fails silently."
        log_error "  Restore docs/prompts/permission-review-daily.md before enabling this feature."
        return 1
    fi

    # amux is required (feature_daily_review_requires() returns "amux"), and the
    # plan phase promotes it before reaching here. This runtime check is a
    # belt-and-suspenders guard: if amux-spawn somehow isn't on PATH after
    # the amux install, report it clearly rather than letting the 06:15 run fail.
    if ! command -v amux-spawn >/dev/null 2>&1; then
        log_warn "daily-review: amux-spawn not found on PATH after amux install"
        log_warn "  The 06:15 launcher requires amux-spawn. Run: ./install.sh --only amux"
        # Do not return 1 — the amux feature may have installed amux-spawn to a
        # non-PATH location (e.g., when ~/.local/bin is absent). The feature itself
        # is verified; the warning documents the runtime dependency.
    fi

    # This feature installs no files. It only schedules (brd D13, constraint 2.5).
    log_info "daily-review: verified — no files installed (feature schedules from the checkout)"
    log_info "  launcher:  $launcher"
    log_info "  prompt:    $prompt_file"
    log_info "  Enable the cron line with: ./install.sh enable daily-review-cron"

    # Apply the daily-review-cron sub-toggle when it is enabled in the plan
    # (manifest replay with cron=true, or the selector with the sub-option checked).
    # This mirrors the amux-autowrap and profiles-autosource pattern.
    if [[ "${FEATURE_SUBOPTION_STATES[daily-review-cron]:-false}" == "true" ]]; then
        ext_cron_add "daily-review-cron" \
            "15 6 * * * $SCRIPT_DIR/shell/permission-review-daily.sh"
        log_info "daily-review-cron: enabled (sub-toggle)"
    fi
}

feature_daily_review_uninstall() {
    log_step "Uninstalling: $(feature_daily_review_title)"

    # Remove cron line
    ext_cron_remove "daily-review-cron"

    log_info "Daily review uninstalled"
}

# Sub-toggle probe: daily-review-cron
feature_daily_review_cron_probe() {
    ext_cron_has_marker "daily-review-cron"
}

# ---------------------------------------------------------------------------
# Feature: epic-driver (epic 50, architecture §17 / §22)
# ---------------------------------------------------------------------------
# Runs one epic's step ledger unattended from three systemd user units. The
# feature copies the CLI, its own module, the three files it carries from the
# MCP servers, the two role prompts and the units, writes stamps.json, and
# enables NOTHING: `epic-driver enable <ledger>` does that, gate by gate.
feature_epic_driver_title()      { echo "Epic driver (unattended step-ledger runner)"; }
feature_epic_driver_writes()     { echo "~/.local/bin/epic-driver, ~/.claude/epic-driver/, 3 systemd unit files (none enabled)"; }
feature_epic_driver_default()    { echo "skip"; }  # off by default: it schedules autonomous work
feature_epic_driver_requires()   { echo "amux statusline keep-awake questions"; }
feature_epic_driver_modules()    { echo "epic_driver_lib.py"; }
feature_epic_driver_suboptions() { echo ""; }

feature_epic_driver_probe() {
    [[ -f "$HOME/.claude/bin/epic-driver" ]]
}

# The stamp set: "<manifest name>|<path under ~/.claude>". It is exactly the
# CLI's STAMPED_FILES (.claude/bin/epic-driver), which also lists the
# questions_git.py / questions_ops.py modules of the notify import closure that
# architecture §17 does not name; tests/test_unit_installer.py compares the two.
EPIC_DRIVER_STAMPED=(
    "epic-driver|bin/epic-driver"
    "epic_driver_lib.py|hooks/epic_driver_lib.py"
    "amux_spawn_lib.py|hooks/amux_spawn_lib.py"
    "claude_event_reducer.py|hooks/claude_event_reducer.py"
    "keep_awake_hook.py|hooks/keep_awake_hook.py"
    "questions_store.py|hooks/questions_store.py"
    "questions_listen_lib.py|hooks/questions_listen_lib.py"
    "questions_git.py|hooks/questions_git.py"
    "questions_ops.py|hooks/questions_ops.py"
    "roles_config.py|hooks/roles_config.py"
    "statusline.py|statusline/statusline.py"
    "context_mcp_lib.py|epic-driver/lib/context_mcp_lib.py"
    "models.json|epic-driver/lib/models.json"
    "questions_mcp_lib.py|epic-driver/lib/questions_mcp_lib.py"
    "epic-driver-driver.md|epic-driver/prompts/epic-driver-driver.md"
    "epic-driver-worker.md|epic-driver/prompts/epic-driver-worker.md"
)

# _epic_driver_write_stamps — hash every installed file of the stamp set and
# write ~/.claude/epic-driver/stamps.json (atomically). Fails, naming them, if
# any file is missing: a manifest that skipped one would let the CLI run with
# an unchecked import.
_epic_driver_write_stamps() {
    local claude_dir="$HOME/.claude"
    local stamps_file="$claude_dir/epic-driver/stamps.json"
    local revision
    revision="$(git -C "$SCRIPT_DIR" describe --always --dirty 2>/dev/null || echo "unknown")"
    mkdir -p "$claude_dir/epic-driver"
    python3 - "$stamps_file" "$revision" "$claude_dir" "${EPIC_DRIVER_STAMPED[@]}" <<'PYEOF'
import hashlib, json, os, sys, tempfile
from datetime import datetime, timezone

stamps_file, revision, claude_dir = sys.argv[1:4]
modules, missing = {}, []
for item in sys.argv[4:]:
    name, rel = item.split("|", 1)
    path = os.path.join(claude_dir, rel)
    try:
        with open(path, "rb") as fh:
            modules[name] = {"path": path, "sha256": hashlib.sha256(fh.read()).hexdigest()}
    except OSError:
        missing.append(path)
if missing:
    sys.stderr.write("epic-driver stamps: installed files missing: %s\n" % ", ".join(missing))
    sys.exit(1)
doc = {"revision": revision,
       "installed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
       "modules": modules}
fd, tmp = tempfile.mkstemp(prefix=".stamps.", suffix=".tmp", dir=os.path.dirname(stamps_file))
with os.fdopen(fd, "w") as fh:
    json.dump(doc, fh, indent=2, sort_keys=True)
    fh.write("\n")
os.chmod(tmp, 0o644)
os.replace(tmp, stamps_file)
PYEOF
}

# _epic_driver_place_files — copy the feature's own files (not the shared
# modules; those come from the module closure and their owners).
_epic_driver_place_files() {
    local claude_dir="$HOME/.claude"
    local user_bin_dir="$HOME/.local/bin"
    local lib_dir="$claude_dir/epic-driver/lib"
    local prompts_dir="$claude_dir/epic-driver/prompts"
    local src

    for src in \
        "$SCRIPT_DIR/.claude/bin/epic-driver" \
        "$SCRIPT_DIR/context-mcp/context_mcp_lib.py" \
        "$SCRIPT_DIR/context-mcp/models.json" \
        "$SCRIPT_DIR/questions-mcp/questions_mcp_lib.py" \
        "$SCRIPT_DIR/docs/prompts/epic-driver-driver.md" \
        "$SCRIPT_DIR/docs/prompts/epic-driver-worker.md"; do
        if [[ ! -f "$src" ]]; then
            log_error "epic-driver: $src not found in the checkout"
            return 1
        fi
    done

    mkdir -p "$claude_dir/bin" "$lib_dir" "$prompts_dir" "$user_bin_dir"
    cp "$SCRIPT_DIR/.claude/bin/epic-driver" "$claude_dir/bin/epic-driver"
    chmod +x "$claude_dir/bin/epic-driver"
    log_info "Installed: epic-driver → $claude_dir/bin/epic-driver"
    cp "$SCRIPT_DIR/context-mcp/context_mcp_lib.py" "$lib_dir/context_mcp_lib.py"
    cp "$SCRIPT_DIR/context-mcp/models.json" "$lib_dir/models.json"
    cp "$SCRIPT_DIR/questions-mcp/questions_mcp_lib.py" "$lib_dir/questions_mcp_lib.py"
    cp "$SCRIPT_DIR/docs/prompts/epic-driver-driver.md" "$prompts_dir/epic-driver-driver.md"
    cp "$SCRIPT_DIR/docs/prompts/epic-driver-worker.md" "$prompts_dir/epic-driver-worker.md"
    log_info "Installed: epic-driver lib (3 files) → $lib_dir, prompts (2 files) → $prompts_dir"
    ext_symlink_add "$claude_dir/bin/epic-driver" "$user_bin_dir/epic-driver"
}

# _epic_driver_write_units — the three unit files of architecture §22. Written
# and daemon-reloaded; never enabled (that is `epic-driver enable`'s job).
_epic_driver_write_units() {
    local systemd_user_dir="$HOME/.config/systemd/user"
    mkdir -p "$systemd_user_dir"

    cat > "$systemd_user_dir/claude-epic-driver.service" << 'EOF'
[Unit]
Description=Claude epic driver: one tick
After=network-online.target

[Service]
Type=oneshot
KillMode=process
TimeoutStartSec=5min
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=%h/.local/bin/epic-driver tick
EOF

    cat > "$systemd_user_dir/claude-epic-driver.timer" << 'EOF'
[Unit]
Description=Claude epic driver tick timer

[Timer]
OnCalendar=*:0/10
Persistent=true
AccuracySec=30s
Unit=claude-epic-driver.service

[Install]
WantedBy=timers.target
EOF

    cat > "$systemd_user_dir/claude-epic-driver-inhibit.service" << 'EOF'
[Unit]
Description=Claude epic driver: block sleep while the driver is on

[Service]
ExecStart=/usr/bin/systemd-inhibit --what=sleep:idle --mode=block --who=claude-epic-driver --why="epic driver is on" sleep infinity
Restart=on-failure
RestartSec=30

[Install]
WantedBy=default.target
EOF
    log_info "Installed systemd units (not enabled): claude-epic-driver.service, claude-epic-driver.timer, claude-epic-driver-inhibit.service"
    ext_systemd_daemon_reload
}

feature_epic_driver_install() {
    log_step "Installing: $(feature_epic_driver_title)"
    _install_modules "$(feature_epic_driver_modules)" || return 1
    _epic_driver_place_files || return 1
    _epic_driver_write_units
    _epic_driver_write_stamps || return 1
    log_info "epic-driver installed; it is OFF. Turn it on with: epic-driver enable <ledger>"
}

feature_epic_driver_uninstall() {
    log_step "Uninstalling: $(feature_epic_driver_title)"

    local claude_dir="$HOME/.claude"
    local systemd_user_dir="$HOME/.config/systemd/user"
    local unit
    # Stop and disable first (--now), so nothing ticks while the files go.
    for unit in claude-epic-driver.timer claude-epic-driver-inhibit.service claude-epic-driver.service; do
        ext_systemd_disable "$unit"
        rm -f "$systemd_user_dir/$unit"
    done
    ext_systemd_daemon_reload

    ext_symlink_remove "$HOME/.local/bin/epic-driver"
    rm -f "$claude_dir/bin/epic-driver"
    rm -f "$claude_dir/epic-driver/stamps.json" \
          "$claude_dir/epic-driver/lib/context_mcp_lib.py" \
          "$claude_dir/epic-driver/lib/models.json" \
          "$claude_dir/epic-driver/lib/questions_mcp_lib.py" \
          "$claude_dir/epic-driver/prompts/epic-driver-driver.md" \
          "$claude_dir/epic-driver/prompts/epic-driver-worker.md"
    rm -rf "$claude_dir/epic-driver/lib/__pycache__"   # written when the CLI imports the lib copies
    rmdir "$claude_dir/epic-driver/lib" "$claude_dir/epic-driver/prompts" \
          "$claude_dir/epic-driver" 2>/dev/null || true
    # epic_driver_lib.py goes with the refcounted module removal. The run state,
    # ~/.local/state/epic-driver/, is the operator's data and is left alone.
    log_info "epic-driver uninstalled (~/.local/state/epic-driver/ preserved — run state)"
}

# _epic_driver_finalize_stamps — end of every run in which the feature is on.
# Shared modules belong to other features and may have been refreshed after the
# feature's own copy, so the manifest is rewritten last, after every feature ran.
# A "keep" run refreshes the feature's own files first, so the manifest never
# vouches for a stale CLI or prompt.
_epic_driver_finalize_stamps() {
    local action="${FEATURE_ACTIONS[epic-driver]:-skip}"
    case "$action" in
        install|update|keep) ;;
        *) return 0 ;;
    esac
    [[ "${FEATURE_STATE[epic-driver]:-}" == "failed" ]] && return 0
    if [[ "$action" == "keep" ]]; then
        _epic_driver_place_files || { _epic_driver_fail; return 0; }
    fi
    if _epic_driver_write_stamps; then
        log_info "epic-driver: stamps.json written (after all features)"
    else
        _epic_driver_fail
    fi
}

_epic_driver_fail() {
    log_error "Feature 'epic-driver' failed while writing its stamps"
    FEATURE_STATE["epic-driver"]="failed"
    FAILED_FEATURES+=("epic-driver")
}

# ---------------------------------------------------------------------------
# Sub-toggle display helpers — title and writes for each sub-toggle id.
# These are NOT features (not in FEATURES[]) but are referenced by the
# interactive selector renderer and plan renderer.
# ---------------------------------------------------------------------------
suboption_profiles_autosource_title()  { echo "auto-source profiles in shell"; }
suboption_profiles_autosource_writes() { echo "~/.bashrc"; }
suboption_amux_autowrap_title()        { echo "auto-wrap sessions in amux"; }
suboption_amux_autowrap_writes()       { echo "~/.bashrc"; }
suboption_amux_gc_title()              { echo "daily amux state garbage collector"; }
suboption_amux_gc_writes()             { echo "systemd timer (claude-amux-gc)"; }
suboption_questions_listen_title()     { echo "enable listener daemon"; }
suboption_questions_listen_writes()    { echo "systemd unit + linger"; }
suboption_daily_review_cron_title()    { echo "write crontab line"; }
suboption_daily_review_cron_writes()   { echo "crontab"; }

# Sub-toggle DEFAULTS for the paths that seed a state when neither the probe nor
# the manifest decides (selector init, manifest replay). Only amux-gc overrides
# the implicit false: task 58 D3 — the gc timer is on unless turned off.
suboption_amux_gc_default()            { echo "true"; }

# =============================================================================
# §2. MODULE OWNERS AND STARTUP ASSERTIONS
# =============================================================================

# Map from module basename to the space-separated list of feature ids that own it.
# Used for dependency-closure install and refcounted uninstall (brd D4).
# Must cover exactly REQUIRED_HOOKS — asserted at startup.
#
# The owner list must also be the exact set of features whose _modules() ships
# the module. Closure install reads feature_<id>_modules; refcounted uninstall
# reads this map. Let them drift and uninstalling one owner deletes a module a
# still-installed feature imports — covered by
# TestModuleOwnersMatchFeatureLists in tests/test_unit_installer.py.
declare -A MODULE_OWNERS=(
    [bash_command_parser.py]="permission-hooks telegram"
    [settings_loader.py]="permission-hooks telegram"
    [pretool_hook.py]="permission-hooks"
    [permission_request_hook.py]="permission-hooks"
    [session_yolo_store.py]="permission-hooks"
    [permission_state_store.py]="permission-hooks telegram amux"
    [project_key.py]="permission-hooks telegram"
    [telegram_permission_router.py]="telegram"
    [posttool_hook.py]="telegram"
    [notification_hook.py]="telegram"
    [reply_injector.py]="telegram"
    [settings_writer.py]="telegram"
    [roles_config.py]="telegram questions"
    [amux_spawn_lib.py]="amux profiles telegram"
    [lifecycle_events.py]="amux"
    [claude_event_reducer.py]="amux"
    [codex_event_reducer.py]="amux"
    [spawn_producer_hook.py]="amux"
    [keep_awake_hook.py]="keep-awake"
    [timers_hook.py]="statusline"
    [questions_store.py]="questions"
    [questions_git.py]="questions"
    [questions_ops.py]="questions"
    [questions_listen_lib.py]="questions"
    [epic_driver_lib.py]="epic-driver"
    [limits_lib.py]="limits"
    [limits_report.py]="limits"
)

assert_registry_integrity() {
    local errors=0

    # Assertion 1: every key of MODULE_OWNERS is in REQUIRED_HOOKS and vice versa
    local mod hook found
    for mod in "${!MODULE_OWNERS[@]}"; do
        found=false
        for hook in "${REQUIRED_HOOKS[@]}"; do
            [[ "$hook" == "$mod" ]] && { found=true; break; }
        done
        if [[ "$found" == false ]]; then
            log_error "Registry: MODULE_OWNERS key '$mod' is not in REQUIRED_HOOKS"
            errors=$((errors + 1))
        fi
    done
    for hook in "${REQUIRED_HOOKS[@]}"; do
        if [[ -z "${MODULE_OWNERS[$hook]+x}" ]]; then
            log_error "Registry: REQUIRED_HOOKS entry '$hook' has no entry in MODULE_OWNERS"
            errors=$((errors + 1))
        fi
    done

    # Assertion 2: every id in every _requires() exists in FEATURES
    local id req req_fn reqs fid
    for id in "${FEATURES[@]}"; do
        req_fn="feature_${id//-/_}_requires"
        reqs="$($req_fn)"
        for req in $reqs; do
            found=false
            for fid in "${FEATURES[@]}"; do
                [[ "$fid" == "$req" ]] && { found=true; break; }
            done
            if [[ "$found" == false ]]; then
                log_error "Registry: feature '$id' requires '$req' which is not in FEATURES"
                errors=$((errors + 1))
            fi
        done
    done

    # Assertion 3: every feature appears in FEATURES after all of its _requires()
    local i j req_pos
    for i in "${!FEATURES[@]}"; do
        id="${FEATURES[$i]}"
        req_fn="feature_${id//-/_}_requires"
        reqs="$($req_fn)"
        for req in $reqs; do
            req_pos=-1
            for j in "${!FEATURES[@]}"; do
                [[ "${FEATURES[$j]}" == "$req" ]] && { req_pos=$j; break; }
            done
            if [[ $req_pos -ge $i ]]; then
                log_error "Registry: feature '$id' (pos $i) requires '$req' (pos $req_pos) but must come after it"
                errors=$((errors + 1))
            fi
        done
    done

    if [[ $errors -gt 0 ]]; then
        log_error "Registry integrity: $errors error(s). Fix the registry before running."
        exit 1
    fi
}

# =============================================================================
# §3. MANIFEST
# =============================================================================

# State tracking for manifest (populated by each feature's _install)
declare -A FEATURE_STATE    # id → installed | skipped | failed

manifest_read() {
    if [[ ! -f "$MANIFEST_FILE" ]]; then
        return 0  # First run — not an error
    fi
    if ! jq empty "$MANIFEST_FILE" 2>/dev/null; then
        log_warn "install-manifest.json is not valid JSON — ignoring"
        return 0
    fi
    local schema
    schema="$(jq -r '.schema // "unknown"' "$MANIFEST_FILE" 2>/dev/null)"
    if [[ "$schema" != "1" ]]; then
        log_warn "install-manifest.json has unknown schema '$schema' — ignoring (will overwrite at end)"
        return 0
    fi
    local repo
    repo="$(jq -r '.repo // ""' "$MANIFEST_FILE" 2>/dev/null)"
    if [[ -n "$repo" && "$repo" != "$SCRIPT_DIR" ]]; then
        log_warn "Manifest repo '$repo' differs from current SCRIPT_DIR '$SCRIPT_DIR'"
        log_warn "  daily-review and MCP registrations embed absolute paths that may be stale"
    fi
}

manifest_write() {
    # Written once at end of successful run, in full.
    # Never incrementally mutated mid-run.
    local timestamp revision
    timestamp="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    revision="$(git -C "$SCRIPT_DIR" rev-parse --short HEAD 2>/dev/null || echo "unknown")"

    # Build features JSON object from FEATURE_STATE
    local features_json='{}'
    local id state
    for id in "${FEATURES[@]}"; do
        state="${FEATURE_STATE[$id]:-skipped}"
        if [[ "$id" == "permissions-allowlist" && "$state" == "installed" ]]; then
            # Record union-mode additions so uninstall (29-05) can subtract exactly them.
            # A re-install adds only what is new *this run*; what earlier runs
            # added is carried forward from the manifest being replaced, or a
            # second install would forget it and uninstall would leave it behind.
            local prev_allow='[]' prev_deny='[]'
            if [[ "${PERMISSIONS_ALLOWLIST_MODE:-union}" != "overwrite" && -f "$MANIFEST_FILE" ]]; then
                prev_allow=$(jq -c '.features["permissions-allowlist"].added_allow // [] | if type == "array" then . else [] end' "$MANIFEST_FILE" 2>/dev/null || echo '[]')
                prev_deny=$(jq -c '.features["permissions-allowlist"].added_deny // [] | if type == "array" then . else [] end' "$MANIFEST_FILE" 2>/dev/null || echo '[]')
                [[ -n "$prev_allow" ]] || prev_allow='[]'
                [[ -n "$prev_deny" ]] || prev_deny='[]'
            fi
            features_json=$(echo "$features_json" | jq \
                --arg  id           "$id" \
                --arg  state        "$state" \
                --arg  at           "$timestamp" \
                --arg  mode         "${PERMISSIONS_ALLOWLIST_MODE:-union}" \
                --argjson added_allow "${PERMISSIONS_ADDED_ALLOW:-[]}" \
                --argjson added_deny  "${PERMISSIONS_ADDED_DENY:-[]}" \
                --argjson prev_allow  "$prev_allow" \
                --argjson prev_deny   "$prev_deny" \
                '. + {($id): {state: $state, at: $at, artifacts: [], options: {mode: $mode},
                              added_allow: (($prev_allow + $added_allow) | unique),
                              added_deny:  (($prev_deny  + $added_deny)  | unique)}}')
        else
            # Build options JSON from sub-toggle states for this feature
            local opts_json="{}"
            local sopts_fn="feature_${id//-/_}_suboptions"
            if declare -f "$sopts_fn" >/dev/null 2>&1; then
                local sopts; sopts="$($sopts_fn)"
                local sopt
                for sopt in $sopts; do
                    local sopt_val="${FEATURE_SUBOPTION_STATES[$sopt]:-false}"
                    opts_json="$(echo "$opts_json" | jq \
                        --arg k "$sopt" --argjson v "$sopt_val" '. + {($k): $v}')"
                done
            fi
            features_json=$(echo "$features_json" | jq \
                --arg id "$id" --arg state "$state" --arg at "$timestamp" \
                --argjson opts "$opts_json" \
                '. + {($id): {state: $state, at: $at, artifacts: [], options: $opts}}')
        fi
    done

    local manifest_tmp
    manifest_tmp="$(dirname "$MANIFEST_FILE")/install-manifest.json.tmp"

    mkdir -p "$(dirname "$MANIFEST_FILE")"
    jq -n \
        --argjson schema "$MANIFEST_SCHEMA" \
        --arg repo "$SCRIPT_DIR" \
        --arg revision "$revision" \
        --arg updated_at "$timestamp" \
        --argjson features "$features_json" \
        '{schema: $schema, repo: $repo, revision: $revision, updated_at: $updated_at, features: $features}' \
        > "$manifest_tmp"

    # validate-then-replace
    if ! jq empty "$manifest_tmp" 2>/dev/null; then
        log_warn "Manifest build produced invalid JSON — not writing manifest"
        rm -f "$manifest_tmp"
        return 1
    fi

    mv "$manifest_tmp" "$MANIFEST_FILE"

    # re-validate after write
    if ! jq empty "$MANIFEST_FILE" 2>/dev/null; then
        log_warn "Manifest re-validation failed after write"
        return 1
    fi

    log_info "Manifest written: $MANIFEST_FILE"
}

# =============================================================================
# Helper: install modules for a feature
# =============================================================================

# _install_modules <space-separated module list>
# Copies listed modules from PROJECT_HOOKS_DIR to GLOBAL_HOOKS_DIR.
# Idempotent. Returns 1 (with warnings) if any module is missing from source.
_install_modules() {
    local modules=($1)
    [[ ${#modules[@]} -eq 0 ]] && return 0

    local missing=() mod
    for mod in "${modules[@]}"; do
        [[ -f "$PROJECT_HOOKS_DIR/$mod" ]] || missing+=("$mod")
    done

    if [[ ${#missing[@]} -gt 0 ]]; then
        log_warn "Missing hook modules in $PROJECT_HOOKS_DIR:"
        for mod in "${missing[@]}"; do
            echo "  - $mod"
        done
        log_warn "Skipping module installation for this feature..."
        return 1
    fi

    mkdir -p "$GLOBAL_HOOKS_DIR"
    for mod in "${modules[@]}"; do
        cp "$PROJECT_HOOKS_DIR/$mod" "$GLOBAL_HOOKS_DIR/"
        chmod +x "$GLOBAL_HOOKS_DIR/$mod"
        log_info "  Installed module: $mod"
        # Remember it for the closing import smoke test. Duplicates are fine:
        # several features share modules, and the test de-dupes.
        INSTALLED_MODULES+=("$mod")
    done
    return 0
}

# =============================================================================
# Helper: tmux options (used by amux feature)
# =============================================================================

_install_tmux_options() {
    # Delegates to ext_tmux_apply (§8 seam). All tmux-related writes and live
    # server mutations go through the seam function.
    ext_tmux_apply
}

# =============================================================================
# Helper: questions-listen systemd unit (used by questions feature)
# =============================================================================

_install_questions_listen_unit() {
    local questions_listen_service_name="claude-questions-listen.service"
    local systemd_user_dir="$HOME/.config/systemd/user"

    if ! command -v systemctl >/dev/null 2>&1 || [[ -z "${XDG_RUNTIME_DIR:-}" && ! -d "/run/user/$(id -u)" ]]; then
        log_info "systemd not available — skipping questions-listen service install"
        return 0
    fi

    mkdir -p "$systemd_user_dir"
    cat > "$systemd_user_dir/$questions_listen_service_name" << 'EOF'
[Unit]
Description=Claude async-question answer listener
After=network-online.target

[Service]
ExecStart=%h/.local/bin/questions-listen
# on-failure, not always: the listener exits 0 when another copy already holds
# its lock, and 78 (EX_CONFIG) when config.toml has no token or server_url.
# Neither should be restarted every five seconds.
Restart=on-failure
RestartSec=5
RestartPreventExitStatus=78

[Install]
WantedBy=default.target
EOF
    log_info "Installed systemd unit: $systemd_user_dir/$questions_listen_service_name"
    # daemon-reload so the new unit is visible; systemctl escapes HOME → via seam.
    ext_systemd_daemon_reload

    # Determine whether to enable the unit.
    # Priority order (highest wins):
    #   1. FEATURE_SUBOPTION_STATES[questions-listen] already set (manifest replay or
    #      interactive selector populated it before _install ran) → use it directly.
    #   2. No manifest entry yet (first run from pre-epic install): check config.toml
    #      [questions_listen] enabled for a one-time migration seed, then announce
    #      the key is now inert.
    #   3. Neither → default to false (user must opt in with: install.sh enable questions-listen).
    local enable_unit=false

    local manifest_had_questions_listen=false
    if [[ -f "$MANIFEST_FILE" ]]; then
        local _ql_manifest_val
        _ql_manifest_val="$(jq -r '.features.questions.options["questions-listen"] // "absent"' \
            "$MANIFEST_FILE" 2>/dev/null || echo "absent")"
        if [[ "$_ql_manifest_val" != "absent" ]]; then
            manifest_had_questions_listen=true
            [[ "$_ql_manifest_val" == "true" ]] && enable_unit=true
        fi
    fi

    # Also honour FEATURE_SUBOPTION_STATES if it was pre-populated by the
    # selector or --yes manifest replay (those paths set it before install runs).
    if [[ "${FEATURE_SUBOPTION_STATES[questions-listen]:-}" == "true" ]]; then
        enable_unit=true
        manifest_had_questions_listen=true   # treat as if already decided
    elif [[ "${FEATURE_SUBOPTION_STATES[questions-listen]:-}" == "false" \
            && "$manifest_had_questions_listen" == false ]]; then
        # Explicit false from selector/plan — do not fall through to config.toml.
        manifest_had_questions_listen=true
    fi

    if [[ "$manifest_had_questions_listen" == false ]]; then
        # First-run migration: read config.toml once, seed the sub-toggle state, and
        # tell the user the key is now inert (architecture §8.4, task 29-09 §2).
        local relay_config_toml="$HOME/.config/claude-tg-relay/config.toml"
        if [[ -f "$relay_config_toml" ]]; then
            local _toml_result
            _toml_result="$(python3 - "$relay_config_toml" <<'PYEOF' 2>/dev/null
import sys
try:
    import tomllib
except ImportError:
    sys.exit(2)
try:
    with open(sys.argv[1], "rb") as fh:
        raw = tomllib.load(fh)
except Exception:
    sys.exit(2)
section = raw.get("questions_listen", {})
print("true" if section.get("enabled") else "false")
PYEOF
            )" || _toml_result=""

            if [[ "$_toml_result" == "true" || "$_toml_result" == "false" ]]; then
                [[ "$_toml_result" == "true" ]] && enable_unit=true
                log_info "Migration: [questions_listen] enabled = $_toml_result found in config.toml"
                log_info "  Seeding questions-listen sub-toggle to ${enable_unit}."
                log_warn "  The [questions_listen] enabled key in config.toml is now inert."
                if [[ "$enable_unit" == true ]]; then
                    log_warn "  The sub-toggle is managed by: ./install.sh enable questions-listen"
                else
                    log_warn "  To enable the listener: ./install.sh enable questions-listen"
                fi
            fi
        fi
    fi

    # Seed FEATURE_SUBOPTION_STATES so manifest_write records the correct value.
    FEATURE_SUBOPTION_STATES["questions-listen"]="$enable_unit"

    if [[ "$enable_unit" == true ]]; then
        # enable + loginctl enable-linger both escape HOME → via seam.
        ext_systemd_enable "$questions_listen_service_name"
    else
        log_info "questions-listen not enabled (run: ./install.sh enable questions-listen)"
    fi
}

# =============================================================================
# §8. EXTERNAL-SURFACE SEAM
# =============================================================================
# Every function in this section honours CLAUDE_INSTALL_NO_EXTERNAL=1 by
# logging what it would do and returning success without doing it. This is the
# safety boundary of the epic (cross-task invariant 5): no code outside these
# functions may invoke crontab, systemctl, loginctl, "tmux set", ln -s, or
# another installer script. A source-level grep test in
# tests/test_unit_installer.py enforces this invariant.
#
# Marker format (architecture §8.1):
#   # claude-hooks:<id>  (install.sh — remove with: disable <id>)
#   <managed line>
# =============================================================================

# ---------------------------------------------------------------------------
# §8.2 ~/.bashrc
# ---------------------------------------------------------------------------

# _bashrc_exclusive_of <id>
# Returns the marker id that is mutually exclusive with <id>, or empty string.
_bashrc_exclusive_of() {
    case "$1" in
        amux-autowrap)       echo "profiles-autosource" ;;
        profiles-autosource) echo "amux-autowrap" ;;
        *)                   echo "" ;;
    esac
}

# ext_bashrc_add <marker-id> <line>
# Appends a marked line to ~/.bashrc. Idempotent (exact-match marker).
# Backs up before any edit. Enforces mutual exclusion between amux-autowrap
# and profiles-autosource (architecture §2, §8.2). Absent ~/.bashrc → warn
# and skip; never creates it (the snippets are bash-only; absent bashrc
# usually means a different shell).
ext_bashrc_add() {
    local id="$1" line="$2"
    local marker="# claude-hooks:${id}  (install.sh — remove with: disable ${id})"
    local bashrc="$HOME/.bashrc"

    if [[ "${CLAUDE_INSTALL_NO_EXTERNAL:-}" == "1" ]]; then
        log_info "[NO_EXTERNAL] ext_bashrc_add: would add '${id}' to ~/.bashrc: ${line}"
        return 0
    fi

    if [[ ! -f "$bashrc" ]]; then
        log_warn "ext_bashrc_add: ~/.bashrc absent — skipping '${id}' (different shell?)"
        return 0
    fi

    # Idempotency: marker already present
    if grep -Fxq "$marker" "$bashrc" 2>/dev/null; then
        log_info "ext_bashrc_add: '${id}' already in ~/.bashrc — no-op"
        return 0
    fi

    # Mutual exclusion: remove conflicting marker before adding ours
    local excl
    excl="$(_bashrc_exclusive_of "$id")"
    if [[ -n "$excl" ]]; then
        local excl_marker="# claude-hooks:${excl}  (install.sh — remove with: disable ${excl})"
        if grep -Fxq "$excl_marker" "$bashrc" 2>/dev/null; then
            log_info "ext_bashrc_add: removing conflicting '${excl}' before adding '${id}' (mutual exclusion)"
            ext_bashrc_remove "$excl"
        fi
    fi

    # Backup before edit
    mkdir -p "$BACKUP_DIR"
    local bak="$BACKUP_DIR/bashrc.$(date +%Y%m%d_%H%M%S).bak"
    cp "$bashrc" "$bak"
    log_info "Backup created: $bak"

    # Append blank separator (if file non-empty), marker, managed line
    {
        [[ -s "$bashrc" ]] && echo ""
        echo "$marker"
        echo "$line"
    } >> "$bashrc"
    log_info "ext_bashrc_add: added '${id}' to ~/.bashrc"
}

# ext_bashrc_remove <marker-id>
# Removes the marker and the single managed line following it from ~/.bashrc.
# No-op (with message) if marker not found. Backs up before edit.
ext_bashrc_remove() {
    local id="$1"
    local marker="# claude-hooks:${id}  (install.sh — remove with: disable ${id})"
    local bashrc="$HOME/.bashrc"

    if [[ "${CLAUDE_INSTALL_NO_EXTERNAL:-}" == "1" ]]; then
        log_info "[NO_EXTERNAL] ext_bashrc_remove: would remove '${id}' from ~/.bashrc"
        return 0
    fi

    if [[ ! -f "$bashrc" ]]; then
        log_info "ext_bashrc_remove: ~/.bashrc absent — nothing to remove for '${id}'"
        return 0
    fi

    if ! grep -Fxq "$marker" "$bashrc" 2>/dev/null; then
        log_info "ext_bashrc_remove: '${id}' marker not found in ~/.bashrc — no-op"
        return 0
    fi

    # Backup before edit
    mkdir -p "$BACKUP_DIR"
    cp "$bashrc" "$BACKUP_DIR/bashrc.$(date +%Y%m%d_%H%M%S).bak"

    # Remove the marker line and the managed line following it.
    # Also strips a preceding blank line if we added one.
    python3 - "$bashrc" "$marker" <<'PYEOF'
import sys
path, marker = sys.argv[1], sys.argv[2]
with open(path) as fh:
    lines = fh.readlines()
out = []
skip_next = False
for line in lines:
    if skip_next:
        skip_next = False
        continue
    if line.rstrip('\n') == marker:
        skip_next = True
        # Strip preceding blank line added by ext_bashrc_add
        if out and out[-1] == '\n':
            out.pop()
        continue
    out.append(line)
with open(path, 'w') as fh:
    fh.writelines(out)
PYEOF
    log_info "ext_bashrc_remove: removed '${id}' from ~/.bashrc"
}

# ---------------------------------------------------------------------------
# §8.3 crontab
# ---------------------------------------------------------------------------

# ext_cron_has_marker <marker-id>
# Read-only probe: exits 0 if the marker is present in the crontab, 1 otherwise.
# With CLAUDE_INSTALL_NO_EXTERNAL=1: logs and returns 1 (never ran = not present).
ext_cron_has_marker() {
    local id="$1"
    local marker="# claude-hooks:${id}"

    if [[ "${CLAUDE_INSTALL_NO_EXTERNAL:-}" == "1" ]]; then
        log_info "[NO_EXTERNAL] ext_cron_has_marker: would check crontab for '${id}'"
        return 1
    fi

    crontab -l 2>/dev/null | grep -Fq "$marker"
}

# ext_cron_add <marker-id> <line>
# Adds a marked cron line. Idempotent. Saves crontab to $BACKUP_DIR first.
# Handles: no crontab (normal), unrelated lines (preserved), an existing
# unmarked line whose command matches ours (adopted — marker added above it).
# Never calls crontab -r under any circumstance.
ext_cron_add() {
    local id="$1" line="$2"
    local marker="# claude-hooks:${id}  (install.sh — remove with: disable ${id})"

    if [[ "${CLAUDE_INSTALL_NO_EXTERNAL:-}" == "1" ]]; then
        log_info "[NO_EXTERNAL] ext_cron_add: would add cron entry '${id}': ${line}"
        return 0
    fi

    local current_crontab
    current_crontab="$(crontab -l 2>/dev/null || true)"

    # Idempotency: marker already present
    if printf '%s\n' "$current_crontab" | grep -Fxq "$marker"; then
        log_info "ext_cron_add: '${id}' already in crontab — no-op"
        return 0
    fi

    # Backup before any edit
    mkdir -p "$BACKUP_DIR"
    local cron_backup="$BACKUP_DIR/crontab.$(date +%Y%m%d_%H%M%S).bak"
    printf '%s\n' "$current_crontab" > "$cron_backup"
    log_info "Crontab backup created: $cron_backup"

    # Extract the command part (field 6+) of our desired line for adopt detection.
    local cmd_part
    cmd_part="$(printf '%s\n' "$line" | awk '{out=""; for(i=6;i<=NF;i++) out=out (i>6?" ":"") $i; print out}')"

    # Check for an existing unmarked line with matching command (adopt it).
    if [[ -n "$cmd_part" ]] && printf '%s\n' "$current_crontab" | grep -qF "$cmd_part"; then
        log_info "ext_cron_add: adopting existing unmarked cron line for '${id}'"
        # Insert marker before the matching non-comment line.
        printf '%s\n' "$current_crontab" | python3 -c "
import sys
marker, cmd_part = sys.argv[1], sys.argv[2]
for raw in sys.stdin:
    s = raw.rstrip('\n')
    if cmd_part and cmd_part in s and not s.lstrip().startswith('#'):
        print(marker)
    print(s)
" "$marker" "$cmd_part" | crontab -
    else
        # Append: existing lines + blank separator + marker + new cron line
        {
            printf '%s\n' "$current_crontab"
            [[ -n "$current_crontab" ]] && echo ""
            echo "$marker"
            echo "$line"
        } | crontab -
    fi
    log_info "ext_cron_add: added cron entry '${id}'"
}

# ext_cron_remove <marker-id>
# Removes the marker comment line and the cron line following it.
# No-op if marker not found. Never calls crontab -r.
ext_cron_remove() {
    local id="$1"
    local marker="# claude-hooks:${id}  (install.sh — remove with: disable ${id})"

    if [[ "${CLAUDE_INSTALL_NO_EXTERNAL:-}" == "1" ]]; then
        log_info "[NO_EXTERNAL] ext_cron_remove: would remove cron entry '${id}'"
        return 0
    fi

    local current_crontab
    current_crontab="$(crontab -l 2>/dev/null || true)"

    if ! printf '%s\n' "$current_crontab" | grep -Fxq "$marker"; then
        log_info "ext_cron_remove: '${id}' marker not found in crontab — no-op"
        return 0
    fi

    # Backup before edit
    mkdir -p "$BACKUP_DIR"
    printf '%s\n' "$current_crontab" > "$BACKUP_DIR/crontab.$(date +%Y%m%d_%H%M%S).bak"

    # Remove marker line and the cron line following it.
    # We write the crontab to a temp file (python3 - reads its script from stdin,
    # so we can't pipe both the script and the data through stdin simultaneously).
    # Write the filtered result back via crontab - (never crontab -r, even if empty).
    local _cron_tmp
    _cron_tmp="$(mktemp)"
    printf '%s\n' "$current_crontab" > "$_cron_tmp"

    local _filtered
    _filtered="$(python3 - "$_cron_tmp" "$marker" <<'PYEOF'
import sys
path, marker = sys.argv[1], sys.argv[2]
with open(path) as fh:
    lines = fh.readlines()
out = []
skip_next = False
for line in lines:
    if skip_next:
        skip_next = False
        continue
    if line.rstrip('\n') == marker:
        skip_next = True
        if out and out[-1] == '\n':
            out.pop()
        continue
    out.append(line)
sys.stdout.write(''.join(out))
PYEOF
)"
    rm -f "$_cron_tmp"

    printf '%s' "$_filtered" | crontab -
    log_info "ext_cron_remove: removed cron entry '${id}'"
}

# ---------------------------------------------------------------------------
# §8 tmux
# ---------------------------------------------------------------------------

# ext_tmux_apply
# Writes the amux tmux options to ~/.tmux.conf (persistent) and applies them
# to any running server (live). Both halves are idempotent.
# ~/.tmux.conf is under HOME so the file write is safe with a HOME override;
# "tmux set -g" mutates the running server and is gated by NO_EXTERNAL.
# NOTE on the legacy marker: machines installed before 29-03 (epic 29 task 3)
# have "# Added by claude-hooks install-claude-config.sh (...)" as their marker.
# ext_tmux_remove targets the new marker only; the old marker is left in place
# and must be removed by hand if desired.
# focus-events is forced OFF: with it on, tmux before 3.8a segfaults, taking every
# session down, when a focus event arrives from a client whose session was just
# destroyed (tmux issues 5022/5639, fixed by tmux commit 7a816f90e). Earlier
# versions of this installer wrote "on"; the "off" line appended after it wins.
ext_tmux_apply() {
    local tmux_conf="$HOME/.tmux.conf"
    local marker="# claude-hooks:amux-tmux-options  (install.sh — remove with: uninstall amux)"
    local tmux_lines=(
        "set -g focus-events off"
        "set -g set-titles on"
        "set -g set-titles-string '#{pane_title}'"
    )

    if [[ "${CLAUDE_INSTALL_NO_EXTERNAL:-}" == "1" ]]; then
        log_info "[NO_EXTERNAL] ext_tmux_apply: would write ~/.tmux.conf and apply live tmux options"
        TMUX_FILE_STATUS="skipped (no-external)"
        TMUX_LIVE_STATUS="skipped (no-external)"
        return 0
    fi

    # --- Persistent ~/.tmux.conf ---
    local tmux_missing=() line
    for line in "${tmux_lines[@]}"; do
        if [[ -f "$tmux_conf" ]] && grep -Fxq "$line" "$tmux_conf"; then
            continue
        fi
        tmux_missing+=("$line")
    done

    if [[ ${#tmux_missing[@]} -eq 0 ]]; then
        log_info "tmux options already present in $tmux_conf — leaving as is"
        TMUX_FILE_STATUS="already present"
    else
        if [[ -f "$tmux_conf" ]]; then
            mkdir -p "$BACKUP_DIR"
            local tmux_backup="$BACKUP_DIR/tmux.conf.$(date +%Y%m%d_%H%M%S).bak"
            cp "$tmux_conf" "$tmux_backup"
            log_info "Backup created: $tmux_backup"
        fi
        {
            [[ -s "$tmux_conf" ]] && echo ""
            echo "$marker"
            for line in "${tmux_missing[@]}"; do echo "$line"; done
        } >> "$tmux_conf"
        log_info "Added ${#tmux_missing[@]} tmux option line(s) to $tmux_conf"
        TMUX_FILE_STATUS="updated (${#tmux_missing[@]} line(s) added)"
    fi

    # --- Live tmux server (escapes HOME — gated above) ---
    if command -v tmux >/dev/null 2>&1 && tmux list-sessions >/dev/null 2>&1; then
        local -A _tmux_want=(
            [focus-events]="off"
            [set-titles]="on"
            [set-titles-string]="#{pane_title}"
        )
        local tmux_set=0 tmux_already=0 tmux_failed=0 opt cur
        for opt in focus-events set-titles set-titles-string; do
            cur="$(tmux show -gv "$opt" 2>/dev/null || true)"
            if [[ "$cur" == "${_tmux_want[$opt]}" ]]; then
                tmux_already=$((tmux_already + 1))
            elif tmux set -g "$opt" "${_tmux_want[$opt]}" 2>/dev/null; then
                tmux_set=$((tmux_set + 1))
            else
                log_warn "Could not set tmux option '$opt' on the running server"
                tmux_failed=$((tmux_failed + 1))
            fi
        done
        log_info "Running tmux server: set $tmux_set, already-correct $tmux_already, failed $tmux_failed"
        TMUX_LIVE_STATUS="set $tmux_set, already $tmux_already, failed $tmux_failed"
    fi
}

# ext_tmux_remove
# Removes the claude-hooks:amux-tmux-options block from ~/.tmux.conf.
# NOTE: The live 'tmux set -g' options are NOT reverted — a running server's
# options belong to that server. The uninstall summary should inform the user.
ext_tmux_remove() {
    local tmux_conf="$HOME/.tmux.conf"
    local marker="# claude-hooks:amux-tmux-options  (install.sh — remove with: uninstall amux)"

    if [[ "${CLAUDE_INSTALL_NO_EXTERNAL:-}" == "1" ]]; then
        log_info "[NO_EXTERNAL] ext_tmux_remove: would remove amux-tmux-options block from ~/.tmux.conf"
        return 0
    fi

    if [[ ! -f "$tmux_conf" ]]; then
        log_info "ext_tmux_remove: ~/.tmux.conf absent — nothing to remove"
        return 0
    fi

    if ! grep -Fxq "$marker" "$tmux_conf"; then
        log_info "ext_tmux_remove: amux-tmux-options marker not found in ~/.tmux.conf — no-op"
        return 0
    fi

    # Backup before edit
    mkdir -p "$BACKUP_DIR"
    cp "$tmux_conf" "$BACKUP_DIR/tmux.conf.$(date +%Y%m%d_%H%M%S).bak"

    # Remove the marker line and all "set -g ..." lines following it.
    # Also strips a preceding blank separator line added by ext_tmux_apply.
    python3 - "$tmux_conf" "$marker" <<'PYEOF'
import sys
path, marker = sys.argv[1], sys.argv[2]
with open(path) as fh:
    lines = fh.readlines()
out = []
i = 0
while i < len(lines):
    if lines[i].rstrip('\n') == marker:
        # Skip marker and all following "set -g" lines
        i += 1
        while i < len(lines) and lines[i].startswith('set -g'):
            i += 1
        # Strip preceding blank separator
        if out and out[-1] == '\n':
            out.pop()
    else:
        out.append(lines[i])
        i += 1
with open(path, 'w') as fh:
    fh.writelines(out)
PYEOF
    log_info "ext_tmux_remove: removed amux-tmux-options block from ~/.tmux.conf"
    log_info "NOTE: live tmux options (focus-events, set-titles) were not reverted on the running server"
}

# ---------------------------------------------------------------------------
# §8.4 systemd
# ---------------------------------------------------------------------------

# ext_systemd_user <systemctl args…>
# The one place 'systemctl --user' is spelled. A shell that was not started by a
# login session (an agent's tool shell, cron, ssh without a PAM session) has no
# XDG_RUNTIME_DIR, and without it the user bus is unreachable even though the
# user manager is running (linger). Point at the standard runtime dir in that
# case instead of failing with "Failed to connect to bus".
# Callers gate on CLAUDE_INSTALL_NO_EXTERNAL themselves; this never runs in tests.
ext_systemd_user() {
    # EXT_RUNTIME_DIR_BASE exists for the tests; nothing else sets it.
    local runtime_dir="${EXT_RUNTIME_DIR_BASE:-/run/user}/$(id -u)"
    if [[ -z "${XDG_RUNTIME_DIR:-}" && -d "$runtime_dir" ]]; then
        XDG_RUNTIME_DIR="$runtime_dir" systemctl --user "$@"
    else
        systemctl --user "$@"
    fi
}

# ext_systemd_daemon_reload
# Runs 'systemctl --user daemon-reload'. Called after writing a unit file.
# Gated by CLAUDE_INSTALL_NO_EXTERNAL (systemctl escapes HOME).
ext_systemd_daemon_reload() {
    if [[ "${CLAUDE_INSTALL_NO_EXTERNAL:-}" == "1" ]]; then
        log_info "[NO_EXTERNAL] ext_systemd_daemon_reload: would run systemctl --user daemon-reload"
        return 0
    fi
    ext_systemd_user daemon-reload 2>/dev/null || true
    log_info "systemctl --user daemon-reload: done"
}

# ext_systemd_enable <unit>
# Enables a systemd user unit, (re)starts it, and runs loginctl enable-linger.
# Called only when the questions-listen sub-toggle is on (architecture §8.4).
#
# The restart is not optional: the unit is a resident process that imported the
# hook library at start, and this very run may have just replaced that library.
# Enabling without starting (the pre-task-45 behaviour) also left a freshly
# enabled listener dead until the next login.
# Gated by CLAUDE_INSTALL_NO_EXTERNAL.
ext_systemd_enable() {
    local unit="$1"

    if [[ "${CLAUDE_INSTALL_NO_EXTERNAL:-}" == "1" ]]; then
        log_info "[NO_EXTERNAL] ext_systemd_enable: would enable and restart ${unit} and loginctl enable-linger"
        return 0
    fi

    if ext_systemd_user enable "$unit" 2>/dev/null; then
        log_info "Enabled: $unit"
        QUESTIONS_LISTEN_SERVICE_ENABLED=true
    else
        log_warn "systemctl --user enable $unit failed"
    fi

    if ext_systemd_user restart "$unit" 2>/dev/null; then
        log_info "Restarted: $unit"
        QUESTIONS_LISTEN_SERVICE_RUNNING=true
    else
        log_warn "systemctl --user restart $unit failed — start it by hand: systemctl --user restart $unit"
    fi

    if command -v loginctl >/dev/null 2>&1; then
        loginctl enable-linger "$(id -un)" 2>/dev/null || true
        log_info "loginctl enable-linger: applied"
    fi
}

# ext_systemd_disable <unit>
# Disables a systemd user unit.
# Gated by CLAUDE_INSTALL_NO_EXTERNAL.
ext_systemd_disable() {
    local unit="$1"

    if [[ "${CLAUDE_INSTALL_NO_EXTERNAL:-}" == "1" ]]; then
        log_info "[NO_EXTERNAL] ext_systemd_disable: would disable ${unit}"
        return 0
    fi

    # --now: a disabled listener that kept running until logout was a toggle
    # that did not do what it said.
    ext_systemd_user disable --now "$unit" 2>/dev/null || true
    log_info "Disabled and stopped: $unit"
}

# ext_systemd_is_enabled <unit>
# Read-only probe: exits 0 if the unit is currently enabled, 1 otherwise.
# With CLAUDE_INSTALL_NO_EXTERNAL=1: logs and returns 1 (never enabled = false).
ext_systemd_is_enabled() {
    local unit="$1"

    if [[ "${CLAUDE_INSTALL_NO_EXTERNAL:-}" == "1" ]]; then
        log_info "[NO_EXTERNAL] ext_systemd_is_enabled: would check systemctl --user is-enabled ${unit}"
        return 1
    fi

    ext_systemd_user is-enabled "$unit" >/dev/null 2>&1
}

# ---------------------------------------------------------------------------
# §8 symlinks
# ---------------------------------------------------------------------------

# ext_symlink_add <target> <link>
# Creates a symlink at <link> pointing to <target> (ln -sf).
# Gated by CLAUDE_INSTALL_NO_EXTERNAL.
ext_symlink_add() {
    local target="$1" link="$2"

    if [[ "${CLAUDE_INSTALL_NO_EXTERNAL:-}" == "1" ]]; then
        log_info "[NO_EXTERNAL] ext_symlink_add: would create symlink ${link} -> ${target}"
        return 0
    fi

    ln -sf "$target" "$link"
    log_info "Symlinked: $link -> $target"
}

# ext_symlink_remove <link>
# Removes a symlink. No-op if <link> is not a symlink.
# Gated by CLAUDE_INSTALL_NO_EXTERNAL.
ext_symlink_remove() {
    local link="$1"

    if [[ "${CLAUDE_INSTALL_NO_EXTERNAL:-}" == "1" ]]; then
        log_info "[NO_EXTERNAL] ext_symlink_remove: would remove symlink ${link}"
        return 0
    fi

    if [[ -L "$link" ]]; then
        rm -f "$link"
        log_info "Removed symlink: $link"
    else
        log_info "ext_symlink_remove: ${link} is not a symlink — no-op"
    fi
}

# ---------------------------------------------------------------------------
# §8 sub-installer
# ---------------------------------------------------------------------------

# ext_run_installer <script> [args...]
# Wraps install-amux.sh. Delegates elevation entirely (install-amux.sh already
# implements the full privilege ladder including a 900 s interactive wait —
# brd constraint 2.6). No re-prompt, no output wrapping, no timeout added here.
# Gated by CLAUDE_INSTALL_NO_EXTERNAL.
ext_run_installer() {
    local script="$1"
    shift

    if [[ "${CLAUDE_INSTALL_NO_EXTERNAL:-}" == "1" ]]; then
        log_info "[NO_EXTERNAL] ext_run_installer: would run ${script} $*"
        return 0
    fi

    if [[ ! -x "$script" ]]; then
        log_error "ext_run_installer: ${script} is not executable"
        return 1
    fi

    "$script" "$@"
    local rc=$?
    [[ $rc -ne 0 ]] && log_warn "ext_run_installer: ${script} exited with status $rc"
    return $rc
}

# =============================================================================
# §7. Settings helpers — ownership-scoped merge and MCP management
# =============================================================================

# ---------------------------------------------------------------------------
# §7 / §4 ~/.claude.json backup helpers
# ---------------------------------------------------------------------------

# _backup_claude_json
# Takes a timestamped backup of ~/.claude.json into $BACKUP_DIR before the
# first write of this run. Idempotent — subsequent calls within the same run
# are no-ops, so the backup always reflects the pre-run state.
_backup_claude_json() {
    local claude_json="$HOME/.claude.json"
    if [[ -n "$CLAUDE_JSON_BACKUP_FILE" ]]; then
        return 0  # Already backed up this run — use the pre-run state
    fi
    if [[ ! -f "$claude_json" ]]; then
        return 0  # Nothing to back up
    fi
    mkdir -p "$BACKUP_DIR"
    CLAUDE_JSON_BACKUP_FILE="$BACKUP_DIR/claude.json.$(date +%Y%m%d_%H%M%S).bak"
    cp "$claude_json" "$CLAUDE_JSON_BACKUP_FILE"
    log_info "Backup created: $CLAUDE_JSON_BACKUP_FILE"
}

# _restore_claude_json_from_backup
# Restores ~/.claude.json from the backup taken by _backup_claude_json.
# No-op if no backup was taken (e.g. no write happened yet this run).
_restore_claude_json_from_backup() {
    if [[ -n "$CLAUDE_JSON_BACKUP_FILE" && -f "$CLAUDE_JSON_BACKUP_FILE" ]]; then
        cp "$CLAUDE_JSON_BACKUP_FILE" "$HOME/.claude.json"
        log_info "Restored ~/.claude.json from backup: $CLAUDE_JSON_BACKUP_FILE"
    fi
}

# ---------------------------------------------------------------------------
# §4 MCP server registration / de-registration
# ---------------------------------------------------------------------------

# _register_mcp_server <name> <script> <env_json>
# Registers (or updates) one MCP server in ~/.claude.json.
# - uv gate: returns 1 early if uv is not available
# - backup before first write of the run
# - atomic tmp→mv write
# - validate-then-replace; restore from backup on re-validation failure
# - foreign mcpServers entries are preserved
_register_mcp_server() {
    local name="$1"
    local script="$2"
    # Avoid ${3:-{}} — when $3 = "{}", the expansion appends a stray "}" producing
    # invalid JSON "{}}". Use an explicit test instead.
    local env_json
    if [[ -n "${3:-}" ]]; then env_json="$3"; else env_json="{}"; fi
    local claude_json="$HOME/.claude.json"

    if [[ "$UV_AVAILABLE" != true ]]; then
        log_warn "_register_mcp_server: uv not available — skipping MCP server registration: $name"
        return 1
    fi

    # Create if absent
    if [[ ! -f "$claude_json" ]]; then
        echo '{}' > "$claude_json"
    fi

    # Validate existing file
    if ! jq empty "$claude_json" 2>/dev/null; then
        log_warn "_register_mcp_server: ~/.claude.json is not valid JSON — skipping: $name"
        return 1
    fi

    # Backup before any write (§4 requirement — once per run)
    _backup_claude_json

    # Build merged content
    local tmp="$claude_json.tmp.$$"
    if ! jq --arg name "$name" \
            --arg script "$script" \
            --argjson env_json "$env_json" \
            '.mcpServers = (.mcpServers // {}) + {($name): {type: "stdio", command: "uv", args: ["run", "--script", $script], env: $env_json}}' \
            "$claude_json" > "$tmp" 2>/dev/null; then
        log_warn "_register_mcp_server: jq failed producing merged content for: $name"
        rm -f "$tmp"
        return 1
    fi

    # Validate output
    if ! jq empty "$tmp" 2>/dev/null; then
        log_warn "_register_mcp_server: merged content is not valid JSON — $name not registered"
        rm -f "$tmp"
        return 1
    fi

    mv "$tmp" "$claude_json"

    # Re-validate after write (§7.3 atomicity — same discipline as settings.json)
    if ! jq empty "$claude_json" 2>/dev/null; then
        log_error "_register_mcp_server: re-validation failed after writing $name. Restoring backup and aborting..."
        _restore_claude_json_from_backup
        exit 1
    fi

    log_info "MCP server registered in ~/.claude.json: $name (uv run --script $script)"
    return 0
}

# _deregister_mcp_server <name>
# Removes one MCP server from ~/.claude.json by key.
# Foreign mcpServers entries are left untouched.
# No-op if the server is not registered or ~/.claude.json does not exist.
_deregister_mcp_server() {
    local name="$1"
    local claude_json="$HOME/.claude.json"

    if [[ ! -f "$claude_json" ]]; then
        log_info "_deregister_mcp_server: ~/.claude.json absent — nothing to remove for: $name"
        return 0
    fi

    if ! jq empty "$claude_json" 2>/dev/null; then
        log_warn "_deregister_mcp_server: ~/.claude.json is not valid JSON — skipping: $name"
        return 1
    fi

    # No-op if not registered
    if ! jq -e --arg name "$name" '.mcpServers[$name]' "$claude_json" >/dev/null 2>&1; then
        log_info "_deregister_mcp_server: $name not found in ~/.claude.json — no-op"
        return 0
    fi

    _backup_claude_json

    local tmp="$claude_json.tmp.$$"
    if ! jq --arg name "$name" 'del(.mcpServers[$name])' "$claude_json" > "$tmp" 2>/dev/null; then
        log_warn "_deregister_mcp_server: jq failed removing $name from ~/.claude.json"
        rm -f "$tmp"
        return 1
    fi

    if ! jq empty "$tmp" 2>/dev/null; then
        log_warn "_deregister_mcp_server: merged content is not valid JSON — $name not removed"
        rm -f "$tmp"
        return 1
    fi

    mv "$tmp" "$claude_json"

    if ! jq empty "$claude_json" 2>/dev/null; then
        log_error "_deregister_mcp_server: re-validation failed after removing $name. Restoring backup and aborting..."
        _restore_claude_json_from_backup
        exit 1
    fi

    log_info "MCP server de-registered from ~/.claude.json: $name"
    return 0
}

# ---------------------------------------------------------------------------
# §7.1 Hooks merge — ownership-scoped (identifies entries by command)
# ---------------------------------------------------------------------------

# _merge_hooks_owned <current_settings_json> <hooks_json> <hooks_dir>
# Merges the per-feature HOOKS_JSON into the existing settings.json hooks,
# ownership-scoped. An entry is ours if a hooks[].command runs a script in
# $hooks_dir; ownership is keyed by (event, script), not by event: several
# features share UserPromptSubmit / Stop / SessionEnd / Notification
# (amux, telegram, keep-awake), and a feature may be installed alone.
#
# Rules (architecture §7.1):
# - For every event in HOOKS_JSON: drop our entries that run a script this
#   run re-wires on that event, and our entries whose script is no longer one
#   of REQUIRED_HOOKS (renamed/retired); append the new entries.
# - Our entries for scripts not being re-wired (a kept feature) survive in place.
# - Foreign entries always survive, in order.
# - Returns the full settings JSON with merged hooks on stdout.
_merge_hooks_owned() {
    local current="$1"   # full settings.json string
    local new_hooks="$2" # HOOKS_JSON built by feature installs
    local hooks_dir="$3" # GLOBAL_HOOKS_DIR
    local known
    known=$(printf '%s\n' "${REQUIRED_HOOKS[@]}" | jq -R . | jq -s .)

    echo "$current" | jq \
        --argjson nh "$new_hooks" \
        --argjson known "$known" \
        --arg hdir "$hooks_dir" \
        '
        # Script basenames in $hdir that this entry runs ([] = foreign entry).
        def our_scripts: [.hooks // [] | .[] | .command // ""
                          | select(contains($hdir + "/"))
                          | split($hdir + "/")[1:][] | split(" ")[0]
                          | rtrimstr("\"") | rtrimstr("\u0027") | rtrimstr(";")] | unique;

        reduce ($nh | keys[]) as $ev (.;
            ([$nh[$ev][] | our_scripts[]] | unique) as $rewired |
            if ($nh[$ev] | length) == 0 then .
            else
                .hooks[$ev] = (
                    (.hooks[$ev] // [] | map(select(
                        our_scripts as $s |
                        ($s | length) == 0 or
                        ((($s - $rewired) == $s) and (($s - $known) | length) == 0)
                    ))) + $nh[$ev]
                )
            end)
        '
}

# ---------------------------------------------------------------------------
# §7.2 Permissions merge — union and overwrite modes
# ---------------------------------------------------------------------------

# _merge_permissions_union <current_settings_json> <new_allow_json> <new_deny_json> <new_ask_json>
# Set-union merge: existing entries are preserved; new entries are appended only
# if not already present. Sets globals PERMISSIONS_ADDED_ALLOW and
# PERMISSIONS_ADDED_DENY with the actually-added subsets (for the manifest).
# Also folds in legacy allowedTools / disallowedTools keys.
# Returns the merged settings JSON on stdout.
_merge_permissions_union() {
    local current="$1"
    local new_allow="$2"
    local new_deny="$3"
    local new_ask="$4"

    # Compute added subsets (items in new_* that are not already in existing)
    PERMISSIONS_ADDED_ALLOW=$(echo "$current" | jq \
        --argjson na "$new_allow" \
        '(.allowedTools // .permissions.allow // []) as $existing |
         $na | map(select(. as $x | $existing | any(.[]; . == $x) | not))')

    PERMISSIONS_ADDED_DENY=$(echo "$current" | jq \
        --argjson nd "$new_deny" \
        '(.disallowedTools // .permissions.deny // []) as $existing |
         $nd | map(select(. as $x | $existing | any(.[]; . == $x) | not))')

    # Produce merged settings with union applied
    echo "$current" | jq \
        --argjson added_allow "$PERMISSIONS_ADDED_ALLOW" \
        --argjson added_deny  "$PERMISSIONS_ADDED_DENY" \
        --argjson new_ask     "$new_ask" \
        '(.allowedTools // .permissions.allow // []) as $ex_allow |
         (.disallowedTools // .permissions.deny // []) as $ex_deny |
         (.permissions.ask // []) as $ex_ask |
         ($new_ask | map(select(. as $x | $ex_ask | any(.[]; . == $x) | not))) as $added_ask |
         del(.allowedTools, .disallowedTools) |
         # Only allow/deny/ask are ours: defaultMode, additionalDirectories
         # and any other permissions key survive the merge.
         .permissions = ((.permissions // {}) + {
             allow: ($ex_allow + $added_allow),
             deny:  ($ex_deny  + $added_deny),
             ask:   ($ex_ask   + $added_ask)
         })'
}

# _merge_permissions_overwrite <current_settings_json> <new_allow_json> <new_deny_json> <new_ask_json>
# Overwrite mode: replaces the permissions block wholesale (today's semantics).
# Reports the count of allow entries being discarded before writing.
# Sets PERMISSIONS_ADDED_ALLOW / PERMISSIONS_ADDED_DENY to empty arrays (nothing
# to track for uninstall in overwrite mode).
# Also folds in legacy allowedTools / disallowedTools keys.
# Returns the merged settings JSON on stdout.
_merge_permissions_overwrite() {
    local current="$1"
    local new_allow="$2"
    local new_deny="$3"
    local new_ask="$4"

    # Count entries being discarded (in existing but NOT in new_allow)
    local discarded_count
    discarded_count=$(echo "$current" | jq \
        --argjson na "$new_allow" \
        '(.allowedTools // .permissions.allow // []) |
         map(select(. as $x | $na | any(.[]; . == $x) | not)) | length')

    if [[ "$discarded_count" -gt 0 ]]; then
        log_warn "permissions-allowlist overwrite: discarding $discarded_count existing allow entries not in project config" >&2
    fi

    PERMISSIONS_ADDED_ALLOW='[]'
    PERMISSIONS_ADDED_DENY='[]'

    echo "$current" | jq \
        --argjson allowed    "$new_allow" \
        --argjson disallowed "$new_deny" \
        --argjson ask        "$new_ask" \
        'del(.allowedTools, .disallowedTools) |
         .permissions = ((.permissions // {}) + {allow: $allowed, deny: $disallowed, ask: $ask})'
}

# =============================================================================
# Settings build and write (validate-then-replace discipline)
# =============================================================================

build_and_write_settings() {
    # Extract permissions from project config (for permissions-allowlist feature)
    local allowed_tools disallowed_tools ask_tools
    allowed_tools=$(jq '.allowedTools // .permissions.allow // []' "$PROJECT_CONFIG")
    disallowed_tools=$(jq '.disallowedTools // .permissions.deny // []' "$PROJECT_CONFIG")
    ask_tools=$(jq '.permissions.ask // []' "$PROJECT_CONFIG")

    local allowed_count disallowed_count ask_count
    allowed_count=$(echo "$allowed_tools" | jq 'length')
    disallowed_count=$(echo "$disallowed_tools" | jq 'length')
    ask_count=$(echo "$ask_tools" | jq 'length')
    log_info "Found $allowed_count allowed tools, $disallowed_count disallowed tools, and $ask_count ask tools in project config"

    # Start with current global config
    local merged
    merged=$(jq '.' "$GLOBAL_CONFIG") || {
        log_error "Failed to read global config: $GLOBAL_CONFIG"
        exit 1
    }
    if [[ -z "$merged" ]] || ! echo "$merged" | jq empty 2>/dev/null; then
        log_error "Global config read produced invalid JSON. Restoring from backup..."
        cp "$BACKUP_FILE" "$GLOBAL_CONFIG"
        exit 1
    fi

    # permissions-allowlist feature contribution (§7.2 union / overwrite)
    if [[ "${PERMISSIONS_ALLOWLIST_SELECTED:-false}" == true ]]; then
        if [[ "${PERMISSIONS_ALLOWLIST_MODE:-union}" == "overwrite" ]]; then
            merged=$(_merge_permissions_overwrite "$merged" "$allowed_tools" "$disallowed_tools" "$ask_tools")
            # Reset globals: _merge_permissions_overwrite sets them inside a subshell
            # so they are lost; explicitly set them in the parent scope.
            PERMISSIONS_ADDED_ALLOW='[]'
            PERMISSIONS_ADDED_DENY='[]'
            log_info "Permissions merged (overwrite): $allowed_count allow, $disallowed_count deny, $ask_count ask entries"
        else
            # Compute added subsets in parent scope BEFORE calling the merge function
            # in a subshell. Bash subshells cannot propagate variable assignments back
            # to the parent, so PERMISSIONS_ADDED_ALLOW / PERMISSIONS_ADDED_DENY must
            # be set here, not inside _merge_permissions_union.
            PERMISSIONS_ADDED_ALLOW=$(echo "$merged" | jq \
                --argjson na "$allowed_tools" \
                '(.allowedTools // .permissions.allow // []) as $existing |
                 $na | map(select(. as $x | $existing | any(.[]; . == $x) | not))')
            PERMISSIONS_ADDED_DENY=$(echo "$merged" | jq \
                --argjson nd "$disallowed_tools" \
                '(.disallowedTools // .permissions.deny // []) as $existing |
                 $nd | map(select(. as $x | $existing | any(.[]; . == $x) | not))')
            merged=$(_merge_permissions_union "$merged" "$allowed_tools" "$disallowed_tools" "$ask_tools")
            local added_allow_count added_deny_count
            added_allow_count=$(echo "$PERMISSIONS_ADDED_ALLOW" | jq 'length')
            added_deny_count=$(echo "$PERMISSIONS_ADDED_DENY" | jq 'length')
            log_info "Permissions merged (union): +${added_allow_count} allow, +${added_deny_count} deny added"
        fi
    fi

    # hooks contribution — ownership-scoped merge (§7.1).
    # This replaces the old '. + {hooks: $hooks}' wholesale write.
    # Foreign hook entries (command does not reference GLOBAL_HOOKS_DIR) survive.
    if [[ -n "$HOOKS_JSON" && "$HOOKS_JSON" != '{}' ]]; then
        merged=$(_merge_hooks_owned "$merged" "$HOOKS_JSON" "$GLOBAL_HOOKS_DIR")
        log_info "Hooks configuration merged (ownership-scoped)"
        if echo "$HOOKS_JSON" | jq -e '.PreToolUse' >/dev/null 2>&1; then
            log_info "  - PreToolUse: python3 $GLOBAL_HOOKS_DIR/pretool_hook.py"
        fi
        if echo "$HOOKS_JSON" | jq -e '.PermissionRequest' >/dev/null 2>&1; then
            log_info "  - PermissionRequest: python3 $GLOBAL_HOOKS_DIR/permission_request_hook.py"
        fi
        if echo "$HOOKS_JSON" | jq -e '.PostToolUse' >/dev/null 2>&1; then
            log_info "  - PostToolUse: python3 $GLOBAL_HOOKS_DIR/posttool_hook.py"
        fi
        if echo "$HOOKS_JSON" | jq -e '.Notification' >/dev/null 2>&1; then
            log_info "  - Notification (matchers: $(echo "$HOOKS_JSON" | jq -r '[.Notification // [] | .[].matcher] | join(", ")'))"
        fi
        if echo "$HOOKS_JSON" | jq -e '.Stop' >/dev/null 2>&1; then
            log_info "  - Stop: $(echo "$HOOKS_JSON" | jq -r --arg d "$GLOBAL_HOOKS_DIR/" '[.Stop[].hooks[].command | split($d)[1] | split(" ")[0]] | join(", ")')"
        fi
    fi

    # statusline contribution
    if [[ "${STATUSLINE_INSTALLED:-false}" == true ]]; then
        merged=$(echo "$merged" | jq \
            --arg cmd "python3 $GLOBAL_STATUSLINE_DIR/statusline.py" \
            '. + {statusLine: {type: "command", command: $cmd, refreshInterval: 30}}')
        log_info "StatusLine configuration merged:"
        log_info "  - command: python3 $GLOBAL_STATUSLINE_DIR/statusline.py"
        log_info "  - refreshInterval: 30"
    fi

    # subagentStatusLine is deprecated in favour of the agent-rows mod. Only the
    # statusline feature ever wrote it, so drop it on every install, selected or not.
    if echo "$merged" | jq -e 'has("subagentStatusLine")' >/dev/null 2>&1; then
        merged=$(echo "$merged" | jq 'del(.subagentStatusLine)')
        log_info "Removed deprecated settings key: subagentStatusLine (replaced by the agent-rows mod)"
    fi

    # Uninstall settings mutations (§4, 29-05)
    if [[ -n "$UNINSTALL_SETTINGS_KEYS" || -n "$UNINSTALL_HOOK_SCRIPTS" || "$UNINSTALL_PERMISSIONS_REMOVE" == true ]]; then
        log_info "Applying uninstall settings changes..."
        merged=$(_apply_uninstall_to_settings "$merged")
    fi

    # Validate merged JSON (§7.3 atomicity — build, validate, write, re-validate)
    if [[ -z "$merged" ]] || ! echo "$merged" | jq empty 2>/dev/null; then
        log_error "Merged settings.json is not valid JSON! Restoring from backup..."
        cp "$BACKUP_FILE" "$GLOBAL_CONFIG"
        exit 1
    fi

    # Write merged config
    echo "$merged" | jq '.' > "$GLOBAL_CONFIG"
    log_info "Global config updated: $GLOBAL_CONFIG"

    # Re-validate after write
    if ! jq empty "$GLOBAL_CONFIG" 2>/dev/null; then
        log_error "settings.json re-validation failed after write! Restoring from backup..."
        cp "$BACKUP_FILE" "$GLOBAL_CONFIG"
        exit 1
    fi
}

# =============================================================================
# claude plugin step — the agent-rows (epic 54) and session-hud mods
# =============================================================================

CLAUDE_MODS=(agent-rows session-hud)   # plugins/<name>, installed as <name>@claude-hooks

# _claude_plugin_bin
# Sets CLAUDE_PLUGIN_BIN to the claude executable to use, or returns 1 with
# CLAUDE_MODS_STATUS set. (Not a $(...) call: it must set globals and log.)
# CLAUDE_BIN overrides PATH lookup (the test seam). With
# CLAUDE_INSTALL_NO_EXTERNAL=1 and no CLAUDE_BIN, the real claude is never
# called: the plugin config lives outside the files this installer owns.
_claude_plugin_bin() {
    if [[ -z "${CLAUDE_BIN:-}" && "${CLAUDE_INSTALL_NO_EXTERNAL:-}" == "1" ]]; then
        log_info "[NO_EXTERNAL] claude plugin step skipped (set CLAUDE_BIN to exercise it)"
        CLAUDE_MODS_STATUS="skipped (CLAUDE_INSTALL_NO_EXTERNAL)"
        return 1
    fi
    local bin="${CLAUDE_BIN:-claude}"
    if [[ "$bin" != */* ]]; then
        bin=$(command -v "$bin" 2>/dev/null) || bin=""
    fi
    if [[ -z "$bin" || ! -x "$bin" ]]; then
        log_warn "claude CLI not found — the Claude Code mods are not installed (install claude, then re-run install.sh)"
        CLAUDE_MODS_STATUS="not installed (claude CLI not found)"
        return 1
    fi
    CLAUDE_PLUGIN_BIN="$bin"
}

# _claude_plugin_run <claude> <args...>
# Runs one claude plugin command; a failure warns and returns 1, never aborts.
_claude_plugin_run() {
    local claude="$1"; shift
    log_info "claude $*"
    local out
    if ! out=$("$claude" "$@" 2>&1 </dev/null); then
        log_warn "claude $* failed: $(printf '%s' "$out" | tail -n 3 | tr '\n' ' ')"
        return 1
    fi
    return 0
}

# _norm_path <path> — resolved, trailing-slash-free form for comparison; falls
# back to the slash-stripped raw string when the path no longer exists.
_norm_path() {
    local p="$1" r
    while [[ "${#p}" -gt 1 && "$p" == */ ]]; do p="${p%/}"; done
    if [[ -n "$p" ]] && r=$(readlink -f -- "$p" 2>/dev/null) && [[ -n "$r" ]]; then
        printf '%s' "$r"
    else
        printf '%s' "$p"
    fi
}

# _claude_plugin_install <claude>
# Idempotent: adds the checkout as marketplace "claude-hooks" and installs
# each of CLAUDE_MODS from it; changes nothing that is already in place.
_claude_plugin_install() {
    local claude="$1" mkt_json plugins_json mkt_path mod
    local ok=true

    # `list --json` entries: {name, source: "directory", path, installLocation}
    if ! mkt_json=$("$claude" plugin marketplace list --json 2>/dev/null </dev/null) \
       || ! echo "$mkt_json" | jq -e 'type == "array"' >/dev/null 2>&1; then
        log_warn "Could not read 'claude plugin marketplace list --json' — leaving the Claude Code mods alone"
        CLAUDE_MODS_STATUS="not installed (marketplace list failed)"
        return 0
    fi
    mkt_path=$(echo "$mkt_json" | jq -r --arg n "claude-hooks" \
        '[.[] | select(.name == $n)] | if length == 0 then "::absent::"
         else (.[0] | if .source == "directory" then (.path // "") else "::other::" end) end')
    if [[ "$mkt_path" != "::absent::" && "$mkt_path" != "::other::" \
          && "$(_norm_path "$mkt_path")" == "$(_norm_path "$SCRIPT_DIR")" ]]; then
        log_info "Marketplace claude-hooks already points at $SCRIPT_DIR"
    else
        if [[ "$mkt_path" != "::absent::" ]]; then
            log_info "Marketplace claude-hooks points elsewhere ($mkt_path) — re-adding from $SCRIPT_DIR"
            _claude_plugin_run "$claude" plugin marketplace remove claude-hooks || ok=false
        fi
        if [[ "$ok" == true ]]; then
            _claude_plugin_run "$claude" plugin marketplace add "$SCRIPT_DIR" --scope user || ok=false
        fi
    fi

    # `list --json` entries: {id: "name@marketplace", scope, enabled, ...}
    if [[ "$ok" == true ]]; then
        if ! plugins_json=$("$claude" plugin list --json 2>/dev/null </dev/null) \
           || ! echo "$plugins_json" | jq -e 'type == "array"' >/dev/null 2>&1; then
            log_warn "Could not read 'claude plugin list --json' — leaving the Claude Code mods alone"
            ok=false
        else
            for mod in "${CLAUDE_MODS[@]}"; do
                if echo "$plugins_json" | jq -e --arg id "$mod@claude-hooks" '[.[] | select(.id == $id and .scope == "user")] | length > 0' >/dev/null 2>&1; then
                    log_info "Plugin $mod@claude-hooks already installed"
                else
                    _claude_plugin_run "$claude" plugin install "$mod@claude-hooks" --scope user || ok=false
                fi
            done
        fi
    fi

    if [[ "$ok" == true ]]; then
        CLAUDE_MODS_STATUS="installed (read live from $SCRIPT_DIR/plugins)"
    else
        CLAUDE_MODS_STATUS="not installed (a claude plugin call failed — see warnings)"
    fi
}

# _claude_plugin_uninstall <claude>
_claude_plugin_uninstall() {
    local claude="$1" ok=true mod plugins_json
    # An install from before a mod existed does not have it: skip that one. With
    # no readable list, try them all.
    plugins_json=$("$claude" plugin list --json 2>/dev/null </dev/null) || plugins_json=""
    for mod in "${CLAUDE_MODS[@]}"; do
        if echo "$plugins_json" | jq -e --arg id "$mod@claude-hooks" 'type == "array" and all(.[]; .id != $id or .scope != "user")' >/dev/null 2>&1; then
            log_info "Plugin $mod@claude-hooks is not installed"
            continue
        fi
        _claude_plugin_run "$claude" plugin uninstall "$mod@claude-hooks" --scope user || ok=false
    done
    _claude_plugin_run "$claude" plugin marketplace remove claude-hooks || ok=false
    if [[ "$ok" == true ]]; then
        CLAUDE_MODS_STATUS="removed"
    else
        CLAUDE_MODS_STATUS="removal incomplete (a claude plugin call failed — see warnings)"
    fi
}

# _claude_plugin_step
# Runs after build_and_write_settings. Belongs to the statusline feature: acts
# only when that feature was installed/updated (install) or uninstalled.
# A failure here warns; it never fails the install or restores the settings backup.
_claude_plugin_step() {
    local action="${FEATURE_ACTIONS[statusline]:-skip}" state="${FEATURE_STATE[statusline]:-skipped}"
    local want=""
    if [[ ( "$action" == install || "$action" == update ) \
          && "$state" == installed && "$STATUSLINE_INSTALLED" == true ]]; then
        want=install
    elif [[ "$action" == uninstall && "$state" != failed ]]; then
        want=uninstall
    else
        return 0
    fi
    log_step "Claude Code mods (claude plugin)"
    CLAUDE_PLUGIN_BIN=""
    _claude_plugin_bin || return 0
    if [[ "$want" == install ]]; then
        _claude_plugin_install "$CLAUDE_PLUGIN_BIN"
    else
        _claude_plugin_uninstall "$CLAUDE_PLUGIN_BIN"
    fi
    return 0
}

# =============================================================================
# §6. EXECUTOR — guarded runner, module closure, dependency refusal
# =============================================================================

# _run_feature_guarded <function_name> <feature_id>
# Runs a feature install/uninstall function with failure isolation.
#
# Architecture §6.2 requires two properties simultaneously:
# 1. Inside a feature, the feature's own body stops at its first failure.
# 2. A failing feature does not abort the outer loop.
#
# We achieve this by temporarily enabling set -e around the function call.
# The `||` after the call prevents set -e from killing the script on failure,
# but set -e still applies INSIDE the function body because bash restores the
# -e flag within function scope when it was set before the call.
#
# We do NOT use a subshell because feature_*_install functions set global
# variables (HOOKS_JSON, STATUSLINE_INSTALLED, etc.) that must propagate back.
_run_feature_guarded() {
    local fn="$1"
    local id="$2"
    local rc=0
    # Enable set -e so the function body is fail-fast.
    # The || captures non-zero without aborting the script.
    # Inside $fn, set -e is inherited so any failing command inside the function
    # causes the function to return immediately with that failure code.
    set -e
    $fn && rc=0 || rc=$?
    set +e
    return $rc
}

# _compute_module_closure
# Computes the set of modules needed by all features with action install,
# update, or keep — then copies them fresh. This is the module closure
# (architecture §6.3, brd D3, invariant 3).
_compute_and_install_module_closure() {
    local -A closure_modules=()
    local id action modules_fn modules mod

    for id in "${FEATURES[@]}"; do
        action="${FEATURE_ACTIONS[$id]:-skip}"
        if [[ "$action" == "install" || "$action" == "update" || "$action" == "keep" ]]; then
            modules_fn="feature_${id//-/_}_modules"
            if declare -f "$modules_fn" >/dev/null 2>&1; then
                modules="$($modules_fn)"
                for mod in $modules; do
                    closure_modules["$mod"]=1
                done
            fi
        fi
    done

    if [[ ${#closure_modules[@]} -eq 0 ]]; then
        log_info "Module closure: empty (no features with install/update/keep)"
        return 0
    fi

    # The closure is non-empty, so this run is about to put hook modules on
    # disk. That -- not merely being invoked -- is what makes a TOML parser a
    # hard requirement. An uninstall-only run lands in the early return above
    # and never gets here.
    _require_toml_parser

    mkdir -p "$GLOBAL_HOOKS_DIR"
    local installed_count=0
    for mod in "${!closure_modules[@]}"; do
        if [[ -f "$PROJECT_HOOKS_DIR/$mod" ]]; then
            cp "$PROJECT_HOOKS_DIR/$mod" "$GLOBAL_HOOKS_DIR/"
            chmod +x "$GLOBAL_HOOKS_DIR/$mod"
            installed_count=$((installed_count + 1))
            # A "keep" feature never reaches _install_modules, so the closure is
            # the only place its modules get recorded for the smoke test. A keep
            # run still copies them fresh from the repo, which is exactly when a
            # newly broken module would ship unnoticed.
            INSTALLED_MODULES+=("$mod")
        else
            log_warn "Module closure: $mod not found in $PROJECT_HOOKS_DIR"
        fi
    done
    log_info "Module closure: refreshed $installed_count modules"
}

# _refcounted_module_removal <uninstalled_feature_id>
# For each module the uninstalled feature owns, checks if any still-installed
# feature also owns it. Deletes the module only if no owner remains.
# This is the refcount logic (brd D4, invariant 4).
#
# "Still installed" means: the feature is NOT being uninstalled in this run,
# AND either (a) it is being installed/updated/kept in this run, or (b) its
# probe returns true (it was installed by a previous run and is not being
# touched in this run). This handles the case where --uninstall <X> is run
# alone without --only for other features.
_refcounted_module_removal() {
    local uninstalled_id="$1"
    local modules_fn="feature_${uninstalled_id//-/_}_modules"
    if ! declare -f "$modules_fn" >/dev/null 2>&1; then
        return 0
    fi
    local modules="$($modules_fn)"
    [[ -z "$modules" ]] && return 0

    local mod owner_ids owner still_owned
    for mod in $modules; do
        owner_ids="${MODULE_OWNERS[$mod]:-}"
        [[ -z "$owner_ids" ]] && continue

        still_owned=false
        for owner in $owner_ids; do
            [[ "$owner" == "$uninstalled_id" ]] && continue
            # Check if this owner is still installed (not being uninstalled)
            local owner_action="${FEATURE_ACTIONS[$owner]:-skip}"
            if [[ "$owner_action" == "uninstall" ]]; then
                continue  # This owner is also being uninstalled
            fi
            # Owner is still installed if: it has an active action in this run,
            # OR it was previously installed and we're not touching it.
            if [[ "$owner_action" == "install" || "$owner_action" == "update" || "$owner_action" == "keep" ]]; then
                still_owned=true
                break
            fi
            # Check if the owner was installed by a previous run (probe or manifest)
            local owner_probe_fn="feature_${owner//-/_}_probe"
            if declare -f "$owner_probe_fn" >/dev/null 2>&1 && $owner_probe_fn 2>/dev/null; then
                still_owned=true
                break
            fi
            # Also check manifest state
            if [[ -f "$MANIFEST_FILE" ]]; then
                local manifest_state
                manifest_state=$(jq -r --arg id "$owner" '.features[$id].state // "skipped"' "$MANIFEST_FILE" 2>/dev/null || echo "skipped")
                if [[ "$manifest_state" == "installed" ]]; then
                    still_owned=true
                    break
                fi
            fi
        done

        if [[ "$still_owned" == false ]]; then
            if [[ -f "$GLOBAL_HOOKS_DIR/$mod" ]]; then
                rm -f "$GLOBAL_HOOKS_DIR/$mod"
                log_info "  Removed module: $mod (no remaining owners)"
            fi
        else
            log_info "  Kept module: $mod (still owned by other features)"
        fi
    done
}

# _check_dependency_refusal
# Checks that no feature being uninstalled is required by a still-installed
# feature. Returns 1 and names the dependent if violated (architecture §5.1).
#
# A feature is "still installed" if:
# - It has an active action (install/update/keep) in this run, OR
# - It is not being uninstalled and its probe returns true (installed by a prior run)
_check_dependency_refusal() {
    local id action req_fn reqs req
    for id in "${FEATURES[@]}"; do
        action="${FEATURE_ACTIONS[$id]:-skip}"
        [[ "$action" != "uninstall" ]] && continue

        # Check if any other feature that REQUIRES this one is in the current
        # plan as install/update/keep. Features passively installed from a prior
        # run (action=skip) do NOT block the uninstall — the user is responsible
        # for uninstalling dependents separately or at the same time.
        #
        # This matches the selector's behavior (29-06): the selector prevents
        # setting a prerequisite to Uninstall when a dependent is Install/Update/Keep
        # in the same plan. The --only/--without paths bypass the selector, so
        # this check enforces the same constraint.
        local fid fid_action
        for fid in "${FEATURES[@]}"; do
            [[ "$fid" == "$id" ]] && continue
            fid_action="${FEATURE_ACTIONS[$fid]:-skip}"

            # Only refuse for features actively in the plan
            [[ "$fid_action" == "install" || "$fid_action" == "update" || "$fid_action" == "keep" ]] || continue

            req_fn="feature_${fid//-/_}_requires"
            if declare -f "$req_fn" >/dev/null 2>&1; then
                reqs="$($req_fn)"
                for req in $reqs; do
                    if [[ "$req" == "$id" ]]; then
                        log_error "Cannot uninstall '$id': feature '$fid' requires it and is ${fid_action}"
                        return 1
                    fi
                done
            fi
        done
    done
    return 0
}

# _remove_hooks_for_uninstalled_features
# Removes our hook entries from settings.json for events owned by uninstalled
# features. Removes Notification entries by matcher for uninstalled features.
# Also removes top-level settings keys marked for removal.
_apply_uninstall_to_settings() {
    local merged="$1"
    local tmp_merged

    # NOTE: all log_info calls here go to stderr (>&2) because this function's
    # stdout is captured via $() — any log output on stdout would corrupt the
    # returned JSON.

    # Remove top-level settings keys
    for key in $UNINSTALL_SETTINGS_KEYS; do
        tmp_merged=$(echo "$merged" | jq --arg k "$key" 'del(.[$k])') || true
        if [[ -n "$tmp_merged" ]] && echo "$tmp_merged" | jq empty 2>/dev/null; then
            merged="$tmp_merged"
            log_info "  Removed settings key: $key" >&2
        fi
    done

    # Remove our hook entries that run an uninstalled feature's scripts, on any
    # event. Ownership is per script, not per event: amux and keep-awake both
    # own Stop entries, and uninstalling one must leave the other's in place.
    if [[ -n "$UNINSTALL_HOOK_SCRIPTS" ]]; then
        local rm_scripts
        rm_scripts=$(printf '%s\n' $UNINSTALL_HOOK_SCRIPTS | jq -R . | jq -s .)
        tmp_merged=$(echo "$merged" | jq \
            --argjson rm "$rm_scripts" \
            --arg hdir "$GLOBAL_HOOKS_DIR" \
            '
            def our_scripts: [.hooks // [] | .[] | .command // ""
                              | select(contains($hdir + "/"))
                              | split($hdir + "/")[1:][] | split(" ")[0]
                              | rtrimstr("\"") | rtrimstr("\u0027") | rtrimstr(";")] | unique;
            # Only arrays: a malformed event value is left alone, not fatal.
            # Only an array this removal emptied is deleted.
            if (.hooks | type) == "object" then
                .hooks |= with_entries(
                    if (.value | type) == "array" then
                        (.value | map(select(our_scripts as $s | ($s - $rm) == $s))) as $kept |
                        if ($kept | length) == 0 and (.value | length) > 0
                        then .value = null else .value = $kept end
                    else . end
                ) | .hooks |= with_entries(select(.value != null))
            else . end
            ') || true
        if [[ -n "$tmp_merged" ]] && echo "$tmp_merged" | jq empty 2>/dev/null; then
            merged="$tmp_merged"
            log_info "  Removed hook entries for: $UNINSTALL_HOOK_SCRIPTS" >&2
        fi
    fi

    # Remove permissions entries we added
    if [[ "$UNINSTALL_PERMISSIONS_REMOVE" == true ]]; then
        tmp_merged=$(echo "$merged" | jq \
            --argjson remove_allow "$UNINSTALL_PERMISSIONS_ALLOW" \
            --argjson remove_deny "$UNINSTALL_PERMISSIONS_DENY" \
            '.permissions.allow = ([.permissions.allow // [] | .[] | select(. as $x | $remove_allow | any(.[]; . == $x) | not)]) |
             .permissions.deny  = ([.permissions.deny  // [] | .[] | select(. as $x | $remove_deny  | any(.[]; . == $x) | not)])') || true
        if [[ -n "$tmp_merged" ]] && echo "$tmp_merged" | jq empty 2>/dev/null; then
            merged="$tmp_merged"
            log_info "  Subtracted permissions entries" >&2
        fi
    fi

    echo "$merged"
}

# =============================================================================
# Dependency checks
# =============================================================================

# Oldest Python the hook modules run on. The hooks are invoked as bare
# "python3" (see the settings.json commands built above), so the interpreter
# checked here is the one Claude Code will actually use at hook-fire time --
# a pyenv/conda/venv shim on PATH is what counts, not /usr/bin/python3.
MIN_PYTHON_MINOR=9

_check_dependencies() {
    if ! command -v jq &> /dev/null; then
        log_error "jq is required but not installed. Install with: sudo apt install jq"
        exit 1
    fi
    if ! command -v python3 &> /dev/null; then
        log_error "python3 is required but not installed."
        exit 1
    fi

    local py_version py_path
    py_version="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || echo "unknown")"
    py_path="$(command -v python3)"

    if ! python3 -c "import sys; sys.exit(0 if sys.version_info >= (3, $MIN_PYTHON_MINOR) else 1)" 2>/dev/null; then
        log_error "python3 is $py_version, but the hooks require 3.$MIN_PYTHON_MINOR or newer."
        log_error "  Interpreter: $py_path"
        log_error "  Hooks run as bare 'python3', so a pyenv/conda/venv shim on PATH is what counts here."
        exit 1
    fi

    # Not fatal here -- see _require_toml_parser for why this only hard-fails on
    # a run that installs modules. This is the early heads-up.
    if ! python3 -c "import importlib.util as u, sys; sys.exit(0 if (u.find_spec('tomllib') or u.find_spec('tomli')) else 1)" 2>/dev/null; then
        log_warn "python3 is $py_version and has no TOML parser — the hooks cannot run."
        log_warn "  Interpreter: $py_path"
        log_warn "  Install 'tomli' (or use Python 3.11+) before installing anything."
    fi

    if command -v uv &> /dev/null; then
        UV_AVAILABLE=true
    else
        UV_AVAILABLE=false
        log_warn "uv not found — the context-usage and permissions MCP servers will not be installed."
        log_warn "Install with: curl -LsSf https://astral.sh/uv/install.sh | sh"
    fi
}

# A TOML parser is needed to *run* the hooks, not to manage them. tomllib is
# stdlib only from 3.11; on 3.9/3.10 the hooks fall back to the 'tomli'
# backport. Without either, every hook that reads a .toml config (profiles,
# roles, questions, relay) dies at import time -- and an import-time failure
# takes the whole hook down, not just the TOML-reading part of it.
#
# Deliberately not in _check_dependencies: that runs on every invocation,
# including `--uninstall` and `disable`, and refusing to *remove* hooks because
# the interpreter cannot *run* them leaves a user whose PATH moved after install
# with tracebacking hooks and no way to take them out. Called from
# _compute_and_install_module_closure instead, once the closure is known to be
# non-empty -- the first moment the run is about to put a module on disk, and
# still before any cp. Note that reaching the closure is not enough on its own:
# an uninstall-only run gets there too and finds the closure empty.
#
# _check_dependencies warns about a missing parser so an interactive run says so
# up front rather than after the whole checklist; only this is fatal.
_require_toml_parser() {
    if python3 -c "import importlib.util as u, sys; sys.exit(0 if (u.find_spec('tomllib') or u.find_spec('tomli')) else 1)" 2>/dev/null; then
        return 0
    fi

    local py_version py_path
    py_version="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || echo "unknown")"
    py_path="$(command -v python3)"

    log_error "python3 is $py_version and has no TOML parser available."
    log_error "  Interpreter: $py_path"
    log_error "  tomllib is stdlib only from Python 3.11; on $py_version the hooks need 'tomli'."
    log_error "  Install it with:  sudo apt install python3-tomli"
    log_error "               or:  python3 -m pip install --user tomli"
    log_error "  Alternatively, run the hooks on Python 3.11+, which needs no backport."
    log_error "  Nothing has been installed. './install.sh --uninstall <feature>' still works."
    exit 1
}

# =============================================================================
# Global state variables (set by feature installs)
# =============================================================================
HOOKS_INSTALLED=false
# Hook modules copied into GLOBAL_HOOKS_DIR this run, appended by _install_modules.
declare -a INSTALLED_MODULES=()
# Set by the closing import smoke test; forces a non-zero exit.
HOOK_IMPORT_FAILED=false
STATUSLINE_INSTALLED=false
CLAUDE_MODS_STATUS="not selected"   # summary text for the Claude Code mods (see _claude_plugin_step)
COMMANDS_INSTALLED=false
AMUX_SPAWN_INSTALLED=false
AMUX_CODEX_STATUS="not probed"
COMPLETION_INSTALLED=false
SNIPPET_INSTALLED=false
CLAUDE_ROLES_INSTALLED=false
PROFILES_INSTALLED=false
CONTEXT_MCP_INSTALLED=false
PERMISSIONS_MCP_INSTALLED=false
QUESTIONS_MCP_INSTALLED=false
QUESTIONS_LISTEN_INSTALLED=false
QUESTIONS_LISTEN_SERVICE_ENABLED=false
QUESTIONS_LISTEN_SERVICE_RUNNING=false
CLAUDE_QUESTIONS_INSTALLED=false
TMUX_FILE_STATUS="unchanged"
TMUX_LIVE_STATUS="no running server"
HOOKS_JSON='{}'
# Uninstall tracking — populated by feature_<id>_uninstall, consumed by executor
UNINSTALL_SETTINGS_KEYS=""         # space-separated settings keys to delete
UNINSTALL_HOOK_SCRIPTS=""          # space-separated hook script basenames whose entries to remove (any event)
UNINSTALL_PERMISSIONS_REMOVE=false # whether to subtract permissions entries
UNINSTALL_PERMISSIONS_ALLOW='[]'   # JSON array of allow entries to subtract
UNINSTALL_PERMISSIONS_DENY='[]'    # JSON array of deny entries to subtract
# Failure tracking — populated by _run_feature_guarded
declare -a FAILED_FEATURES=()
PERMISSIONS_ALLOWLIST_SELECTED=false
# "union" (default) or "overwrite" (today's replace semantics).
# Set via CLAUDE_INSTALL_PERMISSIONS_MODE env var; wired to the interactive
# selector in 29-06.
PERMISSIONS_ALLOWLIST_MODE="${CLAUDE_INSTALL_PERMISSIONS_MODE:-union}"
# Tracks what a union install added so uninstall (29-05) can subtract exactly it.
PERMISSIONS_ADDED_ALLOW='[]'
PERMISSIONS_ADDED_DENY='[]'
# Path to the timestamped backup of ~/.claude.json taken before any write this run.
# Empty until the first _register_mcp_server call.
CLAUDE_JSON_BACKUP_FILE=""

# Interactive selector state (task 29-06)
declare -A SELECTOR_ACTION=()        # id → install|skip|update|keep|uninstall
declare -A SELECTOR_SUBOPT=()        # suboption_id → true|false
declare -A SELECTOR_IS_INSTALLED=()  # id → true|false (from probe at selector init)
declare -A FEATURE_SUBOPTION_STATES=() # suboption_id → true|false (post-selector)
_selector_msg=""                     # message from cycle/toggle helpers, shown on next render

# =============================================================================
# Argument parsing
# =============================================================================
SELECTED_FEATURES=()   # empty = all features
UNINSTALL_FEATURES=()  # features to uninstall (via --uninstall)
WITHOUT_FEATURES=()    # features to exclude (via --without)
WITH_FEATURES=()       # features to add to selection (via --with)
PROBE_FEATURE=""       # non-empty = run probe and exit
INSTALL_ALL=false      # --all flag
INSTALL_YES=false      # --yes flag
INSTALL_HELP=false     # --help flag
INSTALL_LIST=false     # --list flag
DRY_RUN=false          # --dry-run flag (render plan, touch nothing)
SUBCOMMAND=""          # enable | disable subcommand
SUBCOMMAND_ARG=""      # sub-toggle id argument to subcommand

# Canonical sub-toggle ids (used for validation and enable/disable dispatch).
VALID_SUBOPTIONS=(amux-autowrap amux-gc profiles-autosource questions-listen daily-review-cron)

_parse_args() {
    # Consume positional subcommand first (enable / disable), before option parsing.
    if [[ $# -ge 2 && ( "${1:-}" == "enable" || "${1:-}" == "disable" ) ]]; then
        SUBCOMMAND="$1"
        SUBCOMMAND_ARG="$2"
        return 0
    fi

    while [[ $# -gt 0 ]]; do
        case "$1" in
            --only)
                shift
                IFS=',' read -ra SELECTED_FEATURES <<< "${1:-}"
                shift
                ;;
            --uninstall)
                shift
                IFS=',' read -ra UNINSTALL_FEATURES <<< "${1:-}"
                shift
                ;;
            --without)
                shift
                IFS=',' read -ra WITHOUT_FEATURES <<< "${1:-}"
                shift
                ;;
            --with)
                shift
                # --with can be repeated; each call adds one feature id
                WITH_FEATURES+=("${1:-}")
                shift
                ;;
            --all)
                INSTALL_ALL=true
                shift
                ;;
            --yes|-y)
                INSTALL_YES=true
                shift
                ;;
            --probe)
                shift
                PROBE_FEATURE="${1:-}"
                shift
                ;;
            --dry-run)
                DRY_RUN=true
                shift
                ;;
            --help|-h)
                INSTALL_HELP=true
                shift
                ;;
            --list)
                INSTALL_LIST=true
                shift
                ;;
            --)
                shift; break
                ;;
            -*)
                # Unknown options: silently skip flag and its argument if present.
                shift
                [[ $# -gt 0 && "${1:-}" != -* ]] && shift || true
                ;;
            *)
                break
                ;;
        esac
    done
}

# ---------------------------------------------------------------------------
# --help renderer (works without jq)
# ---------------------------------------------------------------------------
_show_help() {
    cat <<'EOF'
Usage: install.sh [OPTIONS]
       install.sh enable  <toggle-id>
       install.sh disable <toggle-id>

OPTIONS
  --all               install every feature; sub-toggles at their defaults
  --only a,b,c        install exactly these features (comma-separated ids)
  --with x            add feature x to the selection (repeatable)
  --without y         remove feature y from the selection
  --yes               non-interactive; replay the manifest or apply explicit selection
  --list              print feature table with detected state, then exit 0
  --dry-run           render the plan and exit 0 without writing anything
  --help              show this help and exit 0

--yes SEMANTICS (load-bearing for the daily-review cron job):
  With a manifest: replay the recorded selection exactly. Features recorded as
  "skipped" stay skipped; a recorded skip is a decision, not an oversight.
  New features not yet in the manifest are reported as newly-offered but not
  installed. --with / --without adjust the replayed selection.
  Without a manifest AND without an explicit selection (--all, --only, etc.):
  this is an error, not a silent install-everything fallback.

SUBCOMMANDS
  enable  <toggle-id>  enable a sub-toggle (parent feature must be installed)
  disable <toggle-id>  disable a sub-toggle

  Valid toggle ids:
    amux-autowrap       source amux-spawn.bash in ~/.bashrc (excl. profiles-autosource)
    profiles-autosource source claude-profiles.bash in ~/.bashrc (excl. amux-autowrap)
    questions-listen    systemd user unit enable + linger (via loginctl)
    daily-review-cron   write the 06:15 crontab line

EXAMPLES
  install.sh                            # interactive checklist
  install.sh --all --yes                # install everything non-interactively
  install.sh --yes                      # replay manifest (requires existing manifest)
  install.sh --only statusline --yes    # install only statusline, non-interactively
  install.sh --yes --with telegram      # replay manifest, also install telegram
  install.sh --list                     # show current detected state (no jq needed)
  install.sh enable questions-listen    # enable the listener daemon
  install.sh disable amux-autowrap      # disable amux auto-wrap in ~/.bashrc

For full documentation, see: docs/installer.md
EOF
}

# ---------------------------------------------------------------------------
# --list renderer (works without jq — probes that use jq return "no" gracefully)
# ---------------------------------------------------------------------------
_show_list() {
    printf "Feature table — detected state on this machine\n\n"
    printf "  %-30s  %-10s  %-9s  %s\n" "Feature id" "Installed" "Default" "Writes outside ~/.claude"
    printf "  %-30s  %-10s  %-9s  %s\n" "----------" "---------" "-------" "------------------------"

    local id
    for id in "${FEATURES[@]}"; do
        local probe_fn="feature_${id//-/_}_probe"
        local default_fn="feature_${id//-/_}_default"
        local writes_fn="feature_${id//-/_}_writes"

        local installed="no"
        if declare -f "$probe_fn" >/dev/null 2>&1 && $probe_fn 2>/dev/null; then
            installed="yes"
        fi
        local default=""; declare -f "$default_fn" >/dev/null 2>&1 && default="$($default_fn)"
        local writes=""; declare -f "$writes_fn" >/dev/null 2>&1 && writes="$($writes_fn)"

        printf "  %-30s  %-10s  %-9s  %s\n" "$id" "$installed" "$default" "$writes"

        # Sub-toggles
        local suboptions_fn="feature_${id//-/_}_suboptions"
        if declare -f "$suboptions_fn" >/dev/null 2>&1; then
            local subopts; subopts="$($suboptions_fn)"
            local subopt_id
            for subopt_id in $subopts; do
                local subopt_probe_fn="feature_${subopt_id//-/_}_probe"
                local sub_installed="no"
                if declare -f "$subopt_probe_fn" >/dev/null 2>&1 \
                   && $subopt_probe_fn 2>/dev/null; then
                    sub_installed="yes"
                fi
                local sw_fn="suboption_${subopt_id//-/_}_writes"
                local swrites=""; declare -f "$sw_fn" >/dev/null 2>&1 && swrites="$($sw_fn)"
                printf "  %-30s  %-10s  %-9s  %s\n" \
                    "  ↳ $subopt_id" "$sub_installed" "off" "$swrites"
            done
        fi
    done
    printf "\n"
}

# ---------------------------------------------------------------------------
# Feature id validation (must run after _parse_args, before dependency checks)
# ---------------------------------------------------------------------------
_validate_feature_ids() {
    local id fid found
    for id in "${SELECTED_FEATURES[@]}" "${WITHOUT_FEATURES[@]}" "${WITH_FEATURES[@]}"; do
        [[ -z "$id" ]] && continue
        found=false
        for fid in "${FEATURES[@]}"; do
            [[ "$fid" == "$id" ]] && { found=true; break; }
        done
        if [[ "$found" == false ]]; then
            log_error "--only/--with/--without: unknown feature id '$id'"
            log_error "Valid feature ids: ${FEATURES[*]}"
            exit 1
        fi
    done
}

# ---------------------------------------------------------------------------
# --yes pre-condition check (architecture §5.2)
# ---------------------------------------------------------------------------
_check_yes_preconditions() {
    [[ "$INSTALL_YES" == true ]] || return 0

    # --yes is fine when there is an explicit selection
    if [[ ${#SELECTED_FEATURES[@]} -gt 0 || "$INSTALL_ALL" == true \
          || ${#UNINSTALL_FEATURES[@]} -gt 0 ]]; then
        return 0
    fi

    # --yes with --with but no other selection: the WITH list is the selection
    if [[ ${#WITH_FEATURES[@]} -gt 0 ]]; then
        return 0
    fi

    # No explicit selection: manifest is required
    if [[ ! -f "$MANIFEST_FILE" ]]; then
        log_error "--yes requires either a manifest (~/.claude/install-manifest.json)"
        log_error "or an explicit selection (--all, --only, --with, etc.)."
        log_error ""
        log_error "Running --yes with no manifest and no selection would fall back to"
        log_error "installing everything, which this flag exists to prevent."
        log_error "(The daily-review cron job depends on this being an error, not a"
        log_error " silent fallback — see brd §6.3, architecture §5.2.)"
        log_error ""
        log_error "Options:"
        log_error "  To install everything:   ./install.sh --all --yes"
        log_error "  To replay the manifest:  ./install.sh --yes  (requires a manifest)"
        log_error "  To install specific:     ./install.sh --only statusline --yes"
        exit 1
    fi
}

# ---------------------------------------------------------------------------
# Manifest replay — builds FEATURE_ACTIONS from a manifest (--yes path)
# ---------------------------------------------------------------------------
_compute_plan_manifest_replay() {
    # Replay the recorded selection exactly (architecture §5.2, brd §6.3).
    # - state=installed  → probe then install or update
    # - state=skipped    → skip (a recorded skip is a decision)
    # - state=failed     → skip (treat as if skipped)
    # - absent from manifest → newly-offered: report, skip for this run
    # --with adjustments are applied after the replay.
    # --without adjustments are applied after --with.
    # Sub-toggle states are replayed from manifest options.

    local id state
    for id in "${FEATURES[@]}"; do
        FEATURE_ACTIONS["$id"]="skip"
    done

    local -a newly_offered=()

    for id in "${FEATURES[@]}"; do
        state=$(jq -r --arg id "$id" '.features[$id].state // "absent"' \
                "$MANIFEST_FILE" 2>/dev/null || echo "absent")

        case "$state" in
            installed)
                local probe_fn="feature_${id//-/_}_probe"
                if declare -f "$probe_fn" >/dev/null 2>&1 && $probe_fn 2>/dev/null; then
                    FEATURE_ACTIONS["$id"]="update"
                else
                    FEATURE_ACTIONS["$id"]="install"
                fi
                ;;
            skipped|failed)
                FEATURE_ACTIONS["$id"]="skip"
                ;;
            absent|*)
                # Not in manifest — newly-offered feature
                newly_offered+=("$id")
                FEATURE_ACTIONS["$id"]="skip"
                ;;
        esac
    done

    # Report newly-offered features (do not install them silently)
    if [[ ${#newly_offered[@]} -gt 0 ]]; then
        log_warn "Newly-offered features (not in manifest — not installed by this run):"
        for id in "${newly_offered[@]}"; do
            local default_fn="feature_${id//-/_}_default"
            local default="install"
            declare -f "$default_fn" >/dev/null 2>&1 && default="$($default_fn)"
            log_warn "  $id  (default: $default)  — add with: ./install.sh --yes --with $id"
        done
    fi

    # Replay sub-toggle states from manifest options. A key the manifest does not
    # carry (a sub-toggle it predates) is NOT a "false" decision: the sub-toggle's
    # own default applies (amux-gc is on by default, task 58).
    for id in "${FEATURES[@]}"; do
        local sopts_fn="feature_${id//-/_}_suboptions"
        declare -f "$sopts_fn" >/dev/null 2>&1 || continue
        local sopts; sopts="$($sopts_fn)"
        local sopt sopt_val
        for sopt in $sopts; do
            sopt_val=$(jq -r --arg fid "$id" --arg sub "$sopt" \
                '.features[$fid].options[$sub]
                 | if . == null then "absent" else tostring end' \
                "$MANIFEST_FILE" 2>/dev/null || echo "absent")
            if [[ "$sopt_val" == "absent" ]]; then
                sopt_val="$(_suboption_default "$sopt")"
            fi
            FEATURE_SUBOPTION_STATES["$sopt"]="$sopt_val"
        done
    done

    # --with: promote listed features into the plan
    for id in "${WITH_FEATURES[@]}"; do
        local probe_fn="feature_${id//-/_}_probe"
        if declare -f "$probe_fn" >/dev/null 2>&1 && $probe_fn 2>/dev/null; then
            FEATURE_ACTIONS["$id"]="update"
        else
            FEATURE_ACTIONS["$id"]="install"
        fi
        log_info "  --with: adding $id to replay plan"
    done

    # --without: demote listed features back to skip
    for id in "${WITHOUT_FEATURES[@]}"; do
        FEATURE_ACTIONS["$id"]="skip"
        log_info "  --without: skipping $id in replay plan"
    done

    # Promote installed-but-not-selected features to "keep" for module closure
    # (brd D3: shared modules always refreshed — architecture §6.3)
    local has_active=false
    for id in "${FEATURES[@]}"; do
        local action="${FEATURE_ACTIONS[$id]:-skip}"
        [[ "$action" == "install" || "$action" == "update" ]] && { has_active=true; break; }
    done

    if [[ "$has_active" == true ]]; then
        for id in "${FEATURES[@]}"; do
            if [[ "${FEATURE_ACTIONS[$id]:-skip}" == "skip" ]]; then
                local probe_fn="feature_${id//-/_}_probe"
                if declare -f "$probe_fn" >/dev/null 2>&1 && $probe_fn 2>/dev/null; then
                    FEATURE_ACTIONS["$id"]="keep"
                fi
            fi
        done
    fi

    log_step "Plan (manifest replay):"
    for id in "${FEATURES[@]}"; do
        local action="${FEATURE_ACTIONS[$id]:-skip}"
        [[ "$action" == "skip" ]] && continue
        local title_fn="feature_${id//-/_}_title"
        local title; title="$($title_fn 2>/dev/null || echo "$id")"
        log_info "  $id: $action — $title"
    done
}

# ---------------------------------------------------------------------------
# Manifest sub-toggle update (used by enable/disable subcommands)
# ---------------------------------------------------------------------------
_manifest_update_suboption() {
    local parent="$1"
    local toggle="$2"
    local value="$3"   # "true" or "false"

    if [[ ! -f "$MANIFEST_FILE" ]]; then
        log_warn "_manifest_update_suboption: no manifest — cannot persist $toggle=$value"
        return 0
    fi
    if ! jq empty "$MANIFEST_FILE" 2>/dev/null; then
        log_warn "_manifest_update_suboption: manifest is invalid JSON — skipping"
        return 0
    fi

    local val_json; [[ "$value" == "true" ]] && val_json="true" || val_json="false"
    local tmp; tmp="$(dirname "$MANIFEST_FILE")/install-manifest.json.tmp"

    if ! jq --arg parent "$parent" --arg toggle "$toggle" --argjson val "$val_json" \
            '.features[$parent].options[$toggle] = $val' \
            "$MANIFEST_FILE" > "$tmp" 2>/dev/null; then
        log_warn "_manifest_update_suboption: jq failed for $toggle"
        rm -f "$tmp"
        return 1
    fi
    if ! jq empty "$tmp" 2>/dev/null; then
        log_warn "_manifest_update_suboption: output is invalid JSON — not writing"
        rm -f "$tmp"
        return 1
    fi
    mv "$tmp" "$MANIFEST_FILE"
    log_info "Manifest updated: $toggle = $value"
}

# ---------------------------------------------------------------------------
# enable / disable subcommand runner (architecture §9, brd D15)
# ---------------------------------------------------------------------------

# _suboption_is_enabled_per_manifest <parent_feature> <toggle_id>
# Returns 0 if the manifest records the sub-toggle as true, 1 otherwise.
# Used as a fallback when the real probe cannot determine state (e.g.,
# ext_systemd_is_enabled returns false under CLAUDE_INSTALL_NO_EXTERNAL=1).
_suboption_is_enabled_per_manifest() {
    local parent="$1" toggle="$2"
    [[ -f "$MANIFEST_FILE" ]] || return 1
    local val
    val=$(jq -r --arg fid "$parent" --arg sub "$toggle" \
        '.features[$fid].options[$sub] // false' "$MANIFEST_FILE" 2>/dev/null \
        || echo "false")
    [[ "$val" == "true" ]]
}

_run_subcommand() {
    local cmd="$SUBCOMMAND"         # enable | disable
    local toggle="$SUBCOMMAND_ARG"  # amux-autowrap | profiles-autosource | …

    # Validate toggle id
    local found=false v
    for v in "${VALID_SUBOPTIONS[@]}"; do
        [[ "$v" == "$toggle" ]] && { found=true; break; }
    done
    if [[ "$found" == false ]]; then
        log_error "$cmd: unknown toggle id '$toggle'"
        log_error "Valid toggle ids: ${VALID_SUBOPTIONS[*]}"
        return 1
    fi

    # Map toggle to parent feature id
    local parent
    case "$toggle" in
        amux-autowrap)       parent="amux" ;;
        amux-gc)             parent="amux" ;;
        profiles-autosource) parent="profiles" ;;
        questions-listen)    parent="questions" ;;
        daily-review-cron)   parent="daily-review" ;;
    esac

    # Verify parent is installed.
    # Primary check: disk probe (brd D2 — never trust only the manifest).
    # Fallback: manifest state, for features whose probe is gated by
    # CLAUDE_INSTALL_NO_EXTERNAL (crontab, systemd) — in those environments the
    # probe always returns false even after a successful install, so without the
    # manifest fallback enable/disable would be unusable in test environments.
    local probe_fn="feature_${parent//-/_}_probe"
    local parent_is_installed=false
    if declare -f "$probe_fn" >/dev/null 2>&1 && $probe_fn 2>/dev/null; then
        parent_is_installed=true
    elif [[ -f "$MANIFEST_FILE" ]]; then
        local _manifest_state
        _manifest_state="$(jq -r --arg id "$parent" \
            '.features[$id].state // "not-found"' "$MANIFEST_FILE" 2>/dev/null \
            || echo "not-found")"
        [[ "$_manifest_state" == "installed" ]] && parent_is_installed=true
    fi
    if [[ "$parent_is_installed" == false ]]; then
        log_error "$cmd $toggle: parent feature '$parent' is not installed."
        log_error "  Install it first: ./install.sh --only $parent"
        return 1
    fi

    # Probe current sub-toggle state.
    # For sub-toggles that escape HOME (systemd, crontab) and are gated by
    # CLAUDE_INSTALL_NO_EXTERNAL, the probe may return false even when the
    # toggle was previously enabled. Fall back to manifest state in that case.
    local subopt_probe_fn="feature_${toggle//-/_}_probe"
    local currently_enabled=false
    if declare -f "$subopt_probe_fn" >/dev/null 2>&1 && $subopt_probe_fn 2>/dev/null; then
        currently_enabled=true
    elif _suboption_is_enabled_per_manifest "$parent" "$toggle"; then
        currently_enabled=true
    fi

    if [[ "$cmd" == "enable" ]]; then
        if [[ "$currently_enabled" == true ]]; then
            log_info "$toggle is already enabled — no-op"
            # Do NOT rewrite manifest — it already has the correct value.
            return 0
        fi

        case "$toggle" in
            amux-autowrap)
                # Check if mutually-exclusive profiles-autosource is active.
                # Consult both probe (real bashrc) and manifest (no-external environments).
                local excl_was_on=false
                if feature_profiles_autosource_probe 2>/dev/null \
                   || _suboption_is_enabled_per_manifest "profiles" "profiles-autosource"; then
                    excl_was_on=true
                fi

                ext_bashrc_add "amux-autowrap" \
                    "source \"$HOME/.claude/shell/amux-spawn.bash\""
                log_info "amux-autowrap: enabled"

                if [[ "$excl_was_on" == true ]]; then
                    log_info "profiles-autosource: disabled (mutual exclusion with amux-autowrap)"
                    _manifest_update_suboption "profiles" "profiles-autosource" "false"
                fi
                ;;
            profiles-autosource)
                local excl_was_on=false
                if feature_amux_autowrap_probe 2>/dev/null \
                   || _suboption_is_enabled_per_manifest "amux" "amux-autowrap"; then
                    excl_was_on=true
                fi

                ext_bashrc_add "profiles-autosource" \
                    "source \"$HOME/.claude/shell/claude-profiles.bash\""
                log_info "profiles-autosource: enabled"

                if [[ "$excl_was_on" == true ]]; then
                    log_info "amux-autowrap: disabled (mutual exclusion with profiles-autosource)"
                    _manifest_update_suboption "amux" "amux-autowrap" "false"
                fi
                ;;
            questions-listen)
                ext_systemd_enable "claude-questions-listen.service"
                log_info "questions-listen: enabled"
                ;;
            amux-gc)
                ext_systemd_enable "claude-amux-gc.timer"
                log_info "amux-gc: enabled"
                ;;
            daily-review-cron)
                ext_cron_add "daily-review-cron" \
                    "15 6 * * * $SCRIPT_DIR/shell/permission-review-daily.sh"
                log_info "daily-review-cron: enabled"
                ;;
        esac

        _manifest_update_suboption "$parent" "$toggle" "true"

    else  # disable
        if [[ "$currently_enabled" == false ]]; then
            log_info "$toggle is already disabled — no-op"
            # Do NOT rewrite manifest — it already has the correct value.
            return 0
        fi

        case "$toggle" in
            amux-autowrap)
                ext_bashrc_remove "amux-autowrap"
                log_info "amux-autowrap: disabled"
                ;;
            profiles-autosource)
                ext_bashrc_remove "profiles-autosource"
                log_info "profiles-autosource: disabled"
                ;;
            questions-listen)
                ext_systemd_disable "claude-questions-listen.service"
                log_info "questions-listen: disabled"
                ;;
            amux-gc)
                ext_systemd_disable "claude-amux-gc.timer"
                log_info "amux-gc: disabled"
                ;;
            daily-review-cron)
                ext_cron_remove "daily-review-cron"
                log_info "daily-review-cron: disabled"
                ;;
        esac

        _manifest_update_suboption "$parent" "$toggle" "false"
    fi
}

_parse_args "$@"

# =============================================================================
# Early exits that work without jq (argument parsing above; no deps needed yet).
# =============================================================================

# --help
if [[ "$INSTALL_HELP" == true ]]; then
    _show_help
    exit 0
fi

# --probe dispatch: run a feature probe and exit
if [[ -n "$PROBE_FEATURE" ]]; then
    fn="feature_${PROBE_FEATURE//-/_}_probe"
    if declare -f "$fn" >/dev/null 2>&1; then
        if $fn; then
            echo "installed"
            exit 0
        else
            echo "not-installed"
            exit 1
        fi
    else
        echo "unknown-feature: $PROBE_FEATURE" >&2
        exit 2
    fi
fi

# --list: works without jq (probes that require jq silently return "no")
if [[ "$INSTALL_LIST" == true ]]; then
    _show_list
    exit 0
fi

# Validate --only / --with / --without feature ids (no jq needed)
_validate_feature_ids

# =============================================================================
# Startup: dependency checks and registry assertions
# =============================================================================
_check_dependencies
assert_registry_integrity

# =============================================================================
# enable / disable subcommand dispatch (requires jq for manifest update)
# =============================================================================
if [[ -n "$SUBCOMMAND" ]]; then
    manifest_read
    if ! _run_subcommand; then
        exit 1
    fi
    exit 0
fi

# --yes pre-condition check (brd §5, architecture §5.2)
_check_yes_preconditions

# =============================================================================
# Plan computation — determine action for each feature
# =============================================================================

# FEATURE_ACTIONS: id → install | update | keep | uninstall | skip
declare -A FEATURE_ACTIONS

_compute_plan() {
    local id

    # Default: everything in SELECTED_FEATURES gets "install",
    # everything else is "skip".
    for id in "${FEATURES[@]}"; do
        FEATURE_ACTIONS["$id"]="skip"
    done

    # --all flag: select all features
    if [[ "$INSTALL_ALL" == true ]]; then
        SELECTED_FEATURES=("${FEATURES[@]}")
    fi

    # Default feature selection: all features if nothing specified
    if [[ ${#SELECTED_FEATURES[@]} -eq 0 && ${#UNINSTALL_FEATURES[@]} -eq 0 ]]; then
        SELECTED_FEATURES=("${FEATURES[@]}")
    fi

    # --without: remove excluded features from selected set
    if [[ ${#WITHOUT_FEATURES[@]} -gt 0 && ${#SELECTED_FEATURES[@]} -eq 0 ]]; then
        SELECTED_FEATURES=("${FEATURES[@]}")
    fi
    if [[ ${#WITHOUT_FEATURES[@]} -gt 0 ]]; then
        local new_selected=()
        local excluded
        for id in "${SELECTED_FEATURES[@]}"; do
            excluded=false
            for wid in "${WITHOUT_FEATURES[@]}"; do
                [[ "$id" == "$wid" ]] && { excluded=true; break; }
            done
            if [[ "$excluded" == false ]]; then
                new_selected+=("$id")
            fi
        done
        SELECTED_FEATURES=("${new_selected[@]}")
    fi

    # --with: add extra features to the selection
    for id in "${WITH_FEATURES[@]}"; do
        local already_in=false
        for sel in "${SELECTED_FEATURES[@]}"; do
            [[ "$sel" == "$id" ]] && { already_in=true; break; }
        done
        [[ "$already_in" == false ]] && SELECTED_FEATURES+=("$id")
    done

    # Determine action for selected features
    for id in "${SELECTED_FEATURES[@]}"; do
        local probe_fn="feature_${id//-/_}_probe"
        if declare -f "$probe_fn" >/dev/null 2>&1 && $probe_fn 2>/dev/null; then
            # Already installed — action is "update"
            FEATURE_ACTIONS["$id"]="update"
        else
            FEATURE_ACTIONS["$id"]="install"
        fi
    done

    # Dependency promotion: features selected for install may have prerequisites
    # that are currently "skip". Promote those to "install" (architecture §5.1,
    # 29-06 §3). Loop until no more promotions needed (transitive deps).
    local promoted_any=true
    while [[ "$promoted_any" == true ]]; do
        promoted_any=false
        for id in "${FEATURES[@]}"; do
            local action="${FEATURE_ACTIONS[$id]:-skip}"
            [[ "$action" == "install" || "$action" == "update" ]] || continue
            local req_fn="feature_${id//-/_}_requires"
            declare -f "$req_fn" >/dev/null 2>&1 || continue
            local reqs; reqs="$($req_fn)"
            local req
            for req in $reqs; do
                if [[ "${FEATURE_ACTIONS[$req]:-skip}" == "skip" ]]; then
                    # Promote prerequisite
                    local req_probe_fn="feature_${req//-/_}_probe"
                    if declare -f "$req_probe_fn" >/dev/null 2>&1 \
                       && $req_probe_fn 2>/dev/null; then
                        FEATURE_ACTIONS["$req"]="update"
                    else
                        FEATURE_ACTIONS["$req"]="install"
                    fi
                    log_info "  Promoted prerequisite: $req (required by $id)"
                    promoted_any=true
                fi
            done
        done
    done

    # Mark uninstall features
    for id in "${UNINSTALL_FEATURES[@]}"; do
        FEATURE_ACTIONS["$id"]="uninstall"
    done

    # Features that are installed but not selected get "keep" if any feature
    # is being installed/updated (to refresh shared modules)
    local has_install_or_update=false
    for id in "${FEATURES[@]}"; do
        local action="${FEATURE_ACTIONS[$id]:-skip}"
        if [[ "$action" == "install" || "$action" == "update" ]]; then
            has_install_or_update=true
            break
        fi
    done

    if [[ "$has_install_or_update" == true ]]; then
        for id in "${FEATURES[@]}"; do
            if [[ "${FEATURE_ACTIONS[$id]:-skip}" == "skip" ]]; then
                local probe_fn="feature_${id//-/_}_probe"
                if declare -f "$probe_fn" >/dev/null 2>&1 && $probe_fn 2>/dev/null; then
                    # Installed but not selected — keep (refresh modules, no wiring change)
                    FEATURE_ACTIONS["$id"]="keep"
                fi
            fi
        done
    fi

    # Log the plan
    log_step "Plan:"
    for id in "${FEATURES[@]}"; do
        local action="${FEATURE_ACTIONS[$id]:-skip}"
        [[ "$action" == "skip" ]] && continue
        local title_fn="feature_${id//-/_}_title"
        local title="$($title_fn 2>/dev/null || echo "$id")"
        log_info "  $id: $action — $title"
    done
}

# =============================================================================
# §5. INTERACTIVE SELECTOR — task 29-06
# =============================================================================

# _is_tty
# Returns 0 if running in a TTY, 1 otherwise.
# CLAUDE_INSTALL_ASSUME_TTY=1 forces true (for tests).
# CLAUDE_INSTALL_ASSUME_TTY=0 forces false (for non-interactive CI).
_is_tty() {
    case "${CLAUDE_INSTALL_ASSUME_TTY:-}" in
        1) return 0 ;;
        0) return 1 ;;
    esac
    [[ -t 0 && -t 1 ]]
}

# _should_use_selector
# Returns 0 if the interactive selector should run.
# Requires: TTY available, no --yes, no explicit CLI selection.
_should_use_selector() {
    # --yes bypasses the selector
    [[ "$INSTALL_YES" == false ]] || return 1
    # Any explicit selection flag bypasses the selector
    [[ ${#SELECTED_FEATURES[@]} -eq 0 ]] || return 1
    [[ "$INSTALL_ALL" == false ]] || return 1
    [[ ${#UNINSTALL_FEATURES[@]} -eq 0 ]] || return 1
    [[ ${#WITHOUT_FEATURES[@]} -eq 0 ]] || return 1
    # Must have a TTY
    _is_tty || return 1
    return 0
}

# _selector_init
# Populate SELECTOR_ACTION and SELECTOR_SUBOPT from probes, manifest, defaults.
# Per brd D1 / architecture §5.1:
#   - Probe=installed → Update (regardless of manifest)
#   - Probe=not-installed, manifest present → use manifest state
#   - Probe=not-installed, no manifest → use feature_<id>_default()
_selector_init() {
    local id probe_fn default_fn ms initial
    for id in "${FEATURES[@]}"; do
        probe_fn="feature_${id//-/_}_probe"
        default_fn="feature_${id//-/_}_default"

        if declare -f "$probe_fn" >/dev/null 2>&1 && $probe_fn 2>/dev/null; then
            SELECTOR_IS_INSTALLED["$id"]=true
            SELECTOR_ACTION["$id"]="update"  # brd D1
        else
            SELECTOR_IS_INSTALLED["$id"]=false
            initial="install"
            if [[ -f "$MANIFEST_FILE" ]]; then
                ms="$(jq -r --arg id "$id" '.features[$id].state // "none"' \
                      "$MANIFEST_FILE" 2>/dev/null || echo "none")"
                case "$ms" in
                    installed) initial="install" ;;
                    skipped)   initial="skip" ;;
                    *)  # not in manifest or unknown: use feature default
                        declare -f "$default_fn" >/dev/null 2>&1 \
                            && initial="$($default_fn)" || initial="install"
                        ;;
                esac
            else
                declare -f "$default_fn" >/dev/null 2>&1 \
                    && initial="$($default_fn)" || initial="install"
            fi
            SELECTOR_ACTION["$id"]="$initial"
        fi
    done

    # Init sub-toggles: probe → manifest options → the sub-toggle's default (false
    # unless a suboption_<id>_default helper says otherwise — amux-gc is true, task 58)
    local suboptions_fn subopts subopt_id subopt_probe_fn subopt_val
    for id in "${FEATURES[@]}"; do
        suboptions_fn="feature_${id//-/_}_suboptions"
        declare -f "$suboptions_fn" >/dev/null 2>&1 || continue
        subopts="$($suboptions_fn)"
        [[ -z "$subopts" ]] && continue

        for subopt_id in $subopts; do
            subopt_probe_fn="feature_${subopt_id//-/_}_probe"
            if declare -f "$subopt_probe_fn" >/dev/null 2>&1 \
               && $subopt_probe_fn 2>/dev/null; then
                SELECTOR_SUBOPT["$subopt_id"]=true
            elif [[ -f "$MANIFEST_FILE" ]]; then
                subopt_val="$(jq -r \
                    --arg fid "$id" --arg sub "$subopt_id" \
                    '.features[$fid].options[$sub]
                     | if . == null then "absent" else tostring end' \
                    "$MANIFEST_FILE" 2>/dev/null || echo "absent")"
                if [[ "$subopt_val" == "absent" ]]; then
                    # A manifest that predates the sub-toggle has no decision to
                    # replay — the sub-toggle's own default applies (amux-gc: on).
                    # (jq's `//` cannot be used here: it swallows a recorded false.)
                    subopt_val="$(_suboption_default "$subopt_id")"
                fi
                SELECTOR_SUBOPT["$subopt_id"]="$subopt_val"
            else
                SELECTOR_SUBOPT["$subopt_id"]="$(_suboption_default "$subopt_id")"
            fi
        done
    done
}

# _suboption_default <id> — "true"/"false" for a sub-toggle no probe and no manifest
# decided. The opt-in default; a suboption_<id>_default helper overrides it.
_suboption_default() {
    local fn="suboption_${1//-/_}_default"
    if declare -f "$fn" >/dev/null 2>&1; then
        "$fn"
    else
        echo "false"
    fi
}

# _selector_cycle <feature_id>
# Advance to next action in the cycle for this feature.
# Not-installed: Install ↔ Skip  (brd D1)
# Installed:     Update → Keep → Uninstall → Update
_selector_cycle() {
    local id="$1"
    local current="${SELECTOR_ACTION[$id]:-install}"
    if [[ "${SELECTOR_IS_INSTALLED[$id]:-false}" == "true" ]]; then
        case "$current" in
            update)    SELECTOR_ACTION["$id"]="keep" ;;
            keep)      SELECTOR_ACTION["$id"]="uninstall" ;;
            uninstall) SELECTOR_ACTION["$id"]="update" ;;
            *)         SELECTOR_ACTION["$id"]="update" ;;
        esac
    else
        case "$current" in
            install) SELECTOR_ACTION["$id"]="skip" ;;
            skip)    SELECTOR_ACTION["$id"]="install" ;;
            *)       SELECTOR_ACTION["$id"]="install" ;;
        esac
    fi
}

# _selector_cycle_by_num <display_num>
# Cycle the feature at the given 1-based display position.
# Handles: Keep message, dependency promotion (install), dependency refusal (uninstall).
# Sets _selector_msg with a one-line status for the next render.
_selector_cycle_by_num() {
    local num="$1"
    local feature_list=("${FEATURES[@]}")
    local idx=$(( num - 1 ))
    local nfeatures=${#feature_list[@]}

    if [[ $idx -lt 0 || $idx -ge $nfeatures ]]; then
        _selector_msg="  Unknown feature number: $num (valid 1–$nfeatures)"
        return 0
    fi

    local id="${feature_list[$idx]}"
    local prev="${SELECTOR_ACTION[$id]:-install}"

    _selector_cycle "$id"

    local new="${SELECTOR_ACTION[$id]}"

    # Keep: print the "what Keep means" message (brd D3, 29-06 §4)
    if [[ "$new" == "keep" ]]; then
        _selector_msg="  $id → Keep  (wiring/external unchanged; shared modules still updated)"
        return 0
    fi

    # Installing: promote any unmet prerequisites (29-06 §3)
    if [[ "$new" == "install" ]]; then
        local req_fn="feature_${id//-/_}_requires"
        if declare -f "$req_fn" >/dev/null 2>&1; then
            local reqs; reqs="$($req_fn)"
            local promoted=()
            for req in $reqs; do
                if [[ "${SELECTOR_ACTION[$req]:-skip}" == "skip" ]]; then
                    SELECTOR_ACTION["$req"]="install"
                    promoted+=("$req")
                fi
            done
            if [[ ${#promoted[@]} -gt 0 ]]; then
                _selector_msg="  Promoted prerequisites: ${promoted[*]} (required by $id)"
                return 0
            fi
        fi
    fi

    # Uninstalling: refuse if a dependent is Install/Update/Keep (29-06 §3)
    if [[ "$new" == "uninstall" ]]; then
        local fid fid_action req_fn reqs req
        for fid in "${FEATURES[@]}"; do
            [[ "$fid" == "$id" ]] && continue
            fid_action="${SELECTOR_ACTION[$fid]:-skip}"
            [[ "$fid_action" == "install" || "$fid_action" == "update" \
               || "$fid_action" == "keep" ]] || continue
            req_fn="feature_${fid//-/_}_requires"
            declare -f "$req_fn" >/dev/null 2>&1 || continue
            reqs="$($req_fn)"
            for req in $reqs; do
                if [[ "$req" == "$id" ]]; then
                    # Refuse: revert cycle
                    SELECTOR_ACTION["$id"]="$prev"
                    _selector_msg="  Cannot uninstall '$id': '$fid' requires it and is $fid_action. Cycle '$fid' to Skip or Uninstall first."
                    return 0
                fi
            done
        done
    fi

    _selector_msg=""
}

# _selector_toggle_suboption_by_num <display_num>
# Toggle the sub-option for the feature at display position <num>.
# Enforces mutual exclusion between amux-autowrap and profiles-autosource.
# Sets _selector_msg with a one-line status.
_selector_toggle_suboption_by_num() {
    local num="$1"
    local feature_list=("${FEATURES[@]}")
    local idx=$(( num - 1 ))
    local nfeatures=${#feature_list[@]}

    if [[ $idx -lt 0 || $idx -ge $nfeatures ]]; then
        _selector_msg="  Unknown feature number: $num"
        return 0
    fi

    local feature_id="${feature_list[$idx]}"
    local suboptions_fn="feature_${feature_id//-/_}_suboptions"
    if ! declare -f "$suboptions_fn" >/dev/null 2>&1; then
        _selector_msg="  Feature $num ($feature_id) has no sub-options"
        return 0
    fi
    local subopts; subopts="$($suboptions_fn)"
    if [[ -z "$subopts" ]]; then
        _selector_msg="  Feature $num ($feature_id) has no sub-options"
        return 0
    fi

    # Require the parent feature to be Install/Update/Keep
    local feature_action="${SELECTOR_ACTION[$feature_id]:-skip}"
    if [[ "$feature_action" == "skip" || "$feature_action" == "uninstall" ]]; then
        _selector_msg="  Enable feature $num ($feature_id) before toggling its sub-options"
        return 0
    fi

    local subopt_id="${subopts%% *}"  # first (usually only) sub-option
    local current="${SELECTOR_SUBOPT[$subopt_id]:-false}"

    if [[ "$current" == "true" ]]; then
        SELECTOR_SUBOPT["$subopt_id"]=false
        _selector_msg="  $subopt_id: disabled"
    else
        SELECTOR_SUBOPT["$subopt_id"]=true
        # Mutual exclusion: amux-autowrap ↔ profiles-autosource (architecture §2)
        local excl=""
        case "$subopt_id" in
            amux-autowrap)       excl="profiles-autosource" ;;
            profiles-autosource) excl="amux-autowrap" ;;
        esac
        if [[ -n "$excl" && "${SELECTOR_SUBOPT[$excl]:-false}" == "true" ]]; then
            SELECTOR_SUBOPT["$excl"]=false
            _selector_msg="  $subopt_id: enabled  (cleared conflicting $excl — Do NOT source both)"
        else
            _selector_msg="  $subopt_id: enabled"
        fi
    fi
}

# _selector_render [changed_msg]
# Print the full checklist to stdout. Called on every keypress (redrawn).
_selector_render() {
    local changed_msg="${1:-}"

    printf "Claude Code configuration — what should this machine run?\n\n"

    local num=0
    local id suboptions_fn subopts subopt_id
    for id in "${FEATURES[@]}"; do
        num=$(( num + 1 ))
        local action="${SELECTOR_ACTION[$id]:-install}"
        local title_fn="feature_${id//-/_}_title"
        local title; title="$($title_fn 2>/dev/null || echo "$id")"
        local writes_fn="feature_${id//-/_}_writes"
        local writes=""; declare -f "$writes_fn" >/dev/null 2>&1 && writes="$($writes_fn)"

        local alabel
        case "$action" in
            install)   alabel="Install  " ;;
            skip)      alabel="Skip     " ;;
            update)    alabel="Update   " ;;
            keep)      alabel="Keep     " ;;
            uninstall) alabel="Uninstall" ;;
            *)         alabel="$action  " ;;
        esac

        printf " %2d [%s] %s\n" "$num" "$alabel" "$title"
        [[ -n "$writes" ]] && printf "              writes: %s\n" "$writes"
        [[ "$action" == "keep" ]] && \
            printf "              (wiring/external left alone; shared modules still updated)\n"

        # Sub-toggles. Only the FIRST one of a feature carries the <n>a toggle key
        # (_selector_toggle_suboption_by_num toggles the first); the rest show their
        # state and the CLI control that flips them (amux has two since task 58).
        suboptions_fn="feature_${id//-/_}_suboptions"
        if declare -f "$suboptions_fn" >/dev/null 2>&1; then
            subopts="$($suboptions_fn)"
            local _sub_index=0
            for subopt_id in $subopts; do
                local sstate="${SELECTOR_SUBOPT[$subopt_id]:-false}"
                local scheck="[ ]"; [[ "$sstate" == "true" ]] && scheck="[x]"
                local st_fn="suboption_${subopt_id//-/_}_title"
                local sw_fn="suboption_${subopt_id//-/_}_writes"
                local stitle="$subopt_id"; declare -f "$st_fn" >/dev/null 2>&1 && stitle="$($st_fn)"
                local swrites=""; declare -f "$sw_fn" >/dev/null 2>&1 && swrites="$($sw_fn)"
                if [[ "$_sub_index" == 0 ]]; then
                    printf "     %2da %s %s" "$num" "$scheck" "$stitle"
                else
                    printf "          %s %s" "$scheck" "$stitle"
                    printf "  (./install.sh enable|disable %s)" "$subopt_id"
                fi
                [[ -n "$swrites" ]] && printf "  (writes %s)" "$swrites"
                printf "\n"
                _sub_index=$((_sub_index + 1))
            done
        fi
    done

    printf "\n  <n> cycle state · <n>a toggle sub-option · a all · s skip all\n"
    printf "  p preview plan · Enter accept · q quit\n"
    [[ -n "$changed_msg" ]] && printf "\n%s\n" "$changed_msg"
    printf "\n"
}

# _render_plan
# Render the current plan (from FEATURE_ACTIONS) to stdout.
# Used by: interactive selector 'p' and Enter, --dry-run.
# Uninstalls are called out separately so they cannot be scanned past.
_render_plan() {
    printf "\n  ══════════════════════════════════════════════════\n"
    printf "  Plan\n"
    printf "  ══════════════════════════════════════════════════\n"

    local id action has_active=false has_uninstall=false
    for id in "${FEATURES[@]}"; do
        action="${FEATURE_ACTIONS[$id]:-skip}"
        [[ "$action" == "skip" ]] && continue
        [[ "$action" == "uninstall" ]] && { has_uninstall=true; continue; }
        has_active=true
    done

    if [[ "$has_active" == true ]]; then
        for id in "${FEATURES[@]}"; do
            action="${FEATURE_ACTIONS[$id]:-skip}"
            [[ "$action" == "skip" || "$action" == "uninstall" ]] && continue
            local title_fn="feature_${id//-/_}_title"
            local title; title="$($title_fn 2>/dev/null || echo "$id")"
            local writes_fn="feature_${id//-/_}_writes"
            local writes=""; declare -f "$writes_fn" >/dev/null 2>&1 && writes="$($writes_fn)"
            local alabel
            case "$action" in
                install) alabel="+ install" ;;
                update)  alabel="~ update " ;;
                keep)    alabel="  keep   " ;;
            esac
            printf "  %s  %s\n" "$alabel" "$title"
            [[ -n "$writes" ]] && printf "            writes: %s\n" "$writes"
            # Show active sub-toggles in the plan
            local suboptions_fn="feature_${id//-/_}_suboptions"
            if declare -f "$suboptions_fn" >/dev/null 2>&1; then
                local subopts; subopts="$($suboptions_fn)"
                local subopt_id
                for subopt_id in $subopts; do
                    local sstate="${SELECTOR_SUBOPT[$subopt_id]:-false}"
                    # Also check FEATURE_SUBOPTION_STATES (set after _apply_selector_to_plan)
                    [[ "${FEATURE_SUBOPTION_STATES[$subopt_id]:-}" == "true" ]] && sstate=true
                    [[ "$sstate" == "true" ]] || continue
                    local sw_fn="suboption_${subopt_id//-/_}_writes"
                    local swrites=""; declare -f "$sw_fn" >/dev/null 2>&1 && swrites="$($sw_fn)"
                    printf "            + %s" "$subopt_id"
                    [[ -n "$swrites" ]] && printf " (writes %s)" "$swrites"
                    printf "\n"
                done
            fi
        done
    else
        printf "  (nothing to do)\n"
    fi

    if [[ "$has_uninstall" == true ]]; then
        printf "\n  ── REMOVALS ──────────────────────────────────────\n"
        for id in "${FEATURES[@]}"; do
            action="${FEATURE_ACTIONS[$id]:-skip}"
            [[ "$action" == "uninstall" ]] || continue
            local title_fn="feature_${id//-/_}_title"
            local title; title="$($title_fn 2>/dev/null || echo "$id")"
            printf "  - uninstall  %s\n" "$title"
        done
    fi

    printf "  ══════════════════════════════════════════════════\n\n"
}

# _apply_selector_to_plan
# Copy SELECTOR_ACTION → FEATURE_ACTIONS and SELECTOR_SUBOPT → FEATURE_SUBOPTION_STATES.
_apply_selector_to_plan() {
    local id
    for id in "${FEATURES[@]}"; do
        FEATURE_ACTIONS["$id"]="${SELECTOR_ACTION[$id]:-skip}"
    done
    local subopt_id
    for subopt_id in "${!SELECTOR_SUBOPT[@]}"; do
        FEATURE_SUBOPTION_STATES["$subopt_id"]="${SELECTOR_SUBOPT[$subopt_id]}"
    done
}

# run_interactive_selector
# Show the checklist, collect choices, confirm. On return, FEATURE_ACTIONS is set.
# On 'q': exit 0 without changing anything.
run_interactive_selector() {
    _selector_init

    local changed_msg=""

    while true; do
        # Reprint: push old output up (SSH-safe; no cursor addressing)
        printf '\n\n\n'
        _selector_render "$changed_msg"
        changed_msg=""

        printf "  > "
        local input=""
        IFS= read -r input 2>/dev/null || { printf "\n  EOF\n"; exit 0; }

        case "$input" in
            q|Q)
                printf "\n  Quit — no changes made.\n"
                exit 0
                ;;
            a)
                # All: install (or update if installed)
                local id
                for id in "${FEATURES[@]}"; do
                    if [[ "${SELECTOR_IS_INSTALLED[$id]:-false}" == "true" ]]; then
                        SELECTOR_ACTION["$id"]="update"
                    else
                        SELECTOR_ACTION["$id"]="install"
                    fi
                done
                changed_msg="  All features set to Install/Update"
                ;;
            s)
                # Skip all: skip (or keep if installed)
                local id
                for id in "${FEATURES[@]}"; do
                    if [[ "${SELECTOR_IS_INSTALLED[$id]:-false}" == "true" ]]; then
                        SELECTOR_ACTION["$id"]="keep"
                    else
                        SELECTOR_ACTION["$id"]="skip"
                    fi
                done
                changed_msg="  All features set to Skip/Keep"
                ;;
            p|P)
                # Preview plan without accepting
                _apply_selector_to_plan
                _render_plan
                printf "  Press Enter to continue..."
                local _dummy=""
                IFS= read -r _dummy 2>/dev/null || true
                ;;
            "")
                # Enter — show plan, ask for confirmation
                _apply_selector_to_plan
                _render_plan
                printf "  Proceed? [y/N] "
                local confirm=""
                IFS= read -r confirm 2>/dev/null || confirm="n"
                case "$confirm" in
                    y|Y|yes|YES)
                        return 0
                        ;;
                    *)
                        changed_msg="  Cancelled — back to selector"
                        ;;
                esac
                ;;
            *)
                # Parse <n>  or  <n>a
                if [[ "$input" =~ ^([0-9]+)a$ ]]; then
                    _selector_toggle_suboption_by_num "${BASH_REMATCH[1]}"
                    changed_msg="$_selector_msg"
                    _selector_msg=""
                elif [[ "$input" =~ ^([0-9]+)$ ]]; then
                    _selector_cycle_by_num "${BASH_REMATCH[1]}"
                    changed_msg="$_selector_msg"
                    _selector_msg=""
                else
                    changed_msg="  Unknown input: '$input'  (enter a number, <n>a, a, s, p, Enter, or q)"
                fi
                ;;
        esac
    done
}

# =============================================================================
# Main execution
# =============================================================================

log_step "Starting claude-hooks install (epic 29 registry)"

# Read manifest (first run is fine — not an error)
manifest_read

# HOUSEKEEPING (always, not a toggle)
rotate_hook_logs

# Legacy daemon cleanup — gated on pidfile under $HOME so safe with temp HOME
LEGACY_PIDFILE="$HOME/.claude/telegram_daemon.pid"
if [[ -f "$LEGACY_PIDFILE" ]]; then
    LEGACY_PID="$(cat "$LEGACY_PIDFILE" 2>/dev/null || true)"
    if [[ -n "$LEGACY_PID" ]] && kill -0 "$LEGACY_PID" 2>/dev/null; then
        log_info "Stopping legacy telegram daemon (pid $LEGACY_PID)"
        kill "$LEGACY_PID" 2>/dev/null || true
        sleep 1
        kill -9 "$LEGACY_PID" 2>/dev/null || true
    fi
    rm -f "$LEGACY_PIDFILE"
fi
rm -f "$GLOBAL_HOOKS_DIR/telegram_daemon.py"

# Validate project config
log_step "Validating and backing up configs"

if [[ ! -f "$PROJECT_CONFIG" ]]; then
    log_error "Project config not found: $PROJECT_CONFIG"
    log_error "Run this script from a project directory with .claude/settings.json"
    exit 1
fi
if ! jq empty "$PROJECT_CONFIG" 2>/dev/null; then
    log_error "Project config is not valid JSON: $PROJECT_CONFIG"
    exit 1
fi
log_info "Project config validated: $PROJECT_CONFIG"

# Validate global config if it already exists (don't create it yet — q and
# --dry-run must leave the machine byte-identical, so we defer creation and
# backup until after the user confirms the plan).
if [[ -f "$GLOBAL_CONFIG" ]]; then
    if ! jq empty "$GLOBAL_CONFIG" 2>/dev/null; then
        log_error "Global config is not valid JSON: $GLOBAL_CONFIG"
        exit 1
    fi
    log_info "Global config validated: $GLOBAL_CONFIG"
fi

# Determine and compute the plan (interactive selector or CLI flags)
if _should_use_selector; then
    # Interactive path: show the checklist, collect choices, confirm.
    # run_interactive_selector populates FEATURE_ACTIONS via _apply_selector_to_plan.
    run_interactive_selector
elif ! _is_tty && [[ "$INSTALL_YES" == false ]] \
     && [[ ${#SELECTED_FEATURES[@]} -eq 0 && "$INSTALL_ALL" == false \
           && ${#UNINSTALL_FEATURES[@]} -eq 0 && ${#WITHOUT_FEATURES[@]} -eq 0 \
           && ${#WITH_FEATURES[@]} -eq 0 ]]; then
    # No TTY, no --yes, and no explicit selection flags: error (brd §5, architecture §5.2).
    # This prevents the "install everything without asking" footgun.
    log_error "No TTY detected and --yes not set."
    log_error "  For non-interactive mode: ./install.sh --yes"
    log_error "  For explicit selection:   ./install.sh --only <features>"
    log_error "  To install everything:    ./install.sh --all --yes"
    exit 1
elif [[ "$INSTALL_YES" == true \
        && ${#SELECTED_FEATURES[@]} -eq 0 && "$INSTALL_ALL" == false \
        && ${#UNINSTALL_FEATURES[@]} -eq 0 \
        && -f "$MANIFEST_FILE" ]]; then
    # --yes with manifest and no explicit selection: manifest replay mode.
    # _check_yes_preconditions already guaranteed manifest exists in this case.
    _compute_plan_manifest_replay
else
    # Non-interactive path: use CLI flags to build FEATURE_ACTIONS.
    _compute_plan
fi

# Dependency refusal check (§5)
if ! _check_dependency_refusal; then
    exit 1
fi

# --dry-run: render plan and exit 0 without touching anything (architecture §5.3).
# No manifest written, no backup created, no file changed.
if [[ "$DRY_RUN" == true ]]; then
    _render_plan
    log_info "Dry run: no changes made."
    exit 0
fi

# Plan confirmed — now safe to create global config and backup if needed.
mkdir -p "$BACKUP_DIR"

if [[ ! -f "$GLOBAL_CONFIG" ]]; then
    log_warn "Global config doesn't exist, creating empty one"
    mkdir -p "$(dirname "$GLOBAL_CONFIG")"
    echo '{}' > "$GLOBAL_CONFIG"
fi
if ! jq empty "$GLOBAL_CONFIG" 2>/dev/null; then
    log_error "Global config is not valid JSON: $GLOBAL_CONFIG"
    exit 1
fi

BACKUP_FILE="$BACKUP_DIR/settings.json.$(date +%Y%m%d_%H%M%S).bak"
cp "$GLOBAL_CONFIG" "$BACKUP_FILE"
log_info "Backup created: $BACKUP_FILE"

# Module closure: refresh all shared modules for install/update/keep features (§3)
# Also where the TOML gate fires, once the closure is known to be non-empty.
log_step "Computing module closure"
_compute_and_install_module_closure

# Execute features in registry order (§1)
log_step "Executing feature actions"
for id in "${FEATURES[@]}"; do
    action="${FEATURE_ACTIONS[$id]:-skip}"
    case "$action" in
        install|update)
            fn="feature_${id//-/_}_install"
            if declare -f "$fn" >/dev/null 2>&1; then
                if _run_feature_guarded "$fn" "$id"; then
                    FEATURE_STATE["$id"]="installed"
                else
                    log_error "Feature '$id' failed during ${action}"
                    FEATURE_STATE["$id"]="failed"
                    FAILED_FEATURES+=("$id")
                fi
            else
                log_warn "Unknown feature id: $id"
                FEATURE_STATE["$id"]="skipped"
            fi
            ;;
        keep)
            # No wiring change. Modules already refreshed by _compute_and_install_module_closure.
            FEATURE_STATE["$id"]="installed"
            log_info "Keeping: $id (modules refreshed, no wiring change)"
            ;;
        uninstall)
            fn="feature_${id//-/_}_uninstall"
            if declare -f "$fn" >/dev/null 2>&1; then
                if _run_feature_guarded "$fn" "$id"; then
                    # Refcounted module removal
                    _refcounted_module_removal "$id"
                    FEATURE_STATE["$id"]="skipped"
                else
                    log_error "Feature '$id' failed during uninstall"
                    FEATURE_STATE["$id"]="failed"
                    FAILED_FEATURES+=("$id")
                fi
            else
                log_warn "Unknown feature id for uninstall: $id"
                FEATURE_STATE["$id"]="skipped"
            fi
            ;;
        skip)
            FEATURE_STATE["$id"]="skipped"
            ;;
    esac
done

# Build and write settings (validate-then-replace)
log_step "Merging and writing settings"
build_and_write_settings

# claude plugin calls rewrite settings.json themselves, so they run only after
# the settings write above (never between its read and its write).
_claude_plugin_step

# The epic-driver stamps go last, after every other feature has installed (their
# shared modules are what the stamps cover)
_epic_driver_finalize_stamps

# Write manifest once at end of successful run
manifest_write

# =============================================================================
# Summary report
# =============================================================================

local_user_bin_dir="$HOME/.local/bin"
local_user_completions_dir="$HOME/.local/share/bash-completion/completions"
local_claude_shell_dir="$HOME/.claude/shell"

echo ""
log_info "Success! Global config now contains:"
echo "  - permissions.allow: $(jq '.permissions.allow | length' "$GLOBAL_CONFIG") entries"
echo "  - permissions.deny: $(jq '.permissions.deny | length' "$GLOBAL_CONFIG") entries"

if [[ "$HOOKS_INSTALLED" == true ]]; then
    echo "  - hooks: installed and configured"
    echo "    - PreToolUse: Bash command interception"
    echo "    - PermissionRequest: Telegram-gated permission approval"
    echo "    - PostToolUse: Telegram message cleanup on terminal response"
    echo "    - Notification: idle_prompt → Telegram (operator-started sessions only)"
    echo "    - Stop/SubagentStop/Notification(permission_prompt)/SessionEnd → amux-spawn producer"
else
    echo "  - hooks: not installed (missing files or feature not selected)"
fi

if [[ "$STATUSLINE_INSTALLED" == true ]]; then
    echo "  - statusLine: installed and configured ($GLOBAL_STATUSLINE_DIR/statusline.py)"
else
    echo "  - statusLine: not installed (missing statusline.py or feature not selected)"
fi
echo "  - Claude Code mods (${CLAUDE_MODS[*]}): $CLAUDE_MODS_STATUS"

if [[ "$COMMANDS_INSTALLED" == true ]]; then
    echo "  - slash commands: installed ($GLOBAL_COMMANDS_DIR/) — /yolo, /yolo-off"
fi

if [[ "$AMUX_SPAWN_INSTALLED" == true ]]; then
    echo "  - amux-spawn: installed ($local_user_bin_dir/amux-spawn)"
    echo "    - amux Codex provider: $AMUX_CODEX_STATUS"
else
    echo "  - amux-spawn: not installed"
fi

if [[ "$COMPLETION_INSTALLED" == true ]]; then
    echo "  - amux-spawn completion: installed ($local_user_completions_dir/amux-spawn)"
else
    echo "  - amux-spawn completion: not installed"
fi
if [[ "$SNIPPET_INSTALLED" == true ]]; then
    echo "  - shell snippets: installed ($local_claude_shell_dir/)"
    echo "    OPT-IN (choose one):"
    echo "      source $local_claude_shell_dir/claude-profiles.bash  # profiles only"
    echo "      source $local_claude_shell_dir/amux-spawn.bash       # profiles + amux"
else
    echo "  - shell snippets: not installed"
fi

if [[ "$CLAUDE_ROLES_INSTALLED" == true ]]; then
    echo "  - claude-roles: installed ($local_claude_shell_dir/claude-roles)"
    roles_toml="$SCRIPT_DIR/.claude/roles.toml"
    if [[ -f "$roles_toml" ]]; then
        echo "  - roles.toml: found ($roles_toml)"
        echo "    Inspect routing with: claude-roles  (run from the workspace directory)"
    else
        echo "  - roles.toml: not configured in this workspace (default routing only)"
        echo "    Template: $SCRIPT_DIR/docs/roles.example.toml"
    fi
else
    echo "  - claude-roles: not installed"
fi

if [[ "$PROFILES_INSTALLED" == true ]]; then
    echo "  - profiles.toml: installed ($HOME/.claude/profiles.toml)"
    echo "    Edit with your model tokens, then re-source your chosen shell snippet"
elif [[ -f "$HOME/.claude/profiles.toml" ]]; then
    echo "  - profiles.toml: already present ($HOME/.claude/profiles.toml)"
else
    echo "  - profiles.toml: not installed (profiles.example.toml not found)"
fi

if [[ "$CONTEXT_MCP_INSTALLED" == true ]]; then
    echo "  - MCP server (context-usage): installed"
else
    echo "  - MCP server (context-usage): not installed (uv missing or server.py not found)"
fi

if [[ "$PERMISSIONS_MCP_INSTALLED" == true ]]; then
    echo "  - MCP server (permissions): installed"
else
    echo "  - MCP server (permissions): not installed (uv missing or server.py not found)"
fi

if [[ "$QUESTIONS_MCP_INSTALLED" == true ]]; then
    echo "  - MCP server (questions): installed"
else
    echo "  - MCP server (questions): not installed (uv missing or server.py not found)"
fi

if [[ "$CLAUDE_QUESTIONS_INSTALLED" == true ]]; then
    echo "  - claude-questions: installed ($local_claude_shell_dir/claude-questions)"
else
    echo "  - claude-questions: not installed"
fi

if [[ "$QUESTIONS_LISTEN_INSTALLED" == true ]]; then
    echo "  - questions-listen: installed ($local_user_bin_dir/questions-listen)"
    if [[ "$QUESTIONS_LISTEN_SERVICE_ENABLED" == true && "$QUESTIONS_LISTEN_SERVICE_RUNNING" == true ]]; then
        echo "    systemd unit enabled and restarted — check with: questions-listen --status"
    elif [[ "$QUESTIONS_LISTEN_SERVICE_ENABLED" == true ]]; then
        echo "    systemd unit enabled but NOT running — start with: systemctl --user restart claude-questions-listen"
    else
        echo "    systemd unit installed but NOT enabled"
        echo "    To enable: ./install.sh enable questions-listen"
    fi
else
    echo "  - questions-listen: not installed"
fi

echo "  - tmux options (focus-events, tab title): $TMUX_FILE_STATUS ($HOME/.tmux.conf); running server: $TMUX_LIVE_STATUS"

# Per-feature action summary
echo ""
log_info "Feature actions:"
for id in "${FEATURES[@]}"; do
    local_action="${FEATURE_ACTIONS[$id]:-skip}"
    local_state="${FEATURE_STATE[$id]:-skipped}"
    [[ "$local_action" == "skip" ]] && continue
    local_title_fn="feature_${id//-/_}_title"
    local_title="$($local_title_fn 2>/dev/null || echo "$id")"
    if [[ "$local_state" == "failed" ]]; then
        echo "  - $id: $local_action -> FAILED — $local_title"
    elif [[ "$local_action" == "uninstall" ]]; then
        echo "  - $id: uninstalled — $local_title"
    elif [[ "$local_action" == "keep" ]]; then
        echo "  - $id: kept (modules refreshed) — $local_title"
    else
        echo "  - $id: ${local_action}ed — $local_title"
    fi
done

echo ""
log_info "Other settings preserved:"
jq 'del(.permissions, .hooks, .statusLine, .subagentStatusLine, .description, .notes) | keys[]' \
    "$GLOBAL_CONFIG" 2>/dev/null | while read -r key; do
    echo "  - $key"
done || echo "  (none)"

echo ""
log_info "Backup location: $BACKUP_FILE"
log_info "To restore: cp \"$BACKUP_FILE\" \"$GLOBAL_CONFIG\""

# Gated on INSTALLED_MODULES alone, not on HOOKS_INSTALLED: that flag is only
# raised by the permission-hooks install, so a keep-path run (which refreshes
# every module through the closure without re-running any feature install)
# would otherwise skip the test entirely.
if [[ ${#INSTALLED_MODULES[@]} -gt 0 ]]; then
    echo ""
    log_info "Testing hook installation..."
    # Import exactly the modules this run installed -- not a fixed list (a
    # partial --only install legitimately lacks some) and not a glob of the
    # hooks dir (which would also drag in stale or user-authored files). A
    # module that IS installed and will not import is one that raises a
    # traceback every time Claude Code fires the hook using it.
    if _smoke_err="$(python3 - "$GLOBAL_HOOKS_DIR" "${INSTALLED_MODULES[@]}" <<'PYEOF' 2>&1
import importlib
import sys

hooks_dir, modules = sys.argv[1], sys.argv[2:]
sys.path.insert(0, hooks_dir)

failed = []
for name in sorted({m[:-3] if m.endswith(".py") else m for m in modules}):
    try:
        importlib.import_module(name)
    except BaseException as exc:  # noqa: BLE001 - report anything, never crash
        failed.append("%s: %s: %s" % (name, type(exc).__name__, exc))

if failed:
    print("\n".join(failed))
    sys.exit(1)
PYEOF
    )"; then
        log_info "Hook modules are working correctly!"
    else
        # Not "probably fine": these hooks are wired into settings.json and will
        # traceback on every fire until the import is fixed.
        log_error "Hook modules failed to import — hooks will error at runtime:"
        printf '%s\n' "$_smoke_err" | sed 's/^/    /'
        HOOK_IMPORT_FAILED=true
    fi
fi

# Failure summary and exit code (brd D17.1)
if [[ ${#FAILED_FEATURES[@]} -gt 0 ]]; then
    echo ""
    log_error "FAILURES (${#FAILED_FEATURES[@]}):"
    for fid in "${FAILED_FEATURES[@]}"; do
        local_title_fn="feature_${fid//-/_}_title"
        local_title="$($local_title_fn 2>/dev/null || echo "$fid")"
        echo "  - $fid: $local_title"
    done
    exit 1
fi

# A module that will not import is a hook that tracebacks on every fire, so the
# install did not succeed even if every feature step reported OK.
if [[ "$HOOK_IMPORT_FAILED" == true ]]; then
    exit 1
fi
