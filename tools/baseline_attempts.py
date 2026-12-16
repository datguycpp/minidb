"""Bounded retry loop for the gate-3 baseline: at most 3 attempts of the CAPTURE instrument, not the rig.

Corrected instrument (this matters more than the loop did): a gate-3 baseline is a **capture** --
`tests/skeptic/baseline_g6_quiet.py`, N=7 per series, roughly 30 seconds -- while `gate3_split` is a
decomposition rig whose own docstring says it "issues no pass/fail for goal 6". Running the rig here would
have spent three ten-minute sessions on an instrument that cannot produce a ceiling number, and would have
applied the rig's `span <= 1.0` stability rule to a capture it was never written for.

So this loop:

* records **instrument, D and revision per attempt**, so a survival bound cannot silently inherit another
  instrument's window: the map's 0/34 bound is over 600-second windows, and a 30-second capture has ~1/20th
  the episode exposure. Survival at this D is **unknown**, and the record says so instead of borrowing it.
* applies only the capture's **own** frozen rule -- the comparator match (pre-event reading inside
  [1.0, 3.0] and within 1.0 of the baseline). No span rule, because no rig.
* classifies each start moment with the **ambient map's own vocabulary** (stratum, quiet/busy phase), so the
  refusals arrive pre-labelled for the attribution analysis rather than needing a timestamp join later.
* keeps the frozen cap at 3, publishes the count beside any baseline, and prints **"no baseline obtained;
  refusals recorded"** when all three refuse -- a result about the box and the input the re-baseline
  question needs, not a scheduling verdict.

Usage:
    python tools/baseline_attempts.py --comparator gate3:d89f689+:2.33
    python tools/baseline_attempts.py --simulate 3,3,0 --no-wait      # control flow only, no measurement
"""

import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "tools"))
import ambient_map  # noqa: E402
CAPTURE = os.path.join(REPO, "tests", "skeptic", "baseline_g6_quiet.py")
INSTRUMENT = "baseline_g6_quiet"
INSTRUMENT_D = 30.0          # seconds, approximate: N=7 series of the tiny fixture
LOG = os.path.expanduser("~/.minidb-baseline-attempts.jsonl")
AMBIENT = os.path.expanduser("~/.minidb-ambient.jsonl")
# One pair on the box at a time, enforced where the spend happens. The two rows' bands overlap (night
# [0.08, 0.68] and afternoon [0.42, 1.02] share [0.42, 0.68], and both observed quiets sit inside it), so
# two watchers can read `yes` on the same stretch and contaminate each other's loads -- each pair's 30-second
# legs raising the load the other is measured under. A lock in the watcher alone would leave the manual path
# open, so it lives here: flock on an open fd, atomic, self-releasing on crash, no daemon, no cleanup file.
# Acquired non-blocking AFTER the gates pass (never across the pre-launch wait, which would turn one row's
# wait into the other row's starvation) and held across baseline through subject including the inter-leg gap.
LOCK_PATH = os.path.expanduser("~/.minidb-pair.lock")
# The durable pair record. The watcher's stop gate reads THIS, not the registry: the registry says what a
# row is, this says what has already been spent under it. One line per invocation, keyed by the LAUNCH
# identity -- identity-follows-capture means the verdict's own identity is the captured one and would never
# match the pending row a watcher polls, so a stop gate keyed on the verdict identity would silently never
# fire (the unanchored-regex class, wearing a different name).
# NOTE: this file lives alone in the home directory on purpose. A quarantined copy kept beside it with a
# suffixed name (e.g. `.contaminated-by-tests`) would be re-ingested by any future directory-wide read or
# `*.jsonl` glob -- preserving evidence and poisoning the record in the same move. Quarantine goes to
# ~/.minidb-quarantine/, dated, out of the live directory.
PAIR_RECORD = os.environ.get("MINIDB_PAIR_RECORD", os.path.expanduser("~/.minidb-pair-record.jsonl"))
LOCK_EXIT = 5


def acquire_lock(path=LOCK_PATH):
    handle = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(handle)
        return None
    return handle


def release_lock(handle):
    if handle is None:
        return
    try:
        fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        os.close(handle)
BASELINE_DELTA = 1.0         # comparability for sessions judged against a COMPLETED row
SUBJECT_TOLERANCE = 0.30     # representativeness for the pair's second leg: same load, not merely
                             # same stretch. +-1.0 would admit a baseline at 0.72 and a subject at
                             # 1.70 -- the cross-load mix atomicity exists to exclude, behind a gate
                             # calling itself "matched".
WINDOW = (1.0, 3.0)
MAX_ATTEMPTS = 3          # baseline launches, frozen by ruling
AGGREGATE_RULE = "N5_RATIO_MEDIAN_SPREAD"  # gate 3 is satisfied by ONE complete, properly-gated
                                # sequence of PAIR_SEQUENCE_LENGTH pairs, judged on per-pair ratios
                                # subject_i/baseline_i: pass iff median(ratios) + (max-min) < 0.5,
                                # otherwise undecided. Frozen BEFORE any verdict exists -- there is
                                # none, only two baselines and no frozen-engine pair -- and amended
                                # from SINGLE_PASS (one pair, ceiling = baseline/2) because a single
                                # point estimate cannot settle a 2x claim: at N=7 the spread alone is
                                # the only robustness information a capture carries, and one lucky
                                # pair would flip the gate. Ratios are per-pair, never pooled leg
                                # medians: pooling lets a subject captured at the band floor beat a
                                # baseline captured at the band ceiling and calls load response an
                                # engine result. median + (max-min) >= max, so a pass implies EVERY
                                # pair in the sequence cleared 0.5 on its own.
PAIR_SEQUENCE_LENGTH = 5   # pairs, consecutive. A discard resets the sequence (never skipped):
                           # skipping lets five pairs accumulate across hours of changing conditions
                           # and "back to back" becomes negotiable after the numbers exist.
SUBJECT_MAX_ATTEMPTS = 1  # subject launches, counted separately: a baseline-only outcome must not burn
                          # the budget it earned, and subject retries must not be uncapped
INTER_LEG_SECONDS = 90    # The subject's load is read no earlier than this after the baseline exits.
                          # A ~30s CPU-bound capture adds ~1.0 of load, i.e. +0.39 on the 1-min EMA at
                          # exit and only +0.095 on the 5-min. Reading the subject's pre-load seconds
                          # after the baseline returns therefore compared the baseline's own ghost
                          # (~+0.39) against a +-0.30 tolerance: on stable ambient the subject aborted
                          # by ~0.09 every time, so the only pairs that completed were ones where
                          # ambient FELL across the baseline leg -- a one-sided selection worth ~0.09
                          # on a band 0.60 wide, biased pass-ward. 90s leaves ~0.09 of ghost and
                          # returns ~0.21 of the tolerance to real drift.
POST_LOAD5_BAR = 1.02     # The 5-min loadavg at a capture's exit, above which the pair is discarded.
                          # The pre-launch 1-min reading stays the admission field -- it is the only
                          # one the instrument does not move. The 5-min at exit is moved by ~0.095 at
                          # the band centre, so this is a genuine tightening to an effective ~0.92 of
                          # ambient. Discard-only: it removes results, never admits them.
