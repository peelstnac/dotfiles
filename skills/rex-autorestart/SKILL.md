---
name: rex-autorestart
description: Set up Rex server boot persistence and automatic coding-agent restart recovery (agent_keeper.lua) on any target Linux SSH host or local machine, adapting cleanly to systemd, NFS-shared homes, cron, or macOS launchd.
---

# Rex Server Autorestart & Coding-Agent Recovery Setup

Use this runbook to deploy this dotfiles repo's Rex configuration and set up native boot persistence + automatic coding-agent recovery (`rex/agent_keeper.lua`) on **any** target machine — either from a local client targeting `ssh <host>` or directly on the target host.

Keep all host-specific systemd units, LaunchAgents, and boot wrappers **on the target host** (do not commit host-specific artifacts into the shared dotfiles repo).

---

## Step 1 — Discover the Target Environment (Non-Destructive)

Run read-only probes first (over `ssh <host>` when configuring a remote machine, or locally). Never kill existing user sessions, never reboot the machine, and never overwrite existing crontabs or configs without backing them up.

1. **OS, host identity, and shell environment**:
   - `uname -s`, `uname -m`, `hostname -s`, `id -un`, `id -u`, `$HOME`, `$SHELL`, `$PATH`.
   - Over non-interactive SSH on Linux, PAM may not export user systemd variables even when `user@<uid>.service` is running. Set these before probing `systemctl --user`:
     ```sh
     export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
     [ -S "$XDG_RUNTIME_DIR/bus" ] && export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"
     ```
2. **Check whether `$HOME` is on NFS / shared storage (CRITICAL)**:
   - On Linux: `df -T "$HOME"` (look for `nfs`, `nfs4`, `lustre`, `gpfs`, `ceph`, `cifs`, `fuse.sshfs`, etc.) and check whether `${XDG_STATE_HOME:-$HOME/.local/state}/rex/machines/` already lists multiple machines.
   - **Why this matters**:
     - `~/.config/systemd/user/` lives inside `$HOME`. On an NFS-shared cluster `$HOME`, enabling `rex.service` or `rex-agent-keeper.service` without host scoping causes **every** cluster host mounting that `$HOME` to start Rex and `agent_keeper.lua`.
     - Unix domain sockets (`REX_RUNTIME_DIR`) must **never** be placed on NFS.
     - On NFS `$HOME`, always ask/confirm which hostname(s) should run Rex and add `ConditionHost=` drop-ins (Step 3A).
3. **Init system & persistence capabilities**:
   - Linux systemd: `systemctl --user show-environment >/dev/null 2>&1`
   - Linger status & rootless polkit check:
     ```sh
     loginctl show-user "$USER" -p Linger --value
     pkaction --action-id org.freedesktop.login1.set-self-linger --verbose 2>/dev/null || true
     ```
   - Fallbacks: `command -v crontab`, `command -v rc-service` (OpenRC/Alpine), or `launchctl` (macOS).
   - Snapshot any existing crontab (`crontab -l 2>/dev/null || true`) so you can verify it remains intact.
4. **Installed Rex & coding agent CLIs**:
   - Locate `rex`: `PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH" command -v rex`, `rex version`, `rex --autostart=false server status --json`.
   - Check which coding agent CLIs exist (`agy`, `claude`, `codex`, `agent`, `cursor-agent`, `grok`, `gork`) so verification targets installed CLIs.

---

## Step 2 — Deploy Rex & Modular Lua Config

1. **Install Rex if missing**:
   - Rootless Linux install (no `sudo` required, installs `~/.local/bin/rex`):
     ```sh
     curl -fsSL https://pkgs.superlogical.com/rex/install.sh | sh -s -- --user
     ```
     (Use `wget -qO-` if `curl` is unavailable; alternatively from a local client with Rex installed, `rex server install ssh://<host>`.)
2. **Locate the dotfiles repo's `rex/` directory**:
   - Check the current working repository first (`./rex/init.lua`), or resolve the local symlink target of `${XDG_CONFIG_HOME:-$HOME/.config}/rex`.
   - Required files: `init.lua`, `agents.lua`, `agent_panes.lua`, `agent_keeper.lua`.
3. **Copy/link to `${XDG_CONFIG_HOME:-$HOME/.config}/rex/` on the target host**:
   - Back up any pre-existing unrelated `init.lua` before replacing.
   - When archiving from macOS to Linux, set **`COPYFILE_DISABLE=1`** and **`--no-xattrs`** on `tar` to suppress macOS extended-attribute warnings (`LIBARCHIVE.xattr.com.apple.provenance`):
     ```sh
     COPYFILE_DISABLE=1 tar --no-xattrs -C "<repo>/rex" -cf - init.lua agents.lua agent_panes.lua agent_keeper.lua \
       | ssh <host> '
         set -euo pipefail
         cfg="${XDG_CONFIG_HOME:-$HOME/.config}/rex"
         mkdir -p "$cfg"
         tar -xf - -C "$cfg"
       '
     ```
