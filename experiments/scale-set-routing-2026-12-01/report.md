# GitHub.com runner scale-set routing experiment

Repo: `cbartz/gh-runner-test` (repository scope, default runner group). Test branch: `grt-test-1796118784`; resource prefix: `grt-1796118784-`. Times are UTC on 2026-12-01. The SDK was [`actions/scaleset` at `a7e9c70a8978`](https://github.com/actions/scaleset/tree/a7e9c70a89781341d40d212a16111335165af37d); runner version `2.338.2`; Go `1.27.4`.

## Documented claims and prior evidence

- The [SDK README, Job Lifecycle](https://github.com/actions/scaleset/blob/a7e9c70a89781341d40d212a16111335165af37d/README.md#job-lifecycle), describes `JobAssigned` → `JobCompleted` with result `canceled` when no runner takes an assignment in time, and requeueing up to three times with incremental delays. It does not promise a different scale set on retry.
- [SDK issue #107](https://github.com/actions/scaleset/issues/107) records direct GitHub.com `JobAssigned` with an explicit numeric `runnerRequestId: 0` and observations from competing listeners. The SDK listener’s [explicit acquisition path](https://github.com/actions/scaleset/blob/a7e9c70a89781341d40d212a16111335165af37d/listener/listener.go#L101-L120) applies to `JobAvailable`.
- The ARC statements about arbitrary assignment describe a scenario with same-name scale sets in different runner groups. This experiment used distinct names with identical stored custom label lists in the **same** runner group; it does not measure cross-group behavior.

## Observed setup and controls

SDK create/list/delete authorization passed: the recon set, ID `15`, was created at `09:52:13.319`, found by the list call, deleted at `09:52:13.961`, and absent on relist at `09:52:14.284`. Scope was repository-level with the classic PAT for `cbartz`. A separate local Git repo pushed an orphan branch with only the test workflow, so the repository’s existing branch-wide push workflow was absent on this branch. The bootstrap push registered the test workflow and skipped its only job. All experiments then used `gh workflow run --ref` on that branch.

| Set | GitHub ID | Stored label list | Use |
|---|---:|---|---|
| A | 16 | `grt-1796118784-shared` | First pair; listener closed after H1 |
| B | 17 | `grt-1796118784-shared` | First pair; listener stayed open |
| C | 18 | `grt-1796118784-c` | Idle-runner, listener-deletion test |
| D | 21 | `grt-1796118784-d` | Exact PATCH-body test with live listener and idle runner |
| E / F | 19 / 20 | `grt-1796118784-matched` | Independent pair for a job proven already assigned to E before listener removal |

Broker listeners used `X-ScaleSetMaxCapacity: 8`, acknowledged each decoded message, and would call `AcquireJobs` on `JobAvailable`. The transport captured message body and full statistics before SDK decoding; it removed credential-like fields and URLs. `messages.jsonl` contains broker polls (including empty HTTP 202), acknowledgments, session and runner lifecycle, scale-set snapshots and Actions Jobs API observations. Remote assignment times come from the broker; observation timestamps have both UTC and host monotonic time. The initial recon lines predate the monotonic instrumentation. GitHub jobs were correlated to broker job GUIDs by run ID plus matrix job name because the broker payload did not emit a numeric workflow job ID.

## Phase 4: GARM

Skipped: no usable GARM API was found. There was no local GARM process, configured CLI endpoint, GARM environment variable, or response on the common local ports. MicroK8s showed three pre-existing GARM charm deployments; their Juju states were `blocked` (missing PostgreSQL), `error` (install hook failure), and `waiting` (installing agent). Direct service/pod probes and temporary pod port-forwards found no GARM API; the ports that responded returned 404 on the GARM routes. No deployment or configuration was changed.

## Verdicts

| Hypothesis | Verdict | What GitHub.com did |
|---|---|---|
| **H1: one-of-N dispatch and no balancing** | **Confirmed for single-set delivery; balancing policy inconclusive.** | First assignments split 3:1 across A and B. Four first retries returned to the same original set. The other set never received that job’s message within this window. A four-job sample does not establish the scheduling algorithm. |
| **H2: a job already matched to a runnerless set can move to the same-label standby** | **Confirmed once.** | The job started on E’s queue, E’s session was deleted, and GitHub assigned the same job to F after 300.552 s. F’s idle runner completed it. This establishes that takeover can occur; it does not guarantee takeover for every dispatch or measure all internal retries. |
| **H3: a registered idle runner can take a job after listener-session deletion** | **Confirmed.** | C’s runner accepted and successfully completed a job dispatched after C’s message session was deleted. |
| **H4: session DELETE and PATCH `enabled=false` are equivalent** | **Falsified for the tested API operations; a persisted false flag remains untested.** | The PATCH returned HTTP 200 with `enabled: true`; a fresh GET also returned `true`. D’s still-open session and idle runner received and ran the next job. The tested PATCH had no observable disabling effect. |

## Observed phase details

- **H1 — both listeners, no runners.** Both listeners existed before dispatch. Three jobs first appeared on A and one on B. Each produced direct `JobAssigned (0)` with no `JobAvailable`; the other listener had no duplicate or delayed per-job message. The losing listener’s statistics reflected only its own assignments. Four assignments later produced `JobCompleted: canceled` and a fresh direct `JobAssigned` on the original set, with 300.566–300.615 s between server assignment timestamps. No runner was registered; all jobs remained queued at cutoff and were then cancelled by the experiment.
- **H2 — dispatch after A’s session was already deleted, B with an idle runner.** Session DELETE on A succeeded at 09:59:48.279. A’s `enabled` remained true. B’s first runner was verified idle before dispatch; both jobs went directly to B, so neither shows takeover. B’s runner was ephemeral and took one job. Its replacement took the other before the CLI could sample it as idle, producing an instrumentation error. The B listener and a follow-up Jobs API snapshot independently recorded both successful completions.
- **H2 — proven prior assignment, then session deletion.** E first received job `142554997024` (broker UUID `98d6c777-1530-5737-949a-fcc5345bb864`) at server time 10:01:05.426391976Z. F was verified online and idle before E’s session was deleted at 10:01:13.500555148Z. E polled no further but its administrative statistics still showed one assigned job and zero registered runners through 10:05:47.687. F first saw the same job as direct `JobAssigned (0)` at 10:06:05.978006188Z server time, 292.477 seconds after session deletion. E's next administrative snapshot showed zero assigned jobs. F saw `JobStarted (0)` and `JobCompleted (0): succeeded`; the run stayed on workflow attempt 1. There was no E listener to receive E's cancellation message, so that event itself was not observed in this arm.
- **H2 — no runners, A’s session absent, B still polling.** The observation window was 1802.185 s. A’s peak sampled assigned count was 0. See the timeline for all B retries. These jobs test the no-consumer retry pattern; a delivery to B on first attempt says nothing about migration from A.
  - Job `142556184158`: 2 broker cancellations; reassignments 10:08:08.520075945Z (+300.582 s, B, request ID 0), 10:13:09.00772899Z (+300.488 s, B, request ID 0); workflow status at cutoff **queued**.
  - Job `142556184521`: 2 broker cancellations; reassignments 10:08:08.52010117Z (+300.582 s, B, request ID 0), 10:13:09.007750589Z (+300.488 s, B, request ID 0); workflow status at cutoff **queued**.
  - Each job had **three total assignments (two retries)**. The intervals were both about five minutes; they did not increase. After the second retry, B’s statistics stayed at two assignments and both jobs remained queued for another ~20 minutes, despite continued successful long polls. No third retry or automatic terminal outcome was observed. The final `JobCompleted: canceled` messages followed the experiment’s explicit workflow cancellation and are excluded from the retry counts.
- **H3 — C with a registered idle runner and no listener.** Runner idle was verified at 10:00:57.847; C’s session DELETE succeeded at 10:00:58.112; workflow dispatch requested at 10:00:59.943. C’s runner ran the job from 10:01:06 to 10:01:11 (Jobs API, second resolution) and succeeded. No C broker events were available with its session absent.
- **H4 — exact PATCH with listener kept open.** D had one registered idle runner. The SDK's PATCH transport sent exactly `{"enabled":false}` because the SDK request type does not expose this field. Response at 10:01:41.436: HTTP 200, `enabled: true`; GET at 10:01:41.722: `enabled: true`. D’s listener then received direct `JobAssigned`, `JobStarted` and `JobCompleted: succeeded` (all request ID 0), and the runner succeeded. No session fallback was attempted because the server did not reject the request at HTTP level. This trial cannot establish what the dispatcher would do if a false value could be persisted.

## Workflow job timelines

UTC on 2026-12-01. Broker message times shown are observation times; reassignment delays use GitHub’s `scaleSetAssignTime`. API numeric job IDs and broker UUIDs are correlated by workflow run and unique matrix job name. `—` means unobserved or inapplicable. A zero reassignment count for a job with a visible initial assignment is a lower bound.

| Phase | GitHub job ID | Dispatch | Broker events by scale set (`runnerRequestId`) | Reassignments observed / delay | Outcome at observation end |
|---|---:|---|---|---|---|
| H1 | 142551023488 | 09:54:15Z | 09:54:18.694323022Z A JobAssigned (0)<br>09:59:19.170136701Z A JobCompleted (0): canceled<br>09:59:19.170136701Z A JobAssigned (0) | 1 / 300.615 s | queued |
| H1 | 142551023272 | 09:54:15Z | 09:54:18.694323022Z A JobAssigned (0)<br>09:59:19.170136701Z A JobCompleted (0): canceled<br>09:59:19.170136701Z A JobAssigned (0) | 1 / 300.615 s | queued |
| H1 | 142551022720 | 09:54:15Z | 09:54:18.115777746Z A JobAssigned (0)<br>09:59:18.495453329Z A JobCompleted (0): canceled<br>09:59:19.170136701Z A JobAssigned (0) | 1 / 300.566 s | queued |
| H1 | 142551023398 | 09:54:15Z | 09:54:18.530609655Z B JobAssigned (0)<br>09:59:18.898873734Z B JobCompleted (0): canceled<br>09:59:19.606335685Z B JobAssigned (0) | 1 / 300.615 s | queued |
| H2-idle-B | 142554393581 | 10:00:00.265778Z | 10:00:05.137967723Z B JobAssigned (0)<br>10:00:12.35095034Z B JobStarted (0)<br>10:00:12.35095034Z B JobCompleted (0): succeeded | 0 | success on B; ran 10:00:06Z → 10:00:11Z |
| H2-idle-B | 142554393650 | 10:00:00.265778Z | 10:00:05.137967723Z B JobAssigned (0)<br>10:00:42.70141789Z B JobStarted (0)<br>10:00:42.70141789Z B JobCompleted (0): succeeded | 0 | success on B; ran 10:00:37Z → 10:00:42Z |
| H3-deleted-session | 142554984918 | 10:00:59.943443Z | — | — | success on C; ran 10:01:06Z → 10:01:11Z |
| H2-proven-assignment-1 | 142554997024 | 10:01:01.325512Z | 10:01:05.594924582Z E JobAssigned (0)<br>10:06:06.13249889Z F JobAssigned (0)<br>10:06:14.347339906Z F JobStarted (0)<br>10:06:14.347339906Z F JobCompleted (0): succeeded | 1 / 300.552 s | success on F; ran 10:06:07Z → 10:06:13Z |
| H4-patch-attempt | 142555394604 | 10:01:41.723192Z | 10:01:46.221908393Z D JobAssigned (0)<br>10:01:53.903447251Z D JobStarted (0)<br>10:01:53.903447251Z D JobCompleted (0): succeeded | 0 | success on D; ran 10:01:47Z → 10:01:53Z |
| H2-no-runner | 142556184158 | 10:03:03.369196Z | 10:03:08.103431932Z B JobAssigned (0)<br>10:08:08.446614191Z B JobCompleted (0): canceled<br>10:08:09.047790759Z B JobAssigned (0)<br>10:13:08.975382945Z B JobCompleted (0): canceled<br>10:13:09.599538564Z B JobAssigned (0) | 2 / 300.582 s, 300.488 s | queued |
| H2-no-runner | 142556184521 | 10:03:03.369196Z | 10:03:08.103431932Z B JobAssigned (0)<br>10:08:08.446614191Z B JobCompleted (0): canceled<br>10:08:09.047790759Z B JobAssigned (0)<br>10:13:08.975382945Z B JobCompleted (0): canceled<br>10:13:09.599538564Z B JobAssigned (0) | 2 / 300.582 s, 300.488 s | queued |

## Cleanup verification

Verified at 10:33:45.822770Z: the SDK list returned no test scale sets; the repo runner list returned no test runners; the branch-scoped Actions run list returned no runs; the matching-ref list returned no test branch; and the local process and file scans returned no runner processes, binaries, or release archive. Before deleting the scale sets, the runner list was checked and any remaining test runner would be removed. Run IDs deleted: 46622664831, 46622437922, 46622323649, 46622319646, 46622138147, 46621176757, 46620988307.
GitHub also returned HTTP 404 for the test workflow ID after branch deletion.

## Round 2 — New dispatch after session deletion

**GitHub did route newly queued jobs to X, even with no listener and no runners.** Arm A: **2/12** first placements inferred on X from timed increases in its assigned-job count; 2 later appeared on Y. Of the other jobs, 7 went directly to Y and 3 first appeared on Y only when it freed a slot. These counts characterize one scale-set pair and observation window, not a universal routing probability.
The optional session-toggle variant was not run because Arm A did not meet its 0/12 trigger.
**Arm B:** 5/5 first appeared on Y, 0/5 first routed to X by counter inference; 5/5 completed on Y. The Jobs API shows completion 7–13 s after job creation.

### Setup and observations

Same repository and default runner group as Round 1. Branch `grt2-1796121768-branch`, X `grt2-1796121768-x`, Y `grt2-1796121768-y`, shared label `grt2-1796121768-shared`. Every job had its own `workflow_dispatch` run and unique probe input. Y polled at capacity 8. X’s first session DELETE succeeded at 10:43:32.231030745Z. A fresh admin GET confirmed X still existed with `enabled=true` and zero registered runners. The admin GET does not expose an active-session field, so session absence is established by the successful SDK session DELETE and lack of a replacement until the optional toggle.
- **A:** 1910.4 s window, 261 X admin snapshots, maximum gap 8.9 s. X peaks: `{"totalAcquiredJobs":0,"totalAssignedJobs":2,"totalAvailableJobs":0,"totalBusyRunners":2,"totalIdleRunners":0,"totalRegisteredRunners":0,"totalRunningJobs":0}`; Y final statistics: `{"totalAcquiredJobs":0,"totalAssignedJobs":8,"totalAvailableJobs":0,"totalBusyRunners":8,"totalIdleRunners":0,"totalRegisteredRunners":0,"totalRunningJobs":0}`.
- **B:** 106.7 s window, 15 X admin snapshots, maximum gap 7.4 s. X peaks: `{"totalAcquiredJobs":0,"totalAssignedJobs":0,"totalAvailableJobs":0,"totalBusyRunners":0,"totalIdleRunners":0,"totalRegisteredRunners":0,"totalRunningJobs":0}`; Y final statistics: `{"totalAcquiredJobs":0,"totalAssignedJobs":0,"totalAvailableJobs":0,"totalBusyRunners":0,"totalIdleRunners":0,"totalRegisteredRunners":0,"totalRunningJobs":0}`.
X’s admin `totalBusyRunners` was nonzero even with zero registered runners. That counter does not establish that a runner existed; X-placement inference uses `totalAssignedJobs`, dispatch timing, and the absence of an immediate Y assignment.
The Arm A final Y admin snapshot counted busy runners despite zero registered runners. This is the same counter mismatch seen in Round 1; the busy count alone is not proof of real runners.
Y reached eight concurrent assignments, matching the advertised capacity. A-10, A-11 and A-12 first appeared on Y 50, 85 and 122 s after creation. Each arrived as Y went from 7 back to 8 in successive broker messages less than one second apart, after a different job’s cancellation freed a slot. X recorded no corresponding increase. These delays are consistent with waiting for capacity on Y; the observations cannot identify a transient X placement shorter than the polling interval.

### Retry comparison with Round 1

Arm A linked 2 jobs from X to Y and measured 18 Y→Y reassignments, 408.476–564.777 s apart. Y received 22 cancellation messages 300.473–300.620 s after the corresponding assignment. Thus the ~300.5 s hold from Round 1 still appeared; saturated Y had a longer wait between assignments. Round 1’s jobs stuck to their original healthy sets on first retry, and its E→F hop took 300.552 s for a job that was assigned before the listener disappeared.
While X’s session was absent, the experiment could not read X’s assignment/cancellation messages. The X column brackets what the admin samples show; quick X→X cycles between snapshots could not be distinguished from a continuing assignment. Delayed Y deliveries are directly observed and retain their job identities.
X's assigned count followed 0→1→2→1→0 with no later rise. The first decrement bracketed A-01’s Y assignment. The second decrement was sampled between 10:49:15.278 and 10:49:22.542 UTC, about 292–307 s after A-02’s inferred initial assignment. A-02 then appeared on Y 68–75 s after that decrement, when another Y cancellation freed a slot. Both Y deliveries were direct `JobAssigned` with `runnerRequestId: 0`.

### Per-job routing timeline

UTC on the experiment date. Dispatch is `created_at` from the Actions Jobs API (second resolution); broker assignments use `scaleSetAssignTime`. `Y +0.6 s` means 0.6 s from job creation. Each later delay is from the prior assignment. `—` means unobserved. X has no per-job broker timestamps while its listener is absent. Outcomes are at the observation cutoff, before explicit cleanup cancellation.

| Probe | Jobs API job ID | Dispatch | First assignment | Later assignments and delays | Outcome |
|---|---:|---|---|---|---|
| A-01 | 142579798257 | 10:43:40Z | X (inferred) 10:43:39.259753676Z–10:43:46.541664Z (≤6.542 s after creation) | Y 10:48:41.798129326Z (+295.256–302.538 s)<br>Y 10:56:42.38934203Z (+480.591 s) | queued |
| A-02 | 142580146460 | 10:44:16Z | X (inferred) 10:44:15.808869643Z–10:44:23.084326003Z (≤7.084 s after creation) | Y 10:50:30.155426285Z (+367.071–374.347 s)<br>Y 10:57:56.132418969Z (+445.977 s) | queued |
| A-03 | 142580481745 | 10:44:52Z | Y 10:44:53.371934576Z (+1.372 s) | Y 10:51:41.847653668Z (+408.476 s)<br>Y 10:58:42.887163731Z (+421.04 s) | queued |
| A-04 | 142580834768 | 10:45:29Z | Y 10:45:29.62439549Z (+0.624 s) | Y 10:52:55.608655375Z (+445.984 s)<br>Y 11:00:31.296459361Z (+455.688 s) | queued |
| A-05 | 142581185488 | 10:46:04Z | Y 10:46:05.268189582Z (+1.268 s) | Y 10:53:30.046723014Z (+444.779 s)<br>Y 11:01:06.908003628Z (+456.861 s) | queued |
| A-06 | 142581531227 | 10:46:40Z | Y 10:46:41.283876003Z (+1.284 s) | Y 10:53:42.336061602Z (+421.052 s)<br>Y 11:02:18.837912621Z (+516.502 s) | queued |
| A-07 | 142581878754 | 10:47:16Z | Y 10:47:17.202464687Z (+1.202 s) | Y 10:54:54.447374123Z (+457.245 s)<br>Y 11:03:31.246386454Z (+516.799 s) | queued |
| A-08 | 142582239026 | 10:47:54Z | Y 10:47:55.012541275Z (+1.013 s) | Y 10:55:30.698116681Z (+455.686 s)<br>Y 11:04:55.475309398Z (+564.777 s) | queued |
| A-09 | 142582568711 | 10:48:28Z | Y 10:48:29.502303667Z (+1.502 s) | Y 10:56:06.389211862Z (+456.887 s) | queued |
| A-10 | 142582911384 | 10:49:04Z | Y (capacity-delayed) 10:49:53.935986119Z (+49.936 s) | Y 10:57:18.315316704Z (+444.379 s) | queued |
| A-11 | 142583258472 | 10:49:41Z | Y (capacity-delayed) 10:51:05.85473893Z (+84.855 s) | Y 10:58:30.615660108Z (+444.761 s) | queued |
| A-12 | 142583599150 | 10:50:16Z | Y (capacity-delayed) 10:52:17.760610379Z (+121.761 s) | Y 10:59:54.985957649Z (+457.225 s) | queued |
| B-01 | 142598661487 | 11:16:49Z | Y 11:16:50.040019865Z (+1.040 s) | — | success on Y (11:16:51Z → 11:16:56Z) |
| B-02 | 142598827349 | 11:17:07Z | Y 11:17:07.722765806Z (+0.723 s) | — | success on Y (11:17:09Z → 11:17:14Z) |
| B-03 | 142599020340 | 11:17:27Z | Y 11:17:28.283489166Z (+1.283 s) | — | success on Y (11:17:30Z → 11:17:35Z) |
| B-04 | 142599213162 | 11:17:48Z | Y 11:17:49.014529538Z (+1.015 s) | — | success on Y (11:17:50Z → 11:18:01Z) |
| B-05 | 142599402409 | 11:18:09Z | Y 11:18:09.656926737Z (+0.657 s) | — | success on Y (11:18:11Z → 11:18:16Z) |

### Round 2 cleanup

Verified at 11:19:19.145226Z: no Round 2 scale sets, runner registrations, workflow runs, branch ref, runner processes, binaries, or release archive remained. The Round 2 workflow metadata lookup also returned HTTP 404.

Round 2 raw events: `messages-round2.jsonl`. The existing `job-events.csv` includes one added row per Round 2 job.
