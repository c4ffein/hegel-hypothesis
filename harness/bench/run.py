#!/usr/bin/env python3
"""Bench driver: run one arm of the comparison and write its results.

    python3 harness/bench/run.py --arm pristine --out results/<run-id>
    python3 harness/bench/run.py --arm hegel    --out results/<run-id>
    python3 harness/bench/report.py results/<run-id>/bench/pristine.jsonl \
                                    results/<run-id>/bench/hegel.jsonl

Standard library only; runs with any python3. It picks the venv and the
environment flags of the arm, starts `worker.py` once per case with that
venv's python, and writes

    <out>/bench/<arm>.jsonl        one record per (case, seed)
    <out>/bench/<arm>.meta.json    pins, machine, load average, settings
    <out>/bench/<arm>.stderr.log   whatever the workers printed

Exit codes: 0 every item produced a usable record; 1 the run finished but
some records are errors, timeouts or crashes; 2 usage error, missing venv,
or the venv failed its probe; 130 interrupted.
"""

import argparse
import concurrent.futures
import datetime
import json
import os
import platform
import queue
import signal
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import cases as registry  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(HERE))
WORKER = os.path.join(HERE, "worker.py")
BUILD_SCRIPT = "scripts/build-envs.sh"

# arm -> venv under .venvs/ and the engine flags. Every other HYPOTHESIS_*
# variable is removed from the worker's environment.
ARMS = {
    "pristine": {"venv": "pristine", "env": {}},
    "control": {"venv": "hegel", "env": {}},
    "hegel": {"venv": "hegel", "env": {"HYPOTHESIS_ENGINE": "hegel"}},
    "hegel-interactive": {
        "venv": "hegel",
        "env": {"HYPOTHESIS_ENGINE": "hegel", "HYPOTHESIS_HEGEL_BATCH": "0"},
    },
}

EXIT_OK = 0
EXIT_FAILURES = 1
EXIT_USAGE = 2
EXIT_INTERRUPTED = 130
WORKER_RESTART = 75

DEFAULT_SEEDS = 50
DEFAULT_REPEATS = 5
DEFAULT_MAX_EXAMPLES = 20000
DEFAULT_TIMEOUT = 600.0
DEFAULT_MAX_LOAD = 1.0
USABLE = ("found", "not_found", "unsatisfiable", "ok")


def log(message):
    print(message, file=sys.stderr, flush=True)


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------
# Meta: pins and machine
# --------------------------------------------------------------------------


