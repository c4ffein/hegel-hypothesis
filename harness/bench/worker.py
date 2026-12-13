#!/usr/bin/env python3
"""Bench worker: runs cases inside one virtualenv and writes JSON lines.

Run by `run.py` with the venv's python; it can also be run by hand:

    .venvs/hegel/bin/python harness/bench/worker.py --arm control \
        --cases mid-band --seeds 0,1,2 --out /tmp/x.jsonl

Imports only `hypothesis` and the standard library. The worker does not pick
the engine: the environment does (HYPOTHESIS_ENGINE, HYPOTHESIS_HEGEL_BATCH).
`--arm` is a label copied into every record, next to the flags actually seen.

One record per (case, seed). An unexpected exception becomes a record with
outcome "error". An item that passes its time limit becomes a record with
outcome "timeout", after which the worker stops with exit code 75 so that the
driver restarts it in a fresh process for the remaining seeds (the state of a
process interrupted in the middle of a run is not trusted).

Exit codes: 0 every item has a record; 75 stopped after a timeout record;
2 usage error; anything else is a crash.
"""

import argparse
import gc
import hashlib
import importlib.util
import json
import os
import platform
import re
import signal
import sys
import tempfile
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import cases as registry  # noqa: E402

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_RESTART = 75

REPR_LIMIT = 200
WARMUP_EXAMPLES = 20
ENV_FLAGS = ("HYPOTHESIS_ENGINE", "HYPOTHESIS_HEGEL_BATCH")
MS = 1000.0


class BugFound(Exception):
    """Raised by a hunt's test body. A private type, so that an assertion
    failing inside an engine is never mistaken for the planted bug."""


class ItemTimeout(BaseException):
    """Raised from the alarm handler. Not an Exception, so Hypothesis treats
    it like an interrupt instead of a test failure to shrink."""


class Timer:
    """A per-item time limit on SIGALRM. It can only interrupt Python code:
    a hang inside native code needs the driver's hard limit."""

    def __init__(self):
        self.available = hasattr(signal, "setitimer") and hasattr(signal, "SIGALRM")
        self.fired = False
        if self.available:
            signal.signal(signal.SIGALRM, self._on_alarm)

    def _on_alarm(self, signum, frame):
        self.fired = True
        raise ItemTimeout()

    def start(self, seconds):
        self.fired = False
        if self.available and seconds and seconds > 0:
            signal.setitimer(signal.ITIMER_REAL, seconds)

    def stop(self):
        if self.available:
            signal.setitimer(signal.ITIMER_REAL, 0)


class Emitter:
    """Records go to --out (a file, appended, or "-" for the protocol
    stream); progress events go to the protocol stream when asked for. The
    protocol stream is the process's original stdout; everything else that
    prints to stdout is sent to stderr so it cannot corrupt the stream."""

    def __init__(self, out, progress):
        sys.stdout.flush()
        self.stream = os.fdopen(os.dup(1), "w", buffering=1, encoding="utf-8")
        os.dup2(2, 1)
        sys.stdout = sys.stderr
        self.progress = progress
        self.file = None
        if out != "-":
            self.file = open(out, "a", buffering=1, encoding="utf-8")

    def _write(self, stream, obj):
        stream.write(json.dumps(obj, sort_keys=True, default=repr) + "\n")
        stream.flush()

    def record(self, obj):
        self._write(self.file or self.stream, obj)

    def event(self, obj):
        if self.progress:
            self._write(self.stream, obj)


def describe_error(exc):
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    return {
        "type": type(exc).__name__,
        "message": str(exc)[:2000],
        "traceback": tb[-4000:],
    }


def safe_repr(value):
    try:
        text = repr(value)
    except Exception as e:
        text = f"<repr failed: {type(e).__name__}>"
    if len(text) > REPR_LIMIT:
        text = text[:REPR_LIMIT] + f"... ({len(text)} chars)"
    return text


def file_digest(*paths):
    h = hashlib.sha256()
    for path in paths:
        with open(path, "rb") as f:
            h.update(f.read())
    return h.hexdigest()[:16]


def native_file(module_name):
    """Path and size of an extension module that is already loaded."""
    module = sys.modules.get(module_name)
    path = getattr(module, "__file__", None)
    if not path:
        return None
    try:
        return {"path": path, "bytes": os.path.getsize(path)}
    except OSError:
        return {"path": path, "bytes": None}


