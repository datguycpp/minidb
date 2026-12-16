"""Unattended watcher: spend a schedulable window when it opens, not when someone notices.

The instrument chain was complete before this existed, and the log's own replay showed the gap: **34
schedulable windows had passed unspent** (11 night, 23 afternoon, the most recent about an hour earlier)
while every manual invocation ran during a `no` and refused. A complete gate nobody runs is a door that
opens only when pushed.

What this does NOT do -- deliberately, because every bound already exists elsewhere:

* it spends nothing on its own account: it calls the frozen pair harness, whose budgets (3 baseline
  attempts, 1 subject), two gates per spend, three-valued pair status and refusal exit codes are unchanged;
* it does not decide schedulability: it reads `ambient_map.trailing_state` for a named row and launches only
  on `yes`, so the 60-sample floor and the trailing-share rule govern it exactly as they govern a human;
* it does not touch rows, ceilings or the record: the harness prints, the JSONL logs, and the verdict carries
  its mode label at birth.

Every poll is one line of JSON in `~/.minidb-pair-watch.jsonl` so the record shows what was seen as well as
what was done -- a watcher that only logged its launches could not be told apart from one that was dead.

Usage:
    python tools/pair_watch.py --comparator gate3:d89f689+:0.38 --dry-run      # prints, launches nothing
    python tools/pair_watch.py --comparator gate3:d89f689+:0.38 --once
    python tools/pair_watch.py --comparator gate3:d89f689+:0.38 --interval 60  # loop (supervise it)
"""

import argparse
import json
import os
import subprocess
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "tools"))
import ambient_map  # noqa: E402
import baseline_attempts  # noqa: E402

AMBIENT = os.path.expanduser("~/.minidb-ambient.jsonl")
WATCH_LOG = os.path.expanduser("~/.minidb-pair-watch.jsonl")
# Same path, same rule: quarantine lives in ~/.minidb-quarantine/, never beside the live record.
PAIR_RECORD = os.environ.get("MINIDB_PAIR_RECORD", os.path.expanduser("~/.minidb-pair-record.jsonl"))
HARNESS = os.path.join(REPO, "tools", "baseline_attempts.py")


def revision():
    """The sha this process is actually running.

    A long-lived watcher keeps its code in memory while the tree moves on, so path-equality stops meaning
    version-equality the moment a commit lands. Stamping every poll line makes the process auditable: the
    log names the code that decided, not the code that happens to be on disk.
    """
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=REPO, capture_output=True,
                              text=True, timeout=10).stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def row_band(spec):
    sys.path.insert(0, os.path.join(REPO, "tests", "skeptic"))
    from comparators import lookup
    entry, problem = lookup(spec)
    if entry is None or problem is None or problem[0] != "pending":
        raise SystemExit("pair_watch: %s is not a pending row — the watcher spends on pending rows only" % spec)
    return entry["target_load"], entry["launch_tolerance"]


def verdict_exists(spec, path=None):
    """No spend after a verdict exists, unattended or not.

    Keyed on the LAUNCH identity, never on the verdict's own: identity-follows-capture means a pair launched
    on `:0.38` produces a verdict against `:0.41`, so a check matching the verdict identity would never match
    the pending row the watcher polls and the gate would be present in code and dead in effect.
    `baseline-only` STOPS the watcher too, and for the same reason as a verdict: it is a real measurement.
    Re-entering the window would re-measure the baseline and re-roll the ceiling instead of completing the
    subject leg, which is the half-pair rule read backwards. The block clears only when the row's landing
    commit rewrites the registry (or when a resume path for the subject leg exists -- that is a decision,
    not a code detail).
    """
    # Resolve at call time: a default bound at definition time silently ignores both an env override and
    # any test isolation applied after import -- the gate would read the production record forever.
    path = PAIR_RECORD if path is None else path
    if not os.path.exists(path):
        return False
    # One shared parser, and it refuses on a torn line (ambient_map.load_pair_record): a reader that
    # skips what another refuses is the producer/reader disagreement this gate exists to avoid.
    for entry in ambient_map.load_pair_record(path):
        # A verdict, not merely a completed invocation: a `complete` pair whose loops never parsed
        # (undecided) has measured nothing and must not block the next window.
        if entry.get("launch_row") != spec:
            continue
        if entry.get("pair_status") == "complete" and entry.get("verdict") in ("pass", "miss"):
            return True
        # A measured baseline is spend already made: re-launching re-measures the ceiling.
        if entry.get("pair_status") == "baseline-only":
            return True
    return False


