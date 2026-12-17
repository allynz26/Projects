# Edit the dashboard with an AI assistant and Fusion MCP

The dashboard runs on its own. No AI model runs at report time. You use an AI assistant to **change** it: find the data you want, write a new section, tune thresholds, brand it, or add a panel. Then you test the change, and the script keeps running without the assistant.

```
  You ──ask──▶ AI assistant ──tools──▶ Fusion MCP Server ──REST (read-only)──▶ your arrays
                    │
                    └──edits──▶ morning_report.json (most changes)  or  morning_report.py (bigger changes)
                                        │
                                        ▼
                          cron / systemd runs the dashboard, no AI involved
```

## 1. Set up (once)

1. **Install the Fusion MCP Server** from [PureStorage-OpenConnect/fusion-mcp-server](https://github.com/PureStorage-OpenConnect/fusion-mcp-server). Download the release binary for your platform, then run `config generate --FA <array>,<read-only token>`. The repo's `USER_GUIDE.md` covers every option. A read-only token is all you need for this.
2. **Connect it to your assistant.** `config generate` prints a snippet for the client's MCP settings. Claude Desktop, Claude Code, GitHub Copilot in VS Code, Gemini CLI and local models with MCP support all work. Restart the client and ask "Show me the fleet overview" to check.
3. **Give the assistant the dashboard files.**
   - Assistants that edit files (Claude Code, Copilot in VS Code, Gemini CLI): open the dashboard folder and let it edit `morning_report.json` and `morning_report.py` directly.
   - Chat assistants (Claude Desktop, Copilot chat): attach `morning_report.py`, `morning_report.example.json` and this file, then paste the changes back yourself.

## 2. Start every session with this

Paste it once at the start. It tells the assistant how the dashboard works and how to keep it safe.

```
I run a FlashArray latency dashboard: morning_report.py (one Python file, standard
library only) and its config morning_report.json. It reads each array's REST API 2.x
directly and writes one HTML page. No AI runs at report time.

You have the Fusion MCP Server connected. Use it to look at my real arrays before
suggesting anything, so field names and values come from my data.

Rules:
- Prefer config changes over code. New tables go in "sections" (endpoint, params,
  where, columns). Look and feel goes in "branding".
- Only GET calls. Never add writes, deletes or credentials to the script or config.
- If you change morning_report.py, keep it standard library only, keep every array
  call read-only, and show me a diff.
- After a change, tell me the command to test it:
    python3 morning_report.py --config morning_report.json --out test.html
  or, offline, --from-raw night.json.
```

## 3. Example prompts

Copy, change the parts in brackets, and go. Each one says what it changes.

### Add a table (config only)

```
Using Fusion MCP, check which protection groups on my arrays have no snapshot in the
last [24] hours. Then write a dashboard section for morning_report.json that shows
them, with the protection group, its source volumes or hosts, and the time of the last
snapshot. Use --peek field names from my arrays, not guesses.
```

```
Add a section listing volumes with no host connection and no I/O in the last [30] days,
largest first. Report only. If the API can't filter on I/O, use "where" or tell me
what to check by hand.
```

### Tune thresholds to my environment (config only)

```
With Fusion MCP, pull 7 days of array performance for each of my arrays. Suggest
floor_ms, ratio and min_iops for morning_report.json so that a normal week flags
about [one] event, and show me which half hours would have been flagged.
```

### Teach it my schedule (config only)

```
My backups run [22:00 to 04:00 for Veeam, 01:00 to 02:00 for SQL log shipping].
Add them as backup_windows. If the Veeam MCP server is connected, read the job
schedules from it instead and use those times.
```

### Brand it (config only)

```
Brand the dashboard for [our team name]: title "[Overnight storage
report]", logo [logo.png in this folder], accent color [#1f6fb2]. Keep the heat maps
on a one-hue scale that stays readable in dark mode. If our accent clashes with the
orange heat map, switch "heat" to "blue". Add a footer line "[Questions: storage
team, x1234]".
```

### Add a panel (code change)

```
Add a panel to morning_report.py that shows, for each host with SAN time over [1 ms]
last night, which arrays it hit and when. Keep the same look as the other cards
(use the existing CSS tokens), add a "Show as table" view, and keep it read-only.
Show me the diff and a test command.
```

```
We're moving from VMware to Hyper-V. When a host in the path grid isn't redundant,
add a note with what to check in MPIO on Windows Server, and link the Everpure
Microsoft platform guide.
```

### Explain something you see

```
Last night's report flagged [lab-fa-01] at [23:00] with mostly SAN time. Using Fusion
MCP, look at host and volume performance for that half hour and tell me which hosts
were sending large writes and whether their paths are redundant.
```

## 4. Branding options

All optional. Put them under `"branding"` in `morning_report.json`.

| Key | What it does |
|---|---|
| `title` | Page heading and browser tab title |
| `org` | A line above the title, such as your team name |
| `logo` | Path to a PNG, JPG or SVG (relative to the config file) or an `https://` URL. Local files are embedded, so the page stays one file |
| `accent` | Hex color for highlights, backup window bars and card edges. `accent_dark` for dark mode |
| `heat` | `"blue"` switches the heat maps to a blue one-hue scale. Leave it out for the default orange |
| `colors`, `colors_dark` | Advanced: override any CSS token, such as `{"--bg": "#ffffff", "--card": "#ffffff"}`. Hex values only |
| `footer` | Extra text at the bottom, such as who to contact |

```json
"branding": {
  "org": "Example Health · Storage Services",
  "title": "Overnight storage report",
  "logo": "branding/example-logo.svg",
  "accent": "#1f6fb2",
  "accent_dark": "#5aa0e0",
  "heat": "blue",
  "footer": "Questions: storage-team@example.org"
}
```

See [examples/branded.html](examples/branded.html) for this config on the sample data. Keep heat map colors on a single hue that goes from light to dark, so "more" always reads as "darker" (or brighter in dark mode), including for colorblind viewers. Status colors (redundant, uneven, no paths) stay fixed on purpose, and they always come with an icon and a label.

## 5. Safe habits

- Use a **read-only** API token for the dashboard and for the MCP Server while exploring. Write tools on the MCP Server are off by default. Leave them off for this work.
- Prefer **config** changes. They can't break the script, and a bad section only shows an error on its own card.
- Review every code diff. Look for anything that isn't a GET.
- Test offline first: `--save-raw night.json` once, then `--from-raw night.json` as often as you like.
- Keep your changes in git, so you can see what the assistant changed and roll back.
