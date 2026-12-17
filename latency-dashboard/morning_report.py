#!/usr/bin/env python3
# Copyright 2026 Everpure, Inc.
# SPDX-License-Identifier: Apache-2.0
"""
Morning storage latency report for FlashArray fleets.

Reads overnight array performance straight from the FlashArray REST API 2.x,
compares it with previous nights, flags latency spikes, breaks each spike down
(SAN, queue, array service time, QoS), pulls the volumes and hosts that were
hottest at the time plus any open alerts and snapshots, and writes one
self-contained HTML page. Optional: email it.

No AI model runs here. It was designed with Claude and the Fusion MCP Server,
then exported as a plain script so it can run from cron with no LLM or license
in the loop. Standard library only (Python 3.9+).

Read-only: every array call is a GET, apart from the login POST that turns an
API token into a session.

Usage
  python3 morning_report.py --config morning_report.json
  python3 morning_report.py --config morning_report.json --save-raw night.json
  python3 morning_report.py --from-raw night.json --out report.html   # re-render offline
  python3 morning_report.py --config morning_report.json --email      # also send it
  python3 morning_report.py --config morning_report.json --serve      # self-updating page
  python3 morning_report.py --config morning_report.json --serve --rolling-hours 24 --every 15
  python3 morning_report.py --config morning_report.json --peek hosts                # fields for a new section

Self-updating page
  --serve runs a small web server on this machine (127.0.0.1:8790 by default).
  It re-reads the arrays every --every minutes and the open page reloads
  itself when there is new data. The browser never talks to the arrays and
  never sees a token. Still no AI model at run time.

Cron (07:15 every day)
  15 7 * * * /usr/bin/python3 /opt/storage/morning_report.py --config /opt/storage/morning_report.json --email

Community example, not an Everpure product. Use it as a starting point.
"""
import argparse
import datetime as dt
import html
import json
import os
import ssl
import statistics
import sys
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

VERSION = "1.2"
UA = f"morning-report/{VERSION}"


# --------------------------------------------------------------------------
# FlashArray REST 2.x client (read-only)
# --------------------------------------------------------------------------
class FlashArray:
    def __init__(self, host, token, verify=True, ca_bundle=None, timeout=30):
        self.base = f"https://{host}"
        self.timeout = timeout
        if not verify:
            self.ctx = ssl._create_unverified_context()
        else:
            self.ctx = ssl.create_default_context(cafile=ca_bundle) if ca_bundle else ssl.create_default_context()
        self.version = self._pick_version()
        self.session = self._login(token)

    def _req(self, method, path, headers=None):
        req = urllib.request.Request(self.base + path, method=method, headers={"User-Agent": UA, **(headers or {})})
        if method == "POST":
            req.data = b""
        return urllib.request.urlopen(req, context=self.ctx, timeout=self.timeout)

    def _pick_version(self):
        with self._req("GET", "/api/api_version") as r:
            versions = json.load(r).get("version", [])
        twos = [v for v in versions if v.startswith("2.")]
        if not twos:
            raise RuntimeError("array does not offer REST 2.x")
        return max(twos, key=lambda v: tuple(int(x) for x in v.split(".")))

    def _login(self, token):
        with self._req("POST", f"/api/{self.version}/login", {"api-token": token}) as r:
            s = r.headers.get("x-auth-token")
        if not s:
            raise RuntimeError("login returned no session token")
        return s

    def get(self, endpoint, **params):
        """GET with paging. Returns the list of items."""
        items, token = [], None
        while True:
            q = {k: v for k, v in params.items() if v is not None}
            if token:
                q["continuation_token"] = token
            path = f"/api/{self.version}/{endpoint}?" + urllib.parse.urlencode(q)
            try:
                with self._req("GET", path, {"x-auth-token": self.session}) as r:
                    body = json.load(r)
            except urllib.error.HTTPError as e:
                try:
                    msg = "; ".join(x.get("message", "") for x in json.load(e).get("errors", []))
                except Exception:
                    msg = ""
                raise RuntimeError(f"GET {endpoint} returned HTTP {e.code}{': ' + msg if msg else ''}") from None
            items.extend(body.get("items", []))
            token = body.get("continuation_token")
            if not token or (params.get("limit") and len(items) >= int(params["limit"])):
                return items


# --------------------------------------------------------------------------
# Time helpers
# --------------------------------------------------------------------------
def hm(s):
    h, m = s.split(":")
    return dt.time(int(h), int(m))


def night_window(now, tz, start_s, end_s):
    """Most recent night that has already ended (or is ending now)."""
    local = now.astimezone(tz)
    end = dt.datetime.combine(local.date(), hm(end_s), tz)
    if end > local:
        end -= dt.timedelta(days=1)
    start = dt.datetime.combine(end.date(), hm(start_s), tz)
    if start >= end:
        start -= dt.timedelta(days=1)
    return start, end


def ms(t):
    return int(t.timestamp() * 1000)


def in_daily_window(t_ms, tz, start_s, end_s):
    t = dt.datetime.fromtimestamp(t_ms / 1000, tz).time()
    a, b = hm(start_s), hm(end_s)
    return (a <= t < b) if a < b else (t >= a or t < b)


def fmt_time(t_ms, tz, with_day=False):
    t = dt.datetime.fromtimestamp(t_ms / 1000, tz)
    return t.strftime("%a %H:%M" if with_day else "%H:%M")


# --------------------------------------------------------------------------
# Collection
# --------------------------------------------------------------------------
PERF_KEYS = [
    "time", "reads_per_sec", "writes_per_sec", "read_bytes_per_sec", "write_bytes_per_sec",
    "usec_per_read_op", "usec_per_write_op", "bytes_per_op", "queue_depth",
    "san_usec_per_read_op", "san_usec_per_write_op", "queue_usec_per_read_op", "queue_usec_per_write_op",
    "service_usec_per_read_op", "service_usec_per_write_op",
    "qos_rate_limit_usec_per_read_op", "qos_rate_limit_usec_per_write_op",
]


def slim(row, keys):
    return {k: (row.get(k) or 0) for k in keys}


def read_token(a):
    if a.get("token_env") and os.environ.get(a["token_env"]):
        return os.environ[a["token_env"]].strip()
    if a.get("token_file"):
        with open(os.path.expanduser(a["token_file"])) as f:
            return f.read().strip()
    raise RuntimeError(f"no API token for {a['name']} (set token_env or token_file)")


def collect(cfg, now=None, rolling_hours=None):
    tz = ZoneInfo(cfg.get("timezone", "UTC"))
    now = now or dt.datetime.now(tz)
    if rolling_hours:
        n_end = now.astimezone(tz)
        n_start = n_end - dt.timedelta(hours=rolling_hours)
        # baseline = the same clock hours on earlier days
        cfg = {**cfg, "night_start": n_start.strftime("%H:%M"), "night_end": n_end.strftime("%H:%M")}
    else:
        n_start, n_end = night_window(now, tz, cfg["night_start"], cfg["night_end"])
    res_ms = int(cfg.get("resolution_minutes", 30)) * 60_000
    lookback = int(cfg.get("lookback_days", 7))
    raw = {"generated": ms(now), "config": {k: v for k, v in cfg.items() if k not in ("arrays", "email")},
           "night": [ms(n_start), ms(n_end)], "resolution_ms": res_ms, "arrays": {},
           "mode": f"rolling {rolling_hours:g}h" if rolling_hours else "night"}
    for a in cfg["arrays"]:
        entry = {"host": a["host"], "error": None, "points": [], "alerts": [], "drill": {}}
        raw["arrays"][a["name"]] = entry
        try:
            fa = FlashArray(a["host"], read_token(a), cfg.get("verify_tls", True), cfg.get("ca_bundle"))
            entry["_client"] = fa
            pts = fa.get("arrays/performance", start_time=ms(n_start - dt.timedelta(days=lookback)),
                         end_time=ms(n_end), resolution=res_ms)
            entry["points"] = sorted((slim(p, PERF_KEYS) for p in pts), key=lambda p: p["time"])
            entry["alerts"] = [slim(x, ["severity", "summary", "component_name", "created", "code", "knowledge_base_url"])
                               for x in fa.get("alerts", filter="state='open'")]
            if cfg.get("host_paths", True):
                try:
                    entry["paths"] = [{"name": h.get("name"), "status": dig(h, "port_connectivity.status"),
                                       "details": dig(h, "port_connectivity.details"), "connection_count": h.get("connection_count"),
                                       "is_local": h.get("is_local", True), "host_group": dig(h, "host_group.name")}
                                      for h in fa.get("hosts", filter="connection_count>0")]
                except Exception as e:
                    entry["paths_error"] = f"{type(e).__name__}: {e}"
            ctx = {"now_ms": ms(now), "night_start_ms": ms(n_start), "night_end_ms": ms(n_end)}
            entry["sections"] = {}
            for sec in cfg.get("sections", []):
                try:
                    entry["sections"][sec["title"]] = collect_section(fa, sec, ctx)
                except Exception as e:  # one bad section never breaks the report
                    entry["sections"][sec["title"]] = {"error": f"{type(e).__name__}: {e}"}
        except Exception as e:  # keep going with the other arrays
            entry["error"] = f"{type(e).__name__}: {e}"
    return raw


