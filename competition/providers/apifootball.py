"""API-Football provider (free tier, ~100 req/day).

Docs: https://www.api-football.com/documentation-v3
Auth: the key is passed as the `x-apisports-key` header.

A week's auto-fill costs one request per day searched while linking fixtures
(first run only) plus one request per linked match — or one for all of them on
a paid plan with APIFOOTBALL_BATCH_IDS on. The free plan only searches dates
from yesterday to tomorrow, so the first auto-fill must be within a day of the
matches; once a fixture is linked, its result can be fetched any time.

Only ever a convenience: if a call fails or the key is missing, the organiser
enters results by hand. The key lives in env vars.
"""

from __future__ import annotations

import datetime as dt
import logging
import time

import requests
from django.conf import settings

from .base import FeedFixture, MatchEvent, MatchFacts, ProviderError, ResultsProvider

logger = logging.getLogger(__name__)

# Feed statuses meaning the match is over (full time, after extra time, pens).
FINISHED = {"FT", "AET", "PEN"}
BATCH = 20  # the feed's maximum ids per request
RATE_LIMITED = "the feed's per-minute request limit was reached"


class APIFootballProvider(ResultsProvider):
    name = "apifootball"
    label = "API-Football"

    def owns(self, external_match_id: str) -> bool:
        return str(external_match_id).isdigit()

    def __init__(self, api_key: str | None = None, base_url: str | None = None):
        self.api_key = api_key if api_key is not None else settings.APIFOOTBALL_API_KEY
        self.base_url = (base_url or settings.APIFOOTBALL_BASE_URL).rstrip("/")

    def is_configured(self) -> bool:
        return bool(self.api_key)

    def _get(self, path: str, params: dict) -> list:
        """GET `path` and return its `response` list, raising ProviderError.

        The feed reports plan limits and bad parameters as HTTP 200 with an
        `errors` object, so that is checked as well as the status code.
        """
        try:
            for attempt in (1, 2):
                resp = requests.get(
                    f"{self.base_url}{path}",
                    headers={"x-apisports-key": self.api_key},
                    params=params,
                    timeout=8,
                )
                if resp.status_code != 429:
                    break
                if attempt == 1:
                    # Per-minute limit: the feed says how long to wait.
                    try:
                        wait = float(resp.headers.get("Retry-After", 3))
                    except ValueError:
                        wait = 3.0
                    time.sleep(min(max(wait, 0), 5))
            if resp.status_code == 429:
                raise ProviderError(RATE_LIMITED)
            resp.raise_for_status()
            body = resp.json()
        except (requests.RequestException, ValueError) as exc:
            logger.warning("API-Football %s %s failed: %s", path, params, exc)
            raise ProviderError(f"request failed ({exc.__class__.__name__})") from exc
        errors = body.get("errors")
        if errors:
            text = (
                "; ".join(str(v) for v in errors.values())
                if isinstance(errors, dict)
                else "; ".join(str(v) for v in errors)
            )
            logger.warning("API-Football %s %s refused: %s", path, params, text)
            raise ProviderError(text)
        return body.get("response") or []

    def fixtures_on(self, day: dt.date) -> list[FeedFixture]:
        items = self._get(
            "/fixtures", {"date": day.isoformat(), "timezone": settings.TIME_ZONE}
        )
        found = []
        for item in items:
            teams = item.get("teams") or {}
            league = item.get("league") or {}
            fixture = item.get("fixture") or {}
            if not fixture.get("id"):
                continue
            found.append(
                FeedFixture(
                    external_match_id=str(fixture["id"]),
                    home=(teams.get("home") or {}).get("name") or "",
                    away=(teams.get("away") or {}).get("name") or "",
                    league=league.get("name") or "",
                    country=league.get("country") or "",
                    kickoff=fixture.get("date") or "",
                    finished=(fixture.get("status") or {}).get("short") in FINISHED,
                )
            )
        return found

    def fetch_matches(self, external_match_ids) -> tuple[dict[str, MatchFacts], str]:
        ids = [str(i) for i in external_match_ids if i]
        if not self.is_configured() or not ids:
            return {}, ""
        if settings.APIFOOTBALL_BATCH_IDS:
            requests_to_make = [
                {"ids": "-".join(ids[start : start + BATCH])}
                for start in range(0, len(ids), BATCH)
            ]
        else:
            # The free plan refuses the batched `ids` lookup: one request each.
            requests_to_make = [{"id": match_id} for match_id in ids]
        found, problem = {}, ""
        for params in requests_to_make:
            try:
                items = self._get("/fixtures", params)
            except ProviderError as exc:
                problem = str(exc)
                break
            for facts in map(_facts, items):
                found[facts.external_match_id] = facts
        return found, problem


def _facts(item: dict) -> MatchFacts:
    fixture = item.get("fixture") or {}
    teams = item.get("teams") or {}
    status = (fixture.get("status") or {}).get("short") or ""
    # Tips are on the 90-minute score, so prefer it over the after-extra-time one.
    fulltime = (item.get("score") or {}).get("fulltime") or {}
    goals = item.get("goals") or {}
    home = fulltime.get("home") if fulltime.get("home") is not None else goals.get("home")
    away = fulltime.get("away") if fulltime.get("away") is not None else goals.get("away")
    events = []
    for event in item.get("events") or []:
        time = event.get("time") or {}
        player = event.get("player") or {}
        events.append(
            MatchEvent(
                minute=time.get("elapsed"),
                team=(event.get("team") or {}).get("name") or "",
                player=player.get("name") or "",
                player_id=str(player.get("id") or ""),
                kind=event.get("type") or "",
                detail=event.get("detail") or "",
                assist=(event.get("assist") or {}).get("name") or "",
                comments=event.get("comments") or "",
            )
        )
    starters = {}
    for lineup in item.get("lineups") or []:
        team = (lineup.get("team") or {}).get("name") or ""
        names = [
            (entry.get("player") or {}).get("name") or ""
            for entry in lineup.get("startXI") or []
        ]
        if team and any(names):
            starters[team] = [n for n in names if n]
    return MatchFacts(
        external_match_id=str(fixture.get("id") or ""),
        home=(teams.get("home") or {}).get("name") or "",
        away=(teams.get("away") or {}).get("name") or "",
        status=status,
        finished=status in FINISHED,
        home_score=int(home) if home is not None else None,
        away_score=int(away) if away is not None else None,
        events=events,
        starters=starters,
    )
