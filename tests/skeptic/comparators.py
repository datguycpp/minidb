"""Frozen load comparators: which baseline a gate's capture is matched against.

A comparator is an identity, not a number typed at the call site: `GATE:REVISION:LOADAVG`, where
REVISION is the commit the frozen script came from and LOADAVG is the load its baseline median was
measured at. The table is keyed by the full identity because gates get re-baselined — a table keyed
by gate name would silently overwrite the number the last capture was called against, which is the
moving-referent problem this table exists to prevent.

A revision ending in `+` marks a comparator measured on the frozen script at the named revision with
the fixture and runner taken from later commits; the entry's own note says which ones.
"""

COMPARATORS = {
    "gate1:d89f689:2.00": {
        "gate": "gate1",
        "revision": "d89f689",
        "base_load": 2.00,
        "ceiling_ms": 259.0,
        "retired": False,
        "note": "quiet BLOCK capture 329.1 ms, ceiling by the band rule",
    },
    "gate3:d89f689:2.00": {
        "gate": "gate3",
        "revision": "d89f689",
        "base_load": 2.00,
        "instrument": "baseline_g6_quiet",
        "instrument_n": 7,
        "ceiling_ms": 1952.7,
        "retired": "gate3:d89f689+:2.33",
        "note": "original LOOP baseline 3905.4 ms, ceiling by the half-median rule",
    },
    "gate3:d89f689+:2.33": {
        "gate": "gate3",
        "revision": "d89f689+",
        "base_load": 2.33,
        "instrument": "baseline_g6_quiet",
        "instrument_n": 7,
        "ceiling_ms": 1934.4,
        "retired": "gate3:d89f689+:0.72",
        "note": ("'+' marks a comparator measured on the frozen script at d89f689, with the tiny "
                 "fixture rebuilt at e81300e and the runner committed at 0e03532; baseline 3868.7. "
                 "RETIRED: the box's own ambient log put its median at 0.72, i.e. this baseline sat at "
                 "3.3x the median and its window [1.0, 3.0] excluded the majority state from below. "
                 "Successor identity follows the capture's own reading (see the pending row)."),
    },
    # Pre-registered row: the target is frozen from the ambient log BEFORE any capture, so the parameter
    # freeze and the measurement cannot blur. `base_load` stays None because a row whose load is a target
    # has no ceiling to offer yet, and lookup() refuses it until the capture lands.
    #
    # Identity follows the CAPTURED reading, not the target: if the capture launches at 0.83, the live
    # comparator becomes `gate3:d89f689+:0.83` so the identity keeps naming the load the ceiling actually
    # belongs to, and 0.72 stays as declared intent. Until then this row is `pending` and unusable.
    # Pre-registered NIGHT-mode row: frozen from tonight's four hours (18:00-21:00, n=2,879, median 0.38)
    # BEFORE any second evening is observed, so recurrence can be SPENT rather than watched. Its whole
    # point is that the 0.72 band excludes this mode from below (0.42 floor vs a 0.35 median), so the
    # harness must derive the trailing band from the row it was launched with -- otherwise the row that
    # names the night mode refuses the night mode.
    #
    # Status: PENDING-RECURRENCE. It becomes live only if a second evening reproduces the mode; until then
    # it may exist (a declared target costs nothing) but may not schedule a capture as though measured.
    "gate3:d89f689+:0.38": {
        "gate": "gate3",
        "revision": "d89f689+",
        "base_load": None,
        "instrument": "baseline_g6_quiet",
        "instrument_n": 7,
        "target_load": 0.38,
        "launch_tolerance": 0.30,
        "captured_pre_load": None,
        "ceiling_ms": None,
        "retired": False,
        "pending": True,
        "pending_recurrence": True,
        "note": ("PRE-REGISTERED NIGHT MODE, pending recurrence: target 0.38 is the median of 11-23's "
                 "18:00-21:00 (n=2,879, p25 0.30, p75 0.51), frozen before any second evening is seen. "
                 "Band [0.08, 0.68] reaches below the 0.72 row's floor by construction. One observation "
                 "exists; a second evening decides whether this row goes live. The pair rule is the "
                 "0.72 row's, verbatim: N=5 consecutive pairs, per-pair ratios, median+(max-min) < 0.5, "
                 "discard at exit 5-min > 1.02, subject read >=90s after the baseline exits, reset on "
                 "discard/simulated, per row (launch_row) so the two bands never share a five. The no-code audit condition is the 0.72 row's too: correlate the "
                 "five ratios against baseline_pre_load5 before reading any verdict -- if they "
                 "correlate the sequence is instrument-contaminated, not an engine result. The "
                 "five-point guard is a gross-drift detector only: the powered regression is the "
                 "accumulated ledger of every admissible pair ever recorded. HOLD until the "
                 "emission-regression rule lands: no pair is admissible (RULE_LANDING_REV is None), "
                 "pairs already measured are evidence-only and still spend budget with no refund, "
                 "and a dirty tree or an unresolvable rev is inadmissible. No parameter above "
                 "moved."),
    },
    "gate3:d89f689+:0.72": {
        "gate": "gate3",
        "revision": "d89f689+",
        "base_load": None,
        "instrument": "baseline_g6_quiet",
        "instrument_n": 7,
        "target_load": 0.72,
        "captured_pre_load": None,
        "ceiling_ms": None,
        "retired": False,
        "pending": True,
        "launch_tolerance": 0.30,
        "note": ("PRE-REGISTERED, NOT YET MEASURED: target_load 0.72 is the ambient log's median "
                 "(n~3,600) before any capture; the launch gate is |reading - 0.72| <= 0.30 "
                 "(0.42-1.02, 47.9% of samples); the capture runs on baseline_g6_quiet (D~30s) and its "
                 "captured_pre_load becomes both the live identity's load and the window's centre "
                 "(window = [max(0, captured - 1.0), captured + 1.0]). No ceiling exists until then, "
                 "and a capture that misses the target by more than the tolerance gains no ceiling. "
                 "RULE FROZEN BEFORE ANY CAPTURE (aggregate=N5_RATIO_MEDIAN_SPREAD): the gate is judged "
                 "on N=5 consecutive admissible pairs, each pair a frozen-engine baseline and a HEAD "
                 "subject under the gates above; verdict on per-pair ratios subject_i/baseline_i, pass "
                 "iff median + (max-min) < 0.5, otherwise undecided (never miss); a pair is discarded "
                 "when either leg's exit 5-min loadavg exceeds 1.02, while admission stays the "
                 "pre-launch 1-min -- the only reading a 30s capture cannot move; the subject leg is "
                 "read no earlier than 90s after the baseline exits so the baseline's own footprint is "
                 "not inside the tolerance it is judged against, and inter_leg_seconds plus the signed "
                 "delta are recorded so drift is subtractable at audit; a discard, a simulated pair or "
                 "an aborted subject RESETS the sequence to 1, never skips. The sequence is per row: "
                 "filtered to the emitting launch_row (a key on every durable line that, unlike "
                 "live_identity, never changes for a pending row), so a night pair and an afternoon "
                 "pair never count toward the same five and a discard in one band resets only that "
                 "band's run. NO-CODE AUDIT CONDITION, "
                 "frozen before a capture and unamendable once a verdict exists: the exit 5-min gate "
                 "still moves the legs asymmetrically (~+0.095 for a 30s baseline, ~+0.055 for a 17s "
                 "subject -- a ~0.04 residual of the bias removed from the 1-min), so before reading "
                 "any verdict, correlate the five ratios against baseline_pre_load5 (recorded at both "
                 "ends on every pair). If they correlate, in-pair normalisation did not remove load "
                 "response and the sequence reads as instrument-contaminated, not as an engine "
                 "result. HOLD until the emission-regression rule lands (RULE_LANDING_REV is None): "
                 "no pair is admissible, pairs already measured are evidence-only and still spend "
                 "budget with no refund, and a dirty tree or an unresolvable rev is inadmissible. That five-point guard is a gross-drift detector only: at N=5 even a naive "
                 "significance threshold needs |r| >= 0.88, which random five-point sets clear by "
                 "luck, so it sees near-deterministic contamination and nothing marginal. The powered "
                 "regression is the accumulated ledger -- every admissible pair ever recorded, "
                 "simulated excluded, over the fields already stamped (baseline_pre_load5, "
                 "delta_signed, inter_leg_seconds) -- which gains sample across evenings while each "
                 "verdict stays on its five."),
    },
}


def lookup(spec):
    """Return `(entry, problem)` for a comparator identity.

    `problem` is None when the identity is frozen and live, otherwise one of:
    `("pending", target_load)` -- the row is pre-registered from a target load and has no measured
    ceiling yet; a capture must run before it can be called against;
    `("retired", successor)` — the comparator was superseded, and by what;
    `("drift", expected_identity)` — a live comparator exists for this gate and revision but the
    supplied load is not its frozen number (a typo, refused rather than trusted);
    `("unknown", None)` — no comparator has this identity.
    """
    entry = COMPARATORS.get(spec)
    if entry is not None:
        if entry.get("pending"):
            return entry, ("pending", entry.get("target_load"))
        if entry.get("retired"):
            return entry, ("retired", entry["retired"])
        return entry, None
    gate, _, rest = spec.partition(":")
    revision, _, load = rest.rpartition(":")
    if not gate or not revision or not load:
        return None, ("unknown", None)
    for identity, candidate in COMPARATORS.items():
        if candidate["gate"] == gate and candidate["revision"] == revision:
            return candidate, ("drift", identity)
    return None, ("unknown", None)
