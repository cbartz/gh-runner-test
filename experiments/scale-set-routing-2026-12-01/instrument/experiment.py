#!/usr/bin/env python3
import argparse
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time

from observe import REPO, emit, gh_json, observe

EPOCH = Path("epoch").read_text().strip()
PREFIX = os.environ.get("GRT_EXPERIMENT_PREFIX", f"grt-{EPOCH}-")
os.environ["GRT_PREFIX"] = PREFIX
BRANCH = os.environ.get("GRT_EXPERIMENT_BRANCH", f"grt-test-{EPOCH}")
WORKFLOW = f"{PREFIX}routing.yml"
A, B, C, D = (PREFIX + letter for letter in "abcd")
E, F = (PREFIX + letter for letter in "ef")
SHARED = PREFIX + "shared"
PROCESSES = []


def driver(*args, start=False):
    argv = ["./routing-test", *args]
    if start:
        proc = subprocess.Popen(argv)
        PROCESSES.append(proc)
        return proc
    subprocess.run(argv, check=True)


def dispatch(phase, label, slots):
    emit("dispatch_request", phase=phase, label=label, slots=slots)
    output = subprocess.check_output([
        "gh", "workflow", "run", WORKFLOW, "-R", REPO, "--ref", BRANCH,
        "-f", f"label={label}", "-f", f"count={json.dumps(slots)}",
    ], text=True)
    matches = re.findall(r"/actions/runs/(\d+)", output)
    if len(matches) != 1:
        raise RuntimeError(f"dispatch response did not identify a single run: {output!r}")
    run_id = int(matches[0])
    emit("dispatch", phase=phase, label=label, runID=run_id, slots=slots)
    return run_id


def events(**criteria):
    with open("messages.jsonl") as log:
        for line in log:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if all(event.get(key) == value for key, value in criteria.items()):
                yield event


def wait_event(timeout, predicate, **criteria):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if found := next((entry for entry in events(**criteria) if predicate(entry)), None):
            return found
        time.sleep(1)
    raise TimeoutError(f"missing event {criteria}")


def stop(proc):
    if proc.poll() is None:
        proc.terminate()
    proc.wait(timeout=25)


def close_existing_session(name):
    created = list(events(event="session_created", scaleSet=name))[-1]
    pid = created["pid"]
    os.kill(pid, signal.SIGTERM)
    wait_event(25, lambda entry: entry["sessionID"] == created["sessionID"], event="session_deleted", scaleSet=name)


def start_listener(name):
    proc = driver("session", name, "acquire-available", start=True)
    wait_event(25, lambda entry: entry["pid"] == proc.pid, event="session_created", scaleSet=name)
    return proc


def runner_inventory():
    return gh_json(f"repos/{REPO}/actions/runners?per_page=100")["runners"]


def start_runner(scale_set, suffix, require_idle=True):
    name = PREFIX + "runner-" + suffix
    directory = Path(name)
    subprocess.run(["cp", "-al", "runner-template", str(directory)], check=True)
    proc = driver("spawn-runner", scale_set, name, str(directory), start=True)
    deadline = time.monotonic() + 65
    while time.monotonic() < deadline:
        listening = any("Listening for Jobs" in entry["line"] for entry in events(event="runner_output", runnerName=name))
        if listening:
            if not require_idle:
                return proc
            match = next((r for r in runner_inventory() if r["name"] == name and r["status"] == "online" and not r["busy"]), None)
            if match:
                emit("idle_runner_verified", scaleSet=scale_set, runnerName=name, runnerID=match["id"])
                return proc
        if proc.poll() is not None:
            break
        time.sleep(2)
    raise RuntimeError(f"runner {name} never became observably online and idle")


def cancel(run_id):
    run = gh_json(f"repos/{REPO}/actions/runs/{run_id}")
    if run["status"] == "completed":
        return
    subprocess.run(["gh", "run", "cancel", str(run_id), "-R", REPO], check=True, stdout=subprocess.DEVNULL)
    emit("cancel_requested", runID=run_id)
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        if gh_json(f"repos/{REPO}/actions/runs/{run_id}")["status"] == "completed":
            return
        time.sleep(2)
    raise TimeoutError(f"run {run_id} did not cancel")


