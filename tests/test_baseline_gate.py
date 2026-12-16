import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import ambient_map  # noqa: E402
import baseline_attempts  # noqa: E402


def write_log(rows):
    handle = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
    for stamp, load in rows:
        handle.write(json.dumps({"t": stamp, "load": load}) + "\n")
    handle.close()
    return handle.name


class TrailingStateTest(unittest.TestCase):
    def setUp(self):
        self.now = time.time()
        self.paths = []
        # Tests must never write a production artifact: the pair record is a durable evidence file.
        handle = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
        handle.close()
        self.paths.append(handle.name)
        self._pair_record = baseline_attempts.PAIR_RECORD
        baseline_attempts.PAIR_RECORD = handle.name

    def tearDown(self):
        baseline_attempts.PAIR_RECORD = self._pair_record
        for path in self.paths:
            if os.path.exists(path):
                os.unlink(path)

    def log(self, rows):
        path = write_log(rows)
        self.paths.append(path)
        return path

    def test_a_quiet_stretch_is_schedulable(self):
        path = self.log([(self.now - 300 + i * 5, 0.55) for i in range(60)])
        self.assertEqual(ambient_map.trailing_state(path)["state"], "yes")

    def test_a_busy_stretch_is_not(self):
        path = self.log([(self.now - 300 + i * 5, 1.60) for i in range(60)])
        self.assertEqual(ambient_map.trailing_state(path)["state"], "no")

    def test_too_few_samples_is_insufficient_not_a_no(self):
        path = self.log([(self.now - 60 + i * 5, 0.55) for i in range(12)])
        self.assertEqual(ambient_map.trailing_state(path)["state"], "insufficient")

    def test_the_trailing_band_follows_the_row_not_a_constant(self):
        # A night row targets 0.38; judged against the 0.72 row's floor the night mode reads `no` by
        # construction, so the row that names the mode would refuse it. The band must come from the row.
        path = self.log([(self.now - 300 + i * 5, 0.35) for i in range(60)])
        self.assertEqual(ambient_map.trailing_state(path)["state"], "no")
        self.assertEqual(ambient_map.trailing_state(path, target=0.38, band=0.30)["state"], "yes")

    def test_the_night_row_is_pending_recurrence_with_its_own_band(self):
        sys.path.insert(0, os.path.join(ROOT, "tests", "skeptic"))
        from comparators import lookup
        entry, problem = lookup("gate3:d89f689+:0.38")
        self.assertEqual(problem[0], "pending")
        self.assertTrue(entry.get("pending_recurrence"))
        self.assertEqual(entry["target_load"], 0.38)
        self.assertLess(entry["target_load"] - entry["launch_tolerance"], 0.42)   # reaches below 0.72's floor

    def test_the_aggregate_rule_is_frozen_before_any_verdict_exists(self):
        # Amended from SINGLE_PASS before any verdict existed -- the two 11-25 baselines left
        # pair_status=baseline-only, so the freeze condition ("before the first verdict") still held
        # when the amendment landed. Two modes still produce two conditional verdicts; what changed is
        # that one pair is now evidence rather than a call, because a single point estimate cannot
        # settle a 2x claim at N=7.
        self.assertEqual(baseline_attempts.AGGREGATE_RULE, "N5_RATIO_MEDIAN_SPREAD")
        self.assertEqual(baseline_attempts.PAIR_SEQUENCE_LENGTH, 5)

    def test_a_verdict_is_labelled_by_the_mode_that_spent_it(self):
        path = self.log([(self.now - 300 + i * 5, 0.35) for i in range(60)])
        original = baseline_attempts.AMBIENT
        baseline_attempts.AMBIENT = path
        original_log = baseline_attempts.LOG
        baseline_attempts.LOG = os.devnull
        buffer = io.StringIO()
        try:
            with contextlib.redirect_stdout(buffer):
                baseline_attempts.main(["--simulate", "0", "--no-wait",
                                        "--comparator", "gate3:d89f689+:0.38",
                                        "--subject-comparator", "gate3:d89f689+:0.38"])
        finally:
            baseline_attempts.LOG = original_log
            baseline_attempts.AMBIENT = original
        output = buffer.getvalue()
        self.assertIn("mode=night", output)
        self.assertIn("CONDITIONAL on the night mode", output)

    def test_a_verdict_carries_both_legs_spreads(self):
        # The comparison is median-vs-median at N=7, so the spread is the only robustness information the
        # artifact can hold: a pass at 2% and a pass at 30% are different findings.
        path = self.log([(self.now - 300 + i * 5, 0.35) for i in range(60)])
        original = (baseline_attempts.AMBIENT, baseline_attempts.LOG, baseline_attempts.read_load,
                    baseline_attempts.read_loads, baseline_attempts.run_attempt)
        baseline_attempts.AMBIENT, baseline_attempts.LOG = path, os.devnull
        baseline_attempts.read_load = lambda: 0.38
        baseline_attempts.read_loads = lambda: (0.38, 0.38, 0.38)   # no real /proc read in a test
        calls = {"n": 0}

        def fake(number, spec, *extra, **kwargs):
            calls["n"] += 1
            loop = 1030.0 if calls["n"] == 1 else 900.0
            spread = 5.8 if calls["n"] == 1 else 3.1
            return ({"attempt": number, "exit": 0, "seconds": 1.0,
                     "values": {"loop": loop, "loop_spread": spread}}, "")

        baseline_attempts.run_attempt = fake
        buffer = io.StringIO()
        try:
            with contextlib.redirect_stdout(buffer):
                code = baseline_attempts.main(["--no-wait", "--comparator", "gate3:d89f689+:0.38",
                                               "--subject-comparator", "gate3:d89f689+:0.38"])
        finally:
            (baseline_attempts.AMBIENT, baseline_attempts.LOG, baseline_attempts.read_load,
             baseline_attempts.read_loads, baseline_attempts.run_attempt) = original
        output = buffer.getvalue()
        self.assertEqual(code, 0)
        # Amended with the rule: one pair is evidence, not the gate. 900 vs 1030 is a pair miss at
        # ratio 0.8738. And amended again with the hold: the emission rule is not frozen, so
        # RULE_LANDING_REV is None and no pair is admissible -- the sequence reads 0/5 even for a
        # pair that would otherwise count. `test_a_post_landing_pair_counts_in_its_sequence` covers
        # the 1/5 case with the boundary released.
        self.assertIn("pair_verdict=miss", output)
        self.assertIn("pair_ratio=0.8738", output)
        self.assertIn("sequence=0/5", output)
        self.assertIn("spreads=5.8%/3.1%", output)
        self.assertIn("hold: rule-not-frozen", output)
        self.assertNotIn("gate 3 miss", output)

    def test_a_held_pair_stamps_rule_not_frozen_in_the_ledger(self):
        path = self.log([(self.now - 300 + i * 5, 0.35) for i in range(60)])
        original = (baseline_attempts.AMBIENT, baseline_attempts.LOG)
        baseline_attempts.AMBIENT, baseline_attempts.LOG = path, os.devnull
        buffer = io.StringIO()
        try:
            with contextlib.redirect_stdout(buffer):
                baseline_attempts.main(["--simulate", "0", "--no-wait",
                                        "--comparator", "gate3:d89f689+:0.38",
                                        "--subject-comparator", "gate3:d89f689+:0.38"])
        finally:
            baseline_attempts.AMBIENT, baseline_attempts.LOG = original
        with open(baseline_attempts.PAIR_RECORD) as handle:
            rows = [json.loads(line) for line in handle if line.strip()]
        self.assertEqual(rows[-1]["hold"], "rule-not-frozen")
        self.assertIsNone(rows[-1]["rule_landing_rev"])
        self.assertFalse(rows[-1]["rev_admissible"])
        self.assertTrue(rows[-1].get("id"), "the pair writer stamps an id: audits join on it")

    def test_a_post_landing_pair_counts_in_its_sequence(self):
        # With the boundary released (a landing rev set and a clean tree) the same pair reads 1/5.
        import subprocess
        head = subprocess.run(["git", "-C", ROOT, "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        path = self.log([(self.now - 300 + i * 5, 0.35) for i in range(60)])
        original = (baseline_attempts.AMBIENT, baseline_attempts.LOG, baseline_attempts.read_load,
                    baseline_attempts.read_loads, baseline_attempts.run_attempt,
                    baseline_attempts.tree_dirty, baseline_attempts.RULE_LANDING_REV)
        baseline_attempts.AMBIENT, baseline_attempts.LOG = path, os.devnull
        baseline_attempts.read_load = lambda: 0.38
        baseline_attempts.read_loads = lambda: (0.38, 0.38, 0.38)
        baseline_attempts.tree_dirty = lambda: False
        baseline_attempts.RULE_LANDING_REV = head
        calls = {"n": 0}

        def fake(number, spec, *extra, **kwargs):
            calls["n"] += 1
            return ({"attempt": number, "exit": 0, "seconds": 1.0,
                     "values": {"loop": 1030.0 if calls["n"] == 1 else 900.0, "loop_spread": 5.8}}, "")

        baseline_attempts.run_attempt = fake
        buffer = io.StringIO()
        try:
            with contextlib.redirect_stdout(buffer):
                baseline_attempts.main(["--no-wait", "--comparator", "gate3:d89f689+:0.38",
                                        "--subject-comparator", "gate3:d89f689+:0.38"])
        finally:
            (baseline_attempts.AMBIENT, baseline_attempts.LOG, baseline_attempts.read_load,
             baseline_attempts.read_loads, baseline_attempts.run_attempt,
             baseline_attempts.tree_dirty, baseline_attempts.RULE_LANDING_REV) = original
        self.assertIn("sequence=1/5", buffer.getvalue())

    def test_the_emission_stamp_is_final_and_never_re_admitted(self):
        # A pair measured at the landing rev WHILE the rule was unwritten is stamped false at
        # emission. If admissibility were re-derived from `rev` at the next emission it would count
        # once the boundary is set -- the landing procedure laundering its own past. It must not.
        head = subprocess.run(["git", "-C", ROOT, "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        pre = {"launch_row": "gate3:d89f689+:0.38", "pair_status": "complete",
               "pair_verdict": "pass", "ratio": 0.4, "rev": head, "dirty": False,
               "rev_admissible": False, "simulated": False}
        with open(baseline_attempts.PAIR_RECORD, "a") as handle:
            handle.write(json.dumps(pre) + "\n")
        path = self.log([(self.now - 300 + i * 5, 0.35) for i in range(60)])
        original = (baseline_attempts.AMBIENT, baseline_attempts.LOG, baseline_attempts.read_load,
                    baseline_attempts.read_loads, baseline_attempts.run_attempt,
                    baseline_attempts.tree_dirty, baseline_attempts.RULE_LANDING_REV)
        baseline_attempts.AMBIENT, baseline_attempts.LOG = path, os.devnull
        baseline_attempts.read_load = lambda: 0.38
        baseline_attempts.read_loads = lambda: (0.38, 0.38, 0.38)
        baseline_attempts.tree_dirty = lambda: False
        baseline_attempts.RULE_LANDING_REV = head
        calls = {"n": 0}

        def fake(number, spec, *extra, **kwargs):
            calls["n"] += 1
            return ({"attempt": number, "exit": 0, "seconds": 1.0,
                     "values": {"loop": 1030.0 if calls["n"] == 1 else 900.0, "loop_spread": 5.8}}, "")

        baseline_attempts.run_attempt = fake
        buffer = io.StringIO()
        try:
            with contextlib.redirect_stdout(buffer):
                baseline_attempts.main(["--no-wait", "--comparator", "gate3:d89f689+:0.38",
                                        "--subject-comparator", "gate3:d89f689+:0.38"])
        finally:
            (baseline_attempts.AMBIENT, baseline_attempts.LOG, baseline_attempts.read_load,
             baseline_attempts.read_loads, baseline_attempts.run_attempt,
             baseline_attempts.tree_dirty, baseline_attempts.RULE_LANDING_REV) = original
        self.assertIn("sequence=1/5", buffer.getvalue())
        self.assertNotIn("sequence=2/5", buffer.getvalue())

    def test_a_stale_log_is_stale(self):
        path = self.log([(self.now - 10 ** 5, 0.55)])
        self.assertEqual(ambient_map.trailing_state(path)["state"], "stale")

    def test_the_harness_refuses_to_wait_in_an_unschedulable_mode(self):
        # The two-gate rule is enforced in the tool, not only in the ruling: a busy stretch exits 4 before
        # any attempt is spent, even though the pointwise gate would admit any single dip inside it.
        path = self.log([(self.now - 300 + i * 5, 1.60) for i in range(60)])
        original = baseline_attempts.AMBIENT
        baseline_attempts.AMBIENT = path
        try:
            self.assertEqual(baseline_attempts.main(["--simulate", "0", "--no-wait",
                                                     "--comparator", "gate3:d89f689+:0.38"]), 4)
        finally:
            baseline_attempts.AMBIENT = original

    def test_a_mode_flip_during_the_wait_aborts_the_attempt(self):
        # Precondition passes, then the stretch flips while the harness waits: the second evaluation is the
        # one that guards the spend, so the attempt is aborted rather than launched on a stale `yes`.
        path = self.log([(self.now - 300 + i * 5, 0.55) for i in range(60)])
        original = baseline_attempts.AMBIENT
        baseline_attempts.AMBIENT = path
        states = [{"state": "yes", "share": 1.0, "n": 60, "age": 5.0},
                  {"state": "no", "share": 0.2, "n": 60, "age": 5.0}]
        original_gate = baseline_attempts.mode_state
        baseline_attempts.mode_state = lambda *a, **k: states.pop(0) if len(states) > 1 else states[0]
        try:
            self.assertEqual(baseline_attempts.main(["--simulate", "0", "--no-wait",
                                                     "--log", os.devnull]), 3)
        finally:
            baseline_attempts.mode_state = original_gate
            baseline_attempts.AMBIENT = original

    def test_an_aborted_subject_leg_leaves_a_valid_baseline(self):
        # The pair is two spends. If the stretch ends between the legs, the baseline is NOT void: it is a
        # baseline-only half-pair, the ceiling still derives from it, and the subject follows in the next
        # matched stretch with the gap printed.
        path = self.log([(self.now - 300 + i * 5, 0.55) for i in range(60)])
        original = baseline_attempts.AMBIENT
        baseline_attempts.AMBIENT = path
        states = [{"state": "yes", "share": 1.0, "n": 60, "age": 5.0},
                  {"state": "yes", "share": 1.0, "n": 60, "age": 5.0},
                  {"state": "no", "share": 0.2, "n": 60, "age": 5.0}]
        original_gate, original_log = baseline_attempts.mode_state, baseline_attempts.LOG
        baseline_attempts.mode_state = lambda *a, **k: states.pop(0) if len(states) > 1 else states[0]
        baseline_attempts.LOG = os.devnull
        buffer = io.StringIO()
        try:
            with contextlib.redirect_stdout(buffer):
                code = baseline_attempts.main(["--simulate", "0", "--no-wait",
                                               "--comparator", "gate3:d89f689+:0.38",
                                               "--subject-comparator", "gate3:d89f689+:0.38"])
            self.assertEqual(code, 0)                       # a baseline was obtained
            self.assertIn("pair=baseline-only", buffer.getvalue())
        finally:
            baseline_attempts.mode_state, baseline_attempts.LOG = original_gate, original_log
            baseline_attempts.AMBIENT = original

    def test_a_subject_leg_on_a_quiet_stretch_completes_the_pair(self):
        path = self.log([(self.now - 300 + i * 5, 0.55) for i in range(60)])
        original = baseline_attempts.AMBIENT
        baseline_attempts.AMBIENT = path
        original_log = baseline_attempts.LOG
        baseline_attempts.LOG = os.devnull
        buffer = io.StringIO()
        try:
            with contextlib.redirect_stdout(buffer):
                code = baseline_attempts.main(["--simulate", "0", "--no-wait",
                                               "--comparator", "gate3:d89f689+:0.38",
                                               "--subject-comparator", "gate3:d89f689+:0.38"])
            self.assertEqual(code, 0)
            self.assertIn("pair=complete", buffer.getvalue())
        finally:
            baseline_attempts.LOG = original_log
            baseline_attempts.AMBIENT = original

    def test_the_harness_proceeds_in_a_schedulable_mode(self):
        path = self.log([(self.now - 300 + i * 5, 0.55) for i in range(60)])
        original_ambient, original_log = baseline_attempts.AMBIENT, baseline_attempts.LOG
        baseline_attempts.AMBIENT, baseline_attempts.LOG = path, os.devnull
        try:
            self.assertEqual(baseline_attempts.main(["--simulate", "0", "--no-wait",
                                                     "--comparator", "gate3:d89f689+:0.38"]), 0)
        finally:
            baseline_attempts.AMBIENT, baseline_attempts.LOG = original_ambient, original_log


class AttemptRecordAttributionTest(unittest.TestCase):
    """The attempt record must name the row it measured, or the horizon cannot credit the series.

    The consumer test (test_ambient_modes) passed for a month against a `comparator` field the producer
    never wrote: the record on disk was the only place the gap showed, as `measured=0` over two accepted
    series and an "instrument unable" sentence the numbers falsified. This asserts the producer's half.
    """

    STUB = ("import sys\n"
            "print('LOOP n=7 ms: [1.0, 1.1, 1.2] median=1.1 min=1.0 max=1.2 spread=18.2%')\n"
            "print('comparator=%s reading=0.38 delta=0.00 match=yes')\n")

    def test_an_attempt_record_names_its_comparator(self):
        directory = tempfile.mkdtemp()
        stub = os.path.join(directory, "stub_capture.py")
        with open(stub, "w") as handle:
            handle.write(self.STUB)
        original = baseline_attempts.CAPTURE
        baseline_attempts.CAPTURE = stub
        try:
            record, _text = baseline_attempts.run_attempt(1, "gate3:d89f689+:0.38")
        finally:
            baseline_attempts.CAPTURE = original
        self.assertEqual(record["comparator"], "gate3:d89f689+:0.38")
        self.assertEqual(record["values"]["loop"], 1.1)
        # And the consumer credits it: one series, one row, nothing unattributed.
        attempts = os.path.join(directory, "attempts.jsonl")
        with open(attempts, "w") as handle:
            handle.write(json.dumps(record) + "\n")
        _forwards, total, _returned, by_row = ambient_map.forward_counts(
            os.path.join(directory, "no-watch.jsonl"), attempts)
        self.assertEqual(total, 1)
        self.assertEqual(by_row, {"gate3:d89f689+:0.38": 1})
        self.assertNotIn(ambient_map.UNATTRIBUTED, by_row)


class PairSequenceTest(unittest.TestCase):
    """N=5 consecutive admissible ratios, with a discard RESETTING the sequence rather than being
    skipped. Skipping would let five pairs accumulate across hours of changing conditions and make
    "consecutive" negotiable after the numbers exist."""

    def pair(self, **overrides):
        entry = {"pair_status": "complete", "pair_verdict": "pass", "ratio": 0.4, "simulated": False}
        entry.update(overrides)
        return entry

    def test_five_consecutive_admissible_pairs_accumulate(self):
        self.assertEqual(len(baseline_attempts.pair_sequence([self.pair() for _ in range(5)])), 5)

    def test_only_the_trailing_five_are_kept(self):
        self.assertEqual(len(baseline_attempts.pair_sequence([self.pair() for _ in range(9)])), 5)

    def test_a_discard_resets_the_sequence(self):
        records = [self.pair() for _ in range(4)] + [{"pair_status": "discarded"}] + [self.pair()]
        self.assertEqual(len(baseline_attempts.pair_sequence(records)), 1)

    def test_a_baseline_only_pair_resets_the_sequence(self):
        records = [self.pair(), {"pair_status": "baseline-only"}, self.pair()]
        self.assertEqual(len(baseline_attempts.pair_sequence(records)), 1)

    def test_a_simulated_pair_is_never_admissible(self):
        # Its subject gate compares the captured load against itself, so it passes unconditionally.
        records = [self.pair() for _ in range(4)] + [self.pair(simulated=True)]
        self.assertEqual(len(baseline_attempts.pair_sequence(records)), 0)

    def test_a_sequence_is_scoped_to_one_row(self):
        # A night pair and an afternoon pair must never count toward the same five: the two bands have
        # different load distributions by construction, so a cross-band mix would be judged on one
        # median+spread and labelled with whichever mode emitted fifth.
        records = ([self.pair(launch_row="gate3:d89f689+:0.38") for _ in range(3)]
                   + [self.pair(launch_row="gate3:d89f689+:0.72") for _ in range(2)])
        self.assertEqual(len(baseline_attempts.pair_sequence(records, row="gate3:d89f689+:0.38")), 3)
        self.assertEqual(len(baseline_attempts.pair_sequence(records, row="gate3:d89f689+:0.72")), 2)

    def test_a_discard_in_one_band_does_not_reset_the_other(self):
        night = ([self.pair(launch_row="night") for _ in range(2)]
                 + [{"launch_row": "night", "pair_status": "discarded"}]
                 + [self.pair(launch_row="night")])
        afternoon = [self.pair(launch_row="afternoon") for _ in range(4)]
        mixed = night + afternoon
        self.assertEqual(len(baseline_attempts.pair_sequence(mixed, row="night")), 1)
        self.assertEqual(len(baseline_attempts.pair_sequence(mixed, row="afternoon")), 4)


class TornLedgerTest(unittest.TestCase):
    """A torn ledger line is refused with its number in every reader -- never skipped.

    A skip would shrink the sequence (4/5, undecided, the watcher continues) and shift any
    n-dependent threshold computed over the ledger, with nothing printing a difference.
    """

    def torn(self):
        directory = tempfile.mkdtemp()
        path = os.path.join(directory, "pairs.jsonl")
        with open(path, "w") as handle:
            handle.write(json.dumps({"launch_row": "gate3:d89f689+:0.38", "pair_status": "complete",
                                     "verdict": "pass", "pair_verdict": "pass", "ratio": 0.4}) + "\n")
            handle.write('{"launch_row": "gate3:d89f689+:0.38", "pair_st')   # torn final line
        return path

    def test_baseline_attempts_refuses_with_the_line_number(self):
        path = self.torn()
        with self.assertRaises(ambient_map.PairRecordError) as caught:
            baseline_attempts.load_pairs(path)
        self.assertIn("line 2", str(caught.exception))

    def test_pair_watch_refuses(self):
        import pair_watch
        with self.assertRaises(ambient_map.PairRecordError):
            pair_watch.verdict_exists("gate3:d89f689+:0.38", self.torn())

    def test_the_horizon_reader_refuses(self):
        with self.assertRaises(ambient_map.PairRecordError):
            ambient_map.completed_pairs(self.torn())

    def test_a_torn_ambient_line_refuses_the_harness_with_its_tag(self):
        # The harness's pre-gate reads the ambient log through the same strict reader: a torn line
        # exits 6 with the tag at origin (ambient-log-torn), not a traceback or a thinned gate.
        directory = tempfile.mkdtemp()
        ambient = os.path.join(directory, "ambient.jsonl")
        with open(ambient, "w") as handle:
            handle.write(json.dumps({"t": time.time(), "load": 0.30}) + "\n")
            handle.write('{"t": 1, "load": 0.')       # torn line 2
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured):
            code = baseline_attempts.main(["--simulate", "0", "--ambient", ambient])
        self.assertEqual(code, 6)
        text = captured.getvalue()
        self.assertIn("refusal-tag: ambient-log-torn", text)
        self.assertIn("ambient log", text)
        self.assertIn("line 2", text)
        self.assertIn("quarantine --from-line 2", text)      # recovery recipe names the tool
        self.assertIn("--by <seat>", text)

    def test_a_ledger_stop_is_recorded_with_its_row_and_never_launches(self):
        # Every other stop stamps the watch log; this one used to print and return, leaving the
        # horizon's liveness counts unable to tell a stood-down watcher from one that never launched.
        import pair_watch
        directory = tempfile.mkdtemp()
        watch_log = os.path.join(directory, "watch.jsonl")
        ambient = os.path.join(directory, "ambient.jsonl")
        now = time.time()
        with open(ambient, "w") as handle:
            for index in range(60):
                handle.write(json.dumps({"t": now - 300 + index * 5, "load": 0.35}) + "\n")
        originals = (pair_watch.PAIR_RECORD, pair_watch.AMBIENT)
        pair_watch.PAIR_RECORD, pair_watch.AMBIENT = self.torn(), ambient
        try:
            code = pair_watch.main(["--comparator", "gate3:d89f689+:0.38", "--once",
                                    "--log", watch_log])
        finally:
            pair_watch.PAIR_RECORD, pair_watch.AMBIENT = originals
        self.assertEqual(code, 0)
        with open(watch_log) as handle:
            lines = [json.loads(line) for line in handle if line.strip()]
        self.assertEqual([line["action"] for line in lines], ["stop"])   # pre-launch: nothing dangles
        self.assertEqual(lines[0]["reason"], "ledger-refused")
        self.assertEqual(lines[0]["row"], "gate3:d89f689+:0.38")
        self.assertIn("t_end", lines[0])
        # qa's check: a stop line is not a forward, so the count falls for the honest reason.
        forwards, _measured, _returned, _by_row = ambient_map.forward_counts(
            watch_log, os.path.join(directory, "no-attempts.jsonl"))
        self.assertEqual(forwards, {})


class FrozenRunTest(unittest.TestCase):
    """The baseline leg must run the frozen engine, and the stamp it produces must reach the record."""

    DIGEST = "a" * 64

    def stub_runner(self, directory):
        path = os.path.join(directory, "stub_runner.py")
        with open(path, "w") as handle:
            handle.write(
                "import sys\n"
                "print('frozen-runner: engine=/frozen/minidb/engine.py')\n"
                "print('frozen-runner: engine_sha256=%s')\n" % self.DIGEST)
            handle.write(
                "print('frozen-runner: script=deadbeef')\n"
                "print('frozen-runner: runner=cafe1234')\n"
                "print('frozen-runner: fixture_pin=bytes=12288 sha256=%s')\n" % self.DIGEST)
            handle.write(
                "print('argv=' + ' '.join(sys.argv[1:]))\n"
                "print('LOOP n=7 ms: [2.0, 2.1] median=2.1 min=2.0 max=2.1 spread=4.8%')\n")
        return path

    def test_the_baseline_leg_runs_through_the_frozen_runner(self):
        directory = tempfile.mkdtemp()
        original = (baseline_attempts.FROZEN_RUNNER, baseline_attempts.FROZEN_WORKTREE)
        baseline_attempts.FROZEN_RUNNER = self.stub_runner(directory)
        baseline_attempts.FROZEN_WORKTREE = "/frozen"
        try:
            record, text = baseline_attempts.run_attempt(1, "gate3:d89f689+:0.38")
        finally:
            baseline_attempts.FROZEN_RUNNER, baseline_attempts.FROZEN_WORKTREE = original
        self.assertEqual(record["leg"], "baseline")
        self.assertEqual(record["engine"], "/frozen/minidb/engine.py")
        self.assertEqual(record["engine_sha256"], self.DIGEST)
        self.assertEqual(record["fixture_pin"], "12288 sha256=" + self.DIGEST)
        # The capture's own argv has to reach it through the runner, or the frozen leg runs all three
        # series and skips its comparator gate.
        self.assertIn("--worktree /frozen", text)
        self.assertIn("--series LOOP", text)
        self.assertIn("--comparator gate3:d89f689+:0.38", text)

    def test_the_subject_leg_stays_on_head(self):
        directory = tempfile.mkdtemp()
        stub = os.path.join(directory, "stub_capture.py")
        with open(stub, "w") as handle:
            handle.write("import sys\nprint('argv=' + ' '.join(sys.argv[1:]))\n")
        original = (baseline_attempts.CAPTURE, baseline_attempts.FROZEN_RUNNER)
        baseline_attempts.CAPTURE = stub
        baseline_attempts.FROZEN_RUNNER = "/nonexistent/runner.py"
        try:
            record, text = baseline_attempts.run_attempt("subject", "gate3:d89f689+:0.38", leg="subject")
        finally:
            baseline_attempts.CAPTURE, baseline_attempts.FROZEN_RUNNER = original
        self.assertEqual(record["leg"], "subject")
        self.assertNotIn("engine_sha256", record)
        self.assertNotIn("--worktree", text)


class RuleBoundaryHoldTest(unittest.TestCase):
    """The hold that keeps an unruled verdict from landing: no landing rev, no admissible pair."""

    def head(self, parent=False):
        ref = "HEAD~1" if parent else "HEAD"
        return subprocess.run(["git", "-C", ROOT, "rev-parse", "--short", ref],
                              capture_output=True, text=True).stdout.strip()

    def test_no_pair_is_admissible_until_the_rule_lands(self):
        self.assertIsNone(baseline_attempts.RULE_LANDING_REV)
        self.assertFalse(baseline_attempts.rev_admissible(self.head()))

    def test_the_boundary_is_ancestry_self_inclusive_and_not_string_order(self):
        head, parent = self.head(), self.head(parent=True)
        self.assertTrue(baseline_attempts.rev_admissible(head, landing=head))     # self-inclusive
        self.assertTrue(baseline_attempts.rev_admissible(head, landing=parent))
        self.assertFalse(baseline_attempts.rev_admissible(parent, landing=head))

    def test_a_dirty_tree_or_unknown_stamp_is_inadmissible(self):
        landing = self.head()
        self.assertFalse(baseline_attempts.rev_admissible(self.head(), dirty=True, landing=landing))
        self.assertFalse(baseline_attempts.rev_admissible("deadbeef", landing=landing))
        self.assertFalse(baseline_attempts.rev_admissible("unknown", landing=landing))
        self.assertFalse(baseline_attempts.rev_admissible("", landing=landing))

    def test_a_pair_below_the_boundary_voids_the_run(self):
        pair = {"pair_status": "complete", "pair_verdict": "pass", "ratio": 0.4, "launch_row": "r"}
        records = [pair, pair, dict(pair, rev="old")]
        sequence = baseline_attempts.pair_sequence(records, row="r",
                                                   admissible=lambda e: e.get("rev") != "old")
        self.assertEqual(len(sequence), 0)     # an ineligible pair resets, it is not skipped

    def test_a_token_without_a_resolvable_boundary_is_a_red_suite(self):
        # Mirror of the second lock: a landing that writes the token into a note but leaves
        # RULE_LANDING_REV unset (or set to something that does not resolve to one commit) must fail
        # HERE -- otherwise the gate deadlocks in silence with a green suite.
        sys.path.insert(0, os.path.join(ROOT, "tests", "skeptic"))
        from comparators import COMPARATORS
        token = baseline_attempts.EMISSION_HOLD_TOKEN
        holders = [identity for identity, entry in COMPARATORS.items()
                   if token in (entry.get("note") or "")]
        if not holders:
            return                       # hold armed: no note carries the token yet, nothing to convert
        landing = baseline_attempts.RULE_LANDING_REV
        self.assertIsNotNone(landing, "note carries %s but RULE_LANDING_REV is None" % token)
        self.assertIsNotNone(baseline_attempts._resolve_commit(landing),
                             "RULE_LANDING_REV %r does not resolve uniquely to a commit" % (landing,))

    def test_the_emission_gate_is_armed_until_the_token_is_in_the_note(self):
        # The hold token is the sentinel the rule's landing writes into the row note; absent today,
        # so a verdict cannot be emitted even if RULE_LANDING_REV were set.
        self.assertFalse(baseline_attempts.emission_rule_frozen("gate3:d89f689+:0.38"))
        self.assertFalse(baseline_attempts.emission_rule_frozen("gate3:d89f689+:0.72"))


class VerdictAuditStampPinTest(unittest.TestCase):
    """A verdict-shaped record whose audit chain is absent or incomplete is a loud-pending red.

    The audit is joined TO the verdict (the ledger is append-only and audits happen after the verdict),
    so the pin reads the chain by `id` -> `audit_of`, never an inline `audit` object.
    """

    def test_every_verdict_shaped_record_carries_a_complete_audit_chain(self):
        path = baseline_attempts.PAIR_RECORD
        if not os.path.exists(path):
            return
        problems = baseline_attempts.audit_chain_problems(baseline_attempts.ledger_rows(path))
        self.assertEqual(problems, [], "\n".join(problems))

    def _write_verdict(self, path, verdict_id="v-1"):
        with open(path, "w") as handle:
            handle.write(json.dumps({"id": verdict_id, "verdict": "pass", "launch_row": "r"}) + "\n")
        return baseline_attempts.verdict_digest(path, verdict_id)

    def test_the_audit_writer_produces_a_chain_the_pin_accepts(self):
        # Drive the real path: verdict line with an id, record_audit() appends, the pin reads green.
        directory = tempfile.mkdtemp()
        path = os.path.join(directory, "pairs.jsonl")
        digest = self._write_verdict(path)
        self.assertTrue(baseline_attempts.audit_chain_problems(
            baseline_attempts.ledger_rows(path)))                     # no audit joined -> red
        baseline_attempts.record_audit(path, "v-1", "pass", ["n", "r"], None, ["qa", "research"], digest)
        self.assertEqual(baseline_attempts.audit_chain_problems(
            baseline_attempts.ledger_rows(path)), [])
        baseline_attempts.record_audit(path, "v-1", "pass", ["n", "r"], None, ["research"], digest,
                                       solo_by="qa", upgrade=True)
        self.assertEqual(baseline_attempts.audit_chain_problems(
            baseline_attempts.ledger_rows(path)), [])

    def test_a_digest_from_another_verdict_reds_with_both_digests_printed(self):
        # A hand-copied audit_of that lands on the wrong verdict: the digest binds content to referent.
        directory = tempfile.mkdtemp()
        path = os.path.join(directory, "pairs.jsonl")
        digest_a = self._write_verdict(path, "v-a")
        with open(path, "a") as handle:
            handle.write(json.dumps({"id": "v-b", "verdict": "pass", "launch_row": "r"}) + "\n")
        # audit claims to be about v-b but carries v-a's digest (the copy-paste)
        baseline_attempts.record_audit(path, "v-a", "pass", ["n"], None, ["qa"], digest_a)
        baseline_attempts.record_audit(path, "v-b", "pass", ["n"], None, ["qa"], digest_a)
        problems = baseline_attempts.audit_chain_problems(baseline_attempts.ledger_rows(path))
        matched = [p for p in problems if "audited_digest mismatch" in p and "audit_of v-b" in p]
        self.assertTrue(matched, problems)
        self.assertIn("expected: " + baseline_attempts.verdict_digest(path, "v-b"), matched[0])
        self.assertIn("stamped: " + digest_a, matched[0])

    def test_an_orphaned_audit_is_counted_not_redded(self):
        directory = tempfile.mkdtemp()
        path = os.path.join(directory, "pairs.jsonl")
        digest = self._write_verdict(path)
        baseline_attempts.record_audit(path, "v-1", "pass", ["n"], None, ["qa"], digest)
        baseline_attempts.record_audit(path, "v-typo", "pass", ["n"], None, ["qa"], digest)
        entries = [entry for entry, _digest in baseline_attempts.ledger_rows(path)]
        self.assertEqual(baseline_attempts.audit_chain_problems(baseline_attempts.ledger_rows(path)), [])
        counts = baseline_attempts.audit_counts(entries)
        self.assertEqual(counts["orphans"], 1)
        self.assertEqual(counts["verdicts"], 1)

    def test_a_solo_stamp_flags_upgrade_owed_and_a_later_record_clears_it(self):
        directory = tempfile.mkdtemp()
        path = os.path.join(directory, "pairs.jsonl")
        digest = self._write_verdict(path)
        baseline_attempts.record_audit(path, "v-1", "pass", ["n", "r"], None, ["qa"], digest,
                                       solo_by="qa")
        entries = [entry for entry, _digest in baseline_attempts.ledger_rows(path)]
        self.assertEqual(baseline_attempts.audit_counts(entries),
                         {"verdicts": 1, "solo": 1, "upgrade_owed": 1, "orphans": 0})
        baseline_attempts.record_audit(path, "v-1", "pass", ["n", "r"], None, ["qa", "research"], digest,
                                       upgrade=True)
        entries = [entry for entry, _digest in baseline_attempts.ledger_rows(path)]
        self.assertEqual(baseline_attempts.audit_counts(entries),
                         {"verdicts": 1, "solo": 0, "upgrade_owed": 0, "orphans": 0})


class FrozenEnginePinTest(unittest.TestCase):
    """Refusals are discard-only, so they can land before any capture: they admit nothing."""

    def require(self):
        sys.path.insert(0, os.path.join(ROOT, "tests", "skeptic"))
        import run_frozen_baseline
        return run_frozen_baseline

    def test_a_matching_engine_returns_its_hash(self):
        directory = tempfile.mkdtemp()
        path = os.path.join(directory, "engine.py")
        with open(path, "wb") as handle:
            handle.write(b"print('engine')\n")
        expected = hashlib.sha256(b"print('engine')\n").hexdigest()
        self.assertEqual(self.require().verify_engine(path, expected), expected)

    def test_a_drifted_engine_refuses_and_prints_both_hashes(self):
        directory = tempfile.mkdtemp()
        path = os.path.join(directory, "engine.py")
        with open(path, "wb") as handle:
            handle.write(b"print('not the frozen engine')\n")
        expected = "b" * 64
        with self.assertRaises(SystemExit) as caught:
            self.require().verify_engine(path, expected)
        self.assertEqual(caught.exception.code, 6)

    def test_an_unreadable_engine_refuses_instead_of_skipping(self):
        with self.assertRaises(SystemExit) as caught:
            self.require().verify_engine(os.path.join(tempfile.mkdtemp(), "absent.py"), "c" * 64)
        self.assertEqual(caught.exception.code, 6)   # unverifiable never passes

    def test_the_seam_accepts_only_generated_tags_and_names_the_rest(self):
        # One extractor: `refusal-tag: <tag>` alone on its own line; a tag must be a member of the
        # generated domain (or a seam catch); prose mentions are not tags; multiples are a refusal.
        self.assertEqual(baseline_attempts.refusal_seam(
            "noise\nrefusal-tag: worktree-dirty\nfrozen-runner: WORKTREE DIRTY — ...\n"), "worktree-dirty")
        self.assertIsNone(baseline_attempts.refusal_seam(
            "attempt 1: INSTRUMENT REFUSED tag=worktree-dirty — prose mention"))
        self.assertIsNone(baseline_attempts.refusal_seam("refusal-tag: not a tag with spaces"))
        self.assertIsNone(baseline_attempts.refusal_seam(""))
        # A fourth writer forging a name outside the domain: named catch, not a reason.
        self.assertEqual(baseline_attempts.refusal_seam("refusal-tag: whatever\nprose\n"),
                         "refusal-tag-unregistered")
        # One structured line per exit-6 chain: two lines are a named refusal, not first-match-wins.
        self.assertEqual(baseline_attempts.refusal_seam(
            "refusal-tag: worktree-dirty\nrefusal-tag: engine-drift\n"), "refusal-tag-multiple")
        # A relayed catch name is allowed through the seam.
        self.assertEqual(baseline_attempts.refusal_seam("refusal-tag: instrument-refused\n"),
                         "instrument-refused")

    def test_the_refusal_tag_domain_is_generated_from_the_three_writers(self):
        # Generated by an AST walk over refuse(<literal>, ...) in the runner, the capture and the
        # harness -- not a curated list; a non-literal tag raises, an empty domain raises.
        domain = baseline_attempts.refusal_tag_domain()
        self.assertIn("frozen-worktree-absent", domain)
        self.assertIn("worktree-dirty", domain)
        self.assertIn("comparator-pending", domain)
        self.assertIn("ledger-refused", domain)
        self.assertIn("emission-rule-not-frozen", domain)
        self.assertNotIn("instrument-refused", domain)      # catch names are not writer tags
        with self.assertRaises(ValueError):
            baseline_attempts.refusal_tag_domain([os.path.join(ROOT, "no-such-writer.py")])

    def test_the_emitted_structured_line_parses_back_to_its_tag(self):
        # The extraction seam pinned against the genuine emission: the runner refuses, its stderr
        # carries the structured line, and refusal_tag_from reads the same tag back.
        module = self.require()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as caught:
                module.main(["--worktree", os.path.join(tempfile.mkdtemp(), "minidb-pruned")])
        self.assertEqual(caught.exception.code, 6)
        self.assertEqual(baseline_attempts.refusal_seam(err.getvalue()), "frozen-worktree-absent")

    def test_an_absent_worktree_refuses_with_the_recreation_command_and_pin(self):
        module = self.require()
        missing = os.path.join(tempfile.mkdtemp(), "minidb-pruned")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as caught:
                module.main(["--worktree", missing])
        self.assertEqual(caught.exception.code, 6)
        text = err.getvalue()
        self.assertIn("frozen-worktree-absent", text)
        self.assertIn("git worktree add %s d89f689" % missing, text)
        self.assertIn("engine_sha256=" + module.engine_pin(module.REPO, "d89f689"), text)

    def test_a_dirty_worktree_refuses_and_prints_the_paths(self):
        module = self.require()
        directory = tempfile.mkdtemp()
        subprocess.run(["git", "init", "-q", directory], check=True)
        self.assertEqual(module.dirty_paths(directory), [])
        with open(os.path.join(directory, "stray.py"), "w") as handle:
            handle.write("x = 1\n")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as caught:
                module.assert_clean(directory)
        self.assertEqual(caught.exception.code, 6)
        self.assertIn("WORKTREE DIRTY", err.getvalue())
        self.assertIn("stray.py", err.getvalue())


if __name__ == "__main__":
    unittest.main()


class SupervisedDischargeTest(unittest.TestCase):
    """The supervised discharge is stamped at origin on the pair line, counted, never a red:
    provenance of the 11-25 stop-the-line, addressable by the sitting record, no admissibility effect."""

    def setUp(self):
        self.now = time.time()
        self.paths = []
        handle = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
        handle.close()
        self.paths.append(handle.name)
        self._pair = baseline_attempts.PAIR_RECORD
        self._ambient = baseline_attempts.AMBIENT
        self._log = baseline_attempts.LOG
        baseline_attempts.PAIR_RECORD = handle.name

    def tearDown(self):
        baseline_attempts.PAIR_RECORD = self._pair
        baseline_attempts.AMBIENT = self._ambient
        baseline_attempts.LOG = self._log
        for path in self.paths:
            if os.path.exists(path):
                os.unlink(path)

    def run_harness(self, extra):
        handle = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
        for index in range(60):
            handle.write(json.dumps({"t": self.now - 300 + index * 5, "load": 0.35}) + "\n")
        handle.close()
        self.paths.append(handle.name)
        baseline_attempts.AMBIENT, baseline_attempts.LOG = handle.name, os.devnull
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = baseline_attempts.main(["--simulate", "0", "--no-wait",
                                           "--comparator", "gate3:d89f689+:0.38"] + extra)
        return code, buffer.getvalue()

    def last_pair(self):
        with open(baseline_attempts.PAIR_RECORD) as handle:
            return json.loads(handle.readlines()[-1])

    def test_the_supervised_discharge_stamp_rides_the_invocation_onto_the_pair_line(self):
        code, output = self.run_harness(["--supervised-discharge", "qa"])
        self.assertEqual(code, 0)
        self.assertIn("supervised-discharge: seat=qa", output)
        entry = self.last_pair()
        self.assertEqual(entry["supervised_discharge"], "qa")
        self.assertEqual(entry["supervised_discharge_t"], entry["t"])
        self.assertFalse(entry["rev_admissible"])      # provenance only; the emission stamp is final
        self.assertEqual(entry["hold"], "rule-not-frozen")
        self.assertEqual(ambient_map.discharge_count(baseline_attempts.PAIR_RECORD), 1)

    def test_an_unstamped_pair_is_not_a_discharge_and_the_count_is_zero(self):
        code, _output = self.run_harness([])
        self.assertEqual(code, 0)
        entry = self.last_pair()
        self.assertIsNone(entry["supervised_discharge"])
        self.assertIsNone(entry["supervised_discharge_t"])
        self.assertEqual(ambient_map.discharge_count(baseline_attempts.PAIR_RECORD), 0)

    def test_the_flag_without_a_seat_refuses(self):
        code, output = self.run_harness(["--supervised-discharge"])
        self.assertEqual(code, 2)
        self.assertIn("--supervised-discharge takes a seat name", output)

    def test_the_verify_line_counts_discharges(self):
        import verify
        self.assertEqual(verify.discharge_line(), "  discharge  discharge: 0")
        code, _output = self.run_harness(["--supervised-discharge", "security"])
        self.assertEqual(code, 0)
        self.assertEqual(verify.discharge_line(), "  discharge  discharge: 1")
