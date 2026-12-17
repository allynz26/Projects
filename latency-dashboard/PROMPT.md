# The prompt behind the morning report

Paste this into Claude (or Copilot, Gemini, or a local model) with the Fusion MCP Server connected. It is the prompt the script was built from. Change the parts in brackets to fit your environment, then ask for changes the same way.

The idea: use the AI to design and test the workflow against live data, then export it as a plain script that runs on cron with no AI model, token budget or license in the loop.

---

```
I run storage for [a hospital system] with FlashArrays in [two data centers].
Every morning I check overnight latency by hand. Spikes usually land in the
backup window ([22:00 to 04:00 Pacific]).

Step 1, explore with the Fusion MCP tools:
- For each array, pull array performance for the last [7] days at 30-minute
  resolution. Show me last night's read and write latency next to the usual
  level for the same hours.
- For any half hour where latency was well above normal, break the latency into
  SAN time, queue time, array service time and QoS wait, and show I/O size,
  IOPS and bandwidth against normal.
- For those windows, list the 5 slowest and 5 busiest volumes, the hosts with the
  most SAN time, any protection group snapshots taken, and the open alerts on
  that array.

Step 2, turn it into a script:
- Write a single Python 3 file, standard library only, that calls the FlashArray
  REST API 2.x directly (no MCP, no AI at run time) and does the same analysis.
- Read-only: GET calls only, plus the login that turns an API token into a session.
- Tokens come from environment variables or token files, never from the config.
- Flag a spike when latency is above the larger of [1 ms], [2x] the usual level,
  or well outside the usual spread, and the array was doing at least [50] IOPS.
- Suggest a likely cause with fixed rules (SAN heavy, queue heavy, QoS, large
  block I/O inside the backup window, snapshots at the same time) and a next step.
  Say clearly these are where to look first, not a diagnosis.
- Write one self-contained HTML page (inline SVG charts, no JavaScript libraries)
  and optionally email it. Add a cron line.
- Add a --serve mode: a small local web server that re-reads the arrays on a
  timer and makes the open page reload itself when there is new data. The
  browser must never see a token or talk to the arrays directly.
- Test it against my arrays and show me the report.
```

---

## Ideas for the next prompt

- "Add the hosts' multipath status from [vCenter or SCVMM] next to the hosts with the most SAN time."
- "Also flag volumes with no host connection and no I/O for 30 days, as decommission candidates. Report only. Do not delete anything."
- "Compare each night with the same weekday last week, not just the last 7 nights."
- "Post a one-line summary to [Teams or Slack] with a link to the full page."
- "Make the live page (--serve) show the last 24 hours and refresh every 5 minutes during business hours."