def record(path, payload):
    with open(path, "a") as handle:
        handle.write(json.dumps(payload) + "\n")


def ledger_stop(watch_log, spec, error):
    """The stop that used to leave no durable trace.

    Every other stop stamps the watch log (`instrument-refused`, `unexpected-exit-N`); the ledger
    refusal printed and returned. The horizon's liveness counts are computed FROM that log, so a
    watcher stopped on a torn ledger was indistinguishable, to the sentence-reader, from one that
    never launched. The watch log is a separate ledger, so recording here does not touch the torn
    file. No `launch` line is written before this point -- `verdict_exists` reads the ledger at the
    top of poll, before anything launches -- so the stop cannot leave a dangling in-flight launch.
    """
    print("pair_watch: ledger REFUSED — %s. Stopping: a torn ledger is not a window." % error, flush=True)
    record(watch_log, {"t": time.time(), "rev": revision(), "row": spec, "action": "stop",
                       "reason": "ledger-refused", "error": str(error), "t_end": time.time()})


def poll(spec, base, tolerance, dry_run=False, watch_log=WATCH_LOG):
    """Returns "wait", "spent" or "stop".

    Three values, not a boolean: `stop` and `wait` both meant False, so main's loop polled again straight
    after logging "STOPPING" — the 1,583-launch pattern with a log line claiming otherwise.
    """
    if verdict_exists(spec):
        record(watch_log, {"t": time.time(), "rev": revision(), "row": spec, "action": "wait",
                           "reason": "verdict-exists"})
        return "wait"
    state = ambient_map.trailing_state(AMBIENT, target=base, band=tolerance)
    entry = {"t": time.time(), "rev": revision(), "row": spec,
             "band": [round(max(0.0, base - tolerance), 2), round(base + tolerance, 2)],
             "state": state["state"], "share": round(state["share"], 4), "n": state["n"]}
    if state["state"] != "yes":
        record(watch_log, dict(entry, action="wait"))
        return "wait"
    if dry_run:
        record(watch_log, dict(entry, action="would-launch"))
        print("pair_watch: DRY RUN — %s reads yes (share %.1f%%); would launch the pair harness"
              % (spec, 100 * state["share"]))
        return "spent"
    record(watch_log, dict(entry, action="launch"))
    print("pair_watch: %s reads yes (share %.1f%%) — launching the pair harness"
          % (spec, 100 * state["share"]), flush=True)
    result = subprocess.run([sys.executable, HARNESS, "--comparator", spec,
                             "--subject-comparator", spec], capture_output=True, text=True)
    # Echo the harness's own words: the refusal tag it prints is the only carrier the stop record
    # has of WHY a pruned worktree, a dirty tree and revision drift are three different defects.
    output = (result.stdout or "") + (result.stderr or "")
    if output:
        sys.stdout.write(output)
        sys.stdout.flush()
    # Exit 5 is the harness's "another pair holds the box lock": a window that existed and was being spent
    # by someone else. It is a WAIT, not a launch failure -- the distinction the poll log exists to keep.
    # Exit 6: the instrument cannot run this row at all (pending row without a measured sidecar, drift, an
    # unknown identity). Deterministic, so a watcher that retries turns a one-second defect into thousands of
    # empty records -- it must STOP, and exit 0 so the supervisor does not restart it into the same wall.
    if result.returncode == 6:
        reason = baseline_attempts.refusal_seam(output) or "instrument-refused"
        detail = next((line.strip() for line in output.splitlines() if "INSTRUMENT REFUSED" in line
                       or "frozen-runner:" in line), "")
        if reason in ("refusal-tag-unregistered", "refusal-tag-multiple"):
            # print the offending values: the unregistered tag / every structured line seen
            detail = "refusal-tag lines: %s" % ", ".join(
                baseline_attempts.REFUSAL_TAG_LINE.findall(output))
        stop = dict(entry, action="stop", reason=reason, t_end=time.time())
        if detail:
            stop["detail"] = detail[:500]
        record(watch_log, stop)
        print("pair_watch: STOPPING — the instrument refused this row (exit 6, %s). A defect is not a "
              "window; a human must fix the path and restart the unit." % reason)
        return "stop"
    if result.returncode == 5:
        record(watch_log, dict(entry, action="wait", reason="lock", t_end=time.time()))
        print("pair_watch: window present but the box lock was held — waiting, nothing spent")
        return "wait"
    # FAIL-CLOSED, not enumerated. Only these exits are known to mean "the box may change": 0 measured,
    # 1 admissibility (a reading out of band), 3/4 gate refusals. Anything else -- an import error (2), a
    # moved script, a version mismatch -- is either a new instrument state needing a human to classify or
    # a crash needing a human to fix, and neither changes by retrying. A close() set that named only 6 is
    # the constant list this room already retired: @security reproduced an exit-2 crash looping at poll
    # rate, the 1,583 pattern wearing a third exit code.
    if result.returncode not in (0, 1, 3, 4):
        record(watch_log, dict(entry, action="stop", reason="unexpected-exit-%d" % result.returncode,
                               exit=result.returncode, t_end=time.time()))
        print("pair_watch: STOPPING — unrecognised harness exit %d. An unclassified exit is not a window; "
              "it is a new state or a crash, and retrying cannot classify it." % result.returncode)
        return "stop"
    # A launch is only "measured" when the instrument accepted and produced a series; otherwise it is an
    # invocation. Splitting the label is what stops a broken path from looking busy.
    measured = result.returncode == 0
    record(watch_log, dict(entry, action="measured" if measured else "invoked",
                           exit=result.returncode, t_end=time.time()))
    return "spent" if measured else "wait"


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--comparator", required=True)
    parser.add_argument("--interval", type=int, default=60)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--log", default=WATCH_LOG)
    args = parser.parse_args(argv)

    base, tolerance = row_band(args.comparator)
    print("pair_watch: rev=%s row=%s band=[%.2f, %.2f] interval=%ds dry_run=%s log=%s"
          % (revision(), args.comparator, max(0.0, base - tolerance), base + tolerance, args.interval,
             args.dry_run, args.log), flush=True)
    if args.once or args.dry_run:
        try:
            outcome = poll(args.comparator, base, tolerance, args.dry_run, args.log)
        except ambient_map.PairRecordError as error:
            ledger_stop(args.log, args.comparator, error)
            return 0                       # clean stop; Restart=on-failure must not loop into it
        return 0 if outcome == "spent" else (2 if outcome == "stop" else 3)
    while True:
        try:
            outcome = poll(args.comparator, base, tolerance, False, args.log)
        except ambient_map.PairRecordError as error:
            # The ledger gates verdicts now. A torn line stops this watcher the same way an
            # instrument refusal does — cleanly, so the supervisor does not restart it into the wall.
            ledger_stop(args.log, args.comparator, error)
            return 0
        if outcome == "spent":
            print("pair_watch: a pair ran; stopping this watcher (one spend per launch by design)")
            return 0
        if outcome == "stop":
            print("pair_watch: halted on a deterministic instrument refusal — exiting cleanly so the "
                  "supervisor does NOT restart this row")
            return 0                       # clean exit: with Restart=on-failure, this is a real stop
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
