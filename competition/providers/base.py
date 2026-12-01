"""ResultsProvider interface (spec §8).

A provider finds the feed's match for each of the week's fixtures and returns
the final score and match events. The feed is always a convenience — manual
entry and override remain the source of truth.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import asdict, dataclass, field


class ProviderError(Exception):
    """The feed refused or failed a request; the message is safe to show."""


@dataclass
class GoalScorer:
    player_name: str
    goals: int = 1
    is_penalty: bool = False
    minute: int | None = None
    external_player_id: str = ""  # feed id -> canonical Player match
    team: str = ""  # the player's team in this fixture (club or country)
    known_as: str = ""  # a second name the feed has for the player, if any


@dataclass
class MatchResult:
    home_score: int
    away_score: int
    scorers: list[GoalScorer] = field(default_factory=list)
    # Optional best-effort suggestions for score-derivable T/F questions, keyed
    # by a stable string; the admin still confirms every answer.
    tf_suggestions: dict = field(default_factory=dict)


@dataclass
class FeedFixture:
    """A match the feed lists on a given day — a candidate to link a fixture to."""

    external_match_id: str
    home: str
    away: str
    league: str = ""
    country: str = ""
    kickoff: str = ""
    finished: bool = False


@dataclass
class MatchEvent:
    minute: int | None
    team: str
    player: str
    player_id: str
    kind: str  # "Goal" | "Card" | "subst" | "Var"
    detail: str  # e.g. "Normal Goal", "Penalty", "Own Goal", "Red Card"
    assist: str = ""  # for a substitution, the other player involved
    comments: str = ""
    known_as: str = ""  # a second name the feed has for the player, if any


@dataclass
class MatchFacts:
    """Everything the feed knows about one match."""

    external_match_id: str
    home: str
    away: str
    status: str  # feed's short status, e.g. "FT", "1H", "NS"
    finished: bool
    home_score: int | None  # 90-minute score when the feed gives one
    away_score: int | None
    events: list[MatchEvent] = field(default_factory=list)
    # Team name -> starting eleven, so a scorer outside it is a substitute.
    starters: dict[str, list[str]] = field(default_factory=dict)
    # False while the feed may still revise the match (so it isn't kept).
    final: bool = True
    # What this feed doesn't record about a match, in words, if anything.
    not_recorded: str = ""

    def to_json(self) -> dict:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict) -> "MatchFacts":
        data = dict(data)
        data["events"] = [MatchEvent(**e) for e in data.get("events", [])]
        return cls(**data)

    def scorers(self) -> list[GoalScorer]:
        """Goals credited to each scorer (own goals and shootouts excluded)."""
        counts: dict[str, GoalScorer] = {}
        for event in self.events:
            if event.kind != "Goal" or not event.player:
                continue
            detail = event.detail.lower()
            if detail in ("missed penalty", "own goal"):
                continue  # own goals/missed pens don't credit the picked scorer
            if "shootout" in event.comments.lower():
                continue
            # Key on the feed's player id when present so two same-named players
            # stay distinct; fall back to name.
            key = event.player_id or event.player
            is_pen = detail == "penalty"
            if key in counts:
                counts[key].goals += 1
                counts[key].is_penalty = counts[key].is_penalty or is_pen
            else:
                counts[key] = GoalScorer(
                    player_name=event.player,
                    goals=1,
                    is_penalty=is_pen,
                    minute=event.minute,
                    external_player_id=event.player_id,
                    team=event.team,
                    known_as=event.known_as,
                )
        return list(counts.values())


class ResultsProvider:
    """Base interface. Implementations live alongside this module."""

    name = "base"
    label = "the feed"  # how the organiser sees it named
    # True when each day is a separate request that can fail on its own.
    searches_by_day = True

    def owns(self, external_match_id: str) -> bool:
        """Whether a stored feed id is one of this provider's."""
        return True

    def is_configured(self) -> bool:
        """Whether the provider has what it needs (e.g. an API key) to run."""
        return False

    def fixtures_on(self, day: dt.date) -> list[FeedFixture]:
        """Every match the feed lists on `day`. Raises ProviderError."""
        return []

    def fetch_matches(self, external_match_ids) -> tuple[dict[str, MatchFacts], str]:
        """Facts for the given feed match ids, keyed by id.

        Returns (facts, problem). A feed with a per-minute limit can run out
        part-way: `facts` then holds what it got and `problem` says why it
        stopped (empty when everything was fetched).
        """
        return {}, ""

    def fetch_result(self, external_match_id: str) -> MatchResult | None:
        """Return the result for a linked fixture, or None if unavailable."""
        facts = self.fetch_matches([external_match_id])[0].get(str(external_match_id))
        if facts is None or not facts.finished or facts.home_score is None:
            return None
        return MatchResult(
            home_score=facts.home_score,
            away_score=facts.away_score,
            scorers=facts.scorers(),
        )
