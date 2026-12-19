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


async def measure(stage, operation):
    durations = _active.get()
    if durations is None:
        return await operation
    start = perf_counter()
    try:
        return await operation
    finally:
        durations[stage] = round((perf_counter() - start) * 1000, 2)
