"""On-brand organiser "Manage" area (Phase A).

Access is gated to superusers or members of the "Organiser" group. This is the
day-to-day organiser tool; the stock Django admin remains for the superuser as a
low-level fallback.
"""

from functools import wraps

from django.contrib import messages
from django.contrib.auth.models import Group
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from . import players as player_resolution
from . import ai, results_ops, services
from .forms import (
    GameWeekForm,
    ParticipantForm,
    PlayerForm,
    QuestionTemplateForm,
    SeasonForm,
    TeamForm,
)
from .models import (
    Entry,
    Fixture,
    GameWeek,
    Participant,
    Player,
    QuestionTemplate,
    ScorerPick,
    Season,
    Team,
    TrueFalseQuestion,
)
from .providers import get_results_providers, provider_label

FIXTURE_COUNT = 10
QUESTION_COUNT = 8

ORGANISER_GROUP = "Organiser"


def is_organiser(user) -> bool:
    return user.is_authenticated and (
        user.is_superuser or user.groups.filter(name=ORGANISER_GROUP).exists()
    )


def organiser_required(view):
    @wraps(view)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if not is_organiser(request.user):
            raise PermissionDenied("Organiser access required.")
        return view(request, *args, **kwargs)

    return _wrapped


WEEKS_PAGE = 5


@organiser_required
def dashboard(request):
    season = Season.objects.filter(is_active=True).first()
    weeks = []
    total_weeks = 0
    # Newest week first, WEEKS_PAGE at a time; "Show more" bumps ?show= by a page.
    try:
        show = max(WEEKS_PAGE, int(request.GET.get("show", WEEKS_PAGE)))
    except ValueError:
        show = WEEKS_PAGE
    if season:
        week_qs = GameWeek.objects.filter(season=season)
        total_weeks = week_qs.count()
        weeks = list(
            week_qs.order_by("-week_number").prefetch_related("fixtures", "questions")[
                :show
            ]
        )
        submitted = dict(
            Entry.objects.filter(game_week__season=season, submitted_at__isnull=False)
            .values_list("game_week")
            .annotate(c=Count("id"))
        )
        unresolved = dict(
            ScorerPick.objects.filter(
                entry__game_week__season=season,
                entry__submitted_at__isnull=False,
                player__isnull=True,
            )
            .exclude(player_name="")
            .values_list("entry__game_week")
            .annotate(c=Count("id"))
        )
        locked = dict(
            Entry.objects.filter(game_week__season=season, is_locked=True)
            .values_list("game_week")
            .annotate(c=Count("id"))
        )
        for w in weeks:
            fixtures = list(w.fixtures.all())
            questions = list(w.questions.all())
            w.submitted_count = submitted.get(w.id, 0)
            w.unresolved_count = unresolved.get(w.id, 0)
            w.locked_count = locked.get(w.id, 0)
            w.fixture_count = len(fixtures)
            w.question_count = len(questions)
            # Nudge: deadline gone but not finalised yet.
            w.needs_attention = (
                w.is_past_deadline and w.status != GameWeek.Status.FINALISED
            ) or w.unresolved_count > 0

    return render(
        request,
        "competition/manage/dashboard.html",
        {
            "season": season,
            "weeks": weeks,
            "remaining_weeks": max(total_weeks - len(weeks), 0),
            "next_show": show + WEEKS_PAGE,
            "next_batch": min(WEEKS_PAGE, max(total_weeks - len(weeks), 0)),
            "participant_count": (
                Participant.objects.filter(season=season).count() if season else 0
            ),
            "player_count": Player.objects.filter(is_active=True).count(),
        },
    )


@organiser_required
def week_action(request, gw_id):
    """Quick status changes from the dashboard (open / lock / finalise)."""
    game_week = get_object_or_404(GameWeek, pk=gw_id)
    if request.method != "POST":
        return redirect("manage:dashboard")
    action = request.POST.get("action")
    if action == "open":
        game_week.status = GameWeek.Status.OPEN
        game_week.save(update_fields=["status"])
        messages.success(request, f"GW{game_week.week_number} opened to players.")
    elif action == "lock":
        game_week.status = GameWeek.Status.LOCKED
        game_week.save(update_fields=["status"])
        messages.success(request, f"GW{game_week.week_number} locked.")
    elif action == "finalise":
        services.recompute_game_week(game_week)
        game_week.status = GameWeek.Status.FINALISED
        game_week.save(update_fields=["status"])
        messages.success(
            request, f"GW{game_week.week_number} scored."
        )
    return redirect("manage:dashboard")


