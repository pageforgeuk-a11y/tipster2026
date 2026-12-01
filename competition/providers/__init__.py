"""Results provider selection.

`get_results_providers()` returns the usable providers in the order they are
tried for each fixture. With RESULTS_PROVIDER set to "auto" that is FPL (the
Premier League, no key needed) and then API-Football when a key is present.
"""

from django.conf import settings

from .apifootball import APIFootballProvider
from .base import (
    FeedFixture,
    GoalScorer,
    MatchEvent,
    MatchFacts,
    MatchResult,
    ProviderError,
    ResultsProvider,
)
from .fpl import FPLProvider
from .manual import ManualProvider

__all__ = [
    "FeedFixture",
    "GoalScorer",
    "MatchEvent",
    "MatchFacts",
    "ProviderError",
    "MatchResult",
    "ResultsProvider",
    "ManualProvider",
    "APIFootballProvider",
    "FPLProvider",
    "get_results_providers",
    "provider_label",
]


def get_results_providers() -> list[ResultsProvider]:
    choice = settings.RESULTS_PROVIDER
    if choice == "manual":
        return []
    if choice == "fpl":
        candidates = [FPLProvider()]
    elif choice == "apifootball":
        candidates = [APIFootballProvider()]
    else:  # auto
        candidates = [FPLProvider(), APIFootballProvider()]
    return [p for p in candidates if p.is_configured()]


def provider_label(providers) -> str:
    """ "FPL and API-Football" — for buttons and messages."""
    return " and ".join(p.label for p in providers)
