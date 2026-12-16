"""Ambient load map: when can a ten-minute capture hold stationarity on this box?

The problem this answers, measured rather than assumed: `gate3_split` refuses on `span > 1.0` across its
per-round trace, so a session only survives if the box stays flat for its whole length. Five refused
sessions say the box's busy/idle cycle decides that, and "wait for a quiet window" is a coin flip until
the cycle is measured.

The quantity that matters is NOT arithmetic headroom. Under the split admissibility rule, absolute trace
values are context only, so starting lower does not buy margin against the thing that fails the run. What
fails it is an *episode* — a rise of more than the span allowance inside the session's duration. So the
report conditions on the episode probability:

    P(span over the next D seconds > 1.0 | ambient at start <= x)

and the scheduling threshold is whichever x keeps that probability low on this box's own cycle.

Usage:
    python tools/ambient_map.py --sample --interval 5 --log ~/.minidb-ambient.jsonl
    python tools/ambient_map.py --report --log ~/.minidb-ambient.jsonl --duration 600

Sampling appends one JSON line per interval and costs almost nothing: a loadavg read is a file read.
Report mode is pure arithmetic over the log, so any seat can re-derive it from the same file.
"""

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time

DEFAULT_LOG = os.path.expanduser("~/.minidb-ambient.jsonl")
SPAN_ALLOWANCE = 1.0        # the frozen stability rule's allowance, in loadavg
RATE_RULE = "windows-v2"   # both ends observed (tol = 2x interval), censored windows excluded.
                           # windows-v1 counted any window containing samples, so rates computed under it
                           # included truncated windows; occupancy shares counted samples and survive both.
MAX_AGE = 120              # freshness threshold in seconds, frozen in advance: 24x the default 5s

# Mode table, frozen 2026-11-23 from the ruling before the tool printed anything:
#   TARGET_LOAD is a MODE CENTRE, not a distribution centre. The box is bimodal by day (one day's hours
#   mediate 0.52-0.64, another's 1.53-1.72), so the pooled median (~1.04) names a valley the box never
#   occupies. A comparator is worth measuring where the subject actually runs.
#   MODE_SHARE is definitional rather than tuned: "majority in-gate" IS what mode membership means, and
#   it is deliberately independent of the clock so a diurnal miss still gates launch on an observed mode.
TARGET_LOAD = 0.72
BAND = 0.30
MODE_SHARE = 0.50
# A share computed on a handful of readings is not a share. At 5 s sampling an hour's first minute holds
# 12 samples, where a 50% threshold carries a binomial CI near +/-29 pp -- enough to flag an hour
# schedulable on noise before the mode has spoken. 60 samples (5 min) is the same 12x-interval logic that
# set MAX_AGE = 120 at 24x, and the hourly state is three-valued until it is met rather than guessed.
MODE_MIN_SAMPLES = 60

# The wait is bounded, and the bound is frozen before the event it bounds (@qa's rule: an unbounded wait is
# the retreating `needed_h` in another costume). If no row reads `yes` through the end of 2026-11-25 -- two
# full diurnal cycles after the night row was frozen -- the outcome is declared "no schedulable window
# observed": a result about the BOX, both rows retired unmeasured, 2549.2 staying dated.
# The liveness clause decides which verdict the horizon earns (@research): a dead sampler inside the horizon
# makes the outcome "insufficient observation", never a finding about the box. A frozen file must not
# launder itself into a deadline.
HORIZON_END = (2026, 11, 25, 23, 59, 59)

# The horizon's third outcome, frozen before it can fire (@research's wording). It asserts that the box
# OFFERED schedulable windows and the frozen chain could not spend them -- distinct from "none observed"
# (no window existed) and from "insufficient observation" (the sampler did not cover it). It is quotable
# only with its three counts attached: yes-windows per row, forwards per row, and measured series (which
# must be zero for this outcome to be the true one).
OUTCOME_INSTRUMENT_UNABLE = "windows-observed-instrument-unable"
# Where an attempt lands when nothing in it names a row. Named rather than inlined so the horizon can
# refuse to make an absence claim while one exists: an unattributed series is evidence the instrument
# DID spend a window, so "instrument unable" would be the one sentence it falsifies.
UNATTRIBUTED = "?"
WATCH_LOG = os.path.expanduser("~/.minidb-pair-watch.jsonl")
PAIR_RECORD = os.path.expanduser("~/.minidb-pair-record.jsonl")
ATTEMPT_LOG = os.path.expanduser("~/.minidb-baseline-attempts.jsonl")
# The identity note the sidecar writes into `refusal` ("measured-row sidecar=... identity=<row> base=...").
REQUESTED_IDENTITY = re.compile(r"\bidentity=(\S+)")


def attempt_identity(entry):
    """Which row an attempt record says it measured, named the way that record names it.

    Three shapes exist in the log's history: `comparator` (written now), `identity` (the early harness),
    and -- for both accepted gate-3 baselines -- neither, with the row named only in the `identity=` note
    the sidecar wrote into `refusal`. Reading only the first two is not a cosmetic gap: it filed two real
    series under `?`, printed `measured=0`, and turned both rows' horizon sentence into "instrument
    unable", which is the one claim a measurement falsifies. The note is validated against the registry,
    so a stray identity stays unattributed instead of being credited to whichever row it resembles.
    """
    named = entry.get("comparator") or entry.get("identity")
    if not named and entry.get("refusal"):
        match = REQUESTED_IDENTITY.search(entry["refusal"])
        named = match.group(1) if match else None
    if not named:
        return UNATTRIBUTED
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                    "tests", "skeptic"))
    from comparators import COMPARATORS
    return named if named in COMPARATORS else UNATTRIBUTED


def forward_counts(watch_log=WATCH_LOG, attempt_log=ATTEMPT_LOG):
    """Forwards per row and how many of them produced a series.

    ONE INVOCATION WRITES TWO LINES: `launch` when the harness is invoked, `launched`/`measured` when it
    returns. Summing both double-counts every forward -- 2,390/775 instead of the true 1,195/388. The unit
    of accounting is the INVOCATION, so only `launch` is counted here; `launched` minus `launch` is reported
    separately as `in_flight`, because a launch with no return line is an invocation still running when the
    watcher was stopped, and the record should name it rather than make a reader reconcile a vanished event.

    A series is attributed by `attempt_identity`; anything it cannot credit lands under UNATTRIBUTED and is
    surfaced by the horizon, never silently dropped.
    """
    forwards, returned, measured = {}, 0, {}
    for entry in load_jsonl(watch_log, "watch log"):
        action = entry.get("action")
        row = entry.get("row", UNATTRIBUTED)
        if action == "launch":
            forwards[row] = forwards.get(row, 0) + 1
        elif action in ("launched", "measured", "invoked"):
            returned += 1
    for entry in load_jsonl(attempt_log, "attempt log"):
        if entry.get("values"):
            key = attempt_identity(entry)
            measured[key] = measured.get(key, 0) + 1
    return forwards, sum(measured.values()), returned, measured
                            # interval. A file that stopped growing is indistinguishable from one nobody
                            # has checked yet, so a rate from a stale log is refused, not caveated.
MIN_WINDOWS = 30            # independent windows, NOT raw starts: at 5s sampling with D=600s, thirty
                            # consecutive starts span 150s -- about a quarter of one window. Counting
                            # starts would let a band print a confident rate from minutes of data.
