-- rex/agent_keeper.lua
-- Feature 2: Coding Agent State Tracker & Post-Restart Auto-Recovery Daemon
-- for Rex (Lua 5.1, Rex 1.0.1+).
--
-- Run as a long-lived script across all sessions on the Rex server host:
--   rex do ~/.config/rex/agent_keeper.lua --all
--
-- Optional `rex.args` overrides:
--   prompt=...             Recovery prompt sent to resumed agents
--   state_dir=...          Override state directory (default: $XDG_STATE_HOME/rex/agent-keeper/hosts/<host_id>)
--   sweep_interval=10      Periodic live sweep interval in seconds
--   dry_run=true           Log recovery actions without sending input or mutating state
--   once=true              Run startup/recovery + one sweep and exit (useful for testing)
--   settle_delay=1.5       Seconds to wait on restart before inspecting restored panes
--   spawn_timeout=6.0      Max seconds to wait for restored panes to spawn a live process
--   ready_timeout=30.0     Max seconds to wait for auto-resumed TUIs (Case A) to be ready
--   paste_enter_delay=0.25 Pause between bracketed paste and Enter key (\r)
--   verbose=true           Enable debug logging

-- ============================================================================
-- 1. Module search path bootstrap (portable across macOS and Linux)
-- ============================================================================

local function prepend_lua_dir(dir)
  if type(dir) ~= "string" or dir == "" then
    return
  end
  dir = dir:gsub("/+$", "")
  if dir == "" then
    return
  end
  local entry = dir .. "/?.lua"
  if package.path:find(entry, 1, true) == nil then
    package.path = entry .. ";" .. package.path
  end
end

local function bootstrap_package_path()
  local home = os.getenv("HOME")
  local xdg_config = os.getenv("XDG_CONFIG_HOME")
  if type(home) == "string" and home ~= "" then
    prepend_lua_dir(home .. "/.config/rex")
  end
  if type(xdg_config) == "string" and xdg_config ~= "" then
    prepend_lua_dir(xdg_config .. "/rex")
  end

  if type(debug) == "table" and type(debug.getinfo) == "function" then
    local info = debug.getinfo(1, "S")
    local src = info and info.source or nil
    if type(src) == "string" and src:sub(1, 1) == "@" then
      local file = src:sub(2)
      local dir = file:match("^(.*)/[^/]+$")
      if dir and dir ~= "" then
        prepend_lua_dir(dir)
      end
    end
  end
end

bootstrap_package_path()

local agents = require("agents")

-- ============================================================================
-- 2. Configuration & Logging
-- ============================================================================

local DEFAULT_PROMPT = "The server this session was hosted on may have restarted. Please resume previous activities if existing."
local TERMINAL_CREATOR = "com.superlogical.terminal"
local MAX_RECOVERED_INSTANCES = 10
local UUID_PAT = "(%x%x%x%x%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%x%x%x%x%x%x%x%x)"

local function arg_bool(v, default_val)
  if v == nil then
    return default_val
  end
  if type(v) == "boolean" then
    return v
  end
  if type(v) == "string" then
    local l = v:lower()
    if l == "true" or l == "1" or l == "yes" then
      return true
    end
    if l == "false" or l == "0" or l == "no" then
      return false
    end
  end
  return default_val
end

local function arg_number(v, default_val, min_val)
  local n = tonumber(v)
  if n == nil then
    n = default_val
  end
  if min_val ~= nil and n < min_val then
    n = min_val
  end
  return n
end

local function default_state_dir()
  local xdg_state = os.getenv("XDG_STATE_HOME")
  if type(xdg_state) == "string" and xdg_state ~= "" then
    return xdg_state:gsub("/+$", "") .. "/rex/agent-keeper"
  end
  local home = os.getenv("HOME")
  if type(home) == "string" and home ~= "" then
    return home:gsub("/+$", "") .. "/.local/state/rex/agent-keeper"
  end
  return "/tmp/rex-agent-keeper"
end

local raw_args = (type(rex) == "table" and type(rex.args) == "table") and rex.args or {}
local explicit_state_dir = (type(raw_args.state_dir) == "string" and raw_args.state_dir ~= "")

local cfg = {
  prompt = (type(raw_args.prompt) == "string" and raw_args.prompt ~= "")
    and raw_args.prompt or DEFAULT_PROMPT,
  state_dir = explicit_state_dir
    and raw_args.state_dir:gsub("/+$", "") or default_state_dir(),
  explicit_state_dir = explicit_state_dir,
  sweep_interval = arg_number(raw_args.sweep_interval, 10, 1),
  dry_run = arg_bool(raw_args.dry_run, false),
  once = arg_bool(raw_args.once, false),
  settle_delay = arg_number(raw_args.settle_delay, 1.5, 0),
  spawn_timeout = arg_number(raw_args.spawn_timeout, 6.0, 0),
  ready_timeout = arg_number(raw_args.ready_timeout, 30.0, 1),
  paste_enter_delay = arg_number(raw_args.paste_enter_delay, 0.25, 0.05),
  verbose = arg_bool(raw_args.verbose, false),
}

local active_state_dir = cfg.state_dir
local active_state_path = active_state_dir .. "/state.json"

local function log_msg(level, msg)
  if level == "debug" and not cfg.verbose then
    return
  end
  local line = "[agent-keeper] " .. tostring(msg)
  if type(rex) == "table" and type(rex.log) == "function" then
    rex.log(level, line)
  else
    io.stderr:write(line .. "\n")
  end
end

local function log_debug(msg) log_msg("debug", msg) end
local function log_info(msg)  log_msg("info", msg)  end
local function log_warn(msg)  log_msg("warn", msg)  end
local function log_error(msg) log_msg("error", msg) end

-- ============================================================================
-- 3. Small Utilities (pure Lua + rex.exec)
-- ============================================================================

local detected_os = nil

local function get_os()
  if detected_os ~= nil then
    return detected_os
  end
  local r = rex.exec({ "uname", "-s" }, { timeout = 2 })
  if r and r.ok and type(r.stdout) == "string" then
    local name = r.stdout:gsub("%s+$", ""):lower()
    if name == "linux" then
      detected_os = "linux"
    elseif name == "darwin" then
      detected_os = "darwin"
    else
      detected_os = name
    end
  else
    detected_os = "unknown"
  end
  return detected_os
end

local function trim(s)
  if type(s) ~= "string" then
    return ""
  end
  return (s:gsub("^%s+", ""):gsub("%s+$", ""))
end

local function normalize_path(p)
  if type(p) ~= "string" or p == "" then
    return nil
  end
  if p == "/" then
    return "/"
  end
  return (p:gsub("/+$", ""))
end

local function copy_array(arr)
  local out = {}
  if type(arr) ~= "table" then
    return out
  end
  for i = 1, #arr do
    out[i] = arr[i]
  end
  return out
end

local function arrays_equal(a, b)
  if type(a) ~= "table" or type(b) ~= "table" then
    return a == b
  end
  if #a ~= #b then
    return false
  end
  for i = 1, #a do
    if a[i] ~= b[i] then
      return false
    end
  end
  return true
end

local function read_file(path)
  if type(path) ~= "string" or path == "" then
    return nil
  end
  local f = io.open(path, "rb")
  if not f then
    return nil
  end
  local content = f:read("*a")
  f:close()
  return content
end

local function is_safe_session_id(sid)
  if type(sid) ~= "string" or sid == "" or #sid > 128 then
    return false
  end
  -- Allow UUIDs and standard alphanumeric/dash/underscore/colon/dot IDs only.
  return sid:match("^[%w%-%._:]+$") ~= nil
end

local function shell_quote(str)
  local s = tostring(str or "")
  return "'" .. s:gsub("'", "'\\''") .. "'"
end

local function shell_quote_cmd(bin)
  local s = tostring(bin or "")
  if s ~= "" and s:match("^[%w%._/%-%+:@]+$") ~= nil then
    return s
  end
  return shell_quote(s)
