"""Low-overhead latency counters for diagnosing remote-control responsiveness.

Every interval (default 5s) with control or capture activity, one summary line
per active metric is written to RemoteAgent.log under the ``agent.perf`` logger.
Idle intervals (only background lag probes) are not logged. Individual operations slower
than the slow threshold are also logged (rate-limited per metric).

Environment:
  REMOTEAGENT_PERF=0            disable all collection
  REMOTEAGENT_PERF_INTERVAL=5   summary interval in seconds
  REMOTEAGENT_PERF_SLOW_MS=50   per-operation slow threshold in milliseconds
"""
from __future__ import annotations

import logging
import os
import threading
import time
from contextlib import contextmanager

log = logging.getLogger("agent.perf")

ENABLED = os.environ.get("REMOTEAGENT_PERF", "1") != "0"
INTERVAL = float(os.environ.get("REMOTEAGENT_PERF_INTERVAL", "5") or 5)
SLOW_MS = float(os.environ.get("REMOTEAGENT_PERF_SLOW_MS", "50") or 50)
_MAX_SAMPLES = 4096
# Background probes always produce samples; on their own they do not make an
# interval worth logging (slow probe samples are still logged individually).
_PROBES = frozenset({"loop.lag", "main.lag"})

_lock = threading.Lock()
_timings: dict[str, list[float]] = {}
_counters: dict[str, float] = {}
_gauges: dict[str, float] = {}
_slow_logged: dict[str, float] = {}
_reporter: threading.Thread | None = None


def record(name: str, ms: float, detail: str | None = None) -> None:
    """Record one duration in milliseconds."""
    if not ENABLED:
        return
    with _lock:
        samples = _timings.setdefault(name, [])
        if len(samples) < _MAX_SAMPLES:
            samples.append(ms)
        if ms < SLOW_MS:
            return
        now = time.monotonic()
        if now - _slow_logged.get(name, 0.0) < 1.0:
            return
        _slow_logged[name] = now
    log.warning("slow %s %.1fms%s", name, ms, f" ({detail})" if detail else "")


def count(name: str, n: float = 1) -> None:
    if not ENABLED:
        return
    with _lock:
        _counters[name] = _counters.get(name, 0) + n


def gauge_max(name: str, value: float) -> None:
    """Keep the maximum observed value during the interval (e.g. queue depth)."""
    if not ENABLED:
        return
    with _lock:
        if value > _gauges.get(name, float("-inf")):
            _gauges[name] = value


@contextmanager
def timed(name: str, detail: str | None = None):
    if not ENABLED:
        yield
        return
    start = time.perf_counter()
    try:
        yield
    finally:
        record(name, (time.perf_counter() - start) * 1000, detail)


def _percentile(sorted_samples: list[float], fraction: float) -> float:
    index = min(len(sorted_samples) - 1, max(0, int(round(fraction * (len(sorted_samples) - 1)))))
    return sorted_samples[index]


def flush(elapsed: float | None = None) -> list[str]:
    """Write and reset one summary. Returns the lines (useful for tests)."""
    elapsed = elapsed or INTERVAL
    with _lock:
        timings, counters, gauges = dict(_timings), dict(_counters), dict(_gauges)
        _timings.clear()
        _counters.clear()
        _gauges.clear()
    if not (set(timings) | set(counters) | set(gauges)) - _PROBES:
        return []
    lines = []
    for name in sorted(timings):
        samples = sorted(timings[name])
        if not samples:
            continue
        total = sum(samples)
        lines.append(
            f"{name}: n={len(samples)} rate={len(samples) / elapsed:.1f}/s "
            f"p50={_percentile(samples, 0.5):.1f}ms p95={_percentile(samples, 0.95):.1f}ms "
            f"max={samples[-1]:.1f}ms busy={100 * total / (elapsed * 1000):.0f}%")
    for name in sorted(counters):
        lines.append(f"{name}: count={counters[name]:g} rate={counters[name] / elapsed:.1f}/s")
    for name in sorted(gauges):
        lines.append(f"{name}: max={gauges[name]:g}")
    if lines:
        log.info("perf summary (%.1fs)\n  %s", elapsed, "\n  ".join(lines))
    return lines


def _main_thread_probe() -> None:
    """Measure how long a callAfter waits before the Cocoa main thread runs it."""
    try:
        from PyObjCTools.AppHelper import callAfter
    except Exception:
        return
    queued = time.perf_counter()

    def ran() -> None:
        record("main.lag", (time.perf_counter() - queued) * 1000)

    try:
        callAfter(ran)
    except Exception:
        pass


def _report_loop() -> None:
    last = time.monotonic()
    next_probe = last
    while True:
        time.sleep(0.1)
        now = time.monotonic()
        if now >= next_probe:
            next_probe = now + 0.1
            _main_thread_probe()
        if now - last >= INTERVAL:
            try:
                flush(now - last)
            except Exception:
                log.exception("perf summary failed")
            last = now


def start_reporter() -> None:
    global _reporter
    if not ENABLED or (_reporter is not None and _reporter.is_alive()):
        return
    _reporter = threading.Thread(target=_report_loop, name="agent-perf", daemon=True)
    _reporter.start()
    log.info("perf diagnostics enabled interval=%.1fs slow=%.0fms (REMOTEAGENT_PERF=0 disables)",
             INTERVAL, SLOW_MS)


async def asyncio_lag_monitor(period: float = 0.02) -> None:
    """Measure asyncio event-loop scheduling delay (blocking sync work shows here)."""
    import asyncio
    if not ENABLED:
        return
    while True:
        start = time.perf_counter()
        await asyncio.sleep(period)
        record("loop.lag", max(0.0, (time.perf_counter() - start - period) * 1000))
