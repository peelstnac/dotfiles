-- rex/agents.lua
-- Shared coding agent catalog, process/status detection, and working directory
-- resolution for Rex (Lua 5.1, Rex 1.0.1+).
--
-- Pure Lua with zero load-time Rex API calls so it can be required from both
-- init.lua and standalone `rex do` scripts. Portable across macOS and Linux
-- (no hardcoded usernames, hostnames, or machine-specific paths).

local M = {}

local TERMINAL_CREATOR = "com.superlogical.terminal"

local SHELL_NAMES = {
  sh = true,
  bash = true,
  zsh = true,
  fish = true,
  dash = true,
  ash = true,
  ksh = true,
  mksh = true,
  oksh = true,
  pdksh = true,
  yash = true,
  csh = true,
  tcsh = true,
  nu = true,
  nushell = true,
  elvish = true,
  xonsh = true,
  login = true,
}

local function to_lower(s)
  if type(s) ~= "string" then
    return ""
  end
  return s:lower()
end

local function contains_plain(haystack, needle)
  if type(haystack) ~= "string" or haystack == "" then
    return false
  end
  return haystack:find(needle, 1, true) ~= nil
end

local function basename(path)
  if type(path) ~= "string" or path == "" then
    return ""
  end
  local trimmed = path:gsub("[/\\]+$", "")
  if trimmed == "" then
    return ""
  end
  return trimmed:match("([^/\\]+)$") or trimmed
end

local function clean_argv0_base(argv0)
  if type(argv0) ~= "string" or argv0 == "" then
    return ""
  end
  -- Strip leading '-' used for login shells (e.g. "-zsh").
  local trimmed = argv0:gsub("^%-+", "")
  return basename(trimmed)
end

local function is_absolute_path(path)
  return type(path) == "string" and path:sub(1, 1) == "/"
end

-- Exclude desktop GUI app bundles, IDE launcher shims, and background helper
-- workers so we never mistake them for interactive coding agent CLIs.
local function is_excluded_path(path)
  local p = to_lower(path)
  if p == "" then
    return false
  end
  return contains_plain(p, ".app/contents/")
    or contains_plain(p, "/.antigravity/antigravity/bin/")
    or contains_plain(p, "/resources/app/out/cli.js")
    or contains_plain(p, "cursor-agent-worker")
    or contains_plain(p, "codex-code-mode-host")
    or contains_plain(p, "/.grok/build-desktop/")
    or contains_plain(p, "/.grok/agent-host-daemon/")
    or contains_plain(p, "molten-daemon")
end

local function is_excluded_process(proc)
  if type(proc) ~= "table" then
    return false
  end
  local name = to_lower(proc.name)
  if name == "codex-code-mode-host" or contains_plain(name, "cursor-agent-worker") then
    return true
  end
  return is_excluded_path(proc.path)
    or is_excluded_path(proc.invoked_path)
    or is_excluded_path(proc.script)
    or is_excluded_path(proc.argv0)
end

-- Check whether an absolute path is a stable user-facing launcher (not an
-- internal versioned binary, package store binary, npm vendor binary, or GUI).
local function is_clean_launcher_path(path, allowed_basenames)
  if not is_absolute_path(path) then
    return false
  end
  if is_excluded_path(path) then
    return false
  end
  local p = to_lower(path)
  if contains_plain(p, "/node_modules/")
    or contains_plain(p, "/vendor/")
    or contains_plain(p, "/versions/")
    or contains_plain(p, "/downloads/")
    or contains_plain(p, "/caskroom/")
    or contains_plain(p, "/.codex/packages/")
  then
    return false
  end
  local base = to_lower(basename(path))
  return allowed_basenames[base] == true
end

local function normalize_proc(proc)
  local path = type(proc.path) == "string" and proc.path or ""
  local invoked = type(proc.invoked_path) == "string" and proc.invoked_path or ""
  local argv0 = type(proc.argv0) == "string" and proc.argv0 or ""
  local script = type(proc.script) == "string" and proc.script or ""
  local name = type(proc.name) == "string" and proc.name or ""

  return {
    raw = proc,
    name = to_lower(name),
    name_base = to_lower(basename(name)),
    path = to_lower(path),
    path_base = to_lower(basename(path)),
    invoked = to_lower(invoked),
    invoked_base = to_lower(basename(invoked)),
    argv0 = to_lower(argv0),
    argv0_base = to_lower(clean_argv0_base(argv0)),
    script = to_lower(script),
    script_base = to_lower(basename(script)),
  }
end

