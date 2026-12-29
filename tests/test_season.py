from datetime import date

from config.season import baseball_in_season

CFG = {"season_start": "2026-03-25", "season_end": "2026-09-27"}


def test_in_season_includes_both_ends():
    assert baseball_in_season(CFG, date(2026, 3, 25))
    assert baseball_in_season(CFG, date(2026, 9, 27))


def test_off_season_and_next_year_before_update():
    assert not baseball_in_season(CFG, date(2026, 12, 29))
    assert not baseball_in_season(CFG, date(2027, 4, 15))


def test_missing_dates_keeps_running():
    assert baseball_in_season({}, date(2026, 12, 29))