# --------------------------------------------------------------------------
# Custom sections: any REST 2.x GET endpoint, defined in the config
# --------------------------------------------------------------------------
def dig(obj, path):
    """Read a dotted field such as 'space.total_physical' or 'host_group.name'."""
    for part in path.split("."):
        if isinstance(obj, list):
            obj = obj[int(part)] if part.isdigit() and int(part) < len(obj) else None
        elif isinstance(obj, dict):
            obj = obj.get(part)
        else:
            return None
        if obj is None:
            return None
    return obj


def fill_params(params, ctx):
    """Replace {now_ms}, {night_start_ms}, {night_end_ms} and {days_ago_ms:N} in parameter values."""
    out = {}
    for k, v in (params or {}).items():
        if isinstance(v, str):
            for key, val in ctx.items():
                v = v.replace("{" + key + "}", str(val))
            while "{days_ago_ms:" in v:
                a = v.index("{days_ago_ms:")
                b = v.index("}", a)
                days = float(v[a + 13:b])
                v = v[:a] + str(int(ctx["now_ms"] - days * 86_400_000)) + v[b + 1:]
        out[k] = v
    return out


OPS = {
    "==": lambda a, b: a == b, "!=": lambda a, b: a != b,
    ">": lambda a, b: a is not None and a > b, ">=": lambda a, b: a is not None and a >= b,
    "<": lambda a, b: a is not None and a < b, "<=": lambda a, b: a is not None and a <= b,
    "in": lambda a, b: a in b, "not_in": lambda a, b: a not in b,
    "contains": lambda a, b: a is not None and str(b).lower() in str(a).lower(),
}


def passes(item, where):
    for w in where or []:
        if not OPS[w.get("op", "==")](dig(item, w["field"]), w.get("value")):
            return False
    return True


def section_fields(sec):
    fields = []
    for c in sec["columns"]:
        fields += [c["field"]] + ([c["of"]] if c.get("of") else [])
    return list(dict.fromkeys(fields))


def collect_section(fa, sec, ctx):
    params = fill_params(sec.get("params"), ctx)
    limit = int(sec.get("limit", 25))
    if not sec.get("where"):
        params.setdefault("limit", limit)
    items = fa.get(sec["endpoint"], **params)[: int(sec.get("max_items", 2000))]
    rows = [i for i in items if passes(i, sec.get("where"))]
    total = len(rows)
    fields = section_fields(sec)
    return {"rows": [{f: dig(r, f) for f in fields} for r in rows[:limit]], "total": total}


def drill_down(fa, start, end, op, res_ms):
    """Volumes and hosts behind one event, plus snapshots taken during it."""
    lat = f"usec_per_{op}_op"
    bw = f"{op}_bytes_per_sec"
    common = dict(start_time=start, end_time=end + res_ms, resolution=res_ms)
    vol_keys = ["name", lat, f"san_usec_per_{op}_op", bw, f"{op}s_per_sec", "bytes_per_op"]
    vols_lat = fa.get("volumes/performance", sort=f"{lat}-", limit=10, **common)
    vols_bw = fa.get("volumes/performance", sort=f"{bw}-", limit=10, **common)
    hosts = fa.get("hosts/performance", sort=f"san_usec_per_{op}_op-", limit=10, **common)
    snaps = fa.get("protection-group-snapshots", filter=f"created>={start} and created<={end + res_ms}", limit=50)
    return {
        "op": op,
        "volumes_by_latency": [slim(v, vol_keys) for v in vols_lat],
        "volumes_by_bandwidth": [slim(v, vol_keys) for v in vols_bw],
        "hosts": [slim(h, vol_keys) for h in hosts],
        "snapshots": [{"name": s.get("name"), "source": (s.get("source") or {}).get("name"), "created": s.get("created")} for s in snaps],
    }


# --------------------------------------------------------------------------
# Analysis
# --------------------------------------------------------------------------
def iops(p):
    return p["reads_per_sec"] + p["writes_per_sec"]


def mad(values, med):
    return statistics.median([abs(v - med) for v in values]) if values else 0


def baseline_for(points, night, cfg, tz, op):
    """Previous nights at the same hours; fall back to the rest of the lookback."""
    key = f"usec_per_{op}_op"
    min_iops = cfg.get("thresholds", {}).get("min_iops", 50)
    prior = [p for p in points if p["time"] < night[0] and iops(p) >= min_iops
             and in_daily_window(p["time"], tz, cfg["night_start"], cfg["night_end"])]
    source = "previous nights"
    if len(prior) < 12:
        prior = [p for p in points if not (night[0] <= p["time"] <= night[1]) and iops(p) >= min_iops]
        source = "outside the night window"
    vals = [p[key] for p in prior]
    if len(vals) < 6:
        return {"median": None, "mad": None, "n": len(vals), "source": "not enough history"}, prior
    med = statistics.median(vals)
    return {"median": med, "mad": mad(vals, med), "n": len(vals), "source": source}, prior


def threshold(base, th):
    floor = th.get("floor_ms", 1.0) * 1000
    if base["median"] is None:
        return floor
    return max(floor, base["median"] * th.get("ratio", 2.0), base["median"] + th.get("mad_k", 4) * 1.4826 * base["mad"])


def xfmt(x):
    return "more than 20x" if x > 20 else f"{x:.1f}x"


def explain(peak, op, base_rows, drill, alerts, cfg, tz, t_start, t_end):
    """Plain rules, ordered by how often they turn out to be the cause."""
    comp = {
        "SAN (host and fabric)": peak[f"san_usec_per_{op}_op"],
        "queue on the array": peak[f"queue_usec_per_{op}_op"],
        "array service time": peak[f"service_usec_per_{op}_op"],
        "QoS limit": peak[f"qos_rate_limit_usec_per_{op}_op"],
    }
    total = sum(comp.values()) or 1
    share = {k: v / total for k, v in comp.items()}
    bw_key = f"{op}_bytes_per_sec"
    base_bw = statistics.median([r[bw_key] for r in base_rows]) if base_rows else 0
    base_iops = statistics.median([iops(r) for r in base_rows]) if base_rows else 0
    bw_x = peak[bw_key] / base_bw if base_bw else None
    iops_x = iops(peak) / base_iops if base_iops else None
    big_io = peak["bytes_per_op"] >= 64 * 1024
    windows = [w["name"] for w in cfg.get("backup_windows", [])
               if in_daily_window(t_start, tz, w["start"], w["end"]) or in_daily_window(t_end, tz, w["start"], w["end"])]
    port_alerts = [a for a in alerts if any(k in (a.get("component_name") or "").lower() for k in ("sfp", "port", "fc", "eth", "iscsi"))]
    causes = []

    if share["QoS limit"] > 0.3:
        causes.append(("QoS limit was hit",
                       f"{share['QoS limit']:.0%} of {op} time was spent waiting on a QoS limit.",
                       "Check the limits on the volumes below. Raise the limit or move the workload if the demand is real."))
    if big_io and (bw_x or 0) >= 2:
        where = f" It lines up with the {', '.join(windows)} window." if windows else ""
        causes.append(("Large-block bulk I/O, typical of backup or copy jobs",
                       f"Average I/O size was {peak['bytes_per_op'] / 1024:.0f} KiB and {op} bandwidth was "
                       f"{xfmt(bw_x)} the usual level.{where}",
                       "Stagger the jobs that overlap, cap backup proxy throughput, or move the job to snapshot-based backup so it reads from a snapshot copy."))
    if share["SAN (host and fabric)"] > 0.4:
        extra = ""
        if port_alerts:
            extra = " Open alert on the array: " + "; ".join(a["summary"] for a in port_alerts[:2]) + "."
        causes.append(("Time spent between host and array",
                       f"{share['SAN (host and fabric)']:.0%} of {op} latency was SAN time, so the array answered quickly but the path was slow.{extra}",
                       "Check the hosts listed below for path count and errors (multipath status, HBA or NIC counters), and the FC or iSCSI ports and SFPs on both ends."))
    if share["queue on the array"] > 0.4:
        causes.append(("I/O queued on the array",
                       f"{share['queue on the array']:.0%} of {op} latency was queue time with IOPS at "
                       f"{xfmt(iops_x)} the usual level." if iops_x else f"{share['queue on the array']:.0%} of {op} latency was queue time.",
                       "More work arrived than the array could start at once. Spread the busiest volumes over other arrays (Fusion placement recommendations help) or reschedule jobs."))
    if drill and drill.get("snapshots"):
        n = len(drill["snapshots"])
        causes.append(("Snapshots taken during the spike",
                       f"{n} protection group snapshot(s) were created in this window.",
                       "Snapshots are cheap on FlashArray, but a schedule that also kicks off replication or backup reads can add load. Check what runs right after them."))
    if not causes:
        causes.append(("Array service time went up",
                       f"Most of the time was array service time ({share['array service time']:.0%}). I/O size {peak['bytes_per_op'] / 1024:.0f} KiB.",
                       "Look at the volumes below to see which workload drove it. If it repeats, compare with the array's load in Pure1."))
    return {"components": comp, "share": share, "bw_x": bw_x, "iops_x": iops_x, "backup_windows": windows,
            "causes": [{"title": t, "detail": d, "action": a} for t, d, a in causes]}


