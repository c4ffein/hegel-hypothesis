#!/usr/bin/env python3
"""Run one of Hypothesis's test suites in one arm and record every outcome.

  python3 harness/suites/run.py --arm ARM --suite SUITE [options] [-- pytest args]

Arms:
  pristine  .venvs/pristine, build/hypothesis-pristine, HYPOTHESIS_ENGINE unset
  control   .venvs/hegel,    build/hypothesis-hegel,    HYPOTHESIS_ENGINE unset
  hegel     .venvs/hegel,    build/hypothesis-hegel,    HYPOTHESIS_ENGINE=hegel

Suites (paths are relative to build/<tree>/hypothesis, where pytest runs):
  cover       tests/cover
  quality     tests/quality
  conjecture  tests/conjecture without test_hegel_*.py, so that the suite is
              the same set of files in both trees
  hegel       tests/conjecture/test_hegel_*.py (the hegel tree only)
  PATH        any other value is taken as a path, e.g. tests/nocover or
              tests/cover/test_health_checks.py; the suite is then named after
              the path with every '/' turned into '-'

Written to <out>/<arm>/<suite>/, where <out> is --out or results/<run-id>:
  outcomes.json  {"tests": {node id: {"outcome": ..., "signature": ...}}, "totals": ...}
  meta.json      what was run, on what, when, and how it ended
  pytest.log     pytest's own output, untouched
  events/        the plugin's raw records (see pytest_plugin/suite_outcomes_plugin.py)
With --runs K the last two are per run, under run-1/ ... run-K/, each with its
own outcomes.json; the top-level outcomes.json is the merged table.

Every run starts by deleting .hypothesis/ in the tree's hypothesis directory
(Hypothesis's example database and caches), so that no run replays what an
earlier one found. control and hegel share a tree: do not run them at once.

Exit status: 0 the run is complete (failing tests are data, not an error);
2 nothing was run (bad arguments, missing or wrong environment); 3 the run is
incomplete (the wall-clock limit was hit, or pytest stopped early: the files
are still written, and meta.json says why); 130 interrupted.
"""

import argparse
import datetime
import hashlib
import json
import os
import platform
import resource
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import suitelib  # noqa: E402
from suitelib import ARMS, ENGINE_VAR, PLUGIN_DIR, PLUGIN_NAME, REPO, HarnessError  # noqa: E402

NAMED_SUITES = ("cover", "quality", "conjecture", "hegel")
# Hypothesis's storage directory, relative to where pytest runs.
STORAGE_DIR = ".hypothesis"
HEGEL_GLOB = "tests/conjecture/test_hegel_*.py"

# How long after pytest-timeout should have fired the watchdog steps in.
WATCHDOG_GRACE = 30.0
POLL = 0.5
# How long pytest gets to wind down after SIGINT before its process group is killed.
STOP_GRACE = 15.0
PROGRESS_EVERY = 60.0

# Environment variables that change what Hypothesis or pytest do; recorded in
# meta.json when set, together with every HYPOTHESIS_* variable.
RECORDED_ENV = (
    "CI",
    "GITHUB_ACTIONS",
    "TF_BUILD",
    "BUILDKITE",
    "CIRCLECI",
    "CIRRUS_CI",
    "CODEBUILD_BUILD_ID",
    "GITLAB_CI",
    "HEROKU_TEST_RUN_ID",
    "TEAMCITY_VERSION",
    "PYTEST_ADDOPTS",
    "PYTEST_PLUGINS",
    "PYTHONPATH",
    "PYTHONHASHSEED",
    "PYTHONWARNINGS",
    "PYTHONDEVMODE",
    "PYTHONOPTIMIZE",
)

PROBE = r"""
import importlib.util, json, platform, sys
from importlib import metadata

def version(dist):
    try:
        return metadata.version(dist)
    except Exception:
        return None

def origin(module):
    try:
        spec = importlib.util.find_spec(module)
    except Exception:
        return None
    return getattr(spec, "origin", None) if spec else None

import hypothesis

print("PROBE_JSON:" + json.dumps({
    "executable": sys.executable,
    "prefix": sys.prefix,
    "versions": {
        "python": platform.python_version(),
        "implementation": platform.python_implementation(),
        "hypothesis": hypothesis.__version__,
        "hegeltest": version("hegeltest"),
        "pytest": version("pytest"),
        "pytest-xdist": version("pytest-xdist"),
        "pytest-timeout": version("pytest-timeout"),
    },
    "hypothesis_file": hypothesis.__file__,
    "hegel_bridge": origin("hypothesis.internal.conjecture.hegel_runner"),
    "hegel_native": origin("hegel._native"),
    "has_xdist": origin("xdist") is not None,
    "has_pytest_timeout": origin("pytest_timeout") is not None,
}))
"""