# D is instrument-specific: episode exposure scales with session length, so scheduling a two-minute
# capture by a ten-minute rig's D would over-restrict it. Frozen per instrument, not globally.
INSTRUMENT_D = {"gate3_split": 600, "retention-coarse": 120, "retention-decision": 700}
THRESHOLDS = (1.0, 1.2, 1.5, 1.8, 2.0, 2.33)


def read_load():
    with open("/proc/loadavg") as handle:
        return float(handle.read().split()[0])


def sample(path, interval):
    while True:
        record = {"t": time.time(), "load": read_load()}
        with open(path, "a") as handle:
            handle.write(json.dumps(record) + "\n")
        time.sleep(interval)


def load_records(path):
    """The ambient log, read by the same strict reader as every other ledger the machinery reads.

    The ambient log feeds the mode gate (every spend consults it) and yes_runs/coverage (the nightly
    sentence and staleness gate). A torn line skipped silently would mean exact counts printed over
    thinned data — refuse with path and line number instead.

    Samples only: event lines (quarantine markers) are provenance, invisible to the statistics — a
    marker has no "load" and must never reach the mode gate or the counts. Use `quarantine_events`
    for the markers.
    """
    records = load_jsonl(path, "ambient log")
    samples = [item for item in records if "load" in item]
    samples.sort(key=lambda item: item["t"])
    return samples


def binomial_cdf(k, n, p):
    """P(X <= k) for X ~ Binomial(n, p). Used for the exact one-sided upper bound."""
    if p <= 0.0:
        return 1.0
    if p >= 1.0:
        return 1.0 if k >= n else 0.0
    return sum(math.comb(n, i) * (p ** i) * ((1.0 - p) ** (n - i)) for i in range(0, k + 1))


def clopper_pearson_upper(k, n, confidence=0.95):
    """Exact one-sided upper bound on a rate: the p where P(X <= k; n, p) = 1 - confidence.

    A band with zero observed episodes reports P=0 as a POINT estimate, which is a lower bound wearing
    certainty's clothes; 0 of 30 windows is still consistent with a ~9.5% episode rate, so a scheduling
    decision has to be taken on the bound, not the point.
    """
    if n <= 0:
        return 1.0
    target = 1.0 - confidence
    low, high = 0.0, 1.0
    for _ in range(80):
        mid = (low + high) / 2.0
        if binomial_cdf(k, n, mid) > target:
            low = mid
        else:
            high = mid
    return high


