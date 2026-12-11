"""Fast-lane safety tests: bounded, read-only, fail-open and chain decisions."""
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import fast_lane as fl

UTC = timezone.utc
T0 = datetime(2026, 12, 11, 1, 15, tzinfo=UTC)          # a scheduled start


class Clock:
    def __init__(self, now):
        self.now = now
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += timedelta(seconds=seconds)


class FakeAdapter:
    key = "id"

    def __init__(self, hits_on_check=None, boom=False):
        self.hits_on_check = hits_on_check or {}     # check number -> {key: [links]}
        self.boom = boom
        self.calls = []

    def needs_report(self, game):
        return not game.get("report")

    def probe(self, games):
        self.calls.append([g["id"] for g in games])
        if self.boom:
            raise RuntimeError("source unavailable")
        return self.hits_on_check.get(len(self.calls), {})


def plan(**overrides):
    values = dict(league="TST", feed="feed.json", archive="archive.json",
                  opens=timedelta(hours=2), closes=timedelta(hours=6),
                  interval=60, budget=600, grace=45)
    values.update(overrides)
    return fl.Plan(**values)


def game(key="g1", start=T0, **extra):
    return {"id": key, "start_time": start.strftime("%Y-%m-%dT%H:%MZ"), **extra}


def quiet(function, *args, **kwargs):
    with contextlib.redirect_stdout(io.StringIO()) as out:
        value = function(*args, **kwargs)
    return value, out.getvalue()


class TimeAndWindowTests(unittest.TestCase):
    def test_parses_feed_time_formats_and_rejects_bad_ones(self):
        self.assertEqual(fl.parse_time("2026-12-11T01:15Z"), T0)
        self.assertEqual(fl.parse_time("2026-12-11T01:15:00Z"), T0)
        self.assertEqual(fl.parse_time("2026-12-10T20:15:00-05:00"), T0)
        for bad in (None, "", "tomorrow", "2026-12-11T01:15", 12345):
            self.assertIsNone(fl.parse_time(bad))

    def test_window_states(self):
        p = plan()
        g = game()
        self.assertIsNone(fl.window_state(g, T0 + timedelta(hours=1), p))
        self.assertEqual(fl.window_state(g, T0 + timedelta(hours=1, minutes=45), p), "soon")
        self.assertEqual(fl.window_state(g, T0 + timedelta(hours=2), p), "open")
        self.assertEqual(fl.window_state(g, T0 + timedelta(hours=6), p), "open")
        self.assertIsNone(fl.window_state(g, T0 + timedelta(hours=6, seconds=1), p))
        self.assertIsNone(fl.window_state({"id": "x"}, T0 + timedelta(hours=3), p))

    def test_watch_list_skips_done_unscheduled_and_skipped_games(self):
        p, now = plan(), T0 + timedelta(hours=3)
        games = [game("a"), game("b", report="yes"), {"id": "c"}, game("d"),
                 game("e", start=T0 - timedelta(days=1))]
        listed = fl.watch_list(games, now, p, FakeAdapter(), skip={"d"})
        self.assertEqual([g["id"] for _, g in listed], ["a"])


