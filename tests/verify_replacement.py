"""Recheck a changed saved basketball gamebook from the exact scoreboard game."""
from datetime import date

import requests
from monitor import games_on as nba_games_on
from wnba_monitor import games_on as wnba_games_on


def verify_report(league, game, field, url):
    if field != "pdf_url":
        return False
    games_on = {"NBA": nba_games_on, "WNBA": wnba_games_on}[league]
    with requests.Session() as session:
        try:
            games = games_on(session, date.fromisoformat(game["date"]))
        except (requests.RequestException, ValueError, TypeError, KeyError):
            return False
    same_id = [row for row in games if str(row["id"]) == str(game["id"])]
    return len(same_id) == 1 and same_id[0].get("pdf_url") == url