4. **Validate syntax & config**:
   ```sh
   rex config check "${XDG_CONFIG_HOME:-$HOME/.config}/rex/init.lua"
   ```
   Confirm zero errors and zero warnings.

---

## Step 3 — Configure Native Boot Autostart for This Host

Choose the native mechanism discovered in Step 1. Do not mix multiple mechanisms for the same host (disable any older conflicting mode first).

### Option A — Linux `systemd --user` + Linger (Preferred)

1. **Enable account linger** so the user's systemd instance starts at boot without an interactive login:
   ```sh
   loginctl enable-linger "$USER"
   loginctl show-user "$USER" -p Linger --value   # expect: yes
   ```
   If polkit denies rootless linger, tell the user to run `sudo loginctl enable-linger "$USER"` (or use Option B `cron` fallback if they do not have sudo).

2. **Generate official Rex user units** (if `~/.config/systemd/user/rex.service` does not already exist):
   ```sh
   rex server install
   ```
   > **Important:** Do **NOT** pass `--user` to `rex server install` — `--user` skips linger and stops Rex on logout, killing all sessions.
   > Leave Rex's generated `rex.service` file unedited (use drop-ins under `rex.service.d/`) so `rex server install` / `rex server uninstall` stay clean.

3. **Avoid the lazy `rex.socket` trap**:
   - `rex server install` enables `rex.socket` (lazy socket activation), **not** `rex.service`. After a reboot, `rex.service` does not start — and panes/agents do not restore — until a client connects.
   - Inspect `~/.config/systemd/user/rex.service`:
     - If it lacks `WantedBy=`, add `~/.config/systemd/user/rex.service.d/10-autostart.conf`:
       ```ini
       [Install]
       WantedBy=default.target
       ```
     - Unless `rex.service` explicitly declares `Requires=` or `BindsTo=rex.socket`, disable `rex.socket` (`systemctl --user disable rex.socket`, and stop it if `rex.service` is not yet active) and enable eager `rex.service` (`systemctl --user enable rex.service`; verify `~/.config/systemd/user/default.target.wants/rex.service` exists).

4. **Create `~/.config/systemd/user/rex-agent-keeper.service`**:
   Replace `<REX_EXEC>` (e.g. `%h/.local/bin/rex` or `/usr/bin/rex`) and `<KEEPER_LUA>` (e.g. `%h/.config/rex/agent_keeper.lua`) with the target host's paths (quote paths in `ExecStart` if they could contain spaces):
   ```ini
   [Unit]
   Description=Rex Coding Agent Keeper (tracks and resumes coding agents after server restart)
   After=rex.service
   PartOf=rex.service

   [Service]
   Type=simple
   Environment=PATH=%h/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
   ExecStart="<REX_EXEC>" --autostart=false do "<KEEPER_LUA>" --all
   Restart=on-failure
   RestartSec=2

   [Install]
   WantedBy=rex.service default.target
   ```
   - `PartOf=rex.service` stops/restarts the keeper automatically whenever `rex.service` stops or restarts.
   - `--autostart=false` prevents the keeper from ever spawning a detached non-systemd Rex server if the user manually runs `rex server stop`.

5. **If `$HOME` is on NFS / shared across hosts (CRITICAL)**:
   Add `ConditionHost=` drop-ins on **both** services so systemd only runs Rex on explicitly approved host(s). Add one `ConditionHost=` line per allowed hostname (use `ConditionHost=|<host>` when listing multiple hosts so systemd ORs them):
   - `~/.config/systemd/user/rex.service.d/20-host.conf`
   - `~/.config/systemd/user/rex-agent-keeper.service.d/20-host.conf`
   ```ini
   [Unit]
   ConditionHost=<hostname>
   ```
   (For multiple approved cluster hosts: `ConditionHost=|<host1>` and `ConditionHost=|<host2>`.)

6. **Activate & reload**:
   - Check whether a non-systemd detached Rex server is already running with active sessions (`rex --autostart=false server status --json`). Never kill active user sessions; only stop an idle (`session_count == 0`) detached server before starting `rex.service`.
   - Run:
     ```sh
     systemctl --user daemon-reload
     systemctl --user enable rex.service rex-agent-keeper.service
     systemctl --user start rex.service
     systemctl --user restart rex-agent-keeper.service
     rex --autostart=false config reload
     ```
   - Restarting `rex-agent-keeper.service` while `rex.service` keeps running sees the same `instance_id`, so it reloads cleanly with zero false recovery.

---

### Option B — Linux Without Linger / Systemd (`cron @reboot` Fallback)

Use this on restricted hosts or containers where `systemctl --user` or `loginctl enable-linger` is unavailable.

