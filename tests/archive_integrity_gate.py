#!/usr/bin/env python3
"""Fail-closed prepublication archive gate shared by current and backfill jobs.

Compare the archive in the working tree to its immutable checkout baseline.
In particular, never publish a change that loses historical IDs or report links.
"""
import argparse
import json
import subprocess
import sys
from datetime import date
from pathlib import Path

# Executed as python tests/archive_integrity_gate.py; add repository root.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from archive import ArchiveIntegrityError, REPORT_KEYS, load_payload, validate_games

ALLOWED_ARCHIVES = {"archive.json", "wnba/archive.json"}


def verify_replacements(prior, proposed, source, verify_replacement):
    for game_id in prior.keys() & proposed.keys():
        before, after = prior[game_id], proposed[game_id]
        for field in REPORT_KEYS:
            url = after.get(field)
            if before.get(field) and url and url != before[field]:
                if verify_replacement is None or not verify_replacement(after, field, url):
                    raise ArchiveIntegrityError(
                        f"{source}: cannot verify replacement {field} for {game_id}"
                    )


def verify_change(old, new, source="archive", verify_replacement=None):
    prior = validate_games(old, f"{source}: Git baseline")
    proposed = validate_games(new, f"{source}: proposed publication")
    lost = sorted(set(prior) - set(proposed))
    if lost:
        raise ArchiveIntegrityError(
            f"{source}: publication would remove {len(lost)} archived games; "
            f"examples: {', '.join(lost[:5])}"
        )
    for game_id, game in prior.items():
        published = proposed[game_id]
        for field in REPORT_KEYS:
            if game.get(field) and not published.get(field):
                raise ArchiveIntegrityError(
                    f"{source}: publication would remove saved {field} for {game_id}"
                )
    verify_replacements(prior, proposed, source, verify_replacement)
    return len(prior), len(proposed)


def baseline_json(ref, path):
    try:
        return json.loads(subprocess.check_output(
            ["git", "show", f"{ref}:{path}"], text=True, stderr=subprocess.PIPE
        ))
    except (subprocess.CalledProcessError, ValueError, OSError) as exc:
        raise ArchiveIntegrityError(
            f"{path}: cannot verify the committed baseline; refusing publication"
        ) from exc


def validate_current(payload, league, path):
    games = validate_games(payload, path)
    field = "slug" if league == "NFL" else "id"
    for key, game in games.items():
        game_id = game.get(field)
        if (not game_id or str(game_id) != key
                or (field == "id" and not key.isascii())
                or (field == "id" and not key.isdigit())
                or not isinstance(game.get("label"), str) or not game["label"].strip()):
            raise ArchiveIntegrityError(f"{path}: invalid game identity or label for {key}")
        if date.fromisoformat(game["date"]).isoformat() != game["date"]:
            raise ArchiveIntegrityError(f"{path}: invalid game date for {key}")
    return games


def validate_live(path, baseline_ref, verify_replacement):
    from forward_only import ARCHIVES

    league = ARCHIVES[path]["league"]
    archive_path = Path(path)
    feed_path = archive_path.with_name("gamebooks.json")
    feed = load_payload(feed_path, "Proposed current feed")
    before = validate_games(baseline_json(baseline_ref, str(feed_path)), "Previous current feed")
    after = validate_current(feed, league, str(feed_path))
    verify_replacements(before, after, str(feed_path), verify_replacement)
    if league == "NFL":
        from nfl_pending import pending_games

        state = load_payload(Path("monitor-state.json"), "Proposed NFL pending state")
        if not isinstance(state, dict):
            raise ArchiveIntegrityError("NFL pending state must be an object")
        pending_games(state, {"games": []}, {"games": []})
    else:
        from pending_reports import read_queue

        read_queue(archive_path)


def main(path, baseline_ref="HEAD", live=False):
    if path not in ALLOWED_ARCHIVES:
        raise ArchiveIntegrityError("Only known archive paths may be checked")

    def verify_replacement(game, field, url):
        from forward_only import ARCHIVES
        from verify_replacement import verify_report

        return verify_report(ARCHIVES[path]["league"], game, field, url)

    baseline = baseline_json(baseline_ref, path)
    candidate = load_payload(Path(path), "Proposed archive")
    before, after = verify_change(baseline, candidate, path, verify_replacement)
    if live:
        validate_live(path, baseline_ref, verify_replacement)
    print(f"SAFE TO PUBLISH {path}: {before} previous archive games, {after} proposed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    parser.add_argument("--baseline-ref", default="HEAD")
    parser.add_argument("--live", action="store_true", help="Also validate the current feed and pending queue")
    args = parser.parse_args()
    try:
        main(args.archive, args.baseline_ref, args.live)
    except (ArchiveIntegrityError, ValueError, TypeError, KeyError, OSError) as exc:
        sys.exit(f"PUBLICATION BLOCKED: {exc}")