def analyze(raw, fetch_drill=None):
    cfg = raw["config"]
    tz = ZoneInfo(cfg.get("timezone", "UTC"))
    th = cfg.get("thresholds", {})
    night = raw["night"]
    res = raw["resolution_ms"]
    out = {"arrays": {}, "events": []}
    for name, a in raw["arrays"].items():
        info = {"error": a.get("error"), "night_points": [], "baseline": {}, "threshold": {}, "events": []}
        out["arrays"][name] = info
        if a.get("error"):
            continue
        pts = a["points"]
        npts = [p for p in pts if night[0] <= p["time"] <= night[1]]
        info["night_points"] = npts
        min_iops = th.get("min_iops", 50)
        flagged = []
        for op in ("read", "write"):
            base, base_rows = baseline_for(pts, night, cfg, tz, op)
            info["baseline"][op] = base
            info["threshold"][op] = threshold(base, th)
            for p in npts:
                if iops(p) >= min_iops and p[f"usec_per_{op}_op"] > info["threshold"][op]:
                    flagged.append((p["time"], op, p[f"usec_per_{op}_op"] / info["threshold"][op], base_rows))
        # group flagged points into events (gap of at most one interval)
        flagged.sort(key=lambda f: f[0])
        groups = []
        for f in flagged:
            if groups and f[0] - groups[-1][-1][0] <= res:
                groups[-1].append(f)
            else:
                groups.append([f])
        for g in groups:
            worst = max(g, key=lambda f: f[2])
            op, base_rows = worst[1], worst[3]
            peak = next(p for p in npts if p["time"] == worst[0])
            start, end = g[0][0], g[-1][0]
            key = f"{start}-{end}"
            if key not in a["drill"] and fetch_drill:
                try:
                    a["drill"][key] = fetch_drill(name, start, end, op)
                except Exception as e:
                    a["drill"][key] = {"error": f"{type(e).__name__}: {e}"}
            drill = a["drill"].get(key)
            ev = {"array": name, "start": start, "end": end + res, "op": op, "peak": peak,
                  "peak_ms": peak[f"usec_per_{op}_op"] / 1000,
                  "baseline_ms": (info["baseline"][op]["median"] or 0) / 1000,
                  "analysis": explain(peak, op, base_rows, drill, a.get("alerts", []), cfg, tz, start, end),
                  "drill": drill}
            info["events"].append(ev)
            out["events"].append(ev)
    out["events"].sort(key=lambda e: -e["peak_ms"])
    return out


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------
CSS = """
:root{color-scheme:light;
--bg:#fff5e3;--card:#fffdf9;--fg:#2d2a27;--muted:#73716f;--faint:#9e9b98;--border:#e7e3dc;--grid:#ebe6de;--chip:#f3eee6;
--accent:#ff7023;--accent-d:#d55d1d;
--h0:#f1ebe2;--h1:#fde0c8;--h2:#fbc29b;--h3:#f89a62;--h4:#ef7430;--h5:#c9561c;--h6:#8f3a12;--idle:#e4ddd2;
--good:#0aac23;--warning:#fbb315;--serious:#f18a59;--critical:#dc3c3d;
--c-san:#bd673d;--c-queue:#ff7023;--c-service:#5a6359;--c-qos:#da4d72;--l-read:#5a6359;--l-write:#ff7023;
--radius:8px;--radius-sm:4px}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){color-scheme:dark;
--bg:#1c1a18;--card:#262320;--fg:#f3ede4;--muted:#b3aca3;--faint:#8a847d;--border:#3a3531;--grid:#36312d;--chip:#312d29;
--accent:#ff8a45;--accent-d:#ff8a45;
--h0:#33302c;--h1:#4d3324;--h2:#74401f;--h3:#a8501e;--h4:#db6a2a;--h5:#f39a5f;--h6:#fccba3;--idle:#2c2926;
--c-san:#d98a5f;--c-queue:#ff8a45;--c-service:#8fa596;--c-qos:#e26d8f;--l-read:#8fa596;--l-write:#ff8a45}}
:root[data-theme="dark"]{color-scheme:dark;
--bg:#1c1a18;--card:#262320;--fg:#f3ede4;--muted:#b3aca3;--faint:#8a847d;--border:#3a3531;--grid:#36312d;--chip:#312d29;
--accent:#ff8a45;--accent-d:#ff8a45;
--h0:#33302c;--h1:#4d3324;--h2:#74401f;--h3:#a8501e;--h4:#db6a2a;--h5:#f39a5f;--h6:#fccba3;--idle:#2c2926;
--c-san:#d98a5f;--c-queue:#ff8a45;--c-service:#8fa596;--c-qos:#e26d8f;--l-read:#8fa596;--l-write:#ff8a45}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 'PureSans','Familjen Grotesk','Inter',system-ui,-apple-system,sans-serif}
.wrap{max-width:1180px;margin:0 auto;padding:24px 16px 48px}
header{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:flex-end;gap:12px;margin-bottom:16px}
h1{font-size:24px;margin:0;font-weight:600;letter-spacing:-.01em}
h2{font-size:16px;margin:0;font-weight:600}
h3{font-size:14px;margin:0 0 4px;font-weight:600}
.meta{color:var(--muted);font-size:12.5px}
.sub{color:var(--muted);font-size:12.5px;margin:2px 0 12px}
.pill{display:inline-flex;align-items:center;gap:6px;padding:3px 10px;border-radius:var(--radius-sm);font-size:12px;font-weight:600;background:var(--chip);color:var(--fg)}
.pill i{width:8px;height:8px;border-radius:50%;display:inline-block}
.sim{background:var(--fg);color:var(--bg)}
#live.stale{outline:1px solid var(--critical)}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin-bottom:16px}
.kpi,.card{background:var(--card);border:1px solid var(--border);border-radius:var(--radius)}
.kpi{padding:12px 14px}
.kpi .v{font-size:26px;font-weight:600;line-height:1.15;font-variant-numeric:tabular-nums}
.kpi .v small{font-size:14px;font-weight:500;color:var(--muted)}
.kpi .l{font-size:12.5px;color:var(--muted)}
.kpi.alert{border-left:3px solid var(--accent)}
.card{padding:14px 16px;margin-bottom:16px;min-width:0}
.card-head{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:baseline;gap:8px}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,520px),1fr));gap:16px;align-items:start}
.grid2>.card{margin-bottom:0}
.stack{display:grid;gap:16px;margin-bottom:16px}
svg{display:block;width:100%;height:auto}
svg text{fill:var(--muted);font-size:10px;font-family:inherit}
svg .lbl{fill:var(--fg);font-size:11px}
svg .lbl-b{fill:var(--fg);font-size:11px;font-weight:600}
.h0{fill:var(--h0)}.h1{fill:var(--h1)}.h2{fill:var(--h2)}.h3{fill:var(--h3)}.h4{fill:var(--h4)}.h5{fill:var(--h5)}.h6{fill:var(--h6)}
.idle{fill:url(#idle)}
.flag{fill:none;stroke:var(--fg);stroke-width:2}
.win{fill:var(--accent);opacity:.55}
.gl{stroke:var(--grid)}
.cell:hover{stroke:var(--fg);stroke-width:1.5}
.legend{display:flex;flex-wrap:wrap;align-items:center;gap:4px 14px;font-size:11.5px;color:var(--muted);margin-top:8px}
.ramp{display:inline-flex;align-items:center;gap:2px}
.ramp span{display:inline-flex;flex-direction:column;align-items:center;gap:2px}
.ramp b{display:block;width:30px;height:10px;border-radius:2px}
.sw{display:inline-block;width:12px;height:10px;border-radius:2px;margin-right:4px;vertical-align:-1px}
.sw.idle{background:repeating-linear-gradient(135deg,var(--idle) 0 2px,var(--card) 2px 4px)}
.sw.flagged{border:2px solid var(--fg)}
.event{border-left:3px solid var(--accent)}
.event-body{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,360px),1fr));gap:16px;margin-top:10px}
.event-body.drill{grid-template-columns:repeat(auto-fit,minmax(min(100%,460px),1fr))}
.cause{margin:8px 0 0;padding:8px 10px;background:var(--chip);border-radius:var(--radius-sm)}
.cause b{display:block}
.cause .act{margin-top:3px;color:var(--muted)}
.bar{display:flex;gap:2px;height:10px;margin:6px 0 4px}
.bar span{display:block;height:100%;border-radius:2px}
table{width:100%;border-collapse:collapse;font-size:12.5px}
th{text-align:left;color:var(--muted);font-weight:500;border-bottom:1px solid var(--border);padding:4px 6px;white-space:nowrap}
td{border-bottom:1px solid var(--grid);padding:4px 6px;font-variant-numeric:tabular-nums;vertical-align:middle}
.scroll{overflow-x:auto}
.st{display:inline-flex;align-items:center;gap:5px;white-space:nowrap;font-size:12px}
.st i{font-style:normal;display:inline-flex;align-items:center;justify-content:center;width:16px;height:16px;border-radius:50%;font-size:10px;font-weight:700;color:#fff}
.st.good i{background:var(--good)}.st.warning i{background:var(--warning);color:#0b0b0b}.st.serious i{background:var(--serious);color:#0b0b0b}.st.critical i{background:var(--critical)}
.st.none{color:var(--faint)}
.meter{display:flex;align-items:center;gap:8px;min-width:140px}
.meter .track{flex:1;height:8px;background:var(--chip);border-radius:4px;overflow:hidden}
.meter .fill{height:100%;background:var(--accent);border-radius:4px}
.meter .fill.hot{background:var(--critical)}
details{margin-top:8px}
summary{cursor:pointer;color:var(--muted);font-size:12px}
.err{color:var(--critical)}
.note{color:var(--muted);font-size:12px;margin-top:24px;border-top:1px solid var(--border);padding-top:12px}
.brand{display:flex;align-items:center;gap:12px}
.logo{height:36px;width:auto;max-width:180px;object-fit:contain}
.org{font-size:12.5px;color:var(--muted);font-weight:600;letter-spacing:.02em}
.tip{position:fixed;z-index:9;pointer-events:none;background:var(--fg);color:var(--bg);padding:6px 8px;border-radius:var(--radius-sm);font-size:12px;line-height:1.35;max-width:260px;display:none;white-space:pre-line}
@media (forced-colors:active){.cell{stroke:CanvasText}}
"""

