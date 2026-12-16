#!/usr/bin/env bash
# install-local.sh
# Portable macOS/Linux installer for this Rex dotfiles repository.
# - Symlinks ${XDG_CONFIG_HOME:-$HOME/.config}/rex -> <repo>/rex
# - Symlinks cross-agent skill rex-autorestart into:
#     $HOME/.agents/skills/rex-autorestart  (Antigravity, Codex, Cursor, OpenCode, Pi)
#     $HOME/.claude/skills/rex-autorestart  (Claude Code, Cursor)
# - Backs up any pre-existing non-matching targets safely
# - Runs `rex config check` and reloads a running local Rex server without autostarting one

set -euo pipefail

DRY_RUN=0

usage() {
  cat <<'EOF'
Usage: install-local.sh [--dry-run] [-h|--help]

Install Rex configuration and cross-agent skills locally by symlinking:
  ${XDG_CONFIG_HOME:-$HOME/.config}/rex     -> <repo>/rex
  $HOME/.agents/skills/rex-autorestart      -> <repo>/skills/rex-autorestart
  $HOME/.claude/skills/rex-autorestart      -> <repo>/skills/rex-autorestart

Options:
  --dry-run   Print actions without modifying files or reloading Rex
  -h, --help  Show this help message
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      printf 'Error: unknown argument: %s\n\n' "$1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd -P)"
SOURCE_REX_DIR="$REPO_DIR/rex"
SOURCE_SKILL_DIR="$REPO_DIR/skills/rex-autorestart"

if [ ! -f "$SOURCE_REX_DIR/init.lua" ]; then
  printf 'Error: expected Rex config at %s/init.lua\n' "$SOURCE_REX_DIR" >&2
  exit 1
fi

if [ ! -f "$SOURCE_SKILL_DIR/SKILL.md" ]; then
  printf 'Error: expected skill at %s/SKILL.md\n' "$SOURCE_SKILL_DIR" >&2
  exit 1
fi

CONFIG_BASE="${XDG_CONFIG_HOME:-$HOME/.config}"
TARGET_REX_DIR="${CONFIG_BASE%/}/rex"
TARGET_AGENTS_SKILL="$HOME/.agents/skills/rex-autorestart"
TARGET_CLAUDE_SKILL="$HOME/.claude/skills/rex-autorestart"

run_cmd() {
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] %s\n' "$*"
    return 0
  fi
  "$@"
}

canonical_dir() {
  (cd -- "$1" 2>/dev/null && pwd -P) || return 1
}

install_symlink() {
  local src="$1"
  local dst="$2"

  if [ -L "$dst" ]; then
    local existing_target
    existing_target="$(canonical_dir "$dst" || true)"
    if [ "$existing_target" = "$src" ]; then
      printf 'Already linked: %s -> %s\n' "$dst" "$src"
      return 0
    fi
  fi

  if [ -e "$dst" ] || [ -L "$dst" ]; then
    local ts backup_path
    ts="$(date +%Y%m%d-%H%M%S)"
    backup_path="${dst}.bak.${ts}"
    if [ -e "$backup_path" ] || [ -L "$backup_path" ]; then
      backup_path="${backup_path}.$$"
    fi
    printf 'Backing up existing %s -> %s\n' "$dst" "$backup_path"
    run_cmd mv "$dst" "$backup_path"
  fi

  run_cmd mkdir -p "$(dirname -- "$dst")"
  printf 'Linking %s -> %s\n' "$dst" "$src"
  run_cmd ln -s "$src" "$dst"
}

install_symlink "$SOURCE_REX_DIR" "$TARGET_REX_DIR"
install_symlink "$SOURCE_SKILL_DIR" "$TARGET_AGENTS_SKILL"
install_symlink "$SOURCE_SKILL_DIR" "$TARGET_CLAUDE_SKILL"

REX_BIN="$(PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH" command -v rex || true)"

if [ -z "$REX_BIN" ]; then
  printf 'Note: rex CLI not found on PATH; skipping config check and reload.\n'
  exit 0
fi

check_target="$TARGET_REX_DIR/init.lua"
if [ "$DRY_RUN" -eq 1 ]; then
  check_target="$SOURCE_REX_DIR/init.lua"
fi

printf 'Checking Rex config (%s)...\n' "$check_target"
"$REX_BIN" config check "$check_target"

if "$REX_BIN" --autostart=false server status >/dev/null 2>&1; then
  printf 'Reloading running local Rex server...\n'
  run_cmd "$REX_BIN" --autostart=false config reload
  printf 'Local Rex config and skills installed and reloaded.\n'
else
  printf 'Local Rex server is not currently running; config will load on next start.\n'
fi