local function any_base_in(np, names)
  return names[np.invoked_base] == true
    or names[np.argv0_base] == true
    or names[np.name_base] == true
    or names[np.path_base] == true
end

local function any_path_contains(np, needle)
  return contains_plain(np.path, needle)
    or contains_plain(np.invoked, needle)
    or contains_plain(np.script, needle)
end

local function copy_list(list)
  local out = {}
  for i = 1, #list do
    out[i] = list[i]
  end
  return out
end

local function is_codex_platform_binary(base)
  if type(base) ~= "string" then
    return false
  end
  -- Matches platform-suffixed binaries such as codex-x86_64-unknown-linux-musl
  -- or codex-aarch64-apple-darwin without matching helpers like
  -- codex-code-mode-host.
  return base:match("^codex%-x86_64%-") ~= nil
    or base:match("^codex%-aarch64%-") ~= nil
    or base:match("^codex%-arm64%-") ~= nil
end

local function is_grok_platform_binary(base)
  if type(base) ~= "string" then
    return false
  end
  -- Matches Grok Build download binaries such as `grok-macos-aarch64` or
  -- `grok-linux-x86_64` (including 15-byte Linux /proc/pid/comm truncation
  -- like `grok-linux-x86_`).
  return base:match("^grok%-macos%-") ~= nil
    or base:match("^grok%-linux%-") ~= nil
    or base:match("^grok%-darwin%-") ~= nil
    or base:match("^grok%-windows%-") ~= nil
    or base:match("^grok%-x86_64%-") ~= nil
    or base:match("^grok%-aarch64%-") ~= nil
    or base:match("^grok%-arm64%-") ~= nil
end

local ANTIGRAVITY_NAMES = { agy = true, antigravity = true }
local CLAUDE_NAMES = { claude = true, ["claude-code"] = true }
local CODEX_NAMES = { codex = true }
local CURSOR_BINARY_NAMES = { ["cursor-agent"] = true, ["cursor-agent-sea"] = true }
local CURSOR_LAUNCHER_NAMES = { ["cursor-agent"] = true, agent = true, grok = true }
local GROK_NAMES = { grok = true, gork = true, ["grok-build"] = true }
local GROK_LAUNCHER_NAMES = { grok = true, gork = true, ["grok-build"] = true, agent = true }

