#!/usr/bin/env python3
"""READ-ONLY rehearsal (throwaway branch, never merged).

Takes games whose reports are ALREADY published, pretends the report is missing,
and checks that the fast lane's light check finds exactly the same links against
the real sources.  Then runs the real wait loop once.  Writes nothing.
"""
import dataclasses
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import fast_lane as fl

league = sys.argv[1].upper()
plan, adapter = fl.REGISTRY[league]
FIELDS = {"NFL": ("pdf_url",), "NBA": ("pdf_url",), "WNBA": ("pdf_url",),
          "NHL": ("gs_url", "es_url"), "MLB": ("box_url", "plays_url", "boxscore_url", "play_url",
                                               "playbyplay_url", "link_verification")}[league]
LINKS = {"NFL": ("pdf_url",), "NBA": ("pdf_url",), "WNBA": ("pdf_url",),
         "NHL": ("gs_url", "es_url"), "MLB": ("box_url", "plays_url")}[league]

pool = fl.load_games(plan.feed) + fl.load_games(plan.archive)
done = [g for g in pool if g.get("date") and not adapter.needs_report(g)
        and all(g.get(f) for f in LINKS)]
done.sort(key=lambda g: g["date"], reverse=True)
sample, seen = [], set()
for g in done:
    if g[adapter.key] not in seen and len(sample) < 3:
        sample.append(g); seen.add(g[adapter.key])
print(f"{league}: rehearsing with {len(sample)} already-published games: "
      + ", ".join(f"{g[adapter.key]} ({g['date']})" for g in sample))
if not sample:
    print(f"{league}: nothing to rehearse with (offseason, empty feed and archive)")
    sys.exit(0)

expected = {g[adapter.key]: sorted(g[f] for f in LINKS) for g in sample}
now = datetime.now(timezone.utc)
pretend = []
for g in sample:
    q = {k: v for k, v in g.items() if k not in FIELDS}
    q["start_time"] = (now - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%MZ")
    q["status"] = g.get("status", "Final")
    assert adapter.needs_report(q), q
    pretend.append(q)

hits = adapter.probe(pretend)
got = {k: sorted(v) for k, v in hits.items()}
print("probe hits:", json.dumps(got, indent=1))
bad = [k for k in expected if got.get(k) != expected[k]]
if bad:
    print("MISMATCH for", bad)
    sys.exit(1)
print(f"{league}: probe found exactly the links already published for all {len(expected)} games")

short = dataclasses.replace(plan, interval=5, budget=60, grace=5)
result = fl.wait(short, adapter, pretend)
print("wait result:", json.dumps(result, indent=1))
if result["outcome"] != "found" or set(result["found"]) != set(expected):
    sys.exit(1)
print(f"{league}: end-to-end wait OK ({result['waited_seconds']}s)")
