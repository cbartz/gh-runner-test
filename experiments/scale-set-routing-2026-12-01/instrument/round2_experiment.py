#!/usr/bin/env python3
import os
from pathlib import Path
import re
import subprocess
import time

epoch = Path("epoch").read_text().strip()
os.environ["GRT_EXPERIMENT_PREFIX"] = f"grt2-{epoch}-"
os.environ["GRT_EXPERIMENT_BRANCH"] = f"grt2-{epoch}-branch"

from experiment import (BRANCH, PREFIX, REPO, WORKFLOW, PROCESSES, cancel, driver,
                        emit, events, gh_json, runner_inventory, start_listener,
                        start_runner, stop, wait_event)
from cleanup import cleanup

X, Y, LABEL = (PREFIX + name for name in ("x", "y", "shared"))
RUNNER_NUMBER = 0


def take_snapshot(run, phase, sample):
    for attempt in range(3):
        try:
            result = gh_json(f"repos/{REPO}/actions/runs/{run}/jobs?per_page=100")["jobs"]
            emit("jobs_snapshot", phase=phase, sample=sample, runID=run, jobs=result)
            if result:
                if len(result) != 1 or result[0]["name"] != f"routing ({sample})":
                    raise RuntimeError(f"unexpected job shape for run {run}")
                return result[0]
        except subprocess.CalledProcessError:
            if attempt == 2:
                raise
        time.sleep(2)
    raise RuntimeError(f"run {run} did not have a job on snapshot")


def dispatch(phase, index):
    sample = PREFIX + f"{phase.lower()}-{index:02d}"
    emit("dispatch_request", phase=phase, sample=sample)
    output = subprocess.check_output(["gh", "workflow", "run", WORKFLOW, "-R", REPO,
                                      "--ref", BRANCH, "-f", f"probe={sample}"], text=True)
    run, = map(int, re.findall(r"/actions/runs/(\d+)", output))
    emit("dispatch", phase=phase, sample=sample, runID=run)
    return run, phase, sample


def wait_until(target):
    remaining = target - time.monotonic()
    if remaining > 0:
        time.sleep(remaining)


def window(phase, count, spacing, tail, idle_callback=None):
    emit("window_start", phase=phase, count=count, spacing=spacing, tail=tail)
    records = []
    target = time.monotonic()
    for index in range(1, count+1):
        if idle_callback:
            wait_until(target - 8)
            idle_callback()
        wait_until(target)
        if idle_callback:
            idle_callback()
        target = time.monotonic() + spacing
        rec = dispatch(phase, index)
        records.append(rec)
        last_dispatch = time.monotonic()
        wait_until(last_dispatch + 8)
        take_snapshot(*rec)
    end = last_dispatch + tail
    while time.monotonic() < end:
        if idle_callback:
            snapshots = [take_snapshot(*rec) for rec in records]
            if all(job["status"] == "completed" for job in snapshots):
                break
            idle_callback()
        wait_until(min(end, time.monotonic() + (15 if idle_callback else tail)))
    for rec in records:
        take_snapshot(*rec)
    driver("status", Y)
    emit("window_end", phase=phase)
    return records


def assignments(run):
    return [(entry, body) for entry in events(event="poll") for body in entry.get("payload", {}).get("body", [])
            if body.get("workflowRunId") == run and body["messageType"] == "JobAssigned"]


def variant_needed(records):
    start = next(events(event="window_start", phase="A"))["monotonic_ns"]
    end = next(events(event="window_end", phase="A"))["monotonic_ns"]
    x_snapshots = [entry for entry in events(event="set_snapshot", scaleSet=X)
                   if start <= entry["monotonic_ns"] <= end and entry["status"] == 200]
    if not x_snapshots or any(item["payload"]["statistics"]["totalAssignedJobs"] for item in x_snapshots):
        return False
    requests = {entry["sample"]: entry["monotonic_ns"] for entry in events(event="dispatch_request", phase="A")}
    for run, _, sample in records:
        found = assignments(run)
        if not found or found[0][0]["scaleSet"] != Y or found[0][0]["monotonic_ns"] - requests[sample] > 30_000_000_000:
            return False
    return True


def cancel_jobs(records):
    for run, _, _ in records:
        cancel(run)
    for name in (X, Y):
        driver("status", name)
        snapshot = list(events(event="set_snapshot", scaleSet=name))[-1]
        if snapshot["payload"]["statistics"]["totalAssignedJobs"]:
            raise RuntimeError(f"leftover jobs on {name} after cancellation")


def close_listener(proc, name):
    stop(proc)
    wait_event(8, lambda entry: entry["pid"] == proc.pid, event="session_deleted", scaleSet=name)
    driver("status", name)


def ensure_y_idle():
    global RUNNER_NUMBER
    matches = [item for item in runner_inventory() if item["name"].startswith(PREFIX + "runner-y-")
               and item["status"] == "online" and not item["busy"]]
    if not matches:
        RUNNER_NUMBER += 1
        start_runner(Y, f"y-{RUNNER_NUMBER}")
        return
    emit("idle_runner_verified", scaleSet=Y, runnerName=matches[0]["name"], runnerID=matches[0]["id"])


def run():
    workflow = gh_json(f"repos/{REPO}/actions/workflows/{WORKFLOW}")
    emit("round2_setup", workflowID=workflow["id"], branch=BRANCH, x=X, y=Y, label=LABEL)
    for name in (X, Y):
        driver("create-scaleset", name, LABEL)
    listener_x = start_listener(X)
    listener_y = start_listener(Y)
    close_listener(listener_x, X)
    for name in (X, Y):
        driver("status", name)
        stats = list(events(event="set_snapshot", scaleSet=name))[-1]["payload"]["statistics"]
        if stats["totalRegisteredRunners"] != 0 or stats["totalAssignedJobs"] != 0:
            raise RuntimeError(f"unexpected initial stats {stats} on {name}")
    driver("status-loop", X, start=True)
    records = window("A", 12, 36, 1500)
    run_variant = variant_needed(records)
    cancel_jobs(records)
    if run_variant:
        listener_x = start_listener(X)
        records = window("X-on", 3, 36, 35)
        cancel_jobs(records)
        close_listener(listener_x, X)
        records = window("X-off", 3, 36, 35)
        cancel_jobs(records)
    if listener_y.poll() is not None:
        raise RuntimeError("Y listener exited before Arm B")
    records = window("B", 5, 20, 480, ensure_y_idle)
    cancel_jobs(records)


if __name__ == "__main__":
    try:
        run()
        emit("round2_finished")
    except Exception as err:
        emit("experiment_error", error=str(err))
        raise
    finally:
        for proc in PROCESSES:
            stop(proc)
        cleanup()