def versions(H):
    """Versions in effect. Never imports the hegel binding itself: under the
    control arm it must stay unloaded, and `engine_loaded` reports that."""
    from importlib import metadata

    out = {
        "python": platform.python_version(),
        "implementation": platform.python_implementation(),
        "hypothesis": getattr(H, "__version__", None),
        "hypothesis_path": os.path.dirname(getattr(H, "__file__", "") or ""),
        "hegeltest": None,
        "libhegel": None,
        "native": {},
    }
    try:
        out["hegeltest"] = metadata.version("hegeltest")
    except Exception:
        pass
    binding = sys.modules.get("hegel._native")
    if binding is not None:
        try:
            out["libhegel"] = str(binding.version())
        except Exception:
            pass
    for name in ("hypothesis._native", "hegel._native"):
        info = native_file(name)
        if info is not None:
            out["native"][name] = info
    return out


def env_flags():
    flags = {name: os.environ.get(name) for name in ENV_FLAGS}
    for name in sorted(os.environ):
        if name.startswith("HYPOTHESIS_") and name not in flags:
            flags[name] = os.environ[name]
    return flags


# --------------------------------------------------------------------------
# Constant mining (see the module docstring of cases.py)
# --------------------------------------------------------------------------


def hide_from_constant_mining():
    """The Python engine reads literals out of the source of every local
    module with a `__file__`. Neither the registry nor this worker is code
    under test, so both are taken out of its view. Must run before the first
    test case."""
    for module in (registry, sys.modules.get("__main__"), sys.modules.get(__name__)):
        if module is not None:
            try:
                module.__file__ = None
            except Exception:
                pass


def expose_constants(case, workdir):
    """Put the case's declared constants where the Python engine's miner
    finds them: a generated local module that holds nothing else."""
    name = "benchconst_" + re.sub(r"\W", "_", case.id)
    path = os.path.join(workdir, name + ".py")
    with open(path, "w", encoding="utf-8") as f:
        f.write("# Generated by harness/bench/worker.py: the literals a real\n")
        f.write(f"# implementation of case {case.id} would contain.\n")
        f.write(f"CONSTANTS = {tuple(case.constants)!r}\n")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sys.modules[name] = module


def mined_constants(declared):
    """What the Python engine's miner sees right now, through a private
    Hypothesis function; None when that function is not there. Used only to
    verify the harness, never to change behaviour."""
    try:
        from hypothesis.internal.conjecture import providers

        pool = providers._get_local_constants()
        return {
            "pool_size": len(pool),
            "declared_mined": all(c in pool for c in declared),
        }
    except Exception:
        return None


def prepare_constants(case, mode, workdir):
    declared = list(case.constants) if case.kind == registry.HUNT else []
    info = {"mode": mode, "declared": declared, "pool_size": None, "declared_mined": None}
    if mode == "visible" and declared:
        expose_constants(case, workdir)
    seen = mined_constants(declared if mode == "visible" else [])
    if seen is not None:
        info.update(seen)
    return info


# --------------------------------------------------------------------------
# Running one item
# --------------------------------------------------------------------------


def hunt_phases(H, explain):
    """Generate, target and shrink by default. The explain phase is left out
    because only the Python engine has one: it adds test calls after the
    shrink and switches on branch tracing, neither of which the libhegel
    runner does. `--explain` restores Hypothesis's default phases."""
    if explain:
        return list(H.Phase)
    return [H.Phase.generate, H.Phase.target, H.Phase.shrink]