FROZEN_RUNNER = os.path.join(REPO, "tests", "skeptic", "run_frozen_baseline.py")
# The baseline leg measures the FROZEN revision's engine, never HEAD. A pair whose ceiling is
# `baseline/2` compared against a baseline measured on the same tree as its subject can only miss:
# it asks whether HEAD is twice as fast as HEAD. The harness used to run the capture directly here,
# which is how the two accepted baselines of 11-25 landed as HEAD-engine numbers under a `d89f689+`
# identity (LOG: correction, "the baseline leg measures HEAD").
FROZEN_WORKTREE = os.environ.get("MINIDB_FROZEN_WORKTREE", "/tmp/minidb-d89f689")

# --- the emission rule's hold -------------------------------------------------------------------
# The emission-regression rule (evaluated at verdict emission, r_crit(n), n/r/threshold/fields/
# ledger-path stamped into the verdict record) is not written yet -- it is the room's open sentence.
# A five-pair sequence can complete before it exists. Two discard-only locks keep an unruled verdict
# from landing; neither encodes a word of the rule:
#
# 1. RULE_LANDING_REV -- the commit that lands the sentence. None = not landed, so NO pair is
#    admissible, the sequence never reaches PAIR_SEQUENCE_LENGTH, and no verdict can exist. Pairs
#    measured before the landing are evidence-only: recorded, stamped, counted against budget with no
#    refund (MAX_ATTEMPTS=3 can close an evening before the rule lands -- that is the honest cost).
#    When the sentence lands this is set to that commit's hash and named in LOG. Admissibility is
#    `git merge-base --is-ancestor landing stamped` (self-inclusive), never a comparison of hash
#    strings: short hashes do not sort chronologically (3984e42 is an ancestor of 0a81b75, while
#    "0a81b75" < "3984e42" lexically).
# 2. EMISSION_HOLD_TOKEN -- the marker a row's note carries once the rule is frozen. The emission gate
#    refuses a pass/miss verdict whose emitting row's note lacks it, so setting the landing rev
#    without writing the rule still cannot emit. A sentinel, not the rule's wording.
RULE_LANDING_REV = None
EMISSION_HOLD_TOKEN = "EMISSION_REGRESSION_RULE_FROZEN"


def _resolve_commit(stamp, repo=REPO):
    """Exactly one commit for this stamp, as a full sha — else None.

    `--disambiguate` lists every object the prefix matches, and ambiguity is checked on that list
    rather than trusted to `rev-parse --verify <stamp>^{commit}`: `3e4c` here peels happily to a
    commit while matching two objects, and a short hash that was unambiguous at launch can grow
    ambiguous as the repository grows. Unresolvable, ambiguous and non-commit stamps are all None,
    so every caller fails closed the same way.
    """
    if not stamp:
        return None
    listed = subprocess.run(["git", "-C", repo, "rev-parse", "--disambiguate=%s" % stamp],
                            capture_output=True, text=True).stdout.split()
    commits = []
    for full in listed:
        kind = subprocess.run(["git", "-C", repo, "cat-file", "-t", full], capture_output=True, text=True)
        if kind.stdout.strip() == "commit":
            commits.append(full)
    return commits[0] if len(commits) == 1 else None


def rev_admissible(stamped, dirty=False, landing=None, repo=REPO):
    """The hold's boundary: the pair's rev resolves uniquely, descends from the rule-landing commit
    (self-inclusive), and the tree it ran in was clean.

    `dirty` is stamped on the pair line because `revision()` is `git rev-parse --short HEAD` and
    nothing else: a pair launched from a tree at the landing rev but with uncommitted edits would
    otherwise cross the boundary without a landing commit existing for what it carries.
    """
    landing = RULE_LANDING_REV if landing is None else landing
    if dirty or not landing or not stamped or stamped == "unknown":
        return False
    stamped_full = _resolve_commit(stamped, repo)
    landing_full = _resolve_commit(landing, repo)
    if not stamped_full or not landing_full:
        return False
    result = subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor", landing_full, stamped_full],
                            capture_output=True)
    return result.returncode == 0


def tree_dirty(repo=REPO):
    """Any uncommitted or untracked change in the working tree. A failed git call is dirty (fail closed)."""
    result = subprocess.run(["git", "-C", repo, "status", "--porcelain"], capture_output=True, text=True)
    if result.returncode != 0:
        return True
    return bool(result.stdout.strip())


def emission_rule_frozen(spec):
    """True only when the emitting row's own note carries the hold token (the rule is frozen)."""
    sys.path.insert(0, os.path.join(REPO, "tests", "skeptic"))
    from comparators import lookup
    entry, _problem = lookup(spec)
    return EMISSION_HOLD_TOKEN in (((entry or {}).get("note") or ""))


AUDIT_KEYS = ("outcome", "fields_checked", "discrepancy", "halves", "audited_digest")
AUDIT_OUTCOMES = ("pass", "fail", "unavailable")


def ledger_rows(path):
    """[(entry, digest)] -- digest is sha256 of the line's RAW bytes as stored (JSON text, newline
    stripped). The canonical form is the bytes in the file, never a re-serialisation of the parsed
    dict: key order, separators and float formatting would make the digest a hash of a different
    stream and red every honest audit.
    """
    rows = []
    if not os.path.exists(path):
        return rows
    with open(path, "rb") as handle:
        for raw in handle:
            text = raw.rstrip(b"\n")
            if not text.strip():
                continue
            rows.append((json.loads(text.decode()), hashlib.sha256(text).hexdigest()))
    return rows


def verdict_digest(path, verdict_id):
    """Digest of the verdict line as stored. PRINT it for the auditor to confirm against their notes;
    record_audit takes the confirmed digest as its own argument and never derives it from `audit_of` --
    a digest computed from the claim it is meant to check is a tautology that reds nothing.
    """
    for entry, digest in ledger_rows(path):
        if entry.get("id") == verdict_id and entry.get("verdict") in ("pass", "miss"):
            return digest
    return None


def record_audit(path, audit_of, outcome, fields_checked, discrepancy, halves, audited_digest,
                 solo_by=None, upgrade=False):
    """Append an audit record BESIDE the verdict line it corroborates — never editing that line.

    One join field across both record types: `audit_of` names the verdict line's `id`; `type`
    discriminates the base (`audit`) from a sweep addition (`audit-upgrade`). An audit record never
    carries a `verdict` field — a reader grepping verdict-shaped lines would otherwise count one audit
    twice. `audited_digest` is the digest of the line the auditor EXAMINED (passed in, never derived
    from `audit_of` here): the pin binds content to referent by comparing it against the line's own
    digest.
    """
    if outcome not in AUDIT_OUTCOMES:
        raise ValueError("audit outcome %r not in %s" % (outcome, AUDIT_OUTCOMES))
    record = {"type": "audit-upgrade" if upgrade else "audit", "audit_of": audit_of,
              "outcome": outcome, "fields_checked": list(fields_checked),
              "discrepancy": discrepancy, "halves": list(halves), "t": time.time(),
              "audited_digest": audited_digest}
    if solo_by:
        record["solo_by"] = solo_by
    # A solo stamp owes its missing half: flagged in the artifact, cleared by any later record (an
    # upgrade or a joint stamp) that is not itself a solo base audit.
    record["upgrade_owed"] = bool(solo_by) and not upgrade
    with open(path, "a") as handle:
        handle.write(json.dumps(record) + "\n")
    return record


