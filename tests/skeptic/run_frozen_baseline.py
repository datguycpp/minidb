"""Run the frozen gate-3 baseline instrument against the frozen revision's own engine.

`baseline_g6.py` at `d89f689` hardcodes `sys.path.insert(0, "/home/grub/projects/minidb")`, so
executing it from a worktree imports **HEAD's** engine and silently produces a mixed-subject
baseline. This runner makes the frozen-revision run reproducible by construction:

1. it places the committed tiny fixture at `/tmp/g6-tiny.db` (the only path the frozen script reads)
   after checking its `(bytes, sha256)` against the pin;
2. it imports the worktree's package **before** the script runs, so the script's import resolves to
   the already-loaded module rather than the hardcoded path;
3. it asserts every `minidb` module it loaded lives under the worktree, and prints the engine path
   and the worktree revision into the artifact, so a mixed-subject run fails loudly instead of
   reporting a number;
4. it refuses unless the worktree's HEAD **is** the revision the row names, and unless the engine
   file's sha256 equals that revision's own `minidb/engine.py`. Everything above is provenance the
   runner asserts about itself; a hash pin is provenance about the artifact. `/tmp` is where this
   worktree lives, it was pruned and recreated once already, and a recreation that drifts would keep
   printing `engine=<d89f689 path>` while the file was not that file.

Both refusals are discard-only: they admit nothing, so they can land before any capture without
touching a pre-registered rule. There is deliberately **no override** — a deliberately different
fixture can be a legitimate capture, a deliberately different engine is precisely what must never be
measurable under the frozen name.

Usage: python tests/skeptic/run_frozen_baseline.py [--worktree DIR] [--revision REV]
                                                     [--script PATH] [-- capture args]
"""

import argparse
import hashlib
import os
import runpy
import shutil
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
FIXTURE = os.path.join(REPO, "tests", "skeptic", "fixtures", "g6-tiny.db")
TINY_TUPLE = (12288, "64a9d5417b7ec44389ffbde5b7e6da52ec53aff157156fbfd3e3caed3a4d4c30")
LEGACY_TINY = "/tmp/g6-tiny.db"
FROZEN_REVISION = "d89f689"     # the revision every gate-3 row's identity names


def refuse(tag, message):
    """Exit 6: the harness's "this row cannot be run at all".

    Every refusal here is deterministic — a drifted worktree, an engine hash that is not the
    revision's, an unreadable engine, a mixed subject. Exit 6 stops the chain instead of letting the
    harness spend three attempts on a defect that retrying cannot change.

    `tag` is the machine name of this refusal: emitted alone on its own line as
    `refusal-tag: <tag>` (the structured line the harness and the watcher read) ahead of the prose.
    One vocabulary, emitted at its origin.
    """
    print("refusal-tag: %s" % tag, file=sys.stderr, flush=True)
    print(message, file=sys.stderr, flush=True)
    raise SystemExit(6)


def identity(path):
    with open(path, "rb") as handle:
        data = handle.read()
    return len(data), hashlib.sha256(data).hexdigest()


def engine_pin(worktree, revision):
    """sha256 of `minidb/engine.py` **as the revision has it** — the thing the file must be.

    Read out of git rather than beside the file, because a hash taken from the same directory it
    verifies proves only that the directory agrees with itself.
    """
    try:
        blob = subprocess.run(["git", "-C", worktree, "show", "%s:minidb/engine.py" % revision],
                              capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError) as error:
        refuse("engine-pin-unreadable", "frozen-runner: cannot read %s:minidb/engine.py from git (%s) — an engine "
                         "that cannot be pinned is not measurable under the frozen name"
                         % (revision, error))
    return hashlib.sha256(blob).hexdigest()


def verify_engine(path, expected):
    """The file's hash, or a refusal. Unreadable is a refusal too: unverifiable never passes."""
    try:
        with open(path, "rb") as handle:
            actual = hashlib.sha256(handle.read()).hexdigest()
    except OSError as error:
        refuse("engine-unreadable", "frozen-runner: ENGINE UNREADABLE — expected sha256=%s, actual=<io error: %s>"
                         % (expected, error))
    if actual != expected:
        refuse("engine-drift", "frozen-runner: ENGINE DRIFT — expected sha256=%s, actual sha256=%s (%s)"
                         % (expected, actual, path))
    return actual


