-- rex/init.lua
-- Modular Rex configuration entrypoint.
--
-- Modules stored beside this file are loaded via `require(...)`:
--   - agents.lua       Shared coding agent catalog & process/status detector
--   - agent_panes.lua  Feature 1: Same-CLI new panes on split

local agent_panes = require("agent_panes")

agent_panes.setup()