M.CATALOG = {
  {
    id = "antigravity",
    name = "Antigravity",
    default_command = { "agy" },
    status_apps = { "antigravity", "agy" },
    match_process = function(np)
      if any_base_in(np, ANTIGRAVITY_NAMES) then
        return true
      end
      if any_path_contains(np, "/.gemini/antigravity-cli/") then
        return true
      end
      return false
    end,
    resolve_command = function(proc)
      if type(proc) == "table" then
        if is_clean_launcher_path(proc.invoked_path, ANTIGRAVITY_NAMES) then
          return { proc.invoked_path }
        end
        if is_clean_launcher_path(proc.path, ANTIGRAVITY_NAMES) then
          return { proc.path }
        end
        if is_clean_launcher_path(proc.argv0, ANTIGRAVITY_NAMES) then
          return { proc.argv0 }
        end
      end
      return { "agy" }
    end,
  },
  {
    id = "cursor",
    name = "Cursor Agent",
    default_command = { "cursor-agent" },
    status_apps = { "cursor-agent", "cursor_agent", "cursor" },
    match_process = function(np)
      if any_base_in(np, CURSOR_BINARY_NAMES) then
        return true
      end
      -- Cursor Agent launchers (`cursor-agent`, `agent`, `cursor agent`, or
      -- `grok` under Cursor's grok-switch) exec a bundled `node` (or SEA)
      -- under `.../cursor-agent/...` via `exec -a "$0"`.
      if any_path_contains(np, "/cursor-agent/")
        or any_path_contains(np, "/node_modules/.bin/cursor-agent")
      then
        return true
      end
      if np.argv0_base == "agent" or np.invoked_base == "agent" or np.name_base == "agent" then
        if any_path_contains(np, "cursor")
          or np.name_base == "node"
        then
          return true
        end
      end
      return false
    end,
    resolve_command = function(proc)
      if type(proc) == "table" then
        -- Cursor's wrapper uses `exec -a "$0"`, preserving whether the user
        -- invoked `agent`, `cursor-agent`, or `grok` (or its full path).
        if is_clean_launcher_path(proc.argv0, CURSOR_LAUNCHER_NAMES) then
          return { proc.argv0 }
        end
        if is_clean_launcher_path(proc.invoked_path, CURSOR_LAUNCHER_NAMES) then
          return { proc.invoked_path }
        end
        local argv0_base = to_lower(clean_argv0_base(proc.argv0))
        if argv0_base == "agent" or argv0_base == "cursor-agent" or argv0_base == "grok" then
          return { argv0_base }
        end
        local inv_base = to_lower(basename(proc.invoked_path))
        if inv_base == "agent" or inv_base == "cursor-agent" or inv_base == "grok" then
          return { inv_base }
        end
      end
      return { "cursor-agent" }
    end,
  },
  {
    id = "grok",
    name = "Grok Build",
    default_command = { "grok" },
    status_apps = { "grok", "grok-build", "grok_build", "gork" },
    match_process = function(np)
      if any_base_in(np, GROK_NAMES) then
        return true
      end
      if is_grok_platform_binary(np.name_base) or is_grok_platform_binary(np.path_base) then
        return true
      end
      -- Grok Build CLI installs into `~/.grok/downloads/grok-<os>-<arch>` with
      -- symlinks `~/.grok/bin/{grok,agent,gork}` (and optional `~/.local/bin/`).
      -- Desktop/daemon processes under `/.grok/` are already excluded above.
      if any_path_contains(np, "/.grok/") then
        return true
      end
      return false
    end,
    resolve_command = function(proc)
      if type(proc) == "table" then
        if is_clean_launcher_path(proc.invoked_path, GROK_LAUNCHER_NAMES) then
          return { proc.invoked_path }
        end
        if is_clean_launcher_path(proc.argv0, GROK_LAUNCHER_NAMES) then
          return { proc.argv0 }
        end
        if is_clean_launcher_path(proc.path, GROK_LAUNCHER_NAMES) then
          return { proc.path }
        end
        local argv0_base = to_lower(clean_argv0_base(proc.argv0))
        if GROK_LAUNCHER_NAMES[argv0_base] == true then
          return { argv0_base }
        end
        local inv_base = to_lower(basename(proc.invoked_path))
        if GROK_LAUNCHER_NAMES[inv_base] == true then
          return { inv_base }
        end
      end
      return { "grok" }
    end,
  },
  {
    id = "claude",
    name = "Claude Code",
    default_command = { "claude" },
    status_apps = { "claude", "claude-code", "claude_code" },
    match_process = function(np)
      if any_base_in(np, CLAUDE_NAMES) then
        return true
      end
      -- Native installer symlinks `~/.local/bin/claude -> ~/.local/share/claude/versions/<ver>`
      -- where `name` is just the version string (e.g. "2.1.299" / "2.1.310").
      if any_path_contains(np, "/claude/versions/")
        or any_path_contains(np, "/@anthropic-ai/claude-code/")
        or any_path_contains(np, "/node_modules/.bin/claude")
      then
        return true
      end
      if np.script_base == "claude" or np.script_base == "claude-code" then
        return true
      end
      return false
    end,
    resolve_command = function(proc)
      if type(proc) == "table" then
        if is_clean_launcher_path(proc.invoked_path, CLAUDE_NAMES) then
          return { proc.invoked_path }
        end
        if is_clean_launcher_path(proc.argv0, CLAUDE_NAMES) then
          return { proc.argv0 }
        end
      end
      return { "claude" }
    end,
  },
  {
    id = "codex",
    name = "Codex",
    default_command = { "codex" },
    status_apps = { "codex", "openai-codex", "openai_codex" },
    match_process = function(np)
      if any_base_in(np, CODEX_NAMES) then
        return true
      end
      if is_codex_platform_binary(np.name_base)
        or is_codex_platform_binary(np.path_base)
      then
        return true
      end
      if any_path_contains(np, "/@openai/codex/")
        or any_path_contains(np, "/caskroom/codex/")
        or any_path_contains(np, "/.codex/packages/standalone/")
        or any_path_contains(np, "/node_modules/.bin/codex")
      then
        return true
      end
      if np.script_base == "codex" or np.script_base == "codex.js" then
        return true
      end
      return false
    end,
    resolve_command = function(proc)
      if type(proc) == "table" then
        if is_clean_launcher_path(proc.invoked_path, CODEX_NAMES) then
          return { proc.invoked_path }
        end
        if is_clean_launcher_path(proc.argv0, CODEX_NAMES) then
          return { proc.argv0 }
        end
      end
      return { "codex" }
    end,
  },
}

M.BY_ID = {}
M.BY_STATUS_APP = {}

for _, agent in ipairs(M.CATALOG) do
  M.BY_ID[agent.id] = agent
  for _, app in ipairs(agent.status_apps or {}) do
    M.BY_STATUS_APP[to_lower(app)] = agent
  end
end

function M.is_shell_process(proc)
  if type(proc) ~= "table" then
    return false
  end
  local np = normalize_proc(proc)
  -- An interpreter running a script is not a bare shell.
  if np.script ~= "" then
    return false
  end
  return SHELL_NAMES[np.name_base] == true
    or SHELL_NAMES[np.argv0_base] == true
    or SHELL_NAMES[np.invoked_base] == true
end

-- Return live processes ordered nearest-to-foreground first:
-- foreground -> ancestors[1..n] -> child (deduplicated by pid).
function M.collect_processes(proc_info)
  local list = {}
  if type(proc_info) ~= "table" then
    return list
  end
  local seen = {}
  local function add(p)
    if type(p) ~= "table" then
      return
    end
    local pid = p.pid
    if pid ~= nil then
      -- Key by string: gopher-lua allocates a dense array slice up to integer
      -- keys (e.g. ~15 MB on high-PID Linux hosts).
      local key = tostring(pid)
      if seen[key] then
        return
      end
      seen[key] = true
    end
    list[#list + 1] = p
  end

  add(proc_info.foreground)
  if type(proc_info.ancestors) == "table" then
    for i = 1, #proc_info.ancestors do
      add(proc_info.ancestors[i])
    end
  end
  add(proc_info.child)
  return list
end

function M.match_process(proc)
  if type(proc) ~= "table" or is_excluded_process(proc) then
    return nil
  end
  local np = normalize_proc(proc)
  for _, agent in ipairs(M.CATALOG) do
    if agent.match_process(np) then
      return agent
    end
  end
  return nil
end

local function match_status_record_app(rec)
  if type(rec) ~= "table" then
    return nil
  end
  local eff = to_lower(rec.effective_app)
  if eff ~= "" and M.BY_STATUS_APP[eff] then
    return M.BY_STATUS_APP[eff]
  end
  local app = to_lower(rec.app)
  if app ~= "" and M.BY_STATUS_APP[app] then
    return M.BY_STATUS_APP[app]
  end
  return nil
end

local function owner_matches_proc(owner, proc)
  if type(owner) ~= "table" or type(proc) ~= "table" then
    return false
  end
  if owner.pid == nil or proc.pid == nil or owner.pid ~= proc.pid then
    return false
  end
  -- Compare name as well as pid when both are present to guard against PID
  -- reuse (per Rex terminal.program_status docs).
  if type(owner.name) == "string" and owner.name ~= ""
    and type(proc.name) == "string" and proc.name ~= ""
  then
    if to_lower(owner.name) ~= to_lower(proc.name) then
      return false
    end
  end
  return true
end

local function make_detection(agent, proc, source)
  local cmd = agent.resolve_command and agent.resolve_command(proc)
    or copy_list(agent.default_command)
  return {
    agent = agent,
    process = proc,
    command = cmd,
    source = source,
  }
end

-- Pure detection from `terminal.process` and optional `terminal.program_status`.
-- Prefers the matching agent closest to foreground, guarding `program_status`
-- records against stale/exited processes via live `owner` PID+name checks.
function M.detect_from_data(proc_info, status_info)
  if type(proc_info) == "table" and proc_info.last_exit ~= nil then
    return nil
  end

  local live_procs = M.collect_processes(proc_info)
  local records = type(status_info) == "table" and type(status_info.records) == "table"
    and status_info.records or nil

  for i = 1, #live_procs do
    local proc = live_procs[i]
    if not is_excluded_process(proc) then
      local by_proc = M.match_process(proc)
      if by_proc ~= nil then
        return make_detection(by_proc, proc, "process")
      end

      if records ~= nil then
        for j = 1, #records do
          local rec = records[j]
          if owner_matches_proc(rec.owner, proc) then
            local by_status = match_status_record_app(rec)
            if by_status ~= nil then
              return make_detection(by_status, proc, "program_status")
            end
          end
        end
      end
    end
  end

  -- Only if process inspection itself failed completely (proc_info == nil),
  -- fall back to active program_status records.
  if proc_info == nil and records ~= nil then
    for j = 1, #records do
      local rec = records[j]
      local state = to_lower(rec.state)
      if state == "working" or state == "blocked" or state == "idle" then
        local by_status = match_status_record_app(rec)
        if by_status ~= nil then
          return make_detection(by_status, nil, "program_status")
        end
      end
    end
  end

  return nil
end

local function percent_decode(str)
  return (str:gsub("%%(%x%x)", function(hex)
    return string.char(tonumber(hex, 16))
  end))
end

-- Parse Rex `terminal.pwd` value (either an OSC 7 `file://host/path` URL or a
-- plain filesystem path).
function M.parse_pwd(raw)
  if type(raw) ~= "string" or raw == "" then
    return nil
  end
  if raw:sub(1, 7) == "file://" then
    local path = raw:match("^file://[^/]*(/.*)$")
    if not path or path == "" then
      return nil
    end
    return percent_decode(path)
  end
  return raw
end

-- Resolve working directory using:
-- 1. matched agent process cwd
-- 2. foreground process cwd
-- 3. nearest ancestor cwd
-- 4. child process cwd
-- 5. terminal OSC 7 pwd (`pwd_info.pwd` or `pwd_info.cwd`)
function M.resolve_cwd(proc_info, matched_proc, pwd_info)
  if type(matched_proc) == "table" and type(matched_proc.cwd) == "string" and matched_proc.cwd ~= "" then
    return matched_proc.cwd
  end

  local live_procs = M.collect_processes(proc_info)
  for i = 1, #live_procs do
    local p = live_procs[i]
    if type(p.cwd) == "string" and p.cwd ~= "" then
      return p.cwd
    end
  end

  if type(pwd_info) == "table" then
    local parsed = M.parse_pwd(pwd_info.pwd or pwd_info.cwd)
    if parsed ~= nil and parsed ~= "" then
      return parsed
    end
  end

  return nil
end

local function has_non_shell_process(proc_info)
  local live_procs = M.collect_processes(proc_info)
  for i = 1, #live_procs do
    if not M.is_shell_process(live_procs[i]) then
      return true
    end
  end
  return false
end

-- Call a terminal block method via `rex.block.call` (works on Rex 1.0.1+ for
-- both local and proxied remote sessions).
function M.call_terminal(block_id, method, extra_args, session_id)
  local args = {}
  if type(extra_args) == "table" then
    for k, v in pairs(extra_args) do
      args[k] = v
    end
  end
  args.block_id = block_id
  if session_id ~= nil then
    args.session_id = session_id
  end
  return rex.block.call(TERMINAL_CREATOR, method, args)
end

-- Inspect a live Rex terminal block with minimal remote RTTs:
-- - Calls `process` first.
-- - Only calls `program_status` when foreground didn't match directly and a
--   non-shell process is active.
-- - Only calls `pwd` if `process` did not already yield a `cwd`.
function M.inspect_block(block_id, opts)
  opts = opts or {}
  if type(block_id) ~= "string" or block_id == "" then
    return nil, "no block_id"
  end

  local session_id = opts.session_id
  local proc_info, proc_err = M.call_terminal(block_id, "process", nil, session_id)
  if proc_info == nil and type(proc_err) == "string" then
    local lower_err = proc_err:lower()
    -- Non-terminal block or missing block: skip follow-up terminal calls.
    if contains_plain(lower_err, "not found")
      or contains_plain(lower_err, "creator")
      or contains_plain(lower_err, "no such method")
    then
      return nil, proc_err
    end
  end

  local status_info = nil
  local detected = nil

  -- Fast path: foreground itself matches an agent directly (1 RTT total).
  if type(proc_info) == "table" and proc_info.last_exit == nil and proc_info.foreground ~= nil then
    local fg_agent = M.match_process(proc_info.foreground)
    if fg_agent ~= nil then
      detected = make_detection(fg_agent, proc_info.foreground, "process")
    end
  end

  if detected == nil then
    local need_status = opts.always_fetch_status == true
      or proc_info == nil
      or (proc_info.last_exit == nil and has_non_shell_process(proc_info))
    if need_status then
      status_info = M.call_terminal(block_id, "program_status", nil, session_id)
    end
    detected = M.detect_from_data(proc_info, status_info)
  end

  local matched_proc = detected and detected.process or nil
  local cwd = M.resolve_cwd(proc_info, matched_proc, nil)
  if cwd == nil and opts.skip_pwd ~= true then
    local pwd_info = M.call_terminal(block_id, "pwd", nil, session_id)
    cwd = M.resolve_cwd(proc_info, matched_proc, pwd_info)
  end

  return {
    block_id = block_id,
    agent = detected and detected.agent or nil,
    process = matched_proc,
    command = detected and detected.command or nil,
    source = detected and detected.source or nil,
    cwd = cwd,
    proc_info = proc_info,
    proc_err = proc_err,
    status_info = status_info,
  }
end

return M