def log(message):
    print("[run.py] " + message, file=sys.stderr, flush=True)


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------ arguments


def parse_args(argv):
    extra = []
    if "--" in argv:
        split = argv.index("--")
        argv, extra = argv[:split], argv[split + 1 :]
    p = argparse.ArgumentParser(
        prog="run.py",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        usage="run.py --arm ARM --suite SUITE [options] [-- extra pytest args]",
    )
    p.add_argument("--arm", required=True, choices=sorted(ARMS))
    p.add_argument("--suite", required=True, help="cover, quality, conjecture, hegel, or a path")
    p.add_argument(
        "--workers",
        type=int,
        default=3,
        metavar="N",
        help="pytest-xdist workers (default 3). 0 runs without xdist: a test that "
        "hangs or crashes then ends the run, the rest become 'notrun'",
    )
    where = p.add_mutually_exclusive_group()
    where.add_argument(
        "--out",
        metavar="DIR",
        help="the run directory; files go to DIR/<arm>/<suite>/ (default results/<run-id>)",
    )
    where.add_argument(
        "--run-id",
        metavar="ID",
        help="name of the run directory under results/ (default: $SUITES_RUN_ID, "
        "else the UTC time, e.g. 20261210T214000Z)",
    )
    p.add_argument(
        "--timeout-per-test",
        type=float,
        default=300.0,
        metavar="S",
        help="seconds one test may take, fixtures included (default 300; 0: no limit)",
    )
    p.add_argument(
        "--timeout-total",
        type=float,
        default=3600.0,
        metavar="S",
        help="wall-clock seconds one run of the suite may take (default 3600; 0: no limit)",
    )
    p.add_argument(
        "--runs",
        type=int,
        default=1,
        metavar="K",
        help="run the suite K times; a test whose outcomes disagree is recorded as 'flaky'",
    )
    p.add_argument(
        "--no-pytest-timeout",
        action="store_true",
        help="do not use pytest-timeout even if installed; the per-test limit is "
        "then enforced only by this script killing the test's process",
    )
    p.add_argument(
        "--max-worker-restarts",
        type=int,
        default=50,
        metavar="N",
        help="xdist workers replaced after a crash or timeout before pytest gives up (default 50)",
    )
    p.add_argument(
        "--no-env-check",
        action="store_true",
        help="run even if the environment does not look like the arm's "
        "(wrong Hypothesis tree imported, bridge or binding missing)",
    )
    p.add_argument("--dry-run", action="store_true", help="print what would be run and exit")
    args = p.parse_args(argv)
    if args.workers < 0 or args.runs < 1 or args.timeout_per_test < 0 or args.timeout_total < 0:
        p.error("--workers, --timeout-per-test and --timeout-total must be >= 0, --runs >= 1")
    return args, extra


def resolve_suite(suite, cwd):
    """(suite name, pytest arguments selecting it) for the tree at `cwd`."""
    if suite in ("cover", "quality"):
        paths = ["tests/" + suite]
        name = suite
    elif suite == "conjecture":
        # --ignore-glob is matched against absolute paths.
        paths = ["tests/conjecture", "--ignore-glob=%s" % (cwd / HEGEL_GLOB)]
        name = suite
    elif suite == "hegel":
        paths = sorted(p.relative_to(cwd).as_posix() for p in cwd.glob(HEGEL_GLOB))
        if not paths:
            raise HarnessError(
                "suite 'hegel' is %s, and %s has no such files (they exist only in the hegel tree)"
                % (HEGEL_GLOB, cwd)
            )
        name = suite
    else:
        file_part, sep, rest = suite.partition("::")
        path = Path(file_part)
        if path.is_absolute():
            try:
                path = path.relative_to(cwd)
            except ValueError:
                raise HarnessError("suite path %s is not inside %s" % (suite, cwd))
        if not (cwd / path).exists():
            raise HarnessError(
                "unknown suite %r: not one of %s, and not a path under %s"
                % (suite, ", ".join(NAMED_SUITES), cwd)
            )
        suite = path.as_posix() + sep + rest
        paths = [suite]
        name = suitelib.slug(suite)
    for p in paths:
        if not p.startswith("-") and not (cwd / p.split("::", 1)[0]).exists():
            raise HarnessError("%s does not exist under %s; derive the build trees first" % (p, cwd))
    return name, paths


