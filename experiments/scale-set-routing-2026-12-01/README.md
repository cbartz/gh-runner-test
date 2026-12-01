# Scale set job-routing experiment — 2026-12-01

Empirical characterization of how GitHub.com routes workflow jobs between runner
scale sets that share identical labels, and what happens to jobs matched to a
scale set whose listener session is deleted (equivalent to disabling the scale
set in GARM).

**Start with [`report.md`](report.md)** — full method, verdicts, and per-job
routing timelines. Summary of verdicts:

| Question | Result |
|---|---|
| Dispatch to same-label scale sets | One-of-N, arbitrary (3:1 split, n=4). Each job appeared on exactly one listener |
| Job already assigned when the set's session is deleted | Re-assigned to a same-label standby after **~300.5 s**; its idle runner completed it |
| **New** jobs dispatched after the session deletion | **Also routed to the dead set** (2/12 in the tested config), each paying one ~300 s cycle before hopping to the live set |
| Idle runner on a session-less set | Still receives and completes jobs (assignment is listener-independent) |
| `PATCH {"enabled": false}` on the scale set | Silently ignored (HTTP 200, field stays `true`) |
| Assignment hold time | ~300.5 s constant (all observations 292–307 s); no increasing backoff observed |
| Capacity | Advertised capacity (`X-ScaleSetMaxCapacity`) gates admission of new assignments; saturated sets delay placements until a cancellation frees a slot |

Files:

- `report.md` — full report, rounds 1 and 2, with timeline tables
- `messages.jsonl` — round 1 raw broker/admin event log
- `messages-round2.jsonl` — round 2 raw event log
- `job-events.csv` — one row per workflow job: dispatch, assignments, hops, outcome
- `instrument/` — the Go driver (built on `github.com/actions/scaleset`) and
  orchestration scripts used to run the experiment

Conditions: GitHub.com, repository-level scale sets, default runner group,
classic PAT authentication, runner binary 2.338.2, SDK commit `a7e9c70`.
Findings characterize the tested configuration and sample sizes; sample sizes
per arm are stated in the report.
