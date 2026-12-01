"""Results-entry and pick-reconciliation operations.

Extracted from the admin so the on-brand Manage area and any other caller share
one implementation. These functions are UI-agnostic: they take a POST QueryDict
(or a GameWeek) and mutate data; the view layer handles messages/redirects.
"""

from __future__ import annotations

import datetime as dt

from django.conf import settings
from django.utils import timezone

from . import ai
from . import players as player_resolution
from . import scoring
from .models import FixtureGoal, GameWeek, Player, ScorerPick
from .providers import (
    MatchFacts,
    ProviderError,
    get_results_providers,
    provider_label,
)


def player_labels(game_week: GameWeek):
    """Scorer typeahead labels — club, or national team in international weeks."""
    return [
        p.label(international=game_week.is_international)
        for p in Player.objects.filter(is_active=True)
    ]


def unresolved_picks(game_week: GameWeek):
    """Submitted picks for the week with text but no confident Player link."""
    return ScorerPick.objects.filter(
        entry__game_week=game_week,
        entry__submitted_at__isnull=False,
        player__isnull=True,
    ).exclude(player_name="")


def reresolve_picks(game_week: GameWeek) -> None:
    """Re-run pick resolution — new players from results may now match picks."""
    for pick in ScorerPick.objects.filter(
        entry__game_week=game_week, player__isnull=True
    ).exclude(player_name=""):
        player, needs_review = player_resolution.resolve_for_pick(pick.player_name)
        if player or needs_review != pick.needs_review:
            pick.player = player
            pick.needs_review = needs_review
            pick.save(update_fields=["player", "needs_review"])


def picked_scorer_rows(game_week: GameWeek):
    """The distinct scorers picked across the week, each with its goal tally.

    This is what the organiser marks on the results screen: one row per player
    that appears in any submitted entry's scorer picks, pre-filled with any goals
    already recorded for the week. Rows are grouped by resolved Player where
    known, otherwise by normalised name, so the same person shows only once.
    """
    goals_by_pid: dict[int, int] = {}
    goals_by_norm: dict[str, int] = {}
    for g in FixtureGoal.objects.filter(game_week=game_week):
        if g.player_id:
            goals_by_pid[g.player_id] = goals_by_pid.get(g.player_id, 0) + g.goals
        else:
            key = scoring.normalize_name(g.player_name)
            goals_by_norm[key] = goals_by_norm.get(key, 0) + g.goals

    picks = ScorerPick.objects.filter(
        entry__game_week=game_week,
        entry__submitted_at__isnull=False,
    ).select_related("player")

    groups: dict[tuple, dict] = {}
    for pick in picks:
        if pick.player_id:
            key = ("p", pick.player_id)
            label = pick.player.label(international=game_week.is_international)
            player_id, name = pick.player_id, pick.player.full_name
        else:
            name = (pick.player_name or "").strip()
            if not name:
                continue
            key = ("n", scoring.normalize_name(name))
            label, player_id = name, ""
        row = groups.get(key)
        if row is None:
            row = groups[key] = {
                "player_id": player_id,
                "name": name,
                "label": label,
                "pick_count": 0,
                "needs_review": False,
                "goals": 0,
            }
        row["pick_count"] += 1
        row["needs_review"] = row["needs_review"] or pick.needs_review

    for (kind, kid), row in groups.items():
        row["goals"] = (goals_by_pid if kind == "p" else goals_by_norm).get(kid, 0)

    return sorted(groups.values(), key=lambda r: r["label"].lower())


def save_week_goals(post, game_week: GameWeek) -> None:
    """Replace the week's goal tallies from the picked-scorers list.

    The list carries a hidden player id and name per row (see
    picked_scorer_rows); a row is stored only when its goal count is 1+.
    """
    player_ids = post.getlist("wg_player")
    names = post.getlist("wg_name")
    counts = post.getlist("wg_goals")

    FixtureGoal.objects.filter(game_week=game_week).delete()
    to_create = []
    for idx, raw in enumerate(counts):
        raw = raw.strip()
        goals = int(raw) if raw.isdigit() else 0
        if goals < 1:
            continue
        pid = player_ids[idx].strip() if idx < len(player_ids) else ""
        name = names[idx].strip() if idx < len(names) else ""
        player = Player.objects.filter(pk=pid).first() if pid.isdigit() else None
        to_create.append(
            FixtureGoal(
                game_week=game_week,
                fixture=None,
                player=player,
                player_name=name or (player.full_name if player else ""),
                goals=goals,
            )
        )
    if to_create:
        FixtureGoal.objects.bulk_create(to_create)


