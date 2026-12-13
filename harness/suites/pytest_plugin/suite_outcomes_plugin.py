"""pytest plugin of the suite-comparison harness: records what every test did.

Loaded by harness/suites/run.py as ``-p suite_outcomes_plugin`` with this
directory on PYTHONPATH. It does nothing unless SUITE_OUTCOMES_DIR names a
directory, so the nested pytest runs that Hypothesis's own tests start are
never affected (they do not get the ``-p`` either).

Every process that sees a report first-hand appends it, one JSON object per
line, to ``events.<worker>.jsonl`` in that directory:

  - an xdist worker (``gw0``, ...) or a plain pytest process (``main``)
    writes its session facts, the node ids it collected, failed and skipped
    collection reports, and each setup/call/teardown report;
  - the xdist controller (``controller``) writes only the reports xdist makes
    up itself when a worker dies ("worker 'gw0' crashed while running ...").

While a test runs, ``inflight.<worker>.json`` names it together with the pid
of the process running it. run.py reads those files to kill a process whose
test has been running too long; the controller reads them to say how long a
test had been running when its worker died.

run.py turns the events into outcomes.json (suitelib.reduce_events). Nothing
here imports pytest, so the functions can be exercised without it. Under
Hypothesis's test configuration every warning is an error, hence no file is
ever left open.
"""

import json
import os
import time

# Bound at import: Hypothesis's conftest replaces time.time and friends with a
# fake clock for the duration of each test.
_now = time.time

SIGNATURE_LIMIT = 300
_PHASES = ("setup", "call", "teardown")


class _State:
    out_dir = None  # str, or None when the plugin is switched off
    worker = "main"  # "gwN" on an xdist worker, "controller", or "main"
    seq = 0


def _first_line(text):
    for line in str(text).splitlines():
        line = line.strip()
        if line:
            return line[:SIGNATURE_LIMIT]
    return ""


def signature_of(report):
    """Exception type and first line of the message, or the skip/xfail reason."""
    longrepr = getattr(report, "longrepr", None)
    wasxfail = getattr(report, "wasxfail", None)
    if longrepr is None:
        return _first_line(wasxfail) if wasxfail else ""
    # A skip: (path, line number, "Skipped: reason").
    if isinstance(longrepr, tuple) and len(longrepr) == 3:
        if wasxfail:
            return _first_line(wasxfail)
        return _first_line(longrepr[2])
    crash = getattr(longrepr, "reprcrash", None)
    message = getattr(crash, "message", None)
    if message:
        return _first_line(message)
    if wasxfail:
        return _first_line(wasxfail)
    text = str(longrepr)
    if text.lstrip().startswith("Traceback (most recent call last)"):
        # No crash entry to ask: the exception is the last unindented line.
        for line in reversed(text.splitlines()):
            if line.strip() and line[0] not in " \t|+":
                return _first_line(line)
    return _first_line(text)


def report_event(report, worker):
    event = {
        "kind": "test",
        "worker": worker,
        "nodeid": report.nodeid,
        "when": report.when,
        "outcome": report.outcome,
        "wasxfail": hasattr(report, "wasxfail"),
        "duration": round(float(getattr(report, "duration", 0.0) or 0.0), 4),
    }
    if report.outcome != "passed" or event["wasxfail"]:
        event["signature"] = signature_of(report)
    return event


def collect_event(report, worker):
    return {
        "kind": "collect",
        "worker": worker,
        "nodeid": report.nodeid or "(session)",
        "outcome": report.outcome,
        "signature": signature_of(report),
    }


def _append(event):
    path = os.path.join(_State.out_dir, "events.%s.jsonl" % _State.worker)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(event, sort_keys=True) + "\n")


def _process_start_ticks(pid="self"):
    # Field 22 of /proc/<pid>/stat: lets run.py check that a pid still names
    # the process that wrote it before killing anything.
    try:
        with open("/proc/%s/stat" % pid, encoding="utf-8", errors="replace") as f:
            return int(f.read().rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def _inflight_path(worker):
    return os.path.join(_State.out_dir, "inflight.%s.json" % worker)


def _set_inflight(nodeid):
    _State.seq += 1
    record = {
        "worker": _State.worker,
        "pid": os.getpid(),
        "starttime": _process_start_ticks(),
        "seq": _State.seq,
        "nodeid": nodeid,
        "t": _now(),
    }
    path = _inflight_path(_State.worker)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(record, f)
    os.replace(tmp, path)


def _is_xdist_controller(config):
    return bool(getattr(config.option, "numprocesses", None)) or (
        getattr(config.option, "dist", "no") != "no"
    )


def pytest_configure(config):
    out_dir = os.environ.get("SUITE_OUTCOMES_DIR")
    if not out_dir:
        return
    os.makedirs(out_dir, exist_ok=True)
    _State.out_dir = out_dir
    workerinput = getattr(config, "workerinput", None)
    if workerinput is not None:
        _State.worker = workerinput["workerid"]
    elif _is_xdist_controller(config):
        _State.worker = "controller"
    else:
        _State.worker = "main"
    _append(
        {
            "kind": "session",
            "worker": _State.worker,
            "pid": os.getpid(),
            "rootdir": str(config.rootpath),
            "inifile": str(config.inipath) if config.inipath else None,
            "t": _now(),
        }
    )


def pytest_collection_finish(session):
    if _State.out_dir is None or _State.worker == "controller":
        return
    _append(
        {
            "kind": "collected",
            "worker": _State.worker,
            "nodeids": [item.nodeid for item in session.items],
        }
    )


def pytest_collectreport(report):
    # The controller sees the workers' copies of these; each worker has
    # already written its own.
    if _State.out_dir is None or _State.worker == "controller":
        return
    if report.outcome != "passed":
        _append(collect_event(report, _State.worker))


def pytest_runtest_logstart(nodeid, location):
    if _State.out_dir is None or _State.worker == "controller":
        return
    _set_inflight(nodeid)


def pytest_runtest_logfinish(nodeid, location):
    if _State.out_dir is None or _State.worker == "controller":
        return
    _set_inflight(None)


def _crash_event(report):
    """The controller's record of a test whose worker died under it."""
    node = getattr(report, "node", None)
    worker = getattr(getattr(node, "gateway", None), "id", None)
    event = {
        "kind": "crash",
        "worker": worker,
        "nodeid": report.nodeid,
        "signature": _first_line(report.longrepr),
        "inflight_nodeid": None,
        "elapsed": None,
        "t": _now(),
    }
    if worker:
        path = _inflight_path(worker)
        try:
            with open(path, encoding="utf-8") as f:
                inflight = json.load(f)
            event["inflight_nodeid"] = inflight.get("nodeid")
            if inflight.get("nodeid") and inflight.get("t") is not None:
                event["elapsed"] = round(event["t"] - float(inflight["t"]), 2)
            os.remove(path)
        except (OSError, ValueError):
            pass
    return event


def pytest_runtest_logreport(report):
    if _State.out_dir is None:
        return
    if _State.worker == "controller":
        # Reports forwarded from workers were written by the workers. What is
        # left is what xdist invents for a crashed worker (when == "???").
        if report.when not in _PHASES:
            _append(_crash_event(report))
        return
    _append(report_event(report, _State.worker))