def h2(healthy, bare):
    close_existing_session(A)
    for name in (A, B):
        driver("status", name)
    runner = start_runner(B, "b-1")
    number = 1
    run_id = dispatch("H2-idle-B", SHARED, [1, 2])

    def replenish():
        nonlocal runner, number
        if runner.poll() is not None:
            number += 1
            runner = start_runner(B, f"b-{number}", require_idle=False)

    observe("H2-idle-B", run_id, healthy, [A, B], replenish)
    cancel(run_id)
    stop(runner)
    for item in runner_inventory():
        if item["name"].startswith(PREFIX + "runner-b-"):
            driver("remove-runner", B, item["name"])
    h2_bare(bare)


def h2_bare(seconds):
    for name in (A, B):
        driver("status", name)
    run_id = dispatch("H2-no-runner", SHARED, [1, 2])
    observe("H2-no-runner", run_id, seconds, [A, B])
    cancel(run_id)


def h3():
    driver("create-scaleset", C)
    listener = start_listener(C)
    runner = start_runner(C, "c-1")
    stop(listener)
    driver("status", C)
    run = dispatch("H3-deleted-session", C, [1])
    observe("H3-deleted-session", run, 180, [C])
    cancel(run)
    stop(runner)


def h2_matched(seconds):
    label = PREFIX + "matched"
    for name in (E, F):
        driver("create-scaleset", name, label)
    listener_e = start_listener(E)
    listener_f = start_listener(F)
    def assigned(run, entry):
        return any(job.get("workflowRunId") == run and job["messageType"] == "JobAssigned"
                   for job in entry.get("payload", {}).get("body", []))

    for trial in range(1, 9):
        phase = f"H2-proven-assignment-{trial}"
        run = dispatch(phase, label, [1])
        entry = wait_event(30, lambda entry: entry.get("scaleSet") in (E, F) and assigned(run, entry), event="poll")
        if entry["scaleSet"] == E:
            runner = start_runner(F, "f-1")
            stop(listener_e)
            driver("status", E)
            driver("status", F)
            emit("matched_then_session_deleted", phase=phase, runID=run, assignedSet=E, standbySet=F)
            observe(phase, run, seconds, [E, F])
            cancel(run)
            stop(runner)
            break
        emit("trial_excluded", phase=phase, runID=run, reason="initial assignment went to standby F")
        observe(phase, run, 0, [E, F])
        cancel(run)
    else:
        raise RuntimeError("no initial E assignment in eight attempts")
    stop(listener_f)


def h4():
    driver("create-scaleset", D)
    listener = start_listener(D)
    runner = start_runner(D, "d-1")
    driver("status", D)
    driver("disable", D, str(listener.pid))
    run = dispatch("H4-patch-attempt", D, [1])
    observe("H4-patch-attempt", run, 180, [D])
    cancel(run)
    stop(runner)
    stop(listener)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--healthy", type=int, default=1800)
    parser.add_argument("--bare", type=int, default=1800)
    parser.add_argument("phases", choices=("h2", "h2_bare", "h2_matched", "h3", "h4"), nargs="+")
    args = parser.parse_args()
    for phase in args.phases:
        try:
            if phase == "h2":
                h2(args.healthy, args.bare)
            elif phase == "h2_bare":
                h2_bare(args.bare)
            elif phase == "h2_matched":
                h2_matched(args.healthy)
            elif phase == "h3":
                h3()
            else:
                h4()
        except Exception as err:
            emit("experiment_error", phase=phase, error=str(err))
        finally:
            for proc in PROCESSES:
                stop(proc)
            PROCESSES.clear()
    emit("experiments_finished", phases=args.phases)


if __name__ == "__main__":
    main()
