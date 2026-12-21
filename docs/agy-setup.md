# Using Scivo with Antigravity CLI (`agy`)

Antigravity CLI is wired into a project folder the same way Claude Code and
Codex are: the Scivo MCP runs on your computer, started by agy, with every
tool and the skills.

**Seen working under agy 1.6.1** (live sessions, 21–22 December 2026): the
server connects from the workspace file, its tools answer, and the skills are
listed. Two things were wrong in the first of those sessions and are changed
since — the skills were not listed while they were links (they are copies
now), and `AGENTS.md` did not say how agy calls a tool (it does now). Not yet
seen: what an untrusted folder does, and whether agy hands the server your
shell's environment. The rest was read from Antigravity's documentation
(antigravity.google/docs — MCP, Rules, Skills, Hooks and the CLI reference;
read 2026-12-21). If something here does not match what you see, report it
from the dashboard's Feedback tab.

## 1. Install (one line, in the project folder)

agy itself (`curl -fsSL https://antigravity.google/cli/install.sh | bash`, then
`agy login`) is assumed. The dashboard's Setup tab — the **Antigravity CLI**
choice — gives the line:

```bash
curl -fsSL https://co-scientist-5af1a.web.app/install.sh | sh -s -- --host agy --project <project id>
```

It asks for the project's API key as it runs. It needs Python 3.11 or newer
(see [setup-user.md](setup-user.md)).

## 2. What it writes

| File | What it is |
|---|---|
| `.agents/mcp_config.json` | The workspace MCP config agy reads: one server, `scivo`, by `command` / `args` / `env`. It holds the project's API key in clear text and is added to `.gitignore`. |
| `AGENTS.md` | The project instructions agy reads (it reads `AGENTS.md` and `GEMINI.md`, not `CLAUDE.md`). It says how agy calls this server's tools. An `AGENTS.md` of your own is kept; one that names the tools gets that paragraph added, and nothing else in it changes. |
| `.agents/skills/` | The skills, copied from the installed package — real folders, because agy did not list linked ones. agy turns each into a `/<skill-name>` command. A folder of your own in there is left alone. |

The workspace file is used on purpose. `agy mcp add` writes only the global
`~/.gemini/config/mcp_config.json`, which would give one project's key to
every folder agy is started in.

## 3. Start

```bash
agy login      # once
agy            # in the project folder
```

Check it once: ask it to run `whoami`. The project id it reports should be
this project's. Inside agy, `/mcp` shows whether `scivo` is connected and
`/skills` lists the skills.

`agy mcp list` in a shell is not that check. It reads only the global
`~/.gemini/config/mcp_config.json`, so for a folder wired this way it prints
"No MCP servers configured" while the session has the server.

## What is different under agy

- **Tool names.** agy calls an MCP tool through its own `call_mcp_tool`
  (server `scivo`, tool `<name>`). The skills write `mcp__scivo__<name>`: that
  is the tool `<name>` of the server `scivo`. `AGENTS.md` tells the model so;
  before it did, a session took the server for unconnected and started it by
  hand.
- **The first message after agy starts.** agy starts the server when you send
  your first message and hands that message to the model without waiting, so
  for a few seconds the tools are not there. The session may answer that
  Scivo's tools are still loading: send the message again. From the second
  turn on they are there.
- **Skills are copies.** The other hosts get links into the installed
  package. Under agy the copies are brought up to date when the server starts
  after a package update, and agy reads the folder at the start of a session —
  so a changed skill shows from the session after that.
- **No hooks.** agy has hooks, but its protocol is its own, so the hooks the
  other hosts get — the session-start banner and the guard that stops a remote
  job started with a raw `ssh` — are not installed. Ask for remote work to be
  run as a tracked job (`submit_remote_job`).
- **Workspace trust.** If agy treats the folder as untrusted it may not load
  `.agents/mcp_config.json` until you trust it.
- **Environment.** Only the API key is passed to the server (`env`). Whether
  agy hands a local server the rest of your shell's environment is not stated
  in its documentation; settings such as `CO_SCIENTIST_ENABLE_VIDEO` may need
  to be added to `env` in the config by hand.

## Updating

In the project folder:

```bash
scivo update
```

Then restart agy. An install made before 22 December 2026 does not have that
command yet: run the install line again, or
`~/.scivo/bin/python -m co_scientist_local update`, once — the command is
there from then on. (With the scivo harness installed, `scivo update` is the
harness's own and does the same for the MCP.)

## Without installing anything

agy can also reach Scivo as a remote server — the connector, records only.
Its steps are on the dashboard's Account page, Connections tab.
