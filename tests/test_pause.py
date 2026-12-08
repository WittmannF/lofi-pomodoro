import os
import queue
import threading
import time
import unittest
from unittest.mock import patch

from pomodoro.__main__ import QuitSession, run_phase, start_key_listener


@unittest.skipUnless(os.name == "posix", "requires a POSIX pseudo-terminal")
class KeyboardListenerTest(unittest.TestCase):
    def test_buffered_keystrokes_are_dispatched_without_an_extra_key(self):
        import pty
        import termios

        master, slave = pty.openpty()
        stop_event = threading.Event()
        control_queue, timer_queue = queue.Queue(), queue.Queue()
        listener = None
        with os.fdopen(slave, "r") as stdin:
            original = termios.tcgetattr(stdin.fileno())
            try:
                with patch("sys.stdin", stdin):
                    listener = start_key_listener(
                        [control_queue, timer_queue], stop_event
                    )
                    # Wait for cbreak mode before writing (no Enter needed).
                    deadline = time.monotonic() + 3
                    while termios.tcgetattr(stdin.fileno())[3] & termios.ICANON:
                        if time.monotonic() >= deadline:
                            self.fail("keyboard listener did not enter cbreak mode")
                        time.sleep(0.01)
                    os.write(master, b"spP")
                    for commands in (control_queue, timer_queue):
                        self.assertEqual(commands.get(timeout=2), "skip")
                        self.assertEqual(commands.get(timeout=2), "toggle_pause")
                        self.assertEqual(commands.get(timeout=2), "toggle_pause")
                    os.write(master, b"q")
                    for commands in (control_queue, timer_queue):
                        self.assertEqual(commands.get(timeout=2), "quit")
                    listener.join(timeout=2)
                    self.assertFalse(listener.is_alive())
                    self.assertEqual(termios.tcgetattr(stdin.fileno()), original)
            finally:
                stop_event.set()
                if listener is not None:
                    listener.join(timeout=2)
                os.close(master)


class ScriptedQueue:
    """Advance a fake monotonic clock when a command or timeout arrives."""

    def __init__(self, events):
        self.events = iter(events)
        self.now = 0.0

    def get(self, *, timeout):
        if timeout > 0.1:
            raise AssertionError("timer should poll at most every 100 ms")
        self.now, command = next(self.events)
        if command is None:
            raise queue.Empty
        return command


class PauseTimerTest(unittest.TestCase):
    def simulate(self, events, seconds=10, **kwargs):
        commands = ScriptedQueue(events)
        with (
            patch("pomodoro.__main__.time.monotonic", side_effect=lambda: commands.now),
            patch("pomodoro.__main__.Progress") as progress_class,
        ):
            progress = progress_class.return_value.__enter__.return_value
            progress.add_task.return_value = 0
            result = run_phase("Work", seconds, commands, **kwargs)
            updates = [call.kwargs for call in progress.update.call_args_list]
        return result, updates

    def test_pause_freezes_elapsed_and_resume_excludes_paused_time(self):
        result, updates = self.simulate([
            (2, None),
            (3, "toggle_pause"),
            (8, None),
            (13, "toggle_pause"),
            (14, None),
            (20, None),
        ])
        self.assertTrue(result)
        self.assertEqual([u["completed"] for u in updates], [2, 3, 3, 3, 4, 10])
        self.assertIn("PAUSED", updates[1]["description"])
        self.assertEqual(updates[1]["description"], updates[2]["description"])
        self.assertNotIn("PAUSED", updates[3]["description"])
        self.assertEqual(updates[-1]["description"], "0:00:00")

    def test_extend_while_paused_does_not_resume_timer(self):
        result, updates = self.simulate([
            (2, "toggle_pause"),
            (3, "extend"),
            (5, "toggle_pause"),
            (18, None),
        ], extend_sec=5)
        self.assertTrue(result)
        self.assertEqual(updates[1]["total"], 15)
        self.assertEqual(updates[1]["completed"], 2)
        self.assertIn("PAUSED", updates[1]["description"])
        self.assertEqual(updates[-1]["completed"], 15)

    def test_quit_while_paused(self):
        with self.assertRaises(QuitSession):
            self.simulate([(2, "toggle_pause"), (3, "quit")])

    def test_abort_break_while_paused(self):
        result, updates = self.simulate(
            [(2, "toggle_pause"), (3, "extend")], abort_on_extend=True
        )
        self.assertFalse(result)
        self.assertIn("PAUSED", updates[-1]["description"])


if __name__ == "__main__":
    unittest.main()