COMP = [("SAN (host and fabric)", "san", "--c-san"), ("queue on the array", "queue", "--c-queue"),
        ("array service time", "service", "--c-service"), ("QoS limit", "qos", "--c-qos")]

RATIO_BINS = [1.25, 1.5, 2, 3, 5, 10]
RATIO_LABELS = ["usual", "1.25×", "1.5×", "2×", "3×", "5×", "10×+"]
MS_BINS = [0.25, 0.5, 1, 2, 5, 10]
MS_LABELS = ["<0.25", "0.25", "0.5", "1", "2", "5", "10+"]

PATH_STATUS = {
    "healthy": ("good", "✓", "Redundant"),
    "unhealthy": ("warning", "≈", "Uneven"),
    "critical": ("critical", "✕", "No redundancy"),
}

TIP_JS = """
<script>
(function(){
  var t=document.createElement('div');t.className='tip';document.body.appendChild(t);
  function show(e){var el=e.target.closest('[data-tip]');if(!el){t.style.display='none';return;}
    t.textContent=el.getAttribute('data-tip');t.style.display='block';
    var x=e.clientX+14,y=e.clientY+14,w=t.offsetWidth,h=t.offsetHeight;
    if(x+w>innerWidth-8)x=e.clientX-w-14; if(y+h>innerHeight-8)y=e.clientY-h-14;
    t.style.left=x+'px';t.style.top=y+'px';}
  document.addEventListener('mousemove',show);
  document.addEventListener('mouseleave',function(){t.style.display='none';});
})();
</script>
"""


def esc(s):
    return html.escape(str(s))


def fmt_bw(b):
    for unit in ("B/s", "KB/s", "MB/s", "GB/s"):
        if b < 1000:
            return f"{b:.0f} {unit}"
        b /= 1000
    return f"{b:.1f} TB/s"


def fmt_lat(us):
    return f"{us / 1000:.2f} ms" if us < 10_000 else f"{us / 1000:.1f} ms"


def bin_of(v, edges):
    for i, e in enumerate(edges):
        if v < e:
            return i
    return len(edges)


def path_label(status, details):
    cls, icon, label = PATH_STATUS.get(status, ("critical", "✕", "No redundancy"))
    d = (details or "").lower()
    if "single" in d:
        label = "One controller"
    elif d in ("none", ""):
        label = "No paths" if status == "critical" else label
    return cls, icon, label


def ramp_legend(labels, unit, extra=""):
    sw = "".join(f"<span><b style='background:var(--h{i})'></b>{esc(l)}</span>" for i, l in enumerate(labels))
    return (f"<div class='legend'><span class='ramp' aria-label='color scale'>{sw}</span><span>{esc(unit)}</span>"
            f"<span><span class='sw idle'></span>idle</span><span><span class='sw flagged'></span>flagged spike</span>{extra}</div>")