def deliver_fixture():
    if not os.path.exists(FIXTURE):
        refuse("fixture-absent", "frozen-runner: no committed fixture at %s" % FIXTURE)
    if identity(FIXTURE) != TINY_TUPLE:
        refuse("fixture-drift", "frozen-runner: committed fixture is not the pinned one: %s"
                         % (identity(FIXTURE),))
    if os.path.abspath(FIXTURE) != os.path.abspath(LEGACY_TINY):
        shutil.copyfile(FIXTURE, LEGACY_TINY)
    if identity(LEGACY_TINY) != TINY_TUPLE:
        refuse("fixture-drift", "frozen-runner: %s is not the pinned fixture after delivery" % LEGACY_TINY)
    return TINY_TUPLE


def load_worktree(worktree):
    if not os.path.isdir(os.path.join(worktree, "minidb")):
        refuse("worktree-no-package", "frozen-runner: %s has no minidb package" % worktree)
    sys.path.insert(0, worktree)
    import minidb
    import minidb.engine
    import minidb.storage
    import minidb.storage.btree
    import minidb.storage.pager
    import minidb.storage.record

    loaded = [minidb, minidb.engine, minidb.storage, minidb.storage.btree,
              minidb.storage.pager, minidb.storage.record]
    # `minidb.storage` is a namespace package (no __init__.py), so its location is `__path__`.
    locations = []
    for module in loaded:
        if getattr(module, "__file__", None):
            locations.append(module.__file__)
        else:
            locations.extend(getattr(module, "__path__", []))
    outside = [path for path in locations if not os.path.abspath(path).startswith(worktree)]
    if outside:
        refuse("mixed-subject", "frozen-runner: mixed subject — these modules are not from the worktree: %s"
                         % outside)
    return minidb.engine.__file__


