# Scale set job-routing experiment — 2026-12-01

## TL;DR — what happens when you disable a scale set

Jobs **are re-routed** to other scale sets with the same labels — but they are not re-routed
immediately, and a disabled scale set remains a valid dispatch target:

1. **Dispatch is one-of-N, arbitrary.** A job matching several scale sets is assigned to
   exactly one of them within ~1–7 s. No broadcast, no balancing, not configurable.
2. **Every assignment holds the job for ~300 seconds.** If no runner claims it within that
   window, the assignment is cancelled and the job re-enters dispatch. The interval was
   constant in every observation (292–307 s); we never saw the "incremental delays" the
   SDK README mentions.
3. **A disabled scale set still wins new jobs.** With a same-label live set available,
   2 of 12 newly dispatched jobs were placed on the disabled set (no listener, no runners)
   and paid one 300 s cycle before hopping over. The other 10 went straight to the live set.
4. **Idle runners don't need the listener.** A set with a registered idle runner but no
   listener still receives and completes jobs immediately.
5. **The API's `enabled` flag is a no-op** (`PATCH {"enabled": false}` returns 200 and
   silently keeps the set enabled). Disabling via the listener (what GARM does) is the
   only effective mechanism — and only deleting the scale set stops it from winning
   dispatches.

**Net effect when disabling a scale set with shared labels:** no lost jobs, but the
pre-disable backlog *and* a random fraction of new jobs (≈ 1/6 in our sample) get up to
**+5 minutes queue time** each, because they are first assigned to the disabled set whose
~300 s hold expires before the job re-routes to a live set. Jobs that match only the
disabled set's name queue indefinitely until it is re-enabled.

## Round 3 — a better drain: the capacity-zero heartbeat

A live listener polling with `X-ScaleSetMaxCapacity: 0` is a hard "admit nothing":
GitHub sent it **zero** job messages (0/8 fresh placements, 0 re-dispatches, every poll
HTTP 202), while the same session flipped 0→8 released six stranded jobs — including five
re-dispatches with their original broker GUIDs — **0.689 s** after the first capacity-8
poll. Stranded jobs wait in a backlog that is capacity-gated at delivery time.

**GARM recipe for a clean drain:** keep the scale set **enabled** and update it to
`--max-runners=0 --min-idle-runners=0`. GARM's update path accepts a zero max on existing
sets (creation rejects it — `runner/scalesets.go:149–165` vs `params/requests.go:733`),
polls at capacity 0, holds the count at zero, and is fully reversible. No 5-minute
pothole for unlucky dispatches, no idle runners absorbing jobs. Caveats: lowering
`max_runners` restarts GARM's listener briefly (`workers/scaleset/scaleset.go:785–795`);
jobs assigned *before* the flip still burn their ~300 s hold; and jobs targeting only
this set's name pool until capacity returns.

## Context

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
| **Capacity-zero heartbeat** (live session polling `X-ScaleSetMaxCapacity: 0`) | **Zero placements** — 0/8 fresh, 0 re-dispatches, every poll HTTP 202. Same session flipped 0→8 released 6 stranded jobs in **0.689 s** |
| Idle runner on a session-less set | Still receives and completes jobs (assignment is listener-independent) |
| `PATCH {"enabled": false}` on the scale set | Silently ignored (HTTP 200, field stays `true`) |
| Assignment hold time | ~300.5 s constant (all observations 292–307 s); no increasing backoff observed |
| Capacity | Advertised capacity (`X-ScaleSetMaxCapacity`) gates admission of new assignments; saturated sets delay placements until a cancellation frees a slot |

Files:

- `report.md` — full report, rounds 1–3, with timeline tables
- `messages.jsonl` — round 1 raw broker/admin event log
- `messages-round2.jsonl` — round 2 raw event log
- `messages-round3.jsonl` — round 3 raw event log
- `job-events.csv` — one row per workflow job: dispatch, assignments, hops, outcome
- `instrument/` — the Go driver (built on `github.com/actions/scaleset`) and
  orchestration scripts used to run the experiment

Conditions: GitHub.com, repository-level scale sets, default runner group,
classic PAT authentication, runner binary 2.338.2, SDK commit `a7e9c70`.
Findings characterize the tested configuration and sample sizes; sample sizes
per arm are stated in the report.
