#!/usr/bin/env python3
"""READ-ONLY rehearsal for leagues that are in the offseason (never merged).

Uses real finished games from earlier in the 2026 season, pretending their
reports are still missing, to confirm the light check works against the live sources.
"""
import sys
from datetime import datetime, timedelta, timezone

import requests
import fast_lane as fl

league = sys.argv[1].upper()
plan, adapter = fl.REGISTRY[league]
session = requests.Session()
now = datetime.now(timezone.utc)
stamp = (now - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%MZ")
candidates = []
if league == "WNBA":
    import wnba_monitor as mod
    for day in ("2026-08-20", "2026-08-25", "2026-09-05", "2026-09-12"):
        r = session.get(mod.SCOREBOARD, params={"dates": day.replace("-", ""), "limit": "100"}, timeout=25)
        r.raise_for_status()
        for e in r.json().get("events", []):
            if (e.get("status", {}).get("type", {}) or {}).get("completed"):
                candidates.append({"id": str(e["id"]), "date": day, "status": "Final", "start_time": stamp})
        if len(candidates) >= 4:
            break
elif league == "MLB":
    import monitor as mod
    for day in ("2026-09-15", "2026-09-20", "2026-09-26"):
        r = session.get(mod.API, params={"sportId": 1, "date": day, "gameTypes": "R"}, timeout=25)
        r.raise_for_status()
        for block in r.json().get("dates", []):
            for g in block.get("games", []):
                if g.get("status", {}).get("abstractGameState") == "Final":
                    candidates.append({"id": str(g["gamePk"]), "date": day, "status": "Final", "start_time": stamp})
        if len(candidates) >= 4:
            break
candidates = candidates[:4]
print(f"{league}: rehearsing with {len(candidates)} finished 2026 games: " + ", ".join(c["id"] for c in candidates))
assert candidates, "no finished games found to rehearse with"
hits = adapter.probe(candidates)
print(f"{league}: probe found reports for {len(hits)} of {len(candidates)}")
for k, v in hits.items():
    print("  ", k, v)
if league == "MLB" and len(hits) != len(candidates):
    sys.exit(1)           # MLB game data for finished games must be confirmable
