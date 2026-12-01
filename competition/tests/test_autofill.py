"""Results auto-fill: the feed supplies facts, Claude glues them to the sheet.

The feed and the AI are both faked here — no network.
"""

from datetime import timedelta
from unittest import mock

import requests

from django.contrib.auth.models import Group, User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from competition import ai, results_ops
from competition.manage_views import ORGANISER_GROUP
from competition.models import (
    Entry,
    Fixture,
    FixtureGoal,
    GameWeek,
    Participant,
    Player,
    ScorerPick,
    Season,
    TrueFalseQuestion,
)
from competition.providers import (
    FeedFixture,
    MatchEvent,
    MatchFacts,
    ProviderError,
    ResultsProvider,
)
from competition.providers.apifootball import APIFootballProvider
from competition.providers.fpl import FPLProvider


def _goal(player, pid, team="Chelsea", detail="Normal Goal", comments=""):
    return MatchEvent(
        minute=10, team=team, player=player, player_id=pid, kind="Goal",
        detail=detail, comments=comments,
    )


class FakeProvider(ResultsProvider):
    name = "fake"

    def __init__(self, days=None, matches=None, refuse_days=()):
        self.days = days or {}
        self.matches = matches or {}
        self.refuse_days = set(refuse_days)
        self.searched = []
        self.fetched = []
        self.limit = None  # how many matches a fetch returns before stopping

    def is_configured(self):
        return True

    def fixtures_on(self, day):
        self.searched.append(day)
        if day in self.refuse_days:
            raise ProviderError("Free plans do not have access to this date")
        return self.days.get(day, [])

    def fetch_matches(self, external_match_ids):
        ids = list(external_match_ids)
        self.fetched.append(ids)
        allowed = ids[: self.limit] if self.limit is not None else ids
        found = {i: self.matches[i] for i in allowed if i in self.matches}
        return found, ("per-minute limit" if len(allowed) < len(ids) else "")


