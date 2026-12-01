"""Fantasy Premier League provider — the first choice for Premier League matches.

The FPL site's own JSON API: no key, no daily or per-minute limit, any gameweek
at any time, and full player names. A whole week costs about three requests
(the fixture list, the player list, and one gameweek's line-ups).

It is unofficial and undocumented, so every failure is reported and the caller
falls back to the next provider or to manual entry. It only covers the Premier
League, and doesn't record which goals were penalties or when goals were scored.

Feed ids are stored as "fpl:<fixture code>" so they can't be confused with
another provider's.
"""

from __future__ import annotations

import datetime as dt
import logging

import requests
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .base import FeedFixture, MatchEvent, MatchFacts, ProviderError, ResultsProvider

logger = logging.getLogger(__name__)

PREFIX = "fpl:"
NOT_RECORDED = (
    "which goals were penalties (only missed penalties are listed), and the "
    "minute or order of any goal or card"
)
# FPL stat -> (event kind, detail) for the stats that describe match events.
STAT_EVENTS = {
    "goals_scored": ("Goal", "Goal"),
    "own_goals": ("Goal", "Own Goal"),
    "penalties_missed": ("Goal", "Missed Penalty"),
    "yellow_cards": ("Card", "Yellow Card"),
    "red_cards": ("Card", "Red Card"),
}


class FPLProvider(ResultsProvider):
    name = "fpl"
    label = "FPL"
    searches_by_day = False  # one fixture list covers every day

    def __init__(self, base_url: str | None = None):
        self.base_url = (base_url or settings.FPL_BASE_URL).rstrip("/")
        self._cache: dict[str, object] = {}

    def is_configured(self) -> bool:
        return settings.FPL_ENABLED

    def owns(self, external_match_id: str) -> bool:
        return str(external_match_id).startswith(PREFIX)

    def _get(self, path: str):
        if path not in self._cache:
            try:
                resp = requests.get(f"{self.base_url}{path}", timeout=10)
                resp.raise_for_status()
                self._cache[path] = resp.json()
            except (requests.RequestException, ValueError) as exc:
                logger.warning("FPL %s failed: %s", path, exc)
                raise ProviderError(
                    f"request failed ({exc.__class__.__name__})"
                ) from exc
        return self._cache[path]

    def _fixtures(self) -> list[dict]:
        return self._get("/fixtures/")

    def _teams(self) -> dict[int, str]:
        return {t["id"]: t["name"] for t in self._get("/bootstrap-static/")["teams"]}

    def _players(self) -> dict[int, dict]:
        return {p["id"]: p for p in self._get("/bootstrap-static/")["elements"]}

    def fixtures_on(self, day: dt.date) -> list[FeedFixture]:
        teams = self._teams()
        found = []
        for fixture in self._fixtures():
            kickoff = parse_datetime(fixture.get("kickoff_time") or "")
            if kickoff is None or timezone.localtime(kickoff).date() != day:
                continue
            found.append(
                FeedFixture(
                    external_match_id=f"{PREFIX}{fixture['code']}",
                    home=teams.get(fixture["team_h"], ""),
                    away=teams.get(fixture["team_a"], ""),
                    league="Premier League",
                    kickoff=fixture["kickoff_time"],
                    finished=bool(fixture.get("finished_provisional")),
                )
            )
        return found

    def fetch_matches(self, external_match_ids) -> tuple[dict[str, MatchFacts], str]:
        ids = {str(i) for i in external_match_ids if i}
        if not self.is_configured() or not ids:
            return {}, ""
        found = {}
        try:
            for fixture in self._fixtures():
                match_id = f"{PREFIX}{fixture['code']}"
                if match_id in ids:
                    found[match_id] = self._facts(match_id, fixture)
        except (ProviderError, KeyError, TypeError) as exc:
            logger.warning("FPL match facts failed: %s", exc)
            return found, str(exc) or "its data wasn't in the expected shape"
        return found, ""

    def _facts(self, match_id: str, fixture: dict) -> MatchFacts:
        teams, players = self._teams(), self._players()
        sides = {"h": teams.get(fixture["team_h"], ""), "a": teams.get(fixture["team_a"], "")}

        events = []
        for stat in fixture.get("stats") or []:
            kind_detail = STAT_EVENTS.get(stat["identifier"])
            if kind_detail is None:
                continue
            for side, team in sides.items():
                for entry in stat.get(side) or []:
                    player = players.get(entry["element"], {})
                    full = " ".join(
                        part
                        for part in (player.get("first_name"), player.get("second_name"))
                        if part
                    )
                    events += [
                        MatchEvent(
                            minute=None,
                            team=team,
                            player=full,
                            player_id=f"{PREFIX}{player['code']}" if player else "",
                            kind=kind_detail[0],
                            detail=kind_detail[1],
                            known_as=player.get("web_name") or "",
                        )
                    ] * int(entry.get("value") or 0)

        over = bool(fixture.get("finished_provisional"))
        return MatchFacts(
            external_match_id=match_id,
            home=sides["h"],
            away=sides["a"],
            status="FT" if over else ("LIVE" if fixture.get("started") else "NS"),
            finished=over,
            home_score=fixture.get("team_h_score"),
            away_score=fixture.get("team_a_score"),
            events=events,
            starters=self._starters(fixture, sides) if over else {},
            # Scorers can be re-credited until FPL confirms the gameweek.
            final=bool(fixture.get("finished")),
            not_recorded=NOT_RECORDED,
        )

    def _starters(self, fixture: dict, sides: dict) -> dict[str, list[str]]:
        """Each side's starting eleven, from the gameweek's per-player stats.

        Those stats are per gameweek, not per match, so a team playing twice in
        the gameweek is left out rather than guessed at.
        """
        event = fixture.get("event")
        if not event:
            return {}
        try:
            live = self._get(f"/event/{event}/live/")["elements"]
        except ProviderError:
            return {}
        started = {e["id"] for e in live if (e.get("stats") or {}).get("starts")}
        players = self._players()
        starters = {}
        for side, team_key in (("h", "team_h"), ("a", "team_a")):
            team_id = fixture[team_key]
            games = sum(
                1
                for f in self._fixtures()
                if f.get("event") == event and team_id in (f["team_h"], f["team_a"])
            )
            if games != 1:
                continue
            names = [
                " ".join(x for x in (p.get("first_name"), p.get("second_name")) if x)
                for pid, p in players.items()
                if p.get("team") == team_id and pid in started
            ]
            if names:
                starters[sides[side]] = names
        return starters
