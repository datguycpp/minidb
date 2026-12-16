import contextlib
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import ambient_map  # noqa: E402


def write_log(rows):
    handle = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
    for stamp, load in rows:
        handle.write(json.dumps({"t": stamp, "load": load}) + "\n")
    handle.close()
    return handle.name


class AmbientModesTest(unittest.TestCase):
    def test_a_quiet_hour_is_schedulable_and_a_busy_hour_is_not(self):
        now = time.time()
        quiet = [(now - 3 * 3600 + i, 0.55) for i in range(0, 3600, 60)]
        busy = [(now - 3600 + i, 1.60) for i in range(0, 3600, 60)]
        path = write_log(quiet + busy)
        try:
            self.assertEqual(ambient_map.modes(path, max_age=10 ** 9), 0)
        finally:
            os.unlink(path)

    def test_a_stale_log_is_refused_not_scheduled(self):
        path = write_log([(time.time() - 10 ** 6, 0.55)])
        try:
            self.assertEqual(ambient_map.modes(path, max_age=120), 3)
        finally:
            os.unlink(path)

    def test_a_thin_hour_reads_insufficient_rather_than_a_share(self):
        # 12 samples (one minute at 5 s) carries a ~+/-29 pp CI at a 50% threshold: the state is unknown,
        # not "no". The guard is what keeps the launch rule from acting on noise.
        now = time.time()
        thin = [(now - 300 + i * 5, 0.55) for i in range(12)]
        path = write_log(thin)
        try:
            self.assertEqual(ambient_map.modes(path, max_age=10 ** 9), 0)
        finally:
            os.unlink(path)
        self.assertEqual(ambient_map.MODE_MIN_SAMPLES, 60)

    def test_the_valley_is_read_off_hourly_medians_not_day_medians(self):
        # One day can hold two states (0.35 and 1.62): its median describes neither, so a day-level spread
        # cannot locate the empty region. The hourly medians can, and the widest adjacent gap is the valley.
        now = time.time()
        first = [(now - 7200 + i * 5, 0.35) for i in range(720)]
        second = [(now - 3600 + i * 5, 1.62) for i in range(720)]
        path = write_log(first + second)
        buffer = io.StringIO()
        try:
            with contextlib.redirect_stdout(buffer):
                ambient_map.modes(path, max_age=10 ** 9)
        finally:
            os.unlink(path)
        output = buffer.getvalue()
        self.assertIn("valley: no hour's median lies between 0.35 and 1.62", output)
        self.assertIn("band split:", output)

    def test_the_horizon_verdict_depends_on_liveness(self):
        # A dead sampler must never launder itself into a deadline: expired + live is a box finding,
        # expired + stale is "insufficient observation", and a frozen file cannot earn the first.
        now = time.time()
        # 1.60, not 0.5: at 0.5 the night row has a candidate window and zero forwards, whose honest
        # sentence is now "windows-observed-not-launched". This assertion used to rest on the
        # zero-forward branch calling that same state "no schedulable window observed".
        live = write_log([(now - 600 + i * 5, 1.60) for i in range(120)])
        stale = write_log([(now - 10 ** 6, 0.5)])
        past = (2026, 11, 1, 0, 0, 0)
        try:
            empty = write_log([])
            fresh = ambient_map.horizon_status(live, end=past, watch_log=empty, attempt_log=empty)
            self.assertTrue(fresh["expired"])
            self.assertIn("no schedulable window observed", fresh["outcome"])
            dead = ambient_map.horizon_status(stale, end=past, watch_log=empty, attempt_log=empty)
            self.assertIn("insufficient observation", dead["outcome"])
            # An explicit end, because the shipped HORIZON_END is a date: this assertion held from birth
            # until 2026-11-25 23:59 and then failed on the calendar, not on a behaviour change. The
            # behaviour under test ("not yet expired means no outcome") is unchanged; the horizon it is
            # demonstrated against is now constructed rather than inherited from today.
            tomorrow = tuple(time.localtime(now + 86400)[:6])
            future = ambient_map.horizon_status(live, end=tomorrow)
            self.assertFalse(future["expired"])
            self.assertIsNone(future["outcome"])
        finally:
            os.unlink(live)
            os.unlink(stale)
            os.unlink(empty)

    def test_coverage_is_sampled_time_not_span_minus_gaps(self):
        # Consecutive gaps partition the span, so `span - sum(gaps)` is identically zero: a metric that
        # would have reported a 56-hour log with a 45-hour hole as 0 h of coverage.
        now = time.time()
        path = write_log([(now - 7200 + i * 5, 0.5) for i in range(120)]
                         + [(now - 300 + i * 5, 0.5) for i in range(60)])
        try:
            status = ambient_map.horizon_status(path)
            self.assertGreater(status["coverage_h"], 0.1)
            self.assertGreater(status["largest_gap_h"], 1.0)
        finally:
            os.unlink(path)

    def test_row_outcomes_are_replayed_per_row(self):
        # The expiry verdict must say WHICH quiet failed to return. The replay answers from the log, so a
        # row's "never reached yes" is a measurement rather than a memory of the evenings.
        now = time.time()
        night = [(now - 4 * 3600 + i * 5, 0.30) for i in range(720)]
        busy = [(now - 3600 + i * 5, 1.60) for i in range(720)]
        path = write_log(night + busy)
        try:
            rows = ambient_map.row_outcomes(path)
            labels = {row["label"]: row for row in rows}
            self.assertIn("night", labels)
            self.assertGreaterEqual(labels["night"]["yes_runs"], 1)
            self.assertEqual(labels["afternoon"]["yes_runs"], 0)   # busy hour: never reached yes
        finally:
            os.unlink(path)

    def test_the_third_outcome_needs_forwards_and_no_measurement(self):
        # "windows-observed-instrument-unable" is quotable only with its counts: yes-windows per row,
        # forwards per row, and measured == 0. A forward with a measurement is a different story.
        now = time.time()
        # 1,440 samples at 5 s = two hours, ending now: fresh (a stale log earns "insufficient
        # observation", which would mask the outcome under test).
        ambient = write_log([(now - 7195 + i * 5, 0.30) for i in range(1440)])
        watch = write_log([])
        attempts = write_log([])
        past = (2026, 11, 1, 0, 0, 0)
        try:
            clean = ambient_map.horizon_status(ambient, end=past, watch_log=watch, attempt_log=attempts)
            self.assertIn("no schedulable window observed", clean["outcome"])
            with open(watch, "w") as handle:
                handle.write(json.dumps({"row": "gate3:d89f689+:0.38", "action": "launch"}) + "\n")
            unable = ambient_map.horizon_status(ambient, end=past, watch_log=watch, attempt_log=attempts)
            self.assertIn("windows-observed-instrument-unable", unable["outcome"])
            self.assertIn("yes_windows=", unable["outcome"])
            self.assertIn("measured=0", unable["outcome"])
        finally:
            for path in (ambient, watch, attempts):
                os.unlink(path)

    def test_mode_share_is_definitional(self):
        # "majority in-gate" is the definition, not a tuned cutoff: exactly half is schedulable.
        self.assertEqual(ambient_map.MODE_SHARE, 0.50)
        self.assertEqual(ambient_map.TARGET_LOAD, 0.72)
        self.assertEqual(ambient_map.BAND, 0.30)