def save_results(post, game_week: GameWeek, fixtures, questions) -> None:
    """Persist match scores, week goal tallies and T/F answers."""
    for fixture in fixtures:
        home = post.get(f"fixture_{fixture.id}_home", "").strip()
        away = post.get(f"fixture_{fixture.id}_away", "").strip()
        fixture.actual_home_score = int(home) if home.isdigit() else None
        fixture.actual_away_score = int(away) if away.isdigit() else None
        fixture.save(update_fields=["actual_home_score", "actual_away_score"])

    save_week_goals(post, game_week)

    for question in questions:
        val = post.get(f"tf_{question.id}", "")
        if val == "true":
            question.correct_answer = True
        elif val == "false":
            question.correct_answer = False
        else:
            question.correct_answer = None
        question.save(update_fields=["correct_answer"])


def autofill(game_week: GameWeek, fixtures, questions=()) -> dict:
    """Pre-fill the week's results from the feeds, with Claude as the glue.

    Links any unlinked fixtures to feed matches, then fills final scores, the
    picked players' goal tallies and the True/False answers. Everything written
    is a suggestion: the organiser reviews the form and saves. Never raises.

    Returns {configured, provider_name, ai, linked, filled, answered, reasons,
    unanswered, warnings}; `reasons` maps question id -> why it was answered
    that way, `unanswered` maps question id -> why it was left alone.
    """
    providers = get_results_providers()
    out = {
        "configured": bool(providers),
        "provider_name": provider_label(providers) or "manual",
        "ai": ai.is_configured(),
        "linked": 0,
        "filled": 0,
        "answered": 0,
        "reasons": {},
        "unanswered": {},
        "warnings": [],
    }
    if not providers:
        return out

    reresolve_picks(game_week)
    # Each fixture goes to the first provider that has it: FPL, then the rest.
    not_finished: set = set()
    for provider in providers:
        not_finished |= _link_fixtures(game_week, fixtures, provider, out)
    unlinked = [f for f in fixtures if not f.external_match_id]
    if unlinked:
        names = ", ".join(f"{f.home_team} v {f.away_team}" for f in unlinked)
        out["warnings"].append(
            f"No feed match found for: {names}. Enter those by hand, or add "
            "the feed id on the week setup page."
        )

    # Finished matches are fetched once and kept; only the rest cost a request.
    linked = [f for f in fixtures if f.external_match_id]
    facts_by_id = {}
    for fixture in linked:
        stored = fixture.feed_facts or {}
        if stored.get("external_match_id") == fixture.external_match_id:
            facts_by_id[fixture.external_match_id] = MatchFacts.from_json(stored)
    wanted = [
        f.external_match_id
        for f in linked
        if f.external_match_id not in facts_by_id
        and f.external_match_id not in not_finished
    ]
    for provider in providers:
        mine = [i for i in wanted if provider.owns(i)]
        if not mine:
            continue
        wanted = [i for i in wanted if i not in mine]
        fetched, problem = provider.fetch_matches(mine)
        facts_by_id.update(fetched)
        if problem:
            out["warnings"].append(
                f"Fetched {len(fetched)} of {len(mine)} match(es) from "
                f"{provider.label}, then stopped: {problem}. Click Auto-fill "
                "again in a minute for the rest — what was fetched is kept."
            )

    finished = []  # (fixture, facts) for matches the feed says are over
    for fixture in linked:
        facts = facts_by_id.get(fixture.external_match_id)
        if facts is None or not facts.finished or facts.home_score is None:
            continue
        fixture.actual_home_score = facts.home_score
        fixture.actual_away_score = facts.away_score
        # Kept only once the feed won't revise it (see MatchFacts.final).
        fixture.feed_facts = facts.to_json() if facts.final else None
        fixture.save(
            update_fields=["actual_home_score", "actual_away_score", "feed_facts"]
        )
        finished.append((fixture, facts))
    out["filled"] = len(finished)
    if not finished:
        return out

    rows = picked_scorer_rows(game_week)
    scorers = [(fixture, s) for fixture, facts in finished for s in facts.scorers()]
    matched, unmatched = _match_scorers_exactly(scorers, rows)
    open_questions = list(questions)

    answers = {}
    ai_matched = False
    if out["ai"] and (open_questions or (unmatched and rows)):
        try:
            ai_matches, answers = ai.review_week(
                matches=_match_payload(fixtures, dict((f.id, m) for f, m in finished)),
                totals=_totals(fixtures),
                questions=[{"ref": q.id, "text": q.text} for q in open_questions],
                feed_scorers=[
                    {
                        "ref": n,
                        "name": s.player_name,
                        **({"known_as": s.known_as} if s.known_as else {}),
                        "team": s.team,
                        "goals": s.goals,
                    }
                    for n, (_, s) in enumerate(scorers)
                    if n in unmatched
                ],
                picked_players=[
                    {"ref": n, "name": row["label"]} for n, row in enumerate(rows)
                ],
            )
        except ai.AIError as exc:
            out["warnings"].append(
                f"The AI step failed ({exc}), so scorer names were matched "
                "exactly only and the questions were left alone."
            )
        else:
            ai_matched = True
            for scorer_ref, row_ref in ai_matches.items():
                if scorer_ref in unmatched and 0 <= row_ref < len(rows):
                    matched[scorer_ref] = row_ref
                    unmatched.discard(scorer_ref)
    if not ai_matched:
        # No AI (or it failed): fall back to an initial-and-surname match.
        for scorer_ref in sorted(unmatched):
            row_ref = _initial_surname_match(scorers[scorer_ref][1].player_name, rows)
            if row_ref is not None:
                matched[scorer_ref] = row_ref

    _store_goals(game_week, scorers, rows, matched)

    for question in open_questions:
        value, reason = answers.get(question.id, (None, ""))
        if value is None:
            if reason:
                out["unanswered"][question.id] = reason
            continue
        question.correct_answer = value
        question.save(update_fields=["correct_answer"])
        out["reasons"][question.id] = reason
    out["answered"] = len(out["reasons"])
    return out