1. **Install a single-instance supervisor at `~/.local/bin/rex-boot-start` (`chmod 755`)**:
   - Derive a per-host `MACHINE_ID` from `/etc/machine-id` (fallback `hostname -s`, sanitized to `[A-Za-z0-9._-]`).
   - Store `LOCK_FILE`, `KEEPER_PID_FILE`, and `LOG_FILE` under `${XDG_STATE_HOME:-$HOME/.local/state}/rex/agent-keeper/hosts/${MACHINE_ID}/` (`0700`) so NFS-shared `$HOME` directories never collide.
   - **Pin a local, non-NFS `REX_RUNTIME_DIR`**:
     - At `@reboot` without linger, `/run/user/<uid>` does not exist. Do **not** fall back to NFS `$HOME` for Unix sockets.
     - Use `/tmp/rex-runtime-$(id -u)` (refuse symlinks, `mkdir -p -m 700`, `chmod 700`, and verify `stat -c '%u'` equals `$(id -u)`).
   - Guard with `flock -n` (or atomic `mkdir` lock fallback).
   - Run `rex server start`, then loop running `rex --autostart=false do "${XDG_CONFIG_HOME:-$HOME/.config}/rex/agent_keeper.lua" --all`:
     - If it exits `0`, exit `0`.
     - If it exits non-zero, sleep 3s and check `rex --autostart=false server status`; if the server was stopped intentionally (`rex server stop`), exit `0` cleanly instead of respawning it; otherwise restart the keeper.

2. **Add one idempotent managed `@reboot` crontab entry** without altering any existing lines:
   ```sh
   existing="$(crontab -l 2>/dev/null || true)"
   filtered="$(printf '%s\n' "$existing" | grep -vF '# rex-dotfiles-managed' || true)"
   cron_line="@reboot /bin/sh -c '$HOME/.local/bin/rex-boot-start >/dev/null 2>&1 &' # rex-dotfiles-managed"
   printf '%s\n' "${filtered:+$filtered
}$cron_line" | crontab -
   ```

3. **Start it now** (`nohup ~/.local/bin/rex-boot-start >/dev/null 2>&1 </dev/null &`) and **tell the user** to export the matching runtime directory in their shell profile (`~/.profile`, `~/.bashrc`, or `~/.zshrc`) so interactive sessions connect to the same socket as `@reboot`:
   ```sh
   export REX_RUNTIME_DIR="/tmp/rex-runtime-$(id -u)"
   ```

---

### Option C — macOS Host (`launchd` LaunchAgent)

On macOS, Rex.app (or `rex server start`) manages the local server. To run `agent_keeper.lua` automatically at login:

1. Create `~/Library/LaunchAgents/com.rex.agent-keeper.plist` with:
   - `Label`: `com.rex.agent-keeper`
   - `ProgramArguments`: `["<full-path-to-rex>", "--autostart=false", "do", "<HOME>/.config/rex/agent_keeper.lua", "--all"]`
   - `EnvironmentVariables`: `PATH` including `$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin`
   - `RunAtLoad`: `true`
   - `KeepAlive`: `{ "SuccessfulExit": false }` (restarts on crash/disconnect, respects clean exit)
   - `ThrottleInterval`: `3`
   - `StandardOutPath` / `StandardErrorPath`: `${HOME}/Library/Logs/rex-agent-keeper.log`
2. Load with:
   ```sh
   launchctl bootout "gui/$(id -u)/com.rex.agent-keeper" 2>/dev/null || true
   launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.rex.agent-keeper.plist"
   ```

---

## Step 4 — Non-Destructive Live Verification Checklist

Always verify end-to-end before reporting done (never reboot the host!):

1. **Service & config health**:
   - `rex config check "${XDG_CONFIG_HOME:-$HOME/.config}/rex/init.lua"` -> 0 errors/warnings.
   - `rex --autostart=false whoami --json` (and `rex -S ssh://<host> whoami --json` from client if remote) returns `instance_id` and `host_id`.
   - Systemd mode: `systemctl --user is-enabled` & `is-active` are `enabled` / `active` for both `rex.service` and `rex-agent-keeper.service`; `loginctl show-user "$USER" -p Linger --value` is `yes`.
   - Existing user crontab entries are unchanged (compare hash before vs after).
   - State file exists at `${XDG_STATE_HOME:-$HOME/.local/state}/rex/agent-keeper/hosts/<host_id>/state.json` with mode `0600` inside `0700` dirs.

