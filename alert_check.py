#!/usr/bin/env python3
"""5-minute health & Lean CI anomaly patrol script with webhook alerting.

Zero external dependencies (Python 3 stdlib only).
Supports Feishu / DingTalk / WeCom / Telegram / generic JSON webhook.
Includes per-rule cooldown to prevent alert storms.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

DELIVERIES_DB = Path(os.environ.get("GOLDBACH_CI_DATABASE", "/var/lib/goldbach-ci-webhook/deliveries.db"))
ELASTIC_READY = Path(os.environ.get("GOLDBACH_ELASTIC_READY", "/var/lib/goldbach-ci-elastic-pool/ready.json"))
PROOF_BASES_DIR = Path(os.environ.get("GOLDBACH_PROOF_BASES", "/opt/goldbach-ci/proof-bases"))
STATE_FILE = Path(os.environ.get("GOLDBACH_ALERT_STATE", "/var/lib/goldbach-ci-monitor/alert-state.json"))

WEBHOOK_URL = os.environ.get("GOLDBACH_ALERT_WEBHOOK_URL", "").strip()
WEBHOOK_KIND = os.environ.get("GOLDBACH_ALERT_WEBHOOK_KIND", "feishu").strip().lower()
COOLDOWN_SECONDS = int(os.environ.get("GOLDBACH_ALERT_COOLDOWN_SECONDS", "1800"))

DISK_WARN_PCT = float(os.environ.get("GOLDBACH_ALERT_DISK_PCT", "80"))
PROOF_BASE_DIR_LIMIT = int(os.environ.get("GOLDBACH_ALERT_PROOF_BASE_DIRS", "80"))
OUTBOX_BACKLOG_LIMIT = int(os.environ.get("GOLDBACH_ALERT_OUTBOX_LIMIT", "10"))
STUCK_JOB_SECONDS = int(os.environ.get("GOLDBACH_ALERT_STUCK_SECONDS", "1500"))
ERROR_RATE_PCT = float(os.environ.get("GOLDBACH_ALERT_ERROR_PCT", "15"))
UNAVAIL_1H_LIMIT = int(os.environ.get("GOLDBACH_ALERT_UNAVAIL_1H", "5"))
ELASTIC_STALE_SECONDS = int(os.environ.get("GOLDBACH_ALERT_ELASTIC_STALE_S", "180"))

REQUIRED_UNITS = [
    "goldbach-ci-site-runner.service",
    "goldbach-ci-elastic-formal.service",
    "goldbach-ci-elastic-ingress.service",
    "goldbach-ci-kproof-shadow.service",
    "goldbach-ci-webhook.service",
]


def load_state() -> dict[str, float]:
    if not STATE_FILE.is_file():
        return {}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return {str(k): float(v) for k, v in data.items()}
    except Exception:
        return {}


def save_state(state: dict[str, float]) -> None:
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        os.replace(tmp, STATE_FILE)
    except OSError:
        pass


def run_checks() -> list[tuple[str, str]]:
    alerts: list[tuple[str, str]] = []
    now = int(time.time())

    # 1. Core systemd services
    down = []
    for unit in REQUIRED_UNITS:
        try:
            r = subprocess.run(
                ["systemctl", "is-active", unit],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3,
            )
            if r.stdout.strip() != "active":
                down.append(f"{unit}({r.stdout.strip() or 'down'})")
        except Exception as exc:
            down.append(f"{unit}({exc})")
    if down:
        alerts.append(("systemd_down", f"核心服务异常: {', '.join(down)}"))

    # 2. Disk & proof-bases growth
    for mount in ("/", "/tmp"):
        try:
            u = shutil.disk_usage(mount)
            pct = 100.0 * u.used / max(1, u.total)
            if pct >= DISK_WARN_PCT:
                alerts.append(
                    (f"disk_{mount}", f"分区 {mount} 使用率 {pct:.1f}% ({u.used // (1024**3)}/{u.total // (1024**3)} GiB)")
                )
        except OSError:
            pass

    if PROOF_BASES_DIR.is_dir():
        try:
            dirs = sum(1 for p in PROOF_BASES_DIR.iterdir() if p.is_dir() and not p.name.startswith("."))
            if dirs >= PROOF_BASE_DIR_LIMIT:
                alerts.append(("proof_bases_bloat", f"proof-bases 目录膨胀至 {dirs} 个，请清理历史 stage 目录"))
        except OSError:
            pass

    # 3. deliveries.db checks (outbox backlog, stuck active jobs, recent ERROR rate)
    if DELIVERIES_DB.is_file():
        try:
            con = sqlite3.connect(f"file:{DELIVERIES_DB}?mode=ro", uri=True, timeout=3.0)
            try:
                pending = int(con.execute("SELECT count(*) FROM desk_outbox WHERE delivered=0").fetchone()[0])
                if pending >= OUTBOX_BACKLOG_LIMIT:
                    alerts.append(("outbox_backlog", f"desk_outbox 未投递积压 {pending} 条"))

                stuck = [
                    (jid, now - int(hb))
                    for jid, hb in con.execute("SELECT job_id, heartbeat_at FROM active_formal_jobs").fetchall()
                    if now - int(hb) >= STUCK_JOB_SECONDS
                ]
                if stuck:
                    desc = ", ".join(f"job#{j}({age // 60}m)" for j, age in stuck[:5])
                    alerts.append(("stuck_jobs", f"存在疑似卡死任务: {desc}"))

                vrows = con.execute("SELECT payload FROM desk_outbox ORDER BY run DESC LIMIT 100").fetchall()
                if len(vrows) >= 10:
                    err_cnt = 0
                    for (p,) in vrows:
                        try:
                            if json.loads(p).get("verdict") == "ERROR":
                                err_cnt += 1
                        except Exception:
                            pass
                    err_pct = 100.0 * err_cnt / len(vrows)
                    if err_pct >= ERROR_RATE_PCT:
                        alerts.append(("high_error_rate", f"最近 {len(vrows)} 条裁决中 ERROR 占比 {err_pct:.1f}% ({err_cnt} 条)"))
            finally:
                con.close()
        except Exception as exc:
            alerts.append(("db_read_error", f"读取 deliveries.db 失败: {exc}"))

    # 4. 1-hour kernel cache thundering-herd check via journald
    try:
        proc = subprocess.run(
            [
                "journalctl",
                "-u", "goldbach-ci-site-runner",
                "-u", "goldbach-ci-elastic-formal",
                "-u", "goldbach-ci-elastic-ingress",
                "--since", "1 hour ago",
                "--no-pager",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=6,
        )
        unavail = 0
        reused = 0
        for line in proc.stdout.splitlines():
            if "Kernel import unavailable, using full replay:" in line:
                unavail += 1
            elif "Kernel replay reused " in line:
                reused += 1
        total = unavail + reused
        if unavail >= UNAVAIL_1H_LIMIT and total > 0 and (100.0 * unavail / total) >= 30.0:
            alerts.append(
                (
                    "kernel_cache_herd",
                    f"近 1 小时发生 {unavail} 次 Kernel import unavailable 回退全量重放（回退率 {100.0 * unavail / total:.1f}%）",
                )
            )
    except Exception:
        pass

    # 5. Elastic pool worker heartbeat check
    if ELASTIC_READY.is_file():
        try:
            data = json.loads(ELASTIC_READY.read_text(encoding="utf-8"))
            stale = []
            for name, info in sorted((data.get("nodes") or {}).items()):
                age = now - int(info.get("seen", 0))
                if age >= ELASTIC_STALE_SECONDS:
                    stale.append(f"{name}({age}s)")
            if stale:
                alerts.append(("elastic_stale", f"Elastic Pool 节点心跳超时: {', '.join(stale)}"))
        except Exception as exc:
            alerts.append(("elastic_read_error", f"读取 elastic ready.json 失败: {exc}"))

    return alerts


def format_webhook_payload(title: str, lines: list[str]) -> bytes:
    body_text = title + "\n" + "\n".join(f"- {x}" for x in lines)
    if WEBHOOK_KIND == "feishu":
        payload = {"msg_type": "text", "content": {"text": body_text}}
    elif WEBHOOK_KIND == "dingtalk":
        payload = {"msgtype": "text", "text": {"content": body_text}}
    elif WEBHOOK_KIND == "wecom":
        payload = {"msgtype": "text", "text": {"content": body_text}}
    elif WEBHOOK_KIND == "telegram":
        # For Telegram, pass full https://api.telegram.org/bot<TOKEN>/sendMessage and set GOLDBACH_TELEGRAM_CHAT_ID
        payload = {"chat_id": os.environ.get("GOLDBACH_TELEGRAM_CHAT_ID", ""), "text": body_text}
    else:
        payload = {"title": title, "alerts": lines, "text": body_text}
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def send_webhook(title: str, lines: list[str]) -> None:
    if not WEBHOOK_URL:
        print(f"[DRY-RUN NO WEBHOOK] {title}\n" + "\n".join(f"  - {x}" for x in lines))
        return
    req = urllib.request.Request(
        WEBHOOK_URL,
        data=format_webhook_payload(title, lines),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        resp.read()


def main() -> int:
    now = time.time()
    state = load_state()
    alerts = run_checks()
    to_send: list[str] = []
    for key, msg in alerts:
        last = state.get(key, 0.0)
        if now - last >= COOLDOWN_SECONDS:
            to_send.append(msg)
            state[key] = now
    if to_send:
        host = os.uname().nodename if hasattr(os, "uname") else "goldbach-ci"
        send_webhook(f"[Goldbach Lean CI 告警] {host}", to_send)
        save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
