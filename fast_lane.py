#!/usr/bin/env python3
"""Game-night fast lane: an accelerator for the existing gamebook monitor.

The normal monitor is scheduled every five minutes, but GitHub starts scheduled
runs "when it has capacity", which on this project has meant a real gap of about
an hour between checks.  Official reports are usually posted at about the time a
game ends, so the board could trail the source by 30+ minutes.

The fast lane does NOT replace or change the normal monitor.  Inside a workflow
run, just before the normal monitor starts, it looks at the current feed.  If a
game is inside its "finishing" window and its official report is still missing,
it waits (checking read-only about once a minute, or every two minutes for NFL)
and, as soon as the report exists, hands over to the unchanged monitor, archive
and publish steps.  A second small step then asks for one follow-up run while
more games are still finishing.

Safety rules (each is covered by tests):
  * Read-only: it never writes the feed, archive or state files.
  * Fail-open: any error means "stop waiting and run the normal pipeline".
  * Bounded: one wait lasts at most BUDGET seconds, and follow-ups are only
    requested while a game is inside its finishing window.
  * Polite: one light status request per check, plus one request per report
    that is actually due; reports that already exist are never re-probed.
  * Idle days, failure e-mails, schedules and archive protections are untouched.

Usage:
  python fast_lane.py wait  <LEAGUE>   # before the monitor; always exits 0
  python fast_lane.py chain <LEAGUE>   # after publishing; writes chain=true|false
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

UTC = timezone.utc
MAX_PROBE_FAILURES = 4
LEAD = timedelta(minutes=20)       # start watching a little before a window opens


@dataclass(frozen=True)
class Plan:
    league: str
    feed: str
    archive: str
    opens: timedelta       # window opens this long after the scheduled start
    closes: timedelta      # window closes this long after the scheduled start
    interval: int          # seconds between checks
    budget: int            # longest single wait, in seconds
    grace: int             # extra seconds to wait for near-simultaneous reports


def say(message):
    print(message, flush=True)


def parse_time(value):
    """Timezone-aware UTC time from a feed value such as 2026-12-11T01:15Z."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else None


def load_games(path):
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    games = payload.get("games") if isinstance(payload, dict) else None
    return [g for g in games if isinstance(g, dict)] if isinstance(games, list) else []


def window_state(game, now, plan):
    """'open', 'soon' (opens within LEAD), or None."""
    start = parse_time(game.get("start_time"))
    if start is None:
        return None
    opens, closes = start + plan.opens, start + plan.closes
    if opens <= now <= closes:
        return "open"
    if opens - LEAD <= now < opens:
        return "soon"
    return None


def watch_list(games, now, plan, adapter, skip=()):
    """Games whose report is still missing and that are finishing about now."""
    result = []
    for game in games:
        key = game.get(adapter.key)
        if not key or key in skip or not adapter.needs_report(game):
            continue
        state = window_state(game, now, plan)
        if state:
            result.append((state, game))
    return result


