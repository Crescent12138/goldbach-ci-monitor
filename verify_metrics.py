"""Ultra-lightweight JSONL telemetry hook for Goldbach Lean verification.

Drop into `/opt/goldbach-ci/controller/verify_metrics.py`.
Zero external dependencies, thread-safe append, never raises into the caller.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

METRICS_PATH = Path(
    os.environ.get("GOLDBACH_VERIFY_METRICS_FILE", "/var/log/goldbach-ci/verify_metrics.jsonl")
)
MAX_FILE_BYTES = int(os.environ.get("GOLDBACH_METRICS_MAX_BYTES", str(64 * 1024 * 1024)))
_LOCK = threading.Lock()


def record_verify_metric(
    *,
    module: str,
    kind: str = "check",
    track: str = "slow",
    compile_s: float = 0.0,
    dep_prepare_s: float = 0.0,
    certify_s: float = 0.0,
    replay_s: float = 0.0,
    export_s: float = 0.0,
    total_s: float = 0.0,
    dep_count: int = 0,
    replay_reused: int = 0,
    replay_fallback: bool = False,
    olean_bytes: int = 0,
    verdict: str = "ACCEPTED",
    error: str = "",
    extra: dict[str, Any] | None = None,
) -> None:
    """Append one verification telemetry record to JSONL. Never raises."""
    try:
        payload: dict[str, Any] = {
            "ts": round(time.time(), 3),
            "module": module,
            "kind": kind,
            "track": track,
            "compile_s": round(float(compile_s), 3),
            "dep_prepare_s": round(float(dep_prepare_s), 3),
            "certify_s": round(float(certify_s), 3),
            "replay_s": round(float(replay_s), 3),
            "export_s": round(float(export_s), 3),
            "total_s": round(float(total_s), 3),
            "dep_count": int(dep_count),
            "replay_reused": int(replay_reused),
            "replay_fallback": bool(replay_fallback),
            "olean_mb": round(float(olean_bytes) / (1024 * 1024), 3),
            "verdict": verdict,
        }
        if error:
            payload["error"] = error[:300]
        if extra:
            payload.update(extra)
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        with _LOCK:
            METRICS_PATH.parent.mkdir(parents=True, exist_ok=True)
            if METRICS_PATH.exists() and METRICS_PATH.stat().st_size >= MAX_FILE_BYTES:
                rotated = METRICS_PATH.with_suffix(".jsonl.1")
                os.replace(METRICS_PATH, rotated)
            with METRICS_PATH.open("a", encoding="utf-8") as fh:
                fh.write(line)
    except Exception:
        # Telemetry must never break authoritative proof verification.
        return
