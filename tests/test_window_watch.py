import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import ambient_map  # noqa: E402
import window_watch  # noqa: E402


def log_with(rows):
    handle = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
    for stamp, load in rows:
        handle.write(json.dumps({"t": stamp, "load": load}) + "\n")
    handle.close()
    return handle.name


class WindowWatchTest(unittest.TestCase):
    """Named exits and provenance records: the watcher never leaves 'the unit exited' as the record."""

    def tearDown(self):
        for path in getattr(self, "paths", []):
            if os.path.exists(path):
                os.unlink(path)

    def temp_log(self, text):
        handle = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
        handle.write(text)
        handle.close()
        self.paths = getattr(self, "paths", []) + [handle.name]
        return handle.name

    def test_a_yes_gate_exits_window_open_with_row_and_share(self):
        now = time.time()
        path = log_with([(now - 300 + index * 5, 0.55) for index in range(60)])
        self.paths = [path]
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = window_watch.main(["--log", path, "--interval", "1", "--deadline", "60"])
        self.assertEqual(code, 0)
        self.assertIn("WINDOW OPEN afternoon", buffer.getvalue())
        self.assertIn("share=", buffer.getvalue())
        events = [item for item in ambient_map.load_jsonl(path, "ambient log")
                  if item.get("event") == "window-watch"]
        self.assertEqual([event["phase"] for event in events], ["started", "exit"])
        self.assertEqual(events[1]["outcome"], "window-open")
        self.assertEqual(events[1]["row"], "afternoon")
        # samples-only view: provenance records are invisible to the statistics
        self.assertEqual(len(ambient_map.load_records(path)), 60)

    def test_the_deadline_exit_is_window_unchanged_with_the_share_at_expiry(self):
        now = time.time()
        path = log_with([(now - 300 + index * 5, 1.60) for index in range(60)])
        self.paths = [path]
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = window_watch.main(["--log", path, "--interval", "1", "--deadline", "0"])
        self.assertEqual(code, 7)
        output = buffer.getvalue()
        self.assertIn("WINDOW UNCHANGED", output)
        self.assertIn("share=afternoon=0.00", output)
        self.assertIn("at expiry", output)
        self.assertIn("deadline", output)
        events = [item for item in ambient_map.load_jsonl(path, "ambient log")
                  if item.get("event") == "window-watch"]
        self.assertEqual(events[-1]["phase"], "exit")
        self.assertEqual(events[-1]["outcome"], "window-unchanged")
        self.assertIn("share", events[-1])

    def test_a_torn_ambient_line_is_a_named_refusal_not_a_traceback(self):
        path = self.temp_log(json.dumps({"t": time.time() - 60, "load": 0.5}) + "\n"
                             + '{"t": 1, "load": 0.')
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = window_watch.main(["--log", path, "--interval", "1", "--deadline", "60"])
        self.assertEqual(code, 6)
        output = buffer.getvalue()
        self.assertIn("REFUSED", output)
        self.assertIn("ambient log", output)
        self.assertIn("line 2", output)
        events = []
        with open(path) as handle:
            for number, line in enumerate(handle, 1):
                if number == 2:
                    continue                     # the torn line itself
                events.append(json.loads(line))
        events = [item for item in events if item.get("event") == "window-watch"]
        self.assertEqual(events[-1]["outcome"], "refused")
        self.assertIn("line 2", events[-1]["reason"])
        # the torn line is still the first bad line (newline guard keeps records separate)
        with self.assertRaises(ambient_map.PairRecordError) as caught:
            ambient_map.load_records(path)
        self.assertIn("line 2", str(caught.exception))