def _link_fixtures(game_week: GameWeek, fixtures, provider, out) -> set:
    """Give each unlinked fixture its feed match id.

    Searches the feed day by day from the deadline (or on a fixture's own
    kickoff date), links exact team-name matches itself and hands the rest —
    "Spurs" v "Tottenham" — to Claude. Returns the ids of matches the search
    showed as not yet finished, which aren't worth fetching.
    """
    not_finished: set = set()
    unlinked = [f for f in fixtures if not f.external_match_id]
    if not unlinked:
        return not_finished

    today = timezone.localdate()
    days = {timezone.localtime(f.kickoff).date() for f in unlinked if f.kickoff}
    if any(not f.kickoff for f in unlinked):
        start = timezone.localtime(game_week.deadline).date()
        days |= {
            start + dt.timedelta(days=n)
            for n in range(settings.APIFOOTBALL_SEARCH_DAYS)
        }

    used = {f.external_match_id for f in fixtures if f.external_match_id}
    candidates = []
    for day in sorted(d for d in days if d <= today):
        try:
            found = provider.fixtures_on(day)
        except ProviderError as exc:
            if not provider.searches_by_day:
                out["warnings"].append(f"Couldn't search {provider.label}: {exc}")
                break
            out["warnings"].append(
                f"Couldn't search {provider.label} for "
                f"{day:%a} {day.day} {day:%b}: {exc}"
            )
            continue
        candidates += found
        not_finished |= {c.external_match_id for c in found if not c.finished}
        by_teams = {
            (scoring.normalize_name(c.home), scoring.normalize_name(c.away)): c
            for c in found
        }
        for fixture in list(unlinked):
            key = (
                scoring.normalize_name(fixture.home_team),
                scoring.normalize_name(fixture.away_team),
            )
            match = by_teams.get(key)
            if match and match.external_match_id not in used:
                _set_link(fixture, match.external_match_id, used, out)
                unlinked.remove(fixture)
        if not unlinked:
            return not_finished

    countries = {c.lower() for c in settings.APIFOOTBALL_COUNTRIES}
    offered = {
        c.external_match_id: c
        for c in candidates
        if c.external_match_id not in used
        and (not c.country or not countries or c.country.lower() in countries)
    }
    if unlinked and offered and out["ai"]:
        try:
            links = ai.link_fixtures(
                [
                    {"fixture": f.id, "home": f.home_team, "away": f.away_team}
                    for f in unlinked
                ],
                [
                    {
                        "match_id": c.external_match_id,
                        "home": c.home,
                        "away": c.away,
                        "league": c.league,
                        "country": c.country,
                        "kickoff": c.kickoff,
                    }
                    for c in offered.values()
                ],
            )
        except ai.AIError as exc:
            out["warnings"].append(
                f"The AI couldn't link the fixtures to {provider.label} ({exc})."
            )
        else:
            for fixture in list(unlinked):
                match_id = links.get(fixture.id)
                if match_id in offered and match_id not in used:
                    _set_link(fixture, match_id, used, out)
                    unlinked.remove(fixture)

    return not_finished