end

-- ============================================================================
-- 4. Atomic State Persistence (0600 file inside 0700 directory)
-- ============================================================================

local tmp_counter = 0

local function make_empty_state()
  return {
    version = 1,
    instance_id = nil,
    host_id = nil,
    updated_at = os.time(),
    blocks = {},
    recovered_for = {},
    recovered_order = {},
  }
end

local function normalize_state(raw)
  local st = make_empty_state()
  if type(raw) ~= "table" then
    return st
  end
  if type(raw.instance_id) == "string" and raw.instance_id ~= "" then
    st.instance_id = raw.instance_id
  end
  if type(raw.host_id) == "string" and raw.host_id ~= "" then
    st.host_id = raw.host_id
  end
  if type(raw.updated_at) == "number" then
    st.updated_at = raw.updated_at
  end
  if type(raw.blocks) == "table" then
    st.blocks = raw.blocks
  end
  if type(raw.recovered_for) == "table" then
    st.recovered_for = raw.recovered_for
  end
  if type(raw.recovered_order) == "table" then
    local seen = {}
    for i = 1, #raw.recovered_order do
      local id = raw.recovered_order[i]
      if type(id) == "string" and st.recovered_for[id] ~= nil and not seen[id] then
        seen[id] = true
        st.recovered_order[#st.recovered_order + 1] = id
      end
    end
    for id in pairs(st.recovered_for) do
      if type(id) == "string" and not seen[id] then
        seen[id] = true
        st.recovered_order[#st.recovered_order + 1] = id
      end
    end
  else
    for id in pairs(st.recovered_for) do
      if type(id) == "string" then
        st.recovered_order[#st.recovered_order + 1] = id
      end
    end
  end
  return st
end

local function sanitize_host_key(raw)
  if type(raw) ~= "string" then
    return nil
  end
  local cleaned = raw:gsub("[^%w%-%._]", "")
  if cleaned == "" or cleaned == "." or cleaned == ".." then
    return nil
  end
  return cleaned
end

local function resolve_host_key(status_host_id)
  local key = sanitize_host_key(status_host_id)
  if key ~= nil then
    return key
  end

  local mid = read_file("/etc/machine-id") or read_file("/var/lib/dbus/machine-id")
  if type(mid) == "string" then
    key = sanitize_host_key(trim(mid))
    if key ~= nil then
      return key
    end
  end

  local r = rex.exec({ "hostname", "-s" }, { timeout = 2 })
  if r and r.ok and type(r.stdout) == "string" then
    key = sanitize_host_key(trim(r.stdout))
    if key ~= nil then
      return key
    end
  end

  return "default"
end

local function init_state_paths(status_host_id)
  if cfg.explicit_state_dir then
    active_state_dir = cfg.state_dir
  else
    local host_key = resolve_host_key(status_host_id)
    active_state_dir = cfg.state_dir .. "/hosts/" .. host_key
  end
  active_state_path = active_state_dir .. "/state.json"
end

local function ensure_state_dir()
  local r1, err1 = rex.exec({ "mkdir", "-p", active_state_dir }, { timeout = 3 })
  if not r1 or not r1.ok then
    return nil, "mkdir state_dir failed: " .. tostring(err1 or (r1 and r1.stderr))
  end
  rex.exec({ "chmod", "700", cfg.state_dir }, { timeout = 3 })
  if not cfg.explicit_state_dir then
    rex.exec({ "chmod", "700", cfg.state_dir .. "/hosts" }, { timeout = 3 })
  end
  rex.exec({ "chmod", "700", active_state_dir }, { timeout = 3 })
  return true
end

local function load_state(expected_host_id)
  local text = read_file(active_state_path)
  if text == nil or text == "" then
    return make_empty_state(), false
  end
  local decoded, err = rex.json.decode(text)
  if type(decoded) ~= "table" then
    log_warn("failed to decode state file " .. active_state_path .. ": " .. tostring(err))
    return make_empty_state(), false
  end
  local normalized = normalize_state(decoded)
  if type(expected_host_id) == "string" and expected_host_id ~= ""
    and type(normalized.host_id) == "string" and normalized.host_id ~= ""
    and normalized.host_id ~= expected_host_id
  then
    log_warn(string.format(
      "ignoring state file %s belonging to different host_id (%s != %s)",
      active_state_path,
      normalized.host_id,
      expected_host_id
    ))
    return make_empty_state(), false
  end
  return normalized, true
end

local function prune_recovered_for(st, max_keep)
  max_keep = max_keep or MAX_RECOVERED_INSTANCES
  local order = st.recovered_order or {}
  while #order > max_keep do
    local oldest = table.remove(order, 1)
    if oldest ~= nil then
      st.recovered_for[oldest] = nil
    end
  end
  -- Drop any orphaned entries not in recovered_order.
  local keep = {}
  for i = 1, #order do
    keep[order[i]] = true
  end
  for id in pairs(st.recovered_for) do
    if not keep[id] then
      st.recovered_for[id] = nil
    end
  end
  st.recovered_order = order
end

local function record_recovered(st, instance_id, block_id, agent_id, mode)
  if type(instance_id) ~= "string" or instance_id == "" then
    return
  end
  if st.recovered_for[instance_id] == nil then
    st.recovered_for[instance_id] = {}
    st.recovered_order[#st.recovered_order + 1] = instance_id
  end
  st.recovered_for[instance_id][block_id] = {
    agent = agent_id,
    mode = mode,
    recovered_at = os.time(),
  }
  prune_recovered_for(st, MAX_RECOVERED_INSTANCES)
end

local function is_already_recovered(st, instance_id, block_id)
  if type(instance_id) ~= "string" or instance_id == "" then
    return false
  end
  local bucket = st.recovered_for and st.recovered_for[instance_id]
  return type(bucket) == "table" and bucket[block_id] ~= nil
end

local function save_state(st)
  if cfg.dry_run then
    log_debug("dry_run enabled: skipping state save")
    return true
  end

  -- Guard against overwriting a state file that belongs to another host_id.
  if type(st.host_id) == "string" and st.host_id ~= "" then
    local existing_text = read_file(active_state_path)
    if existing_text ~= nil and existing_text ~= "" then
      local existing_obj = rex.json.decode(existing_text)
      if type(existing_obj) == "table"
        and type(existing_obj.host_id) == "string"
        and existing_obj.host_id ~= ""
        and existing_obj.host_id ~= st.host_id
      then
        local msg = string.format(
          "refusing to overwrite %s owned by host_id %s (current host_id %s)",
          active_state_path,
          existing_obj.host_id,
          st.host_id
        )
        log_error(msg)
        return nil, msg
      end
    end
  end

  local ok_dir, dir_err = ensure_state_dir()
  if not ok_dir then
    log_error(dir_err)
    return nil, dir_err
  end

  st.updated_at = os.time()
  local encoded, enc_err = rex.json.encode(st, { indent = true })
  if encoded == nil then
    log_error("failed to encode state JSON: " .. tostring(enc_err))
    return nil, enc_err
  end

  tmp_counter = tmp_counter + 1
  local tmp_path = string.format("%s.tmp.%d.%d", active_state_path, os.time(), tmp_counter)
  local f, open_err = io.open(tmp_path, "wb")
  if not f then
    log_error("failed to open temp state file: " .. tostring(open_err))
    return nil, open_err
  end
  local ok_write, write_err = f:write(encoded .. "\n")
  f:close()
  if not ok_write then
    os.remove(tmp_path)
    log_error("failed to write temp state file: " .. tostring(write_err))
    return nil, write_err
  end

  rex.exec({ "chmod", "600", tmp_path }, { timeout = 3 })
  local ok_rename, rename_err = os.rename(tmp_path, active_state_path)
  if not ok_rename then
    os.remove(tmp_path)
    log_error("failed to rename temp state file: " .. tostring(rename_err))
    return nil, rename_err
  end
  return true
end

-- ============================================================================
-- 5. Per-PID Coding Agent Session / Conversation ID Resolution
-- ============================================================================

local linux_readlink_multi = nil

local function supports_linux_readlink_multi()
  if linux_readlink_multi ~= nil then
    return linux_readlink_multi
  end
  local r = rex.exec({ "readlink", "/proc/self/exe", "/proc/self/exe" }, { timeout = 2 })
  local lines = 0
  if r and type(r.stdout) == "string" then
    for _ in r.stdout:gmatch("[^\r\n]+") do
      lines = lines + 1
    end
  end
  linux_readlink_multi = (lines >= 2)
  return linux_readlink_multi
end

local function list_open_fds(pid)
  if type(pid) ~= "number" or pid <= 0 then
    return nil
  end
  local pid_str = tostring(math.floor(pid))
  local os_name = get_os()
  local fds = {}

  if os_name == "linux" then
    local cmd
    if supports_linux_readlink_multi() then
      cmd = 'readlink /proc/"$1"/fd/* 2>/dev/null || true'
    else
      cmd = 'for f in /proc/"$1"/fd/*; do [ -L "$f" ] && readlink "$f" 2>/dev/null; done'
    end
    local r = rex.exec({ "sh", "-c", cmd, "_", pid_str }, { timeout = 2 })
    if not r or type(r.stdout) ~= "string" then
      return nil
    end
    for line in r.stdout:gmatch("[^\r\n]+") do
      local cleaned = line:gsub(" %(deleted%)$", "")
      if cleaned ~= "" then
        fds[#fds + 1] = cleaned
      end
    end
    return fds
  elseif os_name == "darwin" then
    local r = rex.exec({ "lsof", "-n", "-P", "-Fn", "-p", pid_str }, { timeout = 3 })
    if not r or type(r.stdout) ~= "string" then
      return nil
    end
    for line in r.stdout:gmatch("[^\r\n]+") do
      if line:sub(1, 2) == "n/" then
        fds[#fds + 1] = line:sub(2)
      end
    end
    return fds
  end

  return nil
end

local function extract_flag_value_from_argv(argv, flag_long, flag_short)
  if type(argv) ~= "table" then
    return nil
  end
  local long_prefix = flag_long .. "="
  local short_prefix = flag_short and (flag_short .. "=") or nil

  for i = 1, #argv do
    local tok = argv[i]
    if type(tok) == "string" then
      if tok == flag_long or (flag_short ~= nil and tok == flag_short) then
        local nxt = argv[i + 1]
        if type(nxt) == "string" and nxt ~= "" and nxt:sub(1, 1) ~= "-" then
          return nxt
        end
      elseif tok:sub(1, #long_prefix) == long_prefix then
        local val = tok:sub(#long_prefix + 1)
        if val ~= "" then
          return val
        end
      elseif short_prefix ~= nil and tok:sub(1, #short_prefix) == short_prefix then
        local val = tok:sub(#short_prefix + 1)
        if val ~= "" then
          return val
        end
      end
    end
  end
  return nil
end

local function extract_env_var(env_list, key)
  if type(env_list) ~= "table" then
    return nil
  end
  local prefix = key .. "="
  for i = 1, #env_list do
    local entry = env_list[i]
    if type(entry) == "string" and entry:sub(1, #prefix) == prefix then
      local val = entry:sub(#prefix + 1)
      if val ~= "" then
        return val
      end
    end
  end
  return nil
end

local function extract_claude_sid_from_records(records, candidate_pids)
  if type(records) ~= "table" or #records == 0 then
    return nil, nil
  end
  local pid_set = {}
  for i = 1, #candidate_pids do
    pid_set[tostring(candidate_pids[i])] = true
  end

  local function try_record(rec)
    if type(rec) ~= "table" then
      return nil, nil
    end
    local cfg_dir = extract_env_var(rec.env, "CLAUDE_CONFIG_DIR")
    local sid = extract_flag_value_from_argv(rec.command, "--resume", "-r")
      or extract_flag_value_from_argv(rec.reported_command, "--resume", "-r")
    if is_safe_session_id(sid) then
      return sid, cfg_dir
    end
    return nil, cfg_dir
  end

  local found_cfg_dir = nil
  -- Pass 1: chosen record
  for i = 1, #records do
    if records[i].chosen == true then
      local sid, cfg_dir = try_record(records[i])
      found_cfg_dir = found_cfg_dir or cfg_dir
      if sid ~= nil then
        return sid, found_cfg_dir
      end
    end
  end
  -- Pass 2: record owned by one of the live candidate PIDs
  for i = 1, #records do
    local owner = records[i].owner
    if type(owner) == "table" and owner.pid ~= nil and pid_set[tostring(owner.pid)] then
      local sid, cfg_dir = try_record(records[i])
      found_cfg_dir = found_cfg_dir or cfg_dir
      if sid ~= nil then
        return sid, found_cfg_dir
      end
    end
  end
  -- Pass 3: any claude record
  for i = 1, #records do
    local prog = type(records[i].program) == "string" and records[i].program:lower() or ""
    if prog == "claude" or prog == "claude-code" then
      local sid, cfg_dir = try_record(records[i])
      found_cfg_dir = found_cfg_dir or cfg_dir
      if sid ~= nil then
        return sid, found_cfg_dir
      end
    end
  end

  return nil, found_cfg_dir
end

local function extract_claude_sid_from_disk(candidate_pids, extra_cfg_dir)
  local dirs = {}
  local seen = {}
  local function add_dir(d)
    if type(d) == "string" and d ~= "" then
      local norm = d:gsub("/+$", "")
      if norm ~= "" and not seen[norm] then
        seen[norm] = true
        dirs[#dirs + 1] = norm
      end
    end
  end

  add_dir(extra_cfg_dir)
  add_dir(os.getenv("CLAUDE_CONFIG_DIR"))
  local home = os.getenv("HOME")
  if type(home) == "string" and home ~= "" then
    add_dir(home:gsub("/+$", "") .. "/.claude")
  end

  for i = 1, #candidate_pids do
    local pid_str = tostring(math.floor(candidate_pids[i]))
    for j = 1, #dirs do
      local content = read_file(dirs[j] .. "/sessions/" .. pid_str .. ".json")
      if content ~= nil and content ~= "" then
        local obj = rex.json.decode(content)
        if type(obj) == "table" and is_safe_session_id(obj.sessionId) then
          return obj.sessionId
        end
      end
    end
  end

  return nil
end

local function extract_codex_sid_from_records(records)
  if type(records) ~= "table" then
    return nil
  end
  for i = 1, #records do
    local rec = records[i]
    local cmd = rec.command or rec.reported_command
    if type(cmd) == "table" then
      for j = 1, #cmd do
        if cmd[j] == "resume" and type(cmd[j + 1]) == "string" then
          local cand = cmd[j + 1]
          if cand:sub(1, 1) ~= "-" and is_safe_session_id(cand) then
            return cand
          end
        end
      end
    end
  end
  return nil
end

local function extract_grok_sid_from_records(records)
  if type(records) ~= "table" then
    return nil
  end
  for i = 1, #records do
    local rec = records[i]
    if type(rec) == "table" then
      local sid = extract_flag_value_from_argv(rec.command, "--resume", "-r")
        or extract_flag_value_from_argv(rec.reported_command, "--resume", "-r")
      if is_safe_session_id(sid) then
        return sid
      end
    end
  end
  return nil
end

local function extract_sid_from_fds(agent_id, fds)
  if type(fds) ~= "table" or #fds == 0 then
    return nil
  end

  if agent_id == "antigravity" then
    for i = 1, #fds do
      local path = fds[i]
      local uuid = path:match("/%.gemini/antigravity%-cli/presence/" .. UUID_PAT .. "%.lock$")
      if uuid ~= nil and is_safe_session_id(uuid) then
        return uuid
      end
    end
    for i = 1, #fds do
      local path = fds[i]
      if path:find("antigravity", 1, true) ~= nil then
        local uuid = path:match("/presence/" .. UUID_PAT .. "%.lock$")
        if uuid ~= nil and is_safe_session_id(uuid) then
          return uuid
        end
      end
    end
    return nil
  end

  if agent_id == "codex" then
    -- Pass 1: per-thread lock file (most specific)
    for i = 1, #fds do
      local uuid = fds[i]:match("/thread%-writer%-locks/" .. UUID_PAT .. "%.lock$")
      if uuid ~= nil and is_safe_session_id(uuid) then
        return uuid
      end
    end
    -- Pass 2: rollout transcript jsonl
    for i = 1, #fds do
      local uuid = fds[i]:match("/sessions/.*rollout%-.*" .. UUID_PAT .. "%.jsonl$")
      if uuid ~= nil and is_safe_session_id(uuid) then
        return uuid
      end
    end
    return nil
  end

  if agent_id == "cursor" then
    -- Pass 1: primary SQLite store.db
    for i = 1, #fds do
      local chat_id = fds[i]:match("/%.cursor/chats/[^/]+/([^/]+)/store%.db$")
      if chat_id ~= nil and is_safe_session_id(chat_id) then
        return chat_id
      end
    end
    -- Pass 2: WAL / SHM sidecar if store.db FD wasn't returned first
    for i = 1, #fds do
      local chat_id = fds[i]:match("/%.cursor/chats/[^/]+/([^/]+)/store%.db%-[ws][ah][lm]$")
      if chat_id ~= nil and is_safe_session_id(chat_id) then
        return chat_id
      end
    end
    return nil
  end

  if agent_id == "grok" then
    -- Grok Build stores per-project JSONL transcripts under
    -- `${GROK_HOME:-~/.grok}/sessions/<encoded-cwd>/<uuid>.jsonl`.
    for i = 1, #fds do
      local uuid = fds[i]:match("/%.grok/sessions/[^/]+/" .. UUID_PAT .. "%.jsonl$")
      if uuid ~= nil and is_safe_session_id(uuid) then
        return uuid
      end
    end
    for i = 1, #fds do
      local path = fds[i]
      if path:find("grok", 1, true) ~= nil then
        local uuid = path:match("/sessions/[^/]+/" .. UUID_PAT .. "%.jsonl$")
        if uuid ~= nil and is_safe_session_id(uuid) then
          return uuid
        end
      end
    end
    return nil
  end

  return nil
end

local function collect_candidate_pids(agent_id, proc_info, matched_proc)
  local pids = {}
  local seen = {}
  local function add_pid(pid)
    if type(pid) == "number" and pid > 0 then
      -- Key by string to avoid gopher-lua sparse integer array allocation.
      local key = tostring(pid)
      if not seen[key] then
        seen[key] = true
        pids[#pids + 1] = pid
      end
    end
  end

  if type(matched_proc) == "table" then
    add_pid(matched_proc.pid)
  end
  local procs = agents.collect_processes(proc_info)
  for i = 1, #procs do
    local p = procs[i]
    local m = agents.match_process(p)
    if m ~= nil and m.id == agent_id then
      add_pid(p.pid)
    end
  end
  return pids
end

local function resolve_agent_session_id(agent_id, block_id, session_id, proc_info, matched_proc)
  local pids = collect_candidate_pids(agent_id, proc_info, matched_proc)

  if agent_id == "claude" then
    local pr = agents.call_terminal(block_id, "program_resume_records", nil, session_id)
    local records = (type(pr) == "table" and type(pr.records) == "table") and pr.records or nil
    local sid, extra_cfg_dir = extract_claude_sid_from_records(records, pids)
    if sid ~= nil then
      return sid
    end
    return extract_claude_sid_from_disk(pids, extra_cfg_dir)
  end

  if agent_id == "codex" then
    local pr = agents.call_terminal(block_id, "program_resume_records", nil, session_id)
    if type(pr) == "table" and type(pr.records) == "table" and #pr.records > 0 then
      local sid = extract_codex_sid_from_records(pr.records)
      if sid ~= nil then
        return sid
      end
    end
  end

  if agent_id == "grok" then
    local pr = agents.call_terminal(block_id, "program_resume_records", nil, session_id)
    if type(pr) == "table" and type(pr.records) == "table" and #pr.records > 0 then
      local sid = extract_grok_sid_from_records(pr.records)
      if sid ~= nil then
        return sid
      end
    end
  end

  if agent_id == "antigravity" or agent_id == "codex" or agent_id == "cursor" or agent_id == "grok" then
    for i = 1, #pids do
      local fds = list_open_fds(pids[i])
      local sid = extract_sid_from_fds(agent_id, fds)
      if sid ~= nil then
        return sid
      end
    end
  end

  return nil
end

-- ============================================================================
-- 6. Resume Command Construction & Input Delivery (Rex 1.0.1 API)
-- ============================================================================

local POSIX_SHELLS = {
  sh = true,
  bash = true,
  zsh = true,
  dash = true,
  ash = true,
  ksh = true,
  mksh = true,
  oksh = true,
  pdksh = true,
  yash = true,
}

local function detect_shell_kind(proc_info)
  if type(proc_info) ~= "table" then
    return "posix"
  end
  local p = proc_info.foreground or proc_info.child
  if type(p) ~= "table" then
    return "posix"
  end
  local raw = (type(p.name) == "string" and p.name ~= "") and p.name
    or (type(p.argv0) == "string" and p.argv0 or "")
  raw = raw:gsub("^%-+", "")
  local base = (raw:match("([^/\\]+)$") or raw):lower()
  if base == "fish" then
    return "fish"
  end
  if POSIX_SHELLS[base] then
    return "posix"
  end
  return "other"
end

local function is_plain_shell_block(proc_info)
  if type(proc_info) ~= "table" or proc_info.last_exit ~= nil then
    return false
  end
  if proc_info.foreground ~= nil then
    return agents.is_shell_process(proc_info.foreground)
  end
  if proc_info.child ~= nil then
    return agents.is_shell_process(proc_info.child)
  end
  return false
end

local function resolve_launch_binary(saved)
  if type(saved.command) == "table" and type(saved.command[1]) == "string" and saved.command[1] ~= "" then
    return saved.command[1]
  end
  local spec = agents.BY_ID[saved.agent]
  if spec and type(spec.default_command) == "table" and spec.default_command[1] then
    return spec.default_command[1]
  end
  return saved.agent
end

local function build_resume_command(saved, live_cwd, prompt, shell_kind)
  local agent_id = saved.agent
  local bin = shell_quote_cmd(resolve_launch_binary(saved))
  local sid = is_safe_session_id(saved.agent_session_id) and saved.agent_session_id or nil
  local q_prompt = shell_quote(prompt)
  local resume_cmd = nil
  local needs_post_launch_prompt = false

  if agent_id == "antigravity" then
    if sid ~= nil then
      resume_cmd = string.format("%s --resume %s -i %s", bin, shell_quote(sid), q_prompt)
    else
      resume_cmd = string.format("%s --continue -i %s", bin, q_prompt)
    end
  elseif agent_id == "claude" then
    if sid ~= nil then
      resume_cmd = string.format("%s --resume=%s %s", bin, shell_quote(sid), q_prompt)
    else
      resume_cmd = string.format("%s --continue %s", bin, q_prompt)
    end
  elseif agent_id == "codex" then
    if sid ~= nil then
      resume_cmd = string.format("%s resume %s %s", bin, shell_quote(sid), q_prompt)
    else
      resume_cmd = string.format("%s resume --last %s", bin, q_prompt)
    end
  elseif agent_id == "cursor" then
    if sid ~= nil then
      resume_cmd = string.format("%s --resume=%s %s", bin, shell_quote(sid), q_prompt)
    else
      resume_cmd = string.format("%s --continue %s", bin, q_prompt)
    end
  elseif agent_id == "grok" then
    -- Grok Build CLI runs in headless one-shot mode if given `-p` or a bare
    -- prompt, so launch the interactive TUI resume first and deliver the
    -- recovery prompt via Case A TUI readiness + bracketed paste.
    if sid ~= nil then
      resume_cmd = string.format("%s --resume %s", bin, shell_quote(sid))
    else
      resume_cmd = string.format("%s --continue", bin)
    end
    needs_post_launch_prompt = true
  else
    return nil, false
  end

  -- Guard `claude`, `cursor`, and `grok`: exiting rc=1 in <5s when continuing
  -- an empty 0-turn directory (or missing session UUID) falls back cleanly to
  -- a fresh interactive CLI without sending a confusing recovery prompt.
  local wrapped = resume_cmd
  if agent_id == "claude" or agent_id == "cursor" or agent_id == "grok" then
    if shell_kind == "posix" then
      -- Use a current-shell brace group (not a subshell `( ... )`) so the
      -- interactive shell keeps the resumed CLI in the foreground process group
      -- visible to Rex's `terminal.process` (required for subsequent restarts
      -- and Feature 1 same-CLI splits).
      wrapped = string.format(
        '{ _t=$(date +%%s); %s; _rc=$?; if [ "$_rc" -eq 1 ] && [ $(($(date +%%s) - _t)) -lt 5 ]; then %s; fi; unset _t _rc; }',
        resume_cmd,
        bin
      )
    elseif shell_kind == "fish" then
      wrapped = string.format(
        "begin; set -l _t (date +%%s); %s; set -l _rc $status; if test $_rc -eq 1 -a (math (date +%%s) - $_t) -lt 5; %s; end; end",
        resume_cmd,
        bin
      )
    end
  end

  local saved_cwd = normalize_path(saved.cwd)
  local current_cwd = normalize_path(live_cwd)
  if saved_cwd ~= nil and saved_cwd ~= current_cwd then
    if shell_kind == "posix" or shell_kind == "fish" then
      return string.format("cd -- %s && %s", shell_quote(saved_cwd), wrapped), needs_post_launch_prompt
    end
    return string.format("cd %s && %s", shell_quote(saved_cwd), wrapped), needs_post_launch_prompt
  end

  return wrapped, needs_post_launch_prompt
end

local function send_paste_and_enter(session_id, block_id, text)
  if cfg.dry_run then
    log_info(string.format("[dry_run] would paste to %s (%s): %s", block_id, session_id, text))
    return true
  end

  local res, err = rex.call("block.event", {
    session_id = session_id,
    block_id = block_id,
    event = {
      type = "paste",
      payload = { text = text },
    },
  })
  if res == nil then
    return nil, "block.event paste failed: " .. tostring(err)
  end

  rex.sleep(cfg.paste_enter_delay)

  local wres, werr = agents.call_terminal(block_id, "write", { data = "\r" }, session_id)
  if wres == nil then
    return nil, "terminal.write enter failed: " .. tostring(werr)
  end
  return true
end

-- ============================================================================
-- 7. Terminal Screen / Readiness Inspection
-- ============================================================================

local function read_terminal_tail(session_id, block_id)
  local fmt = agents.call_terminal(
    block_id,
    "format",
    { format = "text", trim = true, max_bytes = 65536 },
    session_id
  )
  if type(fmt) ~= "table" or type(fmt.content) ~= "string" then
    return nil
  end
  local text = fmt.content
  if fmt.id ~= nil and type(fmt.total) == "number" and fmt.total > #text then
    local tail_offset = math.max(0, fmt.total - 16384)
    local blob = agents.call_terminal(
      block_id,
      "blob_read",
      { id = fmt.id, offset = tail_offset, max_bytes = 16384 },
      session_id
    )
    if type(blob) == "table" and type(blob.data) == "string" then
      text = blob.data
    end
  end
  text = trim(text)
  if #text > 2048 then
    text = text:sub(-2048)
  end
  return text
end

local function has_bracketed_paste_mode(session_id, block_id)
  local res = agents.call_terminal(block_id, "modes", nil, session_id)
  if type(res) ~= "table" or type(res.modes) ~= "table" then
    return false
  end
  for i = 1, #res.modes do
    local m = res.modes[i]
    if m.set == true and (m.name == "bracketed_paste" or m.number == 2004) then
      return true
    end
  end
  return false
end

local function get_program_status_state(status_info, agent_id, pid)
  if type(status_info) ~= "table" or type(status_info.records) ~= "table" then
    return nil
  end
  local matched_idle = false
  local matched_busy = false
  local spec = agents.BY_ID[agent_id]
  local app_set = {}
  if spec and type(spec.status_apps) == "table" then
    for i = 1, #spec.status_apps do
      app_set[spec.status_apps[i]:lower()] = true
    end
  end

  for i = 1, #status_info.records do
    local rec = status_info.records[i]
    local owner_pid = type(rec.owner) == "table" and rec.owner.pid or nil
    local eff = type(rec.effective_app) == "string" and rec.effective_app:lower() or ""
    local app = type(rec.app) == "string" and rec.app:lower() or ""
    local belongs = (pid ~= nil and owner_pid == pid)
      or (eff ~= "" and app_set[eff] == true)
      or (app ~= "" and app_set[app] == true)

    if belongs then
      local st = type(rec.state) == "string" and rec.state:lower() or ""
      if st == "working" or st == "blocked" then
        matched_busy = true
      elseif st == "idle" or st == "done" then
        matched_idle = true
      end
    end
  end

  if matched_busy then
    return "busy"
  end
  if matched_idle then
    return "idle"
  end
  return nil
end

local function screen_looks_like_tui_prompt(text)
  if type(text) ~= "string" or text == "" then
    return false
  end
  -- Common prompt / box-drawing glyphs emitted by Claude, Codex, Antigravity, Cursor TUIs.
  return text:find(">", 1, true) ~= nil
    or text:find("❯", 1, true) ~= nil
    or text:find("›", 1, true) ~= nil
    or text:find("╭", 1, true) ~= nil
    or text:find("╰", 1, true) ~= nil
    or text:find("─", 1, true) ~= nil
    or text:find("?", 1, true) ~= nil
end

-- ============================================================================
-- 8. Rex Server Enumeration & Live Tracking State
-- ============================================================================

local state = make_empty_state()
local is_recovering = false
local shell_miss_count = {}
local pending_followups = {}
local last_inspected_at = {}
local sweep_count = 0
local attached_all = false

local function ensure_attached_all()
  if attached_all then
    return true
  end
  local res, err = rex.call("session.attach_all", { event_scope = "all" })
  if res ~= nil then
    attached_all = true
    return true
  end
  log_debug("session.attach_all returned: " .. tostring(err))
  return false
end

local function fetch_server_status(max_attempts)
  max_attempts = max_attempts or 1
  local last_err = nil
  for attempt = 1, max_attempts do
    local st, err = rex.call("server.status")
    if type(st) == "table" and type(st.instance_id) == "string" and st.instance_id ~= "" then
      return st, nil
    end
    last_err = err
    if attempt < max_attempts then
      rex.sleep(0.5)
    end
  end
  return nil, last_err
end

-- Returns map[block_id] = { session_id, block_id, creator_name, flavor, host_id, placement }
local function list_all_live_blocks()
  local sl, sl_err = rex.call("session.list")
  if type(sl) ~= "table" then
    return nil, "session.list failed: " .. tostring(sl_err)
  end

  local sessions = type(sl.sessions) == "table" and sl.sessions or {}
  local blocks_by_id = {}

  for i = 1, #sessions do
    local s = sessions[i]
    local sid = s.session_id
    if type(sid) == "string" and sid ~= "" then
      local bl, bl_err = rex.call("session.list_blocks", { session_id = sid })
      if bl == nil and type(bl_err) == "string" and bl_err:lower():find("not attached", 1, true) ~= nil then
        if ensure_attached_all() then
          bl, bl_err = rex.call("session.list_blocks", { session_id = sid })
        end
      end
      if type(bl) == "table" and type(bl.blocks) == "table" then
        for j = 1, #bl.blocks do
          local b = bl.blocks[j]
          if type(b.block_id) == "string" and b.block_id ~= "" then
            blocks_by_id[b.block_id] = {
              session_id = sid,
              block_id = b.block_id,
              creator_name = b.creator_name,
              flavor = b.flavor,
              host_id = b.host_id,
              placement = b.placement,
            }
          end
        end
      elseif bl == nil then
        log_debug("session.list_blocks(" .. sid .. ") failed: " .. tostring(bl_err))
      end
    end
  end

  return blocks_by_id, nil
end

local function is_terminal_block_meta(meta)
  if type(meta) ~= "table" then
    return true
  end
  return meta.creator_name == nil or meta.creator_name == TERMINAL_CREATOR
end

local function block_entry_changed(old_entry, new_entry)
  if old_entry == nil then
    return true
  end
  return old_entry.session_id ~= new_entry.session_id
    or old_entry.agent ~= new_entry.agent
    or old_entry.cwd ~= new_entry.cwd
    or old_entry.agent_session_id ~= new_entry.agent_session_id
    or old_entry.pid ~= new_entry.pid
    or not arrays_equal(old_entry.command, new_entry.command)
end

local function cancel_followup(block_id)
  local t = pending_followups[block_id]
  if t ~= nil then
    pcall(function() t:cancel() end)
    pending_followups[block_id] = nil
  end
end

local inspect_and_record_block

local function schedule_sid_followup(session_id, block_id)
  cancel_followup(block_id)
  if cfg.once then
    return
  end
  pending_followups[block_id] = rex.after(2.0, function()
    pending_followups[block_id] = nil
    if is_recovering then
      return
    end
    local dirty = inspect_and_record_block(session_id, block_id, false, true)
    if dirty then
      save_state(state)
    end
  end)
end

-- Inspect one live block and update `state.blocks[block_id]`.
-- Returns true if `state` changed and needs saving.
inspect_and_record_block = function(session_id, block_id, allow_miss_increment, force_sid_refresh)
  if type(session_id) ~= "string" or session_id == "" or type(block_id) ~= "string" or block_id == "" then
    return false
  end

  local info = agents.inspect_block(block_id, { session_id = session_id })
  last_inspected_at[block_id] = os.time()
  if info == nil then
    return false
  end

  local prev = state.blocks[block_id]

  if info.agent ~= nil then
    shell_miss_count[block_id] = 0
    local agent_id = info.agent.id
    local pid = (type(info.process) == "table") and info.process.pid or nil
    local sid = nil

    -- Avoid repeated /proc/lsof/RPC lookups when the exact same (agent, pid)
    -- is already tracked with a captured session ID.
    if (not force_sid_refresh)
      and prev ~= nil
      and prev.agent == agent_id
      and pid ~= nil
      and prev.pid == pid
      and prev.agent_session_id ~= nil
    then
      sid = prev.agent_session_id
    else
      sid = resolve_agent_session_id(agent_id, block_id, session_id, info.proc_info, info.process)
      -- Preserve previously captured session ID if the same (agent, pid) failed a
      -- transient FD lookup.
      if sid == nil and prev ~= nil and prev.agent == agent_id and pid ~= nil and prev.pid == pid then
        sid = prev.agent_session_id
      end
    end

    local entry = {
      session_id = session_id,
      agent = agent_id,
      command = copy_array(info.command),
      cwd = info.cwd or (prev and prev.cwd) or nil,
      agent_session_id = sid,
      pid = pid,
      updated_at = os.time(),
    }

    if sid == nil and pending_followups[block_id] == nil then
      schedule_sid_followup(session_id, block_id)
    elseif sid ~= nil then
      cancel_followup(block_id)
    end

    if block_entry_changed(prev, entry) then
      state.blocks[block_id] = entry
      log_debug(string.format(
        "tracked block=%s agent=%s pid=%s sid=%s cwd=%s",
        block_id,
        agent_id,
        tostring(pid),
        tostring(sid),
        tostring(entry.cwd)
      ))
      return true
    end
    return false
  end

  -- Not currently running an agent. Only count misses during verified live
  -- sweeps (never on single transient events) so brief subprocess transitions
  -- never drop a tracked agent.
  if prev ~= nil and allow_miss_increment then
    if is_plain_shell_block(info.proc_info) or (info.proc_info ~= nil and info.proc_info.last_exit ~= nil) then
      local misses = (shell_miss_count[block_id] or 0) + 1
      shell_miss_count[block_id] = misses
      if misses >= 2 then
        state.blocks[block_id] = nil
        shell_miss_count[block_id] = nil
        last_inspected_at[block_id] = nil
        cancel_followup(block_id)
        log_info(string.format("untracked block=%s (returned to shell for %d sweeps)", block_id, misses))
        return true
      end
    end
  end

  return false
end

-- Periodic sweep of all live sessions/blocks.
local function run_live_sweep(allow_miss_increment)
  if allow_miss_increment == nil then
    allow_miss_increment = true
  end
  if is_recovering then
    return
  end

  local st, st_err = fetch_server_status(1)
  if st == nil then
    log_debug("sweep skipped: server.status failed: " .. tostring(st_err))
    return
  end

  -- Safety guard: never mutate/delete tracked blocks if server restarted under us.
  if state.instance_id ~= nil and st.instance_id ~= state.instance_id then
    log_warn("server instance_id changed mid-run (" .. state.instance_id .. " -> " .. st.instance_id .. "); skipping destructive sweep")
    return
  end

  local live_blocks, list_err = list_all_live_blocks()
  if live_blocks == nil then
    log_debug("sweep skipped: " .. tostring(list_err))
    return
  end

  sweep_count = sweep_count + 1
  -- Refresh session IDs periodically (~every 60s) to catch in-process /new
  -- conversation switches while keeping steady-state CPU near zero.
  local periodic_sid_refresh = (sweep_count % 6 == 0)
  local dirty = false

  -- 1. Inspect every live terminal block.
  for block_id, meta in pairs(live_blocks) do
    if is_terminal_block_meta(meta) then
      if inspect_and_record_block(meta.session_id, block_id, allow_miss_increment, periodic_sid_refresh) then
        dirty = true
      end
    end
  end

  -- 2. Reap tracked blocks that disappeared from all live sessions while the
  --    same server instance is healthy (requires 2 consecutive missing sweeps).
  if allow_miss_increment then
    local to_delete = {}
    for block_id in pairs(state.blocks) do
      if live_blocks[block_id] == nil then
        local misses = (shell_miss_count[block_id] or 0) + 1
        shell_miss_count[block_id] = misses
        if misses >= 2 then
          to_delete[#to_delete + 1] = block_id
        end
      end
    end
    for i = 1, #to_delete do
      local bid = to_delete[i]
      state.blocks[bid] = nil
      shell_miss_count[bid] = nil
      last_inspected_at[bid] = nil
      cancel_followup(bid)
      log_info("untracked disappeared block=" .. bid)
      dirty = true
    end
  end

  if dirty then
    save_state(state)
  end
end

-- ============================================================================
-- 9. Post-Restart Recovery Engine (Case A parallel + Case B shell launch)
-- ============================================================================

local function wait_for_blocks_to_spawn(candidates)
  if #candidates == 0 or cfg.spawn_timeout <= 0 then
    return
  end
  local poll_interval = 0.5
  local max_polls = math.max(1, math.ceil(cfg.spawn_timeout / poll_interval))
  local wall_deadline = os.time() + math.ceil(cfg.spawn_timeout) + 2

  for poll = 1, max_polls do
    local all_alive = true
    for i = 1, #candidates do
      local c = candidates[i]
      if not c.spawned then
        local proc_info = agents.call_terminal(c.block_id, "process", nil, c.session_id)
        if type(proc_info) == "table" and (proc_info.foreground ~= nil or proc_info.child ~= nil) then
          c.spawned = true
        else
          all_alive = false
        end
      end
    end
    if all_alive or poll >= max_polls or os.time() >= wall_deadline then
      break
    end
    rex.sleep(poll_interval)
  end
end

local function wait_for_shell_prompt(case_b_list)
  if #case_b_list == 0 then
    return
  end
  -- Brief cooperative wait (up to ~2.5s) so restored shells finish reading
  -- rc files and render their first prompt before we paste the resume command.
  local last_text = {}
  local stable = {}
  local ready = {}
  local max_polls = 6

  for _ = 1, max_polls do
    local pending = 0
    for i = 1, #case_b_list do
      local item = case_b_list[i]
      if not ready[i] then
        local txt = read_terminal_tail(item.session_id, item.block_id) or ""
        if txt ~= "" and txt == last_text[i] then
          stable[i] = (stable[i] or 0) + 1
          if stable[i] >= 2 then
            ready[i] = true
          end
        else
          last_text[i] = txt
          stable[i] = 0
        end
        if not ready[i] then
          pending = pending + 1
        end
      end
    end
    if pending == 0 then
      break
    end
    rex.sleep(0.4)
  end
end

local function recover_case_a_parallel(case_a_list, new_instance_id)
  if #case_a_list == 0 then
    return
  end

  local start_wall = os.time()
  local poll_interval = 0.5
  local max_polls = math.max(1, math.ceil(cfg.ready_timeout / poll_interval))

  local trackers = {}
  for i = 1, #case_a_list do
    local wait_boot = (case_a_list[i].wait_for_agent_boot == true)
    trackers[i] = {
      item = case_a_list[i],
      done = false,
      seen_agent = not wait_boot,
      boot_elapsed = 0,
      last_text = nil,
      stable_polls = 0,
    }
  end

  for poll = 1, max_polls do
    local remaining = 0
    local elapsed = poll * poll_interval

    for i = 1, #trackers do
      local tr = trackers[i]
      if not tr.done then
        remaining = remaining + 1
        local item = tr.item
        local info = agents.inspect_block(
          item.block_id,
          { session_id = item.session_id, always_fetch_status = true }
        )

        if info == nil or info.agent == nil then
          if not tr.seen_agent and elapsed < 8.0 then
            -- Freshly launched interactive CLI (e.g. Grok Build) is still
            -- starting in the shell; keep waiting briefly before giving up.
            tr.stable_polls = 0
          else
            log_warn(string.format(
              "Case A block %s no longer running agent %s; skipping recovery prompt",
              item.block_id,
              item.saved.agent
            ))
            record_recovered(state, new_instance_id, item.block_id, item.saved.agent, "case_a_exited")
            save_state(state)
            tr.done = true
          end
        else
          if not tr.seen_agent then
            tr.seen_agent = true
            tr.boot_elapsed = elapsed
          end
          local since_boot = elapsed - tr.boot_elapsed
          local pid = (type(info.process) == "table") and info.process.pid or nil
          local ready_reason = nil
          local prog_state = get_program_status_state(info.status_info, info.agent.id, pid)

          -- Signal 1: OSC 7501 program_status == idle (e.g. antigravity, codex)
          if prog_state == "idle" then
            ready_reason = "program_status_idle"
          elseif prog_state == "busy" then
            -- Agent explicitly reports working/blocked; do not interrupt.
            tr.stable_polls = 0
          else
            -- Signal 2: Active screen stabilization (needed for claude/cursor/grok)
            local tail = read_terminal_tail(item.session_id, item.block_id) or ""
            if tail ~= "" and tail == tr.last_text then
              tr.stable_polls = tr.stable_polls + 1
            else
              tr.last_text = tail
              tr.stable_polls = 0
            end

            if since_boot >= 2.5 and tail ~= "" then
              if tr.stable_polls >= 4
                and (screen_looks_like_tui_prompt(tail) or has_bracketed_paste_mode(item.session_id, item.block_id))
              then
                ready_reason = "screen_stable_prompt"
              elseif tr.stable_polls >= 6 then
                ready_reason = "screen_stable"
              end
            end
          end

          if ready_reason ~= nil then
            -- Re-verify agent is still active right before sending text.
            local verify = agents.inspect_block(item.block_id, { session_id = item.session_id })
            if verify ~= nil and verify.agent ~= nil then
              record_recovered(state, new_instance_id, item.block_id, info.agent.id, "case_a_prompt")
              save_state(state)
              local ok, send_err = send_paste_and_enter(item.session_id, item.block_id, cfg.prompt)
              if ok then
                log_info(string.format(
                  "Case A recovered block=%s agent=%s via=%s",
                  item.block_id,
                  info.agent.id,
                  ready_reason
                ))
              else
                log_error(string.format(
                  "Case A send failed for block=%s: %s",
                  item.block_id,
                  tostring(send_err)
                ))
              end
            else
              log_warn("Case A agent exited right before send on block=" .. item.block_id)
            end
            tr.done = true
          end
        end
      end
    end

    if remaining == 0 then
      break
    end
    if (os.time() - start_wall) >= cfg.ready_timeout then
      break
    end
    rex.sleep(poll_interval)
  end

  for i = 1, #trackers do
    if not trackers[i].done then
      local item = trackers[i].item
      log_warn(string.format(
        "Case A timed out waiting %.0fs for TUI readiness on block=%s agent=%s; skipped to avoid corrupting active TUI",
        cfg.ready_timeout,
        item.block_id,
        item.saved.agent
      ))
      record_recovered(state, new_instance_id, item.block_id, item.saved.agent, "case_a_timeout")
      save_state(state)
    end
  end
end

local function run_restart_recovery(new_instance_id, new_host_id)
  is_recovering = true
  local saved_blocks = state.blocks or {}

  local saved_count = 0
  for _ in pairs(saved_blocks) do
    saved_count = saved_count + 1
  end

  log_info(string.format(
    "server restart detected (%s -> %s); %d saved agent block(s)",
    tostring(state.instance_id),
    new_instance_id,
    saved_count
  ))

  if saved_count > 0 and cfg.settle_delay > 0 then
    rex.sleep(cfg.settle_delay)
  end

  local live_blocks, list_err = list_all_live_blocks()
  if live_blocks == nil then
    log_error("recovery aborted: " .. tostring(list_err))
    is_recovering = false
    return
  end

  local candidates = {}
  for block_id, saved in pairs(saved_blocks) do
    local meta = live_blocks[block_id]
    if meta ~= nil and is_terminal_block_meta(meta) then
      if is_already_recovered(state, new_instance_id, block_id) then
        log_debug("skipping already-recovered block=" .. block_id)
      elseif type(saved) == "table" and agents.BY_ID[saved.agent] ~= nil then
        candidates[#candidates + 1] = {
          block_id = block_id,
          session_id = meta.session_id,
          saved = saved,
          spawned = false,
        }
      end
    end
  end

  table.sort(candidates, function(a, b) return a.block_id < b.block_id end)

  if #candidates > 0 then
    wait_for_blocks_to_spawn(candidates)
  end

  local case_a = {}
  local case_b = {}

  for i = 1, #candidates do
    local c = candidates[i]
    local info = agents.inspect_block(
      c.block_id,
      { session_id = c.session_id, always_fetch_status = true }
    )
    if info == nil then
      log_warn("could not inspect restored block=" .. c.block_id .. "; skipping")
    elseif info.agent ~= nil then
      log_info(string.format(
        "classified Case A (agent already running): block=%s agent=%s",
        c.block_id,
        info.agent.id
      ))
      c.info = info
      case_a[#case_a + 1] = c
    elseif is_plain_shell_block(info.proc_info) then
      log_info(string.format(
        "classified Case B (plain shell): block=%s saved_agent=%s sid=%s",
        c.block_id,
        c.saved.agent,
        tostring(c.saved.agent_session_id)
      ))
      c.info = info
      case_b[#case_b + 1] = c
    else
      local fg = info.proc_info and info.proc_info.foreground
      log_warn(string.format(
        "skipping block=%s: unexpected foreground process (%s)",
        c.block_id,
        tostring(fg and fg.name or "unknown")
      ))
    end
  end

  -- Dispatch Case B launches first so those CLIs start booting while Case A polls.
  if #case_b > 0 then
    wait_for_shell_prompt(case_b)
    for i = 1, #case_b do
      local c = case_b[i]
      -- Re-verify foreground is still a plain shell right before pasting.
      local check = agents.inspect_block(c.block_id, { session_id = c.session_id })
      if check ~= nil and check.agent == nil and is_plain_shell_block(check.proc_info) then
        local shell_kind = detect_shell_kind(check.proc_info)
        local cmd, needs_post_launch_prompt = build_resume_command(c.saved, check.cwd, cfg.prompt, shell_kind)
        if cmd ~= nil then
          record_recovered(state, new_instance_id, c.block_id, c.saved.agent, "case_b_launch")
          save_state(state)
          local ok, send_err = send_paste_and_enter(c.session_id, c.block_id, cmd)
          if ok then
            log_info(string.format(
              "Case B launched block=%s agent=%s sid=%s",
              c.block_id,
              c.saved.agent,
              tostring(c.saved.agent_session_id or "continue")
            ))
            if needs_post_launch_prompt then
              if cfg.dry_run then
                log_info(string.format(
                  "[dry_run] would wait for TUI readiness and paste recovery prompt to block=%s agent=%s",
                  c.block_id,
                  c.saved.agent
                ))
              else
                case_a[#case_a + 1] = {
                  block_id = c.block_id,
                  session_id = c.session_id,
                  saved = c.saved,
                  wait_for_agent_boot = true,
                }
              end
            end
          else
            log_error(string.format("Case B send failed for block=%s: %s", c.block_id, tostring(send_err)))
          end
        end
      else
        log_warn("Case B block " .. c.block_id .. " left plain shell before dispatch; skipped")
      end
    end
  end

  -- Poll all Case A auto-resumed blocks in parallel.
  if #case_a > 0 then
    recover_case_a_parallel(case_a, new_instance_id)
  end

  -- Transition state to the new server instance:
  -- Keep live matched blocks (giving newly launched Case B agents grace period
  -- across 2 sweeps to appear in `terminal.process`), drop vanished blocks.
  local next_blocks = {}
  for block_id, saved in pairs(saved_blocks) do
    local meta = live_blocks[block_id]
    if meta ~= nil then
      saved.session_id = meta.session_id
      saved.pid = nil
      next_blocks[block_id] = saved
      shell_miss_count[block_id] = 0
    end
  end

  state.instance_id = new_instance_id
  state.host_id = new_host_id
  state.blocks = next_blocks
  prune_recovered_for(state, MAX_RECOVERED_INSTANCES)
  save_state(state)

  is_recovering = false
end

-- ============================================================================
-- 10. Event Handlers (registered at top level for `rex do --all`)
-- ============================================================================

local function handle_block_activity(ctx, ev, force_sid_refresh, rate_limit_sec)
  if is_recovering then
    return
  end
  local sid = (ctx and ctx.session_id) or (ev and ev.session_id)
  local bid = (ctx and ctx.block_id) or (ev and ev.block_id)
  if type(sid) ~= "string" or type(bid) ~= "string" then
    return
  end
  if rate_limit_sec ~= nil then
    local prev = state.blocks[bid]
    if prev ~= nil
      and prev.agent_session_id ~= nil
      and (os.time() - (last_inspected_at[bid] or 0)) < rate_limit_sec
    then
      return
    end
  end
  if inspect_and_record_block(sid, bid, false, force_sid_refresh) then
    save_state(state)
  end
end

rex.on("terminal.process_changed", function(ctx, ev)
  handle_block_activity(ctx, ev, false, nil)
end)

rex.on("terminal.program_status_changed", function(ctx, ev)
  -- Rate-limit high-frequency progress/status updates for already-tracked blocks.
  handle_block_activity(ctx, ev, false, 2)
end)

rex.on("terminal.program_resume_changed", function(ctx, ev)
  -- OSC 7577 resume record changed (e.g. Claude /clear or /resume): refresh SID immediately.
  handle_block_activity(ctx, ev, true, nil)
end)

rex.on("terminal.pwd_changed", function(ctx, ev)
  if is_recovering then
    return
  end
  local sid = (ctx and ctx.session_id) or (ev and ev.session_id)
  local bid = (ctx and ctx.block_id) or (ev and ev.block_id)
  if type(bid) ~= "string" or state.blocks[bid] == nil then
    return
  end
  if type(sid) == "string" and sid ~= "" then
    if inspect_and_record_block(sid, bid, false, false) then
      save_state(state)
    end
  end
end)

rex.on("block_closed", function(ctx, ev)
  if is_recovering then
    return
  end
  local reason = ev and ev.reason or nil
  -- CRITICAL: Rex emits `block_closed` with `reason == "session"` during server
  -- shutdown and session teardown. Ignore it so tracked agents survive reboots!
  if reason == "session" then
    log_debug("ignoring block_closed with reason=session")
    return
  end
  local bid = (ev and ev.block_id) or (ctx and ctx.block_id)
  if type(bid) == "string" and state.blocks[bid] ~= nil then
    state.blocks[bid] = nil
    shell_miss_count[bid] = nil
    last_inspected_at[bid] = nil
    cancel_followup(bid)
    log_info(string.format("removed closed block=%s reason=%s", bid, tostring(reason)))
    save_state(state)
  end
end)

-- ============================================================================
-- 11. Startup Bootstrap (runs once `rex do --all` has attached to the server)
-- ============================================================================

local function startup()
  ensure_attached_all()

  local status, err = fetch_server_status(10)
  if status == nil then
    log_error("could not query server.status on startup: " .. tostring(err))
    rex.stop(1)
    return
  end

  local new_instance_id = status.instance_id
  local new_host_id = status.host_id

  -- Resolve per-host state path AFTER fetching server.status so NFS-shared
  -- $HOME directories never collide across multiple hosts.
  init_state_paths(new_host_id)

  local loaded, existed = load_state(new_host_id)
  state = loaded

  local did_recover = false
  if existed and state.instance_id ~= nil and state.instance_id ~= new_instance_id then
    run_restart_recovery(new_instance_id, new_host_id)
    did_recover = true
  else
    local changed = (state.instance_id ~= new_instance_id) or (state.host_id ~= new_host_id) or (not existed)
    state.instance_id = new_instance_id
    state.host_id = new_host_id
    log_info(string.format(
      "attached to server instance=%s host=%s (no restart recovery needed; %s)",
      new_instance_id,
      tostring(new_host_id),
      existed and "same instance" or "initial run"
    ))
    if changed then
      save_state(state)
    end
  end

  -- On post-recovery sweep, do not burn miss counts for newly launched Case B agents.
  run_live_sweep(not did_recover)

  if cfg.once then
    rex.stop(0)
    return
  end

  rex.every(cfg.sweep_interval, function()
    run_live_sweep(true)
  end)
  log_info(string.format(
    "monitoring all sessions (sweep_interval=%gs, state=%s%s)",
    cfg.sweep_interval,
    active_state_path,
    cfg.dry_run and ", dry_run=true" or ""
  ))
end

rex.after(0, startup)