@organiser_required
def week_new(request):
    season = Season.objects.filter(is_active=True).first()
    if season is None:
        messages.error(request, "Create and activate a season before adding weeks.")
        return redirect("manage:dashboard")

    if request.method == "POST":
        form = GameWeekForm(request.POST)
        form.instance.season = season  # set before validation (unique week_number)
        if form.is_valid():
            game_week = form.save()
            messages.success(
                request,
                f"GW{game_week.week_number} created — now add fixtures and questions.",
            )
            return redirect("manage:week_setup", gw_id=game_week.id)
    else:
        last = GameWeek.objects.filter(season=season).order_by("-week_number").first()
        form = GameWeekForm(
            initial={"week_number": (last.week_number + 1) if last else 1}
        )

    return render(
        request, "competition/manage/week_new.html", {"form": form, "season": season}
    )


def _save_setup(post, game_week):
    """Persist the 10 fixtures and 8 questions from the setup form.

    A row with both team names (or question text) blank deletes any existing
    entry at that position; otherwise it's created/updated.
    """
    for order in range(1, FIXTURE_COUNT + 1):
        home = post.get(f"fix_{order}_home", "").strip()
        away = post.get(f"fix_{order}_away", "").strip()
        ext = post.get(f"fix_{order}_ext", "").strip()
        kickoff_raw = post.get(f"fix_{order}_kickoff", "").strip()
        existing = Fixture.objects.filter(game_week=game_week, order=order).first()
        if home or away:
            kickoff = None
            if kickoff_raw:
                dt = parse_datetime(kickoff_raw)
                if dt is not None:
                    kickoff = timezone.make_aware(dt) if timezone.is_naive(dt) else dt
            Fixture.objects.update_or_create(
                game_week=game_week,
                order=order,
                defaults={
                    "home_team": home,
                    "away_team": away,
                    "external_match_id": ext,
                    "kickoff": kickoff,
                },
            )
        elif existing:
            existing.delete()

    for order in range(1, QUESTION_COUNT + 1):
        text = post.get(f"q_{order}", "").strip()
        existing = TrueFalseQuestion.objects.filter(
            game_week=game_week, order=order
        ).first()
        if text:
            TrueFalseQuestion.objects.update_or_create(
                game_week=game_week, order=order, defaults={"text": text}
            )
        elif existing:
            existing.delete()


@organiser_required
def week_setup(request, gw_id):
    game_week = get_object_or_404(GameWeek, pk=gw_id)

    if request.method == "POST":
        form = GameWeekForm(request.POST, instance=game_week)
        if form.is_valid():
            form.save()
            _save_setup(request.POST, game_week)
            messages.success(request, f"GW{game_week.week_number} setup saved.")
            return redirect("manage:dashboard")
    else:
        form = GameWeekForm(instance=game_week)

    fixtures = {f.order: f for f in game_week.fixtures.all()}
    questions = {q.order: q for q in game_week.questions.all()}
    fixture_rows = []
    for order in range(1, FIXTURE_COUNT + 1):
        f = fixtures.get(order)
        kickoff_val = (
            timezone.localtime(f.kickoff).strftime("%Y-%m-%dT%H:%M")
            if f and f.kickoff
            else ""
        )
        fixture_rows.append({"order": order, "f": f, "kickoff_val": kickoff_val})
    question_rows = [
        {"order": o, "q": questions.get(o)} for o in range(1, QUESTION_COUNT + 1)
    ]

    return render(
        request,
        "competition/manage/week_setup.html",
        {
            "game_week": game_week,
            "form": form,
            "fixture_rows": fixture_rows,
            "question_rows": question_rows,
            "team_suggestions": list(
                Team.objects.filter(is_active=True).values_list("name", flat=True)
            ),
            "question_suggestions": list(
                QuestionTemplate.objects.filter(is_active=True).values_list(
                    "text", flat=True
                )
            ),
        },
    )


def _reasons_key(gw_id) -> str:
    return f"autofill_reasons_{gw_id}"