def wait(plan, adapter, games, *, now_fn=None, sleep_fn=time.sleep, log=say):
    """Wait read-only until a missing report appears; never raises."""
    now_fn = now_fn or (lambda: datetime.now(UTC))
    began = now_fn()
    found = {}                      # key -> list of newly verified links
    first_found = None
    failures = 0
    checks = 0
    outcome = "idle"
    while True:
        now = now_fn()
        if (now - began).total_seconds() >= plan.budget:
            outcome = "found" if found else "budget"
            break
        if first_found is not None and (now - first_found).total_seconds() >= plan.grace:
            outcome = "found"
            break
        watching = watch_list(games, now, plan, adapter, skip=found)
        if not watching:
            outcome = "found" if found else ("idle" if not checks else "window_closed")
            break
        due = [g for state, g in watching if state == "open"]
        if due:
            try:
                hits = adapter.probe(due) or {}
                failures = 0
            except Exception as exc:        # fail open: never block the monitor
                failures += 1
                hits = {}
                log(f"::warning::{plan.league} fast lane check failed ({type(exc).__name__}): {exc}")
                if failures >= MAX_PROBE_FAILURES:
                    outcome = "probe_failing"
                    break
            checks += 1
            for key, links in hits.items():
                found[key] = list(links)
                log(f"{plan.league} fast lane: report available for {key}")
            if hits and first_found is None:
                first_found = now_fn()
            if hits and not watch_list(games, now_fn(), plan, adapter, skip=found):
                outcome = "found"           # nothing else is waiting; hand over now
                break
        pause = plan.interval
        if first_found is not None:
            # Near-simultaneous finishes: look again a few times, briefly, then hand over.
            left = plan.grace - (now_fn() - first_found).total_seconds()
            pause = max(1, min(plan.interval, max(10, plan.grace // 3), left))
        sleep_fn(pause)
    waited = (now_fn() - began).total_seconds()
    log(f"{plan.league} fast lane: {outcome}; waited {waited:.0f}s over {checks} checks; "
        f"{len(found)} new report(s)")
    return {"league": plan.league, "outcome": outcome, "waited_seconds": round(waited),
            "checks": checks, "found": found, "began": began.isoformat()}


def result_path():
    return Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()) / "fast_lane.json"


def decide_chain(plan, adapter, result, now=None):
    """Return (chain?, reason) using the files as they are after publishing."""
    now = now or datetime.now(UTC)
    current = load_games(plan.feed) + load_games(plan.archive)
    by_key = {}
    for game in current:
        by_key.setdefault(game.get(adapter.key), []).append(game)
    for key, links in (result.get("found") or {}).items():
        values = {v for game in by_key.get(key, []) for v in game.values() if isinstance(v, str)}
        if not links or not all(link in values for link in links):
            return False, f"{key}: report seen by the fast lane is not yet on the board; leaving it to the normal schedule"
    if watch_list(load_games(plan.feed), now, plan, adapter):
        return True, "games are still finishing; requesting one follow-up watch"
    return False, "no game is currently finishing"


def write_output(name, value):
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a", encoding="utf-8") as stream:
            stream.write(f"{name}={value}\n")


def cli(registry, argv):
    """registry maps a league name to (Plan, adapter)."""
    leagues = "|".join(sorted(registry))
    if len(argv) != 3 or argv[1] not in ("wait", "chain") or argv[2].upper() not in registry:
        raise SystemExit(f"Usage: fast_lane.py wait|chain {leagues}")
    league = argv[2].upper()
    plan, adapter = registry[league]
    path = result_path().with_name(f"fast_lane_{league.lower()}.json")
    if argv[1] == "wait":
        try:
            result = wait(plan, adapter, load_games(plan.feed))
        except Exception as exc:            # belt and braces: never block the monitor
            say(f"::warning::{league} fast lane stopped: {exc}")
            result = {"league": league, "outcome": "error", "found": {}}
        try:
            path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            say(f"::warning::Could not save fast-lane result: {exc}")
        # After a real wait the checkout is old; the workflow refreshes it before the monitor runs.
        write_output("waited", "true" if result.get("waited_seconds", 0) >= 30 else "false")
        return 0
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(result, dict) or result.get("league") != league:
            result = {"found": {}}
    except (OSError, ValueError):
        result = {"found": {}}
    chain, reason = decide_chain(plan, adapter, result)
    say(f"{league} fast lane follow-up: {'yes' if chain else 'no'} - {reason}")
    write_output("chain", "true" if chain else "false")
    return 0


# --------------------------------------------------------------------------
# NBA and WNBA: start + 1h45 .. + 6h.  Reports were already posted by the time
# the board first showed "Final" for 67 of 69 NBA games, so the lag is detection.
# --------------------------------------------------------------------------
STOPPED = ("postpon", "cancel")


class BasketballAdapter:
    key = "id"

    def __init__(self, league, module, code_function):
        self.league = league
        self.module = module
        self.code_function = code_function

    def needs_report(self, game):
        from adaptive_monitor import reports_missing
        text = (str(game.get("status", "")) + " " + str(game.get("exceptional_status", ""))).lower()
        return reports_missing(game, self.league) and not any(word in text for word in STOPPED)

    def probe(self, games, session=None):
        """Scoreboard once per game date; fetch a PDF only for finished games still waiting."""
        import importlib
        mod = importlib.import_module(self.module)
        code = getattr(mod, self.code_function)
        if session is None:
            import requests
            session = requests.Session()
            session.headers.update(mod.HEADERS)
        wanted = {str(g["id"]): g for g in games}
        hits = {}
        for day in sorted({g["date"] for g in games if g.get("date")}):
            day_date = datetime.fromisoformat(day).date()
            response = session.get(mod.SCOREBOARD, params={"dates": day_date.strftime("%Y%m%d"),
                                                          "limit": "100"}, timeout=25)
            response.raise_for_status()
            for event in response.json().get("events", []):
                gid = str(event.get("id", ""))
                if gid not in wanted or wanted[gid].get("date") != day:
                    continue
                if not bool(((event.get("status") or {}).get("type") or {}).get("completed")):
                    continue
                competitors = ((event.get("competitions") or [{}])[0]).get("competitors", [])
                away = next((c for c in competitors if c.get("homeAway") == "away"), None)
                home = next((c for c in competitors if c.get("homeAway") == "home"), None)
                if not away or not home:
                    continue
                away_code = code((away.get("team") or {}).get("abbreviation", ""))
                home_code = code((home.get("team") or {}).get("abbreviation", ""))
                if not (away_code.isalpha() and home_code.isalpha()
                        and len(away_code) == 3 and len(home_code) == 3):
                    continue
                url = (f"{mod.PDF_BASE}/{day_date:%Y%m%d}/"
                       f"{day_date:%Y%m%d}_{away_code}{home_code}_book.pdf")
                if mod.valid_pdf(session, url):
                    hits[gid] = [url]
        return hits


REGISTRY = {
    "NBA": (Plan("NBA", "gamebooks.json", "archive.json",
                 opens=timedelta(hours=1, minutes=45), closes=timedelta(hours=6),
                 interval=60, budget=20 * 60, grace=45),
            BasketballAdapter("NBA", "monitor", "nba_code")),
    "WNBA": (Plan("WNBA", "wnba/gamebooks.json", "wnba/archive.json",
                  opens=timedelta(hours=1, minutes=45), closes=timedelta(hours=6),
                  interval=60, budget=20 * 60, grace=45),
             BasketballAdapter("WNBA", "wnba_monitor", "wnba_code")),
}

if __name__ == "__main__":
    raise SystemExit(cli(REGISTRY, sys.argv))
