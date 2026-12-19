"""Opt-in withdrawal diagnostics. Record only static stage names and durations."""

from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter

_active: ContextVar[dict[str, float] | None] = ContextVar("issue_timings", default=None)


@contextmanager
def collect(enabled: bool):
    durations = {}
    token = _active.set(durations if enabled else None)
    try:
        yield durations
    finally:
        _active.reset(token)


@contextmanager
def stage_time(stage):
    """Accumulate repeated attempts without recording arguments or event data."""
    durations = _active.get()
    if durations is None or stage is None:
        yield
        return
    start = perf_counter()
    try:
        yield
    finally:
        elapsed = (perf_counter() - start) * 1000
        durations[stage] = round(durations.get(stage, 0) + elapsed, 2)


async def measure(stage, operation):
    with stage_time(stage):
        return await operation