@organiser_required
def results(request, gw_id):
    game_week = get_object_or_404(GameWeek, pk=gw_id)
    fixtures = list(game_week.fixtures.all())
    questions = list(game_week.questions.all())

    if request.method == "POST":
        action = request.POST.get("action", "save")

        if action == "autofill":
            outcome = results_ops.autofill(game_week, fixtures, questions)
            if not outcome["configured"]:
                messages.warning(
                    request,
                    f"No results provider configured ({outcome['provider_name']}); "
                    "enter results manually.",
                )
                return redirect("manage:results", gw_id=gw_id)
            summary = (
                f"Auto-filled {outcome['filled']} of {len(fixtures)} fixture(s) "
                f"from {outcome['provider_name']}"
            )
            if outcome["linked"]:
                summary += f", linking {outcome['linked']} to the feed"
            if questions and outcome["ai"]:
                summary += (
                    f", and answered {outcome['answered']} of {len(questions)} "
                    "question(s)"
                )
            messages.success(request, summary + ". Review everything, then save.")
            for warning in outcome["warnings"]:
                messages.warning(request, warning)
            if not outcome["ai"]:
                messages.info(
                    request,
                    "No ANTHROPIC_API_KEY is set, so only exact name matches were "
                    "made and the True/False questions were left for you.",
                )
            # Shown once beside each question on the next page load.
            notes = {
                str(qid): f"Auto-filled: {reason}"
                for qid, reason in outcome["reasons"].items()
            }
            notes.update(
                (str(qid), f"Not auto-filled: {reason}")
                for qid, reason in outcome["unanswered"].items()
            )
            request.session[_reasons_key(gw_id)] = notes
            return redirect("manage:results", gw_id=gw_id)

        results_ops.save_results(request.POST, game_week, fixtures, questions)
        results_ops.reresolve_picks(game_week)

        # Saving scores the week by default; the "save only" tickbox opts out
        # (e.g. parking half-entered results without publishing scores).
        if not request.POST.get("skip_scoring"):
            services.recompute_game_week(game_week)
            game_week.status = GameWeek.Status.FINALISED
            game_week.save(update_fields=["status"])
            messages.success(
                request,
                "Results saved and all entries scored. Save again whenever "
                "more results come in.",
            )
            return redirect("manage:dashboard")

        if game_week.status in (GameWeek.Status.OPEN, GameWeek.Status.LOCKED):
            game_week.status = GameWeek.Status.RESULTS_IN
            game_week.save(update_fields=["status"])
        messages.success(request, "Results saved (not yet scored).")
        return redirect("manage:results", gw_id=gw_id)

    reasons = request.session.pop(_reasons_key(gw_id), {})
    for question in questions:
        question.autofill_reason = reasons.get(str(question.id), "")

    providers = get_results_providers()
    return render(
        request,
        "competition/manage/results.html",
        {
            "ai_configured": ai.is_configured(),
            "game_week": game_week,
            "fixtures": fixtures,
            "questions": questions,
            "provider_name": provider_label(providers),
            "provider_configured": bool(providers),
            "scorer_rows": results_ops.picked_scorer_rows(game_week),
            "unresolved_count": results_ops.unresolved_picks(game_week).count(),
        },
    )


@organiser_required
def week_entries(request, gw_id):
    """List a week's entries and let the organiser lock / unlock each one.

    A player's entry locks automatically when they email it to the organiser;
    this is where the organiser reverses that (e.g. a player spotted a mistake)
    or locks one manually.
    """
    game_week = get_object_or_404(GameWeek, pk=gw_id)

    if request.method == "POST":
        action = request.POST.get("action")
        entry = Entry.objects.filter(
            pk=request.POST.get("entry_id"), game_week=game_week
        ).select_related("participant").first()
        if entry is None:
            messages.error(request, "That entry no longer exists.")
        elif action == "unlock":
            entry.is_locked = False
            entry.save(update_fields=["is_locked"])
            messages.success(
                request,
                f"Unlocked {entry.participant.display_name}’s entry — they can "
                "edit it again until the deadline.",
            )
        elif action == "lock":
            entry.is_locked = True
            entry.save(update_fields=["is_locked"])
            messages.success(
                request, f"Locked {entry.participant.display_name}’s entry."
            )
        return redirect("manage:week_entries", gw_id=gw_id)

    entries = list(
        Entry.objects.filter(game_week=game_week)
        .select_related("participant")
        .order_by("participant__display_name")
    )
    return render(
        request,
        "competition/manage/week_entries.html",
        {"game_week": game_week, "entries": entries},
    )