class WaitTests(unittest.TestCase):
    def run_wait(self, adapter, games, clock=None, **plan_args):
        clock = clock or Clock(T0 + timedelta(hours=3))
        result, out = quiet(fl.wait, plan(**plan_args), adapter, games,
                            now_fn=clock, sleep_fn=clock.sleep)
        return result, clock, out

    def test_nothing_finishing_means_no_waiting_and_no_requests(self):
        adapter = FakeAdapter()
        result, clock, _ = self.run_wait(adapter, [game(start=T0 - timedelta(days=1))])
        self.assertEqual(result["outcome"], "idle")
        self.assertEqual((adapter.calls, clock.slept), ([], []))

    def test_stops_shortly_after_the_report_appears(self):
        adapter = FakeAdapter({3: {"g1": ["https://example.test/report.pdf"]}})
        result, clock, _ = self.run_wait(adapter, [game()])
        self.assertEqual(result["outcome"], "found")
        self.assertEqual(result["found"], {"g1": ["https://example.test/report.pdf"]})
        self.assertEqual(len(adapter.calls), 3)            # nothing else left to watch
        self.assertEqual(result["waited_seconds"], 120)    # hands over the moment it is found

    def test_found_game_is_not_asked_about_again_and_grace_catches_a_second_game(self):
        adapter = FakeAdapter({1: {"a": ["u1"]}, 2: {"b": ["u2"]}})
        result, _, _ = self.run_wait(adapter, [game("a"), game("b")])
        self.assertEqual(adapter.calls, [["a", "b"], ["b"]])
        self.assertEqual(sorted(result["found"]), ["a", "b"])

    def test_grace_period_is_bounded(self):
        adapter = FakeAdapter({1: {"a": ["u1"]}})
        result, clock, _ = self.run_wait(adapter, [game("a"), game("b")], grace=45)
        self.assertEqual(result["outcome"], "found")
        self.assertLessEqual(result["waited_seconds"], 45)
        self.assertLessEqual(max(clock.slept), 45)
        self.assertGreater(len(adapter.calls), 1)          # looked again during the grace period

    def test_gives_up_at_the_budget_when_nothing_appears(self):
        adapter = FakeAdapter()
        result, _, _ = self.run_wait(adapter, [game()], budget=600)
        self.assertEqual(result["outcome"], "budget")
        self.assertLessEqual(result["waited_seconds"], 660)
        self.assertEqual(len(adapter.calls), 10)

    def test_stops_when_the_window_closes(self):
        clock = Clock(T0 + timedelta(hours=5, minutes=57))
        adapter = FakeAdapter()
        result, _, _ = self.run_wait(adapter, [game()], clock=clock, budget=3600)
        self.assertEqual(result["outcome"], "window_closed")
        self.assertLess(result["waited_seconds"], 300)

    def test_does_not_probe_before_the_window_opens(self):
        clock = Clock(T0 + timedelta(hours=1, minutes=50))          # "soon", not yet open
        adapter = FakeAdapter({1: {"g1": ["u"]}})
        result, _, _ = self.run_wait(adapter, [game()], clock=clock, budget=3600)
        self.assertGreater(len(clock.slept), 0)
        self.assertGreaterEqual(fl.parse_time(result["began"]) + timedelta(seconds=result["waited_seconds"]),
                                T0 + timedelta(hours=2))
        self.assertEqual(result["outcome"], "found")

    def test_source_errors_never_raise_and_stop_after_repeated_failures(self):
        adapter = FakeAdapter(boom=True)
        result, _, out = self.run_wait(adapter, [game()])
        self.assertEqual(result["outcome"], "probe_failing")
        self.assertEqual(len(adapter.calls), fl.MAX_PROBE_FAILURES)
        self.assertIn("::warning::", out)

    def test_a_good_check_resets_the_failure_count(self):
        class Flaky(FakeAdapter):
            def probe(self, games):
                self.calls.append(1)
                if len(self.calls) in (1, 2, 3, 5, 6, 7):
                    raise RuntimeError("blip")
                return {}
        result, _, _ = self.run_wait(Flaky(), [game()], budget=600)
        self.assertEqual(result["outcome"], "budget")


class ChainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.p = plan(feed=str(self.dir / "feed.json"), archive=str(self.dir / "archive.json"))
        self.now = T0 + timedelta(hours=3)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, feed, archive=()):
        (self.dir / "feed.json").write_text(json.dumps({"games": list(feed)}))
        (self.dir / "archive.json").write_text(json.dumps({"games": list(archive)}))

    def test_follow_up_when_confirmed_and_more_games_are_finishing(self):
        self.write([game("a", report="https://x/a"), game("b")])
        chain, _ = fl.decide_chain(self.p, FakeAdapter(), {"found": {"a": ["https://x/a"]}}, self.now)
        self.assertTrue(chain)

    def test_no_follow_up_when_nothing_is_left(self):
        self.write([game("a", report="https://x/a")])
        chain, _ = fl.decide_chain(self.p, FakeAdapter(), {"found": {"a": ["https://x/a"]}}, self.now)
        self.assertFalse(chain)

    def test_no_follow_up_when_the_seen_report_never_reached_the_board(self):
        self.write([game("a"), game("b")])                       # monitor did not publish "a"
        chain, reason = fl.decide_chain(self.p, FakeAdapter(), {"found": {"a": ["https://x/a"]}}, self.now)
        self.assertFalse(chain)
        self.assertIn("not yet on the board", reason)

    def test_confirmation_can_come_from_the_archive(self):
        self.write([game("b")], archive=[{"id": "a", "report": "https://x/a"}])
        chain, _ = fl.decide_chain(self.p, FakeAdapter(), {"found": {"a": ["https://x/a"]}}, self.now)
        self.assertTrue(chain)

    def test_budget_expiry_continues_while_the_window_is_open(self):
        self.write([game("a")])
        chain, _ = fl.decide_chain(self.p, FakeAdapter(), {"found": {}}, self.now)
        self.assertTrue(chain)
        chain, _ = fl.decide_chain(self.p, FakeAdapter(), {"found": {}}, T0 + timedelta(hours=7))
        self.assertFalse(chain)

    def test_missing_files_mean_no_follow_up(self):
        chain, _ = fl.decide_chain(self.p, FakeAdapter(), {"found": {}}, self.now)
        self.assertFalse(chain)


class CommandLineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.feed = self.dir / "feed.json"
        self.feed.write_text(json.dumps({"games": [game(start=T0 - timedelta(days=2))]}))
        (self.dir / "archive.json").write_text(json.dumps({"games": []}))
        self.p = plan(feed=str(self.feed), archive=str(self.dir / "archive.json"))
        self.registry = {"TST": (self.p, FakeAdapter())}
        self.env = {"RUNNER_TEMP": str(self.dir), "GITHUB_OUTPUT": str(self.dir / "out.txt")}

    def tearDown(self):
        self.tmp.cleanup()

    def digest(self):
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in (self.feed, self.dir / "archive.json")}

    def test_wait_is_read_only_and_always_succeeds(self):
        before = self.digest()
        old = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        try:
            code, _ = quiet(fl.cli, self.registry, ["fast_lane.py", "wait", "tst"])
        finally:
            for k, v in old.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.assertEqual(code, 0)
        self.assertEqual(self.digest(), before)
        saved = json.loads((self.dir / "fast_lane_tst.json").read_text())
        self.assertEqual(saved["outcome"], "idle")

    def test_an_unexpected_error_still_exits_cleanly(self):
        class Broken(FakeAdapter):
            def needs_report(self, game):
                raise ValueError("unexpected feed shape")
        self.feed.write_text(json.dumps({"games": [game(start=datetime.now(UTC) - timedelta(hours=3))]}))
        old = os.environ.get("RUNNER_TEMP")
        os.environ["RUNNER_TEMP"] = str(self.dir)
        try:
            code, out = quiet(fl.cli, {"TST": (self.p, Broken())}, ["fast_lane.py", "wait", "TST"])
        finally:
            os.environ.pop("RUNNER_TEMP") if old is None else os.environ.__setitem__("RUNNER_TEMP", old)
        self.assertEqual(code, 0)
        self.assertIn("::warning::", out)

    def test_chain_writes_a_true_or_false_answer(self):
        old = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        try:
            quiet(fl.cli, self.registry, ["fast_lane.py", "chain", "TST"])
        finally:
            for k, v in old.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.assertEqual((self.dir / "out.txt").read_text().strip(), "chain=false")

    def test_rejects_unknown_leagues_and_actions(self):
        for argv in (["x"], ["x", "wait"], ["x", "wait", "NOPE"], ["x", "run", "TST"]):
            with self.assertRaises(SystemExit):
                fl.cli(self.registry, argv)



# ---------------------------------------------------------------------------
# NBA / WNBA adapter and workflow wiring
# ---------------------------------------------------------------------------
import requests  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