def git(path, *args):
    try:
        done = subprocess.run(
            ["git", "-C", path, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def tree_pin(relative):
    path = os.path.join(ROOT, relative)
    if not os.path.isdir(path):
        return None
    commit = git(path, "rev-parse", "HEAD")
    if commit is None:
        return None
    status = git(path, "status", "--porcelain")
    return {
        "commit": commit,
        "describe": git(path, "describe", "--tags", "--always"),
        "dirty": None if status is None else bool(status),
    }


def collect_pins():
    """Commits of both submodules (the pins proper), of the repository, and
    of the derived build trees; plus the build stamps, read as opaque text."""
    pins = {
        "submodules": {
            "hypothesis": tree_pin("upstream/hypothesis"),
            "hegel": tree_pin("upstream/hegel"),
        },
        "repo": git(ROOT, "rev-parse", "HEAD"),
        "build": {
            name: tree_pin(os.path.join("build", name))
            for name in ("hypothesis-pristine", "hypothesis-hegel", "hegel")
        },
        "stamps": {},
    }
    build = os.path.join(ROOT, "build")
    try:
        names = sorted(n for n in os.listdir(build) if n.startswith(".stamp-"))
    except OSError:
        names = []
    for name in names:
        try:
            with open(os.path.join(build, name), encoding="utf-8", errors="replace") as f:
                pins["stamps"][name] = f.read().strip()[:200]
        except OSError:
            pins["stamps"][name] = None
    return pins


def short_pins(pins):
    """The part of the pins that is copied into every record."""

    def commit(pin):
        return None if pin is None else pin["commit"]

    return {
        "hypothesis": commit(pins["submodules"]["hypothesis"]),
        "hegel": commit(pins["submodules"]["hegel"]),
        "stamps": pins["stamps"],
    }


def cpu_model():
    try:
        with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.lower().startswith(("model name", "hardware", "cpu model")):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or platform.machine() or "unknown"


def machine_info():
    try:
        usable = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        usable = None
    return {
        "cpu": cpu_model(),
        "cores": os.cpu_count(),
        "cores_usable": usable,
        "hostname": platform.node(),
        "system": f"{platform.system()} {platform.release()}",
        "machine": platform.machine(),
    }


def loadavg():
    try:
        return [round(x, 2) for x in os.getloadavg()]
    except (AttributeError, OSError):
        return None


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# Running workers
# --------------------------------------------------------------------------


class Run:
    """Everything one arm's invocation shares between its case runners."""

    def __init__(self, arm, python, env, bench_dir, args, probe, pins, machine, run_id):
        self.arm = arm
        self.python = python
        self.env = env
        self.args = args
        self.probe = probe
        self.workdir = os.path.join(bench_dir, ".work", arm)
        self.jsonl_path = os.path.join(bench_dir, f"{arm}.jsonl")
        self.log_path = os.path.join(bench_dir, f"{arm}.stderr.log")
        self.stamp = {
            "id": run_id,
            "pins": short_pins(pins),
            "machine": {k: machine[k] for k in ("cpu", "cores", "hostname")},
            "jobs": args.jobs,
        }
        self.lock = threading.RLock()
        self.procs = set()
        self.counts = {}
        self.jsonl = None
        self.stopping = False

    def write(self, record, hunt_jobs):
        record["run"] = dict(self.stamp, concurrent=hunt_jobs)
        with self.lock:
            self.jsonl.write(json.dumps(record, sort_keys=True) + "\n")
            self.jsonl.flush()
            outcome = record.get("outcome", "error")
            self.counts[outcome] = self.counts.get(outcome, 0) + 1

    def kill_all(self):
        self.stopping = True
        with self.lock:
            procs = list(self.procs)
        for proc in procs:
            kill_group(proc)


def kill_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, AttributeError):
        try:
            proc.kill()
        except OSError:
            pass


def worker_command(run, case, seeds):
    a = run.args
    cmd = [
        run.python, "-B", WORKER,
        "--arm", run.arm,
        "--cases", case.id,
        "--out", "-", "--progress",
        "--workdir", run.workdir,
        "--repeats", str(a.repeats),
        "--max-examples", str(a.max_examples),
        "--timeout", str(a.timeout),
        "--constants", a.constants,
        "--gen-seed", str(a.gen_seed),
    ]  # fmt: skip
    if case.kind == registry.HUNT:
        cmd += ["--seeds", ",".join(str(s) for s in seeds)]
    if a.gen_examples:
        cmd += ["--gen-examples", str(a.gen_examples)]
    if a.explain:
        cmd.append("--explain")
    return cmd


def synthetic_record(run, case, seed, outcome, kind, message, stderr_tail):
    """A record for an item the worker could not report on itself."""
    record = {
        "type": "record",
        "synthetic": True,
        "kind": case.kind,
        "arm": run.arm,
        "case": case.id,
        "shape": case.shape,
        "tags": list(case.tags),
        "seed": seed,
        "outcome": outcome,
        "found": False,
        "error": {"type": kind, "message": message, "traceback": stderr_tail},
        "env": run.probe.get("env"),
        "versions": run.probe.get("versions"),
        "settings": {"constants": run.args.constants, "timeout": run.args.timeout},
    }
    if case.kind == registry.GEN:
        record["repeats"] = []
    return record


def read_tail(path, start, limit=3000):
    try:
        with open(path, "rb") as f:
            f.seek(max(start, os.path.getsize(path) - limit))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def run_case(run, case, seeds, hunt_jobs):
    """Run one case to completion, restarting the worker after a timeout or
    a crash until every seed has a record. Returns the seconds it took."""
    started = time.monotonic()
    pending = list(seeds)
    timeout = run.args.timeout
    hard_limit = None if not timeout or timeout <= 0 else timeout + max(30.0, 0.25 * timeout)

    while pending and not run.stopping:
        try:
            log_start = os.path.getsize(run.log_path)
        except OSError:
            log_start = 0
        with open(run.log_path, "ab") as logf:
            proc = subprocess.Popen(
                worker_command(run, case, pending),
                stdout=subprocess.PIPE,
                stderr=logf,
                stdin=subprocess.DEVNULL,
                env=run.env,
                cwd=run.workdir,
                start_new_session=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        with run.lock:
            run.procs.add(proc)
        lines = queue.Queue()

        def pump(stream=proc.stdout, sink=lines):
            for line in stream:
                sink.put(line)
            sink.put(None)

        threading.Thread(target=pump, daemon=True).start()

        in_flight = None
        progressed = False
        killed = False
        last_progress = time.monotonic()
        while True:
            try:
                line = lines.get(timeout=1.0)
            except queue.Empty:
                if hard_limit is not None and time.monotonic() - last_progress > hard_limit:
                    killed = True
                    kill_group(proc)
                    last_progress = time.monotonic()
                continue
            if line is None:
                break
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            last_progress = time.monotonic()
            if obj.get("type") == "begin":
                in_flight = obj.get("seed")
            elif obj.get("type") == "record":
                run.write(obj, hunt_jobs)
                progressed = True
                in_flight = None
                if obj.get("seed") in pending:
                    pending.remove(obj.get("seed"))
        code = proc.wait()
        with run.lock:
            run.procs.discard(proc)
        if not pending or run.stopping:
            break

        tail = read_tail(run.log_path, log_start)
        if code == WORKER_RESTART and progressed:
            continue  # the worker stopped itself after a timeout record
        if in_flight is not None and in_flight in pending:
            if killed:
                outcome, kind = "timeout", "HardTimeout"
                message = f"no progress for {hard_limit:.0f} s; the worker was killed"
            else:
                outcome, kind = "crash", "WorkerCrash"
                message = f"the worker died with exit code {code} during this item"
            run.write(synthetic_record(run, case, in_flight, outcome, kind, message, tail), hunt_jobs)
            pending.remove(in_flight)
            continue
        if progressed and code not in (0, WORKER_RESTART):
            continue  # died between items; try the rest in a fresh process
        # Nothing was in flight and nothing can be gained by restarting: the
        # worker failed to start, or said it was done without doing the work.
        if killed:
            kind, message = "HardTimeout", f"no progress for {hard_limit:.0f} s before the first item"
        elif code == 0:
            kind, message = "WorkerIncomplete", "the worker exited 0 without a record for this item"
        else:
            kind, message = "WorkerStartup", f"the worker exited with code {code} before running this item"
        for seed in pending:
            run.write(synthetic_record(run, case, seed, "error", kind, message, tail), hunt_jobs)
        pending = []
    return time.monotonic() - started


def probe_venv(python, env):
    """Ask the venv what it holds. Returns (probe dict, None) or (None, error)."""
    try:
        done = subprocess.run(
            [python, "-B", WORKER, "--probe"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            text=True,
            timeout=300,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"{type(e).__name__}: {e}"
    if done.returncode != 0:
        return None, (done.stderr or "").strip()[-2000:] or f"exit code {done.returncode}"
    for line in reversed(done.stdout.splitlines()):
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and "versions" in obj:
            return obj, None
    return None, "the probe printed no versions"


def worker_env(arm, storage):
    env = dict(os.environ)
    removed = []
    for name in list(env):
        if name.startswith("HYPOTHESIS_") or name in (
            "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "VIRTUAL_ENV",
        ):  # fmt: skip
            removed.append(name)
            del env[name]
    env.update(ARMS[arm]["env"])
    env["HYPOTHESIS_STORAGE_DIRECTORY"] = storage
    env["PYTHONHASHSEED"] = "0"
    return env, sorted(removed)


# --------------------------------------------------------------------------
# One arm
# --------------------------------------------------------------------------


def run_arm(arm, args, selected, seeds, run_id, out_dir):
    python = os.path.join(args.venv_root, ARMS[arm]["venv"], "bin", "python")
    bench_dir = os.path.join(out_dir, "bench")
    jsonl_path = os.path.join(bench_dir, f"{arm}.jsonl")
    meta_path = os.path.join(bench_dir, f"{arm}.meta.json")
    if os.path.exists(jsonl_path) and os.path.getsize(jsonl_path) and not args.overwrite:
        log(
            f"run.py: {jsonl_path} already has results. Use another --out, or "
            "--overwrite to replace them."
        )
        return EXIT_USAGE

    workdir = os.path.join(bench_dir, ".work", arm)
    os.makedirs(workdir, exist_ok=True)
    if args.constants == "visible" and {"test", "tests"} & set(
        os.path.realpath(workdir).split(os.sep)
    ):
        log(
            f"run.py: WARNING: {workdir} has a directory named test or tests in its "
            "path. Hypothesis does not mine constants from such paths, so "
            "--constants visible will have no effect; the report will flag it."
        )
    env, removed = worker_env(arm, os.path.join(workdir, "hypothesis-storage"))

    probe, problem = probe_venv(python, env)
    if probe is None:
        log(
            f"run.py: the {ARMS[arm]['venv']!r} virtualenv cannot run the worker "
            f"({python}):\n{problem}\nRebuild the environments with {BUILD_SCRIPT}."
        )
        return EXIT_USAGE

    pins = collect_pins()
    machine = machine_info()
    load_start = loadavg()
    load_high = bool(load_start and load_start[0] > args.max_load)
    if load_high:
        log(
            f"run.py: WARNING: the 1-minute load average is {load_start[0]} (limit "
            f"{args.max_load}). The machine is not idle; timings from this run are "
            "not to be trusted. Call counts are unaffected."
        )
    if args.jobs > 1:
        log(
            f"run.py: note: --jobs {args.jobs}: hunts run {args.jobs} at a time, so "
            "their seconds are not comparable with a --jobs 1 run. Generation "
            "cases still run one at a time, after the hunts."
        )

    hunts = [c for c in selected if c.kind == registry.HUNT]
    gens = [c for c in selected if c.kind == registry.GEN]
    meta = {
        "run_id": run_id,
        "arm": arm,
        "venv_python": python,
        "env_flags": ARMS[arm]["env"],
        "env_removed": removed,
        "argv": sys.argv[1:],
        "driver_python": platform.python_version(),
        "probe": probe,
        "pins": pins,
        "machine": machine,
        "started": utc_now(),
        "finished": None,
        "loadavg_start": load_start,
        "loadavg_end": None,
        "max_load": args.max_load,
        "load_warning": load_high,
        "load_warning_end": None,
        "jobs": args.jobs,
        "cases": [c.id for c in selected],
        "seeds": seeds,
        "settings": {
            "max_examples": args.max_examples,
            "repeats": args.repeats,
            "gen_examples": args.gen_examples,
            "gen_seed": args.gen_seed,
            "timeout": args.timeout,
            "constants": args.constants,
            "explain": args.explain,
        },
        "outcomes": {},
        "exit_code": None,
        "interrupted": False,
    }
    write_json(meta_path, meta)

    run = Run(arm, python, env, bench_dir, args, probe, pins, machine, run_id)
    open(run.log_path, "wb").close()
    v = probe["versions"]
    log(
        f"run.py: arm {arm}: hypothesis {v.get('hypothesis')}, hegeltest "
        f"{v.get('hegeltest')}, python {v.get('python')}; {len(hunts)} hunt case(s) "
        f"x {len(seeds)} seed(s), {len(gens)} generation case(s) x {args.repeats} repeat(s)"
    )

    interrupted = False
    with open(jsonl_path, "w", encoding="utf-8") as jsonl:
        run.jsonl = jsonl
        try:
            hunt_jobs = max(1, min(args.jobs, len(hunts) or 1))
            with concurrent.futures.ThreadPoolExecutor(max_workers=hunt_jobs) as pool:
                futures = {pool.submit(run_case, run, c, seeds, hunt_jobs): c for c in hunts}
                try:
                    for future in concurrent.futures.as_completed(futures):
                        log(f"run.py:   hunt {futures[future].id}: {future.result():.1f} s")
                except KeyboardInterrupt:
                    run.kill_all()
                    raise
            for case in gens:
                seconds = run_case(run, case, [args.gen_seed], 1)
                log(f"run.py:   gen  {case.id}: {seconds:.1f} s")
        except KeyboardInterrupt:
            interrupted = True
            run.kill_all()
            log("run.py: interrupted; the results so far are kept")

    load_end = loadavg()
    load_high_end = bool(load_end and load_end[0] > args.max_load + max(1, args.jobs))
    if load_high_end and not interrupted:
        log(
            f"run.py: WARNING: the 1-minute load average at the end is {load_end[0]}, "
            "more than this run accounts for. Something else was running."
        )
    bad = sum(n for outcome, n in run.counts.items() if outcome not in USABLE)
    code = EXIT_INTERRUPTED if interrupted else (EXIT_FAILURES if bad else EXIT_OK)
    meta.update(
        finished=utc_now(),
        loadavg_end=load_end,
        load_warning_end=load_high_end,
        outcomes=dict(sorted(run.counts.items())),
        exit_code=code,
        interrupted=interrupted,
    )
    write_json(meta_path, meta)
    summary = ", ".join(f"{n} {outcome}" for outcome, n in sorted(run.counts.items())) or "no records"
    log(f"run.py: arm {arm}: {summary}")
    print(jsonl_path, flush=True)
    return code


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------


def parse_args(argv):
    p = argparse.ArgumentParser(
        description="Run one arm of the Hypothesis-on-libhegel bench and write "
        "results/<run-id>/bench/<arm>.jsonl plus <arm>.meta.json.",
        epilog="Arms: pristine (pristine venv), control (hegel venv, engine flag "
        "unset), hegel (HYPOTHESIS_ENGINE=hegel), hegel-interactive (the same "
        "plus HYPOTHESIS_HEGEL_BATCH=0). Exit codes: 0 all records usable, 1 some "
        "errors/timeouts/crashes, 2 usage or missing venv, 130 interrupted.",
    )
    p.add_argument("--arm", help="arm to run, or several separated by commas (run in that order)")
    p.add_argument("--cases", action="append", help="case ids, comma-separated; repeatable (default: all)")
    p.add_argument("--kind", choices=["hunt", "gen", "all"], default="all")
    seeds = p.add_mutually_exclusive_group()
    seeds.add_argument("--seeds", type=int, default=None, metavar="N",
                       help=f"hunt seeds 0..N-1 (default: {DEFAULT_SEEDS})")
    seeds.add_argument("--seed-list", default=None, metavar="S,S,...", help="explicit hunt seeds")
    p.add_argument("--repeats", type=int, default=DEFAULT_REPEATS, metavar="K",
                   help=f"timed runs per generation case (default: {DEFAULT_REPEATS})")
    p.add_argument("--max-examples", type=int, default=DEFAULT_MAX_EXAMPLES, metavar="M",
                   help=f"example budget of one hunt (default: {DEFAULT_MAX_EXAMPLES})")
    p.add_argument("--gen-examples", type=int, default=None, metavar="N",
                   help="override the examples per generation run (default: per case, 300 or 2000)")
    p.add_argument("--gen-seed", type=int, default=0, help="seed of generation runs (default: 0)")
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, metavar="SEC",
                   help=f"limit per hunt seed and per generation run (default: {DEFAULT_TIMEOUT:.0f})")
    p.add_argument("--constants", choices=["visible", "hidden"], default="visible",
                   help="whether the Python engine's constant miner sees each case's declared "
                   "constants (default: visible); see README")
    p.add_argument("--explain", action="store_true",
                   help="hunts: keep Hypothesis's explain phase (default: generate, target, shrink)")
    p.add_argument("--out", default=None, metavar="DIR",
                   help="run directory (default: results/<run-id>); files go to DIR/bench/")
    p.add_argument("--run-id", default=None, help="default: UTC timestamp, or the name of --out")
    p.add_argument("--jobs", type=int, default=1, metavar="J",
                   help="hunt cases to run at once (default: 1, for honest timings)")
    p.add_argument("--max-load", type=float, default=DEFAULT_MAX_LOAD,
                   help=f"warn when the 1-minute load average at start is above this (default: {DEFAULT_MAX_LOAD})")
    p.add_argument("--venv-root", default=os.path.join(ROOT, ".venvs"), help="default: <repo>/.venvs")
    p.add_argument("--overwrite", action="store_true", help="replace an existing <arm>.jsonl")
    p.add_argument("--list", action="store_true", help="list the cases and exit")
    args = p.parse_args(argv)

    if args.list:
        return args
    if not args.arm:
        p.error("--arm is required (one of: " + ", ".join(ARMS) + ")")
    args.arms = [a for a in args.arm.split(",") if a]
    unknown = [a for a in args.arms if a not in ARMS]
    if unknown or not args.arms:
        p.error(f"unknown arm {', '.join(unknown) or args.arm!r}; choose from: " + ", ".join(ARMS))
    if len(set(args.arms)) != len(args.arms):
        p.error("an arm is listed twice")
    if args.seed_list is not None:
        try:
            args.seed_values = [int(s) for s in args.seed_list.split(",") if s.strip() != ""]
        except ValueError:
            p.error("--seed-list takes comma-separated integers")
        if len(set(args.seed_values)) != len(args.seed_values) or not args.seed_values:
            p.error("--seed-list needs at least one seed and no repeats")
    else:
        n = DEFAULT_SEEDS if args.seeds is None else args.seeds
        if n < 1:
            p.error("--seeds must be at least 1")
        args.seed_values = list(range(n))
    for name in ("repeats", "max_examples", "jobs"):
        if getattr(args, name) < 1:
            p.error(f"--{name.replace('_', '-')} must be at least 1")
    return args


def main(argv=None):
    args = parse_args(argv)
    if args.list:
        for case in registry.ALL_CASES:
            print(f"{case.id:20s} {case.kind:5s} {','.join(case.tags):26s} {case.description}")
        return EXIT_OK
    try:
        selected = registry.select(registry.parse_ids(args.cases), args.kind)
    except ValueError as e:
        log(f"run.py: {e}")
        return EXIT_USAGE
    if not selected:
        log("run.py: no case matches --cases and --kind")
        return EXIT_USAGE

    if args.out:
        out_dir = os.path.abspath(args.out)
        run_id = args.run_id or os.path.basename(out_dir.rstrip(os.sep))
    else:
        run_id = args.run_id or datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out_dir = os.path.join(ROOT, "results", run_id)

    missing = [
        arm
        for arm in args.arms
        if not os.path.exists(os.path.join(args.venv_root, ARMS[arm]["venv"], "bin", "python"))
    ]
    if missing:
        for arm in missing:
            python = os.path.join(args.venv_root, ARMS[arm]["venv"], "bin", "python")
            log(
                f"run.py: arm {arm!r} needs the {ARMS[arm]['venv']!r} virtualenv, and "
                f"{python} does not exist. Build the environments with {BUILD_SCRIPT}."
            )
        return EXIT_USAGE

    worst = EXIT_OK
    for arm in args.arms:
        code = run_arm(arm, args, selected, args.seed_values, run_id, out_dir)
        if code in (EXIT_USAGE, EXIT_INTERRUPTED):
            return code
        worst = max(worst, code)
    return worst


if __name__ == "__main__":
    sys.exit(main())
