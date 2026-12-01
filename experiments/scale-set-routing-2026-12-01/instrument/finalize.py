#!/usr/bin/env python3
import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
import select
import subprocess
import sys

from evidence import duration, format_time, markdown_tables, rows, write_csv
from experiment import A, B, C, D, E, F, PREFIX, emit, events


def normalize_log():
    source = Path("messages.jsonl")
    output = source.with_suffix(".tmp")
    token = os.environ.get("GH_TOKEN")
    text = source.read_text()
    if token and token in text:
        raise RuntimeError("credential appeared in log; refusing to publish it")
    with output.open("w") as dest:
        for line in text.splitlines():
            try:
                json.loads(line)
                print(line, file=dest)
            except json.JSONDecodeError:
                print(json.dumps({"event": "cli_output", "timestamp": None, "monotonic_ns": None, "line": line}), file=dest)
    output.replace(source)


def snapshots_between(name, start, end):
    return [item for item in events(event="set_snapshot", scaleSet=name) if start <= item["monotonic_ns"] <= end]


def report_observations(data):
    print("\n## Verdicts\n")
    print("| Hypothesis | Verdict | What GitHub.com did |")
    print("|---|---|---|")
    print("| **H1: one-of-N dispatch and no balancing** | **Confirmed for single-set delivery; balancing policy inconclusive.** | First assignments split 3:1 across A and B. Four first retries returned to the same original set. The other set never received that job’s message within this window. A four-job sample does not establish the scheduling algorithm. |")
    matched = [row for row in data if row["phase"].startswith("H2-proven-assignment") and row["scale_set_that_ran_job"] == F]
    if matched:
        attempt = matched[0]["observed_assignments"][-1]
        print(f"| **H2: a job already matched to a runnerless set can move to the same-label standby** | **Confirmed once.** | The job started on E’s queue, E’s session was deleted, and GitHub assigned the same job to F after {attempt['secondsSincePrevious']} s. F’s idle runner completed it. This establishes that takeover can occur; it does not guarantee takeover for every dispatch or measure all internal retries. |")
    else:
        print("| **H2: same-label standby takeover** | **Inconclusive.** | The captured trial did not complete on standby F. |")
    print("| **H3: a registered idle runner can take a job after listener-session deletion** | **Confirmed.** | C’s runner accepted and successfully completed a job dispatched after C’s message session was deleted. |")
    print("| **H4: session DELETE and PATCH `enabled=false` are equivalent** | **Falsified for the tested API operations; a persisted false flag remains untested.** | The PATCH returned HTTP 200 with `enabled: true`; a fresh GET also returned `true`. D’s still-open session and idle runner received and ran the next job. The tested PATCH had no observable disabling effect. |")

    print("\n## Observed phase details\n")
    print("- **H1 — both listeners, no runners.** Both listeners existed before dispatch. Three jobs first appeared on A and one on B. Each produced direct `JobAssigned (0)` with no `JobAvailable`; the other listener had no duplicate or delayed per-job message. The losing listener’s statistics reflected only its own assignments. Four assignments later produced `JobCompleted: canceled` and a fresh direct `JobAssigned` on the original set, with 300.566–300.615 s between server assignment timestamps. No runner was registered; all jobs remained queued at cutoff and were then cancelled by the experiment.")
    print("- **H2 — dispatch after A’s session was already deleted, B with an idle runner.** Session DELETE on A succeeded at 09:59:48.279. A’s `enabled` remained true. B’s first runner was verified idle before dispatch; both jobs went directly to B, so neither shows takeover. B’s runner was ephemeral and took one job. Its replacement took the other before the CLI could sample it as idle, producing an instrumentation error. The B listener and a follow-up Jobs API snapshot independently recorded both successful completions.")
    if matched:
        row = matched[0]
        switches = row["observed_assignments"]
        first = switches[0]
        last = switches[-1]
        closed = next(events(event="session_deleted", scaleSet=E))["timestamp"]
        print(f"- **H2 — proven prior assignment, then session deletion.** E first received job `{row['job_id']}` (broker UUID `{row['broker_job_id']}`) at server time {format_time(first['serverTime'])}. F was verified online and idle before E’s session was deleted at {format_time(closed)}. E polled no further but its administrative statistics still showed one assigned job and zero registered runners through 10:05:47.687. F first saw the same job as direct `JobAssigned (0)` at {format_time(last['serverTime'])} server time, {duration(closed,last['serverTime']):.3f} seconds after session deletion. E's next administrative snapshot showed zero assigned jobs. F saw `JobStarted (0)` and `JobCompleted (0): succeeded`; the run stayed on workflow attempt 1. There was no E listener to receive E's cancellation message, so that event itself was not observed in this arm.")
    bare = [row for row in data if row["phase"] == "H2-no-runner"]
    if bare:
        start = next(events(event="observe_start", phase="H2-no-runner"))
        end = next(events(event="observe_end", phase="H2-no-runner"), None)
        elapsed = f"{duration(start['timestamp'], end['timestamp']):.3f} s" if end else "still in progress"
        statuses = [item["payload"]["statistics"] for item in snapshots_between(A, start["monotonic_ns"], end["monotonic_ns"]) if item["status"] == 200] if end else []
        total_a = max((stat["totalAssignedJobs"] for stat in statuses), default="unobserved")
        print(f"- **H2 — no runners, A’s session absent, B still polling.** The observation window was {elapsed}. A’s peak sampled assigned count was {total_a}. See the timeline for all B retries. These jobs test the no-consumer retry pattern; a delivery to B on first attempt says nothing about migration from A.")
        for row in bare:
            failures = [event for event in row["broker_events"] if event.get("result") == "canceled"]
            assigns = row["observed_assignments"]
            reassignments = ", ".join(f"{format_time(attempt['serverTime'])} (+{attempt['secondsSincePrevious']} s, {attempt['scaleSet'].removeprefix(PREFIX).upper()}, request ID {attempt['runnerRequestId']})" for attempt in assigns[1:]) or "none observed"
            print(f"  - Job `{row['job_id']}`: {len(failures)} broker cancellations; reassignments {reassignments}; workflow status at cutoff **{row['conclusion_at_cutoff'] or row['status_at_cutoff']}**.")
        if end and all(row["observed_reassignments"] == 2 and row["status_at_cutoff"] == "queued" for row in bare):
            print("  - Each job had **three total assignments (two retries)**. The intervals were both about five minutes; they did not increase. After the second retry, B’s statistics stayed at two assignments and both jobs remained queued for another ~20 minutes, despite continued successful long polls. No third retry or automatic terminal outcome was observed. The final `JobCompleted: canceled` messages followed the experiment’s explicit workflow cancellation and are excluded from the retry counts.")
    print("- **H3 — C with a registered idle runner and no listener.** Runner idle was verified at 10:00:57.847; C’s session DELETE succeeded at 10:00:58.112; workflow dispatch requested at 10:00:59.943. C’s runner ran the job from 10:01:06 to 10:01:11 (Jobs API, second resolution) and succeeded. No C broker events were available with its session absent.")
    print("- **H4 — exact PATCH with listener kept open.** D had one registered idle runner. The SDK's PATCH transport sent exactly `{" + '\"enabled\":false' + "}` because the SDK request type does not expose this field. Response at 10:01:41.436: HTTP 200, `enabled: true`; GET at 10:01:41.722: `enabled: true`. D’s listener then received direct `JobAssigned`, `JobStarted` and `JobCompleted: succeeded` (all request ID 0), and the runner succeeded. No session fallback was attempted because the server did not reject the request at HTTP level. This trial cannot establish what the dispatcher would do if a false value could be persisted.")


