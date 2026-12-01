#!/usr/bin/env python3
"""Goldbach Lean CI ultra-lightweight single-file monitoring dashboard.

Zero external dependencies (Python 3 stdlib only, <20 MB RSS).
Reads:
  - /var/lib/goldbach-ci-webhook/deliveries.db (read-only)
  - /var/log/goldbach-ci/verify_metrics.jsonl (optional, falls back to journalctl)
  - /var/lib/goldbach-ci-elastic-pool/ready.json
  - /opt/goldbach-ci/proof-bases & /var/cache/goldbach-lean-deps
  - systemd service states

Bind to 127.0.0.1:18080 by default and put behind Caddy BasicAuth.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import statistics
import subprocess
import threading
import time
from collections import Counter
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

HOST = os.environ.get("GOLDBACH_MONITOR_HOST", "127.0.0.1")
PORT = int(os.environ.get("GOLDBACH_MONITOR_PORT", "18080"))
DELIVERIES_DB = Path(os.environ.get("GOLDBACH_CI_DATABASE", "/var/lib/goldbach-ci-webhook/deliveries.db"))
METRICS_JSONL = Path(os.environ.get("GOLDBACH_VERIFY_METRICS_FILE", "/var/log/goldbach-ci/verify_metrics.jsonl"))
ELASTIC_READY = Path(os.environ.get("GOLDBACH_ELASTIC_READY", "/var/lib/goldbach-ci-elastic-pool/ready.json"))
PROOF_BASES_DIR = Path(os.environ.get("GOLDBACH_PROOF_BASES", "/opt/goldbach-ci/proof-bases"))
CACHE_DIR = Path(os.environ.get("GOLDBACH_LEAN_DEP_CACHE", "/var/cache/goldbach-lean-deps"))
MAX_SLOW_SLOTS = int(os.environ.get("GOLDBACH_MAX_SLOW_FORMAL_CHECKS", "9"))
CACHE_TTL_SECONDS = float(os.environ.get("GOLDBACH_MONITOR_CACHE_TTL", "15"))

SYSTEMD_UNITS = [
    "goldbach-ci-site-runner.service",
    "goldbach-ci-elastic-formal.service",
    "goldbach-ci-elastic-ingress.service",
    "goldbach-ci-kproof-shadow.service",
    "goldbach-ci-webhook.service",
    "goldbach-cache-warm.service",
]

_CACHE_LOCK = threading.Lock()
_CACHE_STORE: dict[int, tuple[float, dict[str, Any]]] = {}


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(len(sorted_vals) * pct)))
    return round(sorted_vals[idx], 2)


def _summarize_series(vals: list[float]) -> dict[str, Any]:
    if not vals:
        return {"count": 0, "min": 0.0, "p50": 0.0, "p90": 0.0, "max": 0.0, "mean": 0.0}
    s = sorted(vals)
    return {
        "count": len(s),
        "min": round(s[0], 2),
        "p50": _percentile(s, 0.50),
        "p90": _percentile(s, 0.90),
        "max": round(s[-1], 2),
        "mean": round(statistics.mean(s), 2),
    }


def collect_db_stats() -> dict[str, Any]:
    out: dict[str, Any] = {
        "available": False,
        "tracks_last_500": {},
        "verdicts_last_300": {},
        "active_jobs": [],
        "outbox_pending": 0,
        "outbox_errors": 0,
        "recent_refusals": [],
    }
    if not DELIVERIES_DB.is_file():
        return out
    try:
        con = sqlite3.connect(f"file:{DELIVERIES_DB}?mode=ro", uri=True, timeout=3.0)
        try:
            out["available"] = True
            now = int(time.time())

            # Fast vs slow track breakdown (last 500 authoritative jobs)
            rows = con.execute(
                "SELECT trigger FROM ci_jobs WHERE kind='authoritative' ORDER BY id DESC LIMIT 500"
            ).fetchall()
            tracks: Counter[str] = Counter()
            for (trig,) in rows:
                t = str(trig or "")
                if t.startswith("bundle:fast:"):
                    tracks["bundle:fast"] += 1
                elif t.startswith("bundle:slow:"):
                    tracks["bundle:slow"] += 1
                else:
                    tracks["github_pr"] += 1
            out["tracks_last_500"] = dict(tracks)

            # Last 300 desk_outbox verdicts
            verdicts: Counter[str] = Counter()
            vrows = con.execute(
                "SELECT payload FROM desk_outbox ORDER BY run DESC LIMIT 300"
            ).fetchall()
            for (payload,) in vrows:
                try:
                    v = json.loads(payload).get("verdict", "UNKNOWN")
                except Exception:
                    v = "PARSE_ERR"
                verdicts[str(v)] += 1
            out["verdicts_last_300"] = dict(verdicts)

            # Outbox backlog
            out["outbox_pending"] = int(
                con.execute("SELECT count(*) FROM desk_outbox WHERE delivered=0").fetchone()[0]
            )
            out["outbox_errors"] = int(
                con.execute(
                    "SELECT count(*) FROM desk_outbox WHERE delivered=0 AND retries > 0"
                ).fetchone()[0]
            )

            # Active formal jobs
            arows = con.execute(
                "SELECT job_id, heartbeat_at FROM active_formal_jobs ORDER BY heartbeat_at ASC"
            ).fetchall()
            out["active_jobs"] = [
                {"job_id": int(jid), "heartbeat_at": int(hb), "age_s": max(0, now - int(hb))}
                for jid, hb in arows
            ]

            # Recent refusals
            rrows = con.execute(
                "SELECT job_id, reason FROM proof_refusals ORDER BY job_id DESC LIMIT 12"
            ).fetchall()
            out["recent_refusals"] = [{"job_id": int(jid), "reason": str(rsn)[:180]} for jid, rsn in rrows]
        finally:
            con.close()
    except Exception as exc:
        out["error"] = str(exc)
    return out


def collect_metrics_jsonl(hours: int) -> dict[str, Any]:
    cutoff = time.time() - hours * 3600
    records: list[dict[str, Any]] = []
    if METRICS_JSONL.is_file():
        try:
            with METRICS_JSONL.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    if float(rec.get("ts", 0)) >= cutoff:
                        records.append(rec)
        except OSError:
            pass

    if not records:
        return {"source": "none", "count": 0}

    compile_vals = [float(r["compile_s"]) for r in records if r.get("compile_s", 0) > 0]
    replay_vals = [float(r["replay_s"]) for r in records if r.get("replay_s", 0) > 0]
    export_vals = [float(r["export_s"]) for r in records if r.get("export_s", 0) > 0]
    total_vals = [float(r["total_s"]) for r in records if r.get("total_s", 0) > 0]
    fallbacks = sum(1 for r in records if r.get("replay_fallback"))
    top_slow = sorted(records, key=lambda r: float(r.get("total_s") or r.get("replay_s") or 0), reverse=True)[:15]

    return {
        "source": "verify_metrics.jsonl",
        "count": len(records),
        "compile_s": _summarize_series(compile_vals),
        "replay_s": _summarize_series(replay_vals),
        "export_s": _summarize_series(export_vals),
        "total_s": _summarize_series(total_vals),
        "replay_fallbacks": fallbacks,
        "fallback_rate_pct": round(100.0 * fallbacks / max(1, len(records)), 1),
        "recent_series": [
            {
                "ts": r.get("ts"),
                "module": r.get("module", ""),
                "compile_s": r.get("compile_s", 0),
                "replay_s": r.get("replay_s", 0),
                "total_s": r.get("total_s", 0),
                "verdict": r.get("verdict", ""),
            }
            for r in records[-60:]
        ],
        "top_slow": [
            {
                "ts": r.get("ts"),
                "module": r.get("module", ""),
                "compile_s": r.get("compile_s", 0),
                "replay_s": r.get("replay_s", 0),
                "total_s": r.get("total_s", 0),
                "olean_mb": r.get("olean_mb", 0),
                "reused": r.get("replay_reused", 0),
                "verdict": r.get("verdict", ""),
            }
            for r in top_slow
        ],
    }


def collect_journal_fallback(hours: int) -> dict[str, Any]:
    """Parse existing journald logs so the dashboard works out-of-the-box before JSONL hook is wired."""
    out: dict[str, Any] = {
        "dep_cache_hits": 0,
        "dep_cache_misses": 0,
        "kernel_unavailable": 0,
        "kernel_unavail_top": [],
        "kproof_reused": 0,
        "kproof_fallback": 0,
        "oom_or_timeout_lines": 0,
        "replay_s": _summarize_series([]),
        "top_slow": [],
        "recent_series": [],
    }
    cmd = [
        "journalctl",
        "-u", "goldbach-ci-site-runner",
        "-u", "goldbach-ci-elastic-formal",
        "-u", "goldbach-ci-elastic-ingress",
        "-u", "goldbach-ci-kproof-shadow",
        "--since", f"{hours} hours ago",
        "--no-pager",
    ]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=8)
    except Exception:
        return out

    replays: list[dict[str, Any]] = []
    unavail_mods: Counter[str] = Counter()
    for line in proc.stdout.splitlines():
        if "Lean dependency cache hit:" in line:
            out["dep_cache_hits"] += 1
        elif "Lean dependency cache miss:" in line:
            out["dep_cache_misses"] += 1
        elif "Kernel import unavailable, using full replay:" in line:
            out["kernel_unavailable"] += 1
            m = re.search(r"using full replay:\s+(\S+)", line)
            if m:
                unavail_mods[m.group(1)] += 1
        elif "KProof replay reused" in line:
            out["kproof_reused"] += 1
        elif "falling back to clean-room" in line:
            out["kproof_fallback"] += 1

        if "exceeded the" in line and ("memory" in line or "time limit" in line):
            out["oom_or_timeout_lines"] += 1

        m_rep = re.search(r"Kernel replay reused (\d+) imports of (\S+) in ([0-9.]+)s", line)
        if m_rep:
            replays.append({
                "ts_text": line[:15],
                "reused": int(m_rep.group(1)),
                "module": m_rep.group(2),
                "replay_s": float(m_rep.group(3)),
            })

    out["kernel_unavail_top"] = [{"module": k, "count": v} for k, v in unavail_mods.most_common(8)]
    out["replay_s"] = _summarize_series([r["replay_s"] for r in replays])
    out["top_slow"] = sorted(replays, key=lambda r: r["replay_s"], reverse=True)[:15]
    out["recent_series"] = replays[-60:]
    total_attempts = len(replays) + out["kernel_unavailable"]
    out["fallback_rate_pct"] = round(100.0 * out["kernel_unavailable"] / max(1, total_attempts), 1)
    return out


def collect_elastic_pool() -> dict[str, Any]:
    if not ELASTIC_READY.is_file():
        return {"available": False, "nodes": []}
    try:
        data = json.loads(ELASTIC_READY.read_text(encoding="utf-8"))
        now = int(time.time())
        nodes = []
        for name, info in sorted((data.get("nodes") or {}).items()):
            seen = int(info.get("seen", 0))
            age = max(0, now - seen) if seen else -1
            nodes.append({
                "name": name,
                "status": info.get("status", "unknown"),
                "cpus": info.get("cpus", 0),
                "seen_age_s": age,
                "stale": age > 120 or age < 0,
                "revision": str(info.get("revision", ""))[:12],
            })
        return {
            "available": True,
            "revision": str(data.get("revision", ""))[:12],
            "nodes": nodes,
        }
    except Exception as exc:
        return {"available": False, "error": str(exc), "nodes": []}


def collect_system_and_storage() -> dict[str, Any]:
    load1, load5, load15 = (0.0, 0.0, 0.0)
    try:
        load1, load5, load15 = os.getloadavg()
    except (AttributeError, OSError):
        pass

    mem_total_gb = mem_avail_gb = 0.0
    try:
        meminfo = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            parts = line.split()
            if len(parts) >= 2:
                meminfo[parts[0].rstrip(":")] = int(parts[1])
        mem_total_gb = round(meminfo.get("MemTotal", 0) / (1024 * 1024), 1)
        mem_avail_gb = round(meminfo.get("MemAvailable", 0) / (1024 * 1024), 1)
    except OSError:
        pass

    disks = []
    for mount in ("/", "/tmp"):
        try:
            u = shutil.disk_usage(mount)
            disks.append({
                "mount": mount,
                "used_gb": round(u.used / (1024 ** 3), 1),
                "total_gb": round(u.total / (1024 ** 3), 1),
                "used_pct": round(100.0 * u.used / max(1, u.total), 1),
            })
        except OSError:
            pass

    proof_base_dirs = 0
    if PROOF_BASES_DIR.is_dir():
        try:
            proof_base_dirs = sum(1 for p in PROOF_BASES_DIR.iterdir() if p.is_dir() and not p.name.startswith("."))
        except OSError:
            pass

    cache_entries = 0
    if CACHE_DIR.is_dir():
        try:
            cache_entries = sum(1 for _ in CACHE_DIR.iterdir())
        except OSError:
            pass

    services = []
    for unit in SYSTEMD_UNITS:
        state = "unknown"
        try:
            r = subprocess.run(["systemctl", "is-active", unit], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=2)
            state = r.stdout.strip() or "inactive"
        except Exception:
            pass
        services.append({"unit": unit, "state": state})

    return {
        "cpus": os.cpu_count() or 0,
        "load": [round(load1, 2), round(load5, 2), round(load15, 2)],
        "mem_total_gb": mem_total_gb,
        "mem_avail_gb": mem_avail_gb,
        "mem_used_pct": round(100.0 * (mem_total_gb - mem_avail_gb) / max(0.1, mem_total_gb), 1) if mem_total_gb else 0.0,
        "disks": disks,
        "proof_base_dirs": proof_base_dirs,
        "cache_entries": cache_entries,
        "max_slow_slots": MAX_SLOW_SLOTS,
        "services": services,
    }


def build_summary(hours: int) -> dict[str, Any]:
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _CACHE_STORE.get(hours)
        if cached and now - cached[0] < CACHE_TTL_SECONDS:
            return cached[1]

    summary = {
        "generated_at": int(time.time()),
        "window_hours": hours,
        "system": collect_system_and_storage(),
        "db": collect_db_stats(),
        "metrics_jsonl": collect_metrics_jsonl(hours),
        "journal": collect_journal_fallback(hours),
        "elastic_pool": collect_elastic_pool(),
    }
    with _CACHE_LOCK:
        _CACHE_STORE[hours] = (now, summary)
    return summary


HTML_PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Goldbach Lean CI Monitor</title>
<style>
  :root {
    --bg: #0f172a; --card: #1e293b; --border: #334155;
    --text: #e2e8f0; --muted: #94a3b8;
    --ok: #22c55e; --warn: #f59e0b; --bad: #ef4444; --accent: #38bdf8;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: ui-sans-serif, system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--text); padding: 20px; }
  header { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 18px; }
  h1 { margin: 0; font-size: 20px; letter-spacing: 0.3px; }
  .controls { display: flex; gap: 8px; align-items: center; font-size: 13px; color: var(--muted); }
  button { background: var(--card); color: var(--text); border: 1px solid var(--border); padding: 6px 12px; border-radius: 6px; cursor: pointer; }
  button.active { border-color: var(--accent); color: var(--accent); }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 12px; margin-bottom: 16px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }
  .label { font-size: 12px; color: var(--muted); margin-bottom: 6px; }
  .val { font-size: 26px; font-weight: 700; line-height: 1.15; }
  .sub { font-size: 12px; color: var(--muted); margin-top: 6px; }
  .ok { color: var(--ok); } .warn { color: var(--warn); } .bad { color: var(--bad); }
  .two-col { display: grid; grid-template-columns: repeat(auto-fit, minmax(420px, 1fr)); gap: 14px; margin-bottom: 14px; }
  h2 { margin: 0 0 10px 0; font-size: 14px; color: var(--accent); text-transform: uppercase; letter-spacing: 0.5px; }
  table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-weight: 600; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
  .pill { display: inline-block; padding: 2px 7px; border-radius: 99px; font-size: 11px; font-weight: 600; }
  .pill.ok { background: rgba(34,197,94,.16); color: var(--ok); }
  .pill.warn { background: rgba(245,158,11,.16); color: var(--warn); }
  .pill.bad { background: rgba(239,68,68,.16); color: var(--bad); }
  .bar-wrap { width: 100%; height: 150px; display: flex; align-items: flex-end; gap: 3px; padding-top: 10px; border-bottom: 1px solid var(--border); }
  .bar { flex: 1; min-width: 4px; background: var(--accent); border-radius: 2px 2px 0 0; opacity: 0.85; position: relative; }
  .bar.slow { background: var(--warn); }
  .bar.crit { background: var(--bad); }
</style>
</head>
<body>
<header>
  <h1>Goldbach Lean CI 轻量监控看板</h1>
  <div class="controls">
    <span>时间窗口:</span>
    <button data-h="6">6h</button>
    <button data-h="24" class="active">24h</button>
    <button data-h="48">48h</button>
    <button id="refreshBtn">立即刷新</button>
    <span id="updatedAt">-</span>
  </div>
</header>

<div class="grid" id="kpis"></div>

<div class="two-col">
  <div class="card">
    <h2>最近 Kernel Replay 耗时分布（每柱 = 1 次校验）</h2>
    <div id="chartInfo" class="sub" style="margin-bottom:6px"></div>
    <div class="bar-wrap" id="replayChart"></div>
  </div>
  <div class="card">
    <h2>系统与存储底盘 / Systemd 服务</h2>
    <div id="sysSummary" class="sub" style="margin-bottom:10px"></div>
    <table id="svcTable"></table>
  </div>
</div>

<div class="two-col">
  <div class="card">
    <h2>Top 慢校验模块（当前窗口）</h2>
    <table id="slowTable"></table>
  </div>
  <div class="card">
    <h2>缓存回退热点（Kernel import unavailable） & 弹性池</h2>
    <table id="unavailTable" style="margin-bottom:14px"></table>
    <h2>Elastic Pool 节点状态</h2>
    <table id="elasticTable"></table>
  </div>
</div>

<div class="card">
  <h2>最近拒绝 / 异常记录（proof_refusals）</h2>
  <table id="refusalTable"></table>
</div>

<script>
let hours = 24;
const fmt = (n, d=1) => Number(n || 0).toFixed(d);
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));

function clsByThreshold(val, warn, bad) {
  return val >= bad ? 'bad' : (val >= warn ? 'warn' : 'ok');
}

async function load() {
  const res = await fetch('/api/summary?hours=' + hours);
  const d = await res.json();
  document.getElementById('updatedAt').textContent = '更新于 ' + new Date(d.generated_at * 1000).toLocaleTimeString();

  const useJsonl = d.metrics_jsonl && d.metrics_jsonl.count > 0;
  const repStats = useJsonl ? d.metrics_jsonl.replay_s : d.journal.replay_s;
  const fbRate = useJsonl ? d.metrics_jsonl.fallback_rate_pct : d.journal.fallback_rate_pct;
  const fbCount = useJsonl ? d.metrics_jsonl.replay_fallbacks : d.journal.kernel_unavailable;

  const verdicts = d.db.verdicts_last_300 || {};
  const vTot = Object.values(verdicts).reduce((a,b) => a+b, 0) || 1;
  const errCnt = verdicts.ERROR || 0;
  const errPct = (100 * errCnt / vTot);

  const tracks = d.db.tracks_last_500 || {};
  const tTot = Object.values(tracks).reduce((a,b) => a+b, 0) || 1;
  const fastPct = (100 * (tracks['bundle:fast'] || 0) / tTot);

  const activeCnt = (d.db.active_jobs || []).length;
  const maxAge = Math.max(0, ...(d.db.active_jobs || []).map(x => x.age_s));
  const rootDisk = (d.system.disks || []).find(x => x.mount === '/') || {used_pct:0, used_gb:0, total_gb:0};
  const tmpDisk = (d.system.disks || []).find(x => x.mount === '/tmp') || {used_pct:0, used_gb:0, total_gb:0};

  const kpis = [
    { label: 'Kernel Replay P50 / P90', val: `${fmt(repStats.p50)}s / ${fmt(repStats.p90)}s`,
      cls: clsByThreshold(repStats.p90, 120, 300),
      sub: `样本 ${repStats.count} | Max ${fmt(repStats.max)}s | 源: ${useJsonl ? 'JSONL' : 'journald'}` },
    { label: '缓存惊群回退率 (Kernel Unavail)', val: `${fmt(fbRate)}%`,
      cls: clsByThreshold(fbRate, 15, 30),
      sub: `回退 ${fbCount} 次 | dep 命中 ${d.journal.dep_cache_hits} / 未中 ${d.journal.dep_cache_misses}` },
    { label: 'ERROR 异常率 (近 300 条)', val: `${fmt(errPct)}%`,
      cls: clsByThreshold(errPct, 8, 15),
      sub: `ACC ${verdicts.ACCEPTED||0} / REJ ${verdicts.REJECTED||0} / ERR ${errCnt}` },
    { label: 'Fast-Track 占比 (近 500 条)', val: `${fmt(fastPct)}%`,
      cls: fastPct < 30 ? 'warn' : 'ok',
      sub: `fast ${tracks['bundle:fast']||0} / slow ${tracks['bundle:slow']||0} / PR ${tracks.github_pr||0}` },
    { label: '活跃任务 / Outbox 积压', val: `${activeCnt} / ${d.db.outbox_pending}`,
      cls: clsByThreshold(Math.max(d.db.outbox_pending, maxAge > 1500 ? 20 : 0), 5, 15),
      sub: `慢槽位上限 ${d.system.max_slow_slots} | 最长活跃 ${Math.round(maxAge/60)} min` },
    { label: '存储水位 (/ & /tmp)', val: `${fmt(rootDisk.used_pct)}% / ${fmt(tmpDisk.used_pct)}%`,
      cls: clsByThreshold(Math.max(rootDisk.used_pct, tmpDisk.used_pct), 75, 85),
      sub: `proof-bases ${d.system.proof_base_dirs} 目录 | cache ${d.system.cache_entries} 文件` },
  ];
  document.getElementById('kpis').innerHTML = kpis.map(k =>
    `<div class="card"><div class="label">${esc(k.label)}</div><div class="val ${k.cls}">${esc(k.val)}</div><div class="sub">${esc(k.sub)}</div></div>`
  ).join('');

  // Replay bar chart
  const series = useJsonl ? d.metrics_jsonl.recent_series : d.journal.recent_series;
  const maxV = Math.max(10, ...series.map(x => Number(x.replay_s || 0)));
  document.getElementById('chartInfo').textContent = `最近 ${series.length} 条记录（最高柱 = ${fmt(maxV)}s，黄色 >120s，红色 >300s）`;
  document.getElementById('replayChart').innerHTML = series.length ? series.map(x => {
    const v = Number(x.replay_s || 0);
    const h = Math.max(3, Math.round(135 * v / maxV));
    const c = v >= 300 ? 'crit' : (v >= 120 ? 'slow' : '');
    return `<div class="bar ${c}" style="height:${h}px" title="${esc(x.module)}: ${fmt(v)}s"></div>`;
  }).join('') : '<div class="sub">当前窗口暂无计时记录</div>';

  // System + Services
  document.getElementById('sysSummary').innerHTML =
    `CPU ${d.system.cpus} 核 | Load <span class="mono">${d.system.load.join(' / ')}</span> | ` +
    `内存可用 <span class="mono">${d.system.mem_avail_gb}/${d.system.mem_total_gb} GiB (${d.system.mem_used_pct}% 已用)</span> | ` +
    `根盘 <span class="mono">${rootDisk.used_gb}/${rootDisk.total_gb} GiB</span>`;
  document.getElementById('svcTable').innerHTML =
    '<tr><th>Service</th><th>状态</th></tr>' +
    (d.system.services || []).map(s =>
      `<tr><td class="mono">${esc(s.unit)}</td><td><span class="pill ${s.state==='active'?'ok':'bad'}">${esc(s.state)}</span></td></tr>`
    ).join('');

  // Top slow
  const slowList = useJsonl ? d.metrics_jsonl.top_slow : d.journal.top_slow;
  document.getElementById('slowTable').innerHTML =
    '<tr><th>模块</th><th>Replay(s)</th><th>Reused</th></tr>' +
    (slowList || []).slice(0, 10).map(r =>
      `<tr><td class="mono">${esc(r.module)}</td><td class="mono ${clsByThreshold(r.replay_s,120,300)}">${fmt(r.replay_s)}s</td><td class="mono">${r.reused ?? '-'}</td></tr>`
    ).join('');

  // Unavail hotspots
  document.getElementById('unavailTable').innerHTML =
    '<tr><th>热点依赖模块（回退全量重放）</th><th>次数</th></tr>' +
    ((d.journal.kernel_unavail_top || []).length
      ? d.journal.kernel_unavail_top.map(r => `<tr><td class="mono">${esc(r.module)}</td><td class="mono warn">${r.count}</td></tr>`).join('')
      : '<tr><td colspan="2" class="sub">无回退记录</td></tr>');

  // Elastic pool
  const enodes = (d.elastic_pool && d.elastic_pool.nodes) || [];
  document.getElementById('elasticTable').innerHTML =
    '<tr><th>节点</th><th>CPU</th><th>状态</th><th>心跳延迟</th></tr>' +
    (enodes.length ? enodes.map(n =>
      `<tr><td class="mono">${esc(n.name)}</td><td>${n.cpus}</td><td><span class="pill ${n.stale?'bad':'ok'}">${esc(n.status)}</span></td><td class="mono">${n.seen_age_s}s</td></tr>`
    ).join('') : '<tr><td colspan="4" class="sub">未检测到 ready.json</td></tr>');

  // Refusals
  document.getElementById('refusalTable').innerHTML =
    '<tr><th>Job ID</th><th>原因</th></tr>' +
    ((d.db.recent_refusals || []).map(r =>
      `<tr><td class="mono">${r.job_id}</td><td class="mono">${esc(r.reason)}</td></tr>`
    ).join('') || '<tr><td colspan="2" class="sub">无记录</td></tr>');
}

document.querySelectorAll('button[data-h]').forEach(btn => {
  btn.onclick = () => {
    document.querySelectorAll('button[data-h]').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    hours = Number(btn.dataset.h);
    load();
  };
});
document.getElementById('refreshBtn').onclick = load;
load();
setInterval(load, 30000);
</script>
</body>
</html>
"""


class MonitorHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return  # Keep journald quiet

    def _send(self, code: int, content_type: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/healthz":
            self._send(HTTPStatus.OK, "text/plain; charset=utf-8", b"ok\n")
            return
        if parsed.path == "/api/summary":
            qs = parse_qs(parsed.query)
            try:
                hours = min(168, max(1, int(qs.get("hours", ["24"])[0])))
            except ValueError:
                hours = 24
            data = json.dumps(build_summary(hours), ensure_ascii=False).encode("utf-8")
            self._send(HTTPStatus.OK, "application/json; charset=utf-8", data)
            return
        if parsed.path in ("/", "/index.html"):
            self._send(HTTPStatus.OK, "text/html; charset=utf-8", HTML_PAGE.encode("utf-8"))
            return
        self._send(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"not found\n")


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), MonitorHandler)
    print(f"Goldbach Lean CI monitor listening on http://{HOST}:{PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
