#!/usr/bin/env python3
import argparse
import datetime
import json
import os
import subprocess
import time

REPO = "cbartz/gh-runner-test"


def emit(event, **data):
    data.update(event=event, timestamp=datetime.datetime.now(datetime.UTC).isoformat(), monotonic_ns=time.monotonic_ns())
    line = json.dumps(data) + "\n"
    token = os.environ.get("GH_TOKEN")
    print(line.replace(token, "[redacted]") if token else line, end="", flush=True)


def gh_json(path):
    proc = subprocess.run(["gh", "api", path], check=True, stdout=subprocess.PIPE, text=True)
    return json.loads(proc.stdout)


def observe(phase, run_id, seconds, names, tick=None):
    deadline = time.monotonic() + seconds
    last = None
    emit("observe_start", phase=phase, runID=run_id, seconds=seconds)
    while True:
        try:
            jobs = gh_json(f"repos/{REPO}/actions/runs/{run_id}/jobs?per_page=100")["jobs"]
            jobs = [{k: job[k] for k in ("id", "run_id", "run_attempt", "name", "status", "conclusion", "created_at", "started_at", "completed_at", "labels", "runner_id", "runner_name", "runner_group_id")} for job in jobs]
            if jobs != last:
                emit("jobs_snapshot", phase=phase, runID=run_id, jobs=jobs)
                last = jobs
        except (subprocess.CalledProcessError, KeyError) as err:
            emit("observe_error", phase=phase, runID=run_id, error=str(err))
        for name in names:
            subprocess.run(["./routing-test", "status", name], check=False)
        if time.monotonic() >= deadline or (last and all(job["status"] == "completed" for job in last)):
            break
        if tick:
            tick()
        time.sleep(min(20, max(0, deadline - time.monotonic())))
    emit("observe_end", phase=phase, runID=run_id)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("phase")
    parser.add_argument("run", type=int)
    parser.add_argument("seconds", type=int)
    parser.add_argument("sets", nargs="*")
    args = parser.parse_args()
    observe(args.phase, args.run, args.seconds, args.sets)