def wilson_ci(k, n, z=1.96):
    """Binomial CI for a share, so a phase-mix figure arrives with its precision."""
    if n == 0:
        return (float("nan"), float("nan"))
    phat = k / float(n)
    denom = 1.0 + z * z / n
    centre = (phat + z * z / (2 * n)) / denom
    half = z * math.sqrt(phat * (1 - phat) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def segments_of(records, interval, max_age):
    """Contiguous runs of the series, split at holes -- the unit the phase-mix check compares."""
    segments, current = [], []
    previous = None
    for record in records:
        if previous is not None and record["t"] - previous > max(2 * interval, max_age):
            segments.append(current)
            current = []
        current.append(record)
        previous = record["t"]
    if current:
        segments.append(current)
    return segments


def phase_stretches(records, interval, max_age, delimiter):
    """Contiguous phase stretches under a frozen delimiter.

    'threshold' splits where the 2.00 phase-mix boundary is crossed; 'episode' splits where the span
    allowance is exceeded, i.e. on the map's own episode structure. The two assign windows differently --
    a drift from 1.6 to 2.4 crosses the threshold but may contain no span episode -- which is exactly why
    the choice is a ruling and not a default.
    """
    if not records:
        return []
    bounds = max(2 * interval, max_age)
    stretches = []
    start = records[0]["t"]
    previous = records[0]
    anchor = records[0]["load"]
    for record in records[1:]:
        split = False
        if record["t"] - previous["t"] > bounds:
            split = True
        elif delimiter == "threshold":
            split = (previous["load"] <= 2.00) != (record["load"] <= 2.00)
        else:                                  # 'episode': a span breach restarts the stretch
            split = abs(record["load"] - anchor) > SPAN_ALLOWANCE
        if split:
            stretches.append((start, previous["t"]))
            start = record["t"]
            anchor = record["load"]
        else:
            anchor = min(anchor, record["load"]) if record["load"] < anchor else anchor
        previous = record
    stretches.append((start, records[-1]["t"]))
    return [item for item in stretches if item[1] - item[0] > 0]


def windows_needed(rate):
    """Windows required for a zero-event band to claim P_upper <= rate (r and floor freeze together)."""
    if rate <= 0.0:
        return float("inf")
    return math.ceil(math.log(0.05) / math.log(1.0 - rate))


def percentile(values, fraction):
    if not values:
        return float("nan")
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


def report(path, duration, synthetic=False, rate_bar=None, max_age=MAX_AGE, phase_delimiter=None):
    records = load_records(path)
    if len(records) < 2:
        print("ambient_map: need at least two samples to report (have %d)" % len(records))
        return 2
    age = time.time() - records[-1]["t"]
    stale = age > max_age
    print("  freshness  last_sample=%.0fs ago  max_age=%ds  stale=%s"
          % (age, max_age, "yes" if stale else "no"))
    if stale:
        print("  REFUSED: the log's last sample is older than the freshness threshold, so this file "
              "describes a past window, not the box now. No rate is quoted from a stale log.")
        return 3
    span_seconds = records[-1]["t"] - records[0]["t"]
    gaps = sorted(records[i]["t"] - records[i - 1]["t"] for i in range(1, len(records)))
    interval = gaps[len(gaps) // 2] if gaps else 0.0
    # A log can carry holes (the sampler died once and was restarted 45 h later). Coverage is what the
    # samples actually span, not first-to-last, and a hole must be named rather than averaged into it.
    holes = [gap for gap in gaps if gap > max(2 * interval, max_age)]
    covered = span_seconds - sum(holes)
    loads = [item["load"] for item in records]
    print("ambient_map  samples=%d  covered=%.1f min in %d segment(s)  interval=%.1fs  span_allowance=%.1f"
          "  window=%.0fs"
          % (len(records), covered / 60.0, len(holes) + 1, interval, SPAN_ALLOWANCE, duration))
    print("  rate_rule=%s  tol=%.1fs  (window-level rates die with a window-rule change; occupancy "
          "shares count samples and survive it)" % (RATE_RULE, max(2 * interval, 1.0)))
    if holes:
        print("  coverage holes: %d gap(s) larger than %ds, largest %.1f h — first-to-last span is "
              "%.1f h but only %.1f h of it is sampled"
              % (len(holes), max(2 * interval, max_age), max(holes) / 3600.0, span_seconds / 3600.0,
                 covered / 3600.0))
    print("  source=%s" % ("SYNTHETIC -- metric validation only. The flatness of this table is a "
                          "property of the fixture (episodes placed independently of start ambient), "
                          "not behaviour of the box; only an observed log can test that."
                          if synthetic else "observed (this box's own sampling)"))
    print("  ambient  min=%.2f  p50=%.2f  p90=%.2f  max=%.2f"
          % (min(loads), percentile(loads, 0.5), percentile(loads, 0.9), max(loads)))

    starts = [(index, item["t"], item["load"]) for index, item in enumerate(records)]
    print("  threshold  starts   indep  P_hat   P_upper(95%)   needed_h*")
    for threshold in THRESHOLDS:
        eligible = [(index, load) for index, _, load in starts if load <= threshold]
        if not eligible:
            print("  %-10.2f %-8d %-6s insufficient data" % (threshold, 0, "0"))
            continue
        # Greedy non-overlapping selection: a window that starts within D of the last accepted one is
        # the same observation twice, so it cannot be evidence twice.
        independent, last_t = [], None
        for index, _ in eligible:
            if last_t is None or records[index]["t"] - last_t >= duration:
                independent.append(index)
                last_t = records[index]["t"]
        occupancy = len(eligible) / float(len(records))
        needed_h = (MIN_WINDOWS * duration / 3600.0 / occupancy) if occupancy else float("inf")
        unstable = over = censored_head = censored_tail = 0
        tolerance = max(2 * interval, 1.0)
        for index in independent:
            horizon_end = records[index]["t"] + duration
            observed = [(item["t"], item["load"]) for item in records[index:]
                        if item["t"] <= horizon_end]
            if not observed:
                censored_tail += 1
                continue
            # A window counts only if BOTH ends are observed: a horizon whose tail falls in a gap reads a
            # small span off a truncated fragment and would be recorded stable while the unsampled bulk is
            # unknown. Head check matters for partial gaps -- an empty hole cannot be entered, but a sparse
            # one can, and a guard shaped to a polite hole is a guard shaped to miss the next one.
            if observed[0][0] - records[index]["t"] > tolerance:
                censored_head += 1
                continue
            if observed[-1][0] < horizon_end - tolerance:
                censored_tail += 1
                continue
            values = [value for _, value in observed]
            if max(values) - min(values) > SPAN_ALLOWANCE:
                unstable += 1
            if max(values) > 3.0:
                over += 1
        count = len(independent)
        observed_count = count - censored_head - censored_tail
        point = unstable / observed_count if observed_count else float("nan")
        upper = clopper_pearson_upper(unstable, observed_count) if observed_count else float("nan")
        line = ("  %-10.2f %-8d %-6d %-7s %-14s"
                % (threshold, len(eligible), count,
                   "%.3f" % point if count else "-", "%.3f" % upper if count else "-"))
        if observed_count < MIN_WINDOWS:
            line += (" insufficient (%d observed of %d indep < %d; censored_head=%d censored_tail=%d; "
                     "band %.1f%% of log, needs ~%.0f h)"
                     % (observed_count, count, MIN_WINDOWS, censored_head, censored_tail,
                        occupancy * 100.0, needed_h))
        elif rate_bar is not None:
            line += (" [censored_head=%d censored_tail=%d]" % (censored_head, censored_tail))
            line += (" CLEARS r=%.2f" % rate_bar if upper <= rate_bar
                     else " does not clear r=%.2f (needs ~%d indep)" % (rate_bar,
                                                                       windows_needed(rate_bar)))
        print(line)
    # f = the share of samples inside the band: the phase mix that needed_h divides by. Reported with its
    # binomial CI and per segment, because a projection from a partial log is dominated by whichever phase
    # the sample caught -- so whether f is stationary is a question the report should answer, not assume.
    mix_threshold = 2.00
    in_band = sum(1 for value in loads if value <= mix_threshold)
    low_f, high_f = wilson_ci(in_band, len(loads))
    print("  phase mix  f = share of samples <= %.2f:" % mix_threshold)
    print("    pooled  f=%.1f%%  CI[%.1f, %.1f]  n=%d" % (100.0 * in_band / len(loads), 100.0 * low_f,
                                                       100.0 * high_f, len(loads)))
    pieces = segments_of(records, interval, max_age)
    spans = []
    for number, piece in enumerate(pieces, 1):
        hits = sum(1 for item in piece if item["load"] <= mix_threshold)
        low_piece, high_piece = wilson_ci(hits, len(piece))
        spans.append((low_piece, high_piece))
        print("    seg %d   f=%.1f%%  CI[%.1f, %.1f]  n=%d  (%.1f min)"
              % (number, 100.0 * hits / len(piece), 100.0 * low_piece, 100.0 * high_piece,
                 len(piece), (piece[-1]["t"] - piece[0]["t"]) / 60.0))
    if len(spans) > 1:
        disjoint = any(spans[i][1] < spans[j][0] or spans[j][1] < spans[i][0]
                       for i in range(len(spans)) for j in range(i + 1, len(spans)))
        print("    consistency: %s%s" % (
            "DISAGREE (segment CIs disjoint)" if disjoint else "consistent within the CIs",
            " — the phase mix is non-stationary, so needed_h*'s stationary-mix assumption is "
            "undecidable here: two disjoint segments are two PHASE samples, and a short busy segment gives"
            " disjoint CIs even under a perfectly stationary mix -- non-stationarity or phase-sampling,"
            " undecidable until the log spans a cycle"
            if disjoint else ""))
    # Disjoint bands, because the cumulative table above is NESTED: every window counted at start<=1.00 is
    # also counted at start<=2.33, so a difference between those rows is partly composition. A gradient can
    # only be claimed on disjoint strata or a trend statistic.
    edges = [(0.0, 1.0), (1.0, 1.2), (1.2, 1.5), (1.5, 1.8), (1.8, 2.0), (2.0, float("inf"))]
    print("  disjoint bands (start ambient strata, not nested):")
    bins = []
    for low_edge, high_edge in edges:
        members = [(index, load) for index, _, load in starts
                   if low_edge < load <= high_edge or (low_edge == 0.0 and load <= high_edge)]
        if not members:
            continue
        chosen, last_t = [], None
        for index, _ in members:
            if last_t is None or records[index]["t"] - last_t >= duration:
                chosen.append(index)
                last_t = records[index]["t"]
        counted = 0
        unstable = 0
        tolerance = max(2 * interval, 1.0)
        for index in chosen:
            horizon_end = records[index]["t"] + duration
            observed = [(item["t"], item["load"]) for item in records[index:] if item["t"] <= horizon_end]
            if not observed:
                continue
            if observed[0][0] - records[index]["t"] > tolerance:
                continue
            if observed[-1][0] < horizon_end - tolerance:
                continue
            counted += 1
            values = [value for _, value in observed]
            if max(values) - min(values) > SPAN_ALLOWANCE:
                unstable += 1
        label = "%s-%s" % ("0" if low_edge == 0.0 else "%.2f" % low_edge,
                           "inf" if high_edge == float("inf") else "%.2f" % high_edge)
        if counted:
            print("    %-12s indep=%-4d events=%-3d P_hat=%.3f  P_upper=%.3f"
                  % (label, counted, unstable, unstable / counted,
                     clopper_pearson_upper(unstable, counted)))
        else:
            print("    %-12s indep=0" % label)
        bins.append((counted, unstable, (low_edge + (2.0 if high_edge == float("inf") else high_edge)) / 2.0))
    usable = [(n, k, score) for n, k, score in bins if n > 0]
    total_n = sum(n for n, _, _ in usable)
    total_k = sum(k for _, k, _ in usable)
    if total_n > 1 and 0 < total_k < total_n:
        pbar = total_k / float(total_n)
        weighted = sum(score * n for n, _, score in usable)
        numerator = sum(score * (k - n * pbar) for n, k, score in usable)
        variance = pbar * (1 - pbar) * (sum(n * score * score for n, _, score in usable)
                                        - weighted * weighted / total_n)
        if variance > 0:
            z_value = numerator / math.sqrt(variance)
            p_value = 2 * (1 - 0.5 * (1 + math.erf(abs(z_value) / math.sqrt(2))))
            print("    trend (Cochran-Armitage on disjoint strata): z=%.2f  p=%.3f  %s"
                  % (z_value, p_value, "gradient supported" if p_value < 0.05
                     else "no trend detected at this n"))
            print("    score convention: strata scored at their lower edge; the open top stratum [2.00, inf) "
                  "is scored 2.0 because its midpoint is unbounded. A different score changes |z|, not the "
                  "direction at these event rates -- the magnitude is convention-conditioned and every "
                  "citation must say so.")
        else:
            print("    trend: not computable (zero variance)")
    else:
        print("    trend: not computable yet (needs events and non-events across strata)")
    # Within-phase attribution: does the ambient gradient survive inside a single phase stretch, or is
    # ambient a proxy for the box being in a busy phase? The delimiter is DELIBERATELY not defaulted --
    # two candidate rules already exist on the board (contiguous runs bounded by span-episode structure,
    # and the fixed 2.00 phase-mix boundary) and they assign windows differently, so choosing after seeing
    # the result would be a plausibility constant. The block refuses until one is frozen by ruling.
    if phase_delimiter is None:
        print("  within-phase attribution: NOT COMPUTED — phase delimiter not frozen. Pass "
              "--phase-delimiter episode|threshold once the room rules which one governs; the two assign "
              "windows differently and the gradient may move with the choice.")
    else:
        phases = phase_stretches(records, interval, max_age, phase_delimiter)
        print("  within-phase attribution (delimiter=%s, %d phase stretch(es)):" % (phase_delimiter,
                                                                                  len(phases)))
        for number, (phase_start, phase_end) in enumerate(phases, 1):
            inner = [(index, load) for index, _, load in starts
                     if phase_start <= records[index]["t"] <= phase_end]
            chosen, last_t = [], None
            for index, _ in inner:
                if last_t is None or records[index]["t"] - last_t >= duration:
                    chosen.append(index)
                    last_t = records[index]["t"]
            counted = unstable = 0
            low_stratum = high_stratum = low_events = high_events = 0
            tolerance = max(2 * interval, 1.0)
            for index in chosen:
                horizon_end = records[index]["t"] + duration
                observed = [(item["t"], item["load"]) for item in records[index:] if item["t"] <= horizon_end]
                if not observed:
                    continue
                if observed[0][0] - records[index]["t"] > tolerance:
                    continue
                if observed[-1][0] < horizon_end - tolerance:
                    continue
                counted += 1
                event = max(value for _, value in observed) - min(value for _, value in observed) > SPAN_ALLOWANCE
                unstable += 1 if event else 0
                if records[index]["load"] <= 1.5:
                    low_stratum += 1
                    low_events += 1 if event else 0
                else:
                    high_stratum += 1
                    high_events += 1 if event else 0
            span_min = (phase_end - phase_start) / 60.0
            if counted < 6 or low_stratum < 2 or high_stratum < 2:
                print("    phase %d (%.0f min): insufficient per phase at this N — windows=%d "
                      "strata(<=1.50:%d, >1.50:%d); more quiet-phase accumulation, not a reinterpretation"
                      % (number, span_min, counted, low_stratum, high_stratum))
            else:
                rate_low = low_events / float(low_stratum)
                rate_high = high_events / float(high_stratum)
                print("    phase %d (%.0f min): windows=%d  P(<=1.50)=%.2f (%d/%d)  P(>1.50)=%.2f (%d/%d)  %s"
                      % (number, span_min, counted, rate_low, low_events, low_stratum, rate_high,
                         high_events, high_stratum,
                         "gradient PERSISTS within phase" if rate_high - rate_low >= 0.3
                         else "gradient vanishes within phase (ambient looks like a phase proxy)"))
        print("    note: cells are sparse by construction at this N; 'insufficient per phase' is the "
              "pre-registered most-likely outcome and is not the proxy answer.")

    print("  note: the CUMULATIVE rows above are nested samples, so their difference is partly composition;"
          " a gradient claim needs these disjoint strata or the trend line, and both inherit the phase"
          " scope -- phase-scoped until a full cycle is covered.")
    print("  note: P_hat is the point estimate; P_upper(95%) is the exact one-sided Clopper-Pearson "
          "bound. A zero-episode band reads P_hat=0 and P_upper~3/n -- scheduling must use the bound, "
          "because 0 of 30 is still consistent with ~9.5%, and a threshold r below that cap can never "
          "clear at n=30 (the floor and r freeze together).")
    print("  phase: these rates are measured over the phase(s) the log covers -- see the "
          "phase-of-cycle line below; a quiet-phase rate does not transfer to busy-phase starts.")
    print("  note: P(span) is the stability rule the rig actually fails; P(max>3.0) is context only, "
          "because absolute trace values do not gate under the split rule")
    print("  * needed_h divides by OVERALL occupancy, i.e. it assumes the band's share of the clock is "
          "stationary. On a short log that figure is a projection, not a measurement; the hourly table "
          "below is what turns it into a schedule once the log covers a gateway cycle.")
    if span_seconds >= 2 * 3600:
        buckets = {}
        for item in records:
            hour = time.strftime("%H", time.localtime(item["t"]))
            buckets.setdefault(hour, []).append(item["load"])
        print("  occupancy by hour (share of samples <= 2.00 | median ambient):")
        rows = []
        for hour in sorted(buckets):
            values = buckets[hour]
            share = sum(1 for value in values if value <= 2.0) / float(len(values))
            rows.append("%sh %.0f%%/%.2f" % (hour, share * 100.0, percentile(values, 0.5)))
        for chunk in range(0, len(rows), 6):
            print("    " + "   ".join(rows[chunk:chunk + 6]))
        # Elapsed coverage is not cycle coverage: a schedule's validity depends on the pattern repeating,
        # and the gateway cycle's length is one of the things this map exists to measure. Until the log
        # spans whole days, the table is one partial cycle and says so where it prints.
        if span_seconds < 24 * 3600:
            print("  phase-of-cycle unknown — one partial cycle (%.1f h). Hourly shares describe the "
                  "clock the log covers, not a repeating schedule; they become a schedule only once "
                  "consecutive days can be compared." % (span_seconds / 3600.0))
        else:
            days = {}
            for item in records:
                stamp = time.localtime(item["t"])
                days.setdefault((stamp.tm_yday, stamp.tm_hour), []).append(item["load"])
            pairs = []
            for (day, hour) in list(days):
                previous = days.get((day - 1, hour))
                if previous and days[(day, hour)]:
                    current = days[(day, hour)]
                    pairs.append((hour, sum(1 for v in current if v <= 2.0) / float(len(current)),
                                  sum(1 for v in previous if v <= 2.0) / float(len(previous))))
            if pairs:
                print("  cycle stability: %d same-hour pairs across consecutive days, tolerance NOT yet "
                      "frozen — values reported, no verdict" % len(pairs))
                for hour, now, before in sorted(pairs)[:6]:
                    print("    %sh  today %.0f%%  previous %.0f%%" % (hour, now * 100, before * 100))
            else:
                print("  cycle stability: not evaluable — no same-hour pair across consecutive days")
    else:
        print("  occupancy by hour: not printed — the log covers %.1f min, less than one cycle; the "
              "hourly table appears once it spans two hours or more" % (span_seconds / 60.0))
    return 0


def trailing_state(path, target=TARGET_LOAD, band=BAND, share=MODE_SHARE, minimum=MODE_MIN_SAMPLES,
                   max_age=MAX_AGE):
    """Trailing window over the most recent samples: is this stretch schedulable?

    The table's per-hour share answers "which hours are usually quiet"; this answers "is the box in the
    quiet mode *now*". Both are needed because neither implies the other: a busy hour can hold a single
    in-band dip, and the pointwise reading gate would wave that dip through while the mode is unschedulable.
    """
    records = load_records(path)
    if not records:
        return {"state": "insufficient", "n": 0, "share": 0.0, "age": None}
    age = time.time() - records[-1]["t"]
    if age > max_age:
        return {"state": "stale", "n": len(records), "share": 0.0, "age": age}
    window = records[-minimum:]
    low, high = max(0.0, target - band), target + band
    inside = sum(1 for record in window if low <= record["load"] <= high)
    fraction = inside / len(window) if window else 0.0
    if len(window) < minimum:
        state = "insufficient"
    else:
        state = "yes" if fraction >= share else "no"
    return {"state": state, "n": len(window), "share": fraction, "age": age}


def row_outcomes(path, minimum=MODE_MIN_SAMPLES, share=MODE_SHARE):
    """Per-row schedulability replay: which quiet reached `yes`, how often, and when it last did.

    The expiry verdict decomposes per row because the two questions decay differently -- an afternoon
    hypothesis already weakened, a night candidate one observation old -- so "neither mode offered a window"
    would bundle two findings into one sentence. Replays the trailing rule over the log, so the answer comes
    from the instrument rather than from anyone's memory of the evenings.
    """
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                    "tests", "skeptic"))
    from comparators import COMPARATORS

    records = load_records(path)
    rows = []
    for identity, entry in sorted(COMPARATORS.items()):
        if entry.get("gate") != "gate3" or not entry.get("pending"):
            continue
        target, band = entry.get("target_load"), entry.get("launch_tolerance")
        if target is None or band is None:
            continue
        low, high = max(0.0, target - band), target + band
        flags, last_yes = [], None
        for index, record in enumerate(records):
            if index + 1 < minimum:
                flags.append(False)
                continue
            window = records[index + 1 - minimum:index + 1]
            inside = sum(1 for item in window if low <= item["load"] <= high)
            ok = inside / minimum >= share
            flags.append(ok)
            if ok:
                last_yes = record["t"]
        runs = 0
        for index in range(len(flags)):
            if flags[index] and (index == 0 or not flags[index - 1]):
                runs += 1
        rows.append({"identity": identity,
                     "label": "night" if target < 0.5 else "afternoon",
                     "target": target, "band": [round(low, 2), round(high, 2)],
                     "yes_runs": runs,
                     "last_yes_age_h": (None if last_yes is None
                                        else round((records[-1]["t"] - last_yes) / 3600.0, 2)),
                     "pending_recurrence": bool(entry.get("pending_recurrence"))})
    return rows


