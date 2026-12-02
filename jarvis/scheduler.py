from __future__ import annotations

from threading import Event
from typing import Callable


MIN_WATCH_INTERVAL_SECONDS = 5
MAX_WATCH_INTERVAL_SECONDS = 3_600


def run_watch_loop(
    dispatch_due: Callable[[], object],
    stop_event: Event,
    interval_seconds: int,
    on_error: Callable[[Exception], None] | None = None,
) -> int:
    """Poll the durable schedule queue until stopped, recovering between failed polls."""
    if type(interval_seconds) is not int or not MIN_WATCH_INTERVAL_SECONDS <= interval_seconds <= MAX_WATCH_INTERVAL_SECONDS:
        raise ValueError(
            f"Scheduler watch interval must be between {MIN_WATCH_INTERVAL_SECONDS} and "
            f"{MAX_WATCH_INTERVAL_SECONDS} seconds."
        )

    cycles = 0
    while not stop_event.is_set():
        try:
            dispatch_due()
        except Exception as exc:
            if on_error is None:
                raise
            on_error(exc)
        cycles += 1
        if stop_event.wait(interval_seconds):
            break
    return cycles