def _set_link(fixture, match_id, used, out) -> None:
    fixture.external_match_id = match_id
    fixture.save(update_fields=["external_match_id"])
    used.add(match_id)
    out["linked"] += 1


def _row_key(row) -> tuple:
    """Identity of a picked-scorer row, matching picked_scorer_rows' grouping."""
    if row["player_id"]:
        return ("p", row["player_id"])
    return ("n", scoring.normalize_name(row["name"]))


def _match_scorers_exactly(scorers, rows):
    """Match feed scorers to picked rows by feed id, then by exact name.

    Returns ({scorer index: row index}, {unmatched scorer indexes}). A scorer
    whose feed id belongs to a known player nobody picked is settled — not
    picked — and is in neither.
    """
    row_by_pid = {row["player_id"]: n for n, row in enumerate(rows) if row["player_id"]}
    rows_by_name: dict[str, list[int]] = {}
    for n, row in enumerate(rows):
        rows_by_name.setdefault(scoring.normalize_name(row["name"]), []).append(n)
    ext_ids = [s.external_player_id for _, s in scorers if s.external_player_id]
    players_by_ext = {
        p.external_player_id: p
        for p in Player.objects.filter(external_player_id__in=ext_ids)
    }

    matched, unmatched = {}, set()
    for n, (_, scorer) in enumerate(scorers):
        known = players_by_ext.get(scorer.external_player_id)
        if known is not None:
            if known.id in row_by_pid:
                matched[n] = row_by_pid[known.id]
            continue
        # The feed's full name, or failing that its second name for the player.
        same_name = []
        for name in (scorer.player_name, scorer.known_as):
            same_name = rows_by_name.get(scoring.normalize_name(name), []) if name else []
            if len(same_name) == 1:
                break
        if len(same_name) == 1:
            matched[n] = same_name[0]
            # An exact full-name match is safe to remember by feed id.
            pid = rows[same_name[0]]["player_id"]
            if pid and scorer.external_player_id:
                Player.objects.filter(pk=pid, external_player_id="").update(
                    external_player_id=scorer.external_player_id
                )
        else:
            unmatched.add(n)
    return matched, unmatched


def _initial_surname_match(feed_name: str, rows):
    """Row index for a feed name like "C. Palmer", or None unless exactly one fits."""
    tokens = scoring.normalize_name(feed_name).split()
    if not tokens:
        return None
    hits = []
    for n, row in enumerate(rows):
        theirs = scoring.normalize_name(row["name"]).split()
        if not theirs or theirs[-1] != tokens[-1]:
            continue
        if len(tokens) == 1 or len(theirs) == 1 or theirs[0][0] == tokens[0][0]:
            hits.append(n)
    return hits[0] if len(hits) == 1 else None