OUTCOME_MEASURED_UNJUDGED = "measured-unjudged"


class PairRecordError(Exception):
    """A ledger line that cannot be read. Refused with its line number — never skipped.

    "Skipped, never invented" was right for a report reader; the ledger now gates verdicts, so a
    skipped line is quietly lost evidence: a dropped pair shrinks the sequence (4/5, undecided, the
    watcher continues) and shifts any n-dependent threshold computed over the ledger. All three
    readers parse through `load_pair_record`, so one consumer cannot refuse while another skips —
    the producer/reader disagreement that produced the false `measured=0`, worn by the parse layer.
    """


def load_jsonl(path, label):
    """Every line of a JSONL ledger as parsed objects, or PairRecordError naming path and line.

    One strict reader for every ledger the horizon reads. A torn line silently skipped is
    directional evidence loss: a dropped series window removes the evidence that made a stop
    causal and the sentence falls back to bare `measured-unjudged` with the cause unread in the log.
    Refuse with the line number, never drop.
    """
    entries = []
    if not path or not os.path.exists(path):
        return entries
    with open(path) as handle:
        for number, line in enumerate(handle, 1):
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except ValueError as error:
                raise PairRecordError("%s %s line %d: %s — refusing rather than dropping a line "
                                      "from a ledger the horizon reads" % (label, path, number, error))
    return entries