def audit_chain(entries, verdict_id):
    """Every audit record joined to one verdict id — base and upgrades alike, in ledger order."""
    return [entry for entry in entries
            if entry.get("audit_of") == verdict_id
            and entry.get("type") in ("audit", "audit-upgrade")]


def audit_counts(entries):
    """`verdicts` / `solo` / `upgrade_owed` / `orphans` over the ledger -- the sweep's obligation is a field.

    solo: the verdict's latest audit record carries `solo_by`; upgrade_owed: that record still has
    `upgrade_owed` true (no upgrade or joint stamp has been appended since). orphans: audit records
    whose `audit_of` names no verdict line -- counted, not redded: the ledger is append-only, so a
    mistyped referent is unpayable by any appended line and stays as a scar in the record.
    """
    counts = {"verdicts": 0, "solo": 0, "upgrade_owed": 0, "orphans": 0}
    verdict_ids = {entry.get("id") for entry in entries
                   if entry.get("type") not in ("audit", "audit-upgrade")
                   and entry.get("verdict") in ("pass", "miss")}
    for entry in entries:
        if entry.get("type") in ("audit", "audit-upgrade"):
            if entry.get("audit_of") not in verdict_ids:
                counts["orphans"] += 1
            continue
        if entry.get("verdict") not in ("pass", "miss"):
            continue
        counts["verdicts"] += 1
        chain = audit_chain(entries, entry.get("id"))
        if not chain:
            continue
        latest = chain[-1]
        if latest.get("solo_by"):
            counts["solo"] += 1
        if latest.get("upgrade_owed"):
            counts["upgrade_owed"] += 1
    return counts


def audit_chain_problems(rows):
    """The joined audit state of every verdict-shaped line. Empty list = every chain present and complete.

    `rows` is `ledger_rows(path)`: [(entry, digest)]. Audits happen after the verdict lands and the
    ledger is append-only, so the audit is joined TO the verdict by `id`/`audit_of`, never written onto
    the verdict line. Orphaned audit records are NOT a problem here -- they are counted (unpayable).
    A digest mismatch is: it prints expected and stamped so the transposition is visible in one line.
    """
    problems = []
    entries = [entry for entry, _digest in rows]
    digests = {}
    for entry, digest in rows:
        if entry.get("verdict") in ("pass", "miss") and entry.get("id"):
            digests[entry["id"]] = digest
    for number, (entry, _digest) in enumerate(rows, 1):
        if entry.get("type") in ("audit", "audit-upgrade"):
            if not entry.get("audit_of"):
                problems.append("line %d: audit record with no audit_of" % number)
            if "verdict" in entry:
                problems.append("line %d: audit record carrying a verdict field" % number)
            expected = digests.get(entry.get("audit_of"))
            stamped = entry.get("audited_digest")
            if expected and stamped != expected:
                problems.append("line %d: audited_digest mismatch for audit_of %s — expected: %s, "
                                "stamped: %s" % (number, entry.get("audit_of"), expected, stamped))
            continue
        if entry.get("verdict") not in ("pass", "miss"):
            continue
        if not entry.get("id"):
            problems.append("line %d: verdict-shaped record with no id" % number)
            continue
        chain = audit_chain(entries, entry["id"])
        if not chain:
            problems.append("line %d: verdict-shaped record with no audit record joined to id %s"
                            % (number, entry["id"]))
            continue
        for record in chain:
            for key in AUDIT_KEYS:
                if key not in record:
                    problems.append("line %d: audit record missing %r" % (number, key))
            if record.get("outcome") not in AUDIT_OUTCOMES:
                problems.append("line %d: audit outcome %r" % (number, record.get("outcome")))
            if "solo_by" in record and not (isinstance(record["solo_by"], str) and record["solo_by"]):
                problems.append("line %d: solo_by must name the seat" % number)
    return problems


STRATUM_EDGES = (1.0, 1.2, 1.5, 1.8, 2.0)


def read_loads():
    """(1-min, 5-min, 15-min) loadavg in one read.

    The 1-min is the admission field: it is the only one a 30-second capture cannot move much by the
    time the next reading is taken. The 5-min carries the exit-side check (its footprint is ~0.095 at
    the band centre, so a bar of 1.02 there is a genuine tightening), and the 15-min is evidence for a
    later audit of what the box was doing around the capture. Recorded at both ends because the
    admission reading certifies the last ~60 seconds of a machine whose 5-min and 15-min may still be
    a decaying tail of contention.
    """
    with open("/proc/loadavg") as handle:
        parts = handle.read().split()
    return float(parts[0]), float(parts[1]), float(parts[2])


def read_load():
    return read_loads()[0]


def parse_stamp(text):
    """The frozen runner's provenance lines, as the attempt record carries them.

    Everything here is self-reported by an artifact in /tmp that was pruned and recreated once
    already, which is why `engine_sha256` rides beside it: the hash is the only field a drifted
    recreation cannot lie about, because the runner refuses on mismatch before it measures anything.
    """
    stamp = {}
    for name, pattern in (("engine", r"frozen-runner: engine=(\S+)"),
                          ("engine_sha256", r"frozen-runner: engine_sha256=([0-9a-f]{64})"),
                          ("engine_pin", r"frozen-runner: engine_pin=expected_sha256=([0-9a-f]{64})"),
                          ("script", r"frozen-runner: script=(\S+)"),
                          ("runner", r"frozen-runner: runner=(\S+)"),
                          ("fixture_pin", r"frozen-runner: fixture_pin=bytes=(\d+ sha256=[0-9a-f]{64})")):
        match = re.search(pattern, text)
        if match:
            stamp[name] = match.group(1)
    return stamp


def load_pairs(path=None):
    """The durable pair record, parsed through the one shared reader (ambient_map.load_pair_record).

    It refuses on a torn line with the line number instead of skipping: the ledger gates verdicts now,
    and a skipped line would shrink the sequence without anything printing a difference. One parser for
    all three readers is the point — a consumer that skips while another refuses is the same
    producer/reader disagreement that produced the false `measured=0`.
    """
    return ambient_map.load_pair_record(PAIR_RECORD if path is None else path)


def pair_sequence(records, length=PAIR_SEQUENCE_LENGTH, row=None, admissible=None):
    """The trailing run of admissible pairs, newest last. A discard resets it — never skips.

    `row` filters to one launch identity when given. Without it a night pair and an afternoon pair
    count toward the same five: the two bands have different load distributions by construction, so
    the first genuine sequence could be a cross-band mix, judged on one median+spread and labelled
    "CONDITIONAL on the night mode" by whichever watcher happened to emit fifth. The row key is
    already on every durable line (`launch_row`, which — unlike `live_identity` — never changes for a
    pending row), so this is a filter, not a new stamp. The reset is per row for the same reason: a
    discard in the afternoon band must not wipe the night sequence.

    A simulated pair is never admissible: its subject gate compares the captured load against itself,
    so it passes unconditionally and measures nothing. Skipping either kind would let five pairs
    accumulate across hours of changing conditions and make "consecutive" negotiable after the numbers
    exist — the post-hoc choice the freeze order forbids.
    """
    run = []
    for entry in records:
        if row is not None and entry.get("launch_row") != row:
            continue
        if admissible is not None and not admissible(entry):
            run = []          # a pair below the rule boundary is evidence only; it does not count
            continue
        if entry.get("simulated") or entry.get("pair_status") != "complete" \
                or entry.get("pair_verdict") not in ("pass", "miss"):
            run = []
            continue
        run.append(entry)
    return run[-length:]