if __name__ == "__main__":
    unittest.main()

class HorizonOutcomeSetTest(unittest.TestCase):
    """Every reachable per-row status gets a sentence, frozen before the horizon can fire.

    The test reaches each case from temp logs -- the docstring listing them is not the completion test.
    """

    def build(self, ambient_loads, watch_lines, attempt_lines, pair_lines=()):
        directory = tempfile.mkdtemp()
        paths = {name: os.path.join(directory, name)
                 for name in ("ambient.jsonl", "watch.jsonl", "attempts.jsonl", "pairs.jsonl")}
        with open(paths["ambient.jsonl"], "w") as handle:
            for stamp, load in ambient_loads:
                handle.write(json.dumps({"t": stamp, "load": load}) + "\n")
        for key, lines in (("watch.jsonl", watch_lines), ("attempts.jsonl", attempt_lines),
                           ("pairs.jsonl", pair_lines)):
            with open(paths[key], "w") as handle:
                for line in lines:
                    handle.write(json.dumps(line) + "\n")
        return directory, paths

    def horizon(self, paths, now=None):
        return ambient_map.horizon_status(paths["ambient.jsonl"], now=now, end=(2026, 11, 1, 0, 0, 0),
                                          watch_log=paths["watch.jsonl"],
                                          attempt_log=paths["attempts.jsonl"],
                                          pair_record=paths["pairs.jsonl"])

    def fresh_ambient(self):
        now = time.time()
        return [(now - 7195 + index * 5, 0.30) for index in range(1440)]

    def test_no_schedulable_window_reads_as_no_window(self):
        # A log the rows never read `yes` on. This test used to build fresh_ambient() -- load 0.30,
        # hundreds of candidate windows -- and expect "no schedulable window observed". It was
        # asserting the contradiction the zero-forward branch carried: the sentence claimed absence
        # while its own count on the line named the candidates. Amended with the correction.
        busy = [(time.time() - 7195 + index * 5, 1.60) for index in range(1440)]
        directory, paths = self.build(busy, [], [])
        try:
            self.assertIn("no schedulable window observed", self.horizon(paths)["outcome"])
        finally:
            shutil.rmtree(directory)

    def test_windows_without_a_launch_and_no_stop_read_not_launched(self):
        # Candidate windows existed and the watcher never ran: a distinct state from "no window".
        directory, paths = self.build(self.fresh_ambient(), [], [])
        try:
            night = [line for line in self.horizon(paths)["per_row_outcomes"]
                     if line.startswith("night")][0]
            self.assertIn("windows-observed-not-launched", night)
            self.assertNotIn("no schedulable window observed", night)
        finally:
            shutil.rmtree(directory)

    def test_a_recorded_stop_reads_instrument_unable_with_its_reason(self):
        # A stand-down with zero forwards is the instrument-unable state with its count already at
        # zero -- the stop line's reason is what tells it apart from a watcher nobody started.
        watch = [{"row": "gate3:d89f689+:0.38", "action": "stop", "reason": "ledger-refused"}]
        directory, paths = self.build(self.fresh_ambient(), watch, [])
        try:
            night = [line for line in self.horizon(paths)["per_row_outcomes"]
                     if line.startswith("night")][0]
            self.assertIn("windows-observed-instrument-unable (ledger-refused)", night)
            self.assertNotIn("no schedulable window observed", night)
        finally:
            shutil.rmtree(directory)

    def test_every_refusal_tag_reaches_the_horizon_sentence(self):
        # Standing check, total over branches x reasons x log shapes. Domain GENERATED not curated:
        # walk the AST of exit 6's three writers for literal refuse("tag", ...) call sites (a
        # missing file, non-literal tag or empty domain raises inside the helper), then for every
        # one of the 21 reasons (18 tags + 3 seam catches) build every reachable state shape and
        # assert what its sentence must carry:
        #   zero-forward / forwards-positive: the tag names the cause (last stop);
        #   measured-unjudged causal: tagged when the stop window holds the measured series;
        #   measured-unjudged coincident: prose only (recency is not causality);
        #   attribution-incomplete, verdict-done, held: decided cells -- no tag belongs there.
        import baseline_attempts
        domain = baseline_attempts.refusal_tag_domain()
        self.assertGreater(len(domain), 5)
        row_id = "gate3:d89f689+:0.38"
        now = time.time()

        def stop(tag, start=None, end=None):
            return {"row": row_id, "action": "stop", "reason": tag,
                    "t": (now - 60) if start is None else start,
                    "t_end": now if end is None else end}

        def series(when, identity=True):
            entry = {"values": [1.0, 1.1], "t_start": when - 30, "t_end": when}
            if identity:
                entry["comparator"] = row_id
            return entry

        reasons = sorted(domain | set(baseline_attempts.REFUSAL_SEAM_CATCHES))
        self.assertEqual(len(reasons), 21)      # 18 writer tags (incl. ambient-log-torn) + 3 catches
        for tag in reasons:
            cases = (
                # zero-forward: the tag names the stand-down
                ("zero-forward", [stop(tag)], [], (), "windows-observed-instrument-unable (%s)" % tag, True),
                # forwards-positive: the tag names the cause mid-run
                ("forwards-positive", [{"row": row_id, "action": "launch"}, stop(tag)], [], (),
                 "windows-observed-instrument-unable (%s)" % tag, True),
                # measured-unjudged, causal: the series sits inside the stop's invocation window
                ("measured-causal", [stop(tag)], [series(now - 30)], (),
                 "measured-unjudged (%s)" % tag, True),
                # measured-unjudged, coincident: stop from another night -> prose, no tag
                ("measured-coincident", [stop(tag, now - 7200, now - 7100)], [series(now - 30)], (),
                 "measured-unjudged", False),
                # attribution-incomplete: decided cell -- it names its own cause, no tag
                ("attribution-incomplete", [stop(tag)], [series(now - 30, identity=False)], (),
                 "attribution-incomplete", False),
                # verdict-done: stops are history, no tag
                ("verdict-done", [stop(tag)], [],
                 ({"launch_row": row_id, "pair_status": "complete", "verdict": "pass"},),
                 "pair complete, verdict=pass", False),
                # held: the sentence names rule-not-frozen itself, no tag
                ("held", [stop(tag)], [], ({"launch_row": row_id, "hold": "rule-not-frozen"},),
                 "rule-not-frozen", False),
            )
            for shape, watch, attempts, pairs, expected, tagged in cases:
                directory, paths = self.build(self.fresh_ambient(), watch, attempts, pairs)
                try:
                    night = [line for line in self.horizon(paths)["per_row_outcomes"]
                             if line.startswith("night")][0]
                    self.assertIn(expected, night, "%s / %s: expected %r in %r"
                                  % (tag, shape, expected, night))
                    if tagged:
                        self.assertIn("(%s)" % tag, night)
                    else:
                        self.assertNotIn("(%s)" % tag, night,
                                         "%s / %s: the tag must not name the cause" % (tag, shape))
                finally:
                    shutil.rmtree(directory)

    def test_stop_selection_rule_is_registered_per_branch(self):
        # Multi-stop shapes: the watch log is append-only, so a row accumulates stops across nights.
        row_id = "gate3:d89f689+:0.38"
        now = time.time()

        def stop(reason, start, end):
            return {"row": row_id, "action": "stop", "reason": reason, "t": start, "t_end": end}

        # forwards-positive: the LAST stop names the cause (the stop is the state)
        watch = [{"row": row_id, "action": "launch"},
                 stop("frozen-worktree-absent", now - 300, now - 290),
                 stop("comparator-pending", now - 200, now - 190)]
        directory, paths = self.build(self.fresh_ambient(), watch, [])
        try:
            night = [line for line in self.horizon(paths)["per_row_outcomes"]
                     if line.startswith("night")][0]
            self.assertIn("windows-observed-instrument-unable (comparator-pending)", night)
            self.assertNotIn("frozen-worktree-absent", night)
        finally:
            shutil.rmtree(directory)

        # measured-unjudged: an old coincident stop beside the causal one -- only the causal is named
        watch = [{"row": row_id, "action": "launch"},
                 stop("frozen-worktree-absent", now - 7200, now - 7100),
                 stop("ledger-refused", now - 60, now)]
        attempts = [{"comparator": row_id, "values": [1.0, 1.1],
                     "t_start": now - 90, "t_end": now - 30}]
        directory, paths = self.build(self.fresh_ambient(), watch, attempts)
        try:
            night = [line for line in self.horizon(paths)["per_row_outcomes"]
                     if line.startswith("night")][0]
            self.assertIn("measured-unjudged (ledger-refused)", night)
            self.assertNotIn("frozen-worktree-absent", night)
        finally:
            shutil.rmtree(directory)

        # two stops whose windows both contain the measured series: several causal stops are ALL
        # named, in log order -- no silent tie-break
        watch = [{"row": row_id, "action": "launch"},
                 stop("ledger-refused", now - 100, now - 20),
                 stop("comparator-pending", now - 90, now - 10)]
        directory, paths = self.build(self.fresh_ambient(), watch, attempts)
        try:
            night = [line for line in self.horizon(paths)["per_row_outcomes"]
                     if line.startswith("night")][0]
            self.assertIn("measured-unjudged (ledger-refused, comparator-pending)", night)
        finally:
            shutil.rmtree(directory)

    def test_a_torn_watch_or_attempt_line_is_refused_not_an_untagged_sentence(self):
        # A torn line skipped silently is directional evidence loss: a dropped series window removes
        # the evidence that made a stop causal, and the sentence falls back to bare
        # measured-unjudged with the cause unread in the log. Refuse with the line number instead.
        row_id = "gate3:d89f689+:0.38"
        now = time.time()
        watch = [{"row": row_id, "action": "launch"},
                 {"row": row_id, "action": "stop", "reason": "ledger-refused",
                  "t": now - 60, "t_end": now}]
        attempts = [{"comparator": row_id, "values": [1.0, 1.1],
                     "t_start": now - 90, "t_end": now - 30}]
        directory, paths = self.build(self.fresh_ambient(), watch, attempts)
        try:
            with open(paths["watch.jsonl"], "a") as handle:
                handle.write('{"row": "gate3:d89f689+:0.38", "action": "sto')   # torn line 3
            with self.assertRaises(ambient_map.PairRecordError) as caught:
                self.horizon(paths)
            self.assertIn("watch log", str(caught.exception))
            self.assertIn("line 3", str(caught.exception))
            # restore the watch log, tear the attempt log instead
            with open(paths["watch.jsonl"], "w") as handle:
                for line in watch:
                    handle.write(json.dumps(line) + "\n")
            with open(paths["attempts.jsonl"], "a") as handle:
                handle.write('{"comparator": "gate3:d89f689+:0.38", "valu')     # torn line 2
            with self.assertRaises(ambient_map.PairRecordError) as caught:
                self.horizon(paths)
            self.assertIn("attempt log", str(caught.exception))
            self.assertIn("line 2", str(caught.exception))
        finally:
            shutil.rmtree(directory)

    def test_a_torn_ambient_line_is_refused_with_its_line_number(self):
        # The ambient log is the sixth reader: mode gate (every spend consults it) and yes_runs /
        # coverage (nightly sentence, staleness gate). A torn line is refused with path and line,
        # never skipped into thinned exact counts.
        directory, paths = self.build(self.fresh_ambient(), [], [])
        try:
            with open(paths["ambient.jsonl"], "a") as handle:
                handle.write('{"t": 1, "load": 0.')      # torn line 1441
            with self.assertRaises(ambient_map.PairRecordError) as caught:
                self.horizon(paths)
            self.assertIn("ambient log", str(caught.exception))
            self.assertIn("line 1441", str(caught.exception))
        finally:
            shutil.rmtree(directory)

    def test_forwards_without_measurement_reads_instrument_unable(self):
        watch = [{"row": "gate3:d89f689+:0.38", "action": "launch"},
                 {"row": "gate3:d89f689+:0.38", "action": "invoked", "exit": 1}]
        directory, paths = self.build(self.fresh_ambient(), watch, [])
        try:
            outcome = self.horizon(paths)["outcome"]
            self.assertIn("windows-observed-instrument-unable", outcome)
            self.assertIn("forwards=1", outcome)          # counted once, not once per line
        finally:
            shutil.rmtree(directory)

    def test_a_measurement_without_a_verdict_reads_measured_unjudged(self):
        watch = [{"row": "gate3:d89f689+:0.38", "action": "launch"}]
        attempts = [{"comparator": "gate3:d89f689+:0.38", "values": [1.0, 1.1], "exit": 0}]
        directory, paths = self.build(self.fresh_ambient(), watch, attempts)
        try:
            outcome = self.horizon(paths)["outcome"]
            self.assertIn("measured-unjudged", outcome)
            self.assertIn("half-pair rule", outcome)
        finally:
            shutil.rmtree(directory)

    def test_a_measurement_naming_its_row_only_in_the_refusal_note_is_attributed(self):
        # The shape both accepted gate-3 baselines have: no `comparator` field, and the row named only in
        # the sidecar note the harness wrote into `refusal`. Reading just `comparator`/`identity` filed
        # these under `?` and printed `measured=0` over two real series.
        note = ("measured-row sidecar=/home/grub/.minidb-sidecar-gate3_d89f689p_0.38.json "
                "identity=gate3:d89f689+:0.38 base=0.38 — the row stays pending")
        watch = [{"row": "gate3:d89f689+:0.38", "action": "launch"}]
        attempts = [{"values": {"loop": 2375.1}, "exit": 0, "refusal": note}]
        directory, paths = self.build(self.fresh_ambient(), watch, attempts)
        try:
            outcome = self.horizon(paths)["outcome"]
            self.assertIn("measured-unjudged", outcome)
            self.assertNotIn("instrument-unable", outcome)
        finally:
            shutil.rmtree(directory)

    def test_an_unattributable_measurement_withholds_the_absence_claim(self):
        # A series that names no registry row is still evidence the instrument ran: claiming "unable to
        # spend a window" beside it would be the one sentence the record falsifies.
        watch = [{"row": "gate3:d89f689+:0.38", "action": "launch"}]
        attempts = [{"values": {"loop": 1.0}, "exit": 0,
                     "refusal": "identity=gate3:not-a-registry-row:9.99 base=0.38"}]
        directory, paths = self.build(self.fresh_ambient(), watch, attempts)
        try:
            outcome = self.horizon(paths)["outcome"]
            self.assertIn("attribution-incomplete", outcome)
            self.assertNotIn("instrument-unable", outcome)
            self.assertNotIn("measured-unjudged", outcome)
        finally:
            shutil.rmtree(directory)

    def test_a_held_pair_reads_rule_not_frozen(self):
        # A complete pair recorded while the emission rule is unfrozen is neither "not complete" nor
        # an instrument refusal: the instrument ran and the pair is complete.
        watch = [{"row": "gate3:d89f689+:0.38", "action": "launch"}]
        attempts = [{"comparator": "gate3:d89f689+:0.38", "values": {"loop": 1.0}, "exit": 0}]
        pairs = [{"launch_row": "gate3:d89f689+:0.38", "pair_status": "complete",
                  "verdict": "undecided", "hold": "rule-not-frozen"}]
        directory, paths = self.build(self.fresh_ambient(), watch, attempts, pairs)
        try:
            night = [line for line in self.horizon(paths)["per_row_outcomes"]
                     if line.startswith("night")][0]
            self.assertIn("rule-not-frozen", night)
            self.assertNotIn("not complete", night)
            self.assertNotIn("instrument-unable", night)
        finally:
            shutil.rmtree(directory)

    def test_a_complete_pair_is_never_relabelled_by_a_dead_sampler(self):
        # Presence beats a later absence: the verdict stands even if the sampler died afterwards.
        stale = [(time.time() - 90000 + index * 5, 0.30) for index in range(1440)]
        watch = [{"row": "gate3:d89f689+:0.38", "action": "launch"}]
        pairs = [{"launch_row": "gate3:d89f689+:0.38", "pair_status": "complete", "verdict": "pass"}]
        directory, paths = self.build(stale, watch, [], pairs)
        try:
            result = self.horizon(paths)
            night = [line for line in result["per_row_outcomes"] if line.startswith("night")][0]
            self.assertIn("verdict=pass", night)
            self.assertNotIn("insufficient observation", night)   # the verdict outranks the dead sampler
            self.assertIn("verdict=pass", result["outcome"])
        finally:
            shutil.rmtree(directory)

    def test_a_stale_sampler_gates_only_the_absence_claims(self):
        stale = [(time.time() - 90000 + index * 5, 0.30) for index in range(1440)]
        directory, paths = self.build(stale, [], [])
        try:
            self.assertIn("insufficient observation", self.horizon(paths)["outcome"])
        finally:
            shutil.rmtree(directory)

    def test_no_samples_has_its_own_line(self):
        directory, paths = self.build([], [], [])
        try:
            self.assertIn("no samples", self.horizon(paths)["outcome"])
        finally:
            shutil.rmtree(directory)

    def test_rows_are_never_bundled(self):
        directory, paths = self.build(self.fresh_ambient(), [], [])
        try:
            result = self.horizon(paths)
            self.assertEqual(len(result["per_row_outcomes"]), len(result["rows"]))
            self.assertGreaterEqual(len(result["per_row_outcomes"]), 1)
        finally:
            shutil.rmtree(directory)