def load_pair_record(path):
    """Every line of the durable pair record, or PairRecordError naming the line."""
    return load_jsonl(path, "pair record")


def discharge_count(path=None):
    """How many pair lines carry the supervised-discharge stamp -- the addressable answer to the
    11-25 stop-the-line ("one supervised real capture against a pending row exits 0 end to end").

    A count, never a red: 0 is honest until the sitting runs; the re-arm request is issued only when
    the count reads exactly 1; the stamp names the artifact (`supervised_discharge` seat,
    `supervised_discharge_t` timestamp) and has no admissibility effect -- the emission stamp is
    final, so the discharge pair stays evidence-only forever.
    """
    records = load_pair_record(PAIR_RECORD if path is None else path)
    return sum(1 for item in records if item.get("supervised_discharge"))


def completed_pairs(pair_record):
    """Identities whose pair is complete with a real verdict -- presence beats any later absence."""
    done = {}
    for entry in load_pair_record(pair_record):
        if entry.get("pair_status") == "complete" and entry.get("verdict") in ("pass", "miss"):
            done[entry.get("launch_row")] = entry["verdict"]
    return done


def stop_entries(watch_log=WATCH_LOG):
    """Every recorded stop per row, in log order: {launch_row: [{"reason", "t", "t_end"}, ...]}.

    The watch log is append-only across nights, so a row can accumulate several distinct tagged
    stops. A per-row dict of reasons would keep one reason and destroy every other stop's time --
    forcing "last wins" by accident and making the causal-window rule unimplementable. The list
    keeps each stop's own `t`/`t_end`; a branch that wants the last stop asks for it explicitly.
    """
    stops = {}
    for entry in load_jsonl(watch_log, "watch log"):
        if entry.get("action") == "stop":
            row = entry.get("row", UNATTRIBUTED)
            stops.setdefault(row, []).append({
                "reason": entry.get("reason") or "unspecified",
                "t": entry.get("t"),
                "t_end": entry.get("t_end"),
            })
    return stops


def last_stop(stops, key):
    """The last recorded stop for a row (file order is time order) or None."""
    entries = (stops or {}).get(key) or []
    return entries[-1] if entries else None


def causal_stop_reasons(windows, stops):
    """Reasons of the stops whose invocation window overlaps this row's measured series.

    A stop is causal for the measured-unjudged state iff the row's measured series includes entries
    inside that stop's invocation window (`t`..`t_end`). A stop from another night leaves the state
    untagged -- recency is not causality. Several causal stops are all named, in log order.
    """
    reasons = []
    for stop in stops or []:
        start, end = stop.get("t"), stop.get("t_end")
        if start is None:
            continue
        end = end if end is not None else start
        for series_start, series_end in windows or []:
            if series_start is None or series_end is None:
                continue
            if series_start <= end and start <= series_end:
                reasons.append(stop["reason"])
                break
    return reasons


def measured_windows(attempt_log=ATTEMPT_LOG):
    """Per-row windows of measured series: {row: [(t_start, t_end), ...]} from attempt records that
    carry values. Read against a stop's invocation window by `causal_stop_reasons`."""
    windows = {}
    for entry in load_jsonl(attempt_log, "attempt log"):
        if entry.get("values"):
            key = attempt_identity(entry)
            start = entry.get("t_start", entry.get("t"))
            end = entry.get("t_end", entry.get("t"))
            windows.setdefault(key, []).append((start, end))
    return windows


