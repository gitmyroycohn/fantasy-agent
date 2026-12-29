"""Is baseball in season? Outside it, roster analysis is noise."""

from datetime import date

from config.periods import load_periods
from mlb.clock import today_et


def baseball_in_season(config: dict, today: date | None = None) -> bool:
    start, end = config.get("season_start"), config.get("season_end")
    if not (start and end):
        return True
    today = today or today_et()
    return date.fromisoformat(str(start)) <= today <= date.fromisoformat(str(end))


OFFSEASON_NOTE = ("Baseball is out of season -- analysis skipped. "
                  "Set season_start/season_end in config/leagues.yaml for the new year.")


def baseball_season(today: date | None = None) -> int:
    """The MLB season whose stats to read: the last one until March."""
    today = today or today_et()
    return today.year if today.month >= 3 else today.year - 1


def periods_warning(today: date | None = None) -> str | None:
    """Say so when the period table in leagues.yaml does not cover today."""
    today = today or today_et()
    periods = load_periods()["periods"]
    if periods and not periods[0]["start"] <= today <= periods[-1]["end"]:
        return (f"WARNING: the scoring-period table ({periods[0]['start']} to "
                f"{periods[-1]['end']}) does not cover {today}. "
                "Update periods in config/leagues.yaml.")
    return None