class FakeResponse:
    def __init__(self, payload=None, status=200, content=b""):
        self.payload, self.status, self.content = payload, status, content

    def raise_for_status(self):
        if self.status >= 400:
            raise requests.HTTPError(f"HTTP {self.status}")

    def json(self):
        return self.payload

    def iter_content(self, chunk_size=1):
        yield self.content[:chunk_size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, routes):
        self.routes, self.requests, self.headers = routes, [], {}

    def get(self, url, params=None, timeout=None, headers=None, stream=False):
        self.requests.append(url)
        return self.routes.get(url) or FakeResponse(status=404)


def espn_event(eid, away, home, completed=True):
    def side(kind, code):
        return {"homeAway": kind, "score": "100", "team": {"abbreviation": code, "displayName": code + " Team"}}
    return {"id": eid, "date": "2026-12-11T00:00Z",
            "competitions": [{"competitors": [side("away", away), side("home", home)]}],
            "status": {"type": {"completed": completed, "state": "post" if completed else "in",
                                "name": "STATUS_FINAL" if completed else "STATUS_IN_PROGRESS",
                                "description": "Final" if completed else "In Progress"}}}


PDF = FakeResponse(content=b"%PDF-1.7 official report")


class BasketballAdapterTests(unittest.TestCase):
    cases = (("NBA", "monitor", "GS", "GSW", "https://statsdmz.nba.com/pdfs/20261210/20261210_GSWORL_book.pdf"),
             ("WNBA", "wnba_monitor", "LV", "LVA", "https://statsdmz.nba.com/pdfs/20261210/20261210_LVAORL_book.pdf"))

    def adapter(self, league):
        return fl.REGISTRY[league][1]

    def module(self, name):
        import importlib
        return importlib.import_module(name)

    def feed_game(self, eid="401", **extra):
        return {"id": eid, "date": "2026-12-10", "status": "Final", "start_time": "2026-12-11T00:00Z", **extra}

    def test_which_games_still_need_a_report(self):
        for league in ("NBA", "WNBA"):
            adapter = self.adapter(league)
            self.assertTrue(adapter.needs_report(self.feed_game()))
            self.assertFalse(adapter.needs_report(self.feed_game(pdf_url="https://statsdmz.nba.com/x_book.pdf")))
            self.assertFalse(adapter.needs_report(self.feed_game(status="Postponed")))
            self.assertFalse(adapter.needs_report(self.feed_game(status="Canceled")))

    def test_finds_a_posted_report_for_a_finished_game_with_two_requests(self):
        for league, module, away, alias, url in self.cases:
            session = FakeSession({
                self.module(module).SCOREBOARD: FakeResponse({"events": [espn_event("401", away, "ORL"),
                                                                       espn_event("402", "BOS", "MIA", completed=False)]}),
                url: PDF})
            hits = self.adapter(league).probe([self.feed_game("401"), self.feed_game("402")], session=session)
            self.assertEqual(hits, {"401": [url]}, league)
            self.assertEqual(len(session.requests), 2, league)       # scoreboard + one report

    def test_unfinished_games_never_trigger_a_report_request(self):
        for league, module, away, alias, url in self.cases:
            session = FakeSession({self.module(module).SCOREBOARD:
                                   FakeResponse({"events": [espn_event("401", away, "ORL", completed=False)]})})
            self.assertEqual(self.adapter(league).probe([self.feed_game()], session=session), {})
            self.assertEqual(len(session.requests), 1)

    def test_a_missing_report_is_not_a_hit(self):
        for league, module, away, alias, url in self.cases:
            session = FakeSession({self.module(module).SCOREBOARD:
                                   FakeResponse({"events": [espn_event("401", away, "ORL")]})})
            self.assertEqual(self.adapter(league).probe([self.feed_game()], session=session), {})

    def test_a_non_pdf_answer_is_not_a_hit(self):
        for league, module, away, alias, url in self.cases:
            session = FakeSession({self.module(module).SCOREBOARD:
                                   FakeResponse({"events": [espn_event("401", away, "ORL")]}),
                                   url: FakeResponse(content=b"<html>not found</html>")})
            self.assertEqual(self.adapter(league).probe([self.feed_game()], session=session), {})

    def test_probe_builds_exactly_the_link_the_monitor_publishes(self):
        for league, module, away, alias, url in self.cases:
            mod = self.module(module)
            session = FakeSession({mod.SCOREBOARD: FakeResponse({"events": [espn_event("401", away, "ORL")]}),
                                   url: PDF})
            published = mod.games_on(session, datetime(2026, 12, 10).date())
            hits = self.adapter(league).probe([self.feed_game()], session=session)
            self.assertEqual(published[0]["pdf_url"], url, league)
            self.assertEqual(hits["401"], [published[0]["pdf_url"]], league)

    def test_probe_never_writes_files(self):
        names = ("gamebooks.json", "archive.json", "wnba/gamebooks.json", "wnba/archive.json")
        before = {n: (ROOT / n).read_bytes() for n in names if (ROOT / n).exists()}
        for league, module, away, alias, url in self.cases:
            session = FakeSession({self.module(module).SCOREBOARD:
                                   FakeResponse({"events": [espn_event("401", away, "ORL")]}), url: PDF})
            self.adapter(league).probe([self.feed_game()], session=session)
        self.assertEqual(before, {n: (ROOT / n).read_bytes() for n in before})

    def test_real_feeds_load_and_plans_are_conservative(self):
        for league in ("NBA", "WNBA"):
            p = fl.REGISTRY[league][0]
            self.assertIsInstance(fl.load_games(p.feed), list)
            self.assertLessEqual(p.budget, 20 * 60)       # monitor still runs at least every ~25 min
            self.assertGreaterEqual(p.interval, 60)
            self.assertEqual(p.opens, timedelta(hours=1, minutes=45))