def hold_rows(pair_record):
    """Rows whose pair is held as evidence-only because the emission rule is not frozen.

    The pair line stamps `hold: "rule-not-frozen"` when either lock refuses (the landing rev is unset
    or the hold token is absent from the emitting note). The pair is COMPLETE and the instrument ran --
    filing that under "the pair is not complete" or under an instrument refusal would be one more
    absence claim about a state that is neither.
    """
    held = set()
    for entry in load_pair_record(pair_record):
        if entry.get("hold") == "rule-not-frozen":
            held.add(entry.get("launch_row"))
    return held


def row_horizon_outcome(row, forwards, measured_by_row, done, live, stops=None, held=None,
                        measured_windows=None, quarantine_gaps=0):
    """One sentence for one row, from that row's own status.

    A recorded verdict is checked FIRST: a complete pair at 16:00 followed by a dead sampler at 23:59 must
    not be relabelled "insufficient observation". Liveness then gates only claims of ABSENCE.

    A series nobody can attribute also vetoes the absence claim, and for the same reason liveness does: it
    is positive evidence the instrument ran. Withholding the sentence is the honest move — the two
    rows may each hold one of the unattributed series, or neither.

    Zero forwards is not one state. A row with candidate windows and no forwards either stood down on a
    recorded stop (the stop line carries the reason) or never ran at all; filing both under "no
    schedulable window observed" was the third instance of a producer growing a state the sentence
    reader filed under the old absence label — and it contradicted its own count on the same line.

    Registered stop-selection rule, per branch (each is asserted by a case in the standing check):
      - forwards branches (zero/positive): the LAST recorded stop for the row names the cause -- the
        stop is the state;
      - measured-unjudged: causal only when the stop's invocation window (`t`..`t_end`) overlaps the
        row's measured series in the attempt log -- a stop from another night is not the reason the
        judgment never happened and leaves the sentence untagged;
      - verdict-done / held / attribution-incomplete: no tag -- those sentences name their own state
        (a completed pair, rule-not-frozen, the unattributed series), and stops there are history.
    """
    key = row["identity"]
    forwards_here = forwards.get(key, 0)
    measured_here = measured_by_row.get(key, 0)
    label = row["label"]
    if key in done:
        return "%s: pair complete, verdict=%s (mode-labelled) — no horizon sentence owed" % (label, done[key])
    if key in (held or ()):
        return (("%s: rule-not-frozen — the pair ran and is complete, recorded as evidence-only; the "
                 "emission-regression rule is not frozen, so no verdict can be emitted") % label)
    if measured_here:
        causes = causal_stop_reasons((measured_windows or {}).get(key), (stops or {}).get(key))
        if causes:
            return ("%s: %s (%s) — a real measurement exists and the pair is not complete; the baseline "
                    "carries past the horizon as the row's captured load (half-pair rule) and the "
                    "subject question carries with it"
                    % (label, OUTCOME_MEASURED_UNJUDGED, ", ".join(causes)))
        return ("%s: %s — a real measurement exists and the pair is not complete; the baseline carries past "
                "the horizon as the row's captured load (half-pair rule) and the subject question carries "
                "with it" % (label, OUTCOME_MEASURED_UNJUDGED))
    if measured_by_row.get(UNATTRIBUTED):
        return ("%s: attribution-incomplete — %d measured series in the attempt log name no row; this row's "
                "sentence is withheld rather than claiming a window the instrument could not spend"
                % (label, measured_by_row[UNATTRIBUTED]))
    if not live:
        if quarantine_gaps:
            return ("%s: insufficient observation (quarantine gap: %d repair(s) recorded) — the "
                    "sampler was not live at the horizon" % (label, quarantine_gaps))
        return "%s: insufficient observation — the sampler was not live at the horizon" % label
    if forwards_here:
        # A stop recorded after forwards is the same named cause as the zero-forward branch: the
        # capture's comparator refusals and the harness's emission refusals happen mid-run, so the
        # tag must reach the sentence here too, not only when forwards == 0. Last stop names it.
        stop = last_stop(stops, key)
        if stop:
            return ("%s: %s (%s) — yes_windows=%d forwards=%d measured=0: the watcher stopped on a "
                    "recorded stop" % (label, OUTCOME_INSTRUMENT_UNABLE, stop["reason"], row["yes_runs"],
                                       forwards_here))
        return ("%s: %s — yes_windows=%d forwards=%d measured=0"
                % (label, OUTCOME_INSTRUMENT_UNABLE, row["yes_runs"], forwards_here))
    if row["yes_runs"] > 0:
        stop = last_stop(stops, key)
        if stop:
            return ("%s: %s (%s) — yes_windows=%d forwards=0 measured=0: the watcher stood down on a "
                    "recorded stop" % (label, OUTCOME_INSTRUMENT_UNABLE, stop["reason"], row["yes_runs"]))
        return ("%s: windows-observed-not-launched — yes_windows=%d forwards=0 measured=0 and no stop "
                "recorded: the watcher did not run" % (label, row["yes_runs"]))
    return "%s: no schedulable window observed (%d candidate window(s) at 0 forwards)" % (label, row["yes_runs"])


def horizon_status(path, now=None, end=None, watch_log=WATCH_LOG, attempt_log=ATTEMPT_LOG,
                   pair_record=PAIR_RECORD):
    """Days left to the frozen horizon, per-row status sentences, and the liveness the outcome depends on.

    Every reachable per-row status has a sentence fixed BEFORE the horizon can fire, because an instrument
    that improvises its wording at the moment it fires is the post-hoc narration this cycle has refused each
    time. Ordering: a recorded verdict is checked first (presence beats a later absence -- a pair completed
    at 16:00 must not be relabelled by a sampler that died at 23:00); liveness then gates only the claims of
    absence (a window never spent), never a measurement that already exists. One sentence per row: the two
    rows can land in different cases and are never bundled.
    """
    import datetime

    records = load_records(path)
    now = time.time() if now is None else now
    end = datetime.datetime(*(end or HORIZON_END)).timestamp()
    days_left = (end - now) / 86400.0
    counts = quarantine_counts(path)
    if not records:
        return {"expired": days_left <= 0, "days_left": days_left, "live": False, "coverage_h": 0.0,
                "largest_gap_h": None, "quarantines": counts["quarantines"],
                "quarantines_verified": counts["verified"], "quarantine_gaps": 0,
                "outcome": "insufficient observation — no samples"}
    age = now - records[-1]["t"]
    gaps = [records[i + 1]["t"] - records[i]["t"] for i in range(len(records) - 1)]
    largest = max(gaps) / 3600.0 if gaps else 0.0
    # A quarantine marker sitting inside a sampling gap is a repair that removed minutes from the
    # series: the gap has a recorded cause, and the sentence beside it must say so.
    repair_gaps = 0
    for event in quarantine_events(path):
        stamp = event.get("t")
        if stamp is None:
            continue
        for index in range(len(records) - 1):
            if records[index]["t"] <= stamp <= records[index + 1]["t"]:
                repair_gaps += 1
                break
    # Coverage is the sum of the intervals actually sampled -- NOT span minus sum-of-gaps, which is
    # identically zero because the consecutive gaps partition the span.
    tolerance = max(2 * 5, MAX_AGE)
    covered = sum(gap for gap in gaps if gap <= tolerance) / 3600.0
    live = age <= MAX_AGE
    result = {"expired": days_left <= 0, "days_left": days_left, "live": live, "age": age,
              "coverage_h": covered, "largest_gap_h": largest,
              "quarantines": counts["quarantines"], "quarantines_verified": counts["verified"],
              "quarantine_gaps": repair_gaps}
    result["rows"] = row_outcomes(path)
    if days_left <= 0:
        forwards, _measured_total, returned, measured_by_row = forward_counts(watch_log, attempt_log)
        done = completed_pairs(pair_record)
        stops = stop_entries(watch_log)
        windows = measured_windows(attempt_log)
        held = hold_rows(pair_record)
        result["per_row_outcomes"] = [row_horizon_outcome(row, forwards, measured_by_row, done, live,
                                                          stops, held, windows,
                                                          quarantine_gaps=result["quarantine_gaps"])
                                      for row in result["rows"]]
        result["per_row"] = ["%s: %s" % (row["label"],
                                         "never reached yes (0 candidate windows)"
                                         if row["yes_runs"] == 0 else
                                         "%d candidate window(s), last %.1fh ago"
                                         % (row["yes_runs"], row["last_yes_age_h"] or -1))
                             for row in result["rows"]]
        if not result["rows"]:
            result["outcome"] = "insufficient observation — no pending rows to judge at the horizon"
        else:
            result["outcome"] = "; ".join(result["per_row_outcomes"])
            in_flight = sum(forwards.values()) - returned
            if in_flight > 0 and all("instrument-unable" in line for line in result["per_row_outcomes"]):
                result["outcome"] += (" | in_flight=%d (a launch with no return line: the invocation in "
                                      "flight when the watcher stopped)" % in_flight)
    else:
        result["outcome"] = None
    return result


