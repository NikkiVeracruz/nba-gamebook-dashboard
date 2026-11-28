import json,tempfile,unittest
from pathlib import Path
from datetime import date
from unittest.mock import patch
import archive
import pending_reports as p
import forward_only
import three_day_window as w

class PendingTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.path=self.root/"archive.json"
        self.feed=self.root/"gamebooks.json"
        self.queue=self.root/"pending-games.json"
        self.path.write_text('{"games":[]}')
        self.queue.write_text('{"games":{}}')
        self.game={"id":"1234567890","date":"2026-11-24","label":"Away @ Home","status":"Final"}
        self.today=date(2026,11,26)
        self.days=[date(2026,11,25),self.today,date(2026,11,27)]
        for mod in (p,forward_only):
            self.addCleanup(patch.stopall)
        patch.object(forward_only,"ROOT",self.root).start()
    def policy(self,league):
        return patch.dict(forward_only.ARCHIVES,{"archive.json":{"league":league,"cutoff":"2026-11-22"}},clear=True)
    def test_rollover_all_four_leagues(self):
        for league in ("NBA","WNBA","NHL","MLB"):
            with self.subTest(league=league),self.policy(league):
                self.path.write_text('{"games":[]}')
                self.queue.write_text('{"games":{}}')
                self.feed.write_text(json.dumps({"games":[self.game]}))
                w.archive_outgoing_games(self.feed,self.path,self.days,archive)
                self.assertEqual(json.loads(self.path.read_text())["games"],[])
                self.assertIn(self.game["id"],p.read_queue(self.path))
                self.assertEqual(len(p.outstanding_pending(self.path,self.today,7)),1)
    def test_recovery_requires_fresh_complete_identity(self):
        with self.policy("NBA"):
            p.retain_outgoing(self.path,[self.game],{"games":[]},self.days[0])
            wrong={**self.game,"label":"Wrong @ Home","pdf_url":"https://example.invalid/wrong.pdf"}
            self.assertEqual(p.recover("NBA",self.path,"recent",self.today,object(),archive,fetch=lambda *a:[wrong]),0)
            self.assertIn(self.game["id"],p.read_queue(self.path))
            good={**self.game,"pdf_url":"https://statsdmz.nba.com/pdfs/20261124/20261124_AAAHHH_book.pdf"}
            self.assertEqual(p.recover("NBA",self.path,"recent",self.today,object(),archive,fetch=lambda *a:[good]),1)
            self.assertEqual(p.read_queue(self.path),{})
            self.assertEqual(json.loads(self.path.read_text())["games"],[good])
    def test_nhl_partial_and_mlb_unverified_stay_pending(self):
        for league,partial in (("NHL",{"gs_url":"https://www.nhl.com/gs"}),("MLB",{"box_url":"https://www.mlb.com/gameday/1234567890/box-score","plays_url":"https://www.mlb.com/gameday/1234567890/play-by-play"})):
            with self.subTest(league=league),self.policy(league):
                self.path.write_text('{"games":[]}')
                self.queue.write_text('{"games":{}}')
                p.retain_outgoing(self.path,[{**self.game,**partial}],{"games":[]},self.days[0])
                self.assertEqual(p.recover(league,self.path,"recent",self.today,object(),archive,fetch=lambda *a:[{**self.game,**partial}]),0)
                self.assertEqual(json.loads(self.path.read_text())["games"],[])
                self.assertIn(self.game["id"],p.read_queue(self.path))
    def test_cutoff_and_future_do_not_seed(self):
        with self.policy("NBA"):
            p.retain_outgoing(self.path,[{**self.game,"date":"2026-11-21"},{**self.game,"date":"2026-11-29"}],{"games":[]},self.days[0])
            self.assertEqual(p.read_queue(self.path),{})
    def test_corrupt_queue_fails_closed(self):
        with self.policy("NBA"):
            self.queue.write_text("{bad")
            self.feed.write_text(json.dumps({"games":[self.game]}))
            with self.assertRaises(ValueError):
                w.archive_outgoing_games(self.feed,self.path,self.days,archive)
            self.assertEqual(json.loads(self.path.read_text())["games"],[])