def report_cleanup():
    verified = next(events(event="cleanup_verified"), None)
    print("\n## Cleanup verification\n")
    if verified is None:
        print("Cleanup verification is pending or failed. See the end of `messages.jsonl` for the recorded operations.")
        return
    if any(value for key, value in verified.items() if key not in ("event", "timestamp", "monotonic_ns")):
        raise RuntimeError("cleanup verification found remaining resources")
    run_ids = ", ".join(str(item["runID"]) for item in events(event="cleanup_run_deleted"))
    print(f"Verified at {format_time(verified['timestamp'])}: the SDK list returned no test scale sets; the repo runner list returned no test runners; the branch-scoped Actions run list returned no runs; the matching-ref list returned no test branch; and the local process and file scans returned no runner processes, binaries, or release archive. Before deleting the scale sets, the runner list was checked and any remaining test runner would be removed. Run IDs deleted: {run_ids}.")
    if next(events(event="cleanup_workflow_absent"), None):
        print("GitHub also returned HTTP 404 for the test workflow ID after branch deletion.")


def generate_report():
    data = list(rows())
    write_csv(data)
    output = io.StringIO()
    with redirect_stdout(output):
        print(Path("report_base.md").read_text().rstrip())
        report_observations(data)
        print()
        markdown_tables(data)
        report_cleanup()
    Path("report.md").write_text(output.getvalue())


if __name__ == "__main__":
    if len(sys.argv) > 1:
        try:
            fd = os.pidfd_open(int(sys.argv[1]))
        except ProcessLookupError:
            pass
        else:
            poller = select.poll()
            poller.register(fd, select.POLLIN)
            poller.poll()
            os.close(fd)
        with open("messages.jsonl", "a") as stream:
            result = subprocess.run([sys.executable, "cleanup.py"], stdout=stream, check=False)
        normalize_log()
        if result.returncode:
            generate_report()
            raise SystemExit(result.returncode)
    generate_report()
