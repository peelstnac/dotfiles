#!/usr/bin/env bash
# install-local.sh
# Portable macOS/Linux installer for this Rex, Research Lab & Swarm dotfiles repository.
# - Symlinks ${XDG_CONFIG_HOME:-$HOME/.config}/rex -> <repo>/rex
# - Symlinks $HOME/.local/bin/lab -> <repo>/research/bin/lab
# - Symlinks $HOME/.local/bin/swarm -> <repo>/swarm/bin/swarm
# - Symlinks cross-agent skills (host-setup, rex-autorestart, research-init, research, swarm, swarm-coord) into:
#     $HOME/.agents/skills/<skill>  (Antigravity, Codex, Cursor, Grok Build, OpenCode, Pi)
#     $HOME/.claude/skills/<skill>  (Claude Code, Cursor, Grok Build)
# - Backs up any pre-existing non-matching targets safely
# - Checks whether ~/.local/bin is in PATH
# - Runs `rex config check` and reloads a running local Rex server without autostarting one

set -euo pipefail

DRY_RUN=0

usage() {
  cat <<'EOF'
Usage: install-local.sh [--dry-run] [-h|--help]

Install Rex configuration, the `lab` and `swarm` CLIs, and cross-agent skills locally (15 symlinks):
  ${XDG_CONFIG_HOME:-$HOME/.config}/rex     -> <repo>/rex
  $HOME/.local/bin/lab                      -> <repo>/research/bin/lab
  $HOME/.local/bin/swarm                    -> <repo>/swarm/bin/swarm
  $HOME/.agents/skills/host-setup           -> <repo>/skills/host-setup
  $HOME/.claude/skills/host-setup           -> <repo>/skills/host-setup
  $HOME/.agents/skills/rex-autorestart      -> <repo>/skills/rex-autorestart
  $HOME/.claude/skills/rex-autorestart      -> <repo>/skills/rex-autorestart
  $HOME/.agents/skills/research-init        -> <repo>/skills/research-init
  $HOME/.claude/skills/research-init        -> <repo>/skills/research-init
  $HOME/.agents/skills/research             -> <repo>/skills/research
  $HOME/.claude/skills/research             -> <repo>/skills/research
  $HOME/.agents/skills/swarm                -> <repo>/skills/swarm
  $HOME/.claude/skills/swarm                -> <repo>/skills/swarm
  $HOME/.agents/skills/swarm-coord          -> <repo>/skills/swarm-coord
  $HOME/.claude/skills/swarm-coord          -> <repo>/skills/swarm-coord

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
SOURCE_LAB_BIN="$REPO_DIR/research/bin/lab"
SOURCE_SWARM_BIN="$REPO_DIR/swarm/bin/swarm"
SKILLS=(host-setup rex-autorestart research-init research swarm swarm-coord)

if [ ! -f "$SOURCE_REX_DIR/init.lua" ]; then
  printf 'Error: expected Rex config at %s/init.lua\n' "$SOURCE_REX_DIR" >&2
  exit 1
fi

if [ ! -f "$SOURCE_LAB_BIN" ]; then
  printf 'Error: expected lab CLI at %s\n' "$SOURCE_LAB_BIN" >&2
  exit 1
fi

if [ ! -x "$SOURCE_LAB_BIN" ]; then
  printf 'Warning: %s is not marked executable (run: chmod +x %s)\n' "$SOURCE_LAB_BIN" "$SOURCE_LAB_BIN" >&2
fi

if [ ! -f "$SOURCE_SWARM_BIN" ]; then
  printf 'Error: expected swarm CLI at %s\n' "$SOURCE_SWARM_BIN" >&2
  exit 1
fi

if [ ! -x "$SOURCE_SWARM_BIN" ]; then
  printf 'Warning: %s is not marked executable (run: chmod +x %s)\n' "$SOURCE_SWARM_BIN" "$SOURCE_SWARM_BIN" >&2
fi

for skill in "${SKILLS[@]}"; do
  if [ ! -f "$REPO_DIR/skills/$skill/SKILL.md" ]; then
    printf 'Error: expected skill at %s/skills/%s/SKILL.md\n' "$REPO_DIR" "$skill" >&2
    exit 1
  fi
done

HOME_DIR="${HOME%/}"
CONFIG_BASE="${XDG_CONFIG_HOME:-$HOME_DIR/.config}"
TARGET_REX_DIR="${CONFIG_BASE%/}/rex"
TARGET_LAB_BIN="$HOME_DIR/.local/bin/lab"
TARGET_SWARM_BIN="$HOME_DIR/.local/bin/swarm"

run_cmd() {
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] %s\n' "$*"
    return 0
  fi
  "$@"
}

# Portable macOS/Linux canonical path resolver for both files and directories
# without requiring GNU `readlink -f`.
canonical_path() {
  local target="$1"
  local dir base link
  local depth=0

  while [ "$target" != "/" ] && [ "${target%/}" != "$target" ]; do
    target="${target%/}"
  done

  while [ -L "$target" ]; do
    depth=$((depth + 1))
    if [ "$depth" -gt 40 ]; then
      return 1
    fi
    dir="$(dirname -- "$target")"
    link="$(readlink -- "$target")" || return 1
    case "$link" in
      /*) target="$link" ;;
      *)  target="$dir/$link" ;;
    esac
    while [ "$target" != "/" ] && [ "${target%/}" != "$target" ]; do
      target="${target%/}"
    done
  done

  if [ -d "$target" ]; then
    (cd -- "$target" 2>/dev/null && pwd -P) || return 1
  elif [ -e "$target" ]; then
    dir="$(dirname -- "$target")"
    base="$(basename -- "$target")"
    dir="$(cd -- "$dir" 2>/dev/null && pwd -P)" || return 1
    printf '%s/%s\n' "${dir%/}" "$base"
  else
    return 1
  fi
}

install_symlink() {
  local src="$1"
  local dst="$2"
  local expected_target

  expected_target="$(canonical_path "$src" || printf '%s\n' "$src")"

  if [ -L "$dst" ]; then
    local existing_target
    existing_target="$(canonical_path "$dst" || true)"
    if [ "$existing_target" = "$expected_target" ]; then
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
install_symlink "$SOURCE_LAB_BIN" "$TARGET_LAB_BIN"
install_symlink "$SOURCE_SWARM_BIN" "$TARGET_SWARM_BIN"

for skill in "${SKILLS[@]}"; do
  install_symlink "$REPO_DIR/skills/$skill" "$HOME_DIR/.agents/skills/$skill"
  install_symlink "$REPO_DIR/skills/$skill" "$HOME_DIR/.claude/skills/$skill"
done

case ":${PATH:-}:" in
  *":$HOME_DIR/.local/bin:"*|*":$HOME_DIR/.local/bin/:"*) ;;
  *)
    printf 'Note: %s/.local/bin is not in your PATH. Add it to your shell profile to run `lab` and `swarm` directly:\n' "$HOME_DIR"
    printf '  export PATH="$HOME/.local/bin:$PATH"\n'
    ;;
esac

REX_BIN="$(PATH="$HOME_DIR/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH" command -v rex || true)"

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
  printf 'Local Rex config, lab/swarm CLIs, and skills installed and reloaded.\n'
else
  printf 'Local Rex server is not currently running; config will load on next start.\n'
fi
