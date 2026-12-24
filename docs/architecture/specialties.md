# Specialties

A **specialty** is a project several agents adopt as a way of working: how to program, how to manage a product, how to design a screen. It is an `AgentProject` with `kind="specialty"` and the same toolbox as any project: its files (`project-files.md`), its listed skills, MCP servers and plugins, its knowledge base. An ordinary project is work with an end; a specialty has none, so it is never due an update.

It is not an agent's persona. A persona is who one agent is (its name, voice and standing) and stays in that agent's own definition. Adopting a specialty changes none of it, and gives no access: the rules are in `apps/agents/specialties.py` (module docstring first).

## What adopting is

An agent adopts a specialty by being one of its member agents. Nothing is copied or installed. Each full-profile turn of that agent carries one entry in the caller envelope (`specialties`: `address`, `name`, `use_when`, at most `HELD_MAX`, and an agent already on that many is refused another, by adopting one or by switching a paused one back on), which the canopy plugin's prompt hook prints as one line: which specialties it holds, when to use each, and the `open_project` call. The guide (the specialty's README.md) comes back from `open_project`, and a skill from `project_skill`, only when the work asks. A confined turn carries none. Only an active specialty that carries something (a published file or a service) is named, since the line says to open it.

## Who may do what

The line and the skills are instructions to somebody else's agent, so each step asks the person it affects:

- **Making an agent adopt one** takes `access.may_edit_agent` on that agent (its owner, an admin, an `agent_edit` line, or the agent's own login), on top of being able to change the project. Agents already on it are not asked about again; turning a project into a specialty asks about every agent on it. One refusal undoes the whole patch (`specialties.settle`).
- **What its adopters are told, and who leads it** (`kind`, `use_when`, name, outcome, address, lead, lead agent, every service on it, and its knowledge base) is changed by its people, an owner of its workspace, or its lead agent's login (`specialties.may_define`). A new route that writes something adopters read calls `gates.require_specialty_define`. Another editor of the workspace changes the rest.
- **Its lead agent acts for whoever asked.** In a turn acting for a person, its login defines and publishes only what that person could: they are on the specialty, own its workspace, or may change the lead agent.
- **Its files** are published by its lead agent or its people (`project_files.agent_may_publish`; 403 `lead_publishes` for another member agent, whose draft becomes one task on the lead agent's board, closed when the draft is published or discarded: `specialty_upkeep.draft_waits`). Its people may still choose that only a person publishes.
- **No vault, never personal.** `workspace_vaults.attachment` refuses one on a specialty, and a project a vault serves cannot become one, so adopting never carries a secret. A skill that needs a secret belongs to an ordinary project or an agent.

## Whether it is used

The projects connection writes a call-log row each time a specialty is opened (`open_project`) or one of its skills is loaded (`project_skill`), and only for a specialty: an ordinary project may be personal, and a workspace's admins read the log. `specialty_upkeep.use` counts them over 30 days, in total, per skill and per agent on it; `GET …/files/` returns them as `use` and the project page shows them.

The count to watch is a guide opened while no skill is loaded. The guide only points at the skills, so an agent that stops there has not been given the method. The envelope's line, the card and the guide's own steps each say which skill to load before starting.

## Where a skill belongs

canopy holds tools and procedures, a specialty holds judgment about a craft, an agent holds what only it does. The rule, how to split a skill that is both, and what to check before moving one: canopy [where a skill belongs](https://github.com/dimagi-internal/canopy/blob/main/plugins/canopy/agent-core/where-skills-belong.md). It is written there only.

## Not yet

canopy does not load a plugin for a specialty: plugins load when Claude Code starts and at user scope, so one would reach every session on the box. The card lists a plugin or a remote MCP server with the line that adds it.
