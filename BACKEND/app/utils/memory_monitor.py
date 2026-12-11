"""
Lightweight process & pipeline memory diagnostics using psutil.
Designed for low-overhead production observability without high-frequency polling.
"""

import gc
import os
import time
import uuid
import logging
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import psutil

logger = logging.getLogger("disha.memory_monitor")
_PROCESS = psutil.Process(os.getpid())


def get_process_memory_snapshot() -> Dict[str, Any]:
    """Captures current process RSS, VMS, thread count, and open file descriptors/handles."""
    mem = _PROCESS.memory_info()
    rss_mb = round(mem.rss / (1024 * 1024), 2)
    vms_mb = round(mem.vms / (1024 * 1024), 2)
    open_fds: Optional[int] = None
    try:
        if hasattr(_PROCESS, "num_fds"):
            open_fds = _PROCESS.num_fds()  # Linux / macOS (Render)
        elif hasattr(_PROCESS, "num_handles"):
            open_fds = _PROCESS.num_handles()  # Windows
    except Exception:
        open_fds = None

    return {
        "pid": _PROCESS.pid,
        "rss_mb": rss_mb,
        "vms_mb": vms_mb,
        "threads": _PROCESS.num_threads(),
        "open_fds": open_fds,
    }


@contextmanager
def track_pipeline_memory(
    pipeline_name: str,
    execution_id: Optional[str] = None,
    sample_interval_sec: float = 10.0,
    collect_gc_before: bool = False,
):
    """
    Context manager wrapping an ingestion pipeline to record:
    - Memory before, peak RSS during run (low-frequency 10s sampling), and memory after
    - Duration, threads, open FDs, and records_processed
    """
    exec_id = execution_id or f"{pipeline_name}_{uuid.uuid4().hex[:8]}"
    if collect_gc_before:
        gc.collect()

    started_at = datetime.now(timezone.utc)
    t0 = time.monotonic()
    before = get_process_memory_snapshot()

    state: Dict[str, Any] = {
        "records_processed": 0,
        "peak_rss_mb": before["rss_mb"],
    }

    stop_event = threading.Event()

    def _peak_sampler():
        while not stop_event.wait(sample_interval_sec):
            try:
                rss = _PROCESS.memory_info().rss / (1024 * 1024)
                if rss > state["peak_rss_mb"]:
                    state["peak_rss_mb"] = round(rss, 2)
            except Exception:
                break

    sampler = threading.Thread(
        target=_peak_sampler,
        daemon=True,
        name=f"mem-sample-{pipeline_name}",
    )
    sampler.start()

    error_str: Optional[str] = None
    try:
        yield state
    except Exception as exc:
        error_str = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        stop_event.set()
        sampler.join(timeout=1.0)

        after = get_process_memory_snapshot()
        peak_rss_mb = max(state["peak_rss_mb"], before["rss_mb"], after["rss_mb"])
        finished_at = datetime.now(timezone.utc)
        duration_sec = round(time.monotonic() - t0, 3)
        delta_mb = round(after["rss_mb"] - before["rss_mb"], 2)

        log_payload = {
            "event": "pipeline_memory_telemetry",
            "pipeline_name": pipeline_name,
            "execution_id": exec_id,
            "start_time": started_at.isoformat(),
            "end_time": finished_at.isoformat(),
            "duration_seconds": duration_sec,
            "rss_before_mb": before["rss_mb"],
            "rss_peak_mb": round(peak_rss_mb, 2),
            "rss_after_mb": after["rss_mb"],
            "rss_delta_mb": delta_mb,
            "vms_before_mb": before["vms_mb"],
            "vms_after_mb": after["vms_mb"],
            "threads_before": before["threads"],
            "threads_after": after["threads"],
            "open_fds_before": before["open_fds"],
            "open_fds_after": after["open_fds"],
            "records_processed": state.get("records_processed", 0),
            "error": error_str,
        }
        state["telemetry"] = log_payload
        logger.info("[MemoryAudit] %s", log_payload)
