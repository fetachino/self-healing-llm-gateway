"""Low-cardinality request phase timing for overhead attribution.

Phases are collected in a context variable so dependencies and routing code can
record named intervals without threading a mutable object through every call.
The HTTP middleware exposes them as a `Server-Timing` header only when
`SHG_REQUEST_TIMING_ENABLED` is true; Prometheus always receives the histogram.
Wall time and current-thread CPU time are both recorded. A large wall/CPU gap is
scheduler or I/O wait, not gateway CPU work.
"""

from __future__ import annotations

import re
from contextvars import ContextVar
from time import perf_counter, thread_time

from app.metrics import GATEWAY_PHASE_CPU_DURATION, GATEWAY_PHASE_DURATION

PhaseStart = float | tuple[float, float]
PHASES: ContextVar[dict[str, float] | None] = ContextVar("shg_request_phases", default=None)
PHASE_CPU: ContextVar[dict[str, float] | None] = ContextVar("shg_request_phase_cpu", default=None)
VALID_PHASE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")


def mark() -> tuple[float, float]:
    """Return a wall/thread-CPU start marker for `phase`."""
    return perf_counter(), thread_time()


def start_phases() -> None:
    PHASES.set({})
    PHASE_CPU.set({})


def clear_phases() -> None:
    PHASES.set(None)
    PHASE_CPU.set(None)


def record_phase(name: str, duration_ms: float, cpu_ms: float | None = None) -> None:
    """Record one phase; invalid names are ignored instead of becoming labels."""
    if not VALID_PHASE.fullmatch(name) or duration_ms < 0:
        return
    phases = PHASES.get()
    if phases is None:
        return
    phases[name] = phases.get(name, 0.0) + duration_ms
    GATEWAY_PHASE_DURATION.labels(phase=name).observe(duration_ms / 1000.0)
    if cpu_ms is not None and cpu_ms >= 0:
        cpu = PHASE_CPU.get()
        if cpu is not None:
            cpu[name] = cpu.get(name, 0.0) + cpu_ms
        GATEWAY_PHASE_CPU_DURATION.labels(phase=name).observe(cpu_ms / 1000.0)


def phase(name: str, started: PhaseStart) -> None:
    now = perf_counter()
    if isinstance(started, tuple):
        wall_started, cpu_started = started
        record_phase(name, (now - wall_started) * 1000.0, (thread_time() - cpu_started) * 1000.0)
    else:
        record_phase(name, (now - started) * 1000.0)


def snapshot() -> dict[str, float]:
    phases = PHASES.get()
    if not phases:
        return {}
    return {name: round(value, 3) for name, value in phases.items()}


def snapshot_cpu() -> dict[str, float]:
    values = PHASE_CPU.get()
    if not values:
        return {}
    return {name: round(value, 3) for name, value in values.items()}


def server_timing_header(
    phases: dict[str, float] | None = None,
    cpu: dict[str, float] | None = None,
) -> str:
    values = phases if phases is not None else snapshot()
    cpu_values = cpu if cpu is not None else snapshot_cpu()
    parts = []
    for name, value in values.items():
        metric = f"{name};dur={value:.3f}"
        if name in cpu_values:
            metric += f";cpu={cpu_values[name]:.3f}"
        parts.append(metric)
    return ", ".join(parts)