# ---------------------------------------------------------------- provenance


def git(directory, *args):
    # Without its own .git, `git -C` would answer for the enclosing repository.
    if not (Path(directory) / ".git").exists():
        return None
    try:
        done = subprocess.run(
            ["git", "-C", str(directory), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            universal_newlines=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.strip() or None if done.returncode == 0 else None


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def dir_hash(directory):
    """sha256 over (relative path, NUL, sha256 of content) of every file, in
    path order. None when the directory is missing."""
    directory = Path(directory)
    if not directory.is_dir():
        return None
    files = sorted(p.relative_to(directory).as_posix() for p in directory.rglob("*") if p.is_file())
    h = hashlib.sha256()
    for rel in files:
        h.update(rel.encode("utf-8", "surrogateescape") + b"\0")
        h.update(bytes.fromhex(sha256_file(directory / rel)))
    return h.hexdigest()


def tree_hash(tree_dir):
    """scripts/lib.sh's fingerprint of a build tree's difference from its pin
    (what build/.stamp-<tree> holds). None if it cannot be computed."""
    lib = REPO / "scripts" / "lib.sh"
    if not lib.is_file() or not (tree_dir / ".git").exists():
        return None
    try:
        done = subprocess.run(
            ["bash", "-c", '. "$1" && tree_hash "$2"', "bash", str(lib), str(tree_dir)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            universal_newlines=True,
            timeout=300,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = done.stdout.strip()
    return out if done.returncode == 0 and len(out) == 64 else None


def provenance(arm):
    pins = {}
    for name in ("hypothesis", "hegel"):
        d = REPO / "upstream" / name
        pins[name] = {"commit": git(d, "rev-parse", "HEAD"), "describe": git(d, "describe", "--tags", "--always")}
    trees = {}
    wanted = [ARMS[arm]["tree"]] + (["hegel"] if ARMS[arm]["venv"] == "hegel" else [])
    for tree in wanted:
        d = REPO / "build" / tree
        stamp_file = REPO / "build" / (".stamp-" + tree)
        stamp = stamp_file.read_text().strip() if stamp_file.is_file() else None
        current = tree_hash(d)
        trees[tree] = {
            "head": git(d, "rev-parse", "HEAD"),
            "stamp": stamp,
            "tree_hash": current,
            # False: the tree holds edits that scripts/capture.sh has not put on the tape.
            "matches_stamp": (current == stamp) if current and stamp else None,
        }
    tape = REPO / "tape"
    return {
        "pins": pins,
        "build_trees": trees,
        "tape_hash": {
            "all": dir_hash(tape),
            "hypothesis": dir_hash(tape / "hypothesis"),
            "hegel": dir_hash(tape / "hegel"),
            "method": "sha256 over (relative path, NUL, sha256 of content) of every file, sorted by path",
        },
    }


def probe(python, cwd, env):
    try:
        done = subprocess.run(
            [str(python), "-c", PROBE],
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=300,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise HarnessError("could not start %s: %s" % (python, e))
    for line in done.stdout.splitlines():
        if line.startswith("PROBE_JSON:"):
            return json.loads(line[len("PROBE_JSON:") :])
    tail = "\n".join((done.stderr or done.stdout).strip().splitlines()[-15:])
    raise HarnessError(
        "%s cannot import hypothesis with this arm's environment (exit %s):\n%s"
        % (python, done.returncode, tail)
    )


def check_environment(arm, facts, tree_dir, workers):
    """Reasons this environment is not the arm's. An empty list: fine."""
    problems = []
    spec = ARMS[arm]
    src = (tree_dir / "hypothesis" / "src").resolve()
    imported = Path(facts["hypothesis_file"]).resolve()
    if src not in imported.parents:
        problems.append(
            "hypothesis is imported from %s, not from %s: the arm would test other code than its tree"
            % (imported, src)
        )
    has_bridge = facts["hegel_bridge"] is not None
    if spec["tree"] == "hypothesis-hegel" and not has_bridge:
        problems.append("the imported hypothesis has no hegel_runner module, so it is not the hegel tree")
    if spec["tree"] == "hypothesis-pristine" and has_bridge:
        problems.append("the imported hypothesis has a hegel_runner module, so it is not pristine")
    if spec["engine"] == "hegel" and facts["hegel_native"] is None:
        problems.append("hegel._native (the native binding) cannot be found in this environment")
    if facts["versions"]["pytest"] is None:
        problems.append("pytest is not installed")
    if workers > 0 and not facts["has_xdist"]:
        problems.append("pytest-xdist is not installed (needed for --workers %d; or pass --workers 0)" % workers)
    return problems


def child_environment(arm, venv_dir):
    env = dict(os.environ)
    env.pop(ENGINE_VAR, None)
    # Else the example database is outside the tree, where run_once cannot empty it.
    env.pop("HYPOTHESIS_STORAGE_DIRECTORY", None)
    if ARMS[arm]["engine"]:
        env[ENGINE_VAR] = ARMS[arm]["engine"]
    # As if the venv were activated: tests that start `python` by name get this one.
    env["VIRTUAL_ENV"] = str(venv_dir)
    env.pop("PYTHONHOME", None)
    env["PATH"] = str(venv_dir / "bin") + os.pathsep + env.get("PATH", "")
    inherited = env.get("PYTHONPATH")
    env["PYTHONPATH"] = str(PLUGIN_DIR) + (os.pathsep + inherited if inherited else "")
    return env


def env_flags(env):
    flags = {ENGINE_VAR: env.get(ENGINE_VAR)}
    for key in sorted(env):
        if key.startswith("HYPOTHESIS_") or key in RECORDED_ENV:
            flags[key] = env[key]
    return flags


# ------------------------------------------------------------- one pytest run


def process_start_ticks(pid):
    try:
        with open("/proc/%d/stat" % pid, encoding="utf-8", errors="replace") as f:
            return int(f.read().rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def same_process(pid, starttime):
    """Does `pid` still name the process that reported `starttime`?"""
    if starttime is not None:
        return process_start_ticks(pid) == starttime
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def read_inflight(events_dir):
    records = []
    for path in sorted(Path(events_dir).glob("inflight.*.json")):
        try:
            with open(path, encoding="utf-8") as f:
                record = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and isinstance(record.get("pid"), int):
            records.append(record)
    return records


def append_event(events_dir, event):
    with open(Path(events_dir) / "events.harness.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(event, sort_keys=True) + "\n")


class Watchdog:
    """Kills the process of any test that has been in flight for too long.

    Works from the plugin's inflight files and this process's own clock, so it
    also catches what pytest-timeout cannot: a test stuck in native code that
    never gives the interpreter back.
    """

    def __init__(self, events_dir, limit):
        self.events_dir = events_dir
        self.limit = limit  # seconds, or 0 for no limit
        self.seen = {}  # worker -> state of the test it is running
        self.kills = []

    def scan(self, now):
        for record in read_inflight(self.events_dir):
            worker = record.get("worker")
            if not record.get("nodeid"):
                self.seen.pop(worker, None)
                continue
            key = (record["pid"], record.get("seq"))
            state = self.seen.get(worker)
            if state is None or state["key"] != key:
                state = self.seen[worker] = {
                    "key": key,
                    "nodeid": record["nodeid"],
                    "first": now,
                    "over": False,
                }
            if state["over"]:
                continue
            if not same_process(record["pid"], record.get("starttime")):
                state["over"] = True
                continue
            elapsed = now - state["first"]
            if self.limit and elapsed > self.limit:
                state["over"] = True
                try:
                    os.kill(record["pid"], signal.SIGKILL)
                except OSError:
                    continue
                kill = {
                    "kind": "kill",
                    "worker": worker,
                    "nodeid": record["nodeid"],
                    "pid": record["pid"],
                    "elapsed": round(elapsed, 1),
                }
                append_event(self.events_dir, kill)
                self.kills.append(kill)
                log("killed %s (pid %d): %s in flight for %.0fs" % (worker, record["pid"], record["nodeid"], elapsed))

    def in_flight(self, now):
        return sorted(
            ((now - s["first"], w, s["nodeid"]) for w, s in self.seen.items() if not s["over"]),
            reverse=True,
        )


def kill_group(pgid, sig):
    try:
        os.killpg(pgid, sig)
    except OSError:
        pass


def no_core_files():
    # A test that dies on a signal would otherwise leave core.<pid> in the
    # build tree, where derive.sh and capture.sh take it for an edit.
    resource.setrlimit(resource.RLIMIT_CORE, (0, resource.getrlimit(resource.RLIMIT_CORE)[1]))


def run_once(cmd, cwd, env, workdir, per_test, kill_after, total_limit):
    """Run pytest once. Writes workdir/pytest.log and workdir/events/; returns
    how it ended. Never raises for anything pytest or the tests do."""
    workdir = Path(workdir)
    events_dir = workdir / "events"
    events_dir.mkdir(parents=True)
    env = dict(env)
    env["SUITE_OUTCOMES_DIR"] = str(events_dir)
    # The example database is .hypothesis/ in the working directory, which is
    # the build tree: left there, a failure found once is replayed by every
    # later run, and --runs K is not K independent runs. Pointing Hypothesis
    # somewhere else instead would fail the tests that check the default.
    shutil.rmtree(str(Path(cwd) / STORAGE_DIR), ignore_errors=True)
    log_path = workdir / "pytest.log"
    watchdog = Watchdog(events_dir, kill_after)
    started = utc_now()
    t0 = time.monotonic()
    wall_clock_hit = False
    interrupted = False
    with open(log_path, "wb") as logf:
        # Its own session: the whole process group can be killed, and a Ctrl-C
        # in the terminal reaches this script first.
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=logf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            preexec_fn=no_core_files,
        )
        next_progress = PROGRESS_EVERY
        try:
            while proc.poll() is None:
                time.sleep(POLL)
                now = time.monotonic()
                watchdog.scan(now)
                if total_limit and now - t0 > total_limit:
                    wall_clock_hit = True
                    log("wall-clock limit of %gs reached; stopping pytest" % total_limit)
                    break
                if now - t0 >= next_progress:
                    next_progress += PROGRESS_EVERY
                    flying = watchdog.in_flight(now)
                    longest = "; longest in flight: %s (%.0fs)" % (flying[0][2], flying[0][0]) if flying else ""
                    log("%.0fs elapsed%s" % (now - t0, longest))
        except KeyboardInterrupt:
            interrupted = True
            log("interrupted; stopping pytest")
        if proc.poll() is None:
            # Let pytest print what it has, then make sure nothing survives.
            try:
                proc.send_signal(signal.SIGINT)
                proc.wait(timeout=STOP_GRACE)
            except (OSError, subprocess.TimeoutExpired, KeyboardInterrupt):
                pass
        ended_real = time.time()
        kill_group(proc.pid, signal.SIGKILL)
        exit_code = proc.wait()
    ended = utc_now()

    # Tests still marked in flight: their process is gone, and unless xdist
    # already reported the death nobody has said what became of them.
    events = suitelib.read_events(events_dir)
    finished = {e.get("nodeid") for e in events if e.get("kind") == "test" and e.get("when") == "teardown"}
    reported = {e.get("nodeid") for e in events if e.get("kind") == "crash"}
    for record in read_inflight(events_dir):
        nodeid = record.get("nodeid")
        if not nodeid or nodeid in finished or nodeid in reported:
            continue
        elapsed = round(ended_real - float(record["t"]), 2) if record.get("t") is not None else None
        append_event(
            events_dir,
            {
                "kind": "crash",
                "source": "run.py",
                "worker": record.get("worker"),
                "nodeid": nodeid,
                "inflight_nodeid": nodeid,
                "elapsed": elapsed,
            },
        )

    aborted = wall_clock_hit or interrupted
    tests, info = suitelib.reduce_events(suitelib.read_events(events_dir), timeout_s=per_test, aborted=aborted)
    return {
        "tests": tests,
        "info": info,
        "summary": {
            "start": iso(started),
            "end": iso(ended),
            "duration_s": round(time.monotonic() - t0, 1),
            "pytest_exit_code": exit_code,
            "wall_clock_limit_hit": wall_clock_hit,
            "interrupted": interrupted,
            "watchdog_kills": watchdog.kills,
            "log": str(log_path),
        },
    }


def incomplete_reason(summary, tests):
    """Why this run is not a full measurement of the suite, or None."""
    if summary["interrupted"]:
        return "interrupted"
    if summary["wall_clock_limit_hit"]:
        return "the wall-clock limit was reached"
    code = summary["pytest_exit_code"]
    if code not in (0, 1):
        return "pytest exited with status %s (0 and 1 are the complete ones)" % code
    if not tests:
        return "no test was recorded"
    notrun = sum(1 for t in tests.values() if t["outcome"] == "notrun")
    if notrun:
        return "%d collected tests never produced a result" % notrun
    return None


# ----------------------------------------------------------------------- main


def clean_leaf(leaf):
    """Remove what an earlier run left in this leaf, and nothing else."""
    if not leaf.is_dir():
        return
    for child in leaf.iterdir():
        if child.name in ("outcomes.json", "meta.json", "pytest.log"):
            child.unlink()
        elif child.name == "events" or child.name.startswith("run-"):
            shutil.rmtree(str(child))


def main(argv=None):
    args, extra = parse_args(sys.argv[1:] if argv is None else argv)
    spec = ARMS[args.arm]
    tree_dir = REPO / "build" / spec["tree"]
    cwd = tree_dir / "hypothesis"
    venv_dir = REPO / ".venvs" / spec["venv"]
    python = venv_dir / "bin" / "python"
    if not (cwd / "tests").is_dir():
        raise HarnessError("%s has no tests/; derive the build trees first (scripts/derive.sh)" % cwd)
    suite, selection = resolve_suite(args.suite, cwd)

    if args.out:
        out_root = Path(args.out).resolve()
    else:
        run_id = args.run_id or os.environ.get("SUITES_RUN_ID") or utc_now().strftime("%Y%m%dT%H%M%SZ")
        out_root = suitelib.RESULTS_DIR / run_id
    leaf = out_root / args.arm / suite

    env = child_environment(args.arm, venv_dir)
    cmd = [str(python), "-m", "pytest"] + selection
    cmd += ["-p", PLUGIN_NAME, "-p", "no:cacheprovider", "--continue-on-collection-errors"]
    if spec["venv"] == "hegel":
        # hegeltest registers a pytest plugin of its own, which imports the
        # whole hegel package into every session, flag or no flag. Hypothesis
        # then mines constants from those modules (a development install is
        # "local" code to it), and derandomized tests generate other values
        # than in the pristine arm: the control would not be a control.
        cmd += ["-p", "no:hegel"]
    if args.workers > 0:
        cmd += ["-n", str(args.workers), "--max-worker-restart", str(args.max_worker_restarts)]
    timeout_args = []
    if args.timeout_per_test and not args.no_pytest_timeout:
        # "thread": on timeout pytest-timeout dumps every stack and exits the
        # process. The signal method raises inside the test instead, and
        # Hypothesis would take that for a failing example and shrink it.
        timeout_args = ["--timeout", "%g" % args.timeout_per_test, "--timeout-method", "thread"]

    if args.dry_run:
        print("arm:     %s" % args.arm)
        print("suite:   %s" % suite)
        print("cwd:     %s" % cwd)
        print("out:     %s" % leaf)
        print("env:     %s=%s PYTHONPATH=%s VIRTUAL_ENV=%s" % (ENGINE_VAR, env.get(ENGINE_VAR, "<unset>"), env["PYTHONPATH"], venv_dir))
        print("command: %s" % " ".join(shlex.quote(c) for c in cmd + extra))
        if timeout_args:
            print("         plus, if pytest-timeout is installed: %s" % " ".join(timeout_args))
        print("limits:  %gs per test, %gs per run, %d run(s)" % (args.timeout_per_test, args.timeout_total, args.runs))
        return 0

    if not python.is_file():
        raise HarnessError("%s does not exist; build the virtualenvs first" % python)
    facts = probe(python, cwd, env)
    problems = check_environment(args.arm, facts, tree_dir, args.workers)
    if problems:
        for problem in problems:
            log("environment: " + problem)
        if not args.no_env_check:
            raise HarnessError("the environment is not arm %r's; fix it, or pass --no-env-check" % args.arm)
    use_pytest_timeout = bool(timeout_args) and facts["has_pytest_timeout"]
    if use_pytest_timeout:
        cmd += timeout_args
    elif timeout_args:
        log("pytest-timeout is not installed: the per-test limit is enforced by killing the test's process")
    cmd += extra
    kill_after = 0.0
    if args.timeout_per_test:
        kill_after = args.timeout_per_test + (WATCHDOG_GRACE if use_pytest_timeout else 0.0)

    native = facts.get("hegel_native")
    meta = {
        "schema": suitelib.SCHEMA,
        "arm": args.arm,
        "suite": suite,
        "suite_argument": args.suite,
        "selection": selection,
        "command": cmd,
        "cwd": str(cwd),
        "python": str(python),
        "versions": facts["versions"],
        "hypothesis_file": facts["hypothesis_file"],
        "hegel_bridge_present": facts["hegel_bridge"] is not None,
        "hegel_native": {"file": native, "sha256": sha256_file(native)} if native and os.path.isfile(native) else None,
        "env_flags": env_flags(env),
        "environment_problems": problems,
        "workers": args.workers,
        "timeout_per_test": args.timeout_per_test,
        "pytest_timeout_used": use_pytest_timeout,
        "watchdog_kill_after": kill_after,
        "timeout_total": args.timeout_total,
        "runs_requested": args.runs,
        "host": {"node": platform.node(), "platform": platform.platform(), "cpu_count": os.cpu_count()},
    }
    meta.update(provenance(args.arm))

    leaf.mkdir(parents=True, exist_ok=True)
    clean_leaf(leaf)
    log("%s / %s -> %s" % (args.arm, suite, leaf))
    log("command: %s" % " ".join(shlex.quote(c) for c in cmd))

    started = utc_now()
    results = []
    for index in range(1, args.runs + 1):
        workdir = leaf if args.runs == 1 else leaf / ("run-%d" % index)
        if args.runs > 1:
            workdir.mkdir()
            log("run %d of %d" % (index, args.runs))
        result = run_once(cmd, cwd, env, workdir, args.timeout_per_test, kill_after, args.timeout_total)
        result["summary"]["totals"] = suitelib.totals(result["tests"])
        result["summary"]["incomplete_reason"] = incomplete_reason(result["summary"], result["tests"])
        result["summary"]["log"] = os.path.relpath(result["summary"]["log"], str(leaf))
        if args.runs > 1:
            suitelib.write_json(
                workdir / "outcomes.json",
                {"schema": suitelib.SCHEMA, "arm": args.arm, "suite": suite, "run": index,
                 "totals": result["summary"]["totals"], "tests": result["tests"]},
            )
        results.append(result)
        if result["summary"]["interrupted"]:
            break
    ended = utc_now()

    tests = results[0]["tests"] if len(results) == 1 else suitelib.merge_runs([r["tests"] for r in results])
    summaries = [r["summary"] for r in results]
    reasons = [s["incomplete_reason"] for s in summaries if s["incomplete_reason"]]
    if len(results) < args.runs:
        reasons.append("only %d of %d runs were made" % (len(results), args.runs))
    rootdirs = sorted({d for r in results for d in r["info"]["rootdirs"]})
    if rootdirs and rootdirs != [str(tree_dir)]:
        log("warning: pytest's rootdir was %s, expected %s; node ids may not line up with the other tree" % (rootdirs, tree_dir))
    meta.update(
        {
            "start": iso(started),
            "end": iso(ended),
            "duration_s": round((ended - started).total_seconds(), 1),
            # Of several runs: the first status that is not 0 or 1, else the largest.
            "pytest_exit_code": next(
                (s["pytest_exit_code"] for s in summaries if s["pytest_exit_code"] not in (0, 1)),
                max(s["pytest_exit_code"] for s in summaries),
            ),
            "pytest_rootdirs": rootdirs,
            "wall_clock_limit_hit": any(s["wall_clock_limit_hit"] for s in summaries),
            "interrupted": any(s["interrupted"] for s in summaries),
            "watchdog_kills": sum(len(s["watchdog_kills"]) for s in summaries),
            "complete": not reasons,
            "incomplete_reason": "; ".join(reasons) or None,
            "totals": suitelib.totals(tests),
            "runs": summaries,
        }
    )
    suitelib.write_json(
        leaf / "outcomes.json",
        {"schema": suitelib.SCHEMA, "arm": args.arm, "suite": suite, "totals": meta["totals"], "tests": tests},
    )
    suitelib.write_json(leaf / "meta.json", meta)

    log("totals: " + (", ".join("%d %s" % (n, k) for k, n in meta["totals"].items()) or "nothing recorded"))
    log("wrote %s" % (leaf / "outcomes.json"))
    if meta["interrupted"]:
        return 130
    if not meta["complete"]:
        log("INCOMPLETE: " + meta["incomplete_reason"])
        return 3
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except HarnessError as e:
        print("run.py: error: %s" % e, file=sys.stderr)
        sys.exit(2)