class QuarantineTest(unittest.TestCase):
    """The ambient log's repair is a tool invocation: evidence kept, hash pinned, marker counted,
    statistics blind to the marker, and the repair confirms itself by the reader's own green."""

    TORN = b'{"t": 1, "load": 0.3'

    def torn_log(self, last_age=300):
        directory = tempfile.mkdtemp()
        path = os.path.join(directory, "ambient.jsonl")
        now = time.time()
        with open(path, "w") as handle:
            for index in range(3):
                handle.write(json.dumps({"t": now - last_age - (2 - index) * 60,
                                         "load": 0.30}) + "\n")
            handle.write(self.TORN.decode())            # torn line 4, no newline
        return directory, path

    def test_quarantine_moves_the_tail_keeps_the_hash_and_appends_a_marker(self):
        directory, path = self.torn_log(last_age=300)
        try:
            retained = open(path, "rb").read().splitlines(keepends=True)
            boundary_line = retained[2]
            self.assertEqual(ambient_map.quarantine(path, 4, by="qa"), 0)
            lines = open(path).read().splitlines()
            self.assertEqual(len(lines), 4)             # 3 samples + quarantine marker
            marker = json.loads(lines[-1])
            self.assertEqual(marker["event"], "quarantine")
            self.assertEqual(marker["from_line"], 4)
            self.assertEqual(marker["by"], "qa")
            self.assertEqual(marker["tail_sha256"], hashlib.sha256(self.TORN).hexdigest())
            self.assertEqual(marker["boundary_sha256"],
                             hashlib.sha256(boundary_line).hexdigest())
            self.assertEqual(os.path.dirname(marker["to"]), directory)  # beside the log
            with open(marker["to"], "rb") as handle:
                self.assertEqual(handle.read(), self.TORN)
            # statistics see samples only; provenance sees the marker
            self.assertEqual(len(ambient_map.load_records(path)), 3)
            self.assertEqual(ambient_map.quarantine_counts(path),
                             {"quarantines": 1, "verified": 1})
        finally:
            shutil.rmtree(directory)

    def test_after_quarantine_the_strict_reader_is_green_again(self):
        directory, path = self.torn_log()
        try:
            with self.assertRaises(ambient_map.PairRecordError):
                ambient_map.load_records(path)
            self.assertEqual(ambient_map.quarantine(path, 4, by="qa"), 0)
            self.assertEqual(len(ambient_map.load_records(path)), 3)      # no refusal
        finally:
            shutil.rmtree(directory)

    def test_a_sampler_still_writing_is_refused_with_age_and_threshold(self):
        directory, path = self.torn_log(last_age=0)
        try:
            before = open(path, "rb").read()
            captured = io.StringIO()
            with contextlib.redirect_stdout(captured):
                code = ambient_map.quarantine(path, 4, by="qa", interval=60, now=time.time() + 1)
            self.assertEqual(code, 3)
            self.assertIn("still writing", captured.getvalue())
            self.assertIn("threshold 120s", captured.getvalue())
            self.assertEqual(open(path, "rb").read(), before)
            self.assertEqual([n for n in os.listdir(directory) if ".quarantine." in n], [])
        finally:
            shutil.rmtree(directory)

    def test_from_line_past_the_end_or_a_parsing_line_moves_nothing(self):
        directory, path = self.torn_log()
        try:
            before = open(path, "rb").read()
            self.assertEqual(ambient_map.quarantine(path, 99, by="qa"), 3)   # past the end
            self.assertEqual(ambient_map.quarantine(path, 2, by="qa"), 3)    # line 2 parses
            self.assertEqual(ambient_map.quarantine(path, 4, by=None), 3)    # --by required
            self.assertEqual(open(path, "rb").read(), before)
            self.assertEqual([n for n in os.listdir(directory) if ".quarantine." in n], [])
        finally:
            shutil.rmtree(directory)

    def test_a_drifted_or_missing_quarantine_file_counts_unverified_never_red(self):
        directory, path = self.torn_log()
        try:
            ambient_map.quarantine(path, 4, by="qa")
            marker = ambient_map.quarantine_events(path)[0]
            self.assertEqual(ambient_map.quarantine_counts(path),
                             {"quarantines": 1, "verified": 1})
            with open(marker["to"], "ab") as handle:
                handle.write(b"drift")
            self.assertEqual(ambient_map.quarantine_counts(path),
                             {"quarantines": 1, "verified": 0})
            os.unlink(marker["to"])
            self.assertEqual(ambient_map.quarantine_counts(path),
                             {"quarantines": 1, "verified": 0})
        finally:
            shutil.rmtree(directory)

    def test_the_quarantine_subcommand_is_the_repair_path(self):
        directory, path = self.torn_log()
        try:
            captured = io.StringIO()
            with contextlib.redirect_stdout(captured):
                code = ambient_map.main(["quarantine", "--from-line", "4", "--by", "research",
                                         "--log", path])
            self.assertEqual(code, 0)
            self.assertIn("re-run the ritual", captured.getvalue())
            self.assertEqual(len(ambient_map.load_records(path)), 3)
        finally:
            shutil.rmtree(directory)

    def test_verify_line_counts_quarantines_and_verified(self):
        directory, path = self.torn_log()
        try:
            ambient_map.quarantine(path, 4, by="qa")
            original = ambient_map.DEFAULT_LOG
            ambient_map.DEFAULT_LOG = path
            import verify
            try:
                line = verify.quarantine_line()
            finally:
                ambient_map.DEFAULT_LOG = original
            self.assertIn("quarantines: 1, verified: 1", line)
        finally:
            shutil.rmtree(directory)

    def test_an_off_by_one_or_tampered_boundary_counts_unverified(self):
        # The cut is pinned on both sides: the moved tail by tail_sha256, the staying side by
        # boundary_sha256 at position from_line - 1. A boundary that no longer hashes is a named
        # finding (unverified), not a silent coverage gap.
        directory, path = self.torn_log()
        try:
            ambient_map.quarantine(path, 4, by="qa")
            self.assertEqual(ambient_map.quarantine_counts(path), {"quarantines": 1, "verified": 1})
            lines = open(path).read().splitlines()
            changed = json.loads(lines[2])
            changed["load"] = 9.9
            lines[2] = json.dumps(changed)
            with open(path, "w") as handle:
                handle.write("\n".join(lines) + "\n")
            self.assertEqual(ambient_map.quarantine_counts(path), {"quarantines": 1, "verified": 0})
        finally:
            shutil.rmtree(directory)

    def test_a_cut_at_line_one_has_no_boundary_line_and_still_verifies(self):
        directory = tempfile.mkdtemp()
        path = os.path.join(directory, "ambient.jsonl")
        with open(path, "w") as handle:
            handle.write('{"t": 1, "lo')       # torn line 1: nothing retained before the cut
        try:
            self.assertEqual(ambient_map.quarantine(path, 1, by="qa"), 0)
            marker = ambient_map.quarantine_events(path)[0]
            self.assertIsNone(marker["boundary_sha256"])
            self.assertEqual(ambient_map.quarantine_counts(path), {"quarantines": 1, "verified": 1})
        finally:
            shutil.rmtree(directory)

    def test_a_quarantine_gap_is_named_in_the_insufficient_sentence(self):
        directory = tempfile.mkdtemp()
        path = os.path.join(directory, "ambient.jsonl")
        now = time.time()
        with open(path, "w") as handle:
            for index in range(3):
                handle.write(json.dumps({"t": now - 90000 + index * 5, "load": 0.30}) + "\n")
            handle.write('{"t": 1, "load": 0.3')
        try:
            self.assertEqual(ambient_map.quarantine(path, 4, by="qa", now=now - 89000), 0)
            with open(path, "a") as handle:
                handle.write(json.dumps({"t": now - 82000, "load": 0.30}) + "\n")
            empty = os.path.join(directory, "empty.jsonl")
            result = ambient_map.horizon_status(path, watch_log=empty, attempt_log=empty,
                                               pair_record=empty, end=(2026, 11, 1, 0, 0, 0))
            night = [line for line in result["per_row_outcomes"] if line.startswith("night")][0]
            self.assertIn("insufficient observation (quarantine gap: 1 repair(s) recorded)", night)
            self.assertEqual(result["quarantines"], 1)
            self.assertEqual(result["quarantines_verified"], 1)
        finally:
            shutil.rmtree(directory)

    def test_the_mode_line_prints_quarantine_counts_beside_coverage(self):
        directory = tempfile.mkdtemp()
        path = os.path.join(directory, "ambient.jsonl")
        now = time.time()
        with open(path, "w") as handle:
            for index in range(3):
                handle.write(json.dumps({"t": now - 90000 + index * 5, "load": 0.30}) + "\n")
            handle.write('{"t": 1, "load": 0.3')
        try:
            self.assertEqual(ambient_map.quarantine(path, 4, by="qa", now=now - 89000), 0)
            with open(path, "a") as handle:
                handle.write(json.dumps({"t": now - 60, "load": 0.30}) + "\n")
                handle.write(json.dumps({"t": now - 30, "load": 0.30}) + "\n")
            captured = io.StringIO()
            with contextlib.redirect_stdout(captured):
                code = ambient_map.modes(path)
            output = captured.getvalue()
            self.assertEqual(code, 0)
            self.assertIn("coverage=", output)
            self.assertIn("quarantines=1 verified=1", output)
        finally:
            shutil.rmtree(directory)
