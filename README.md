# Antigravity Token Monitor

A lightweight, **100% local & read-only** multi-agent token usage and work-review dashboard plugin (MCP App) for Google Antigravity, rendered directly inside the side pane (`aux_pane`) and left sidebar (`global`).

## Features

- **100% Local & Zero Network**: Reads only local session logs with byte-offset incremental caching (`.data/transcript_cache_v4.json`). Zero `fetch`/`XHR`/external requests, zero API polling, and no OAuth tokens touched.
- **Multi-Agent Support (Antigravity by Default)**:
  - Opens directly into your **Antigravity** (`~/.gemini/antigravity/brain`) view.
  - One-click top-bar Agent Picker to switch to **All Agents**, **Claude Code** (`~/.claude/projects`), **WorkBuddy** (`~/.workbuddy/projects` + read-only `workbuddy.db`), or **Codex** (`~/.codex/sessions`).
- **12-Week Activity Heatmap & Insights**:
  - Interactive 12-week daily heatmap with in-place **Day Inspector** on click.
  - All-time **Activity Insights**: active streak, peak day, **AI File Output** (created/edited file operations), **Estimated Output Volume** (equivalent character count), and a **24-hour coding rhythm** strip.
- **Full-Width Activity Timeline**: Stacked `Cache` / `Input` / `Output` bar chart across `5H`, `24H`, `7D`, `30D`, `ALL`, or single-day hourly breakdown.
- **Models & Thinking Efficiency**: Token share, per-turn average, thinking-to-output ratio, and prompt cache hit rate — click the header to expand and inspect **all** models.
- **Work Type Distribution**: Pure local rule-based breakdown across *Coding*, *Docs & Reports*, *Research*, and *Pure Q&A*.
- **Antigravity Project Attribution & Task Archive Cards** *(Antigravity view)*:
  - Automatic project/workspace attribution inferred from file paths; click any project to filter sessions.
  - Instant full-text search across Antigravity history; click any session to expand its **Task Archive Card** (chronological core prompts, created/edited file list, and spawned subagents).
- **Shareable PNG Report Card**: Client-side Canvas 2D export in dark or light mode.
- **Bilingual & Adaptive Theme**: One-click `中 / EN` toggle and clean *Azure & Ink* UI that adapts to Antigravity's light/dark theme.
- **Zero Context Overhead**: Refresh and detail tools use `visibility: ["app"]` so they never pollute your chat context.

## Inspiration & Acknowledgements

The design and feature evolution of this project were inspired by several great open-source AI usage & analytics tools:

- **[ccusage](https://github.com/ryoppippi/ccusage)** — Local-first JSONL log parsing across coding agents without API/OAuth polling, plus cache-hit and per-model token breakdown.
- **[tokscale](https://github.com/junhoyeo/tokscale)** — Multi-agent token aggregation, 12-week contribution-style activity heatmap, project/workspace attribution, and shareable summary cards.
- **[Agentlytics](https://github.com/f/agentlytics)** — Turning raw session logs into an actionable work-memory view: full-text session search, task replay / archive cards (user prompts + touched files + subagents), and work-type classification.
- **[VibeMeter](https://github.com/steipete/VibeMeter)** & **[CodexBar](https://github.com/steipete/CodexBar)** — Minimal, at-a-glance status bar aesthetics and clean multi-agent switching ergonomics.

## Requirements

- Python 3.10+
- `mcp` Python package (`pip install mcp`)

## Installation

1. Clone this repository into your Antigravity plugins directory:

   - **macOS / Linux**:
     ```bash
     git clone https://github.com/Sszzmh/antigravity-token-monitor.git ~/.gemini/config/plugins/token-monitor
     ```
   - **Windows (PowerShell)**:
     ```powershell
     git clone https://github.com/Sszzmh/antigravity-token-monitor.git "$env:USERPROFILE\.gemini\config\plugins\token-monitor"
     ```

2. Ensure `python` (or `python3` on macOS/Linux — update `mcp_config.json` if needed) has `mcp` installed:
   ```bash
   pip install mcp
   ```

3. Open **Token Monitor** from the Antigravity side pane `+` menu or the left sidebar.

## License

MIT License — see [LICENSE](./LICENSE).
