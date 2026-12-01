"""Claude as the glue between the results feed and the week's sheet.

The feed (competition.providers) supplies the facts. Claude does only the fuzzy
parts a lookup table can't:

* linking our free-text fixtures ("Spurs v Man Utd") to the feed's matches;
* matching the feed's scorer names ("C. Palmer") to the players people picked;
* answering the week's True/False questions from the match events.

Everything here is a suggestion that pre-fills the results form — the organiser
reviews and saves. With no ANTHROPIC_API_KEY the callers fall back to exact
matching and leave the questions for manual entry.
"""

from __future__ import annotations

import json
import logging
from typing import Literal

from django.conf import settings
from pydantic import BaseModel

logger = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Models that can hand a declined request to another model server-side.
FALLBACK_MODELS = {
    "claude-fable-5-2",
    "claude-fable-5-1",
    "claude-opus-5-5",
    "claude-opus-5",
    "claude-sonnet-5-5",
}


class AIError(Exception):
    """The AI call failed; the message is safe to show the organiser."""


def is_configured() -> bool:
    return bool(settings.ANTHROPIC_API_KEY)


def _ask(system: str, payload: dict, schema: type[BaseModel], effort: str):
    """One structured-output request; returns a validated `schema` instance."""
    import anthropic  # imported lazily: only the auto-fill button needs it

    client = anthropic.Anthropic(
        api_key=settings.ANTHROPIC_API_KEY, timeout=25.0, max_retries=0
    )
    extra = {}
    if settings.AI_MODEL in FALLBACK_MODELS:
        extra = {"betas": [FALLBACK_BETA], "fallbacks": "default"}
    try:
        response = client.beta.messages.parse(
            model=settings.AI_MODEL,
            max_tokens=16000,
            system=system,
            messages=[
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}
            ],
            output_config={"effort": effort},
            output_format=schema,
            **extra,
        )
    except anthropic.AuthenticationError as exc:
        raise AIError("the Anthropic API key was rejected") from exc
    except anthropic.RateLimitError as exc:
        raise AIError("the Anthropic API is rate-limiting us; try again shortly") from exc
    except anthropic.APIStatusError as exc:
        logger.warning("Claude request failed: %s", exc)
        raise AIError(f"the Anthropic API returned an error ({exc.status_code})") from exc
    except anthropic.APIConnectionError as exc:
        raise AIError("the Anthropic API couldn't be reached or timed out") from exc

    if response.stop_reason != "end_turn" or response.parsed_output is None:
        logger.warning("Claude stopped with %s", response.stop_reason)
        raise AIError(f"the AI gave no usable answer ({response.stop_reason})")
    return response.parsed_output


# --- Linking fixtures to feed matches ----------------------------------------


class _Link(BaseModel):
    fixture: int
    match_id: str


class _Links(BaseModel):
    links: list[_Link]


_LINK_SYSTEM = """\
You link a football tipping competition's fixtures to matches in a results feed.

The organiser types team names loosely ("Spurs", "Man Utd", "Nottm Forest",
"Wolves"); the feed uses official names ("Tottenham", "Manchester United",
"Nottingham Forest"). For each entry in `fixtures`, find the one entry in
`feed_matches` that is the same match: the same two clubs or countries, with the
same team at home.

Return a link only when you are confident it is the same senior men's match
unless the fixture text says otherwise. Watch for near-misses that share a name:
women's, under-21 and reserve sides, and different clubs with similar names.
Leave a fixture out of `links` when nothing in the feed matches it — a missing
link is corrected by hand in seconds, a wrong one puts the wrong result on the
sheet. Use each feed match at most once.
"""


def link_fixtures(fixtures: list[dict], feed_matches: list[dict]) -> dict[int, str]:
    """Map fixture ref -> feed match id for the fixtures Claude can place.

    `fixtures` are {"fixture": ref, "home", "away"}; `feed_matches` are
    {"match_id", "home", "away", "league", "country", "kickoff"}.
    """
    result = _ask(
        _LINK_SYSTEM,
        {"fixtures": fixtures, "feed_matches": feed_matches},
        _Links,
        effort="low",
    )
    return {link.fixture: link.match_id for link in result.links}


# --- Scorer names and True/False answers --------------------------------------


class _ScorerMatch(BaseModel):
    scorer: int
    picked: int


class _Answer(BaseModel):
    question: int
    answer: Literal["true", "false", "unknown"]
    reason: str


class _Review(BaseModel):
    scorer_matches: list[_ScorerMatch]
    answers: list[_Answer]


_REVIEW_SYSTEM = """\
You help the organiser of a football tipping competition mark the week's sheet
from a results feed. The input has two independent jobs; do both.

1. Scorer names. `feed_scorers` are players the feed credits with goals this
week, named the feed's way (often an initial and surname, "C. Palmer").
`picked_players` are the players competitors picked, named the organiser's way
("Cole Palmer (Chelsea)"; the bracket is a club or country, itself loosely
written). For each feed scorer who is one of the picked players, add
{scorer, picked} to `scorer_matches` using their `ref` numbers. Most scorers
will not have been picked by anyone: leave those out. Use the team as well as
the name, so that two players sharing a surname are not confused, and leave a
scorer out when you can't tell which picked player they are.

2. True/False questions. `questions` are statements about this week's
`matches`, which are the only matches that count. Each match has a `state`:
"finished" (its score and events are final), "score only" (the final score was
entered by hand, with no event data), or "no result yet". `totals` has sums the
organiser's sheet already holds for the matches that have a score, so use those
figures rather than re-adding them. For each question answer "true" or "false"
only when the data settles it, and "unknown" otherwise. A statement can be
settled before every match is in — one red card already makes "a red card is
shown" true — but when the outstanding matches could still change the answer,
or the question needs event data that a "score only" match lacks, or it asks
about something the data doesn't cover, answer "unknown". The organiser fills
in unknowns by hand, so "unknown" is always better than a guess.

Matches come from different sources. A match with `not_recorded` came from one
that doesn't record the things listed there: its events have no minutes, and a
goal there may or may not have been a penalty. When a question turns on
something a finished match doesn't record, answer "unknown" unless another
match already settles it. A player's `known_as` is a second name for the same
person.

Notes on the data: goals with detail "Own Goal" are not credited to the named
player as a scorer; "Missed Penalty" is not a goal; events commented "Penalty
Shootout" are not part of the match. `starters` lists each team's starting
eleven, so a scorer who is not among them came on as a substitute; a match
without `starters` doesn't say who started. Scores are after 90 minutes.

Give every question exactly one entry in `answers`. Write `reason` as one short
plain sentence the organiser can check at a glance, naming the match, player or
figure that decides it — or what is missing, for an "unknown".
"""


def review_week(
    matches: list[dict],
    totals: dict,
    questions: list[dict],
    feed_scorers: list[dict],
    picked_players: list[dict],
):
    """Match scorer names and answer the questions in one request.

    Returns (scorer_matches, answers): a {scorer ref: picked ref} dict, and a
    {question ref: (True | False | None, reason)} dict.
    """
    result = _ask(
        _REVIEW_SYSTEM,
        {
            "matches": matches,
            "totals": totals,
            "questions": questions,
            "feed_scorers": feed_scorers,
            "picked_players": picked_players,
        },
        _Review,
        effort="medium",
    )
    scorer_matches = {m.scorer: m.picked for m in result.scorer_matches}
    values = {"true": True, "false": False, "unknown": None}
    answers = {a.question: (values[a.answer], a.reason.strip()) for a in result.answers}
    return scorer_matches, answers