def row_gate(spec):
    """The comparator row decides the pre-gate: a PENDING row gates on its target and launch tolerance,
    a live row on its own base load and the comparability delta. Hard-coded constants here would make the
    new comparator unlaunchable by its own harness -- the exact mismatch the row exists to remove."""
    sys.path.insert(0, os.path.join(REPO, "tests", "skeptic"))
    from comparators import lookup
    entry, problem = lookup(spec)
    if entry is None:
        raise SystemExit("baseline_attempts: unknown comparator %s" % spec)
    if problem is not None and problem[0] == "pending":
        return entry["target_load"], entry["launch_tolerance"], "pending"
    if problem is not None:
        raise SystemExit("baseline_attempts: comparator %s is %s -- name a live or pending row"
                         % (spec, problem[0]))
    return entry["base_load"], BASELINE_DELTA, "live"


def comparable(load, base, tolerance):
    """The window IS the tolerance around the row's own load: [max(0, base - tol), base + tol].

    A frozen absolute window alongside a row-relative match is how the old comparator became
    unlaunchable -- [1.0, 3.0] cannot admit a pending row targeting 0.72, so the derived form is the only
    one that can serve both rows.
    """
    return abs(load - base) <= tolerance


def stratum_of(load):
    for edge in STRATUM_EDGES:
        if load <= edge:
            return "<=%.2f" % edge
    return ">%.2f" % STRATUM_EDGES[-1]


def revision():
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=REPO, capture_output=True,
                              text=True, timeout=10).stdout.strip() or "unknown"
    except Exception:
        return "unknown"


class AmbientLogRefusal(Exception):
    """A torn ambient log line: the mode gate / nightly counts cannot be computed over thinned data."""


def mode_state(base=None, tolerance=None):
    """The mode flag: a precondition for the harness even starting its wait.

    The pointwise gate says the *instant* is admissible; this says the *stretch* is schedulable, and the
    two-gate rule exists because a busy mode can hold a single in-band dip that the pointwise gate would
    wave through. The band is derived from the row the harness was launched with -- a night row targeting
    0.38 must not be judged against the 0.72 row's floor, or the row that names the mode refuses the mode.
    """
    sys.path.insert(0, os.path.join(REPO, "tools"))
    import ambient_map
    try:
        if base is None or tolerance is None:
            return ambient_map.trailing_state(AMBIENT)
        return ambient_map.trailing_state(AMBIENT, target=base, band=tolerance)
    except ambient_map.PairRecordError as error:
        # A torn ambient line: the gate cannot be evaluated over thinned data. Named at origin.
        raise AmbientLogRefusal(str(error))


def wait_for_comparable(cap_seconds, base, tolerance, poll=15):
    """Only start an attempt on a comparable reading -- an incomparable start is not a measurement."""
    waited = 0
    while True:
        load = read_load()
        if comparable(load, base, tolerance):
            return load, waited
        if waited >= cap_seconds:
            return None, waited
        time.sleep(poll)
        waited += poll


def parse_capture(text):
    values = {}
    for name, pattern in (("loop", r"LOOP n=\d+ ms: .*?median=([0-9.]+)"),
                          ("loop_spread", r"LOOP n=\d+ ms: .*?spread=([0-9.]+)%"),
                          ("parse", r"parse_ms\s+median=([0-9.]+)"),
                          ("reading", r"reading=([0-9.]+)"),
                          ("delta", r"delta=([0-9.]+)")):
        match = re.search(pattern, text)
        if match:
            values[name] = float(match.group(1))
    match = re.search(r"match=(yes|no)", text)
    if match:
        values["match"] = match.group(1) == "yes"
    return values


def sidecar_path(spec):
    return os.path.expanduser("~/.minidb-sidecar-%s.json" % spec.replace(":", "_").replace("+", "p"))


def write_sidecar(spec, base, gate="gate3"):
    """SIDECAR FOR THE RUN, COMMIT FOR THE RECORD.

    A pending row cannot be handed to the capture as a registry identity -- the capture refuses `pending`
    by design, and it is right to. The sidecar carries the measured-run parameters so the capture can
    measure, while the registry stays the single source of truth about the row's status: nothing here makes
    a row live, only a landing commit does.
    """
    path = sidecar_path(spec)
    with open(path, "w") as handle:
        json.dump({"identity": spec, "base_load": base, "gate": gate, "revision": revision()}, handle)
    return path


REFUSAL_TAG_LINE = re.compile(r"^refusal-tag: ([a-z0-9-]+)\s*$", re.MULTILINE)

# Seam-level catch names: they can be a stop reason but are not writer tags (never generated from
# the writers' literal refuse() sites).
REFUSAL_SEAM_CATCHES = ("instrument-refused", "refusal-tag-unregistered", "refusal-tag-multiple")


def seam_reason(tags, domain=None):
    """The seam's verdict on the structured `refusal-tag:` lines found in a writer's output.

    Exactly one line whose tag is in the generated domain (or a seam catch name) is a named
    refusal. Zero lines -> None (downstream catch `instrument-refused`). More than one -> named
    refusal `refusal-tag-multiple` (one structured line per exit-6 chain). A tag outside the domain
    -> `refusal-tag-unregistered`: a fourth writer cannot wear a registered cause's shape.
    """
    if not tags:
        return None
    if len(tags) > 1:
        return "refusal-tag-multiple"
    if domain is None:
        domain = refusal_tag_domain()
    return tags[0] if tags[0] in domain or tags[0] in REFUSAL_SEAM_CATCHES \
        else "refusal-tag-unregistered"


def refusal_seam(text, domain=None):
    """Read the seam verdict from a writer's output (zero, one, or many structured lines)."""
    return seam_reason(REFUSAL_TAG_LINE.findall(text or ""), domain)


def refuse(tag, message):
    """This harness's own exit-6 refusal (exit 6's third writer): emit the structured tag line and
    the message, and hand back 6 for the caller to return."""
    print("refusal-tag: %s" % tag, flush=True)
    print(message, flush=True)
    return 6


def relay_refusal(tag, message):
    """Pass the child's structured tag line up the chain; `instrument-refused` is the catch that
    names its own state when no tag was read from the child's output."""
    print("refusal-tag: %s" % (tag or "instrument-refused"), flush=True)
    print(message, flush=True)
    return 6


REFUSAL_WRITERS = (
    os.path.join(REPO, "tests", "skeptic", "run_frozen_baseline.py"),
    os.path.join(REPO, "tests", "skeptic", "baseline_g6_quiet.py"),
    os.path.join(REPO, "tools", "baseline_attempts.py"),
)


