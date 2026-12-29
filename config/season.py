"""Is baseball in season? Outside it, roster analysis is noise."""

from datetime import date

from mlb.clock import today_et


def baseball_in_season(config: dict, today: date | None = None) -> bool:
    start, end = config.get("season_start"), config.get("season_end")
    if not (start and end):
        return True
    today = today or today_et()
    return date.fromisoformat(str(start)) <= today <= date.fromisoformat(str(end))


OFFSEASON_NOTE = ("Baseball is out of season -- analysis skipped. "
                  "Set season_start/season_end in config/leagues.yaml for the new year.")
