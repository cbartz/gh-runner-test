#!/usr/bin/env python3
import csv
from datetime import datetime
import json
from collections import defaultdict

from experiment import A, B, C, D, E, F, events

SETS = dict(zip((A, B, C, D, E, F), "ABCDEF"))


def timestamp(value):
    if not value or value.startswith("0001-"):
        return ""
    return datetime.fromisoformat(value)


def duration(before, after):
    if not before or not after:
        return ""
    return round((timestamp(after) - timestamp(before)).total_seconds(), 3)


def format_time(value):
    if not value:
        return "—"
    return value.replace("2026-12-01T", "").replace("+00:00", "Z")


def rows():
    log = sorted(events(), key=lambda item: item.get("monotonic_ns") or 0)
    job_messages = defaultdict(list)
    for entry in log:
        if entry["event"] != "poll" or entry["status"] != 200:
            continue
        for job in entry["payload"].get("body", []):
            job_messages[job.get("workflowRunId"), job.get("jobDisplayName")].append({
                "scaleSet": entry["scaleSet"], "observedAt": entry["timestamp"],
                "messageId": entry["payload"]["messageId"], **job,
            })
    runners = {item["runnerName"]: item["scaleSet"] for item in log if item["event"] == "jit_registered"}
    for dispatch in (item for item in log if item["event"] == "dispatch"):
        rid = dispatch["runID"]
        snapshots = [item for item in log if item["event"] == "jobs_snapshot" and item["runID"] == rid]
        if not snapshots:
            continue
        start = next((item["timestamp"] for item in log if item["event"] == "dispatch_request" and item["phase"] == dispatch["phase"]), dispatch.get("githubRunCreatedAt", dispatch["timestamp"]))
        cutoff = next((item["timestamp"] for item in log if item["event"] == "observe_end" and item["runID"] == rid), "")
        for job in sorted(snapshots[-1]["jobs"], key=lambda job: job["name"]):
            matching = [entry for entry in job_messages[rid, job["name"]] if not cutoff or timestamp(entry["observedAt"]) <= timestamp(cutoff)]
            stages = []
            prior_assignment = ""
            for entry in matching:
                at = entry.get("scaleSetAssignTime", "")
                if entry["messageType"] != "JobAssigned" or not at or at.startswith("0001-"):
                    continue
                if stages and stages[-1]["serverTime"] == at and stages[-1]["scaleSet"] == entry["scaleSet"]:
                    continue
                stages.append({"scaleSet":entry["scaleSet"], "serverTime":at, "secondsSincePrevious":duration(prior_assignment, at), "runnerRequestId":entry.get("runnerRequestId")})
                prior_assignment = at
            yield dict(
                phase=dispatch["phase"], workflow_run_id=rid, job_id=job["id"], job_name=job["name"],
                broker_job_id=next((item["jobId"] for item in matching), ""),
                dispatch_utc=start, job_created_utc=job["created_at"], observation_end_utc=cutoff,
                observed_assignments=stages, observed_reassignments=max(0, len(stages)-1) if stages else "", broker_events=matching,
                status_at_cutoff=job["status"], conclusion_at_cutoff=job["conclusion"] or "",
                started_utc=job["started_at"] if job["runner_id"] else "", completed_utc=job["completed_at"] or "",
                runner_name=job["runner_name"], scale_set_that_ran_job=runners.get(job["runner_name"], ""),
            )


def encode_field(value):
    if isinstance(value, list):
        return json.dumps(value, separators=(",", ":"))
    return value


def write_csv(data):
    if not data:
        raise RuntimeError("no workflow jobs found in event log")
    with open("job-events.csv", "w", newline="") as target:
        writer = csv.DictWriter(target, data[0].keys())
        writer.writeheader()
        for row in data:
            writer.writerow({key: encode_field(value) for key, value in row.items()})


def markdown_tables(data):
    print("## Workflow job timelines\n")
    print("UTC on 2026-12-01. Broker message times shown are observation times; reassignment delays use GitHub’s `scaleSetAssignTime`. API numeric job IDs and broker UUIDs are correlated by workflow run and unique matrix job name. `—` means unobserved or inapplicable. A zero reassignment count for a job with a visible initial assignment is a lower bound.")
    print("\n| Phase | GitHub job ID | Dispatch | Broker events by scale set (`runnerRequestId`) | Reassignments observed / delay | Outcome at observation end |")
    print("|---|---:|---|---|---|---|")
    for row in data:
        seen = "<br>".join(f"{format_time(event['observedAt'])} {SETS.get(event['scaleSet'], event['scaleSet'])} {event['messageType']} ({event.get('runnerRequestId', 'absent')}){': ' + event['result'] if event.get('result') else ''}" for event in row["broker_events"]) or "—"
        requeues = row["observed_reassignments"]
        attempts = row["observed_assignments"][1:]
        delays = ", ".join(str(attempt["secondsSincePrevious"]) + " s" for attempt in attempts)
        reassign = (str(requeues) + (" / " + delays if delays else "")) if requeues != "" else "—"
        outcome = row["conclusion_at_cutoff"] or row["status_at_cutoff"]
        if runner := row["scale_set_that_ran_job"]:
            outcome += f" on {SETS.get(runner, runner)}; ran {format_time(row['started_utc'])} → {format_time(row['completed_utc'])}"
        print(f"| {row['phase']} | {row['job_id']} | {format_time(row['dispatch_utc'])} | {seen} | {reassign} | {outcome} |")


if __name__ == "__main__":
    data = list(rows())
    write_csv(data)
    markdown_tables(data)