def run_hunt(H, case, strategy, seed, opts, timer):
    calls = 0
    failing = 0
    first = None
    t_first = None
    last = []
    t0 = 0.0
    bug = case.bug
    precondition = case.assume
    assume = H.assume
    perf = time.perf_counter
    phases = hunt_phases(H, opts.explain)

    def body(x):
        nonlocal calls, failing, first, t_first
        calls += 1
        if precondition is not None:
            assume(precondition(x))
        if bug(x):
            if first is None:
                first = calls
                t_first = perf() - t0
            failing += 1
            last[:] = [x]
            raise BugFound()

    test = H.given(strategy)(body)
    test = H.settings(
        database=None,
        max_examples=opts.max_examples,
        deadline=None,
        phases=phases,
        suppress_health_check=list(H.HealthCheck),
        report_multiple_bugs=False,
    )(test)
    test = H.seed(seed)(test)

    outcome = "not_found"
    error = None
    t0 = perf()
    try:
        timer.start(opts.timeout)
        try:
            test()
        finally:
            timer.stop()
    except BugFound:
        outcome = "found"
    except ItemTimeout:
        outcome = "timeout"
    except Exception as e:
        if timer.fired:
            outcome = "timeout"
        elif isinstance(e, H.errors.Unsatisfiable):
            outcome = "unsatisfiable"
        else:
            outcome = "error"
            error = describe_error(e)
    total = perf() - t0

    if outcome == "not_found" and first is not None:
        outcome = "error"
        error = {
            "type": "LostFailure",
            "message": f"the bug predicate fired at call {first} but the run reported no failure",
            "traceback": "",
        }
    if outcome == "timeout":
        error = {
            "type": "ItemTimeout",
            "message": f"no result within {opts.timeout} s (limit raised inside the worker)",
            "traceback": "",
        }

    minimal = None
    final_repr = None
    if last:
        final_repr = safe_repr(last[0])
        if outcome == "found":
            try:
                minimal = bool(case.minimal(last[0]))
            except Exception as e:
                minimal = False
                final_repr += f" [minimal predicate raised {type(e).__name__}]"

    return {
        "outcome": outcome,
        "found": outcome == "found",
        "found_at": first,
        "calls": calls,
        "failing_calls": failing,
        "shrink_calls": None if first is None else calls - first,
        "find_seconds": t_first,
        "shrink_seconds": None if t_first is None else total - t_first,
        "total_seconds": total,
        "minimal": minimal,
        "final_repr": final_repr,
        "error": error,
        "settings": {
            "max_examples": opts.max_examples,
            "phases": [p.name for p in phases],
            "timeout": opts.timeout,
        },
    }


def gen_once(H, case, strategy, seed, examples):
    """One timed generation run. The same seed every time, so repeats
    generate the same examples and their spread is timing noise only."""
    calls = 0
    total_size = 0
    size = case.size

    if size is None:

        def body(x):
            nonlocal calls
            calls += 1

    else:

        def body(x):
            nonlocal calls, total_size
            calls += 1
            total_size += size(x)

    test = H.given(strategy)(body)
    test = H.settings(
        database=None,
        max_examples=examples,
        deadline=None,
        phases=[H.Phase.generate],
        suppress_health_check=list(H.HealthCheck),
    )(test)
    test = H.seed(seed)(test)

    gc.collect()
    cpu0 = time.process_time()
    t0 = time.perf_counter()
    test()
    seconds = time.perf_counter() - t0
    cpu = time.process_time() - cpu0
    return {
        "calls": calls,
        "seconds": seconds,
        "cpu_seconds": cpu,
        "ms_per_example": (MS * seconds / calls) if calls else None,
        "avg_size": (total_size / calls) if (size is not None and calls) else None,
    }


def run_gen(H, case, strategy, seed, opts, timer, emit):
    examples = opts.gen_examples or case.examples
    repeats = []
    warmup = None
    outcome = "ok"
    error = None
    stage = "warmup"
    try:
        emit.event({"type": "begin", "case": case.id, "seed": seed, "repeat": "warmup"})
        timer.start(opts.timeout)
        try:
            warmup = gen_once(H, case, strategy, seed, min(WARMUP_EXAMPLES, examples))
        finally:
            timer.stop()
        for index in range(opts.repeats):
            stage = f"repeat {index}"
            emit.event({"type": "begin", "case": case.id, "seed": seed, "repeat": index})
            timer.start(opts.timeout)
            try:
                result = gen_once(H, case, strategy, seed, examples)
            finally:
                timer.stop()
            result["repeat"] = index
            repeats.append(result)
            if not result["calls"]:
                raise RuntimeError("the test body was never called")
    except ItemTimeout:
        outcome = "timeout"
    except Exception as e:
        if timer.fired:
            outcome = "timeout"
        else:
            outcome = "error"
            error = describe_error(e)
            error["message"] = f"during {stage}: {error['message']}"
    if outcome == "timeout":
        error = {
            "type": "ItemTimeout",
            "message": f"{stage}: no result within {opts.timeout} s",
            "traceback": "",
        }
    return {
        "outcome": outcome,
        "examples": examples,
        "repeats": repeats,
        "warmup": warmup,
        "error": error,
        "settings": {
            "examples": examples,
            "repeats": opts.repeats,
            "phases": ["generate"],
            "timeout": opts.timeout,
        },
    }


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------


