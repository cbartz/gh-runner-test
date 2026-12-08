#!/usr/bin/env python3
"""Per-job routing table for round 4: dispatch → first placement on Y / on X (GARM)."""
import datetime
import json
import re
from collections import defaultdict
from pathlib import Path

RUN = Path(__file__).resolve().parent / "run"


def ts(value):
    value = value.rstrip("Z").split("+")[0]
    if "." in value:
        head, frac = value.split(".")
        value = f"{head}.{frac[:6]}"
    return datetime.datetime.fromisoformat(value)


def load_jsonl(path):
    for line in path.read_text().splitlines():
        try:
            yield json.loads(line)
        except json.JSONDecodeError:
            continue


def main():
    events = list(load_jsonl(RUN / "events.jsonl"))
    dispatches = [e for e in events if e["event"] == "dispatch"]

    on_y = defaultdict(list)
    for entry in load_jsonl(RUN / "y.jsonl"):
        if entry.get("event") != "poll":
            continue
        for msg in (entry.get("payload") or {}).get("body") or []:
            name = msg.get("jobDisplayName", "")
            sample = name.removeprefix("routing (").removesuffix(")")
            on_y[sample].append((msg["messageType"], msg.get("scaleSetAssignTime"), entry["timestamp"]))

    on_x = defaultdict(list)
    garm_pattern = re.compile(r'^time=(\S+) .*msg="(job available|new job assigned|job started|job completed)".*job_name="routing \(([^)]+)\)"')
    capacities = []
    for line in (RUN / "garm.log").read_text().splitlines():
        if match := garm_pattern.search(line):
            on_x[match.group(3)].append((match.group(2), match.group(1)))
        elif 'msg="getting message"' in line:
            capacities.append((line.split(" ", 1)[0][5:], re.search(r"max_runners=(\d+)", line).group(1)))

    print("X poll capacity changes (GARM):")
    last = None
    for stamp, cap in capacities:
        if cap != last:
            print(f"  {stamp} max_runners={cap}")
            last = cap

    print("\nphase sample  first-on-Y(s)  Y-assignments  X-messages")
    for d in dispatches:
        sent = ts(d["dispatchedAt"])
        sample = d["sample"]
        assigned = [m for m in on_y.get(sample, []) if m[0] == "JobAssigned"]
        first_y = f"{(ts(assigned[0][1]) - sent).total_seconds():7.1f}" if assigned else "      -"
        x_msgs = ", ".join(f"{kind}@+{(ts(at) - sent).total_seconds():.0f}s" for kind, at in on_x.get(sample, [])) or "-"
        print(f"{d['phase']:5} {sample.removeprefix(sample.rsplit('-', 2)[0] + '-'):7} {first_y:>13}  {len(assigned):13}  {x_msgs}")

    for e in events:
        if e["event"] in ("x_updated", "y_stopped", "window_start"):
            print(e["timestamp"], e["event"], {k: v for k, v in e.items() if k not in ("event", "timestamp")})


if __name__ == "__main__":
    main()
