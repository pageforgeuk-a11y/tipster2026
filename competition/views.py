"""Player-facing views: dashboard, entry submit/edit, own-entry view, leaderboards.

Deadline locking is enforced server-side at submission time (spec §9). Players
never see other players' predictions (spec §6.5).
"""

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from . import entry_doc
from . import players as player_resolution
from . import services
from .emailing import send_email
from .forms import EntryForm
from .models import (
    Entry,
    GameWeek,
    MatchPrediction,
    Participant,
    Player,
    ScorerPick,
    SeasonScore,
    TotalGoalsPrediction,
    TrueFalseAnswer,
    WeeklyScore,
)


def _player_suggestions(game_week):
    """Labels for the scorer typeahead datalist (club, or country in intl weeks)."""
    return [
        p.label(international=game_week.is_international)
        for p in Player.objects.filter(is_active=True)
    ]


def _participant(request):
    """The logged-in user's Participant in the active season, or None."""
    return (
        Participant.objects.filter(user=request.user, season__is_active=True)
        .select_related("season")
        .first()
    )


WEEKS_PAGE = 5  # game weeks shown per "page" in the home page list


@login_required
def dashboard(request):
    participant = _participant(request)
    if participant is None:
        return render(request, "competition/no_season.html")

    season = participant.season
    open_week = (
        GameWeek.objects.filter(season=season, status=GameWeek.Status.OPEN)
        .order_by("week_number")
        .first()
    )
    # The most recently played week — the one with a weekly table worth surfacing.
    results_week = (
        GameWeek.objects.filter(
            season=season,
            status__in=[GameWeek.Status.RESULTS_IN, GameWeek.Status.FINALISED],
        )
        .order_by("-week_number")
        .first()
    )
    # Newest first, WEEKS_PAGE at a time; "Show more" bumps ?show= by a page.
    try:
        show = max(WEEKS_PAGE, int(request.GET.get("show", WEEKS_PAGE)))
    except ValueError:
        show = WEEKS_PAGE
    week_qs = GameWeek.objects.filter(season=season)
    total_weeks = week_qs.count()
    weeks = list(
        week_qs.prefetch_related("fixtures", "questions")  # display_status reads these
        .order_by("-week_number")[:show]
    )
    remaining_weeks = max(total_weeks - len(weeks), 0)
    my_entries = {e.game_week_id: e for e in Entry.objects.filter(participant=participant)}
    for w in weeks:
        w.my_entry = my_entries.get(w.id)

    # Where this team stands, for the summary tiles.
    board = services.season_leaderboard(season.id)
    my_row = next((r for r in board if r["participant"].id == participant.id), None)
    my_last = (
        WeeklyScore.objects.filter(participant=participant, game_week=results_week).first()
        if results_week
        else None
    )
    if open_week:
        open_week.my_entry = Entry.objects.filter(
            participant=participant, game_week=open_week
        ).first()

    return render(
        request,
        "competition/dashboard.html",
        {
            "my_row": my_row,
            "team_count": len(board),
            "my_last": my_last,
            "participant": participant,
            "season": season,
            "open_week": open_week,
            "results_week": results_week,
            "weeks": weeks,
            "remaining_weeks": remaining_weeks,
            "next_show": show + WEEKS_PAGE,
            "next_batch": min(WEEKS_PAGE, remaining_weeks),
            "season_top": board[:10],
        },
    )


@login_required
def entry(request, week_number):
    """Submit or edit the player's entry for a week (before deadline only)."""
    participant = _participant(request)
    if participant is None:
        return render(request, "competition/no_season.html")

    game_week = get_object_or_404(
        GameWeek, season=participant.season, week_number=week_number
    )
    fixtures = list(game_week.fixtures.all())
    questions = list(game_week.questions.all())

    entry_obj = Entry.objects.filter(participant=participant, game_week=game_week).first()

    # Read-only once the deadline has passed, the week isn't open, or the player
    # has emailed it to the organiser (which locks it for the week).
    emailed_lock = bool(entry_obj and entry_obj.is_locked)
    editable = game_week.accepts_entries and not emailed_lock

    if request.method == "POST":
        if not editable:
            msg = (
                "You've emailed this entry to the organiser, so it's locked for the week."
                if emailed_lock
                else "The deadline has passed — this entry is locked."
            )
            messages.error(request, msg)
            return redirect("entry", week_number=week_number)

        form = EntryForm(request.POST, fixtures=fixtures, questions=questions)
        if form.is_valid():
            _save_entry(participant, game_week, fixtures, questions, form)
            messages.success(request, "Your predictions have been saved.")
            return redirect("entry", week_number=week_number)
    else:
        initial = (
            _initial_from_entry(entry_obj, fixtures, questions) if entry_obj else {}
        )
        form = EntryForm(initial=initial, fixtures=fixtures, questions=questions)

    # Gate the download/email-my-entry buttons on a fully completed, saved entry.
    _, missing = entry_doc.entry_completeness(participant, game_week)

    return render(
        request,
        "competition/entry.html",
        {
            "game_week": game_week,
            "form": form,
            "editable": editable,
            "emailed_lock": emailed_lock,
            "entry": entry_obj,
            "participant": participant,
            "player_suggestions": _player_suggestions(game_week),
            "entry_complete": not missing,
            "entry_missing": missing,
        },
    )