def heat_svg(rows, cols, tz, res, label_w=110, rh=28, top=26, windows=None, flagged=None, scale="ratio", bold_last=False, target=1000, max_cw=34, min_cw=12):
    """rows: [(label, [cell or None])]; cell: dict(t, v, iops, idle, tip). cols: list of slot times (ms).
    Cell width is chosen so the drawing sits near its natural size and text stays readable."""
    n = len(cols)
    cw = max(min_cw, min(max_cw, (target - label_w) // max(n, 1)))
    W = label_w + n * cw + 4
    H = top + len(rows) * rh + 4
    s = [f'<div class="scroll"><svg viewBox="0 0 {W} {H}" style="max-width:{W}px;min-width:{min(W, 560)}px" role="img" aria-label="heat map">']
    for i, t in enumerate(cols):
        lt = dt.datetime.fromtimestamp(t / 1000, tz)
        if lt.minute == 0 and lt.hour % 2 == 0:
            s.append(f'<text x="{label_w + i * cw:.1f}" y="12">{lt:%H:%M}</text>')
    for w in windows or []:
        idx = [i for i, t in enumerate(cols) if in_daily_window(t, tz, w["start"], w["end"])]
        if idx:
            x0, x1 = label_w + min(idx) * cw, label_w + (max(idx) + 1) * cw
            s.append(f'<rect class="win" x="{x0}" y="17" width="{x1 - x0 - 2}" height="4" rx="2" data-tip="{esc(w["name"])}: {esc(w["start"])} to {esc(w["end"])}"/>')
    for r, (label, cells) in enumerate(rows):
        y = top + r * rh
        cls = "lbl-b" if bold_last and r == len(rows) - 1 else "lbl"
        s.append(f'<text class="{cls}" x="0" y="{y + rh / 2 + 4:.1f}">{esc(label)}</text>')
        for i, c in enumerate(cells):
            x = label_w + i * cw
            if c is None:
                continue
            if c["idle"]:
                klass = "idle"
            else:
                klass = f"h{bin_of(c['v'], RATIO_BINS if scale == 'ratio' else MS_BINS)}"
            s.append(f'<rect class="cell {klass}" x="{x}" y="{y}" width="{cw - 2}" height="{rh - 2}" rx="2" data-tip="{esc(c["tip"])}"/>')
            if flagged and (label, c["t"]) in flagged:
                s.append(f'<rect class="flag" x="{x + 1}" y="{y + 1}" width="{cw - 4}" height="{rh - 4}" rx="2" pointer-events="none"/>')
    s.append("</svg></div>")
    return "".join(s)


def heat_table(rows, cols, tz, fmt):
    head = "".join(f"<th>{dt.datetime.fromtimestamp(t / 1000, tz):%H:%M}</th>" for t in cols)
    body = ""
    for label, cells in rows:
        body += f"<tr><th>{esc(label)}</th>" + "".join(
            "<td></td>" if c is None else f"<td>{'idle' if c['idle'] else esc(fmt(c))}</td>" for c in cells) + "</tr>"
    return f"<details><summary>Show as table</summary><div class='scroll'><table><tr><th></th>{head}</tr>{body}</table></div></details>"


def line_svg(points, night, tz, thr, events, res):
    W, H, L, R, T, B = 560, 150, 40, 8, 8, 22
    pts = [p for p in points if night[0] <= p["time"] <= night[1]]
    if not pts:
        return ""
    ymax = max([max(p["usec_per_read_op"], p["usec_per_write_op"]) for p in pts] + [thr]) / 1000 * 1.15
    ymax = max(ymax, 0.5)
    step = next(s for s in (0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 50, 100) if ymax / s <= 4)
    X = lambda t: L + (t - night[0]) / (night[1] - night[0]) * (W - L - R)
    Y = lambda v: T + (1 - v / ymax) * (H - T - B)
    s = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="latency over the night">']
    for ev in events:
        s.append(f'<rect x="{X(ev["start"]):.1f}" y="{T}" width="{max(X(ev["end"]) - X(ev["start"]), 3):.1f}" height="{H - T - B}" fill="var(--accent)" opacity=".12"/>')
    v = 0.0
    while v <= ymax + 1e-9:
        s.append(f'<line class="gl" x1="{L}" x2="{W - R}" y1="{Y(v):.1f}" y2="{Y(v):.1f}"/><text x="{L - 5}" y="{Y(v) + 3:.1f}" text-anchor="end">{v:g} ms</text>')
        v += step
    t = night[0] + (-night[0]) % 7_200_000
    while t <= night[1]:
        s.append(f'<text x="{X(t):.1f}" y="{H - 6}" text-anchor="middle">{dt.datetime.fromtimestamp(t / 1000, tz):%H:%M}</text>')
        t += 7_200_000
    if thr / 1000 <= ymax:
        s.append(f'<line x1="{L}" x2="{W - R}" y1="{Y(thr / 1000):.1f}" y2="{Y(thr / 1000):.1f}" stroke="var(--muted)" stroke-dasharray="3 4"/>')
    for op, var in (("read", "--l-read"), ("write", "--l-write")):
        d = " ".join(f"{'M' if i == 0 else 'L'}{X(p['time']):.1f},{Y(p[f'usec_per_{op}_op'] / 1000):.1f}" for i, p in enumerate(pts))
        s.append(f'<path d="{d}" fill="none" stroke="var({var})" stroke-width="2" stroke-linejoin="round"/>')
    s.append("</svg>")
    return "".join(s) + ("<div class='legend'><span><span class='sw' style='background:var(--l-read)'></span>read</span>"
                         "<span><span class='sw' style='background:var(--l-write)'></span>write</span><span>dashed: spike threshold</span></div>")


def comp_bar(share):
    segs = "".join(f'<span style="flex:{share[k]:.4f};background:var({v})" data-tip="{esc(k)}: {share[k]:.0%}"></span>'
                   for k, _, v in COMP if share.get(k, 0) > 0)
    legend = "".join(f'<span><span class="sw" style="background:var({v})"></span>{esc(k)} {share.get(k, 0):.0%}</span>' for k, _, v in COMP)
    return f'<div class="bar">{segs}</div><div class="legend" style="margin-top:2px">{legend}</div>'


def io_table(rows, op, title):
    lat, bw = f"usec_per_{op}_op", f"{op}_bytes_per_sec"
    rows = [r for r in rows if r.get(lat) or r.get(bw)][:5]
    if not rows:
        return ""
    body = "".join(f"<tr><td>{esc(r['name'])}</td><td>{fmt_lat(r[lat])}</td><td>{fmt_lat(r.get(f'san_usec_per_{op}_op', 0))}</td>"
                   f"<td>{fmt_bw(r[bw])}</td><td>{r.get('bytes_per_op', 0) / 1024:.0f} KiB</td></tr>" for r in rows)
    return (f"<div><h3>{esc(title)}</h3><div class='scroll'><table><tr><th>Name</th><th>{op} latency</th><th>SAN part</th>"
            f"<th>{op} bandwidth</th><th>I/O size</th></tr>{body}</table></div></div>")


LIVE_JS = """
<script>
(function(){
  var gen = %d, every = %s, el = document.getElementById('live');
  try { var y = sessionStorage.getItem('mr-scroll'); if (y) { window.scrollTo(0, +y); sessionStorage.removeItem('mr-scroll'); } } catch (e) {}
  function ago(){ var m = Math.round((Date.now() - gen) / 60000);
    el.textContent = 'Live · updated ' + (m < 1 ? 'just now' : m + ' min ago') + ' · refreshes every ' + every + ' min'; }
  function poll(){
    fetch('api/status', {cache: 'no-store'}).then(function(r){ return r.json(); }).then(function(s){
      el.classList.remove('stale');
      if (s.generated && s.generated !== gen) {
        try { sessionStorage.setItem('mr-scroll', String(window.scrollY)); } catch (e) {}
        location.reload();
        return;
      }
      ago();
    }).catch(function(){ el.classList.add('stale'); el.textContent = 'Live · cannot reach the report service'; });
  }
  ago(); setInterval(poll, 30000); setInterval(ago, 15000);
})();
</script>
"""


def fmt_cell(v, col, row):
    f = col.get("format", "text")
    if v is None:
        return "", ""
    level = ""
    if f == "pct" and col.get("of"):
        base = row.get(col["of"]) or 0
        v = (v / base * 100) if base else 0
    w = col.get("warn")
    if isinstance(w, dict) and isinstance(v, (int, float)):
        if "above" in w and v > w["above"] or "below" in w and v < w["below"]:
            level = "warn"
    if f == "bytes":
        x = float(v)
        for u in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
            if x < 1024 or u == "PiB":
                return (f"{x:.0f} {u}" if u == "B" else f"{x:.1f} {u}"), level
            x /= 1024
    if f == "pct":
        return f"{v:.1f}%", level
    if f == "ratio":
        return f"{v:.1f}:1", level
    if f == "ms":
        return f"{v / 1000:.2f} ms", level
    if f == "number":
        return f"{v:,.0f}" if float(v).is_integer() else f"{v:,.2f}", level
    if f == "date":
        return dt.datetime.fromtimestamp(v / 1000, dt.timezone.utc).strftime("%Y-%m-%d"), level
    if f == "status":
        good = [str(x).lower() for x in col.get("good", ["healthy", "ok", "redundant"])]
        return str(v), ("" if str(v).lower() in good else "warn")
    if isinstance(v, list):
        v = ", ".join(map(str, v))
    return str(v), level


def wlat(p):
    """IOPS-weighted latency of one interval, in microseconds."""
    n = iops(p)
    return (p["reads_per_sec"] * p["usec_per_read_op"] + p["writes_per_sec"] * p["usec_per_write_op"]) / n if n else 0


def build_grids(name, a, info, raw, cfg, tz):
    """Fleet row (ratio to usual) and night-over-night rows (ms) for one array."""
    th = cfg.get("thresholds", {})
    min_iops = th.get("min_iops", 50)
    night, res = raw["night"], raw["resolution_ms"]
    day = 86_400_000
    by_t = {p["time"]: p for p in a["points"]}
    s0 = night[0] - night[0] % res
    offs = list(range(0, int(night[1] - s0), res))
    info["cols"] = [s0 + o for o in offs]
    n_nights = int(cfg.get("lookback_days", 7))
    prior = [by_t[s0 - k * day + o] for k in range(1, n_nights + 1) for o in offs
             if (s0 - k * day + o) in by_t and iops(by_t[s0 - k * day + o]) >= min_iops]
    base = statistics.median([wlat(p) for p in prior]) if len(prior) >= 6 else None
    info["base_w"] = base

    def tip(p, extra=""):
        lt = dt.datetime.fromtimestamp(p["time"] / 1000, tz)
        return (f"{name}  {lt:%a %b %d %H:%M}\n"
                f"latency {fmt_lat(wlat(p))} (read {fmt_lat(p['usec_per_read_op'])}, write {fmt_lat(p['usec_per_write_op'])})\n"
                f"{iops(p):,.0f} IOPS · {fmt_bw(p['read_bytes_per_sec'] + p['write_bytes_per_sec'])}{extra}")

    row = []
    for o in offs:
        p = by_t.get(s0 + o)
        if p is None:
            row.append(None)
            continue
        idle = iops(p) < min_iops
        ratio = wlat(p) / base if base else 1.0
        extra = "" if idle else (f"\n{ratio:.1f}× usual ({fmt_lat(base)})" if base else "\nno baseline yet")
        row.append({"t": p["time"], "v": ratio, "idle": idle, "tip": tip(p, extra if not idle else "\nidle")})
    info["fleet_row"] = row

    nights = []
    for k in range(n_nights - 1, -1, -1):
        cells, any_data = [], False
        for o in offs:
            p = by_t.get(s0 - k * day + o)
            if p is None:
                cells.append(None)
                continue
            any_data = True
            idle = iops(p) < min_iops
            cells.append({"t": p["time"], "v": wlat(p) / 1000, "idle": idle, "tip": tip(p, "\nidle" if idle else "")})
        if any_data:
            label = dt.datetime.fromtimestamp((s0 - k * day) / 1000, tz).strftime("%a %b %d")
            nights.append((label, cells))
    info["night_rows"] = nights
    info["active"] = any(c and not c["idle"] for _, cells in nights for c in cells)

    # Does each event repeat at the same clock time on earlier nights?
    for ev in info["events"]:
        key = f"usec_per_{ev['op']}_op"
        thr = info["threshold"][ev["op"]]
        o0, o1 = ev["start"] - s0, ev["end"] - s0
        hits = total = 0
        for k in range(1, n_nights + 1):
            span = [by_t.get(s0 - k * day + o) for o in range(o0, o1, res)]
            span = [p for p in span if p]
            if not span:
                continue
            total += 1
            if any(iops(p) >= min_iops and p[key] > thr for p in span):
                hits += 1
        ev["recurs"] = (hits, total)


def fmt_ms_cell(c):
    return f"{c['v']:.2f}"


HEX = __import__("re").compile(r"^#[0-9a-fA-F]{3,8}$")
VAR = __import__("re").compile(r"^--[a-z0-9-]{1,32}$")


def branding_css(b):
    """Optional colors from the config. Only hex values and simple --names are accepted."""
    def block(colors):
        return ";".join(f"{k}:{v}" for k, v in (colors or {}).items() if VAR.match(str(k)) and HEX.match(str(v)))
    light, dark = {}, {}
    if b.get("heat") == "blue":  # one-hue sequential ramp, for brands where orange clashes
        light.update(zip([f"--h{i}" for i in range(7)], ["#eceff3", "#cce3fd", "#9dc8f7", "#6aabf1", "#338ced", "#1b64be", "#0e3d7e"]))
        dark.update(zip([f"--h{i}" for i in range(7)], ["#2a2d31", "#10335f", "#164a8a", "#1f63b4", "#338ced", "#6aabf1", "#b6d5f8"]))
    light.update(b.get("colors") or {})
    dark.update(b.get("colors_dark") or {})
    if b.get("accent") and HEX.match(str(b["accent"])):
        light.setdefault("--accent", b["accent"]); light.setdefault("--accent-d", b["accent"])
        dark.setdefault("--accent", b.get("accent_dark", b["accent"])); dark.setdefault("--accent-d", b.get("accent_dark", b["accent"]))
    out = ""
    if block(light):
        out += f":root{{{block(light)}}}"
    if block(dark):
        out += f"@media (prefers-color-scheme:dark){{:root:not([data-theme='light']){{{block(dark)}}}}}:root[data-theme='dark']{{{block(dark)}}}"
    return out


def branding_logo(b, cfg_dir=None):
    """Embed a local logo so the page stays one self-contained file; allow an https URL too."""
    src = b.get("logo")
    if not src:
        return ""
    if str(src).startswith("https://"):
        url = src
    else:
        import base64
        import mimetypes
        path = os.path.expanduser(str(src))
        if cfg_dir and not os.path.isabs(path):
            path = os.path.join(cfg_dir, path)
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            return ""
        mime = mimetypes.guess_type(path)[0] or "image/png"
        url = f"data:{mime};base64,{base64.b64encode(data).decode()}"
    return f"<img class='logo' src='{esc(url)}' alt='{esc(b.get('org', 'logo'))}'>"


def kpi(value, label, alert=False):
    return f"<div class='kpi{' alert' if alert else ''}'><div class='v'>{value}</div><div class='l'>{label}</div></div>"


def status_chip(cls, icon, label):
    return f"<span class='st {cls}'><i aria-hidden='true'>{icon}</i>{esc(label)}</span>"


def paths_card(raw, ok_arrays, limit=12):
    hosts = {}
    for n in ok_arrays:
        for h in raw["arrays"][n].get("paths") or []:
            if h.get("is_local") is False:
                continue
            hosts.setdefault(h["name"], {})[n] = h
    if not hosts:
        return "", 0, 0
    def sev(h):
        if h["status"] == "healthy":
            return 0
        if "single" in (h.get("details") or "").lower():
            return 3
        return 2 if h["status"] == "unhealthy" else 1
    rows = sorted(hosts.items(), key=lambda kv: (-max(sev(h) for h in kv[1].values()), -sum(sev(h) > 0 for h in kv[1].values()), kv[0]))
    bad = [(k, v) for k, v in rows if any(h["status"] != "healthy" for h in v.values())]
    good = len(rows) - len(bad)
    head = "".join(f"<th>{esc(n)}</th>" for n in ok_arrays)
    body = ""
    for name, per in bad[:limit]:
        cells = ""
        for n in ok_arrays:
            h = per.get(n)
            if not h:
                cells += "<td><span class='st none'>·</span></td>"
                continue
            cls, icon, label = path_label(h["status"], h.get("details"))
            tipx = (f"{name} on {n}\n{h.get('details') or label} · {h.get('connection_count', 0)} volume(s)"
                    + (f"\nhost group {h['host_group']}" if h.get("host_group") else ""))
            cells += f"<td data-tip='{esc(tipx)}'>{status_chip(cls, icon, label)}</td>"
        body += f"<tr><td>{esc(name)}</td>{cells}</tr>"
    more = ""
    if len(bad) > limit:
        more = f"<div class='meta' style='margin-top:6px'>Showing {limit} of {len(bad)} hosts without redundant paths.</div>"
    legend = ("<div class='legend'>" + status_chip("good", "✓", "Redundant: same paths to both controllers")
              + status_chip("warning", "≈", "Uneven: more paths to one controller")
              + status_chip("critical", "✕", "One controller, or no live paths (host may be off)") + "<span>· not connected</span></div>")
    table = (f"<div class='scroll'><table><tr><th>Host</th>{head}</tr>{body}</table></div>{more}" if bad
             else "<p>Every connected host has redundant paths on every array.</p>")
    card = (f"<div class='card'><div class='card-head'><h2>Host paths across the fleet</h2>"
            f"<span class='meta'>{len(bad)} at risk · {good} redundant everywhere</span></div>"
            f"<div class='sub'>Connected hosts that an array doesn't see on both controllers, every array in one grid. "
            f"These are the hosts that drop during a controller reboot or a non-disruptive upgrade.</div>{table}{legend}</div>")
    return card, len(bad), len(rows)


def render_sections(raw, cfg):
    cards = []
    ok = [(n, a) for n, a in raw["arrays"].items() if not a.get("error")]
    for sec in cfg.get("sections", []):
        title = sec["title"]
        head = "".join(f"<th>{esc(c.get('label', c['field']))}</th>" for c in sec["columns"])
        body, shown, total, errs = [], 0, 0, []
        for n, a in ok:
            d = (a.get("sections") or {}).get(title)
            if d is None:
                continue
            if d.get("error"):
                errs.append(f"{n}: {d['error']}")
                continue
            total += d["total"]
            for r in d["rows"]:
                cells = []
                for c in sec["columns"]:
                    v = r.get(c["field"])
                    if c.get("bar") and c.get("format") == "pct" and v is not None:
                        base = r.get(c.get("of")) if c.get("of") else None
                        pct = (v / base * 100) if base else float(v)
                        hot = isinstance(c.get("warn"), dict) and pct > c["warn"].get("above", 101)
                        cells.append(f"<td><div class='meter' data-tip='{pct:.1f}% used'><div class='track'><div class='fill{' hot' if hot else ''}' "
                                     f"style='width:{min(pct, 100):.1f}%'></div></div><span>{pct:.0f}%</span></div></td>")
                        continue
                    text, level = fmt_cell(v, c, r)
                    if level == "warn" and c.get("format") == "status":
                        cells.append(f"<td>{status_chip('critical', '!', text)}</td>")
                    elif level == "warn":
                        cells.append(f"<td>{status_chip('serious', '!', text)}</td>")
                    else:
                        cells.append(f"<td>{esc(text)}</td>")
                body.append(f"<tr><td>{esc(n)}</td>{''.join(cells)}</tr>")
                shown += 1
        out = [f"<div class='card'><div class='card-head'><h2>{esc(title)}</h2>"
               f"{f'<span class=meta>{total} found</span>' if total > 1 else ''}</div>"]
        if sec.get("description"):
            out.append(f"<div class='sub'>{esc(sec['description'])}</div>")
        if body:
            out.append(f"<div class='scroll'><table><tr><th>Array</th>{head}</tr>{''.join(body)}</table></div>")
            if total > shown:
                out.append(f"<div class='meta' style='margin-top:6px'>Showing {shown} of {total}. Raise \"limit\" in the config to see more.</div>")
        elif not errs:
            out.append(f"<p>{esc(sec.get('empty', 'Nothing to show.'))}</p>")
        for e in errs:
            out.append(f"<p class='err'>Could not read this section on {esc(e)}</p>")
        out.append("</div>")
        cards.append("".join(out))
    return cards


def render(raw, res_an, banner=None, refresh=None):
    """refresh: None, {"kind": "meta", "minutes": N} for a file that reloads itself,
    or {"kind": "live", "minutes": N} for pages served by --serve."""
    cfg = raw["config"]
    tz = ZoneInfo(cfg.get("timezone", "UTC"))
    night, res = raw["night"], raw["resolution_ms"]
    arrays, events = res_an["arrays"], res_an["events"]
    rolling = str(raw.get("mode", "")).startswith("rolling")
    ok = [n for n, a in arrays.items() if not a["error"]]
    for n in ok:
        build_grids(n, raw["arrays"][n], arrays[n], raw, cfg, tz)
    span_word = "in this window" if rolling else "overnight"
    alerts = [(n, x) for n in ok for x in raw["arrays"][n].get("alerts", [])]
    crit = [x for x in alerts if x[1].get("severity") == "critical"]
    worst = None
    for n in ok:
        for c in arrays[n].get("fleet_row", []):
            if c and not c["idle"] and arrays[n]["base_w"] and (not worst or c["v"] > worst[0]):
                worst = (c["v"], n, c["t"])
    paths_html, at_risk, n_hosts = paths_card(raw, ok)
    recurring = [e for e in events if e.get("recurs", (0, 0))[0] >= 2]

    meta_refresh = f"<meta http-equiv='refresh' content='{int(refresh['minutes'] * 60)}'>" if refresh and refresh["kind"] == "meta" else ""
    brand = cfg.get("branding") or {}
    title = brand.get("title") or ("Storage latency" if rolling else "Morning storage report")
    h = [f"<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>{meta_refresh}"
         f"<title>{esc(brand.get('title') or ('Storage Latency Live' if rolling else 'Morning Storage Report'))}</title><style>{CSS}{branding_css(brand)}</style></head><body>"
         "<svg width='0' height='0' style='position:absolute' aria-hidden='true'><defs><pattern id='idle' width='4' height='4' patternUnits='userSpaceOnUse' patternTransform='rotate(45)'>"
         "<rect width='4' height='4' fill='var(--card)'/><rect width='2' height='4' fill='var(--idle)'/></pattern></defs></svg><div class='wrap'>"]
    if banner:
        h.append(f"<p><span class='pill sim'>{esc(banner)}</span></p>")
    status = (f"<span class='pill'><i style='background:var(--good)'></i>Quiet {'window' if rolling else 'night'}</span>" if not events else
              f"<span class='pill'><i style='background:var(--{'critical' if any(e['peak_ms'] >= 5 for e in events) else 'serious'})'></i>"
              f"{len(events)} latency event{'s' if len(events) != 1 else ''}</span>")
    live = "<span id='live' class='pill'>Live</span> " if refresh and refresh["kind"] == "live" else ""
    span = "Last" if rolling else "Night of"
    logo = raw.get("logo_html", "")
    org = f"<div class='org'>{esc(brand['org'])}</div>" if brand.get("org") else ""
    h.append(f"<header><div class='brand'>{logo}<div>{org}<h1>{esc(title)}</h1><div class='meta'>{span} {fmt_time(night[0], tz, True)} to {fmt_time(night[1], tz, True)} "
             f"({esc(cfg.get('timezone', 'UTC'))}) · {len(ok)} of {len(arrays)} arrays read · generated "
             f"{dt.datetime.fromtimestamp(raw['generated'] / 1000, tz):%Y-%m-%d %H:%M}</div></div></div><div>{live}{status}</div></header>")

    # KPI row
    h.append("<div class='kpis'>")
    rec_txt = f" · {len(recurring)} recurring" if recurring else ""
    h.append(kpi(f"{len(events)}", f"latency events {span_word}{rec_txt}", alert=bool(events)))
    if worst:
        h.append(kpi(f"{worst[0]:.1f}<small>× usual</small>", f"worst half hour · {esc(worst[1])} at {fmt_time(worst[2], tz)}", alert=worst[0] >= 2))
    else:
        h.append(kpi("–", "worst against usual · not enough history yet"))
    if n_hosts:
        h.append(kpi(f"{at_risk}<small> / {n_hosts}</small>", "connected hosts without redundant paths", alert=at_risk > 0))
    h.append(kpi(f"{len(crit)}", f"open critical alerts · {len(alerts)} open in total", alert=bool(crit)))
    h.append("</div>")

    # Fleet heat map
    cols = next((arrays[n]["cols"] for n in ok if arrays[n].get("cols")), [])
    flagged = {(e["array"], t) for e in events for t in range(e["start"], e["end"], res)}
    frows = [(n, arrays[n]["fleet_row"]) for n in ok]
    if cols:
        h.append("<div class='card'><div class='card-head'><h2>Fleet heat map · latency against usual</h2>"
                 f"<span class='meta'>{'last ' + str(round((night[1] - night[0]) / 3_600_000)) + ' hours' if rolling else 'last night'}, {res // 60000}-minute cells</span></div>"
                 "<div class='sub'>Each cell is colored by how far latency sat from that array's usual level for the same hours on previous nights. "
                 "Hover a cell for the numbers. The bar above the grid marks your backup windows.</div>")
        h.append(heat_svg(frows, cols, tz, res, windows=cfg.get("backup_windows"), flagged=flagged, scale="ratio"))
        h.append(ramp_legend(RATIO_LABELS, "× the array's usual latency",
                             "<span><span class='sw' style='background:var(--accent);opacity:.55;height:4px'></span>backup window</span>"))
        h.append(heat_table(frows, cols, tz, lambda c: f"{c['v']:.1f}×"))
        h.append("</div>")

    # Events
    if events:
        h.append("<div class='stack'>")
        for ev in events:
            an = ev["analysis"]
            hits, tot = ev.get("recurs", (0, 0))
            rec = (f"<span class='pill'><i style='background:var(--serious)'></i>Also on {hits} of the previous {tot} nights</span>" if hits >= 1
                   else (f"<span class='pill'><i style='background:var(--good)'></i>First time in {tot} nights</span>" if tot else ""))
            h.append(f"<div class='card event'><div class='card-head'><h2>{esc(ev['array'])}: {ev['op']} latency {ev['peak_ms']:.2f} ms at peak "
                     f"<span class='meta'>(usual {ev['baseline_ms']:.2f} ms)</span></h2>{rec}</div>"
                     f"<div class='meta'>{fmt_time(ev['start'], tz, True)} to {fmt_time(ev['end'], tz)}"
                     f"{' · backup window: ' + esc(', '.join(an['backup_windows'])) if an['backup_windows'] else ''}"
                     f" · {iops(ev['peak']):,.0f} IOPS · {fmt_bw(ev['peak']['read_bytes_per_sec'] + ev['peak']['write_bytes_per_sec'])}"
                     f" · {ev['peak']['bytes_per_op'] / 1024:.0f} KiB average I/O</div><div class='event-body'><div>")
            h.append("<div class='meta'>Where the time went at the peak</div>" + comp_bar(an["share"]))
            for c in an["causes"]:
                h.append(f"<div class='cause'><b>{esc(c['title'])}</b>{esc(c['detail'])}<div class='act'>Next step: {esc(c['action'])}</div></div>")
            h.append("</div><div>")
            info = arrays[ev["array"]]
            h.append(line_svg(raw["arrays"][ev["array"]]["points"], night, tz, info["threshold"][ev["op"]],
                              [e for e in events if e["array"] == ev["array"]], res))
            h.append("</div></div>")
            d = ev.get("drill") or {}
            if d.get("error"):
                h.append(f"<p class='err'>Drill-down failed: {esc(d['error'])}</p>")
            elif d:
                h.append("<div class='event-body drill'>" + io_table(d.get("volumes_by_latency", []), ev["op"], "Slowest volumes")
                         + io_table(d.get("volumes_by_bandwidth", []), ev["op"], "Busiest volumes")
                         + io_table(d.get("hosts", []), ev["op"], "Hosts with the most SAN time") + "</div>")
            h.append("</div>")
        h.append("</div>")
    else:
        th = cfg.get("thresholds", {})
        h.append(f"<div class='card'><h2>No latency spikes {span_word}</h2><div class='sub' style='margin-bottom:0'>A spike means latency above the larger of "
                 f"{th.get('floor_ms', 1.0):g} ms, {th.get('ratio', 2.0):g}× the usual level, or well outside the usual spread, "
                 f"while the array was doing at least {th.get('min_iops', 50)} IOPS.</div></div>")

    # Night over night
    active = [n for n in ok if arrays[n].get("active")]
    idle_all = [n for n in ok if not arrays[n].get("active")]
    if active:
        h.append("<div class='card'><div class='card-head'><h2>Night over night</h2>"
                 f"<span class='meta'>same hours, last {max(len(arrays[n]['night_rows']) for n in active)} nights, in ms</span></div>"
                 "<div class='sub'>Latency for the same hours on each night. A spike that lines up night after night is a schedule, not an accident, "
                 "and because it repeats it also raises the usual level, so look here rather than at the ratio alone.</div>"
                 "<div class='grid2' style='gap:20px'>")
        for n in active:
            rows = arrays[n]["night_rows"]
            nf = {(rows[-1][0], t) for (a, t) in flagged if a == n} if rows else set()
            h.append(f"<div><h3>{esc(n)}</h3>{heat_svg(rows, cols, tz, res, label_w=78, rh=20, flagged=nf, scale='ms', bold_last=True, windows=cfg.get('backup_windows'), target=500, max_cw=18, min_cw=8)}"
                     f"{heat_table(rows, cols, tz, fmt_ms_cell)}</div>")
        h.append("</div>" + ramp_legend(MS_LABELS, "ms, IOPS-weighted read and write latency"))
        if idle_all:
            h.append(f"<div class='meta' style='margin-top:6px'>Idle all week: {esc(', '.join(idle_all))}</div>")
        h.append("</div>")

    # Paths and custom sections side by side
    side = ([paths_html] if paths_html else []) + render_sections(raw, cfg)
    if side:
        h.append("<div class='grid2' style='margin-bottom:16px'>" + "".join(side) + "</div>")

    unreadable = [n for n in arrays if arrays[n]["error"]]
    for n in unreadable:
        h.append(f"<div class='card'><h2>{esc(n)}</h2><p class='err'>Could not read this array: {esc(arrays[n]['error'])}</p></div>")

    if alerts:
        rows = "".join(f"<tr><td>{esc(n)}</td><td>{status_chip('critical' if x.get('severity') == 'critical' else 'warning', '!', x.get('severity'))}</td>"
                       f"<td>{esc(x.get('summary'))}</td><td>{dt.datetime.fromtimestamp((x.get('created') or 0) / 1000, tz):%Y-%m-%d}</td></tr>" for n, x in alerts)
        h.append(f"<div class='card'><h2>Open alerts</h2><div class='scroll' style='margin-top:8px'><table><tr><th>Array</th><th>Severity</th><th>Alert</th><th>Open since</th></tr>{rows}</table></div></div>")

    h.append("<div class='note'>Read straight from each array's REST API at "
             f"{res // 60000}-minute resolution. Usual level is the median for the same hours over the previous {esc(cfg.get('lookback_days', 7))} nights. "
             "Causes come from fixed rules on the latency breakdown, I/O size, bandwidth, alerts and snapshots: treat them as where to look first, not as a diagnosis. "
             "Complements Pure1: compares each night against your own baseline and backup windows, checks host paths on every array at once, "
             "runs checks you define, and works where arrays don't phone home. No AI model runs at report time. Community example, not an Everpure product."
             + (f" {esc(brand['footer'])}" if brand.get("footer") else "") + "</div></div>")
    h.append(TIP_JS)
    if refresh and refresh["kind"] == "live":
        h.append(LIVE_JS % (raw["generated"], f"{refresh['minutes']:g}"))
    h.append("</body></html>")
    return "".join(h)


# --------------------------------------------------------------------------
# Email (optional)
# --------------------------------------------------------------------------
def send_email(cfg, html_body, subject):
    import smtplib
    from email.message import EmailMessage
    e = cfg["email"]
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, e["from"], ", ".join(e["to"])
    msg.set_content(subject + "\n\nThe full report is attached. Open it in a browser to see the heat maps and charts.")
    msg.add_attachment(html_body.encode("utf-8"), maintype="text", subtype="html", filename="storage-report.html")
    with smtplib.SMTP(e["smtp_host"], int(e.get("smtp_port", 25))) as s:
        if e.get("starttls"):
            s.starttls()
        if e.get("username_env"):
            s.login(os.environ[e["username_env"]], os.environ[e["password_env"]])
        s.send_message(msg)


# --------------------------------------------------------------------------
# One full run, and the self-updating server
# --------------------------------------------------------------------------
def build(cfg, rolling_hours=None, cfg_dir=None):
    raw = collect(cfg, rolling_hours=rolling_hours)
    raw["logo_html"] = branding_logo(cfg.get("branding") or {}, cfg_dir)
    clients = {n: a.pop("_client", None) for n, a in raw["arrays"].items()}
    fetch = lambda name, s, e, op: drill_down(clients[name], s, e, op, raw["resolution_ms"])
    return raw, analyze(raw, fetch_drill=fetch)


def serve(cfg, host, port, every_min, rolling_hours, cfg_dir=None):
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    state = {"page": "<!doctype html><meta http-equiv='refresh' content='10'><p style='font-family:sans-serif'>"
                     "First read of the arrays in progress. This page reloads in 10 seconds.</p>",
             "generated": None, "events": None, "error": None}
    lock = threading.Lock()
    refresh = {"kind": "live", "minutes": every_min}

    def refresh_loop():
        while True:
            t0 = time.time()
            try:
                raw, an = build(cfg, rolling_hours, cfg_dir)
                page = render(raw, an, refresh=refresh)
                with lock:
                    state.update(page=page, generated=raw["generated"], events=len(an["events"]), error=None)
                print(f"{dt.datetime.now():%H:%M:%S} refreshed: {len(an['events'])} event(s)", flush=True)
            except Exception as e:  # keep serving the last good page
                with lock:
                    state["error"] = f"{type(e).__name__}: {e}"
                print(f"{dt.datetime.now():%H:%M:%S} refresh failed: {state['error']}", file=sys.stderr, flush=True)
            time.sleep(max(30, every_min * 60 - (time.time() - t0)))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype):
            b = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            path = self.path.split("?")[0]
            with lock:
                page = state["page"]
                status = json.dumps({k: state[k] for k in ("generated", "events", "error")})
            if path in ("/", "/index.html"):
                return self._send(200, page, "text/html; charset=utf-8")
            if path in ("/api/status", "/healthz"):
                return self._send(200, status, "application/json")
            self._send(404, "not found", "text/plain")

    threading.Thread(target=refresh_loop, daemon=True).start()
    srv = ThreadingHTTPServer((host, port), Handler)
    print(f"Serving on http://{host}:{port}/  (refresh every {every_min:g} min, Ctrl+C to stop)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


def flatten(obj, prefix=""):
    """Yield (dotted.path, value) for every leaf, for --peek."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from flatten(v, f"{prefix}{k}.")
    elif isinstance(obj, list) and obj and isinstance(obj[0], dict):
        yield from flatten(obj[0], f"{prefix}0.")
    else:
        yield prefix[:-1], obj


def peek(cfg, endpoint, array_name=None, params=None):
    """Print the fields one endpoint returns, ready to paste into a section."""
    arrays = [a for a in cfg["arrays"] if not array_name or a["name"] == array_name]
    if not arrays:
        raise SystemExit(f"no array named {array_name} in the config")
    a = arrays[0]
    fa = FlashArray(a["host"], read_token(a), cfg.get("verify_tls", True), cfg.get("ca_bundle"))
    items = fa.get(endpoint, limit=1, **(params or {}))
    print(f"{a['name']} (REST {fa.version}) GET {endpoint}: {'first item' if items else 'no items'}\n")
    for path, value in flatten(items[0] if items else {}):
        shown = json.dumps(value)
        print(f"  {path:<45} {shown[:60]}")


# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", help="JSON config (arrays, night window, thresholds)")
    ap.add_argument("--from-raw", help="render from a saved --save-raw file instead of calling the arrays")
    ap.add_argument("--save-raw", help="save the collected data as JSON")
    ap.add_argument("--out", default="morning_report.html")
    ap.add_argument("--email", action="store_true", help="send the report using the email section of the config")
    ap.add_argument("--serve", action="store_true", help="self-updating page: local web server that re-reads the arrays on a timer")
    ap.add_argument("--host", default="127.0.0.1", help="address to listen on with --serve (default 127.0.0.1, this machine only)")
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--every", type=float, default=15, help="minutes between refreshes with --serve (default 15)")
    ap.add_argument("--rolling-hours", type=float, help="report on the last N hours instead of last night")
    ap.add_argument("--refresh-minutes", type=float, help="file mode: the saved HTML reloads itself every N minutes (pair with cron)")
    ap.add_argument("--peek", metavar="ENDPOINT", help="list the fields an endpoint returns (e.g. hosts, volumes, arrays/space), to build a section")
    ap.add_argument("--array", help="with --peek: which array from the config (default: the first)")
    ap.add_argument("--filter", help="with --peek: a REST filter, e.g. \"connection_count>0\"")
    args = ap.parse_args()

    if args.peek:
        if not args.config:
            ap.error("--peek needs --config")
        with open(args.config) as f:
            cfg = json.load(f)
        peek(cfg, args.peek, args.array, {"filter": args.filter} if args.filter else None)
        return 0

    if args.serve:
        if not args.config:
            ap.error("--serve needs --config")
        with open(args.config) as f:
            cfg = json.load(f)
        serve(cfg, args.host, args.port, args.every, args.rolling_hours, os.path.dirname(os.path.abspath(args.config)))
        return 0

    if args.from_raw:
        with open(args.from_raw) as f:
            raw = json.load(f)
        if "logo_html" not in raw:
            raw["logo_html"] = branding_logo(raw["config"].get("branding") or {}, os.path.dirname(os.path.abspath(args.from_raw)))
        an = analyze(raw)
        cfg = raw["config"]
    else:
        if not args.config:
            ap.error("--config or --from-raw is required")
        with open(args.config) as f:
            cfg = json.load(f)
        raw, an = build(cfg, args.rolling_hours, os.path.dirname(os.path.abspath(args.config)))
        if args.save_raw:
            with open(args.save_raw, "w") as f:
                json.dump(raw, f)
    page = render(raw, an, banner=raw.get("banner"),
                  refresh={"kind": "meta", "minutes": args.refresh_minutes} if args.refresh_minutes else None)
    with open(args.out, "w") as f:
        f.write(page)
    n = len(an["events"])
    print(f"{args.out}: {n} event(s), {sum(1 for a in an['arrays'].values() if a['error'])} array(s) unreadable")
    if args.email:
        send_email(cfg, page, f"Storage overnight: {n} latency event(s)" if n else "Storage overnight: quiet")
    return 0


if __name__ == "__main__":
    sys.exit(main())
