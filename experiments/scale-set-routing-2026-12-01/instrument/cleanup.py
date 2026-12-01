#!/usr/bin/env python3
from pathlib import Path
import json
import os
import shutil
import signal
import subprocess
import time

from experiment import BRANCH, PREFIX, REPO, WORKFLOW, cancel, driver, emit, events, gh_json, runner_inventory


def api_write(method, path):
    subprocess.run(["gh", "api", "-X", method, path], check=True, stdout=subprocess.DEVNULL)


def local_processes():
    root = Path.cwd()
    for path in Path("/proc").iterdir():
        if not path.name.isdecimal():
            continue
        try:
            executable = (path / "exe").readlink()
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
        if executable.is_relative_to(root) and executable.name in ("Runner.Listener", "Runner.Worker", "routing-test"):
            yield int(path.name), executable.name


def stop_local():
    for pid, executable in local_processes():
        if executable == "routing-test":
            os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        if not list(local_processes()):
            return
        time.sleep(1)
    for pid, executable in local_processes():
        os.kill(pid, signal.SIGKILL)
        emit("cleanup_force_kill", pid=pid, executable=executable)


def github_runs():
    return gh_json(f"repos/{REPO}/actions/runs?branch={BRANCH}&per_page=100")["workflow_runs"]


def scale_sets():
    output = subprocess.check_output(["./routing-test", "list", PREFIX], text=True)
    return json.loads(output)["sets"] or []


def cleanup():
    stop_local()
    runs = github_runs()
    if any(item["path"].split("@")[0] != f".github/workflows/{WORKFLOW}" for item in runs):
        raise RuntimeError("unexpected workflow on experiment branch; refusing to delete its run")
    for item in runs:
        cancel(item["id"])
        result = gh_json(f"repos/{REPO}/actions/runs/{item['id']}")
        emit("cleanup_run_outcome", runID=item["id"], status=result["status"], conclusion=result["conclusion"])
    for item in runner_inventory():
        if not item["name"].startswith(PREFIX + "runner-"):
            continue
        known = list(events(event="jit_registered", runnerName=item["name"]))
        if len(known) != 1 or known[0]["runner"]["id"] != item["id"]:
            raise RuntimeError(f"unexpected runner {item['name']}; refusing removal")
        driver("remove-runner", known[0]["scaleSet"], item["name"])
    for item in scale_sets():
        driver("delete", item["name"])
    for item in runs:
        api_write("DELETE", f"repos/{REPO}/actions/runs/{item['id']}")
        emit("cleanup_run_deleted", runID=item["id"])
    refs_path = f"repos/{REPO}/git/matching-refs/heads/{BRANCH}"
    if any(ref["ref"] == f"refs/heads/{BRANCH}" for ref in gh_json(refs_path)):
        api_write("DELETE", f"repos/{REPO}/git/refs/heads/{BRANCH}")
        emit("cleanup_branch_deleted", branch=BRANCH)
    for path in (Path("runner-template"), *Path.cwd().glob(PREFIX + "runner-*")):
        if path.is_dir():
            shutil.rmtree(path)
    Path("runner.tar.gz").unlink(missing_ok=True)
    remaining = {
        "scaleSets": [item["name"] for item in scale_sets()],
        "runners": [item["name"] for item in runner_inventory() if item["name"].startswith(PREFIX)],
        "workflowRuns": [item["id"] for item in github_runs()],
        "branchRefs": [item["ref"] for item in gh_json(refs_path) if item["ref"] == f"refs/heads/{BRANCH}"],
        "runnerProcesses": list(local_processes()),
        "runnerFiles": [str(path) for name in ("Runner.Listener", "Runner.Worker", "runner.tar.gz") for path in Path.cwd().rglob(name)],
    }
    emit("cleanup_verified", **remaining)
    if any(remaining.values()):
        raise RuntimeError("cleanup left experiment resources")


if __name__ == "__main__":
    cleanup()
