from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from io import StringIO
import unittest
from unittest.mock import patch

import jarvis.cli as cli_module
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
    def test_scheduler_watch_dispatches_due_missions_and_folder_triggers(self) -> None:
        args = argparse.Namespace(config=None, interval_seconds=5, limit=10)

        def run_one_cycle(dispatch, _stop_event, _interval, _report):
            dispatch()
            return 1

        with patch("jarvis.cli._scheduler_run_due") as run_missions, patch(
            "jarvis.cli._scheduler_run_folder_watches"
        ) as run_folders, patch("jarvis.cli.run_watch_loop", side_effect=run_one_cycle):
            with redirect_stdout(StringIO()):
                self.assertEqual(cli_module._scheduler_watch(args), 0)

        run_missions.assert_called_once()
        run_folders.assert_called_once()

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