@override_settings(ANTHROPIC_API_KEY="test-key", APIFOOTBALL_SEARCH_DAYS=2)
class AutofillTests(TestCase):
    def setUp(self):
        self.season = Season.objects.create(name="S", is_active=True)
        self.day = timezone.localdate() - timedelta(days=1)
        self.gw = GameWeek.objects.create(
            season=self.season, week_number=1,
            deadline=timezone.now() - timedelta(days=1),
            status=GameWeek.Status.LOCKED,
        )
        self.spurs = Fixture.objects.create(
            game_week=self.gw, order=1, home_team="Spurs", away_team="Chelsea"
        )
        self.arsenal = Fixture.objects.create(
            game_week=self.gw, order=2, home_team="Arsenal", away_team="Everton"
        )
        self.q = TrueFalseQuestion.objects.create(
            game_week=self.gw, order=1, text="A hat-trick is scored"
        )
        self.q2 = TrueFalseQuestion.objects.create(
            game_week=self.gw, order=2, text="It rains"
        )
        self.palmer = Player.objects.create(full_name="Cole Palmer", club="Chelsea")
        user = User.objects.create_user(username="p", password="x")
        part = Participant.objects.create(
            user=user, season=self.season, display_name="P"
        )
        entry = Entry.objects.create(
            participant=part, game_week=self.gw, submitted_at=timezone.now()
        )
        ScorerPick.objects.create(
            entry=entry, position=1, player=self.palmer, player_name="Cole Palmer"
        )
        ScorerPick.objects.create(entry=entry, position=2, player_name="Saka")

        self.provider = FakeProvider(
            days={
                self.day: [
                    FeedFixture("101", "Tottenham", "Chelsea", "Premier League", "England", finished=True),
                    FeedFixture("102", "Arsenal", "Everton", "Premier League", "England"),
                    FeedFixture("103", "Arsenal W", "Everton W", "WSL", "England"),
                    FeedFixture("900", "Boca Juniors", "River Plate", "Liga", "Argentina"),
                ]
            },
            matches={
                "101": MatchFacts(
                    "101", "Tottenham", "Chelsea", "FT", True, 1, 3,
                    events=[
                        _goal("C. Palmer", "55"),
                        _goal("C. Palmer", "55", detail="Penalty"),
                        _goal("C. Palmer", "55"),
                        _goal("M. van de Ven", "66", team="Chelsea", detail="Own Goal"),
                        _goal("R. James", "77", comments="Penalty Shootout"),
                    ],
                ),
                "102": MatchFacts("102", "Arsenal", "Everton", "1H", False, 1, 0,
                                  events=[_goal("B. Saka", "88", team="Arsenal")]),
            },
        )
        patcher = mock.patch.object(
            results_ops, "get_results_providers", return_value=[self.provider]
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, links=None, review=None):
        """Run auto-fill with the two AI calls faked; returns (outcome, mocks)."""
        with mock.patch.object(
            ai, "link_fixtures", return_value=links or {}
        ) as link, mock.patch.object(
            ai, "review_week", return_value=review or ({}, {})
        ) as rev:
            outcome = results_ops.autofill(
                self.gw, list(self.gw.fixtures.all()), list(self.gw.questions.all())
            )
        return outcome, link, rev

    def test_exact_names_link_without_ai_and_the_rest_go_to_claude(self):
        outcome, link, _ = self._run(links={self.spurs.id: "101"})
        self.spurs.refresh_from_db()
        self.arsenal.refresh_from_db()
        self.assertEqual(self.arsenal.external_match_id, "102")  # exact
        self.assertEqual(self.spurs.external_match_id, "101")  # via Claude
        self.assertEqual(outcome["linked"], 2)
        ours, offered = link.call_args.args
        self.assertEqual([f["fixture"] for f in ours], [self.spurs.id])
        # Already-linked and out-of-country matches aren't offered.
        self.assertEqual({m["match_id"] for m in offered}, {"101", "103"})

    def test_a_link_claude_invents_is_ignored(self):
        outcome, _, _ = self._run(links={self.spurs.id: "999"})
        self.spurs.refresh_from_db()
        self.assertEqual(self.spurs.external_match_id, "")
        self.assertTrue(any("Spurs v Chelsea" in w for w in outcome["warnings"]))

    def test_only_finished_matches_get_scores(self):
        outcome, _, _ = self._run(links={self.spurs.id: "101"})
        self.spurs.refresh_from_db()
        self.arsenal.refresh_from_db()
        self.assertEqual(
            (self.spurs.actual_home_score, self.spurs.actual_away_score), (1, 3)
        )
        self.assertIsNone(self.arsenal.actual_home_score)  # still being played
        self.assertEqual(outcome["filled"], 1)

    def test_claude_matches_feed_scorers_to_picked_players(self):
        def review(**kwargs):
            (scorer,) = kwargs["feed_scorers"]
            self.assertEqual(scorer["name"], "C. Palmer")
            self.assertEqual(scorer["goals"], 3)  # no own goal, no shootout
            picked = {p["name"]: p["ref"] for p in kwargs["picked_players"]}
            return {scorer["ref"]: picked["Cole Palmer (Chelsea)"]}, {}

        with mock.patch.object(ai, "link_fixtures", return_value={self.spurs.id: "101"}), \
                mock.patch.object(ai, "review_week", side_effect=review):
            results_ops.autofill(self.gw, list(self.gw.fixtures.all()), [])
        goal = FixtureGoal.objects.get(game_week=self.gw)
        self.assertEqual((goal.player, goal.goals), (self.palmer, 3))
        rows = {r["name"]: r["goals"] for r in results_ops.picked_scorer_rows(self.gw)}
        self.assertEqual(rows, {"Cole Palmer": 3, "Saka": 0})
        # Unpicked feed scorers never become Player rows.
        self.assertEqual(Player.objects.count(), 1)

    def test_rerun_replaces_feed_goals_but_keeps_other_hand_entries(self):
        FixtureGoal.objects.create(
            game_week=self.gw, player=self.palmer, player_name="Cole Palmer", goals=1
        )
        FixtureGoal.objects.create(game_week=self.gw, player_name="Saka", goals=2)
        review = ({0: 0}, {})  # the only scorer and Palmer's row are both first
        for _ in range(2):
            self._run(links={self.spurs.id: "101"}, review=review)
        rows = {r["name"]: r["goals"] for r in results_ops.picked_scorer_rows(self.gw)}
        self.assertEqual(rows, {"Cole Palmer": 3, "Saka": 2})

    def test_answers_are_applied_and_unknowns_left_alone(self):
        self.q2.correct_answer = False
        self.q2.save()
        review = ({}, {
            self.q.id: (True, "Palmer scored three for Chelsea."),
            self.q2.id: (None, "The feed has no weather data."),
        })
        outcome, _, rev = self._run(links={self.spurs.id: "101"}, review=review)
        self.q.refresh_from_db()
        self.q2.refresh_from_db()
        self.assertIs(self.q.correct_answer, True)
        self.assertIs(self.q2.correct_answer, False)
        self.assertEqual(outcome["answered"], 1)
        self.assertEqual(outcome["reasons"], {self.q.id: "Palmer scored three for Chelsea."})
        self.assertEqual(outcome["unanswered"], {self.q2.id: "The feed has no weather data."})
        matches = rev.call_args.kwargs["matches"]
        self.assertEqual([m["state"] for m in matches], ["finished", "no result yet"])
        self.assertEqual(rev.call_args.kwargs["totals"]["total_goals"], 4)

    def test_ai_failure_falls_back_to_initial_and_surname(self):
        with mock.patch.object(ai, "link_fixtures", return_value={self.spurs.id: "101"}), \
                mock.patch.object(ai, "review_week", side_effect=ai.AIError("timed out")):
            outcome = results_ops.autofill(
                self.gw, list(self.gw.fixtures.all()), list(self.gw.questions.all())
            )
        self.assertEqual(FixtureGoal.objects.get(game_week=self.gw).goals, 3)
        self.assertEqual(outcome["answered"], 0)
        self.assertTrue(any("timed out" in w for w in outcome["warnings"]))

    @override_settings(ANTHROPIC_API_KEY="")
    def test_without_an_ai_key_nothing_is_sent_to_claude(self):
        outcome, link, rev = self._run()
        link.assert_not_called()
        rev.assert_not_called()
        self.assertEqual(outcome["linked"], 1)  # Arsenal v Everton, exact
        self.assertFalse(outcome["ai"])

    def test_finished_matches_are_fetched_once_and_a_cut_off_run_resumes(self):
        self.provider.matches["102"].finished = True
        self.provider.matches["102"].status = "FT"
        self.provider.days[self.day][1].finished = True
        self.provider.limit = 1
        outcome, _, _ = self._run(links={self.spurs.id: "101"})
        self.assertEqual(outcome["filled"], 1)
        self.assertTrue(any("Click Auto-fill again" in w for w in outcome["warnings"]))
        self.provider.limit = None
        outcome, _, _ = self._run()
        self.assertEqual(outcome["filled"], 2)
        self.assertEqual(outcome["warnings"], [])
        # Second run fetched only the match the first run missed.
        self.assertEqual(self.provider.fetched[-1], ["102"])
        self._run()
        self.assertEqual(len(self.provider.fetched), 2)  # nothing left to fetch

    def test_a_match_the_search_shows_unfinished_is_not_fetched(self):
        self._run(links={self.spurs.id: "101"})
        self.assertEqual(self.provider.fetched, [["101"]])

    def test_a_refused_day_is_reported_and_the_search_carries_on(self):
        self.provider.refuse_days = {self.day}
        outcome, _, _ = self._run()
        self.assertEqual(len(self.provider.searched), 2)
        self.assertTrue(any("Free plans" in w for w in outcome["warnings"]))

    def test_view_shows_the_reason_once(self):
        org = User.objects.create_superuser("org", "org@x.com", "pw")
        Group.objects.get_or_create(name=ORGANISER_GROUP)
        self.client.force_login(org)
        url = reverse("manage:results", args=[self.gw.id])
        review = ({}, {self.q.id: (True, "Palmer scored three for Chelsea.")})
        with mock.patch.object(ai, "link_fixtures", return_value={self.spurs.id: "101"}), \
                mock.patch.object(ai, "review_week", return_value=review):
            resp = self.client.post(url, {"action": "autofill"}, SERVER_NAME="localhost")
        self.assertRedirects(resp, url, fetch_redirect_response=False)
        page = self.client.get(url, SERVER_NAME="localhost").content.decode()
        self.assertIn("Auto-filled: Palmer scored three for Chelsea.", page)
        again = self.client.get(url, SERVER_NAME="localhost").content.decode()
        self.assertNotIn("Auto-filled: Palmer", again)