def _initial_from_entry(entry_obj, fixtures, questions):
    initial = {}
    for mp in entry_obj.match_predictions.all():
        initial[f"fixture_{mp.fixture_id}_home"] = mp.pred_home
        initial[f"fixture_{mp.fixture_id}_away"] = mp.pred_away
    tgp = getattr(entry_obj, "total_goals_prediction", None)
    if tgp:
        initial["total_goals"] = tgp.predicted_total
    for a in entry_obj.tf_answers.all():
        if a.answer is True:
            initial[f"tf_{a.question_id}"] = "true"
        elif a.answer is False:
            initial[f"tf_{a.question_id}"] = "false"
    for p in entry_obj.scorer_picks.all():
        initial[f"scorer_{p.position}"] = p.player_name
    return initial


@transaction.atomic
def _save_entry(participant, game_week, fixtures, questions, form):
    entry_obj, _ = Entry.objects.get_or_create(
        participant=participant, game_week=game_week
    )
    entry_obj.submitted_at = timezone.now()
    entry_obj.save()

    # Section 1
    for fixture in fixtures:
        MatchPrediction.objects.update_or_create(
            entry=entry_obj,
            fixture=fixture,
            defaults={
                "pred_home": form.cleaned_data.get(f"fixture_{fixture.id}_home"),
                "pred_away": form.cleaned_data.get(f"fixture_{fixture.id}_away"),
            },
        )

    # Section 2
    TotalGoalsPrediction.objects.update_or_create(
        entry=entry_obj,
        defaults={"predicted_total": form.cleaned_data.get("total_goals")},
    )

    # Section 3
    for question in questions:
        TrueFalseAnswer.objects.update_or_create(
            entry=entry_obj,
            question=question,
            defaults={"answer": form.tf_value(question.id)},
        )

    # Section 4 — resolve each typed pick to a canonical Player where possible.
    for position in range(1, 5):
        raw = form.cleaned_data.get(f"scorer_{position}", "").strip()
        player, needs_review = (
            player_resolution.resolve_for_pick(raw) if raw else (None, False)
        )
        ScorerPick.objects.update_or_create(
            entry=entry_obj,
            position=position,
            defaults={
                "player_name": raw,
                "player": player,
                "needs_review": needs_review,
            },
        )

    return entry_obj


def _entry_detail(request, viewer, subject, game_week, back_url):
    """Render the per-item breakdown for `subject`'s entry, viewed by `viewer`."""
    entry_obj = Entry.objects.filter(participant=subject, game_week=game_week).first()
    weekly_score = WeeklyScore.objects.filter(
        participant=subject, game_week=game_week
    ).first()
    breakdown = services.entry_breakdown(entry_obj, game_week) if entry_obj else None
    return render(
        request,
        "competition/my_entry.html",
        {
            "game_week": game_week,
            "entry": entry_obj,
            "weekly_score": weekly_score,
            "breakdown": breakdown,
            "participant": viewer,
            "subject": subject,
            "is_self": subject.id == viewer.id,
            "back_url": back_url,
        },
    )


@login_required
def my_entry(request, week_number):
    """Read-only view of the player's own entry, with scores once finalised."""
    participant = _participant(request)
    if participant is None:
        return render(request, "competition/no_season.html")

    game_week = get_object_or_404(
        GameWeek, season=participant.season, week_number=week_number
    )

    return _entry_detail(
        request, participant, participant, game_week, reverse("dashboard")
    )


_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _entry_doc_or_redirect(request, week_number):
    """Shared guard for the download/email actions.

    Returns (participant, game_week, entry) on success, or an HttpResponse to
    return early (no season, missing week, or an incomplete/unsaved entry).
    """
    from django.http import HttpResponse  # local: only these two views need it

    participant = _participant(request)
    if participant is None:
        return HttpResponse(render(request, "competition/no_season.html"))

    game_week = get_object_or_404(
        GameWeek, season=participant.season, week_number=week_number
    )
    entry, missing = entry_doc.entry_completeness(participant, game_week)
    if missing:
        messages.error(
            request,
            "Finish and save your entry first — still to do: " + ", ".join(missing) + ".",
        )
        return redirect("entry", week_number=week_number)
    return participant, game_week, entry


@login_required
def download_entry(request, week_number):
    """Download the player's completed entry as a Word (.docx) form."""
    from django.http import HttpResponse

    result = _entry_doc_or_redirect(request, week_number)
    if not isinstance(result, tuple):
        return result
    participant, game_week, _ = result

    data = entry_doc.build_entry_docx(participant, game_week)
    filename = entry_doc.entry_filename(participant, game_week)
    response = HttpResponse(data, content_type=_DOCX_MIME)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@login_required
