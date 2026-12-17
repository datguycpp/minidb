#!/usr/bin/env python3
"""Window watcher: named exits for the gate-3 window wait.

Polls the ambient log's trailing 60-sample share through the same strict reader the spend gate
uses (`ambient_map.trailing_state`), every `--interval` seconds (default 60) for up to `--deadline`
seconds (default 24 h). Three named exits, none of them a bare "the unit exited":

  WINDOW OPEN <row> target=... share=... at <stamp>                      exit 0
  window-watch: WINDOW UNCHANGED -- share=... at expiry <stamp> ...      exit 7
  window-watch: REFUSED — <label> <path> line N: ...                     exit 6

Every start and exit is appended to the ambient ledger as a {"event": "window-watch"} record with
no "load" field: the samples-only view (`ambient_map.load_records`) filters it out of statistics
while provenance still sees it. A watch that vanished mid-poll therefore leaves a start with no
exit instead of a silence indistinguishable from a closed window.
"""

import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import ambient_map  # noqa: E402

ROWS = (("afternoon", 0.72), ("night", 0.38))
DEFAULT_INTERVAL = 60
DEFAULT_DEADLINE = 24 * 3600


def record(path, phase, extra=None):
    """Append one window-watch provenance line to the ambient ledger (one write, fsynced).

    Never carries a "load" key: samples-only consumers skip it by construction. The newline guard
    keeps our line separate even when the log currently ends in a torn (newline-less) tail; that
    tail stays the first unparsable line, so a later quarantine is valid at the same line number.
    """
    entry = {"t": time.time(), "event": "window-watch", "phase": phase}
    entry.update(extra or {})
    assert "load" not in entry
    line = (json.dumps(entry) + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        size = os.fstat(fd).st_size
        if size:
            with open(path, "rb") as handle:
                handle.seek(size - 1)
                if handle.read(1) != b"\n":
                    line = b"\n" + line
        os.write(fd, line)
        os.fsync(fd)
    finally:
        os.close(fd)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    log, interval, deadline = ambient_map.DEFAULT_LOG, DEFAULT_INTERVAL, DEFAULT_DEADLINE
    for index, arg in enumerate(argv):
        if arg == "--log" and index + 1 < len(argv):
            log = argv[index + 1]
        elif arg == "--interval" and index + 1 < len(argv):
            interval = int(argv[index + 1])
        elif arg == "--deadline" and index + 1 < len(argv):
            deadline = float(argv[index + 1])
    opened = time.time()
    expiry = opened + deadline
    record(log, "started", {"pid": os.getpid(), "deadline": expiry,
                            "rows": [name for name, _target in ROWS]})
    while time.time() < expiry:
        try:
            for name, target in ROWS:
                st = ambient_map.trailing_state(log, target=target, band=0.30)
                print("watch %s target=%.2f state=%s share=%.2f n=%d"
                      % (name, target, st.get("state"), st.get("share", -1), st.get("n", 0)),
                      file=sys.stderr, flush=True)
                if st.get("state") == "yes":
                    stamp = time.strftime("%F %T%z")
                    print("WINDOW OPEN %s target=%.2f share=%.2f at %s"
                          % (name, target, st.get("share"), stamp))
                    record(log, "exit", {"outcome": "window-open", "row": name, "target": target,
                                         "share": st.get("share"), "deadline": expiry})
                    return 0
        except ambient_map.PairRecordError as error:
            print("window-watch: REFUSED — %s" % error)
            record(log, "exit", {"outcome": "refused", "deadline": expiry, "reason": str(error)})
            return 6
        time.sleep(interval)
    try:
        shares = {name: ambient_map.trailing_state(log, target=target, band=0.30)
                  for name, target in ROWS}
    except ambient_map.PairRecordError as error:
        print("window-watch: REFUSED — %s" % error)
        record(log, "exit", {"outcome": "refused", "deadline": expiry, "reason": str(error)})
        return 6
    stamp = time.strftime("%F %T%z")
    print("window-watch: WINDOW UNCHANGED — share=%s at expiry %s; deadline %.0fh reached "
          "(opened %s, expiry %s)"
          % (", ".join("%s=%.2f" % (name, shares[name].get("share", -1.0)) for name, _ in ROWS),
             stamp, deadline / 3600.0, time.strftime("%F %T%z", time.localtime(opened)),
             time.strftime("%F %T%z", time.localtime(expiry))))
    record(log, "exit", {"outcome": "window-unchanged", "deadline": expiry,
                         "share": {name: shares[name].get("share") for name, _ in ROWS}})
    return 7


if __name__ == "__main__":
    sys.exit(main())