def parse_args(argv):
    p = argparse.ArgumentParser(
        description="Run bench cases inside one virtualenv and write JSON lines "
        "(one record per case and seed). Normally started by run.py."
    )
    p.add_argument("--arm", default="unlabelled", help="label copied into every record")
    p.add_argument("--cases", action="append", help="case ids, comma-separated; repeatable")
    p.add_argument("--kind", choices=["hunt", "gen", "all"], default="all")
    p.add_argument("--seeds", default="0", help="hunt seeds, comma-separated (default: 0)")
    p.add_argument("--gen-seed", type=int, default=0, help="seed of generation runs (default: 0)")
    p.add_argument("--repeats", type=int, default=5, help="timed runs per generation case")
    p.add_argument("--max-examples", type=int, default=20000, help="example budget of a hunt")
    p.add_argument("--gen-examples", type=int, default=None, help="override examples per generation run")
    p.add_argument("--timeout", type=float, default=600.0, help="seconds per hunt seed and per generation run; 0 for none")
    p.add_argument("--constants", choices=["visible", "hidden"], default="visible",
                   help="whether the Python engine's constant miner sees each case's declared constants")
    p.add_argument("--explain", action="store_true", help="hunts: use Hypothesis's default phases, explain included")
    p.add_argument("--out", default="-", help="file to append records to, or - for stdout (default)")
    p.add_argument("--progress", action="store_true", help="also write begin events to stdout (for run.py)")
    p.add_argument("--workdir", default=None, help="scratch directory for generated files")
    p.add_argument("--probe", action="store_true", help="print versions as JSON and exit")
    args = p.parse_args(argv)
    try:
        args.seed_list = [int(s) for s in args.seeds.split(",") if s.strip() != ""]
    except ValueError:
        p.error("--seeds takes comma-separated integers")
    if args.repeats < 1:
        p.error("--repeats must be at least 1")
    return args


def main(argv=None):
    args = parse_args(argv)
    try:
        selected = registry.select(registry.parse_ids(args.cases), args.kind)
    except ValueError as e:
        print(f"worker.py: {e}", file=sys.stderr)
        return EXIT_USAGE

    import hypothesis as H
    import hypothesis.errors  # noqa: F401  (H.errors)
    import hypothesis.strategies as st

    if args.probe:
        print(json.dumps({"versions": versions(H), "env": env_flags()}, sort_keys=True))
        return EXIT_OK

    digest = file_digest(os.path.join(HERE, "cases.py"), os.path.join(HERE, "worker.py"))
    hide_from_constant_mining()
    workdir = args.workdir or tempfile.mkdtemp(prefix="bench-worker-")
    os.makedirs(workdir, exist_ok=True)
    emit = Emitter(args.out, args.progress)
    timer = Timer()
    flags = env_flags()
    nth = 0

    for case in selected:
        base = {
            "type": "record",
            "kind": case.kind,
            "arm": args.arm,
            "case": case.id,
            "shape": case.shape,
            "tags": list(case.tags),
            "env": flags,
            "harness_digest": digest,
            "pid": os.getpid(),
            "soft_timeout": timer.available,
        }
        setup_error = None
        strategy = None
        constants = None
        try:
            constants = prepare_constants(case, args.constants, workdir)
            strategy = case.strategy(st)
        except Exception as e:
            setup_error = describe_error(e)

        seeds = args.seed_list if case.kind == registry.HUNT else [args.gen_seed]
        for seed in seeds:
            record = dict(base, seed=seed, nth_in_process=nth, constants=constants)
            nth += 1
            if case.kind == registry.HUNT:
                emit.event({"type": "begin", "case": case.id, "seed": seed, "repeat": None})
            if setup_error is not None:
                record.update(outcome="error", found=False, error=setup_error)
            elif case.kind == registry.HUNT:
                record.update(run_hunt(H, case, strategy, seed, args, timer))
            else:
                record.update(run_gen(H, case, strategy, seed, args, timer, emit))
            record["settings"] = dict(record.get("settings") or {}, constants=args.constants)
            record["versions"] = versions(H)
            record["engine_loaded"] = "hegel._native" in sys.modules
            emit.record(record)
            if record["outcome"] == "timeout":
                print(
                    f"worker.py: {case.id} seed {seed} timed out; stopping so the "
                    "remaining items run in a fresh process",
                    file=sys.stderr,
                )
                return EXIT_RESTART
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
