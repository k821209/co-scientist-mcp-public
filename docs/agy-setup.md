# Using Scivo with Antigravity CLI (`agy`)

Antigravity CLI is wired into a project folder the same way Claude Code and
Codex are: the Scivo MCP runs on your computer, started by agy, with every
tool and the skills.

**Not yet run under agy.** Everything below was read from Antigravity's
documentation (antigravity.google/docs — MCP, Rules, Skills, Hooks and the CLI
reference; read 2026-12-21). Nobody has started agy on a folder wired this
way. If something here does not match what you see, report it from the
dashboard's Feedback tab.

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
| `AGENTS.md` | The project instructions agy reads (it reads `AGENTS.md` and `GEMINI.md`, not `CLAUDE.md`). An `AGENTS.md` of your own is kept. |
| `.agents/skills/` | The skills, linked from the installed package. agy turns each into a `/<skill-name>` command. |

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

## What is different under agy

- **Tool names.** agy calls an MCP tool through its own `call_mcp_tool`
  (server `scivo`, tool `<name>`). The skills write `mcp__scivo__<name>`: that
  is the tool `<name>` of the server `scivo`.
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

The install line again, or `~/.scivo/bin/python -m co_scientist_local update`
in the project folder. Restart agy afterwards.

## Without installing anything

agy can also reach Scivo as a remote server — the connector, records only.
Its steps are on the dashboard's Account page, Connections tab.