@organiser_required
def reconcile(request, gw_id):
    game_week = get_object_or_404(GameWeek, pk=gw_id)

    if request.method == "POST":
        updated, created = results_ops.apply_reconcile(request.POST, game_week)
        msg = f"Reconciled {updated} pick(s)."
        if created:
            msg += f" Created {created} new player(s)."
        messages.success(request, msg)
        if request.POST.get("then") == "finalise":
            services.recompute_game_week(game_week)
            game_week.status = GameWeek.Status.FINALISED
            game_week.save(update_fields=["status"])
            messages.success(request, "Week scored.")
            return redirect("manage:dashboard")
        return redirect("manage:reconcile", gw_id=gw_id)

    return render(
        request,
        "competition/manage/reconcile.html",
        {
            "game_week": game_week,
            "rows": results_ops.reconcile_rows(game_week),
            "all_players": Player.objects.filter(is_active=True),
        },
    )


# --- generic CRUD helpers ----------------------------------------------------


def _search(model, q, fields):
    qs = model.objects.all()
    if q:
        cond = Q()
        for f in fields:
            cond |= Q(**{f + "__icontains": q})
        qs = qs.filter(cond)
    return qs


def _modelform(request, form_class, instance, title, list_url, delete_url=None):
    if request.method == "POST":
        form = form_class(request.POST, instance=instance)
        if form.is_valid():
            form.save()
            messages.success(request, "Saved.")
            return redirect(list_url)
    else:
        form = form_class(instance=instance)
    return render(
        request,
        "competition/manage/form.html",
        {
            "form": form,
            "title": title,
            "back_url": list_url,
            "delete_url": delete_url,
            "team_suggestions": _team_names(),
        },
    )


# --- players -----------------------------------------------------------------


@organiser_required
def players(request):
    q = request.GET.get("q", "").strip()
    rows = _search(Player, q, ["full_name", "club", "national_team"]).order_by(
        "full_name"
    )
    return render(
        request,
        "competition/manage/players.html",
        {"players": rows, "q": q, "team_suggestions": _team_names()},
    )


@organiser_required
def player_new(request):
    return _modelform(request, PlayerForm, None, "New player", reverse("manage:players"))


@organiser_required
def player_edit(request, pk):
    player = get_object_or_404(Player, pk=pk)
    return _modelform(
        request,
        PlayerForm,
        player,
        f"Edit {player.full_name}",
        reverse("manage:players"),
        delete_url=reverse("manage:player_delete", args=[pk]),
    )


@organiser_required
def player_delete(request, pk):
    if request.method == "POST":
        Player.objects.filter(pk=pk).delete()
        messages.success(request, "Player deleted.")
    return redirect("manage:players")


@organiser_required
def players_merge(request):
    ids = request.POST.getlist("ids")
    chosen = list(Player.objects.filter(id__in=ids).order_by("full_name", "id"))
    if len(chosen) < 2:
        messages.warning(request, "Select two or more players to merge.")
    else:
        primary, dupes = chosen[0], chosen[1:]
        merged = player_resolution.merge_players(primary, dupes)
        messages.success(
            request,
            f"Merged {merged} player(s) into “{primary}”. Rescore affected weeks "
            "to refresh scores.",
        )
    return redirect("manage:players")


def _team_names():
    return list(Team.objects.filter(is_active=True).values_list("name", flat=True))


# --- teams -------------------------------------------------------------------


@organiser_required
def teams(request):
    q = request.GET.get("q", "").strip()
    rows = _search(Team, q, ["name", "short_name"]).order_by("name")
    return render(request, "competition/manage/teams.html", {"teams": rows, "q": q})


@organiser_required
def team_new(request):
    return _modelform(request, TeamForm, None, "New team", reverse("manage:teams"))


@organiser_required
def team_edit(request, pk):
    team = get_object_or_404(Team, pk=pk)
    return _modelform(
        request,
        TeamForm,
        team,
        f"Edit {team.name}",
        reverse("manage:teams"),
        delete_url=reverse("manage:team_delete", args=[pk]),
    )


@organiser_required
def team_delete(request, pk):
    if request.method == "POST":
        Team.objects.filter(pk=pk).delete()
        messages.success(request, "Team deleted.")
    return redirect("manage:teams")


# --- question bank -----------------------------------------------------------


@organiser_required
def questions(request):
    q = request.GET.get("q", "").strip()
    rows = _search(QuestionTemplate, q, ["text"]).order_by("text")
    return render(
        request, "competition/manage/questions.html", {"questions": rows, "q": q}
    )