def _store_goals(game_week: GameWeek, scorers, rows, matched) -> None:
    """Replace the week's feed goal tallies with the freshly matched ones.

    Hand-entered tallies (no fixture) survive for players the feed has nothing
    for — a scorer in a match the feed couldn't link — and are replaced for
    players it does cover, so re-running auto-fill never double-counts.
    """
    covered = {_row_key(rows[row_ref]) for row_ref in matched.values()}
    for goal in FixtureGoal.objects.filter(game_week=game_week):
        key = (
            ("p", goal.player_id)
            if goal.player_id
            else ("n", scoring.normalize_name(goal.player_name))
        )
        if goal.fixture_id is not None or key in covered:
            goal.delete()

    players = Player.objects.in_bulk(
        [rows[r]["player_id"] for r in matched.values() if rows[r]["player_id"]]
    )
    for scorer_ref, row_ref in matched.items():
        fixture, scorer = scorers[scorer_ref]
        row = rows[row_ref]
        FixtureGoal.objects.create(
            game_week=game_week,
            fixture=fixture,
            player=players.get(row["player_id"]) if row["player_id"] else None,
            player_name=row["name"],
            goals=scorer.goals,
            is_penalty=scorer.is_penalty,
            minute=scorer.minute,
        )


def _match_payload(fixtures, facts_by_fixture_id) -> list[dict]:
    """The week's matches as Claude sees them (see ai._REVIEW_SYSTEM)."""
    payload = []
    for fixture in fixtures:
        facts = facts_by_fixture_id.get(fixture.id)
        entry = {"match": f"{fixture.home_team} v {fixture.away_team}"}
        if facts is not None:
            entry.update(
                state="finished",
                feed_names=f"{facts.home} v {facts.away}",
                score=[facts.home_score, facts.away_score],
                events=[
                    {
                        k: v
                        for k, v in {
                            "minute": e.minute,
                            "team": e.team,
                            "type": e.kind,
                            "detail": e.detail,
                            "player": e.player,
                            "known_as": e.known_as,
                            "other_player": e.assist,
                            "comments": e.comments,
                        }.items()
                        if v not in ("", None)
                    }
                    for e in facts.events
                ],
                starters=facts.starters,
            )
            if facts.not_recorded:
                entry["not_recorded"] = facts.not_recorded
        elif fixture.has_result:
            entry.update(
                state="score only",
                score=[fixture.actual_home_score, fixture.actual_away_score],
            )
        else:
            entry["state"] = "no result yet"
        payload.append(entry)
    return payload


def _totals(fixtures) -> dict:
    """Sums over the matches that have a score, so Claude needn't re-add them."""
    scored = [f for f in fixtures if f.has_result]
    home = sum(f.actual_home_score for f in scored)
    away = sum(f.actual_away_score for f in scored)
    return {
        "matches_in_week": len(fixtures),
        "matches_with_a_score": len(scored),
        "total_goals": home + away,
        "home_team_goals": home,
        "away_team_goals": away,
        "home_wins": sum(f.actual_home_score > f.actual_away_score for f in scored),
        "away_wins": sum(f.actual_home_score < f.actual_away_score for f in scored),
        "draws": sum(f.actual_home_score == f.actual_away_score for f in scored),
        "goalless_draws": sum(
            f.actual_home_score == 0 and f.actual_away_score == 0 for f in scored
        ),
    }


def reconcile_rows(game_week: GameWeek):
    """Rows for the reconcile screen: each unresolved pick + likely matches."""
    rows = []
    for pick in unresolved_picks(game_week).select_related("entry__participant"):
        suggestions = player_resolution._candidates(
            player_resolution.parse_label(pick.player_name)[0], active_only=True
        )
        rows.append({"pick": pick, "suggestions": suggestions})
    return rows


def apply_reconcile(post, game_week: GameWeek) -> tuple[int, int]:
    """Apply reconcile choices. Returns (picks_updated, players_created)."""
    updated = created = 0
    for pick in unresolved_picks(game_week):
        raw = post.get(f"pick_{pick.id}", "").strip()
        if not raw:
            continue
        if raw == "new":
            typed = post.get(f"new_name_{pick.id}", "").strip() or pick.player_name
            name, club_from_text = player_resolution.parse_label(typed)
            club = post.get(f"new_club_{pick.id}", "").strip() or club_from_text
            national_team = post.get(f"new_natteam_{pick.id}", "").strip()
            if not name:
                continue
            before = Player.objects.count()
            player = player_resolution.resolve_or_create(
                name, club=club, national_team=national_team
            )
            if Player.objects.count() > before:
                created += 1
        else:
            player = Player.objects.filter(pk=raw).first() if raw.isdigit() else None
        if player:
            pick.player = player
            pick.needs_review = False
            pick.save(update_fields=["player", "needs_review"])
            updated += 1
    return updated, created
