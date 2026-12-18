#!/usr/bin/env bash
# install-local.sh
# Portable macOS/Linux installer for this Rex, Research Lab & Swarm dotfiles repository.
# - Symlinks ${XDG_CONFIG_HOME:-$HOME/.config}/rex -> <repo>/rex
# - Symlinks $HOME/.local/bin/lab -> <repo>/research/bin/lab
# - Symlinks $HOME/.local/bin/swarm -> <repo>/swarm/bin/swarm
# - Symlinks cross-agent skills (host-setup, rex-autorestart, research-init, research, swarm, swarm-coord) into:
#     $HOME/.agents/skills/<skill>  (Antigravity, Codex, Cursor, Grok Build, OpenCode, Pi)
#     $HOME/.claude/skills/<skill>  (Claude Code, Cursor, Grok Build)
# - Syncs external skill repos declared in skills/external.json (unless --skip-external is passed)
#   into ${XDG_DATA_HOME:-$HOME/.local/share}/dotfiles-external-skills/<name> and symlinks each
#   skill directory containing SKILL.md into both ~/.agents/skills/ and ~/.claude/skills/
# - Backs up any pre-existing non-matching targets safely
# - Checks whether ~/.local/bin is in PATH
# - Runs `rex config check` and reloads a running local Rex server without autostarting one

set -euo pipefail

DRY_RUN=0
SKIP_EXTERNAL=0

usage() {
  cat <<'EOF'
Usage: install-local.sh [--dry-run] [--skip-external] [-h|--help]

Install Rex configuration, the `lab` and `swarm` CLIs, and cross-agent skills locally (15 local symlinks):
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

External skills (when skills/external.json exists and --skip-external is not set):
  Clones/updates each repo in $EXTERNAL_SKILLS_MANIFEST (default: <repo>/skills/external.json)
  into $EXTERNAL_SKILLS_DIR/<name> (default: ${XDG_DATA_HOME:-$HOME/.local/share}/dotfiles-external-skills/<name>)
  and symlinks every skill directory containing SKILL.md into both ~/.agents/skills/ and ~/.claude/skills/.

Options:
  --dry-run        Print actions without modifying files, syncing external repos, or reloading Rex
  --skip-external  Skip cloning/updating external skill repos from skills/external.json
  -h, --help       Show this help message
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --skip-external)
      SKIP_EXTERNAL=1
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
DATA_BASE="${XDG_DATA_HOME:-$HOME_DIR/.local/share}"
TARGET_REX_DIR="${CONFIG_BASE%/}/rex"
TARGET_LAB_BIN="$HOME_DIR/.local/bin/lab"
TARGET_SWARM_BIN="$HOME_DIR/.local/bin/swarm"
EXTERNAL_SKILLS_MANIFEST="${EXTERNAL_SKILLS_MANIFEST:-$REPO_DIR/skills/external.json}"
EXTERNAL_SKILLS_DIR="${EXTERNAL_SKILLS_DIR:-${DATA_BASE%/}/dotfiles-external-skills}"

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

is_bundled_skill() {
  local check="$1"
  local s
  for s in "${SKILLS[@]}"; do
    if [ "$s" = "$check" ]; then
      return 0
    fi
  done
  return 1
}

link_external_repo_skills() {
  local repo_dir="$1"
  local repo_label="$2"
  local found=0
  local candidate skill_name

  for candidate in "$repo_dir"/*/; do
    [ -d "$candidate" ] || continue
    candidate="${candidate%/}"
    skill_name="$(basename -- "$candidate")"
    [ "$skill_name" = ".git" ] && continue
    [ -f "$candidate/SKILL.md" ] || continue
    if is_bundled_skill "$skill_name"; then
      printf 'Warning: external skill %s from %s conflicts with bundled skill; skipping.\n' "$skill_name" "$repo_label" >&2
      continue
    fi
    install_symlink "$candidate" "$HOME_DIR/.agents/skills/$skill_name"
    install_symlink "$candidate" "$HOME_DIR/.claude/skills/$skill_name"
    found=$((found + 1))
  done

  if [ -d "$repo_dir/skills" ] && [ ! -f "$repo_dir/skills/SKILL.md" ]; then
    for candidate in "$repo_dir/skills"/*/; do
      [ -d "$candidate" ] || continue
      candidate="${candidate%/}"
      skill_name="$(basename -- "$candidate")"
      [ "$skill_name" = ".git" ] && continue
      [ -f "$candidate/SKILL.md" ] || continue
      if is_bundled_skill "$skill_name"; then
        printf 'Warning: external skill %s from %s conflicts with bundled skill; skipping.\n' "$skill_name" "$repo_label" >&2
        continue
      fi
      install_symlink "$candidate" "$HOME_DIR/.agents/skills/$skill_name"
      install_symlink "$candidate" "$HOME_DIR/.claude/skills/$skill_name"
      found=$((found + 1))
    done
  fi

  if [ "$found" -eq 0 ]; then
    printf 'Warning: no skill directories containing SKILL.md found in %s\n' "$repo_dir" >&2
  fi
}