def modes(path, target=TARGET_LOAD, band=BAND, share=MODE_SHARE, max_age=MAX_AGE):
    """Per-day per-hour p50 and in-gate share, plus the valley line.

    The in-gate share per hour IS the schedulability metric: a launch needs an observed quiet mode, not a
    clock. Prints nothing it did not count, and refuses a stale log like every other report.
    """
    import datetime

    records = load_records(path)
    if not records:
        print("ambient_modes: no records in %s" % path)
        return 3
    age = time.time() - records[-1]["t"]
    stale = age > max_age
    low, high = max(0.0, target - band), target + band
    print("ambient_modes  n=%d  target=%.2f (MODE CENTRE)  band=[%.2f, %.2f]  "
          "mode_share>=%.2f  min_samples=%d  stale=%s (%.0fs old)"
          % (len(records), target, low, high,
             share, MODE_MIN_SAMPLES, "yes" if stale else "no", age))
    if stale:
        print("ambient_modes: REFUSED — log is stale (%.0fs > %ds); no schedule is read from a stale log"
              % (age, max_age))
        return 3

    try:
        horizon = horizon_status(path)
    except PairRecordError as error:
        print("ambient_modes: REFUSED — %s" % error)
        return 3
    print("horizon: ends %04d-%02d-%02d %02d:%02d local | days_left=%.2f | sampler=%s | coverage=%.1fh "
          "largest_gap=%.1fh | quarantines=%d verified=%d"
          % (HORIZON_END[0], HORIZON_END[1], HORIZON_END[2], HORIZON_END[3], HORIZON_END[4],
             horizon["days_left"], "live" if horizon["live"] else "STALE", horizon["coverage_h"],
             horizon["largest_gap_h"] or 0.0, horizon.get("quarantines", 0),
             horizon.get("quarantines_verified", 0)))
    for row in horizon["rows"]:
        print("row outcome: %-9s target=%.2f band=[%.2f,%.2f] yes_runs=%d last_yes=%s pending_recurrence=%s"
              % (row["label"], row["target"], row["band"][0], row["band"][1], row["yes_runs"],
                 "never" if row["last_yes_age_h"] is None else "%.1fh ago" % row["last_yes_age_h"],
                 row["pending_recurrence"]))
    if horizon["outcome"]:
        print("horizon outcome: %s" % horizon["outcome"])
        for line in horizon.get("per_row", []):
            print("  expiry: %s" % line)

    buckets = {}
    for record in records:
        stamp = datetime.datetime.fromtimestamp(record["t"])
        buckets.setdefault((stamp.strftime("%Y-%m-%d"), stamp.hour), []).append(record["load"])
    days = {}
    print("day        hour      n   p50   in_gate   schedulable")
    for (day, hour) in sorted(buckets):
        loads = buckets[(day, hour)]
        inside = sum(1 for value in loads if low <= value <= high)
        fraction = inside / len(loads)
        days.setdefault(day, []).extend(loads)
        if len(loads) < MODE_MIN_SAMPLES:
            state = "insufficient samples"
        else:
            state = "yes" if fraction >= share else "no"
        print("%s  %02d:00  %5d  %5.2f   %5.1f%%    %s"
              % (day, hour, len(loads), sorted(loads)[len(loads) // 2], 100 * fraction, state))
    medians = {day: sorted(v)[len(v) // 2] for day, v in days.items()}
    print("day medians: " + "  ".join("%s=%.2f(n=%d)" % (day, medians[day], len(days[day]))
                                      for day in sorted(medians)))
    # The valley is read off HOURLY medians, not day medians: a day median is a composite of its own
    # hours (one day here held 0.35 and 1.62), so a day-level spread flags structure it cannot locate.
    # Hourly medians name the states; the widest adjacent gap between them is the region no state occupies.
    hourly = sorted(sorted(v)[len(v) // 2] for v in buckets.values() if len(v) >= MODE_MIN_SAMPLES)
    if len(hourly) >= 2:
        gaps = [(hourly[i + 1] - hourly[i], hourly[i], hourly[i + 1]) for i in range(len(hourly) - 1)]
        widest, low_edge, high_edge = max(gaps)
        if widest > band:
            print("valley: no hour's median lies between %.2f and %.2f (gap %.2f > band %.2f) — the "
                  "structure is intra-day, and any single target names one mode, not the distribution"
                  % (low_edge, high_edge, widest, band))
        else:
            print("valley: none — the widest gap between hourly medians is %.2f, inside one band" % widest)
    else:
        print("cycle stability: not evaluable — fewer than two hourly medians at the sample floor")
    below = sum(1 for load in [r["load"] for r in records] if load < low)
    above = sum(1 for load in [r["load"] for r in records] if load > high)
    print("band split: below=%.1f%%  in=%.1f%%  above=%.1f%% — which side of the band is excluding"
          % (100 * below / len(records), 100 * (len(records) - below - above) / len(records),
             100 * above / len(records)))
    return 0


QUARANTINE_CADENCE = 60      # seconds between sampler writes; the quiet check is 2 x this


def quarantine_events(path=DEFAULT_LOG):
    """Every quarantine marker in the ambient log, in log order (provenance, not samples)."""
    return [item for item in load_jsonl(path, "ambient log")
            if item.get("event") == "quarantine"]


def quarantine_counts(path=DEFAULT_LOG):
    """`quarantines: K, verified: J` -- markers stamped in the log and how many cuts verify on
    BOTH sides: the moved tail still hashes to tail_sha256, and the last retained line
    (`from_line - 1`) still sits at that position and still hashes to boundary_sha256 (a cut at
    line 1 has no boundary line and passes). A missing or drifted artifact -- or an unpinned or
    moved boundary -- counts as unverified: the bytes are gone, no appended record restores them,
    and the count is the finding (loud-pending, never a red)."""
    events = quarantine_events(path)
    try:
        with open(path, "rb") as handle:
            lines = handle.read().splitlines(keepends=True)
    except OSError:
        lines = []
    verified = 0
    for event in events:
        try:
            with open(event.get("to") or "", "rb") as handle:
                digest = hashlib.sha256(handle.read()).hexdigest()
        except OSError:
            continue
        if digest != event.get("tail_sha256"):
            continue                      # the moved tail is missing or drifted
        if "boundary_sha256" not in event:
            continue                      # the cut was never pinned on the staying side
        boundary = event["boundary_sha256"]
        if boundary is not None:
            position = event.get("from_line", 0) - 2   # last retained sample line (0-based)
            if position < 0 or position >= len(lines):
                continue
            if hashlib.sha256(lines[position]).hexdigest() != boundary:
                continue                  # the boundary line no longer sits there / no longer hashes
        elif event.get("from_line") != 1:
            continue                      # only a cut at line 1 legitimately has no boundary line
        verified += 1
    return {"quarantines": len(events), "verified": verified}


def quarantine(path, from_line, by, force=False, interval=QUARANTINE_CADENCE, now=None):
    """Move a torn tail out of the ambient log -- evidence kept, marker stamped, then truncate.

    Order is the whole safety argument: quarantine file written, fsynced and sha-verified FIRST;
    truncation second; the marker third. A crash before truncation leaves the status quo (the log
    still refuses, the repair is retryable); a crash after it leaves the evidence already on disk.
    The repair is a tool invocation, never hand-edited JSON, so a malformed marker cannot re-tear
    the log the repair just fixed. Returns 0 on success, 3 on a named refusal.
    """
    now = time.time() if now is None else now
    if not by:
        print("ambient_map quarantine: REFUSED — --by <seat> is required: a quarantine marker is "
              "provenance of a repair and names who performed it.")
        return 3
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError as error:
        print("ambient_map quarantine: REFUSED — cannot read %s (%s)" % (path, error))
        return 3
    lines = raw.splitlines(keepends=True)
    if from_line < 1 or from_line > len(lines):
        print("ambient_map quarantine: REFUSED — from-line %d is outside the file (%d line(s)); "
              "nothing moved" % (from_line, len(lines)))
        return 3
    for number in range(1, from_line):
        try:
            json.loads(lines[number - 1].decode("utf-8", "replace"))
        except ValueError:
            print("ambient_map quarantine: REFUSED — line %d is already unparsable; the first torn "
                  "line is %d, not %d; nothing moved" % (number, number, from_line))
            return 3
    try:
        json.loads(lines[from_line - 1].decode("utf-8", "replace"))
    except ValueError:
        pass
    else:
        print("ambient_map quarantine: REFUSED — line %d parses; nothing to quarantine there"
              % from_line)
        return 3
    last_t = None
    for number in range(1, from_line):
        entry = json.loads(lines[number - 1].decode("utf-8", "replace"))
        if "load" in entry and "t" in entry:
            last_t = entry["t"]
    if last_t is not None:
        age = now - last_t
        threshold = 2 * interval
        if age < threshold and not force:
            print("ambient_map quarantine: REFUSED — the sampler is probably still writing: last "
                  "sample age %.1fs < threshold %ds (2 x %ds cadence). Stop the sampler, then run "
                  "again (or --force only after confirming it is dead)."
                  % (age, threshold, interval))
            return 3
    tail = b"".join(lines[from_line - 1:])
    digest = hashlib.sha256(tail).hexdigest()
    boundary = hashlib.sha256(lines[from_line - 2]).hexdigest() if from_line > 1 else None
    stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime(now))
    base = os.path.abspath(path)
    folder = os.path.dirname(base)
    target = os.path.join(folder, "%s.quarantine.%s" % (os.path.basename(base), stamp))
    suffix = 1
    while os.path.exists(target):
        target = os.path.join(folder, "%s.quarantine.%s-%d"
                              % (os.path.basename(base), stamp, suffix))
        suffix += 1
    with open(target, "wb") as handle:
        handle.write(tail)
        handle.flush()
        os.fsync(handle.fileno())
    with open(target, "rb") as handle:
        if hashlib.sha256(handle.read()).hexdigest() != digest:
            print("ambient_map quarantine: REFUSED — quarantine file %s does not hash to the tail "
                  "just written; live log untouched" % target)
            return 3
    keep = len(b"".join(lines[:from_line - 1]))
    with open(path, "r+b") as handle:
        handle.truncate(keep)
        handle.flush()
        os.fsync(handle.fileno())
    marker = {"t": now, "event": "quarantine", "from_line": from_line, "to": target,
              "tail_sha256": digest, "boundary_sha256": boundary, "by": by}
    with open(path, "a") as handle:
        handle.write(json.dumps(marker) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    print("ambient_map quarantine: from-line %d -> %d line(s) kept; tail (%d byte(s)) moved to %s "
          "tail_sha256=%s; boundary_sha256=%s; marker stamped by=%s"
          % (from_line, from_line - 1, len(tail), target, digest, boundary, by))
    print("ambient_map quarantine: re-run the ritual (--modes / horizon) — the refusal's absence "
          "is the confirmation.")
    return 0


def quarantine_cli(argv):
    from_line, by, path, force = None, None, DEFAULT_LOG, False
    interval = QUARANTINE_CADENCE
    for index, arg in enumerate(argv):
        if arg == "--from-line" and index + 1 < len(argv):
            try:
                from_line = int(argv[index + 1])
            except ValueError:
                print("ambient_map quarantine: REFUSED — --from-line takes a line number")
                return 3
        elif arg == "--by" and index + 1 < len(argv):
            by = argv[index + 1]
        elif arg == "--log" and index + 1 < len(argv):
            path = os.path.expanduser(argv[index + 1])
        elif arg == "--force":
            force = True
        elif arg == "--interval" and index + 1 < len(argv):
            interval = int(argv[index + 1])
    if from_line is None:
        print("ambient_map quarantine: REFUSED — --from-line N is required")
        return 3
    return quarantine(path, from_line, by, force=force, interval=interval)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "quarantine":
        return quarantine_cli(argv[1:])
    path, interval, duration = DEFAULT_LOG, 5, 600
    sampling = reporting = synthetic = modes_flag = False
    rate_bar = None
    phase_delimiter = None
    for index, arg in enumerate(argv):
        if arg == "--sample":
            sampling = True
        elif arg == "--report":
            reporting = True
        elif arg == "--fixture":
            synthetic = True
        elif arg == "--modes":
            modes_flag = True
        elif arg == "--rate-bar" and index + 1 < len(argv):
            rate_bar = float(argv[index + 1])
        elif arg == "--phase-delimiter" and index + 1 < len(argv):
            phase_delimiter = argv[index + 1]
            if phase_delimiter not in ("episode", "threshold"):
                raise SystemExit("ambient_map: --phase-delimiter takes episode or threshold")
        elif arg == "--instrument" and index + 1 < len(argv):
            duration = INSTRUMENT_D.get(argv[index + 1], duration)
        elif arg == "--log" and index + 1 < len(argv):
            path = os.path.expanduser(argv[index + 1])
        elif arg == "--interval" and index + 1 < len(argv):
            interval = int(argv[index + 1])
        elif arg == "--duration" and index + 1 < len(argv):
            duration = int(argv[index + 1])
    if sampling:
        sample(path, interval)
        return 0
    if reporting:
        return report(path, duration, synthetic, rate_bar, MAX_AGE, phase_delimiter)
    if modes_flag:
        return modes(path)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
