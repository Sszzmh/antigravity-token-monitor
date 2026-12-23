# Antigravity Token Monitor

A lightweight, **100% local & read-only** token usage dashboard plugin (MCP App) for Google Antigravity, rendered directly inside the side pane (`aux_pane`) and left sidebar (`global`).

## Features

- **Zero Risk & Zero API Polling**: Reads only local Antigravity transcript logs (`~/.gemini/antigravity/brain/*/transcript.jsonl`) with byte-offset incremental caching. No network requests, no OAuth tokens touched.
- **Interactive 12-Week Daily Heatmap**: Click any day square to drill down into that day's exact token breakdown, hourly activity chart, model shares, and sessions.
- **Activity Timeline & Model Breakdown**: Stacked `Cache` / `Input` / `Output` bar chart across `5H`, `24H`, `7D`, `30D`, `ALL`, or single-day 24-hour view.
- **Prompt Cache Hit Rate & API-Equivalent Estimate**: Tracks cache efficiency and estimated API value.
- **Zero Context Overhead**: Background refresh tools use `visibility: ["app"]` so they never pollute your chat context.
- **Adaptive Light & Dark Theme**: Clean *Azure & Ink* visual system that automatically follows Antigravity's theme.

## Requirements

- Python 3.10+
- `mcp` Python package (`pip install mcp`)

## Installation

1. Clone or copy this repository into your Antigravity plugins directory:

   - **macOS / Linux**:
     ```bash
     git clone https://github.com/Sszzmh/antigravity-token-monitor.git ~/.gemini/config/plugins/token-monitor
     ```
   - **Windows (PowerShell)**:
     ```powershell
     git clone https://github.com/Sszzmh/antigravity-token-monitor.git "$env:USERPROFILE\.gemini\config\plugins\token-monitor"
     ```

2. Make sure `python` (or `python3` on macOS/Linux — update `mcp_config.json` if needed) has `mcp` installed:
   ```bash
   pip install mcp
   ```

3. Open **Token Monitor** from the Antigravity side pane `+` menu or the left sidebar.

## License

MIT License — see [LICENSE](./LICENSE).