def email_entry(request, week_number):
    """Email the completed entry (as a .docx attachment) to the player."""
    if request.method != "POST":
        return redirect("entry", week_number=week_number)

    result = _entry_doc_or_redirect(request, week_number)
    if not isinstance(result, tuple):
        return result
    participant, game_week, entry_obj = result

    to_email = settings.ORGANISER_EMAIL
    if not to_email:
        messages.error(request, "No organiser email is configured to send to.")
        return redirect("entry", week_number=week_number)

    team = participant.display_name
    data = entry_doc.build_entry_docx(participant, game_week)
    filename = entry_doc.entry_filename(participant, game_week)

    # Send it "from" the player's name (address stays on the verified domain) and
    # set Reply-To to their email, so the organiser can just hit reply.
    from email.utils import formataddr, parseaddr

    player_name = f"{request.user.first_name} {request.user.last_name}".strip() or team
    sender_addr = parseaddr(settings.DEFAULT_FROM_EMAIL)[1]
    from_email = formataddr((player_name, sender_addr))

    ok = send_email(
        to_email,
        subject=f"WK{game_week.week_number} Entry {team}",
        body=(
            f"Hi Neil,\n\n"
            f"See attached tipster entry for {team} Week {game_week.week_number}.\n"
        ),
        attachments=[
            {"filename": filename, "content": data, "content_type": _DOCX_MIME}
        ],
        from_email=from_email,
        reply_to=request.user.email or None,
        cc=request.user.email or None,
    )
    if ok:
        # Emailing the organiser is the player's final act for the week — lock the
        # entry so it can't be changed after the version the organiser now holds.
        if entry_obj is not None and not entry_obj.is_locked:
            entry_obj.is_locked = True
            entry_obj.save(update_fields=["is_locked"])
        messages.success(
            request,
            "Your entry was emailed to the organiser and is now locked for the week.",
        )
    else:
        messages.error(request, "Sorry — sending the email failed. Please try again.")
    return redirect("entry", week_number=week_number)


@login_required
def team_entry(request, week_number, participant_id):
    """View a given team's entry for a week.

    Own entry is always viewable; another team's predictions only after the
    deadline has passed (so it can't be used to copy before the deadline).
    """
    viewer = _participant(request)
    if viewer is None:
        return render(request, "competition/no_season.html")

    game_week = get_object_or_404(
        GameWeek, season=viewer.season, week_number=week_number
    )
    subject = get_object_or_404(Participant, id=participant_id, season=viewer.season)

    if subject.id != viewer.id and not game_week.is_past_deadline:
        messages.error(
            request,
            "You can only view another team's predictions after the deadline has passed.",
        )
        return redirect("weekly_leaderboard", week_number=week_number)


    return _entry_detail(
        request,
        viewer,
        subject,
        game_week,
        reverse("weekly_leaderboard", args=[week_number]),
    )


@login_required
def season_team(request, participant_id):
    """Drill-down: a team's weekly scores across the season (totals are public)."""
    viewer = _participant(request)
    if viewer is None:
        return render(request, "competition/no_season.html")

    subject = get_object_or_404(Participant, id=participant_id, season=viewer.season)

    # Every scored week in the season — the average divisor for everyone. Weeks
    # before the player joined show as a blank row (count as 0 in the average).
    scored_gws = list(
        GameWeek.objects.filter(season=viewer.season, weekly_scores__isnull=False)
        .distinct()
        .order_by("week_number")
    )
    ws_by_gw = {
        w.game_week_id: w
        for w in WeeklyScore.objects.filter(
            participant=subject, game_week__season=viewer.season
        )
    }
    rows = [{"game_week": gw, "ws": ws_by_gw.get(gw.id)} for gw in scored_gws]

    season_score = SeasonScore.objects.filter(
        participant=subject, season=viewer.season
    ).first()
    total = season_score.total if season_score else 0
    weeks = len(scored_gws)
    average = round(total / weeks, 1) if weeks else 0

    return render(
        request,
        "competition/season_team.html",
        {
            "subject": subject,
            "rows": rows,
            "total": total,
            "average": average,
            "weeks": weeks,
            "me": viewer,
            "is_self": subject.id == viewer.id,
        },
    )


@login_required
def weekly_leaderboard(request, week_number):
    participant = _participant(request)
    if participant is None:
        return render(request, "competition/no_season.html")

    game_week = get_object_or_404(
        GameWeek, season=participant.season, week_number=week_number
    )
    board = services.weekly_leaderboard(game_week)
    return render(
        request,
        "competition/leaderboard_weekly.html",
        {"game_week": game_week, "board": board, "me": participant},
    )


@login_required
def season_leaderboard(request):
    participant = _participant(request)
    if participant is None:
        return render(request, "competition/no_season.html")

    season = participant.season
    board = services.season_leaderboard(season.id)
    return render(
        request,
        "competition/leaderboard_season.html",
        {"season": season, "board": board, "me": participant},
    )