@organiser_required
def question_new(request):
    return _modelform(
        request, QuestionTemplateForm, None, "New question", reverse("manage:questions")
    )


@organiser_required
def question_edit(request, pk):
    item = get_object_or_404(QuestionTemplate, pk=pk)
    return _modelform(
        request,
        QuestionTemplateForm,
        item,
        "Edit question",
        reverse("manage:questions"),
        delete_url=reverse("manage:question_delete", args=[pk]),
    )


@organiser_required
def question_delete(request, pk):
    if request.method == "POST":
        QuestionTemplate.objects.filter(pk=pk).delete()
        messages.success(request, "Question deleted.")
    return redirect("manage:questions")


# --- participants ------------------------------------------------------------


@organiser_required
def participants(request):
    season = Season.objects.filter(is_active=True).first()
    rows = []
    if season:
        org_ids = set(
            Group.objects.get(name=ORGANISER_GROUP).user_set.values_list(
                "id", flat=True
            )
        )
        rows = list(
            Participant.objects.filter(season=season)
            .select_related("user")
            .order_by("display_name")
        )
        for p in rows:
            p.is_org = p.user_id in org_ids
    return render(
        request,
        "competition/manage/participants.html",
        {"participants": rows, "season": season},
    )


@organiser_required
def participant_edit(request, pk):
    participant = get_object_or_404(Participant, pk=pk)
    group = Group.objects.get(name=ORGANISER_GROUP)
    if request.method == "POST":
        form = ParticipantForm(request.POST, instance=participant)
        if form.is_valid():
            form.save()
            if request.POST.get("is_organiser"):
                participant.user.groups.add(group)
            else:
                participant.user.groups.remove(group)
            messages.success(request, "Participant saved.")
            return redirect("manage:participants")
    else:
        form = ParticipantForm(instance=participant)
    return render(
        request,
        "competition/manage/participant_form.html",
        {
            "form": form,
            "participant": participant,
            "is_organiser": participant.user.groups.filter(
                name=ORGANISER_GROUP
            ).exists(),
        },
    )


# --- seasons -----------------------------------------------------------------


@organiser_required
def seasons(request):
    active = Season.objects.filter(is_active=True).first()
    # Players are 1:1 with a season; on a fresh season they sit in the previous
    # one until carried over. Surface how many can be carried into the active one.
    carryover_count = (
        Participant.objects.exclude(season=active).count() if active else 0
    )
    return render(
        request,
        "competition/manage/seasons.html",
        {
            "seasons": Season.objects.all(),
            "active_season": active,
            "carryover_count": carryover_count,
        },
    )


@organiser_required
def season_new(request):
    return _modelform(request, SeasonForm, None, "New season", reverse("manage:seasons"))


@organiser_required
def season_edit(request, pk):
    season = get_object_or_404(Season, pk=pk)
    return _modelform(
        request, SeasonForm, season, f"Edit {season.name}", reverse("manage:seasons")
    )


@organiser_required
def season_carry(request, pk):
    """Carry every player not already in this season into it, at week 1.

    Participants are 1:1 with a User (one season each), so this re-points them
    rather than duplicating — the roster moves to the new season and resets to
    week 1. Only ever carries INTO the active season, as a safety rail.
    """
    if request.method == "POST":
        season = get_object_or_404(Season, pk=pk)
        if not season.is_active:
            messages.error(request, "Only the active season can receive players.")
        else:
            moved = Participant.objects.exclude(season=season).update(
                season=season, join_week=1
            )
            if moved:
                messages.success(
                    request,
                    f"Carried {moved} player{'s' if moved != 1 else ''} into "
                    f"“{season.name}” at week 1.",
                )
            else:
                messages.info(request, "No players to carry over.")
    return redirect("manage:seasons")


@organiser_required
def season_activate(request, pk):
    if request.method == "POST":
        season = get_object_or_404(Season, pk=pk)
        season.is_active = True
        season.save()  # model deactivates the others
        messages.success(request, f"“{season.name}” is now the active season.")
    return redirect("manage:seasons")


@organiser_required
def season_archive(request, pk):
    if request.method == "POST":
        season = get_object_or_404(Season, pk=pk)
        season.is_active = False
        season.save(update_fields=["is_active"])
        messages.success(request, f"“{season.name}” archived.")
    return redirect("manage:seasons")