sync_external_skills() {
  if [ "$SKIP_EXTERNAL" -eq 1 ]; then
    printf 'Skipping external skills (--skip-external).\n'
    return 0
  fi

  if [ ! -f "$EXTERNAL_SKILLS_MANIFEST" ]; then
    return 0
  fi

  if ! command -v python3 >/dev/null 2>&1; then
    printf 'Warning: python3 not found on PATH; skipping external skills from %s.\n' "$EXTERNAL_SKILLS_MANIFEST" >&2
    return 0
  fi

  if ! command -v git >/dev/null 2>&1; then
    printf 'Warning: git not found on PATH; skipping external skills from %s.\n' "$EXTERNAL_SKILLS_MANIFEST" >&2
    return 0
  fi

  local external_entries
  if ! external_entries="$(python3 - "$EXTERNAL_SKILLS_MANIFEST" <<'PY'
import json
import sys

manifest_path = sys.argv[1]
with open(manifest_path, "r", encoding="utf-8") as fh:
    data = json.load(fh)
repos = data.get("repos", [])
if not isinstance(repos, list):
    raise ValueError("'repos' must be a JSON array")
for entry in repos:
    if not isinstance(entry, dict):
        continue
    name = str(entry.get("name", "")).strip()
    url = str(entry.get("url", "")).strip()
    if not name or not url:
        continue
    if "/" in name or "\\" in name or name in (".", ".."):
        print(f"Warning: skipping unsafe external repo name: {name!r}", file=sys.stderr)
        continue
    print(f"{name}\t{url}")
PY
  )"; then
    printf 'Warning: failed to parse external skills manifest %s; skipping external skills.\n' "$EXTERNAL_SKILLS_MANIFEST" >&2
    return 0
  fi

  if [ -z "$external_entries" ]; then
    return 0
  fi

  local repo_name repo_url target_dir
  while IFS=$'\t' read -r repo_name repo_url; do
    [ -n "$repo_name" ] && [ -n "$repo_url" ] || continue
    target_dir="${EXTERNAL_SKILLS_DIR%/}/$repo_name"

    if [ "$DRY_RUN" -eq 1 ]; then
      printf '[dry-run] Would clone/update %s -> %s and symlink all skill dirs containing SKILL.md into %s/.agents/skills/ and %s/.claude/skills/\n' \
        "$repo_url" "$target_dir" "$HOME_DIR" "$HOME_DIR"
      continue
    fi

    mkdir -p "$EXTERNAL_SKILLS_DIR"

    if [ -d "$target_dir/.git" ]; then
      printf 'Updating external skill repo %s (%s)...\n' "$repo_name" "$repo_url"
      if ! GIT_TERMINAL_PROMPT=0 git -C "$target_dir" pull --ff-only --quiet </dev/null; then
        printf 'Warning: failed to update external skill repo %s from %s; keeping existing local copy.\n' "$repo_name" "$repo_url" >&2
      fi
    else
      if [ -e "$target_dir" ] || [ -L "$target_dir" ]; then
        printf 'Warning: %s already exists and is not a git repo; skipping clone of %s.\n' "$target_dir" "$repo_url" >&2
        continue
      fi
      printf 'Cloning external skill repo %s (%s -> %s)...\n' "$repo_name" "$repo_url" "$target_dir"
      if ! GIT_TERMINAL_PROMPT=0 git clone --depth 1 --quiet "$repo_url" "$target_dir" </dev/null; then
        printf 'Warning: failed to clone external skill repo %s from %s; continuing without it.\n' "$repo_name" "$repo_url" >&2
        continue
      fi
    fi

    link_external_repo_skills "$target_dir" "$repo_name"
  done <<< "$external_entries"
}

install_symlink "$SOURCE_REX_DIR" "$TARGET_REX_DIR"
install_symlink "$SOURCE_LAB_BIN" "$TARGET_LAB_BIN"
install_symlink "$SOURCE_SWARM_BIN" "$TARGET_SWARM_BIN"

for skill in "${SKILLS[@]}"; do
  install_symlink "$REPO_DIR/skills/$skill" "$HOME_DIR/.agents/skills/$skill"
  install_symlink "$REPO_DIR/skills/$skill" "$HOME_DIR/.claude/skills/$skill"
done

sync_external_skills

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
