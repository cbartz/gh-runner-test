#!/usr/bin/env python3
import csv
from collections import Counter, defaultdict
import json
import os
from pathlib import Path
import select
import subprocess
import sys

from round2_report import clock, seconds, stats

ROOT = Path(__file__).resolve().parent
WORK = ROOT / "round3"


class Round3:
    def __init__(self, log):
        self.log = sorted(log, key=lambda e: e["monotonic_ns"])
        self.setup = self.of("round3_setup")[0]
        self.p = self.setup["p"]
        self.q = self.setup["q"]
        self.labels = {self.p: "P", self.q: "Q"}
        self.windows = {e["phase"]: e for e in self.of("window_start")}
        self.ends = {e["phase"]: e for e in self.of("window_end")}
        self.cutoff = (self.of("round3_cutoff") or [self.log[-1]])[-1]
        self.qrequests = self.of("poll_request", scaleSet=self.q)
        self.b_request = next((e for e in self.qrequests if e["capacity"] == "0"), None)
        self.c_request = next((e for e in self.qrequests if e["capacity"] == "8"), None)
        self.qstats = self.of("set_snapshot", scaleSet=self.q, status=200)
        self.polls = self.of("poll", status=200)
        self.rows = self.extract_rows()

    def of(self, kind, **criteria):
        return [e for e in self.log if e["event"] == kind and all(e.get(k) == v for k, v in criteria.items())]

    def state(self, time):
        if self.c_request and seconds(self.c_request["timestamp"], time) >= 0:
            return "C"
        if self.b_request and seconds(self.b_request["timestamp"], time) >= 0:
            return "B"
        return "A"

    def extract_rows(self):
        messages = defaultdict(list)
        for poll in self.polls:
            if poll["monotonic_ns"] > self.cutoff["monotonic_ns"]:
                continue
            for e in poll["payload"].get("body", []):
                messages[e.get("workflowRunId")].append({**e, "observedAt": poll["timestamp"], "scaleSet": poll["scaleSet"],
                                                         "messageId": poll["payload"]["messageId"], "capacity": poll["capacity"]})
        rows = []
        for dispatch in self.of("dispatch"):
            run, phase, sample = (dispatch[k] for k in ("runID", "phase", "sample"))
            snapshots = [e for e in self.of("jobs_snapshot", runID=run) if e["jobs"]]
            if not snapshots:
                continue
            job = snapshots[-1]["jobs"][0]
            own_end = self.ends.get(phase, self.cutoff)["monotonic_ns"]
            own = [e for e in snapshots if e["monotonic_ns"] <= own_end][-1]["jobs"][0]
            events = messages[run]
            states = self.placements(phase, job["created_at"], events)
            row = dict(phase=f"Round 3 {phase}", workflow_run_id=run, job_id=job["id"], job_name=job["name"],
                       broker_job_id=next((e["jobId"] for e in events), ""), dispatch_utc=job["created_at"],
                       job_created_utc=job["created_at"], observation_end_utc=self.cutoff["timestamp"], observed_assignments=states,
                       observed_reassignments=sum(s["kind"] == "redispatch" for s in states), broker_events=events,
                       status_at_cutoff=job["status"], conclusion_at_cutoff=job.get("conclusion") or "",
                       started_utc=job["started_at"] if job.get("runner_id") else "", completed_utc=job.get("completed_at") or "",
                       runner_name=job.get("runner_name") or "", scale_set_that_ran_job="")
            rows.append(dict(sample=sample, phase=phase, row=row, own_outcome=own.get("conclusion") or own["status"]))
        return rows

    def placements(self, phase, created, events):
        visible = []
        seen = set()
        canceled_attempts = {(e["scaleSet"], e.get("scaleSetAssignTime")) for e in events
                             if e["messageType"] == "JobCompleted" and e.get("result") == "canceled"}
        for e in sorted(events, key=lambda item: item.get("scaleSetAssignTime", "")):
            when = e.get("scaleSetAssignTime", "")
            if not when or when.startswith("0001-"):
                continue
            key = (e["scaleSet"], when)
            if key in seen or not (e["messageType"] == "JobAssigned" or key in canceled_attempts):
                continue
            seen.add(key)
            visible.append(dict(scaleSet=e["scaleSet"], serverTime=when, observedAt=e["observedAt"],
                                runnerRequestId=e.get("runnerRequestId"), window=self.state(when), evidence=e["messageType"]))
        states = []
        if phase == "A" and (not visible or seconds(created, visible[0]["serverTime"]) > 30):
            jumps = [(a,b) for a,b in zip(self.qstats,self.qstats[1:])
                     if -10 <= seconds(created,a["timestamp"]) and 0 <= seconds(created,b["timestamp"]) <= 17
                     and stats(b)["totalAssignedJobs"] - stats(a)["totalAssignedJobs"] == 1]
            if len(jumps) == 1:
                before, after = jumps[0]
                states.append(dict(scaleSet=self.q, serverTime="", firstObservedBetween=[before["timestamp"], after["timestamp"]],
                                   window="A", evidence="administrative counter increase", kind="fresh (inferred)"))
        for e in visible:
            if states and not states[-1]["serverTime"] and e["scaleSet"] == self.q and e["window"] == "A":
                states.pop()
            previous = states[-1] if states else None
            e["kind"] = "redispatch" if previous else "first observed"
            if previous and previous["serverTime"]:
                e["secondsSincePrevious"] = round(seconds(previous["serverTime"], e["serverTime"]), 3)
                e["fromSet"] = previous["scaleSet"]
            elif previous:
                e["secondsSincePreviousRange"] = [round(seconds(edge, e["serverTime"]), 3) for edge in reversed(previous["firstObservedBetween"])]
                e["fromSet"] = previous["scaleSet"]
            states.append(e)
        return states

    def all_assignments(self, state, target=None):
        return [(r, e) for r in self.rows for e in r["row"]["observed_assignments"] if e["window"] == state
                and (target is None or e["scaleSet"] == target)]

    def poll_accounting(self, state):
        capacity = {"B":"0", "C":"8"}[state]
        requests = [e for e in self.qrequests if e["capacity"] == capacity]
        replies = self.of("poll", scaleSet=self.q, capacity=capacity)
        types = Counter(job["messageType"] for e in replies for job in e.get("payload", {}).get("body", []) or [])
        acks = {e["messageId"] for e in self.of("ack", scaleSet=self.q)}
        ack_count = len({e["payload"]["messageId"] for e in replies if e["status"] == 200 and e["payload"]["messageId"] in acks})
        return requests, Counter(e["status"] for e in replies), types, ack_count

    def describe_stats(self, phase):
        start, end = (e["monotonic_ns"] for e in (self.windows[phase], self.ends.get(phase,self.cutoff)))
        qstats = [e for e in self.qstats if start <= e["monotonic_ns"] <= end]
        pstats = [e for e in self.polls + self.of("set_snapshot", scaleSet=self.p, status=200)
                  if e["scaleSet"] == self.p and start <= e["monotonic_ns"] <= end]
        qpeaks = {key:max(stats(e)[key] for e in qstats) for key in stats(qstats[0])} if qstats else {}
        ppeak = max((stats(e)["totalAssignedJobs"] for e in pstats), default="not captured")
        keys = [start] + [e["monotonic_ns"] for e in qstats] + [end]
        gap = max(b-a for a,b in zip(keys,keys[1:])) / 1e9
        dispatches = self.of("dispatch", phase=phase)
        tail = (end-dispatches[-1]["monotonic_ns"])/1e9 if dispatches else 0
        return f"- **{phase}:** {(end-start)/1e9:.1f} s total, {tail:.1f} s after last dispatch; {len(qstats)} Q admin samples (max gap {gap:.1f} s); Q peaks `{json.dumps(qpeaks,separators=(',', ':'))}`; P peak assigned {ppeak}."

    def report(self):
        bq = self.all_assignments("B", self.q)
        cq = self.all_assignments("C", self.q)
        bp = self.all_assignments("B", self.p)
        bn = [r for r in self.rows if r["phase"] == "B"]
        cn = [r for r in self.rows if r["phase"] == "C"]
        b_new_q = {r["sample"] for r,e in bq if r["phase"] == "B" and e["kind"] != "redispatch"}
        b_new_p = {r["sample"] for r,e in bp if r["phase"] == "B" and e["kind"] != "redispatch"}
        b_retry_q = [(r,e) for r,e in bq if e.get("fromSet") == self.p]
        b_retry_p = [(r,e) for r,e in bp if e.get("fromSet") == self.p]
        c_retry_q = [(r,e) for r,e in cq if e.get("fromSet") == self.p]
        c_new_q = {r["sample"] for r,e in cq if r["phase"] == "C" and e["kind"] != "redispatch"}
        a_q = [e for _,e in self.all_assignments("A", self.q)]
        p_cancels_b = [e for r in self.rows for e in r["row"]["broker_events"] if e["scaleSet"] == self.p
                       and e.get("result") == "canceled" and self.state(e["observedAt"]) == "B"]
        n_cancel_jobs = len({e["workflowRunId"] for e in p_cancels_b})
        b_stats = [stats(e)["totalAssignedJobs"] for e in self.qstats if self.state(e["timestamp"]) == "B"]
        lines = ["", "## Round 3 — Capacity-zero heartbeat", ""]
        if bq:
            lines.append(f"**H5 falsified for zero placements:** Q recorded {len(bq)} placements during the capacity-zero interval. Among the {len(bn)} Phase B dispatches, {len(b_new_q)} first appeared on Q. {len(b_retry_q)} placements were identifiable P→Q redispatches.")
        elif self.b_request:
            lines.append(f"**H5 supported for fresh jobs in this test:** Q received **{len(b_new_q)}/{len(bn)}** first placements from Phase B dispatches, versus **{len(c_new_q)}/{len(cn)}** after raising Q to capacity 8 on the same session. Phase B: {len(b_new_p)} first placements observed on P; {len(bn)-len(b_new_p)-len(b_new_q)} had no first placement observed during the zero interval.")
            if any(before < after for before,after in zip(b_stats,b_stats[1:])):
                lines.append("Q’s admin assigned count increased without a corresponding placement message during the zero interval; that prevents a zero-placement conclusion from the broker log alone.")
        else:
            lines.append("**H5 inconclusive:** no verified Phase B polls.")
        if len(bn) == 8 and not b_new_q:
            lines.append("For 0/8 the exact one-sided 95% binomial upper bound is **31.2%** under independent trials with a common probability. Shared queues and saturation make that a descriptive benchmark, not a population guarantee. A job still queued when the capacity changed contributes only to the finite-window result.")
        lines.append(f"**Redispatch:** while Q advertised zero, P produced {len(p_cancels_b)} timeout cancellations for {n_cancel_jobs} distinct jobs; {len(b_retry_p)} P→P and **{len(b_retry_q)} P→Q** redispatches were observed. After the flip, **{len(c_retry_q)} P→Q** redispatches were observed. " +
                     ("Seeing P→Q only after the same-session flip supports a capacity effect on this backlog." if c_retry_q and not b_retry_q else "Without a positive P→Q comparison, zero cross-set replies alone cannot distinguish a capacity gate from retry stickiness." if not b_retry_q else "A positive P→Q redispatch is evidence that capacity zero did not block every retry."))
        lines.append("P remained live at capacity 8. This experiment did not test a configuration with no eligible alternative, and finite observations do not establish indefinite cycling.")
        lines += ["", "### Protocol and controls", "",
                  f"Branch `{self.setup['branch']}`, P `{self.p}`, Q `{self.q}`, label `{self.setup['label']}`. No runners were registered. The SDK reference listener accepts zero; the Go driver added `--capacity` and reread an atomic capacity file between polls so the session, cursor and process could stay in place. P kept capacity 8 across the experiment. The backlog remained queued across phases; no test run was explicitly canceled before the final cutoff.",
                  f"- **A (Q silent):** {len(a_q)} Q placements directly evidenced or inferred from counter changes; Q had no listener to observe per-job events."]
        for phase in ("B", "C"):
            reqs, replies, types, acks = self.poll_accounting(phase)
            if reqs:
                lines.append(f"- **{phase}:** first Q request at {clock(reqs[0]['timestamp'])} carried literal `{reqs[0]['header']}: {reqs[0]['capacity']}`. {len(reqs)} requests, HTTP responses {dict(sorted(replies.items()))}, broker message types {dict(types)}, successful ACKs for {acks} delivered batches.")
        created = self.of("session_created", scaleSet=self.q)
        changed = self.of("capacity_changed", scaleSet=self.q)
        if created:
            lines.append(f"- Q session creation returned statistics `{json.dumps(created[0].get('statistics'),separators=(',',':'))}`. " +
                         (f"The flip preserved session ID `{created[0]['sessionID']}` and PID `{created[0]['pid']}`." if len(created)==1 and changed and changed[0]["sessionID"]==created[0]["sessionID"] and changed[0]["pid"]==created[0]["pid"] else "A same-session flip was not verified."))
        for phase in self.windows:
            lines.append(self.describe_stats(phase))
        anomalies = any(stats(e)["totalBusyRunners"] > 0 and stats(e)["totalRegisteredRunners"] == 0
                        for e in self.qstats + self.of("set_snapshot", scaleSet=self.p, status=200))
        if anomalies:
            lines.append("Administrative `totalBusyRunners` was nonzero with zero registered runners, as in Round 2. Busy counts are not proof of runners.")
        lines += ["", "### Scope of the GARM inference", "",
                  "Repository source at `ae281e37` passes the configured maximum into each poll (`workers/scaleset/scaleset_listener.go:277`). Creation rejects `max_runners=0` (`params/requests.go:733`); the existing-set update accepts a zero maximum when `min_idle_runners=0` (`runner/scalesets.go:149–165`). Lowering the maximum stops and restarts the GARM listener (`workers/scaleset/scaleset.go:785–795`), so the transition can include a silent interval. This trial measured the GitHub broker directly, without GARM, and did not test already registered idle runners."]
        lines += ["", "### Per-job placements", "",
                  "UTC on 2026-12-01. A/B/C on each placement is the capacity interval at the server assignment timestamp, which can differ from the job’s dispatch phase. `First observed` is fresh when no earlier attempt is evidenced; silent Q can hide sub-sample transitions. Retry count is the observed lower bound. `Canceled messages` counts broker assignment cancellations before the experiment cutoff, not workflow cancellations during teardown.", "",
                  "| Probe | Jobs API ID | Job created | Placements (set/interval, kind, UTC) | Retries / canceled messages | At phase end → final cutoff |",
                  "|---|---:|---|---|---:|---|"]
        for item in self.rows:
            row = item["row"]
            timeline = "<br>".join(self.format_placement(e) for e in row["observed_assignments"]) or "—"
            canceled = sum(e.get("result") == "canceled" for e in row["broker_events"])
            final = row["conclusion_at_cutoff"] or row["status_at_cutoff"]
            lines.append(f"| {item['sample'].removeprefix(self.p[:-1]).upper()} | {row['job_id']} | {clock(row['dispatch_utc'])} | {timeline} | {row['observed_reassignments']} / {canceled} | {item['own_outcome']} → {final} |")
        checks = self.of("cleanup_verified")
        clean = checks and not any(v for k,v in checks[-1].items() if k not in ("event","timestamp","monotonic_ns"))
        lines += ["", "### Round 3 cleanup", "", (f"Verified at {clock(checks[-1]['timestamp'])}: no experiment scale sets, runner registrations, workflow runs, branch, runner processes, or runner binaries/archive remained." if clean else "Cleanup verification was incomplete."),
                  "", "Raw events: `messages-round3.jsonl`; appended per-job rows: `job-events.csv`.", ""]
        return "\n".join(lines)

    def format_placement(self, placement):
        stamp = clock(placement["serverTime"]) if placement["serverTime"] else "–".join(map(clock, placement["firstObservedBetween"]))
        elapsed = placement.get("secondsSincePrevious", "")
        if bounds := placement.get("secondsSincePreviousRange"):
            elapsed = f"{bounds[0]:.3f}–{bounds[1]:.3f}"
        lag = f" (+{elapsed} s)" if elapsed != "" else ""
        request = f", request {placement['runnerRequestId']}" if "runnerRequestId" in placement else ""
        return f"{self.labels[placement['scaleSet']]}/{placement['window']} {placement['kind']} {stamp}{lag}{request}"


