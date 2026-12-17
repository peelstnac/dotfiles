-- rex/agent_panes.lua
-- Feature 1: Same-CLI New Panes for Rex (Rex 1.0.1+).
-- When splitting a pane running a coding agent CLI (Antigravity, Cursor Agent,
-- Claude Code, Codex), the new split starts the same CLI in the same working
-- directory. Otherwise delegates cleanly to Rex's native `pane.split`.

local agents = require("agents")

local M = {}

local TERMINAL_SHELL_FLAVOR = "com.superlogical.terminal.shell"

local DIRECTION_SPEC = {
  right = { direction = "horizontal", side = "after" },
  left  = { direction = "horizontal", side = "before" },
  down  = { direction = "vertical",   side = "after" },
  up    = { direction = "vertical",   side = "before" },
}

local VALID_DIRECTIONS = {
  right = true,
  left  = true,
  down  = true,
  up    = true,
  auto  = true,
}

local function normalize_direction(dir)
  if dir == nil or dir == "" then
    return "auto"
  end
  if type(dir) ~= "string" then
    error("direction must be a string", 0)
  end
  local lowered = dir:lower()
  if not VALID_DIRECTIONS[lowered] then
    error("invalid direction \"" .. dir .. "\": expected right, left, down, up, or auto", 0)
  end
  return lowered
end

-- Resolve the focused block ID. When invoked from a Mac client against a
-- remote session (`ctx.server` set), `ctx.block_id` may be omitted, so fall
-- back to `rex.session.view{}` -> active window -> `focused_block_id`.
local function resolve_anchor_block_id(ctx)
  if type(ctx) == "table" and type(ctx.block_id) == "string" and ctx.block_id ~= "" then
    return ctx.block_id
  end
  local view = rex.session.view{}
  if type(view) ~= "table" or type(view.windows) ~= "table" then
    return nil
  end
  local active_id = view.active_window_id
  if type(active_id) == "string" and active_id ~= "" then
    for i = 1, #view.windows do
      local w = view.windows[i]
      if w.window_id == active_id and type(w.focused_block_id) == "string" and w.focused_block_id ~= "" then
        return w.focused_block_id
      end
    end
  end
  local first = view.windows[1]
  if type(first) == "table" and type(first.focused_block_id) == "string" and first.focused_block_id ~= "" then
    return first.focused_block_id
  end
  return nil
end

-- Compute Best Fit split orientation from pixel dimensions when `dir == "auto"`.
function M.resolve_split_geometry(dir, size_info)
  local spec = DIRECTION_SPEC[dir]
  if spec ~= nil then
    return spec.direction, spec.side
  end
  if type(size_info) == "table"
    and type(size_info.columns) == "number" and size_info.columns > 0
    and type(size_info.rows) == "number" and size_info.rows > 0
  then
    local cw = (type(size_info.cell_width_px) == "number" and size_info.cell_width_px > 0)
      and size_info.cell_width_px or 1
    local ch = (type(size_info.cell_height_px) == "number" and size_info.cell_height_px > 0)
      and size_info.cell_height_px or 2
    if (size_info.columns * cw) >= (size_info.rows * ch) then
      return "horizontal", "after"
    end
    return "vertical", "after"
  end
  return "horizontal", "after"
end

local function create_split(anchor_id, dir, block_options)
  local size_info = nil
  if dir == "auto" and anchor_id ~= nil then
    size_info = agents.call_terminal(anchor_id, "size")
  end
  local split_dir, split_side = M.resolve_split_geometry(dir, size_info)

  local req = {
    direction = split_dir,
    side = split_side,
    focus = true,
    layout = rex.layout.block{
      flavor = TERMINAL_SHELL_FLAVOR,
      options = block_options,
    },
  }
  if anchor_id ~= nil then
    req.anchor_id = anchor_id
  end

  local res, err = rex.session.new_split(req)
  if err ~= nil then
    error(err, 0)
  end
  return res
end