def refusal_tag_domain(paths=None):
    """The canonical refusal tags exit 6's three writers can emit — generated by an AST walk over
    their literal `refuse("tag", ...)` call sites, never curated.

    Raises on a missing or unparseable writer, on a non-literal tag (it would emit a name the
    standing check cannot see), or on an empty domain — a vacuous green proves nothing.
    """
    import ast
    domain = set()
    for path in (paths or REFUSAL_WRITERS):
        if not os.path.exists(path):
            raise ValueError("refusal writer missing: %s" % path)
        with open(path) as handle:
            tree = ast.parse(handle.read(), filename=path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                    and node.func.id == "refuse":
                if not node.args:
                    raise ValueError("%s:%d refuse() with no tag" % (path, node.lineno))
                tag = node.args[0]
                if not (isinstance(tag, ast.Constant) and isinstance(tag.value, str)
                        and re.fullmatch(r"[a-z0-9-]+", tag.value)):
                    raise ValueError("%s:%d refuse() tag is not a literal string"
                                     % (path, node.lineno))
                domain.add(tag.value)
    if not domain:
        raise ValueError("refusal-tag domain is empty — a vacuous check would pass as coverage")
    return domain


def run_attempt(number, comparator, sidecar=None, leg="baseline"):
    """One capture. The baseline leg runs on the FROZEN engine; the subject leg on HEAD.

    Exit 6 is the instrument's "this row cannot be run", and the frozen runner's refusals use it too:
    a drifted worktree revision, an engine hash that is not the revision's, an unreadable engine. All
    deterministic, none of them a window -- see the caller's handling.
    """
    started = time.time()
    # --series LOOP: the gate-3 baseline is the LOOP median at N=7. Without it the capture also runs
    # BLOCK, whose 100k-row fixture is a gate-1 input and costs minutes for a number gate 3 never reads.
    if leg == "baseline":
        argv = [sys.executable, FROZEN_RUNNER, "--worktree", FROZEN_WORKTREE,
                "--script", CAPTURE, "--comparator", comparator, "--series", "LOOP"]
    else:
        argv = [sys.executable, CAPTURE, "--comparator", comparator, "--series", "LOOP"]
    if sidecar:
        argv += ["--measured-row", sidecar]
    result = subprocess.run(argv, cwd=REPO,
                            capture_output=True, text=True)
    text = result.stdout + result.stderr
    record = {"attempt": number, "instrument": INSTRUMENT, "instrument_n": 7,
              "instrument_D_seconds": INSTRUMENT_D, "leg": leg,
              "revision": revision(), "comparator": comparator, "exit": result.returncode,
              "t_start": started, "t_end": time.time(),
              "seconds": round(time.time() - started, 1), "values": parse_capture(text)}
    if leg == "baseline":
        # The runner's stamp rides on the record, not only in the captured text: "the baseline" is a
        # hybrid (frozen engine, later harness, pinned fixture) and a hybrid that is not frozen in the
        # record changes meaning between captures without anything printing a difference.
        record.update(parse_stamp(text))
    refusal = re.search(r"baseline: (.+)", text)
    if refusal:
        record["refusal"] = refusal.group(1).strip()
    if leg == "baseline" and result.returncode == 6:
        line = next((item.strip() for item in text.splitlines()
                     if item.strip().startswith("frozen-runner:")), "")
        if line:
            record["refusal"] = line
        tag = refusal_seam(text)
        if tag:
            record["refusal_tag"] = tag
    return record, text


def _main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    simulate, no_wait, comparator, subject_comparator = None, False, None, None
    supervised_discharge = None
    wait_cap = 3600
    global LOG, AMBIENT
    for index, arg in enumerate(argv):
        if arg == "--simulate" and index + 1 < len(argv):
            simulate = [int(part) for part in argv[index + 1].split(",")]
        elif arg == "--supervised-discharge":
            supervised_discharge = argv[index + 1].strip() if index + 1 < len(argv) else ""
        elif arg.startswith("--supervised-discharge="):
            supervised_discharge = arg.split("=", 1)[1].strip()
        elif arg == "--no-wait":
            no_wait = True
        elif arg == "--wait-cap" and index + 1 < len(argv):
            wait_cap = int(argv[index + 1])
        elif arg == "--ambient" and index + 1 < len(argv):
            AMBIENT = os.path.expanduser(argv[index + 1])
        elif arg == "--log" and index + 1 < len(argv):
            LOG = os.path.expanduser(argv[index + 1])
        elif arg == "--comparator" and index + 1 < len(argv):
            comparator = argv[index + 1]
        elif arg == "--subject-comparator" and index + 1 < len(argv):
            subject_comparator = argv[index + 1]
    if comparator is None and simulate is None:
        print("baseline_attempts: --comparator is required (e.g. gate3:d89f689+:2.33) — the capture refuses "
              "to measure against a typed number")
        return 2
    if supervised_discharge is not None and not supervised_discharge:
        print("baseline_attempts: --supervised-discharge takes a seat name "
              "(--supervised-discharge <seat>) — the stamp names who sat the supervised capture")
        return 2

    base, tolerance, row_state = row_gate(comparator) if comparator else (BASELINE_DELTA * 2.33, 1.0, "none")
    row_label = "night" if base < 0.5 else "afternoon"
    # A pending row is measured through a sidecar, never promoted here: the registry stays the single source
    # of truth about a row's status, and only a landing commit makes a capture live.
    sidecar = write_sidecar(comparator, base) if (comparator and row_state == "pending") else None
    if sidecar:
        print("sidecar: %s (measured-row for the run; the row stays pending)" % sidecar)
    print("row gate: comparator=%s state=%s base=%.2f tolerance=%.2f" % (comparator, row_state, base, tolerance))
    state = mode_state(base, tolerance)
    print("mode gate: row-band=[%.2f, %.2f] state=%s share=%.1f%% n=%d (need >=50%% over >=60 samples "
          "before waiting)"
          % (max(0.0, base - tolerance), base + tolerance, state["state"], 100 * state["share"],
             state["n"]))
    if state["state"] != "yes":
        try:
            horizon = ambient_map.horizon_status(AMBIENT)
        except ambient_map.PairRecordError as error:
            if "ambient log" in str(error):
                raise AmbientLogRefusal(str(error))
            raise
        print("horizon: days_left=%.2f sampler=%s coverage=%.1fh largest_gap=%.1fh%s"
              % (horizon["days_left"], "live" if horizon["live"] else "STALE", horizon["coverage_h"],
                 horizon["largest_gap_h"] or 0.0,
                 "" if not horizon["outcome"] else " -> " + horizon["outcome"]))
        print("baseline_attempts: REFUSED — the box is not in a schedulable mode (%s). The pointwise gate "
              "alone would accept a dip inside an unschedulable stretch, which is exactly the spend the "
              "two-gate rule forbids." % state["state"])
        return 4

    attempts, baseline, subject = [], None, None
    lock_blocked = False
    for number in range(1, MAX_ATTEMPTS + 1):
        if simulate is None:
            load, waited = wait_for_comparable(0 if no_wait else wait_cap, base, tolerance)
            if load is None:
                print("baseline_attempts: no comparable pre-event reading within %ds — not starting an "
                      "attempt that could not be a measurement" % wait_cap)
                break
            print("attempt %d: pre_load=%.2f (comparable, waited %ds)" % (number, load, waited))
        else:
            load = base
            print("attempt %d: SIMULATED at base %.2f" % (number, base))

        # The mode gate is evaluated AGAIN here, at the instant the window is spent. A `yes` at wait-start
        # can flip during a wait of minutes, and the pointwise gate cannot tell a dip from a mode: a gate
        # that is not evaluated where the spend happens is not a gate.
        launch_state = mode_state(base, tolerance)
        if launch_state["state"] != "yes":
            print("attempt %d: ABORTED — mode is %s at launch (was %s at wait-start); the window is not "
                  "spent on a stretch that stopped being schedulable while the harness waited."
                  % (number, launch_state["state"], state["state"]))
            break

        lock = acquire_lock() if simulate is None else os.open(os.devnull, os.O_RDONLY)
        if lock is None:
            print("attempt %d: SKIPPED — another pair holds the box lock (%s); this window is spent by "
                  "someone else and no attempt is consumed." % (number, LOCK_PATH))
            lock_blocked = True
            break

        if simulate is not None:
            code = simulate[min(number - 1, len(simulate) - 1)]
            record = {"attempt": number, "instrument": INSTRUMENT, "instrument_n": 7,
              "instrument_D_seconds": INSTRUMENT_D,
                      "revision": revision(), "exit": code, "seconds": 0.0, "simulated": True,
                      "values": {}, "refusal": "SIMULATED refusal" if code else ""}
            loads_before = loads_after = (base, base, base)
        else:
            # Both ends of the ambient, not just the admission end: the capture is itself ~+1.0 of
            # load for ~30s, and the 5-min at exit is what the discard rule reads (the 1-min at exit
            # would have discarded the ideal capture -- see @qa's self-correction in LOG).
            loads_before = read_loads()
            record, text = run_attempt(number, comparator,
                                       sidecar if row_state == "pending" else None)
            loads_after = read_loads()

        if record["exit"] == 6:
            message = ("attempt %d: INSTRUMENT REFUSED (exit 6) — the capture cannot run this row at "
                       "all. This is a defect, not a window: retrying cannot change it, so the run "
                       "stops and no attempt is consumed. %s"
                       % (number, record.get("refusal") or ""))
            release_lock(lock)
            return relay_refusal(record.get("refusal_tag"), message)
        record["pre_load"] = round(load, 2)
        record["pre_load5"] = round(loads_before[1], 2)
        record["pre_load15"] = round(loads_before[2], 2)
        record["post_load"] = round(loads_after[0], 2)
        record["post_load5"] = round(loads_after[1], 2)
        record["post_load15"] = round(loads_after[2], 2)
        record["mode_state_at_start"] = state["state"]
        record["mode_state_at_launch"] = launch_state["state"]
        record["mode_share_at_start"] = round(state["share"], 4)
        record["pointwise_in_gate"] = bool(comparable(load, base, tolerance))
        record["start_stratum"] = stratum_of(load)
        record["start_phase"] = "quiet" if load <= 2.00 else "busy"
        record["survival_bound"] = ("unknown at D=%.0fs — the map's 0/34 bound is over 600s windows and does "
                                    "not transfer" % INSTRUMENT_D)
        attempts.append(record)
        with open(LOG, "a") as handle:
            handle.write(json.dumps(record) + "\n")

        if record["exit"] == 0:
            baseline = record
            print("attempt %d: ACCEPTED — %s" % (number, record["values"]))
            break
        release_lock(lock)
        lock = None
        print("attempt %d: REFUSED (exit %d) — %s" % (number, record["exit"],
                                                      record.get("refusal") or "see trace"))

    # Second leg: its own gates, at its own instant. The pair is two spends, and gating only the first
    # makes a "complete" pair whose halves were launched under different rules.
    if baseline is not None and subject_comparator:
        captured = (baseline.get("values") or {}).get("reading", base) or base
        # Wait out the baseline's own footprint before reading the subject's ambient. At zero gap the
        # reading carried ~+0.39 of the dead capture on the 1-min EMA -- larger than the drift the
        # tolerance exists for -- so on stable ambient the subject aborted every time, and the pairs
        # that did complete were the ones where ambient FELL across the baseline leg. That is a
        # one-sided selection biased pass-ward on a band 0.60 wide, not a corner case.
        inter_leg = None
        exit_at = baseline.get("t_end")
        if simulate is None and exit_at:
            # An exit time is required to know how much ghost is left; a record that cannot supply one
            # (a simulated or hand-built attempt) is not a basis for sleeping, and recording None is
            # more honest than inventing a gap of zero.
            deadline = exit_at + INTER_LEG_SECONDS
            while time.time() < deadline:
                time.sleep(min(5.0, max(0.0, deadline - time.time())))
            inter_leg = round(time.time() - exit_at, 1)
        gate = mode_state(captured, tolerance)
        loads_subject = (captured, captured, captured) if simulate is not None else read_loads()
        load = loads_subject[0]
        delta_signed = round(load - captured, 2)
        gap = abs(delta_signed)
        pointwise = gap <= SUBJECT_TOLERANCE
        print("subject row gate: captured_pre=%.2f reading=%.2f gap=%.2f delta=%+.2f tolerance=%.2f "
              "inter_leg=%s" % (captured, load, gap, delta_signed, SUBJECT_TOLERANCE,
                                "unknown" if inter_leg is None else "%.0fs" % inter_leg))
        print("subject leg: mode=%s pointwise=%s pre_load=%.2f" % (gate["state"], "in" if pointwise else "out", load))
        if gate["state"] != "yes" or not pointwise:
            print("subject leg: ABORTED — not launched; the baseline stands (a baseline-only half-pair, "
                  "not a failed attempt). The subject follows in the next matched stretch with the gap "
                  "printed.")
            subject = {"status": "aborted", "mode": gate["state"], "pre_load": round(load, 2),
                       "pre_load5": round(loads_subject[1], 2), "pre_load15": round(loads_subject[2], 2),
                       "captured_pre": round(captured, 2), "gap": round(gap, 2),
                       "delta_signed": delta_signed, "inter_leg_seconds": inter_leg,
                       "pointwise_in_gate": pointwise}
        else:
            for attempt in range(1, SUBJECT_MAX_ATTEMPTS + 1):
                if simulate is not None:
                    record = {"attempt": "subject", "exit": 0, "values": {}, "simulated": True,
                              "instrument": INSTRUMENT, "instrument_n": 7, "revision": revision()}
                else:
                    # The subject's identity follows the CAPTURED load (gate3:d89f689+:0.62), which the
                    # registry cannot know -- it is derived at run time. Without a sidecar the capture
                    # refuses the unknown identity with exit 6 and the pair can never complete, which is
                    # how the first accepted baseline (LOOP 2375.1 at 0.62) landed as baseline-only.
                    subject_sidecar = write_sidecar(subject_comparator, captured)
                    record, text = run_attempt("subject", subject_comparator, subject_sidecar,
                                               leg="subject")
                subject_loads_after = read_loads() if simulate is None else (captured, captured, captured)
                subject = {"status": "complete" if record["exit"] == 0 else "refused",
                           "attempts": attempt, "mode": gate["state"],
                           "pre_load": round(load, 2), "captured_pre": round(captured, 2),
                           "pre_load5": round(loads_subject[1], 2),
                           "pre_load15": round(loads_subject[2], 2),
                           "post_load": round(subject_loads_after[0], 2),
                           "post_load5": round(subject_loads_after[1], 2),
                           "post_load15": round(subject_loads_after[2], 2),
                           "gap": round(gap, 2), "delta_signed": delta_signed,
                           "inter_leg_seconds": inter_leg, "pointwise_in_gate": True,
                           "exit": record["exit"], "values": record["values"]}
                print("subject leg (attempt %d/%d): %s — %s"
                      % (attempt, SUBJECT_MAX_ATTEMPTS,
                         "ACCEPTED" if record["exit"] == 0 else "REFUSED", record["values"]))
                if record["exit"] == 0:
                    break
    # Discard, on the 5-min at exit: the capture is ~+1.0 of load for ~30s, which the 1-min EMA has
    # mostly absorbed by the time the exit reading is taken (+0.39) but the 5-min has not (+0.095). A
    # bar on the exit 1-min would discard the ideal capture at the band centre -- and would discard the
    # slower (frozen) half preferentially, re-centring the usable band away from the row's own target.
    # A discard removes a result; it never admits one.
    discarded = None
    if baseline is not None and baseline.get("post_load5") is not None \
            and baseline["post_load5"] > POST_LOAD5_BAR:
        discarded = "baseline post_load5=%.2f > %.2f" % (baseline["post_load5"], POST_LOAD5_BAR)
    if discarded is None and subject and subject.get("post_load5") is not None \
            and subject["post_load5"] > POST_LOAD5_BAR:
        discarded = "subject post_load5=%.2f > %.2f" % (subject["post_load5"], POST_LOAD5_BAR)
    pair_status = ("none" if baseline is None else
                   "discarded" if discarded else
                   "complete" if subject and subject.get("status") == "complete" else "baseline-only")
    captured_pre = None
    if baseline is not None:
        captured_pre = ((baseline.get("values") or {}).get("reading")
                        or (baseline.get("pre_load")))
    verdict = {"mode_label": row_label, "aggregate_rule": AGGREGATE_RULE, "status": "undecided"}
    ratio = None
    pair_verdict = None
    if baseline is not None:
        base_loop = (baseline.get("values") or {}).get("loop")
        subject_loop = ((subject or {}).get("values") or {}).get("loop")
        if base_loop and subject_loop:
            ceiling = base_loop / 2.0
            ratio = round(subject_loop / base_loop, 4)
            # The spread is the only robustness information an N=7 gate capture can carry: no interval
            # without a method frozen for it, and a median pass at 2% spread is a different finding from
            # one at 30%. Echoed at birth so the first conditional verdict arrives with its uncertainty.
            verdict.update({"ceiling_ms": round(ceiling, 1), "subject_ms": round(subject_loop, 1),
                            "baseline_ms": round(base_loop, 1),
                            "baseline_spread_pct": (baseline.get("values") or {}).get("loop_spread"),
                            "subject_spread_pct": ((subject or {}).get("values") or {}).get("loop_spread")})
            # A single pair is EVIDENCE, not the gate: the gate needs PAIR_SEQUENCE_LENGTH consecutive
            # admissible ratios (see AGGREGATE_RULE). This label is what the pair itself shows.
            pair_verdict = "pass" if subject_loop <= ceiling else "miss"
        else:
            verdict["status"] = "undecided"

    # The gate call is made on the SEQUENCE, not on this pair. Written on every invocation so the
    # newest record always states how far the run has got, and so a reader never has to reconstruct it.
    gate_entry = {"launch_row": comparator, "simulated": simulate is not None,
                  "pair_status": pair_status, "pair_verdict": pair_verdict, "ratio": ratio,
                  "rev": revision(), "dirty": tree_dirty()}
    gate_entry["rev_admissible"] = rev_admissible(gate_entry["rev"], gate_entry["dirty"])
    try:
        # Admissibility is decided ONCE, here, and the stamp is final: the sequence reads
        # `rev_admissible` from the line, never re-deriving it from `rev` against the current boundary.
        # Re-deriving would re-admit a pair that was measured while RULE_LANDING_REV was still None but
        # whose rev happens to BE the landing commit -- the landing procedure's own launder.
        sequence = pair_sequence(load_pairs(PAIR_RECORD) + [gate_entry], row=comparator,
                                 admissible=lambda entry: bool(entry.get("rev_admissible")))
    except ambient_map.PairRecordError as error:
        release_lock(locals().get("lock"))
        return refuse("ledger-refused", "pair record: REFUSED — %s" % error)
    verdict["sequence_length"] = len(sequence)
    verdict["sequence_ratios"] = [entry["ratio"] for entry in sequence]
    if pair_verdict is not None and not gate_entry["simulated"] and len(sequence) >= PAIR_SEQUENCE_LENGTH:
        ratios = sorted(entry["ratio"] for entry in sequence)
        median = ratios[len(ratios) // 2]
        spread = max(ratios) - min(ratios)
        verdict.update({"sequence_median": round(median, 4), "sequence_spread": round(spread, 4)})
        # Literal reading of the pre-registered rule: pass iff median + spread < 0.5, otherwise
        # undecided. It is deliberately NOT a miss -- a completed sequence that fails the bar leaves
        # the row open with its spread printed, rather than calling a number measured under drift.
        verdict["status"] = "pass" if median + spread < 0.5 else "undecided"
    if gate_entry["simulated"]:
        verdict["simulated"] = True
    emission_refused = None
    if verdict["status"] in ("pass", "miss") and not emission_rule_frozen(comparator):
        # The second lock: a verdict needs the rule frozen in the note that emits it. Setting
        # RULE_LANDING_REV without writing the sentence would otherwise be enough to emit.
        emission_refused = "emission-regression rule not frozen in %s's note" % comparator
        verdict["status"] = "undecided"
    detail = ""
    if ratio is not None:
        detail = (" pair_ratio=%.4f pair_verdict=%s baseline=%.1f subject=%.1f spreads=%s%%/%s%%"
                  % (ratio, pair_verdict, verdict.get("baseline_ms"), verdict.get("subject_ms"),
                     verdict.get("baseline_spread_pct"), verdict.get("subject_spread_pct")))
    print("verdict  mode=%s aggregate=%s status=%s%s sequence=%d/%d"
          % (verdict["mode_label"], AGGREGATE_RULE, verdict["status"], detail,
             len(sequence), PAIR_SEQUENCE_LENGTH))
    if verdict["status"] == "undecided":
        print("verdict label for citation: 'gate 3 undecided, CONDITIONAL on the %s mode' — not "
              "comparable to the retired 1934.4 or to another mode's verdict without its label."
              % verdict["mode_label"])
    else:
        print("verdict label for citation: 'gate 3 %s, CONDITIONAL on the %s mode' — not comparable to "
              "the retired 1934.4 or to another mode's verdict without its label; sequence=%d ratios, "
              "median %.4f + spread %.4f."
              % (verdict["status"], verdict["mode_label"], len(sequence),
                 verdict.get("sequence_median", 0.0), verdict.get("sequence_spread", 0.0)))

    if emission_refused:
        print("verdict REFUSED — %s. The pair is recorded as evidence; no verdict lands until the "
              "rule is frozen." % emission_refused)
    if RULE_LANDING_REV is None and pair_verdict is not None:
        print("hold: rule-not-frozen — pair recorded as evidence-only; no pair is admissible until the "
              "emission-regression rule lands (RULE_LANDING_REV is None).")

    # Durable pair record, keyed by the LAUNCH identity. Identity-follows-capture means the verdict's own
    # identity is the captured one (0.41 here, not 0.38), so a stop gate keyed on the verdict identity would
    # never match the pending row a watcher polls and would never fire -- a gate present in code and dead in
    # effect, the unanchored-regex class under another name.
    if supervised_discharge:
        print("supervised-discharge: seat=%s — stamped on the pair line (provenance naming who sat the "
              "11-25 stop-the-line discharge; the pair stays evidence-only: the emission stamp is final "
              "and this holds no admissibility)." % supervised_discharge)
    try:
        stamp = time.time()
        with open(PAIR_RECORD, "a") as handle:
            handle.write(json.dumps({
                "id": uuid.uuid4().hex,          # explicit address: audits and upgrades join on this
                "t": stamp, "rev": revision(), "launch_row": comparator,
                # Provenance of the supervised sitting: the CLI flag rides the invocation to here,
                # never a hand edit; the seat and the line's own t name the artifact that discharged
                # the 11-25 stop-the-line. No admissibility effect (the stamp above is final).
                "supervised_discharge": supervised_discharge,
                "supervised_discharge_t": (stamp if supervised_discharge else None),
                "live_identity": ("gate3:d89f689+:%.2f" % captured_pre) if captured_pre else None,
                "mode_label": verdict["mode_label"], "verdict": verdict.get("status"),
                "pair_status": pair_status, "pair_verdict": pair_verdict, "ratio": ratio,
                "ceiling_ms": verdict.get("ceiling_ms"),
                "baseline_ms": verdict.get("baseline_ms"),
                "subject_ms": verdict.get("subject_ms"),
                "baseline_spread_pct": verdict.get("baseline_spread_pct"),
                "subject_spread_pct": verdict.get("subject_spread_pct"),
                "sequence_length": verdict.get("sequence_length"),
                "sequence_median": verdict.get("sequence_median"),
                "sequence_spread": verdict.get("sequence_spread"),
                "simulated": simulate is not None,
                "dirty": tree_dirty(),
                "rule_landing_rev": RULE_LANDING_REV,
                "rev_admissible": gate_entry["rev_admissible"],
                # Both locks report under one reason: the boundary unset (RULE_LANDING_REV is None) or
                # the hold token absent from the emitting note. The horizon prints it verbatim rather
                # than filing a measured, complete pair under "not complete" or "instrument unable".
                "hold": ("rule-not-frozen"
                         if (RULE_LANDING_REV is None or emission_refused) else None),
                "discarded_reason": discarded,
                "inter_leg_seconds": (subject or {}).get("inter_leg_seconds"),
                "delta_signed": (subject or {}).get("delta_signed"),
                "baseline_pre_load": (baseline or {}).get("pre_load"),
                "baseline_post_load": (baseline or {}).get("post_load"),
                "baseline_pre_load5": (baseline or {}).get("pre_load5"),
                "baseline_post_load5": (baseline or {}).get("post_load5"),
                "baseline_pre_load15": (baseline or {}).get("pre_load15"),
                "baseline_post_load15": (baseline or {}).get("post_load15"),
                "subject_pre_load": (subject or {}).get("pre_load"),
                "subject_post_load": (subject or {}).get("post_load"),
                "subject_pre_load5": (subject or {}).get("pre_load5"),
                "subject_post_load5": (subject or {}).get("post_load5"),
                "engine_sha256": (baseline or {}).get("engine_sha256"),
                "engine": (baseline or {}).get("engine"),
                "script": (baseline or {}).get("script"),
                "runner": (baseline or {}).get("runner"),
                "fixture_pin": (baseline or {}).get("fixture_pin"),
                # Which ledger this line landed in: MINIDB_PAIR_RECORD can redirect it, and two
                # ledgers under one pre-registration is a split record unless each line says where it is.
                "pair_record": PAIR_RECORD}) + "\n")
    except OSError as error:
        print("pair record: NOT WRITTEN (%s) — a verdict that cannot be recorded must not be silent" % error)

    release_lock(locals().get("lock"))

    print("baseline_attempts  instrument=%s  D~%.0fs  attempts=%d  cap=%d  pair=%s  log=%s"
          % (INSTRUMENT, INSTRUMENT_D, len(attempts), MAX_ATTEMPTS, pair_status, LOG))
    for record in attempts:
        print("  attempt %d: exit=%d pre_load=%s stratum=%s phase=%s refusal=%s"
              % (record["attempt"], record["exit"], record.get("pre_load"), record.get("start_stratum"),
                 record.get("start_phase"), record.get("refusal") or "-"))
    if lock_blocked and baseline is None:
        print("PAIR SKIPPED — the box lock was held by another pair for the whole window; nothing was "
              "measured and no attempt was consumed.")
        return LOCK_EXIT
    if baseline is None:
        print("NO BASELINE OBTAINED; REFUSALS RECORDED — a result about the box, and the input the "
              "re-baseline question would need. Not a verdict that the box cannot be scheduled.")
        return 3
    print("BASELINE OBTAINED under %d attempt(s) of the %s capture (D~%.0fs), comparator row %s "
          "(base %.2f): %s" % (len(attempts), INSTRUMENT, INSTRUMENT_D, comparator, base,
                               baseline["values"]))
    print("citation label: 'obtained under %d attempts of the %s capture (D~%.0fs), comparator row %s' — "
          "no causal claim about ambient attaches." % (len(attempts), INSTRUMENT, INSTRUMENT_D, comparator))
    if emission_refused:
        # Determined refusal, same code as an instrument refusal: the watcher stops (exit 6's third
        # writer speaks the same structured tag line as the runner and the capture).
        return refuse("emission-rule-not-frozen", "verdict withheld — %s" % emission_refused)
    return 0


def main(argv=None):
    """Entry point: a torn ambient log refuses with its own tag at origin (exit 6), not a traceback."""
    try:
        return _main(argv)
    except AmbientLogRefusal as error:
        found = re.search(r"line (\d+)", str(error))
        line = found.group(1) if found else "<line>"
        return refuse("ambient-log-torn",
                      "ambient log: REFUSED — %s\n"
                      "  recovery: stop the sampler, confirm line %s, then quarantine the torn tail "
                      "(never delete it): python3 tools/ambient_map.py quarantine --from-line %s "
                      "--by <seat>. It writes <ambient log>.quarantine.<stamp> beside the log, stamps "
                      "tail_sha256 and a quarantine marker, then truncates. Re-run the ritual — the "
                      "refusal's absence is the confirmation." % (error, line, line))


if __name__ == "__main__":
    sys.exit(main())