def write_results(data):
    report = ROOT / "report.md"
    if "## Round 3 —" in report.read_text():
        raise RuntimeError("Round 3 was already appended")
    section = data.report()
    csv_path = ROOT / "job-events.csv"
    with csv_path.open() as stream:
        records = csv.DictReader(stream)
        fields = records.fieldnames
        if any(row["phase"].startswith("Round 3 ") for row in records):
            raise RuntimeError("Round 3 CSV rows already exist")
    with csv_path.open("a", newline="") as stream:
        writer = csv.DictWriter(stream, fields)
        for item in data.rows:
            writer.writerow({key:json.dumps(value,separators=(",",":")) if isinstance(value,list) else value for key,value in item["row"].items()})
    with report.open("a") as stream:
        stream.write(section)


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
    raw = (WORK / "messages.jsonl").read_bytes()
    token = os.environ.get("GH_TOKEN", "").encode()
    if token and token in raw:
        raise RuntimeError("credential detected; refusing to publish")
    data = Round3([json.loads(line) for line in raw.splitlines()])
    if len(sys.argv)>1:
        from observe import emit
        from contextlib import redirect_stdout
        workflow = data.setup["workflowID"]
        check = subprocess.run(["gh", "api", f"repos/cbartz/gh-runner-test/actions/workflows/{workflow}"],
                               text=True, capture_output=True, check=False)
        if check.returncode and "HTTP 404" in check.stderr:
            with (WORK / "messages.jsonl").open("a") as stream, redirect_stdout(stream):
                emit("cleanup_workflow_absent", workflowID=workflow, httpStatus=404)
            raw = (WORK / "messages.jsonl").read_bytes()
        (ROOT / "messages-round3.jsonl").write_bytes(raw)
        write_results(data)
    else:
        print(data.report())
