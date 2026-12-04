"""Template context shared across the site."""

from django.utils import timezone

from .models import GameWeek, Season


def active_season(request):
    user = getattr(request, "user", None)
    is_organiser = bool(
        user
        and user.is_authenticated
        and (user.is_superuser or user.groups.filter(name="Organiser").exists())
    )
    season = Season.objects.filter(is_active=True).first()
    # The week the "Predict" tab opens: the one still taking entries, if any.
    nav_open_week = None
    if season and user and user.is_authenticated:
        nav_open_week = (
            GameWeek.objects.filter(
                season=season,
                status=GameWeek.Status.OPEN,
                deadline__gt=timezone.now(),
            )
            .order_by("week_number")
            .first()
        )
    return {
        "active_season": season,
        "is_organiser": is_organiser,
        "nav_open_week": nav_open_week,
    }
