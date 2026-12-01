#!/usr/bin/env python3
import os
from pathlib import Path

epoch = Path("epoch").read_text().strip()
os.environ["GRT_EXPERIMENT_PREFIX"] = f"grt3-{epoch}-"
os.environ["GRT_EXPERIMENT_BRANCH"] = f"grt3-{epoch}-branch"

from experiment import (BRANCH, PREFIX, REPO, WORKFLOW, PROCESSES, driver,
                        emit, gh_json, stop, wait_event)
from cleanup import cleanup
from round2_experiment import window, take_snapshot

P, Q, LABEL = (PREFIX + name for name in ("p", "q", "shared"))


def verify_poll(name, capacity):
    return wait_event(120, lambda item: item["capacity"] == str(capacity) and item["status"] in (200, 202),
                      event="poll", scaleSet=name)


def listen(name, capacity, *options):
    proc = driver("session", name, "--capacity", str(capacity), *options, "acquire-available", start=True)
    session = wait_event(25, lambda item: item["pid"] == proc.pid, event="session_created", scaleSet=name)
    poll = verify_poll(name, capacity)
    return proc, session, poll


def run():
    workflow = gh_json(f"repos/{REPO}/actions/workflows/{WORKFLOW}")
    emit("round3_setup", workflowID=workflow["id"], branch=BRANCH, p=P, q=Q, label=LABEL)
    for name in (P, Q):
        driver("create-scaleset", name, LABEL)
        driver("status", name)
    p, _, _ = listen(P, 8)
    driver("status-loop", Q, start=True)
    a = window("A", 6, 36, 480, status_name=P)
    Path("capacity").write_text("0\n")
    q, session, zero = listen(Q, 0, "--capacity-file", "capacity")
    emit("round3_capacity_active", phase="B", capacity=0, sessionID=session["sessionID"], pollTimestamp=zero["timestamp"])
    b = window("B", 8, 36, 600, status_name=P)
    if p.poll() is not None or q.poll() is not None:
        raise RuntimeError("listener exited before capacity flip")
    Path("next-capacity").write_text("8\n")
    Path("next-capacity").replace("capacity")
    changed = wait_event(120, lambda item: item["to"] == 8 and item["sessionID"] == session["sessionID"],
                         event="capacity_changed", scaleSet=Q)
    eight = verify_poll(Q, 8)
    emit("round3_capacity_active", phase="C", capacity=8, sessionID=changed["sessionID"], pollTimestamp=eight["timestamp"])
    c = window("C", 6, 36, 600, status_name=P)
    for item in a + b + c:
        take_snapshot(*item)
    emit("round3_cutoff", count=len(a+b+c))


if __name__ == "__main__":
    try:
        run()
        emit("round3_finished")
    except Exception as err:
        emit("experiment_error", error=str(err))
        raise
    finally:
        for proc in PROCESSES:
            stop(proc)
        cleanup()
