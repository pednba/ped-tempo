# PED Tempo

*[Português](README.md)*

How much time I spend on each project, measured and reconstructed, and asked about in conversation.

I work for several clients at once, with AI agents running in between. I wanted three answers that no off-the-shelf tool put together: how many hours went to each project, how many are left before a contract's weekly cap, and how much of the work was mine versus the bots'. PED Tempo does that and answers through Claude (or any MCP client):

> **You:** how much is left before Client A's cap this week?
> **Claude:** 7.4 h of 20 h. At Monday and Tuesday's pace you'll close at 18.5 h, under the cap.

It is a personal project, open as a portfolio piece. It runs my day to day; it is not a supported product. If you only want to track apps and tabs, [ActivityWatch](https://activitywatch.net) does that better.

## What it does differently

- **Classifies by project, not by app.** Rules on Chrome profile, tab group, domain, window title, Claude session folder, repository and calendar. A new rule also applies to the past: data stays raw and is classified on read.
- **Tells Chrome profiles and tab groups apart.** One extension per profile tells the agent which profile has focus and the active tab's group name.
- **Rebuilds the past.** Commits, Claude sessions and meetings become **estimated** time blocks, always shown apart from **measured** time.
- **Discounts the bots.** Non-interactive Claude sessions (`claude -p`, SDK) and commits from agent accounts become "bot hours", outside the total.
- **Weekly cap and hourly rate.** Webhook alert at 80% and 100% of the cap; billed amount ÷ hours in the period, with a projection for the current one.
- **MCP as the UI.** `horas` (hours), `teto` (cap), `sem_projeto` (unassigned) and `classificar` (classify). Unassigned time is fixed in one sentence: "put domain x under Client A".

## Pieces

| Piece | What it is |
|---|---|
| `tempo.py` | Core: SQLite storage, source importers, per-minute merge and aggregation. Python 3.11+ standard library only |
| `tempo_mcp.py` | stdio MCP server. Reads the database directly; opens no port |
| `servidor.py` + `tempo_http.py` | Receives the agent's minutes and serves the `/tempo/*` routes. `tempo_http.py` lets another server (your own dashboard) host the same routes |
| `agente/` | Windows agent in Go, no cgo: foreground window, idle time, tray menu with the current project. Sends minutes every 5 min and self-updates from the server |
| `extensao/` | Chrome extension (MV3), one copy per profile |

## Quick start

```sh
git clone https://github.com/pednba/ped-tempo && cd ped-tempo
mkdir -p ~/.config/ped-tempo && cp exemplo.json ~/.config/ped-tempo/config.json   # edit projects and rules
python3 tempo.py importar --desde 2026-01-01      # estimated history: Claude sessions and GitHub (gh)
claude mcp add --scope user ped-tempo -- python3 "$PWD/tempo_mcp.py"
```

To actually measure, run `python3 servidor.py` (listens on 127.0.0.1:8005; `TEMPO_ESCUTA` changes it), build the agent as in the Portuguese README and run it once on Windows. Then load `%LOCALAPPDATA%\tempo\extensao` unpacked in each Chrome profile and give the profile a label.

Configuration is one JSON file; `exemplo.json` is the template. Paths: `TEMPO_CONFIG`, `TEMPO_ESTADO`, `TEMPO_FUSO` (default `America/Sao_Paulo`).

## Security and privacy

The server has no password or TLS. Run it on the same machine as the agent or on a private network, and list devices in `notebook_ips`. Agent self-update checks a SHA-256 published by that same server, so whoever controls the server controls what the agent runs. Do not expose it to the internet.

The agent stores app, profile, domain, path prefix and a short window title. No screenshots, no keystrokes, only the time of the last input. Rules under `privado` keep matching titles out of what the MCP sends to the model.

## Known limits

Windows-only measuring; code and field names in Portuguese; unsigned `.exe`.

## License

MIT. Made by [Pedro Cunha](https://pedconsultoria.com).
