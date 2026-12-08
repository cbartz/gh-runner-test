#!/usr/bin/env python3
"""Round 4: the scale set routing experiment with GARM managing scale set X.

X is a GARM scale set; Y is a bare listener (the round 1-3 driver) sharing X's
label, advertising enough capacity never to saturate. A job held by X shows up
as a ~300 s gap between dispatch and its first assignment on Y.

Phases:
  A  X disabled in GARM (what PR #494 does).
  B  X enabled with max_runners=0, min_idle_runners=0 (the counts-to-zero fix).
  C  Y stopped; jobs that only X can take are dispatched while X is at 0, then
     X's max_runners is raised to see whether the backlog reaches it.
"""
import datetime
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

E = Path(__file__).resolve().parent
RUN = E / "run"
EPOCH = (RUN / "epoch").read_text().strip()
PREFIX = f"grt4-{EPOCH}-"
REPO = "cbartz/gh-runner-test"
BRANCH = PREFIX + "branch"
WORKFLOW = PREFIX + "routing.yml"
X, Y, LABEL = PREFIX + "x", PREFIX + "y", PREFIX + "shared"
GARM_LOG = RUN / "garm.log"
CLI_ENV = {**os.environ, "HOME": str(RUN / "clihome"), "XDG_CONFIG_HOME": str(RUN / "clihome/.config")}
DRIVER_ENV = {**os.environ, "GRT_PREFIX": PREFIX}

SPACING, COUNT, TAIL = 30, 10, 330


def emit(event, **data):
    data.update(event=event, timestamp=datetime.datetime.now(datetime.UTC).isoformat())
    with open(RUN / "events.jsonl", "a") as log:
        log.write(json.dumps(data) + "\n")
    print(json.dumps(data), flush=True)


def garm(*args):
    out = subprocess.run([str(E / "bin/garm-cli"), *args, "--format", "json"], env=CLI_ENV,
                         check=True, capture_output=True, text=True).stdout
    return json.loads(out) if out.strip() else None


def driver(*args, log=None):
    argv = [str(E / "bin/routing-test"), *args]
    if log:
        return subprocess.Popen(argv, env=DRIVER_ENV, stdout=open(log, "a"), cwd=RUN)
    return subprocess.run(argv, env=DRIVER_ENV, check=True, capture_output=True, text=True, cwd=RUN).stdout


def wait_garm_poll(max_runners, since, timeout=180):
    """Return the first GARM poll line after `since` that advertises `max_runners`."""
    deadline = time.monotonic() + timeout
    pattern = re.compile(rf'msg="getting message".*max_runners={max_runners}\b')
    while time.monotonic() < deadline:
        for line in GARM_LOG.read_text().splitlines():
            stamp = line.split(" ", 1)[0].removeprefix("time=")
            if stamp >= since and pattern.search(line):
                return line
        time.sleep(2)
    raise TimeoutError(f"GARM never polled with max_runners={max_runners}")


def update_x(set_id, **flags):
    args = ["scaleset", "update", str(set_id)]
    for key, value in flags.items():
        flag = "--" + key.replace("_", "-")
        args.append(f"{flag}={str(value).lower()}" if isinstance(value, bool) else f"{flag}={value}")
    since = now()
    result = garm(*args)
    emit("x_updated", flags=flags, enabled=result.get("enabled"), max_runners=result.get("max_runners"),
         min_idle_runners=result.get("min_idle_runners"))
    return since


def now():
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")


def dispatch(phase, index):
    sample = f"{PREFIX}{phase.lower()}-{index:02d}"
    at = now()
    out = subprocess.check_output(["gh", "workflow", "run", WORKFLOW, "-R", REPO, "--ref", BRANCH,
                                   "-f", f"probe={sample}"], text=True, stderr=subprocess.STDOUT)
    run_id = re.findall(r"/actions/runs/(\d+)", out)
    emit("dispatch", phase=phase, sample=sample, dispatchedAt=at, runID=int(run_id[0]) if run_id else None)


def window(phase, count=COUNT, tail=TAIL):
    emit("window_start", phase=phase, count=count, spacing=SPACING, tail=tail)
    for index in range(1, count + 1):
        dispatch(phase, index)
        if index < count:
            time.sleep(SPACING)
    time.sleep(tail)
    emit("window_end", phase=phase)


def main():
    repo_id = next(r["id"] for r in garm("repo", "list") if r["name"] == "gh-runner-test")

    driver("create-scaleset", Y, LABEL)
    y = driver("session", Y, "--capacity", "50", "acquire-available", log=RUN / "y.jsonl")
    emit("y_listening", pid=y.pid, capacity=50)

    since = now()
    x = garm("scaleset", "add", "--repo", repo_id, "--name", X, "--labels", LABEL,
             "--provider-name", "dummy", "--image", "dummy", "--flavor", "dummy",
             "--max-runners", "1", "--min-idle-runners", "0", "--enabled=true")
    emit("x_created", id=x["id"], scale_set_id=x.get("scale_set_id"))
    emit("x_polling", line=wait_garm_poll(1, since))
    time.sleep(30)

    update_x(x["id"], enabled=False)
    time.sleep(20)
    window("A")

    since = update_x(x["id"], enabled=True, max_runners=0, min_idle_runners=0)
    emit("x_polling", line=wait_garm_poll(0, since))
    window("B")

    y.terminate()
    y.wait(timeout=30)
    emit("y_stopped")
    time.sleep(10)
    window("C", count=3, tail=90)
    since = update_x(x["id"], max_runners=2)
    emit("x_polling", line=wait_garm_poll(2, since))
    time.sleep(180)
    emit("finished")


if __name__ == "__main__":
    try:
        main()
    except Exception as err:
        emit("experiment_error", error=repr(err))
        sys.exit(1)