class TwoProviderTests(TestCase):
    """Each fixture goes to the first provider that has it."""

    def setUp(self):
        season = Season.objects.create(name="S", is_active=True)
        self.day = timezone.localdate() - timedelta(days=1)
        self.gw = GameWeek.objects.create(
            season=season, week_number=1,
            deadline=timezone.now() - timedelta(days=1),
            status=GameWeek.Status.LOCKED,
        )
        self.league = Fixture.objects.create(
            game_week=self.gw, order=1, home_team="Arsenal", away_team="Everton"
        )
        self.cup = Fixture.objects.create(
            game_week=self.gw, order=2, home_team="Leeds", away_team="Hull"
        )

        class First(FakeProvider):
            label = "FPL"

            def owns(self, match_id):
                return match_id.startswith("fpl:")

        class Second(FakeProvider):
            label = "API-Football"

            def owns(self, match_id):
                return match_id.isdigit()

        self.first = First(
            days={self.day: [FeedFixture("fpl:1", "Arsenal", "Everton", finished=True)]},
            matches={"fpl:1": MatchFacts("fpl:1", "Arsenal", "Everton", "FT", True, 2, 0,
                                         final=False)},
        )
        self.second = Second(
            days={self.day: [
                FeedFixture("7", "Arsenal", "Everton", country="England", finished=True),
                FeedFixture("8", "Leeds", "Hull", country="England", finished=True),
            ]},
            matches={"8": MatchFacts("8", "Leeds", "Hull", "FT", True, 1, 1)},
        )
        patcher = mock.patch.object(
            results_ops, "get_results_providers",
            return_value=[self.first, self.second],
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    @override_settings(ANTHROPIC_API_KEY="")
    def test_first_provider_wins_and_the_second_takes_the_rest(self):
        outcome = results_ops.autofill(self.gw, list(self.gw.fixtures.all()), [])
        self.league.refresh_from_db()
        self.cup.refresh_from_db()
        self.assertEqual(self.league.external_match_id, "fpl:1")
        self.assertEqual(self.cup.external_match_id, "8")
        self.assertEqual(self.first.fetched, [["fpl:1"]])
        self.assertEqual(self.second.fetched, [["8"]])
        self.assertEqual(outcome["filled"], 2)
        self.assertEqual(outcome["provider_name"], "FPL and API-Football")
        # A match the feed may still revise isn't kept; a final one is.
        self.assertIsNone(self.league.feed_facts)
        self.assertEqual(self.cup.feed_facts["external_match_id"], "8")

    @override_settings(ANTHROPIC_API_KEY="")
    def test_second_provider_is_not_searched_when_the_first_has_everything(self):
        self.cup.delete()
        results_ops.autofill(self.gw, list(self.gw.fixtures.all()), [])
        self.assertEqual(self.second.searched, [])


class FPLParsingTests(TestCase):
    def setUp(self):
        kickoff = timezone.now() - timedelta(days=1)
        self.day = timezone.localtime(kickoff).date()
        payloads = {
            "/fixtures/": [{
                "code": 900, "event": 12, "kickoff_time": kickoff.isoformat(),
                "started": True, "finished_provisional": True, "finished": False,
                "team_h": 1, "team_a": 2, "team_h_score": 2, "team_a_score": 1,
                "stats": [
                    {"identifier": "goals_scored", "h": [{"value": 2, "element": 10}], "a": []},
                    {"identifier": "own_goals", "h": [], "a": [{"value": 1, "element": 20}]},
                    {"identifier": "red_cards", "h": [], "a": [{"value": 1, "element": 20}]},
                    {"identifier": "bonus", "h": [{"value": 3, "element": 10}], "a": []},
                ],
            }],
            "/bootstrap-static/": {
                "teams": [{"id": 1, "name": "Spurs"}, {"id": 2, "name": "Man Utd"}],
                "elements": [
                    {"id": 10, "code": 555, "team": 1, "first_name": "Dominic",
                     "second_name": "Solanke-Mitchell", "web_name": "Solanke"},
                    {"id": 20, "code": 666, "team": 2, "first_name": "Harry",
                     "second_name": "Maguire", "web_name": "Maguire"},
                ],
            },
            "/event/12/live/": {"elements": [
                {"id": 10, "stats": {"starts": 0}}, {"id": 20, "stats": {"starts": 1}},
            ]},
        }

        def get(url, **kwargs):
            response = mock.Mock(status_code=200)
            response.json.return_value = payloads[url.removeprefix("https://fpl.test")]
            return response

        patcher = mock.patch("competition.providers.fpl.requests.get", side_effect=get)
        self.get = patcher.start()
        self.addCleanup(patcher.stop)
        self.provider = FPLProvider(base_url="https://fpl.test")

    def test_fixtures_are_listed_by_local_day_with_prefixed_ids(self):
        (match,) = self.provider.fixtures_on(self.day)
        self.assertEqual(
            (match.external_match_id, match.home, match.away, match.finished),
            ("fpl:900", "Spurs", "Man Utd", True),
        )
        self.assertEqual(self.provider.fixtures_on(self.day + timedelta(days=1)), [])

    def test_match_facts(self):
        found, problem = self.provider.fetch_matches(["fpl:900", "123"])
        self.assertEqual(problem, "")
        facts = found["fpl:900"]
        self.assertEqual((facts.home_score, facts.away_score), (2, 1))
        self.assertTrue(facts.finished)
        self.assertFalse(facts.final)  # FPL hasn't confirmed the gameweek
        (scorer,) = facts.scorers()  # the own goal credits nobody
        self.assertEqual(
            (scorer.player_name, scorer.known_as, scorer.goals, scorer.external_player_id),
            ("Dominic Solanke-Mitchell", "Solanke", 2, "fpl:555"),
        )
        self.assertIn(("Card", "Red Card", "Harry Maguire"),
                      [(e.kind, e.detail, e.player) for e in facts.events])
        self.assertEqual(facts.starters, {"Man Utd": ["Harry Maguire"]})
        self.assertEqual(MatchFacts.from_json(facts.to_json()), facts)
        self.assertEqual(self.get.call_count, 3)  # each endpoint fetched once

    def test_a_failure_is_reported_not_raised(self):
        self.get.side_effect = requests.ConnectionError("down")
        self.assertEqual(self.provider.fetch_matches(["fpl:900"]), ({}, "request failed (ConnectionError)"))
        with self.assertRaises(ProviderError):
            self.provider.fixtures_on(self.day)

    def test_ids_are_told_apart(self):
        self.assertTrue(self.provider.owns("fpl:900"))
        self.assertFalse(self.provider.owns("900"))
        self.assertTrue(APIFootballProvider(api_key="k").owns("900"))
        self.assertFalse(APIFootballProvider(api_key="k").owns("fpl:900"))


class APIFootballParsingTests(TestCase):
    def _provider(self, body):
        provider = APIFootballProvider(api_key="k", base_url="https://feed.test")
        response = mock.Mock(status_code=200)
        response.json.return_value = body
        patcher = mock.patch(
            "competition.providers.apifootball.requests.get", return_value=response
        )
        self.get = patcher.start()
        self.addCleanup(patcher.stop)
        return provider

    def test_errors_in_a_200_body_are_raised(self):
        provider = self._provider({"errors": {"plan": "Free plans can't do this."}, "response": []})
        with self.assertRaisesMessage(ProviderError, "Free plans can't do this."):
            provider.fixtures_on(timezone.localdate())

    @override_settings(APIFOOTBALL_BATCH_IDS=True)
    def test_match_facts_use_the_90_minute_score_and_one_request(self):
        provider = self._provider({
            "errors": [],
            "response": [{
                "fixture": {"id": 7, "status": {"short": "AET"}},
                "teams": {"home": {"name": "Leeds"}, "away": {"name": "Hull"}},
                "goals": {"home": 2, "away": 1},
                "score": {"fulltime": {"home": 1, "away": 1}},
                "events": [{
                    "time": {"elapsed": 12}, "team": {"name": "Leeds"},
                    "player": {"id": 5, "name": "D. James"}, "assist": {"name": None},
                    "type": "Goal", "detail": "Normal Goal", "comments": None,
                }],
                "lineups": [{"team": {"name": "Leeds"},
                             "startXI": [{"player": {"id": 5, "name": "D. James"}}]}],
            }],
        })
        found, problem = provider.fetch_matches(["7", "8"])
        facts = found["7"]
        self.assertEqual(problem, "")
        self.assertEqual(self.get.call_count, 1)
        self.assertEqual(self.get.call_args.kwargs["params"], {"ids": "7-8"})
        self.assertTrue(facts.finished)
        self.assertEqual((facts.home_score, facts.away_score), (1, 1))
        self.assertEqual(facts.starters, {"Leeds": ["D. James"]})
        (scorer,) = facts.scorers()
        self.assertEqual((scorer.player_name, scorer.external_player_id), ("D. James", "5"))
