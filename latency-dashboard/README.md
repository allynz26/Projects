# FlashArray latency dashboard

A self-updating latency dashboard for FlashArray fleets. It reads each array's REST API, compares every night against that array's own history, flags spikes, shows whether they repeat, checks host paths on every array at once and puts it all on one page. Run it as a morning email, a live page or both.

It stands alone. One Python file, standard library only, read-only API tokens. No AI model, MCP server, agent or license is needed to run it.

![Example of a flagged night](examples/simulated-event.png)

Open [examples/simulated-event.html](examples/simulated-event.html) (a real lab week with a simulated nightly backup spike) and [examples/quiet-night.html](examples/quiet-night.html) (the same real week, untouched, names changed) in a browser. Hover any cell for the numbers.

## What's on the page

| Panel | What it shows |
|---|---|
| **Headline tiles** | Latency events and how many recur, the worst half hour against usual, connected hosts without redundant paths, open critical alerts |
| **Fleet heat map** | Every array by every half hour of the night, colored by latency against that array's usual level for the same hours. Backup windows are marked above the grid, flagged spikes are outlined |
| **Event cards** | For each spike: the SAN / queue / service / QoS split, I/O size and bandwidth against usual, a likely cause and next step, slowest and busiest volumes, hosts with the most SAN time, snapshots taken, and whether it **also happened on previous nights** |
| **Night over night** | The same hours on each of the last 7 nights, in milliseconds. A spike that repeats is a schedule, not an accident. A repeating spike also raises the usual level, so this view catches what a ratio can hide |
| **Host paths across the fleet** | Hosts by arrays in one grid: redundant, uneven, one controller or no live paths. These are the hosts that drop during a controller reboot or upgrade |
| **Your sections** | Anything else from the REST API, defined in the config. The example config adds capacity meters and volumes with no host connection |
| **Open alerts** | Everything open, every array |

Every heat map has a "Show as table" view. The page follows the viewer's light or dark setting and works on a phone.

## How it complements Pure1

Pure1 is the place for fleet telemetry, trends, forecasts, load and support. This dashboard adds a few things that Pure1 doesn't put on one screen:

| This dashboard | Why it matters |
|---|---|
| Each night against **your own baseline** for the same hours, with thresholds you set | A 2 ms night on an array that normally runs at 0.1 ms is news, even though 2 ms looks fine on a fleet chart |
| **Night-over-night heat maps** and a "happened on N previous nights" flag | Shows whether a spike is a one-off or a schedule (backups, batch jobs, replication) |
| **Your backup windows** drawn on the timeline and used in the cause rules | Connects storage latency to the jobs you run |
| **Host path redundancy for every array in one grid** | The array GUI shows this one array at a time. Here a host with a single-controller path on any array stands out before the next upgrade |
| **Checks you define** (any REST 2.x endpoint) | Decommission candidates, capacity rules, anything specific to your shop |
| Reads the arrays directly | Works at dark sites and on arrays that don't phone home |

Pure1 also shows the SAN / queue / service breakdown under Analysis, Performance. The event cards put that breakdown next to the cause and the volumes involved.

---

## Quick start

```
git clone https://github.com/PureStorage-OpenConnect/python-scripts && cd python-scripts/latency-dashboard
cp morning_report.example.json morning_report.json      # your arrays, night window, backup windows
export FA_TOKEN_SDC01=<read-only API token>              # or token_file in the config
python3 morning_report.py --config morning_report.json --out report.html
```

Needs Python 3.9 or later and HTTPS (443) to each array's management address. Arrays need REST API 2.x. A read-only API token per array is enough. If your arrays use an internal CA, set `ca_bundle` in the config.

---

## What it does, in order

Every run, whether from cron or the live page, goes through these steps:

