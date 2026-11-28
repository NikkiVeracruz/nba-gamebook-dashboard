"""Operational queue for previously observed outgoing games, separate from public archives."""
import json
import logging
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from forward_only import ARCHIVES, configured, complete, ROOT

LOG = logging.getLogger("pending-reports")

def queue_path(archive_path):
    return Path(archive_path).with_name("pending-games.json")

def read_queue(archive_path):
    policy = configured(archive_path)
    if policy is None:
        return {}
    path = queue_path(archive_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    games = payload.get("games")
    if not isinstance(games, dict):
        raise ValueError("Invalid pending games queue: " + str(path))
    for gid, game in games.items():
        if (not isinstance(game, dict) or str(game.get("id")) != gid
                or not gid.isdigit() or not game.get("label")
                or date.fromisoformat(game["date"]).isoformat() != game["date"]
                or game["date"] < policy["cutoff"]):
            raise ValueError("Invalid pending game identity: " + gid)
    return games

def write_queue(archive_path, games):
    from archive import atomic_write_json
    path = queue_path(archive_path)
    if read_queue(archive_path) != games:
        atomic_write_json(path, {"games": games})

def same_match(a, b):
    return str(a.get("id")) == str(b.get("id")) and a.get("label") == b.get("label")

def canceled(game):
    status = str(game.get("status", "")).strip().lower()
    return status in ("canceled", "cancelled", "canc", "cancelled: rain", "canceled: rain")

def prune(queue, archive, league):
    for game in archive["games"]:
        gid = str(game.get("id", ""))
        if gid in queue and complete(game, league):
            if not same_match(queue[gid], game):
                raise ValueError("Archive/pending identity conflict: " + gid)
            # Official archive may contain a rescheduled date for this same game.
            queue.pop(gid)
    return queue

def retain_outgoing(archive_path, outgoing, archive, first_day):
    policy = configured(archive_path)
    if policy is None:
        return
    league = policy["league"]
    queue = prune(read_queue(archive_path), archive, league)
    for game in outgoing:
        if not policy["cutoff"] <= game["date"] < first_day.isoformat():
            continue
        gid = str(game.get("id", ""))
        if not gid.isdigit() or not game.get("label"):
            raise ValueError("Invalid outgoing game identity")
        if gid in queue and not same_match(queue[gid], game):
            raise ValueError("Outgoing/pending identity conflict: " + gid)
        if canceled(game):
            LOG.info("Explicit cancellation: %s", gid)
            queue.pop(gid, None)
            continue
        if complete(game, league):
            # Archive is written before the live feed is removed. Do not
            # remove a previous pending record until archive confirms it.
            continue
        old = queue.get(gid, {})
        if old and old["date"] != game["date"]:
            # A verified live schedule can reschedule the same ID. Old
            # date-specific reports must not carry across dates.
            old = {}
        queue[gid] = {**old, **game}
    write_queue(archive_path, prune(queue, archive, league))

def outstanding_pending(archive_path, today, max_age=None):
    policy = configured(archive_path)
    if policy is None:
        return []
    from archive import load_payload
    queue = prune(read_queue(archive_path), load_payload(Path(archive_path), "archive"), policy["league"])
    return [g for g in queue.values() if not canceled(g) and
            date.fromisoformat(g["date"]) < today and
            (max_age is None or (today-date.fromisoformat(g["date"])).days <= max_age)]

def fresh_games(league, session, day):
    import importlib
    if league in ("NBA", "WNBA"):
        module = importlib.import_module("monitor" if league == "NBA" else "wnba_monitor")
        return module.games_on(session, day)
    if league == "NHL":
        return importlib.import_module("monitor").get_games(session, day)
    if league == "MLB":
        from mlb_policy import GAME_TYPES, game_category, official_links, validate_game_data
        response = session.get("https://statsapi.mlb.com/api/v1/schedule",
            params={"sportId":1,"date":day.isoformat(),"hydrate":"team","gameTypes":GAME_TYPES},timeout=25)
        response.raise_for_status()
        blocks = response.json().get("dates")
        if not isinstance(blocks,list):
            raise ValueError("Invalid MLB schedule")
        result = []
        for block in blocks:
            if block.get("date") != day.isoformat():
                continue
            for game in block.get("games", []):
                pk = game.get("gamePk")
                if not isinstance(pk,int):
                    continue
                teams = game["teams"]
                item = {"id":str(pk),"date":day.isoformat(),
                    "label":teams["away"]["team"]["name"]+" @ "+teams["home"]["team"]["name"],
                    "status":game["status"]["detailedState"],"game_type":game.get("gameType"),
                    "competition":game_category(game.get("gameType"))}
                if game["status"].get("abstractGameState") == "Final":
                    valid, reason = validate_game_data(session, pk)
                    if valid:
                        item.update(official_links(pk), link_verification="verified_api")
                    else:
                        LOG.info("MLB report not verified %s: %s",pk,reason)
                result.append(item)
        return result
    raise ValueError("Unsupported league " + league)

def recover(league, archive_path, scope, today, session, archive_module, fetch=fresh_games):
    """Retry exact previously tracked IDs; publish only fresh complete official reports."""
    path = Path(archive_path)
    history = archive_module.load_payload(path, "original archive")
    queue = prune(read_queue(path), history, league)
    from three_day_window import three_days
    # Preserve the original 7-day urgent/older daily policy; do not backfill.
    cutoff = today - timedelta(days=2)
    candidates = [g for g in queue.values() if not canceled(g)
                  and date.fromisoformat(g["date"]) <= cutoff
                  and ((today-date.fromisoformat(g["date"])).days <= 7) == (scope=="recent")]
    candidates.sort(key=lambda g:(g.get("_retry_at",""),g["date"],str(g["id"])))
    # Bound requests by date; round-robin retry timestamps prevent starvation.
    selected = candidates[:8 if scope=="recent" else 4]
    cache = {}
    recovered = []
    import requests
    for old in selected:
        gid = str(old["id"])
        day = date.fromisoformat(old["date"])
        queue[gid]["_retry_at"] = datetime.now(timezone.utc).isoformat()
        if day not in cache:
            try:
                cache[day] = fetch(league,session,day)
            except (requests.RequestException,ValueError,KeyError,TypeError) as exc:
                LOG.warning("%s pending date unavailable %s: %s",league,day,exc)
                cache[day] = None
        matches = [g for g in (cache[day] or []) if str(g.get("id"))==gid]
        if len(matches)!=1:
            LOG.warning("%s pending ID %s has %d exact matches; retained",league,gid,len(matches))
            continue
        latest=matches[0]
        if not same_match(old,latest) or latest.get("date")!=old["date"]:
            LOG.warning("%s pending identity conflict %s; retained",league,gid)
            continue
        if canceled(latest):
            LOG.info("%s confirmed cancellation %s",league,gid)
            queue.pop(gid)
        elif complete(latest,league):
            recovered.append(latest)
        else:
            # Only fresh status/metadata and verified reports from the exact
            # source are accepted. Never combine partial data into a public
            # archive entry unless the fresh complete report check passes.
            queue[gid] = {**old, **latest, "_retry_at":queue[gid]["_retry_at"]}
    if recovered:
        output=archive_module.build_archive({"games":recovered},history)
        archive_module.atomic_write_json(path,output)
        history=archive_module.load_payload(path,"archive after recovery")
        queue=prune(queue,history,league)
    write_queue(path,queue)
    print(f"{league}: pending {scope} checked {len(selected)}; recovered {len(recovered)}; retained {len(queue)}")
    return len(recovered)