def revision(worktree):
    try:
        return subprocess.run(["git", "-C", worktree, "rev-parse", "HEAD"], capture_output=True,
                              text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def dirty_paths(worktree):
    """Uncommitted or untracked paths in the worktree, via git's own `status --porcelain`.

    One call certifies every byte of the tree the leg measures; the engine sha256 stays the content
    backstop for the one file that is the heart of it. `__pycache__` is gitignored, so imports the
    runner itself performs do not trip it.
    """
    result = subprocess.run(["git", "-C", worktree, "status", "--porcelain"],
                            capture_output=True, text=True)
    if result.returncode != 0:
        return ["<git status failed: %s>" % (result.stderr.strip() or result.returncode)]
    return [line for line in result.stdout.splitlines() if line.strip()]


def assert_clean(worktree):
    dirty = dirty_paths(worktree)
    if dirty:
        shown = "; ".join(dirty[:10]) + (" (+%d more)" % (len(dirty) - 10) if len(dirty) > 10 else "")
        refuse("worktree-dirty", "frozen-runner: WORKTREE DIRTY — %s carries uncommitted or untracked changes: %s. "
               "A baseline from a dirty tree is a mixed-engine number under the frozen name."
               % (worktree, shown))


def main(argv=None):
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0] or "")
    parser.add_argument("--worktree", default=os.environ.get("G6_WORKTREE", "/tmp/minidb-d89f689"))
    parser.add_argument("--revision", default=FROZEN_REVISION,
                        help="the revision the row's identity names; the worktree's HEAD must be it")
    # The frozen tree emits PARSE and BLOCK only; the gate-3 LOOP series -- the one whose median the
    # ceiling halves -- comes from a LATER instrument (tools/gate3_split.py). Running that against the
    # frozen engine is the same hybrid problem one level out, so the runner takes the script as a
    # parameter instead of assuming the worktree's own baseline_g6.py.
    parser.add_argument("--script", default=None,
                        help="script to run after the worktree engine is imported and asserted "
                             "(default: <worktree>/tests/skeptic/baseline_g6.py)")
    # Everything after the known flags is the captured script's own argv. Without this the capture
    # never sees `--series LOOP` or `--comparator`, so a frozen leg would silently run all three
    # series and skip its comparator gate -- the frozen core measuring something nobody asked for.
    args, forwarded = parser.parse_known_args(argv)
    worktree = os.path.abspath(args.worktree)

    if not os.path.isdir(worktree):
        # Named refusal, not an "unknown" HEAD: this artifact lives in /tmp and is pruned periodically
        # by design. Print the exact recreation command beside the expected engine pin so recovery
        # self-verifies in one step.
        refuse("frozen-worktree-absent", "frozen-runner: frozen-worktree-absent — %s does not exist (tmp prune or fresh "
               "checkout). Recreate: git worktree add %s %s   then verify engine_sha256=%s"
               % (worktree, worktree, args.revision, engine_pin(REPO, args.revision)))
    found = revision(worktree)
    if not found.startswith(args.revision):
        refuse("worktree-revision-drift", "frozen-runner: WORKTREE REVISION DRIFT — the row names %s, this worktree's "
                         "HEAD is %s. A worktree recreated at another commit must not answer to the "
                         "frozen name." % (args.revision, found))
    assert_clean(worktree)
    print("frozen-runner: worktree=%s revision=%s" % (worktree, found), flush=True)
    print("frozen-runner: fixture=%s %s" % (LEGACY_TINY, deliver_fixture()), flush=True)
    engine = load_worktree(worktree)
    print("frozen-runner: engine=%s" % engine, flush=True)
    expected = engine_pin(worktree, args.revision)
    print("frozen-runner: engine_sha256=%s" % verify_engine(engine, expected), flush=True)
    print("frozen-runner: engine_pin=expected_sha256=%s" % expected, flush=True)

    script = args.script or os.path.join(worktree, "tests", "skeptic", "baseline_g6.py")
    if not os.path.exists(script):
        refuse("script-absent", "frozen-runner: no script at %s" % script)
    # Full stamp: the row's identity names two revisions plus the fixture pin, so the artifact has to
    # prove all three or the identity is half-asserted. `script=` is the revision of the file that
    # actually executed -- the worktree's copy, not HEAD's -- because a stamp naming a revision that did
    # not run is worse than a missing field. `runner=` names this wrapper, which does come from HEAD.
    # `script=` is the revision of the file that actually executed. A script taken from HEAD against a
    # frozen engine is a *mixed* script/engine pair, and the stamp has to say so rather than borrowing
    # the worktree's revision for a file the worktree does not contain.
    absolute = os.path.abspath(script)
    if absolute.startswith(REPO + os.sep):
        script_rev = revision(REPO)          # a HEAD script against a frozen engine: mixed, and says so
    elif absolute.startswith(worktree + os.sep):
        script_rev = revision(worktree)      # the frozen tree's own script
    else:
        script_rev = "external"              # neither tree: never claim a revision it does not have
    print("frozen-runner: script=%s path=%s" % (script_rev, script), flush=True)
    print("frozen-runner: runner=%s" % revision(REPO), flush=True)
    print("frozen-runner: fixture_pin=bytes=%d sha256=%s" % deliver_fixture(), flush=True)

    # `runpy.run_path` does not do what `python script.py` does for sys.path: the script's own
    # directory is not added, so a capture with `from comparators import ...` dies on import. And the
    # order matters the other way too -- the capture inserts its OWN repo root at position 0 at import
    # time, so the worktree must already be imported (done above) or the frozen number is silently a
    # HEAD number. Both halves are load-bearing; the engine sha256 printed above is the proof that
    # the first one is intact and `load_worktree`'s module-path assertion is the proof of the second.
    #
    # Only the (HEAD) script's own directory goes on the path -- deliberately not the worktree's
    # `tests/skeptic`, which holds a *different* comparators registry (the 11-04 rows, without the
    # pending ones). Putting that first would have the frozen tree answer for the row registry too.
    script_dir = os.path.dirname(os.path.abspath(script))
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    sys.argv = [script] + forwarded
    runpy.run_path(script, run_name="__main__")


if __name__ == "__main__":
    main()