-- Only delegate to the client's native `pane.split` when invoked interactively
-- from a client keybinding or command palette. CLI/API/script calls may still
-- inherit a client_id even when Remote Control is disabled (and may target a
-- specific -s/-b block rather than the app's focused pane).
local function should_delegate_to_client(ctx)
  return type(ctx) == "table"
    and ctx.client_id ~= nil
    and (ctx.origin == "key" or ctx.origin == "palette")
end

local function split_plain_shell(ctx, dir, anchor_id, cwd)
  if should_delegate_to_client(ctx) then
    rex.client.queue("pane.split", { direction = dir })
    return
  end

  if cwd == nil and anchor_id ~= nil then
    local proc_info = agents.call_terminal(anchor_id, "process")
    cwd = agents.resolve_cwd(proc_info, nil, nil)
    if cwd == nil then
      local pwd_info = agents.call_terminal(anchor_id, "pwd")
      cwd = agents.resolve_cwd(proc_info, nil, pwd_info)
    end
  end

  local options = nil
  if type(cwd) == "string" and cwd ~= "" then
    options = { cwd = cwd }
  end

  local res = create_split(anchor_id, dir, options)
  return {
    agent = nil,
    cwd = cwd,
    direction = dir,
    block_ids = res.block_ids,
    split_ids = res.split_ids,
  }
end

-- Format an argv list into a shell command line for `initial_input`.
-- Safe tokens stay unquoted; anything with whitespace or metacharacters is
-- single-quoted. A leading space is harmless in bash/zsh/fish and avoids
-- shell history clutter when HIST_IGNORE_SPACE / ignorespace is enabled.
local function quote_shell_arg(arg)
  local s = tostring(arg or "")
  if s ~= "" and s:match("^[A-Za-z0-9_@%%+=:,./-]+$") ~= nil then
    return s
  end
  return "'" .. s:gsub("'", "'\\''") .. "'"
end

local function format_initial_input(argv)
  if type(argv) ~= "table" or #argv == 0 then
    return nil
  end
  local parts = {}
  for i = 1, #argv do
    parts[i] = quote_shell_arg(argv[i])
  end
  return " " .. table.concat(parts, " ") .. "\r"
end

local function run_smart_split(ctx, args)
  local dir = normalize_direction(args and args.direction)
  local anchor_id = resolve_anchor_block_id(ctx)
  if anchor_id == nil then
    return split_plain_shell(ctx, dir, nil, nil)
  end

  local info = agents.inspect_block(anchor_id)
  if info == nil or info.agent == nil then
    return split_plain_shell(ctx, dir, anchor_id, info and info.cwd or nil)
  end

  -- Start a real interactive login shell and launch the agent via
  -- `initial_input` so exiting the agent (Ctrl+C, /quit, /exit) drops back to
  -- the shell prompt in the same cwd instead of closing the pane.
  local initial_input = format_initial_input(info.command)
  if initial_input == nil then
    return split_plain_shell(ctx, dir, anchor_id, info.cwd)
  end

  local options = {
    initial_input = initial_input,
  }
  if type(info.cwd) == "string" and info.cwd ~= "" then
    options.cwd = info.cwd
  end

  local res = create_split(anchor_id, dir, options)
  return {
    agent = info.agent.id,
    command = info.command,
    cwd = info.cwd,
    direction = dir,
    block_ids = res.block_ids,
    split_ids = res.split_ids,
  }
end

local function run_shell_split(ctx, args)
  local dir = normalize_direction(args and args.direction)
  if should_delegate_to_client(ctx) then
    rex.client.queue("pane.split", { direction = dir })
    return
  end

  local anchor_id = resolve_anchor_block_id(ctx)
  return split_plain_shell(ctx, dir, anchor_id, nil)
end

-- Register actions and keybindings. Must be called at config load time.
function M.setup(opts)
  opts = opts or {}

  rex.action{
    name = "split_pane",
    title = "Split Pane (Same Coding Agent)",
    description = "Split the focused pane; enters the same coding agent CLI (Antigravity, Cursor Agent, Grok Build, Claude, Codex) if one is running, otherwise opens a plain shell.",
    category = "Pane",
    keywords = "pane split terminal divide agent agy antigravity cursor grok gork claude codex",
    args = { direction = "string?" },
    run = run_smart_split,
  }

  rex.action{
    name = "split_shell",
    title = "Split Pane (Plain Shell)",
    description = "Split the focused pane with a plain interactive shell, even when inside a coding agent CLI.",
    category = "Pane",
    keywords = "pane split terminal shell plain bash zsh",
    args = { direction = "string?" },
    run = run_shell_split,
  }

  if opts.bind_defaults ~= false then
    -- Override Rex for Mac's default pane split shortcuts with smart splitting.
    rex.bind("cmd+d",           "split_pane", { direction = "right" })
    rex.bind("shift+cmd+right", "split_pane", { direction = "right" })
    rex.bind("shift+cmd+d",     "split_pane", { direction = "down" })
    rex.bind("shift+cmd+down",  "split_pane", { direction = "down" })
    rex.bind("shift+cmd+left",  "split_pane", { direction = "left" })
    rex.bind("shift+cmd+up",    "split_pane", { direction = "up" })
    rex.bind("cmd+enter",       "split_pane", { direction = "auto" })
  end

  if opts.bind_shell_shortcuts ~= false then
    -- Non-conflicting shortcuts for forcing a plain shell split (without
    -- Feature 1), avoiding macOS Dock `alt+cmd+d` and Look Up `ctrl+cmd+d`.
    rex.bind("alt+shift+cmd+d",  "split_shell", { direction = "right" })
    rex.bind("ctrl+cmd+right",   "split_shell", { direction = "right" })
    rex.bind("ctrl+shift+cmd+d", "split_shell", { direction = "down" })
    rex.bind("ctrl+cmd+down",    "split_shell", { direction = "down" })
    rex.bind("ctrl+cmd+left",    "split_shell", { direction = "left" })
    rex.bind("ctrl+cmd+up",      "split_shell", { direction = "up" })
    rex.bind("ctrl+cmd+enter",   "split_shell", { direction = "auto" })
  end
end

return M