class WorkflowWiringTests(unittest.TestCase):
    """The accelerator is wired in beside, never in place of, the normal pipeline."""
    files = (("update.yml", "NBA", "python monitor.py", 8),
             ("wnba-update.yml", "WNBA", "python wnba_monitor.py", 8))

    def text(self, name):
        return (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")

    def test_steps_are_in_the_right_order_and_fail_open(self):
        for name, league, monitor_line, old_timeout in self.files:
            text = self.text(name)
            order = [text.index("pip install -r requirements.txt"),
                     text.index(f"python fast_lane.py wait {league}"),
                     text.index(monitor_line),
                     text.index("Publish"),
                     text.index(f"python fast_lane.py chain {league}"),
                     text.index("Disable five-minute")]
            self.assertEqual(order, sorted(order), name)
            wait_step = text[text.rindex("      - name:", 0, order[1]):order[1]]
            self.assertIn("continue-on-error: true", wait_step)
            self.assertIn("timeout-minutes: 25", wait_step)
            self.assertNotIn("secrets.", wait_step)
            refresh = text.index("git reset --hard FETCH_HEAD")
            self.assertTrue(order[1] < refresh < order[2], name)
            self.assertIn("continue-on-error: true", text[text.rindex("      - name:", 0, refresh):refresh])

    def test_existing_schedule_guard_and_failure_behaviour_are_unchanged(self):
        for name, league, monitor_line, old_timeout in self.files:
            text = self.text(name)
            self.assertIn('cron: "*/5 * * * *"', text)
            self.assertIn(f"python adaptive_monitor.py guard {league}", text)
            self.assertIn("cancel-in-progress: false", text)
            self.assertIn("python tests/archive_integrity_gate.py", text)
            timeout = int(next(l for l in text.splitlines() if l.strip().startswith("timeout-minutes:")).split(":")[1])
            self.assertGreaterEqual(timeout, old_timeout + 30)

    def test_manual_runs_do_not_wait_unless_asked(self):
        for name, league, monitor_line, old_timeout in self.files:
            text = self.text(name)
            self.assertIn("fast_lane:", text)
            self.assertIn("default: \"off\"", text)
            self.assertIn("vars.FAST_LANE != 'off'", text)
            self.assertIn("github.event_name == 'schedule' || inputs.fast_lane == 'on'", text)
            self.assertIn(f"gh workflow run {name} --ref main -f fast_lane=on", text)


if __name__ == "__main__":
    unittest.main()
