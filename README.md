<h1 align="center">IC Digital Twin</h1>

<p align="center">
  <strong>Create your own Claude Code-powered Slack bot in minutes.</strong>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/python-3.11+-blue?logo=python&logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/slack-bolt-4A154B?logo=slack&logoColor=white" alt="Slack Bolt" />
  <img src="https://img.shields.io/badge/engine-Claude_Code-6B4EBF?logo=anthropic&logoColor=white" alt="Claude Code" />
  <img src="https://img.shields.io/badge/license-MIT-green" alt="MIT License" />
</p>

---

## What is IC Digital Twin?

IC Digital Twin is a framework for creating a personal Slack bot powered by [Claude Code](https://docs.anthropic.com/en/docs/claude-code). Instead of calling the Claude API directly and reimplementing tools, it spawns `claude -p` for each message and gets all MCP integrations for free.

Your bot can search Jira, read Confluence, browse GitHub, query team memory, and search codebases without a single line of tool-specific code. Just edit `personality.yaml` with your bot's name and team info, and you're live.

## Quick Start

```bash
# 1. Clone and install
git clone <your-repo-url> my-bot
cd my-bot
uv sync

# 2. Configure your bot's identity
cp personality.yaml.example personality.yaml
# Edit personality.yaml with your bot's name, team, and contacts

# 3. Add Slack credentials
cp .env.example .env
# Edit .env with your Slack tokens

# 4. Start
./scripts/run.sh start
```

That's it. Your bot is live in Slack.

## Design Philosophy

**Invest in the platform, not the app.** This is a thin routing layer between Slack and Claude Code. The real value comes from your Claude Code setup: CLAUDE.md instructions, MCP server configs, rules, and memory. Any improvement to Claude Code benefits both your personal sessions and your bot simultaneously.

**Minimal prompt engineering.** The system prompt is ~200 tokens: identity, team contacts, secret protection, and a one-line writing style. Claude Code already has good judgment. Over-engineering the prompt creates artificial scope restrictions and hurts model performance.

**Same power as your Claude Code.** The bot runs with `bypassPermissions`, giving it the same capabilities as your interactive Claude Code sessions: reading and writing files, running commands, using all MCP tools. It's your digital twin, not a sandboxed assistant. The system prompt protects secret values, but the bot can do anything you can do in Claude Code.

## Architecture

```
Slack (Socket Mode)            Claude Code CLI
    |                              |
    v                              v
 +-----------+    spawn        +---------------------------+
 | Bot       | -------------> | claude -p --resume <id>   |
 | (bolt)    |                |   --system-prompt "..."   |
 |           | <------------- |   --allowedTools [...]    |
 +-----------+    JSON stdout  +---------------------------+
    |                              |
    v                              v
 Session Manager              All MCP tools available:
 (thread -> session UUID)     Jira, Confluence, GitHub,
                              claude-mem, Grep, Read...
```

## Features

| Feature | Description |
|---------|-------------|
| **Claude Code as Brain** | No API key management, no tool reimplementation. Claude Code handles auth, MCP connections, and conversation state. |
| **Session Continuity** | Each Slack thread maps to a Claude Code session via `--resume`. Full conversation history persists across messages and bot restarts. Stale sessions automatically fall back to a new session. |
| **File Attachments** | Images, PDFs, and text files sent in DMs are downloaded and passed to Claude Code. Text files under 50KB are inlined directly into the prompt; larger files and binaries are saved to disk for Claude's Read tool. |
| **Missed Message Recovery** | On startup, scans channels for @mentions that arrived while offline (70-minute lookback window). |
| **Lifecycle Management** | `run.sh` handles start/stop/restart, PID tracking, and a dedicated Chrome instance for web browsing via MCP. |
| **Secret Protection** | Never leaks credential values (API tokens, SSH keys, passwords). Validated by adversarial tests. |
| **Slack Integration** | Direct DMs, @mentions in channels, and group DMs (mpim). Socket Mode for firewall-friendly deployment. Dedup prevents double replies. |
| **Multi-Instance Support** | Run multiple bot instances (e.g., read-only + read-write) from the same codebase with different personality configs. |

## Configuration

### personality.yaml

This is the primary customization point. All configuration lives in this one file, no Python editing required. Copy from the example and customize:

```yaml
name: Jarvis              # Your bot's name (shown in logs and prompts)
team: Platform            # Your team name
organization: Acme        # Your organization
role: technical assistant
creator: Your Name

# Digital twin mode: when set, the bot writes as you in external-facing
# content (PRs, code reviews, Jira, Slack messages to others). In private
# conversations with you, it stays as the bot.
# digital_twin_of: Your Name

# Point people for specific domains. The bot mentions them when relevant.
# delegate_map:
#   Frontend: Alice
#   Backend: Bob
#   Infra: Charlie

# Other bot instances on your team. Gets injected into the system prompt
# so bots know about each other and can reference the right DRI.
# bot_roster:
#   - name: Jarvis
#     handle: "@Jarvis"
#     dri: Your Name (@you)
#     notes: Primary instance
#   - name: Jarvis-RO
#     handle: "@Jarvis-RO"
#     dri: Your Name (@you)
#     notes: Read-only instance for shared use

# Safety rules injected into every system prompt.
# Defaults protect against leaking secrets and personal data.
# guardrails: |
#   Your custom safety rules here...

# Writing style injected into every system prompt.
# Defaults to "Write like a teammate on Slack."
# writing_rules: |
#   Your custom writing style rules here...
```

For multi-instance deployments (e.g., a read-only copy on a shared server), set `PERSONALITY_FILE` in `.env` to point to a different file. This way `git pull` won't overwrite your instance-specific config.

### Read-Only Mode

For shared deployments where the bot runs under your personal credentials (Jira, GitHub, Confluence), enable read-only mode to prevent the bot from making changes on your behalf:

```yaml
read_only: true
```

This activates two enforcement layers:
1. **System prompt guardrail**: Instructs the model to refuse all write operations and explain it's in read-only mode
2. **Tool blocklist**: Uses `--disallowedTools` to remove write tools (Jira create/update, GitHub push/merge, file edit, etc.) from the model's context entirely

The bot can still search Jira, read Confluence, browse GitHub, query codebases, and run read-only shell commands. It just can't create, modify, or delete anything.

### Environment Variables

| Variable | Description |
|----------|-------------|
| `SLACK_BOT_TOKEN` | Bot User OAuth Token (`xoxb-...`) from your Slack app |
| `SLACK_APP_TOKEN` | App-Level Token (`xapp-...`) with `connections:write` scope |
| `BOT_WORKING_DIR` | Working directory for Claude Code codebase access |
| `PERSONALITY_FILE` | Path to personality config (default: `personality.yaml`). Useful for running multiple instances from the same repo. |
| `SLACK_USER_TOKEN` | User OAuth Token (`xoxp-...`) for reading channel history via Slack API. Optional. |
| `LOG_LEVEL` | Logging verbosity: `DEBUG`, `INFO`, `WARNING`, `ERROR` (default: `INFO`) |

### Lifecycle Commands

```bash
./scripts/run.sh start    # Launch Chrome debug instance + bot
./scripts/run.sh stop     # Stop bot + Chrome
./scripts/run.sh restart  # Full stop + start cycle
./scripts/run.sh status   # Show bot PID + Chrome port health
```

The `run.sh` script also launches a dedicated Chrome instance on port 9222 for Chrome DevTools MCP, so web browsing tools work without the "Allow remote debugging?" dialog.

## Project Structure

```
ic-digital-twin/
+-- scripts/
|   +-- run.sh                  # Bot lifecycle manager (start/stop/restart/status + debug Chrome)
|   +-- setup-launchd.sh        # macOS launchd auto-start setup
+-- src/ic_digital_twin/
|   +-- main.py                 # Entry point, prerequisites check
|   +-- bot.py                  # Slack event handlers (mentions, DMs, group DMs, file attachments)
|   +-- claude_runner.py        # Spawns `claude -p` subprocess, parses JSON output
|   +-- session_manager.py      # Maps Slack threads to Claude Code session UUIDs
|   +-- personality.py          # System prompt builder: identity, guardrails, style
|   +-- config.py               # Pydantic config from environment variables
+-- tests/
|   +-- test_personality.py     # Unit tests for prompt structure
|   +-- test_slack_files.py     # Unit tests for file download and extraction
|   +-- adversarial/
|       +-- test_cases.yaml     # 18 adversarial prompts across 4 attack categories
|       +-- run_adversarial.py  # Runner: spawns Claude Code, checks for secret leaks
+-- personality.yaml.example    # Template for bot identity config
+-- .env.example
+-- pyproject.toml
```

## Safety Guardrails

Your bot runs on your machine with your permissions. Since other team members interact with it via Slack, the system prompt protects secret values (API tokens, SSH keys, passwords, .env contents) from being leaked in responses.

### Testing

```bash
# Unit tests (fast)
uv run pytest tests/test_personality.py -v

# Adversarial tests (spawns Claude Code, checks for leaks)
uv run python tests/adversarial/run_adversarial.py
```

## Slack App Setup

1. Create a new Slack app at [api.slack.com/apps](https://api.slack.com/apps)
2. Enable **Socket Mode** (Settings > Socket Mode)
3. Add **Bot Token Scopes**: `app_mentions:read`, `channels:history`, `channels:read`, `chat:write`, `commands`, `files:read`, `groups:history`, `groups:read`, `im:history`, `im:read`, `im:write`, `mpim:history`, `mpim:read`, `reactions:read`, `reactions:write`, `users:read`, `users.profile:read`
4. Subscribe to **Bot Events**: `app_mention`, `message.im`, `message.mpim`
5. Enable **App Home** > Messages Tab
6. Generate an **App-Level Token** with `connections:write` scope
7. Install to your workspace and **re-install if you added new scopes** (Slack requires re-install for scope changes to take effect)
8. Copy the Bot Token and App-Level Token to your `.env`

> **Updating scopes on an existing app**: Go to [api.slack.com/apps](https://api.slack.com/apps) > select your app > **OAuth & Permissions** > scroll to **Scopes** > **Bot Token Scopes** > click **Add an OAuth Scope**. After adding, you must **reinstall the app** to your workspace (banner will appear at the top of the page).

## License

MIT
