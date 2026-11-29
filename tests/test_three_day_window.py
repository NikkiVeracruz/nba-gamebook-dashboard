"""Verify exactly three Eastern dates and protected archive rollover."""
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import archive
import three_day_window as win


class ThreeDayWindowTests(unittest.TestCase):
    def test_before_three_am_retains_prior_reporting_day(self):
        before = datetime(2026, 11, 23, 7, 59, tzinfo=timezone.utc)
        self.assertEqual(
            [x.isoformat() for x in win.three_days(before)],
            ["2026-11-21", "2026-11-22", "2026-11-23"],
        )

    def test_three_am_rolls_forward_exactly_one_date(self):
        at = datetime(2026, 11, 23, 8, 0, tzinfo=timezone.utc)
        self.assertEqual(
            [x.isoformat() for x in win.three_days(at)],
            ["2026-11-22", "2026-11-23", "2026-11-24"],
        )

    def test_dst_start_keeps_three_am_local(self):
        before = datetime(2027, 3, 14, 6, 59, tzinfo=timezone.utc)
        after = datetime(2027, 3, 14, 7, 0, tzinfo=timezone.utc)
        self.assertEqual(win.reporting_day(before), date(2027, 3, 13))
        self.assertEqual(win.reporting_day(after), date(2027, 3, 14))

    def test_dst_end_keeps_three_am_local(self):
        before = datetime(2026, 11, 1, 7, 59, tzinfo=timezone.utc)
        after = datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc)
        self.assertEqual(win.reporting_day(before), date(2026, 10, 31))
        self.assertEqual(win.reporting_day(after), date(2026, 11, 1))

    def test_year_and_month_boundary(self):
        now = datetime(2027, 1, 1, 14, tzinfo=timezone.utc)
        self.assertEqual(
            [d.isoformat() for d in win.three_days(now)],
            ["2026-12-31", "2027-01-01", "2027-01-02"],
        )

    def test_unusual_games_visible_even_in_offseason(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "calendar.json"
            days = [date(2027, 4, 19), date(2027, 4, 20), date(2027, 4, 21)]
            path.write_text(json.dumps({"game_days": ["2027-04-21"]}))
            self.assertTrue(win.scheduled_games_in_window(path, days))
            self.assertFalse(win.scheduled_games_in_window(
                path, [date(2027, 4, 22), date(2027, 4, 23), date(2027, 4, 24)]
            ))

    def test_naive_datetime_rejected(self):
        with self.assertRaises(ValueError):
            win.three_days(datetime(2026, 11, 23, 3))

    def test_archive_before_removing_oldest_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            feed = root / "gamebooks.json"
            saved = root / "archive.json"
            old = {"id": "old", "date": "2026-11-21", "label": "Old game",
                   "pdf_url": "https://statsdmz.nba.com/pdfs/old.pdf"}
            keep = {"id": "keep", "date": "2026-11-22", "label": "Today"}
            feed.write_text(json.dumps({"games": [old, keep]}))
            saved.write_text(json.dumps({"games": [
                {"id": "previous", "date": "2026-11-20", "label": "Previous game",
                 "pdf_url": "https://statsdmz.nba.com/pdfs/previous.pdf"}
            ]}))
            days = [date(2026, 11, 22), date(2026, 11, 23), date(2026, 11, 24)]
            self.assertEqual(
                win.archive_outgoing_games(feed, saved, days, archive), 1)
            archived = json.loads(saved.read_text())
            ids = {g["id"] for g in archived["games"]}
            self.assertEqual(ids, {"old", "previous"})
            self.assertEqual(
                next(g for g in archived["games"] if g["id"] == "old")["pdf_url"],
                old["pdf_url"])
            before_second = saved.read_text()
            self.assertEqual(
                win.archive_outgoing_games(feed, saved, days, archive), 1)
            self.assertEqual(saved.read_text(), before_second)

    def test_corrupt_archive_refuses_feed_pruning(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            feed, saved = root / "gamebooks.json", root / "archive.json"
            feed.write_text(json.dumps({"games": [
                {"id": "old", "date": "2026-11-21", "label": "Old game"}
            ]}))
            saved.write_text("{ invalid json")
            original = feed.read_text()
            days = [date(2026, 11, 22), date(2026, 11, 23), date(2026, 11, 24)]
            with self.assertRaises(archive.ArchiveIntegrityError):
                win.archive_outgoing_games(feed, saved, days, archive)
            self.assertEqual(feed.read_text(), original)



class CompetitionMetadataTests(unittest.TestCase):
    def test_scoreboard_metadata_retained_without_changing_report_eligibility(self):
        from unittest.mock import Mock
        import monitor
        import wnba_monitor
        for mod, cup, expected in [(monitor, "Emirates NBA Cup - Group Play", "nba_cup"),
                                   (wnba_monitor, "Commissioner's Cup", "commissioners_cup")]:
            for season, headline, want in [(1, "", "preseason"), (2, "", "regular_season"),
                                           (3, "", "playoffs"), (2, cup, expected),
                                           (2, "All-Star Game", "nba_all_star" if mod is monitor else "wnba_all_star"),
                                           (None, "", None)]:
                with self.subTest(module=mod.__name__, season=season, headline=headline):
                    event = {"id": "123", "season": {"type": season},
                             "status": {"type": {"completed": False, "description": "Scheduled"}},
                             "competitions": [{"notes": [{"headline": headline}],
                                 "competitors": [{"homeAway": "away", "team": {"abbreviation": "ABC"}},
                                                 {"homeAway": "home", "team": {"abbreviation": "XYZ"}}]}]}
                    session = Mock()
                    session.get.return_value.json.return_value = {"events": [event]}
                    with patch.object(mod, "valid_pdf") as pdf:
                        games = mod.games_on(session, date(2026, 11, 28))
                        pdf.assert_not_called()
                    self.assertEqual(len(games), 1)
                    self.assertEqual(games[0].get("competition"), want)
                    self.assertNotIn("pdf_url", games[0])
                    if want:
                        archived = archive.build_archive({"games": games}, {"games": []})
                        self.assertEqual(archived["games"][0]["competition"], want)

class ReferenceMetadataTests(unittest.TestCase):
    def test_final_score_and_period_totals_are_retained_only_for_final(self):
        import monitor
        import wnba_monitor
        for mod in (monitor,wnba_monitor):
            g={}
            a={"score":"10","linescores":[{"value":2},{"value":8}]}
            h={"score":"12","linescores":[{"value":4},{"value":8}]}
            event={"date":"2026-11-28T20:00Z"}
            comp={"neutralSite":True,"venue":{"fullName":"Arena","address":{"city":"London","country":"England"}}}
            status={"completed":True,"state":"post","name":"STATUS_FINAL"}
            mod.retain_reference(g,event,comp,a,h,status)
            self.assertEqual((g["away_score"],g["home_score"]),(10,12))
            self.assertEqual(g["period_scores"],{"away":[2,8],"home":[4,8]})
            self.assertTrue(g["neutral_site"])
            self.assertTrue(g["international_game"])
            wrong={}
            mod.retain_reference(wrong,event,comp,dict(a,score="11"),h,status)
            self.assertNotIn("period_scores",wrong)
            pending={}
            mod.retain_reference(pending,event,comp,a,h,{"state":"in","completed":False})
            self.assertNotIn("away_score",pending)
            self.assertNotIn("period_scores",pending)

if __name__ == "__main__":
    unittest.main()