2. **Live server-restart & agent-resume test (in scratch dir `/tmp/rex-verify-test`)**:
   - Create a temporary scratch git repo (`/tmp/rex-verify-test`) and temporary Rex session (`rex new verify-test -c /tmp/rex-verify-test --json`).
   - Open at least one installed coding-agent pane (complete one tiny turn like `Reply with READY` so a conversation exists on disk) AND one plain shell pane (negative control).
   - Confirm `state.json` records the agent pane(s) + exact `agent_session_id` and does **not** record the plain shell pane.
   - Trigger a real Rex server restart (`systemctl --user restart rex.service` on systemd hosts — **never reboot the physical host**).
   - Wait ~15–25s, then verify:
     - `server.status.instance_id` changed.
     - `journalctl --user -u rex-agent-keeper -n 80 --no-pager` shows restart detection, Case A/B classification, and recovery dispatch.
     - `state.json` records the recovered block(s) under `recovered_for[<new_instance_id>]`.
     - `rex capture` + `block call process` confirm each agent pane resumed its conversation and received:
       `The server this session was hosted on may have restarted. Please resume previous activities if existing.`
     - Plain shell negative-control pane was untouched.

3. **No-double-recovery negative test**:
   - Restart **only** `rex-agent-keeper.service` (without restarting `rex.service`), wait ~5s, and confirm logs report `no restart recovery needed; same instance` and zero duplicate prompts were sent.

4. **Clean up**:
   - Kill the temporary `verify-test` session (`rex kill <session_id>`) and remove `/tmp/rex-verify-test`.
   - Leave `rex.service` and `rex-agent-keeper.service` running and healthy.

---

## Reference: `rex/agent_keeper.lua` & Rex 1.0.1 Internals

- **State isolation**: Default state path is `${XDG_STATE_HOME:-~/.local/state}/rex/agent-keeper/hosts/<host_id>/state.json` (`0600` atomic write inside `0700` dirs), resolved after `server.status` so NFS-shared `$HOME` mounts never clobber one another. Refuses to load or overwrite state files owned by a different `host_id`.
- **Per-PID session ID sources**:
  - **Antigravity (`agy`)**: open FD matching `/.gemini/antigravity-cli/presence/<uuid>.lock` (`/proc/<pid>/fd` via single `readlink` call on Linux; `lsof -n -P -Fn -p <pid>` on macOS).
  - **Claude Code (`claude`)**: Rex OSC 7577 `program_resume_records` (`--resume`/`-r`) -> fallback `${CLAUDE_CONFIG_DIR:-~/.claude}/sessions/<pid>.json` (`sessionId`).
  - **Codex (`codex`)**: `program_resume_records` first (important on Linux where Codex sets `PR_SET_DUMPABLE=0`, making `/proc/<pid>/fd` root-owned!) -> fallback open FD on `thread-writer-locks/<uuid>.lock` or `sessions/.../rollout-...-<uuid>.jsonl`.
  - **Cursor Agent (`agent` / `cursor-agent`)**: open FD matching `/.cursor/chats/<hash>/<chatId>/store.db` (plus WAL/SHM fallback).
  - **Grok Build (`grok` / `agent` / `gork`)**: `program_resume_records` (`--resume`/`-r`) -> fallback open FD matching `/.grok/sessions/<encoded-cwd>/<uuid>.jsonl`.
- **Two recovery paths**:
  - **Case A (agent already running, e.g. Claude auto-resumed via OSC 7577, or newly launched interactive Grok Build)**: Never double-launches. Polls all Case A panes in parallel until `program_status == idle` (never interrupts `working`/`blocked`) or screen stabilizes, then pastes the recovery prompt via `block.event` (`type = "paste"`) + `0.25s` pause + `com.superlogical.terminal.write` (`\r`).
  - **Case B (pane restored as a plain shell)**: Confirms foreground is a shell, prepends `cd -- '<cwd>' && ` only if `cwd` differs, and launches the CLI's interactive resume command + recovery prompt (preferring captured `agent_session_id`, falling back to `--continue` / `resume --last`, with a `<5s` `rc=1` fresh-launch fallback for 0-turn `claude`/`cursor`/`grok` sessions across POSIX shells and `fish`; `grok` launches without `-p` and queues into Case A so it stays in interactive TUI mode).
- **Rex 1.0.1 API gotchas handled in `agent_keeper.lua`**:
  - `block_closed` fires with `reason == "session"` during server shutdown -> explicitly ignored so tracked panes survive reboots (only explicit closes or 2 consecutive live sweeps in a plain shell untrack a pane).
  - `rex.block(id)` and `com.superlogical.terminal.input` do not exist in Rex 1.0.1 -> uses `rex.block.call("com.superlogical.terminal", ...)` (`agents.call_terminal`) and `block.event` paste + `write("\r")`.
- **Optional `rex.args` overrides** (for debugging/testing):
  `prompt=...`, `state_dir=...`, `sweep_interval=10`, `dry_run=true`, `once=true`, `settle_delay=1.5`, `spawn_timeout=6.0`, `ready_timeout=30.0`, `paste_enter_delay=0.25`, `verbose=true`.