1. **Reads the config.** Arrays, time zone, the night window (18:00 to 07:00 by default), backup windows, thresholds and any custom sections.
2. **Logs in to each array.** Picks the newest REST 2.x version the array offers, then trades the API token for a session. That login is the only call that isn't a GET.
3. **Pulls performance history.** Array-level read and write latency, IOPS, bandwidth and the latency breakdown for the last 7 days at 30-minute resolution, plus open alerts.
4. **Sets the usual level.** The median latency for the same hours on previous nights, and how much it normally varies.
5. **Flags spikes.** A half hour where latency is above the larger of 1 ms, 2x the usual level or well outside the usual spread, while the array is doing at least 50 IOPS. Back-to-back intervals are grouped into one event.
6. **Drills into each spike.** Splits latency into SAN, queue, array service and QoS time. Checks I/O size and bandwidth against your backup windows. Lists the slowest and busiest volumes and the hosts with the most SAN time, plus any snapshots taken at that time.
7. **Checks whether it repeats.** Looks at the same clock times on each of the previous nights and counts how many crossed the same threshold.
8. **Suggests a cause.** Fixed rules turn the breakdown into a likely cause and a next step (for example, large-block I/O in the backup window, or SAN time plus an SFP alert). Treat these as where to look first, not as a diagnosis.
9. **Reads host paths and your custom sections.** Connected hosts and their path status from every array, plus any sections in the config. See [Pull other details](#pull-other-details).
10. **Writes one HTML page.** Inline heat maps and charts, no external scripts or fonts. It can also email it (as an attachment, since most mail clients drop inline graphics), serve it live or rewrite a file.

If an array or a section can't be read, the page says so and carries on with the rest.

---

## Ways to run it

| Mode | Command | What you get |
|---|---|---|
| Morning email | `15 7 * * * python3 morning_report.py --config morning_report.json --email` (cron) | Last night's report in your inbox at 07:15 |
| Live page | `python3 morning_report.py --config morning_report.json --serve --rolling-hours 24 --every 15` | A page at `http://127.0.0.1:8790/` that re-reads the arrays every 15 minutes and refreshes itself |
| File that reloads | cron every 15 min with `--rolling-hours 24 --out /var/www/latency.html --refresh-minutes 15` | A file for any web server you already run |

The live page shows when it last updated, reloads itself when new data lands and keeps your scroll position. If the arrays can't be reached, it keeps showing the last good page. It listens on this machine only. Use `--host 0.0.0.0` only behind your own reverse proxy and sign-in. A systemd unit is in [deploy/storage-latency.service](deploy/storage-latency.service).

**Why not a plain HTML file that updates itself?** A page on its own can't read the arrays. Browsers block the calls (CORS and self-signed certificates), and the page would have to carry an API token. So the script reads the arrays and the page only shows the result. The browser never sees a token.

---

## Pull other details

Most changes need no Python. Add a section to `sections` in the config, and the dashboard calls that REST endpoint on every array and shows a table. The example config ships two sections built from real lab data:

- **Capacity**: used space against usable capacity as meters, flagged above 80%
- **Volumes with no host connection**: possible decommission candidates

The host path grid is built in (turn it off with `"host_paths": false`). The section below rebuilds part of it as a table, to show the syntax.

### A section

```json
{
  "title": "Hosts without redundant paths",
  "endpoint": "hosts",
  "params": { "filter": "connection_count>0" },
  "where": [ { "field": "port_connectivity.status", "op": "!=", "value": "healthy" } ],
  "limit": 15,
  "empty": "Every connected host has redundant paths.",
  "columns": [
    { "field": "name", "label": "Host" },
    { "field": "host_group.name", "label": "Host group" },
    { "field": "port_connectivity.status", "label": "Paths", "format": "status" },
    { "field": "connection_count", "label": "Volumes", "format": "number" }
  ]
}
```

| Key | What it does |
|---|---|
| `title` | Heading on the page |
| `endpoint` | Any FlashArray REST 2.x GET path without `/api/2.x/`, such as `hosts`, `volumes`, `arrays/space`, `protection-groups`, `pods`, `ports` |
| `params` | Query parameters passed to the array: `filter`, `sort`, and so on. Times can use `{now_ms}`, `{night_start_ms}`, `{night_end_ms}` or `{days_ago_ms:30}` |
| `where` | Filters applied after the call, for fields the array can't filter on. Each is `field`, `op` (`==`, `!=`, `>`, `>=`, `<`, `<=`, `in`, `not_in`, `contains`) and `value` |
| `columns` | `field` (dotted path, such as `space.total_physical`), `label`, `format`, and optionally `of` and `warn` |
| `format` | `text`, `number`, `bytes`, `pct` (with `of`: field ÷ other field; add `"bar": true` for a meter), `ratio`, `ms` (microseconds shown as ms), `date` (epoch ms), `status` (flags anything not healthy) |
| `warn` | Highlight a value, such as `{"above": 80}` or `{"below": 10}` |
| `limit` | Rows shown per array (default 25). The page says when there are more |
| `description`, `empty` | Text under the heading, and the text shown when there are no rows |

Server-side `filter` is faster, but some fields can't be filtered on the array (`port_connectivity.status` is one). Use `where` for those.

### Find the field names

Option 1, with no AI needed. Ask the script:

```
python3 morning_report.py --config morning_report.json --peek hosts
python3 morning_report.py --config morning_report.json --peek volumes --filter "connection_count='0'"
```

It prints every field of the first item as a dotted path with a sample value, ready to paste into `columns`.

Option 2, with an AI assistant. Connect the [Fusion MCP Server](https://github.com/PureStorage-OpenConnect/fusion-mcp-server) to Claude, Copilot, Gemini or a local model and ask, for example:

> Show me the fields on /protection-groups and write a dashboard section that lists protection groups with no snapshot in the last 24 hours.

Paste the section into your config and run the report. The AI helps you write it. The dashboard runs without it.

### Bigger changes, and branding

[EDITING-WITH-AI.md](EDITING-WITH-AI.md) walks through editing the dashboard with an AI assistant and the Fusion MCP Server: setup, a starter prompt, example prompts for new tables, threshold tuning, backup windows, branding and new panels, and the safe habits. Branding (title, team name, logo, accent color, heat map color) is config only. See [examples/branded.html](examples/branded.html). [PROMPT.md](PROMPT.md) is the prompt the dashboard was first built from.

---

## Layout

```
morning_report.py                 the dashboard (CLI, cron, email, live page, --peek)
morning_report.example.json       config template with example sections and empty branding
EDITING-WITH-AI.md                change it with an AI assistant and Fusion MCP, example prompts, branding options
PROMPT.md                         the prompt the dashboard was first built from
deploy/storage-latency.service    systemd unit for the live page
examples/                         sample data and rendered pages
```

`--save-raw night.json` keeps what a run pulled. `--from-raw night.json` re-renders it offline, which is handy for tuning thresholds and sections. The examples were made this way.

Community project, not an Everpure product and not covered by Everpure support. Issues and pull requests welcome.

Maintainer: Zane Allyn (Everpure). Licensed under Apache 2.0, the same as this repository (see ../LICENSE). Copyright 2026 Everpure, Inc.
