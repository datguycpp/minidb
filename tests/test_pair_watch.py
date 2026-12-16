import json
import os
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import pair_watch  # noqa: E402


def write_log(rows):
    handle = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
    for stamp, load in rows:
        handle.write(json.dumps({"t": stamp, "load": load}) + "\n")
    handle.close()
    return handle.name


class PairWatchTest(unittest.TestCase):
    def setUp(self):
        self.now = time.time()
        self.cleanup = []
        import baseline_attempts
        handle = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
        handle.close()
        self.cleanup.append(handle.name)
        self._records = (pair_watch.PAIR_RECORD, baseline_attempts.PAIR_RECORD)
        pair_watch.PAIR_RECORD = baseline_attempts.PAIR_RECORD = handle.name

    def tearDown(self):
        import baseline_attempts
        pair_watch.PAIR_RECORD, baseline_attempts.PAIR_RECORD = self._records
        for path in self.cleanup:
            if os.path.exists(path):
                os.unlink(path)

    def ambient(self, rows):
        path = write_log(rows)
        self.cleanup.append(path)
        return path

    def watch_log(self):
        handle = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
        handle.close()
        self.cleanup.append(handle.name)
        return handle.name

    def test_the_box_lock_is_exclusive_and_self_releasing(self):
        # Two rows' bands overlap, so two watchers can read `yes` on the same stretch; the lock is what
        # keeps one pair from raising the load the other is measured under.
        sys.path.insert(0, os.path.join(ROOT, "tools"))
        import baseline_attempts
        path = os.path.join(tempfile.gettempdir(), "minidb-lock-test")
        first = baseline_attempts.acquire_lock(path)
        second = baseline_attempts.acquire_lock(path)
        try:
            self.assertIsNotNone(first)
            self.assertIsNone(second)                       # contended: the second caller is refused
        finally:
            baseline_attempts.release_lock(first)
        third = baseline_attempts.acquire_lock(path)
        self.assertIsNotNone(third)                         # released on close, no cleanup file needed
        baseline_attempts.release_lock(third)
        os.unlink(path)

    def test_a_complete_verdict_stops_the_watcher(self):
        # One miss at 03:00 must not become a pass hunt: the stop gate keys on the LAUNCH row, so a verdict
        # recorded against the captured identity (:0.41) still blocks the pending row (:0.38) that launched it.
        path = self.watch_log()
        with open(path, "w") as handle:
            handle.write(json.dumps({"launch_row": "gate3:d89f689+:0.38",
                                     "live_identity": "gate3:d89f689+:0.41",
                                     "pair_status": "complete", "verdict": "miss"}) + "\n")
        self.assertTrue(pair_watch.verdict_exists("gate3:d89f689+:0.38", path))
        self.assertFalse(pair_watch.verdict_exists("gate3:d89f689+:0.72", path))
        with open(path, "w") as handle:
            handle.write(json.dumps({"launch_row": "gate3:d89f689+:0.38",
                                     "pair_status": "baseline-only"}) + "\n")
        # REVERSED DELIBERATELY: a baseline-only pair is spend already made, so it blocks too. Re-entering
        # the window would re-measure the ceiling instead of completing the subject leg.
        self.assertTrue(pair_watch.verdict_exists("gate3:d89f689+:0.38", path))

    def test_the_watcher_only_spends_on_pending_rows(self):
        with self.assertRaises(SystemExit):
            pair_watch.row_band("gate1:d89f689:2.00")      # live row: not the watcher's business

    def test_a_busy_stretch_records_a_wait_and_spends_nothing(self):
        log = self.watch_log()
        quiet = self.ambient([(self.now - 300 + i * 5, 1.60) for i in range(60)])
        original = pair_watch.AMBIENT
        pair_watch.AMBIENT = quiet
        try:
            base, tol = pair_watch.row_band("gate3:d89f689+:0.38")
            self.assertEqual(pair_watch.poll("gate3:d89f689+:0.38", base, tol, dry_run=True,
                                             watch_log=log), "wait")
        finally:
            pair_watch.AMBIENT = original
        with open(log) as handle:
            self.assertEqual(json.loads(handle.read().strip())["action"], "wait")

    def test_a_complete_pair_without_a_verdict_does_not_stop_the_watcher(self):
        path = self.watch_log()
        with open(path, "w") as handle:
            handle.write(json.dumps({"launch_row": "gate3:d89f689+:0.38", "pair_status": "complete",
                                     "verdict": "undecided"}) + "\n")
        self.assertFalse(pair_watch.verdict_exists("gate3:d89f689+:0.38", path))

    def test_a_schedulable_stretch_would_launch_in_dry_run_and_launch_nothing(self):
        log = self.watch_log()
        path = self.ambient([(self.now - 300 + i * 5, 0.35) for i in range(60)])
        original = pair_watch.AMBIENT
        pair_watch.AMBIENT = path
        try:
            base, tol = pair_watch.row_band("gate3:d89f689+:0.38")
            self.assertEqual(pair_watch.poll("gate3:d89f689+:0.38", base, tol, dry_run=True,
                                             watch_log=log), "spent")
        finally:
            pair_watch.AMBIENT = original
        with open(log) as handle:
            entry = json.loads(handle.read().strip())
        self.assertEqual(entry["action"], "would-launch")
        self.assertEqual(entry["state"], "yes")
        # every poll line names the code that decided, so path-equality never has to stand in for
        # version-equality on a long-lived process
        self.assertIn("rev", entry)

    def test_a_harness_refusal_tag_lands_in_the_stop_record(self):
        # Exit 6's writers emit `refusal-tag: <tag>` alone on its own line; the watcher's stop line
        # carries it as its reason (and keeps the prose line as detail) instead of collapsing every
        # refusal into `unexpected-exit-6` / `instrument-refused`.
        log = self.watch_log()
        path = self.ambient([(self.now - 300 + i * 5, 0.35) for i in range(60)])
        original_ambient, original_run = pair_watch.AMBIENT, pair_watch.subprocess.run

        class Done:
            returncode = 6
            stdout = ("refusal-tag: frozen-worktree-absent\n"
                      "attempt 1: INSTRUMENT REFUSED (exit 6) — the capture cannot run this row at "
                      "all. frozen-runner: frozen-worktree-absent — /tmp/minidb-d89f689 does not "
                      "exist (tmp prune or fresh checkout).\n")
            stderr = ""

        pair_watch.AMBIENT = path
        pair_watch.subprocess.run = lambda *args, **kwargs: Done()
        try:
            base, tol = pair_watch.row_band("gate3:d89f689+:0.38")
            self.assertEqual(pair_watch.poll("gate3:d89f689+:0.38", base, tol, dry_run=False,
                                             watch_log=log), "stop")
        finally:
            pair_watch.AMBIENT, pair_watch.subprocess.run = original_ambient, original_run
        with open(log) as handle:
            rows = [json.loads(line) for line in handle if line.strip()]
        stop = [row for row in rows if row.get("action") == "stop"][-1]
        self.assertEqual(stop["reason"], "frozen-worktree-absent")
        self.assertIn("frozen-runner:", stop.get("detail", ""))

    def test_a_refusal_without_the_structured_line_falls_to_the_named_catch(self):
        # A future exit-6 writer outside refuse() is the one thing generation cannot foresee: it
        # lands in `instrument-refused`, a catch that names its own state rather than a dead branch.
        log = self.watch_log()
        path = self.ambient([(self.now - 300 + i * 5, 0.35) for i in range(60)])
        original_ambient, original_run = pair_watch.AMBIENT, pair_watch.subprocess.run

        class Done:
            returncode = 6
            stdout = "something refused with no structured line (tag=not-a-line)\n"
            stderr = ""

        pair_watch.AMBIENT = path
        pair_watch.subprocess.run = lambda *args, **kwargs: Done()
        try:
            base, tol = pair_watch.row_band("gate3:d89f689+:0.38")
            pair_watch.poll("gate3:d89f689+:0.38", base, tol, dry_run=False, watch_log=log)
        finally:
            pair_watch.AMBIENT, pair_watch.subprocess.run = original_ambient, original_run
        with open(log) as handle:
            stop = [json.loads(line) for line in handle if line.strip()][-1]
        self.assertEqual(stop["reason"], "instrument-refused")

    def test_an_unregistered_refusal_tag_lands_as_the_named_catch(self):
        # A fourth writer forging a syntactically valid tag: not a reason, the named catch, with the
        # offending value printed in the stop detail.
        log = self.watch_log()
        path = self.ambient([(self.now - 300 + i * 5, 0.35) for i in range(60)])
        original_ambient, original_run = pair_watch.AMBIENT, pair_watch.subprocess.run

        class Done:
            returncode = 6
            stdout = "refusal-tag: never-registered\nattempt 1: INSTRUMENT REFUSED (exit 6)\n"
            stderr = ""

        pair_watch.AMBIENT = path
        pair_watch.subprocess.run = lambda *args, **kwargs: Done()
        try:
            base, tol = pair_watch.row_band("gate3:d89f689+:0.38")
            pair_watch.poll("gate3:d89f689+:0.38", base, tol, dry_run=False, watch_log=log)
        finally:
            pair_watch.AMBIENT, pair_watch.subprocess.run = original_ambient, original_run
        with open(log) as handle:
            stop = [json.loads(line) for line in handle if line.strip()][-1]
        self.assertEqual(stop["reason"], "refusal-tag-unregistered")
        self.assertIn("never-registered", stop.get("detail", ""))

    def test_a_measured_baseline_also_blocks_a_relaunch(self):
        # The half-pair rule read backwards: a baseline-only pair is spend already made, so re-entering the
        # window would re-measure the ceiling instead of completing the subject leg.
        import json as _json
        import tempfile as _tempfile
        directory = _tempfile.mkdtemp()
        record_path = os.path.join(directory, "pairs.jsonl")
        with open(record_path, "w") as handle:
            handle.write(_json.dumps({"launch_row": "gate3:d89f689+:0.38",
                                      "pair_status": "baseline-only", "verdict": "undecided"}) + "\n")
        self.assertTrue(pair_watch.verdict_exists("gate3:d89f689+:0.38", record_path))
        # A different row is untouched by it.
        self.assertFalse(pair_watch.verdict_exists("gate3:d89f689+:0.72", record_path))


if __name__ == "__main__":
    unittest.main()
