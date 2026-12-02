from __future__ import annotations

import unittest

from jarvis.scheduler import run_watch_loop


class FakeStopEvent:
    def __init__(self, stop_after_waits: int = 2) -> None:
        self.stopped = False
        self.stop_after_waits = stop_after_waits
        self.waits: list[int] = []

    def is_set(self) -> bool:
        return self.stopped

    def wait(self, timeout: int) -> bool:
        self.waits.append(timeout)
        if len(self.waits) >= self.stop_after_waits:
            self.stopped = True
            return True
        return False


class SchedulerWatchTests(unittest.TestCase):
    def test_watch_retries_failed_poll_and_waits_between_cycles(self) -> None:
        stop_event = FakeStopEvent()
        dispatches: list[int] = []
        errors: list[str] = []

        def dispatch() -> None:
            dispatches.append(len(dispatches) + 1)
            if len(dispatches) == 1:
                raise OSError("temporary database fault")

        cycles = run_watch_loop(
            dispatch,
            stop_event,
            30,
            lambda error: errors.append(type(error).__name__),
        )

        self.assertEqual(cycles, 2)
        self.assertEqual(dispatches, [1, 2])
        self.assertEqual(errors, ["OSError"])
        self.assertEqual(stop_event.waits, [30, 30])

    def test_watch_validates_interval_before_dispatch(self) -> None:
        for invalid in (True, 4, 3_601):
            with self.subTest(interval=invalid):
                stop_event = FakeStopEvent()
                with self.assertRaises(ValueError):
                    run_watch_loop(lambda: self.fail("Invalid intervals must not dispatch."), stop_event, invalid)

    def test_watch_does_not_dispatch_after_stop_is_requested(self) -> None:
        stop_event = FakeStopEvent(stop_after_waits=0)
        stop_event.stopped = True
        cycles = run_watch_loop(lambda: self.fail("Stopped watch must not dispatch."), stop_event, 30)
        self.assertEqual(cycles, 0)


if __name__ == "__main__":
    unittest.main()
